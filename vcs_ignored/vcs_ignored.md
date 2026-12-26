# vcs_ignored.py

Shared library (not a CLI) owning one question for the whole gate family: **what does
the VCS ignore at or under this target?** It answers by asking git and returns a
tuple of absolute paths a walking gate can union straight into its exclude list.

## The problem it solves

A gate that discovers its inputs by walking the tree sees every file on disk. That
includes everything the VCS is configured to ignore: editor mockups parked beside real
sources, a plugin's own state directory, generated previews, local scratch. They are
ignored *precisely because nobody intends to review them*, yet a walking tool reviews
them anyway.

The verdicts that produces are all technically correct and all useless: a length cap
tripped by a throwaway mockup, a secret scanner flagging tokens in a local tool's log.
For a periodic report that is noise. For a gate wired to a per-session trigger it is a
block no amount of correct project work can clear, which is the failure that matters:
the check stops being a signal and starts being a thing to route around.

Walking tools often try to solve this by hand and incompletely, with a hardcoded list of
directory names such as `.git`, `node_modules`,
`__pycache__`, `.mypy_cache`, `.ruff_cache`, `.hypothesis`, `.venv`, and every one of
those is gitignored in the tree it runs on. A name list only knows the names someone
thought of, and it gains a row every time somebody notices a miss. The authoritative
answer already exists; this module asks for it.

## Why it asks git, rather than parsing `.gitignore`

Ignore semantics are precedence, negation, nested `.gitignore` files, anchoring, and
the exclude files that live outside the work tree entirely. git owns all of it.
Re-implementing that is a second source of truth that can only ever drift; read state from
its authoritative source instead.

Asking git directly keeps one source of truth instead of duplicating its pattern engine.

## The command, and why each flag is there

```text
git rev-parse --show-toplevel                    # run in the target (or its parent)
git ls-files --others --ignored --exclude-standard --directory -z   # run in the toplevel
```

| Flag | Why |
| --- | --- |
| `--others` | Restrict to **untracked** files, making the predicate "untracked AND ignored" |
| `--ignored` | Restrict to ignored ones (git rejects `--ignored` without an exclude flag) |
| `--exclude-standard` | Use the same exclude sources git itself uses: every `.gitignore`, `.git/info/exclude`, and the user's global file |
| `--directory` | Collapse a wholly-ignored directory into **one** entry, so a caller's `os.walk` prunes the subtree instead of matching every file in it |
| `-z` | NUL-delimited, binary. A text-mode pipe injects a stray CR on Windows, which git then C-quotes, breaking the round-trip on the exact paths a scanner cares about |

The enumeration runs from the **toplevel**, not from the caller's target, because the
answer has to include entries that are *ancestors* of the target: that is what tells
the module the target itself sits in ignored territory (below).

## Why `ls-files --others --ignored`, not `check-ignore`

`check-ignore` reports a pattern **match**, with no regard to tracking. So it would
prune a tracked-and-ignored file: one git tracks, therefore one that ships, therefore
one a gate must still measure. That file exists: `git add -f` on a path a rule covers
is a normal thing to do, and the result is source like any other.

`--others` is what makes the predicate "untracked **and** ignored", which is the set
the callers actually want to skip. The difference is not theoretical; it is the
difference between skipping scratch and skipping shipped code while reporting a clean
run.

## Fail-open design

Every could-not-ask branch returns `()`:

- git is not installed, or the call raised any other `OSError`
- git ran and never finished (the per-call timeout fired)
- git exited non-zero (including "not a git repository")
- git exited `0` and printed nothing where a work-tree path was expected

Pruning nothing makes the caller measure **more** than the policy asks, never less. A
broken or absent git therefore yields a *noisy* gate rather than a falsely clean one,
and the function never raises, so no caller needs a handler.

Because the git answer here only narrows a candidate set that the caller then checks, an
unobtainable answer costs extra work and no correctness.

Each suite that tests against a live git keeps its own small `_git` fixture helper on purpose
rather than sharing one across folders, avoiding an extra cross-folder test dependency for a
few lines of setup.

