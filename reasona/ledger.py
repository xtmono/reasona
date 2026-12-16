"""Per-plan, per-PR-unit progress ledger -- lets `run-plan` resume after an
interruption (network failure, killed process) without redoing finished
work, automatically, on a plain re-run of the same command.

**Layout: `<workdir>/.reasona/log/dev/<plan_name>/<stage_name>/`, not a flat
`.reasona/`.** `.reasona/log/` (§3.18) is the boundary for everything that
must be anchored to the TOP-LEVEL repo and must never be copied into a
unit's own worktree -- `cycles.jsonl` and `.reasona/log/memory/` live
there too, for the identical reason. The `dev/` segment under it is the
tool-name disambiguator: a repo that runs both reasona and
reasona-plan against the same `--workdir` (e.g. `target-repo`)
needs the two tools' runtime state to never collide even though they
share the same `.reasona/log/` root; reasona-plan keeps its own state
under `.reasona/log/plan/<plan_name>/` -- see that project's
`orchestrate.paths_for()`. Every runtime artifact used to live directly
under `.reasona/` keyed only by `stage_name` (`.reasona/runs/pr-1/...`,
`.reasona/ledger-pr-1.json`) -- fine for one plan at a time, but two
different plans that both happen to name a unit `pr-1` (a common name,
since `plan_compile._stage_name()` just does `f"pr-{index}"`) would
silently share the same files and corrupt each other's state and raw role
output. Namespacing by `plan_name` first (the plan document's own stem,
the same value `cli.py` already uses for `plan_name=` when compiling)
makes every path plan-scoped, and namespacing by `stage_name` under that
keeps every PR unit's own ledger/runs separate within a plan -- both
levels double as a natural place to go look at what actually happened
later (`.reasona/log/dev/<plan>/<pr-N>/*-out_*.txt` is a real, browsable
per-unit history sitting right next to that unit's own ledger, not a
shared bucket a second plan can stomp on).

**Two kinds of state, both under the same directory:**

    <stage>/ledger.json                     whether THIS unit's cycle-0 has
                                             been dispatched, review/scan
                                             cycle-level checkpoint, the PR
                                             unit's terminal outcome, and a
                                             PR-url/issue-number hint (below)
    <stage>/<phase>...-out_<model>.txt      raw per-role output (same file
                                             `pr_cycle.run_role()` always
                                             wrote, named under the
                                             phase-first scheme --
                                             `run_artifacts.build_group()`,
                                             docs/ARCHITECTURE.md §3.93 --
                                             alongside ledger.json rather
                                             than a separate runs/
                                             subdirectory)

**Cycle-0 is dispatched per unit, not once for the whole plan.** Each PR
unit gets its own git worktree (`reasona.worktree`) and its cycle-0
implementation is dispatched into that worktree, immediately before that
unit's own review/scan starts --
not batched across the whole plan up front. `dev_already_dispatched()`/
`mark_dev_dispatched()` are therefore keyed by `(plan_name, stage_name)`,
not `plan_name` alone; there is no more plan-wide `ledger-plan.json`.

**What actually gets checkpointed, and why this closes the FixBudget gap.**
`pr_cycle.run_pr_cycle()` now writes its progress (`FixBudget`,
`RecurrenceTracker`, `ConvergenceTracker`, the current cycle number, the
recheck route, the pending MUST_FIX list to confirm) to this ledger after
every review/scan cycle, not just once at the very end. A resumed run
loads that progress and restores those objects instead of constructing
fresh ones at cycle 0 -- the same class of fix "ask git/gh what actually
happened" gives `final_phase.py` for free (§3.9), applied here explicitly
because `FixBudget`/`RecurrenceTracker` are in-memory Python objects with
no git/gh equivalent to re-derive them from.

**The merge-tail PR-url hint is an optimization, not a correctness
requirement.** `final_phase.create_pr()` was already idempotent on its own
(`gh pr view` before creating) -- recording the URL here just lets a
resumed run skip that lookup when it already knows the answer, falling
back to asking `gh` exactly as before when it doesn't.
"""

