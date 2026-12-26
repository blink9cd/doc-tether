"""Which files this gate checks, and the config that prunes them.

Private to ``cli_doc_consistency`` (it lives in that folder's ``src/``); see
``clidoc_model`` for why every module here carries the tool's prefix.

The two halves belong together because they answer one question, *what is in scope*,
from opposite directions: the config supplies the standing exclusions, and the walk
applies them alongside the built-in prunes. Splitting them would put the reader of
``[tool.cli_doc_consistency] exclude`` in one file and its only consumer in another.

What counts as a CLI is *not* decided here: the walk asks ``clidoc_astcli`` and keeps the
files it says yes to. That one predicate is the whole difference between "this file is in
scope" and "this file is a subject", and it belongs with the rest of the AST reading. The
one part that lives here is finding, on disk, the module an import names, because a
parser class built elsewhere is followed through it and the AST reader reads no files.

``read_config_excludes`` resolves the pyproject by walking up from the caller's *target*
path, never from the process working directory, so the verdict is a function of what the
tool was pointed at rather than where it was launched. That
property lives in the ``start`` parameter, so it survives this module's location.

Entry point assumptions
-----------------------
Reads the filesystem (a directory walk, the config read, and the modules a parser class
is resolved through) through injected seams, so
tests never touch the real tree. No streams and no subprocesses. The three sibling
libraries it needs are bootstrapped here rather than inherited from the parent's
``sys.path`` inserts, so importing this module on its own needs no import order.
"""

from __future__ import annotations

import ast
import os
import stat
import sys
import tokenize
from collections.abc import Callable, Sequence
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

# venv_prune owns the name-independent virtualenv test (PEP 405's pyvenv.cfg marker).
# _DEFAULT_EXCLUDE_DIRS below names only ".venv", so without it every third-party CLI
# module under site-packages is checked for a companion doc. pyproject_config owns the one
# nearest-pyproject [tool.<name>] read: the walk, the parse, the stop-the-gate rule for
# config that cannot be trusted, and what a resolved entry means (a subtree).
# nested_checkout owns the "top of another checkout?" test, so a session worktree below
# the walk root is never read as this tree's CLIs. All three are
# sibling per-tool folders, resolved from this file's own location two levels up.
for _sibling in ("venv_prune", "pyproject_config", "nested_checkout"):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / _sibling))

import nested_checkout  # noqa: E402 - import follows the sys.path bootstrap above
import pyproject_config  # noqa: E402 - import follows the sys.path bootstrap above
import venv_prune  # noqa: E402 - import follows the sys.path bootstrap above


# --- Discovery --------------------------------------------------------------
# Caches and environments, plus packaging output: `pip install .` leaves build/lib/ copies
# of every CLI (each without its doc), and dist/, .tox/ and .nox/ hold the same kind of
# derived tree, so walking them reports drift in files nobody edits.
_DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "build",
        "dist",
        ".tox",
        ".nox",
    }
)


_PY_SUFFIX = ".py"


_MD_SUFFIX = ".md"


_README_NAME = "README.md"


_TEST_PREFIX = "test_"


_SRC_DIR = "src"  # a tool's private-module folder, one of the places an import is found


_CONFIG_TABLE = "cli_doc_consistency"  # the pyproject [tool.<name>] table read


_EXCLUDE_KEY = (
    "exclude"  # the [tool.cli_doc_consistency] key holding standing prune paths
)


_RUN_HELP_KEY = "run_help"  # opt in to executing the target's --help for defaults


_CHECK_POSITIONALS_KEY = "check_positionals"  # opt in to Check D


#: pyproject_config's exit-2 class, re-exported so this name stays on the module's
#: public surface; the type is pyproject_config's, because that is where config is read.
ConfigError = pyproject_config.ConfigError


