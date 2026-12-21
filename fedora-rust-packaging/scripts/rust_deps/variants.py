"""Build variants of a non-crate project: one pruned tree, patch and vendor tarball per feature set.

Cargo.lock holds every optional dependency, so one `cargo vendor` run vendors all of them, and two Git forks of one
crate (a ROCm and a SYCL backend, say) make it fail. A variant therefore builds from its own copy of the tree in
which the optional Git dependencies the variant does not enable are removed from the manifests and the lock."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import difflib
import shutil

from . import util


@dataclass
class Build:
    """One cargo build of the spec: the main one (name '') or a variant."""

    name: str
    flags: str
    drop: frozenset  # {(package, dependency key)}: optional Git dependencies this build does not enable
    vendor: str = ""  # Source file names, shared by builds with the same drop set: the crates only this tree has
    patch: str | None = None
    vendor_n: int = 0
    patch_n: int = 0
    requires: list = field(default_factory=list)  # BuildRequires for the C libraries and toolchains it links
    unknown: list = field(default_factory=list)
    env: dict = field(default_factory=dict)  # exported before cargo runs
    git_config: tuple = ()  # .cargo/config.toml lines that replace the Git sources by vendor/

    @property
    def dir(self) -> str:
        return f"../%{{name}}-%{{version}}-{self.name}" if self.name else "."


def parse_variant(spec: str) -> tuple[str, list[str], bool]:
    """NAME[=FEATURE,...]: the features default to NAME; the word -n means --no-default-features."""
    name, _, rest = spec.partition("=")
    toks = [t for t in rest.split(",") if t] or [name]
    return name, [t for t in toks if t != "-n"], "-n" in toks


def optional_git(members: list[dict]) -> set[tuple[str, str]]:
    return {
        (p["name"], d.get("rename") or d["name"])
        for p in members
        for d in p["dependencies"]
        if d.get("optional") and str(d.get("source") or "").startswith("git+") and d.get("kind") != "dev"
    }


def enabled_git(members: list[dict], bin_pkgs: list[str], features: list[str], no_default: bool) -> set[tuple[str, str]]:
    """(package, dependency key) of the optional Git dependencies a build of bin_pkgs with these features enables."""
    by_name = {p["name"]: p for p in members}
    deps = {n: {d.get("rename") or d["name"]: d for d in p["dependencies"]} for n, p in by_name.items()}
    seen_f: set = set()
    seen_p: set = set()
    act: set = set()
    todo: list = []

    def enable(pn: str, f: str) -> None:
        if (pn, f) not in seen_f:
            seen_f.add((pn, f))
            todo.append((pn, f))

    def reach(pn: str) -> None:
        if pn in seen_p:
            return
        seen_p.add(pn)
        for key, d in deps[pn].items():
            if not d["optional"]:
                use(pn, key)

    def use(pn: str, key: str) -> None:
        if (pn, key) in act:
            return
        act.add((pn, key))
        d = deps[pn][key]
        if d.get("source") is None and d["name"] in by_name:  # a workspace member
            reach(d["name"])
            if d["uses_default_features"]:
                enable(d["name"], "default")
            for f in d["features"]:
                enable(d["name"], f)

    found = not features
    for pn in bin_pkgs:
        reach(pn)
        if not no_default:
            enable(pn, "default")
        for f in features:
            if f in by_name[pn]["features"]:
                enable(pn, f)
                found = True
    if not found:
        util.die(f"none of {', '.join(bin_pkgs)} has the feature(s) {', '.join(features)}")
    while todo:
        pn, f = todo.pop()
        for item in by_name[pn]["features"].get(f, []):
            if item.startswith("dep:"):
                use(pn, item[4:])
            elif "/" in item:
                key, ft = item.split("/", 1)
                weak = key.endswith("?")
                key = key.rstrip("?")
                if key in deps[pn]:
                    if not weak:
                        use(pn, key)
                    d = deps[pn][key]
                    if d.get("source") is None and d["name"] in by_name:
                        enable(d["name"], ft)
            elif item in by_name[pn]["features"]:
                enable(pn, item)
            elif item in deps[pn]:
                use(pn, item)
    return act & optional_git(members)


def _edit_manifest(text: str, keys: set[str]) -> str:
    """The manifest without the dependencies `keys` and without the feature entries that name them."""
    try:
        import tomlkit
    except ImportError:
        util.die("--variant needs python3-tomlkit")
    doc = tomlkit.parse(text)
    tables = [doc]
    tables += [t for t in doc.get("target", {}).values()]
    for t in tables:
        for kind in ("dependencies", "build-dependencies", "dev-dependencies"):
            for k in keys & set(t.get(kind, {})):
                del t[kind][k]
    for items in doc.get("features", {}).values():
        for i in reversed(range(len(items))):
            item = str(items[i])
            if any(item in (k, f"dep:{k}") or item.startswith((f"{k}/", f"{k}?/")) for k in keys):
                del items[i]
    return tomlkit.dumps(doc)


def pruned_tree(root: Path, members: list[dict], drop: frozenset, dest: Path) -> str:
    """Copy root to dest without the dependencies in drop (manifests and Cargo.lock edited); the unified diff of the
    changed files, as a patch for `patch -p1` in the project root."""
    shutil.copytree(root, dest, ignore=shutil.ignore_patterns("target", ".git", "vendor", ".cargo"))
    by_dir = {Path(p["manifest_path"]).resolve().parent: p["name"] for p in members}
    manifests = [d / "Cargo.toml" for d in by_dir] + [root / "Cargo.toml"]
    for m in dict.fromkeys(manifests):
        keys = {k for pn, k in drop if by_dir.get(m.parent.resolve()) == pn}
        if keys:
            rel = m.resolve().relative_to(root.resolve())
            (dest / rel).write_text(_edit_manifest(m.read_text(), keys))
    # cargo drops the lock entries nothing refers to any more; removing needs no download
    res = util.run(["cargo", "metadata", "--offline", "--format-version", "1", "--manifest-path", str(dest / "Cargo.toml")],
                   capture_output=True)
    if res.returncode:
        util.die(f"cargo could not update Cargo.lock of the pruned tree:\n{res.stderr}")
    patch = []
    for new in sorted([*dest.rglob("Cargo.toml"), dest / "Cargo.lock"]):
        rel = new.relative_to(dest)
        old = root / rel
        a = old.read_text().splitlines(keepends=True) if old.is_file() else []
        b = new.read_text().splitlines(keepends=True)
        patch += difflib.unified_diff(a, b, f"a/{rel}", f"b/{rel}")
    return "".join(patch)
