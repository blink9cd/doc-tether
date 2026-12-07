"""Grouped suite: options a CLI adds through a call into another module.

An entry point near its length cap keeps a subcommand's parser in a module of its own and
adds it with a call such as ``other.register(commands)``. Check B reads the options of
every module such a call reaches, through any module between them, so the doc is held to
the whole surface. What is followed is a call that hands on a parser, a subparsers action
or a group, into the parameter it lands in; a call handing on anything else is not, and an
import that cannot be found leaves the result as it was before the follow existed.
"""

from __future__ import annotations

import ast
import contextlib
import io
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cli_doc_consistency as mod  # noqa: E402 - import follows the sys.path bootstrap above

# cli_doc_consistency's import puts src/ on sys.path, so these resolve after it.
import clidoc_astcli  # noqa: E402 - same bootstrap
import clidoc_follow  # noqa: E402 - same bootstrap

_ENTRY = '''\
"""A tool."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

import stage  # noqa: E402


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", required=True, help="p")
    commands = parser.add_subparsers(dest="command")
    stage.register(commands)
    return parser


def main():
    build_parser().parse_args()
    return 0
'''

# The registration module between the entry point and the command modules.
_STAGE = """\
import cmd_a
import cmd_b


def register(commands):
    cmd_a.register(commands, version="1")
    cmd_b.register(commands=commands)
"""

_CMD_A = """\
def register(commands, *, version):
    sub = commands.add_parser("a")
    sub.add_argument("--start", default=0, help="s")
"""

_CMD_B = """\
def register(commands):
    sub = commands.add_parser("b")
    group = sub.add_argument_group("timing")
    group.add_argument("--seconds", default=5, help="n")
"""

_TABLE_HEAD = "| Option | Required | Meaning |\n| --- | --- | --- |\n"


def _doc(*options: str) -> str:
    """A companion doc whose arguments table lists *options*."""
    rows = "".join(f"| `{name}` | no | x |\n" for name in options)
    return f"# tool\n\n{_TABLE_HEAD}{rows}"


def _read_utf8(path: Path) -> str:
    """The reader the follow is handed here: the real file, read as UTF-8."""
    return path.read_text(encoding="utf-8")


