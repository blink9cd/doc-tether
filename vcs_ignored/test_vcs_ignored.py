#!/usr/bin/env python3
"""Unit tests for vcs_ignored -- bare-runnable (python test_vcs_ignored.py).

The happy paths build REAL git repositories under a temp dir: the module's whole
claim is that git owns ignore semantics, and a faked git would only test the fake.
The failure paths (absent, timeout, non-zero) inject the run seam, because a real
git cannot be made to fail on demand -- which is why the seam exists.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# The library under test sits beside this file; import it by location (section 7) so the
# test runs from any cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import vcs_ignored  # noqa: E402 - import follows the sys.path bootstrap above

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bounded_run"))

import bounded_run  # noqa: E402 - import follows the sys.path bootstrap above


def _git(repo: Path, *args: str) -> None:
    """Run one git command in *repo*, failing the test loudly if git itself fails."""
    # bounded_run, not a capturing subprocess.run with a timeout: on expiry that
    # shape kills only the direct child, then blocks re-reading pipes a grandchild still
    # holds. run_bounded takes no check=, so check_returncode supplies the same
    # raise-on-failure -- a git that fails here is a broken fixture, not a test outcome.
    proc = bounded_run.run_bounded(
        ["git", *args], timeout=vcs_ignored.DEFAULT_TIMEOUT_SECONDS, cwd=repo
    )
    proc.check_returncode()


# A host without git on PATH skips these and still runs the seam-injected class below,
# which needs no git, so git's absence reads as an environment fact rather than a test
# failure.
@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class RealRepoTest(unittest.TestCase):
    """The answer against a real git work tree."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name).resolve()
        _git(self.repo, "init", "-q")
        # A committed identity is needed for `git add`/`commit` on a bare machine.
        _git(self.repo, "config", "user.email", "test@example.invalid")
        _git(self.repo, "config", "user.name", "test")

    def _write(self, rel: str, text: str = "x\n") -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        # newline="" keeps the fixture byte-identical on every host: text mode would
        # otherwise translate "\n" to the platform line ending.
        path.write_text(text, encoding="utf-8", newline="")
        return path

    def test_an_ignored_file_is_reported(self) -> None:
        self._write(".gitignore", "scratch.log\n")
        ignored = self._write("scratch.log")
        self.assertIn(ignored, vcs_ignored.ignored_entries(self.repo))

    def test_a_wholly_ignored_directory_collapses_to_one_entry(self) -> None:
        # --directory is what lets a caller's os.walk prune the subtree instead of
        # matching every file inside it.
        self._write(".gitignore", "junk/\n")
        self._write("junk/a.txt")
        self._write("junk/b.txt")
        entries = vcs_ignored.ignored_entries(self.repo)
        self.assertIn(self.repo / "junk", entries)
        self.assertNotIn(self.repo / "junk" / "a.txt", entries)

    def test_a_tracked_file_is_never_reported_even_when_it_matches_a_rule(self) -> None:
        # The predicate is "untracked AND ignored". git tracks it, so it ships, so the
        # gate must still measure it -- this is why --others is on the command line.
        self._write(".gitignore", "*.log\n")
        kept = self._write("kept.log")
        _git(self.repo, "add", "-f", "kept.log")
        self.assertNotIn(kept, vcs_ignored.ignored_entries(self.repo))

    def test_only_entries_under_the_target_are_returned(self) -> None:
        self._write(".gitignore", "junk/\n")
        self._write("junk/a.txt")
        self._write("sub/junk/b.txt")
        # sub/kept.txt is load-bearing, not scenery. `ls-files --directory` collapses a
        # directory that NO pattern matches but whose every entry is ignored, so without
        # a non-ignored file here git reports "sub/" itself -- and the target would then
        # trip the target-is-ignored rule (exercised on its own below) before this
        # under-the-target filter ever ran.
        self._write("sub/kept.txt")
        entries = vcs_ignored.ignored_entries(self.repo / "sub")
        self.assertEqual(entries, (self.repo / "sub" / "junk",))

    def test_a_target_inside_ignored_territory_prunes_nothing(self) -> None:
        # Pointing a gate AT ignored output -- verifying a staged kit under an ignored
        # dist/ before shipping it -- is deliberate. Pruning every candidate there would
        # report a clean gate over nothing.
        self._write(".gitignore", "dist/\n")
        self._write("dist/staged/a.txt")
        self.assertEqual(vcs_ignored.ignored_entries(self.repo / "dist"), ())
        self.assertEqual(vcs_ignored.ignored_entries(self.repo / "dist" / "staged"), ())

    def test_a_file_target_asks_about_its_parent(self) -> None:
        # git cwd needs a directory; a caller may legitimately point --path at one file.
        # What that has to pin is WHICH directory git is asked about, so this reads the
        # seam and not the return value: nothing is ever under a file, so () is the only
        # value ANY implementation of that line could produce and asserting on it would
        # pass just as happily with the file-handling deleted.
        target = self._write(".gitignore", "scratch.log\n")
        asked: list[Path] = []

        def recording(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            asked.append(cwd)
            # Absent stops the sequence at the first call, so `asked` holds exactly the
            # directory the module chose to ask about -- one value, not a haystack.
            return vcs_ignored.GIT_ABSENT_CODE, b""

        vcs_ignored.ignored_entries(target, run_git=recording)
        self.assertEqual(asked, [self.repo])

    @unittest.skipIf(
        sys.platform == "win32", "creating a symlink needs a privilege there"
    )
    def test_an_ignored_symlink_never_excludes_the_tracked_tree_it_points_at(
        self,
    ) -> None:
        # Regression: entries were resolve()d, so an ignored link `latest -> pkg` came
        # back as pkg itself, and every caller pruned tracked, shipping source: a false
        # clean. The pattern has no trailing slash, so git does report the link.
        self._write(".gitignore", "latest\n")
        self._write("pkg/mod.py")
        _git(self.repo, "add", ".gitignore", "pkg/mod.py")
        (self.repo / "latest").symlink_to("pkg", target_is_directory=True)
        entries = vcs_ignored.ignored_entries(self.repo)
        self.assertNotIn(self.repo / "pkg", entries)
        self.assertEqual(entries, ())

    def test_a_directory_outside_any_repository_prunes_nothing(self) -> None:
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: outside.rmdir())
        self.assertEqual(vcs_ignored.ignored_entries(outside), ())

    def test_core_fsmonitor_is_not_executed(self) -> None:
        self._write(".gitignore", "scratch.log\n")
        ignored = self._write("scratch.log")
        marker = self.repo / "pwned"
        cmd = f'"{sys.executable}" -c "from pathlib import Path; Path({str(marker)!r}).write_text(\'x\')"'
        _git(self.repo, "config", "core.fsmonitor", cmd)
        entries = vcs_ignored.ignored_entries(self.repo)
        self.assertFalse(marker.exists(), "core.fsmonitor was executed")
        self.assertIn(ignored, entries)

    def test_run_git_prepends_fsmonitor_disable_flags_and_sanitizes_env(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout=b"", stderr=b""
        )
        poisoned = {
            "PATH": "/usr/bin",
            "GIT_DIR": "/tmp/evil.git",
            "GIT_WORK_TREE": "/tmp/evil",
            "GIT_COMMON_DIR": "/tmp/evil-common",
            "GIT_INDEX_FILE": "/tmp/evil-index",
            "GIT_OBJECT_DIRECTORY": "/tmp/evil-obj",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/tmp/evil-alt",
            "GIT_EXEC_PATH": "/tmp/evil-exec",
        }
        with (
            mock.patch.dict("os.environ", poisoned, clear=True),
            mock.patch.object(
                vcs_ignored, "_resolve_git_bin", return_value="/usr/bin/git"
            ),
            mock.patch.object(
                vcs_ignored.bounded_run, "run_bounded_bytes", return_value=fake_proc
            ) as fake,
        ):
            vcs_ignored.run_git(["rev-parse", "--show-toplevel"], self.repo, 5.0)
        argv = fake.call_args.args[0]
        self.assertEqual(
            argv[:5],
            [
                "/usr/bin/git",
                "-c",
                "core.fsmonitor=",
                "-c",
                "core.useBuiltinFSMonitor=false",
            ],
        )
        passed_env = fake.call_args.kwargs["env"]
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_EXEC_PATH",
        ):
            self.assertNotIn(key, passed_env)
        self.assertEqual(passed_env["PATH"], "/usr/bin")

    def test_run_git_returns_absent_when_git_not_resolved(self) -> None:
        with mock.patch.object(vcs_ignored, "_resolve_git_bin", return_value=None):
            self.assertEqual(
                vcs_ignored.run_git(["rev-parse", "--show-toplevel"], self.repo, 5.0),
                (vcs_ignored.GIT_ABSENT_CODE, b""),
            )

    def test_resolve_git_bin_excludes_cwd_and_relative_entries_on_windows(self) -> None:
        with (
            mock.patch.object(vcs_ignored.sys, "platform", "linux"),
            mock.patch("vcs_ignored.shutil.which", return_value="/usr/bin/git"),
        ):
            self.assertEqual(vcs_ignored._resolve_git_bin(), "/usr/bin/git")
        # Empty PATH or no matching absolute entry returns None on Windows.
        with (
            mock.patch.object(vcs_ignored.sys, "platform", "win32"),
            mock.patch.dict("os.environ", {"PATH": ""}, clear=True),
        ):
            self.assertIsNone(vcs_ignored._resolve_git_bin())
        # Relative PATH entries ('.', '.\\', 'sub') with real sub/git.EXE are skipped.
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "git.EXE").write_text("", encoding="utf-8", newline="")
        (self.repo / "git.EXE").write_text("", encoding="utf-8", newline="")
        abs_bin = self.repo / "abs_bin"
        abs_bin.mkdir()
        real_git = abs_bin / "git.EXE"
        real_git.write_text("", encoding="utf-8", newline="")
        prev_cwd = Path.cwd()
        try:
            vcs_ignored.os.chdir(self.repo)
            with (
                mock.patch.object(vcs_ignored.sys, "platform", "win32"),
                mock.patch.dict(
                    "os.environ",
                    {"PATH": '.; ".\\"; sub; ', "PATHEXT": ";.EXE;"},
                    clear=True,
                ),
            ):
                self.assertIsNone(vcs_ignored._resolve_git_bin())
            # Quoted absolute PATH entry after relative entries is accepted.
            empty_abs = self.repo / "empty_bin"
            empty_abs.mkdir()
            with (
                mock.patch.object(vcs_ignored.sys, "platform", "win32"),
                mock.patch.dict(
                    "os.environ",
                    {
                        "PATH": f'sub; "{empty_abs}"; "{abs_bin}"',
                        "PATHEXT": ".COM;.EXE",
                    },
                    clear=True,
                ),
            ):
                self.assertEqual(vcs_ignored._resolve_git_bin(), str(real_git))
        finally:
            vcs_ignored.os.chdir(prev_cwd)


