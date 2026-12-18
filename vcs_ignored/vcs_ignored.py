#!/usr/bin/env python3
"""Answer "what does the VCS ignore under this target?", for a discovery-based gate.

Why this exists
---------------
A gate that discovers its inputs by walking the tree sees every file on disk,
including everything the VCS is configured to ignore: editor mockups parked beside
real sources, a plugin's own state directory, generated previews. They are ignored
precisely because nobody intends to review them -- and a walking gate reviews them
anyway. The verdicts that produces are all technically correct and all useless: a
length cap tripped by a throwaway mockup, a secret scanner flagging tokens in a local
tool's log. For a PERIODIC report that is noise; for a gate wired to a per-session
trigger it is a block no amount of correct project work can clear.

Walking tools often try to solve this by hand and incompletely, with a hardcoded name
list such as ``.git``, ``node_modules``,
``__pycache__``, ``.mypy_cache``, ``.ruff_cache``, ``.hypothesis``, ``.venv`` -- and
all seven of those are gitignored in the tree it runs on. A name list only knows the
names someone thought of, and it gains a row every time somebody notices a miss. The
authoritative answer already exists; this module asks for it.

Why it asks git rather than parsing .gitignore
----------------------------------------------
Ignore semantics are precedence, negation, nested files and anchoring. git owns them.

Why ``ls-files --others --ignored`` and not ``check-ignore``
------------------------------------------------------------
``check-ignore`` reports a pattern MATCH without regard to tracking, so it would
prune a tracked-and-ignored file -- one git tracks, therefore one that ships,
therefore one a gate must still measure. ``--others`` restricts the answer to
untracked files, making the predicate "untracked AND ignored", which is the one the
callers actually want. ``--directory`` collapses a wholly-ignored directory into a
single entry, so a caller's ``os.walk`` prunes the subtree instead of matching every
file inside it. ``-z`` keeps the stream NUL-delimited and binary: a text-mode pipe
injects a stray CR on Windows, which git then C-quotes, breaking the round-trip.

Why failure is fail-OPEN
------------------------
Every could-not-ask branch returns ``()``. Pruning nothing makes the caller measure
MORE than the policy asks, never less, so a broken or absent git yields a noisy run
rather than a falsely clean one: here the git answer only narrows a candidate set someone
else will check.

Entry point assumptions
-----------------------
Called once per gate run, before the walk, on the target the gate was pointed at. Two
short git invocations; ``--directory`` stops the enumeration at a collapsed tree rather
than descending it. Reads only; writes nothing.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# bounded_run is the shared bounded-capture run seam in a sibling per-tool folder;
# resolve it from this file's own location so the module stays location-independent
# (location-independent). A capturing subprocess.run with a timeout does NOT bound a
# child that spawns its own children -- the kill reaches only the direct child.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bounded_run"))

import bounded_run  # noqa: E402 - import follows the sys.path bootstrap above

#: Wall-clock bound on one git call. Both invocations are near-instant even on a large
#: repository (neither reads the object store), so this is a wedge-detector, not a
#: budget: every blocking call carries its own timeout.
DEFAULT_TIMEOUT_SECONDS = 120.0

#: Synthetic returncode for "the git binary is not there". 127 is the shell's own
#: command-not-found code, so a reader recognizes it.
GIT_ABSENT_CODE = 127
#: Synthetic returncode for "git was there and never finished". 124 is timeout(1)'s.
GIT_TIMEOUT_CODE = 124

# The subprocess seam: (git-args, cwd, timeout) -> (returncode, stdout_bytes). Binary,
# not text, so NUL-delimited output is byte-exact and no newline translation corrupts a
# path. Injected as a fake in tests so the absent / timeout / non-zero branches are
# reachable without breaking a real git.
RunGitFn = Callable[[list[str], Path, float], tuple[int, bytes]]

#: Prefix disabling fsmonitor hooks so untrusted .git/config cannot run commands.
_GIT_SAFE_PREFIX = (
    "git",
    "-c",
    "core.fsmonitor=",
    "-c",
    "core.useBuiltinFSMonitor=false",
)

#: The enumeration. Each flag is load-bearing; see the module docstring. A tuple, not a
#: list: a module-level constant nothing mutates says so in its type.
_LS_FILES_ARGS = (
    "ls-files",
    "--others",
    "--ignored",
    "--exclude-standard",
    "--directory",
    "-z",
)


def run_git(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
    """Run ``git <args>`` in *cwd*; return (returncode, stdout bytes).

    The default seam :func:`ignored_entries` uses, public so a caller wrapping the seam
    (to tell a failure from an empty answer, say) can delegate to the real one.

    Neither failure raises: a missing git binary (or any other OSError) is reported as
    :data:`GIT_ABSENT_CODE` and a git that outran *timeout* as :data:`GIT_TIMEOUT_CODE`.
    Both are non-zero, and every caller treats them alike -- the two constants name the
    cause for whoever reads a failure, they do not change the outcome.
    """
    try:
        proc = bounded_run.run_bounded_bytes(
            [*_GIT_SAFE_PREFIX, *args], timeout=timeout, cwd=cwd
        )
    # Each handler carries its own exclusion rather than the function carrying one: the
    # body above runs for real in every case that drives a real repository, so an edit
    # to it stays measured. Only these two clauses are unreachable with a real git, and
    # the injected seam returns their two codes, which is how the branches are covered.
    except subprocess.TimeoutExpired:  # pragma: no cover - git cannot be made to hang
        return GIT_TIMEOUT_CODE, b""
    except OSError:  # pragma: no cover - git cannot be made absent
        return GIT_ABSENT_CODE, b""
    return proc.returncode, proc.stdout


def _toplevel(start: Path, *, run_git: RunGitFn, timeout: float) -> Path | None:
    """The work tree containing *start*, or None when there is no repository.

    ``rev-parse --show-toplevel`` is git's own answer to "what counts as a work tree",
    which is not a question worth re-deciding here. An exit-0 that prints nothing is
    treated as None too: an empty answer is not one to build a prune list on.
    """
    code, out = run_git(["rev-parse", "--show-toplevel"], start, timeout)
    if code != 0:
        return None
    top = out.decode("utf-8", "surrogateescape").strip()
    return Path(top) if top else None


def _enumerate(
    top: Path, *, run_git: RunGitFn, timeout: float
) -> tuple[Path, ...] | None:
    """Every ignored entry in the work tree *top*, or None when git could not say.

    Run from the toplevel rather than from the caller's target, because the answer has
    to include entries that are ANCESTORS of the target -- that is what tells
    :func:`ignored_entries` the target itself sits in ignored territory.
    """
    code, out = run_git([*_LS_FILES_ARGS], top, timeout)
    if code != 0:
        return None
    # git terminates the stream with a trailing NUL, which splits into an empty tail;
    # the truth test drops it. A directory entry arrives with a trailing slash, which
    # pathlib normalizes away, so "junk/" and "junk" are the same Path.
    named = (
        top / entry.decode("utf-8", "surrogateescape")
        for entry in out.split(b"\x00")
        if entry
    )
    # An ignored SYMLINK is dropped before anything is resolved. Resolving it yields its
    # target, so an ignored link `latest -> pkg` would come back as tracked `pkg/` and
    # every caller would prune shipping source: a false clean. Dropped, the link is only
    # not pruned, which costs noise at worst (vcs_ignored.md, "Ignored symlinks").
    return tuple(path.resolve() for path in named if not path.is_symlink())


def ignored_entries(
    target: Path,
    *,
    run_git: RunGitFn = run_git,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[Path, ...]:
    """Absolute paths of the VCS-ignored entries at or under *target*.

    Suitable for unioning straight into a gate's existing exclude list: each entry is
    resolved and absolute, and a wholly-ignored directory appears once rather than as
    its contents. An ignored symlink is left out, since resolving it would name its
    target, which may be tracked source.

    Returns an EMPTY tuple -- never raises -- when git is absent, times out, errors, or
    *target* is outside any work tree. Also empty when *target* is itself ignored or
    sits under something ignored: pointing a gate at ignored output is a deliberate act
    (verifying a staged kit under an ignored ``dist/`` is the case that matters), and
    pruning every candidate there would report a clean gate over nothing.

    *run_git* and *timeout* are the injected seam and its bound; callers use the
    defaults.
    """
    start = target if target.is_dir() else target.parent
    top = _toplevel(start, run_git=run_git, timeout=timeout)
    if top is None:
        return ()
    entries = _enumerate(top, run_git=run_git, timeout=timeout)
    if entries is None:
        return ()
    resolved = target.resolve()
    ancestors = set(resolved.parents)
    for entry in entries:
        if entry == resolved or entry in ancestors:
            return ()
    return tuple(entry for entry in entries if resolved in entry.parents)
