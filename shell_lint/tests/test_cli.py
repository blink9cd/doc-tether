"""Grouped suite: the command-line surface -- exit codes, rendering, and config.

Everything a caller observes rather than computes: what `main` returns, how findings render
in text and JSON, the pyproject `[tool.shell_lint]` excludes and their untrusted-config
refusal, and the two wiring pins (the help formatter it binds, and the nothing-examined
caveat). `_run_main` lives here because only the config tests drive main through argv.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above
import help_formatter  # noqa: E402 - position only; keep below the subject import

# shell_lint's import runs its sys.path bootstrap, so this resolves after it.
import pyproject_config  # noqa: E402 - position only; keep below the subject import


class TestMain(unittest.TestCase):
    """main wires discovery + lint + format into the 0/1/2 exit contract."""

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = shell_lint.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _make_script(self, tmp: str, name: str = "a.sh") -> Path:
        path = Path(tmp) / name
        path.write_text("echo hi\n", encoding="utf-8", newline="\n")
        return path

    def test_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")):
                code, out, _ = self._run(["--path", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("0 finding(s).", out)

    def test_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            output = f"{path}:1:6: warning: Double quote. [SC2086]\n"
            with mock.patch.object(
                shell_lint, "_run_shellcheck", return_value=(1, output)
            ):
                code, out, _ = self._run(["--path", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("SC2086", out)

    def test_json_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")):
                code, out, _ = self._run(["--path", str(path), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])

    def test_missing_shellcheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            with mock.patch.object(
                shell_lint, "_run_shellcheck", side_effect=FileNotFoundError()
            ):
                code, _, err = self._run(["--path", str(path), "--shellcheck", "nope"])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err)

    def test_nonexistent_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.sh"
            with self.assertRaises(SystemExit) as ctx:
                self._run(["--path", str(missing)])
        self.assertEqual(ctx.exception.code, 2)

    def test_missing_required_path(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            self._run([])
        self.assertEqual(ctx.exception.code, 2)

    def test_nul_byte_in_path_or_exclude_is_exit_2(self) -> None:
        """NUL bytes or symlink loops in --path or --exclude must exit 2."""
        code, _out, err = self._run(["--path", "bad\x00.sh"])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err)
        with tempfile.TemporaryDirectory() as tmp:
            path = self._make_script(tmp)
            code2, _out2, err2 = self._run(
                ["--path", str(path), "--exclude", "bad\x00dir"]
            )
            self.assertEqual(code2, 2)
            self.assertIn("ERROR:", err2)
            with mock.patch.object(Path, "exists", side_effect=OSError("loop")):
                code3, _out3, err3 = self._run(["--path", str(path)])
            self.assertEqual(code3, 2)
            self.assertIn("ERROR:", err3)
            with mock.patch.object(Path, "resolve", side_effect=RuntimeError("loop")):
                code4, _out4, err4 = self._run(
                    ["--path", str(path), "--exclude", str(path)]
                )
            self.assertEqual(code4, 2)
            self.assertIn("ERROR:", err4)

    def test_directory_with_exclude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_script(tmp, "a.sh")
            self._make_script(tmp, "skip.sh")
            with mock.patch.object(
                shell_lint, "_run_shellcheck", return_value=(0, "")
            ) as fake:
                code, _, _ = self._run(
                    ["--path", str(root), "--exclude", str(root / "skip.sh")]
                )
        self.assertEqual(code, 0)
        passed = list(fake.call_args.args[1])
        self.assertEqual([p.name for p in passed], ["a.sh"])


class TestFormatFindings(unittest.TestCase):
    """format_findings renders text (with a summary) or a JSON array."""

    def _findings(self) -> list[shell_lint.Finding]:
        return [
            shell_lint.Finding("a.sh", 1, 1, "warning", "SC2086", "msg one"),
            shell_lint.Finding("b.sh", 2, 3, "error", "SC1009", "msg two"),
        ]

    def test_text_with_findings(self) -> None:
        out = shell_lint.format_findings(self._findings(), 2, as_json=False)
        lines = out.splitlines()
        self.assertEqual(lines[0], "a.sh:1:1: warning: msg one [SC2086]")
        self.assertEqual(lines[1], "b.sh:2:3: error: msg two [SC1009]")
        self.assertEqual(lines[-1], "Checked 2 file(s): 2 finding(s).")

    def test_text_no_findings(self) -> None:
        out = shell_lint.format_findings([], 3, as_json=False)
        self.assertEqual(out, "Checked 3 file(s): 0 finding(s).")

    def test_json_with_findings(self) -> None:
        out = shell_lint.format_findings(self._findings(), 2, as_json=True)
        data = json.loads(out)
        self.assertEqual(len(data), 2)
        self.assertEqual(
            set(data[0]),
            {"path", "line", "column", "severity", "code", "message"},
        )

    def test_json_empty(self) -> None:
        self.assertEqual(shell_lint.format_findings([], 0, as_json=True), "[]")


def _run_main(argv: list[Path | str]) -> tuple[int, str, str]:
    """Run shell_lint.main capturing (exit, stdout, stderr)."""
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = shell_lint.main(
                ["--path", str(argv[0]), *[str(a) for a in argv[1:]]]
            )
    except SystemExit as exc:  # parser.error path
        return int(exc.code or 0), out.getvalue(), err.getvalue()
    return code, out.getvalue(), err.getvalue()


# The walk to the nearest pyproject, the parse, the list-of-strings validation and the
# resolve-against-the-file's-own-directory rule moved to pyproject_config and are pinned
# by ITS suite -- including the branches this class used to duplicate: a non-list value,
# a non-string member, and a non-dict `tool`. The old `stop=` ceiling went with them: it
# existed so a real-tree test would not climb into a real pyproject, and faked seams mean
# these tests never touch one.
class TestConfigExcludes(unittest.TestCase):
    """[tool.shell_lint] standing excludes: which key, which container, fail-loud."""

    _BASE = Path("/proj").resolve()

    def _seams(
        self, body: str
    ) -> tuple[pyproject_config.IsFileFn, pyproject_config.ReadTextFn]:
        """Seams presenting a single pyproject at ``/proj`` holding *body*."""
        return (lambda p: p == self._BASE / "pyproject.toml"), (lambda _p: body)

    def test_no_pyproject_returns_empty(self) -> None:
        self.assertEqual(
            shell_lint.read_config_excludes(
                self._BASE, is_file=lambda _p: False, read_text=lambda _p: ""
            ),
            (),
        )

    def test_the_exclude_key_resolves_in_configured_order(self) -> None:
        """exclude is an ordered tuple, not a set: the walk prunes in the order given."""
        is_file, read_text = self._seams(
            '[tool.shell_lint]\nexclude = ["vendor", "scratch"]\n'
        )
        self.assertEqual(
            shell_lint.read_config_excludes(
                self._BASE / "sub", is_file=is_file, read_text=read_text
            ),
            ((self._BASE / "vendor").resolve(), (self._BASE / "scratch").resolve()),
        )

    def test_another_tools_table_is_not_read_as_ours(self) -> None:
        is_file, read_text = self._seams('[tool.other]\nexclude = ["vendor"]\n')
        self.assertEqual(
            shell_lint.read_config_excludes(
                self._BASE, is_file=is_file, read_text=read_text
            ),
            (),
        )

    def test_malformed_toml_raises_the_shared_error(self) -> None:
        """The exit-2 class is pyproject_config's, so main must catch THAT one."""
        is_file, read_text = self._seams("[tool.shell_lint\n")
        with self.assertRaises(pyproject_config.ConfigError):
            shell_lint.read_config_excludes(
                self._BASE, is_file=is_file, read_text=read_text
            )

    def test_main_applies_config_exclude(self) -> None:
        # A discoverable file under an excluded dir must be skipped (exit 0).
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "pyproject.toml").write_text(
                '[tool.shell_lint]\nexclude = ["vendor"]\n',
                encoding="utf-8",
                newline="\n",
            )
            vendor = base / "vendor"
            vendor.mkdir()
            (vendor / "x.sh").write_text(
                "#!/bin/bash\necho ok\n", encoding="utf-8", newline="\n"
            )
            code, _out, _err = _run_main([base])
            self.assertEqual(code, 0)

    def test_main_malformed_config_is_exit_2(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "pyproject.toml").write_text(
                "[tool.shell_lint\n", encoding="utf-8", newline="\n"
            )
            code, _out, err = _run_main([base])
            self.assertEqual(code, 2)
            self.assertIn("ERROR:", err)