# ---------------------------------------------------------------------------
# Config: [tool.cli_doc_consistency].exclude from the nearest pyproject.
# ---------------------------------------------------------------------------
def read_config_excludes(
    start: Path,
    *,
    is_file: pyproject_config.IsFileFn = pyproject_config.default_is_file,
    read_text: pyproject_config.ReadTextFn = pyproject_config.default_read_text,
) -> tuple[Path, ...]:
    """Resolved ``[tool.cli_doc_consistency] exclude`` paths from the nearest pyproject above *start*.

    The walk, the parse, the list-of-strings validation and the
    resolve-against-the-pyproject's-own-directory rule belong to ``pyproject_config``;
    what is left here is which table and key this gate reads, and that the result is an
    ordered tuple. No pyproject / no table / no key -> ``()``; a malformed file or a
    non-list / non-string value raises :class:`ConfigError`.

    The seams carry defaults rather than being required, so the reader stays callable as
    a plain ``Callable[[Path], Sequence[Path]]``. Tests inject fakes through them rather
    than bounding the climb with a ``stop=`` ceiling: a faked filesystem never reaches a
    real pyproject at all, where a ceiling only keeps the climb short of one.
    """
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


def _require_bool(values: dict[str, object], key: str) -> bool:
    """*key*'s value as a bool (absent -> False); anything else is a :class:`ConfigError`.

    Strict on purpose: a quoted ``"true"`` or a ``1`` read as truthy would work by
    accident, and a ``"false"`` read the same way would switch a check on while saying
    off, so a value that is not a TOML boolean stops the gate instead.
    """
    value = values.get(key, False)
    if not isinstance(value, bool):
        raise ConfigError(
            f"[tool.{_CONFIG_TABLE}].{key} must be true or false, "
            f"not {type(value).__name__} {value!r}"
        )
    return value


def read_config_switches(
    start: Path,
    *,
    is_file: pyproject_config.IsFileFn = pyproject_config.default_is_file,
    read_text: pyproject_config.ReadTextFn = pyproject_config.default_read_text,
) -> ConfigSwitches:
    """``run_help`` and ``check_positionals`` from the nearest pyproject above *start*.

    The same nearest-file walk, parse and malformed-stops rule as the exclude read,
    through ``pyproject_config.read_tool_table``; that library deliberately owns path
    lists only, so validating these scalars is this module's job. A missing pyproject,
    table or key leaves the switch off.
    """
    found = pyproject_config.read_tool_table(
        start, table=_CONFIG_TABLE, is_file=is_file, read_text=read_text
    )
    values = found[1] if found is not None else {}
    return ConfigSwitches(
        run_help=_require_bool(values, _RUN_HELP_KEY),
        check_positionals=_require_bool(values, _CHECK_POSITIONALS_KEY),
    )


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------
#: Maximum bytes read from any single ``.py`` or ``.md`` file (10 MiB).
MAX_FILE_BYTES = 10 * 1024 * 1024


