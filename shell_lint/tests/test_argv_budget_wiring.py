"""Grouped suite: the argv ceiling -- splitting the batch, and naming an overflow correctly.

Two failures that look like one. A tree large enough to put every discovered script on a
single command line overflows the OS ceiling, and Windows reports that as ``WinError 206``,
which CPython raises as ``FileNotFoundError`` -- the same class a genuinely absent executable
raises, carrying the same ``errno``. So this module pins both halves of the defense: the split
that stops the overflow happening, and the diagnostic that tells the two apart if one ever does.

Latent rather than firing when it was closed: on this repo the whole-tree run discovers 65
files and renders about 8,800 characters against a 32,767 ceiling. What made it worth closing
early is that the exposure grows with the ROOT the tool is pointed at, not just the file count
-- a deep staged temp path inflates every entry at once -- and the failure it would produce
names a backend that is present and working.
"""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "argv_budget"))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above
import argv_budget  # noqa: E402 - reached by its own insert above


class ChunkShellPathsTests(unittest.TestCase):
    """The split itself, against an explicit small limit so the arithmetic stays readable."""

    @staticmethod
    def _paths(count: int, width: int) -> list[Path]:
        # Zero-padded so every rendered token is exactly `width` characters, which makes the
        # expectations below arithmetic rather than approximation.
        return [Path(str(i).zfill(width)) for i in range(count)]

    def test_a_fitting_list_is_one_batch(self) -> None:
        batches = shell_lint.chunk_shell_paths(
            self._paths(4, 10), shellcheck="sc", limit=500, headroom=0
        )
        self.assertEqual(len(batches), 1)

    def test_an_overlong_list_is_split(self) -> None:
        batches = shell_lint.chunk_shell_paths(
            self._paths(40, 10), shellcheck="sc", limit=200, headroom=0
        )
        self.assertGreater(len(batches), 1)
        # Nothing may be lost in the split: a gate that silently skips a file reports a
        # clean run it never earned.
        self.assertEqual(sum(len(b) for b in batches), 40)

    def test_every_batch_fits_the_limit(self) -> None:
        limit = 200
        batches = shell_lint.chunk_shell_paths(
            self._paths(40, 10), shellcheck="sc", limit=limit, headroom=0
        )
        for batch in batches:
            argv = shell_lint.build_shellcheck_args("sc", batch)
            self.assertLessEqual(argv_budget.rendered_length(argv), limit)

    def test_a_single_oversized_path_still_gets_a_batch(self) -> None:
        # argv_budget never drops a path it cannot fit; it isolates it, so an argv that
        # genuinely cannot be built surfaces as the backend's own failure rather than as a
        # silently smaller run.
        batches = shell_lint.chunk_shell_paths(
            self._paths(1, 400), shellcheck="sc", limit=100, headroom=0
        )
        self.assertEqual([len(b) for b in batches], [1])

    def test_the_prefix_is_charged_to_every_batch(self) -> None:
        # A long executable path shrinks each batch, because the argv head is re-paid per
        # invocation. Measuring that head rather than assuming it is what keeps the budget
        # honest when --shellcheck carries a deep path.
        paths = self._paths(40, 10)
        deep = shell_lint.chunk_shell_paths(
            paths, shellcheck="x" * 150, limit=300, headroom=0
        )
        bare = shell_lint.chunk_shell_paths(
            paths, shellcheck="sc", limit=300, headroom=0
        )
        self.assertGreater(len(deep), len(bare))

    def test_headroom_is_held_back_out_of_the_limit(self) -> None:
        paths = self._paths(40, 10)
        reserved = shell_lint.chunk_shell_paths(
            paths, shellcheck="sc", limit=300, headroom=200
        )
        spent = shell_lint.chunk_shell_paths(
            paths, shellcheck="sc", limit=300, headroom=0
        )
        self.assertGreater(len(reserved), len(spent))


def over_ceiling_paths(directory: Path) -> list[Path]:
    """Enough paths under *directory* that ONE shellcheck argv over them exceeds the ceiling.

    Derived rather than hardcoded. The count that overflows depends on how deep *directory*
    happens to be, so a literal sized against one machine's temp path would quietly stop
    exercising the split on a shorter one -- the test would keep passing, over a single batch.
    """
    limit = argv_budget.argv_limit_for(shell_lint.DEFAULT_SHELLCHECK)
    paths: list[Path] = []
    while True:
        paths.append(directory / f"{len(paths):05d}.sh")
        argv = shell_lint.build_shellcheck_args(shell_lint.DEFAULT_SHELLCHECK, paths)
        if argv_budget.rendered_length(argv) > limit:
            return paths


