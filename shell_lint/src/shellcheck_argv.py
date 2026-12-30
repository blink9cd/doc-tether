#!/usr/bin/env python3
"""How this tool addresses shellcheck: the argv it builds, and what a call that failed means.

Private to ``shell_lint`` (see ``shell_findings`` for why the name is prefixed).

One concern, stated as a question: what exactly goes on the command line, and what is said
when the call reaches no verdict? The refused launch is the case worth care: an over-long
argv is reported by Windows as ``WinError 206``, which CPython raises as
``FileNotFoundError``, the same class and the same ``errno`` as a genuinely absent
executable. A handler that cannot tell them apart sends its reader to reinstall a backend
that is present and working.

Entry point assumptions
-----------------------
Pure: no filesystem access, no subprocess, no stream writes. Reached through the
``sys.path`` insert in ``shell_lint``, and reaches ``argv_budget`` through the insert below.
"""

from __future__ import annotations

import argparse
import math
import os
import posixpath
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath

# argv_budget is a sibling TOOL, one level above this tool's folder, so it needs an insert of
# its own -- the parent's bootstrap reaches this src/ dir, not the sibling libraries. Resolved
# from this file's own location so the module survives the tree being moved.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "argv_budget"))

import argv_budget  # noqa: E402 - import follows the sys.path bootstrap above

# shellcheck's machine-readable output format.
GCC_FORMAT_FLAG = "--format=gcc"

# Read every file a script sources. By default shellcheck reads one only when it is also
# named on the command line, so what a script reports would depend on its neighbors there.
FOLLOW_SOURCES_FLAG = "--external-sources"

# Windows' ERROR_FILENAME_EXCED_RANGE: what CreateProcess returns when the command line is
# too long. CPython raises it as FileNotFoundError (the same class, and the same errno 2,
# as a genuinely absent executable), so `winerror` is the only thing that separates them,
# and reporting the wrong one sends a reader after a PATH problem that does not exist.
WINERROR_COMMAND_LINE_TOO_LONG = 206

# Per-invocation memory bound for native shellcheck on platforms where bounded_run can
# enforce a process-tree limit (2 GiB matches shellcheck_md).
MEMORY_LIMIT_BYTES = 2 << 30
_WATCHED_PLATFORMS = frozenset({"darwin", "linux", "win32"})

# Maximum trailing lines of shellcheck output quoted in a could-not-run diagnostic.
OUTPUT_TAIL_LINES = 20

# shellcheck's documented exit statuses (0 clean, 1 findings, 2 partial).
_STATUS_CLEAN = 0
_STATUS_FINDINGS = 1
_STATUS_PARTIAL = 2
_STATUS_MEANINGS = {3: "bad syntax or options", 4: "an unknown output format"}

# Metacharacters cmd.exe interprets even inside double quotes or bare tokens.
_CMD_METACHARS = frozenset('&^%!()<>|"\r\n')
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"

CLI_EPILOG = (
    "Prerequisite: a shellcheck executable must be reachable, on PATH "
    "or passed via --shellcheck (a name or a full path); if it cannot be "
    "run the tool exits 2 rather than reporting a false-clean. "
    "Each script gets a shellcheck call of its own, which also reads the files "
    "it sources, and --timeout-seconds bounds each call, so a run over many "
    "scripts may take a multiple of it. Exceeding the bound is the same "
    "could-not-run (exit 2), never a clean result. "
    "Beyond shellcheck, a file carrying a '# sourced-script' marker also gets "
    "the sourced-script safety checks (SL001 exit / SL002 set -<options> / "
    "SL003 no executed-vs-sourced guard), because such a script runs in the "
    "operator's own interactive shell; an unmarked file is not examined by "
    "them, so a marker-free tree self-skips clean. "
    "Every script also gets SL004: a mktemp given no template, which macOS "
    "places outside TMPDIR; '# shell_lint: ignore[SL004] <why>' on the same "
    "line suppresses one, and a directive with no reason suppresses nothing. "
    "Exit codes: 0 = clean; 1 = findings reported; 2 = usage error "
    "(missing, non-existent, or invalid --path / --exclude, or an untrusted "
    "gate config) or shellcheck could not be run (missing, outlasted "
    "--timeout-seconds, exceeded the 2 GiB memory limit, or "
    "CouldNotRun such as SHELLCHECK_OPTS set, status/output disagreement, "
    "or cmd.exe metacharacters with a .cmd/.bat shim)."
)


class CouldNotRun(Exception):
    """shellcheck ran but reached no verdict this tool can trust (exit-2 condition)."""


