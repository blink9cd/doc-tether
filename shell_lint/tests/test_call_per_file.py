"""Grouped suite: one shellcheck call per script, and what is said when a call cannot run.

What a script costs shellcheck is set by the files it sources, not by its own size, so no
size budget can say which scripts may share a call. Each script therefore gets a call of its
own, with ``--external-sources`` so that what is followed, and so what is reported, does not
depend on which other scripts were named beside it. This module pins both halves, and the
could-not-run diagnostics: the script behind a breached memory bound is named, and an
over-long command line (``WinError 206``, raised as ``FileNotFoundError``) is told apart from
an absent executable.
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above
import bounded_run  # noqa: E402 - reached via shell_lint's sys.path bootstrap

#: The stand-in backend's memory model, in made-up units: a script alone fits the bound, and
#: any second script in the same call passes it.
FAKE_LIMIT = 100
FAKE_FIRST_SCRIPT = 96
FAKE_EACH_FURTHER_SCRIPT = 5

#: A line of a script that sources the ``lib.sh`` beside it.
SOURCE_LIB = "# shellcheck source-path=SCRIPTDIR\n. ./lib.sh\n"


def run_main(argv: list[str]) -> tuple[int, str, str]:
    """Run the CLI on *argv*; return its exit status, stdout, and stderr."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = shell_lint.main(argv)
    return code, out.getvalue(), err.getvalue()


def write_scripts(directory: Path, scripts: dict[str, str]) -> list[Path]:
    """Write each named script body under *directory*; return the paths in order."""
    paths = [directory / name for name in scripts]
    for path, body in zip(paths, scripts.values(), strict=True):
        path.write_text(f"#!/bin/bash\n{body}", encoding="utf-8", newline="\n")
    return paths


@contextmanager
def launched_from(directory: Path) -> Iterator[None]:
    """Run the block with *directory* as the working directory, then restore the old one."""
    previous = Path.cwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


def memory_bounded_backend(
    _exe: str, paths: Sequence[Path], _timeout: float
) -> tuple[int, str]:
    """A clean shellcheck whose memory grows with each script sharing the call."""
    peak = FAKE_FIRST_SCRIPT + FAKE_EACH_FURTHER_SCRIPT * (len(paths) - 1)
    if peak > FAKE_LIMIT:
        raise bounded_run.MemoryLimitExceeded(["shellcheck"], FAKE_LIMIT, peak)
    return 0, ""


class CallPerFileTests(unittest.TestCase):
    """lint_paths gives each script its own call, and merges what the calls report."""

    def test_scripts_that_fit_the_bound_alone_pass_together(self) -> None:
        # The regression: a folder whose one heavy script fits the bound alone was exit 2,
        # because the scripts sharing its call took the total past the bound.
        with tempfile.TemporaryDirectory() as directory:
            write_scripts(Path(directory), {"a.sh": ":\n", "b.sh": ":\n"})
            with mock.patch.object(
                shell_lint, "_run_shellcheck", memory_bounded_backend
            ):
                code, out, err = run_main(["--path", directory])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Checked 2 file(s): 0 finding(s).", out)

    def test_every_script_is_sent_once_with_the_whole_bound(self) -> None:
        # Nothing may be lost in the split, and --timeout-seconds bounds each call: the help
        # text and the companion doc both say so.
        calls: list[tuple[list[Path], float]] = []

        def fake(_exe: str, paths: Sequence[Path], timeout: float) -> tuple[int, str]:
            calls.append((list(paths), timeout))
            return 0, ""

        subjects = [Path(f"{index}.sh") for index in range(5)]
        with mock.patch.object(shell_lint, "_run_shellcheck", fake):
            shell_lint.lint_paths(subjects, timeout=7.5)
        self.assertEqual(calls, [([subject], 7.5) for subject in subjects])

    def test_findings_from_every_call_are_merged(self) -> None:
        # No trailing newline: joined into one text, one call's last line would run into the
        # next call's first, and both findings would be lost.
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return 1, f"{paths[0]}:2:1: warning: Issue. [SC1234]"

        with mock.patch.object(shell_lint, "_run_shellcheck", fake):
            findings = shell_lint.lint_paths([Path("a.sh"), Path("b.sh")])
        self.assertEqual([finding.path for finding in findings], ["a.sh", "b.sh"])

    def test_lint_paths_does_not_split_output_on_form_feed_or_line_separator(
        self,
    ) -> None:
        """Form feed and U+2028 in a ShellCheck message must not drop findings."""
        out = "a.sh:1:1: warning: bad\x0cchar and\u2028sep. [SC2086]\n"
        with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(1, out)):
            findings = shell_lint.lint_paths([Path("a.sh")])
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].code, "SC2086")