class LintPathsBatchingTests(unittest.TestCase):
    """lint_paths must SPLIT a real over-ceiling subject set, and merge every batch."""

    def test_a_subject_set_past_the_ceiling_is_split(self) -> None:
        calls: list[list[Path]] = []

        def fake(exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            calls.append(list(paths))
            argv = shell_lint.build_shellcheck_args(exe, paths)
            # The point of the split: no single invocation may exceed what the OS accepts.
            self.assertLessEqual(
                argv_budget.rendered_length(argv), argv_budget.argv_limit_for(exe)
            )
            return (0, "")

        with tempfile.TemporaryDirectory() as directory:
            subjects = over_ceiling_paths(Path(directory))
            with mock.patch.object(shell_lint, "_run_shellcheck", fake):
                shell_lint.lint_paths(subjects)
        self.assertGreater(len(calls), 1, "the whole argv was passed in one call")
        self.assertEqual(sum(len(c) for c in calls), len(subjects))  # nothing dropped

    def test_findings_from_every_batch_are_merged(self) -> None:
        # A finding reported by each batch must survive: accumulating per batch is what stops
        # a later invocation's output being dropped on the floor.
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return (1, f"{paths[-1]}:2:1: warning: Issue. [SC1234]\n")

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(shell_lint, "_run_shellcheck", fake):
                findings = shell_lint.lint_paths(over_ceiling_paths(Path(directory)))
        self.assertGreater(len(findings), 1, "only one batch's findings came back")
        self.assertTrue(all(f.code == "SC1234" for f in findings))

    def test_a_batch_whose_output_lacks_a_trailing_newline_is_parsed_alone(
        self,
    ) -> None:
        # Parsed per batch rather than over one concatenated blob. Without the trailing
        # newline an output would otherwise weld its last line onto the next batch's first,
        # and BOTH findings would vanish -- the welded line matches no pattern.
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return (
                1,
                f"{paths[-1]}:2:1: warning: Issue. [SC1234]",
            )  # no trailing newline

        with tempfile.TemporaryDirectory() as directory:
            subjects = over_ceiling_paths(Path(directory))
            with mock.patch.object(shell_lint, "_run_shellcheck", fake):
                findings = shell_lint.lint_paths(subjects)
        self.assertGreater(len(findings), 1)

    def test_the_bound_is_per_batch_not_per_run(self) -> None:
        # Each invocation carries the full --timeout-seconds, so a split list can take up to
        # batch-count times that bound. Pinned because the help text and the companion doc
        # both say so, and a shared-deadline rewrite would silently falsify them.
        seen: list[float] = []

        def fake(_exe: str, _paths: Sequence[Path], timeout: float) -> tuple[int, str]:
            seen.append(timeout)
            return (0, "")

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(shell_lint, "_run_shellcheck", fake):
                shell_lint.lint_paths(over_ceiling_paths(Path(directory)), timeout=7.5)
        self.assertGreater(len(seen), 1)
        self.assertEqual(set(seen), {7.5})


class CouldNotRunDiagnosticTests(unittest.TestCase):
    """An over-long command line and an absent executable must not read the same.

    Both arrive as ``FileNotFoundError`` with ``errno == 2``; only ``winerror`` separates them
    (206 = ERROR_FILENAME_EXCED_RANGE against 2 = ERROR_FILE_NOT_FOUND). Reporting the overflow
    as "not found on PATH" sends the reader after an install problem that does not exist, which
    is the expensive direction to be wrong in.
    """

    @staticmethod
    def _main_stderr(raised: FileNotFoundError) -> tuple[int, str]:
        """Run main() over one script whose shellcheck call raises *raised*."""

        def fake(_exe: str, _paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            raise raised

        with tempfile.TemporaryDirectory() as directory:
            subject = Path(directory) / "x.sh"
            subject.write_text("#!/bin/bash\necho hi\n", encoding="utf-8", newline="\n")
            err = io.StringIO()
            with (
                mock.patch.object(shell_lint, "_run_shellcheck", fake),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err),
            ):
                code = shell_lint.main(["--path", str(subject)])
        return code, err.getvalue()

    @staticmethod
    def _overflow_error() -> FileNotFoundError:
        """A FileNotFoundError shaped exactly as CreateProcess's argv refusal.

        ``winerror`` is assigned explicitly rather than through the four-argument OSError
        constructor: that form populates the attribute only on Windows, so this test would
        silently assert the absent-executable branch on any other platform.

        The assignment goes through ``setattr`` for the same reason the production code
        reads it through ``getattr``: typeshed declares ``OSError.winerror`` only under
        sys.platform == "win32", so a plain ``exc.winerror = ...`` is an attr-defined error
        everywhere else and failed this folder's gate on Linux and macOS. A
        ``# type: ignore`` would be the WRONG repair -- the attribute genuinely exists on
        Windows, so the ignore is unused there and inverts into a failure the moment
        warn_unused_ignores is turned on. setattr is correct on all three platforms at once.
        The runtime is unaffected: BaseException carries a __dict__, so the attribute is set
        and read back identically off Windows.
        """
        exc = FileNotFoundError(2, "The filename or extension is too long")
        setattr(exc, "winerror", shell_lint.WINERROR_COMMAND_LINE_TOO_LONG)
        return exc

    def test_an_absent_executable_still_says_not_found(self) -> None:
        code, err = self._main_stderr(FileNotFoundError("shellcheck"))
        self.assertEqual(code, 2)
        self.assertIn("not found on PATH", err)

    def test_an_overlong_command_line_is_not_reported_as_missing(self) -> None:
        code, err = self._main_stderr(self._overflow_error())
        self.assertEqual(code, 2)  # same could-not-run channel, different cause
        self.assertNotIn("not found on PATH", err)

    def test_an_overlong_command_line_names_the_real_cause(self) -> None:
        _code, err = self._main_stderr(self._overflow_error())
        self.assertIn("command line", err)
        self.assertIn(str(shell_lint.WINERROR_COMMAND_LINE_TOO_LONG), err)

    def test_the_two_diagnostics_differ(self) -> None:
        # The regression in one assertion: before these branches were told apart, both
        # printed the identical sentence.
        _absent_code, absent = self._main_stderr(FileNotFoundError("shellcheck"))
        _overflow_code, overflow = self._main_stderr(self._overflow_error())
        self.assertNotEqual(absent, overflow)


if __name__ == "__main__":
    unittest.main()
