"""Which other modules add options to a CLI, through the calls that hand its parser on.

Private to ``cli_doc_consistency`` (in its private ``src/`` folder); see
``clidoc_model`` for why every module here carries the tool's prefix.

An entry point near its length cap keeps a subcommand's parser in a module of its own and
adds it with a call such as ``other.register(commands)``, sometimes through a registration
module that calls each command module in turn. Check B must read those modules' options
too, or the doc documenting the subcommand reads as describing options the CLI lacks.

What is followed is a *handle*: a name bound to a parser constructor (resolved through its
class as discovery resolves one), or to ``add_subparsers``, ``add_parser`` or a group. A
call that passes a handle to a module-level function, of this module or of an imported
one, is followed into that function, where the handle lands in the parameter it was passed
to and is a handle again. Each module entered counts, whole, as the entry point itself
does. A call that passes no handle is not followed, so a helper a tool merely uses never
lends the doc its options.

Every limit degrades to the reading before this follow existed, never to an error: a
module the loader cannot find, a dotted or relative import, a callee that is not a
module-level function, a handle passed past the named parameters. The walk is bounded by
:data:`MAX_FOLLOW_HOPS` calls and cut where a function is re-entered with the same
handles by a path no shorter, which ends a cycle at its first revisit.

Entry point assumptions
-----------------------
Pure functions over ``ModuleFacts``: no filesystem, no subprocesses, no streams. Finding an
imported module is the caller's, passed in as a loader, as for the class resolver. Importing
this module on its own needs no import order.
"""

from __future__ import annotations

import ast

from clidoc_astcli import ModuleFacts, ModuleLoader, resolves_to_parser
from clidoc_calls import CallSite, FunctionFacts, HANDLE_METHODS

#: How many calls one handle may be followed through. A real chain is two or three (the
#: entry point, a registration module, a command module); the cap bounds a pathological one.
MAX_FOLLOW_HOPS = 8

#: Total function-entry steps allowed across one follow walk, bounding combinatorial
#: call graphs against exponential CPU blowup.
MAX_FOLLOW_STEPS = 256

#: A function entered with a set of handle parameters: the module's key, its name, them.
_Entry = tuple[str, str, frozenset[str]]


class _Walk:
    """One follow from an entry module: what was entered, at what depth, and what counts."""

    def __init__(self, load: ModuleLoader) -> None:
        self._load = load
        self._depth: dict[_Entry, int] = {}
        self._steps = 0
        self.reached: dict[str, ModuleFacts] = {}

    def enter(
        self, facts: ModuleFacts, name: str, received: frozenset[str], hops: int
    ) -> None:
        """Follow function *name* of *facts*, its *received* parameters holding handles.

        Re-entering with the same handles is refused unless by a shorter path, which can
        still reach past the cap where the longer one stopped; a cycle is never shorter.
        Stops once :data:`MAX_FOLLOW_STEPS` entries have been explored.
        """
        if self._steps >= MAX_FOLLOW_STEPS:
            return
        entry = (facts.key, name, received)
        if self._depth.get(entry, MAX_FOLLOW_HOPS + 1) <= hops:
            return
        self._steps += 1
        self._depth[entry] = hops
        self.reached[facts.key] = facts
        function = facts.functions[name]
        handles = received | self._built_handles(facts, function)
        if hops >= MAX_FOLLOW_HOPS:
            return
        for site in function.calls:
            self._follow_call(facts, site, handles, hops)

    def _built_handles(
        self, facts: ModuleFacts, function: FunctionFacts
    ) -> frozenset[str]:
        """The names *function* binds to a parser, a subparsers action, or a group."""
        return frozenset(
            name
            for name, callee in function.built
            if (isinstance(callee, ast.Attribute) and callee.attr in HANDLE_METHODS)
            or resolves_to_parser(callee, facts, self._load)
        )

    def _follow_call(
        self, facts: ModuleFacts, site: CallSite, handles: frozenset[str], hops: int
    ) -> None:
        """Enter the function *site* calls, when it hands on a handle to a parameter."""
        passed = {*site.positional, *(name for _kw, name in site.keywords)}
        if not handles.intersection(passed):
            return  # checked before the callee is resolved, which may read a file
        target = self._function_target(site.callee, facts)
        if target is None:
            return
        owner, name = target
        landed = _landing(site, owner.functions[name], handles)
        if landed:
            self.enter(owner, name, landed, hops + 1)

    def _function_target(
        self, callee: ast.expr, facts: ModuleFacts
    ) -> tuple[ModuleFacts, str] | None:
        """The module and module-level function *callee* names, or None if neither is known.

        A bare name is this module's function first, else a ``from module import name``;
        ``module.name`` needs ``import module``. Anything else is not followed.
        """
        if isinstance(callee, ast.Name):
            if callee.id in facts.functions:
                return facts, callee.id
            bound = facts.bindings.get(callee.id)
            if bound is None or bound[1] is None:
                return None
            module, name = bound[0], bound[1]
        elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
            bound = facts.bindings.get(callee.value.id)
            if bound is None or bound[1] is not None:
                return None
            module, name = bound[0], callee.attr
        else:
            return None
        loaded = self._load(facts, module)
        if loaded is None or name not in loaded.functions:
            return None
        return loaded, name


def _landing(
    site: CallSite, target: FunctionFacts, handles: frozenset[str]
) -> frozenset[str]:
    """The parameters of *target* that a handle passed at *site* lands in.

    A positional handle past the named parameters (into ``*args``) and a keyword the
    function does not name land nowhere, so they are not followed.
    """
    landed = {
        target.positional[index]
        for index, name in enumerate(site.positional)
        if name in handles and index < len(target.positional)
    }
    landed.update(
        keyword
        for keyword, name in site.keywords
        if name in handles and keyword in target.by_keyword
    )
    return frozenset(landed)


def followed_modules(entry: ModuleFacts, load: ModuleLoader) -> tuple[ModuleFacts, ...]:
    """Every module other than *entry* that a handle from *entry* is followed into.

    Each of *entry*'s module-level functions is a starting point, holding only the
    handles it builds itself; the order is the order the modules were first entered.
    """
    walk = _Walk(load)
    for name in entry.functions:
        walk.enter(entry, name, frozenset(), hops=0)
    return tuple(facts for key, facts in walk.reached.items() if key != entry.key)
