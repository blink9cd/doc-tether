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

import os
import posixpath
import shutil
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

# Executables that hand their command line to cmd.exe on Windows, and the metacharacters
# cmd.exe interprets even inside double quotes or bare tokens.
_CMD_SHIM_SUFFIXES = frozenset({".cmd", ".bat"})
_CMD_EXECUTABLES = frozenset({"cmd", "cmd.exe"})
_CMD_METACHARS = frozenset('&^%!()<>|"\r\n')
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"

CLI_EPILOG = (
    "Prerequisite: a shellcheck executable must be reachable -- on PATH "
    "or passed via --shellcheck (a name or a full path); if it cannot be "
    "run the tool exits 2 rather than reporting a false-clean. "
    "A discovered set too wide for the OS command line is split across several "
    "shellcheck invocations, and --timeout-seconds bounds EACH of them -- so a "
    "split run may take a multiple of it. Exceeding the bound is the same "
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
    "pyproject.toml) or shellcheck could not be run (missing, outlasted "
    "--timeout-seconds, exceeded the 2 GiB memory limit, or "
    "CouldNotRun such as SHELLCHECK_OPTS set, status/output disagreement, "
    "or cmd.exe metacharacters with a .cmd/.bat shim)."
)


class CouldNotRun(Exception):
    """shellcheck ran but reached no verdict this tool can trust (exit-2 condition)."""


def _is_explicit_path(executable: str) -> bool:
    """True when *executable* is absolute or contains a path separator."""
    if os.path.isabs(executable) or os.sep in executable:
        return True
    return os.altsep is not None and os.altsep in executable


def resolve_shellcheck(executable: str, *, platform: str | None = None) -> str:
    """Resolve bare *executable* on PATH once, excluding Windows CWD matches.

    An explicit path (absolute or containing a separator) is returned unchanged. When a
    bare name cannot be resolved, returns *executable* unchanged so spawning it still
    raises ``FileNotFoundError`` for the standard exit-2 diagnostic.
    """
    if _is_explicit_path(executable):
        return executable
    active_platform = sys.platform if platform is None else platform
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
        if not entry or entry == ".":
            continue
        for candidate in candidates:
            full = os.path.join(entry, candidate)
            if os.path.isfile(full):
                return full
    return executable


def _strip_windows_drive(text: str) -> tuple[str, str]:
    """Split a leading ``X:`` drive prefix from *text*, lowercasing the drive."""
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return text[:2].lower(), text[2:]
    return "", text


def _normalize_windows_component(component: str) -> str:
    """Strip NTFS ADS ``:stream`` and Windows trailing dots/spaces; keep ``.`` / ``..``."""
    if component in (".", ".."):
        return component
    return component.split(":", 1)[0].rstrip(" .").lower()


def _normalized_windows_basename(executable: str) -> str:
    """Normalized final filename component of *executable* for Windows cmd-shim checks."""
    cleaned = executable.strip().strip('"').replace("\\", "/").rstrip("/")
    if not cleaned:
        return ""
    if "/" not in cleaned:
        _, cleaned = _strip_windows_drive(cleaned)
    return _normalize_windows_component(cleaned.rsplit("/", 1)[-1])


def _normalized_windows_path(raw: str) -> str:
    """Normalize a Windows executable path for ``%COMSPEC%`` comparison."""
    text = raw.strip().strip('"').replace("\\", "/")
    if text.startswith(("//?/", "//./")):
        text = text[4:]
    prefix, text = _strip_windows_drive(text)
    parts = [
        norm for part in text.split("/") if (norm := _normalize_windows_component(part))
    ]
    joined = "/".join(parts)
    if prefix:
        return f"{prefix}{posixpath.normpath('/' + joined)}"
    return posixpath.normpath(joined)


def is_cmd_invoked_executable(executable: str, *, comspec: str | None = None) -> bool:
    """True when *executable* is a ``.cmd``/``.bat`` shim, ``cmd.exe``, or ``%COMSPEC%``."""
    name = _normalized_windows_basename(executable)
    if not name:
        return False
    if any(name.endswith(suffix) for suffix in _CMD_SHIM_SUFFIXES):
        return True
    if name in _CMD_EXECUTABLES:
        return True
    env_comspec = os.environ.get("COMSPEC", "") if comspec is None else comspec
    if env_comspec:
        norm_comspec = _normalized_windows_path(env_comspec)
        norm_exe = _normalized_windows_path(executable)
        if norm_exe == norm_comspec:
            return True
        if (
            "/" not in executable
            and "\\" not in executable
            and name == _normalized_windows_basename(env_comspec)
        ):
            return True
    return False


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


def memory_limit_for(platform: str) -> int | None:
    """Return the memory bound for *platform*, or None where none can be enforced."""
    return MEMORY_LIMIT_BYTES if platform in _WATCHED_PLATFORMS else None


def build_shellcheck_args(shellcheck: str, paths: Sequence[Path]) -> list[str]:
    """The exact argv one shellcheck invocation receives.

    One owner for the command line, because it is both SENT and MEASURED: the splitter sizes
    each batch against this function's output with no paths, so a flag added here is charged
    to every batch automatically instead of quietly eating into the budget.
    ``--`` ends option parsing so filenames starting with ``-`` are never read as flags,
    and cmd.exe metacharacters are refused when invoking a ``.cmd``/``.bat`` shim,
    ``cmd.exe``, or ``%COMSPEC%``.
    """
    reject_cmd_shim_metachars(shellcheck, paths)
    return [shellcheck, GCC_FORMAT_FLAG, "--", *(str(p) for p in paths)]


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
    """Validate one batch's exit status against its parsed gcc-format finding count.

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
