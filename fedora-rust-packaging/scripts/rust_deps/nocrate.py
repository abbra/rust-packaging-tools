"""rust-deps project: a spec for a Rust project that is not packaged as a crate.

Fedora's guidelines ("Non-crate Rust projects") cover applications and
workspaces that are built from the upstream source instead of a crates.io
package: the source package is named after the project (no rust- prefix), it
ships no -devel subpackage and no crate() Provides, installs the executables
by hand, and keeps the licenses of the linked crates in LICENSE.dependencies.
Dependencies come from the system crates (dynamic BuildRequires) or, as a last
resort, from a vendor tarball with a bundled(crate()) manifest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import os
import re
import shutil
import tempfile
import tomllib

from . import config
from . import fedora
from . import regen
from . import resolver
from . import util
from . import variants

LICENSE_NOTE = "# LICENSE.dependencies contains a full license breakdown"


def feature_flags(all_features: bool, no_default: bool, features: list[str]) -> str:
    """The -a / -n / -f arguments every %cargo_* macro of the spec gets (same set, or the licenses differ)."""
    flags = [f for f, on in (("-a", all_features), ("-n", no_default)) if on]
    if features:
        flags.append(f"-f {','.join(features)}")
    return "".join(f" {f}" for f in flags)


def top_level_terms(expr: str) -> list[str]:
    """Split an SPDX expression at the AND operators outside parentheses."""
    terms, depth, cur = [], 0, []
    for word in expr.split(" "):
        if word == "AND" and depth == 0:
            terms.append(" ".join(cur))
            cur = []
            continue
        depth += word.count("(") - word.count(")")
        cur.append(word)
    return terms + [" ".join(cur)]


def summary_of(description: str | None) -> str | None:
    """A Summary: the first sentence of the description, 80 characters at most, no trailing period."""
    if not description:
        return None
    first = re.split(r"(?<=\.)\s|\n", description.strip(), maxsplit=1)[0].rstrip(".").strip()
    return first if first and len(first) <= 80 else None


SERVER_RE = re.compile(r"server|daemon|gateway|relay")
TOOLS_RE = re.compile(r"ctl$|admin|tool|util|bench|gen$|keygen|check")
PRUNE = {".git", "target", "vendor", "node_modules", "examples", "example", "legacy", "tests", "test"}  # not shipped
# file name pattern -> (kind, what it is)
DELIVERABLE_KINDS = (
    (re.compile(r"\.(service|socket|timer)$"), "unit", "systemd unit"),
    (re.compile(r"(\.sysusers|^sysusers\.conf)$"), "sysusers", "sysusers.d file"),
    (re.compile(r"(\.tmpfiles|^tmpfiles\.conf)$"), "tmpfiles", "tmpfiles.d file"),
    (re.compile(r"\.desktop$"), "desktop", "desktop entry (installed with desktop-file-install and validated)"),
    (re.compile(r"\.(te|fc|if)$"), "selinux", "SELinux policy module (built with selinux-policy-devel, own -selinux subpackage)"),
    (re.compile(r"\.(metainfo|appdata)\.xml$"), "metainfo", "AppStream metadata (installed and validated)"),
    (re.compile(r"\.policy$"), "polkit-policy", "polkit action (installed under polkit-1/actions)"),
    (re.compile(r"\.rules$"), "rules", "udev or polkit rules (installed by the directory it sits in)"),
    (re.compile(r"\.bash$|\.fish$|^_[A-Za-z]"), "completion", "shell completion (installed when it sits in a completions directory)"),
    (re.compile(r"(^|[-_.])logrotate([-_.]|$)"), "logrotate", "logrotate configuration (%%config(noreplace))"),
    (re.compile(r"\.(toml|conf|ini|yaml|json)\.example$"), "config", "sample configuration (%%config(noreplace) under /etc)"),
    (re.compile(r"\.[1-8]$"), "man", "man page"),
    (re.compile(r"^(book\.toml|mkdocs\.yml)$"), "docs", "documentation source"),
)


@dataclass
class Group:
    """One binary package of the proposed layout: the main one has suffix ''."""

    suffix: str
    summary: str
    bins: list[str] = field(default_factory=list)
    units: list[str] = field(default_factory=list)  # source paths, relative to the project root
    sysusers: str | None = None
    tmpfiles: str | None = None
    selinux: list[str] = field(default_factory=list)  # .te sources; .fc and .if beside them are used when present
    requires: list[str] = field(default_factory=list)  # BuildRequires
    build: list[str] = field(default_factory=list)  # %build lines
    install: list[str] = field(default_factory=list)  # extra %install lines
    files: list[str] = field(default_factory=list)  # extra %files lines
    check: list[str] = field(default_factory=list)  # %check lines
    full_name: str | None = None  # a package not named %{name}-SUFFIX (%package -n)
    parent: str | None = None  # the package it requires, default the main one
    noarch: bool = False
    runtime: list[str] = field(default_factory=list)  # Requires/Recommends lines

    @property
    def arg(self) -> str:
        """What follows %package/%files/%description: empty for the main package."""
        return f"-n {self.full_name}" if self.full_name else self.suffix.removeprefix("-")


def classify_bin(name: str) -> str:
    return "server" if SERVER_RE.search(name) else "tools" if TOOLS_RE.search(name) else "main"


def deliverables(root: Path, packages: list[dict]) -> dict[str, list[str]]:
    """What the source tree ships besides what 'cargo build' of the executables gives:
    kind -> paths relative to root (the build-system kinds from Cargo metadata, files by name)."""
    found: dict[str, list[str]] = {}
    for p in packages:
        for t in p["targets"]:
            for k in ("cdylib", "staticlib", "dylib"):
                if k in t["kind"]:
                    found.setdefault("library", []).append(f"{t['name']} ({k}, package {p['name']})")
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in PRUNE and not d.startswith("."))
        rel = Path(base).relative_to(root)
        for n in sorted(names):
            for rx, kind, _ in DELIVERABLE_KINDS:
                if rx.search(n):
                    found.setdefault(kind, []).append(str(rel / n))
                    break
            else:
                if n == "CMakeLists.txt" and rel != Path("."):
                    found.setdefault("cmake", []).append(str(rel))
                elif n in ("pyproject.toml", "setup.py") and rel != Path("."):
                    found.setdefault("python", []).append(str(rel))
    return found


def describe(kind: str) -> str:
    kinds = {k: w for _, k, w in DELIVERABLE_KINDS}
    return kinds.get(kind) or {
        "library": "library target (a cdylib/staticlib is not installed by cargo install)",
        "cmake": "CMake project (needs its own %%cmake build and BuildRequires)",
        "python": "Python project (see 'Python extension modules')",
    }[kind]


def deliverables_comment(bins: dict[str, str], found: dict[str, list[str]]) -> list[str]:
    """The spec comment that tells the packager what the source tree ships."""
    out = ["# Deliverables found in the source tree: review, then decide the subpackages (rust-deps project --split)"]
    for b, pkg in sorted(bins.items()):
        out.append(f"#   executable   {b} (package {pkg}; looks like a {classify_bin(b)} program)")
    for kind, paths in found.items():
        for path in paths:
            out.append(f"#   {kind:<12} {path}: {describe(kind)}")
    return out


def artifact_lines(kind: str, path: str) -> tuple[list[str], list[str], list[str], list[str]] | None:
    """(BuildRequires, %install, %files, %check) lines for a file that has one right place, else None."""
    name, parent = Path(path).name, Path(path).parent.as_posix().lower()
    buildroot = "%{buildroot}"

    def plain(dest: str, files: str | None = None, mode: str = "0644"):
        return [], [f"install -Dpm {mode} {path} {buildroot}{dest}/{name}"], [files or f"{dest}/{name}"], []

    if kind == "desktop":
        d = "%{_datadir}/applications"
        return (["desktop-file-utils"], [f"desktop-file-install --dir={buildroot}{d} {path}"], [f"{d}/{name}"],
                [f"desktop-file-validate {buildroot}{d}/{name}"])
    if kind == "metainfo":
        d = "%{_metainfodir}"
        return (["libappstream-glib"], [f"install -Dpm 0644 {path} {buildroot}{d}/{name}"], [f"{d}/{name}"],
                [f"appstream-util validate-relax --nonet {buildroot}{d}/{name}"])
    if kind == "polkit-policy":
        return plain("%{_datadir}/polkit-1/actions")
    if kind == "rules":
        if "udev" in parent:
            return plain("%{_udevrulesdir}")
        if "polkit" in parent:
            return plain("%{_datadir}/polkit-1/rules.d")
        return None
    if kind == "completion":
        if "complet" not in parent:
            return None
        if name.endswith(".bash"):
            return plain("%{_datadir}/bash-completion/completions", None)
        if name.endswith(".fish"):
            return plain("%{_datadir}/fish/vendor_completions.d")
        return plain("%{_datadir}/zsh/site-functions") if name.startswith("_") else None
    if kind == "logrotate":
        return ([], [f"install -Dpm 0644 {path} {buildroot}%{{_sysconfdir}}/logrotate.d/%{{name}}"],
                ["%config(noreplace) %{_sysconfdir}/logrotate.d/%{name}"], [])
    if kind == "man" and (m := re.search(r"\.([1-8])$", name)):
        d = f"%{{_mandir}}/man{m.group(1)}"
        return [], [f"install -Dpm 0644 {path} {buildroot}{d}/{name}"], [f"{d}/{name}*"], []
    return None


def selinux_group(name: str, modules: list[str]) -> Group:
    """The -selinux subpackage (Fedora's SELinux policy module packaging): build with the devel Makefile,
    install the compressed module, load and relabel in scriptlets."""
    g = Group("-selinux", f"SELinux policy module of {name}", selinux=modules, noarch=True,
              parent="%{name} = %{version}-%{release}")
    g.runtime = ["Requires:       selinux-policy-%{selinuxtype}", "Requires(post): selinux-policy-%{selinuxtype}",
                 "%{?selinux_requires}"]
    g.requires = ["selinux-policy-devel", "bzip2"]
    pkgs = "%{_datadir}/selinux/packages/%{selinuxtype}"
    for te in modules:
        mod, d = Path(te).stem, Path(te).parent.as_posix()
        g.build += [f"make -C {d} -f %{{_datadir}}/selinux/devel/Makefile {mod}.pp", f"bzip2 -9 {d}/{mod}.pp"]
        g.install.append(f"install -Dpm 0644 {d}/{mod}.pp.bz2 %{{buildroot}}{pkgs}/{mod}.pp.bz2")
        g.files.append(f"{pkgs}/{mod}.pp.bz2")
    return g


def gui_group(root: Path, name: str, desktop: str) -> Group | None:
    """The subpackage of a desktop entry whose Exec command is a script beside it (with its Python package
    directories); None when the entry launches something this tree does not hold."""
    m = re.search(r"^Exec=(\S+)", (root / desktop).read_text(errors="replace"), re.M)
    parent = (root / desktop).parent
    if not m or not (script := parent / m.group(1)).is_file():
        return None
    cmd, rel = m.group(1), Path(desktop).parent
    g = Group(f"-{cmd.removeprefix(name + '-') if cmd.startswith(name + '-') else 'gui'}", f"Desktop launcher {cmd} of {name}")
    req, ins, files, chk = artifact_lines("desktop", desktop)
    g.requires, g.install, g.files, g.check = list(req), list(ins), list(files), list(chk)
    g.install.append(f"install -Dpm 0755 {rel / cmd} %{{buildroot}}%{{_bindir}}/{cmd}")
    g.files.append(f"%{{_bindir}}/{cmd}")
    shebang = script.read_text(errors="replace").splitlines()[:1]
    if shebang and (i := re.match(r"#!\s*(?:/usr/bin/env\s+)?(?:\S*/)?(python3?|bash|sh)\b", shebang[0])):
        g.noarch = i.group(1).startswith("python")
        g.runtime.append("Requires:       python3" if g.noarch else f"Requires:       /bin/{i.group(1)}")
    for d in sorted(parent.iterdir()):
        if d.is_dir() and (d / "__init__.py").is_file():
            dest = f"%{{buildroot}}%{{_datadir}}/%{{name}}/{d.name}"
            g.install += [f"# FIXME: check that {cmd} finds its {d.name} package in %{{_datadir}}/%{{name}}",
                          f"install -d -m 0755 {dest}", f"install -pm 0644 {rel / d.name}/*.py -t {dest}"]
            if "%{_datadir}/%{name}/" not in g.files:
                g.files.append("%{_datadir}/%{name}/")
    return g


def split_cmake(groups: list[Group], name: str, files: list[str]) -> list[str]:
    """Move a NetworkManager VPN plugin out of the main package, as Fedora packages them: NetworkManager-NAME
    for the plugin, NetworkManager-NAME-gnome for its editor modules (the file names have gtk or editor in them).
    Returns the files left for the main package."""
    plugin = [f for f in files if re.search(r"/libnm-[^/]*vpn-plugin", f)]
    if not plugin:
        return files
    editors = [f for f in plugin if re.search(r"gtk|editor", Path(f).name)]
    core = [f for f in plugin if f not in editors]
    nm = f"NetworkManager-{name}"
    if core:
        g = Group("-nm", f"NetworkManager VPN plugin for {name}", files=core, full_name=nm, runtime=["Requires:       NetworkManager"])
        groups.append(g)
    if editors:
        groups.append(Group("-nm-gnome", f"NetworkManager VPN plugin for {name}: editor modules", files=editors,
                            full_name=f"{nm}-gnome", parent=f"{nm} = %{{version}}-%{{release}}" if core else None))
    return [f for f in files if f not in plugin]


def apply_artifacts(groups: list[Group], name: str, found: dict[str, list[str]], skip_dir: str | None,
                    root: Path | None = None) -> list[Group]:
    """Give the main package the files with one right place, and add a -selinux package for policy modules.
    skip_dir: a CMake subproject, whose own install rules ship its files.
    root: given with --split, so that a desktop launcher gets its own package."""
    main = groups[0]

    def inside(path: str) -> bool:
        return bool(skip_dir) and (path == skip_dir or path.startswith(skip_dir.rstrip("/") + "/"))

    for kind, paths in found.items():
        for path in paths:
            if inside(path):
                continue
            if (lines := artifact_lines(kind, path)) is None:
                continue
            if kind == "desktop" and root and (gui := gui_group(root, name, path)):
                groups = [*groups, gui]  # --split: the launcher and its entry get their own package
                continue
            req, ins, files, chk = lines
            main.requires += [r for r in req if r not in main.requires]
            main.install += ins
            main.files += files
            main.check += chk
    modules = sorted(t for t in found.get("selinux", []) if t.endswith(".te") and not inside(t))
    return [*groups, selinux_group(name, modules)] if modules else groups


def propose_layout(name: str, summary: str, bins: dict[str, str], found: dict[str, list[str]]) -> list[Group]:
    """Main (clients), -server (daemons plus their units/sysusers/tmpfiles) and -tools."""
    groups = {"main": Group("", summary)}
    for b in sorted(bins):
        kind = classify_bin(b)
        groups.setdefault(
            kind, Group(f"-{kind}", f"{'Server' if kind == 'server' else 'Tools'} of {name}")
        ).bins.append(b)
    if found.get("unit") or found.get("sysusers") or found.get("tmpfiles"):
        server = groups.setdefault("server", Group("-server", f"Server of {name}"))
        units = found.get("unit", [])
        # the daemon's units; with none named like one, every unit; one file name once
        units = [u for u in units if SERVER_RE.search(Path(u).name)] or units
        server.units = list({Path(u).name: u for u in units}.values())
        server.sysusers = (found.get("sysusers") or [None])[0]
        server.tmpfiles = (found.get("tmpfiles") or [None])[0]
    return [groups[k] for k in ("main", "server", "tools") if k in groups]


def render_group(g: Group, split: bool) -> tuple[list[str], list[str], list[str], list[str]]:
    """(package section, %install lines, %files lines, scriptlets) of one group."""
    install = [f"install -Dpm 0755 target/rpm/{b} -t %{{buildroot}}%{{_bindir}}" for b in g.bins]
    files = [f"%{{_bindir}}/{b}" for b in g.bins]
    for u in g.units:
        install.append(f"install -Dpm 0644 {u} -t %{{buildroot}}%{{_unitdir}}")
        files.append(f"%{{_unitdir}}/{Path(u).name}")
    if g.sysusers:
        install.append(f"install -Dpm 0644 {g.sysusers} %{{buildroot}}%{{_sysusersdir}}/%{{name}}.conf")  # the macro reads a Source at parse time
        files.append("%{_sysusersdir}/%{name}.conf")
    if g.tmpfiles:
        install.append(f"install -Dpm 0644 {g.tmpfiles} %{{buildroot}}%{{_tmpfilesdir}}/%{{name}}.conf")
        files.append("%{_tmpfilesdir}/%{name}.conf")
    install += g.install
    files += g.files
    if not g.arg:
        return [], install, files, []
    sfx = g.arg
    section = [
        f"%package {sfx}",
        f"Summary:        {g.summary}",
        *(["BuildArch:      noarch"] if g.noarch else []),
        f"Requires:       {g.parent or '%{name}' + ('' if g.noarch else '%{?_isa}') + ' = %{version}-%{release}'}",
        *g.runtime,
        *(["%{?systemd_requires}"] if g.units else []),
        "",
        f"%description {sfx}",
        f"{g.summary}." + (f" Executables: {', '.join(g.bins)}." if g.bins else ""),
        "",
    ]
    units = " ".join(Path(u).name for u in g.units)
    scriptlets = (
        [f"%post {sfx}", f"%systemd_post {units}", "", f"%preun {sfx}", f"%systemd_preun {units}", "",
         f"%postun {sfx}", f"%systemd_postun_with_restart {units}", ""]
        if g.units
        else []
    )
    if g.selinux:
        mods = " ".join(Path(t).stem for t in g.selinux)
        scriptlets += [
            f"%pre {sfx}", "%selinux_relabel_pre -s %{selinuxtype}", "",
            f"%post {sfx}",
            *(f"%selinux_modules_install -s %{{selinuxtype}} %{{_datadir}}/selinux/packages/%{{selinuxtype}}/{Path(t).stem}.pp.bz2"
              for t in g.selinux),
            "",
            f"%postun {sfx}", "if [ $1 -eq 0 ]; then", f"    %selinux_modules_uninstall -s %{{selinuxtype}} {mods}",
            "fi", "",
            f"%posttrans {sfx}", "%selinux_relabel_post -s %{selinuxtype}", "",
        ]
    return section, install, files, scriptlets


@dataclass
class CMakeSub:
    """What a CMake subproject asks of the spec, read from its CMakeLists.txt."""

    dir: str
    requires: list[str] = field(default_factory=list)  # BuildRequires lines
    options: list[str] = field(default_factory=list)  # "NAME (default): description"
    installs: list[str] = field(default_factory=list)  # "target -> %{_libdir}/dir"
    hints: list[str] = field(default_factory=list)  # find_package() calls that need a decision
    tests: bool = False
    files: list[str] | None = None  # %files lines found by a trial install; None: not tried or failed


CMAKE_DIRS = {"LIBDIR": "%{_libdir}", "BINDIR": "%{_bindir}", "SBINDIR": "%{_sbindir}", "LIBEXECDIR": "%{_libexecdir}",
              "DATADIR": "%{_datadir}", "SYSCONFDIR": "%{_sysconfdir}", "INCLUDEDIR": "%{_includedir}"}


def cmake_info(root: Path, rel: str) -> CMakeSub:
    """BuildRequires, options and install destinations of root/rel/CMakeLists.txt (comments stripped)."""
    text = re.sub(r"#.*", "", (root / rel / "CMakeLists.txt").read_text())
    reqs = {"cmake"}
    m = re.search(r"\bproject\s*\(([^)]*)\)", text, re.I)
    langs = set(re.findall(r"\b(C|CXX)\b", m.group(1))) if m else set()
    reqs |= {"gcc-c++" if lang == "CXX" else "gcc" for lang in langs or {"C"}}
    for args in re.findall(r"pkg_check_modules\s*\(([^)]*)\)", text, re.I):
        for tok in args.split()[1:]:  # the first word is the variable prefix
            if tok not in ("REQUIRED", "QUIET", "IMPORTED_TARGET", "GLOBAL", "NO_CMAKE_PATH", "NO_CMAKE_ENVIRONMENT_PATH"):
                reqs.add(f"pkgconfig({re.split(r'[<>=]', tok)[0]})")
    hints = sorted({p for p in re.findall(r"find_package\s*\(\s*(\w+)", text, re.I) if p != "PkgConfig"})
    options = [f"-D{n}={d}  {desc}" for n, desc, d in re.findall(r'option\s*\(\s*(\w+)\s+"([^"]*)"\s+(\w+)', text, re.I)]
    dirs = {}  # variable -> destination macro
    for var, kind, tail in re.findall(r'set\s*\(\s*(\w+)\s+"\$\{CMAKE_INSTALL_(\w+)\}([^"]*)"', text):
        dirs[var] = CMAKE_DIRS.get(kind, f"CMAKE_INSTALL_{kind}") + tail
    installs = []
    for tgts, dest in re.findall(r"install\s*\(\s*TARGETS\s+(.*?)\bDESTINATION\s+\"?([^\s\")]+)", text, re.S | re.I):
        var = re.fullmatch(r"\$\{(\w+)\}", dest)
        where = dirs.get(var.group(1), dest) if var else dest
        installs += [f"{t} -> {where}" for t in tgts.split() if t not in ("LIBRARY", "RUNTIME", "ARCHIVE", "EXPORT", "FRAMEWORK", "BUNDLE", "PUBLIC_HEADER")]
    tests = bool(re.search(r"\b(enable_testing|add_test)\s*\(", text, re.I))
    return CMakeSub(rel, sorted(reqs), options, installs, hints, tests)


# installed path prefix -> macro, longest first
INSTALL_DIRS = (("/usr/share/man", "%{_mandir}"), ("/usr/share", "%{_datadir}"), ("/usr/lib64", "%{_libdir}"),
                ("/usr/libexec", "%{_libexecdir}"), ("/usr/bin", "%{_bindir}"), ("/usr/sbin", "%{_sbindir}"),
                ("/usr/include", "%{_includedir}"), ("/usr/lib", "%{_prefix}/lib"), ("/etc", "%{_sysconfdir}"),
                ("/var/lib", "%{_sharedstatedir}"))


def files_entry(path: str) -> str:
    """A %files line for an installed path (/etc files are configuration)."""
    for prefix, macro in INSTALL_DIRS:
        if path == prefix or path.startswith(prefix + "/"):
            line = macro + path[len(prefix):]
            return f"%config(noreplace) {line}" if prefix == "/etc" else line
    return path


def cmake_trial_install(root: Path, sub: CMakeSub) -> list[str] | None:
    """Configure, build and install the subproject into a temporary DESTDIR: the %files lines of what it ships.
    None when it does not configure (a development package is missing) or build."""
    with tempfile.TemporaryDirectory() as tmp:
        build, dest = Path(tmp) / "build", Path(tmp) / "dest"
        steps = (
            ["cmake", "-S", str(root / sub.dir), "-B", str(build), "-DCMAKE_INSTALL_PREFIX=/usr",
             "-DCMAKE_INSTALL_LIBDIR=lib64", "-DCMAKE_INSTALL_SYSCONFDIR=/etc"],
            ["cmake", "--build", str(build)],
            ["cmake", "--install", str(build)],
        )
        for step in steps:
            res = util.run(step, capture_output=True, env={**os.environ, "DESTDIR": str(dest)})
            if res.returncode:
                util.info(f"   {sub.dir}: '{' '.join(step[:2])}' failed, no file list: {res.stderr.strip().splitlines()[-1:] or ''}")
                return None
        return sorted(
            files_entry("/" + str(f.relative_to(dest)))
            for f in dest.rglob("*")
            if f.is_file() or f.is_symlink()
        )


# Cargo "links" value (the C library a -sys crate builds or finds) -> BuildRequires
NATIVE_FILE = Path(__file__).with_name("native.toml")


def native_table(overlays: list[Path]) -> tuple[dict[str, str], dict[str, tuple[list[str], dict[str, str]]]]:
    """The shipped native.toml with the overlay files applied key by key: [links] maps a Cargo 'links' value to a
    BuildRequires, [crates.NAME] gives the requires and env of a crate that needs a toolchain without a links key.
    An empty string or an empty entry in an overlay removes the shipped one."""
    links: dict[str, str] = {}
    crates: dict[str, tuple[list[str], dict[str, str]]] = {}
    for path in [NATIVE_FILE, *overlays]:
        try:
            doc = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as e:
            util.die(f"{path}: {e}")
        links.update(doc.get("links", {}))
        for crate, ent in doc.get("crates", {}).items():
            crates[crate] = (list(ent.get("requires", [])), dict(ent.get("env", {})))
    return {k: v for k, v in links.items() if v}, {k: v for k, v in crates.items() if v[0] or v[1]}


def native_requires(manifest: Path, scope: str, feat: list[str] | None = None,
                    overlays: list[Path] | None = None) -> tuple[list[str], list[str], dict[str, str]]:
    """BuildRequires for the C libraries the linked -sys crates need, from their Cargo 'links' key, and the
    -sys crates whose library is unknown, and the environment the build needs. bindgen needs libclang. Only crates
    the build uses (cargo tree, with the feature arguments feat)."""
    res = util.run(
        ["cargo", "tree", *(scope.split() or ["--workspace"]), "--manifest-path", str(manifest), "--locked",
         "-e", "normal,build", "--prefix", "none", *(feat or [])], capture_output=True)
    used = {ln.split()[0] for ln in res.stdout.splitlines() if ln.strip()} if res.returncode == 0 else None
    meta = util.run(["cargo", "metadata", "--format-version", "1", "--locked", "--all-features", "--manifest-path", str(manifest)],
                    capture_output=True)  # resolver.cargo_metadata is --no-deps: no links of dependencies
    links, crates = native_table(overlays or [])
    reqs: dict[str, None] = {}
    unknown: list[str] = []
    env: dict[str, str] = {}
    for p in json.loads(meta.stdout)["packages"] if meta.returncode == 0 else []:
        if used is not None and p["name"] not in used:
            continue
        if p["name"] in crates:
            reqs.update(dict.fromkeys(crates[p["name"]][0]))
            env.update(crates[p["name"]][1])
        elif p["name"] == "bindgen":
            reqs["clang-devel"] = None
        elif p.get("links") in links:
            reqs[links[p["links"]]] = None
        elif p["name"].endswith("-sys") and p.get("links") and p["name"] not in ("linux-raw-sys", "windows-sys"):
            unknown.append(f"{p['name']} (links {p['links']})")
    return list(reqs), sorted(unknown), env


def render_spec(
    *,
    name: str,
    version: str,
    summary: str,
    description: str,
    source_license: str,
    license_summary: str,
    url: str,
    source: str,
    bins: list[str],
    license_files: list[str],
    doc_files: list[str],
    flags: str = "",
    vendor: bool = False,
    locked: bool = False,
    scope: str = "",
    system_crates: bool = False,
    comment: list[str] | None = None,
    groups: list[Group] | None = None,
    cmake: CMakeSub | None = None,
    native: list[str] | None = None,
    native_unknown: list[str] | None = None,
    builds: list[variants.Build] | None = None,
    git_config: tuple = (),
    lock_source: bool = False,
    env: dict[str, str] | None = None,
) -> str:
    lic = " AND\n    ".join(top_level_terms(license_summary))
    groups = groups or [Group("", summary, bins=list(bins))]
    split = len(groups) > 1
    rendered = [render_group(g, split) for g in groups]
    units = any(g.units for g in groups)
    args = f" -- {scope}" if scope else ""
    extra = [b for b in builds or [] if b.name]
    trees = list({b.drop: b for b in builds or []}.values())  # one patch and set of extra crates per distinct tree
    lines = [
        *(["%global selinuxtype targeted", ""] if any(g.selinux for g in groups) else []),
        *(["# --locked: build exactly the versions of Cargo.lock",
           "%global __cargo_common_opts %{?_smp_mflags} --locked", ""] if locked else []),
        f"Name:           {name}",
        f"Version:        {version}",
        "Release:        %autorelease",
        f"Summary:        {summary}",
        "",
        f"SourceLicense:  {source_license}",
        f"# the licenses of the crates linked into the executables, as %%cargo_license_summary reports them",
        f"License:        %{{shrink:\n    {lic}\n}}",
        LICENSE_NOTE,
        "",
        f"URL:            {url}",
        f"Source:         {source}",
        *(["Source1:        %{name}-%{version}-vendor.tar.xz"] if vendor else []),
        *(f"{f'Source{t.vendor_n}:':<16}{t.vendor}" for t in trees if t.vendor),
        *(f"{f'Source{t.patch_n}:':<16}{t.patch}" for t in trees if t.patch),
        *(["# upstream does not track Cargo.lock: this is the one the tarball was vendored with",
           "Source9:        Cargo.lock"] if lock_source else []),
        *(["# crates Fedora ships at the exact locked version (rust-deps project writes it)",
           "Source10:       system-crates.txt"] if system_crates else []),
        "",
        "ExclusiveArch:  %{rust_arches}",
        "",
        "BuildRequires:  cargo-rpm-macros",
        *(["BuildRequires:  systemd-rpm-macros"] if units else []),
        *(f"BuildRequires:  {r}" for r in dict.fromkeys(
            [*(cmake.requires if cmake else []), *(native or []), *(r for g in groups for r in g.requires)])),
        *(f"# FIXME: -sys crate {c}: find its BuildRequires" for c in native_unknown or []),
        "",
        "%description",
        description,
        "",
        *(comment + [""] if comment else []),
        *(x for sec, _, _, _ in rendered for x in sec),
        *(x for b in extra for x in [
            f"%package {b.name}",
            f"Summary:        {summary} ({b.name} build)",
            "",
            f"%description {b.name}",
            f"{summary}, built with{b.flags}. Executables: {', '.join(f'{x}-{b.name}' for x in bins)}.",
            "",
        ]),
        "%prep",
        *(["%autosetup -N", *(["cp -p %{SOURCE9} Cargo.lock"] if lock_source else []),
           "# a tree per variant, each with its own patched manifests, Cargo.lock and vendor/",
           *(f"cp -a . {b.dir}" for b in extra)] if builds else
          ["%autosetup -p1" + (" -a1" if vendor else ""), *(["cp -p %{SOURCE9} Cargo.lock"] if lock_source else []),
           "%cargo_prep" + (" -v vendor" if vendor else ""),
           *git_config_lines(git_config)]),
        *(x for b in builds or [] for x in in_dir(b, [
            f"# {b.name or 'main'} build",
            *([f"patch -p1 -i %{{SOURCE{b.patch_n}}}"] if b.patch else []),
            "tar -xJf %{SOURCE1}",
            *([f"tar -xJf %{{SOURCE{b.vendor_n}}}"] if b.vendor else []),
            "%cargo_prep -v vendor",
            *git_config_lines(b.git_config),
        ])),
        *(["# brp-mangle-shebangs aborts on +x scripts in vendored crates"] if vendor else []),
        *(x for b in builds or [] for x in in_dir(b, ["find vendor/ -type f -exec chmod -x {} \\;"])),
        *(["find vendor/ -type f -exec chmod -x {} \\;"] if vendor and not builds else []),
        "",
    ]
    if not vendor:  # vendored crates need no BuildRequires, and the macro must not be used
        lines += ["%generate_buildrequires", f"%cargo_generate_buildrequires -t{flags}", ""]
    elif system_crates:
        lines += [
            "%generate_buildrequires",
            "%if 0%{?fedora}",
            "# the crates Fedora ships stop being bundled(crate()); vendor/ stays the fallback",
            "while read -r _name _ver _cksum; do echo \"crate($_name)\"; done < %{SOURCE10}",
            "%endif",
            "",
        ]
    lines += ["%build"]
    for b in builds or [Build("", flags, frozenset(), env=env or {})]:
        lines += in_dir(b, [
            f"%cargo_build{b.flags}{args}",
            f"%{{cargo_license_summary{b.flags}}}",
            f"%{{cargo_license{b.flags}}} > LICENSE.dependencies",
            *(vendor_manifest_lines(scope, system_crates) if vendor else []),
        ])
        if b.name:  # %license takes files of the main tree only
            lines += [f"install -Dpm 0644 {b.dir}/{f} variants/{b.name}/{f}" for f in ("LICENSE.dependencies", "cargo-vendor.txt")]
    if cmake:
        lines += [
            f"# the CMake subproject {cmake.dir}",
            *(f"#   option {o}" for o in cmake.options),
            *(f"#   find_package({h}): BuildRequires and -D arguments need a decision" for h in cmake.hints),
            f"%cmake -S {cmake.dir}",
            "%cmake_build",
        ]
    lines += [x for g in groups for x in g.build]
    lines += ["", "%install", *(x for _, ins, _, _ in rendered for x in ins),
              *(f"install -Dpm 0755 {b.dir}/target/rpm/{x} %{{buildroot}}%{{_bindir}}/{x}-{b.name}" for b in extra for x in bins), *(["%cmake_install"] if cmake else []),
              "", "%check", *(x for b in builds or [Build("", flags, frozenset(), env=env or {})] for x in in_dir(b, [f"%cargo_test{b.flags}{args}"])),
              *(["%ctest"] if cmake and cmake.tests else []),
              *(x for g in groups for x in g.check), ""]
    for g, (_, _, files, _) in zip(groups, rendered):
        lines += [
            f"%files {g.arg}".rstrip(),
            *(f"%license {f}" for f in license_files),
            "%license LICENSE.dependencies",
            *(["%license cargo-vendor.txt"] if vendor else []),
            *(f"%doc {f}" for f in doc_files if not g.suffix),
            *files,
            *((cmake.files if cmake.files is not None else
               ["# FIXME: list what %%cmake_install ships (install() in CMakeLists.txt):",
                *(f"#   {i}".replace("%", "%%") for i in cmake.installs or ["(nothing found)"])])
              if cmake and g is groups[0] else []),
            "",
        ]
    for b in extra:
        lines += [
            f"%files {b.name}",
            *(f"%license {f}" for f in license_files),
            f"%license variants/{b.name}/LICENSE.dependencies",
            f"%license variants/{b.name}/cargo-vendor.txt",
            *(f"%{{_bindir}}/{x}-{b.name}" for x in bins),
            "",
        ]
    for _, _, _, sc in rendered:
        lines += sc
    lines += ["%changelog", "%autochangelog", ""]
    return "\n".join(lines)


Build = variants.Build


def in_dir(b: Build, body: list[str]) -> list[str]:
    """The lines run in the tree of build b, with its environment."""
    body = [*(f"export {k}={v}" for k, v in b.env.items()), *body]
    return body if not b.name else [f"pushd {b.dir}", *body, "popd"]


def vendor_manifest_lines(scope: str, system_crates: bool) -> list[str]:
    lines = [
        "%cargo_vendor_manifest",
        "# bundled(crate()) only for what the executables link (no dev-dependencies, no other platforms)",
        f"cargo tree {scope or '--workspace'} --locked -e normal,build --prefix none \\",
        "    | awk 'NF>=2 && $2 ~ /^v[0-9]/ { print $1 \" \" $2 }' | sort -u > cargo-linked.txt",
        "awk 'NR==FNR { keep[$1 \" \" $2] = 1; next } ($1 \" \" $2) in keep' \\",
        "    cargo-linked.txt cargo-vendor.txt > cargo-vendor.txt.filtered",
        "mv -f cargo-vendor.txt.filtered cargo-vendor.txt && rm -f cargo-linked.txt",
    ]
    if system_crates:
        lines += [
            "# not bundled where this buildroot ships the crate at the locked version",
            "while read -r _name _ver _cksum; do",
            "    if [ -d \"%{cargo_registry}/${_name}-${_ver}\" ]; then",
            "        sed -i \"/^${_name} v${_ver}\\$/d\" cargo-vendor.txt",
            "    fi",
            "done < %{SOURCE10}",
        ]
    return lines


def system_crates_manifest(root: Path, refresh: bool, target: str | None) -> list[str]:
    """'name version checksum' of the crates of Cargo.lock that Fedora ships at exactly that version."""
    lock = root / "Cargo.lock"
    if not lock.is_file():
        return []
    index = fedora.fedora_index(refresh, target)
    pkgs = tomllib.loads(lock.read_text()).get("package", [])
    return sorted(
        f"{p['name']} {p['version']} {p.get('checksum', '')}".rstrip()
        for p in pkgs
        if str(p.get("source", "")).startswith("registry+") and p["version"] in index.crates.get(p["name"], {})
    )


def git_config_lines(config: tuple) -> list[str]:
    """%prep lines that append the Git source replacements to .cargo/config.toml (%cargo_prep -v only sets crates.io)."""
    return ["cat >> .cargo/config.toml << 'EOF'", *config, "EOF"] if config else []


def vendor_into(manifest: Path, out: Path) -> tuple:
    """cargo vendor into out (a vendor/ directory); the config lines that replace its Git sources."""
    res = util.run(["cargo", "vendor", "--manifest-path", str(manifest), str(out)], capture_output=True)
    if res.returncode:
        util.die(f"cargo vendor failed:\n{res.stderr}")
    blocks = [b for b in res.stdout.strip().split("\n\n") if b.startswith('[source."git+')]
    return tuple(line for b in blocks for line in [*b.splitlines(), ""])[:-1] if blocks else ()


def pack_vendor(parent: Path, names: list[str], dest: Path) -> None:
    """Pack parent/vendor/NAME for the names, as dest (vendor/ at the top level)."""
    listing = parent / "files.txt"
    listing.write_text("".join(f"vendor/{n}\n" for n in names))
    res = util.run(["tar", "-C", str(parent), "-cJf", str(dest), "-T", str(listing)], capture_output=True)
    if res.returncode:
        util.die(f"tar failed:\n{res.stderr}")


def make_vendor_tarball(manifest: Path, dest: Path) -> tuple:
    """cargo vendor, packed as dest; the Git source replacements for .cargo/config.toml."""
    with tempfile.TemporaryDirectory() as tmp:
        config = vendor_into(manifest, Path(tmp) / "vendor")
        pack_vendor(Path(tmp), sorted(p.name for p in (Path(tmp) / "vendor").iterdir()), dest)
        return config


def not_shipped(root: Path, pkg: dict, binary: str) -> bool:
    """An executable of an examples package or a benchmark: not a deliverable unless --bin names it."""
    rel = Path(pkg["manifest_path"]).resolve().parent.relative_to(root.resolve())
    return bool(PRUNE & set(rel.parts)) or bool(re.search(r"bench", binary))


def plan_builds(args, members: list[dict], bin_pkgs: list[str], name: str, version: str) -> list[Build] | None:
    """The main build and one per --variant, with the optional Git dependencies each does not enable. None when
    the project needs neither: no variants and nothing to prune."""
    if args.variant and not args.vendor:
        util.die("--variant needs --vendor: each variant vendors its own crates")
    opt_git = variants.optional_git(members)
    if not args.vendor or not (args.variant or opt_git):
        return None
    base = args.features or []
    specs = [("", [], False)] + [variants.parse_variant(v) for v in args.variant or []]
    names = [s[0] for s in specs]
    if len(set(names)) != len(names) or not all(re.fullmatch(r"\w+", n) for n in names[1:]):
        util.die(f"--variant names must be distinct words: {', '.join(names[1:])}")
    builds = []
    for vname, vfeats, vnd in specs:
        feats, nd = base + vfeats, args.no_default_features or vnd
        enabled = opt_git if args.all_features else variants.enabled_git(members, bin_pkgs, feats, nd)
        builds.append(Build(vname, feature_flags(args.all_features, nd, feats), frozenset(opt_git - enabled)))
    return builds


def make_trees(builds: list[Build], overlays: list[Path], root: Path, members: list[dict], pkg_dir: Path, bin_pkgs: list[str], name: str, version: str, scope: str) -> str | None:
    """Write the patch of each distinct tree, one vendor tarball of the crates all trees share and one of each
    tree's own crates; the License of them all."""
    done: dict = {}
    lics: list[str] = []
    for b in builds:
        if b.drop not in done:
            n = len(done)
            done[b.drop] = (n, f"%{{name}}-%{{version}}-vendor-{b.name or 'main'}.tar.xz", f"%{{name}}-prune-{b.name or 'main'}.patch" if b.drop else None)
        n, b.vendor, b.patch = done[b.drop]
        b.vendor_n, b.patch_n = 2 + n, 20 + n
    out = lambda s: pkg_dir / s.replace("%{name}", name).replace("%{version}", version)
    vendored: dict = {}  # drop set -> (vendor dir, git config)
    with tempfile.TemporaryDirectory() as tmp:
        for b in builds:
            tree = root
            if b.drop and b.drop not in vendored:
                tree = Path(tmp) / (b.name or "main")
                out(b.patch).write_text(variants.pruned_tree(root, members, b.drop, tree))
                util.info(f"   {b.name or 'main'}: pruned " + ", ".join(sorted(f"{k} of {p}" for p, k in b.drop)))
            elif b.drop:
                tree = Path(tmp) / next(x.name or "main" for x in builds if x.drop == b.drop)
            b.requires, b.unknown, b.env = native_requires(tree / "Cargo.toml", scope, regen.cargo_feature_flags(b.flags.split()), overlays)
            lic = regen.license_summary(tree, regen.cargo_feature_flags(b.flags.split()), bin_pkgs)
            if lic:
                lics += top_level_terms(lic)
            if b.drop not in vendored:
                vdir = Path(tmp) / f"vendor-{len(vendored)}"
                vendored[b.drop] = (vdir, vendor_into(tree / "Cargo.toml", vdir / "vendor"))
            b.git_config = vendored[b.drop][1]
        # a crate is shared when every tree has it with the same checksum file; the rest goes to its tree's tarball
        trees = {d: {p.name: (p / ".cargo-checksum.json").read_bytes() for p in (v / "vendor").iterdir()} for d, (v, _) in vendored.items()}
        common = set.intersection(*(set(t.items()) for t in trees.values()))
        names = {n for n, _ in common}
        first = next(iter(vendored.values()))[0]
        pack_vendor(first, sorted(names), out("%{name}-%{version}-vendor.tar.xz"))
        util.info(f"   wrote {out('%{name}-%{version}-vendor.tar.xz')}: {len(names)} crates all builds share")
        for drop, (vdir, _) in vendored.items():
            b = next(x for x in builds if x.drop == drop)
            mine = sorted(set(trees[drop]) - names)
            if mine:
                pack_vendor(vdir, mine, out(b.vendor))
                util.info(f"   wrote {out(b.vendor)}: {len(mine)} crates of the {b.name or 'main'} build")
            else:
                for x in builds:
                    if x.drop == drop:
                        x.vendor = ""
    return " AND ".join(sorted(set(lics))) if lics else None


def cmd_project(args) -> None:
    manifest = resolver.manifest_file(args.project)
    meta = resolver.cargo_metadata(manifest)
    root = resolver.workspace_root(manifest)
    members = {Path(p["manifest_path"]).resolve(): p for p in meta["packages"]}
    top = members.get((root / "Cargo.toml").resolve())  # None for a virtual workspace
    bins = {  # bin name -> its package
        t["name"]: p
        for p in members.values()
        for t in p["targets"]
        if "bin" in t["kind"] and (t["name"] in args.bin if args.bin else not not_shipped(root, p, t["name"]))
    }
    if not args.bin:
        skipped = sorted(
            t["name"] for p in members.values() for t in p["targets"]
            if "bin" in t["kind"] and not_shipped(root, p, t["name"])
        )
        if skipped:
            util.info(f"   not shipped by default (examples and benchmarks; --bin NAME ships one): {', '.join(skipped)}")
    if not bins:
        util.die(f"{root}: no executable targets" + (f" named {', '.join(args.bin)}" if args.bin else "")
                 + "; a library-only project is packaged as crates (rust-deps init)")
    first = top or next(iter(bins.values()))
    name = args.name or (top or {}).get("name") or root.name
    if name.startswith("rust-"):
        util.die(f"{name}: a non-crate project must not use the rust- prefix (--name)")
    version = args.version or first["version"]
    pkg_dir = args.root / name
    spec_path = pkg_dir / f"{name}.spec"
    if spec_path.exists() and not args.force:
        util.die(f"{spec_path} exists (--force overwrites it)")

    flags = feature_flags(args.all_features, args.no_default_features, args.features or [])
    bin_pkgs = sorted({p["name"] for p in bins.values()})
    # one package builds as is; several need --workspace, or -p for the packages of the chosen executables
    scope = " ".join(f"-p {p}" for p in bin_pkgs) if args.bin else "--workspace" if len(members) > 1 else ""
    util.info(f"== {name} {version}: {', '.join(sorted(bins))}")
    lic = regen.license_summary(manifest.parent, regen.cargo_feature_flags(flags.split()), bin_pkgs)
    overlays = [*(args.native_table or []), *([root / config.NATIVE_FILE] if (root / config.NATIVE_FILE).is_file() else [])]
    builds = plan_builds(args, list(members.values()), bin_pkgs, name, version)
    if builds:
        pkg_dir.mkdir(parents=True, exist_ok=True)
        lic = make_trees(builds, overlays, root, list(members.values()), pkg_dir, bin_pkgs, name, version, scope) or lic
    summary = args.summary or summary_of(first.get("description"))
    url = args.url or first.get("repository") or first.get("homepage")
    source_license = first.get("license")
    for what, val, hint in (
        ("Summary", summary, "--summary"),
        ("URL", url, "--url"),
        ("SourceLicense", source_license, "the project's package.license"),
        ("License", lic, "run %cargo_license_summary in a build and paste it"),
    ):
        if not val:
            util.action(f"{name}: no {what} could be determined ({hint}); the spec has FIXME there")
    files = sorted(f.name for f in root.iterdir() if f.is_file())
    found = deliverables(root, list(members.values()))
    bin_to_pkg = {b: p["name"] for b, p in bins.items()}
    groups = (propose_layout(name, summary or "FIXME", bin_to_pkg, found) if args.split
              else [Group("", summary or "FIXME", bins=sorted(bin_to_pkg))])
    groups = apply_artifacts(groups, name, found, args.cmake, root if args.split else None)
    cmake = None
    if args.cmake:
        if not (root / args.cmake / "CMakeLists.txt").is_file():
            util.die(f"{root / args.cmake}: no CMakeLists.txt (--cmake takes a directory of the project)")
        cmake = cmake_info(root, args.cmake)
        cmake.files = cmake_trial_install(root, cmake)
        n_installed = len(cmake.files or [])
        if args.split and cmake.files:
            cmake.files = split_cmake(groups, name, cmake.files)
    system = system_crates_manifest(root, args.refresh, args.target) if args.vendor else []
    # without --vendor the crate()-devel packages bring the C libraries they link
    env: dict[str, str] = {}
    if builds:
        native = [r for b in builds for r in b.requires]
        native_unknown = sorted({u for b in builds for u in b.unknown})
    elif args.vendor:
        native, native_unknown, env = native_requires(manifest, scope, regen.cargo_feature_flags(flags.split()), overlays)
    else:
        native, native_unknown = [], []
    native = list(dict.fromkeys([*native, *(args.build_requires or [])]))
    lock_source = (root / "Cargo.lock").is_file() and util.run(
        ["git", "-C", str(root), "ls-files", "--error-unmatch", "Cargo.lock"], capture_output=True).returncode != 0
    if lock_source and args.vendor:
        pkg_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / "Cargo.lock", pkg_dir / "Cargo.lock")
        util.action(f"{name}: upstream does not track Cargo.lock; the one in {pkg_dir} is a Source: ask upstream to commit it")
    git_config: tuple = ()
    if args.vendor and not builds:
        pkg_dir.mkdir(parents=True, exist_ok=True)
        tarball = pkg_dir / f"{name}-{version}-vendor.tar.xz"
        git_config = make_vendor_tarball(manifest, tarball)
        util.info(f"   wrote {tarball}")
    spec = render_spec(
        name=name,
        version=version,
        summary=summary or "FIXME",
        description=(first.get("description") or "FIXME").strip(),
        source_license=source_license or "FIXME",
        license_summary=lic or "FIXME",
        url=url or "FIXME",
        source=args.source or "%{url}/archive/v%{version}/%{name}-%{version}.tar.gz",
        bins=sorted(bins),
        license_files=[f for f in files if config.LICENSE_RE.match(f)] or ["FIXME"],
        doc_files=[f for f in files if re.match(r"README", f, re.I)],
        flags=flags,
        vendor=args.vendor,
        locked=(root / "Cargo.lock").is_file(),
        scope=scope,
        system_crates=bool(system),
        comment=deliverables_comment(bin_to_pkg, found),
        groups=groups,
        cmake=cmake,
        native=native,
        native_unknown=native_unknown,
        builds=builds,
        git_config=git_config,
        lock_source=lock_source and args.vendor,
        env=env,
    )
    pkg_dir.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(spec)
    util.info(f"   wrote {spec_path}")
    if system:
        (pkg_dir / "system-crates.txt").write_text("\n".join(system) + "\n")
        util.info(f"   wrote system-crates.txt: {len(system)} crates Fedora ships at the locked version")
    git = sorted({
        f"{d['name']} ({'optional, ' if d.get('optional') else ''}in {p['name']})"
        for p in members.values() for d in p["dependencies"] if str(d.get("source") or "").startswith("git+")
    })
    if git and builds:
        util.info(f"   Git dependencies the builds do not enable are pruned by patches: {', '.join(git)}")
    elif git:
        util.action(
            f"{name}: dependencies from Git repositories ({', '.join(git)}) cannot be built from Fedora's crates, "
            "and two forks of one crate make 'cargo vendor' fail: remove them (and the features that use them) "
            "in a patch applied in %prep, then update Cargo.lock (--vendor prunes the optional ones)"
        )
    if args.vendor and not builds:
        util.action(
            f"{name}: vendored crates are bundled: justify it in the review; the package ships no -devel, "
            "and %cargo_vendor_manifest provides the bundled(crate()) Provides"
        )
    else:
        util.info(f"   dependencies: 'rust-deps workspace {root}' says which crates Fedora lacks")
    if cmake:
        util.action(
            f"{name}: check {cmake.dir}'s BuildRequires and options"
            + (f"; its {n_installed} installed files are in %files" if cmake.files is not None
               else "; its files could not be found: list them in %files"))
    elif found.get("cmake"):
        util.info(f"   CMake subprojects: {', '.join(found['cmake'])} (--cmake DIR builds one)")
    if args.split:
        util.action(f"{name}: review the proposed subpackages in {spec_path.name} (descriptions, Requires, what each ships)")
    if not args.source:
        util.action(f"{name}: check Source ({spec_path.name}); the default is a forge archive of tag v{version}")