class AbsoluteExecutableTests(unittest.TestCase):
    """A path is pinned before the call changes folder; a bare name is left to PATH."""

    def test_only_a_path_is_made_absolute(self) -> None:
        relative = os.path.join(os.curdir, "bin", "shellcheck")
        absolute = os.path.join(os.getcwd(), "bin", "shellcheck")
        self.assertEqual(shell_lint.absolute_executable(relative), absolute)
        self.assertEqual(shell_lint.absolute_executable(absolute), absolute)
        self.assertEqual(shell_lint.absolute_executable("shellcheck"), "shellcheck")


class MemoryBoundDiagnosticTests(unittest.TestCase):
    """A script that passes the bound by itself is exit 2, and the message names it."""

    def _main_stderr(self, raised: Exception) -> str:
        """Lint two scripts, the second of which raises *raised*; return stderr."""

        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            if any(path.name == "heavy.sh" for path in paths):
                raise raised
            return 0, ""

        with tempfile.TemporaryDirectory() as directory:
            write_scripts(Path(directory), {"a.sh": ":\n", "heavy.sh": ":\n"})
            with mock.patch.object(shell_lint, "_run_shellcheck", fake):
                code, out, err = run_main(["--path", directory])
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn("a.sh", err)
        return err

    def test_a_breached_bound_names_the_script(self) -> None:
        err = self._main_stderr(
            bounded_run.MemoryLimitExceeded(["shellcheck"], FAKE_LIMIT, 101)
        )
        self.assertIn("heavy.sh", err)
        self.assertIn(f"memory bound of {FAKE_LIMIT} bytes", err)

    def test_an_unwatchable_bound_names_the_script(self) -> None:
        err = self._main_stderr(
            bounded_run.MemoryWatchFailed(["shellcheck"], FAKE_LIMIT)
        )
        self.assertIn("heavy.sh", err)
        self.assertIn("could not be watched", err)


@unittest.skipUnless(shutil.which("shellcheck"), "shellcheck is not on PATH")
class LiveSplitTests(unittest.TestCase):
    """With the real shellcheck, a script's findings do not depend on its neighbors."""

    #: What following ``lib.sh`` changes, in both directions: ``user.sh`` loses a finding
    #: (SC2034, a name only the library reads), and ``count.sh`` gains one (SC2086, a number
    #: the library replaces with free text). ``bad.sh`` sources nothing.
    SCRIPTS = {
        "bad.sh": "echo $1\n",
        "count.sh": f"count=1\n{SOURCE_LIB}echo $count\n",
        "lib.sh": 'count="$(date)"\nshow() { printf "%s\\n" "$GREETING" "$count"; }\n',
        "user.sh": f"GREETING=hello\n{SOURCE_LIB}show\n",
    }

    def test_a_folder_reports_what_its_scripts_report_alone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = write_scripts(Path(directory), self.SCRIPTS)
            together = shell_lint.lint_paths(paths)
            alone = [f for path in paths for f in shell_lint.lint_paths([path])]
            returncode, output = shell_lint._run_shellcheck("shellcheck", paths, 60.0)
        one_call = [
            shell_lint.parse_shellcheck_line(line) for line in output.splitlines()
        ]
        self.assertEqual(returncode, 1)
        self.assertCountEqual(together, alone)
        self.assertCountEqual(together, one_call)
        self.assertEqual(
            [(Path(finding.path).name, finding.code) for finding in together],
            [("bad.sh", "SC2086"), ("count.sh", "SC2086")],
        )

    def test_a_source_that_does_not_exist_is_still_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = write_scripts(Path(directory), {"user.sh": ". ./absent.sh\n"})
            findings = shell_lint.lint_paths(paths)
        self.assertEqual([finding.code for finding in findings], ["SC1091"])


