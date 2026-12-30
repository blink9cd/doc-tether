#!/usr/bin/env python3
"""Lint standalone shell scripts: shellcheck, plus sourced-script safety checks.

Point this at a file or a directory (``--path``). For a directory it discovers
shell scripts -- ``*.sh`` / ``*.bash`` by suffix, plus extensionless files whose
first line is a shell shebang -- and reports each finding as
``path:line:col: severity: message [CODE]``. Exit status gates a build: 0 clean,
1 findings, 2 usage error or shellcheck not runnable. Read-only: it never writes
or mutates files (a CRLF line ending shows up as shellcheck's own SC1017, not
something this tool fixes or hides).

There are three finding sources:

* **shellcheck** (``SCxxxx``) -- ``shellcheck --format=gcc`` over each discovered
  script in a call of its own, following the files it sources.
* **sourced-script safety** (``SL001``-``SL003``) -- this tool's own checks, for a
  script that must be ``source``d rather than executed and therefore runs IN the
  operator's interactive shell. They apply only to a file carrying an explicit
  ``# sourced-script`` marker, so a marker-free tree is a clean self-skip.
* **bare mktemp** (``SL004``) -- every discovered script: a ``mktemp`` given no
  template, which macOS runs in the system temp folder whatever ``TMPDIR`` says.
  ``shellcheck_md`` runs the same detector over fenced shell blocks.

The entry point assumes a ``shellcheck`` executable is reachable, on PATH or via
``--shellcheck``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

# stdio_utf8 is the shared stream-policy library in a sibling per-tool folder; resolve it
# from this file's own location so the tool stays location-independent.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "stdio_utf8"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "help_formatter"))

import help_formatter  # noqa: E402 - import follows the sys.path bootstrap above
import stdio_utf8  # noqa: E402 - import follows the sys.path bootstrap above

# bounded_run is the shared bounded-capture run seam, resolved the same way: a
# capturing subprocess.run with a timeout does NOT bound a child that spawns its own
# children, because the kill reaches only the direct child.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bounded_run"))

import bounded_run  # noqa: E402 - import follows the sys.path bootstrap above

# nothing_examined is the shared library owning the one wording for "the exclude set
# pruned every candidate, so this result verifies nothing" -- resolved from this file's
# own location like stdio_utf8 above.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "nothing_examined"))
# pyproject_config owns the one nearest-pyproject [tool.<name>] read -- the walk, the
# parse, the stop-the-gate rule for config that cannot be trusted, and what a resolved
# entry means (a subtree). Same sibling resolution again.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pyproject_config"))
# vcs_ignored owns the one question "what does the VCS ignore at or under this target?",
# answered by asking git rather than parsing .gitignore. Same sibling resolution again.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "vcs_ignored"))

import nothing_examined  # noqa: E402 - import follows the sys.path bootstrap above
import pyproject_config  # noqa: E402 - import follows the sys.path bootstrap above
import vcs_ignored  # noqa: E402 - import follows the sys.path bootstrap above

# This tool's OWN private modules, in its private src/ dir -- resolved from
# this file's location for the same reason as the siblings above, one level DOWN instead of
# up. Between them they hold what a finding is, which files are subjects, the sourced-script
# checks, and the SL004 bare-mktemp detector shellcheck_md also runs. What stays here is the
# rest -- config, the capped read, the run seam, and the CLI.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

import mktemp_check  # noqa: E402 - import follows the sys.path bootstrap above
import shell_discovery  # noqa: E402 - import follows the sys.path bootstrap above
import shell_findings  # noqa: E402 - import follows the sys.path bootstrap above
import shellcheck_argv  # noqa: E402 - import follows the sys.path bootstrap above
import sourced_script_checks  # noqa: E402 - import follows the sys.path bootstrap above

# Every src/ layer is re-exported so this module stays the whole public surface: callers
# and tests import shell_lint, never its private src/ modules.
Finding = shell_findings.Finding
parse_shellcheck_line = shell_findings.parse_shellcheck_line

SHELL_INTERPRETERS = shell_discovery.SHELL_INTERPRETERS
SHEBANG_PREFIX = shell_discovery.SHEBANG_PREFIX
ENV_INTERP = shell_discovery.ENV_INTERP
SHELL_SUFFIXES = shell_discovery.SHELL_SUFFIXES
SHEBANG_SNIFF_BYTES = shell_discovery.SHEBANG_SNIFF_BYTES
is_shell_shebang = shell_discovery.is_shell_shebang
has_shell_suffix = shell_discovery.has_shell_suffix
read_first_line = shell_discovery.read_first_line
iter_shell_files = shell_discovery.iter_shell_files
discover_files = shell_discovery.discover_files

SOURCED_MARKER = sourced_script_checks.SOURCED_MARKER
SOURCED_SEVERITY = sourced_script_checks.SOURCED_SEVERITY
CHECK_EXIT = sourced_script_checks.CHECK_EXIT
CHECK_SET_OPTIONS = sourced_script_checks.CHECK_SET_OPTIONS
CHECK_NO_GUARD = sourced_script_checks.CHECK_NO_GUARD
is_sourced_marker = sourced_script_checks.is_sourced_marker
find_sourced_marker = sourced_script_checks.find_sourced_marker
strip_comment = sourced_script_checks.strip_comment
iter_code_lines = sourced_script_checks.iter_code_lines
check_exit_calls = sourced_script_checks.check_exit_calls
check_shell_options = sourced_script_checks.check_shell_options
check_sourced_guard = sourced_script_checks.check_sourced_guard
scan_sourced_script = sourced_script_checks.scan_sourced_script

CHECK_BARE_MKTEMP = mktemp_check.CHECK_BARE_MKTEMP
MKTEMP_SEVERITY = mktemp_check.MKTEMP_SEVERITY
find_bare_mktemp = mktemp_check.find_bare_mktemp
is_bare_mktemp = mktemp_check.is_bare_mktemp

FOLLOW_SOURCES_FLAG = shellcheck_argv.FOLLOW_SOURCES_FLAG
GCC_FORMAT_FLAG = shellcheck_argv.GCC_FORMAT_FLAG
MEMORY_LIMIT_BYTES = shellcheck_argv.MEMORY_LIMIT_BYTES
WINERROR_COMMAND_LINE_TOO_LONG = shellcheck_argv.WINERROR_COMMAND_LINE_TOO_LONG
CouldNotRun = shellcheck_argv.CouldNotRun
absolute_executable = shellcheck_argv.absolute_executable
build_shellcheck_args = shellcheck_argv.build_shellcheck_args
combine_output = shellcheck_argv.combine_output
could_not_run_message = shellcheck_argv.could_not_run_message
is_cmd_invoked_executable = shellcheck_argv.is_cmd_invoked_executable
judge_batch = shellcheck_argv.judge_batch
memory_limit_for = shellcheck_argv.memory_limit_for
reject_cmd_shim_metachars = shellcheck_argv.reject_cmd_shim_metachars
require_resolved_shellcheck = shellcheck_argv.require_resolved_shellcheck
resolve_shellcheck = shellcheck_argv.resolve_shellcheck

LOGGER = logging.getLogger(__name__)

DEFAULT_SHELLCHECK = "shellcheck"
# Per-INVOCATION wall-clock bound: each script is an invocation of its own, so a whole run
# may take a multiple of this. shellcheck is a fast native binary -- most scripts take well
# under a second -- so this is headroom for a cold filesystem or a script that sources many
# files, not a tight SLA. The first expiry ends the run, and one bound stays well under
# any outer runner's stage timeout, so a WEDGED shellcheck surfaces as this tool's own
# exit 2, naming shellcheck, instead of being killed generically from outside.
# An outer deadline cannot substitute: it only fires between calls, never inside
# the one already in flight.
DEFAULT_TIMEOUT_SECONDS = 300.0
JSON_INDENT = 2

_CONFIG_TABLE = "shell_lint"  # the pyproject [tool.<name>] table this tool reads
_EXCLUDE_KEY = "exclude"  # the [tool.shell_lint] key holding standing prune paths

# Cap the whole-file read used for marker detection and scanning. These are shell
# scripts; the cap only stops a pathological file being slurped whole.
SOURCED_SCAN_BYTES = 1 << 20


#: The exit-2 class for config this gate cannot trust, re-exported so the name stays on
#: this module's public surface -- callers collect it by that name. The type is
#: pyproject_config's, because that is where the pyproject is now read.
ConfigError = pyproject_config.ConfigError


def read_config_excludes(
    start: Path,
    *,
    is_file: pyproject_config.IsFileFn = pyproject_config.default_is_file,
    read_text: pyproject_config.ReadTextFn = pyproject_config.default_read_text,
) -> tuple[Path, ...]:
    """Resolved ``shell_lint`` ``exclude`` paths across layered gate configs above *start*.

    The walk, the parse, the list-of-strings validation and the
    resolve-against-each-config's-own-directory rule belong to ``pyproject_config``;
    what is left here is which table and key this gate reads, and that the result is an
    ordered tuple. No config / no table / no key -> ``()``; a malformed file or a
    non-list / non-string value raises :class:`ConfigError`.

    The seams carry defaults rather than being required, because callers borrow this
    reader as a plain ``Callable[[Path], Sequence[Path]]`` -- one positional argument.
    Tests inject fakes through them, which is what replaced the old ``stop=`` ceiling:
    that bounded the climb so a test would not reach a real pyproject, whereas a faked
    filesystem means a test never touches one at all.
    """
    lists = pyproject_config.read_path_lists(
        start,
        table=_CONFIG_TABLE,
        keys=(_EXCLUDE_KEY,),
        is_file=is_file,
        read_text=read_text,
    )
    return tuple(lists[_EXCLUDE_KEY])


def _run_shellcheck(  # pragma: no cover - real subprocess seam, faked in tests
    shellcheck: str, paths: Sequence[Path], timeout: float
) -> tuple[int, str]:
    """Run shellcheck in gcc format over *paths*; return (returncode, combined output).

    The call runs in the first script's folder, because shellcheck looks for a relative
    source in its own working directory before any ``source-path``: left there, the launch
    directory would choose the file. The paths go absolute, and so does their output.

    *timeout* bounds this invocation alone. Also enforces a memory limit on macOS, Linux,
    and Windows. Raises FileNotFoundError when the executable cannot be found (or WinError
    206 on Windows), ``subprocess.TimeoutExpired``, ``bounded_run.MemoryLimitExceeded``, or
    ``bounded_run.MemoryWatchFailed``. The caller maps all of them to exit 2.
    """
    completed = bounded_run.run_bounded(
        build_shellcheck_args(
            absolute_executable(shellcheck), [path.absolute() for path in paths]
        ),
        cwd=paths[0].absolute().parent,
        timeout=timeout,
        memory_limit=memory_limit_for(sys.platform),
    )
    return completed.returncode, combine_output(completed.stdout, completed.stderr)


def format_findings(
    findings: Sequence[Finding],
    file_count: int,
    *,
    as_json: bool,
    hidden: int = 0,
) -> str:
    """Render findings as a JSON array, or a human report with a summary line."""
    if as_json:
        return json.dumps(
            [
                {
                    "path": f.path,
                    "line": f.line,
                    "column": f.column,
                    "severity": f.severity,
                    "code": f.code,
                    "message": f.message,
                }
                for f in findings
            ],
            indent=JSON_INDENT,
        )
    lines = [
        stdio_utf8.spell_unsafe(
            f"{f.path}:{f.line}:{f.column}: {f.severity}: {f.message} [{f.code}]"
        )
        for f in findings
    ]
    if caveat := nothing_examined.note(hidden, noun="file", table="shell_lint"):
        lines.append(caveat)
    lines.append(f"Checked {file_count} file(s): {len(findings)} finding(s).")
    return "\n".join(lines)


def _lint_one(shellcheck: str, path: Path, timeout: float) -> list[Finding]:
    """The findings of one shellcheck call on *path* alone, each under *path* as given.

    Raises :class:`CouldNotRun`, naming *path*, when the call hits its memory bound, and
    naming its folder when that is gone: the start then fails as for an absent executable.
    """
    try:
        returncode, output = _run_shellcheck(shellcheck, [path], timeout)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if path.parent.is_dir():
            raise
        raise CouldNotRun(shellcheck_argv.vanished_folder_message(path.parent)) from exc
    except (bounded_run.MemoryLimitExceeded, bounded_run.MemoryWatchFailed) as exc:
        watched = isinstance(exc, bounded_run.MemoryLimitExceeded)
        message = shellcheck_argv.memory_message(path, exc.limit, watched=watched)
        raise CouldNotRun(message) from exc
    findings = [
        dataclasses.replace(finding, path=str(path))
        for line in sourced_script_checks.split_lines(output)
        if (finding := parse_shellcheck_line(line)) is not None
    ]
    judge_batch(returncode, output, len(findings))
    return findings


def lint_paths(
    paths: Sequence[Path],
    *,
    shellcheck: str = DEFAULT_SHELLCHECK,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[Finding]:
    """Run shellcheck over each of *paths* and return every parsed Finding.

    Each script gets a call of its own, bounded by *timeout*. A script's memory cost is set by
    the files it sources, so its size cannot say which others could safely share its call.

    Returns an empty list (without invoking shellcheck) when *paths* is empty.
    A missing shellcheck executable raises FileNotFoundError to the caller, and a
    shellcheck that outlasts *timeout* raises ``subprocess.TimeoutExpired`` -- both
    are could-not-run conditions the caller reports as exit 2. A timeout therefore
    abandons the remaining scripts: a wedged backend is an environment fault the next
    call would only reproduce, at the cost of another full bound each.
    """
    if not paths:
        return []
    if os.environ.get("SHELLCHECK_OPTS"):
        raise CouldNotRun(
            "SHELLCHECK_OPTS is set in the environment; unset it so shellcheck "
            "options and rule suppressions cannot be overridden silently"
        )
    shellcheck = require_resolved_shellcheck(shellcheck)
    reject_cmd_shim_metachars(shellcheck, paths)
    return [
        finding for path in paths for finding in _lint_one(shellcheck, path, timeout)
    ]


def read_text_capped(path: Path) -> str | None:
    """Return up to ``SOURCED_SCAN_BYTES`` decoded bytes of *path*, else None.

    Refuses symlinks and non-regular files (such as FIFOs). Returns None on an OS
    error (logged) or on non-UTF-8 content (a binary file -- expected, so not logged).
    Uses an incremental UTF-8 decoder when the read hits the byte cap so a multibyte
    character split at the boundary does not discard the whole file.
    """
    result = shell_discovery.read_bytes_capped(path, SOURCED_SCAN_BYTES, LOGGER)
    if result is None:
        return None
    chunk, truncated = result
    return shell_discovery.decode_capped_utf8(chunk, truncated=truncated)


def scan_sourced_scripts(paths: Sequence[Path]) -> list[Finding]:
    """Sourced-script findings across *paths*; unreadable and unmarked files skipped."""
    findings: list[Finding] = []
    for path in paths:
        text = read_text_capped(path)
        if text is None:
            continue
        findings.extend(scan_sourced_script(path, text))
    return findings


def scan_bare_mktemp(paths: Sequence[Path]) -> list[Finding]:
    """SL004 findings across *paths*: every discovered script, marked or not.

    Unlike SL001-SL003 this is not a sourced-script hazard, so no marker gates it. Each
    finding is anchored at column 1 of its line, which is what the shared detector
    reports; unreadable files are skipped as :func:`scan_sourced_scripts` skips them.
    """
    findings: list[Finding] = []
    for path in paths:
        text = read_text_capped(path)
        if text is None:
            continue
        findings.extend(
            Finding(str(path), line, 1, MKTEMP_SEVERITY, CHECK_BARE_MKTEMP, message)
            for line, message in find_bare_mktemp(
                sourced_script_checks.split_lines(text)
            )
        )
    return findings


def _print_error(message: str) -> None:
    """Write *message* to stderr with each line's unsafe terminal characters escaped."""
    lines = [stdio_utf8.spell_unsafe(line) for line in message.split("\n")]
    print("\n".join(lines), file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser (named options only, defaults shown in --help)."""
    parser = stdio_utf8.EscapingArgumentParser(
        prog=os.path.basename(sys.argv[0]),
        description="Lint standalone shell scripts with shellcheck.",
        formatter_class=help_formatter.ReqAwareDefaultsFormatter,
        epilog=shellcheck_argv.CLI_EPILOG,
    )
    parser.add_argument(
        "--path",
        required=True,
        type=Path,
        help="Shell script file, or a directory to walk for shell scripts.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        type=Path,
        metavar="PATH",
        help="File or directory to skip while walking (repeatable).",
    )
    parser.add_argument(
        "--include-ignored",
        action="store_true",
        help=(
            "Also lint VCS-ignored scripts, which are otherwise skipped because "
            "they are not part of the deliverable."
        ),
    )
    parser.add_argument(
        "--shellcheck",
        default=DEFAULT_SHELLCHECK,
        help="shellcheck executable: a name on PATH or a full path.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=shellcheck_argv.positive_finite_float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "Wall-clock bound on EACH shellcheck call; every script is a call of "
            "its own, so a run may take this per script. Exceeding it is exit 2, not clean."
        ),
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit findings as JSON instead of text."
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns 0 (clean), 1 (findings); 2 on usage / no shellcheck."""
    # Piped stdout inherits the locale code page (cp1252 on Windows), which cannot
    # encode a non-ASCII discovered path; force UTF-8 before anything is written.
    stdio_utf8.force_utf8_streams(sys.stdout, sys.stderr)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)

    path: Path = args.path
    exists = shell_discovery.check_cli_path_exists(path)
    if exists is None:
        _print_error("ERROR: --path cannot be resolved (invalid path or symlink loop)")
        return 2
    if not exists:
        parser.error(f"--path {stdio_utf8.spell_unsafe(str(path))} does not exist")

    cli_excludes = shell_discovery.resolve_cli_excludes(args.exclude)
    if cli_excludes is None:
        _print_error(
            "ERROR: --exclude cannot be resolved (invalid path or symlink loop)"
        )
        return 2

    try:
        config_excludes = read_config_excludes(path)
    except ConfigError as exc:
        _print_error(f"ERROR: {stdio_utf8.spell_unsafe(str(exc))}")
        return 2
    # The VCS ignore set is the authoritative statement of "not part of the deliverable".
    # It enters through the exclude channel this gate already has, so nothing about
    # pruning, reporting or the caveat changes shape. It fails OPEN -- no git, no pruning
    # -- so a broken answer costs a noisy gate, never a falsely clean one.
    ignored: tuple[Path, ...] = (
        () if args.include_ignored else vcs_ignored.ignored_entries(path)
    )
    excludes: list[Path] = [*config_excludes, *ignored, *cli_excludes]
    files = discover_files(path, excludes)
    # A run that examined NOTHING must not read as verified-clean. When the excludes
    # pruned every candidate, count what was hidden by re-running this tool's own
    # discovery against the NON-IGNORED candidate set -- only reached when nothing was
    # found (see nothing_examined). The baseline keeps the ignore set applied because the
    # caveat's wording attributes the hiding to the config table, and an ignored file was
    # never a candidate: a folder holding only ignored scripts would otherwise blame
    # [tool.shell_lint] for git's decision.
    hidden = nothing_examined.hidden_count(
        len(files), lambda: len(discover_files(path, list(ignored)))
    )
    try:
        findings = lint_paths(
            files, shellcheck=args.shellcheck, timeout=args.timeout_seconds
        )
    except FileNotFoundError as exc:
        # An absent executable and an argv the OS refused are the same class with the same
        # errno; could_not_run_message asks winerror, because naming the wrong one sends a
        # reader to reinstall a backend that is present and working.
        _print_error(could_not_run_message(exc, args.shellcheck))
        return 2
    except subprocess.TimeoutExpired:
        # Same exit-2 could-not-run channel as a missing executable: shellcheck never
        # finished, so no verdict was reached. Reporting 0 here would be a false clean.
        _print_error(
            f"ERROR: shellcheck exceeded the {args.timeout_seconds:g}s bound and was "
            "killed; it never finished linting, so this is a could-not-run"
        )
        return 2
    except CouldNotRun as exc:
        _print_error(f"ERROR: {exc}")
        return 2
    except (OSError, ValueError) as exc:
        _print_error(
            f"ERROR: could not run shellcheck executable {args.shellcheck!r}: {exc}"
        )
        return 2
    # Native finding sources: sourced-script checks (SL001-SL003, marker-gated) and
    # bare-mktemp checks (SL004, every discovered script). Sorting at the merge point
    # keeps all finding sources interleaved by position instead of grouped by origin,
    # and leaves lint_paths and format_findings untouched.
    findings = sorted(
        [*findings, *scan_sourced_scripts(files), *scan_bare_mktemp(files)],
        key=lambda f: (f.path, f.line, f.column, f.code),
    )
    print(format_findings(findings, len(files), as_json=args.json, hidden=hidden))
    return 1 if findings else 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    sys.exit(main())
