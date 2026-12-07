"""The one deterministic Hypothesis profile every ``@given`` suite beside it runs under.

Not a test module (its name does not match ``test_*.py``), so discovery never loads it.
Importing it registers and loads the ``deterministic`` Hypothesis profile. Every suite
holding a property imports it before its first ``@given``, for the side effect alone: each
suite must still import and run alone, so no suite may rely on another having loaded it
first.

A profile rather than an ``@settings`` decorator lets an external explorer apply its own
settings object to each property, since Hypothesis refuses a second ``@settings`` on a
function that already carries one. ``derandomize`` fixes the example sequence so runs are
reproducible; ``deadline=None`` and the ``too_slow`` suppression keep a loaded machine's
timing from failing a property that holds.
"""

from __future__ import annotations

from hypothesis import HealthCheck, settings

#: The profile name for deterministic property-test runs.
PROFILE = "deterministic"

#: Examples per property: Hypothesis's own default, enough to reach the generators' nested
#: and oversized arms while every property here stays pure and fast.
EXAMPLES = 100

settings.register_profile(
    PROFILE,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    max_examples=EXAMPLES,
)
settings.load_profile(PROFILE)
