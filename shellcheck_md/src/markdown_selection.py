#!/usr/bin/env python3
"""Which Markdown files a ``shellcheck_md`` run examines, and which excludes bind them.

Private to ``shellcheck_md``: it lives in that folder's ``src/``, and nothing outside this
tool folder may import it. The name is specific rather than a bare ``selection.py``
for the reason ``fence_findings`` gives: a tool's ``src/`` goes on ``sys.path``
as a directory, so a generic module name would collide in a process importing two tools.

Two inputs reach a run. ``--root`` discovers files by glob, pruning caches, VCS trees,
virtualenvs, and other checkouts below the root. Files named on the command line, as a
pre-commit hook passes its staged files, are taken as named. Both answer to the same two
exclude sources: ``--exclude`` and the ``shellcheck_md`` ``exclude`` lists across layered
gate configs above each file. It also finds the ShellCheck rc file nearest each Markdown
file, which the run copies beside the scripts lifted from it.

Entry point assumptions
-----------------------
Reached through the ``sys.path`` insert in ``shellcheck_md``, which also puts ``venv_prune``
and ``nested_checkout`` on the path before this module is imported. Reads the filesystem,
pyproject files, and the Markdown files themselves (:func:`read_shell_blocks`); starts no
process and writes no stream.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath

import nested_checkout
import pyproject_config
import venv_prune
from fence_findings import ShellBlock, extract_blocks

_CONFIG_TABLE = "shellcheck_md"  # the pyproject [tool.<name>] table this tool reads

# Cap Markdown file reads (16 MiB) so a pathological file cannot exhaust memory.
MAX_MARKDOWN_BYTES = 16 << 20
# Windows FILE_ATTRIBUTE_REPARSE_POINT (0x400): junctions, symlinks, mount points.
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

# The rc-file names ShellCheck itself searches a script's directory and its parents for,
# in the order it tries them within one directory (its manual, "RC FILES"; the undotted
# name exists for sandboxes that hide dotfiles).
RCFILE_NAMES: tuple[str, ...] = (".shellcheckrc", "shellcheckrc")

# Directories never descended when discovering Markdown: a node_modules / cache / VCS tree
# is not ours to lint, and a node project's dependency READMEs would otherwise flood the
# run with SC findings.
_DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache", ".venv"}
)


ConfigError = pyproject_config.ConfigError


class UnreadableMarkdown(Exception):
    """A Markdown file could not be read as UTF-8 text: an exit-2 condition, never 1."""


def _is_world_writable(directory: Path) -> bool:
    """True on POSIX when *directory* is world-writable (such as ``/tmp``)."""
    if os.name != "posix":
        return False
    try:
        mode = os.stat(directory).st_mode
    except OSError:  # pragma: no cover - stat failed on ancestor directory
        return False
    return bool(mode & stat.S_IWOTH)


def resolve_path(path: Path) -> Path:
    """Resolve *path*, turning OS, symlink-loop, or NUL errors into :class:`ConfigError`."""
    try:
        if "\x00" in str(path):
            raise ValueError("embedded null byte")
        return path.resolve()
    except (ValueError, OSError, RuntimeError) as exc:
        raise ConfigError(f"cannot resolve path: {type(exc).__name__}") from exc


def _bounded_ancestors(start: Path, *, stop: Path | None = None) -> tuple[Path, ...]:
    """Ancestors from *start* upward, bounded by *stop*, repo root, or world-writable dirs."""
    here = resolve_path(start)
    ceiling = resolve_path(stop) if stop is not None else None
    full: tuple[Path, ...] = (here, *here.parents)
    if ceiling is not None and ceiling in full:
        return full[: full.index(ceiling) + 1]
    bounded: list[Path] = []
    for directory in full:
        if _is_world_writable(directory):
            break
        bounded.append(directory)
        if nested_checkout.is_nested_checkout(directory):
            break
    return tuple(bounded)


def read_config_excludes(
    start: Path,
    *,
    stop: Path | None = None,
    walk_down: bool = True,
    strip_covering_excludes: bool = True,
    strip_covering_for: Path | None = None,
) -> tuple[Path, ...]:
    """Resolved ``shellcheck_md`` ``exclude`` paths across layered gate configs.

    Walks *start* and its ancestors (bounded by *stop*, the enclosing repository root, or
    before a world-writable directory), plus descendant ``.gates.toml`` files when
    *walk_down* is true, reading ``config/gates/shellcheck_md.toml``, legacy
    ``pyproject.toml`` ``[tool.shellcheck_md]``, and ``.gates.toml`` ``[shellcheck_md]``
    via ``pyproject_config.read_gate_path_lists``. A malformed file, a non-table
    ``[tool]``, ``[tool.shellcheck_md]``, or ``[shellcheck_md]``, or a non-list /
    non-string ``exclude`` raises :class:`ConfigError` without disclosing absolute
    directory paths.
    """
    ancestors = _bounded_ancestors(start, stop=stop)
    if not ancestors:
        return ()
    lists = pyproject_config.read_gate_path_lists(
        _CONFIG_TABLE,
        ancestors[0],
        keys=("exclude",),
        stop=ancestors[-1],
        walk_down=walk_down,
        strip_covering_excludes=strip_covering_excludes,
        strip_covering_for=strip_covering_for,
        is_file=pyproject_config.default_is_file,
        read_text=pyproject_config.default_read_text,
    )
    return lists["exclude"]


def should_exclude(path: Path, excludes: Sequence[Path]) -> bool:
    """Return True if *path* equals, or lives under, any resolved --exclude path."""
    resolved = resolve_path(path)
    for exc in excludes:
        if resolved == exc or exc in resolved.parents:
            return True
    return False


def _under_pruned_dir(path: Path, root: Path) -> bool:
    """Return True if a component of *path* below *root* is a default-pruned directory.

    Prunes node_modules / caches / VCS by name so a node project's dependency
    READMEs (and cache trees) are never lifted for shellcheck. Only the parts below
    *root* are judged: a root that itself sits inside a directory with a pruned name
    was chosen by the caller, and judging its own components pruned every file in it.
    """
    return any(part in _DEFAULT_EXCLUDE_DIRS for part in path.relative_to(root).parts)


def validate_glob(pattern: str) -> None:
    """Reject absolute, drive-prefixed, NUL-containing, or ``..``-traversing ``--glob`` patterns."""
    if (
        not pattern
        or "\x00" in pattern
        or pattern.startswith(("/", "\\"))
        or Path(pattern).is_absolute()
        or bool(PureWindowsPath(pattern).anchor)
        or bool(PureWindowsPath(pattern).drive)
        or ".." in Path(pattern.replace("\\", "/")).parts
    ):
        raise ConfigError(
            f"invalid --glob pattern (must be relative without '..'): {pattern}"
        )


def _is_reparse_point(info: os.stat_result) -> bool:
    """True when *info* carries Windows' ``FILE_ATTRIBUTE_REPARSE_POINT`` flag."""
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _is_confined_regular_file(path: Path, root_resolved: Path) -> bool:
    """True when *path* is a non-symlink regular file resolving inside *root_resolved*."""
    try:
        info = os.lstat(path)
    except OSError:  # pragma: no cover - entry vanished mid-glob
        return False
    if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
        return False
    try:
        return path.resolve().is_relative_to(root_resolved)
    except (OSError, RuntimeError):  # pragma: no cover - unresolvable ancestor
        return False


