"""Grouped suite: invoking shellcheck and reading what it says.

The seam between this tool and its backend: what `lint_paths` sends, how a gcc-format line
becomes a Finding (and how a non-matching line is discarded), and the per-call wall-clock
bound whose expiry is a could-not-run rather than a clean result.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PureWindowsPath
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above
import bounded_run  # noqa: E402 - reached via shell_lint's sys.path bootstrap


class TestLintPaths(unittest.TestCase):
    """lint_paths runs shellcheck over paths and parses findings; [] skips the call."""

    def test_empty_paths_skips_shellcheck(self) -> None:
        with mock.patch.object(shell_lint, "_run_shellcheck") as fake:
            self.assertEqual(shell_lint.lint_paths([]), [])
            fake.assert_not_called()

    def test_parses_findings_and_drops_noise(self) -> None:
        output = (
            "a.sh:1:1: warning: msg one [SC2086]\n"
            "some noise line\n"
            "a.sh:2:3: error: msg two [SC1009]\n"
        )
        with mock.patch.object(
            shell_lint, "_run_shellcheck", return_value=(1, output)
        ) as fake:
            findings = shell_lint.lint_paths([Path("a.sh")], shellcheck="shellcheck")
        self.assertEqual([f.code for f in findings], ["SC2086", "SC1009"])
        fake.assert_called_once()


class TestParseShellcheckLine(unittest.TestCase):
    """parse_shellcheck_line turns a gcc-format line into a Finding, else None."""

    def test_valid_line(self) -> None:
        line = "foo.sh:3:5: warning: Quote this to prevent word splitting. [SC2086]"
        finding = shell_lint.parse_shellcheck_line(line)
        assert finding is not None
        self.assertEqual(finding.path, "foo.sh")
        self.assertEqual(finding.line, 3)
        self.assertEqual(finding.column, 5)
        self.assertEqual(finding.severity, "warning")
        self.assertEqual(finding.code, "SC2086")
        self.assertEqual(finding.message, "Quote this to prevent word splitting.")

    def test_windows_path_preserved(self) -> None:
        line = r"C:\scripts\foo.sh:1:1: error: Bad syntax. [SC1009]"
        finding = shell_lint.parse_shellcheck_line(line)
        assert finding is not None
        self.assertEqual(finding.path, r"C:\scripts\foo.sh")

    def test_non_matching_lines(self) -> None:
        parse = shell_lint.parse_shellcheck_line
        self.assertIsNone(parse(""))
        self.assertIsNone(parse("In foo.sh line 3:"))
        self.assertIsNone(parse("[SC2086]"))
        self.assertIsNone(parse("no-open]"))
        self.assertIsNone(parse("foo.sh:1:1: warning: msg [NOTSC]"))
        self.assertIsNone(parse("foo.sh:1:1: warning: msg [SC]"))
        self.assertIsNone(parse("foo.sh:1:1: warning: msg[SC2086]"))
        self.assertIsNone(parse("not a finding [SC2086]"))

    def test_rejects_oversized_and_non_ascii_line_column_tokens(self) -> None:
        parse = shell_lint.parse_shellcheck_line
        huge = "9" * 4400
        self.assertIsNone(parse(f"foo.sh:{huge}:1: warning: msg [SC2086]"))
        self.assertIsNone(parse(f"foo.sh:1:{huge}: warning: msg [SC2086]"))
        self.assertIsNone(parse("foo.sh:\u0661:1: warning: msg [SC2086]"))
        self.assertIsNone(parse("foo.sh:1:\u0661: warning: msg [SC2086]"))

    def test_long_whitespace_non_matching_line_is_linear(self) -> None:
        """Whitespace-heavy lines (including SC-suffixed ones) stay linear in _GCC_HEAD_RE."""
        parse = shell_lint.parse_shellcheck_line
        self.assertIsNone(parse("a.sh:1:1: warning: " + " " * 50_000 + "x"))
        self.assertIsNone(parse(" " * 50_000))
        self.assertIsNone(parse("x" + " " * 50_000 + " [SC2086]"))
        parsed = parse("a.sh:1:1: warning: msg" + " " * 50_000 + " [SC2086]")
        assert parsed is not None
        self.assertEqual(parsed.code, "SC2086")


class TestTimeoutBound(unittest.TestCase):
    """The shellcheck call must be bounded, and firing must be exit 2, not clean."""

    def _make_script(self, tmp: str) -> Path:
        path = Path(tmp) / "s.sh"
        path.write_text(
            "#!/usr/bin/env bash\necho hi\n", encoding="utf-8", newline="\n"
        )
        return path

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = shell_lint.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_default_bound_reaches_the_seam(self) -> None:
        with mock.patch.object(
            shell_lint, "_run_shellcheck", return_value=(0, "")
        ) as fake:
            shell_lint.lint_paths([Path("a.sh")])
        self.assertEqual(fake.call_args.args[2], shell_lint.DEFAULT_TIMEOUT_SECONDS)

    def test_explicit_bound_reaches_the_seam(self) -> None:
        with mock.patch.object(
            shell_lint, "_run_shellcheck", return_value=(0, "")
        ) as fake:
            shell_lint.lint_paths([Path("a.sh")], timeout=4.5)
        self.assertEqual(fake.call_args.args[2], 4.5)

    def test_timeout_is_could_not_run_not_a_clean_pass(self) -> None:
        """Exit 0 here would claim shellcheck found nothing; it never finished."""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            with mock.patch.object(
                shell_lint,
                "_run_shellcheck",
                side_effect=subprocess.TimeoutExpired(cmd="shellcheck", timeout=1.0),
            ):
                code, out, err = self._run(["--path", str(path)])
        self.assertEqual(code, 2)  # the could-not-run channel, same as a missing binary
        self.assertIn("ERROR:", err)
        self.assertIn("could-not-run", err)
        self.assertEqual(out, "")  # no findings report implying a verdict was reached

    def test_cli_bound_reaches_the_seam(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            with mock.patch.object(
                shell_lint, "_run_shellcheck", return_value=(0, "")
            ) as fake:
                code, _, _ = self._run(
                    ["--path", str(path), "--timeout-seconds", "17.5"]
                )
        self.assertEqual(code, 0)
        self.assertEqual(fake.call_args.args[2], 17.5)

    def test_timeout_option_is_documented_in_help(self) -> None:
        text = " ".join(shell_lint.build_parser().format_help().split())
        self.assertIn("--timeout-seconds", text)
        # Rendered from the live default= by the formatter, never hardcoded in help=.
        self.assertIn(f"default: {shell_lint.DEFAULT_TIMEOUT_SECONDS}", text)


class TestSecurityHardening(unittest.TestCase):
    """Regression tests for option injection, exit-code validation, and memory limits."""

    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = shell_lint.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_build_shellcheck_args_inserts_end_of_options(self) -> None:
        paths = [Path("-V"), Path("--bad-opt"), Path("-eSC2086"), Path("ok.sh")]
        argv = shell_lint.build_shellcheck_args("shellcheck", paths)
        self.assertEqual(
            argv,
            [
                "shellcheck",
                shell_lint.GCC_FORMAT_FLAG,
                shell_lint.FOLLOW_SOURCES_FLAG,
                "--",
                "-V",
                "--bad-opt",
                "-eSC2086",
                "ok.sh",
            ],
        )

    def test_judge_batch_rejects_disagreeing_status_and_output(self) -> None:
        # Clean status with findings is a contradiction.
        with mock.patch.object(
            shell_lint,
            "_run_shellcheck",
            return_value=(0, "a.sh:1:1: warning: msg [SC2086]\n"),
        ):
            with self.assertRaises(shell_lint.CouldNotRun):
                shell_lint.lint_paths([Path("a.sh")])
        # Clean status with non-empty unparsed output (e.g. SHELLCHECK_OPTS=-f json -> []).
        with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "[]\n")):
            with self.assertRaises(shell_lint.CouldNotRun):
                shell_lint.lint_paths([Path("a.sh")])
        # Findings status with zero parsed gcc lines (e.g. JSON output).
        with mock.patch.object(
            shell_lint, "_run_shellcheck", return_value=(1, '[{"file":"a.sh"}]\n')
        ):
            with self.assertRaises(shell_lint.CouldNotRun):
                shell_lint.lint_paths([Path("a.sh")])

    def test_judge_batch_rejects_partial_error_and_signal_statuses(self) -> None:
        for status, output in (
            (2, "a.sh: openFile: does not exist\n"),
            (3, "unrecognized option `--bad-opt'\n"),
            (4, "Unknown format\n"),
            (99, ""),
            (-9, ""),
        ):
            with self.subTest(status=status):
                with mock.patch.object(
                    shell_lint, "_run_shellcheck", return_value=(status, output)
                ):
                    with self.assertRaises(shell_lint.CouldNotRun):
                        shell_lint.lint_paths([Path("a.sh")])

    def test_main_exits_2_on_could_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.sh"
            path.write_text("#!/bin/sh\necho hi\n", encoding="utf-8", newline="\n")
            with mock.patch.object(
                shell_lint,
                "_run_shellcheck",
                return_value=(3, "bad option\n"),
            ):
                code, out, err = self._run_main(["--path", str(path)])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("ERROR:", err)

    def test_memory_limit_for_platforms(self) -> None:
        self.assertEqual(shell_lint.memory_limit_for("darwin"), 2 << 30)
        self.assertEqual(shell_lint.memory_limit_for("linux"), 2 << 30)
        self.assertEqual(shell_lint.memory_limit_for("win32"), 2 << 30)
        self.assertIsNone(shell_lint.memory_limit_for("sunos5"))

    def test_resolve_shellcheck_non_windows_uses_which(self) -> None:
        with mock.patch("shutil.which", return_value="/usr/bin/shellcheck"):
            self.assertEqual(
                shell_lint.resolve_shellcheck("shellcheck", platform="linux"),
                "/usr/bin/shellcheck",
            )
        with mock.patch("shutil.which", return_value=None):
            self.assertEqual(
                shell_lint.resolve_shellcheck("shellcheck", platform="linux"),
                "shellcheck",
            )

    def test_main_exits_2_on_memory_limit_and_watch_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.sh"
            path.write_text("#!/bin/sh\necho hi\n", encoding="utf-8", newline="\n")
            for exc in (
                bounded_run.MemoryLimitExceeded(
                    cmd=["shellcheck"], limit=2 << 30, peak=3 << 30
                ),
                bounded_run.MemoryWatchFailed(cmd=["shellcheck"], limit=2 << 30),
            ):
                with self.subTest(exc=type(exc).__name__):
                    with mock.patch.object(
                        shell_lint, "_run_shellcheck", side_effect=exc
                    ):
                        code, out, err = self._run_main(["--path", str(path)])
                    self.assertEqual(code, 2)
                    self.assertEqual(out, "")
                    self.assertIn("ERROR:", err)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck is not on PATH")
    def test_live_dash_filenames_and_shellcheck_opts_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("-V", "--bad-opt", "-eSC2086"):
                (root / name).write_text(
                    "#!/bin/sh\necho $UNQUOTED\n", encoding="utf-8", newline="\n"
                )
            (root / "target.sh").write_text(
                "#!/bin/sh\necho $UNQUOTED\n", encoding="utf-8", newline="\n"
            )
            previous = Path.cwd()
            os.chdir(root)
            try:
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("SHELLCHECK_OPTS", None)
                    code, out, err = self._run_main(["--path", "."])
                self.assertEqual(code, 1, err)
                self.assertIn("SC2086", out)
                self.assertIn("target.sh", out)
                # SHELLCHECK_OPTS=-f json must fail closed with exit 2.
                with mock.patch.dict(os.environ, {"SHELLCHECK_OPTS": "-f json"}):
                    code_json, _out_json, err_json = self._run_main(
                        ["--path", "target.sh"]
                    )
                self.assertEqual(code_json, 2, err_json)
            finally:
                os.chdir(previous)

    def test_shellcheck_opts_fails_closed_even_for_suppressing_flags(self) -> None:
        """Any non-empty SHELLCHECK_OPTS must raise CouldNotRun (exit 2)."""
        with mock.patch.dict(os.environ, {"SHELLCHECK_OPTS": "-e SC2086"}):
            with mock.patch.object(
                shell_lint, "_run_shellcheck", return_value=(0, "")
            ) as fake:
                with self.assertRaises(shell_lint.CouldNotRun):
                    shell_lint.lint_paths([Path("a.sh")])
                fake.assert_not_called()

    def test_cmd_shim_rejects_metacharacters_in_paths(self) -> None:
        """cmd.exe-parsed invocations must reject cmd.exe metacharacters."""
        with mock.patch.dict(os.environ, {"SHELLCHECK_OPTS": ""}):
            with mock.patch.object(
                shell_lint, "_run_shellcheck", return_value=(0, "")
            ) as fake:
                with self.assertRaises(shell_lint.CouldNotRun):
                    shell_lint.lint_paths(
                        [Path("evil&calc.sh")], shellcheck=r"C:\tools\shellcheck.cmd"
                    )
                fake.assert_not_called()
                # Safe paths with a .cmd shim are allowed.
                self.assertEqual(
                    shell_lint.lint_paths(
                        [Path("clean.sh")], shellcheck=r"C:\tools\shellcheck.cmd"
                    ),
                    [],
                )

    def test_cmd_shim_guard_blocks_cmd_variants_ads_trailing_and_comspec(self) -> None:
        """Guard blocks cmd/cmd.exe, %COMSPEC%, NTFS ADS, trailing dots/spaces, and device prefixes."""
        metachar_paths = [Path("a&calc.sh")]
        cmd_variants = (
            "cmd",
            "cmd.exe",
            "CMD.EXE",
            "%COMSPEC%",
            "%comspec%",
            r"C:\Windows\System32\cmd.exe",
            "sc.cmd.",
            "sc.cmd ",
            "sc.cmd::$DATA",
            "sc.bat::$DATA",
            "cmd.exe.",
            "cmd.exe::$DATA",
            r"C:\custom\mysh.exe",
            r"\\?\C:\custom\mysh.exe",
            r"\\.\C:\custom\mysh.exe",
            "mysh.exe",
        )
        for exe in cmd_variants:
            with self.subTest(exe=exe):
                with self.assertRaises(shell_lint.CouldNotRun):
                    shell_lint.shellcheck_argv.reject_cmd_shim_metachars(
                        exe, metachar_paths, comspec=r"C:\custom\mysh.exe"
                    )

    def test_cmd_shim_guard_blocks_metachars_in_executable_path(self) -> None:
        """Guard checks the executable path itself for cmd.exe metacharacters."""
        with self.assertRaises(shell_lint.CouldNotRun):
            shell_lint.shellcheck_argv.reject_cmd_shim_metachars(
                r"C:\dir&evil\sc.cmd", [Path("safe.sh")], comspec=""
            )

    def test_cmd_shim_guard_allows_safe_paths_and_non_cmd_executables(self) -> None:
        """Safe paths under a shim and non-cmd executables with & in path pass."""
        guard = shell_lint.shellcheck_argv.reject_cmd_shim_metachars
        guard("sc.cmd", [Path("safe.sh")], comspec="")
        guard("shellcheck", [Path("a&b.sh")], comspec=r"C:\Windows\System32\cmd.exe")
        guard("", [Path("a&b.sh")], comspec="")
        guard(r"C:\tools\shellcheck.exe", [Path("a&b.sh")], comspec="")
        guard("C:sc.exe", [Path("a&b.sh")], comspec="")

    def test_windows_path_normalization_handles_segment_ads_and_dot_segments(
        self,
    ) -> None:
        """is_cmd_invoked_executable delegates to argv_budget (ADS, dots, UNC, rootedness)."""
        is_cmd = shell_lint.shellcheck_argv.is_cmd_invoked_executable
        self.assertTrue(is_cmd(r"C:\a:stream\mysh.exe", comspec=r"C:\a\mysh.exe"))
        self.assertFalse(is_cmd(r"C:\a:stream\mysh.exe", comspec=r"C:\stream\mysh.exe"))
        self.assertTrue(
            is_cmd(r"\\?\UNC\server\share\mysh.exe", comspec=r"\\server\share\mysh.exe")
        )
        self.assertFalse(is_cmd(r"\custom\mysh.exe", comspec=r"custom\mysh.exe"))

    def test_resolve_shellcheck_handles_explicit_posix_and_win32_without_cwd(
        self,
    ) -> None:
        """resolve_shellcheck resolves bare names on PATH and skips Windows CWD."""
        self.assertEqual(
            shell_lint.resolve_shellcheck("/usr/bin/shellcheck", platform="linux"),
            "/usr/bin/shellcheck",
        )
        with mock.patch.object(os, "altsep", "\\"):
            self.assertEqual(
                shell_lint.resolve_shellcheck(r"dir\shellcheck.exe", platform="win32"),
                r"dir\shellcheck.exe",
            )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cwd_dir = root / "cwd"
            rel_sub = cwd_dir / "sub"
            bin_dir = root / "bin"
            cwd_dir.mkdir()
            rel_sub.mkdir()
            bin_dir.mkdir()
            (cwd_dir / "shellcheck.CMD").write_text("", encoding="utf-8", newline="\n")
            (rel_sub / "shellcheck.CMD").write_text("", encoding="utf-8", newline="\n")
            real_shim = bin_dir / "shellcheck.CMD"
            real_shim.write_text("", encoding="utf-8", newline="\n")
            path_env = os.pathsep.join(
                ["", ".", ".\\", "./", "sub", "C:", r"sub\..", str(bin_dir)]
            )
            prev_cwd = os.getcwd()
            os.chdir(cwd_dir)
            try:
                with mock.patch.dict(
                    os.environ,
                    {"PATH": path_env, "PATHEXT": os.pathsep.join([".EXE", ".CMD"])},
                ):
                    self.assertEqual(
                        shell_lint.resolve_shellcheck("C:shellcheck", platform="win32"),
                        "C:shellcheck",
                    )
                    self.assertEqual(
                        shell_lint.resolve_shellcheck("shellcheck", platform="win32"),
                        str(real_shim),
                    )
                    self.assertEqual(
                        shell_lint.resolve_shellcheck(
                            "shellcheck.CMD", platform="win32"
                        ),
                        str(real_shim),
                    )
                    self.assertEqual(
                        shell_lint.resolve_shellcheck("missing_sc", platform="win32"),
                        "missing_sc",
                    )
                    with self.assertRaises(FileNotFoundError):
                        shell_lint.require_resolved_shellcheck(
                            "missing_sc", platform="win32"
                        )
                    self.assertEqual(
                        shell_lint.require_resolved_shellcheck(
                            "shellcheck", platform="win32"
                        ),
                        str(real_shim),
                    )
                with mock.patch("shutil.which", return_value=None):
                    self.assertEqual(
                        shell_lint.require_resolved_shellcheck(
                            "missing_sc", platform="linux"
                        ),
                        "missing_sc",
                    )
            finally:
                os.chdir(prev_cwd)

    def test_resolve_shellcheck_skips_posix_and_drive_relative_path_entries_on_nt(
        self,
    ) -> None:
        """On Windows hosts, /tools, /, \\tools, and C:tools are skipped on PATH."""
        valid_dir = r"C:\valid_tools"
        expected = os.path.join(valid_dir, "shellcheck.EXE")
        checked: list[str] = []

        def fake_isfile(candidate: str) -> bool:
            checked.append(candidate)
            return candidate == expected or not candidate.startswith(valid_dir)

        # A drive letter holds the POSIX separator, so the Windows one is pinned as well.
        path_env = ";".join(["/tools", "/", r"\tools", "C:tools", valid_dir])
        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(os, "pathsep", ";"),
            mock.patch.object(shell_lint.shellcheck_argv, "Path", PureWindowsPath),
            mock.patch("os.path.isfile", side_effect=fake_isfile),
            mock.patch.dict(os.environ, {"PATH": path_env, "PATHEXT": ".EXE;.CMD"}),
        ):
            resolved = shell_lint.resolve_shellcheck("shellcheck", platform="win32")
        self.assertEqual(resolved, expected)
        self.assertEqual(checked, [expected])

    def test_combine_output_separates_non_empty_streams_with_newline(self) -> None:
        """stdout lacking a trailing newline must not weld onto stderr."""
        self.assertEqual(shell_lint.combine_output("a", "b"), "a\nb")
        self.assertEqual(shell_lint.combine_output("a\n", "b"), "a\nb")
        self.assertEqual(shell_lint.combine_output("", "b"), "b")
