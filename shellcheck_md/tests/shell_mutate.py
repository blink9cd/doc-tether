"""Shell-script mutators for stressing ShellCheck: nesting, heredocs, quotes, token splices.

Not a test module (its name does not match ``test_*.py``), so discovery never loads it.
It is the caller-side half of a native stress campaign: ``native_stress`` mutates bytes
blindly (truncation, bit flips, tiling), which mostly yields text ShellCheck rejects at its
first token. These mutators keep the input shaped like shell and push it toward what a
shell parser finds hard: constructs nested thousands deep, a heredoc filling the size
budget, a quote or substitution opened and never closed, and token streams spliced out of
order. Each is shaped as a stress harness's per-format mutator, ``bytes -> bytes`` once
bound by ``campaign_mutators``, for a campaign that runs ShellCheck on what they produce.
They stay out of the tool's own code, which never mutates anything.

Every mutator is a pure function of ``(data, rng, limit)``: the same bytes, an rng in the
same state and the same limit give the same output, so a campaign replays byte for byte.
None raises on any input, and none returns more than ``limit`` bytes (nothing at all for a
limit of zero or less). ``campaign_mutators`` binds them into the ``bytes -> bytes`` form
``run_campaign`` takes, seeding each call's rng from the campaign seed, the mutator's name and
the input itself.
"""

from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Callable, Mapping

#: A mutator: the seed's bytes, an rng to draw from, and the most bytes it may return.
MutatorFn = Callable[[bytes, random.Random, int], bytes]

#: Opener and closer pairs that nest: each wraps the script once per level.
NESTERS: tuple[tuple[bytes, bytes], ...] = (
    (b"$(", b")"),
    (b"(", b")"),
    (b"{ ", b"\n}"),
    (b"if true; then\n", b"\nfi"),
    (b"for i in 1; do\n", b"\ndone"),
    (b"case x in x)\n", b"\n;; esac"),
    (b'"$(', b')"'),
    (b"$((", b"))"),
)

#: The deepest a nesting may go, however much room the limit leaves. ShellCheck's time grows
#: faster than linearly with depth (``$(`` measured 0.2 s at 100 levels, 1.0 s at 200 and
#: 7.1 s at 400), so a depth in the thousands only ever reads as a timeout, a known class
#: that would crowd out every other result. Extrapolated to this cap (``"$(`` measured 9.6 s at
#: 400), the worst run is about 20 s unguarded; a 2 KiB gate input reaches it too, since
#: ``"$(`` and ``)"`` cost four bytes a level.
MAX_DEPTH = 500

#: Lines a heredoc may hold: plain text, expansions, substitutions, and a tab for ``<<-``.
HEREDOC_LINES: tuple[bytes, ...] = (
    b"line $x",
    b"$(echo $y)",
    b"`date`",
    b"${a:-${b:-$c}}",
    b"\tindented",
    b"$((1 + 2))",
    b"'single' \"double\"",
)

#: Heredoc operators and delimiters, quoted and dash-stripped forms included.
HEREDOC_OPENERS: tuple[tuple[bytes, bytes], ...] = (
    (b"<<EOF", b"EOF"),
    (b"<<'END'", b"END"),
    (b'<<"DONE"', b"DONE"),
    (b"<<-EOF", b"\tEOF"),
)

#: What an unterminated-quote mutation inserts: an opener whose closer never comes.
QUOTE_OPENERS: tuple[bytes, ...] = (
    b'"',
    b"'",
    b"`",
    b"$(",
    b"${",
    b"$((",
    b'"$(',
    b"$'",
    b"<<",
)

#: Tokens a splice may insert: keywords, operators and openers a parser must pair up.
SPLICE_VOCABULARY: tuple[bytes, ...] = (
    b"if",
    b"then",
    b"fi",
    b"case",
    b"esac",
    b"do",
    b"done",
    b"{",
    b"}",
    b";;",
    b"&&",
    b"||",
    b"|",
    b"<<",
    b"$(",
    b")",
    b"`",
    b"function",
    b"[[",
    b"]]",
)

