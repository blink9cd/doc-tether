#!/usr/bin/env python3
"""How this tool addresses shellcheck: the argv it builds, its split, and a refused launch.

Private to ``shell_lint`` (see ``shell_findings`` for why the name is prefixed).

One concern, stated as a question: what exactly goes on the command line, how is that line
kept inside what the OS will accept, and what is said when the OS refuses it anyway? The
three belong together because the third is a consequence of getting the first two wrong --
an over-long argv is reported by Windows as ``WinError 206``, which CPython raises as
``FileNotFoundError``, the same class and the same ``errno`` as a genuinely absent
executable. A handler that cannot tell them apart sends its reader to reinstall a backend
that is present and working.

What is NOT here is the measuring and the splitting themselves: those are ``argv_budget``'s,
shared with every other gate in this family, so the ceilings are derived per run from what is
actually being launched rather than hardcoded per tool. What stays here is the part that is
shellcheck's alone -- which flag heads the line, how a path is rendered on it, and what a
refused launch means.

Entry point assumptions
-----------------------
Pure: no filesystem access, no subprocess, no stream writes. Reached through the
``sys.path`` insert in ``shell_lint``, and reaches ``argv_budget`` through the insert below.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

# argv_budget is a sibling TOOL, one level above this tool's folder, so it needs an insert of
# its own -- the parent's bootstrap reaches this src/ dir, not the sibling libraries. Resolved
# from this file's own location so the module survives the tree being moved.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "argv_budget"))

import argv_budget  # noqa: E402 - import follows the sys.path bootstrap above

# shellcheck's machine-readable output format, and the whole of this tool's argv head --
# named once so the width charged to each batch is measured from the same list that is
# actually sent (see build_shellcheck_args).
GCC_FORMAT_FLAG = "--format=gcc"

# Windows' ERROR_FILENAME_EXCED_RANGE: what CreateProcess returns when the command line is
# too long. CPython raises it as FileNotFoundError -- the SAME class, and the same errno 2,
# as a genuinely absent executable -- so `winerror` is the only thing that separates them,
# and reporting the wrong one sends a reader after a PATH problem that does not exist.
WINERROR_COMMAND_LINE_TOO_LONG = 206


def build_shellcheck_args(shellcheck: str, paths: Sequence[Path]) -> list[str]:
    """The exact argv one shellcheck invocation receives.

    One owner for the command line, because it is both SENT and MEASURED: the splitter sizes
    each batch against this function's output with no paths, so a flag added here is charged
    to every batch automatically instead of quietly eating into the budget.
    """
    return [shellcheck, GCC_FORMAT_FLAG, *(str(p) for p in paths)]


def chunk_shell_paths(
    paths: Sequence[Path],
    *,
    shellcheck: str,
    limit: int,
    headroom: int = argv_budget.DEFAULT_HEADROOM,
) -> list[list[Path]]:
    """Split *paths* into batches whose rendered shellcheck argv stays under *limit*.

    The shellcheck-specific half of the split, and the only half that belongs here: this
    tool's own argv head, measured from :func:`build_shellcheck_args` so it matches what is
    emitted. The measuring, the splitting, and the never-drop-a-path rule are
    ``argv_budget``'s -- see ``argv_budget.md``.

    Paths are rendered bare (``str``), which is ``batch_paths``' default: shellcheck takes a
    plain filename, unlike markdownlint-cli2's ``:``-prefixed literal form.
    """
    return argv_budget.batch_paths(
        paths,
        prefix_chars=argv_budget.rendered_length(build_shellcheck_args(shellcheck, ())),
        limit=limit,
        headroom=headroom,
    )


def could_not_run_message(exc: FileNotFoundError, shellcheck: str) -> str:
    """The exit-2 diagnostic for a shellcheck invocation that never started.

    Two unrelated faults arrive here as the same exception class carrying the same ``errno``:
    the executable is absent (``winerror`` 2), or the command line was too long for the OS to
    accept (``winerror`` 206). Only the latter attribute separates them, and calling an
    overflow "not found on PATH" is the expensive way to be wrong -- it sends a reader to
    reinstall a backend that is present and working, which is exactly what this tool did
    before the batching above it existed.

    ``getattr`` rather than ``exc.winerror``: the attribute exists only on Windows, and on a
    POSIX host the overflow this names cannot arise -- ``ARG_MAX`` is far larger, and the
    kernel reports ``E2BIG`` rather than through this channel.
    """
    if getattr(exc, "winerror", None) == WINERROR_COMMAND_LINE_TOO_LONG:
        return (
            f"ERROR: shellcheck executable {shellcheck!r} could not be started: the "
            f"command line was too long (WinError {WINERROR_COMMAND_LINE_TOO_LONG}). The "
            "executable is present -- the argv carrying the discovered scripts exceeded "
            "the OS ceiling despite the per-batch split, so report this rather than "
            "reinstalling shellcheck"
        )
    return (
        f"ERROR: could not run shellcheck executable {shellcheck!r} "
        "(not found on PATH or at that path)"
    )