def positive_finite_float(raw: str) -> float:
    """Argparse type helper accepting only positive, finite numbers."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid positive finite number: {raw!r}"
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(
            f"--timeout-seconds must be a positive finite number, got {raw!r}"
        )
    return value


def _is_explicit_path(executable: str, *, platform: str | None = None) -> bool:
    """True when *executable* is absolute, has a separator, or carries a Windows drive."""
    if os.path.isabs(executable) or os.sep in executable:
        return True
    if os.altsep is not None and os.altsep in executable:
        return True
    active_platform = sys.platform if platform is None else platform
    return active_platform == "win32" and bool(PureWindowsPath(executable).drive)


def resolve_shellcheck(executable: str, *, platform: str | None = None) -> str:
    """Resolve bare *executable* on PATH once, excluding Windows CWD matches.

    An explicit path (absolute, containing a separator, or drive-prefixed on Windows) is
    returned unchanged. When a bare name cannot be resolved, returns *executable*
    unchanged so callers can preserve no-op paths or raise ``FileNotFoundError`` before
    spawning.
    """
    active_platform = sys.platform if platform is None else platform
    if _is_explicit_path(executable, platform=active_platform):
        return executable
    if active_platform != "win32":
        return shutil.which(executable) or executable
    pathext = [
        ext
        for ext in os.environ.get("PATHEXT", _DEFAULT_PATHEXT).split(os.pathsep)
        if ext
    ]
    has_ext = Path(executable).suffix.lower() in {ext.lower() for ext in pathext}
    candidates = [executable] if has_ext else [executable + ext for ext in pathext]
    for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        is_abs = PureWindowsPath(entry).is_absolute() or (
            os.name != "nt" and posixpath.isabs(entry)
        )
        if not entry or not is_abs:
            continue
        for candidate in candidates:
            full = os.path.join(entry, candidate)
            if os.path.isfile(full):
                return full
    return executable


def require_resolved_shellcheck(executable: str, *, platform: str | None = None) -> str:
    """Resolve *executable* and refuse unresolved bare names on Windows before spawning.

    On Windows, ``CreateProcessW`` searches the current working directory for a bare
    executable name not found on ``PATH``. Raising ``FileNotFoundError`` here prevents
    spawning an untrusted binary from the scanned directory while preserving
    :func:`resolve_shellcheck`'s non-throwing contract when nothing is spawned.
    """
    active_platform = sys.platform if platform is None else platform
    resolved = resolve_shellcheck(executable, platform=active_platform)
    if active_platform == "win32" and not _is_explicit_path(
        resolved, platform=active_platform
    ):
        raise FileNotFoundError(executable)
    return resolved


def is_cmd_invoked_executable(executable: str, *, comspec: str | None = None) -> bool:
    """True when *executable* is a ``.cmd``/``.bat`` shim, ``cmd.exe``, or ``%COMSPEC%``."""
    return argv_budget.is_cmd_invoked(executable, comspec=comspec)


def reject_cmd_shim_metachars(
    shellcheck: str,
    paths: Sequence[Path],
    *,
    comspec: str | None = None,
) -> None:
    """Raise :class:`CouldNotRun` if a cmd.exe-parsed executable would receive cmd metachars."""
    if not is_cmd_invoked_executable(shellcheck, comspec=comspec):
        return
    if any(char in _CMD_METACHARS for char in shellcheck):
        raise CouldNotRun(
            f"refusing to invoke cmd.exe-parsed executable {shellcheck!r} "
            "containing cmd.exe metacharacters"
        )
    for path in paths:
        if any(char in _CMD_METACHARS for char in str(path)):
            raise CouldNotRun(
                f"refusing to invoke cmd.exe-parsed executable {shellcheck!r} with a "
                "path containing cmd.exe metacharacters"
            )


def combine_output(stdout: str, stderr: str) -> str:
    """Join *stdout* and *stderr* without welding their boundary lines together."""
    if stdout and stderr and not stdout.endswith("\n"):
        return f"{stdout}\n{stderr}"
    return stdout + stderr


def absolute_executable(executable: str) -> str:
    """*executable* spelled so that the child's working directory cannot change what it names.

    The call runs in the script's folder, and a relative path would be looked up from there.
    A bare name is left to PATH.
    """
    return os.path.abspath(executable) if _is_explicit_path(executable) else executable


def memory_limit_for(platform: str) -> int | None:
    """Return the memory bound for *platform*, or None where none can be enforced."""
    return MEMORY_LIMIT_BYTES if platform in _WATCHED_PLATFORMS else None


def memory_message(path: Path, limit: int, *, watched: bool) -> str:
    """Say that shellcheck on *path* was killed over its memory bound of *limit* bytes.

    *watched* is False when the bound could not be measured, True when it was passed. The
    message points at the sourced files because they, not the script's own size, set the cost.
    """
    cause = (
        f"passed its memory bound of {limit} bytes"
        if watched
        else f"could not be watched against its memory bound of {limit} bytes"
    )
    return (
        f"shellcheck on {path}, with the files it sources, {cause} and was killed; "
        "it reached no verdict, so this is a could-not-run"
    )


def vanished_folder_message(folder: Path) -> str:
    """Say that a call could not start because the script's *folder*, where it runs, is gone."""
    return (
        f"the folder {folder} vanished during the run, so shellcheck could not be started "
        "in it; it reached no verdict, so this is a could-not-run"
    )


