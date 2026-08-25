"""One polled snapshot of a plan run -- the PR-unit dependency graph (from
the plan document, static for the life of a run) joined with each unit's
current ledger (from `.reasona/log/dev/<plan>/pr-*/ledger.json`, live).

This is the same pair of sources `console.py`'s progress lines are drawn
from, reassembled here into one JSON-able snapshot instead of a scrolling
log -- `dashboard_server.py` serves it, `dashboard/index.html` polls it.
"""

from __future__ import annotations

from pathlib import Path

from reasona import ledger
from reasona.orchestrate import UnitPlan, resolve_plan_units

#: Statuses a unit ledger's own `status` field never carries -- assigned
#: here for a unit whose ledger.json does not exist yet (never dispatched
#: this run) or exists with no `status` key (dispatched, still running).
NOT_STARTED = "pending"
RUNNING = "running"


def _escalation_count(progress: dict) -> int:
    """`RecurrenceTracker.to_dict()`'s `escalated` key has carried three
    shapes across this project's history (see `cycle_gate.RecurrenceTracker.
    from_dict()`) -- normalized the same way here so the dashboard never
    shows a raw `True`/`["k1"]` where a viewer expects a count."""
    raw = (progress.get("recurrence") or {}).get("escalated", 0)
    if isinstance(raw, bool):
        return 1 if raw else 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, list):
        return 1 if raw else 0
    return 0


def _levels(units: list[UnitPlan]) -> dict[str, int]:
    """Longest-path level per unit index, purely for graph layout -- a
    dependency naming an index outside this plan (`order_units()`'s own
    allowance for a cross-plan dependency) contributes no level of its
    own. A cycle (which `check_plan()` on the plan-authoring side already
    refuses to let a plan carry) is drawn flat here rather than recursed
    into -- this module reports what a run looks like, it does not
    re-validate the plan.
    """
    by_index = {u.index: u for u in units}
    memo: dict[str, int] = {}

    def level(idx: str, seen: frozenset[str]) -> int:
        if idx in memo:
            return memo[idx]
        if idx in seen:
            return 0
        unit = by_index.get(idx)
        deps = [d for d in (unit.unit.depends_on if unit else []) if d in by_index]
        value = 0 if not deps else 1 + max(level(d, seen | {idx}) for d in deps)
        memo[idx] = value
        return value

    return {u.index: level(u.index, frozenset()) for u in units}


def collect_state(workdir: str | Path, plan_name: str, plan_text: str) -> dict:
    """`{"plan_name": ..., "units": [...]}` -- one node per PR unit, its
    declared dependencies (filtered to indices this plan actually has),
    its layout level, and its current ledger snapshot. Never raises on a
    missing/corrupt unit ledger -- `ledger.read_unit()` already treats
    that as "nothing recorded yet", the correct reading for a unit this
    run has not reached.
    """
    workdir = Path(workdir)
    units = resolve_plan_units(plan_text, workdir)
    by_index = {u.index: u for u in units}
    levels = _levels(units)

    nodes = []
    for u in units:
        data = ledger.read_unit(workdir, plan_name, u.stage_name)
        progress = data.get("progress") or {}
        dev_done = data.get("dev") == "done"
        status = data.get("status") or (RUNNING if (dev_done or progress) else NOT_STARTED)
        nodes.append({
            "index": u.index,
            "stage_name": u.stage_name,
            "title": u.title,
            "depends_on": [d for d in u.unit.depends_on if d in by_index],
            "level": levels[u.index],
            "status": status,
            "dev_done": dev_done,
            "reason": data.get("reason", ""),
            "phase": progress.get("phase", ""),
            "review_cycle": progress.get("review_cycle", 0),
            "scan_cycle": progress.get("scan_cycle", 0),
            "escalation": _escalation_count(progress),
            "pr_url": data.get("pr_url"),
            "issue_number": data.get("issue_number"),
        })
    return {"plan_name": plan_name, "units": nodes}
