#!/usr/bin/env python3
"""The SL001-SL003 sourced-script safety checks, over text.

Private to ``shell_lint`` (see ``shell_findings`` for why the name is prefixed).

These are this tool's OWN findings -- shellcheck knows nothing about a script that must be
sourced rather than executed, and therefore runs in the operator's own interactive shell,
where an ``exit`` closes their terminal and a ``set -e`` attaches to their prompt.

Everything here is a total function over strings, which is the seam that makes the checks
testable without a filesystem: comment stripping, heredoc and paren awareness, and
command-position matching are all pinned with literals. The capped READ that supplies the
text, and the walk that applies these across a file set, stay in the parent -- so does the
cap constant, because a test patches it and a constant read inside this module would ignore
a patch applied to the parent's re-export.

Entry point assumptions
-----------------------
Pure: no filesystem access, no subprocess, no stream writes. Reached through the
``sys.path`` insert in ``shell_lint``, resolved relative to its own file.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from shell_findings import (
    Finding,
)  # a sibling in this same src/ dir, on sys.path already


# --- Sourced-script safety (SL001-SL003) -------------------------------------------
# A script meant to be `source`d runs IN the operator's own interactive shell, so an
# `exit` closes their terminal and a `set -e` attaches to their prompt. WHICH files
# those are is DECLARED, never inferred. Every inferring alternative was measured
# against real sourced scripts and lost: "no shebang" matches neither
# (both have one), "is sourced by another file" misses the one a human sources at a
# prompt, and "has a BASH_SOURCE idiom" both misses one and false-positives on
# `dirname "${BASH_SOURCE[0]}"` location-independence in EXECUTED scripts. A wrong
# population query returns zero hits, and zero hits is indistinguishable from a clean
# tree -- so an unmarked file is simply not examined, giving a clean self-skip
# on a marker-free tree.
SOURCED_MARKER = "# sourced-script"


SOURCED_SEVERITY = "error"


CHECK_EXIT = "SL001"


CHECK_SET_OPTIONS = "SL002"


CHECK_NO_GUARD = "SL003"


_MSG_EXIT = (
    "exit in a sourced script terminates the CALLER's shell, not a subshell; use return"
)


_MSG_SET_OPTIONS = (
    "set -<options> in a sourced script attaches to the caller's interactive shell "
    "and outlives the function that set it; drop it, or scope it with `local -`"
)


_MSG_NO_GUARD = (
    "no executed-vs-sourced guard: a user who runs this instead of sourcing it gets "
    "no warning (compare ${BASH_SOURCE[0]} against $0)"
)


# A command word starts a line or follows a separator / block keyword. Shared by the
# exit and set-options checks so both agree on what "used as a command" means.
_COMMAND_START = r"(?:^|[;&|(){}]|\b(?:then|else|elif|do)\b)\s*"


# `exit\b` deliberately does not match `exit_code=1` -- no word boundary before `_`.
_EXIT_RE = re.compile(_COMMAND_START + r"(?P<kw>exit)\b")


# `set -e` / `-euo pipefail` / `-o pipefail`, and also `set -x` (xtrace left on turns
# the operator's own prompt into a trace log). `-(?!-)` excludes `set -- "$@"`, which
# resets positional parameters and sets no option; `set +e` is the restoring
# direction and is out of scope (see shell_lint.md).
_SET_OPTIONS_RE = re.compile(_COMMAND_START + r"(?P<kw>set)\s+-(?!-)")


# A heredoc opener. The digit-rejecting delimiter class keeps `$((1<<2))` from
# reading as one, and the `<` lookarounds keep bash here-strings (`<<<`) out.
_HEREDOC_RE = re.compile(
    r"(?<!<)<<(?!<)-?\s*(?P<quote>['\"]?)(?P<delim>[A-Za-z_]\w*)(?P=quote)"
)


# Executed-vs-sourced guard idioms. BASH_SOURCE must be COMPARED against $0: the bare
# name is usually `dirname "${BASH_SOURCE[0]}"` path resolution, which is what makes
# the presence of the name alone useless as a signal.
_GUARD_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"BASH_SOURCE.*\$\{?0\}?|\$\{?0\}?.*BASH_SOURCE"),
    re.compile(r"ZSH_EVAL_CONTEXT"),
    re.compile(r"return\s+0\s+2>\s*/dev/null"),
    re.compile(r"\$\{\(%\):-%x\}"),  # zsh's own script-name expansion
)


def is_sourced_marker(line: str) -> bool:
    """True when *line* is a ``# sourced-script`` marker (optionally ``: <label>``)."""
    stripped = line.strip()
    if stripped == SOURCED_MARKER:
        return True
    return stripped.startswith(SOURCED_MARKER + ":")


