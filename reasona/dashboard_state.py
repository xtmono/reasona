"""Polled snapshots for `reasona dashboard`, one function per mode:

- `collect_state()` (run-plan mode) -- the PR-unit dependency graph (from
  the plan document, static for the life of a run) joined with each
  unit's current ledger (from `.reasona/log/dev/<plan>/pr-*/ledger.json`,
  live).
- `collect_refine_plan_state()` (refine-plan mode) -- the single dev<->review
  convergence loop's `state.json` (from `.reasona/log/plan/<plan>/`, the
  same root `reasona.plan.orchestrate.paths_for()` writes) joined
  with a `cycles.jsonl` tail, since a plan document has no PR units to
  graph -- one run IS one node, moving through cycles instead.

These are the same sources `console.py`'s progress lines (run-plan) and
`plan.report`'s own output (refine-plan) are drawn from, reassembled here
into JSON-able snapshots instead of a scrolling log or a one-shot report
-- `dashboard_server.py` serves them, `dashboard/index.html` polls them.
"""

from __future__ import annotations

import json
from pathlib import Path

from reasona import cycles_log, ledger
from reasona.orchestrate import UnitPlan, resolve_plan_units
from reasona.plan import parse_plan
from reasona.plan import state as plan_state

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


def _last_event_ts_by_stage(workdir: Path, plan_name: str) -> dict[str, float]:
    """Each unit's most recent `cycles.jsonl` record time, keyed by
    `stage_name` -- every `record_*()` row in `cycles_log.py` carries both
    fields, and `workdir` here is the same top-level repo every one of
    those calls is required to log against (`record_dispatch()`'s own
    `log_workdir` docstring), never a per-unit worktree. A unit with no
    record yet (not dispatched this run) is simply absent from the
    returned dict, same tolerance `ledger.read_unit()` already applies to
    a missing ledger.

    Filtered to `plan_name` -- a GitHub issue: `cycles.jsonl` is a
    repository-wide, kept-forever log, and most plans in this repo use the
    same generic per-unit stage names (`pr-1`, `pr-2`, ...), so an
    unfiltered per-`stage_name` max collides with every earlier,
    already-shipped plan's own `pr-1`. A record written before `plan_name`
    existed on this row (a GitHub issue's own fix) carries `None` there,
    which never equals a real `plan_name` and so is correctly excluded --
    exactly the stale cross-plan rows this filter exists to drop.
    """
    latest: dict[str, float] = {}
    for record in cycles_log.read_records(workdir):
        if record.get("plan_name") != plan_name:
            continue
        stage_name = record.get("stage_name")
        ts = record.get("ts")
        if not stage_name or not isinstance(ts, (int, float)):
            continue
        if ts > latest.get(stage_name, 0):
            latest[stage_name] = ts
    return latest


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
    last_event_ts = _last_event_ts_by_stage(workdir, plan_name)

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
            "last_event_ts": last_event_ts.get(u.stage_name),
        })
    return {"mode": "run-plan", "plan_name": plan_name, "units": nodes}


def _refine_plan_rundir(workdir: Path, plan_name: str) -> Path:
    """Mirrors `reasona.plan.orchestrate.paths_for()`'s own
    `rundir` -- reimplemented here rather than called, since `paths_for()`
    needs a real `plan_file` (it shells out to `git rev-parse
    --show-toplevel` from the file's own directory) that this dashboard
    view never has; `--workdir` plus `plan_name` is everything the layout
    itself actually depends on.
    """
    return Path(workdir) / ".reasona" / "log" / "plan" / plan_name


def _read_cycles(cycles_path: Path, limit: int = 50) -> list[dict]:
    """The most recent `limit` well-formed lines of `cycles.jsonl` -- a
    malformed line (a truncated write mid-crash) is skipped, never raised,
    matching `finding_key.audit_cycles()`'s own tolerance for this file."""
    if not cycles_path.is_file():
        return []
    records = []
    for line in cycles_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records[-limit:]


