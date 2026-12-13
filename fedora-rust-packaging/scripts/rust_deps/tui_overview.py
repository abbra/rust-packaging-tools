"""rust-deps TUI overview: tree state, lifecycle stages, suggestions."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
import json
import re
import tomllib

from . import distgit
from . import packages
from . import pkginit
from . import reviewrequest


def _overview_packages(root: Path) -> list[packages.LocalPackage]:
    return sorted(packages.local_packages(root).values(), key=lambda p: p.crate)


def has_srpm(pkg: packages.LocalPackage) -> bool:
    return bool(
        pkg.version and list(pkg.dir.glob(f"{pkg.rpm_name}-{pkg.version}-*.src.rpm"))
    )


def has_tests(pkg: packages.LocalPackage) -> bool:
    return "[tests]" in (
        pkg.config_file.read_text() if pkg.config_file.exists() else ""
    )


_TESTS_SECTION_RE = re.compile(r"(?ms)^\[tests\][^\n]*\n.*?(?=^\[|\Z)")
_COMMENTS_ARRAY_RE = re.compile(r"(?ms)^comments = (?:\[[^\n]*\]|\[.*?^\])")
_TOML_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')


def tests_table_comments(text: str) -> list[str]:
    """The comments entries of a rust2rpm.toml [tests] table, TOML-decoded."""
    try:
        comments = tomllib.loads(text).get("tests", {}).get("comments")
        if isinstance(comments, list):
            return [str(c) for c in comments]
    except tomllib.TOMLDecodeError:
        pass
    m = _TESTS_SECTION_RE.search(text)
    if not m or not (am := _COMMENTS_ARRAY_RE.search(m.group(0))):
        return []
    return [json.loads(s) for s in _TOML_STRING_RE.findall(am.group(0))]


def replace_tests_comments(text: str, comments: list[str]) -> str:
    """Rewrite only the comments array of the [tests] table; the rest of the
    file, and the rest of the table, stays exactly as it is."""
    sm = _TESTS_SECTION_RE.search(text)
    if not sm:
        return text
    section = _COMMENTS_ARRAY_RE.sub(
        lambda _: "comments = " + pkginit.toml_list(comments), sm.group(0), count=1
    )
    return text[: sm.start()] + section + text[sm.end() :]


def has_tests_todo(pkg: packages.LocalPackage) -> bool:
    """A [tests] table whose reasons are still the TODO placeholders 'trial --apply' wrote."""
    return pkg.config_file.exists() and any(
        "TODO" in c for c in tests_table_comments(pkg.config_file.read_text())
    )


def tests_todo_crates(root: Path) -> list[str]:
    return sorted(
        p.crate for p in packages.local_packages(root).values() if has_tests_todo(p)
    )


@dataclass
class TuiStage:
    """One position of a package on the lifecycle graph: 'detect' is local file
    state, 'action' the key of the tui_actions verb that moves a package out of
    this stage, 'label' and 'blurb' what the board shows a packager."""

    name: str
    detect: Callable[[packages.LocalPackage], bool]
    action: str
    label: str
    blurb: str


def dist_git_update_state(pkg: packages.LocalPackage) -> dict | None:
    """The current version's dist-git-update.json state, or None."""
    f = pkg.dir / distgit.UPDATE_STATE
    if not pkg.version or not f.exists():
        return None
    try:
        st = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return st if st.get("version") == pkg.version else None


def has_prepared_dist_git(pkg: packages.LocalPackage) -> bool:
    st = dist_git_update_state(pkg)
    return st is not None and not st.get("pushed")


def has_pushed_unbuilt(pkg: packages.LocalPackage) -> bool:
    st = dist_git_update_state(pkg)
    return st is not None and bool(st.get("pushed")) and not st.get("built")


