"""Grouped suite: property tests for fence extraction, the Markdown parser a stranger feeds.

This tool reads Markdown it did not write, so ``extract_blocks`` is a ``# fuzz-target`` and
this file holds its ``test_fuzz_extract_blocks`` property tests. The example suites pin
named behaviors; these explore the input
space for two invariants. Over any text: it never raises, and every block it returns points
at a real opening fence and carries exactly the source lines below it, dedented by the
width it records. Over generated well-formed documents: what was written comes back.

Not for coverage: the example suites reach every branch on fixed inputs, so no branch here
depends on what a generator happens to draw.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import _fuzz_profile  # noqa: E402,F401 - loads the deterministic profile before any @given
import shellcheck_md as sut  # noqa: E402 - import follows the sys.path bootstrap above

_SOURCE = Path("doc.md")

#: Lines that make or nearly make a fence, mixed with free text, so the generator reaches
#: openers, closers, indentation and near misses far more often than random text would.
_FENCE_LINES = st.sampled_from(
    [
        "```bash",
        "```sh",
        "~~~bash",
        "````sh title=x",
        "```Bash",
        "   ```bash",
        "\t```sh",
        "```",
        "~~~",
        "````",
        "   ```",
        "```python",
        "``` bash",
        "```bash`",
        "> ```bash",
        "",
        "  ",
    ]
)
_LINES = st.lists(st.one_of(_FENCE_LINES, st.text(max_size=20)), max_size=40)

#: A body line that can never close or open a fence: it does not start with whitespace and
#: then a backtick or tilde run, and holds no newline.
_BODY_LINE = st.text(
    alphabet=st.characters(blacklist_characters="\n`~ \t\r"), max_size=15
)
_BLOCKS = st.lists(
    st.tuples(st.sampled_from(sut.DEFAULT_LANGS), st.lists(_BODY_LINE, max_size=6)),
    max_size=5,
)


class ExtractBlocksPropertyTests(unittest.TestCase):
    @given(lines=_LINES)
    def test_fuzz_extract_blocks(self, lines: list[str]) -> None:
        text = "\n".join(lines)
        blocks = sut.extract_blocks(text, _SOURCE)
        source = text.split("\n")
        previous = 0
        for index, block in enumerate(blocks, start=1):
            self.assertEqual(block.index, index)
            self.assertGreater(block.start_line, previous)
            opening = sut.parse_fence_open(
                source[block.start_line - 1], sut.DEFAULT_LANGS
            )
            self.assertIsNotNone(opening)
            for offset, body_line in enumerate(block.body):
                raw = source[block.start_line + offset]
                self.assertEqual(body_line, raw[block.body_indent :])
            previous = block.start_line + len(block.body)

    @given(blocks=_BLOCKS, prose=st.lists(_BODY_LINE, min_size=1, max_size=3))
    def test_written_blocks_come_back_as_written(
        self, blocks: list[tuple[str, list[str]]], prose: list[str]
    ) -> None:
        parts: list[str] = []
        for lang, body in blocks:
            parts += [*prose, f"```{lang}", *body, "```"]
        found = sut.extract_blocks("\n".join(parts) + "\n", _SOURCE)
        self.assertEqual(
            [(b.lang, list(b.body)) for b in found],
            [(lang, body) for lang, body in blocks],
        )


if __name__ == "__main__":
    unittest.main()