class ReqAwareFormatterWiringTest(unittest.TestCase):
    """Assert the parser is WIRED to the shared formatter, not that it re-implements it.

    Why this is not a rendering assertion: ``help_formatter.md``, "The version trap".
    """

    def test_parser_uses_the_shared_formatter(self) -> None:
        formatter_class = shell_lint.build_parser().formatter_class
        self.assertIs(formatter_class, help_formatter.ReqAwareDefaultsFormatter)


class NothingExaminedWiringTest(unittest.TestCase):
    """The gate must SAY it examined nothing when the excludes hid every candidate.

    A bare "0 checked" + PASS is indistinguishable from a verified-clean run, so an
    exclude broader than its author meant would report a clean gate forever. The wording
    and the when-to-speak rule are tested exhaustively in nothing_examined's own suite; this
    only pins that this tool WIRES them into its report.
    """

    def test_report_names_the_hidden_count(self) -> None:
        text = shell_lint.format_findings([], 0, as_json=False, hidden=3)
        self.assertIn("NOTHING EXAMINED", text)
        self.assertIn("file(s)", text)

    def test_report_is_silent_when_nothing_was_hidden(self) -> None:
        text = shell_lint.format_findings([], 0, as_json=False, hidden=0)
        self.assertNotIn("NOTHING EXAMINED", text)