def _check_regular_file(path: Path) -> None:
    """Verify *path* is a regular file within :data:`MAX_FILE_BYTES` before opening it."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"not a regular file: {path}")
    if info.st_size > MAX_FILE_BYTES:
        raise OSError(f"file exceeds {MAX_FILE_BYTES} bytes: {path}")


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


def _is_safe_walk_file(candidate: Path, walk_root: Path) -> bool:
    """True when *candidate* is a regular file that does not escape *walk_root*."""
    try:
        linfo = candidate.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(linfo.st_mode):
        target = _safe_resolve(candidate)
        if target is None or (target != walk_root and walk_root not in target.parents):
            return False
        try:
            info = candidate.stat()
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode)
    return stat.S_ISREG(linfo.st_mode)


def _read_text(path: Path) -> str:
    """Read a doc as UTF-8; an undecodable one raises :class:`UnicodeDecodeError`."""
    _check_regular_file(path)
    return path.read_text(encoding="utf-8")


def _read_source(path: Path) -> str:
    """Read Python source the way Python does: its coding cookie or BOM, else UTF-8.

    An undecodable file raises :class:`UnicodeDecodeError`, and a malformed cookie a
    :class:`SyntaxError`, which the callers below turn into a skip or an exit 2.
    """
    _check_regular_file(path)
    with tokenize.open(path) as handle:
        return handle.read()


# What reading and parsing one source file can raise on hostile or merely unusual
# input, beside the ordinary OSError / SyntaxError: a coding cookie naming a codec that
# is not a text encoding (LookupError), and a source deep enough to overflow the
# parser's stack (MemoryError, "Parser stack overflowed") or the compiler's
# (RecursionError). ValueError covers an undecodable byte (UnicodeDecodeError is one)
# and the null-byte refusal of older interpreters. Each is a property of that one file.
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
#: Each module's facts by path, shared by every predicate built during one walk, so a
#: helper imported by many tools is read once; None records a file that could not be
#: read. Facts, not trees: a whole-tree walk holding every parsed module alive at once
#: cost hundreds of megabytes, where the facts are each module's classes, imports, and
#: call targets.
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


def _module_candidates(importer: Path, module: str) -> tuple[Path, ...]:
    """Where an import of *module* from the file *importer* is looked for, in order.

    The importer's own folder, its ``src/``, and a sibling folder named for the module:
    the three places this repository's ``sys.path`` bootstraps put a module. An importer
    that is itself in a ``src/`` also looks one level higher, since its tool's sibling
    folders sit beside the tool, not beside ``src/``. A dotted name is not followed,
    since its file depends on a package layout the walk does not model.
    """
    if "." in module:
        return ()
    resolved = _safe_resolve(importer)
    here = (resolved if resolved is not None else importer).parent
    filename = module + _PY_SUFFIX
    found = (
        here / filename,
        here / _SRC_DIR / filename,
        here.parent / module / filename,
    )
    if here.name == _SRC_DIR:
        return (*found, here.parent.parent / module / filename)
    return found


def parser_predicate(
    py_path: Path,
    read_text: Callable[[Path], str],
    *,
    tree: ast.Module | None = None,
    cache: FactsCache | None = None,
) -> ParserPredicate:
    """The predicate that says whether a call in *py_path* builds an argparse parser.

    It resolves a constructor to its class, in the module or through an import found at
    one of :func:`_module_candidates`, and follows the bases (``clidoc_astcli``). Every
    file it cannot read or parse counts as absent, so the answer then falls back to the
    name rule, never an error. *tree* is *py_path* already parsed; *cache* is the walk's.
    """
    walk_cache: FactsCache = {} if cache is None else cache
    facts = _cached_facts(py_path, read_text, walk_cache, tree)
    if facts is None:
        return names_argument_parser
    load = _module_loader(read_text, walk_cache)
    return lambda func: resolves_to_parser(func, facts, load)


def _module_loader(read_text: Callable[[Path], str], cache: FactsCache) -> ModuleLoader:
    """The loader both follows share: an import's first readable candidate, via *cache*."""

    def load(importer: ModuleFacts, module: str) -> ModuleFacts | None:
        for candidate in _module_candidates(Path(importer.key), module):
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
) -> tuple[ast.Module, ...]:
    """The parsed modules a parser built in *py_path* is handed on to (``clidoc_follow``).

    Check B reads their options beside the entry point's own. Each is parsed again here,
    since the cache keeps facts rather than trees; one that can no longer be read or
    parsed is left out, as is everything when *py_path* itself cannot be.
    """
    walk_cache: FactsCache = {} if cache is None else cache
    facts = _cached_facts(py_path, read_text, walk_cache)
    if facts is None:
        return ()
    trees: list[ast.Module] = []
    for module in followed_modules(facts, _module_loader(read_text, walk_cache)):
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
    if sibling.is_file() or scan_root is None:
        return sibling
    start = py_path.parent.resolve()
    root = scan_root.resolve()
    if start != root and root not in start.parents:
        return sibling
    cur = start
    while True:
        candidate = cur / _README_NAME
        if candidate.is_file():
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
            and not venv_prune.is_virtualenv(here / d)
            and not nested_checkout.is_nested_checkout(here / d)
            and not _safe_is_under(here / d, excludes)
        ]
        for name in filenames:
            candidate = here / name
            if candidate.suffix != _PY_SUFFIX or name.startswith(_TEST_PREFIX):
                continue
            if not _is_safe_walk_file(candidate, walk_root):
                continue
            if _safe_is_under(candidate, excludes):
                continue
            # Through the walk's cache: a module already read as another file's import
            # is not read again, and one that could not be read is skipped either way.
            # Its facts answer the CLI question, so its tree is freed once they are built.
            walked = _cached_facts(candidate, read_text, cache)
            if walked is None:
                continue  # one bad file never wedges the walk
            is_parser = parser_predicate(candidate, read_text, cache=cache)
            if builds_a_parser(walked, is_parser):
                found.append(candidate)
    return sorted(found)
