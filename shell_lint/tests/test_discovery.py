"""Grouped suite: which files this tool considers a shell script at all.

Discovery is the half that runs before shellcheck is ever invoked -- suffix, shebang
(including the `env` indirection), the binary-suffix and excluded-directory prunes, and the
venv prune. It fails for entirely different reasons than a finding does: a wrong answer here
is a file silently never examined, which reads as a clean run.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "bounded_run"))

import bounded_run  # noqa: E402 - import follows the sys.path bootstrap above
import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above

#: Wall-clock bound on a fixture git call. It exists to cap a hang, not to time anything:
#: `git init` in an empty temp directory finishes in milliseconds.
_GIT_TIMEOUT_SECONDS = 60.0


def _git(repo: Path, *args: str) -> None:
    """Run one git command in *repo*, failing the test loudly if git itself fails."""
    # bounded_run rather than a capturing subprocess.run(timeout=...):
    # on expiry that shape kills only the direct child and then blocks re-reading
    # pipes a grandchild still holds. run_bounded takes no check=, so check_returncode
    # supplies the raise -- git failing here is a broken fixture, not a test outcome.
    proc = bounded_run.run_bounded(
        ["git", *args], timeout=_GIT_TIMEOUT_SECONDS, cwd=repo
    )
    proc.check_returncode()


class TestIsShellShebang(unittest.TestCase):
    """is_shell_shebang accepts shell interpreters and rejects everything else."""

    def test_direct_shell_paths(self) -> None:
        for line in (
            "#!/bin/bash",
            "#!/bin/sh",
            "#!/bin/zsh",
            "#!/bin/ksh",
            "#!/usr/bin/dash",
        ):
            self.assertTrue(shell_lint.is_shell_shebang(line), line)

    def test_env_indirection(self) -> None:
        self.assertTrue(shell_lint.is_shell_shebang("#!/usr/bin/env bash"))
        self.assertTrue(shell_lint.is_shell_shebang("#!/usr/bin/env -S bash"))

    def test_leading_and_trailing_whitespace(self) -> None:
        self.assertTrue(shell_lint.is_shell_shebang("  #!/bin/bash  "))

    def test_non_shell_interpreters(self) -> None:
        self.assertFalse(shell_lint.is_shell_shebang("#!/usr/bin/python3"))
        self.assertFalse(shell_lint.is_shell_shebang("#!/usr/bin/env python3"))

    def test_not_a_shebang(self) -> None:
        self.assertFalse(shell_lint.is_shell_shebang("# not a shebang"))
        self.assertFalse(shell_lint.is_shell_shebang("echo hi"))

    def test_empty_or_interpreterless(self) -> None:
        self.assertFalse(shell_lint.is_shell_shebang("#!"))
        self.assertFalse(shell_lint.is_shell_shebang("#!   "))
        self.assertFalse(shell_lint.is_shell_shebang("#!/usr/bin/env"))
        self.assertFalse(shell_lint.is_shell_shebang("#!/usr/bin/env -S"))


class TestIterShellFiles(unittest.TestCase):
    """iter_shell_files keeps shell files, prunes default/excluded/binary paths."""

    def _build_tree(self, root: Path) -> None:
        (root / "a.sh").write_text("echo a\n", encoding="utf-8", newline="\n")
        (root / "b.bash").write_text("echo b\n", encoding="utf-8", newline="\n")
        (root / "tool").write_text(
            "#!/usr/bin/env bash\necho t\n", encoding="utf-8", newline="\n"
        )
        (root / "runme").write_text(
            "#!/usr/bin/python3\nprint(1)\n", encoding="utf-8", newline="\n"
        )
        (root / "notes.py").write_text("print(1)\n", encoding="utf-8", newline="\n")
        (root / "pic.png").write_bytes(b"\x89PNG\r\n")
        (root / "x.sh").write_text("echo x\n", encoding="utf-8", newline="\n")
        lib = root / "lib"
        lib.mkdir()
        (lib / "c.sh").write_text("echo c\n", encoding="utf-8", newline="\n")
        gitdir = root / ".git"
        gitdir.mkdir()
        (gitdir / "buried.sh").write_text("echo g\n", encoding="utf-8", newline="\n")
        skip = root / "skipme"
        skip.mkdir()
        (skip / "in_skip.sh").write_text("echo s\n", encoding="utf-8", newline="\n")

    def test_discovers_expected_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_tree(root)
            excludes = [(root / "skipme").resolve(), (root / "x.sh").resolve()]
            found = shell_lint.iter_shell_files(root, excludes)
            self.assertEqual(
                sorted(p.name for p in found), ["a.sh", "b.bash", "c.sh", "tool"]
            )

    def test_skips_symlinks_and_fifos_without_hanging(self) -> None:
        """Symlinks and FIFOs must be skipped rather than followed or blocking."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            outside = Path(tmp) / "outside.sh"
            outside.write_text(
                "#!/bin/sh\necho secret\n", encoding="utf-8", newline="\n"
            )
            (root / "real.sh").write_text(
                "#!/bin/sh\necho ok\n", encoding="utf-8", newline="\n"
            )
            (root / "escape.sh").symlink_to(outside)
            (root / "escape_shebang").symlink_to(outside)
            if hasattr(os, "mkfifo"):
                mkfifo = getattr(os, "mkfifo")
                mkfifo(root / "hang_fifo")
                mkfifo(root / "hang_fifo.sh")
            found = shell_lint.iter_shell_files(root, [])
            self.assertEqual([p.name for p in found], ["real.sh"])
            if hasattr(os, "mkfifo"):
                self.assertIsNone(shell_lint.read_first_line(root / "hang_fifo"))
            self.assertIsNone(shell_lint.read_first_line(root / "escape_shebang"))

    def test_prunes_directory_junctions_and_reparse_points(self) -> None:
        """Directory junctions, reparse points, and vanished dirs are pruned."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kept = root / "kept"
            junc = root / "junc"
            rep = root / "rep"
            for d in (kept, junc, rep):
                d.mkdir()
                (d / "a.sh").write_text(
                    "#!/bin/sh\necho ok\n", encoding="utf-8", newline="\n"
                )
            real_lstat = os.lstat

            def fake_lstat(path: object, *args: object, **kwargs: object) -> object:
                if Path(str(path)) == rep:
                    return types.SimpleNamespace(
                        st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0x400
                    )
                return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch.object(
                    os.path,
                    "isjunction",
                    side_effect=lambda p: Path(str(p)) == junc,
                    create=True,
                ),
                mock.patch.object(os, "lstat", side_effect=fake_lstat),
            ):
                found = shell_lint.iter_shell_files(root, [])
            self.assertEqual(found, [kept / "a.sh"])
            with mock.patch.object(os, "lstat", side_effect=OSError("gone")):
                self.assertTrue(
                    shell_lint.shell_discovery._is_dir_link_or_reparse(kept)
                )


class TestDiscoverFiles(unittest.TestCase):
    """discover_files lints an explicit file directly; a directory is walked."""

    def test_explicit_file_any_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "weird.txt"
            p.write_text("echo hi\n", encoding="utf-8", newline="\n")
            self.assertEqual(shell_lint.discover_files(p, []), [p])

    def test_directory_delegates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.sh").write_text("echo a\n", encoding="utf-8", newline="\n")
            self.assertEqual(shell_lint.discover_files(root, []), [root / "a.sh"])


class TestHasShellSuffix(unittest.TestCase):
    """has_shell_suffix matches .sh/.bash case-insensitively."""

    def test_shell_suffixes(self) -> None:
        self.assertTrue(shell_lint.has_shell_suffix(Path("a.sh")))
        self.assertTrue(shell_lint.has_shell_suffix(Path("a.bash")))
        self.assertTrue(shell_lint.has_shell_suffix(Path("A.SH")))

    def test_non_shell_suffixes(self) -> None:
        self.assertFalse(shell_lint.has_shell_suffix(Path("a.py")))
        self.assertFalse(shell_lint.has_shell_suffix(Path("noext")))


class TestReadFirstLine(unittest.TestCase):
    """read_first_line returns the first line, or None for unreadable/binary."""

    def test_first_line_of_multiline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "f.sh"
            p.write_text("#!/bin/bash\necho hi\n", encoding="utf-8", newline="\n")
            self.assertEqual(shell_lint.read_first_line(p), "#!/bin/bash")

    def test_no_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "f"
            p.write_text("#!/bin/sh", encoding="utf-8", newline="\n")
            self.assertEqual(shell_lint.read_first_line(p), "#!/bin/sh")

    def test_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "f"
            p.write_bytes(b"")
            self.assertEqual(shell_lint.read_first_line(p), "")

    def test_unreadable_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope" / "missing.sh"  # parent dir absent -> OSError
            self.assertIsNone(shell_lint.read_first_line(missing))

    def test_binary_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "blob"
            p.write_bytes(b"\xff\xfe\x00\x01")
            self.assertIsNone(shell_lint.read_first_line(p))

    def test_reparse_point_and_swapped_file_return_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.sh"
            p.write_text("#!/bin/sh\necho ok\n", encoding="utf-8", newline="\n")
            reparse = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o644,
                st_dev=1,
                st_ino=1,
                st_file_attributes=0x400,
            )
            with mock.patch("os.lstat", return_value=reparse):
                self.assertIsNone(shell_lint.read_first_line(p))
            real_lstat = os.lstat(p)
            swapped = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o644,
                st_dev=real_lstat.st_dev,
                st_ino=real_lstat.st_ino + 1,
            )
            with mock.patch("os.fstat", return_value=swapped):
                self.assertIsNone(shell_lint.read_first_line(p))
            fifo = types.SimpleNamespace(
                st_mode=stat.S_IFIFO | 0o600,
                st_dev=real_lstat.st_dev,
                st_ino=real_lstat.st_ino,
            )
            with mock.patch("os.fstat", return_value=fifo):
                self.assertIsNone(shell_lint.read_first_line(p))
            zero_ino = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o644,
                st_dev=1,
                st_ino=0,
                st_file_attributes=0,
            )
            with (
                mock.patch.object(os, "O_NOFOLLOW", 0, create=True),
                mock.patch("os.lstat", return_value=zero_ino),
                mock.patch("os.fstat", return_value=zero_ino),
            ):
                self.assertIsNone(shell_lint.read_first_line(p))


class VenvPruneTest(unittest.TestCase):
    """A virtualenv is pruned by its PEP 405 marker, not by its name.

    Named ".tool-env" deliberately: the tool's name set only ever knew ".venv",
    so this cannot pass by name alone. The 100% branch-coverage gate does NOT force
    this test -- coverage.py records arcs between blocks, not short-circuits inside a
    boolean expression, so the marker clause is invisible to it. This is the
    behavioral proof instead.
    """

    def test_virtualenv_contents_are_not_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "x.sh").write_text(
                "#!/bin/sh\necho hi\n", encoding="utf-8", newline=""
            )
            venv = root / ".tool-env"
            venv.mkdir()
            (venv / "pyvenv.cfg").write_text("", encoding="utf-8", newline="")
            (venv / "x.sh").write_text(
                "#!/bin/sh\necho hi\n", encoding="utf-8", newline=""
            )
            found = shell_lint.iter_shell_files(root, [])
        self.assertEqual([p.name for p in found], ["x.sh"])


# A host without git on PATH runs the rest of this module and skips these, so git's
# absence reads as an environment fact rather than a test failure.
@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class TestIgnoredFiles(unittest.TestCase):
    """A VCS-ignored script is not linted, unless --include-ignored says to lint it.

    Driven through ``main`` rather than ``discover_files`` because the subject is the CALL
    SITE: ``vcs_ignored`` already proves it can answer the ignore question, and a gate that
    never asks passes that library's suite at 100% while pruning nothing.

    The assertions read the PATHS HANDED TO SHELLCHECK, never the faked shellcheck's output.
    A fake's canned findings would be this suite asserting against itself.

    The repository is real, for the same reason ``vcs_ignored``'s own suite builds one: git
    owns ignore semantics, and a faked git would prove only that the fake was consulted.
    """

    def setUp(self) -> None:
        """Give this test a git work tree holding two scripts, one of them ignored."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _git(self.root, "init", "-q")
        # An identity is what lets git run at all on a machine with no global config.
        _git(self.root, "config", "user.email", "test@example.invalid")
        _git(self.root, "config", "user.name", "test")
        # newline="" keeps the fixture byte-identical on every host: text mode would
        # otherwise translate the "\n" to the platform line ending.
        (self.root / ".gitignore").write_text(
            "__scratch.sh\n", encoding="utf-8", newline=""
        )
        (self.root / "__scratch.sh").write_text(
            "#!/bin/bash\ntrue\n", encoding="utf-8", newline=""
        )
        # The positive control, and the reason the first case can fail at all. Untracked but
        # NOT ignored, so `--others --ignored` never names it and the prune must leave it
        # discoverable -- which is what tells a correct prune apart from one that swallowed
        # the whole tree and reported PASS over zero files.
        (self.root / "kept.sh").write_text(
            "#!/bin/bash\ntrue\n", encoding="utf-8", newline=""
        )

    def _linted_names(self, *extra: str) -> tuple[int, str, set[str]]:
        """Run main over the fixture; return (exit, output, the basenames handed over)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            shell_lint, "_run_shellcheck", return_value=(0, "")
        ) as fake:
            with redirect_stdout(out), redirect_stderr(err):
                code = shell_lint.main(["--path", str(self.root), *extra])
            # args[1] is the 'paths' positional handed to _run_shellcheck.
            handed = {
                path.name for call in fake.call_args_list for path in call.args[1]
            }
        return code, out.getvalue() + err.getvalue(), handed

    def test_an_ignored_script_is_not_linted(self) -> None:
        code, text, handed = self._linted_names()
        self.assertEqual(code, 0, text)
        # Asserting only the absence of the ignored name passes just as well over a walk
        # that discovered nothing at all, so the sibling's presence is the half that bites.
        self.assertIn("kept.sh", handed)
        self.assertNotIn("__scratch.sh", handed)

    def test_include_ignored_lints_it_again(self) -> None:
        code, text, handed = self._linted_names("--include-ignored")
        self.assertEqual(code, 0, text)
        self.assertEqual({"kept.sh", "__scratch.sh"}, handed)

    def test_a_wholly_ignored_tree_does_not_blame_the_config_table(self) -> None:
        """The outcome this change made reachable: every candidate ignored, none examined.

        Quiet is the correct report here. The NOTHING EXAMINED caveat names
        [tool.shell_lint] and --exclude as what hid the files, and neither touched these,
        so the count line alone carries the signal. It is also what pins the baseline
        argument: measured against an EMPTY exclude set the re-run finds both files again
        and prints a caveat blaming a table that pruned nothing.
        """
        # "*" reaches both scripts and .gitignore itself, which is untracked and so falls
        # under its own rule -- leaving a work tree with no discoverable candidate.
        (self.root / ".gitignore").write_text("*\n", encoding="utf-8", newline="")
        code, text, handed = self._linted_names()
        self.assertEqual(code, 0, text)
        self.assertEqual(set(), handed)
        self.assertIn("Checked 0 file(s)", text)
        self.assertNotIn("NOTHING EXAMINED", text)

    def test_unreadable_file_warning_escapes_control_characters(self) -> None:
        """read_bytes_capped must escape control/bidi chars in warning logs."""
        fake_logger = mock.MagicMock()
        hostile = Path("bad_\x1b[31m\u202e.sh")
        with mock.patch("os.lstat", side_effect=OSError("err\x1b[32m\u202e")):
            result = shell_lint.shell_discovery.read_bytes_capped(
                hostile, 64, fake_logger
            )
        self.assertIsNone(result)
        fake_logger.warning.assert_called_once()
        args = fake_logger.warning.call_args.args
        self.assertNotIn("\x1b", args[1])
        self.assertNotIn("\u202e", args[1])
        self.assertNotIn("\x1b", args[2])
        self.assertNotIn("\u202e", args[2])
        self.assertIn("\\x1b[31m\\u202e", args[1])
        self.assertIn("\\x1b[32m\\u202e", args[2])


class NestedCheckoutPruneTest(unittest.TestCase):
    """The walk prunes a nested checkout below its root on its ``.git`` marker alone.

    The sandbox is not a git repository and lists nothing as ignored, so neither
    vcs_ignored nor a ``.gitignore`` entry can be what keeps the fake worktree out.
    """

    def test_a_nested_worktree_is_never_walked_while_its_sibling_is(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / ".claude" / "worktrees" / "x"
            worktree.mkdir(parents=True)
            (worktree / ".git").write_text(
                "gitdir: elsewhere\n", encoding="utf-8", newline="\n"
            )
            (worktree / "inside.sh").write_text(
                "echo hi\n", encoding="utf-8", newline="\n"
            )
            (root / "sibling").mkdir()
            (root / "sibling" / "kept.sh").write_text(
                "echo hi\n", encoding="utf-8", newline="\n"
            )
            found = shell_lint.iter_shell_files(root, [])
        self.assertEqual(found, [root / "sibling" / "kept.sh"])

    def test_a_walk_rooted_at_a_checkout_still_walks_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").write_text(
                "gitdir: elsewhere\n", encoding="utf-8", newline="\n"
            )
            (root / "kept.sh").write_text("echo hi\n", encoding="utf-8", newline="\n")
            found = shell_lint.iter_shell_files(root, [])
        self.assertEqual(found, [root / "kept.sh"])
