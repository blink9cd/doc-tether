# shell_lint samples

Three intentionally-broken inputs for hand-verifying `shell_lint`, one per finding source.
All three are excluded from the tree-wide sweep (`[tool.shell_lint]` in the root
`pyproject.toml`) so they never self-gate, but an explicit `--path` still lints them.

| Sample | Exercises |
| --- | --- |
| `dirty_example.sh` | `shellcheck` (`SCxxxx`) |
| `sourced_example.sh` | the sourced-script safety checks (`SL001`–`SL003`) |
| `mktemp_example.sh` | the bare-`mktemp` check (`SL004`) |

## shellcheck: `dirty_example.sh`

### Run

```bash
python shell_lint/shell_lint.py --path shell_lint/samples/dirty_example.sh
```

### Expected output

```text
.../samples/dirty_example.sh:5:6: note: Double quote to prevent globbing and word splitting. [SC2086]
Checked 1 file(s): 1 finding(s).
```

Exit code `1` (findings present). Quoting `"$foo"` clears it (exit `0`).

## Sourced-script safety: `sourced_example.sh`

The `# sourced-script` marker on line 4 is what brings the file into scope. Delete that one
line and every `SL` finding below disappears, which is the point of a declared predicate
and the quickest way to see the self-skip by hand.

### Run

```bash
python shell_lint/shell_lint.py --path shell_lint/samples/sourced_example.sh
```

### Expected output

```text
.../samples/sourced_example.sh:4:1: error: no executed-vs-sourced guard: … [SL003]
.../samples/sourced_example.sh:5:1: error: set -<options> in a sourced script … [SL002]
.../samples/sourced_example.sh:8:5: error: exit in a sourced script … [SL001]
Checked 1 file(s): 3 finding(s).
```

Exit code `1`. `SL003` is anchored at the **marker** line, not line 1: an absence has no
offending line of its own, so the declaration that brought the file into scope is the
non-arbitrary anchor.

## Bare `mktemp`: `mktemp_example.sh`

No marker is needed: `SL004` examines every discovered script.

### Run

```bash
python shell_lint/shell_lint.py --path shell_lint/samples/mktemp_example.sh
```

### Expected output

```text
.../samples/mktemp_example.sh:5:1: error: mktemp without a template: … [SL004]
Checked 1 file(s): 1 finding(s).
```

Exit code `1`. Line 6 names a template, so it is clean. Appending
`# shell_lint: ignore[SL004] <why>` to line 5 clears the finding (exit `0`), while the
directive with no reason leaves it in place and says so.