@unittest.skipUnless(shutil.which("shellcheck"), "shellcheck is not on PATH")
class LiveLaunchDirectoryTests(unittest.TestCase):
    """A script's findings, and the paths they carry, do not depend on the launch directory."""

    def _findings_from(self, launch: Path, path: Path) -> list[tuple[str, str]]:
        """Lint *path* launched from *launch*; return each finding's path and code."""
        with launched_from(launch):
            return [(f.path, f.code) for f in shell_lint.lint_paths([path])]

    def test_a_same_named_file_where_the_run_starts_is_not_read(self) -> None:
        # shellcheck tries its own working directory before any source-path, so the other
        # lib.sh, which leaves count a number, hid this SC2086 from a run started beside it.
        with tempfile.TemporaryDirectory() as directory:
            project, other = Path(directory) / "project", Path(directory) / "other"
            project.mkdir()
            other.mkdir()
            script, _lib = write_scripts(
                project,
                {
                    "user.sh": f"count=1\n{SOURCE_LIB}echo $count\n",
                    "lib.sh": 'count="$(date)"\n',
                },
            )
            write_scripts(other, {"lib.sh": ":\n"})
            for launch in (project, Path(directory), other):
                with self.subTest(launch=launch.name):
                    self.assertEqual(
                        self._findings_from(launch, script), [(str(script), "SC2086")]
                    )

    def test_a_relative_source_needs_no_source_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            script, _lib = write_scripts(
                project, {"user.sh": ". ./lib.sh\n", "lib.sh": ":\n"}
            )
            self.assertEqual(self._findings_from(Path(directory), script), [])

    def test_a_relative_path_is_reported_as_it_was_given(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            write_scripts(project, {"bad.sh": "echo $1\n"})
            given = Path("project") / "bad.sh"
            self.assertEqual(
                self._findings_from(Path(directory), given), [(str(given), "SC2086")]
            )

    def test_a_relative_shellcheck_path_still_starts(self) -> None:
        # The call runs in the script's folder, which must not become the base of the
        # executable's own path.
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            (script,) = write_scripts(project, {"ok.sh": ":\n"})
            backend = shutil.which("shellcheck")
            assert backend is not None
            with launched_from(Path(backend).parent):
                relative = os.path.join(os.curdir, Path(backend).name)
                self.assertEqual(
                    shell_lint.lint_paths([script], shellcheck=relative), []
                )

    def test_external_sources_false_in_an_rc_file_wins(self) -> None:
        # The guide says so: that directive overrides the flag, and every source is SC1091.
        with tempfile.TemporaryDirectory() as directory:
            paths = write_scripts(
                Path(directory), {"user.sh": ". ./lib.sh\n", "lib.sh": ":\n"}
            )
            (Path(directory) / ".shellcheckrc").write_text(
                "external-sources=false\n", encoding="utf-8", newline="\n"
            )
            findings = shell_lint.lint_paths(paths)
        self.assertEqual([finding.code for finding in findings], ["SC1091"])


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
        everywhere else. A
        ``# type: ignore`` would be the wrong repair: the attribute genuinely exists on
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

    def test_a_path_through_a_regular_file_is_exit_2_and_named(self) -> None:
        # The start fails with NotADirectoryError there, not FileNotFoundError. The real call
        # runs, so the class is the one the OS gives rather than one this test picked.
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            write_scripts(folder, {"x.sh": ":\n"})
            plain_file = folder / "plain.txt"
            plain_file.touch()
            executable = str(plain_file / "shellcheck")
            code, out, err = run_main(
                ["--path", str(folder), "--shellcheck", executable]
            )
        self.assertEqual((code, out), (2, ""))
        self.assertIn(f"could not run shellcheck executable {executable!r}", err)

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

    def test_a_folder_that_vanished_is_named_instead_of_shellcheck(self) -> None:
        # The call runs in the script's folder, and a start in a folder that is gone raises
        # the same FileNotFoundError as an absent executable. The interpreter stands in for
        # a shellcheck that is certainly present; the real call never starts it.
        real_run = shell_lint._run_shellcheck
        for replaced_by_a_file in (False, True):
            with (
                self.subTest(replaced_by_a_file=replaced_by_a_file),
                tempfile.TemporaryDirectory() as directory,
            ):
                project = Path(directory) / "project"
                project.mkdir()
                write_scripts(project, {"x.sh": ":\n"})

                def vanish_then_run(
                    exe: str,
                    paths: Sequence[Path],
                    timeout: float,
                    project: Path = project,
                    replaced: bool = replaced_by_a_file,
                ) -> tuple[int, str]:
                    shutil.rmtree(project)
                    if replaced:
                        project.touch()
                    return real_run(exe, paths, timeout)

                with mock.patch.object(shell_lint, "_run_shellcheck", vanish_then_run):
                    code, _out, err = run_main(
                        ["--path", str(project), "--shellcheck", sys.executable]
                    )
                self.assertEqual(code, 2)
                self.assertIn(f"the folder {project} ", err)
                self.assertNotIn("not found on PATH", err)


if __name__ == "__main__":
    unittest.main()
