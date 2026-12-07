"""Grouped suite: SL004, a ``mktemp`` given no template, inside fenced shell blocks.

The detector is shell_lint's, so the same flagged / clean table runs here through
``lint_markdown`` -- with shellcheck faked out -- to pin what is this tool's own: each
finding lands on its Markdown line and column, and the verdict counts it.
"""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# The shared table lives with the detector's own suite; read it from there rather than
# restating it, so the two tools are pinned against one list.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shell_lint" / "tests"))

import shellcheck_md as sut  # noqa: E402 - import follows the sys.path bootstrap above
from test_sl004_mktemp import FLAGGED, NOT_FLAGGED  # noqa: E402 - via the insert above


def _clean_shellcheck(
    _exe: str, _paths: Sequence[Path], _timeout: float
) -> tuple[int, str]:
    """A shellcheck that finds nothing, so every finding left is SL004."""
    return 0, ""


def _lint(markdown: str) -> list[sut.Finding]:
    """Lint one Markdown document with shellcheck faked clean."""
    with tempfile.TemporaryDirectory() as directory:
        md = Path(directory) / "doc.md"
        md.write_text(markdown, encoding="utf-8", newline="\n")
        with mock.patch.object(sut, "_run_shellcheck", _clean_shellcheck):
            return sut.lint_markdown([md])


class TestFenceTable(unittest.TestCase):
    """The shared table, one fence per entry, after a line of prose."""

    def test_each_flagged_form_maps_to_its_markdown_line(self) -> None:
        for line in FLAGGED:
            with self.subTest(line=line):
                findings = _lint(f"intro\n```bash\necho start\n{line}\n```\n")
                self.assertEqual([(f.line, f.code) for f in findings], [(4, "SL004")])

    def test_each_clean_form_is_left_alone(self) -> None:
        for line in NOT_FLAGGED:
            with self.subTest(line=line):
                self.assertEqual(_lint(f"```sh\n{line}\n```\n"), [])

    def test_a_heredoc_in_a_fence_is_prose(self) -> None:
        fence = "```bash\ncat <<EOF\nd=$(mktemp -d)\nEOF\n```\n"
        self.assertEqual(_lint(fence), [])

    def test_a_non_shell_fence_is_not_examined(self) -> None:
        self.assertEqual(_lint("```text\nd=$(mktemp -d)\n```\n"), [])


class TestFenceSuppression(unittest.TestCase):
    """The same directive works in a fence."""

    def test_reasoned_directive_clears_it(self) -> None:
        body = "d=$(mktemp -d)  # shell_lint: ignore[SL004] a Linux-only recipe"
        self.assertEqual(_lint(f"```bash\n{body}\n```\n"), [])

    def test_unreasoned_directive_is_reported(self) -> None:
        (finding,) = _lint(
            "```bash\nd=$(mktemp -d)  # shell_lint: ignore[SL004]\n```\n"
        )
        self.assertIn("gives no reason", finding.message)


class TestFencePosition(unittest.TestCase):
    """Line, column and severity are the Markdown file's, nested fences included."""

    def test_nested_fence_column_is_put_back(self) -> None:
        (finding,) = _lint("- item\n\n    ```bash\n    d=$(mktemp -d)\n    ```\n")
        self.assertEqual((finding.line, finding.column), (4, 5))
        self.assertEqual(finding.severity, "error")
        self.assertIn('"${TMPDIR:-/tmp}/<name>.XXXXXX"', finding.message)

    def test_sl004_sorts_with_shellcheck_findings(self) -> None:
        def fake(_exe: str, paths: Sequence[Path], _timeout: float) -> tuple[int, str]:
            return 1, f"{paths[0]}:3:1: warning: Issue. [SC1234]\n"

        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "doc.md"
            md.write_text(
                "```bash\nd=$(mktemp)\nbad\n```\n", encoding="utf-8", newline="\n"
            )
            with mock.patch.object(sut, "_run_shellcheck", fake):
                findings = sut.lint_markdown([md])
        self.assertEqual(
            [(f.line, f.code) for f in findings], [(2, "SL004"), (3, "SC1234")]
        )


class TestFenceVerdict(unittest.TestCase):
    """main exits 1 on an SL004 finding even when shellcheck is clean."""

    def test_main_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "doc.md"
            md.write_text(
                "```bash\nd=$(mktemp -d)\n```\n", encoding="utf-8", newline="\n"
            )
            out = io.StringIO()
            with (
                mock.patch.object(sut, "_run_shellcheck", _clean_shellcheck),
                redirect_stdout(out),
            ):
                code = sut.main(["--shellcheck", "shellcheck", "--files", str(md)])
        self.assertEqual(code, 1)
        self.assertIn("doc.md:2:1: error: mktemp without a template", out.getvalue())


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    unittest.main()