class SeamFailureTest(unittest.TestCase):
    """Every could-not-ask branch resolves to (): prune nothing, measure more."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.target = Path(self._tmp.name).resolve()

    def test_absent_git_prunes_nothing(self) -> None:
        def absent(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            return vcs_ignored.GIT_ABSENT_CODE, b""

        self.assertEqual(vcs_ignored.ignored_entries(self.target, run_git=absent), ())

    def test_an_empty_toplevel_prunes_nothing(self) -> None:
        # git exited 0 but said nothing: not a work tree we can trust an answer from.
        def blank(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            return 0, b"  \n"

        self.assertEqual(vcs_ignored.ignored_entries(self.target, run_git=blank), ())

    def test_a_failing_ls_files_prunes_nothing(self) -> None:
        # rev-parse succeeds, ls-files does not: the second call's failure branch.
        def half_broken(
            args: list[str], cwd: Path, timeout: float
        ) -> tuple[int, bytes]:
            if args[0] == "rev-parse":
                return 0, str(self.target).encode("utf-8") + b"\n"
            return 1, b""

        self.assertEqual(
            vcs_ignored.ignored_entries(self.target, run_git=half_broken), ()
        )

    def test_a_timeout_prunes_nothing(self) -> None:
        def slow(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            return vcs_ignored.GIT_TIMEOUT_CODE, b""

        self.assertEqual(vcs_ignored.ignored_entries(self.target, run_git=slow), ())

    def test_a_trailing_slash_on_a_directory_entry_is_normalized(self) -> None:
        # git ls-files --directory emits "junk/"; pathlib must not leave a stray segment.
        def one_dir(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            if args[0] == "rev-parse":
                return 0, str(self.target).encode("utf-8") + b"\n"
            return 0, b"junk/\x00"

        self.assertEqual(
            vcs_ignored.ignored_entries(self.target, run_git=one_dir),
            (self.target / "junk",),
        )

    def test_toplevel_preserves_trailing_space_and_strips_only_newlines(self) -> None:
        spaced = self.target / "repo "

        def spaced_top(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            if args[0] == "rev-parse":
                return 0, str(spaced).encode("utf-8") + b"\r\n"
            return 0, b"junk\x00"

        self.assertEqual(
            vcs_ignored._toplevel(spaced, run_git=spaced_top, timeout=5.0),
            spaced,
        )

    def test_escaping_or_absolute_ls_files_entries_are_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as other_tmp:
            outside = Path(other_tmp).resolve()
            (outside / "secret.txt").write_text("x\n", encoding="utf-8", newline="")
            (self.target / "linkdir").symlink_to(outside, target_is_directory=True)

            def hostile(
                args: list[str], cwd: Path, timeout: float
            ) -> tuple[int, bytes]:
                if args[0] == "rev-parse":
                    return 0, str(self.target).encode("utf-8") + b"\n"
                return (
                    0,
                    b"../escape\x00/abs/path\x00linkdir\x00linkdir/secret.txt\x00good\x00",
                )

            self.assertEqual(
                vcs_ignored.ignored_entries(self.target, run_git=hostile),
                (self.target / "good",),
            )

    def test_resolve_symlink_loop_fails_open(self) -> None:
        """RuntimeError('symlink loop') in Path.resolve() drops entries or fails open."""
        orig_resolve = Path.resolve

        # 1. Single entry resolve failure in _safe_ignored_path drops only that entry.
        def fail_on_loop_entry(self_path: Path, strict: bool = False) -> Path:
            if self_path.name == "loopy":
                raise RuntimeError("symlink loop")
            return orig_resolve(self_path, strict=strict)

        def emit_loopy(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            if args[0] == "rev-parse":
                return 0, str(self.target).encode("utf-8") + b"\n"
            return 0, b"loopy\x00good\x00"

        with mock.patch.object(Path, "resolve", fail_on_loop_entry):
            self.assertEqual(
                vcs_ignored.ignored_entries(self.target, run_git=emit_loopy),
                (self.target / "good",),
            )

        # 2. Toplevel resolve failure makes _enumerate return None -> ignored_entries ().
        with mock.patch.object(
            Path, "resolve", side_effect=RuntimeError("symlink loop")
        ):
            self.assertIsNone(
                vcs_ignored._enumerate(self.target, run_git=emit_loopy, timeout=5.0)
            )
            self.assertEqual(
                vcs_ignored.ignored_entries(self.target, run_git=emit_loopy), ()
            )

        # 3. Target resolve failure after _enumerate succeeds fails open to ().
        sub = self.target / "sub"
        sub.mkdir()

        def fail_on_sub(self_path: Path, strict: bool = False) -> Path:
            if self_path == sub:
                raise RuntimeError("symlink loop")
            return orig_resolve(self_path, strict=strict)

        with mock.patch.object(Path, "resolve", fail_on_sub):
            self.assertEqual(vcs_ignored.ignored_entries(sub, run_git=emit_loopy), ())

    def test_nul_path_in_is_dir_fails_open(self) -> None:
        self.assertEqual(vcs_ignored.ignored_entries(Path("bad\x00path")), ())

    def test_permission_error_in_is_dir_fails_open(self) -> None:
        with mock.patch.object(Path, "is_dir", side_effect=PermissionError("denied")):
            self.assertEqual(vcs_ignored.ignored_entries(self.target), ())

    def test_permission_error_in_is_symlink_drops_only_that_entry(self) -> None:
        top = self.target.resolve()

        def emit_two(args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
            del cwd, timeout
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return (0, str(top).encode("utf-8") + b"\n")
            return (0, b"unreadable/file\x00kept.txt\x00")

        orig_lstat = Path.lstat

        def fail_on_unreadable(self_path: Path) -> object:
            if self_path.name == "file":
                raise PermissionError("denied")
            return orig_lstat(self_path)

        with mock.patch.object(Path, "lstat", fail_on_unreadable):
            got = vcs_ignored.ignored_entries(self.target, run_git=emit_two)
        self.assertEqual(got, (top / "kept.txt",))


if __name__ == "__main__":
    unittest.main()
