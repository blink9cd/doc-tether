#!/usr/bin/env python3
"""The SL004 check: a ``mktemp`` given no template, over text.

Private to ``shell_lint``, and shared with ``shellcheck_md`` only through ``shell_lint``'s
public re-export, so a script and a fenced Markdown block are judged by one detector.

Why the rule exists: macOS's BSD ``mktemp`` ignores ``TMPDIR`` unless it is handed a
template. Both ``mktemp -d`` and ``mktemp -d -t prefix`` land in the per-user system temp
folder however ``TMPDIR`` is set, so a session that routes its temporary files elsewhere
never sees them. GNU ``mktemp`` honors
``TMPDIR`` either way, which is why the bare form looks harmless from a Linux box.

What is flagged: a ``mktemp`` at a command position -- line start, after a separator or a
block keyword, inside ``$( ... )`` or backticks -- whose arguments name no template. An
option-only call (``-d``, ``-q``, ``-u``) is bare, and so is one whose only value is the
``-t`` prefix. A directory given with ``-p <dir>`` or ``--tmpdir=<dir>`` is not bare: the
caller chose where the file goes. A call whose arguments cannot be read on one line (a
continuation backslash, an unclosed quote) is not flagged, preferring an under-report to a
guess.

Suppression: the reasoned trailing directive ``# shell_lint: ignore[SL004] <why>`` on the
same line. A
directive with no reason suppresses nothing, and the finding then says so.

Entry point assumptions
-----------------------
Pure: no filesystem access, no subprocess, no stream writes. Reached through the
``sys.path`` insert in ``shell_lint``, resolved relative to its own file.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from typing import Final

# Siblings in this same src/ dir, on sys.path already. The comment stripper, the heredoc
# skip and the command-position prefix are reused rather than restated, so SL004 agrees
# with SL001/SL002 on what "code" and "used as a command" mean. _find_command_uses is NOT
# reused: it skips any match inside a same-line subshell (right for `exit`, which only
# leaves that subshell) -- and `$(mktemp -d)` is exactly where almost every use lives.
from sourced_script_checks import _COMMAND_START, iter_code_lines

CHECK_BARE_MKTEMP: Final = "SL004"

MKTEMP_SEVERITY: Final = "error"

_MSG_BARE: Final = (
    "mktemp without a template: macOS mktemp ignores TMPDIR unless given one, so the "
    'file lands in the system temp folder; use mktemp -d "${TMPDIR:-/tmp}/<name>.XXXXXX"'
)

_MSG_NO_REASON: Final = "; the ignore[SL004] directive on this line gives no reason, so it suppresses nothing"

# A command position for mktemp: SL001's prefix, plus a backtick substitution and the
# loop/conditional openers that can front a command directly. `mktemp\b` leaves
# `mktemp_dir=` alone (no boundary before `_`), and the lookahead skips a function
# DEFINITION named mktemp, which runs nothing.
_MKTEMP_RE: Final = re.compile(
    rf"(?:{_COMMAND_START}|(?:`|\b(?:if|while|until)\b)\s*)(?P<kw>mktemp)\b(?!\s*\()"
)

_DIRECTIVE_RE: Final = re.compile(r"#\s*shell_lint:\s*ignore\[SL004\](?P<reason>.*)$")

# shlex's punctuation characters; a token made only of these ends the simple command.
_PUNCTUATION: Final = frozenset("();<>|&")

_REDIRECT: Final = frozenset("<>")


def _advance_string_state(text: str, cursor: int, target: int, stack: list[str]) -> int:
    """Advance quote/substitution *stack* from *cursor* to *target* in one forward pass.

    ``echo "run; mktemp"`` holds the word as data, while ``"$(mktemp -d)"`` runs it: the
    ``$(`` opens a fresh command context even inside double quotes. Backslash escapes
    are honored outside single quotes, as in :func:`strip_comment`.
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
        elif char in '"`' or (char == "'" and top != '"'):
            stack.append(char)
        index += 1
    return index


def _argument_words(rest: str) -> list[str] | None:
    """The words of the simple command in *rest*, or None when they cannot be read.

    *rest* is everything after ``mktemp``. A backtick ends a substitution, so the text is
    cut there first; shlex then splits on whitespace and shell punctuation, and the first
    punctuation token ends the command. A file-descriptor number in front of a redirect
    (the ``2`` in ``2>/dev/null``) is dropped, since it is not an argument.
    """
    lexer = shlex.shlex(rest.split("`", 1)[0], posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""  # comments are already stripped; a `#` here is data
    words: list[str] = []
    try:
        # Read lazily and stop at the first punctuation token: what follows belongs to
        # an enclosing construct, so a quote it closes (`"$(mktemp -d)"`) must not be
        # read as an unclosed one.
        for token in lexer:
            if set(token) <= _PUNCTUATION:
                if set(token) <= _REDIRECT and words and words[-1].isdigit():
                    words.pop()
                return words
            words.append(token)
    except ValueError:  # an unclosed quote or a continuation backslash
        return None
    return words


def _option_ends_scan(word: str) -> tuple[bool, bool]:
    """Read one option word: ``(names_location, consumes_next_word)``.

    ``-p`` (and ``--tmpdir=``) direct the file to a chosen folder, which settles the
    question. ``-t`` takes the prefix as its value, inline (``-dtfoo``) or as the next
    word; that value is not a template.
    """
    if word.startswith("--"):
        return word.startswith("--tmpdir="), False
    flags = word[1:]
    for position, flag in enumerate(flags):
        if flag == "p":
            return True, False
        if flag == "t":
            return False, position == len(flags) - 1
    return False, False


def is_bare_mktemp(words: Sequence[str]) -> bool:
    """True when the argument *words* of one ``mktemp`` call name no template."""
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            return index + 1 >= len(words)  # anything after `--` is the template
        if not word.startswith("-") or word == "-":
            return False  # a non-option word: the template
        names_location, consumes = _option_ends_scan(word)
        if names_location:
            return False
        index += 2 if consumes else 1
    return True


def _directive_reason(comment: str) -> str | None:
    """The reason an SL004 directive in *comment* gives (maybe empty), or None if absent."""
    match = _DIRECTIVE_RE.search(comment)
    return None if match is None else match["reason"].strip()


def _bare_uses_on_line(code: str) -> int:
    """How many bare ``mktemp`` calls the comment-free *code* line makes."""
    count = 0
    stack: list[str] = []
    cursor = 0
    for match in _MKTEMP_RE.finditer(code):
        start = match.start("kw")
        cursor = _advance_string_state(code, cursor, start, stack)
        if stack and stack[-1] in "'\"":
            continue
        words = _argument_words(code[match.end("kw") :])
        if words is not None and is_bare_mktemp(words):
            count += 1
    return count


def _split_pieces(lines: Sequence[str]) -> tuple[list[str], list[int]]:
    """Each input line cut where ``str.splitlines`` cuts it, and the line each piece came from.

    ``iter_code_lines`` splits with ``str.splitlines``, which also breaks at a form feed,
    U+2028 and the like, while a caller may split on newlines alone (shellcheck_md does).
    Re-joining such lines and splitting again would number every later line too high, so
    the pieces are made here and each keeps its caller's 1-based line number.
    """
    pieces: list[str] = []
    origins: list[int] = []
    for number, line in enumerate(lines, start=1):
        for piece in line.splitlines() or [""]:
            pieces.append(piece)
            origins.append(number)
    return pieces, origins


# fuzz-target: the detector over arbitrary script text
def find_bare_mktemp(lines: Sequence[str]) -> list[tuple[int, str]]:
    """``(1-based line, message)`` for each bare ``mktemp`` call in the script *lines*.

    Comments and heredoc bodies are skipped (``iter_code_lines``). A use on a line
    carrying a reasoned ``# shell_lint: ignore[SL004] <why>`` is suppressed; an
    unreasoned directive leaves the finding in place and names itself in the message.
    """
    pieces, origins = _split_pieces(lines)
    findings: list[tuple[int, str]] = []
    for number, code in iter_code_lines("\n".join(pieces)):
        uses = _bare_uses_on_line(code)
        if not uses:
            continue
        reason = _directive_reason(pieces[number - 1][len(code) :])
        if reason:
            continue
        message = _MSG_BARE if reason is None else _MSG_BARE + _MSG_NO_REASON
        findings.extend((origins[number - 1], message) for _ in range(uses))
    return findings
