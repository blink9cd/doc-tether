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

* **shellcheck** (``SCxxxx``) -- ``shellcheck --format=gcc`` over the discovered
  set, split across as many invocations as the OS command-line ceiling requires.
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
# children, because the kill reaches only the direct child (see RL005).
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
# argv_budget owns the command-line ceilings, the list2cmdline measurement and the
# splitter -- so the budget is derived per run from what is actually being launched,
# rather than hardcoded here. Resolved the same sibling way.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "argv_budget"))

import argv_budget  # noqa: E402 - import follows the sys.path bootstrap above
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

GCC_FORMAT_FLAG = shellcheck_argv.GCC_FORMAT_FLAG
MEMORY_LIMIT_BYTES = shellcheck_argv.MEMORY_LIMIT_BYTES
WINERROR_COMMAND_LINE_TOO_LONG = shellcheck_argv.WINERROR_COMMAND_LINE_TOO_LONG
CouldNotRun = shellcheck_argv.CouldNotRun
build_shellcheck_args = shellcheck_argv.build_shellcheck_args
chunk_shell_paths = shellcheck_argv.chunk_shell_paths
could_not_run_message = shellcheck_argv.could_not_run_message
judge_batch = shellcheck_argv.judge_batch
memory_limit_for = shellcheck_argv.memory_limit_for

LOGGER = logging.getLogger(__name__)

DEFAULT_SHELLCHECK = "shellcheck"
# Per-INVOCATION wall-clock bound, and a discovered set past the argv ceiling is SPLIT
# across several invocations -- so a whole run may take a multiple of this, one bound per
# batch. shellcheck is a fast native binary -- a tree-wide run is seconds -- so this is
# roughly two orders of magnitude of headroom, sized for a cold filesystem or an unusually
# large set rather than as a tight SLA. Even several batches of it stay well under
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
    """Resolved ``[tool.shell_lint] exclude`` paths from the nearest pyproject above *start*.

    The walk, the parse, the list-of-strings validation and the
    resolve-against-the-pyproject's-own-directory rule belong to ``pyproject_config``;
    what is left here is which table and key this gate reads, and that the result is an
    ordered tuple. No pyproject / no table / no key -> ``()``; a malformed file or a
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

    *paths* is ONE batch (see :func:`chunk_shell_paths`), and *timeout* bounds this
    invocation alone. Also enforces a memory limit on macOS and Linux. Raises
    FileNotFoundError when the executable cannot be found (or WinError 206 on Windows),
    ``subprocess.TimeoutExpired``, ``bounded_run.MemoryLimitExceeded``, or
    ``bounded_run.MemoryWatchFailed``. The caller maps all of them to exit 2.
    """
    completed = bounded_run.run_bounded(
        build_shellcheck_args(shellcheck, paths),
        timeout=timeout,
        memory_limit=memory_limit_for(sys.platform),
    )
    return completed.returncode, completed.stdout + completed.stderr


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
        f"{f.path}:{f.line}:{f.column}: {f.severity}: {f.message} [{f.code}]"
        for f in findings
    ]
    if caveat := nothing_examined.note(hidden, noun="file", table="shell_lint"):
        lines.append(caveat)
    lines.append(f"Checked {file_count} file(s): {len(findings)} finding(s).")
    return "\n".join(lines)


