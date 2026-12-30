"""Which files this gate checks, and the config that prunes them.

Private to ``cli_doc_consistency`` (it lives in that folder's ``src/``); see
``clidoc_model`` for why every module here carries the tool's prefix.

Answers *what is in scope*: standing config exclusions, built-in prunes, CLI detection via
``clidoc_astcli``, and resolving imported modules on disk. ``read_config_excludes`` walks
up from the caller's *target* path, never the process cwd, so the verdict depends on what
the tool was pointed at rather than where it was launched. That
property lives in the ``start`` parameter, so it survives this module's location.

Entry point assumptions
-----------------------
Reads the filesystem through injected seams so tests never touch the real tree. No streams
or subprocesses; sibling libraries are bootstrapped below.
"""

from __future__ import annotations

import ast
import io
import os
import stat
import sys
import tokenize
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from clidoc_astcli import (
    ModuleFacts,
    ModuleLoader,
    ParserPredicate,
    builds_a_parser,
    is_cli_module,
    module_facts,
    names_argument_parser,
    resolves_to_parser,
)
from clidoc_follow import followed_modules
from clidoc_model import TargetError

# venv_prune, pyproject_config, and nested_checkout are
# sibling per-tool folders, resolved from this file's own location two levels up.
for _sibling in ("venv_prune", "pyproject_config", "nested_checkout"):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / _sibling))

import nested_checkout  # noqa: E402 - import follows the sys.path bootstrap above
import pyproject_config  # noqa: E402 - import follows the sys.path bootstrap above
import venv_prune  # noqa: E402 - import follows the sys.path bootstrap above


# --- Discovery --------------------------------------------------------------
_DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    ".git node_modules __pycache__ .mypy_cache .ruff_cache .venv build dist .tox .nox".split()
)


_PY_SUFFIX = ".py"
_MD_SUFFIX = ".md"
_README_NAME = "README.md"
_TEST_PREFIX = "test_"
_SRC_DIR = "src"  # a tool's private-module folder, one of the places an import is found
_CONFIG_TABLE = "cli_doc_consistency"  # the pyproject [tool.<name>] table read
_EXCLUDE_KEY = "exclude"  # the [tool.cli_doc_consistency] key holding prune paths
_RUN_HELP_KEY = "run_help"  # opt in to executing the target's --help for defaults
_CHECK_POSITIONALS_KEY = "check_positionals"  # opt in to Check D


#: pyproject_config's exit-2 class, re-exported so this name stays on the module's
#: public surface; the type is pyproject_config's, because that is where config is read.
ConfigError = pyproject_config.ConfigError


# ---------------------------------------------------------------------------
# Config: cli_doc_consistency.exclude across layered gate configs.
# ---------------------------------------------------------------------------
def read_config_excludes(
    start: Path,
    *,
    is_file: pyproject_config.IsFileFn = pyproject_config.default_is_file,
    read_text: pyproject_config.ReadTextFn = pyproject_config.default_read_text,
) -> tuple[Path, ...]:
    """Resolved ``cli_doc_consistency`` ``exclude`` paths across layered gate configs."""
    lists = pyproject_config.read_path_lists(
        start,
        table=_CONFIG_TABLE,
        keys=(_EXCLUDE_KEY,),
        is_file=is_file,
        read_text=read_text,
    )
    return tuple(lists[_EXCLUDE_KEY])


@dataclass(frozen=True)
class ConfigSwitches:
    """The two opt-ins ``[tool.cli_doc_consistency]`` may turn on; both off by default."""

    run_help: bool
    check_positionals: bool


def _require_bool(values: Mapping[str, object], key: str) -> bool:
    """*key*'s value as a bool (absent -> False); anything else is a :class:`ConfigError`."""
    value = values.get(key, False)
    if not isinstance(value, bool):
        raise ConfigError(
            f"[{_CONFIG_TABLE}].{key} must be true or false, "
            f"not {type(value).__name__} {value!r}"
        )
    return value


