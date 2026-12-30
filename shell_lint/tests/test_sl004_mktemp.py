"""Grouped suite: SL004, a ``mktemp`` given no template.

The detector is a total function over lines, so the flagged / not-flagged table is pinned
with literals; the last two classes reach it from a real file and from ``main``, where it
runs over every discovered script rather than only the marked ones SL001-SL003 examine.
"""

from __future__ import annotations

import io
import sys
import time
import unittest
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above

# A deterministic Hypothesis run, registered at import: derandomized so a gate run is
# repeatable, and deadline=None with too_slow suppressed, because a wall-clock deadline
# measures machine load rather than the detector.
settings.register_profile(
    "deterministic",
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("deterministic")

# Each line makes exactly one bare call, so each must yield exactly one finding.
FLAGGED: tuple[str, ...] = (
    "d=$(mktemp -d)",
    "f=$(mktemp)",
    "mktemp -d -t x",
    "mktemp -dt prefix",
    "mktemp -q",
    "d=`mktemp -d`",
    "cd /x && mktemp -d",
    "true; mktemp -d",
    "mktemp -d 2>/dev/null",
    "mktemp -d 2>&1",
    "mktemp -d 1>&2",
    "mktemp -d 2>|out",
    'if d="$(mktemp -d)"; then :; fi',
    "if mktemp -d >/dev/null; then :; fi",
    'local tmp; tmp="$(mktemp -d -t "x.XXXXXX")"',
    "mktemp --dry-run",
    'echo "$(mktemp)"',
    'echo "$( (echo a); mktemp -d)"',
    "  mktemp -d | read -r d",
    "echo 'a;b' && mktemp -d",
    'echo "a;b" && mktemp -d',
    'echo \\"x && mktemp -d',
)

NOT_FLAGGED: tuple[str, ...] = (
    'd=$(mktemp -d "$X/name.XXXXXX")',
    'd=$(mktemp -d "${TMPDIR:-/tmp}/n.XXXXXX")',
    'f=$(mktemp "$tmpl")',
    "f=$(mktemp $(pwd)/x.XXXXXX)",
    'mktemp -p "$dir"',
    "mktemp -dp /x",
    'mktemp --tmpdir="$d"',
    "mktemp -- -odd.XXXXXX",
    "mktemp -",
    "# d=$(mktemp -d)",
    "echo hi  # then mktemp -d",
    "echo mktemp",
    'echo "run; mktemp -d"',
    "echo 'x && mktemp'",
    'echo "a \'b; mktemp -d"',
    'echo "it says \\"$(echo; mktemp -d x.XXXXXX)\\""',
    "mktemp_dir=1",
    'mktemp() { command mktemp "$@"; }',
    "d=$(mktemp \\",
    'd=$(mktemp "unclosed',
)


def _find(text: str) -> list[tuple[int, str]]:
    """Run the detector over *text* split into lines."""
    return shell_lint.find_bare_mktemp(text.splitlines())


class TestFlagged(unittest.TestCase):
    """Every bare form is reported once, on its own line."""

    def test_each_flagged_form(self) -> None:
        for line in FLAGGED:
            with self.subTest(line=line):
                found = _find(f"echo start\n{line}\n")
                self.assertEqual([number for number, _ in found], [2])

    def test_two_calls_on_one_line_are_two_findings(self) -> None:
        self.assertEqual(len(_find("a=$(mktemp -d); b=$(mktemp)\n")), 2)

    def test_many_mktemp_calls_on_one_line_stay_linear(self) -> None:
        """_bare_uses_on_line must track string/substitution state in O(N)."""
        line = ";mktemp" * 4000
        start = time.perf_counter()
        findings = shell_lint.find_bare_mktemp([line])
        elapsed = time.perf_counter() - start
        self.assertEqual(len(findings), 4000)
        self.assertLess(elapsed, 1.0)

    def test_message_names_the_fix_and_the_reason(self) -> None:
        ((_, message),) = _find("d=$(mktemp -d)\n")
        self.assertIn('mktemp -d "${TMPDIR:-/tmp}/<name>.XXXXXX"', message)
        self.assertIn("ignores TMPDIR", message)

    def test_code_and_severity_are_public(self) -> None:
        self.assertEqual(shell_lint.CHECK_BARE_MKTEMP, "SL004")
        self.assertEqual(shell_lint.MKTEMP_SEVERITY, "error")

    def test_form_feed_and_line_separator_do_not_shift_line_numbers(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "ff.sh"
            script.write_text(
                "#!/bin/bash\necho 'a\x0cb\u2028c'\nmktemp -d\n",
                encoding="utf-8",
                newline="\n",
            )
            findings = shell_lint.scan_bare_mktemp([script])
        self.assertEqual([(f.line, f.code) for f in findings], [(3, "SL004")])


class TestNotFlagged(unittest.TestCase):
    """A template, a chosen folder, prose, data and unreadable calls are all left alone."""

    def test_each_clean_form(self) -> None:
        for line in NOT_FLAGGED:
            with self.subTest(line=line):
                self.assertEqual(_find(f"{line}\n"), [])

    def test_heredoc_body_is_prose(self) -> None:
        text = "cat <<EOF\nd=$(mktemp -d)\nEOF\nf=$(mktemp)\n"
        self.assertEqual([number for number, _ in _find(text)], [4])

    def test_here_string_does_not_suppress_sl004(self) -> None:
        """A bash here-string (<<<) must not skip subsequent bare mktemp calls."""
        text = "cat <<<word\nd=$(mktemp -d)\n"
        self.assertEqual([number for number, _ in _find(text)], [2])


class TestSuppression(unittest.TestCase):
    """The reasoned trailing directive clears a finding; an unreasoned one is reported."""

    def test_reasoned_directive_clears_it(self) -> None:
        line = "d=$(mktemp -d)  # shell_lint: ignore[SL004] runs only on Linux CI"
        self.assertEqual(_find(line), [])

    def test_unreasoned_directive_is_reported(self) -> None:
        ((number, message),) = _find("d=$(mktemp -d)  # shell_lint: ignore[SL004]\n")
        self.assertEqual(number, 1)
        self.assertIn("gives no reason", message)

    def test_directive_for_another_code_does_not_clear_it(self) -> None:
        found = _find("d=$(mktemp -d)  # shell_lint: ignore[SL001] some reason\n")
        self.assertEqual(len(found), 1)
        self.assertNotIn("gives no reason", found[0][1])

    def test_directive_on_a_clean_line_is_inert(self) -> None:
        self.assertEqual(_find("echo hi  # shell_lint: ignore[SL004]\n"), [])


class TestIsBareMktemp(unittest.TestCase):
    """The argument reading, pinned on word lists directly."""

    def test_cases(self) -> None:
        cases: Sequence[tuple[list[str], bool]] = (
            ([], True),
            (["-d"], True),
            (["-t"], True),
            (["-t", "x"], True),
            (["-tx"], True),
            (["-t", "x", "y.XXXXXX"], False),
            (["--"], True),
            (["--", "a"], False),
            (["--suffix=.txt"], True),
            (["--tmpdir"], True),
            (["a.XXXXXX"], False),
        )
        for words, expected in cases:
            with self.subTest(words=words):
                self.assertIs(shell_lint.is_bare_mktemp(words), expected)


class TestFuzzProperty(unittest.TestCase):
    """The property below also runs in the plain unittest suite, not only under pytest."""

    def test_the_detector_holds_its_property(self) -> None:
        test_fuzz_find_bare_mktemp()

    def test_a_line_holding_a_form_feed_keeps_its_number(self) -> None:
        # Regression: the detector once re-split its joined input with str.splitlines, which
        # also breaks at a form feed, so every later line was numbered one too high.
        found = _find_lines(["echo a\x0cb", "d=$(mktemp -d)"])
        self.assertEqual([number for number, _ in found], [2])


def _find_lines(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Run the detector over *lines* as given, unsplit."""
    return shell_lint.find_bare_mktemp(lines)


# Arbitrary text, the table's own forms, and each form glued to arbitrary text, so the
# search reaches the argument reader and the directive rather than only the no-match path.
_TABLE_FORMS = st.sampled_from(FLAGGED + NOT_FLAGGED)
_LINE = st.one_of(
    st.text(), _TABLE_FORMS, st.builds(lambda a, b: a + b, st.text(), _TABLE_FORMS)
)


@given(st.lists(_LINE))
def test_fuzz_find_bare_mktemp(lines: list[str]) -> None:
    """Never raises, and every finding names a real input line with the SL004 message."""
    for number, message in shell_lint.find_bare_mktemp(lines):
        assert 1 <= number <= len(lines)
        assert message.startswith("mktemp without a template")
        assert "mktemp" in lines[number - 1]


class TestScanBareMktemp(unittest.TestCase):
    """SL004 reaches every discovered script, marked or not, and skips unreadable ones."""

    def test_findings_carry_path_line_and_code(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "a.sh"
            script.write_text(
                "#!/bin/sh\nd=$(mktemp -d)\n", encoding="utf-8", newline="\n"
            )
            binary = Path(tmp) / "b.sh"
            binary.write_bytes(b"\xff\xfe\x00")
            (finding,) = shell_lint.scan_bare_mktemp([script, binary])
        self.assertEqual(
            (finding.path, finding.line, finding.column, finding.code),
            (str(script), 2, 1, "SL004"),
        )
        self.assertEqual(finding.severity, "error")


class TestMainReportsSl004(unittest.TestCase):
    """main merges SL004 with shellcheck's findings and exits 1 on it."""

    def test_main_exits_one_on_a_bare_mktemp(self) -> None:
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "a.sh"
            script.write_text(
                "#!/bin/sh\nd=$(mktemp -d)\n", encoding="utf-8", newline="\n"
            )
            out = io.StringIO()
            with (
                mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")),
                redirect_stdout(out),
            ):
                code = shell_lint.main(["--path", str(script), "--include-ignored"])
        self.assertEqual(code, 1)
        self.assertIn("a.sh:2:1: error: mktemp without a template", out.getvalue())
        self.assertIn("[SL004]", out.getvalue())


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    unittest.main()
