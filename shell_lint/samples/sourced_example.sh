#!/usr/bin/env bash
# Intentionally-unsafe sample for shell_lint's sourced-script checks (SL001-SL003).
# Placeholder content only. The marker below is what brings this file into scope.
# sourced-script: hand-verification sample
set -euo pipefail
foo="${1:-}"
if [ -z "$foo" ]; then
    exit 2
fi
printf 'got %s\n' "$foo"