def discover_markdown_files(
    root: Path, glob: str, excludes: Sequence[Path]
) -> list[Path]:
    """Return sorted Markdown files under *root* matching *glob*.

    A match that is not a regular file (a directory, symlink, or FIFO) or escapes *root*
    is skipped, as is a file under a default-pruned directory (node_modules / caches /
    VCS), under a virtualenv, under another checkout below *root* (a session worktree,
    told by its ``.git`` entry; *root* itself is never judged one), or under any
    *excludes* path.
    """
    validate_glob(glob)
    root_resolved = resolve_path(root)
    return sorted(
        path
        for path in root.glob(glob)
        if _is_confined_regular_file(path, root_resolved)
        and not _under_pruned_dir(path, root)
        and not venv_prune.is_under_virtualenv(path, root)
        and not nested_checkout.is_under_nested_checkout(path, root)
        and not should_exclude(path, excludes)
    )


def _is_regular_file(path: Path) -> bool:
    """True when *path* is an existing regular file, never following a symlink."""
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode) and not _is_reparse_point(info)


def missing_files(files: Sequence[Path]) -> list[Path]:
    """The named *files* that are not regular files (symlinks refused), in order given.

    Checked before any file is read: reading one later raises ``FileNotFoundError``, the
    same class a missing shellcheck raises, and the caller would report the wrong fault.
    Matches :func:`discover_markdown_files`, which never follows symlinked Markdown files.
    """
    return [path for path in files if not _is_regular_file(path)]


def _excludes_for_dir(
    directory: Path,
    *,
    stop: Path | None,
    boundary_dir: Path | None,
) -> tuple[Path, ...]:
    """Config excludes binding files in *directory*, honoring *boundary_dir* when set."""
    resolved_dir = resolve_path(directory)
    if boundary_dir is not None and resolved_dir.is_relative_to(boundary_dir):
        return read_config_excludes(
            resolved_dir,
            stop=stop,
            walk_down=False,
            strip_covering_excludes=True,
            strip_covering_for=boundary_dir,
        )
    return read_config_excludes(
        directory, stop=stop, walk_down=False, strip_covering_excludes=False
    )


