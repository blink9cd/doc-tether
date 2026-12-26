"""Grouped suite: reaching the SL checks from a real file, and from main.

Separate from the check-level suite because the failure modes are different ones: a capped
or undecodable read that yields no text at all, the marker gate that decides whether a file
is examined, and the merge that interleaves SL findings with shellcheck's by position rather
than grouping them by origin.
"""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above
from _fixtures import GUARD_LINE, MARKER_LINE  # noqa: E402 - beside this module, via the loader's top_level_dir


class TestReadTextCapped(unittest.TestCase):
    """Reading a subject is bounded and never raises into the scan."""

    def test_reads_text(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.sh"
            path.write_text("echo hi\n", encoding="utf-8", newline="\n")
            self.assertEqual(shell_lint.read_text_capped(path), "echo hi\n")

    def test_binary_is_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.sh"
            path.write_bytes(b"\xff\xfe\x00binary")
            self.assertIsNone(shell_lint.read_text_capped(path))

    def test_unreadable_is_skipped_with_a_warning(self) -> None:
        with TemporaryDirectory() as tmp:
            with self.assertLogs(shell_lint.LOGGER, level="WARNING"):
                self.assertIsNone(shell_lint.read_text_capped(Path(tmp) / "gone.sh"))

    def test_cap_bounds_the_read(self) -> None:
        with mock.patch.object(shell_lint, "SOURCED_SCAN_BYTES", 4):
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "a.sh"
                path.write_text("abcdefgh", encoding="utf-8", newline="\n")
                self.assertEqual(shell_lint.read_text_capped(path), "abcd")

    def test_cap_splitting_multibyte_utf8_decodes_prefix(self) -> None:
        """L22: hitting the byte cap mid-character must not drop the whole file."""
        with mock.patch.object(shell_lint, "SOURCED_SCAN_BYTES", 4):
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "a.sh"
                # 3 ASCII bytes + 3-byte UTF-8 char (U+2603) -> cap=4 cuts mid-char.
                path.write_bytes("abc\u2603tail".encode("utf-8"))
                self.assertEqual(shell_lint.read_text_capped(path), "abc")


class TestScanSourcedScripts(unittest.TestCase):
    """The per-file scan collects across subjects and skips what it cannot read."""

    def test_collects_marked_and_ignores_unmarked(self) -> None:
        with TemporaryDirectory() as tmp:
            marked = Path(tmp) / "a.sh"
            marked.write_text(
                "# sourced-script\nexit 1\n", encoding="utf-8", newline="\n"
            )
            plain = Path(tmp) / "b.sh"
            plain.write_text("exit 1\n", encoding="utf-8", newline="\n")
            findings = shell_lint.scan_sourced_scripts([marked, plain])
        self.assertEqual({f.code for f in findings}, {"SL001", "SL003"})
        self.assertEqual({f.path for f in findings}, {str(marked)})

    def test_unreadable_subject_is_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            with self.assertLogs(shell_lint.LOGGER, level="WARNING"):
                self.assertEqual(
                    shell_lint.scan_sourced_scripts([Path(tmp) / "gone.sh"]), []
                )


class TestSourcedScriptsThroughMain(unittest.TestCase):
    """The checks reach the CLI, merge with shellcheck findings, and gate."""

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = shell_lint.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _write(self, tmp: str, name: str, text: str) -> Path:
        path = Path(tmp) / name
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def test_unmarked_script_self_skips(self) -> None:
        """A marker-free tree is clean (self-skips without findings)."""
        with TemporaryDirectory() as tmp:
            path = self._write(tmp, "a.sh", "set -euo pipefail\nexit 1\n")
            with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")):
                exit_code, out, _ = self._run(["--path", str(path)])
        self.assertEqual(exit_code, 0)
        self.assertNotIn("SL0", out)

    def test_marked_violating_script_gates(self) -> None:
        with TemporaryDirectory() as tmp:
            path = self._write(
                tmp, "a.sh", "# sourced-script\nset -euo pipefail\nexit 1\n"
            )
            with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")):
                exit_code, out, _ = self._run(["--path", str(path)])
        self.assertEqual(exit_code, 1)
        for finding_id in ("SL001", "SL002", "SL003"):
            self.assertIn(finding_id, out)

    def test_marked_compliant_script_is_clean(self) -> None:
        body = MARKER_LINE + GUARD_LINE + "f() { return 1; }\n"
        with TemporaryDirectory() as tmp:
            path = self._write(tmp, "a.sh", body)
            with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")):
                exit_code, out, _ = self._run(["--path", str(path)])
        self.assertEqual(exit_code, 0)
        self.assertIn("0 finding(s).", out)

    def test_native_and_shellcheck_findings_merge_sorted(self) -> None:
        with TemporaryDirectory() as tmp:
            path = self._write(tmp, "a.sh", "# sourced-script\nexit 1\n")
            shellcheck_out = f"{path}:1:1: note: Shebang missing. [SC2148]\n"
            with mock.patch.object(
                shell_lint, "_run_shellcheck", return_value=(1, shellcheck_out)
            ):
                exit_code, out, _ = self._run(["--path", str(path)])
        self.assertEqual(exit_code, 1)
        codes = [ln.rsplit("[", 1)[1].rstrip("]") for ln in out.splitlines()[:-1]]
        self.assertEqual(codes, ["SC2148", "SL003", "SL001"])

    def test_json_includes_native_findings(self) -> None:
        with TemporaryDirectory() as tmp:
            path = self._write(tmp, "a.sh", "# sourced-script\nexit 1\n")
            with mock.patch.object(shell_lint, "_run_shellcheck", return_value=(0, "")):
                exit_code, out, _ = self._run(["--path", str(path), "--json"])
        self.assertEqual(exit_code, 1)
        self.assertEqual({item["code"] for item in json.loads(out)}, {"SL001", "SL003"})