def has_open_review_after_build(pkg: packages.LocalPackage) -> bool:
    st = dist_git_update_state(pkg)
    if not (st and st.get("built")):
        return False
    req = reviewrequest.request_state(pkg)
    return bool(req.get("bug")) and not req.get("closed")


# The Quick start pipeline as data.  First matching stage wins, so a package is
# placed where the work that comes next for it is; the build line (spec,
# tests, SRPM) is shared, and after it the tree branches: adopted packages go
# on to dist-git, target-limited ones to COPR, everything else onto the review
# line (review → draft → filed).
TUI_STAGES = [
    TuiStage(
        "spec?",
        lambda p: not p.version,
        "regen",
        "Needs a spec",
        "No spec generated yet: rust2rpm writes it from rust2rpm.toml.",
    ),
    TuiStage(
        "tests?",
        lambda p: not has_tests(p),
        "choose-tests",
        "Choose tests",
        "No [tests] table yet: find which test targets can run in mock.",
    ),
    TuiStage(
        "tests-todo",
        has_tests_todo,
        "explain-skips",
        "Explain test skips",
        "The [tests] table skips some targets: write down why, in place of the TODOs.",
    ),
    TuiStage(
        "srpm?",
        lambda p: not has_srpm(p),
        "srpm",
        "Build SRPM",
        "No source RPM of the current version: build it, check %prep and rpmlint.",
    ),
    TuiStage(
        "dist-git-prepared",
        has_prepared_dist_git,
        "dist-git-push",
        "Push to dist-git",
        "The dist-git commit is prepared locally: upload sources and push it.",
    ),
    TuiStage(
        "koji",
        has_pushed_unbuilt,
        "koji-build",
        "Build in Koji",
        "Pushed to dist-git: build in Koji via 'fedpkg build' (or 'sidetag' for a multi-package chain).",
    ),
    TuiStage(
        "close-review",
        has_open_review_after_build,
        "review-close",
        "Close review ticket",
        "Built in Koji: close the Bugzilla review ticket as NEXTRELEASE.",
    ),
    TuiStage(
        "adopted",
        lambda p: p.dist_git is not None,
        "dist-git",
        "Update in dist-git",
        "Fedora already has these: prepare the update commit for dist-git.",
    ),
    TuiStage(
        "requested",
        lambda p: (p.dir / reviewrequest.REPO_REQUEST).exists(),
        "dist-git",
        "Approved, importing",
        "The review was approved and the repository requested: 'dist-git' clones it and puts the packaging there once it exists.",
    ),
    TuiStage(
        "targets",
        lambda p: p.targets is not None,
        "copr",
        "Publish to COPR",
        "Built only for the releases in targets.toml: publish them in COPR.",
    ),
    TuiStage(
        "filed",
        lambda p: (p.dir / reviewrequest.REQUEST_STATE).exists(),
        "review-status",
        "Filed, in review",
        "The review request is on Bugzilla: see where it stands.",
    ),
    TuiStage(
        "draft",
        lambda p: (p.dir / reviewrequest.REQUEST_DRAFT).exists(),
        "file-request",
        "Draft ready to file",
        "The review request is drafted: file it on Bugzilla.",
    ),
    TuiStage(
        "review",
        lambda p: True,
        "review-plan",
        "Ready for review",
        "Built and tested: plan what to submit for review, in which order.",
    ),
]

# The board lists the stages in pipeline order, not in detection order.
BOARD_ORDER = [
    "spec?",
    "tests?",
    "tests-todo",
    "srpm?",
    "review",
    "draft",
    "filed",
    "requested",
    "adopted",
    "dist-git-prepared",
    "koji",
    "close-review",
    "targets",
]
STAGES = {s.name: s for s in TUI_STAGES}


def tui_stage(pkg: packages.LocalPackage) -> TuiStage:
    """Where a package sits on the graph: the first stage whose state matches."""
    for stage in TUI_STAGES:
        if stage.detect(pkg):
            return stage
    return TUI_STAGES[-1]  # 'review' matches everything


