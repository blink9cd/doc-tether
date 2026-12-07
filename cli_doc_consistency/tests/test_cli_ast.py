"""Grouped suite: the CLI side, meaning what the argparse tree says.

Recognizing a CLI module, lifting each add_argument call into an OptionInfo, and reading a
help= literal; then the two checks that judge what comes out of that walk: Check A (a
hardcoded default in help= text argparse would have appended itself) and Check D (a
positional where a named option belongs). They group together because they fail for one
reason: the AST walk read the parser wrong. A reader holding a wrong OptionInfo needs the
check that consumed it in the same file.
"""

from __future__ import annotations

import ast
import sys
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cli_doc_consistency as mod  # noqa: E402 - import follows the sys.path bootstrap above

# The resolver's helpers are not re-exported through the entry point: its import list is
# for the names main itself needs, and src/ is on sys.path once it has been imported.
import clidoc_astcli as astcli  # noqa: E402 - same bootstrap
from _fixtures import parse_module  # noqa: E402 - beside this module, via the loader's top_level_dir


class IsCliModuleTest(unittest.TestCase):
    def test_attribute_form(self) -> None:
        self.assertTrue(
            mod.is_cli_module(
                parse_module("import argparse\nargparse.ArgumentParser()")
            )
        )

    def test_bare_name_form(self) -> None:
        self.assertTrue(
            mod.is_cli_module(
                parse_module("from argparse import ArgumentParser\nArgumentParser()")
            )
        )

    def test_a_subclass_named_for_the_parser_is_a_cli(self) -> None:
        # stdio_utf8's escaping parser is the one its companion doc tells every tool to
        # adopt: missing it would silently drop each adopting tool from this gate.
        for src in (
            "import stdio_utf8\nstdio_utf8.EscapingArgumentParser()",
            "from stdio_utf8 import EscapingArgumentParser\nEscapingArgumentParser()",
        ):
            with self.subTest(src=src):
                self.assertTrue(mod.is_cli_module(parse_module(src)))

    def test_other_calls_are_not_cli(self) -> None:
        # A Call whose func is a non-matching Attribute and a non-matching Name.
        self.assertFalse(mod.is_cli_module(parse_module("x.foo()\nprint('hi')")))

    def test_a_name_only_containing_the_parser_is_not_cli(self) -> None:
        # The name must end with it: a factory is not a parser.
        for src in ("f.ArgumentParserFactory()", "ArgumentParserFactory()"):
            with self.subTest(src=src):
                self.assertFalse(mod.is_cli_module(parse_module(src)))

    def test_no_calls_at_all(self) -> None:
        self.assertFalse(mod.is_cli_module(parse_module("y = 1\n")))

    def test_an_injected_predicate_replaces_the_name_rule(self) -> None:
        # An alias the name rule cannot read is a CLI once the caller's predicate says so.
        tree = parse_module("AP()")
        self.assertFalse(mod.is_cli_module(tree))
        self.assertTrue(
            mod.is_cli_module(
                tree, is_parser=lambda f: isinstance(f, ast.Name) and f.id == "AP"
            )
        )


def _facts(source: str, key: str = "cli.py") -> astcli.ModuleFacts:
    """The resolver's view of *source* (dedented), filed under *key*."""
    return astcli.module_facts(key, parse_module(source))


def _no_modules(_importer: astcli.ModuleFacts, _name: str) -> None:
    """A loader that finds no module at all: only same-module classes resolve."""
    return None


def _resolves(source: str, loader: astcli.ModuleLoader = _no_modules) -> bool:
    """Whether *source*'s module builds a parser, through the resolving predicate."""
    facts = _facts(source)
    return mod.is_cli_module(
        parse_module(source),
        is_parser=lambda func: astcli.resolves_to_parser(func, facts, loader),
    )


def _loader(modules: dict[str, str]) -> astcli.ModuleLoader:
    """A loader serving each named module's source, and nothing else."""

    def load(_importer: astcli.ModuleFacts, name: str) -> astcli.ModuleFacts | None:
        source = modules.get(name)
        return None if source is None else _facts(source, key=f"{name}.py")

    return load


