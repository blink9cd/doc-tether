"""Grouped suite: which files get checked at all.

The standing [tool.cli_doc_consistency] exclude read, the directory walk that prunes a
virtualenv by its marker rather than its name, and the wiring that makes the gate say it
examined nothing. One surface, and the one where a wrong answer is silent: a file never
examined reports no finding, so an exclude broader than its author meant would report a
clean gate forever.
"""

from __future__ import annotations

import ast
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cli_doc_consistency as mod  # noqa: E402 - import follows the sys.path bootstrap above

# cli_doc_consistency's import runs its sys.path bootstrap, so this resolves after it.
import pyproject_config  # noqa: E402 - same bootstrap


# The walk to the nearest pyproject, the parse, the list-of-strings validation and the
# resolve-against-the-file's-own-directory rule belong to pyproject_config and are pinned
# by its suite, so this class does not repeat them: a non-list value, a non-string member,
# a key-less table and a non-dict `tool`. No `stop=` ceiling bounds the climb either:
# faked seams mean these tests never touch a real pyproject.
class ConfigExcludesTest(unittest.TestCase):
    """[tool.cli_doc_consistency] standing excludes: which key, which container, fail-loud."""

    _BASE = Path("/proj").resolve()

    def _seams(
        self, body: str
    ) -> tuple[pyproject_config.IsFileFn, pyproject_config.ReadTextFn]:
        """Seams presenting a single pyproject at ``/proj`` holding *body*."""
        return (lambda p: p == self._BASE / "pyproject.toml"), (lambda _p: body)

    def test_no_pyproject_returns_empty(self) -> None:
        self.assertEqual(
            mod.read_config_excludes(
                self._BASE, is_file=lambda _p: False, read_text=lambda _p: ""
            ),
            (),
        )

    def test_the_exclude_key_resolves_in_configured_order(self) -> None:
        """exclude is an ordered tuple, not a set: the order given is preserved."""
        is_file, read_text = self._seams(
            '[tool.cli_doc_consistency]\nexclude = ["vendor", "scratch"]\n'
        )
        self.assertEqual(
            mod.read_config_excludes(
                self._BASE / "sub", is_file=is_file, read_text=read_text
            ),
            ((self._BASE / "vendor").resolve(), (self._BASE / "scratch").resolve()),
        )

    def test_another_tools_table_is_not_read_as_ours(self) -> None:
        is_file, read_text = self._seams('[tool.other]\nexclude = ["vendor"]\n')
        self.assertEqual(
            mod.read_config_excludes(self._BASE, is_file=is_file, read_text=read_text),
            (),
        )

    def test_malformed_toml_raises_the_shared_error(self) -> None:
        """The exit-2 class is pyproject_config's, so main must catch that one."""
        is_file, read_text = self._seams("[tool.cli_doc_consistency\n")
        with self.assertRaises(pyproject_config.ConfigError):
            mod.read_config_excludes(self._BASE, is_file=is_file, read_text=read_text)


def _read_utf8(path: Path) -> str:
    """The reader discovery is handed here: the real file, read as UTF-8."""
    return path.read_text(encoding="utf-8")