def _read_run_meta(rundir: Path) -> dict:
    """`orchestrate._write_run_meta()`'s own file -- this process's
    pid/started_at/paths, refreshed every `run()` invocation. Missing or
    corrupt is "no meta yet" (a run that has not reached `setup()`), same
    tolerance as `plan_state.load()`."""
    path = rundir / "run_meta.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _pr_units(plan_file: str) -> list[dict]:
    """Best-effort PR table (index/title/type/depends_on/files/acceptance
    counts) parsed straight off the ACTIVE draft (`run_meta["plan_file"]`,
    inside the run worktree once one exists) -- empty before the
    consolidation pass has produced a `pr_units:` manifest, which
    `parse_plan.parse()` reports as `has_manifest: False` rather than
    raising."""
    if not plan_file or not Path(plan_file).is_file():
        return []
    try:
        parsed = parse_plan.parse(plan_file)
    except (OSError, ValueError):
        return []
    if not parsed.get("has_manifest"):
        return []
    return [
        {
            "pr_index": u.get("pr_index"),
            "pr_title": u.get("pr_title"),
            "pr_type": u.get("pr_type"),
            "pr_depends_on": u.get("pr_depends_on") or [],
            "files_count": len(u.get("pr_files") or []),
            "acceptance_count": len(u.get("pr_acceptance") or []),
        }
        for u in parsed.get("pr_units", [])
    ]


def collect_refine_plan_state(workdir: str | Path, plan_name: str) -> dict:
    """`{"mode": "refine-plan", "plan_name": ..., "started": bool, ...}` --
    the dev<->review(s)<->final-audit loop has no PR-unit graph of its
    own (`docs/...`: "the whole plan document is one dev<->review unit"),
    so this reports the single run's current cycle/phase/verdict plus a
    `timeline` of every `cycles.jsonl` entry seen so far, for
    `dashboard/index.html`'s refine-plan view to render as a cycle-by-cycle
    strip instead of a dependency graph.

    Never raises on a run that has not started yet (`state.json` missing)
    -- `plan_state.load()` already treats that as "no state", the correct
    reading before `refine-plan` has written its first cycle.
    """
    rundir = _refine_plan_rundir(workdir, plan_name)
    st = plan_state.load(rundir / "state.json")
    meta = _read_run_meta(rundir)
    if meta.get("plan_file"):
        try:
            meta["plan_file_size"] = Path(meta["plan_file"]).stat().st_size
        except OSError:
            pass
    timeline = [
        {
            "cycle": rec.get("cycle"),
            "phase": rec.get("phase"),
            "verdict": rec.get("verdict"),
            "blocking_count": len(rec.get("blocking") or []),
            "reviewers_answered": rec.get("reviewers_answered"),
            "reviewers_configured": rec.get("reviewers_configured"),
            "findings": [
                {"ref": f.get("ref"), "desc": f.get("desc", ""), "reviewer": f.get("reviewer")}
                for f in (rec.get("blocking") or [])
            ],
        }
        for rec in _read_cycles(rundir / "cycles.jsonl")
    ]
    pr_units = _pr_units(meta.get("plan_file", ""))

    if st is None:
        return {
            "mode": "refine-plan", "plan_name": plan_name, "started": False,
            "cycle": 0, "max_cycles": meta.get("max_cycles", 0), "phase": "", "verdict": "",
            "consolidated": False, "reviewer_prior": [], "final_pass": 0,
            "final_last_verdict": None, "final_last_blocking": [],
            "escalated_keys": [], "unaddressed_non_blocking": [],
            "last_blocking": [], "total_blocking_raised": 0,
            "reviewers_answered": 0, "reviewers_configured": 0,
            "timeline": timeline, "meta": meta, "pr_units": pr_units,
        }

    return {
        "mode": "refine-plan", "plan_name": plan_name, "started": True,
        "cycle": st.cycle, "max_cycles": st.max_cycles, "phase": st.phase,
        "verdict": st.verdict, "consolidated": st.consolidated,
        "reviewer_prior": st.reviewer_prior, "final_pass": st.final_pass,
        "final_last_verdict": st.final_last_verdict,
        "final_last_blocking": st.final_last_blocking,
        "escalated_keys": st.escalated_keys,
        "unaddressed_non_blocking": st.unaddressed_non_blocking,
        "last_blocking": st.last_blocking,
        "total_blocking_raised": st.total_blocking_raised,
        "reviewers_answered": st.reviewers_answered,
        "reviewers_configured": st.reviewers_configured,
        "timeline": timeline, "meta": meta, "pr_units": pr_units,
    }