def select_named_files(
    files: Sequence[Path],
    cli_excludes: Sequence[Path],
    *,
    stop: Path | None = None,
    boundary: Path | None = None,
) -> list[Path]:
    """The *files* that no exclude binds, sorted and each listed once.

    Used for files named on the command line and for the files ``--root`` discovered, so
    the two modes apply excludes identically. No prune by directory name or virtualenv
    applies here: a named file is one the caller chose, and discovery has already pruned.
    The excludes still bind, as ruff's ``--force-exclude`` does for a pre-commit hook. Each
    file's standing excludes come from the layered gate configs above it
    (:func:`read_config_excludes`), since files can sit under different projects; each
    directory's answer is read once per call. When *boundary* is given (the ``--root``
    directory), strict-ancestor ``.gates.toml`` excludes that cover *boundary* are dropped
    so targeting a nested unit directly is not silenced by its parent's exclude list, while
    narrower excludes and excludes declared at or below *boundary* still bind. A file
    listed twice (under two spellings, too) is kept once, under the spelling given
    first, because that is the one the caller will look for in the report. *stop* bounds
    the walk, as in :func:`read_config_excludes`. Raises :class:`ConfigError` for config it
    cannot trust.
    """
    boundary_dir = resolve_path(boundary) if boundary is not None else None
    config_by_dir: dict[Path, tuple[Path, ...]] = {}
    kept: dict[Path, Path] = {}
    for path in files:
        resolved = resolve_path(path)
        if resolved in kept:
            continue
        if path.parent not in config_by_dir:
            config_by_dir[path.parent] = _excludes_for_dir(
                path.parent,
                stop=stop,
                boundary_dir=boundary_dir,
            )
        if not should_exclude(path, [*config_by_dir[path.parent], *cli_excludes]):
            kept[resolved] = path
    return sorted(kept.values())


def nearest_rcfile(start: Path, *, stop: Path | None = None) -> Path | None:
    """The ShellCheck rc file ShellCheck itself would find for a script in *start*.

    Walks *start* and each parent bounded by *stop*, the enclosing repository root, or
    before a world-writable directory, trying :data:`RCFILE_NAMES` in order in
    each directory, and returns the first regular file found. ``None`` means the project
    has none, and then ShellCheck's own fallback (the user's home and XDG config)
    applies.
    """
    for directory in _bounded_ancestors(start, stop=stop):
        for name in RCFILE_NAMES:
            candidate = directory / name
            try:
                info = os.lstat(candidate)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                return candidate
    return None


def _read_markdown_capped(md: Path) -> str:
    """Read regular file *md* as UTF-8 up to :data:`MAX_MARKDOWN_BYTES`, no symlink follow."""
    info = os.lstat(md)
    if stat.S_ISLNK(info.st_mode) or _is_reparse_point(info):
        raise OSError(errno.ELOOP, "symbolic link or reparse point refused", str(md))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(md))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOCTTY", 0)
    )
    fd = os.open(md, flags)
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(md))
        if not getattr(os, "O_NOFOLLOW", 0) and not (info.st_ino and finfo.st_ino):
            raise OSError(
                errno.ELOOP,
                "cannot verify file identity without O_NOFOLLOW",
                str(md),
            )
        if (finfo.st_dev, finfo.st_ino) != (info.st_dev, info.st_ino):
            raise OSError(errno.ELOOP, "file changed between lstat and open", str(md))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MAX_MARKDOWN_BYTES + 1)
    if len(raw) > MAX_MARKDOWN_BYTES:
        raise OSError(f"exceeds {MAX_MARKDOWN_BYTES} byte limit")
    return raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def read_shell_blocks(
    md_files: Sequence[Path], langs: Sequence[str]
) -> list[ShellBlock]:
    """The shell blocks in *md_files*; raises :class:`UnreadableMarkdown` naming each failure.

    ``utf-8-sig`` so a byte-order mark is dropped rather than glued to the first line, where
    it would stop a fence there from being seen. Every file is tried before raising, so one
    run names every unreadable file rather than one per attempt.
    """
    blocks: list[ShellBlock] = []
    unreadable: list[str] = []
    for md in md_files:
        try:
            text = _read_markdown_capped(md)
        except (UnicodeDecodeError, OSError) as exc:
            unreadable.append(f"  {md}: {exc}")
            continue
        blocks.extend(extract_blocks(text, md, langs))
    if unreadable:
        raise UnreadableMarkdown(
            f"cannot read {len(unreadable)} Markdown file(s) as UTF-8 text:\n"
            + "\n".join(unreadable)
        )
    return blocks
