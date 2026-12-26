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


# shellcheck gcc-format line: "path:line:col: severity: message [SCxxxx]".
# The non-greedy path group keeps Windows drive-letter paths (C:\...) intact.
_GCC_RE = re.compile(
    r"^(?P<path>.*?):(?P<line>\d+):(?P<column>\d+):\s+"
    r"(?P<severity>\w+):\s+(?P<message>.*?)\s+\[(?P<code>SC\d+)\]\s*$"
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
    match = _GCC_RE.match(line)
    if match is None:
        return None
    return Finding(
        path=match["path"],
        line=int(match["line"]),
        column=int(match["column"]),
        severity=match["severity"],
        code=match["code"],
        message=match["message"],
    )