class _TreeCase(unittest.TestCase):
    """A temp tree per test, and the helpers that read the follow out of it."""

    def _tree(self, files: dict[str, str]) -> Path:
        """A temp tree holding *files* (relative path -> source), returned as its root."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        for relative, source in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(source), encoding="utf-8", newline="\n")
        return root

    def _reached(self, root: Path, entry: str = "tool.py") -> list[str]:
        """The followed modules' option names, sorted, for the entry file *entry*."""
        trees = mod.followed_trees(root / entry, _read_utf8)
        return sorted(o.name for t in trees for o in mod.cli_options_from_ast(t))

    def _gate(self, root: Path) -> tuple[int, str]:
        """Run the gate on *root*; its exit code and stdout."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mod.main(["--path", str(root / "tool.py")])
        return code, out.getvalue()


class RegisterChainTest(_TreeCase):
    """The camsplit shape: entry -> registration module -> command modules."""

    def _files(self, doc: str) -> dict[str, str]:
        return {
            "tool.py": _ENTRY,
            "tool.md": doc,
            "src/stage.py": _STAGE,
            "src/cmd_a.py": _CMD_A,
            "src/cmd_b.py": _CMD_B,
        }

    def test_a_two_hop_chain_is_followed_into_both_command_modules(self) -> None:
        root = self._tree(self._files(_doc("--path")))
        self.assertEqual(self._reached(root), ["--seconds", "--start"])

    def test_a_doc_of_the_whole_surface_passes(self) -> None:
        root = self._tree(self._files(_doc("--path", "--start", "--seconds")))
        code, out = self._gate(root)
        self.assertEqual(code, 0, out)

    def test_an_option_only_a_followed_module_defines_must_be_documented(self) -> None:
        root = self._tree(self._files(_doc("--path", "--start")))
        code, out = self._gate(root)
        self.assertEqual(code, 1)
        self.assertIn("--seconds", out)
        self.assertNotIn("--start ", out)

    def test_a_followed_modules_group_title_reads_a_pasted_help_block(self) -> None:
        block = (
            "```text\nusage: tool b [-h] [--seconds SECONDS]\n\n"
            "options:\n  -h, --help  show\n\n"
            "timing:\n  --seconds SECONDS  n\n```\n"
        )
        root = self._tree(self._files(_doc("--path", "--start") + "\n" + block))
        code, out = self._gate(root)
        self.assertEqual(code, 0, out)


class FollowBoundsTest(_TreeCase):
    """What stops the follow: a cycle, the hop cap, and what it cannot find."""

    def test_a_cycle_between_two_modules_ends_and_keeps_both(self) -> None:
        root = self._tree(
            {
                "tool.py": _ENTRY,
                "src/stage.py": """\
                    import cmd_a

                    def register(commands):
                        cmd_a.register(commands)
                    """,
                "src/cmd_a.py": """\
                    import stage

                    def register(commands):
                        commands.add_parser("a").add_argument("--start")
                        stage.register(commands)
                    """,
            }
        )
        self.assertEqual(self._reached(root), ["--start"])

    def test_an_unresolvable_import_degrades_to_the_entry_points_own_options(
        self,
    ) -> None:
        root = self._tree(
            {
                "tool.py": _ENTRY.replace(
                    "import stage", "import missing_stage"
                ).replace("stage.register", "missing_stage.register"),
                "tool.md": _doc("--path", "--start"),
            }
        )
        self.assertEqual(self._reached(root), [])
        code, out = self._gate(root)
        self.assertEqual(code, 1)
        self.assertIn("--start", out)

    def test_the_hop_cap_bounds_a_long_chain(self) -> None:
        hops = clidoc_follow.MAX_FOLLOW_HOPS
        files = {"tool.py": _ENTRY.replace("stage", "m0")}
        for index in range(hops + 1):
            files[f"src/m{index}.py"] = (
                f"import m{index + 1}\n\n"
                f"def register(commands):\n"
                f"    commands.add_parser('c{index}').add_argument('--o{index}')\n"
                f"    m{index + 1}.register(commands)\n"
            )
        root = self._tree(files)
        reached = self._reached(root)
        self.assertEqual(len(reached), hops)
        self.assertIn(f"--o{hops - 1}", reached)
        self.assertNotIn(f"--o{hops}", reached)

    def test_a_followed_file_that_cannot_be_reread_is_left_out(self) -> None:
        root = self._tree(
            {"tool.py": _ENTRY, "src/stage.py": _CMD_A.replace("version", "v=None")}
        )
        stage = root / "src" / "stage.py"
        reads: list[Path] = []

        def reader(path: Path) -> str:
            # Keyed on the whole path: the lookup also tries a stage.py beside tool.py.
            reads.append(path)
            if path == stage and reads.count(stage) > 1:
                raise OSError("gone")
            return path.read_text(encoding="utf-8")

        self.assertEqual(mod.followed_trees(root / "tool.py", reader), ())
        self.assertEqual(
            reads.count(stage), 2
        )  # its facts were read, then the reread failed

    def test_an_unreadable_entry_follows_nothing(self) -> None:
        root = self._tree({"tool.py": "def (:\n"})
        self.assertEqual(mod.followed_trees(root / "tool.py", _read_utf8), ())


class WhatIsFollowedTest(_TreeCase):
    """Which calls hand a parser on, and which parameter it lands in."""

    def _with(self, entry_body: str, module: str) -> list[str]:
        """Options reached from an entry whose build_parser body is *entry_body*."""
        entry = (
            "import argparse\nimport helper\nfrom helper import attach\n\n\n"
            "def _local(sub):\n    helper.register(sub)\n\n\n"
            "def build_parser():\n"
            + textwrap.indent(textwrap.dedent(entry_body), "    ")
            + "    return parser\n"
        )
        root = self._tree({"tool.py": entry, "helper.py": module})
        return self._reached(root)

    _HELPER = """\
        def register(commands, extra=None):
            commands.add_parser("x").add_argument("--x")

        def attach(parser):
            parser.add_argument("--y")

        def unrelated(value):
            pass
        """

    def test_a_parser_constructed_here_is_a_handle(self) -> None:
        body = "parser = argparse.ArgumentParser()\nhelper.attach(parser)\n"
        self.assertEqual(self._with(body, self._HELPER), ["--x", "--y"])

    def test_a_from_imported_function_is_followed(self) -> None:
        body = "parser = argparse.ArgumentParser()\nattach(parser)\n"
        self.assertEqual(self._with(body, self._HELPER), ["--x", "--y"])

    def test_a_local_function_handed_a_handle_is_followed_on(self) -> None:
        body = (
            "parser = argparse.ArgumentParser()\n"
            "subs = parser.add_subparsers()\n_local(subs)\n"
        )
        self.assertEqual(self._with(body, self._HELPER), ["--x", "--y"])

    def test_an_annotated_assignment_builds_a_handle(self) -> None:
        body = (
            "parser = argparse.ArgumentParser()\n"
            "group: object = parser.add_mutually_exclusive_group()\n"
            "helper.attach(group)\n"
        )
        self.assertEqual(self._with(body, self._HELPER), ["--x", "--y"])

    def test_a_call_handing_on_no_handle_is_not_followed(self) -> None:
        body = "parser = None\nvalue = len('x')\nhelper.unrelated(value)\n"
        self.assertEqual(self._with(body, self._HELPER), [])

    def test_a_handle_past_the_named_parameters_is_not_followed(self) -> None:
        body = (
            "parser = argparse.ArgumentParser()\n"
            "helper.unrelated(None, parser)\nhelper.unrelated(value=None, x=parser)\n"
        )
        self.assertEqual(self._with(body, self._HELPER), [])

    def test_a_name_the_module_does_not_define_as_a_function_is_not_followed(
        self,
    ) -> None:
        body = (
            "parser = argparse.ArgumentParser()\n"
            "helper.Missing(parser)\nhelper.attach.inner(parser)\nprint(parser)\n"
        )
        self.assertEqual(self._with(body, self._HELPER + "Missing = 1\n"), [])


class FollowUnitTest(unittest.TestCase):
    """The walk itself, over hand-built facts: no files at all."""

    def test_an_attribute_on_a_from_import_is_not_a_module_function(self) -> None:
        tree = ast.parse(
            "from pkg import mod\nimport argparse\n\n"
            "def build():\n    p = argparse.ArgumentParser()\n    mod.register(p)\n"
        )
        facts = clidoc_astcli.module_facts("entry", tree)
        calls: list[str] = []

        def load(_importer: clidoc_astcli.ModuleFacts, module: str) -> None:
            calls.append(module)

        self.assertEqual(clidoc_follow.followed_modules(facts, load), ())
        self.assertEqual(calls, [])


if __name__ == "__main__":  # pragma: no cover - direct-run entry point
    unittest.main()
