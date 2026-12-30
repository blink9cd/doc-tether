#!/usr/bin/env python3
"""The argument parser ``shellcheck_md`` builds its CLI on: every message safe for a terminal.

Private to ``shellcheck_md``: it lives in that folder's ``src/``, and nothing outside this
tool folder may import it. The name is specific rather than a bare ``parser.py`` for the
reason ``fence_findings`` gives: a tool's ``src/`` goes on ``sys.path`` as a
directory, so a generic module name would collide in a process importing two tools.

argparse quotes the command line in its usage and error text ("unrecognized arguments: ..."),
and a staged file name is command-line text this tool did not write. The shared
``stdio_utf8.EscapingArgumentParser`` escapes only what UTF-8 cannot encode; an escape
sequence or a direction override passes it unchanged and would drive the terminal or CI log
it lands in. So each line also goes through ``stdio_utf8.spell_unsafe``.

Entry point assumptions
-----------------------
Reached through the ``sys.path`` insert in ``shellcheck_md``, which also puts ``stdio_utf8``
on the path. Defines a class only; writes nothing until argparse prints a message.
"""

from __future__ import annotations

import argparse
import math
from typing import Protocol

import stdio_utf8

CLI_EPILOG = (
    "Prerequisite: a shellcheck executable. Without --shellcheck, the one installed beside "
    "this Python (where the shellcheck-py package puts it) is used if present, else "
    "shellcheck on PATH. Give either --root, to lint every Markdown file found under it, "
    "or --files, to lint the files named; not both. --files must be last: every argument "
    "after it is a file name, never an option, so a pre-commit hook ends its command "
    "with --files and the staged files it appends are the ones linted. Each Markdown "
    "file's nearest .shellcheckrc (or shellcheckrc) is copied beside the scripts lifted "
    "from it, where shellcheck finds it; SHELLCHECK_OPTS still applies, and one that changes the output format is a "
    "could-not-run, never a clean result. "
    "The extracted scripts are split across as many shellcheck calls as the "
    "command-line ceiling requires, and --timeout-seconds bounds each of them, so "
    "a split run can take a multiple of it; exceeding it is the same "
    "could-not-run (exit 2) as a missing executable, never a clean result. "
    "Each block also gets shell_lint's SL004 check (a mktemp given no template). "
    "Exit codes: 0 = clean; 1 = findings reported; 2 = untrusted "
    "gate config (config/gates/shellcheck_md.toml, .gates.toml [shellcheck_md], "
    "or legacy pyproject.toml [tool.shellcheck_md] malformed or unreadable), a "
    "--files entry that is not a file, a Markdown file that cannot be read as UTF-8, "
    "a temporary script that cannot be written, or shellcheck could not be run or reached no verdict (missing, unable to start, "
    "over a time or memory bound, or an exit status of 2 or more; the findings already reported are "
    "printed first)."
)


def positive_timeout(value: str) -> float:
    """Parse *value* as a finite positive float for ``--timeout-seconds``."""
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {value!r}") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return parsed


class MessageSink(Protocol):
    """Where argparse writes a message: anything with a text ``write``.

    The same shape the base parser accepts, restated because its own name is private; a
    narrower type here would break the override's substitutability.
    """

    def write(self, text: str, /) -> object:
        """Write *text*; argparse ignores the result."""


class TerminalSafeParser(stdio_utf8.EscapingArgumentParser):
    """The escaping parser, with each line of its messages spelled safe for a terminal.

    argparse's own line breaks stay real, so a usage block keeps its shape: the same
    treatment ``shellcheck_md`` gives the messages it writes itself.
    """

    def _print_message(self, message: str, file: MessageSink | None = None) -> None:
        """Spell each line of *message* safe, then write it as the base class would."""
        lines = message.split("\n")
        super()._print_message(
            "\n".join(stdio_utf8.spell_unsafe(line) for line in lines), file
        )
