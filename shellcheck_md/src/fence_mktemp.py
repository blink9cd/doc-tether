#!/usr/bin/env python3
"""SL004, a ``mktemp`` given no template, run over each fenced shell block.

Private to ``shellcheck_md``. The detector is ``shell_lint``'s, reached through its public
module rather than copied, so a script and a Markdown recipe are judged by one rule. What
is this tool's own is only the mapping: a body line of a block becomes a Markdown line and
column, by the same remap shellcheck's findings take.

The rule matters most here: most of the tree's bare ``mktemp`` calls sit in Markdown
recipes that a session runs by hand, where a scripts-only rule would never look.

Entry point assumptions
-----------------------
Pure: no filesystem access, no subprocess, no stream writes. ``shell_lint`` and this
directory are both put on ``sys.path`` by ``shellcheck_md`` relative to its own file.
"""

from __future__ import annotations

from collections.abc import Sequence

import shell_lint  # a sibling tool folder, on sys.path by shellcheck_md's bootstrap
from fence_findings import (  # a sibling in this same src/ dir
    Finding,
    ShellBlock,
    remap_column,
    remap_line,
)

# The detector numbers a block's body from 1, while the generated script's line 1 is the
# synthesized shebang; this is the offset between the two, so the remap that serves
# shellcheck's findings serves these unchanged.
_SHEBANG_LINES = 1

# The detector reports a line, not a column, so each finding points at the line's start.
_FIRST_COLUMN = 1


def bare_mktemp_findings(blocks: Sequence[ShellBlock]) -> list[Finding]:
    """SL004 findings for every block, at their Markdown line and column."""
    findings: list[Finding] = []
    for block in blocks:
        for body_line, message in shell_lint.find_bare_mktemp(block.body):
            script_line = body_line + _SHEBANG_LINES
            findings.append(
                Finding(
                    source=block.source,
                    line=remap_line(block, script_line),
                    column=remap_column(block, script_line, _FIRST_COLUMN),
                    severity=shell_lint.MKTEMP_SEVERITY,
                    code=shell_lint.CHECK_BARE_MKTEMP,
                    message=message,
                )
            )
    return findings