from __future__ import annotations

import json
import time
from enum import Enum
from pathlib import Path

from reasona import console


def _read(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True))


def run_dir(workdir: str | Path, plan_name: str) -> Path:
    return Path(workdir) / ".reasona" / "log" / "dev" / plan_name


def unit_dir(workdir: str | Path, plan_name: str, stage_name: str) -> Path:
    """`<workdir>/.reasona/log/dev/<plan_name>/<stage_name>/` -- also where
    `pr_cycle.run_role()` writes each cycle's raw per-role output, named
    under the phase-first scheme (`run_artifacts.build_group()`,
    docs/ARCHITECTURE.md §3.93), directly alongside this unit's
    `ledger.json`; no further nesting, so `ls` on one PR unit's directory
    already shows everything that happened in it."""
    return run_dir(workdir, plan_name) / stage_name


def _unit_ledger_path(workdir: str | Path, plan_name: str, stage_name: str) -> Path:
    return unit_dir(workdir, plan_name, stage_name) / "ledger.json"


# --- unit-level: cycle-0 ------------------------------------------------------

def dev_already_dispatched(workdir: str | Path, plan_name: str, stage_name: str) -> bool:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get("dev") == "done"


def mark_dev_dispatched(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data["dev"] = "done"
    _write(path, data)
    console.report(stage_name, "cycle-0 dispatched, fast CI green")


# --- unit-level: review/scan cycle progress ----------------------------------

def save_progress(workdir: str | Path, plan_name: str, stage_name: str, progress: dict) -> None:
    """`progress` is whatever `pr_cycle.run_pr_cycle()` needs back to resume
    -- this module does not interpret its shape, only persists it alongside
    whatever else is already in the unit's ledger (terminal status, the
    merge-tail PR-url hint)."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data["progress"] = progress
    _write(path, data)
    phase = progress.get("phase")
    cycle = progress.get("review_cycle" if phase == "review" else "scan_cycle")
    console.report(stage_name, f"{phase} cycle {cycle} checkpointed" if phase else "cycle checkpointed")


def load_progress(workdir: str | Path, plan_name: str, stage_name: str) -> dict | None:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get("progress")


def clear_progress(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    """Called once a unit reaches a terminal outcome -- a shipped/failed unit
    has nothing left to resume, and leaving a stale in-progress checkpoint
    around would outlive its meaning if the SAME stage name were ever reused
    (a manifest edited to restart a unit's index, for instance)."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data.pop("progress", None)
    _write(path, data)


# --- whole-ledger read (dashboard_state.py) ----------------------------------

def read_unit(workdir: str | Path, plan_name: str, stage_name: str) -> dict:
    """The unit's entire ledger.json, unfiltered -- every other reader in
    this module returns one field because every OTHER caller wants exactly
    one field; `dashboard_state.collect_state()` wants the whole snapshot
    (status, reason, dev flag, progress, pr/issue hints) in one read rather
    than five, and has no reason to know this module's own field names."""
    return _read(_unit_ledger_path(workdir, plan_name, stage_name))


# --- unit-level: terminal outcome --------------------------------------------

def unit_status(workdir: str | Path, plan_name: str, stage_name: str) -> str | None:
    """The outcome status ("shipped" | "failed") recorded for this unit's
    last completed run in this plan, or None if it never reached one."""
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get("status")


def mark_unit_terminal(workdir: str | Path, plan_name: str, stage_name: str, *, status: str, reason: str) -> None:
    """`status="shipped"` is the only outcome `run_plan()` ever skips
    outright on a later resume (`unit_status(...) == "shipped"`) -- once
    written, this unit's `progress` is never read again, so clearing it is
    inert (tidiness, per the historical docstring on why: a stale
    checkpoint outliving its meaning if the same `stage_name` is ever
    reused). `"blocked"`/`"failed"` are NOT skipped on resume -- both get
    reprocessed -- so clearing `progress` for them discarded real,
    already-paid-for work (every completed review/scan cycle, its budget,
    its recurrence history) for no reason: a real incident hit this
    directly (project-e plan 49 PR2, 2026-08-22) -- a unit `blocked` purely by
    gh-review's own wall-clock budget, with review/scan/gh-pr/CI already
    fully green, had to redo review from cycle 1 on resume because this
    function had thrown that state away. Preserving `progress` for these
    two lets a resumed unit pick back up from wherever it actually was --
    dev-ralf's own equivalent state file has the same invariant (`docs/
    ARCHITECTURE.md` §3.24: `BUDGET_STATE`/`state.json` "never reset
    mid-PR" for exactly this reason).

    What that `progress` still BOUNDS is a separate question, answered at
    the top of the next run: `reset_allowances()` drops the budget and the
    other allowance keys from it, keeping exactly the position this
    preserved.
    """
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data["status"] = status
    data["reason"] = reason
    if status == "shipped":
        data.pop("progress", None)
    _write(path, data)
    console.report(stage_name, f"{status} -- {reason[:160]}")


# --- unit-level: gh-pr hints (PR url, issue number) ---------------------------

def known_pr_url(workdir: str | Path, plan_name: str, stage_name: str) -> str | None:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get("pr_url")


def mark_pr_created(workdir: str | Path, plan_name: str, stage_name: str, pr_url: str) -> None:
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data["pr_url"] = pr_url
    _write(path, data)
    console.report(stage_name, f"PR opened: {pr_url}")


def clear_pr_url(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    """Drops the recorded `pr_url` hint -- called by `orchestrate.
    _apply_reject_resolutions()` (docs/plans/07-contract-gate.md PR 4) so a
    process interrupted before that unit is ever dispatched again still
    forces a fresh review on resume, rather than a bare re-run trusting a
    `pr_url` recorded under the still-held contract."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    if data.pop("pr_url", None) is not None:
        _write(path, data)


_PR_NEEDS_REVIEW_KEY = "pr_needs_review"


def mark_pr_needs_review(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    """The open PR's diff changed after its review passed (a substantive
    ship-stage resync), so a recorded `pr_url` no longer means the pre-ship
    gates passed. Cleared by `clear_pr_needs_review()` once review and scan
    pass again; until then a resume reviews the unit instead of shipping it."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data[_PR_NEEDS_REVIEW_KEY] = True
    _write(path, data)


def pr_needs_review(workdir: str | Path, plan_name: str, stage_name: str) -> bool:
    return bool(_read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_PR_NEEDS_REVIEW_KEY))


def clear_pr_needs_review(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    if data.pop(_PR_NEEDS_REVIEW_KEY, None) is not None:
        _write(path, data)


def known_issue_number(workdir: str | Path, plan_name: str, stage_name: str) -> int | None:
    """The GitHub issue `gh_pr.run_gh_pr()` already created for this unit on
    an earlier, interrupted run (if any) -- consulted only as a fallback when
    the PR itself can't be found live either, so a resumed run doesn't open a
    second throwaway issue for the same unit."""
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get("issue_number")


def mark_issue_created(workdir: str | Path, plan_name: str, stage_name: str, issue_number: int) -> None:
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data["issue_number"] = issue_number
    _write(path, data)
    console.report(stage_name, f"issue #{issue_number} created")


# --- unit-level: plan-contract hold (docs/plans/07-contract-gate.md PR 4) ----

def save_contract_hold(workdir: str | Path, plan_name: str, stage_name: str, record: dict) -> None:
    """Persist a plan-contract hold -- `reasona.plan_contract.build_hold_record()`
    builds `record`; this module does not interpret its shape, the same
    split `save_progress()` already keeps for review/scan checkpoints. A
    later hold REPLACES the record; `clear_contract_hold()` is the only
    other way it goes away (docs/plans/07-contract-gate.md PR 4: "a later
    hold replaces the record; a merge clears it")."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data["contract_hold"] = record
    _write(path, data)
    console.report(stage_name, "plan contract: hold recorded")


def read_contract_hold(workdir: str | Path, plan_name: str, stage_name: str) -> dict | None:
    """The unit's current plan-contract hold record, or `None` when it was
    never held or the hold already cleared -- `--accept-plan-change`/
    `--reject-plan-change` both refuse at startup when this is `None` for a
    named unit (docs/plans/07-contract-gate.md PR 4)."""
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get("contract_hold")


def clear_contract_hold(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    """Clears a unit's plan-contract hold record -- called on a merge, and
    by `--reject-plan-change`'s own restore (docs/plans/07-contract-gate.md
    PR 4)."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    if data.pop("contract_hold", None) is not None:
        _write(path, data)


# --- unit-level: plan-contract entry listing (docs/plans/11-plan-self-correction.md PR 1) --

_CONTRACT_LISTING_KEY = "contract_listing"


def contract_listing_location(plan_name: str, stage_name: str) -> str:
    """Where a bounded plan-contract body sends its reader for the entries it
    left out -- the record's key and this unit's ledger file, the latter
    relative to the log workdir (`unit_dir()`'s own root)."""
    return f"the `{_CONTRACT_LISTING_KEY}` record of {_unit_ledger_path('.', plan_name, stage_name)}"


def save_contract_listing(workdir: str | Path, plan_name: str, stage_name: str, record: dict) -> None:
    """Persist the complete entry lists of the last plan-contract body --
    `reasona.plan_contract.build_listing_record()` builds `record`; this
    module does not interpret its shape. Its own top-level key, never a field
    of `contract_hold`: a reported-only delta and an acceptance have no hold,
    and nothing that decides held/accepted/rejected reads this. A later body
    REPLACES the record; `clear_contract_hold()` leaves it alone, so what a
    merged body left out stays recoverable."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data[_CONTRACT_LISTING_KEY] = record
    _write(path, data)
    console.report(stage_name, "plan contract: entry listing recorded")


def read_contract_listing(workdir: str | Path, plan_name: str, stage_name: str) -> dict | None:
    """The unit's last plan-contract entry listing, or `None` when no body
    that carried entries was ever composed."""
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_CONTRACT_LISTING_KEY)


# --- unit-level: files a gh-review fix added to its own manifest -------------

_WIDENED_KEY = "gh_review_widened"


def record_widened_files(
    workdir: str | Path, plan_name: str, stage_name: str, paths: list[str], *, commit: str, cycle: int,
) -> None:
    """Record files a pushed gh-review fix added to this unit's `files:`, for
    `final_phase.run_final_audit()` to judge -- no reviewer saw them. One
    entry per path; a later fix to the same path replaces its entry."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    entries = {e["path"]: e for e in data.get(_WIDENED_KEY, [])}
    for p in paths:
        entries[p] = {"path": p, "commit": commit, "cycle": cycle}
    data[_WIDENED_KEY] = list(entries.values())
    _write(path, data)


def read_widened_files(workdir: str | Path, plan_name: str, stage_name: str) -> list[dict]:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_WIDENED_KEY, [])