class ImportBindingsTest(unittest.TestCase):
    def test_each_import_form_binds_its_local_name(self) -> None:
        tree = parse_module(
            """
            import argparse
            import stdio_utf8 as su
            import pkg.sub
            from helpers import Parser as P, Other
            from . import relative
            from .near import Near
            def f():
                import lazy
            """
        )
        self.assertEqual(
            astcli.import_bindings(tree),
            {
                "argparse": ("argparse", None),
                "su": ("stdio_utf8", None),
                "pkg": ("pkg", None),
                "P": ("helpers", "Parser"),
                "Other": ("helpers", "Other"),
            },
        )

    def test_class_bases_are_the_module_level_classes(self) -> None:
        tree = parse_module(
            """
            class A(argparse.ArgumentParser): pass
            class B: pass
            def f():
                class Inner(A): pass
            """
        )
        bases = astcli.class_bases(tree)
        self.assertEqual(sorted(bases), ["A", "B"])
        self.assertEqual(ast.unparse(bases["A"][0]), "argparse.ArgumentParser")
        self.assertEqual(bases["B"], ())

    def test_callees_keep_each_nameable_call_once(self) -> None:
        tree = parse_module(
            """
            p.add(); p.add(); f(); f(); make().AP(); make().AP()
            make()(); items[0]()
            """
        )
        callees = [ast.unparse(e) for e in astcli.module_facts("m.py", tree).callees]
        # A call result or a subscript names no class, so it is not kept.
        self.assertEqual(callees, ["p.add", "f", "make().AP", "make"])

    def test_the_facts_answer_as_the_tree_does(self) -> None:
        """Both sides give each form's expected answer, by the name rule and resolving.

        An unresolvable x.Safe() first must not shadow the helper.Safe() that resolves
        (the dedup key keeps the owner), a call inside a function counts, and a call
        result or a subscript names no parser.
        """
        safe = "import argparse\nclass Safe(argparse.ArgumentParser): pass\n"
        helper = _loader({"helper": safe})
        nested = "import argparse\ndef main():\n    p = argparse.ArgumentParser()\n"
        cases = (  # source, then (by the name rule, by resolving)
            ("import argparse\np = argparse.ArgumentParser()\n", (True, True)),
            (safe + "Safe()\n", (False, True)),
            ("x.ArgumentParser()", (True, True)),
            ("make().ArgumentParser()", (True, True)),
            ("class Box(dict): pass\nBox()\n", (False, False)),
            ("y = 1\n", (False, False)),
            ("import helper\nx.Safe()\nhelper.Safe()\n", (False, True)),
            (nested, (True, True)),
            ("make()()\n", (False, False)),
            ("items[0]()\n", (False, False)),
        )
        for source, wants in cases:
            tree = parse_module(source)
            facts = astcli.module_facts("m.py", tree)

            def resolving(func: ast.expr, f: astcli.ModuleFacts = facts) -> bool:
                return astcli.resolves_to_parser(func, f, helper)

            predicates = (astcli.names_argument_parser, resolving)
            for is_parser, want in zip(predicates, wants, strict=True):
                with self.subTest(source=source, is_parser=is_parser):
                    self.assertIs(astcli.builds_a_parser(facts, is_parser), want)
                    self.assertIs(mod.is_cli_module(tree, is_parser), want)


