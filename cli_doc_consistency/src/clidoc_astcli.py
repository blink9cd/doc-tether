"""The argparse surface of a CLI, read out of its AST and never executed.

Private to ``cli_doc_consistency`` (it lives in that folder's ``src/``); see
``clidoc_model`` for why every module here carries the tool's prefix.

One concern, stated once: given a parsed module, what does its ``argparse`` surface look
like? That covers whether the module is a CLI at all, the ``add_argument`` calls it makes,
the literal defaults and ``help=`` text it passes, and the exit codes ``main`` returns.
The checks that *judge* those facts live elsewhere; this module only reports them.

It is not the only AST reader, and the boundary is worth naming because the docstrings
either side of it read true alone. ``clidoc_floor`` walks the same tree for the module
docstring, the parser epilog and the imports, and ``clidoc_astchecks`` re-walks the
``add_argument`` calls to judge them. What lands here is the reading that more than one
check needs; a walk with a single consumer settles into that consumer.

Reading rather than executing is the whole design. A gate that imported the tool under
test would run its module-level code, and a tool whose parser is built inside ``main``
would need that call made. So every fact here is derived statically, and anything that
cannot be proven from a literal is skipped rather than guessed. That is why a
non-literal first argument is not reported as positional, and a computed default is not
compared against the doc. The same holds for which class a parser is built from: a class
is followed to its bases, through an import where the caller can find the module, and a
class that cannot be followed falls back to the name rule rather than being guessed at.

Entry point assumptions
-----------------------
Pure functions over an ``ast`` tree: no filesystem, no subprocesses, no streams, no
sibling libraries. Finding an imported module is the caller's, passed in as a loader.
Importing this module on its own needs no import order.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from clidoc_calls import FunctionFacts, function_facts
from clidoc_model import OptionInfo


# ---------------------------------------------------------------------------
# AST helpers.
# ---------------------------------------------------------------------------
#: What a parser constructor's name ends with: ``argparse.ArgumentParser`` itself, or a
#: subclass named for it such as ``stdio_utf8.EscapingArgumentParser``, which the stdio
#: library tells every tool to adopt. An exact match would drop each adopting tool from
#: this gate without a word.
_PARSER_NAME_SUFFIX = "ArgumentParser"


def names_argument_parser(func: ast.expr) -> bool:
    """True when a call's *func* names an argparse parser class, by attribute or bare name.

    Covers ``argparse.ArgumentParser(``, a bare ``ArgumentParser(`` (the
    ``from argparse import ArgumentParser`` style), and a subclass named for it.
    """
    if isinstance(func, ast.Attribute):
        return func.attr.endswith(_PARSER_NAME_SUFFIX)
    return isinstance(func, ast.Name) and func.id.endswith(_PARSER_NAME_SUFFIX)


#: Whether a call's *func* builds an argparse parser. The name rule above is the default;
#: discovery passes one that also follows a class to its bases (``clidoc_targets``).
ParserPredicate = Callable[[ast.expr], bool]


def is_cli_module(
    tree: ast.Module, is_parser: ParserPredicate = names_argument_parser
) -> bool:
    """True when *tree* constructs an argparse parser (our CLI signal), per *is_parser*."""
    return any(
        isinstance(node, ast.Call) and is_parser(node.func) for node in ast.walk(tree)
    )


# ---------------------------------------------------------------------------
# Resolving a parser class by what it derives from, not by its name.
# ---------------------------------------------------------------------------
#: How many classes one constructor may be followed through before the answer is "no".
#: A real parser sits one or two classes from argparse; the cap bounds a pathological
#: chain. A cycle is cut sooner, at its first revisit, by the classes already on the path
#: being followed (each branch carries its own, so one branch never refuses another).
MAX_CLASS_HOPS = 4

#: Total recursive steps allowed across one ``resolves_to_parser`` call, bounding
#: wide or diamond class graphs against exponential CPU blowup.
MAX_RESOLVE_STEPS = 256

#: What a local name is bound to by an import: ``(module, attribute)``, where the attribute
#: is None for ``import module`` itself.
Binding = tuple[str, str | None]


@dataclass(frozen=True)
class ModuleFacts:
    """What the resolver reads from one module: its identity, classes, and imports.

    *key* names the module for the visited path and for the loader, which is the only
    party that knows what it means (``clidoc_targets`` uses the file's path). *callees*
    are the calls a parser predicate can name (:func:`call_targets`), so whether the
    module builds a parser can be asked of these facts once its tree is gone. *functions*
    are what ``clidoc_follow`` reads to follow a parser handed on to another module.
    """

    key: str
    classes: dict[str, tuple[ast.expr, ...]]
    bindings: dict[str, Binding]
    callees: tuple[ast.expr, ...] = ()
    functions: dict[str, FunctionFacts] = field(default_factory=dict)


#: Find the module an import names, as seen from the importing module; None when it
#: cannot be found or read. Injected, so this module never touches the filesystem.
ModuleLoader = Callable[[ModuleFacts, str], ModuleFacts | None]


def import_bindings(tree: ast.Module) -> dict[str, Binding]:
    """Each module-level import's local name, mapped to the module and attribute it binds.

    ``import a.b`` binds ``a`` to module ``a``, as Python does. A relative import is left
    out: which file it names depends on a package the walk does not model. So is an import
    inside a function, which binds nothing at module scope.
    """
    bindings: dict[str, Binding] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is not None:
                    bindings[alias.asname] = (alias.name, None)
                else:
                    top = alias.name.split(".")[0]
                    bindings[top] = (top, None)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                bindings[alias.asname or alias.name] = (node.module, alias.name)
    return bindings


def class_bases(tree: ast.Module) -> dict[str, tuple[ast.expr, ...]]:
    """Each module-level class's name, mapped to its deduplicated base expressions."""
    result: dict[str, tuple[ast.expr, ...]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            seen: dict[str, ast.expr] = {}
            for base in node.bases:
                seen.setdefault(ast.dump(base), base)
            result[node.name] = tuple(seen.values())
    return result


def call_targets(tree: ast.Module) -> tuple[ast.expr, ...]:
    """Each distinct call target in *tree* that could name a class, first one first.

    A bare name and a dotted name are kept; a call result or a subscript names no class,
    so no predicate here can accept it. An attribute of anything but a name is judged by
    its attribute alone, so one of each attribute name is enough.
    """
    kept: dict[tuple[str, str | None], ast.expr] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            kept.setdefault((func.id, None), func)
        elif isinstance(func, ast.Attribute):
            owner = func.value.id if isinstance(func.value, ast.Name) else ""
            kept.setdefault((func.attr, owner), func)
    return tuple(kept.values())


def module_facts(key: str, tree: ast.Module) -> ModuleFacts:
    """The resolver's view of *tree*, filed under *key*; it keeps no reference to *tree*."""
    return ModuleFacts(
        key=key,
        classes=class_bases(tree),
        bindings=import_bindings(tree),
        callees=call_targets(tree),
        functions=function_facts(tree),
    )


def builds_a_parser(facts: ModuleFacts, is_parser: ParserPredicate) -> bool:
    """:func:`is_cli_module` asked of a module's facts rather than its tree."""
    return any(is_parser(func) for func in facts.callees)


def resolves_to_parser(func: ast.expr, facts: ModuleFacts, load: ModuleLoader) -> bool:
    """True when *func*, read in the module *facts* describes, builds an argparse parser.

    It passes by the name rule, by naming an imported ``*ArgumentParser`` under an alias,
    or by naming a class one of whose bases passes in turn, within :data:`MAX_CLASS_HOPS`
    classes and :data:`MAX_RESOLVE_STEPS` total steps. Anything the resolver cannot follow
    (an unknown name, a module *load* cannot find, an attribute chain) is simply not a
    parser, never an error.
    """
    return _resolves(
        func,
        facts,
        load,
        hops=0,
        path=frozenset(),
        failed_hops={},
        budget=[MAX_RESOLVE_STEPS],
    )


def _resolves(
    expr: ast.expr,
    facts: ModuleFacts,
    load: ModuleLoader,
    *,
    hops: int,
    path: frozenset[tuple[str, str]],
    failed_hops: dict[tuple[str, str], int],
    budget: list[int],
) -> bool:
    """One step of :func:`resolves_to_parser`: *expr* itself, then each base of its class.

    *path* is the classes between the constructor and *expr*. *failed_hops* memoizes the
    shallowest depth at which a class was proven not to reach a parser, so a diamond DAG
    never re-explores a negative class at equal or greater depth while still allowing a
    shorter branch to retry it. *budget* bounds total calls across the graph.
    """
    if budget[0] <= 0:
        return False
    budget[0] -= 1
    if names_argument_parser(expr) or _aliases_a_parser(expr, facts):
        return True
    if hops >= MAX_CLASS_HOPS:
        return False
    target = _class_target(expr, facts, load)
    if target is None:
        return False
    owner, name = target
    cid = (owner.key, name)
    if cid in path or failed_hops.get(cid, MAX_CLASS_HOPS + 1) <= hops:
        return False  # cycle on current path, or already proven negative at <= hops
    onward = path | {cid}
    for base in owner.classes.get(name, ()):
        if _resolves(
            base,
            owner,
            load,
            hops=hops + 1,
            path=onward,
            failed_hops=failed_hops,
            budget=budget,
        ):
            return True
    failed_hops[cid] = hops
    return False


def _aliases_a_parser(expr: ast.expr, facts: ModuleFacts) -> bool:
    """True when *expr* is a local name imported from a ``*ArgumentParser`` under an alias."""
    if not isinstance(expr, ast.Name):
        return False
    bound = facts.bindings.get(expr.id)
    return bound is not None and (bound[1] or "").endswith(_PARSER_NAME_SUFFIX)


def _class_target(
    expr: ast.expr, facts: ModuleFacts, load: ModuleLoader
) -> tuple[ModuleFacts, str] | None:
    """The module and class name *expr* refers to, or None when it cannot be followed.

    A bare name is a class of this module first (a local definition shadows an import),
    else a ``from module import Class``; ``module.Class`` needs ``import module``.
    """
    if isinstance(expr, ast.Name):
        if expr.id in facts.classes:
            return facts, expr.id
        bound = facts.bindings.get(expr.id)
        if bound is None or bound[1] is None:
            return None
        module, name = bound[0], bound[1]
    elif isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        bound = facts.bindings.get(expr.value.id)
        if bound is None or bound[1] is not None:
            return None
        module, name = bound[0], expr.attr
    else:
        return None
    loaded = load(facts, module)
    return None if loaded is None else (loaded, name)


def _iter_add_argument_calls(tree: ast.Module) -> Iterator[ast.Call]:
    """Yield every ``<parser>.add_argument(...)`` call node in *tree*."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
        ):
            yield node


def _is_true_constant(node: ast.expr | None) -> bool:
    """True when *node* is the literal ``True`` (for ``required=True``)."""
    return isinstance(node, ast.Constant) and node.value is True


def _is_suppress(node: ast.expr | None) -> bool:
    """True when *node* is ``argparse.SUPPRESS`` / ``SUPPRESS`` (a hidden option)."""
    if isinstance(node, ast.Attribute):
        return node.attr == "SUPPRESS"
    return isinstance(node, ast.Name) and node.id == "SUPPRESS"


def _literal_value(node: ast.expr) -> tuple[bool, object]:
    """Return ``(is_literal, value)`` for a ``default=`` node we can read statically.

    Constants and all-constant lists are literals; anything else (a name, call,
    or f-string) is dynamic and returns ``(False, None)``.
    """
    if isinstance(node, ast.Constant):
        return True, node.value
    if isinstance(node, ast.List) and all(
        isinstance(e, ast.Constant) for e in node.elts
    ):
        return True, [e.value for e in node.elts if isinstance(e, ast.Constant)]
    return False, None


def _action_string(keywords: dict[str, ast.expr]) -> str | None:
    """The ``action=`` string literal, or None when absent / non-literal."""
    node = keywords.get("action")
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


# The action argparse adds a "--no-<name>" string for, beside the option's own.
_NEGATABLE_ACTION = "BooleanOptionalAction"


def _is_negatable(node: ast.expr | None) -> bool:
    """True when ``action=`` names ``argparse.BooleanOptionalAction`` (or the bare name)."""
    if isinstance(node, ast.Attribute):
        return node.attr == _NEGATABLE_ACTION
    return isinstance(node, ast.Name) and node.id == _NEGATABLE_ACTION


def _long_aliases(longs: list[str], action: ast.expr | None) -> tuple[str, ...]:
    """Every long string an option answers to: its own, then ``--no-`` ones if negatable."""
    negated = [f"--no-{s[2:]}" for s in longs] if _is_negatable(action) else []
    return (*longs, *negated)


def cli_options_from_ast(tree: ast.Module) -> list[OptionInfo]:
    """Distill every long-option ``add_argument`` into an :class:`OptionInfo`.

    Positional and short-only arguments are skipped (Check B targets named long
    options); the auto-added ``--help`` is skipped too.
    """
    options: list[OptionInfo] = []
    for call in _iter_add_argument_calls(tree):
        strings = [
            a.value
            for a in call.args
            if isinstance(a, ast.Constant) and isinstance(a.value, str)
        ]
        longs = [s for s in strings if s.startswith("--")]
        if not longs or longs[0] == "--help":
            continue
        keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        action = _action_string(keywords)
        has_lit, lit = (
            _literal_value(keywords["default"])
            if "default" in keywords
            else (False, None)
        )
        options.append(
            OptionInfo(
                name=longs[0],
                required=_is_true_constant(keywords.get("required")),
                is_flag=action in ("store_true", "store_false"),
                has_literal_default=has_lit,
                literal_default=lit,
                hidden=_is_suppress(keywords.get("help")),
                lineno=call.lineno,
                aliases=_long_aliases(longs, keywords.get("action")),
            )
        )
    return options


def _literal_group_title(call: ast.Call) -> str | None:
    """The title of an ``add_argument_group`` call when it is a string literal, else None.

    The title is the first positional argument or the ``title=`` keyword; a name, an
    f-string or any other expression cannot be known without running the code.
    """
    node = call.args[0] if call.args else None
    for keyword in call.keywords:
        if keyword.arg == "title":
            node = keyword.value
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def argument_group_titles(tree: ast.Module) -> set[str]:
    """Every literal argument-group title in *tree*, as written.

    argparse prints a custom group's options under ``<title>:``, so Check B needs these
    to read a pasted ``--help`` block's custom sections. Non-literal titles are skipped.
    """
    titles: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument_group"
        ):
            title = _literal_group_title(node)
            if title is not None:
                titles.add(title)
    return titles


def help_literal_text(node: ast.expr | None) -> str | None:
    """Return the literal text of a ``help=`` value, or None when non-literal.

    A plain string constant returns its value; an f-string returns the
    concatenation of its *literal* parts (the ``{...}`` substitutions are dropped,
    since Check A reasons about the literal text a human typed). A bare name, a
    call, or a concatenation expression returns None (skipped, not guessed).
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value
            for v in node.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    return None


def _is_sys_exit(func: ast.expr) -> bool:
    """True when *func* is ``sys.exit`` (an exit-code source we can read)."""
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "exit"
        and isinstance(func.value, ast.Name)
        and func.value.id == "sys"
    )


def _int_constants(node: ast.AST) -> set[int]:
    """Every non-bool integer constant in return-value position within *node*.

    Inspects direct integer constants and ``IfExp`` ``body``/``orelse`` branches only, so
    integers inside conditions, subscripts, or call arguments are not mistaken for exit
    codes.
    """
    if isinstance(node, ast.Constant):
        if isinstance(node.value, int) and not isinstance(node.value, bool):
            return {node.value}
        return set()
    if isinstance(node, ast.IfExp):
        return _int_constants(node.body) | _int_constants(node.orelse)
    return set()


def _iter_shallow_returns(node: ast.AST) -> Iterator[ast.Return]:
    """Yield every ``return`` directly owned by *node*, skipping nested defs and classes."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(child, ast.Return):
            yield child
        else:
            yield from _iter_shallow_returns(child)


def ast_exit_codes(tree: ast.Module) -> set[int]:
    """The integer exit codes ``main`` returns plus any ``sys.exit(<int>)`` literal."""
    codes: set[int] = set()
    main = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "main"
        ),
        None,
    )
    if main is not None:
        for ret in _iter_shallow_returns(main):
            if ret.value is not None:
                codes |= _int_constants(ret.value)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_sys_exit(node.func):
            for arg in node.args:
                codes |= _int_constants(arg)
    return codes