class DiscoverTest(unittest.TestCase):
    def test_named_cli_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "tool.py"
            f.write_text(
                "import argparse\nargparse.ArgumentParser()\n",
                encoding="utf-8",
                newline="\n",
            )
            self.assertEqual(mod.discover_cli_files(f, [], read_text=_read_utf8), [f])

    def test_named_non_cli_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "lib.py"
            f.write_text("x = 1\n", encoding="utf-8", newline="\n")
            self.assertEqual(mod.discover_cli_files(f, [], read_text=_read_utf8), [])

    def test_named_file_oserror_is_target_error(self) -> None:
        def boom(_p: Path) -> str:
            raise OSError("nope")

        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "exists.py"
            f.write_text(
                "x = 1\n", encoding="utf-8", newline="\n"
            )  # exists, but reader raises
            with self.assertRaises(mod.TargetError):
                mod.discover_cli_files(f, [], read_text=boom)

    def test_named_file_syntax_error_is_target_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "bad.py"
            f.write_text("def (:\n", encoding="utf-8", newline="\n")
            with self.assertRaises(mod.TargetError):
                mod.discover_cli_files(f, [], read_text=_read_utf8)

    def test_prunes_a_virtualenv_by_its_marker_not_its_name(self) -> None:
        """Named unlike ".venv" so _DEFAULT_EXCLUDE_DIRS cannot make this pass on its
        own: a third-party CLI module has no companion doc of ours to be consistent
        with."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            venv = root / ".tool-env"
            venv.mkdir()
            (venv / "pyvenv.cfg").write_text("", encoding="utf-8", newline="")
            (venv / "vendored.py").write_text(
                "import argparse\nargparse.ArgumentParser()\n",
                encoding="utf-8",
                newline="",
            )
            found = mod.discover_cli_files(root, [], read_text=_read_utf8)
            self.assertEqual(found, [])

    def test_dir_walk_prunes_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = "import argparse\nargparse.ArgumentParser()\n"
            (root / "tool.py").write_text(cli, encoding="utf-8", newline="\n")
            (root / "test_tool.py").write_text(
                cli, encoding="utf-8", newline="\n"
            )  # skipped (test_)
            (root / "lib.py").write_text(
                "x=1\n", encoding="utf-8", newline="\n"
            )  # skipped (non-CLI)
            (root / "broken.py").write_text(
                "def (:\n", encoding="utf-8", newline="\n"
            )  # skipped (syntax)
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "c.py").write_text(
                cli, encoding="utf-8", newline="\n"
            )  # pruned
            (root / "skip").mkdir()
            (root / "skip" / "s.py").write_text(
                cli, encoding="utf-8", newline="\n"
            )  # excluded dir
            (root / "excluded_file.py").write_text(
                cli, encoding="utf-8", newline="\n"
            )  # excluded file
            found = mod.discover_cli_files(
                root,
                [(root / "skip").resolve(), (root / "excluded_file.py").resolve()],
                read_text=_read_utf8,
            )
            self.assertEqual([p.name for p in found], ["tool.py"])


_CLI = "import argparse\nargparse.ArgumentParser()\n"


class NestedCheckoutPruneTest(unittest.TestCase):
    """A session worktree below the walk root is another checkout, never this one's CLIs.

    The fake worktree is marked only by its ``.git`` FILE, as a linked worktree is, so no
    name list can make this pass: the prune has to key on git's own marker.
    """

    def test_a_nested_worktree_is_pruned_and_its_sibling_still_walked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / ".claude" / "worktrees" / "x"
            worktree.mkdir(parents=True)
            (worktree / ".git").write_text(
                "gitdir: elsewhere\n", encoding="utf-8", newline="\n"
            )
            (worktree / "copy.py").write_text(_CLI, encoding="utf-8", newline="\n")
            (root / "ordinary").mkdir()
            (root / "ordinary" / "tool.py").write_text(
                _CLI, encoding="utf-8", newline="\n"
            )
            found = mod.discover_cli_files(root, [], read_text=_read_utf8)
            self.assertEqual(found, [root / "ordinary" / "tool.py"])

    def test_a_walk_rooted_at_a_checkout_still_walks_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").write_text(
                "gitdir: elsewhere\n", encoding="utf-8", newline="\n"
            )
            (root / "tool.py").write_text(_CLI, encoding="utf-8", newline="\n")
            found = mod.discover_cli_files(root, [], read_text=_read_utf8)
            self.assertEqual(found, [root / "tool.py"])


_SAFE = "import argparse\nclass Safe(argparse.ArgumentParser): pass\n"


class ImportedParserDiscoveryTest(unittest.TestCase):
    """A parser class named otherwise is found through the import that brings it in."""

    def _tree(self, files: dict[str, str]) -> Path:
        """A temp tree holding *files* (relative path -> source), returned as its root."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        for relative, source in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source, encoding="utf-8", newline="\n")
        return root

    def _found(self, root: Path, cli: str = "tool/tool.py") -> tuple[bool, bool]:
        """Whether a walk of *root*, and a single-file run on *cli*, each find *cli*."""
        walk = mod.discover_cli_files(root, [], read_text=_read_utf8)
        single = mod.discover_cli_files(root / cli, [], read_text=_read_utf8)
        return root / cli in walk, single == [root / cli]

    def test_a_parser_from_the_tools_src_dir_is_found(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "import safe_parser\nsafe_parser.Safe()\n",
                "tool/src/safe_parser.py": _SAFE,
            }
        )
        self.assertEqual(self._found(root), (True, True))

    def test_a_parser_from_a_sibling_tool_folder_is_found(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from shared import Safe\nSafe()\n",
                "shared/shared.py": _SAFE,
            }
        )
        self.assertEqual(self._found(root), (True, True))

    def test_a_src_module_importing_a_sibling_tool_folder_is_found(self) -> None:
        # The helper sits in the tool's src/, so the sibling folder it imports from is
        # two levels above it, not one.
        root = self._tree(
            {
                "tool/tool.py": "import helper_mod\nhelper_mod.P()\n",
                "tool/src/helper_mod.py": (
                    "from shared import Base\nclass P(Base): pass\n"
                ),
                "shared/shared.py": (
                    "import argparse\nclass Base(argparse.ArgumentParser): pass\n"
                ),
            }
        )
        self.assertEqual(self._found(root), (True, True))

    def test_a_two_level_chain_across_modules_is_found(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from outer import Outer\nOuter()\n",
                "tool/outer.py": "from inner import Inner\nclass Outer(Inner): pass\n",
                "tool/inner.py": "import argparse\nclass Inner(argparse.ArgumentParser): pass\n",
            }
        )
        self.assertEqual(self._found(root), (True, True))

    def test_a_cycle_terminates_and_is_not_a_cli(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from a import A\nA()\n",
                "tool/a.py": "from b import B\nclass A(B): pass\n",
                "tool/b.py": "from a import A\nclass B(A): pass\n",
            }
        )
        self.assertEqual(self._found(root), (False, False))

    def test_a_chain_past_the_depth_cap_is_not_a_cli(self) -> None:
        files = {"tool/tool.py": "from m0 import C0\nC0()\n"}
        for i in range(5):
            base = "argparse.ArgumentParser" if i == 4 else f"C{i + 1}"
            imports = (
                "import argparse\n" if i == 4 else f"from m{i + 1} import C{i + 1}\n"
            )
            files[f"tool/m{i}.py"] = f"{imports}class C{i}({base}): pass\n"
        self.assertEqual(self._found(self._tree(files)), (False, False))

    def test_an_unreadable_or_missing_import_falls_back_to_the_name_rule(self) -> None:
        for helper in ("def (:\n", None):
            files = {"tool/tool.py": "from helper import Safe\nSafe()\n"}
            if helper is not None:
                files["tool/helper.py"] = helper
            with self.subTest(helper=helper):
                self.assertEqual(self._found(self._tree(files)), (False, False))

    def test_an_injected_reader_failing_on_the_import_falls_back(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from helper import Safe\nSafe()\n",
                "tool/helper.py": _SAFE,
            }
        )

        def reader(path: Path) -> str:
            if path.name == "helper.py":
                raise OSError("unreadable")
            return path.read_text(encoding="utf-8")

        self.assertEqual(mod.discover_cli_files(root, [], read_text=reader), [])

    def test_an_unrelated_imported_class_is_not_a_cli(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from helper import Box\nBox()\n",
                "tool/helper.py": "class Box(dict): pass\n",
            }
        )
        self.assertEqual(self._found(root), (False, False))

    def test_a_dotted_import_is_not_followed(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from pkg.helper import Safe\nSafe()\n",
                "tool/pkg/helper.py": _SAFE,
            }
        )
        self.assertEqual(self._found(root), (False, False))

    def test_the_predicate_parses_its_own_file_when_not_handed_the_tree(self) -> None:
        root = self._tree(
            {
                "tool/tool.py": "from helper import Safe\nSafe()\n",
                "tool/helper.py": _SAFE,
                "tool/bad.py": "def (:\n",
            }
        )
        call = ast.parse("Safe()").body[0]
        assert isinstance(call, ast.Expr) and isinstance(call.value, ast.Call)
        resolving = mod.parser_predicate(root / "tool/tool.py", _read_utf8)
        self.assertTrue(resolving(call.value.func))
        # An unparseable file has no classes or imports to follow: the name rule stands.
        fallback = mod.parser_predicate(root / "tool/bad.py", _read_utf8)
        self.assertIs(fallback, mod.names_argument_parser)

    def test_the_parse_cache_reads_each_module_once_per_walk(self) -> None:
        root = self._tree(
            {
                "tool/one.py": "from helper import Safe\nSafe()\n",
                "tool/two.py": "from helper import Safe\nSafe()\n",
                "tool/helper.py": _SAFE,
            }
        )
        reads: list[str] = []

        def reader(path: Path) -> str:
            reads.append(path.name)
            return path.read_text(encoding="utf-8")

        found = mod.discover_cli_files(root, [], read_text=reader)
        self.assertEqual([p.name for p in found], ["one.py", "two.py"])
        # helper.py is both walked and imported twice, whichever the walk meets first.
        self.assertEqual(sorted(reads), ["helper.py", "one.py", "two.py"])

    def test_the_cache_keeps_each_modules_facts_not_its_tree(self) -> None:
        # A walk of a whole tree once held every parsed module alive at once.
        root = self._tree(
            {
                "tool/tool.py": "from helper import Safe\nSafe()\n",
                "tool/helper.py": _SAFE,
                "tool/bad.py": "def (:\n",
            }
        )
        cache: mod.FactsCache = {}
        for name in ("tool.py", "bad.py"):
            is_parser = mod.parser_predicate(
                root / "tool" / name, _read_utf8, cache=cache
            )
            is_parser(ast.Name(id="Safe"))
        self.assertEqual(
            {Path(key).name: type(value).__name__ for key, value in cache.items()},
            {
                "tool.py": "ModuleFacts",
                "helper.py": "ModuleFacts",
                "bad.py": "NoneType",
            },
        )


class NothingExaminedWiringTest(unittest.TestCase):
    """The gate must say it examined nothing when the excludes hid every candidate.

    A bare "0 checked" + PASS is indistinguishable from a verified-clean run, so an
    exclude broader than its author meant would report a clean gate forever. The wording
    and the when-to-speak rule are tested exhaustively in nothing_examined's own suite; this
    only pins that this tool wires them into its report.
    """

    def test_report_names_the_hidden_count(self) -> None:
        text = mod.format_report({}, "prog", as_json=False, hidden=3)
        self.assertIn("NOTHING EXAMINED", text)
        self.assertIn("CLI file(s)", text)

    def test_report_is_silent_when_a_cli_was_examined(self) -> None:
        text = mod.format_report({Path("a.py"): []}, "prog", as_json=False, hidden=0)
        self.assertNotIn("NOTHING EXAMINED", text)

    def test_nothing_found_and_nothing_hidden_still_says_so(self) -> None:
        # Not the exclude wording (nothing was excluded): the tree held no CLI at all.
        text = mod.format_report({}, "prog", as_json=False, hidden=0)
        self.assertIn("no argparse CLI file", text)
        self.assertNotIn("exclude set", text)