class ResolvesToParserTest(unittest.TestCase):
    def test_a_same_module_subclass_named_otherwise_is_a_cli(self) -> None:
        source = "import argparse\nclass Safe(argparse.ArgumentParser): pass\nSafe()\n"
        self.assertFalse(mod.is_cli_module(parse_module(source)))
        self.assertTrue(_resolves(source))

    def test_an_alias_of_the_parser_is_a_cli(self) -> None:
        self.assertTrue(_resolves("from argparse import ArgumentParser as AP\nAP()"))
        self.assertTrue(
            _resolves(
                "from argparse import ArgumentParser as AP\n"
                "class Safe(AP): pass\nSafe()\n"
            )
        )

    def test_a_factory_still_is_not_a_cli(self) -> None:
        for source in (
            "ArgumentParserFactory()",
            "f.ArgumentParserFactory()",
            "from f import ArgumentParserFactory as F\nF()",
            "class F(ArgumentParserFactory): pass\nF()",
        ):
            with self.subTest(source=source):
                self.assertFalse(_resolves(source))

    def test_an_unrelated_class_is_not_a_cli(self) -> None:
        self.assertFalse(_resolves("class Box(dict): pass\nBox()\nprint(1)"))

    def test_an_imported_class_resolves_through_the_loader(self) -> None:
        helpers = "import argparse\nclass Safe(argparse.ArgumentParser): pass\n"
        load = _loader({"helpers": helpers})
        self.assertTrue(_resolves("from helpers import Safe\nSafe()", load))
        self.assertTrue(_resolves("import helpers\nhelpers.Safe()", load))
        self.assertTrue(_resolves("import helpers as h\nh.Safe()", load))
        self.assertFalse(_resolves("import helpers\nhelpers.Missing()", load))
        self.assertFalse(_resolves("import gone\ngone.Safe()", load))
        self.assertFalse(_resolves("from gone import Safe\nSafe()", load))

    def test_names_the_resolver_cannot_follow_are_not_parsers(self) -> None:
        load = _loader({"helpers": "class Safe(ArgumentParser): pass\n"})
        for source in (
            "from helpers import Safe\nSafe.make()",  # attribute of a class, not a module
            "import helpers\nhelpers.inner.Safe()",  # an attribute chain
            "make()()",  # a call result
            "x = 1\nx()",  # a name bound by neither a class nor an import
        ):
            with self.subTest(source=source):
                self.assertFalse(_resolves(source, load))

    def test_a_cycle_terminates_false(self) -> None:
        load = _loader(
            {
                "a": "from b import B\nclass A(B): pass\n",
                "b": "from a import A\nclass B(A): pass\n",
            }
        )
        self.assertFalse(_resolves("from a import A\nA()", load))
        self.assertFalse(_resolves("class A(B): pass\nclass B(A): pass\nA()"))

    def test_a_cycle_stops_at_its_first_revisit_not_at_the_cap(self) -> None:
        # The cap would end a cycle too, so the cycle tests above pass without the
        # visited set. Raising the cap leaves the revisit check the only thing that
        # stops this one after three loads (a, b, then a again) rather than fifty.
        modules = _loader(
            {
                "a": "from b import B\nclass A(B): pass\n",
                "b": "from a import A\nclass B(A): pass\n",
            }
        )
        loads: list[str] = []

        def counting(
            importer: astcli.ModuleFacts, name: str
        ) -> astcli.ModuleFacts | None:
            loads.append(name)
            return modules(importer, name)

        with mock.patch.object(astcli, "MAX_CLASS_HOPS", 50):
            self.assertFalse(_resolves("from a import A\nA()", counting))
        self.assertEqual(loads, ["a", "b", "a"])

    def test_a_diamond_is_not_cut_short_by_its_longer_branch(self) -> None:
        # Regression: one visited set shared by every branch let the long branch
        # (A, B, C, D, then E past the cap) mark D visited, so the short branch
        # (A, X, D, E) was refused although it reaches the parser within the cap.
        source = """
            import argparse
            class E(argparse.ArgumentParser): pass
            class D(E): pass
            class C(D): pass
            class B(C): pass
            class X(D): pass
            class A(B, X): pass
            A()
            """
        self.assertTrue(_resolves(source))

    def test_the_chain_is_capped_at_four_classes(self) -> None:
        def chain(length: int) -> str:
            names = [f"C{i}" for i in range(length)]
            lines = [f"class {names[-1]}(argparse.ArgumentParser): pass"]
            lines += [
                f"class {n}({names[i + 1]}): pass" for i, n in enumerate(names[:-1])
            ]
            return "import argparse\n" + "\n".join(lines) + "\nC0()\n"

        self.assertTrue(_resolves(chain(astcli.MAX_CLASS_HOPS)))
        self.assertFalse(_resolves(chain(astcli.MAX_CLASS_HOPS + 1)))


