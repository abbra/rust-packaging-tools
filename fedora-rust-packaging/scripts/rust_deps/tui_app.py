"""rust-deps TUI application: the Textual app entry point and line styling."""

from __future__ import annotations

import re

from . import util

# 'rust-deps tui' guides a packager through the package lifecycle; it does not
# list the CLI.  Its home is a board: the stages of the lifecycle graph
# (tui_overview.TUI_STAGES) in pipeline order, each with the packages it holds
# and one plain-language action that moves them on (tui_actions).  The Textual
# screens themselves live in tui_screens.py and are imported lazily so the CLI
# works without python3-textual installed.

_TUI_LINE_STYLES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^ERROR:"), "bold red"),
    (re.compile(r"^ACTION NEEDED:"), "bold magenta"),
    (re.compile(r"^WARNING:"), "yellow"),
    (re.compile(r"^=+ "), "bold cyan"),  # '== package' and '=== stage' blocks
    (re.compile(r"^\$ "), "dim"),  # echoed tool commands
    (re.compile(r"^(NEW|UPDATE|FEATURES)(?=\s)"), "cyan"),  # resolve verdicts
    (
        re.compile(r"^(SYSTEM|PACKAGED|WORKSPACE)(?=\s)"),
        "cyan",
    ),  # where a workspace crate comes from
    (re.compile(r"^(DROP|KEEP|OPTIONAL)(?=\s)"), "yellow"),  # the vendor audit
    (re.compile(r"^\s*(ok|root)(?=\s|$)"), "green"),
    (re.compile(r"^\s*(MISSING|FAILED)(?=\s|$)"), "bold red"),
    (re.compile(r"^\s*(BUILDING|WAIT|RETRY|BLOCKED|absent|WARNING)(?=\s|$)"), "yellow"),
    (re.compile(r"^\s*\[!\]"), "bold red"),  # unexplained review issues
    (re.compile(r"^\s*\[~\]"), "dim yellow"),  # expected review issues
    (re.compile(r"^(summary:|next:|stage \d+:)"), "bold"),
]


def tui_line_style(line: str) -> str:
    """The color of an output line, by the diagnostic prefix it starts with."""
    for pattern, style in _TUI_LINE_STYLES:
        if pattern.search(line):
            return style
    return ""


def crates_text(crates: list[str], limit: int = 3) -> str:
    """A package selection in a line: the first few names, then how many more."""
    if len(crates) <= limit:
        return " ".join(crates)
    return " ".join(crates[:limit]) + f" and {len(crates) - limit} more"


# Textual shrinks a container whose height is 'auto' inside a scrolling form to
# whatever is left, so every row a form mounts states its height (an Input with
# its border is three rows).
FORM_ROW_HEIGHT = 3


def make_tui_app() -> type:
    """The Textual app class.  Imports textual lazily, so only 'tui' needs it."""
    from .tui_screens import RustDepsTUI

    return RustDepsTUI


def cmd_tui(args) -> None:
    try:
        app = make_tui_app()
    except ImportError:
        util.die("rust-deps tui needs python3-textual: dnf install python3-textual")
    app(args.root).run()