def lint_paths(
    paths: Sequence[Path],
    *,
    shellcheck: str = DEFAULT_SHELLCHECK,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[Finding]:
    """Run shellcheck over *paths* and return every parsed Finding.

    The set is split across as many shellcheck invocations as the argv ceiling requires
    (:func:`chunk_shell_paths`), and *timeout* applies to EACH of them rather than to the
    whole run. Findings from every batch are accumulated, so a finding reported by a later
    invocation is not lost.

    Returns an empty list (without invoking shellcheck) when *paths* is empty.
    A missing shellcheck executable raises FileNotFoundError to the caller, and a
    shellcheck that outlasts *timeout* raises ``subprocess.TimeoutExpired`` -- both
    are could-not-run conditions the caller reports as exit 2. A timeout therefore
    abandons the remaining batches: a wedged backend is an environment fault the next
    batch would only reproduce, at the cost of another full bound each.
    """
    if not paths:
        return []
    findings: list[Finding] = []
    for batch in chunk_shell_paths(
        paths, shellcheck=shellcheck, limit=argv_budget.argv_limit_for(shellcheck)
    ):
        returncode, output = _run_shellcheck(shellcheck, batch, timeout)
        # Parsed per batch rather than over one concatenated blob: an output not ending in
        # a newline would otherwise weld its last line onto the next batch's first, and
        # the welded line then matches no pattern, losing BOTH findings.
        batch_findings = [
            finding
            for line in output.splitlines()
            if (finding := parse_shellcheck_line(line)) is not None
        ]
        judge_batch(returncode, output, len(batch_findings))
        findings.extend(batch_findings)
    return findings


def read_text_capped(path: Path) -> str | None:
    """Return up to ``SOURCED_SCAN_BYTES`` decoded bytes of *path*, else None.

    None on an OS error (logged) or on non-UTF-8 content (a binary file -- expected,
    so not logged), mirroring ``shell_discovery.read_first_line``, which the discovery
    layer keeps for the same reason.
    """
    try:
        with path.open("rb") as handle:
            chunk = handle.read(SOURCED_SCAN_BYTES)
    except OSError as exc:
        LOGGER.warning("skipping unreadable file %s: %s", path, exc)
        return None
    try:
        return chunk.decode("utf-8")
    except UnicodeDecodeError:
        return None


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
            for line, message in find_bare_mktemp(text.splitlines())
        )
    return findings


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser (named options only, defaults shown in --help)."""
    parser = argparse.ArgumentParser(
        prog=os.path.basename(sys.argv[0]),
        description="Lint standalone shell scripts with shellcheck.",
        formatter_class=help_formatter.ReqAwareDefaultsFormatter,
        epilog=(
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
            "(missing / non-existent --path, or an untrusted pyproject config) or "
            "shellcheck could not be run (missing, or it exceeded the bound)."
        ),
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
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "Wall-clock bound on EACH shellcheck call; a set past the argv ceiling is "
            "split, so a run may take this per batch. Exceeding it is exit 2, not clean."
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
    if not path.exists():
        parser.error(f"--path {path} does not exist")

    try:
        config_excludes = read_config_excludes(path)
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    # The VCS ignore set is the authoritative statement of "not part of the deliverable".
    # It enters through the exclude channel this gate already has, so nothing about
    # pruning, reporting or the caveat changes shape. It fails OPEN -- no git, no pruning
    # -- so a broken answer costs a noisy gate, never a falsely clean one.
    ignored: tuple[Path, ...] = (
        () if args.include_ignored else vcs_ignored.ignored_entries(path)
    )
    excludes: list[Path] = [
        *config_excludes,
        *ignored,
        *(item.resolve() for item in args.exclude),
    ]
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
        print(could_not_run_message(exc, args.shellcheck), file=sys.stderr)
        return 2
    except subprocess.TimeoutExpired:
        # Same exit-2 could-not-run channel as a missing executable: shellcheck never
        # finished, so no verdict was reached. Reporting 0 here would be a false clean.
        print(
            f"ERROR: shellcheck exceeded the {args.timeout_seconds:g}s bound and was "
            "killed; it never finished linting, so this is a could-not-run",
            file=sys.stderr,
        )
        return 2
    except bounded_run.MemoryLimitExceeded as exc:
        print(
            f"ERROR: shellcheck passed its memory bound of {exc.limit} bytes and was "
            "killed; it reached no verdict, so this is a could-not-run",
            file=sys.stderr,
        )
        return 2
    except bounded_run.MemoryWatchFailed as exc:
        print(
            f"ERROR: shellcheck was killed because its memory bound of {exc.limit} bytes "
            "could not be watched; it reached no verdict, so this is a could-not-run",
            file=sys.stderr,
        )
        return 2
    except CouldNotRun as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    # The second finding source. shellcheck knows nothing about a script that must be
    # SOURCED rather than executed, so those checks are this tool's own; they reach
    # only files carrying the marker. Sorting at the merge point keeps the two sources
    # interleaved by position instead of grouped by origin, and leaves lint_paths and
    # format_findings untouched.
    findings = sorted(
        [*findings, *scan_sourced_scripts(files), *scan_bare_mktemp(files)],
        key=lambda f: (f.path, f.line, f.column, f.code),
    )
    print(format_findings(findings, len(files), as_json=args.json, hidden=hidden))
    return 1 if findings else 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    sys.exit(main())