class UntrustedTextEscapingTests(unittest.TestCase):
    """Untrusted paths and shellcheck messages are escaped before reaching a terminal."""

    _HOSTILE = "\x1b[31m\u202e"
    _SPELLED = "\\x1b[31m\\u202e"

    def test_format_findings_escapes_control_and_bidi_chars_in_text_mode(self) -> None:
        finding = shell_lint.Finding(
            path=f"dir/{self._HOSTILE}.sh",
            line=3,
            column=2,
            severity="warning",
            code="SC2086",
            message=f"Quote{self._HOSTILE} it\u2028now.",
        )
        text = shell_lint.format_findings([finding], 1, as_json=False)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertNotIn("\u2028", text)
        self.assertIn(
            f"dir/{self._SPELLED}.sh:3:2: warning: Quote{self._SPELLED} it\\u2028now. [SC2086]",
            text,
        )
        parsed = json.loads(shell_lint.format_findings([finding], 1, as_json=True))
        self.assertEqual(parsed[0]["path"], finding.path)
        self.assertEqual(parsed[0]["message"], finding.message)

    def test_main_escapes_control_chars_in_error_output(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "ok.sh"
            script.write_text("#!/bin/bash\necho ok\n", encoding="utf-8", newline="\n")
            with mock.patch.object(
                shell_lint,
                "lint_paths",
                side_effect=shell_lint.CouldNotRun(
                    f"boom{self._HOSTILE}\nsecond\u2028line"
                ),
            ):
                code, _out, err = _run_main([script])
        self.assertEqual(code, 2)
        self.assertNotIn("\x1b", err)
        self.assertNotIn("\u202e", err)
        self.assertNotIn("\u2028", err)
        self.assertIn(f"boom{self._SPELLED}", err)
        self.assertIn("second\\u2028line", err)

    def test_main_escapes_control_chars_in_nonexistent_path_error(self) -> None:
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / f"missing_{self._HOSTILE}.sh"
            code, _out, err = _run_main([missing])
        self.assertEqual(code, 2)
        self.assertNotIn("\x1b", err)
        self.assertNotIn("\u202e", err)
        self.assertIn(f"missing_{self._SPELLED}.sh", err)

    def test_main_escapes_newline_in_config_error(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "ok.sh"
            script.write_text("#!/bin/bash\necho ok\n", encoding="utf-8", newline="\n")
            with mock.patch.object(
                shell_lint,
                "read_config_excludes",
                side_effect=shell_lint.ConfigError("bad\nsecond"),
            ):
                code, _out, err = _run_main([script])
        self.assertEqual(code, 2)
        self.assertEqual(err.splitlines(), ["ERROR: bad\\x0asecond"])

    def test_invalid_timeout_seconds_exits_2(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "ok.sh"
            script.write_text("#!/bin/bash\necho ok\n", encoding="utf-8", newline="\n")
            for bad in ("0", "-1", "nan", "inf", "notanumber"):
                with self.subTest(timeout=bad):
                    err = io.StringIO()
                    with (
                        redirect_stdout(io.StringIO()),
                        redirect_stderr(err),
                        self.assertRaises(SystemExit) as ctx,
                    ):
                        shell_lint.main(
                            ["--path", str(script), "--timeout-seconds", bad]
                        )
                    self.assertEqual(ctx.exception.code, 2)

    def test_nul_shellcheck_and_permission_error_exit_2(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "ok.sh"
            script.write_text("#!/bin/bash\necho ok\n", encoding="utf-8", newline="\n")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = shell_lint.main(
                    ["--path", str(script), "--shellcheck", "bad\x00sc"]
                )
            self.assertEqual(code, 2)
            self.assertIn("ERROR:", err.getvalue())
            out2, err2 = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(
                    shell_lint,
                    "_run_shellcheck",
                    side_effect=PermissionError("access denied"),
                ),
                redirect_stdout(out2),
                redirect_stderr(err2),
            ):
                code2 = shell_lint.main(["--path", str(script)])
            self.assertEqual(code2, 2)
            self.assertIn("ERROR:", err2.getvalue())
