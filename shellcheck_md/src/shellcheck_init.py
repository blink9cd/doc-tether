#!/usr/bin/env python3
"""Starter configuration snippets printed by ``shellcheck_md --init``.

Private to ``shellcheck_md`` (the ``src/`` dir ``tool_subdirs`` defines). Keeping the
scaffold text in its own module keeps the entry script short and lets tests verify the
rendered snippets directly.
"""

from __future__ import annotations

_SCAFFOLD = """\
# Add to .pre-commit-config.yaml (replace <repository-url> and <tag>):
repos:
  - repo: <repository-url>
    rev: <tag>
    hooks:
      - id: shellcheck-md
      - id: cli-doc-consistency
        args: [--path, ., --no-run-help]

# Add to pyproject.toml (optional standing excludes):
[tool.shellcheck_md]
exclude = []
"""


def render_init_scaffold() -> str:
    """Return the starter ``.pre-commit-config.yaml`` and ``[tool.shellcheck_md]`` snippets."""
    return _SCAFFOLD
