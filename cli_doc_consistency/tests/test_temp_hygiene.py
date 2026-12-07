"""The grouped suites leave nothing behind in the system temp dir.

Their fixture trees were bare ``mkdtemp()`` calls nothing removed, so every run of this
folder's suite, once per gate of it, left about a dozen trees in the per-user temp
dir. This case runs every other grouped suite in a child whose temp dir is a fresh empty
folder, and requires the folder to be empty again when the child exits.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SUITE_DIR = Path(__file__).resolve().parent
#: Seconds the child may take to run the grouped suites on a loaded machine.
_CHILD_TIMEOUT_SECONDS = 300.0


def _sibling_suites() -> list[str]:
    """Every grouped suite module beside this one, by import name.

    Derived rather than listed, so a suite added later is checked without an edit; this
    module is left out, since the child running it would start another child.
    """
    own = Path(__file__).stem
    return sorted(p.stem for p in _SUITE_DIR.glob("test_*.py") if p.stem != own)


def _child_env(temp: str) -> dict[str, str]:
    """This environment, with every temp-dir variable ``tempfile`` reads set to *temp*.

    ``tempfile`` reads TMPDIR on POSIX and TEMP / TMP on Windows, so all three are set.
    PYTHONPATH carries this process's own import path, so the child finds the subject
    however this suite was launched.
    """
    env = dict(os.environ)
    for name in ("TMPDIR", "TEMP", "TMP"):
        env[name] = temp
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    return env


class SuitesLeaveNoTempTreesTest(unittest.TestCase):
    """The grouped suites, run to completion, remove every temp tree they made."""

    def test_the_grouped_suites_leave_their_temp_dir_empty(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        # The child's output goes to an anonymous file, not a pipe: a timeout cannot
        # bound a pipe a surviving grandchild still holds open, and a file has no
        # reader to block, so RL005's hazard is absent here.
        with tempfile.TemporaryFile() as log:
            done = subprocess.run(  # reliability: ignore[RL005] stdout is a file, not a pipe
                [sys.executable, "-m", "unittest", "-q", *_sibling_suites()],
                cwd=_SUITE_DIR,
                env=_child_env(temp),
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=_CHILD_TIMEOUT_SECONDS,
            )
            log.seek(0)
            output = log.read().decode("utf-8", "replace")
        self.assertEqual(done.returncode, 0, output)
        self.assertEqual(sorted(os.listdir(temp)), [])


if __name__ == "__main__":
    unittest.main()
