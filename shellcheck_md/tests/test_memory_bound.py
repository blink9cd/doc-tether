"""Grouped suite: the memory bound on every shellcheck call, and what a breach reports.

A pathological fence (a heredoc of a few hundred thousand lines) drives shellcheck past
several gigabytes, so each call carries a memory bound beside its wall-clock one. A breach,
or a watchdog that could not read the process tree, is a run with no verdict: exit 2 naming
the bound, never a traceback and never a clean pass. Most cases fake the run seam one level
down, at ``bounded_run.run_bounded``; one crosses into a real ShellCheck with a tiny bound
and skips, saying why, on a host that has none or cannot watch memory.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shellcheck_md as sut  # noqa: E402 - import follows the sys.path bootstrap above
import shellcheck_launch  # noqa: E402 - on sys.path once shellcheck_md is imported

_DOC = "# Doc\n```bash\necho hi\n```\n"
_LIMIT = 4096
# A heredoc long enough that ShellCheck runs for most of a second and grows well past the
# live case's bound (2,000 lines measured about 56 MB), so the watchdog sees the breach
# however briefly the process would otherwise live.
_HEAVY_DOC = "```bash\ncat <<EOF\n" + "line $x\n" * 2000 + "EOF\n```\n"
_LIVE_LIMIT = 16 << 20
_SKIP_LIVE = (
    "the live breach needs a shellcheck on PATH and a host bounded_run can watch"
)


def _breach(argv: Sequence[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    """A stand-in run that breaches its bound the way the watchdog reports one."""
    raise shellcheck_launch.bounded_run.MemoryLimitExceeded(argv, _LIMIT, 2 * _LIMIT)


def _blind(argv: Sequence[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    """A stand-in run whose watchdog could not read the tree."""
    raise shellcheck_launch.bounded_run.MemoryWatchFailed(argv, _LIMIT)


class MemoryLimitForTests(unittest.TestCase):
    def test_a_watched_platform_gets_the_bound(self) -> None:
        for platform in ("darwin", "linux", "win32"):
            with self.subTest(platform=platform):
                self.assertEqual(
                    shellcheck_launch.memory_limit_for(platform),
                    shellcheck_launch.MEMORY_LIMIT_BYTES,
                )

    def test_an_unwatched_platform_gets_none_rather_than_a_refused_bound(self) -> None:
        """bounded_run refuses memory_limit= on unsupported platforms, so asking would break every run."""
        self.assertIsNone(shellcheck_launch.memory_limit_for("sunos5"))

    def test_the_bound_leaves_headroom_over_a_whole_tree_run(self) -> None:
        """A whole tree's fences measured about 65 MB; the bound must be far above that."""
        self.assertGreaterEqual(shellcheck_launch.MEMORY_LIMIT_BYTES, 1 << 30)


class RunShellcheckTests(unittest.TestCase):
    def test_the_call_carries_the_platform_bound_and_the_timeout(self) -> None:
        done = subprocess.CompletedProcess(["sc"], 1, "out\n", "err\n")
        with mock.patch.object(
            shellcheck_launch.bounded_run, "run_bounded", return_value=done
        ) as run:
            result = shellcheck_launch.run_shellcheck(["sc", "a.sh"], 7.5, "darwin")
        self.assertEqual(result, (1, "out\nerr\n"))
        run.assert_called_once_with(
            ["sc", "a.sh"],
            timeout=7.5,
            memory_limit=shellcheck_launch.MEMORY_LIMIT_BYTES,
        )

    def test_stdout_without_trailing_newline_does_not_weld_onto_stderr(self) -> None:
        done = subprocess.CompletedProcess(
            ["sc"], 1, "a.sh:1:1: warning: msg [SC2086]", "stderr line\n"
        )
        with mock.patch.object(
            shellcheck_launch.bounded_run, "run_bounded", return_value=done
        ):
            result = shellcheck_launch.run_shellcheck(["sc", "a.sh"], 7.5, "linux")
        self.assertEqual(result, (1, "a.sh:1:1: warning: msg [SC2086]\nstderr line\n"))

    def test_an_unwatched_platform_runs_with_the_timeout_alone(self) -> None:
        done = subprocess.CompletedProcess(["sc"], 0, "", "")
        with mock.patch.object(
            shellcheck_launch.bounded_run, "run_bounded", return_value=done
        ) as run:
            shellcheck_launch.run_shellcheck(["sc"], 3.0, "sunos5")
        run.assert_called_once_with(["sc"], timeout=3.0, memory_limit=None)

    def test_a_breach_is_could_not_run_naming_the_bound(self) -> None:
        with mock.patch.object(shellcheck_launch.bounded_run, "run_bounded", _breach):
            with self.assertRaises(sut.CouldNotRun) as caught:
                shellcheck_launch.run_shellcheck(["sc"], 3.0, "darwin")
        self.assertIn("memory bound", str(caught.exception))
        self.assertIn(str(_LIMIT), str(caught.exception))

    def test_a_blind_watchdog_is_could_not_run_too(self) -> None:
        with mock.patch.object(shellcheck_launch.bounded_run, "run_bounded", _blind):
            with self.assertRaises(sut.CouldNotRun) as caught:
                shellcheck_launch.run_shellcheck(["sc"], 3.0, "linux")
        self.assertIn("could not be watched", str(caught.exception))


class CliBreachTests(unittest.TestCase):
    def _main(self, directory: str) -> tuple[int, str, str]:
        md = Path(directory) / "doc.md"
        md.write_text(_DOC, encoding="utf-8", newline="\n")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = sut.main(
                ["--shellcheck", str(Path(directory) / "sc"), "--files", str(md)]
            )
        return code, out.getvalue(), err.getvalue()

    def test_the_cli_reports_a_breach_as_exit_2_with_no_report(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(shellcheck_launch.bounded_run, "run_bounded", _breach),
        ):
            code, out, err = self._main(directory)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("could-not-run", err)
        self.assertIn("memory bound", err)


@unittest.skipUnless(
    shutil.which("shellcheck") and sys.platform in ("darwin", "linux", "win32"),
    _SKIP_LIVE,
)
class LiveBreachTests(unittest.TestCase):
    def test_a_real_shellcheck_over_a_tiny_bound_is_killed_and_reported(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(shellcheck_launch, "MEMORY_LIMIT_BYTES", _LIVE_LIMIT),
        ):
            md = Path(directory) / "doc.md"
            md.write_text(_HEAVY_DOC, encoding="utf-8", newline="\n")
            with self.assertRaises(sut.CouldNotRun) as caught:
                sut.lint_markdown([md], shellcheck="shellcheck")
        self.assertIn("memory bound", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
