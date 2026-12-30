# Changelog

Notable changes to this project, newest first.

## 0.5.2 - 2026-12-29

### Fixed

- Hardened Windows executable resolution in `shell_lint` and `shellcheck_md`: drive-relative
  executable names (such as `C:shellcheck`) are treated as explicit paths, relative and
  drive-relative `PATH` entries are skipped on Windows, and unresolved bare executable names
  now raise `FileNotFoundError` before spawning so Windows `CreateProcessW` never falls back
  to executables in the current working directory.
- Eliminated quadratic regex backtracking in `shell_lint`'s gcc-format output parser by
  switching to linear right-side `[SCxxxx]` parsing, matching `shellcheck_md`.
- Prevented `shellcheck_md` from welding stdout and stderr boundary lines together when
  stdout lacks a trailing newline, and rejected Windows drive-relative `--glob` patterns
  (such as `C:*.md`) with `ConfigError`.
- Tightened path confinement, symlink handling, UTF-8 decoding, and layered config
  validation across `pyproject_config`, `cli_doc_consistency`, `shell_lint`, and
  `shellcheck_md`.

### Documentation

- Clarified that `cli_doc_consistency` enforces root-only switches (`GLOBAL_ONLY_KEYS`) on
  nested `.gates.toml` files, and updated `pyproject_config` public-surface tables to
  document all re-exported gate/ops helpers, types, and policy constants.

## 0.5.1 - 2026-12-26

### Fixed

