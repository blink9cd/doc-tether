"""Environment scrubbing and memory bounds for live ``--help`` subprocesses.

Private to ``cli_doc_consistency``; see ``clidoc_model`` for why every module here carries
the tool's prefix.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

# Minimal environment allowlist passed to ``<python> <tool> --help`` so secrets in the
# caller's environment (CI tokens, cloud credentials, SSH variables) are not leaked.
HELP_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LC_ALL",
    "SystemRoot",
    "TMPDIR",
    "TEMP",
    "TMP",
)

# Per-invocation memory bound for a target CLI's ``--help`` subprocess (1 GiB).
HELP_MEMORY_LIMIT_BYTES = 1 << 30
_WATCHED_PLATFORMS = frozenset({"darwin", "linux"})


def scrubbed_help_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return only allowlisted keys from *source* (defaults to ``os.environ``)."""
    env = os.environ if source is None else source
    return {key: env[key] for key in HELP_ENV_ALLOWLIST if key in env}


def help_memory_limit(platform: str | None = None) -> int | None:
    """Return the memory bound for *platform*, or None where none can be enforced."""
    target = sys.platform if platform is None else platform
    return HELP_MEMORY_LIMIT_BYTES if target in _WATCHED_PLATFORMS else None