# A shell token as the splice sees it: a run of whitespace, of operators, or of anything
# else. Lossless, so joining the tokens rebuilds the input exactly before a splice.
_TOKEN_RE = re.compile(rb"\s+|[;&|()<>{}]+|[^\s;&|()<>{}]+")


def _clip(data: bytes, limit: int) -> bytes:
    """*data* cut to *limit* bytes; nothing for a limit of zero or less."""
    return data[: max(limit, 0)]


def deep_nesting(data: bytes, rng: random.Random, limit: int) -> bytes:
    """Wrap *data* in one nesting construct, as many levels deep as the limit allows.

    Half the time the closers are dropped, leaving every level open to the end of input.
    """
    opener, closer = rng.choice(NESTERS)
    room = max(limit - len(data), 0) // (len(opener) + len(closer))
    depth = rng.randint(1, max(1, min(room, MAX_DEPTH)))
    closers = closer * depth if rng.random() < 0.5 else b""
    return _clip(opener * depth + data + closers, limit)


def huge_heredoc(data: bytes, rng: random.Random, limit: int) -> bytes:
    """Append to *data* a heredoc whose body fills the rest of the limit.

    One time in four its terminating delimiter is left out, so it runs to the end of input.
    """
    operator, delimiter = rng.choice(HEREDOC_OPENERS)
    head = data + b"\ncat " + operator + b"\n"
    line = rng.choice(HEREDOC_LINES) + b"\n"
    count = max(limit - len(head) - len(delimiter) - 1, 0) // len(line)
    tail = b"" if rng.random() < 0.25 else delimiter + b"\n"
    return _clip(head + line * count + tail, limit)


def unterminated_quote(data: bytes, rng: random.Random, limit: int) -> bytes:
    """Insert into *data*, at a random offset, an opener that is never closed."""
    at = rng.randint(0, len(data))
    return _clip(data[:at] + rng.choice(QUOTE_OPENERS) + data[at:], limit)


def token_splice(data: bytes, rng: random.Random, limit: int) -> bytes:
    """Splice *data*'s shell tokens: duplicate, drop or swap one, or insert a keyword.

    An input with no tokens (empty) always gets a keyword inserted, so the output is never
    the empty input unchanged.
    """
    tokens = _TOKEN_RE.findall(data)
    operation = rng.randrange(4) if tokens else 3
    if operation == 0:
        at = rng.randrange(len(tokens))
        tokens.insert(at, tokens[at])
    elif operation == 1:
        del tokens[rng.randrange(len(tokens))]
    elif operation == 2:
        first, second = rng.randrange(len(tokens)), rng.randrange(len(tokens))
        tokens[first], tokens[second] = tokens[second], tokens[first]
    else:
        word = b" " + rng.choice(SPLICE_VOCABULARY) + b" "
        tokens.insert(rng.randint(0, len(tokens)), word)
    return _clip(b"".join(tokens), limit)


#: Every mutator, by the name a campaign record lists it under.
MUTATORS: Mapping[str, MutatorFn] = {
    "deep_nesting": deep_nesting,
    "huge_heredoc": huge_heredoc,
    "unterminated_quote": unterminated_quote,
    "token_splice": token_splice,
}


def _seeded_rng(rng_seed: int, name: str, data: bytes) -> random.Random:
    """An rng seeded by the campaign seed, the mutator's name and the input's digest."""
    material = f"{rng_seed}:{name}:".encode() + hashlib.sha256(data).digest()
    return random.Random(hashlib.sha256(material).digest())


def _bind(name: str, rng_seed: int, limit: int) -> Callable[[bytes], bytes]:
    """Mutator *name* as a ``bytes -> bytes`` function, pure in its input."""
    mutator = MUTATORS[name]
    return lambda data: mutator(data, _seeded_rng(rng_seed, name, data), limit)


def campaign_mutators(rng_seed: int, limit: int) -> dict[str, Callable[[bytes], bytes]]:
    """Every mutator in the form ``run_campaign(extra_mutators=...)`` takes.

    *limit* should be the campaign's ``max_input_bytes``: ``native_stress`` clips each
    mutation to it anyway, and building past it only spends memory.
    """
    return {name: _bind(name, rng_seed, limit) for name in MUTATORS}