def read_config_switches(
    start: Path,
    *,
    is_file: pyproject_config.IsFileFn = pyproject_config.default_is_file,
    read_text: pyproject_config.ReadTextFn = pyproject_config.default_read_text,
) -> ConfigSwitches:
    """``run_help`` and ``check_positionals`` merged across layered gate configs above *start*.

    Closer layers override declared keys while inheriting omitted keys (default ``False``).
    """
    sources = pyproject_config.read_gate_sources(
        _CONFIG_TABLE,
        start,
        walk_down=False,
        is_file=is_file,
        read_text=read_text,
    )
    run_help = False
    check_positionals = False
    for source in sources:
        if _RUN_HELP_KEY in source.table:
            run_help = _require_bool(source.table, _RUN_HELP_KEY)
        if _CHECK_POSITIONALS_KEY in source.table:
            check_positionals = _require_bool(source.table, _CHECK_POSITIONALS_KEY)
    return ConfigSwitches(run_help=run_help, check_positionals=check_positionals)


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------
#: Maximum bytes read from any single ``.py`` or ``.md`` file (10 MiB).
MAX_FILE_BYTES = 10 * 1024 * 1024


def _read_regular_bytes(
    path: Path, *, expected_id: tuple[int, int] | None = None
) -> bytes:
    """Open *path* non-blockingly, verify regular + size (+ optional identity), read capped."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOCTTY", 0)
        | (getattr(os, "O_NOFOLLOW", 0) if expected_id is not None else 0)
    )
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {path}")
        if expected_id is not None and (
            (not getattr(os, "O_NOFOLLOW", 0) and not (expected_id[1] and info.st_ino))
            or (info.st_dev, info.st_ino) != expected_id
        ):
            raise OSError(f"file identity changed before open: {path}")
        if info.st_size > MAX_FILE_BYTES:
            raise OSError(f"file exceeds {MAX_FILE_BYTES} bytes: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise OSError(f"file exceeds {MAX_FILE_BYTES} bytes: {path}")
    return raw


def _safe_resolve(path: Path) -> Path | None:
    """Resolve *path*, returning None on symlink loops or OS errors."""
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _safe_is_under(path: Path, excludes: Sequence[Path]) -> bool:
    """Whether *path* is under *excludes*, failing closed (skipped) on resolve errors."""
    try:
        return pyproject_config.is_under(path, excludes)
    except (OSError, RuntimeError, ValueError):
        return True


#: Windows FILE_ATTRIBUTE_REPARSE_POINT (0x400): junctions, symlinks, mount points.
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_dir_link_or_reparse(path: Path) -> bool:
    """True when *path* is a symlink, Windows junction, or reparse point."""
    isjunction = getattr(os.path, "isjunction", None)
    if os.path.islink(path) or (isjunction is not None and isjunction(path)):
        return True
    try:
        linfo = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(linfo.st_mode) or bool(
        getattr(linfo, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _is_safe_walk_file(
    candidate: Path, walk_root: Path
) -> tuple[Path, int, int] | None:
    """Return ``(resolved, st_dev, st_ino)`` if *candidate* is a safe regular file."""
    try:
        linfo = candidate.lstat()
    except OSError:
        return None
    target, info = candidate, linfo
    if stat.S_ISLNK(linfo.st_mode):
        resolved = _safe_resolve(candidate)
        if resolved is None or (
            resolved != walk_root and walk_root not in resolved.parents
        ):
            return None
        try:
            target, info = resolved, resolved.lstat()
        except OSError:
            return None
    if getattr(info, "st_file_attributes", 0) & _REPARSE_POINT or not stat.S_ISREG(
        info.st_mode
    ):
        return None
    return (target, info.st_dev, info.st_ino)


def _read_text(path: Path, *, expected_id: tuple[int, int] | None = None) -> str:
    """Read a doc as UTF-8; an undecodable one raises :class:`UnicodeDecodeError`."""
    raw = _read_regular_bytes(path, expected_id=expected_id)
    return io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8").read()


def _read_source(path: Path, *, expected_id: tuple[int, int] | None = None) -> str:
    """Read Python source via its coding cookie or BOM, else UTF-8."""
    raw = _read_regular_bytes(path, expected_id=expected_id)
    encoding, _lines = tokenize.detect_encoding(io.BytesIO(raw).readline)
    return io.TextIOWrapper(io.BytesIO(raw), encoding=encoding).read()


def _read_walk_source(path: Path, walk_root: Path) -> str:
    """Read *path* as Python source only if it resolves safely under *walk_root*."""
    safe = _is_safe_walk_file(path, walk_root)
    if safe is None:
        raise OSError(f"unsafe walk file: {path}")
    return _read_source(safe[0], expected_id=(safe[1], safe[2]))


def _pinned_source_reader(
    read_text: Callable[[Path], str], safe: tuple[Path, int, int]
) -> Callable[[Path], str]:
    """Pin *read_text* to *safe*'s resolved path and file identity when using default I/O."""
    if read_text is not _read_source:
        return read_text
    resolved, st_dev, st_ino = safe
    return lambda _path: _read_source(resolved, expected_id=(st_dev, st_ino))


