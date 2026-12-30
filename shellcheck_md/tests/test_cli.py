"""Grouped suite: the CLI surface, meaning exit codes, options, and the --help contract.

main()'s three exit codes and the parser's binding to the shared help formatter. A failure
here is about what the process reports, not about what it computed.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shellcheck_md as sut  # noqa: E402 - import follows the sys.path bootstrap above
import help_formatter  # noqa: E402 - position only; keep below the subject import


class MainTests(unittest.TestCase):
    @staticmethod
    def _write_md(directory: str, body: str) -> None:
        (Path(directory) / "x.md").write_text(body, encoding="utf-8", newline="")

    def test_main_returns_one_on_findings(self) -> None:
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return 1, f"{paths[0]}:2:1: warning: Issue. [SC1234]\n"

        with tempfile.TemporaryDirectory() as directory:
            self._write_md(directory, "```bash\nbad\n```\n")
            with (
                mock.patch.object(sut, "_run_shellcheck", fake),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                self.assertEqual(sut.main(["--root", directory]), 1)

    def test_main_returns_zero_when_clean(self) -> None:
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return 0, ""

        with tempfile.TemporaryDirectory() as directory:
            self._write_md(directory, "```bash\necho ok\n```\n")
            with (
                mock.patch.object(sut, "_run_shellcheck", fake),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                self.assertEqual(sut.main(["--root", directory, "--lang", "bash"]), 0)

    def test_main_honors_exclude(self) -> None:
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return 1, "".join(f"{p}:2:1: warning: Issue. [SC1234]\n" for p in paths)

        with tempfile.TemporaryDirectory() as directory:
            self._write_md(directory, "```bash\nbad\n```\n")  # writes x.md
            with (
                mock.patch.object(sut, "_run_shellcheck", fake),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                code = sut.main(
                    ["--root", directory, "--exclude", str(Path(directory) / "x.md")]
                )
            # The only Markdown file is excluded -> no blocks -> clean exit.
            self.assertEqual(code, 0)

    def test_main_absent_shellcheck_is_exit_2(self) -> None:
        # A missing shellcheck backend + a bash fence -> exit 2 ("could not run"), never a
        # traceback (regression: main used to let FileNotFoundError escape). It
        # matters on a fresh box (e.g. macOS before `brew install shellcheck`).
        def fake(_exe: str, _paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            raise FileNotFoundError("shellcheck")

        with tempfile.TemporaryDirectory() as directory:
            self._write_md(directory, "```bash\necho hi\n```\n")
            with (
                mock.patch.object(sut, "_run_shellcheck", fake),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()) as err,
            ):
                code = sut.main(["--root", directory])
        self.assertEqual(code, 2)
        self.assertIn("could not run shellcheck", err.getvalue())

    def test_main_nonexistent_or_file_root_is_exit_2(self) -> None:
        """--root must name an existing directory."""
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing"
            md = Path(directory) / "x.md"
            md.write_text("# x\n", encoding="utf-8", newline="\n")
            for target in (missing, md):
                with self.subTest(target=target.name):
                    with (
                        mock.patch("sys.stdout", io.StringIO()),
                        mock.patch("sys.stderr", io.StringIO()) as err,
                    ):
                        code = sut.main(["--root", str(target)])
                    self.assertEqual(code, 2)
                    self.assertIn("ERROR:", err.getvalue())

    def test_invalid_timeout_seconds_is_exit_2(self) -> None:
        """--timeout-seconds must be a finite positive float."""
        with tempfile.TemporaryDirectory() as directory:
            for bad in ("0", "-1", "nan", "inf", "not-a-float"):
                with self.subTest(timeout=bad):
                    with mock.patch("sys.stderr", io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx:
                            sut.main(["--root", directory, "--timeout-seconds", bad])
                    self.assertEqual(ctx.exception.code, 2)

    def test_invalid_glob_pattern_is_exit_2(self) -> None:
        """--glob must reject absolute paths and '..' traversal."""
        with tempfile.TemporaryDirectory() as directory:
            for bad in ("/etc/*.md", "../*.md", "sub/../../x.md"):
                with self.subTest(glob=bad):
                    with (
                        mock.patch("sys.stdout", io.StringIO()),
                        mock.patch("sys.stderr", io.StringIO()) as err,
                    ):
                        code = sut.main(["--root", directory, "--glob", bad])
                    self.assertEqual(code, 2)
                    self.assertIn("ERROR:", err.getvalue())


class FormatterWiringTest(unittest.TestCase):
    """Assert the parser is wired to the shared formatter, not that it re-implements it.

    Why this is not a rendering assertion: ``help_formatter.md``, "The version trap".
    """

    def test_parser_uses_the_shared_formatter(self) -> None:
        formatter_class = sut.build_parser().formatter_class
        self.assertIs(formatter_class, help_formatter.UnsetHidingFormatter)


def _help_text() -> str:
    """The rendered --help, whitespace collapsed so wrapping cannot split a phrase."""
    with mock.patch("sys.stdout", io.StringIO()) as out:
        with contextlib.suppress(SystemExit):
            sut.main(["--help"])
    return " ".join(out.getvalue().split())


class HelpTextTests(unittest.TestCase):
    def test_no_option_advertises_an_unset_default(self) -> None:
        text = _help_text()
        self.assertNotIn("(default: None)", text)
        self.assertNotIn("(default: [])", text)

    def test_lang_help_says_what_omitting_it_means(self) -> None:
        text = _help_text()
        self.assertIn("omitting it keeps that set", text)
        self.assertNotIn("None leaves", text)

    def test_usage_prints_files_last(self) -> None:
        # Every argument after --files is a file name, so the usage line that argparse
        # prints puts it last, as the companion doc's synopsis does.
        usage = " ".join(sut.build_parser().format_usage().split())
        self.assertTrue(usage.endswith("[--files FILE [FILE ...]]"), usage)


def _parser_error(argv: list[str]) -> str:
    """The last stderr line argparse prints when it refuses *argv*."""
    with mock.patch("sys.stderr", io.StringIO()) as err:
        with contextlib.suppress(SystemExit):
            sut.main(argv)
    return err.getvalue().strip().splitlines()[-1]


class UsageErrorTests(unittest.TestCase):
    """Neither input and both inputs are different mistakes, so they read differently."""

    def test_neither_input_asks_for_one(self) -> None:
        self.assertTrue(_parser_error([]).endswith("error: give --root or --files"))

    def test_both_inputs_says_not_both(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "x.md"
            md.write_text("# x\n", encoding="utf-8", newline="\n")
            line = _parser_error(["--root", directory, "--files", str(md)])
        self.assertTrue(line.endswith("error: give --root or --files, not both"))


class DefaultShellcheckTests(unittest.TestCase):
    """With no --shellcheck, the copy installed beside this interpreter comes first.

    A pipx install of the package puts shellcheck-py's binary in the environment's own
    scripts directory, which is not on PATH; only the tool's own entry point is linked
    out. Looking there first finds the binary the package brought with it.
    """

    def _seen_executable(self, scripts_dir: str | None, argv: list[str]) -> str:
        seen: list[str] = []

        def fake(exe: str, _paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            seen.append(exe)
            return 0, ""

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "x.md").write_text(
                "```bash\necho hi\n```\n", encoding="utf-8", newline="\n"
            )
            with (
                mock.patch.object(sut, "_run_shellcheck", fake),
                mock.patch.object(sut, "_interpreter_scripts_dir", lambda: scripts_dir),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                sut.main(["--root", directory, *argv])
        return seen[0]

    def test_the_interpreters_own_copy_is_preferred(self) -> None:
        with tempfile.TemporaryDirectory() as scripts:
            name = "shellcheck.exe" if os.name == "nt" else "shellcheck"
            installed = Path(scripts) / name
            installed.write_text("", encoding="utf-8", newline="\n")
            self.assertEqual(self._seen_executable(scripts, []), str(installed))

    def test_without_one_the_name_on_path_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as scripts:
            self.assertEqual(
                self._seen_executable(scripts, []),
                sut.resolve_shellcheck("shellcheck"),
            )

    def test_an_explicit_option_wins(self) -> None:
        with tempfile.TemporaryDirectory() as scripts:
            (Path(scripts) / "shellcheck").write_text(
                "", encoding="utf-8", newline="\n"
            )
            custom = str(Path(scripts) / "mine")
            self.assertEqual(
                self._seen_executable(scripts, ["--shellcheck", custom]), custom
            )

    def test_unresolved_bare_shellcheck_raises_before_spawn_on_win32(self) -> None:
        """Unresolved bare names must fail closed on win32 without spawning CWD binaries."""
        with tempfile.TemporaryDirectory() as directory:
            md_fenced = Path(directory) / "fenced.md"
            md_fenced.write_text(
                "```bash\necho hi\n```\n", encoding="utf-8", newline="\n"
            )
            md_plain = Path(directory) / "plain.md"
            md_plain.write_text("# No fences here\n", encoding="utf-8", newline="\n")
            with (
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.dict(os.environ, {"PATH": ""}, clear=False),
                mock.patch.object(sut, "_run_shellcheck") as fake,
            ):
                # No fences still exits 0 without spawning.
                out, err = io.StringIO(), io.StringIO()
                with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                    code_plain = sut.main(
                        ["--shellcheck", "missing_sc", "--files", str(md_plain)]
                    )
                self.assertEqual(code_plain, 0)
                fake.assert_not_called()
                # Fenced block raises FileNotFoundError -> exit 2 before spawn.
                out2, err2 = io.StringIO(), io.StringIO()
                with mock.patch("sys.stdout", out2), mock.patch("sys.stderr", err2):
                    code_fenced = sut.main(
                        ["--shellcheck", "missing_sc", "--files", str(md_fenced)]
                    )
                self.assertEqual(code_fenced, 2)
                self.assertIn("not found on PATH", err2.getvalue())
                fake.assert_not_called()

    def test_the_resolver_names_the_windows_executable(self) -> None:
        with tempfile.TemporaryDirectory() as scripts:
            exe = Path(scripts) / "shellcheck.exe"
            exe.write_text("", encoding="utf-8", newline="\n")
            self.assertEqual(
                sut.resolve_default_shellcheck(scripts, windows=True), str(exe)
            )
            self.assertEqual(
                sut.resolve_default_shellcheck(scripts, windows=False), "shellcheck"
            )

    def test_no_scripts_directory_falls_back_to_path(self) -> None:
        self.assertEqual(
            sut.resolve_default_shellcheck(None, windows=False), "shellcheck"
        )


class InitScaffoldTests(unittest.TestCase):
    """``--init`` prints starter pre-commit and pyproject config snippets and exits 0."""

    def test_init_prints_pre_commit_and_pyproject_snippets(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sut.main(["--init"])
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        rendered = out.getvalue()
        self.assertIn(".pre-commit-config.yaml", rendered)
        self.assertIn("id: shellcheck-md", rendered)
        self.assertIn("id: cli-doc-consistency", rendered)
        self.assertIn("[tool.shellcheck_md]", rendered)
        self.assertIn("exclude =", rendered)

    def test_init_rejects_root_or_files(self) -> None:
        for argv in (["--init", "--root", "."], ["--init", "--files", "README.md"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with (
                    contextlib.redirect_stderr(err),
                    self.assertRaises(SystemExit) as ctx,
                ):
                    sut.main(argv)
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("--init", err.getvalue())


class ResolveErrorHandlingTests(unittest.TestCase):
    """OS or symlink-loop errors from Path.resolve() exit 2 without a traceback."""

    def test_exclude_resolve_loop_exits_2_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "x.md"
            md.write_text("# ok\n", encoding="utf-8", newline="\n")
            real_resolve = Path.resolve

            def fail_on_loop(self_path: Path, *args: object, **kwargs: object) -> Path:
                if self_path.name == "loop":
                    raise RuntimeError("Symlink loop from loop")
                return real_resolve(self_path)

            err = io.StringIO()
            with (
                mock.patch.object(Path, "resolve", fail_on_loop),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err),
            ):
                code = sut.main(
                    ["--root", directory, "--exclude", str(Path(directory) / "loop")]
                )
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err.getvalue())

    def test_files_resolve_oserror_exits_2_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "x.md"
            md.write_text("# ok\n", encoding="utf-8", newline="\n")
            err = io.StringIO()
            with (
                mock.patch.object(Path, "resolve", side_effect=OSError("loop")),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err),
            ):
                code = sut.main(["--files", str(md)])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err.getvalue())

    def test_root_with_nul_byte_exits_2_cleanly(self) -> None:
        err = io.StringIO()
        with (
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", err),
        ):
            code = sut.main(["--root", "bad\x00root"])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err.getvalue())

    def test_root_is_dir_oserror_or_valueerror_exits_2_cleanly(self) -> None:
        for exc in (ValueError("embedded null byte"), OSError("stat failed")):
            with self.subTest(exc=type(exc).__name__):
                err = io.StringIO()
                with (
                    mock.patch.object(Path, "is_dir", side_effect=exc),
                    mock.patch("sys.stdout", io.StringIO()),
                    mock.patch("sys.stderr", err),
                ):
                    code = sut.main(["--root", "bad"])
                self.assertEqual(code, 2)
                self.assertIn("ERROR:", err.getvalue())

    def test_shellcheck_with_nul_byte_exits_2_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "x.md"
            md.write_text("```bash\necho hi\n```\n", encoding="utf-8", newline="\n")
            err = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err),
            ):
                code = sut.main(["--shellcheck", "bad\x00sc", "--files", str(md)])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", err.getvalue())

    def test_selection_helpers_convert_resolve_errors_to_config_error(self) -> None:
        with mock.patch.object(Path, "resolve", side_effect=RuntimeError("loop")):
            with self.assertRaises(sut.ConfigError):
                sut.should_exclude(Path("a.md"), [Path("b.md")])
            with self.assertRaises(sut.ConfigError):
                sut.discover_markdown_files(Path("."), "**/*.md", [])
            with self.assertRaises(sut.ConfigError):
                sut.select_named_files([Path("a.md")], [])


class DotGatesExclusionTests(unittest.TestCase):
    """Subdirectory excludes in ``.gates.toml`` apply under ``--root`` and ``--files``."""

    def test_dot_gates_subdir_exclude_honored_under_root_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / ".git").mkdir()
            docs = repo / "docs"
            gen = docs / "generated"
            gen.mkdir(parents=True)
            (docs / ".gates.toml").write_text(
                '[shellcheck_md]\nexclude = ["generated"]\n',
                encoding="utf-8",
                newline="\n",
            )
            bad = gen / "bad.md"
            bad.write_text(
                "```bash\necho $unquoted\n```\n", encoding="utf-8", newline="\n"
            )
            good = docs / "good.md"
            good.write_text("# clean\n", encoding="utf-8", newline="\n")
            for argv in (["--root", str(docs)], ["--files", str(bad)]):
                with self.subTest(argv=argv):
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.object(
                            sut, "_run_shellcheck", return_value=(0, "")
                        ) as fake_run,
                        mock.patch("sys.stdout", out),
                        mock.patch("sys.stderr", err),
                    ):
                        code = sut.main(argv)
                    self.assertEqual(code, 0, err.getvalue())
                    fake_run.assert_not_called()

    def test_files_flag_does_not_walk_unrelated_sibling_malformed_dot_gates(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / ".git").mkdir()
            docs = repo / "docs"
            broken = docs / "unrelated_sibling"
            broken.mkdir(parents=True)
            (broken / ".gates.toml").write_text(
                "not = = valid toml\n", encoding="utf-8", newline="\n"
            )
            target = docs / "a.md"
            target.write_text("# clean\n", encoding="utf-8", newline="\n")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                code = sut.main(["--files", str(target)])
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn(
                "Checked 1 Markdown file(s): 0 shellcheck finding(s).", out.getvalue()
            )