## A target inside ignored territory prunes nothing

If the target **is** an ignored entry, or sits **under** one, the result is `()`.

Pointing a tool at ignored output is a deliberate act, such as checking staged build output
under an ignored `dist/` folder before shipping it. Applying the ignore set there would prune
every candidate and report a clean run over nothing, the vacuous pass that `nothing_examined`
warns against.

One subtlety worth knowing, because it looks like a bug the first time you meet it:
`--directory` also collapses a directory that **no pattern matches** but whose every
entry is ignored. A `sub/` holding nothing but an ignored `sub/junk/` is itself
reported as ignored, so a gate pointed at `sub/` prunes nothing. Add one non-ignored
file under `sub/` and git reports `sub/junk/` alone. That is git's classification, not
this module's, and the rule above follows it rather than second-guessing it.

## Ignored symlinks drop out of the answer

An ignored entry that is a **symlink** is dropped before anything is resolved, wherever
it points. Every other entry is then `.resolve()`d and kept only when the target is one
of its parents.

Resolving a link first was a false clean. `.resolve()` turns a link into its target, so
an ignored `latest -> pkg` came back as `pkg/` itself, a tracked directory that ships,
and every caller pruned it. A link pointing outside the work tree (a shared
`node_modules`, a `.venv` linked to a cache elsewhere) already fell out through the
under-the-target filter; a link pointing inside it did not. Dropping every link closes
both cases the same way, and it fails in the safe direction: the caller does not prune
the link, so a walk that follows links measures more than the policy asks, never less.
`test_an_ignored_symlink_never_excludes_the_tracked_tree_it_points_at` pins it against
a real repository.

**Check the pattern before blaming this rule, because a link usually never gets that
far.** A trailing-slash pattern does not make a link an ignored entry: `node_modules/`
matches directories only, a symlink is a file to git, so `git check-ignore` reports the
link as NOT ignored and it never enters the answer at all. That is a different defect
with a different fix: a slash-less pattern in `.gitignore`.

## API

| Function | Returns |
| --- | --- |
| `ignored_entries(target, *, run_git=..., timeout=...)` | Resolved absolute paths of the ignored entries at or under *target*, symlinks left out; `()` on any failure |
| `run_git(args, cwd, timeout)` | `(returncode, stdout bytes)` of one bounded `git` call; the default seam, public so a caller wrapping the seam can delegate to it |

Constants and types on the public surface: `DEFAULT_TIMEOUT_SECONDS` (the per-call
wall-clock bound), `GIT_ABSENT_CODE` / `GIT_TIMEOUT_CODE` (the synthetic returncodes
the run seam reports those two causes as), and `RunGitFn` (the seam's type).

*target* may be a file: git needs a directory for its `cwd`, so a file target asks about
its parent. It is a pure query: it reads a work tree and writes nothing.

`run_git` and `timeout` are the **injected seam** and its bound; callers use the
defaults. The seam exists because a real git cannot be made to be absent, to time out,
or to fail on demand, and every one of those branches has to be reachable under test.

## Usage

Import it the way the family imports `stdio_utf8`, with a `sys.path` bootstrap resolved
from the importing file's own location, so the tool stays location-independent:

```python
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "vcs_ignored"))

import vcs_ignored  # noqa: E402 - import follows the sys.path bootstrap above
```

Ask once per run, before the walk, and union the answer into the excludes the gate
already has:

```python
excludes = {*declared_excludes, *vcs_ignored.ignored_entries(target)}
```

This is **additive** to each tool's existing name set, not a replacement for it. A
gate run outside a repository, or on a machine with no git, gets `()` and must still
prune `__pycache__` on its own.

## No CLI, and no `samples/`

There is no argument parser and no `__main__`, so there is no `--help` to keep in step
with this file, and `cli_doc_consistency` has nothing to compare. It answers a question
about a work tree rather than transforming an input into an output, so it ships no
`samples/` dir either: there is no input-to-output transform to demonstrate with a sample.

## Gating vcs_ignored itself

```text
python vcs_ignored/test_vcs_ignored.py
```
