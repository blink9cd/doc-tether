"""What each module-level function hands on to the calls it makes, read out of its AST.

Private to ``cli_doc_consistency`` (in its private ``src/`` folder); see
``clidoc_model`` for why every module here carries the tool's prefix.

A CLI near its length cap adds a subcommand from another module, through a call such as
``other.register(commands)``. Following that call (``clidoc_follow``) needs three facts
per function, and this module reads them and nothing else: the parameters a value can
land in, the names bound to a call's result (a parser, a subparsers action or a group,
once the walk has judged the call), and each call that passes a bare name on. Reading is
split from walking for the reason ``clidoc_astcli`` keeps facts rather than trees: these
facts are cached for every module a discovery walk reads, so they stay small, and the
walk needs no tree to run.

Only module-level ``def`` functions are read. A method needs its class's binding of
``self``, and an ``async def`` builds no parser in any CLI here, so following either
would add a branch no tool takes.

Entry point assumptions
-----------------------
Pure functions over an ``ast`` tree: no filesystem, no subprocesses, no streams, no
sibling modules. Importing this module on its own needs no import order.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

#: The argparse methods whose result options are added to: a subparsers action (whose
#: ``add_parser`` gives a parser), a parser, and the two kinds of group.
HANDLE_METHODS = frozenset(
    {
        "add_subparsers",
        "add_parser",
        "add_argument_group",
        "add_mutually_exclusive_group",
    }
)


@dataclass(frozen=True)
class CallSite:
    """One call that passes at least one bare name on, as the follow needs to read it.

    *positional* holds each positional argument's name, None where it is not a bare name
    (a literal, a starred list, an expression); *keywords* pairs each keyword with the
    bare name passed to it.
    """

    callee: ast.expr
    positional: tuple[str | None, ...]
    keywords: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class FunctionFacts:
    """A module-level function's parameters, its call-bound names, and its call sites.

    *positional* is the parameters a positional argument fills, in order; *by_keyword*
    the ones a keyword argument may name. *built* pairs each name assigned a call's
    result with that call's target, for the walk to judge.
    """

    positional: tuple[str, ...]
    by_keyword: frozenset[str]
    built: tuple[tuple[str, ast.expr], ...]
    calls: tuple[CallSite, ...]


def function_facts(tree: ast.Module) -> dict[str, FunctionFacts]:
    """Each module-level ``def`` function in *tree*, by name, as :class:`FunctionFacts`."""
    return {
        node.name: _read_function(node)
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }


def _read_function(node: ast.FunctionDef) -> FunctionFacts:
    """The facts of one function, nested statements included."""
    args = node.args
    built: list[tuple[str, ast.expr]] = []
    calls: list[CallSite] = []
    for sub in ast.walk(node):
        bound = _bound_call(sub)
        if bound is not None:
            built.append(bound)
        if isinstance(sub, ast.Call):
            site = _call_site(sub)
            if site is not None:
                calls.append(site)
    return FunctionFacts(
        positional=tuple(a.arg for a in (*args.posonlyargs, *args.args)),
        by_keyword=frozenset(a.arg for a in (*args.args, *args.kwonlyargs)),
        built=tuple(built),
        calls=tuple(calls),
    )


def _bound_call(node: ast.AST) -> tuple[str, ast.expr] | None:
    """``(name, call target)`` for ``name = call(...)`` or ``name: T = call(...)``.

    A tuple target or several targets bind no single name to the call's result, so they
    are left out rather than guessed at.
    """
    value: ast.expr | None
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target, value = node.targets[0], node.value
    elif isinstance(node, ast.AnnAssign):
        target, value = node.target, node.value
    else:
        return None
    if isinstance(target, ast.Name) and isinstance(value, ast.Call):
        return target.id, value.func
    return None


def _call_site(call: ast.Call) -> CallSite | None:
    """*call* as a :class:`CallSite`, or None when it passes no bare name on."""
    positional = tuple(a.id if isinstance(a, ast.Name) else None for a in call.args)
    keywords = tuple(
        (kw.arg, kw.value.id)
        for kw in call.keywords
        if kw.arg is not None and isinstance(kw.value, ast.Name)
    )
    if not keywords and all(name is None for name in positional):
        return None
    return CallSite(callee=call.func, positional=positional, keywords=keywords)
