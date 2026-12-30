"""Environment scrubbing, memory bounds, and bounded streaming for live ``--help``.

Private to ``cli_doc_consistency``; see ``clidoc_model`` for why every module here carries
the tool's prefix.

Entry point assumptions
-----------------------
Bootstraps the two sibling libraries (``bounded_run`` and ``stdio_utf8``) from this file's
own location so importing this module on its own needs no import order.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from clidoc_model import RenderFailure

for _sibling in ("bounded_run", "stdio_utf8"):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / _sibling))

import bounded_run  # noqa: E402 - import follows the sys.path bootstrap above
import stdio_utf8  # noqa: E402 - import follows the sys.path bootstrap above

# Minimal environment allowlist passed to ``<python> <tool> --help`` so secrets in the
# caller's environment (CI tokens, cloud credentials, SSH variables) are not leaked.
HELP_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "SystemRoot",
    "TMPDIR",
    "TEMP",
    "TMP",
)

# Per-invocation memory bound for a target CLI's ``--help`` subprocess (1 GiB).
# Enforced on macOS and Linux; Windows enforces timeout and output-size bounds only.
HELP_MEMORY_LIMIT_BYTES = 1 << 30
_WATCHED_PLATFORMS = frozenset({"darwin", "linux"})

# Per-invocation stdout cap for ``--help`` (1 MiB) and chunk size for streaming reads.
# BoundedStream already bounds stderr to its own tail buffer.
HELP_MAX_OUTPUT_BYTES = 1 << 20
_HELP_READ_CHUNK_BYTES = 64 * 1024

# Per-call timeout for the live --help render, so a hung tool cannot wedge the gate.
HELP_TIMEOUT_SECONDS = 30.0


def scrubbed_help_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return only allowlisted keys from *source* (defaults to ``os.environ``)."""
    env = os.environ if source is None else source
    return {key: env[key] for key in HELP_ENV_ALLOWLIST if key in env}


def help_memory_limit(platform: str | None = None) -> int | None:
    """Return the memory bound for *platform*, or None where none can be enforced."""
    target = sys.platform if platform is None else platform
    return HELP_MEMORY_LIMIT_BYTES if target in _WATCHED_PLATFORMS else None


def ascii_line(text: str) -> str:
    """*text* as one stripped ASCII line with control chars and non-ASCII escaped."""
    safe = stdio_utf8.spell_unsafe(text.strip())
    return safe.encode("ascii", "backslashreplace").decode("ascii")


def _failed_render(returncode: int, stderr: str) -> RenderFailure:
    """A failed render's reason: its exit status and first non-blank stderr line."""
    first = next((line for line in stderr.splitlines() if line.strip()), "")
    reason = f"exit status {returncode}"
    return RenderFailure(f"{reason}: {ascii_line(first)}" if first else reason)


def render_help_bounded(tool_path: Path, python: str) -> str | RenderFailure:
    """Run ``<python> <tool_path> --help`` with bounded output, timeout, and memory.

    Returns decoded stdout on exit 0, or :class:`RenderFailure` when the process cannot
    start, times out, breaches its memory limit, exceeds :data:`HELP_MAX_OUTPUT_BYTES`,
    or exits non-zero.
    """
    try:
        # Absolute, because the child runs in the tool's folder: a caller-relative path
        # (every relative --path) would name a file that is not there from that cwd.
        argv = [python, str(tool_path.resolve()), "--help"]
        chunks: list[bytes] = []
        total = 0
        with bounded_run.stream_bounded(
            argv,
            timeout=HELP_TIMEOUT_SECONDS,
            cwd=str(tool_path.parent),
            env=scrubbed_help_env(),
            memory_limit=help_memory_limit(),
        ) as stream:
            while chunk := stream.read(_HELP_READ_CHUNK_BYTES):
                total += len(chunk)
                if total > HELP_MAX_OUTPUT_BYTES:
                    return RenderFailure(
                        f"output exceeded {HELP_MAX_OUTPUT_BYTES} bytes"
                    )
                chunks.append(chunk)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return RenderFailure(f"could not run: {ascii_line(type(exc).__name__)}")
    assert stream.returncode is not None  # clean __exit__ guarantees a reaped child
    if stream.returncode != 0:
        stderr = stream.stderr.decode(stdio_utf8.ENCODING, stdio_utf8.CAPTURE_ERRORS)
        return _failed_render(stream.returncode, stderr)
    return b"".join(chunks).decode(stdio_utf8.ENCODING, stdio_utf8.CAPTURE_ERRORS)
