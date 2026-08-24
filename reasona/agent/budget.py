"""Explicit per-effort turn budgets.

the former framework never let a role declare a turn budget directly. What actually
computed one, absent an override, was the claude adapter's own formula
(`legacy_dispatch.py`'s own module docstring):

    max_turns = effort_base_turns[effort] * scope_multipliers[scope]

    effort:  max=100  high=50  medium=30  normal=25  low=15
    scope:   small=1.0  medium=1.5  large=2.0        (default 1.5)

"how much work is this role allowed to do" was split across two settings
that had to be combined correctly to mean anything -- and the split failed
live, twice: an `effort: low` review step with no `scope` resolved to
15 x 1.0 = 15 (or, at the framework default of 1.5, 22-23), well under what
a review that enumerates a checklist, greps a diff, and only then writes its
report needs to finish -- the dispatch died at 23 turns having analyzed
everything and written nothing. The fix in place before this module existed
was every dispatch declaring `scope: large` (2.0) specifically to reach a
workable number, which is a real setting used only to cancel out a default
this project never wanted.

This module removes the multiplication. Every value below is
`effort_base_turns[effort] * 2.0` -- `scope: large`'s own multiplier -- so
adopting explicit budgets changes zero currently-effective values; it only
makes the number a role gets a single declared fact instead of two settings
whose product had to be checked by hand.
"""
from __future__ import annotations

TURN_BUDGET: dict[str, int] = {
    "low": 30,
    "normal": 50,
    "medium": 60,
    "high": 100,
    "max": 200,
}

#: Used for an effort string this table does not recognize -- an operator
#: typo in `.reasona/reasona.yaml` should get a usable, middling budget, not
#: a crash or a silent zero.
DEFAULT_TURN_BUDGET = TURN_BUDGET["normal"]


def turn_budget(effort: str) -> int:
    """Declared turn budget for `effort`."""
    return TURN_BUDGET.get(effort, DEFAULT_TURN_BUDGET)