def build_shellcheck_args(shellcheck: str, paths: Sequence[Path]) -> list[str]:
    """The exact argv one shellcheck invocation receives.

    ``--`` ends option parsing so filenames starting with ``-`` are never read as flags,
    and cmd.exe metacharacters are refused when invoking a ``.cmd``/``.bat`` shim,
    ``cmd.exe``, or ``%COMSPEC%``.
    """
    reject_cmd_shim_metachars(shellcheck, paths)
    head = [shellcheck, GCC_FORMAT_FLAG, FOLLOW_SOURCES_FLAG, "--"]
    return [*head, *(str(p) for p in paths)]


def could_not_run_message(exc: FileNotFoundError, shellcheck: str) -> str:
    """The exit-2 diagnostic for a shellcheck invocation that never started.

    Two unrelated faults arrive here as the same exception class carrying the same ``errno``:
    the executable is absent (``winerror`` 2), or the command line was too long for the OS to
    accept (``winerror`` 206). Only the latter attribute separates them, and calling an
    overflow "not found on PATH" is the expensive way to be wrong: it sends a reader to
    reinstall a backend that is present and working.

    ``getattr`` rather than ``exc.winerror``: the attribute exists only on Windows, and on a
    POSIX host the overflow this names cannot arise: ``ARG_MAX`` is far larger, and the
    kernel reports ``E2BIG`` rather than through this channel.
    """
    if getattr(exc, "winerror", None) == WINERROR_COMMAND_LINE_TOO_LONG:
        return (
            f"ERROR: shellcheck executable {shellcheck!r} could not be started: the "
            f"command line was too long (WinError {WINERROR_COMMAND_LINE_TOO_LONG}). The "
            "executable is present; the argv carrying the script's path exceeded the "
            "OS ceiling, so shorten the path rather than reinstalling shellcheck"
        )
    return (
        f"ERROR: could not run shellcheck executable {shellcheck!r} "
        "(not found on PATH or at that path)"
    )


def output_tail(output: str) -> str:
    """Return the last :data:`OUTPUT_TAIL_LINES` lines of *output* for diagnostics."""
    stripped = output.strip().replace("\r\n", "\n")
    return "\n".join(stripped.split("\n")[-OUTPUT_TAIL_LINES:]) or "(no output)"


def _status_name(returncode: int) -> str:
    """Format *returncode* as a signal name or an exit status with its meaning."""
    if returncode < 0:
        return f"was killed by signal {-returncode}"
    meaning = _STATUS_MEANINGS.get(returncode, "an undocumented status")
    return f"exited {returncode} ({meaning})"


def judge_batch(returncode: int, output: str, findings_count: int) -> None:
    """Validate one call's exit status against its parsed gcc-format finding count.

    Raises :class:`CouldNotRun` when the status and output disagree, when status 0 carries
    non-empty unparsed output (such as a version banner or a wrapper emitting non-gcc
    output), or when shellcheck exits with status 2 (partial) or 3+ (error) or a signal.
    """
    if returncode == _STATUS_CLEAN:
        if findings_count > 0:
            raise CouldNotRun(
                "shellcheck exited 0 (clean), yet reported "
                f"{findings_count} finding(s); a status and output that disagree is no "
                "verdict. Output tail:\n" + output_tail(output)
            )
        if output.strip():
            raise CouldNotRun(
                "shellcheck exited 0 (clean), yet emitted unexpected output that did not "
                "parse as gcc-format findings. Is a wrapper or non-standard shellcheck "
                "binary changing the output format? Output tail:\n"
                + output_tail(output)
            )
        return
    if returncode == _STATUS_FINDINGS:
        if findings_count > 0:
            return
        raise CouldNotRun(
            "shellcheck exited 1, which means it found something, but none of its output "
            "parsed as a gcc-format finding. Is a wrapper or non-standard shellcheck "
            "binary changing the output format? Output tail:\n" + output_tail(output)
        )
    if returncode == _STATUS_PARTIAL:
        raise CouldNotRun(
            "shellcheck exited 2 (some files could not be processed), so the run is "
            "incomplete. Output tail:\n" + output_tail(output)
        )
    raise CouldNotRun(
        f"shellcheck {_status_name(returncode)} without a verdict. Output tail:\n"
        + output_tail(output)
    )