# --- unit-level: doc references found already dangling ----------------------

_STALE_REFERENCES_KEY = "stale_doc_references"


def save_stale_references(workdir: str | Path, plan_name: str, stage_name: str, stale: dict[str, list[str]]) -> None:
    """The lines outside this unit's `files:` that point at a heading the doc
    lost before the unit began (`doc_move_check.References.stale`), per doc,
    as the latest review cycle read them. Its own top-level key, so the
    closing report (`plan_report.stale_references()`) still reads it after a
    shipped unit's `progress` is cleared."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data[_STALE_REFERENCES_KEY] = stale
    _write(path, data)


def read_stale_references(workdir: str | Path, plan_name: str, stage_name: str) -> dict[str, list[str]]:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_STALE_REFERENCES_KEY, {})


_AGENT_KEPT_REFERENCES_KEY = "agent_kept_doc_references"


def save_agent_kept_references(
    workdir: str | Path, plan_name: str, stage_name: str, kept: dict[str, list[str]],
) -> None:
    """Doc references this unit's reviewers accepted as records when dev
    declined them (`pr_cycle`), as `PRUnit.kept_references` holds a plan's:
    file -> removed targets. A top-level key, so a shipped unit keeps it for
    the closing report (`plan_report.agent_kept_references()`)."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data[_AGENT_KEPT_REFERENCES_KEY] = kept
    _write(path, data)


