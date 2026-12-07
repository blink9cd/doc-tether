#!/usr/bin/env bash
# Intentionally-dirty sample for shell_lint's SL004 (a mktemp given no template).
# Placeholder content only. Line 5 is bare; line 6 carries a template, so it is clean.
set -euo pipefail
scratch="$(mktemp -d)"
kept="$(mktemp -d "${TMPDIR:-/tmp}/sample.XXXXXX")"
echo "$scratch" "$kept"