def split_lines(text: str) -> list[str]:
    """Split *text* on LF and CRLF only, ignoring form-feed and Unicode line breaks."""
    if not text:
        return []
    normalized = text.replace("\r\n", "\n")
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
    return normalized.split("\n")


def find_sourced_marker(text: str) -> int | None:
    """1-based line number of *text*'s sourced-script marker, or None if unmarked."""
    for number, line in enumerate(split_lines(text), start=1):
        if is_sourced_marker(line):
            return number
    return None


def strip_comment(line: str) -> str:
    """Return *line* with any shell comment removed, respecting quotes.

    A ``#`` opens a comment only outside quotes *and* at the start of a word (line
    start, or after whitespace), which leaves ``$#``, ``${#arr[@]}`` and
    ``foo=bar#baz`` intact. This is load-bearing rather than cosmetic: a sourced
    script that DOCUMENTS the hazard ("never exit", "deliberately NO set -euo
    pipefail") must not be reported for the prose that disclaims it.
    """
    in_single = False
    in_double = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and not in_single:
            # A backslash escapes the next char outside single quotes, so that char
            # can neither toggle a quote nor open a comment. Inside single quotes a
            # backslash is literal, which is why in_single suppresses this.
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1].isspace():
                return line[:index]
        index += 1
    return line


def advance_string_state(text: str, cursor: int, target: int, stack: list[str]) -> int:
    """Advance quote/substitution *stack* from *cursor* to *target* in one forward pass.

    Tracks single quotes, double quotes, backticks, ``$( ... )`` command substitutions,
    and backslash escapes outside single quotes. Returns the resulting cursor index
    (which exceeds *target* by 1 if a backslash at ``target - 1`` escaped *target*).
    """
    index = cursor
    while index < target:
        char = text[index]
        top = stack[-1] if stack else ""
        if top == "'":
            if char == "'":
                stack.pop()
        elif char == "\\":
            index += 1  # the next character is escaped, whatever it is
        elif char == top and char in '"`':
            stack.pop()
        elif char == ")" and top == "(":
            stack.pop()
        elif text.startswith("$(", index):
            stack.append("(")
            index += 1
        elif char == "(" and (not top or top == "("):
            stack.append("(")
        elif char in '"`' or (char == "'" and top != '"'):
            stack.append(char)
        index += 1
    return index


def _find_heredoc_delim(code: str) -> str | None:
    """Return the first unquoted, unescaped heredoc delimiter in *code*, else None."""
    stack: list[str] = []
    cursor = 0
    for opener in _HEREDOC_RE.finditer(code):
        start = opener.start()
        cursor = advance_string_state(code, cursor, start, stack)
        if cursor > start:
            continue
        if stack and stack[-1] in ("'", '"'):
            continue
        return opener["delim"]
    return None