def read_agent_kept_references(workdir: str | Path, plan_name: str, stage_name: str) -> dict[str, list[str]]:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_AGENT_KEPT_REFERENCES_KEY, {})


_HANDED_REFERENCES_KEY = "handed_doc_references"


def save_handed_references(
    workdir: str | Path, plan_name: str, stage_name: str, handed: dict[str, dict[str, dict[str, list[str]]]],
) -> None:
    """The lines this unit handed to later units
    (`doc_move_check.References.handed`), as `{assignee index: {doc:
    {"lines": [...], "gone": [...]}}}`, as the latest review cycle read
    them. A top-level key like `save_stale_references()`'s: the assignee
    reads it after this unit shipped."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data[_HANDED_REFERENCES_KEY] = handed
    _write(path, data)


def read_handed_references(
    workdir: str | Path, plan_name: str, stage_name: str,
) -> dict[str, dict[str, dict[str, list[str]]]]:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_HANDED_REFERENCES_KEY, {})


# --- unit-level: roles a stage went on without -------------------------------

_SKIPPED_ROLES_KEY = "skipped_roles"


def record_skipped_role(workdir: str | Path, plan_name: str, stage_name: str, entry: dict) -> None:
    """One role this unit's review or scan went on without, because its
    provider still had no capacity when the retries ran out
    (`pr_cycle._dispatch_batch()`): `{"stage", "cycle", "role", "model",
    "reason"}`. Appended as it happens, under its own top-level key, so a
    resumed run keeps what an earlier one skipped and the closing report
    (`plan_report.skipped_roles()`) still reads it after the unit shipped."""
    path = _unit_ledger_path(workdir, plan_name, stage_name)
    data = _read(path)
    data[_SKIPPED_ROLES_KEY] = [*data.get(_SKIPPED_ROLES_KEY, []), entry]
    _write(path, data)


def read_skipped_roles(workdir: str | Path, plan_name: str, stage_name: str) -> list[dict]:
    return _read(_unit_ledger_path(workdir, plan_name, stage_name)).get(_SKIPPED_ROLES_KEY, [])


# --- clearing (--restart) ----------------------------------------------------

#: The `progress` keys that BOUND a unit rather than locate it -- the shared
#: fix budget, the escalation tally, the inconclusive-retry counters, and the
#: non-convergence detector's windows. `reset_allowances()` drops exactly
#: these; everything else in a checkpoint says WHERE the unit is, which a
#: re-run has no reason to forget.
_ALLOWANCE_KEYS = (
    "budget",
    "recurrence",
    "review_convergence",
    "scan_convergence",
    "review_inconclusive",
    "scan_inconclusive",
)

def reset_allowances(workdir: str | Path, plan_name: str, stage_names: list[str]) -> None:
    """Give every unit of this plan its allowances back, once, at the top of
    a run.

    **A budget bounds one INVOCATION, not a unit's whole life.** Within a
    run it never refills -- the substantive-resync retry carries it
    (`run_pr_cycle()`'s `carried_budget`), cycle-0 hands its spend to
    review/scan, and the final stage drains the same object -- which is
    dev-ralf's own invariant, stated as "never reset MID-PR" and "cumulative,
    never reset per ROUND" (`docs/ARCHITECTURE.md` 3.23). Re-running the
    command is neither of those. It is a person deciding to try again, and
    the whole intent of that decision is that something different happens.

    A unit that stopped with its allowances spent could not honour that.
    Measured on target-repo plan 56: PR-5 failed with review 5 of 8
    spent and PR-7 blocked with final 6 of 6 spent, so re-running gave the
    first three cycles and the second none at all -- the operator's only
    recourse was to raise a cap or delete the ledger by hand, neither of
    which is what re-running means. Reading a spent budget as "this unit has
    had its chance, forever" also made the human's judgment count for less
    than the machine's: the person asking for another run is the one who
    knows the plan was wrong and has since fixed it.

    Resets exactly what a substantive resync already resets -- recurrence,
    both convergence windows, the inconclusive counters -- PLUS the budget,
    which a resync deliberately carries. That is the whole difference
    between the two, and it is the difference between mid-run and a new run.

    Keeps the phase, the cycle counts, the route, the findings awaiting
    confirmation, and the facts later checks compare against
    (`manifest_fingerprint`, `final_audit_clean_sha`, `final_audit_passes`,
    `final_audit_fixes`) -- a resumed unit
    should not re-review from cycle 1, which is the gap
    `mark_unit_terminal()` preserves `progress` to close.

    A unit with no `progress` (shipped, so it was cleared; or never run) is
    skipped, and the terminal `status`/`reason` are never touched -- they
    describe what the previous run did, not what this one may spend.

    **The contract this puts on readers: absence is a valid state.** The
    dict left behind is still truthy -- the position keys survive -- so
    `if progress: progress["budget"]` reads it as a complete checkpoint and
    raises. Every reader of a key in `_ALLOWANCE_KEYS` must test for the KEY,
    and must fall to the same default it uses for no checkpoint at all.
    `pr_cycle.run_pr_cycle()` is the one that resumes them, and
    `tests/test_pr_cycle.py` drives this tuple itself so a key added here
    with a subscripting reader fails there rather than on a run.
    """
    for name in stage_names:
        path = _unit_ledger_path(workdir, plan_name, name)
        data = _read(path)
        progress = data.get("progress")
        if not isinstance(progress, dict):
            continue
        if not any(key in progress for key in _ALLOWANCE_KEYS):
            continue
        data["progress"] = {k: v for k, v in progress.items() if k not in _ALLOWANCE_KEYS}
        _write(path, data)


def clear(workdir: str | Path, plan_name: str, stage_names: list[str]) -> None:
    """Wipe every unit's ledger for this plan -- `--restart` uses this to
    force a full re-run instead of resuming. Raw per-role output already
    written under each stage's directory is left alone; it's a record of what
    happened, not resume state, and `--restart` overwriting it in place
    (same cycle numbers, fresh content) is no worse than a first run ever
    was."""
    for name in stage_names:
        _unit_ledger_path(workdir, plan_name, name).unlink(missing_ok=True)


# --- plan-level: where the plan's merges start ------------------------------


def _plan_path(workdir: str | Path, plan_name: str) -> Path:
    return run_dir(workdir, plan_name) / "plan.json"


def save_plan_base(workdir: str | Path, plan_name: str, sha: str) -> None:
    """The base branch's commit just before this plan's first merge
    (`plan_complete.run()`). Kept so every later run hands its command the
    same base."""
    path = _plan_path(workdir, plan_name)
    data = _read(path)
    data["base_sha"] = sha
    _write(path, data)


def read_plan_base(workdir: str | Path, plan_name: str) -> str | None:
    return _read(_plan_path(workdir, plan_name)).get("base_sha")


# --- graceful stop (`reasona stop`) --------------------------------------
#
# The alternative this replaces: watching a running process's own logs and
# `kill`-ing it once it looks far enough along -- which can cut off a
# dispatch mid-turn, wasting whatever budget that cycle spent, and leaves no
# record of WHY the run ended where it did. Every loop that already
# re-resolves `dev-limits:` fresh at the top of each cycle (`run_plan()`'s
# per-unit loop, `pr_cycle.run_pr_cycle()`'s review/scan loops,
# `final_phase.py`'s round/sync/final-audit/ship loops, and refine-plan's
# convergence loop -- `plan.orchestrate.run()`) checks this same
# marker at that same point instead: the next cycle simply never starts, the
# in-flight one always finishes and checkpoints normally, and the unit's
# existing resume machinery picks it back up on a plain re-run -- no new
# resume logic, this piggybacks on the checkpointing every one of those
# loops already does for interruption recovery.
#
# Every run-plan check only READS `stop_requested()` -- none of them
# clears it. refine-plan's loop is the one exception: it is a single
# consumer with no units, so it removes the marker it honored (§3.387).
# Within run-plan, `orchestrate.run_plan()` is the one place that does, once,
# after every unit in THIS run has settled. An earlier version had each
# consumer clear it the moment it saw one (a genuine one-shot marker), which
# raced the moment more than one consumer could see it: whichever unit's
# cycle-boundary check ran first erased the marker before any OTHER
# in-flight unit's own check, or the scheduler's own not-yet-ready-unit
# check, ever read it. A unit that only became ready later in the same run
# (a dependency shipping after the marker was already consumed elsewhere)
# then found no request at all and started fresh (project-e
# `54-1-recovered-review-fixes-plan`, 2026-09-06 -- see `run_plan()`'s own
# comment for the incident). Centralizing the clear in the one function
# that knows the whole run has actually finished is what makes the marker
# visible to every consumer for the run's entire lifetime.

class StopMode(str, Enum):
    """`NOW`: every loop stops at its next cycle. `DRAIN` (`reasona stop
    --drain`): units already started run to the end and none starts."""

    NOW = "now"
    DRAIN = "drain"


def _stop_path(workdir: str | Path, plan_name: str) -> Path:
    return run_dir(workdir, plan_name) / "stop.json"


def request_stop(
    workdir: str | Path, plan_name: str, *, reason: str | None = None,
    targets: list[str] | None = None, mode: StopMode = StopMode.NOW,
) -> None:
    """`reasona stop <plan>`'s own primitive. `orchestrate.run_plan()`
    clears it once, after every unit in that run has settled, so a later
    run of the same plan does not stop again for no reason -- see this
    section's own module comment for why no other consumer clears it.

    `targets`, when given (`reasona stop <plan> --after-pr <index>...`),
    scopes the request to everything OUTSIDE those units' own `depends_on`
    closure -- already validated (unknown index, incomplete branch) by the
    CLI (`orchestrate.resolve_named_pr_closure()`) before this is ever
    called, so a bad `--after-pr` never reaches a running process as a
    marker it cannot make sense of. Omitted (a plain `reasona stop`),
    the request is unconditional -- every loop this project's cycle-level
    checks reach stops at its own very next cycle, not just the unit
    boundary `targets` alone would let `run_plan()` filter on.
    `mode=StopMode.DRAIN` keeps every unit not yet started from starting
    and leaves the ones already running to finish, ship stage included."""
    _write(_stop_path(workdir, plan_name), {
        "requested_at": time.time(), "reason": reason or "", "targets": targets or [],
        "mode": mode.value,
    })


def halts_in_flight(stop: dict | None) -> bool:
    """Whether a pending request (`stop_requested()`'s value) stops a unit
    already running at its next cycle. Only a plain stop does: `--after-pr`
    and `--drain` act at the unit boundary alone, which only `run_plan()`
    decides."""
    if stop is None or stop.get("targets"):
        return False
    return stop.get("mode", StopMode.NOW.value) == StopMode.NOW.value


def stop_requested(workdir: str | Path, plan_name: str) -> dict | None:
    """The pending stop request, if any -- `{"requested_at": <epoch
    seconds>, "reason": <str>, "targets": list[str]}` (`targets` empty means
    unconditional) -- or `None` when nothing is pending. Every loop's own
    stop check calls this fresh (never cached) at the same point it already
    re-resolves `dev-limits:`, so a request made mid-run reaches the very
    next cycle."""
    path = _stop_path(workdir, plan_name)
    return _read(path) if path.is_file() else None


def clear_stop(workdir: str | Path, plan_name: str) -> None:
    """Cancels a pending request (`reasona stop <plan> --clear`), and is
    also what `orchestrate.run_plan()` calls once a run that honored one
    has fully settled -- see this section's own module comment for why no
    other caller does."""
    _stop_path(workdir, plan_name).unlink(missing_ok=True)
