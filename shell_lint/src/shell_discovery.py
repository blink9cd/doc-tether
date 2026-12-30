#!/usr/bin/env python3
"""Which files this tool treats as shell scripts, and the walk that finds them.

Private to ``shell_lint`` (see ``shell_findings`` for why the name is prefixed).

Grouped by one question -- is this file a subject? -- because a wrong answer here is the
quietest failure this tool has. A finding that is missed because its file was never
discovered does not appear as a finding at all; it appears as a clean run, which is why
the walk's prunes and the shebang grammar are pinned separately from anything that lints.

This module keeps its OWN logger. The unreadable-file warning it emits is not asserted
anywhere, unlike the parent's, and a module logging under its own name is the norm; the
warning still surfaces identically, since the CLI configures the root logger and the
format carries no logger name.

Entry point assumptions
-----------------------
Reads the filesystem, writes nothing. Reached through the ``sys.path`` insert in
``shell_lint``, and reaches its own sibling libraries through the inserts below.
"""

from __future__ import annotations

import codecs
import logging
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

# Sibling tools sit one level ABOVE this tool's folder, so they need an insert of their own:
# the parent's bootstrap reaches this src/ dir, not the sibling libraries. Resolved from this
# file's own location so the module survives the tree being moved.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pyproject_config"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "venv_prune"))
# nested_checkout owns the "is this directory the top of another checkout?" test (its
# .git entry). It keeps this walk out of a session worktree below its root on the marker
# alone, so the prune holds when no .gitignore lists the worktree or git cannot answer.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "nested_checkout"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "stdio_utf8"))

import nested_checkout  # noqa: E402 - import follows the sys.path bootstrap above
import pyproject_config  # noqa: E402 - import follows the sys.path bootstrap above
import stdio_utf8  # noqa: E402 - import follows the sys.path bootstrap above
import venv_prune  # noqa: E402 - import follows the sys.path bootstrap above

LOGGER = logging.getLogger(__name__)


# Interpreter basenames we treat as "shell" for shebang-based discovery. A
# best-effort default, not a full grammar -- exotic names (version suffixes,
# busybox applets) are intentionally not matched.
SHELL_INTERPRETERS: frozenset[str] = frozenset(
    {"sh", "bash", "dash", "ksh", "zsh", "ash"}
)


SHEBANG_PREFIX = "#!"


ENV_INTERP = "env"  # "#!/usr/bin/env <interp>" indirection


SHELL_SUFFIXES: frozenset[str] = frozenset({".sh", ".bash"})


# Cap the first-line read during shebang sniffing so a newline-less binary blob
# cannot be slurped whole.
SHEBANG_SNIFF_BYTES = 512


_DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache", ".venv"}
)


_BINARY_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".whl",
        ".apk",
        ".jar",
        ".class",
        ".pyc",
        ".so",
        ".dll",
        ".exe",
    }
)


def is_shell_shebang(first_line: str) -> bool:
    """Return True if *first_line* is a shebang naming a known shell interpreter.

    Handles a direct interpreter path (``#!/bin/bash``) and the ``env``
    indirection (``#!/usr/bin/env bash``, including a leading ``-S`` flag). This
    is a best-effort default, not a full shebang grammar.
    """
    text = first_line.strip()
    if not text.startswith(SHEBANG_PREFIX):
        return False
    tokens = text[len(SHEBANG_PREFIX) :].split()
    if not tokens:
        return False
    interp = tokens[0].rsplit("/", 1)[-1]
    if interp == ENV_INTERP:
        # The interpreter is the first following token that is not a flag.
        operands = [tok for tok in tokens[1:] if not tok.startswith("-")]
        if not operands:
            return False
        interp = operands[0].rsplit("/", 1)[-1]
    return interp in SHELL_INTERPRETERS


def has_shell_suffix(path: Path) -> bool:
    """Return True if *path* has a recognized shell-script suffix."""
    return path.suffix.lower() in SHELL_SUFFIXES


# Windows FILE_ATTRIBUTE_REPARSE_POINT (0x400): junctions, symlinks, mount points.
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_reparse_point(info: os.stat_result) -> bool:
    """True when *info* carries Windows' ``FILE_ATTRIBUTE_REPARSE_POINT`` flag."""
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _is_dir_link_or_reparse(path: Path) -> bool:
    """True when *path* is a symlink, Windows junction, or reparse point."""
    isjunction = getattr(os.path, "isjunction", None)
    if os.path.islink(path) or (isjunction is not None and isjunction(path)):
        return True
    try:
        linfo = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(linfo.st_mode) or _is_reparse_point(linfo)


def _open_regular_flags() -> int:
    """Open flags for a non-blocking, no-follow binary read of a regular file."""
    return (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOCTTY", 0)
        | getattr(os, "O_BINARY", 0)
    )


