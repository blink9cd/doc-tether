"""Regression tests for cli_doc_consistency hardening (H16, M7, L7)."""

from __future__ import annotations

import ast
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cli_doc_consistency as mod  # noqa: E402 - import follows the sys.path bootstrap above
import clidoc_astcli  # noqa: E402 - follows sys.path bootstrap from cli_doc_consistency
import clidoc_follow  # noqa: E402 - follows sys.path bootstrap from cli_doc_consistency
import clidoc_render  # noqa: E402 - follows sys.path bootstrap from cli_doc_consistency
import clidoc_targets  # noqa: E402 - follows sys.path bootstrap from cli_doc_consistency
from _fixtures import parse_module  # noqa: E402 - beside this module, via top_level_dir


class ReadDocAndRelativeCandidatesTest(unittest.TestCase):
    """H16: _read_doc OSError handling and relative importer resolution."""

    def test_read_doc_oserror_raises_target_error(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        missing = Path(scratch.name) / "missing.md"
        with self.assertRaises(mod.TargetError):
            mod._read_doc(missing)

    def test_module_candidates_resolves_relative_importer(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        pkg = root / "pkg"
        sibling = root / "helper_mod"
        pkg.mkdir()
        sibling.mkdir()
        (pkg / "tool.py").write_text("", encoding="utf-8", newline="\n")
        (sibling / "helper_mod.py").write_text("", encoding="utf-8", newline="\n")
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(pkg)
        candidates = clidoc_targets._module_candidates(Path("tool.py"), "helper_mod")
        self.assertIn(sibling / "helper_mod.py", candidates)


class BoundedWalksAndGraphsTest(unittest.TestCase):
    """M7: class base deduplication, negative memoization, and step budgets."""

    def test_class_bases_deduplicates_duplicate_bases(self) -> None:
        tree = parse_module("class C(A, B, A, B, A):\n    pass\n")
        bases = clidoc_astcli.class_bases(tree)["C"]
        self.assertEqual(len(bases), 2)

    def test_resolves_to_parser_memoizes_negative_diamond_and_enforces_budget(
        self,
    ) -> None:
        # Build a diamond DAG of classes where none derive from ArgumentParser.
        lines = ["class L0:\n    pass\n"]
        for level in range(1, 5):
            prev = f"L{level - 1}"
            lines.append(f"class L{level}a({prev}, {prev}):\n    pass\n")
            lines.append(f"class L{level}b(L{level}a, {prev}):\n    pass\n")
        facts = clidoc_astcli.module_facts("m", parse_module("".join(lines)))
        calls = 0

        def loader(_importer: clidoc_astcli.ModuleFacts, _name: str) -> None:
            nonlocal calls
            calls += 1
            return None

        expr = ast.Name(id="L4b", ctx=ast.Load())
        self.assertFalse(clidoc_astcli.resolves_to_parser(expr, facts, loader))
        # Verify step budget stops traversal when capped low.
        with mock.patch.object(clidoc_astcli, "MAX_RESOLVE_STEPS", 2):
            chain = (
                "class A(argparse.ArgumentParser):\n    pass\n"
                "class B(A):\n    pass\n"
                "class C(B):\n    pass\n"
                "class D(C):\n    pass\n"
            )
            chain_facts = clidoc_astcli.module_facts("c", parse_module(chain))
            self.assertFalse(
                clidoc_astcli.resolves_to_parser(
                    ast.Name(id="D", ctx=ast.Load()), chain_facts, loader
                )
            )

    def test_follow_walk_enforces_step_budget(self) -> None:
        src = (
            "import argparse\n"
            "def f0():\n    p = argparse.ArgumentParser()\n    f1(p)\n"
            "def f1(p):\n    f2(p)\n"
            "def f2(p):\n    other.reg(p)\n"
        )
        other_src = "def reg(p):\n    p.add_argument('--x')\n"
        entry = clidoc_astcli.module_facts("entry", parse_module(src))
        other = clidoc_astcli.module_facts("other", parse_module(other_src))
        # Add import binding for 'other'
        entry_with_imp = clidoc_astcli.module_facts(
            "entry", parse_module("import other\n" + src)
        )

        def loader(
            _imp: clidoc_astcli.ModuleFacts, name: str
        ) -> clidoc_astcli.ModuleFacts | None:
            return other if name == "other" else None

        self.assertEqual(len(clidoc_follow.followed_modules(entry_with_imp, loader)), 1)
        with mock.patch.object(clidoc_follow, "MAX_FOLLOW_STEPS", 2):
            self.assertEqual(
                len(clidoc_follow.followed_modules(entry_with_imp, loader)), 0
            )
        _ = entry


class FileTypeAndSizeBoundTest(unittest.TestCase):
    """M7: regular file checks, escaping symlinks, and file size bounds."""

    def test_size_bound_rejects_oversized_py_and_md(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        py_file = root / "tool.py"
        md_file = root / "tool.md"
        py_file.write_text(
            "import argparse\nargparse.ArgumentParser()\n" + ("# x\n" * 200),
            encoding="utf-8",
            newline="\n",
        )
        md_file.write_text("# doc\n" + ("a" * 500), encoding="utf-8", newline="\n")
        with mock.patch.object(clidoc_targets, "MAX_FILE_BYTES", 100):
            with self.assertRaises(mod.TargetError):
                mod.parse_source(py_file, mod._read_source)
            with self.assertRaises(mod.TargetError):
                mod._read_doc(md_file)

    def test_walk_skips_escaping_symlink_and_non_regular_file(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        root = Path(scratch.name)
        ext = Path(outside.name) / "secret.py"
        ext.write_text(
            "import argparse\nargparse.ArgumentParser()\n",
            encoding="utf-8",
            newline="\n",
        )
        link = root / "escape.py"
        link.symlink_to(ext)
        if hasattr(os, "mkfifo"):
            fifo = root / "pipe.py"
            os.mkfifo(fifo)
            with self.assertRaises(mod.TargetError):
                mod.parse_source(fifo, mod._read_source)
            self.assertIsNotNone(mod._usage_error(fifo, None))
        # In-root symlink to a regular CLI file is followed; broken symlink is skipped.
        real_cli = root / "sub" / "cli.py"
        real_cli.parent.mkdir()
        real_cli.write_text(
            "import argparse\nargparse.ArgumentParser()\n",
            encoding="utf-8",
            newline="\n",
        )
        in_root_link = root / "alias.py"
        in_root_link.symlink_to(real_cli)
        broken_link = root / "broken.py"
        broken_link.symlink_to(root / "does_not_exist.py")
        found = mod.discover_cli_files(root, (), read_text=mod._read_source)
        self.assertEqual(set(found), {real_cli, in_root_link})

    def test_safe_walk_and_resolve_error_paths(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        missing = root / "missing.py"
        self.assertFalse(clidoc_targets._is_safe_walk_file(missing, root))
        with mock.patch.object(
            clidoc_targets.pyproject_config,
            "is_under",
            side_effect=RuntimeError("symlink loop"),
        ):
            self.assertTrue(clidoc_targets._safe_is_under(missing, ()))
        with mock.patch.object(
            Path, "resolve", side_effect=RuntimeError("symlink loop")
        ):
            self.assertIsNone(clidoc_targets._safe_resolve(root))
            with self.assertRaises(mod.TargetError):
                mod.discover_cli_files(root, (), read_text=mod._read_source)


class BoundedHelpOutputTest(unittest.TestCase):
    """M7: --run-help bounds captured output bytes and returns RenderFailure."""

    def test_render_help_returns_failure_on_output_overflow(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        tool = Path(scratch.name) / "chatty.py"
        tool.write_text(
            "import sys\nsys.stdout.write('x' * 50000)\n",
            encoding="utf-8",
            newline="\n",
        )
        with mock.patch.object(clidoc_render, "HELP_MAX_OUTPUT_BYTES", 1024):
            result = mod._render_help(tool, sys.executable)
        self.assertIsInstance(result, mod.RenderFailure)
        assert isinstance(result, mod.RenderFailure)
        self.assertIn("exceeded", result.reason)


class DocReadAndExitCodesTest(unittest.TestCase):
    """M7: custom group defaults, fenced tables, multi-digit and nested exit codes."""

    def test_parse_help_defaults_reads_custom_argument_group(self) -> None:
        help_text = (
            "usage: tool [-h] [--port PORT]\n\n"
            "options:\n"
            "  -h, --help   show this help\n\n"
            "Database:\n"
            "  --port PORT  server port (default: 5432)\n"
        )
        defaults = mod.parse_help_defaults(help_text, group_titles=("Database",))
        self.assertEqual(defaults, {"--port": "5432"})

    def test_parse_md_help_blocks_reads_custom_group_defaults(self) -> None:
        md = (
            "```text\n"
            "usage: tool [-h] [--port PORT]\n\n"
            "options:\n"
            "  -h, --help   show this help\n\n"
            "Database:\n"
            "  --port PORT  server port (default: 5432)\n"
            "```\n"
        )
        tables = mod.parse_md_help_blocks(md, group_titles=("Database",))
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].options.get("--port"), "5432")

    def test_parse_md_arg_tables_ignores_fenced_tables(self) -> None:
        md = (
            "```markdown\n"
            "| Option | Default |\n"
            "| --- | --- |\n"
            "| `--fake` | `1` |\n"
            "```\n"
            "\n"
            "| Option | Default |\n"
            "| --- | --- |\n"
            "| `--real` | `2` |\n"
        )
        tables = mod.parse_md_arg_tables(md)
        self.assertEqual(len(tables), 1)
        self.assertEqual(set(tables[0].options), {"--real"})

    def test_parse_md_exit_codes_multi_digit_and_range(self) -> None:
        md = (
            "## Exit codes\n"
            "- `0`: ok\n"
            "- `124`: timeout\n"
            "- Exit 127 when missing\n"
            "- `255`: max\n"
            "- `256`: out of range\n"
        )
        self.assertEqual(mod.parse_md_exit_codes(md), {0, 124, 127, 255})

    def test_ast_exit_codes_skips_nested_defs_and_non_return_positions(self) -> None:
        tree = parse_module(
            """
            import sys
            def main():
                def helper():
                    return 42
                class Inner:
                    def method(self):
                        return 99
                x = [10, 20]
                if len(x) > 5:
                    return 2
                if not x:
                    return
                return 1 if x[0] else 0
            sys.exit(127 if False else 0)
            """
        )
        self.assertEqual(mod.ast_exit_codes(tree), {0, 1, 2, 127})


class ErrorEscapingAndSymlinkLoopTest(unittest.TestCase):
    """L7: symlink loop handling and control-char escaping on stderr and _ascii_line."""

    def test_ascii_line_escapes_control_chars(self) -> None:
        escaped = mod._ascii_line("bad\x1b[31mred\x07")
        self.assertNotIn("\x1b", escaped)
        self.assertNotIn("\x07", escaped)
        self.assertIn("\\x1b", escaped)
        self.assertIn("\\x07", escaped)

    def test_main_escapes_control_chars_in_stderr(self) -> None:
        err = io.StringIO()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mod.main(["--path", "/nonexistent\x1b[31m/tool.py"])
        self.assertEqual(code, 2)
        self.assertNotIn("\x1b", err.getvalue())
        self.assertIn("\\x1b", err.getvalue())

    def test_main_exclude_resolve_error_exits_2(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        tool = root / "tool.py"
        tool.write_text(
            "import argparse\nargparse.ArgumentParser()\n",
            encoding="utf-8",
            newline="\n",
        )
        orig_resolve = Path.resolve

        def fail_on_loop(self_path: Path, strict: bool = False) -> Path:
            if self_path.name == "loop":
                raise RuntimeError("symlink loop")
            return orig_resolve(self_path, strict=strict)

        err = io.StringIO()
        out = io.StringIO()
        with (
            mock.patch.object(Path, "resolve", fail_on_loop),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = mod.main(["--path", str(tool), "--exclude", "loop"])
        self.assertEqual(code, 2)
        self.assertIn("cannot resolve --exclude", err.getvalue())

    def test_check_regular_file_rejects_non_regular_mode(self) -> None:
        import stat
        import clidoc_targets

        fake_stat = mock.Mock(st_mode=stat.S_IFIFO | 0o600, st_size=0)
        with (
            mock.patch.object(Path, "stat", return_value=fake_stat),
            self.assertRaises(OSError),
        ):
            clidoc_targets._check_regular_file(Path("pipe.py"))


if __name__ == "__main__":
    unittest.main()
