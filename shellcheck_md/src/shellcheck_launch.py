#!/usr/bin/env python3
"""Start one shellcheck call, bounded in time and in memory.

Private to ``shellcheck_md`` -- it lives in that folder's ``src/``, and nothing outside this
tool folder may import it. The name is specific rather than a bare ``launch.py`` for the
reason ``fence_findings`` gives: a tool's ``src/`` goes on ``sys.path`` as a
directory, so a generic module name would collide in a process importing two tools.

The one place this tool hands text it did not write to a native binary. A fence comes from
whatever Markdown the run was pointed at, and ShellCheck's memory grows with what it parses:
a heredoc of 16,000 lines measured 250 MB resident, roughly linear, so a few hundred
thousand lines in one fence reach several gigabytes. A wall-clock bound alone would let such
a run eat the machine's memory before it expired, so each call also carries a memory bound,
held by ``bounded_run``'s watchdog, which kills the whole process tree on a breach.

Entry point assumptions
-----------------------
Reached through the ``sys.path`` insert in ``shellcheck_md``, which puts ``bounded_run`` and
this tool's other ``src/`` modules on the path first. Starts exactly one process per call.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

import bounded_run
import shell_lint
from shellcheck_invocation import CouldNotRun

# The memory bound on one shellcheck call's process tree, in bytes. A large documentation
# tree (about 2,300 blocks) peaked near 65 MB in one call, so 2 GiB is some
# thirty times that, while a pathological heredoc reaches it at around 130,000 lines.
MEMORY_LIMIT_BYTES = 2 << 30

# The platforms bounded_run can bound a tree's memory on (macOS, Linux, and Windows job
# objects). Elsewhere it refuses memory_limit= outright, before spawning, so asking there
# would fail every run.
_WATCHED_PLATFORMS = frozenset({"darwin", "linux", "win32"})


def memory_limit_for(platform: str) -> int | None:
    """The memory bound a call gets on *platform*, or None where none can be held."""
    return MEMORY_LIMIT_BYTES if platform in _WATCHED_PLATFORMS else None


def run_shellcheck(
    argv: Sequence[str], timeout: float, platform: str = sys.platform
) -> tuple[int, str]:
    """Run *argv* bounded by *timeout* and the memory bound; return (status, output).

    The output is stdout then stderr. A breach of the memory bound, or a watchdog that
    could not read the tree, raises :class:`CouldNotRun`: the call reached no verdict,
    which the caller already reports as exit 2. ``OSError`` (could not start) and
    ``subprocess.TimeoutExpired`` pass through unchanged, as their callers expect.
    """
    try:
        completed = bounded_run.run_bounded(
            list(argv), timeout=timeout, memory_limit=memory_limit_for(platform)
        )
    except bounded_run.MemoryLimitExceeded as exc:
        raise CouldNotRun(
            f"shellcheck passed its memory bound of {exc.limit} bytes and was killed; "
            "a fence too large or too deeply nested to lint reaches no verdict"
        ) from exc
    except bounded_run.MemoryWatchFailed as exc:
        raise CouldNotRun(
            f"shellcheck was killed: its memory bound of {exc.limit} bytes could not be "
            "watched, so the run reached no verdict"
        ) from exc
    return completed.returncode, shell_lint.combine_output(
        completed.stdout, completed.stderr
    )
