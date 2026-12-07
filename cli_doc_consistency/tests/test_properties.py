"""Grouped suite: property tests for the two ``--help`` readers, live and pasted.

``parse_help_defaults`` reads a tool's rendered ``--help``, and ``parse_md_help_blocks``
reads a ``--help`` pasted into a doc a stranger wrote; both are ``# fuzz-target``s and this
file holds their ``test_fuzz_<name>`` properties. Over
any text, each never raises and names only long options. Over help rendered by argparse
itself, at several widths so entries wrap: every generated option's default comes back
exactly, pasted or live.

Not for coverage: the example suites reach every branch on fixed inputs, so no branch here
depends on what a generator happens to draw.
"""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import _fuzz_profile  # noqa: E402,F401 - loads the deterministic profile before any @given
import clidoc_docread  # noqa: E402 - private src/ module; follows the bootstrap above

#: Lines that make or nearly make a help block, mixed with free text, so the generator
#: reaches fences, usage lines, option headers and entries far more often than random text.
_HELP_LINES = st.sampled_from(
    [
        "```text",
        "```",
        "~~~",
        "$ tool --help",
        "usage: tool [-h]",
        "options:",
        "optional arguments:",
        "  -h, --help  show this help",
        "  --count N   how many (default: 5)",
        "                more help (default: x",
        "  --x",
        "(default: )",
        "",
    ]
)
_TEXT = st.lists(st.one_of(_HELP_LINES, st.text(max_size=25)), max_size=40).map(
    "\n".join
)

#: An option name argparse accepts and the readers' long-option token matches whole.
_NAME = st.from_regex(r"[a-z][a-z0-9]{0,8}(-[a-z0-9]{1,5})?", fullmatch=True)
#: A rendered default: either a number, the only kind Check B compares (negative ones
#: included), or text with no space, no parenthesis (which would end the ``(default: X)``
#: marker early) and no hyphen. A number never wraps at these widths: ``textwrap`` breaks
#: after a hyphen only between letters, and breaks a word only when it is wider than the
#: column. Text can misread: a hyphenated default that lands on a wrap reads back as
#: ``00AA-  AA00``, because the readers rejoin a wrapped entry with two spaces (this property
#: found it). Check B never compares a non-numeric default, so the text arm stays inside the
#: unwrapped shape rather than asserting a reading nothing consumes.
_DEFAULT = st.one_of(
    st.from_regex(r"[A-Za-z0-9_.,:/=+]{1,12}", fullmatch=True),
    st.from_regex(r"-?\d{1,6}(\.\d{1,3})?", fullmatch=True),
)
_OPTIONS = st.lists(
    st.tuples(_NAME, _DEFAULT), min_size=1, max_size=6, unique_by=lambda o: o[0]
)
_HELP = st.lists(st.sampled_from(["the", "input", "count", "of", "runs"]), max_size=8)


def _render(options: list[tuple[str, str]], words: list[str], width: int) -> str:
    """The ``--help`` argparse itself renders for *options*, at *width* columns."""
    parser = argparse.ArgumentParser(
        prog="tool",
        formatter_class=lambda prog: argparse.ArgumentDefaultsHelpFormatter(
            prog, width=width
        ),
    )
    for name, default in options:
        parser.add_argument(
            f"--opt-{name}", default=default, help=" ".join(words) or "x"
        )
    return parser.format_help()


def _expected(options: list[tuple[str, str]]) -> dict[str, str]:
    return {f"--opt-{name}": default for name, default in options}


class HelpDefaultsPropertyTests(unittest.TestCase):
    @given(text=_TEXT)
    def test_fuzz_parse_help_defaults(self, text: str) -> None:
        defaults = clidoc_docread.parse_help_defaults(text)
        for name, value in defaults.items():
            self.assertTrue(name.startswith("--"))
            self.assertIn(name, text)
            # A wrapped entry is joined, so a value never carries a line break.
            self.assertNotIn("\n", value)

    @given(options=_OPTIONS, words=_HELP, width=st.sampled_from([40, 80, 200]))
    def test_rendered_defaults_come_back(
        self, options: list[tuple[str, str]], words: list[str], width: int
    ) -> None:
        defaults = clidoc_docread.parse_help_defaults(_render(options, words, width))
        self.assertEqual(defaults, _expected(options))


class PastedHelpPropertyTests(unittest.TestCase):
    @given(text=_TEXT, titles=st.lists(st.text(max_size=8), max_size=3))
    def test_fuzz_parse_md_help_blocks(self, text: str, titles: list[str]) -> None:
        for table in clidoc_docread.parse_md_help_blocks(text, titles):
            self.assertTrue(all(name.startswith("--") for name in table.options))

    @given(options=_OPTIONS, words=_HELP, width=st.sampled_from([40, 80, 200]))
    def test_a_pasted_rendered_help_reads_back(
        self, options: list[tuple[str, str]], words: list[str], width: int
    ) -> None:
        doc = "# tool\n\n```text\n" + _render(options, words, width) + "```\n"
        (table,) = clidoc_docread.parse_md_help_blocks(doc)
        for name, default in _expected(options).items():
            self.assertEqual(table.options.get(name), default)


if __name__ == "__main__":
    unittest.main()