def read_bytes_capped(
    path: Path, max_bytes: int, logger: logging.Logger
) -> tuple[bytes, bool] | None:
    """Read up to *max_bytes* from regular file *path*; return ``(chunk, truncated)``.

    Refuses symlinks (``O_NOFOLLOW``) and non-regular files such as FIFOs (``O_NONBLOCK``
    plus ``S_ISREG`` on ``fstat``) so discovery and scanning never hang or escape.
    Returns None on OS error (logged via *logger*) or non-regular file.
    """
    try:
        linfo = os.lstat(path)
    except OSError as exc:
        logger.warning(
            "skipping unreadable file %s: %s",
            stdio_utf8.spell_unsafe(str(path)),
            stdio_utf8.spell_unsafe(str(exc)),
        )
        return None
    if not stat.S_ISREG(linfo.st_mode) or _is_reparse_point(linfo):
        return None
    try:
        fd = os.open(path, _open_regular_flags())
    except OSError as exc:  # pragma: no cover - TOCTOU: vanished/linked after lstat
        logger.warning(
            "skipping unreadable file %s: %s",
            stdio_utf8.spell_unsafe(str(path)),
            stdio_utf8.spell_unsafe(str(exc)),
        )
        return None
    try:
        finfo = os.fstat(fd)
        if (
            not stat.S_ISREG(finfo.st_mode)
            or (
                not getattr(os, "O_NOFOLLOW", 0) and not (linfo.st_ino and finfo.st_ino)
            )
            or (finfo.st_dev, finfo.st_ino) != (linfo.st_dev, linfo.st_ino)
        ):
            return None
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            part = os.read(fd, remaining)
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
    except OSError as exc:  # pragma: no cover - post-open read failure
        logger.warning(
            "skipping unreadable file %s: %s",
            stdio_utf8.spell_unsafe(str(path)),
            stdio_utf8.spell_unsafe(str(exc)),
        )
        return None
    finally:
        os.close(fd)
    data = b"".join(chunks)
    return data[:max_bytes], len(data) > max_bytes


def decode_capped_utf8(chunk: bytes, *, truncated: bool) -> str | None:
    """Decode *chunk* as UTF-8, tolerating a split trailing character when *truncated*."""
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(
            chunk, final=not truncated
        )
    except UnicodeDecodeError:
        return None


def read_first_line(path: Path) -> str | None:
    """Return the decoded first line of *path*, or None if unreadable/binary.

    Reads at most ``SHEBANG_SNIFF_BYTES`` bytes (so a newline-less binary cannot
    be slurped) and decodes them as UTF-8. Returns None on an OS error (logged),
    a non-regular file/symlink, or non-UTF-8 content (a binary file).
    """
    result = read_bytes_capped(path, SHEBANG_SNIFF_BYTES, LOGGER)
    if result is None:
        return None
    chunk, truncated = result
    newline = chunk.find(b"\n")
    if newline != -1:
        chunk, truncated = chunk[:newline], False
    return decode_capped_utf8(chunk, truncated=truncated)


def iter_shell_files(folder: Path, excludes: Sequence[Path]) -> list[Path]:
    """Return shell-script files under *folder*, sorted, pruning excluded/binary paths."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(folder):
        base = Path(dirpath)
        # Prune default + excluded dirs in place so os.walk does not descend them.
        dirnames[:] = [
            name
            for name in dirnames
            if name not in _DEFAULT_EXCLUDE_DIRS
            and not _is_dir_link_or_reparse(base / name)
            and not venv_prune.is_virtualenv(base / name)
            and not nested_checkout.is_nested_checkout(base / name)
            and not pyproject_config.is_under(base / name, excludes)
        ]
        for name in filenames:
            file_path = base / name
            try:
                info = os.lstat(file_path)
            except OSError:  # pragma: no cover - entry vanished mid-walk
                continue
            if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
                continue
            if file_path.suffix.lower() in _BINARY_SUFFIXES:
                continue
            if pyproject_config.is_under(file_path, excludes):
                continue
            if has_shell_suffix(file_path) or is_shell_shebang(
                read_first_line(file_path) or ""
            ):
                found.append(file_path)
    return sorted(found)


def check_cli_path_exists(path: Path) -> bool | None:
    """Return whether *path* exists, or None if *path* is invalid (NUL/symlink loop)."""
    if "\x00" in str(path):
        return None
    try:
        return path.exists()
    except (ValueError, OSError, RuntimeError):
        return None


def resolve_cli_excludes(items: Sequence[Path]) -> list[Path] | None:
    """Resolve ``--exclude`` entries, or return None on NUL/symlink-loop errors."""
    resolved: list[Path] = []
    for item in items:
        if "\x00" in str(item):
            return None
        try:
            resolved.append(item.resolve())
        except (ValueError, OSError, RuntimeError):
            return None
    return resolved


def discover_files(path: Path, excludes: Sequence[Path]) -> list[Path]:
    """Return the files to lint: a directory is walked; anything else is itself."""
    if path.is_dir():
        return iter_shell_files(path, excludes)
    return [path]  # an explicitly-named file is always linted