class CliOptionsFromAstTest(unittest.TestCase):
    def _opts(self, body: str) -> dict[str, mod.OptionInfo]:
        src = "import argparse\np = argparse.ArgumentParser()\n" + textwrap.dedent(body)
        return {o.name: o for o in mod.cli_options_from_ast(ast.parse(src))}

    def test_long_option_captured(self) -> None:
        opts = self._opts('p.add_argument("--path", required=True, help="h")\n')
        self.assertIn("--path", opts)
        self.assertTrue(opts["--path"].required)

    def test_positional_and_short_only_skipped(self) -> None:
        opts = self._opts('p.add_argument("pos")\np.add_argument("-v")\n')
        self.assertEqual(opts, {})

    def test_help_option_skipped(self) -> None:
        opts = self._opts('p.add_argument("--help", action="help")\n')
        self.assertEqual(opts, {})

    def test_store_true_flag(self) -> None:
        opts = self._opts('p.add_argument("--json", action="store_true")\n')
        self.assertTrue(opts["--json"].is_flag)

    def test_literal_int_default(self) -> None:
        opts = self._opts('p.add_argument("--n", default=5)\n')
        self.assertTrue(opts["--n"].has_literal_default)
        self.assertEqual(opts["--n"].literal_default, 5)

    def test_literal_list_default(self) -> None:
        opts = self._opts('p.add_argument("--x", default=[], action="append")\n')
        self.assertEqual(opts["--x"].literal_default, [])

    def test_list_with_nonconstant_is_dynamic(self) -> None:
        opts = self._opts('p.add_argument("--x", default=[foo])\n')
        self.assertFalse(opts["--x"].has_literal_default)

    def test_dynamic_default_and_nonliteral_action(self) -> None:
        opts = self._opts('p.add_argument("--x", default=f(), action=act)\n')
        self.assertFalse(opts["--x"].has_literal_default)
        self.assertFalse(opts["--x"].is_flag)

    def test_suppressed_help_is_hidden(self) -> None:
        opts = self._opts('p.add_argument("--secret", help=argparse.SUPPRESS)\n')
        self.assertTrue(opts["--secret"].hidden)

    def test_bare_suppress_name_is_hidden(self) -> None:
        opts = self._opts('p.add_argument("--secret", help=SUPPRESS)\n')
        self.assertTrue(opts["--secret"].hidden)


class ArgumentGroupTitlesTest(unittest.TestCase):
    def test_literal_titles_positional_and_keyword(self) -> None:
        tree = parse_module(
            """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument_group("output")
            p.add_argument_group(title="Input", description="d")
            """
        )
        self.assertEqual(mod.argument_group_titles(tree), {"output", "Input"})

    def test_a_non_literal_or_absent_title_is_skipped(self) -> None:
        tree = parse_module(
            """
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument_group(NAME)
            p.add_argument_group(title=f"{x}")
            p.add_argument_group()
            p.add_argument_group(5)
            """
        )
        self.assertEqual(mod.argument_group_titles(tree), set())


class HelpLiteralTextTest(unittest.TestCase):
    def _help_node(self, src: str) -> ast.expr | None:
        node = parse_module(
            "import argparse\np=argparse.ArgumentParser()\n" + src
        ).body[-1]
        assert isinstance(node, ast.Expr)
        call = node.value
        assert isinstance(call, ast.Call)
        return {kw.arg: kw.value for kw in call.keywords}.get("help")

    def test_plain_string(self) -> None:
        self.assertEqual(
            mod.help_literal_text(self._help_node('p.add_argument("--x", help="hi")')),
            "hi",
        )

    def test_fstring_literal_parts(self) -> None:
        node = self._help_node(
            'p.add_argument("--x", help=f"count {n} times (default: 5)")'
        )
        text = mod.help_literal_text(node)
        assert text is not None
        self.assertIn("(default: 5)", text)

    def test_variable_help_is_none(self) -> None:
        self.assertIsNone(
            mod.help_literal_text(self._help_node('p.add_argument("--x", help=HELP)'))
        )

    def test_absent_help_is_none(self) -> None:
        self.assertIsNone(mod.help_literal_text(None))


