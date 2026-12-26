# shell_lint

Lint standalone shell scripts. Point it at a file or a folder; it discovers the shell scripts
and exits non-zero if anything is reported. Markdown-embedded shell is handled separately by
`shellcheck_md/shellcheck_md.py`; this tool is for script files.

There are **three finding sources**:

| Source | Codes | Applies to |
| --- | --- | --- |
| [`shellcheck`](https://www.shellcheck.net/) | `SCxxxx` | every discovered script |
| [sourced-script safety](#sourced-script-safety-sl001sl003) | `SL001`–`SL003` | only a file carrying a `# sourced-script` marker |
| [bare `mktemp`](#bare-mktemp-sl004) | `SL004` | every discovered script, and every fenced shell block `shellcheck_md` lints |

It is **read-only**: it reads files and runs `shellcheck`, never writing or mutating anything. A
CRLF line ending shows up as `shellcheck`'s own `SC1017` finding: it is reported, not silently
fixed.

## Requirements

- Python 3.11+ (standard library only; its config is read by `pyproject_config`,
  which uses `tomllib`).
- A `shellcheck` executable on `PATH`, or passed via `--shellcheck`.

## Usage

```text
python shell_lint.py --path <file|dir> [--exclude PATH ...] [--include-ignored]
       [--shellcheck NAME] [--timeout-seconds SECONDS] [--json]
```

| Option | Required | Default | Meaning |
| --- | --- | --- | --- |
| `--path <file\|dir>` | yes | none | A shell script file, or a directory to walk for shell scripts. |
| `--exclude <path>` | no (repeatable) | none | A file/dir to skip while walking. Ignored when `--path` is itself a file (an explicitly-named file is always linted). |
| `--include-ignored` | no | off | Lint VCS-ignored scripts too, restoring the pre-policy walk. See [VCS-ignored files](#vcs-ignored-files-are-not-part-of-the-deliverable). |
| `--shellcheck <name>` | no | `shellcheck` | The `shellcheck` executable: a name on `PATH` or a full path. |
| `--timeout-seconds <seconds>` | no | `300.0` | Wall-clock bound on **each** `shellcheck` call; exceeding it is exit `2` (could-not-run), never a clean result. A set too wide for the OS command line is split, so a run may take this per batch. |
| `--json` | no | off | Emit findings as a JSON array instead of the text report. |

When walking a directory, a file is linted if its suffix is `.sh`/`.bash` **or** its first line is
a shell shebang (`#!/bin/sh`, `#!/usr/bin/env bash`, …). Default dirs (`.git`, `node_modules`,
`__pycache__`, `.mypy_cache`, `.ruff_cache`, `.venv`) and known binary files are skipped.

Exit codes: `0` clean · `1` findings reported · `2` usage error (missing/non-existent `--path`)
or `shellcheck` could not be run (not found, outlasted `--timeout-seconds`, or the OS refused
its command line). Exit `2` also covers invalid `--path`/`--exclude`, untrusted
`pyproject.toml`, exceeding the 2 GiB memory limit, and `CouldNotRun` conditions
(such as `SHELLCHECK_OPTS` set in the environment, status/output disagreement, or `cmd.exe`
metacharacters with a `.cmd`/`.bat` shim).

The bound sits on the `shellcheck` call itself, because an outer deadline can only fire
*between* calls and never interrupts the one already in flight. `shellcheck` is a fast
native binary (a tree-wide run is seconds), so the default is headroom for a cold
filesystem rather than a tight SLA, so a wedged `shellcheck` is named by this tool rather
than hanging indefinitely or being killed generically from outside.

### The discovered set is split to fit the command line

Every discovered path goes on `shellcheck`'s command line, and a command line has a hard
ceiling: 32,767 characters, or 8,191 when what is launched is a `.CMD`/`.BAT` shim, since
`CreateProcess` wraps one as `%COMSPEC% /c "<argv>"` and cmd.exe parses the result. So the
set is batched by [`argv_budget`](../argv_budget/argv_budget.md), which measures the argv
as the subprocess layer will actually render it and never drops a path it cannot fit.

This matters mostly for what it prevents being *misreported*. Windows refuses an over-long
command line with `WinError 206`, which CPython raises as `FileNotFoundError`, the same
class, and the same `errno`, as a `shellcheck` that is genuinely absent. If you ever see the
exit-2 message naming a command line that was too long, `shellcheck` is installed and fine:
report it rather than reinstalling anything. The reverse wording (`not found on PATH`) means
what it says.

The exposure grows with the **root** the tool is pointed at, not only the file count: a deep
path inflates every entry on the line at once.

## Sourced-script safety (`SL001`–`SL003`)

A script meant to be `source`d rather than executed runs **in the operator's own interactive
shell**. So `exit` closes their terminal, and `set -e` attaches to their prompt and stays there.
`shellcheck` knows nothing about that intent, so these three checks are this tool's own.

| Code | Trips on | Why it matters |
| --- | --- | --- |
| `SL001` | an `exit` used as a command | `exit` terminates the **caller's** shell, not a subshell. Use `return`. |
| `SL002` | `set -e` / `-u` / `-o pipefail` / `-x` … | Shell options are global and **outlive the function that set them** unless it declares `local -`, so they reach the caller's prompt. |
| `SL003` | no executed-vs-sourced guard | Nothing warns a user who *ran* the script instead of sourcing it; the activation silently affects a dead subshell. At most one finding per file. |

Findings render like any other (`path:line:col: error: message [SL00x]`) and gate at exit `1`.
`SL003` is anchored at the **marker** line: an absence has no offending line of its own, so the
declaration that brought the file into scope is the non-arbitrary anchor.

### The marker: intent is declared, never inferred

A file is in scope only if it carries a `# sourced-script` comment on its own line, optionally
labeled (`# sourced-script: venv provisioning`). A marker-free file is **not examined**, so a
marker-free tree is a clean self-skip.

That is deliberate, and it is the part most likely to be "improved" later by someone who thinks
the marker is busywork. It is not: every inferring alternative was **measured** against the two
real sourced scripts in this repo, and each one lost.

| Candidate predicate | Finds | How it fails |
| --- | --- | --- |
| "the file has no shebang" | **0 of 2** | both real subjects start with `#!/usr/bin/env bash` |
| "the file is `source`d by another file" | 1 of 2 | misses the venv setup: a *human* sources that one at a prompt, so no file references it |
| "the file contains a `BASH_SOURCE` idiom" | 1 of 2 | misses the helper library entirely, **and false-positives** on `dirname "${BASH_SOURCE[0]}"`, which is a location-independence idiom in *executed* scripts |
| **an explicit marker** | **2 of 2** | nothing: it is a declaration, not a deduction |

The cost of guessing is not a noisy gate, it is a **silent** one: a wrong population query returns
zero hits, and zero hits is indistinguishable from a genuinely clean tree. The accepted trade is
the reverse: an unmarked sourced script is invisible, which is a visible, fixable omission rather
than a false assurance.

### Comment stripping is load-bearing

Both real subjects **document** the hazards in prose: one header says "deliberately NO `set -euo
pipefail`", the other says "never `exit`, which would close the caller's shell". Every naive
`grep` hit for `exit` / `set -e` across both files is inside a comment, so a matcher that reads
comments reports the *disclaimers* as the violations they disclaim, at a 100% false-positive rate
on the entire real population.

The scanner therefore strips comments quote-aware (leaving `$#`, `${#arr[@]}` and `foo=bar#baz`
intact) and skips heredoc **bodies**, because a shell `usage()` heredoc's help prose routinely
contains the word "exit".

### Stated limits

This is a line-based scanner, not a shell parser. It is conservative in the
prefer-a-false-negative direction, and these are the known edges:

- **Multi-line subshells.** An `exit` inside `( … )` or `$( … )` on **one** line is correctly
  ignored (it exits that subshell, never the caller). A subshell spanning several lines is not
  tracked, so an `exit` inside one is still flagged.
- **An unterminated heredoc** skips the remainder of the file, an under-report chosen over
  reading prose as code.
- **`set +e` is out of scope.** The restoring direction also mutates caller state, but flagging it
  would invert the rule's intent.
- **"Still parse arguments when sourced" has no mechanical check**, deliberately. It has no
  decidable presence test: a sourced library of functions takes no arguments, so requiring a
  `"$@"` reference would flag a valid file. Rather than ship a check whose predicate is
  undecidable, this one is left to review.

`SL001`–`SL003` have **no per-finding suppression comment**, deliberately. The marked population
is small and clean, so an escape hatch would be speculative surface; add one only when a
genuine exception appears, narrowly scoped and commented. `SL004` has one, for the reason its
section gives.

## Bare `mktemp` (`SL004`)

macOS's BSD `mktemp` ignores `TMPDIR` unless it is given a template: `mktemp -d` and
`mktemp -d -t prefix` both create their file in the per-user system temp folder, wherever
`TMPDIR` points. GNU `mktemp` honors `TMPDIR` either
way, so the bare form looks harmless from Linux. A session that routes its temporary files to
a folder of its own, by setting `TMPDIR`, never sees what a bare call creates. The fix works on
both:

```bash
work="$(mktemp -d "${TMPDIR:-/tmp}/<name>.XXXXXX")"
printf '%s\n' "$work"
```

**What is flagged.** A `mktemp` at a command position (line start, after `;`, `&&`, `|`, a
block keyword, `if` / `while` / `until`, or inside `$( … )` or backticks) whose arguments name
no template. Option-only calls (`-d`, `-q`, `-u`) are bare, and so is one whose only value is
the `-t` prefix, inline (`-dtname`) or separate. A file-descriptor redirect such as
`2>/dev/null` ends the arguments.

**What is not.** Any template argument (`"$X/name.XXXXXX"`, `"${TMPDIR:-/tmp}/n.XXXXXX"`,
`"$tmpl"`); a folder chosen with `-p <dir>` or `--tmpdir=<dir>`, which puts the file where the
caller said, even on macOS with `TMPDIR` set; comments and heredoc bodies,
by the same [comment stripping](#comment-stripping-is-load-bearing) SL001 uses; `mktemp` as a
word in a string (`echo "run mktemp"`); `mktemp_dir=`; and a function definition named
`mktemp`.

**Unlike `SL001`–`SL003`, no marker gates it.** It is a portability defect in any script, not a
sourced-script hazard, so it runs over the whole discovered set and inherits its prunes.

**Suppressing one.** A trailing `# shell_lint: ignore[SL004] <why>` on the same line clears that
line's finding. This form is used because shellcheck's own `# shellcheck disable=` directive
cannot carry a non-`SC` code (it
fails the file with `SC1073`). A directive with no reason suppresses nothing, and the finding's
message then says the directive gave no reason.

**Stated limits**, all in the prefer-a-false-negative direction:

- **A call fronted by a wrapper** (`command mktemp`, `sudo mktemp`, `/usr/bin/mktemp`) is not at
  a command position, so it is not examined.
- **Arguments that do not finish on the line** (a continuation backslash, an unclosed quote)
  cannot be read, so the call is not flagged.
- **An unquoted substitution as the argument** (`mktemp $(pwd)/x.XXXXXX`) counts as a template.
- **The column is always 1**: the shared detector reports a line, and that is what both tools
  print.

## VCS-ignored files are not part of the deliverable

Discovery asks git what it ignores at or under `--path` and prunes those entries before
anything reaches shellcheck. The reason is the same one that put them in `.gitignore`: an
ignored file is one nobody intends to review, so an `SC2086` on it names work that will
never be done.

Shell is the suffix where the prune reaches furthest, because this tool identifies a script
by its **shebang** as well as its suffix, so an extensionless helper dropped into an
ignored directory by some other tool's installer is a script to this gate, however little
it looks like one in a listing. A name-based prune list cannot anticipate those at all.

That matters more here than a noisy line in a report: in automated checks or pre-commit
hooks, an unfixable finding in an ignored file is a block no amount of correct project work
can clear.

The sourced-script checks (`SL001`–`SL003`) and `SL004` run over the same discovered set, so
they inherit the prune rather than needing their own.

`vcs_ignored` owns what counts as ignored, and `vcs_ignored.md` records the predicate
(untracked **and** ignored, so a force-added file that genuinely ships is still linted) and
why it asks git rather than reading pattern text.

The answer arrives through the `exclude` channel this gate already had, so nothing about
pruning, reporting or the caveat changes shape. The query fails **open**: no git, an error,
or a target outside a work tree prunes nothing, so the cost of not asking is a noisier gate
rather than a falsely clean one.

A nested checkout below `--path` (a directory holding a `.git` file or directory, such as a
session worktree) is pruned on that marker alone, so it stays out even when git cannot
answer, while a `--path` pointed at a checkout still walks it.

`--include-ignored` puts the ignored files back, for a subject that is deliberately ignored
output reached from further up. Pointing `--path` **at** an ignored directory prunes nothing
either: that is `vcs_ignored`'s own rule, and it keeps a staged tree checkable.

## Configuration

Standing excludes live in a `[tool.shell_lint]` table in the nearest `pyproject.toml` above
`--path`. The `exclude` key is a list of strings (paths relative to the `pyproject.toml`
directory); they are resolved and unioned with any `--exclude` flags passed on the command line.
No table or no key means no standing excludes. A malformed `pyproject.toml` (invalid TOML,
non-list `exclude`, non-string entry) is exit 2: config that cannot be trusted must stop the
gate, not silently shrink it.

### `.shellcheckrc` trust boundary

`shellcheck` itself walks up from each linted file for a `.shellcheckrc` file. Directives in
an untrusted repository's `.shellcheckrc` (such as `disable=...` or `external-sources=true`)
affect what `shellcheck` reads and reports, so only lint trees whose `.shellcheckrc` you
trust (or inspect `.shellcheckrc` files before gating an untrusted checkout).

## When the excludes hide everything: `NOTHING EXAMINED`

The count is measured against the **non-ignored** candidate set, so the caveat stays true to
its own wording: it names `[tool.shell_lint]` as the hider, and an ignored file was never a
candidate for that table to hide. A folder holding nothing but ignored scripts therefore
reports a plain zero rather than blaming the config for git's decision.

A bare `Checked 0 file(s): 0 finding(s).` with exit `0` cannot be told apart from a verified-clean run, so an
`exclude` entry broader than its author meant would report a clean run indefinitely for a
tree nobody is checking. When the effective exclude set prunes **every** candidate under
`--path`, the report therefore says outright that it verified nothing, and names how many
files were hidden:

```text
NOTHING EXAMINED: all 3 candidate file(s) under --path were pruned by the exclude set
([tool.shell_lint] exclude and/or --exclude), so this result verifies nothing. …
```

The verdict deliberately stays `PASS`: every standing exclusion is intentional, so failing
on one would break a whole-tree sweep (exit status `0`). The wording and the when-to-speak rule are not this
tool's own: they come from the shared `nothing_examined` library, so every
discovery-based gate says this identically. See `nothing_examined.md` for the rationale.

## Example

```text
$ cat hello.sh
#!/bin/bash
echo $HOME

$ python shell_lint.py --path hello.sh
hello.sh:2:6: note: Double quote to prevent globbing and word splitting. [SC2086]
Checked 1 file(s): 1 finding(s).

$ echo $?
1
```

Fixing the script (`echo "$HOME"`) makes the tool print `Checked 1 file(s): 0 finding(s).` and
exit `0`. Machine-readable form:

```text
$ python shell_lint.py --path hello.sh --json
[
  {
    "path": "hello.sh",
    "line": 2,
    "column": 6,
    "severity": "note",
    "code": "SC2086",
    "message": "Double quote to prevent globbing and word splitting."
  }
]
```
