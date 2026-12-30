#!/usr/bin/env python3
"""What a shell_lint finding IS, and how one shellcheck output line becomes one.

Private to ``shell_lint`` -- in its private ``src/`` dir, so nothing outside
this tool folder may import it. The name is prefixed rather than a bare ``findings.py``
because every ``src/`` in this family goes on ``sys.path`` as a DIRECTORY: two tools each
shipping a generic module name would collide in any process importing both, and the loser
would be shadowed silently.

The record sits here rather than with any single producer because multiple layers build
it: shellcheck's output is parsed into it, and this tool's own sourced-script and
bare-mktemp checks construct it directly. A record owned by one producer would leave the
others importing across feature boundaries.

Entry point assumptions
-----------------------
Pure: no filesystem access, no subprocess, no stream writes. Reached through the
``sys.path`` insert in ``shell_lint``, which resolves this directory from its own location.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


# Linear head matcher after parse_shellcheck_line strips the trailing " [SC<digits>]"
# from the right, eliminating catastrophic backtracking over whitespace runs.
# The non-greedy path group keeps Windows drive-letter paths (C:\...) intact.
_GCC_HEAD_RE = re.compile(
    r"^(?P<path>.*?):(?P<line>[0-9]{1,9}):(?P<column>[0-9]{1,9}):\s+"
    r"(?P<severity>\w+):\s+(?P<message>.*)$"
)


@dataclass(frozen=True)
class Finding:
    """One shellcheck finding against a real script file."""

    path: str
    line: int
    column: int
    severity: str
    code: str
    message: str


def parse_shellcheck_line(line: str) -> Finding | None:
    """Parse one gcc-format shellcheck line into a Finding, or None if it is not one."""
    stripped = line.rstrip()
    if not stripped.endswith("]"):
        return None
    bracket = stripped.rfind("[")
    if bracket <= 0:
        return None
    code = stripped[bracket + 1 : -1]
    if not (
        code.startswith("SC")
        and len(code) > 2
        and code[2:].isascii()
        and code[2:].isdigit()
    ):
        return None
    prefix = stripped[:bracket]
    if not prefix[-1].isspace():
        return None
    match = _GCC_HEAD_RE.match(prefix.rstrip())
    if match is None:
        return None
    return Finding(
        path=match["path"],
        line=int(match["line"]),
        column=int(match["column"]),
        severity=match["severity"],
        code=code,
        message=match["message"],
    )