def board(root: Path) -> dict[str, list[packages.LocalPackage]]:
    """Every stage in pipeline order with the packages it holds, empty ones included."""
    out: dict[str, list[packages.LocalPackage]] = {name: [] for name in BOARD_ORDER}
    for pkg in _overview_packages(root):
        out[tui_stage(pkg).name].append(pkg)
    return out


def package_checklist(pkg: packages.LocalPackage) -> list[tuple[str, str]]:
    """What one package has, as (mark, text): '✓' done, '✗' the step it is at,
    '·' not reached yet, '–' nothing to do.  Local files only, like the stages."""
    stage = tui_stage(pkg).name
    patch = pkg.dir / f"{pkg.crate}-fix-metadata.diff"
    todo = has_tests_todo(pkg)
    items = [
        (bool(pkg.version), "spec?", "spec generated"),
        (
            patch.exists() or None,
            "",
            "Cargo.toml patch" if patch.exists() else "no Cargo.toml patch",
        ),
        (has_tests(pkg), "tests?", "tests chosen"),
        (has_tests(pkg) and not todo, "tests-todo", "test skips explained"),
        (has_srpm(pkg), "srpm?", f"SRPM {pkg.version or ''}".strip()),
    ]
    upd = dist_git_update_state(pkg)
    if pkg.dist_git is not None or (pkg.dir / reviewrequest.REPO_REQUEST).exists() or upd:
        label = (
            "dist-git import"
            if (pkg.dir / reviewrequest.REPO_REQUEST).exists() and pkg.dist_git is None
            else "dist-git update"
        )
        prep_stage = "requested" if pkg.dist_git is None else "adopted"
        items.append((upd is not None, prep_stage, f"{label} prepared"))
        items.append(
            (bool(upd and upd.get("pushed")), "dist-git-prepared", "pushed to dist-git")
        )
        built_label = (
            f"built in Koji ({upd.get('sidetag') or upd.get('koji_target')})"
            if upd and upd.get("built")
            else "built in Koji"
        )
        items.append((bool(upd and upd.get("built")), "koji", built_label))
        req = reviewrequest.request_state(pkg)
        if req.get("bug"):
            closed_label = (
                f"review ticket closed ({req.get('resolution') or 'NEXTRELEASE'})"
                if req.get("closed")
                else "review ticket closed"
            )
            items.append((bool(req.get("closed")), "close-review", closed_label))
    elif pkg.targets is not None:
        items.append((False, "targets", "COPR build"))
    else:
        draft = (pkg.dir / reviewrequest.REQUEST_DRAFT).exists()
        filed = (pkg.dir / reviewrequest.REQUEST_STATE).exists()
        items.append((draft or filed, "review", "review request drafted"))
        items.append((filed, "draft", "review request filed"))
    out = []
    for done, at, text in items:
        if done is None:
            mark = "–"
        else:
            mark = "✓" if done else ("✗" if at == stage else "·")
        out.append((mark, text))
    return out


# Blocks that name the package a suggestion belongs to: review-plan's numbered
# steps, review-status' and srpm's '== pkg' headers, copr-status' 'crate evr:'
# lines; tree-level bullets and stage headers clear the context.
_SUGGEST_STEP_RE = re.compile(
    r"^\s*\d+\. (\S+) (\S+)\s+(FILED|READY|NOT READY|update)$"
)
_SUGGEST_BLOCK_RE = re.compile(r"^== ([^\s:]+)(?::| \S+)")
_SUGGEST_COPR_RE = re.compile(
    r"^(\S+) (\S+): (?:build \S+|no COPR build of this version)$"
)
_SUGGEST_RESET_RE = re.compile(
    r"^(?:- |summary:|Submit in this order|=== stage|no review needed:|other specs)"
)
_SUGGEST_QUOTED_RE = re.compile(r"'([^']{1,120})'")
_SUGGEST_LINE_RE = re.compile(r"rust-deps(?: --root \S+)? ([a-z][a-z-]+)(.*)")