_UNPARSEABLE = (
    OSError,
    SyntaxError,
    ValueError,
    LookupError,
    MemoryError,
    RecursionError,
)


def parse_source(path: Path, read_text: Callable[[Path], str]) -> ast.Module:
    """Read and parse one Python file, or raise :class:`TargetError` saying why not."""
    try:
        return ast.parse(read_text(path))
    except OSError as exc:
        raise TargetError(f"cannot read {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise TargetError(f"cannot decode {path}: {exc}") from exc
    except _UNPARSEABLE as exc:
        raise TargetError(f"cannot parse {path}: {type(exc).__name__}: {exc}") from exc


# --- Resolving a parser class through the imports -----------------------------
#: Per-path module facts shared across one walk (None = unreadable/unparseable).
#: Stores facts rather than ASTs to keep whole-tree walk memory bounded.
FactsCache = dict[str, ModuleFacts | None]


def _cached_facts(
    path: Path,
    read_text: Callable[[Path], str],
    cache: FactsCache,
    tree: ast.Module | None = None,
) -> ModuleFacts | None:
    """*path*'s facts, through *cache*; None when it cannot be read, decoded, or parsed.

    *tree* is *path* already parsed, read in place of the file when its facts are new.
    """
    key = str(path)
    if key not in cache:
        try:
            parsed = tree if tree is not None else ast.parse(read_text(path))
        except _UNPARSEABLE:
            cache[key] = None
        else:
            cache[key] = module_facts(key, parsed)
    return cache[key]


def _module_candidates(
    importer: Path, module: str, *, walk_root: Path | None = None
) -> tuple[Path, ...]:
    """Where an import of *module* from *importer* is looked for, optionally under *walk_root*."""
    if "." in module:
        return ()
    resolved = _safe_resolve(importer)
    here = (resolved if resolved is not None else importer).parent
    filename = module + _PY_SUFFIX
    found: tuple[Path, ...] = (
        here / filename,
        here / _SRC_DIR / filename,
        here.parent / module / filename,
    )
    if here.name == _SRC_DIR:
        found = (*found, here.parent.parent / module / filename)
    if walk_root is None:
        return found
    return tuple(
        cand
        for cand in found
        if (cr := _safe_resolve(cand)) is not None
        and (cr == walk_root or walk_root in cr.parents)
    )


def parser_predicate(
    py_path: Path,
    read_text: Callable[[Path], str],
    *,
    tree: ast.Module | None = None,
    cache: FactsCache | None = None,
    walk_root: Path | None = None,
) -> ParserPredicate:
    """Predicate saying whether a call in *py_path* builds an argparse parser."""
    walk_cache: FactsCache = {} if cache is None else cache
    facts = _cached_facts(py_path, read_text, walk_cache, tree)
    if facts is None:
        return names_argument_parser
    load = _module_loader(read_text, walk_cache, walk_root=walk_root)
    return lambda func: resolves_to_parser(func, facts, load)


def _module_loader(
    read_text: Callable[[Path], str],
    cache: FactsCache,
    *,
    walk_root: Path | None = None,
) -> ModuleLoader:
    """The loader both follows share: an import's first readable candidate, via *cache*."""

    def load(importer: ModuleFacts, module: str) -> ModuleFacts | None:
        for candidate in _module_candidates(
            Path(importer.key), module, walk_root=walk_root
        ):
            found = _cached_facts(candidate, read_text, cache)
            if found is not None:
                return found
        return None

    return load


def followed_trees(
    py_path: Path,
    read_text: Callable[[Path], str],
    *,
    cache: FactsCache | None = None,
    walk_root: Path | None = None,
) -> tuple[ast.Module, ...]:
    """Parsed modules a parser built in *py_path* is handed on to (``clidoc_follow``)."""
    walk_cache: FactsCache = {} if cache is None else cache
    facts = _cached_facts(py_path, read_text, walk_cache)
    if facts is None:
        return ()
    trees: list[ast.Module] = []
    for module in followed_modules(
        facts, _module_loader(read_text, walk_cache, walk_root=walk_root)
    ):
        try:
            trees.append(ast.parse(read_text(Path(module.key))))
        except _UNPARSEABLE:
            continue  # gone or changed since its facts were read: read as unfollowed
    return tuple(trees)


def resolve_doc_path(
    py_path: Path,
    *,
    explicit_doc: Path | None = None,
    scan_root: Path | None = None,
) -> Path:
    """The Markdown doc paired with *py_path*.

    Precedence: *explicit_doc* (``--doc``), then sibling ``<name>.md``, then (during a
    directory scan rooted at *scan_root*) the nearest ``README.md`` from *py_path*'s
    folder up to *scan_root* inclusive, else the missing sibling ``<name>.md``.
    """
    if explicit_doc is not None:
        return explicit_doc
    sibling = py_path.with_suffix(_MD_SUFFIX)
    if scan_root is None:
        return sibling
    root = _safe_resolve(scan_root)
    start = _safe_resolve(py_path.parent)
    if root is None or start is None:
        bad = scan_root if root is None else py_path.parent
        raise TargetError(f"cannot resolve {bad}")
    if _is_safe_walk_file(sibling, root) is not None:
        return sibling
    if start != root and root not in start.parents:
        return sibling
    cur = start
    while True:
        candidate = cur / _README_NAME
        if _is_safe_walk_file(candidate, root) is not None:
            return candidate
        if cur == root:
            return sibling
        cur = cur.parent


def discover_cli_files(
    path: Path, excludes: Sequence[Path], *, read_text: Callable[[Path], str]
) -> list[Path]:
    """Find CLI ``.py`` files: the named file itself, or a walk pruning excludes.

    A directly-named file that cannot be read, decoded or parsed raises
    :class:`TargetError` (exit-2). In a directory walk, ``test_*.py`` files, files that
    cannot be read, decoded or parsed, and non-CLI modules are silently skipped, so one
    bad file never wedges the gate.
    """
    cache: FactsCache = {}
    if path.is_file():
        tree = parse_source(path, read_text)
        is_parser = parser_predicate(path, read_text, tree=tree, cache=cache)
        return [path] if is_cli_module(tree, is_parser) else []
    walk_root = _safe_resolve(path)
    if walk_root is None:
        raise TargetError(f"cannot resolve {path}")
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(path):
        here = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _DEFAULT_EXCLUDE_DIRS
            and not _is_dir_link_or_reparse(here / d)
            and not venv_prune.is_virtualenv(here / d)
            and not nested_checkout.is_nested_checkout(here / d)
            and not _safe_is_under(here / d, excludes)
        ]
        for name in filenames:
            candidate = here / name
            if candidate.suffix != _PY_SUFFIX or name.startswith(_TEST_PREFIX):
                continue
            safe = _is_safe_walk_file(candidate, walk_root)
            if safe is None or _safe_is_under(candidate, excludes):
                continue
            # Reuse cached facts so imported modules are parsed once per walk.
            walked = _cached_facts(
                candidate, _pinned_source_reader(read_text, safe), cache
            )
            if walked is None:
                continue  # one bad file never wedges the walk
            is_parser = parser_predicate(
                candidate,
                (
                    (lambda p: _read_walk_source(p, walk_root))
                    if read_text is _read_source
                    else read_text
                ),
                cache=cache,
                walk_root=walk_root,
            )
            if builds_a_parser(walked, is_parser):
                found.append(candidate)
    return sorted(found)