def iter_code_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(lineno, code)`` per line: comments stripped, heredoc bodies skipped.

    The heredoc *opener* is yielded because it is code; its body and terminator are
    not, since a shell ``usage()`` heredoc's help prose routinely contains the word
    "exit". An unterminated heredoc skips the rest of the file -- deliberately
    conservative, preferring an under-report to reading prose as code.
    """
    pending: str | None = None  # the heredoc terminator being waited for
    for number, raw in enumerate(split_lines(text), start=1):
        if pending is not None:
            if raw.strip() == pending:
                pending = None
            continue
        code = strip_comment(raw)
        pending = _find_heredoc_delim(code)
        yield number, code


def _advance_paren_depth(
    text: str, start: int, end: int, depth: int, stack: list[str]
) -> tuple[int, int]:
    """Advance quote/escape *stack* and net unclosed ``(`` count across ``text[start:end]``.

    Parentheses inside single or double quotes or escaped by a backslash outside single
    quotes are literal data and do not change *depth*; ``$(`` inside double quotes opens
    a subshell and increments *depth*. Floored at 0 because a ``case`` arm's ``)`` has no
    opening ``(``.
    """
    index = start
    while index < end:
        char = text[index]
        top = stack[-1] if stack else ""
        if top == "'":
            if char == "'":
                stack.pop()
        elif char == "\\":
            index += 1
        elif char == top and char in '"`':
            stack.pop()
        elif char == ")" and top == "(":
            stack.pop()
            depth = max(0, depth - 1)
        elif text.startswith("$(", index):
            stack.append("(")
            depth += 1
            index += 1
        elif char in '"`' or (char == "'" and top != '"'):
            stack.append(char)
        elif not top or top == "(":
            if char == "(":
                stack.append("(")
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
        index += 1
    return depth, index


def _find_command_uses(
    path: Path,
    lines: Sequence[tuple[int, str]],
    pattern: re.Pattern[str],
    code: str,
    message: str,
) -> list[Finding]:
    """Findings for each *pattern* command word that is not inside a same-line subshell.

    An ``exit`` or ``set`` inside ``( ... )`` or ``$( ... )`` affects only that
    subshell and never reaches the caller's shell, so it is skipped. A subshell
    spanning several lines is not tracked -- see shell_lint.md's stated limits.
    """
    findings: list[Finding] = []
    for number, text in lines:
        depth = 0
        cursor = 0
        stack: list[str] = []
        for match in pattern.finditer(text):
            start = match.start("kw")
            depth, cursor = _advance_paren_depth(text, cursor, start, depth, stack)
            if depth > 0 or (stack and stack[-1] in ("'", '"')):
                continue
            findings.append(
                Finding(str(path), number, start + 1, SOURCED_SEVERITY, code, message)
            )
    return findings


def check_exit_calls(path: Path, lines: Sequence[tuple[int, str]]) -> list[Finding]:
    """SL001 findings: an ``exit`` that would terminate the caller's shell."""
    return _find_command_uses(path, lines, _EXIT_RE, CHECK_EXIT, _MSG_EXIT)


def check_shell_options(path: Path, lines: Sequence[tuple[int, str]]) -> list[Finding]:
    """SL002 findings: a ``set -<options>`` that would attach to the caller's shell."""
    return _find_command_uses(
        path, lines, _SET_OPTIONS_RE, CHECK_SET_OPTIONS, _MSG_SET_OPTIONS
    )


def check_sourced_guard(
    path: Path, lines: Sequence[tuple[int, str]], marker_line: int
) -> list[Finding]:
    """SL003 findings: no executed-vs-sourced guard anywhere in the script.

    Anchored at *marker_line* -- the declaration that brought the file into scope is
    the non-arbitrary place to report an ABSENCE, which has no offending line of its
    own. At most one finding per file.
    """
    for _, text in lines:
        if any(guard.search(text) for guard in _GUARD_RES):
            return []
    return [
        Finding(
            str(path), marker_line, 1, SOURCED_SEVERITY, CHECK_NO_GUARD, _MSG_NO_GUARD
        )
    ]


def scan_sourced_script(path: Path, text: str) -> list[Finding]:
    """Sourced-script findings for *text*, or ``[]`` when it carries no marker."""
    marker_line = find_sourced_marker(text)
    if marker_line is None:
        return []  # not a DECLARED sourced script, so there is nothing to check
    lines = list(iter_code_lines(text))
    return [
        *check_exit_calls(path, lines),
        *check_shell_options(path, lines),
        *check_sourced_guard(path, lines, marker_line),
    ]