def _is_literal_value(token: str) -> bool:
    """An option value the tool interpolated, not a metavar placeholder (NAME, <chroot>)."""
    return bool(token) and not re.match(r'^(?:<.*>|".*|[A-Z][A-Z0-9_=|,.]*)$', token)


def tui_suggested_actions(
    lines: list[str], root: Path, commands: dict
) -> list[tuple[str, list[str], list[str], dict[str, str], str]]:
    """Steps the tools themselves propose in their own output, as jumpable actions.

    A proposal is a quoted command ('review', 'copr --wait', 'adopt crate') or a
    full 'rust-deps …' line.  Crates are the ones named in the line (resolved
    against the tree), else the package block the proposal sits in.  Literal
    option values are captured so the jump prefills them (--project, -r);
    metavar placeholders are skipped.  A command with a single positional crate
    (copr-log) gets it as a form value.  The tool's own wording is kept as the why.
    """
    crates_of: dict[str, str] = {}
    for p in packages.local_packages(root).values():
        crates_of[p.crate] = p.crate
        crates_of[p.rpm_name] = p.crate

    def args_of(
        cmd: str, tokens: list[str]
    ) -> tuple[list[str], list[str], dict[str, str]]:
        flags: list[str] = []
        picked: list[str] = []
        values: dict[str, str] = {}
        opts = {o: f for f in commands[cmd][1] for o in f.options}
        i = 0
        while i < len(tokens):
            t = tokens[i]
            if t in opts:
                f = opts[t]
                if f.kind == "flag":
                    flags.append(f.key)
                elif i + 1 < len(tokens) and _is_literal_value(tokens[i + 1]):
                    v = tokens[i + 1]
                    values[f.key] = (
                        f"{values[f.key]} {v}"
                        if f.kind == "multi" and f.key in values
                        else v
                    )
                    i += 1
                else:
                    i += 1  # skip the option's placeholder value
            elif t in crates_of:
                picked.append(crates_of[t])
            i += 1
        return flags, picked, values

    out: list[tuple[str, list[str], list[str], dict[str, str], str]] = []
    seen: set[tuple] = set()
    ctx: list[str] = []

    def add(
        cmd: str, crates: list[str], flags: list[str], values: dict[str, str], why: str
    ) -> None:
        pos = next(
            (f for f in commands[cmd][1] if f.positional and f.kind == "text"), None
        )
        if pos is not None and pos.dest != "crates" and crates:
            values = {**values, pos.key: crates[0]}
            crates = []
        key = (cmd, tuple(crates), tuple(flags), tuple(sorted(values.items())))
        if key not in seen:
            seen.add(key)
            out.append((cmd, crates, flags, values, why))

    for line in lines:
        if m := _SUGGEST_STEP_RE.match(line):
            head = m.group(1)
        elif m := _SUGGEST_BLOCK_RE.match(line):
            head = m.group(1)
        elif m := _SUGGEST_COPR_RE.match(line):
            head = m.group(1)
        elif _SUGGEST_RESET_RE.match(line):
            head, ctx = "", []
        else:
            head = ""
        if head:
            ctx = [crates_of[head]] if head in crates_of else []
        stripped = line.strip()
        if not stripped:
            continue
        for m in _SUGGEST_LINE_RE.finditer(line):
            if m.group(1) in commands:
                flags, picked, values = args_of(m.group(1), m.group(2).split())
                add(m.group(1), picked, flags, values, stripped)
        for m in _SUGGEST_QUOTED_RE.finditer(line):
            tokens = m.group(1).split()
            if tokens and tokens[0] in commands:
                flags, picked, values = args_of(tokens[0], tokens[1:])
                add(tokens[0], picked or list(ctx), flags, values, stripped)
    return out
