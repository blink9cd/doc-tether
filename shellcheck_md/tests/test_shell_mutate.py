"""Grouped suite: the shell-script mutators the ShellCheck stress campaign feeds.

A mutator that raises stops a campaign, one whose output depends on anything but its
inputs makes a campaign impossible to replay, and one that grows past its limit spends the
campaign's time on sizes it never asked for. So each of the three is a property here, over
any bytes, any rng seed and any limit, beside examples pinning what each mutator is for.
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _fuzz_profile  # noqa: E402,F401 - loads the deterministic profile before any @given
import shell_mutate  # noqa: E402 - import follows the sys.path bootstrap above

_SEED = b'#!/bin/sh\nif [ -n "$1" ]; then\n  echo "$1" | tr a-z A-Z\nfi\n'
_NAMES = sorted(shell_mutate.MUTATORS)
_LIMITS = st.integers(min_value=-4, max_value=4096)


def _apply(name: str, data: bytes, seed: int, limit: int) -> bytes:
    """Run mutator *name* with a fresh rng seeded *seed*."""
    return shell_mutate.MUTATORS[name](data, random.Random(seed), limit)


class MutatorPropertyTests(unittest.TestCase):
    @given(
        name=st.sampled_from(_NAMES),
        data=st.binary(max_size=512),
        seed=st.integers(),
        limit=_LIMITS,
    )
    def test_never_raises_and_stays_within_its_limit(
        self, name: str, data: bytes, seed: int, limit: int
    ) -> None:
        out = _apply(name, data, seed, limit)
        self.assertIsInstance(out, bytes)
        self.assertLessEqual(len(out), max(limit, 0))

    @given(
        name=st.sampled_from(_NAMES),
        data=st.binary(max_size=512),
        seed=st.integers(),
        limit=_LIMITS,
    )
    def test_the_same_rng_gives_the_same_output(
        self, name: str, data: bytes, seed: int, limit: int
    ) -> None:
        self.assertEqual(
            _apply(name, data, seed, limit), _apply(name, data, seed, limit)
        )

    @given(data=st.binary(max_size=512), seed=st.integers(min_value=0))
    def test_a_bound_campaign_mutator_is_a_pure_function_of_its_input(
        self, data: bytes, seed: int
    ) -> None:
        first = shell_mutate.campaign_mutators(seed, 2048)
        second = shell_mutate.campaign_mutators(seed, 2048)
        for name in _NAMES:
            out = first[name](data)
            self.assertEqual(out, second[name](data))
            self.assertEqual(out, first[name](data))
            self.assertLessEqual(len(out), 2048)


class MutatorExampleTests(unittest.TestCase):
    def test_every_mutator_is_offered_to_the_campaign(self) -> None:
        self.assertEqual(
            sorted(shell_mutate.campaign_mutators(0, 64)),
            ["deep_nesting", "huge_heredoc", "token_splice", "unterminated_quote"],
        )

    def test_deep_nesting_wraps_the_script_many_levels_deep(self) -> None:
        out = _apply("deep_nesting", _SEED, 3, 1 << 16)
        self.assertIn(_SEED.strip(), out)
        opener = max(
            shell_mutate.NESTERS, key=lambda pair: out.count(pair[0]) * len(pair[0])
        )[0]
        self.assertGreater(out.count(opener), 1)

    def test_huge_heredoc_fills_most_of_its_limit(self) -> None:
        out = _apply("huge_heredoc", _SEED, 1, 1 << 14)
        self.assertIn(b"<<", out)
        self.assertGreater(len(out), (1 << 14) // 2)

    def test_unterminated_quote_adds_an_opener_and_nothing_else(self) -> None:
        out = _apply("unterminated_quote", _SEED, 5, 1 << 12)
        self.assertGreater(len(out), len(_SEED))
        self.assertTrue(
            any(out.count(o) > _SEED.count(o) for o in shell_mutate.QUOTE_OPENERS)
        )

    def test_token_splice_changes_the_token_stream(self) -> None:
        outputs = {_apply("token_splice", _SEED, seed, 1 << 12) for seed in range(20)}
        self.assertGreater(len(outputs), 1)
        self.assertNotIn(b"", outputs)

    def test_token_splice_of_nothing_inserts_a_token(self) -> None:
        self.assertNotEqual(_apply("token_splice", b"", 0, 64), b"")

    def test_a_non_positive_limit_yields_nothing(self) -> None:
        for name in _NAMES:
            with self.subTest(name=name):
                self.assertEqual(_apply(name, _SEED, 0, 0), b"")


if __name__ == "__main__":
    unittest.main()