class CheckHardcodedDefaultsTest(unittest.TestCase):
    def _findings(self, body: str) -> list[mod.Finding]:
        src = "import argparse\np=argparse.ArgumentParser()\n" + textwrap.dedent(body)
        return mod.check_hardcoded_defaults(ast.parse(src), Path("t.py"))

    def test_flags_hardcoded_default(self) -> None:
        findings = self._findings('p.add_argument("--n", help="runs (default: 5)")\n')
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].check, mod.CHECK_A)
        self.assertEqual(findings[0].context, "--n")

    def test_percent_default_token_is_clean(self) -> None:
        self.assertEqual(
            self._findings('p.add_argument("--n", help="runs %(default)s")\n'), []
        )

    def test_no_default_marker_is_clean(self) -> None:
        self.assertEqual(
            self._findings('p.add_argument("--n", help="just runs")\n'), []
        )

    def test_nonliteral_help_skipped(self) -> None:
        self.assertEqual(self._findings('p.add_argument("--n", help=HELP)\n'), [])

    def test_no_help_kwarg_skipped(self) -> None:
        self.assertEqual(self._findings('p.add_argument("--n")\n'), [])

    def test_positional_uses_placeholder_context(self) -> None:
        findings = self._findings('p.add_argument("pos", help="x (default: 1)")\n')
        self.assertEqual(findings[0].context, "<arg>")


class CheckPositionalArgumentsTest(unittest.TestCase):
    """Check D: user-facing CLI args must be named options, never positionals."""

    def _findings(self, body: str) -> list[mod.Finding]:
        src = "import argparse\np=argparse.ArgumentParser()\n" + textwrap.dedent(body)
        return mod.check_positional_arguments(ast.parse(src), Path("t.py"))

    def test_positional_is_flagged(self) -> None:
        findings = self._findings('p.add_argument("value")\n')
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].check, mod.CHECK_D)
        self.assertEqual(findings[0].severity, mod.SEVERITY_GATING)
        self.assertEqual(findings[0].context, "value")

    def test_long_option_not_flagged(self) -> None:
        self.assertEqual(
            self._findings('p.add_argument("--value", required=True)\n'), []
        )

    def test_short_option_not_flagged(self) -> None:
        self.assertEqual(self._findings('p.add_argument("-v")\n'), [])

    def test_nonliteral_first_arg_skipped(self) -> None:
        # A variable/expr first arg cannot be statically proven positional.
        self.assertEqual(self._findings("p.add_argument(name)\n"), [])

    def test_nonstring_constant_first_arg_skipped(self) -> None:
        # A non-string constant first arg (pathological) is not a positional name.
        self.assertEqual(self._findings("p.add_argument(5)\n"), [])

    def test_keyword_only_call_skipped(self) -> None:
        # No positional args at all (e.g. add_argument(dest=...)) -> nothing to check.
        self.assertEqual(self._findings('p.add_argument(dest="x")\n'), [])

    def test_add_subparsers_not_caught(self) -> None:
        # add_subparsers is a different call; Check D must not flag it.
        self.assertEqual(self._findings('p.add_subparsers(dest="cmd")\n'), [])

    def test_add_parser_positional_not_caught(self) -> None:
        # subs.add_parser("setup") is not add_argument -> not a Check D subject.
        src = (
            "import argparse\np=argparse.ArgumentParser()\n"
            's=p.add_subparsers()\ns.add_parser("setup")\n'
        )
        self.assertEqual(
            mod.check_positional_arguments(ast.parse(src), Path("t.py")), []
        )