- Unified `shell_lint`'s `cmd.exe` shim and metacharacter guard with `shellcheck_md`: it
  now resolves bare executable names before checking, blocks `cmd`, `cmd.exe`, `%COMSPEC%`,
  NTFS alternate data streams (`:stream`), trailing dots and spaces, and `\\?\`/`\\.\`
  device prefixes, and checks the executable path itself for metacharacters.
- Wrapped `.pre-commit-hooks.yaml` lines to 80 characters for default `yamllint` compliance.

### Documentation

- Corrected stale docs and help strings across `shell_lint`, `shellcheck_md`,
  `cli_doc_consistency`, and this changelog, and removed internal audit-ID prefixes from
  test docstrings.

## 0.5.0 - 2026-12-26

### Added

- `cli_doc_consistency`: `README.md` fallback when no companion `<name>.md` sits beside a
  CLI tool.
- `shellcheck_md`: `--init` mode to scaffold baseline configuration.

### Changed

- Hardened `shell_lint` and `shellcheck_md` output escaping, argv/shim handling, and symlink
  policy, and vendored `atomic_write` for atomic `.shellcheckrc` scratch copies.

## 0.4.1 - 2026-12-17

### Added

- Bundled `bounded_run`: `cpu_observer` reports the child's CPU seconds from its reap.

### Fixed

- Bundled `bounded_run`: the reap hook holds no reference back to its `Popen` instance.

### Documentation

- Added sample output, a GitHub Actions workflow snippet, and a `LICENSE` link to
  `README.md`.

## 0.4.0 - 2026-12-07

### Added

- `shellcheck_md` now runs `SL004` on every fenced shell block, flagging bare `mktemp`
  calls that omit a template (which ignore `TMPDIR` on macOS). `shell_lint` and
  `vcs_ignored` ship alongside the tools to provide the shared detector and VCS-ignore
  discovery.
- `shellcheck_md` now bounds each ShellCheck process tree to 2 GiB of resident memory on
  macOS and Linux, exiting `2` rather than letting a pathological fence exhaust memory.
- `cli_doc_consistency` now resolves parser classes to their bases within the module and
  across imported sibling modules (up to four hops), and follows calls that pass a parser,
  subparser, or argument-group handle to module-level helpers in other modules
  (transitively up to eight calls).
- `bounded_run` adds `memory_limit=` process-tree memory bounds on macOS and Linux, and
  `stream_bounded` for streaming child output under the same tree-kill and memory bounds.
- `nested_checkout` ships as a shared library so folder walks prune nested `.git`
  checkouts (such as worktrees and submodules) below their root.

### Changed

- `cli_doc_consistency` caches per-module AST facts instead of full syntax trees during
  discovery.
- Property test suites now use a deterministic Hypothesis profile (`deterministic`) for
  reproducible runs.

### Fixed

- `pyproject_config` converts malformed, deeply nested, or NUL-containing `pyproject.toml`
  inputs into `ConfigError` instead of uncaught exceptions, and reports unresolvable
  entries by 1-based position rather than echoing raw values.
- `bounded_run` rejects non-finite or non-positive timeouts before spawning, fails the
  memory watch closed when the child process tree cannot be read, and fixes stream
  teardown and deadline-kill races.
- `venv_prune`'s `is_under_virtualenv` returns `False` for paths outside the given root.
- `vcs_ignored` drops ignored symlinks before resolving paths so an ignored symlink cannot
  exclude a tracked directory it points to.

### Documentation

- Updated `README.md` with the current `shellcheck_md` sample output (including `SL004`)
  and `cli_doc_consistency`'s cross-module helper following rules.
- Cleaned companion docs and comments across the vendored tools and libraries for
  standalone readers.

## 0.3.2 - 2026-11-10

### Changed

- The license is now two files. `LICENSE` holds the GNU AGPL v3 text exactly as the Free
  Software Foundation publishes it, so GitHub and other tools recognize it. `NOTICE` holds
  the copyright line and the "or any later version" grant. The terms are unchanged:
  AGPL-3.0-or-later.

## 0.3.1 - 2026-11-09

### Added

- `bounded_run`'s `run_bounded` takes `inherit_stderr=True`, which gives the child the
  caller's own stderr instead of a pipe, so a long run's progress lines appear as they
  are written rather than when it ends. The result's `stderr` is then `""`.

### Fixed

- Two of `bounded_run`'s tests failed on Windows and now run only where their subject
  does. The check that an unkillable `ps` is abandoned runs on POSIX alone, as its only
  caller does, and the late-tracking live test waits for a grandchild process on POSIX
  alone, since on Windows the child is still suspended at that point.

## 0.3.0 - 2026-11-02

### Changed

- `cli_doc_consistency --help` no longer prints `(default: False)`, `(default: None)`,
  or `(default: [])`: an option left out shows no default.
- For a library caller of `cli_doc_consistency.build_parser()`, each flag left out
  (`--json`, `--allow-missing-doc`, `--run-help`, `--no-run-help`, and
  `--check-positionals`) now reads `None`, not `False`. Test a flag for truth; a check
  for `is False` no longer matches.
- `shellcheck_md --help` prints `--files` last in its usage line, as the `shellcheck_md.md`
  synopsis does, because every argument after `--files` is a file name.
- Some printed text is reworded, with no change in meaning: the `shellcheck_md` and
  `cli_doc_consistency` `--help` text, the message `shellcheck_md` prints when Windows
  refuses an over-long command line, and the message a test suite prints when it finds
  fewer tests than it expects.

### Fixed

- The `shellcheck_md.md` usage synopsis now shows `--files` last. The old synopsis put
  options after `--files`, where the tool reads every argument as a file name, so a
  command copied from it exited 2.
- A `shellcheck_md` test expected a refused file name with `/` separators, so it failed
  on Windows. It now expects the name as the tool prints it on the host.

### Documentation

- The README has an install section that creates a virtual environment, because
  Homebrew and Debian Python refuse a system-wide `pip install`. Its commands, and the
  test commands, run from the clone with the venv active.
- Comments, docstrings, and the tools' and libraries' documents were reworded for readers
  new to the project.
- `pyproject.toml` no longer carries configuration for checks that do not ship with this
  repository.

## 0.2.0 - 2026-10-27

- Adds `cli_doc_consistency`, which holds a command-line tool's doc to its `argparse`
  definition, and the `pyproject_config` library it uses to read its
  `[tool.cli_doc_consistency]` table from the nearest `pyproject.toml`.

## 0.1.0 - 2026-10-27

- Initial release, with `shellcheck_md`.
