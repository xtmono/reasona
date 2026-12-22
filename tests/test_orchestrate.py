import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reasona import config_file, cycles_log, orchestrate, plan_history
from reasona.lifecycle import Hook
from reasona.model_config import ResolvedModel, resolve
from reasona.finding_adapter import ReviewResult, RoleStatus
from reasona.pr_cycle import RoleRunResult
from reasona.orchestrate import (
    PlanRunResult,
    UnitOutcome,
    UnitPlan,
    order_units,
    resolve_plan_units,
    run_plan,
)
from reasona.plan_compile import PRUnit, PlanError
from reasona.pr_cycle import CycleResult
from reasona import pr_cycle
from reasona.ship_gate import GateOutcome, ShipDecision
from tests.conftest import write_result_log

_RESOLVED = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
    "review": ResolvedModel("review", "opus", "claude", "high", "default"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "medium", "default"),
    "bugbot": ResolvedModel("bugbot", "deepseek-v4-pro", "kilo", "high", "default"),
    "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "default"),
    "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "default"),
}

MIXED_PLAN = """\
---
plan: mixed
pr_units:
  - index: 1
    title: "shared contract"
    files: [crates/core/src/lib.rs]
  - index: 2
    title: "rust consumer"
    depends_on: [1]
    files: [crates/flow/src/x.rs]
  - index: 3
    title: "python consumer"
    depends_on: [1]
    files: [services/api/ingest.py]
---

## PR 1: shared contract

- [ ] define it

## PR 2: rust consumer

- [ ] use it

## PR 3: python consumer

- [ ] use it
"""

SHARED_FILE_PLAN = """\
---
plan: sharedfile
pr_units:
  - index: 1
    title: "shared contract"
    files: [crates/core/src/lib.rs]
  - index: 2
    title: "first editor"
    depends_on: [1]
    files: [crates/flow/src/shared.rs]
  - index: 3
    title: "second editor"
    depends_on: [1]
    files: [crates/flow/src/shared.rs]
---

## PR 1: shared contract

- [ ] define it

## PR 2: first editor

- [ ] edit it

## PR 3: second editor

- [ ] edit it too
"""


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
    )
    return repo


# --- profile resolution -----------------------------------------------------

def test_each_unit_gets_the_profile_its_own_files_resolve_to(tmp_path):
    units = resolve_plan_units(MIXED_PLAN, _repo(tmp_path))
    assert {u.stage_name: u.profile for u in units} == {
        "pr-1": "rust", "pr-2": "rust", "pr-3": "python",
    }


def test_repo_default_used_when_nothing_maps(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("dev-profile: house-style\n")
    plan = "---\npr_units:\n  - index: 1\n    title: x\n    files: [README.md]\n---\n\n## PR 1: x\n"
    assert resolve_plan_units(plan, repo)[0].profile == "house-style"


_GO_PLAN = "---\npr_units:\n  - index: 1\n    title: x\n    files: [cmd/x.go]\n---\n\n## PR 1: x\n"


def _go_repo(tmp_path, fragments: str):
    repo = tmp_path / "repo"
    profile_dir = repo / ".reasona" / "prompts" / "go-dev"
    profile_dir.mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("dev-profile: go-dev\n")
    (profile_dir / "fragments.yaml").write_text(fragments)
    return repo


def test_a_fragments_file_the_run_cannot_use_stops_it_before_any_unit(tmp_path):
    """Found when the plan is resolved, not at the scan stage of the first
    unit, a review cycle into the run."""
    from reasona.plan_compile import PlanError

    repo = _go_repo(tmp_path, "language_defects: replaces the Go list\n")

    with pytest.raises(PlanError) as raised:
        resolve_plan_units(_GO_PLAN, repo)
    assert "fragments.yaml" in str(raised.value) and "language_defects" in str(raised.value)


def test_a_usable_fragments_file_does_not_stop_the_run(tmp_path):
    repo = _go_repo(tmp_path, "bugbot_rules: also report a stale write\n")

    assert resolve_plan_units(_GO_PLAN, repo)[0].profile == "go-dev"


def test_every_conflicting_unit_is_reported_not_just_the_first(tmp_path):
    plan = """\
---
pr_units:
  - index: 1
    title: a
    files: [crates/a.rs, services/api/a.py]
  - index: 2
    title: b
    files: [crates/b.rs, services/api/b.py]
---

## PR 1: a

## PR 2: b
"""
    with pytest.raises(PlanError) as exc:
        resolve_plan_units(plan, _repo(tmp_path))
    assert "PR 1 spans" in str(exc.value)
    assert "PR 2 spans" in str(exc.value)


def test_an_undecided_open_decision_refuses_to_resolve_the_plan(tmp_path):
    """B-1: the Open Decisions Gate refuses a plan with an undecided
    entry."""
    plan = MIXED_PLAN + """
## Open decisions (human)

- [key: rollout-strategy] Canary or big-bang rollout?
  - Default if unresolved: canary
"""
    with pytest.raises(PlanError) as exc:
        resolve_plan_units(plan, _repo(tmp_path))
    assert "undecided" in str(exc.value)
    assert "Canary or big-bang rollout" in str(exc.value)


def test_a_fully_decided_open_decisions_section_does_not_block(tmp_path):
    plan = MIXED_PLAN + """
## Open decisions (human)

- [key: rollout-strategy] Canary or big-bang rollout?
  - decided: canary
"""
    units = resolve_plan_units(plan, _repo(tmp_path))
    assert len(units) == 3


def test_conflicts_surface_before_anything_runs(tmp_path):
    """A two-language unit must be refused before the first agent spawns,
    not after four units already merged."""
    plan = MIXED_PLAN.replace(
        "    files: [crates/flow/src/x.rs]",
        "    files: [crates/flow/src/x.rs, services/api/y.py]",
    )
    started = []
    with pytest.raises(PlanError):
        run_plan(
            workdir=_repo(tmp_path), plan_name="testplan", plan_text=plan, resolved=_RESOLVED,
            rundir=tmp_path / "run",
        )
    assert started == []


# --- ordering ---------------------------------------------------------------

def _up(index, depends_on=()):
    return UnitPlan(
        unit=PRUnit(index=index, title=index, depends_on=list(depends_on)),
        stage_name=f"pr-{index}", profile="rust-dev",
    )


def test_dependencies_run_before_dependents():
    ordered = order_units([_up("3", ["1"]), _up("1"), _up("2", ["1"])])
    assert ordered[0].index == "1"
    assert {u.index for u in ordered[1:]} == {"2", "3"}


def test_dependency_outside_this_plan_is_ignored():
    """A split plan may depend on a unit that merged in an earlier plan."""
    ordered = order_units([_up("1", ["99"])])
    assert [u.index for u in ordered] == ["1"]


def test_dependency_cycle_is_fatal():
    with pytest.raises(PlanError, match="cycle"):
        order_units([_up("1", ["2"]), _up("2", ["1"])])


# --- run_plan ---------------------------------------------------------------

def _pass_cycle():
    return CycleResult(verdict="PASS", stage="scan", reason="clean")


def _fail_cycle():
    return CycleResult(verdict="FAIL", stage="review", reason="not converging")


def _abort_cycle():
    return CycleResult(verdict="ABORT", stage="review", reason="role/model unavailable")


def _pass_ship():
    return ShipDecision(stage_name="x", passed=True, outcomes=[GateOutcome("review", True, "PASS")])


def _fail_ship():
    return ShipDecision(
        stage_name="x", passed=False,
        outcomes=[GateOutcome("acceptance", False, "AC-1 failed")],
    )


def _recorder(cycle_by_stage=None, ship_passes=True):
    calls = []

    def cycle_fn(**kw):
        calls.append(kw)
        return (cycle_by_stage or {}).get(kw["stage_name"], _pass_cycle())

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship() if ship_passes else _fail_ship()

    cycle_fn.calls = calls
    return cycle_fn, ship_fn


def _fake_ensure_worktree(workdir, plan_name, stage_name, *, base):
    """No real git worktree -- these tests exercise orchestration logic, not
    `reasona.worktree` itself (that has its own test module). Reusing
    `workdir` as the "worktree" keeps every existing `workdir=...` assertion
    in this file meaningful without adding a second path to track."""
    return workdir, f"reasona/{plan_name}/{stage_name}"


def _fake_remove_worktree(workdir, plan_name, stage_name):
    return ""


def _fake_dispatch_cycle0(**kw):
    return True, "ok"


def _fake_warm_sessions(**kw):
    return True, "ok"


def _fake_run_role(**kwargs):
    """Default for every test here that is not ABOUT dispatching.

    `run_plan`'s `run_role_fn` defaults to the real dispatcher, so a test
    reaching cycle-0's CI-fix loop without one launches an actual agent --
    which is how this harness once spawned a live `claude -p` session mid
    test run. A test that wants to observe the loop passes its own.
    """
    return RoleRunResult(
        role="backend", cycle=kwargs.get("cycle", 1),
        review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
        raw_output_path=Path("/dev/null"),
    )


def _run(
    tmp_path, cycle_fn, ship_fn, plan=MIXED_PLAN, workdir_override=None,
    ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
    dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
    run_role_fn=_fake_run_role,
    **kw,
):
    return run_plan(
        workdir=workdir_override if workdir_override is not None else _repo(tmp_path),
        plan_name="testplan", plan_text=plan, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ensure_worktree_fn=ensure_worktree_fn, remove_worktree_fn=remove_worktree_fn,
        dispatch_cycle0_fn=dispatch_cycle0_fn, warm_sessions_fn=warm_sessions_fn,
        run_role_fn=run_role_fn,
        **kw,
    )


def test_the_real_ship_gate_fn_is_called_without_unsupported_kwargs(tmp_path):
    """Regression: this used to call `ship_gate_fn(..., base=base,
    head=head)`, which `ship_gate.evaluate()` has never accepted -- so the
    default (real, non-injected) ship_gate_fn raised TypeError on every unit
    whose review/scan cycle passed. `run_plan` here does not override
    `ship_gate_fn`, so this exercises the real function."""
    cycle_fn, _ = _recorder()
    result = run_plan(
        workdir=_repo(tmp_path), plan_name="testplan", plan_text=MIXED_PLAN,
        resolved=_RESOLVED, rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
    )
    assert result.passed


def test_each_unit_is_dispatched_under_its_own_profile(tmp_path):
    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn)
    assert [(c["stage_name"], c["profile"]) for c in cycle_fn.calls] == [
        ("pr-1", "rust"), ("pr-2", "rust"), ("pr-3", "python"),
    ]


def test_unit_files_are_passed_through_for_memory_retrieval(tmp_path):
    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn)
    by_stage = {c["stage_name"]: c["files"] for c in cycle_fn.calls}
    assert by_stage["pr-3"] == ["services/api/ingest.py"]


def test_all_units_shipping_is_a_passing_plan(tmp_path):
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)
    assert result.passed
    assert len(result.shipped) == 3


def test_dependents_of_a_failed_unit_are_skipped_not_attempted(tmp_path):
    """Reviewing against a contract that never merged produces findings the
    author has to re-derive after the upstream fix."""
    cycle_fn, ship_fn = _recorder(cycle_by_stage={"pr-1": _fail_cycle()})
    result = _run(tmp_path, cycle_fn, ship_fn)

    assert [c["stage_name"] for c in cycle_fn.calls] == ["pr-1"]
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "failed", "pr-2": "skipped", "pr-3": "skipped"}


def test_skipped_is_distinct_from_failed_in_the_summary(tmp_path):
    """Reporting five failures when one broke and four never ran misstates
    what happened."""
    cycle_fn, ship_fn = _recorder(cycle_by_stage={"pr-1": _fail_cycle()})
    result = _run(tmp_path, cycle_fn, ship_fn)
    assert len(result.failed) == 1
    assert len(result.skipped) == 2
    assert "dependency PR 1 did not ship" in result.skipped[0].reason


def test_an_independent_unit_still_runs_after_a_sibling_fails(tmp_path):
    plan = MIXED_PLAN.replace("    depends_on: [1]\n    files: [services/api/ingest.py]",
                              "    files: [services/api/ingest.py]")
    cycle_fn, ship_fn = _recorder(cycle_by_stage={"pr-1": _fail_cycle()})
    result = _run(tmp_path, cycle_fn, ship_fn, plan=plan)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-2"] == "skipped"     # depends on the failed unit
    assert statuses["pr-3"] == "shipped"     # independent


def test_an_abort_verdict_blocks_the_unit_rather_than_failing_it(tmp_path):
    """ABORT (role/model unavailable, or an exhausted INCONCLUSIVE retry
    budget) means the code was never actually judged -- an environment
    problem, not a defect -- so the unit reports `blocked`, not `failed`."""
    cycle_fn, ship_fn = _recorder(cycle_by_stage={"pr-1": _abort_cycle()})
    result = _run(tmp_path, cycle_fn, ship_fn)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "blocked"


def test_a_failing_ship_gate_fails_the_unit_even_when_the_cycle_passed(tmp_path):
    cycle_fn, ship_fn = _recorder(ship_passes=False)
    result = _run(tmp_path, cycle_fn, ship_fn)
    assert result.outcomes[0].status == "failed"
    assert "AC-1 failed" in result.outcomes[0].reason
    # its dependents are then skipped, same as a cycle failure
    assert {o.status for o in result.outcomes[1:]} == {"skipped"}


def test_ship_gate_receives_the_cycle_verdict(tmp_path):
    seen = []

    def ship_fn(workdir, stage_name, **kw):
        seen.append(kw["cycle_verdict"])
        return _pass_ship()

    cycle_fn, _ = _recorder()
    _run(tmp_path, cycle_fn, ship_fn)
    assert seen == ["PASS", "PASS", "PASS"]


def test_each_unit_gets_its_own_rundir(tmp_path):
    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn)
    rundirs = [c["rundir"].name for c in cycle_fn.calls]
    assert rundirs == ["pr-1", "pr-2", "pr-3"]


def test_render_names_status_and_profile_per_unit(tmp_path):
    cycle_fn, ship_fn = _recorder(cycle_by_stage={"pr-1": _fail_cycle()})
    out = _run(tmp_path, cycle_fn, ship_fn).render()
    assert "1 shipped" not in out  # nothing shipped
    assert "pr-3 (python)" in out
    assert "skipped" in out


def test_render_shows_a_contract_excerpt_without_its_markdown_escapes():
    """The reason carries the PR comment's text, escaped for markdown; the
    summary is read in a terminal (project-e plan 65-3: `part\\_evaluator\\_impl.rs`)."""
    reason = "squash-merged\nPR 2 rewrote the plan contract (1 reported):\n      added: crates/target-flow/src/part\\_evaluator\\_impl.rs"
    out = PlanRunResult(outcomes=[UnitOutcome(stage_name="pr-2", profile="rust-dev", status="shipped", reason=reason)]).render()

    assert "added: crates/target-flow/src/part_evaluator_impl.rs" in out
    assert "\\_" not in out


# --- merge tail wiring ------------------------------------------------------

def _tail_ok(stage_name):
    from reasona.final_phase import MERGED, TailResult
    return TailResult(stage_name=stage_name, status=MERGED, reason="squash-merged",
                      pr_url=f"https://gh/pr/{stage_name}")


def _tail_blocked(stage_name):
    from reasona.final_phase import BLOCKED, TailResult
    return TailResult(stage_name=stage_name, status=BLOCKED, reason="merge conflict")


def test_final_stage_spend_is_recorded_in_the_ledger(tmp_path):
    """`final_stage_fn()` spends `final`/`sync`/`ship` cycles on the SAME
    `FixBudget` it was given, but nothing inside `final_phase.py`
    checkpoints that spend the way `run_pr_cycle()`'s review/scan loop
    does. Without this the ledger ends every run claiming the final stage
    spent nothing, whatever it actually spent.

    What the record is FOR changed with `ledger.reset_allowances()`: a
    re-run no longer reads it as a ceiling, deliberately. It is what a
    reader, the dashboard and a later query see about this run -- so it
    still has to be true, and it still must not clobber the review/scan
    counts sharing the same dict."""
    from reasona import ledger
    from reasona.cycle_gate import FixBudget

    workdir = _repo(tmp_path)
    # The state review/scan's OWN loop would have already checkpointed by
    # the time this unit reaches the ship stage -- scan_cycles=1 here is
    # the fact this fix must not clobber.
    ledger.save_progress(
        workdir, "testplan", "pr-1",
        {"phase": "scan", "budget": FixBudget(scan_cycles=1, total_used=1).to_dict()},
    )

    def cycle_fn(**kw):
        return CycleResult(
            verdict="PASS", stage="scan", reason="clean",
            budget=FixBudget(scan_cycles=1, total_used=1),
        )

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    def tail_fn(*, budget, **kw):
        budget.spend("final")
        budget.spend("final")
        return _tail_blocked(kw["stage_name"])

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, ship=True, final_stage_fn=tail_fn)
    outcome = next(o for o in result.outcomes if o.stage_name == "pr-1")
    assert outcome.status == "blocked"

    saved = ledger.load_progress(workdir, "testplan", "pr-1")["budget"]
    assert saved["final_cycles"] == 2
    assert saved["scan_cycles"] == 1  # review/scan's own checkpoint, not clobbered
    assert saved["total_used"] == 3


def test_the_tail_is_not_run_unless_ship_is_requested(tmp_path):
    cycle_fn, ship_fn = _recorder()
    called = []
    _run(tmp_path, cycle_fn, ship_fn,
         final_stage_fn=lambda **kw: called.append(1))
    assert called == []


def test_ship_runs_the_tail_for_every_passing_unit(tmp_path):
    cycle_fn, ship_fn = _recorder()
    seen = []

    def tail_fn(**kw):
        seen.append(kw["stage_name"])
        return _tail_ok(kw["stage_name"])

    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    assert seen == ["pr-1", "pr-2", "pr-3"]
    assert result.passed


def test_the_tail_receives_the_plan_path_relative_to_the_repo(tmp_path):
    """PR 3's plan-contract check runs inside `final_stage_fn` and needs a
    repository-relative path (valid identically in the unit's own
    worktree) to `git show <rev>:<path>` -- `_process_unit()` resolves it
    here, the same way `dispatch_unit_cycle0()` already does for the
    cycle-0 prompt."""
    repo = _repo(tmp_path)
    # `_stale_plan_reason()` (docs/plans/07-contract-gate.md PR 3) fetches
    # `origin` and fails closed when it cannot -- give `repo` a real remote
    # so that fetch succeeds, and write `x.md` only AFTER the initial
    # commit so `origin/main` genuinely lacks it (the tolerated
    # not-yet-on-base case `test_stale_plan_reason_is_none_when_the_plan_is_not_yet_on_base`
    # already covers), rather than a bare directory where every fetch
    # fails and the plan-contract check would now refuse the whole run.
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "README.md").write_text("x\n")  # something trackable to seed the initial commit
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(origin)], cwd=tmp_path, check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

    (repo / "docs" / "plans").mkdir(parents=True)
    plan_file = repo / "docs" / "plans" / "x.md"
    plan_file.write_text("plan text")

    cycle_fn, ship_fn = _recorder()
    seen = []

    def tail_fn(**kw):
        seen.append(kw["plan_path"])
        return _tail_ok(kw["stage_name"])

    _run(tmp_path, cycle_fn, ship_fn, workdir_override=repo, ship=True,
         final_stage_fn=tail_fn, plan_path=str(plan_file))
    assert seen == ["docs/plans/x.md"] * 3


def test_the_run_summary_lists_both_plan_contract_tiers_under_the_unit(tmp_path):
    """Under `no_merge` the final stage folds both plan-contract lists into
    its `PR_OPEN` reason; the run summary prints them under the unit's own
    line."""
    from reasona.final_phase import PR_OPEN, TailResult

    lists = (
        "merge not requested\nPR 1 rewrote the plan contract (1 blocking, 1 reported):\n"
        "blocking:\n  - PR 1 Items: entry changed\nreported:\n  - PR 1: `files:` changed"
    )
    cycle_fn, ship_fn = _recorder()

    def tail_fn(**kw):
        return TailResult(stage_name=kw["stage_name"], status=PR_OPEN, reason=lists)

    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    rendered = result.render()
    assert "pr-1 (rust): merge not requested" in rendered
    assert "blocking:\n  - PR 1 Items: entry changed" in rendered
    assert "reported:\n  - PR 1: `files:` changed" in rendered


def test_the_tail_receives_no_plan_path_when_none_is_given(tmp_path):
    cycle_fn, ship_fn = _recorder()
    seen = []

    def tail_fn(**kw):
        seen.append(kw["plan_path"])
        return _tail_ok(kw["stage_name"])

    _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    assert seen == [None] * 3


# --- item 5: mechanical/substantive sync-conflict resync ---------------------

def test_resume_merge_mode_skips_review_scan_when_a_pr_already_exists(tmp_path):
    """RESUME-MERGE MODE: an open PR means the unit already passed all
    pre-ship gates, so develop/review/scan/gh-pr are skipped and the unit
    starts at gh-review. A known `pr_url` in
    the ledger can only exist if `gh_pr.run_gh_pr()` already succeeded in
    an earlier run of this exact unit -- `_dispatch_cycle()` (a full fresh
    review+scan pass) must not run again for it. docs/ARCHITECTURE.md
    §3.24."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.mark_pr_created(repo, "testplan", "pr-1", "https://github.com/x/y/pull/1")

    cycle_calls = []

    def cycle_fn(**kw):
        cycle_calls.append(kw["stage_name"])
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    def tail_fn(**kw):
        return _tail_ok(kw["stage_name"])

    result = _run(
        tmp_path, cycle_fn, ship_fn, workdir_override=repo, ship=True,
        final_stage_fn=tail_fn,
    )
    assert result.passed
    assert "pr-1" not in cycle_calls  # never re-dispatched review/scan for it
    assert "pr-2" in cycle_calls and "pr-3" in cycle_calls  # units with no known PR still run normally


def test_resume_merge_mode_skips_the_session_warmup_too(tmp_path):
    """A resume-merge unit never dispatches dev/review/scan at all -- its
    reviewer/recheck/bugbot/compliance sessions must not be warmed either,
    since nothing will ever use them."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.mark_pr_created(repo, "testplan", "pr-1", "https://github.com/x/y/pull/1")

    warm_calls = []

    def warm_fn(**kw):
        warm_calls.append(kw["stage_name"])
        return True, "ok"

    def tail_fn(**kw):
        return _tail_ok(kw["stage_name"])

    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn, workdir_override=repo, ship=True,
        final_stage_fn=tail_fn, warm_sessions_fn=warm_fn,
    )
    assert result.passed
    assert "pr-1" not in warm_calls  # resume-merge -- never warmed
    assert "pr-2" in warm_calls and "pr-3" in warm_calls  # units with no known PR still warm normally


def _checkpoint_under(repo, stage_name, *, section=None) -> dict:
    """The scan checkpoint `run_pr_cycle()` leaves for this MIXED_PLAN unit,
    fingerprinted under `section` -- the unit's current one when omitted."""
    up = next(u for u in resolve_plan_units(MIXED_PLAN, repo) if u.stage_name == stage_name)
    fingerprint = pr_cycle._manifest_fingerprint(up.unit.files, up.unit.section if section is None else section)
    return {"phase": "scan", "manifest_fingerprint": fingerprint}


def _resume_open_pr(tmp_path, progress) -> list[str]:
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.mark_pr_created(repo, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    ledger.save_progress(repo, "testplan", "pr-1", progress(repo))

    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn, workdir_override=repo, ship=True,
        final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
    )
    assert result.passed
    return [c["stage_name"] for c in cycle_fn.calls]


def test_a_pr_opened_under_a_changed_contract_is_reviewed_again(tmp_path):
    """Resume-merge trusts that review and scan passed THIS unit's contract.
    Once the plan rewrote the unit's section, the open PR passed the old
    one: review and scan run again, and the PR is reused, not trusted."""
    stale = lambda repo: _checkpoint_under(repo, "pr-1", section="## PR 1: an older contract")
    assert "pr-1" in _resume_open_pr(tmp_path, stale)


def test_a_pr_opened_under_the_same_contract_still_resumes_at_merge(tmp_path):
    assert "pr-1" not in _resume_open_pr(tmp_path, lambda repo: _checkpoint_under(repo, "pr-1"))


def _resume_after_a_contract_re_review(tmp_path, first_cycle) -> list[str]:
    """An open PR opened under an older contract is reviewed again; the
    re-review ends with `first_cycle` after checkpointing under the current
    contract, as `run_pr_cycle()` does. Returns the units the resume reviews."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.mark_pr_created(repo, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    ledger.save_progress(repo, "testplan", "pr-1", _checkpoint_under(repo, "pr-1", section="## PR 1: an older contract"))

    def re_review(**kw):
        if kw["stage_name"] == "pr-1":
            ledger.save_progress(repo, "testplan", "pr-1", _checkpoint_under(repo, "pr-1"))
            return first_cycle
        return _pass_cycle()

    _run(tmp_path, re_review, lambda workdir, stage_name, **kw: _pass_ship(), workdir_override=repo, ship=True,
         final_stage_fn=lambda **kw: _tail_blocked(kw["stage_name"]))

    resumed, _ = _recorder()
    _run(tmp_path, resumed, lambda workdir, stage_name, **kw: _pass_ship(), workdir_override=repo, ship=True,
         final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]))
    return [c["stage_name"] for c in resumed.calls if c["stage_name"] == "pr-1"]


def test_an_open_pr_whose_contract_re_review_blocked_is_reviewed_again_on_resume(tmp_path):
    """project-e plan 66 PR 11: the plan rewrote the unit after its PR opened, the
    re-review passed and the scan blocked, and the resume took the
    resume-merge path into the ship stage with the scan's MUST_FIX unfixed.
    The re-review's checkpoint matched the current contract, so only the
    open PR's own flag can say no review has passed since."""
    assert _resume_after_a_contract_re_review(tmp_path, _abort_cycle()) == ["pr-1"]


def test_an_open_pr_whose_contract_re_review_passed_resumes_straight_into_ship(tmp_path):
    assert _resume_after_a_contract_re_review(tmp_path, _pass_cycle()) == []


WIDENED_MIXED_PLAN = MIXED_PLAN.replace(
    "    files: [crates/core/src/lib.rs]\n  - index: 2",
    "    files: [crates/core/src/lib.rs, crates/core/src/extra.rs]\n  - index: 2",
)


def test_a_resumed_prs_own_worktree_widening_is_not_read_as_a_changed_contract(tmp_path):
    """docs/plans/07-contract-gate.md's own incident: a dev fix widens THIS
    unit's `files:` inside its worktree (compliance's sanctioned poc-scope
    remedy), and the checkpoint that follows fingerprints that WIDENED
    manifest -- `_current_unit_manifest()`'s docstring explains why
    `run_pr_cycle()`'s own loop re-reads it live for exactly this reason.
    A LATER run's `plan_text` (read at process start, before this fix
    commit) still carries the narrower entry, so comparing the checkpoint
    against `up.unit` -- the startup snapshot -- reports a contract change
    that never actually happened from the worktree's own point of view,
    and re-reviews a PR that already passed against this exact manifest.

    The plan file here is local-only (never committed) -- `_repo_with_bare_
    origin()` gives `run_plan()`'s own unrelated `_stale_plan_reason()` gate
    a real `origin` to fetch, and an uncommitted plan file is its own
    tolerated "not yet on base" case, so that gate stays out of this test's
    way entirely."""
    from reasona import ledger

    _origin, repo = _repo_with_bare_origin(tmp_path)
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
    )
    plan_path = repo / "docs" / "plans" / "testplan.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    # The worktree (here, `_fake_ensure_worktree` hands back `repo` itself)
    # already carries the WIDENED text -- the fix commit already landed.
    plan_path.write_text(WIDENED_MIXED_PLAN)
    # The file the widening declares must be part of THIS unit's own diff
    # against `base` for `_current_unit_manifest()`'s touched-file guard to
    # trust it (untracked is enough -- `ci_gate.changed_files()` counts it).
    (repo / "crates" / "core" / "src").mkdir(parents=True, exist_ok=True)
    (repo / "crates" / "core" / "src" / "extra.rs").write_text("// new\n")

    up = next(u for u in resolve_plan_units(WIDENED_MIXED_PLAN, repo) if u.stage_name == "pr-1")
    fingerprint = pr_cycle._manifest_fingerprint(up.unit.files, up.unit.section)

    ledger.mark_pr_created(repo, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    ledger.save_progress(
        repo, "testplan", "pr-1", {"phase": "scan", "manifest_fingerprint": fingerprint},
    )

    cycle_fn, ship_fn = _recorder()
    # `plan_text` is the NARROWER pre-fix text -- what a fresh process
    # re-reads from the TOP-LEVEL repo before it has caught up to the
    # worktree's own fix commit.
    result = _run(
        tmp_path, cycle_fn, ship_fn, plan=MIXED_PLAN, workdir_override=repo, ship=True,
        plan_path=str(plan_path),
        final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
    )
    assert result.passed
    assert "pr-1" not in [c["stage_name"] for c in cycle_fn.calls]


ACCEPTANCE_PLAN = MIXED_PLAN.replace(
    "    files: [crates/core/src/lib.rs]\n  - index: 2",
    "    files: [crates/core/src/lib.rs]\n"
    "    acceptance:\n"
    "      - id: AC-NEW\n"
    '        cmd: "true"\n'
    "        expect: exit0\n"
    "  - index: 2",
)


def _resume_with_stale_acceptance(tmp_path, plan) -> Path:
    """Resume pr-1 past cycle-0 with an acceptance file an older plan wrote.
    `_fake_ensure_worktree` hands back the repo as the worktree."""
    from reasona import ledger
    from reasona.plan_compile import acceptance_path

    repo = _repo(tmp_path)
    ledger.mark_dev_dispatched(repo, "testplan", "pr-1")
    path = acceptance_path(repo, "pr-1", plan_name="testplan")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage_name": "pr-1", "criteria": [{"id": "AC-OLD", "cmd": "false"}]}))

    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, plan=plan, workdir_override=repo)
    return path


def test_a_resumed_unit_is_gated_on_the_criteria_the_plan_now_states(tmp_path):
    """Cycle-0 wrote a unit's acceptance file and a resumed unit never runs
    cycle-0 again, so `ship_gate` kept running the criteria of the plan as
    it read when the unit first started."""
    path = _resume_with_stale_acceptance(tmp_path, ACCEPTANCE_PLAN)
    assert [c["id"] for c in json.loads(path.read_text())["criteria"]] == ["AC-NEW"]


def test_a_resumed_unit_whose_plan_dropped_its_criteria_is_not_gated_on_them(tmp_path):
    assert not _resume_with_stale_acceptance(tmp_path, MIXED_PLAN).exists()


def test_a_substantive_sync_conflict_re_runs_review_before_the_final_stage_retries(tmp_path):
    """`final_stage_fn` reporting `NEEDS_REVIEW` (sync resolved a
    substantive merge conflict) must trigger a fresh `run_pr_cycle_fn`
    dispatch before the final stage is retried -- the mechanical/
    substantive rule for conflict resolution. The retry's `carried_budget`
    must be the just-finished cycle's own `budget` -- the budget is never
    reset mid-PR (docs/ARCHITECTURE.md §3.23):
    a substantive resync forces review/scan to restart fresh, but the
    shared fix-cycle pool must keep draining, not refill."""
    from reasona.cycle_gate import FixBudget
    from reasona.final_phase import NEEDS_REVIEW, TailResult

    cycle_calls = []
    tail_calls = []
    spent_budget = FixBudget(review_cycles=3, total_used=3)

    def cycle_fn(**kw):
        cycle_calls.append(kw)
        return CycleResult(verdict="PASS", stage="scan", reason="clean", budget=spent_budget)

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    def tail_fn(**kw):
        stage = kw["stage_name"]
        tail_calls.append(stage)
        if stage == "pr-1" and tail_calls.count("pr-1") == 1:
            return TailResult(stage_name=stage, status=NEEDS_REVIEW,
                              reason="sync resolved a substantive merge conflict")
        return _tail_ok(stage)

    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    assert result.passed
    pr1_calls = [c for c in cycle_calls if c["stage_name"] == "pr-1"]
    assert len(pr1_calls) == 2  # re-reviewed once after the substantive resync
    assert tail_calls.count("pr-1") == 2  # final stage retried once
    # An EMPTY budget, not `None`: cycle-0's own CI gate now spends from the
    # unit's shared `FixBudget` and hands it on, so the first dispatch always
    # receives one. Empty is what "nothing to carry yet" looks like now, and
    # `run_pr_cycle()` treats the two identically (`carried_budget or
    # FixBudget()`).
    from reasona.cycle_gate import FixBudget

    assert pr1_calls[0]["carried_budget"] == FixBudget()
    assert pr1_calls[1]["carried_budget"] is spent_budget  # resync carries the prior cycle's own budget forward


def _resume_after_resync(tmp_path, *, re_review: CycleResult, second_tail) -> list[str]:
    """Run 1: pr-1's PR is already open, the ship stage's sync resolves a
    substantive conflict, and the re-review ends with `re_review`, then the
    final stage (if reached again) with `second_tail`. Run 2 resumes; the
    pr-1 dispatches it made to review/scan are returned."""
    from reasona import ledger
    from reasona.final_phase import NEEDS_REVIEW, TailResult

    repo = _repo(tmp_path)
    ledger.mark_pr_created(repo, "testplan", "pr-1", "https://github.com/x/y/pull/1")

    # pr-1 resumes into ship, so its one review dispatch is the re-review.
    def cycle_fn(**kw):
        return re_review if kw["stage_name"] == "pr-1" else _pass_cycle()

    tail_calls = []

    def tail_fn(**kw):
        stage = kw["stage_name"]
        tail_calls.append(stage)
        if stage != "pr-1":
            return _tail_ok(stage)
        if tail_calls.count("pr-1") == 1:
            return TailResult(stage_name=stage, status=NEEDS_REVIEW, reason="substantive conflict")
        return second_tail(stage)

    _run(tmp_path, cycle_fn, lambda workdir, stage_name, **kw: _pass_ship(),
         workdir_override=repo, ship=True, final_stage_fn=tail_fn)

    resumed, _ = _recorder()
    _run(tmp_path, resumed, lambda workdir, stage_name, **kw: _pass_ship(),
         workdir_override=repo, ship=True, final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]))
    return [c["stage_name"] for c in resumed.calls if c["stage_name"] == "pr-1"]


def test_an_open_pr_whose_re_review_failed_is_reviewed_again_on_resume(tmp_path):
    """project-e plan 64 PR 16: a substantive resync invalidated the open PR's
    review, the re-review FAILed, and the resume took the resume-merge path
    straight to the ship stage with the MUST_FIX findings unresolved."""
    failed = CycleResult(verdict="FAIL", stage="review", reason="MUST_FIX unresolved")
    assert _resume_after_resync(tmp_path, re_review=failed, second_tail=_tail_ok) == ["pr-1"]


def test_an_open_pr_whose_re_review_passed_resumes_straight_into_ship(tmp_path):
    assert _resume_after_resync(tmp_path, re_review=_pass_cycle(), second_tail=_tail_blocked) == []


def test_substantive_resync_retries_unconditionally_no_round_cap(tmp_path):
    """Unlike the old `MAX_SUBSTANTIVE_RESYNC_ROUNDS`-bounded behavior,
    orchestrate.py itself no longer caps substantive-resync retries. The
    real backstop is the shared fix-cycle
    budget running out inside the REAL `run_sync_cycle()`/
    `_run_conflict_fix()` (tested at that layer, not here) -- this test
    only proves orchestrate.py's own loop keeps retrying past what the
    old cap would have allowed, given a stub `final_stage_fn` that just
    keeps reporting `NEEDS_REVIEW`."""
    from reasona.final_phase import NEEDS_REVIEW, TailResult

    tail_calls = []

    def cycle_fn(**kw):
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    def tail_fn(**kw):
        stage = kw["stage_name"]
        tail_calls.append(stage)
        if stage == "pr-1" and tail_calls.count("pr-1") <= 5:
            return TailResult(stage_name=stage, status=NEEDS_REVIEW,
                              reason="sync resolved a substantive merge conflict")
        return _tail_ok(stage)

    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    # 5 retries -- one more than the old MAX_SUBSTANTIVE_RESYNC_ROUNDS=2 cap
    # would ever have allowed -- and the unit still converges to shipped.
    assert statuses["pr-1"] == "shipped"
    assert tail_calls.count("pr-1") == 6


def test_a_failed_re_review_after_a_substantive_sync_conflict_reports_failed_not_blocked(tmp_path):
    """If the forced re-review actually finds a real defect, that is an
    ordinary review-found failure, not a stall -- `failed`, not
    `blocked`, and the final stage must not be retried a second time."""
    from reasona.final_phase import NEEDS_REVIEW, TailResult

    pr1_cycles = {"n": 0}
    tail_calls = []

    def cycle_fn(**kw):
        if kw["stage_name"] != "pr-1":
            return _pass_cycle()
        pr1_cycles["n"] += 1
        return _pass_cycle() if pr1_cycles["n"] == 1 else _fail_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    def tail_fn(**kw):
        stage = kw["stage_name"]
        tail_calls.append(stage)
        if stage == "pr-1":
            return TailResult(stage_name=stage, status=NEEDS_REVIEW,
                              reason="sync resolved a substantive merge conflict")
        return _tail_ok(stage)

    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "failed"
    assert pr1_cycles["n"] == 2
    assert tail_calls.count("pr-1") == 1  # the final stage is never retried once review itself fails


def test_a_substantive_resync_clears_the_stale_ledger_progress(tmp_path, monkeypatch):
    """Without clearing the checkpoint, a resumed `run_pr_cycle_fn` could
    see the OLD run's "review already passed" progress and skip the very
    re-review this mechanism exists to force."""
    from reasona import ledger
    from reasona.final_phase import NEEDS_REVIEW, TailResult

    cleared = []
    monkeypatch.setattr(ledger, "clear_progress", lambda workdir, plan_name, stage_name: cleared.append(stage_name))

    def cycle_fn(**kw):
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    def tail_fn(**kw):
        stage = kw["stage_name"]
        if stage == "pr-1" and "pr-1" not in cleared:
            return TailResult(stage_name=stage, status=NEEDS_REVIEW,
                              reason="sync resolved a substantive merge conflict")
        return _tail_ok(stage)

    _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    assert cleared == ["pr-1"]


def test_a_blocked_tail_blocks_the_unit_and_skips_its_dependents(tmp_path):
    """A unit whose merge was refused did not ship, so anything depending on
    its contract is reviewing against something that is not on main. The
    unit itself reports `blocked`, not `failed` -- its code was never
    judged deficient, something outside code-quality judgment (here: an
    unresolved sync conflict) stopped it."""
    cycle_fn, ship_fn = _recorder()

    def tail_fn(**kw):
        return _tail_blocked(kw["stage_name"]) if kw["stage_name"] == "pr-1" else _tail_ok(kw["stage_name"])

    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "blocked", "pr-2": "skipped", "pr-3": "skipped"}
    assert "merge conflict" in result.outcomes[0].reason


def test_a_required_check_refusal_blocks_only_the_unit_that_hit_it(tmp_path, monkeypatch):
    """`[key: skipped-required]` decided the refusal is scoped to the UNIT
    and never propagated: a required check stuck this way is nearly always
    a GitHub-side outage, so a later unit must evaluate it for itself
    rather than inherit this verdict.

    Driven through the REAL `run_final_stage()` for pr-1, with only the
    remote seams stubbed, so this covers the conversion as well as the
    propagation -- a `GhReviewResult(passed=False)` has to become a
    `blocked` TailResult before `run_plan` can scope anything. Asserting
    on `run_gh_review()`'s own return alone would still pass if that
    conversion, or this scheduler, aborted the whole run instead: an
    exception escaping the unit's future takes every other unit's
    collected outcome with it (`unit_crash_outcome()`), which is exactly
    what pr-3 reaching `shipped` here rules out."""
    from reasona import final_phase
    # The refusal verbatim, from the module that pins it against the code
    # that builds it -- one edit point if that wording ever moves.
    from tests.test_ci_infra_failure import REQUIRED_REFUSAL
    from tests.test_final_phase import _stub

    _stub(monkeypatch, gh_review_passed=False, gh_review_reason=REQUIRED_REFUSAL)

    # pr-2 still depends on pr-1; pr-3 is cut loose from it, the same
    # variant `test_an_independent_unit_still_runs_after_a_sibling_fails`
    # uses -- one plan carrying a dependent and an independent at once.
    plan = MIXED_PLAN.replace("    depends_on: [1]\n    files: [services/api/ingest.py]",
                              "    files: [services/api/ingest.py]")
    cycle_fn, ship_fn = _recorder()

    def tail_fn(**kw):
        if kw["stage_name"] != "pr-1":
            return _tail_ok(kw["stage_name"])
        return final_phase.run_final_stage(**kw)

    result = _run(tmp_path, cycle_fn, ship_fn, plan=plan, ship=True, final_stage_fn=tail_fn)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "blocked", "pr-2": "skipped", "pr-3": "shipped"}
    # The refusal itself, verbatim -- naming the check rather than a
    # generic stall, and NOT `unit_crash_outcome()`'s `unit crashed: ...`
    # wrapper. That wrapper is the scheduler's safety net for an exception
    # escaping the unit's future, and it also reports `blocked`, so the
    # status alone cannot tell a returned refusal from a raised one.
    blocked = next(o for o in result.outcomes if o.stage_name == "pr-1")
    assert blocked.reason == REQUIRED_REFUSAL


def test_the_tail_receives_the_units_type_for_the_squash_title(tmp_path):
    cycle_fn, ship_fn = _recorder()
    seen = {}

    def tail_fn(**kw):
        seen[kw["stage_name"]] = (kw["unit_type"], kw["merge"])
        return _tail_ok(kw["stage_name"])

    _run(tmp_path, cycle_fn, ship_fn, ship=True, merge=True, final_stage_fn=tail_fn)
    assert seen["pr-1"][1] is True


def test_gh_review_max_wait_seconds_reaches_the_final_stage(tmp_path):
    cycle_fn, ship_fn = _recorder()
    seen = {}

    def tail_fn(**kw):
        seen[kw["stage_name"]] = kw["gh_review_max_wait_seconds"]
        return _tail_ok(kw["stage_name"])

    _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn, gh_review_max_wait_seconds=120)
    assert seen["pr-1"] == 120


# --- job > 1: concurrent unit dispatch ---------------------------------------

def test_job_greater_than_one_runs_independent_units_concurrently(tmp_path):
    """pr-2 and pr-3 both depend only on pr-1 -- independent of each other --
    so with `job=2` both should be in flight at once. A `threading.Barrier`
    both must reach proves it: if they ran sequentially, the first one
    would block on the barrier forever (nothing else would ever call
    `cycle_fn` to reach it), and the barrier times out with an exception --
    this is not a timing-based flake, it is a real deadlock unless both
    threads are actually alive at once.
    """
    import threading

    barrier = threading.Barrier(2, timeout=5)
    order = []
    lock = threading.Lock()

    def cycle_fn(**kw):
        with lock:
            order.append(kw["stage_name"])
        if kw["stage_name"] in ("pr-2", "pr-3"):
            barrier.wait()
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, job=2)
    assert result.passed
    assert order[0] == "pr-1"  # the dependency still ran first
    assert set(order[1:]) == {"pr-2", "pr-3"}


def test_job_one_keeps_units_strictly_sequential(tmp_path):
    """Sanity check for the test above: with a cap of 1 (still available
    via `--job 1` even though the CLI's own default is now 12), pr-2 and
    pr-3 do NOT run concurrently -- proving the barrier test actually
    distinguishes the two cases rather than passing regardless."""
    import threading

    barrier = threading.Barrier(2, timeout=0.3)
    broke = []

    def cycle_fn(**kw):
        if kw["stage_name"] in ("pr-2", "pr-3"):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                broke.append(kw["stage_name"])
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    _run(tmp_path, cycle_fn, ship_fn, job=1)
    assert broke  # at least one of them timed out waiting for a peer that never came


def test_job_one_ignores_a_wider_live_value(tmp_path, monkeypatch):
    """Fixed-int branch (§3.108): an explicit `job=1` is a cap the
    scheduler never re-reads, whatever `reasona.yml`, an env var or a pin
    says -- `run_plan()`'s own docstring's promise. `_live_job()` stands in
    for all three layers at once by answering `resolve_option()` directly;
    the widened `3` it returns must never reach `_run_units_concurrently()`,
    so pr-2/pr-3 (siblings, both ready together on `FAN_PLAN`) still do not
    run concurrently -- same barrier shape as the test above."""
    import threading

    barrier = threading.Barrier(2, timeout=0.3)
    broke = []
    _live_job(monkeypatch, {"value": 3})

    def cycle_fn(**kw):
        if kw["stage_name"] in ("pr-2", "pr-3"):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                broke.append(kw["stage_name"])
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    _run(tmp_path, cycle_fn, ship_fn, plan=FAN_PLAN, job=1)
    assert broke  # at least one of them timed out waiting for a peer that never came


def test_job_three_ignores_a_narrower_live_value(tmp_path, monkeypatch):
    """Fixed-int branch (§3.108), the shrinking direction: an explicit
    `job=3` (`N > 1`) is the cap the scheduler uses verbatim, and a
    narrower live value never overrides it. `_live_job()` answers `1` for
    every read; if that reached the scheduler, pr-2/pr-3 (siblings on
    `FAN_PLAN`) could never meet at the barrier below. They do, because
    the fixed `3` wins."""
    import threading

    barrier = threading.Barrier(2, timeout=5)
    _live_job(monkeypatch, {"value": 1})

    def cycle_fn(**kw):
        if kw["stage_name"] in ("pr-2", "pr-3"):
            barrier.wait()
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, plan=FAN_PLAN, job=3)
    assert result.passed


def test_a_job_below_one_is_floored_to_one(tmp_path):
    """A cap under `1` dispatches one unit at a time, never nothing.
    Without the floor, `len(in_flight) < job` is false forever: no unit is
    ever submitted, and a plan that already passed the cycle check dies on
    `PlanError("internal: no unit became ready this round")` -- a
    broken-invariant message for what is really an operator's own
    `--job 0` or `run_plan: job: 0`."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, job=0)
    assert result.passed
    assert [o.stage_name for o in result.outcomes] == ["pr-1", "pr-2", "pr-3"]


def test_job_one_result_order_matches_topological_order(tmp_path):
    """`result.outcomes` is settled into a pre-sized list indexed by the
    plan's own topological order (`index_of`), never appended in dispatch
    order -- so a cap of `1`, on a plan whose units fan out, reports them
    in that same order. The `N > 1` case is the sibling test below; this
    one pins that the property does not quietly come from dispatch order
    happening to be topological whenever only one unit runs at a time."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=FAN_PLAN, job=1)
    assert result.passed
    assert [o.stage_name for o in result.outcomes] == ["pr-1", "pr-2", "pr-3", "pr-4"]


def test_job_greater_than_one_result_order_matches_topological_order(tmp_path):
    """`result.outcomes` stays in the plan's own topological order
    regardless of which concurrently-dispatched unit actually finishes
    first -- callers (e.g. `PlanRunResult.render()`) read this list
    positionally and must not see it reordered by completion timing."""
    import time

    def cycle_fn(**kw):
        if kw["stage_name"] == "pr-3":
            time.sleep(0.05)  # finishes AFTER pr-2 despite starting around the same time
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, job=2)
    assert [o.stage_name for o in result.outcomes] == ["pr-1", "pr-2", "pr-3"]


def test_job_greater_than_one_still_respects_dependency_order(tmp_path):
    """A unit's dependency must actually have shipped before it is
    dispatched, even when there is a free concurrency slot -- job>1 must
    not turn `depends_on` into a hint."""
    import threading

    started = []
    lock = threading.Lock()

    def cycle_fn(**kw):
        with lock:
            started.append(kw["stage_name"])
        if kw["stage_name"] == "pr-1":
            return _fail_cycle()  # pr-1 fails to ship
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, job=3)
    assert started == ["pr-1"]  # pr-2/pr-3 never dispatched -- both skip on pr-1's failure
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "failed", "pr-2": "skipped", "pr-3": "skipped"}


@pytest.mark.parametrize(("a", "b", "shares"), [
    (["crates/x/src/"], ["crates/x/src/main.rs"], True),   # a directory holds the file
    (["crates/x/src"], ["crates/x/src/main.rs"], True),    # so does one without the slash
    (["crates/x/src/*.rs"], ["crates/x/src/lib.rs"], True),  # so does a glob
    (["docs/*.md"], ["docs/a.md"], False),                  # a shared doc runs concurrently
    (["Makefile"], ["Makefile"], False),                    # so does an extensionless file
    (["crates/x/src/"], ["crates/y/src/lib.rs"], False),    # nothing shared
])
def test_a_directory_or_glob_entry_shares_the_source_it_covers(tmp_path, a, b, shares):
    """64-plan: `crates/x/src/` has no extension, so two units editing
    the same source file under it ran concurrently."""
    (tmp_path / "crates" / "x" / "src").mkdir(parents=True)
    (tmp_path / "Makefile").write_text("all:\n")
    unit = lambda files: SimpleNamespace(unit=SimpleNamespace(files=files))
    assert orchestrate._at_source_cap(unit(a), [unit(b)], 1, tmp_path) is shares


#: `SHARED_FILE_PLAN` with pr-2 and pr-3 sharing an extensionless file.
SHARED_MAKEFILE_PLAN = SHARED_FILE_PLAN.replace("crates/flow/src/shared.rs", "Makefile")


def test_units_sharing_only_an_extensionless_file_run_concurrently(tmp_path):
    """project-d plan 05: two units sharing `Makefile` alone were
    serialized, since an extensionless entry read as a directory. The
    repository holds it as a file, so both must reach the barrier."""
    import threading

    barrier = threading.Barrier(2, timeout=5)

    def cycle_fn(**kw):
        if kw["stage_name"] in ("pr-2", "pr-3"):
            barrier.wait()
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    repo = _repo(tmp_path)
    (repo / "Makefile").write_text("all:\n")
    result = _run(tmp_path, cycle_fn, ship_fn, plan=SHARED_MAKEFILE_PLAN, workdir_override=repo, job=2)
    assert result.passed


def test_units_sharing_an_extensionless_path_not_yet_in_the_tree_serialize(tmp_path):
    """The same plan with no `Makefile` in the repository: the entry may
    be a directory a unit creates, so under a `shared_source_job` of 1 the
    two never overlap."""
    import threading

    lock = threading.Lock()
    running: set[str] = set()
    overlapped = threading.Event()

    def cycle_fn(**kw):
        name = kw["stage_name"]
        with lock:
            if running & {"pr-2", "pr-3"}:
                overlapped.set()
            running.add(name)
        if name in ("pr-2", "pr-3"):
            import time

            time.sleep(0.05)  # give a real concurrency bug time to manifest
        with lock:
            running.discard(name)
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(
        tmp_path, cycle_fn, ship_fn, plan=SHARED_MAKEFILE_PLAN, job=2,
        workdir_override=_repo_with_shared_source_job(tmp_path, 1),
    )
    assert result.passed
    assert not overlapped.is_set()


def test_job_greater_than_one_never_overlaps_units_sharing_a_source_file(tmp_path):
    """B-3 (an implicit DAG edge): pr-2 and pr-3 both declare
    `crates/flow/src/shared.rs` and have NO `depends_on` edge between each
    other (only on pr-1) -- readiness alone would let `job=2` dispatch them
    concurrently, which is exactly the case the barrier in
    `test_job_greater_than_one_runs_independent_units_concurrently` proves
    happens for units that do NOT share a file. Here the barrier must NOT
    be reached by both at once -- if the scheduler dispatched them
    concurrently, the barrier would succeed and this test would incorrectly
    pass, so the assertion is on ORDER: one must fully finish (reach the
    `order` list) before the other starts."""
    import threading

    order = []
    lock = threading.Lock()
    overlap_detected = threading.Event()
    currently_running = set()

    def cycle_fn(**kw):
        name = kw["stage_name"]
        with lock:
            order.append(name)
            if name in ("pr-2", "pr-3"):
                if currently_running & {"pr-2", "pr-3"} - {name}:
                    overlap_detected.set()
                currently_running.add(name)
        if name in ("pr-2", "pr-3"):
            import time

            time.sleep(0.05)  # give a real concurrency bug time to manifest
        with lock:
            currently_running.discard(name)
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(
        tmp_path, cycle_fn, ship_fn, plan=SHARED_FILE_PLAN, job=2,
        workdir_override=_repo_with_shared_source_job(tmp_path, 1),
    )
    assert result.passed
    assert not overlap_detected.is_set()
    assert order[0] == "pr-1"
    assert set(order[1:]) == {"pr-2", "pr-3"}


def _repo_with_shared_source_job(tmp_path, cap: int):
    repo = _repo(tmp_path)
    with (repo / ".reasona" / "reasona.yml").open("a") as f:
        f.write(f"run_plan:\n  shared_source_job: {cap}\n")
    return repo


def test_units_sharing_a_source_file_run_at_once_by_default(tmp_path):
    """`shared_source_job` defaults to 3: pr-2 and pr-3 share
    `crates/flow/src/shared.rs` and must both reach the barrier."""
    import threading

    barrier = threading.Barrier(2, timeout=5)

    def cycle_fn(**kw):
        if kw["stage_name"] in ("pr-2", "pr-3"):
            barrier.wait()
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, plan=SHARED_FILE_PLAN, job=2)
    assert result.passed


#: `SHARED_FILE_PLAN` with four editors of the shared file.
FOUR_EDITORS_PLAN = SHARED_FILE_PLAN.replace(
    "---\n\n## PR 1",
    "  - index: 4\n    title: \"third editor\"\n    depends_on: [1]\n"
    "    files: [crates/flow/src/shared.rs]\n"
    "  - index: 5\n    title: \"fourth editor\"\n    depends_on: [1]\n"
    "    files: [crates/flow/src/shared.rs]\n---\n\n## PR 1",
) + "\n## PR 4: third editor\n\n- [ ] edit it\n\n## PR 5: fourth editor\n\n- [ ] edit it\n"


def test_no_more_than_shared_source_job_units_edit_one_file_at_once(tmp_path):
    """With `job` room for all four editors, the fourth waits until one of
    the first three finishes."""
    import threading
    import time

    lock = threading.Lock()
    running: set[str] = set()
    arrivals: list[str] = []
    peak = {"n": 0}
    barrier = threading.Barrier(3, timeout=5)

    def cycle_fn(**kw):
        name = kw["stage_name"]
        if name == "pr-1":
            return _pass_cycle()
        with lock:
            running.add(name)
            arrivals.append(name)
            peak["n"] = max(peak["n"], len(running))
            first_three = len(arrivals) <= 3
        if first_three:
            barrier.wait()
        time.sleep(0.05)  # give a fourth dispatch time to overlap
        with lock:
            running.discard(name)
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, plan=FOUR_EDITORS_PLAN, job=4)
    assert result.passed
    assert peak["n"] == 3


def test_the_open_pr_blocker_applies_under_the_concurrent_scheduler_too(tmp_path, monkeypatch):
    """`_run_units_concurrently()`'s own shipped/blocked pre-checks
    (`_resolve_immediately()`) are the only ones this project has (§3.108)
    -- the untracked-open-PR guard must fire there, for every `job`
    value, this one included."""
    from reasona import gh_pr

    reference = gh_pr.plan_unit_reference("testplan", "1")
    monkeypatch.setattr(
        gh_pr, "list_open_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(4, "https://gh/pr/4", f"## Plan reference\n\n{reference}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, job=2)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "blocked"
    assert "pr-1" not in {c["stage_name"] for c in cycle_fn.calls}


def test_run_plan_job_flag_reaches_orchestrate(tmp_path, monkeypatch):
    """`--job` still wins on the live-resolver branch (§3.108): `cli.py`
    passes `run_plan()` the branch selector (`job=None`), never the flag's
    own value, and pins it instead -- observed here via `config_file.
    resolve_option()`, the same read `_run_units_concurrently()` makes at
    every scheduling round."""
    from reasona.cli import main

    plan, workdir = _cli_plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["job"] = kw["job"]
        # `project_cfg` names a WIDER `job` than the flag -- the pin must
        # still win over the file it is re-read beside, not just over the
        # default, or the flag would be advisory on a real repo that also
        # configures `run_plan: job:`.
        seen["resolved"] = config_file.resolve_option(
            config_file.RUN_PLAN, "job",
            project_cfg={"run_plan": {"job": 9}}, global_cfg={}, env={},
        )
        from reasona.orchestrate import PlanRunResult, UnitOutcome
        return PlanRunResult(outcomes=[UnitOutcome(stage_name="pr-1", profile="rust-dev", status="shipped", reason="ok")])

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)
    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--job", "3"])
    assert rc == 0
    assert seen["job"] is None
    assert seen["resolved"] == 3


def _cli_plan(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    return plan, workdir


# --- stopping early with until_pr --------------------------------------------

LINEAR_PLAN = """\
---
plan: linear
pr_units:
  - index: 1
    title: "step one"
  - index: 2
    title: "step two"
    depends_on: [1]
  - index: 3
    title: "step three"
    depends_on: [2]
---

## PR 1: step one

- [ ] x

## PR 2: step two

- [ ] x

## PR 3: step three

- [ ] x
"""


def test_until_pr_keeps_only_the_named_unit_s_own_dependency_closure(tmp_path):
    """`MIXED_PLAN` forks at pr-1 into pr-2 and pr-3, neither depending on
    the other. Naming the FORK POINT itself needs no other index: nothing
    downstream of pr-1 was asked for on either branch, so there is nothing
    left half-decided."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, until_pr=["1"])
    assert [c["stage_name"] for c in cycle_fn.calls] == ["pr-1"]
    assert {o.stage_name for o in result.outcomes} == {"pr-1"}


def test_until_pr_on_a_linear_chain_drops_only_what_comes_after(tmp_path):
    """A plain single-branch plan: stopping at pr-2 correctly excludes pr-3
    with no error -- pr-3 is downstream of the NAMED unit itself (not
    merely a sibling sharing an ancestor with it), which is exactly what
    `--until-pr` is for."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=LINEAR_PLAN, until_pr=["2"])
    assert [c["stage_name"] for c in cycle_fn.calls] == ["pr-1", "pr-2"]
    assert {o.stage_name for o in result.outcomes} == {"pr-1", "pr-2"}


def test_until_pr_naming_only_one_branch_of_a_fork_raises(tmp_path):
    """`MIXED_PLAN`: pr-2 and pr-3 both depend on pr-1 but not on each
    other. Naming only pr-2 leaves pr-3 -- a sibling sharing a `depends_on`
    path with the closure via pr-1 -- neither included nor accounted for
    as pr-2's own downstream. This must be an error, not a silent guess
    about whether pr-3 should run."""
    cycle_fn, ship_fn = _recorder()
    with pytest.raises(PlanError, match="until-pr"):
        _run(tmp_path, cycle_fn, ship_fn, until_pr=["2"])


def test_until_pr_half_named_error_suggests_skipping_the_stray_branch(tmp_path):
    cycle_fn, ship_fn = _recorder()
    with pytest.raises(PlanError, match=r"--skip-pr 3"):
        _run(tmp_path, cycle_fn, ship_fn, until_pr=["2"])


def test_until_pr_half_named_error_names_only_the_stray_branch_s_root(tmp_path):
    """pr-4 depends on pr-3: skipping pr-3 drops pr-4 too, so the hint
    names pr-3 alone."""
    plan = MIXED_PLAN.replace(
        "---\n\n", '  - index: 4\n    title: "four"\n    depends_on: [3]\n---\n\n', 1,
    ) + "\n## PR 4: four\n\n- [ ] x\n"
    cycle_fn, ship_fn = _recorder()
    with pytest.raises(PlanError, match=r"--skip-pr 3\.$"):
        _run(tmp_path, cycle_fn, ship_fn, plan=plan, until_pr=["2"])


def test_until_pr_naming_every_branch_of_a_fork_succeeds(tmp_path):
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, until_pr=["2", "3"])
    assert {o.stage_name for o in result.outcomes} == {"pr-1", "pr-2", "pr-3"}


def test_until_pr_with_an_unknown_index_raises(tmp_path):
    cycle_fn, ship_fn = _recorder()
    with pytest.raises(PlanError, match="until-pr"):
        _run(tmp_path, cycle_fn, ship_fn, until_pr=["99"])


def test_skip_pr_lets_until_pr_leave_a_skipped_branch_out(tmp_path):
    """`MIXED_PLAN` forks at pr-1 into pr-2 and pr-3. `--until-pr 2` alone is
    refused because pr-3 is left half-named; skipping pr-3 says on purpose
    that its branch is not part of this run."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, until_pr=["2"], skip_pr=["3"])
    assert [c["stage_name"] for c in cycle_fn.calls] == ["pr-1", "pr-2"]
    assert {o.stage_name for o in result.outcomes} == {"pr-1", "pr-2"}


def test_skip_pr_alone_runs_everything_else(tmp_path):
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, skip_pr=["2"])
    assert {o.stage_name for o in result.outcomes} == {"pr-1", "pr-3"}


def test_skip_pr_also_drops_what_depends_on_the_skipped_unit(tmp_path):
    """pr-3 depends on pr-2: with pr-2 skipped it cannot be built."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=LINEAR_PLAN, skip_pr=["2"])
    assert {o.stage_name for o in result.outcomes} == {"pr-1"}


def test_until_pr_needing_a_skipped_unit_raises(tmp_path):
    """pr-3 depends on pr-2, so it cannot ship while pr-2 is skipped."""
    cycle_fn, ship_fn = _recorder()
    with pytest.raises(PlanError, match="skip-pr"):
        _run(tmp_path, cycle_fn, ship_fn, plan=LINEAR_PLAN, until_pr=["3"], skip_pr=["2"])
    assert cycle_fn.calls == []


def test_skip_pr_with_an_unknown_index_raises(tmp_path):
    cycle_fn, ship_fn = _recorder()
    with pytest.raises(PlanError, match="skip-pr"):
        _run(tmp_path, cycle_fn, ship_fn, skip_pr=["99"])


# --- graceful stop (`reasona stop`) --------------------------------------

def test_a_pending_stop_marks_every_unit_stopped_without_dispatching(tmp_path):
    """`reasona stop` issued before the run even starts -- no unit is
    ever dispatched, every one is reported `stopped` (not `blocked`/
    `failed`), and the one-shot marker is cleared once honored."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.request_stop(repo, "testplan", reason="checking something")

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=repo)

    assert cycle_fn.calls == []
    assert {o.status for o in result.outcomes} == {"stopped"}
    assert "checking something" in result.outcomes[0].reason
    assert ledger.stop_requested(repo, "testplan") is None


def test_stop_requested_mid_run_stops_before_the_next_unit(tmp_path):
    """A stop requested WHILE the first unit is dispatching still lets that
    unit finish normally -- it only suppresses units not yet started."""
    from reasona import ledger

    repo = _repo(tmp_path)
    calls = []

    def cycle_fn(**kw):
        calls.append(kw["stage_name"])
        if kw["stage_name"] == "pr-1":
            ledger.request_stop(repo, "testplan", reason="pausing")
        return _pass_cycle()

    _, ship_fn = _recorder()
    result = run_plan(
        workdir=repo, plan_name="testplan", plan_text=MIXED_PLAN, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
    )

    assert calls == ["pr-1"]  # pr-1 ran to completion; pr-2/pr-3 never dispatched
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert statuses["pr-2"] == "stopped" and statuses["pr-3"] == "stopped"


def test_a_stop_that_lands_during_review_holds_the_unit_before_its_ship_stage(tmp_path):
    """The boundary between "this unit's code is done and clean" and "this
    unit starts creating things on GitHub". A stop honored here leaves no
    issue and no PR behind; one honored a step later leaves both. The
    review/scan loops already check before every cycle, but a unit clean on
    its first cycle passes their last check long before it reaches here."""
    from reasona import ledger

    repo = _repo(tmp_path)

    def cycle_fn(**kw):
        ledger.request_stop(repo, "testplan", reason="pausing")
        return _pass_cycle()

    _, ship_fn = _recorder()
    result = run_plan(
        workdir=repo, plan_name="testplan", plan_text=MIXED_PLAN, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ship=True,
        final_stage_fn=lambda **kw: pytest.fail("must not enter the ship stage"),
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
    )

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "stopped", "pr-2": "stopped", "pr-3": "stopped"}


def test_a_drain_lets_the_in_flight_unit_ship_and_starts_no_other(tmp_path):
    """`stop --drain`: the unit already running finishes all the way --
    through its ship stage, which a plain stop holds it before -- and no
    unit not yet started is submitted."""
    from reasona import ledger

    repo = _repo(tmp_path)
    calls = []

    def cycle_fn(**kw):
        calls.append(kw["stage_name"])
        ledger.request_stop(repo, "testplan", mode=ledger.StopMode.DRAIN)
        return _pass_cycle()

    _, ship_fn = _recorder()
    result = run_plan(
        workdir=repo, plan_name="testplan", plan_text=MIXED_PLAN, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ship=True, final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
    )

    assert calls == ["pr-1"]
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert statuses["pr-2"] == "stopped" and statuses["pr-3"] == "stopped"
    assert ledger.stop_requested(repo, "testplan") is None


def test_stop_under_job_greater_than_one_only_suppresses_unsubmitted_units(tmp_path):
    """Same behavior under the concurrent scheduler: a stop requested while
    pr-1 (the only ready unit at start) is in flight still lets it finish;
    pr-2/pr-3 (which only become ready once pr-1 ships) are never
    submitted."""
    from reasona import ledger

    repo = _repo(tmp_path)

    def cycle_fn(**kw):
        if kw["stage_name"] == "pr-1":
            ledger.request_stop(repo, "testplan", reason="pausing")
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = run_plan(
        workdir=repo, plan_name="testplan", plan_text=MIXED_PLAN, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
        job=2,
    )

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert statuses["pr-2"] == "stopped" and statuses["pr-3"] == "stopped"


def test_stop_after_pr_lets_the_named_closure_finish_and_stops_the_rest(tmp_path):
    """`MIXED_PLAN` forks at pr-1 into pr-2/pr-3. A `targets=["2"]` request
    (as `stop --after-pr 2` would write) resolves to the closure {pr-1,
    pr-2} -- pr-1 already ran, so only pr-2 is still ahead of it and must
    still be submitted; pr-3, outside the closure, must not."""
    from reasona import ledger

    repo = _repo(tmp_path)
    calls = []

    def cycle_fn(**kw):
        calls.append(kw["stage_name"])
        if kw["stage_name"] == "pr-1":
            ledger.request_stop(repo, "testplan", targets=["2"])
        return _pass_cycle()

    _, ship_fn = _recorder()
    result = run_plan(
        workdir=repo, plan_name="testplan", plan_text=MIXED_PLAN, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
    )

    assert calls == ["pr-1", "pr-2"]  # pr-3 never dispatched
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped" and statuses["pr-2"] == "shipped"
    assert statuses["pr-3"] == "stopped"


def test_stop_after_pr_under_job_greater_than_one_only_suppresses_units_outside_the_closure(tmp_path):
    """Same closure-scoped request under the concurrent scheduler: pr-2 (in
    the closure) still gets submitted once pr-1 ships; pr-3 (outside it)
    does not."""
    from reasona import ledger

    repo = _repo(tmp_path)

    def cycle_fn(**kw):
        if kw["stage_name"] == "pr-1":
            ledger.request_stop(repo, "testplan", targets=["2"])
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = run_plan(
        workdir=repo, plan_name="testplan", plan_text=MIXED_PLAN, resolved=_RESOLVED,
        rundir=tmp_path / "run", run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, warm_sessions_fn=_fake_warm_sessions,
        job=2,
    )

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped" and statuses["pr-2"] == "shipped"
    assert statuses["pr-3"] == "stopped"


# --- automatic resume via the ledger -----------------------------------------

def test_a_unit_already_marked_shipped_is_not_redispatched(tmp_path):
    from reasona import ledger

    workdir = _repo(tmp_path)
    ledger.mark_unit_terminal(workdir, "testplan", "pr-1", status="shipped", reason="merged in an earlier run")
    cycle_fn, ship_fn = _recorder()

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)

    assert [c["stage_name"] for c in cycle_fn.calls] == ["pr-2", "pr-3"]
    by_stage = {o.stage_name: o.status for o in result.outcomes}
    assert by_stage == {"pr-1": "shipped", "pr-2": "shipped", "pr-3": "shipped"}


def test_resuming_does_not_re_block_a_dependent_of_a_resumed_unit(tmp_path):
    """pr-2/pr-3 depend on pr-1 -- a pr-1 resumed from the ledger (not
    re-run) must still count as shipped for that dependency check."""
    from reasona import ledger

    workdir = _repo(tmp_path)
    ledger.mark_unit_terminal(workdir, "testplan", "pr-1", status="shipped", reason="merged in an earlier run")
    cycle_fn, ship_fn = _recorder()

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    assert result.passed


def test_a_unit_that_actually_ships_this_run_is_recorded_for_the_next_one(tmp_path):
    from reasona import ledger

    workdir = _repo(tmp_path)
    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    assert ledger.unit_status(workdir, "testplan", "pr-1") == "shipped"
    assert ledger.unit_status(workdir, "testplan", "pr-2") == "shipped"
    assert ledger.unit_status(workdir, "testplan", "pr-3") == "shipped"


def test_a_failed_unit_is_not_marked_shipped_and_is_retried_on_the_next_run(tmp_path):
    from reasona import ledger

    workdir = _repo(tmp_path)
    cycle_fn, ship_fn = _recorder(cycle_by_stage={"pr-1": _fail_cycle()})
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    assert ledger.unit_status(workdir, "testplan", "pr-1") == "failed"

    # a second run must retry pr-1, not skip it
    cycle_fn2, ship_fn2 = _recorder()
    _run(tmp_path, cycle_fn2, ship_fn2, workdir_override=workdir)
    assert [c["stage_name"] for c in cycle_fn2.calls] == ["pr-1", "pr-2", "pr-3"]


# --- per-unit cycle-0 dispatch ------------------------------------------------

def test_each_unit_gets_its_own_worktree_before_cycle0(tmp_path):
    """The bug the whole worktree-per-unit design exists to fix: every unit
    must get a DIFFERENT worktree, dispatched before that unit's own
    review/scan -- never the shared top-level workdir."""
    seen = []

    def ensure_fn(workdir, plan_name, stage_name, *, base):
        seen.append(stage_name)
        return workdir / stage_name, f"reasona/{plan_name}/{stage_name}"

    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn,
        ensure_worktree_fn=ensure_fn, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0,
    )
    assert seen == ["pr-1", "pr-2", "pr-3"]
    workdirs = {c["stage_name"]: c["workdir"] for c in cycle_fn.calls}
    assert len({str(w) for w in workdirs.values()}) == 3  # every unit got a distinct workdir
    assert result.passed


def test_skip_dev_never_calls_the_cycle0_dispatcher(tmp_path):
    cycle_fn, ship_fn = _recorder()

    def _fail_dispatch(**kw):
        pytest.fail("must not dispatch cycle-0 when skip_dev is set")

    result = _run(tmp_path, cycle_fn, ship_fn, skip_dev=True, dispatch_cycle0_fn=_fail_dispatch)
    assert result.passed


def test_skip_dev_still_creates_the_worktree(tmp_path):
    """`skip_dev` only skips the DISPATCH -- a unit's worktree is still
    where review/scan runs against, and `--skip-dev` exists precisely for
    "cycle-0/the worktree was already set up by hand"."""
    seen = []

    def ensure_fn(workdir, plan_name, stage_name, *, base):
        seen.append(stage_name)
        return workdir, f"reasona/{plan_name}/{stage_name}"

    cycle_fn, ship_fn = _recorder()

    def _fail_dispatch(**kw):
        pytest.fail("must not dispatch")

    _run(tmp_path, cycle_fn, ship_fn, skip_dev=True, ensure_worktree_fn=ensure_fn,
         dispatch_cycle0_fn=_fail_dispatch)
    assert seen == ["pr-1", "pr-2", "pr-3"]


def test_an_already_dispatched_unit_is_not_dispatched_again_on_resume(tmp_path):
    from reasona import ledger

    workdir = _repo(tmp_path)
    ledger.mark_dev_dispatched(workdir, "testplan", "pr-1")
    dispatched = []

    def _dispatch(*, workdir, worktree_path, plan_name, plan_text, only_index, **kw):
        dispatched.append(only_index)
        return True, "ok"

    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, dispatch_cycle0_fn=_dispatch)
    assert dispatched == ["2", "3"]  # pr-1's cycle-0 already ran -- not redispatched


def test_a_failing_cycle0_dispatch_blocks_the_unit_without_running_review(tmp_path):
    cycle_fn, ship_fn = _recorder()

    def _fail_dispatch(**kw):
        return False, "dev cycle-0 failed (exit 1): boom"

    result = _run(tmp_path, cycle_fn, ship_fn, dispatch_cycle0_fn=_fail_dispatch)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    # pr-1 blocked before review ever ran; its dependents (pr-2, pr-3) skip
    assert statuses == {"pr-1": "blocked", "pr-2": "skipped", "pr-3": "skipped"}
    assert cycle_fn.calls == []
    assert "boom" in result.outcomes[0].reason


def test_a_failing_cycle0_ci_check_blocks_the_unit_without_running_review(tmp_path):
    """N-A: cycle 0 dispatches the skeleton, then requires the fast CI
    check to be green, else the unit aborts. A skeleton that
    dispatches cleanly and never passes `ci.fast` must still block before
    review ever runs -- same shape as a failing dispatch itself. The
    bounded fix rounds run first (the shared budget's `cycle0` stage); what
    this pins is that they do not turn the abort into a fall-through."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
        "ci:\n"
        "  fast: \"false\"\n"
    )
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "blocked", "pr-2": "skipped", "pr-3": "skipped"}
    assert cycle_fn.calls == []
    assert "cycle-0 CI failed" in result.outcomes[0].reason
    # The failure the unit blocks on is kept whole and named in the reason.
    import re

    kept = re.search(r"\(full output: ([^)]+)\)", result.outcomes[0].reason)
    assert kept and Path(kept.group(1)).is_file()


def test_a_cycle0_ci_check_the_host_keeps_failing_blocks_naming_the_host(tmp_path, monkeypatch):
    """target-repo plan 64 pr-4/pr-14: a full disk failed the
    skeleton's CI and a dev dispatch answered NO_CHANGE. One that persists
    past its rerun is the operator's to clear, not a fix round's."""
    from reasona import ci_fix

    monkeypatch.setattr(ci_fix, "wait_unless_stopped", lambda seconds: False)
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        "ci:\n"
        "  fast: \"echo 'error: No space left on device (os error 28)'; false\"\n"
    )
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)

    reason = result.outcomes[0].reason
    assert result.outcomes[0].status == "blocked"
    assert "No space left on device" in reason and "fix the host" in reason
    assert "fix round" not in reason


def test_ci_checks_pr_skips_the_cycle0_ci_check(tmp_path):
    """The same failing `ci.fast` that blocks a unit under the default
    runs no check at all under `ci.checks: pr`, so review starts."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
        "ci:\n"
        "  fast: \"false\"\n"
        "  checks: pr\n"
    )
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    assert cycle_fn.calls
    assert all("cycle-0 CI failed" not in (o.reason or "") for o in result.outcomes)


def test_every_cycle0_ci_fix_round_is_recorded_in_cycles_log(tmp_path, monkeypatch):
    """Cycle-0's own dispatch reached `cycles.jsonl`; the CI-fix rounds after
    it did not, so how much of `cycle0_cycles` a unit spent could not be
    read back from a run -- asked for on target-repo plan 56, and
    unanswerable. A gate that prints nothing never repeats, so the rounds
    run to the cap."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
        "ci:\n"
        "  fast: \"false\"\n"
    )
    rows = []
    monkeypatch.setattr(orchestrate.cycles_log, "record_dispatch", lambda **kw: rows.append(kw))
    cycle_fn, ship_fn = _recorder()

    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)

    pr1 = [row["cycle"] for row in rows if row["stage"] == "cycle0" and row["stage_name"] == "pr-1"]
    assert pr1 == list(range(1, orchestrate.config_file.RUN_PLAN_DEFAULTS["cycle0_cycles"] + 1))


def test_cycle0_dev_report_reaches_every_ci_fix_round(tmp_path):
    """project-e plan 63 PR 2: cycle-0 dev, barred from running tests, reported
    "regenerate config_hash golden pins (TAS_REGEN_PINS=1 cargo test)". Six
    fix rounds never saw that, and found the pins one failing layer at a
    time."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        "ci:\n"
        "  fast: \"false\"\n"
    )
    report = "FOLLOW_UP_REQUIRED:\n  - regenerate config_hash golden pins (TAS_REGEN_PINS=1)\n"
    prompts = []

    def _role(**kwargs):
        prompts.append(kwargs["prompt"])
        return _fake_run_role(**kwargs)

    cycle_fn, ship_fn = _recorder()
    _run(
        tmp_path, cycle_fn, ship_fn, workdir_override=workdir, plan=MIXED_PLAN,
        dispatch_cycle0_fn=lambda **kw: (True, report), run_role_fn=_role,
    )

    assert prompts
    assert all("TAS_REGEN_PINS=1" in prompt for prompt in prompts)


def test_cycle0_ci_fix_round_without_a_dev_report_adds_none(tmp_path):
    """음성 -- a blank report adds no empty report block."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        "ci:\n"
        "  fast: \"false\"\n"
    )
    prompts = []

    def _role(**kwargs):
        prompts.append(kwargs["prompt"])
        return _fake_run_role(**kwargs)

    cycle_fn, ship_fn = _recorder()
    _run(
        tmp_path, cycle_fn, ship_fn, workdir_override=workdir, plan=MIXED_PLAN,
        dispatch_cycle0_fn=lambda **kw: (True, "  \n"), run_role_fn=_role,
    )

    assert prompts
    assert all(orchestrate.CYCLE0_REPORT_HEADER not in prompt for prompt in prompts)


def test_a_cycle0_that_passes_its_gate_records_no_ci_round(tmp_path, monkeypatch):
    rows = []
    monkeypatch.setattr(orchestrate.cycles_log, "record_dispatch", lambda **kw: rows.append(kw))
    cycle_fn, ship_fn = _recorder()

    _run(tmp_path, cycle_fn, ship_fn)

    assert [row for row in rows if row["stage"] == "cycle0"] == []


def test_cycle0_ci_check_is_a_noop_when_ci_fast_is_unconfigured(tmp_path):
    """The default, no `ci:` key at all -- must not block anything (the
    pre-existing behavior, unaffected unless an operator opts in)."""
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)
    assert result.passed


def test_cycle0_uses_ci_doc_instead_of_ci_fast_when_the_skeleton_is_markdown_only(tmp_path, monkeypatch):
    """The skeleton `dev` just committed at cycle-0 (N-A) gets the same
    source/doc/neither classification as every later fix cycle
    (`pr_cycle._run_dev_fix()`) -- `ci_gate.classify_change()` is mocked
    here (this file's fixtures use no real git state, see `_repo()`'s own
    "not a real git worktree" docstring; `classify_change()` itself is
    unit-tested against real git in test_ci_gate.py)."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
        "ci:\n"
        "  fast: \"false\"\n"
        "  doc: \"false\"\n"
    )
    monkeypatch.setattr(orchestrate.ci_gate, "classify_change", lambda workdir, base: "doc")
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "blocked", "pr-2": "skipped", "pr-3": "skipped"}
    assert cycle_fn.calls == []
    assert "cycle-0 CI failed" in result.outcomes[0].reason  # ci.doc's "false" ran, not ci.fast's


def test_cycle0_skips_the_gate_entirely_when_the_skeleton_is_neither_source_nor_markdown(tmp_path, monkeypatch):
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
        "ci:\n"
        "  fast: \"false\"\n"
        "  doc: \"false\"\n"
    )
    monkeypatch.setattr(orchestrate.ci_gate, "classify_change", lambda workdir, base: "neither")
    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    assert result.passed  # neither ci.fast nor ci.doc ran -- both would have failed if they had


def test_a_cycle0_ci_failure_is_retried_on_the_next_resumed_run(tmp_path):
    """A cycle-0 CI failure must NOT be recorded as `dev_dispatched` --
    otherwise a resumed run would see `dev_already_dispatched() == True`
    and skip cycle-0 (and this gate) entirely, sending the still-broken
    skeleton straight into review."""
    from reasona import ledger

    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
        "ci:\n"
        "  fast: \"false\"\n"
    )
    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)
    assert ledger.dev_already_dispatched(workdir, "testplan", "pr-1") is False


def test_a_failing_worktree_creation_blocks_the_unit(tmp_path):
    cycle_fn, ship_fn = _recorder()

    def _fail_ensure(workdir, plan_name, stage_name, *, base):
        raise RuntimeError("git worktree add failed: disk full")

    result = _run(tmp_path, cycle_fn, ship_fn, ensure_worktree_fn=_fail_ensure)
    assert result.outcomes[0].status == "blocked"
    assert "disk full" in result.outcomes[0].reason
    assert cycle_fn.calls == []


def test_a_shipped_units_worktree_is_removed(tmp_path):
    removed = []

    def _remove(workdir, plan_name, stage_name):
        removed.append(stage_name)
        return ""

    def tail_fn(**kw):
        return _tail_ok(kw["stage_name"])

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn, remove_worktree_fn=_remove)
    assert result.passed
    assert removed == ["pr-1", "pr-2", "pr-3"]
    assert not any("worktree cleanup failed" in o.reason for o in result.outcomes)



@pytest.fixture
def hooks(monkeypatch):
    """Every `lifecycle.run()` a unit makes, in order, with each removal."""
    calls = []
    monkeypatch.setattr(
        orchestrate.lifecycle, "run",
        lambda hook, *, workdir, plan_name, log_base, tree=None: calls.append(
            (hook, tree.stage_name if tree else None, tree.index if tree else None, tree.path if tree else None)
        ),
    )
    return calls


def test_a_new_worktree_gets_its_setup_and_a_merged_one_its_teardown(tmp_path, hooks):
    def _remove(workdir, plan_name, stage_name):
        hooks.append(("removed", stage_name, None, None))
        return ""

    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
        remove_worktree_fn=_remove, job=1,
    )

    assert result.passed
    repo = tmp_path / "repo"
    H = Hook
    assert hooks == [
        (H.WORKTREE_SETUP, "pr-1", "1", repo), (H.WORKTREE_TEARDOWN, "pr-1", "1", repo), ("removed", "pr-1", None, None),
        (H.WORKTREE_SETUP, "pr-2", "2", repo), (H.WORKTREE_TEARDOWN, "pr-2", "2", repo), ("removed", "pr-2", None, None),
        (H.WORKTREE_SETUP, "pr-3", "3", repo), (H.WORKTREE_TEARDOWN, "pr-3", "3", repo), ("removed", "pr-3", None, None),
    ]


def test_a_resumed_worktree_gets_no_setup(tmp_path, hooks):
    from reasona import worktree

    cycle_fn, ship_fn = _recorder()
    repo = _repo(tmp_path)
    worktree.unit_worktree_path(repo, "testplan", "pr-2").mkdir(parents=True)

    _run(tmp_path, cycle_fn, ship_fn, workdir_override=repo, job=1)

    setups = [stage for hook, stage, _, _ in hooks if hook is Hook.WORKTREE_SETUP]
    assert setups == ["pr-1", "pr-3"]


def test_a_unit_that_does_not_merge_gets_no_teardown(tmp_path, hooks):
    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=lambda **kw: _tail_blocked(kw["stage_name"]), job=1,
    )

    assert not result.passed
    assert [hook for hook, *_ in hooks if hook is Hook.WORKTREE_TEARDOWN] == []
    assert [hook for hook, *_ in hooks if hook is Hook.WORKTREE_SETUP] != []


def test_a_shipped_unit_whose_worktree_stays_says_so_in_the_summary(tmp_path):
    """project-a plan 081 pr-3: removing a 28G build tree outran the
    removal timeout, and the half-deleted worktree was left with no line in
    any log. The unit still shipped; the summary names what stayed."""
    def _remove(workdir, plan_name, stage_name):
        return "git worktree remove --force: timed out after 600s" if stage_name == "pr-2" else ""

    def tail_fn(**kw):
        return _tail_ok(kw["stage_name"])

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn, remove_worktree_fn=_remove)

    assert result.passed
    reasons = {o.stage_name: o.reason for o in result.outcomes}
    assert "worktree cleanup failed -- git worktree remove --force: timed out after 600s" in reasons["pr-2"]
    assert "worktree cleanup failed" not in reasons["pr-1"]
    assert "worktree cleanup failed" in result.render()


def test_a_refused_base_sync_is_named_once_in_the_summary(tmp_path, monkeypatch):
    """After each merge the run fast-forwards the operator's checkout. A
    refusal leaves that checkout behind the base, and the closing report
    reads it (`plan_report.stale_references()`), so the summary says so."""
    def fast_forward(workdir, *, base):
        return False, "git merge --ff-only refused: local changes"

    monkeypatch.setattr(orchestrate.final_phase_mod, "fast_forward_base", fast_forward)
    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
    )

    assert result.passed
    text = result.render()
    assert text.count("base sync refused") == 1
    for stage in ("pr-1", "pr-2", "pr-3"):
        assert f"{stage}: git merge --ff-only refused: local changes" in text


def test_a_base_sync_that_went_through_adds_no_line(tmp_path, monkeypatch):
    monkeypatch.setattr(
        orchestrate.final_phase_mod, "fast_forward_base", lambda workdir, *, base: (True, "fast-forwarded"),
    )
    cycle_fn, ship_fn = _recorder()
    result = _run(
        tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
    )

    assert result.passed
    assert "base sync refused" not in result.render()


def test_a_pr_open_units_worktree_is_not_removed(tmp_path):
    """Only an actual MERGED outcome earns cleanup -- PR_OPEN still has an
    open PR pointing at that branch."""
    from reasona.final_phase import PR_OPEN, TailResult

    removed = []

    def _remove(workdir, plan_name, stage_name):
        removed.append(stage_name)
        return ""

    def tail_fn(**kw):
        return TailResult(
            stage_name=kw["stage_name"], status=PR_OPEN, reason="merge not requested",
            pr_url="https://gh/pr/1", ship_decision=_pass_ship(),
        )

    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn, remove_worktree_fn=_remove)
    assert removed == []


def test_plan_upstream_warning_when_plan_not_on_origin_main(tmp_path):
    """B-2 (preflight "plan already merged into base"): a warning, not an
    ABORT."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "a.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    subprocess.run(["git", "branch", "origin/main"], cwd=repo, check=True)

    plan = repo / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("draft, never committed\n")

    warning = orchestrate.plan_upstream_warning(repo, plan, base="origin/main")
    assert warning is not None
    assert "docs/plans/p.md" in warning
    assert "origin/main" in warning


def test_plan_upstream_warning_is_none_when_the_plan_is_already_upstream(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    plan = repo / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("shipped content\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    subprocess.run(["git", "branch", "origin/main"], cwd=repo, check=True)

    assert orchestrate.plan_upstream_warning(repo, plan, base="origin/main") is None


def test_plan_upstream_warning_is_none_when_the_plan_lives_outside_the_workdir(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside_plan = tmp_path / "elsewhere" / "p.md"
    outside_plan.parent.mkdir(parents=True)
    outside_plan.write_text("x\n")
    assert orchestrate.plan_upstream_warning(repo, outside_plan) is None


def _repo_with_bare_origin(tmp_path):
    """A `work` checkout cloned from a REAL bare `origin` -- unlike
    `plan_upstream_warning()`'s own tests, which get away with a plain
    local branch literally named `origin/main`, `_stale_plan_reason()`
    fetches, so it needs an actual remote for `git fetch` to reach."""
    seed, origin, work = (tmp_path / n for n in ("seed", "origin.git", "work"))
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    (seed / "docs").mkdir()
    (seed / "docs" / "p.md").write_text("plan v1\n")
    subprocess.run(["git", "add", "-A"], cwd=seed, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=seed, check=True,
    )
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], cwd=tmp_path, check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], cwd=tmp_path, check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "t"], check=True)
    return origin, work


def _push_from_a_third_clone(tmp_path, origin, name, text):
    """A commit `work` can only learn about via its own fetch -- the same
    third-clone shape `test_up_to_date_fetches_base_before_comparing`
    (`tests/test_final_phase.py`) uses to prove a check actually fetches
    rather than trusting a local ref that happened to be fresh."""
    other = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], cwd=tmp_path, check=True)
    (other / "docs" / "p.md").write_text(text)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "accept plan edit"],
        cwd=other, check=True,
    )
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=other, check=True)


def test_stale_plan_reason_is_none_when_the_local_copy_matches_base(tmp_path):
    _origin, work = _repo_with_bare_origin(tmp_path)
    text = (work / "docs" / "p.md").read_text()
    assert orchestrate._stale_plan_reason(work, str(work / "docs" / "p.md"), text, base="origin/main") is None


def test_stale_plan_reason_is_none_without_a_plan_path(tmp_path):
    _origin, work = _repo_with_bare_origin(tmp_path)
    assert orchestrate._stale_plan_reason(work, None, "anything", base="origin/main") is None


def test_stale_plan_reason_is_none_when_the_plan_is_not_yet_on_base(tmp_path):
    """The ordinary shape of a plan still local to the operator's own
    checkout -- `plan_upstream_warning()`'s own tolerated case, not a
    reason to refuse."""
    _origin, work = _repo_with_bare_origin(tmp_path)
    draft = work / "docs" / "draft.md"
    draft.write_text("not pushed anywhere\n")
    assert orchestrate._stale_plan_reason(work, str(draft), "not pushed anywhere\n", base="origin/main") is None


def test_stale_plan_reason_flags_a_contract_change_accepted_on_a_held_prs_merge(tmp_path):
    """The bug this closes: after a human accepts a held plan-contract edit
    by merging its PR, a rerun that never pulls the top-level checkout
    would otherwise resolve a dependent from the SUPERSEDED contract
    (docs/plans/07-contract-gate.md PR 3, HIGH)."""
    origin, work = _repo_with_bare_origin(tmp_path)
    _push_from_a_third_clone(tmp_path, origin, "other", "plan v2 -- accepted contract edit\n")

    stale_local_text = "plan v1\n"  # work's own checkout, never pulled
    reason = orchestrate._stale_plan_reason(work, str(work / "docs" / "p.md"), stale_local_text, base="origin/main")
    assert reason is not None
    assert "docs/p.md" in reason and "origin/main" in reason


def test_stale_plan_reason_fails_closed_on_a_fetch_failure_despite_a_stale_cached_absence(tmp_path):
    """A cached absence is not proof of a CURRENT remote absence -- a held
    PR could have added the plan and been merged since this checkout's
    last fetch, which is exactly what would explain the fetch itself now
    failing. Regression for the bug where a stale cache that had never
    heard of the plan let a fetch failure fall through to the non-blocking
    `None` instead of failing closed (docs/plans/07-contract-gate.md PR 3,
    HIGH)."""
    _origin, work = _repo_with_bare_origin(tmp_path)
    # `work`'s cached `origin/main` has never heard of this path -- neither
    # locally nor on the remote it last fetched -- exactly the shape the
    # old cached-absence check let a fetch failure slip past on.
    shutil.rmtree(_origin)

    with pytest.raises(PlanError, match="docs/never-fetched.md"):
        orchestrate._stale_plan_reason(
            work, str(work / "docs" / "never-fetched.md"), "text\n", base="origin/main",
        )


def test_run_plan_refuses_a_stale_local_plan(tmp_path):
    origin, work = _repo_with_bare_origin(tmp_path)
    _push_from_a_third_clone(tmp_path, origin, "other", "plan v2\n")

    with pytest.raises(PlanError, match="docs/p.md"):
        run_plan(
            workdir=work, plan_name="p", plan_text="plan v1\n",
            resolved=_RESOLVED, plan_path=str(work / "docs" / "p.md"),
        )


def test_a_merged_github_pr_marks_the_unit_shipped_without_dispatching(tmp_path, monkeypatch):
    """B-4: when the local ledger does not know a unit shipped (a lost or
    `--restart`-cleared ledger), a merged PR on GitHub with the unit's
    exact title is enough to mark it shipped without re-dispatching dev/
    review -- `gh_pr.list_merged_pr_titles()` is fetched ONCE for the whole
    run, not once per unit."""
    from reasona import gh_pr

    fetch_calls = []

    reference = gh_pr.plan_unit_reference("testplan", "1")

    def _fake_list_merged(workdir, **kw):
        fetch_calls.append(1)
        return {"feat: shared contract": [(5, "https://gh/pr/5", f"## Plan reference\n\n{reference}")]}

    monkeypatch.setattr(gh_pr, "list_merged_pr_titles", _fake_list_merged)

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    assert len(fetch_calls) == 1  # one fetch for the whole plan, not per unit
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert "GitHub already shows PR #5" in next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    # pr-1 was never actually dispatched -- only pr-2/pr-3 (which depend on it) were
    assert {c["stage_name"] for c in cycle_fn.calls} == {"pr-2", "pr-3"}


def test_a_merged_pr_with_a_colliding_title_does_not_mark_a_different_unit_shipped(tmp_path, monkeypatch):
    """`build_pr_title()` truncates an overlong subject, so two different
    units can build the identical title. A merged PR with THAT title but a
    `## Plan reference` for some OTHER unit must not be mistaken for this
    unit's own merge -- pr-1 still needs to be dispatched."""
    from reasona import gh_pr

    other_reference = gh_pr.plan_unit_reference("testplan", "99")

    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(5, "https://gh/pr/5", f"## Plan reference\n\n{other_reference}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    # pr-1 was actually dispatched (and shipped via the real cycle, not via
    # a false GitHub-already-merged match against the OTHER unit's PR)
    assert "pr-1" in {c["stage_name"] for c in cycle_fn.calls}
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "GitHub already shows" not in reason


def test_a_merged_pr_with_no_reference_at_all_still_marks_the_unit_shipped(tmp_path, monkeypatch):
    """`build_pr_body()` writes `none` under `## Plan reference` when the PR
    was opened with `plan_name` falsy -- the case a `--restart` run's ship
    stage hits (`orchestrate.py` passes `plan_name=None` there). Such a PR
    carries no per-unit identity to compare against, so a title match must
    still count as this unit's own merge, not be dismissed as unrelated."""
    from reasona import gh_pr

    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(5, "https://gh/pr/5", "## Plan reference\n\nnone")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert "GitHub already shows PR #5" in next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert {c["stage_name"] for c in cycle_fn.calls} == {"pr-2", "pr-3"}


def test_a_referenceless_merged_pr_does_not_mark_a_truncated_title_unit_shipped(tmp_path, monkeypatch):
    """3d218fb: the referenceless fallback trusts the title as identity, but
    `build_pr_title()` truncates an overlong subject -- a title collision
    from truncation alone must not stand in for this unit's own identity.
    Without gating the fallback on `identity is TitleIdentity.UNIQUE`, this
    unit would be marked shipped from a body naming no unit at all, and its
    dev cycle would never dispatch."""
    from reasona import gh_pr

    long_subject = " ".join(f"word{i}" for i in range(30))  # over 100 display columns
    assert gh_pr.title_identity("feat", long_subject) is gh_pr.TitleIdentity.TRUNCATED
    title = gh_pr.build_pr_title("feat", long_subject)

    plan = MIXED_PLAN.replace('    title: "shared contract"', f'    title: "{long_subject}"', 1)

    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {title: [(5, "https://gh/pr/5", "## Plan reference\n\nnone")]},
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=plan)

    # pr-1 was actually dispatched (and shipped via the real cycle, not via
    # a false GitHub-already-merged match against a truncation collision)
    assert "pr-1" in {c["stage_name"] for c in cycle_fn.calls}
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "GitHub already shows" not in reason


def test_a_prefix_merged_pr_with_reference_marks_a_truncated_title_unit_shipped(tmp_path, monkeypatch):
    """Prefix branch of `_shipped_on_github()`: a PR merged before
    `build_pr_title()` truncated carries the full, untruncated subject as its
    key -- the truncated title this run builds is only a prefix of it. The
    body still carries this unit's `plan_unit_reference()`, so it must still
    be recognised as shipped without re-dispatching dev/review."""
    from reasona import gh_pr

    long_subject = " ".join(f"word{i}" for i in range(30))  # over 100 display columns
    assert gh_pr.title_identity("feat", long_subject) is gh_pr.TitleIdentity.TRUNCATED
    full_title = f"feat: {long_subject}"
    truncated = gh_pr.build_pr_title("feat", long_subject)
    assert full_title.startswith(truncated)
    assert full_title != truncated

    plan = MIXED_PLAN.replace('    title: "shared contract"', f'    title: "{long_subject}"', 1)
    reference = gh_pr.plan_unit_reference("testplan", "1")

    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {full_title: [(5, "https://gh/pr/5", f"## Plan reference\n\n{reference}")]},
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=plan)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert "GitHub already shows PR #5" in next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "pr-1" not in {c["stage_name"] for c in cycle_fn.calls}


def test_a_prefix_referenceless_merged_pr_does_not_mark_a_truncated_title_unit_shipped(tmp_path, monkeypatch):
    """Prefix branch + referenceless fallback gated on UNIQUE: a longer,
    untruncated title that merely has this unit's truncated title as a prefix
    must not be mistaken for this unit already shipped when the body carries
    no reference line at all. Without the identity gate, the prefix match
    alone would report the OTHER unit's merged PR as this one already
    shipped."""
    from reasona import gh_pr

    long_subject = " ".join(f"word{i}" for i in range(30))  # over 100 display columns
    assert gh_pr.title_identity("feat", long_subject) is gh_pr.TitleIdentity.TRUNCATED
    full_title = f"feat: {long_subject}"
    truncated = gh_pr.build_pr_title("feat", long_subject)
    assert full_title.startswith(truncated)

    plan = MIXED_PLAN.replace('    title: "shared contract"', f'    title: "{long_subject}"', 1)

    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {full_title: [(5, "https://gh/pr/5", "## Plan reference\n\nnone")]},
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=plan)

    assert "pr-1" in {c["stage_name"] for c in cycle_fn.calls}
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "GitHub already shows" not in reason


def test_a_merged_pr_with_none_reference_marks_the_unit_shipped(tmp_path, monkeypatch):
    """`build_pr_body()` writes `plan `none` -- PR <index>` when `plan_name`
    is falsy -- the `--restart` case. A later resumed run knows the real
    `plan_name` (`testplan`) but must still recognise that merged PR as this
    unit's own via the `none` fallback (the `384-385` branch in
    `_shipped_on_github()`), not dismiss it as unrelated."""
    from reasona import gh_pr

    reference_none = gh_pr.plan_unit_reference("none", "1")
    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(5, "https://gh/pr/5", f"## Plan reference\n\n{reference_none}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "shipped"
    assert "GitHub already shows PR #5" in next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "pr-1" not in {c["stage_name"] for c in cycle_fn.calls}


def test_a_prefix_merged_pr_with_none_reference_does_not_mark_a_truncated_title_unit_shipped(tmp_path, monkeypatch):
    """Same `none` fallback but on the prefix path: a truncated title whose
    full, untruncated form is stored on GitHub, with the body carrying
    `plan `none` -- PR 1` instead of the real plan name. The prefix scan
    widens the title key but must not widen what counts as a match: a
    `none -- PR <index>` body carries strictly less identity than a
    referenceless body (it names no plan, only an index every plan reuses),
    so only exact-key candidates may match on `none`, while prefix-derived
    candidates must match the exact `plan <name> -- PR <index>` line."""
    from reasona import gh_pr

    long_subject = " ".join(f"word{i}" for i in range(30))
    assert gh_pr.title_identity("feat", long_subject) is gh_pr.TitleIdentity.TRUNCATED
    full_title = f"feat: {long_subject}"
    truncated = gh_pr.build_pr_title("feat", long_subject)
    assert full_title.startswith(truncated)
    assert full_title != truncated

    plan = MIXED_PLAN.replace('    title: "shared contract"', f'    title: "{long_subject}"', 1)
    reference_none = gh_pr.plan_unit_reference("none", "1")

    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {full_title: [(5, "https://gh/pr/5", f"## Plan reference\n\n{reference_none}")]},
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, plan=plan)

    assert "pr-1" in {c["stage_name"] for c in cycle_fn.calls}
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "GitHub already shows" not in reason


# --- an OPEN GitHub PR with no local trace: report, never resume ------------

def test_an_untracked_open_pr_blocks_the_unit_without_dispatching(tmp_path, monkeypatch):
    """Neither the ledger nor a local worktree knows about this unit's PR,
    but GitHub shows one already open -- resuming into it (pushing,
    eventually merging) would act on a branch this run cannot verify is
    still safe to touch, so the unit is `blocked` and reported, not
    resumed and not redeveloped."""
    from reasona import gh_pr

    reference = gh_pr.plan_unit_reference("testplan", "1")
    monkeypatch.setattr(
        gh_pr, "list_open_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(4, "https://gh/pr/4", f"## Plan reference\n\n{reference}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-1"] == "blocked"
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "open PR #4" in reason and "https://gh/pr/4" in reason
    assert "pr-1" not in {c["stage_name"] for c in cycle_fn.calls}
    # pr-2/pr-3 depend on pr-1, which never shipped this run -- skipped, not attempted
    assert statuses["pr-2"] == "skipped" and statuses["pr-3"] == "skipped"


def test_an_open_pr_with_a_colliding_title_does_not_block_a_different_unit(tmp_path, monkeypatch):
    """Same identity gate `_shipped_on_github()` uses -- an open PR whose
    title collides but whose body names a DIFFERENT unit must not stop
    this one from being developed normally."""
    from reasona import gh_pr

    other_reference = gh_pr.plan_unit_reference("testplan", "99")
    monkeypatch.setattr(
        gh_pr, "list_open_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(4, "https://gh/pr/4", f"## Plan reference\n\n{other_reference}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    assert "pr-1" in {c["stage_name"] for c in cycle_fn.calls}
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "open PR" not in reason


def test_a_local_worktree_takes_priority_over_an_open_pr_match(tmp_path, monkeypatch):
    """A local worktree is this machine's own, trusted evidence of
    in-progress work -- its mere presence must skip the open-PR check
    entirely and proceed as an ordinary resume, even when GitHub also
    shows a title/body match."""
    from reasona import gh_pr, worktree

    repo = _repo(tmp_path)
    worktree.unit_worktree_path(repo, "testplan", "pr-1").mkdir(parents=True)

    reference = gh_pr.plan_unit_reference("testplan", "1")
    monkeypatch.setattr(
        gh_pr, "list_open_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(4, "https://gh/pr/4", f"## Plan reference\n\n{reference}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=repo)

    assert "pr-1" in {c["stage_name"] for c in cycle_fn.calls}
    reason = next(o.reason for o in result.outcomes if o.stage_name == "pr-1")
    assert "open PR" not in reason


def test_a_merged_match_is_checked_before_the_open_pr_sweep(tmp_path, monkeypatch):
    """A unit can be BOTH: merged already (this exact title/body) and,
    coincidentally, matched by a stale open-PR listing entry (e.g. a
    slightly delayed `gh` index). The merged, terminal signal must win --
    `shipped`, not `blocked`."""
    from reasona import gh_pr

    reference = gh_pr.plan_unit_reference("testplan", "1")
    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(5, "https://gh/pr/5", f"## Plan reference\n\n{reference}")],
        },
    )
    monkeypatch.setattr(
        gh_pr, "list_open_pr_titles",
        lambda workdir, **kw: {
            "feat: shared contract": [(4, "https://gh/pr/4", f"## Plan reference\n\n{reference}")],
        },
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn)

    assert next(o.status for o in result.outcomes if o.stage_name == "pr-1") == "shipped"


# --- session warmup wiring (docs/plans/01-2-session-reuse.md PR 5) ----------

def test_warm_sessions_fn_runs_before_cycle0_for_every_unit(tmp_path):
    order = []

    def warm_fn(**kw):
        order.append(("warm", kw["stage_name"]))
        return True, "ok"

    def cycle0_fn(**kw):
        order.append(("cycle0", kw["stage_name"]))
        return True, "ok"

    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, warm_sessions_fn=warm_fn, dispatch_cycle0_fn=cycle0_fn)

    # MIXED_PLAN has 3 units, dispatched sequentially (job=1) -- each unit's
    # own warm-before-cycle0 ordering must hold, unit by unit.
    assert order == [
        ("warm", "pr-1"), ("cycle0", "pr-1"),
        ("warm", "pr-2"), ("cycle0", "pr-2"),
        ("warm", "pr-3"), ("cycle0", "pr-3"),
    ]


def test_warm_sessions_fn_receives_the_units_own_worktree_repo_and_files(tmp_path):
    captured = []

    def warm_fn(**kw):
        captured.append(kw)
        return True, "ok"

    def fake_ensure_worktree(workdir, plan_name, stage_name, *, base):
        return workdir / "worktrees" / stage_name, f"reasona/{plan_name}/{stage_name}"

    top_level = _repo(tmp_path)
    cycle_fn, ship_fn = _recorder()
    _run(
        tmp_path, cycle_fn, ship_fn, workdir_override=top_level,
        warm_sessions_fn=warm_fn, ensure_worktree_fn=fake_ensure_worktree,
    )

    assert [c["stage_name"] for c in captured] == ["pr-1", "pr-2", "pr-3"]
    assert captured[0]["workdir"] == top_level / "worktrees" / "pr-1"
    assert captured[0]["repo_workdir"] == top_level
    assert captured[0]["files"] == ["crates/core/src/lib.rs"]


def test_a_warmup_failure_blocks_the_unit_and_dispatches_nothing_else(tmp_path):
    def fail_warm(**kw):
        return False, "warmup failed for role 'review' (codex:o1:high): warmup exited 1"

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, warm_sessions_fn=fail_warm)

    outcome = next(o for o in result.outcomes if o.stage_name == "pr-1")
    assert outcome.status == "blocked"
    assert "review" in outcome.reason
    assert "codex:o1:high" in outcome.reason
    # neither cycle-0 nor review/scan ever dispatched for the failed unit
    assert cycle_fn.calls == []
    # its dependents are skipped, not attempted, same as any other blocked unit
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses["pr-2"] == "skipped"
    assert statuses["pr-3"] == "skipped"


def test_a_run_never_clears_stored_sessions_itself(tmp_path):
    """Discarding session state belongs to `restart_units()`, the one place
    that discards a unit's other state too. A run -- any run -- keeps
    resuming whatever it already warmed."""
    from reasona import session_store

    repo = _repo(tmp_path)
    session_store.save_session(
        repo, "testplan", "pr-1", "main", "review", 1, "kept-session-id",
        tool="codex", model="codex:o1:high", warmed_at="2026-08-25T00:00:00Z",
    )

    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=repo)

    stored = session_store.load_session(repo, "testplan", "pr-1", "main", "review", 1)
    assert stored is not None
    assert stored["session_id"] == "kept-session-id"


_CYCLE0_ANSWER_TEXT = "Implemented PR 1: added the thing.\n"


def _cycle0_plan():
    return (
        "---\npr_units:\n  - index: 1\n    title: x\n    files: [crates/a.rs]\n---\n\n"
        "## PR 1: x\n\n- [ ] do it\n"
    )


def test_dispatch_unit_cycle0_resolves_and_threads_the_dev_session(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    captured = {}

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured["session_id"] = session_id
        captured["new_session"] = new_session
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason
    assert captured["session_id"]
    assert captured["new_session"] is True  # dev resolves to claude by default -> creates on this first dispatch

    # A LATER dispatch of the dev role (e.g. a review-cycle fix) must resume
    # the exact session cycle-0 just created, not mint a new one.
    resolved_dev = resolve(
        "dev", project_cfg=config_file.load_project(repo), global_cfg=config_file.load_global(),
    )
    resolution = pr_cycle.resolve_unit_session(
        model=resolved_dev, phase="main", index=1, naming_index=1, workdir=repo, repo_workdir=repo,
        plan_name="testplan", stage_name="pr-1", rundir=tmp_path / "later-run",
    )
    assert resolution.new_session is False
    assert resolution.session_id == captured["session_id"]


def test_cycle0_of_a_unit_the_plan_does_not_hold_works_from_the_unit_given(tmp_path, monkeypatch):
    """A remediation unit is not in the plan document: cycle-0 takes its
    section from the unit itself rather than looking its index up."""
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    prompts = []

    def fake_run_role(*, role, prompt, model, workdir, log_path, **_):
        prompts.append(prompt)
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    unit = PRUnit(index="complete-1", title="Resolve the plan_complete failure", section="## PR complete-1: fix RUSTSEC-1\n")

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-complete-1",
        plan_text=_cycle0_plan(), only_index="complete-1", unit=unit,
    )

    assert ok, reason
    assert "fix RUSTSEC-1" in prompts[0]


def test_cycle0_of_a_unit_missing_from_the_plan_without_one_given_is_refused(tmp_path):
    repo = _repo(tmp_path)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-complete-1",
        plan_text=_cycle0_plan(), only_index="complete-1",
    )

    assert not ok
    assert "complete-1" in reason


def test_a_remediation_unit_hands_its_own_unit_to_cycle0(tmp_path):
    seen = []

    def cycle0(**kw):
        seen.append(kw)
        return True, "ok"

    cycle_fn, _ = _recorder()
    from reasona.orchestrate import _run_units_concurrently

    _, ship_fn = _recorder()
    up = _up("complete-1")
    _run_units_concurrently(
        units=[up], job=1, workdir=_repo(tmp_path), plan_name="testplan", plan_text="",
        resolved=_RESOLVED, log_base=tmp_path / "run", base="origin/main", ship=False, merge=False,
        skip_dev=False, dev_flag=None, gh_review_max_wait_seconds=None,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=cycle0, run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        final_stage_fn=None, sync_cycle_fn=None, warm_sessions_fn=_fake_warm_sessions,
        run_role_fn=_fake_run_role, known={"complete-1"}, merged_pr_titles={}, open_pr_titles={},
        command_scan=object(),
    )

    assert seen[0]["unit"] is up.unit


def test_dispatch_unit_cycle0_logs_to_cycles_log(tmp_path, monkeypatch):
    """Cycle-0 -- a unit's own FIRST dispatch, before review even starts --
    reaches `cycles_log` with the dispatch's own `duration_seconds`, not a
    row assembled from its bare exit code."""
    from reasona import cycles_log
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(
            returncode=0, stderr_tail="", duration_seconds=1.5, started_at=1790917391.0, timed_out=False,
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason
    rows = cycles_log.read_records(repo)
    assert any(
        r["stage"] == "cycle0" and r["duration_seconds"] == 1.5 and r["started_at"] == 1790917391.0 for r in rows
    )


def test_dispatch_unit_cycle0_writes_all_three_artifacts_with_the_logs_own_answer(tmp_path, monkeypatch):
    """Positive case (docs/plans/03-run-log-naming.md PR 3): cycle-0 gets the
    same prompt/answer/log triple every other dispatch has, and the answer
    file carries exactly what the log's own `type: "result"` event carried
    -- not a bespoke, hand-written prompt file and a log with nothing else
    to show for the dispatch."""
    from reasona import ledger
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        # Mirrors `agent.dispatch.run_role()`'s own `_write_prompt_file()`,
        # which writes `prompt_path` unconditionally -- the mock replaces
        # the whole function, so that write has to happen here instead.
        prompt_path.write_text(prompt, encoding="utf-8")
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason

    stage_dir = ledger.unit_dir(repo, "testplan", "pr-1")
    prompt_path = stage_dir / "main-c0-dev-prompt_claude_sonnet_high.txt"
    assert prompt_path.exists()
    assert "- [ ] do it" in prompt_path.read_text(encoding="utf-8")
    assert (stage_dir / "main-c0-dev-log_claude_sonnet_high.log").exists()
    out_path = stage_dir / "main-c0-dev-out_claude_sonnet_high.txt"
    assert out_path.exists()
    assert out_path.read_text(encoding="utf-8") == _CYCLE0_ANSWER_TEXT.strip()


def _cycle0_prompt_and_answer(tmp_path, monkeypatch, config: str) -> tuple[str, tuple[bool, str]]:
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    (repo / ".reasona" / "reasona.yml").write_text(config)
    captured = {}

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured["prompt"] = prompt
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    answer = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=_cycle0_plan(), only_index="1",
    )
    return captured["prompt"], answer


def test_dispatch_unit_cycle0_names_the_configured_ci_gate(tmp_path, monkeypatch):
    """project-e plan 63 PR 2's cycle-0 prompt read "[CI gate]: none configured"
    while `make ci-fast` ran right after it."""
    prompt, _ = _cycle0_prompt_and_answer(
        tmp_path, monkeypatch, 'dev-profile: rust-dev\nci:\n  fast: "make ci-fast"\n',
    )

    assert "[CI gate]: make ci-fast." in prompt


def test_dispatch_unit_cycle0_says_none_when_no_ci_gate_is_configured(tmp_path, monkeypatch):
    prompt, _ = _cycle0_prompt_and_answer(tmp_path, monkeypatch, "dev-profile: rust-dev\n")

    assert "[CI gate]: none configured" in prompt


def test_dispatch_unit_cycle0_returns_dev_report_on_success(tmp_path, monkeypatch):
    """The report is what the CI-fix rounds after it are handed."""
    _, (ok, said) = _cycle0_prompt_and_answer(tmp_path, monkeypatch, "dev-profile: rust-dev\n")

    assert ok
    assert said == _CYCLE0_ANSWER_TEXT.strip()


def test_dispatch_unit_cycle0_resolves_the_dev_model_from_the_repo_not_the_worktree(tmp_path, monkeypatch):
    """The bug this closes: `dispatch_unit_cycle0()` used to resolve the
    dev role's model against `worktree_path` (this unit's own git
    worktree), reading whatever `.reasona/reasona.yml`
    `worktree._sync_reasona_config()` happened to have already copied
    there. A worktree with no synced config yet (or a target repo where
    `.reasona/` is gitignored and the sync has not run for some other
    reason) silently fell back to the hardcoded default model instead of
    the operator's own `dev-models:` config -- with no error, since
    `resolve()` treats a missing project config as just another empty
    layer in its own fallback chain. This test uses a `worktree_path` with
    NO `.reasona/` at all, standing in for that gap, and asserts the
    configured model still wins because it is read from `workdir` (the
    top-level repo) instead."""
    from reasona.agent import dispatch as agent_dispatch

    # Same adapter (claude) as the default -- only the MODEL differs, so
    # this stays on the "claude never pre-warmed, first dispatch creates
    # the session" path the sibling test above already exercises, instead
    # of also triggering a real warmup subprocess for a different adapter.
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text(
        "dev-models:\n  dev: claude:claude-opus-5:high\n"
    )
    worktree = tmp_path / "worktree-with-no-reasona-dir"
    worktree.mkdir()

    plan = _cycle0_plan()

    captured = {}

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured["model"] = model
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=worktree, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason
    assert captured["model"].model == "claude-opus-5"


def test_dispatch_unit_cycle0_reads_dev_dispatch_timeout_from_the_repo(tmp_path, monkeypatch):
    """target-repo plan 52 PR 1: this exact dispatch -- cycle-0's
    dev role -- ran the hardcoded 3600s out with the compile clean and
    every test green, purely for lack of time. `run_plan:
    dev_dispatch_timeout_s` in the TOP-LEVEL repo's `reasona.yml` (never
    the worktree's, same split the model-resolution test above pins) must
    reach the actual dispatch as `limits`."""
    from reasona.agent import dispatch as agent_dispatch

    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("run_plan:\n  dev_dispatch_timeout_s: 9000\n")
    worktree = tmp_path / "worktree-with-no-reasona-dir"
    worktree.mkdir()

    plan = _cycle0_plan()

    captured = {}

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured["limits"] = limits
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=worktree, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason
    assert captured["limits"]["dev_dispatch_timeout_s"] == 9000


def test_dispatch_unit_cycle0_writes_its_log_under_the_stage_name_directory(tmp_path, monkeypatch):
    """cycle-0's own log_dir must match `ledger.unit_dir()` -- the same
    `<plan>/<stage_name>/` shape every later dispatch (review/scan/ship,
    session_store) already uses. A bare `only_index` directory (e.g. `1`
    instead of `pr-1`) splits one PR unit's run history across two
    directories and reopens the cross-plan collision `ledger.py`'s own
    docstring says `stage_name` namespacing exists to prevent."""
    from reasona import ledger
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        prompt_path.write_text(prompt, encoding="utf-8")
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason

    stage_dir = ledger.unit_dir(repo, "testplan", "pr-1")
    assert (stage_dir / "main-c0-dev-prompt_claude_sonnet_high.txt").exists()

    bare_index_dir = ledger.run_dir(repo, "testplan") / "1"
    assert not bare_index_dir.exists()


def test_dispatch_unit_cycle0_reports_a_session_warmup_failure_without_dispatching(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch
    from reasona.agent import warmup

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    dispatched = []

    def fake_run_role(**kw):
        dispatched.append(kw)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    def fake_resolve_unit_session(**kw):
        return warmup.WarmupOutcome(ok=False, tool="claude", spec="claude:sonnet:high", reason="warmup exited 1")

    monkeypatch.setattr(pr_cycle, "resolve_unit_session", fake_resolve_unit_session)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert not ok
    assert "dev" in reason
    assert "claude:sonnet:high" in reason
    assert dispatched == []


def test_dispatch_unit_cycle0_logs_to_cycles_log_on_model_unavailable(tmp_path, monkeypatch):
    """MUST_FIX (review on PR 3): a caller that catches `ModelUnavailableAbort`
    must record the aborted `RoleRunResult` itself -- `pr_cycle.run_pr_cycle()`'s
    own handler states this verbatim ("every raising site skipped its own
    `_log()` call on the way out"). Before this fix, `dispatch_unit_cycle0()`
    returned `(False, exc.reason)` straight out of the `except` block and
    never reached its own `cycles_log.record_dispatch()` call below it, so
    the unit's first dispatch -- a marker-matched, model-unavailable one --
    left no row in `cycles.jsonl` at all."""
    from reasona import cycles_log
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        # A `DispatchKind.MODEL_UNAVAILABLE` classification (a marker
        # match) is what makes `pr_cycle.run_role()` raise
        # `ModelUnavailableAbort` instead of returning a plain result.
        classification = agent_dispatch.DispatchClassification(
            kind=agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="quota exceeded",
        )
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="", classification=classification,
            duration_seconds=2.5, started_at=1790917391.0, timed_out=False,
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert not ok
    assert "quota exceeded" in reason

    rows = cycles_log.read_records(repo)
    row = next(r for r in rows if r["stage"] == "cycle0")
    assert row["role_status"] == "ERROR"
    assert row["duration_seconds"] == 2.5
    assert row["started_at"] == 1790917391.0


def _cycle0_ending_on(tmp_path, monkeypatch, result_event, *, rc):
    """`dispatch_unit_cycle0()` over a dev dispatch whose log ends on
    `result_event`."""
    import json

    from reasona.agent import dispatch as agent_dispatch

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text(json.dumps(result_event) + "\n")
        return agent_dispatch.DispatchResult(returncode=rc, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    return orchestrate.dispatch_unit_cycle0(
        workdir=_repo(tmp_path), worktree_path=tmp_path / "repo", plan_name="testplan", stage_name="pr-1",
        plan_text=_cycle0_plan(), only_index="1",
    )


def test_dispatch_unit_cycle0_does_not_take_a_failed_turn_for_devs_report(tmp_path, monkeypatch):
    """project-d plan 01 pr-6 (2026-09-21): cycle-0 ended on `API Error:
    529 Overloaded`, that text was dev's report, and the unit went to review
    with nothing implemented."""
    ok, reason = _cycle0_ending_on(tmp_path, monkeypatch, {
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "result": "API Error: stream ended before the response completed.",
    }, rc=1)

    assert not ok
    assert "cycle-0" in reason
    assert "stream ended before the response completed" in reason


def test_dispatch_unit_cycle0_takes_the_report_of_a_turn_that_completed(tmp_path, monkeypatch):
    ok, answer = _cycle0_ending_on(tmp_path, monkeypatch, {
        "type": "result", "subtype": "success", "is_error": False, "result": "Implemented the parser.",
    }, rc=0)

    assert ok
    assert answer == "Implemented the parser."


def test_dispatch_unit_cycle0_reports_an_unextractable_answer_as_failure_not_a_silent_success(tmp_path, monkeypatch):
    """Negative case (docs/plans/03-run-log-naming.md PR 3): a cycle-0
    dispatch that exits clean but leaves no extractable answer behind (the
    log itself is missing -- the same "completed a full turn, wrote
    nothing `run_role()` could extract" shape any other role's empty
    dispatch already gets reported as) must be reported as a failure here
    too, not treated as ok because the process exit code alone looked
    clean."""
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        # No log written -- the dispatch produced nothing `run_role()` can
        # extract an answer from, despite a clean exit code.
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert not ok
    assert "cycle-0" in reason


def test_dispatch_unit_cycle0_reports_an_empty_answer_as_failure_not_a_silent_success(tmp_path, monkeypatch):
    """Sibling of the missing-log case above: a log IS present, but its own
    `result` event carries nothing `provider.extract_result()` can turn into
    an answer -- the exact case docs/ARCHITECTURE.md §3.94 names ("the exit
    code was clean but the log held nothing extractable"). This lands on
    `_collect_extracted_text_result()`'s empty-text branch (`RoleStatus.
    INCONCLUSIVE` on a clean exit) rather than the missing-log branch
    (`RoleStatus.ERROR`) the sibling test pins -- both must still be
    reported as a failure here, never as ok."""
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, "")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert not ok
    assert "cycle-0" in reason


def test_dispatch_unit_cycle0_passes_regardless_of_what_the_answer_says(tmp_path, monkeypatch):
    """Negative case (docs/plans/03-run-log-naming.md PR 3): cycle-0 has no
    findings to fix and no prior cycle to compare against, so it must never
    reach `cycle_gate.evaluate()` -- even dev's own free-form account
    accidentally containing text that LOOKS like a review contract
    (`MUST_FIX`/`VERDICT: FAIL`, or a KV block's own `=== <name> RESULT ===`
    header with no `BLOCKING_JSON=`/`NON_BLOCKING_JSON=` line) must not fail
    the dispatch, since cycle-0 is gated on whether an answer was extracted
    at all, never on what it says -- and never on which of
    `finding_adapter.parse_role_output()`'s two branches
    (`parse_text_contract()`/`parse_kv_contract()`) its content happens to
    route through, since the KV branch reports a missing block as
    `role_status=ERROR` and the text branch always reports `COMPLETE`.
    `must_fix_count`/`gate` on the recorded row still reflect what was
    parsed out of that text (diagnostics `memory.derive()` reads the same as
    any other `dev` row, pre-existing and unrelated to this PR) -- the claim
    this test pins is that no `cycles_log.record_decision()` row for
    `stage == "cycle0"` is ever written, i.e. no budget spend, no verdict,
    no escalation."""
    from reasona import cycles_log
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan()
    review_shaped_text = (
        "Implemented the feature.\n\n"
        "MUST_FIX:\n- [HIGH] src/a.rs:10 foo\n\nVERDICT: FAIL\n"
    )

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, review_shaped_text)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )
    assert ok, reason

    rows = cycles_log.read_records(repo)
    dispatch_row = next(r for r in rows if r["stage"] == "cycle0" and r.get("kind") != "decision")
    assert dispatch_row["role_status"] == "COMPLETE"
    assert not any(r["stage"] == "cycle0" and r.get("kind") == "decision" for r in rows)

    # Same claim, the KV branch: an answer whose text happens to carry a
    # `=== <name> RESULT === ` header (finding_adapter._KV_MARKER_RE) with
    # no `BLOCKING_JSON=`/`NON_BLOCKING_JSON=` line routes through
    # `parse_kv_contract()`, which reports that as `role_status=ERROR` --
    # "missing block -> cycle FAIL", the rule an external review skill's
    # malformed output should trip. Cycle-0's own dev answer is prose, not
    # a review contract, so that ERROR must still not fail the dispatch.
    kv_shaped_text = (
        "Implemented the feature, quoting the external skill's own header "
        "while describing it:\n\n=== ext-bugbot RESULT ===\nVERDICT: PASS\n=== END ===\n"
    )

    def fake_run_role_kv(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, kv_shaped_text)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role_kv)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-2",
        plan_text=plan, only_index="1",
    )
    assert ok, reason

    rows = cycles_log.read_records(repo)
    kv_dispatch_row = next(
        r for r in rows
        if r["stage"] == "cycle0" and r.get("stage_name") == "pr-2" and r.get("kind") != "decision"
    )
    assert kv_dispatch_row["role_status"] == "ERROR"
    assert not any(
        r["stage"] == "cycle0" and r.get("stage_name") == "pr-2" and r.get("kind") == "decision"
        for r in rows
    )


def test_a_sibling_tools_merged_pr_is_recognized_under_a_truncated_title():
    """Where the two tools' interop stopped being accidental and started
    costing a duplicate PR. Another PR tool writes the same
    `## Plan reference` identity line with an em dash; read byte-exactly it
    was no reference at all, which routed the body into the referenceless
    fallback -- and that fallback requires `TitleIdentity.UNIQUE`. A unit
    whose subject runs past the title width limit therefore looked
    un-shipped with its PR already merged, and would be developed and
    shipped a second time."""
    from reasona import gh_pr
    from reasona.plan_compile import PRUnit

    long_subject = " ".join(f"word{i}" for i in range(30))
    unit = PRUnit(index="1", title=long_subject, files=[], depends_on=[])
    assert gh_pr.title_identity(*gh_pr.resolve_type_subject(unit)) is gh_pr.TitleIdentity.TRUNCATED

    title = gh_pr.build_pr_title(*gh_pr.resolve_type_subject(unit))
    em_dash_body = "## Plan reference\n\nplan `testplan` — PR 1"
    merged = {title: [(5, "https://gh/pr/5", em_dash_body)]}

    assert orchestrate._shipped_on_github(merged, unit, "testplan") == (5, "https://gh/pr/5")


def test_a_merged_pr_is_matched_under_the_plain_title_style():
    """Under `pr.title: plain` the unit's title is built without a type,
    so a merged `Add caching` PR is this unit's, and a conventional lookup
    of the same listing finds nothing."""
    from reasona import config_file
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="1", title="add caching", files=[], depends_on=[])
    merged = {"Add caching": [(5, "https://gh/pr/5", "## Plan reference\n\nplan `testplan` -- PR 1")]}

    assert orchestrate._shipped_on_github(
        merged, unit, "testplan", title_style=config_file.TitleStyle.PLAIN,
    ) == (5, "https://gh/pr/5")
    assert orchestrate._shipped_on_github(merged, unit, "testplan") == (None, None)


def test_run_plan_reads_the_title_style_to_find_a_merged_pr(tmp_path, monkeypatch):
    from reasona import gh_pr

    repo = _repo(tmp_path)
    with (repo / ".reasona" / "reasona.yml").open("a") as f:
        f.write("pr:\n  title: plain\n")
    reference = gh_pr.plan_unit_reference("testplan", "1")
    monkeypatch.setattr(
        gh_pr, "list_merged_pr_titles",
        lambda workdir, **kw: {"Shared contract": [(5, "https://gh/pr/5", f"## Plan reference\n\n{reference}")]},
    )

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=repo)

    assert "pr-1" not in {c["stage_name"] for c in cycle_fn.calls}
    assert {o.stage_name: o.status for o in result.outcomes}["pr-1"] == "shipped"


def test_a_sibling_tools_merged_pr_for_another_unit_is_not_claimed():
    from reasona import gh_pr
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="1", title="add caching", files=[], depends_on=[])
    title = gh_pr.build_pr_title(*gh_pr.resolve_type_subject(unit))
    merged = {title: [(5, "https://gh/pr/5", "## Plan reference\n\nplan `testplan` — PR 2")]}

    assert orchestrate._shipped_on_github(merged, unit, "testplan") == (None, None)


def test_a_merged_pr_whose_plan_name_differs_only_in_case_is_still_recognized():
    """Same exposure as `find_duplicate_pr`'s, one stage earlier: a case-only
    difference blocking the title fallback makes an already-merged unit read
    un-shipped, and it is developed and shipped a second time."""
    from reasona import gh_pr
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="1", title="add caching", files=[], depends_on=[])
    title = gh_pr.build_pr_title(*gh_pr.resolve_type_subject(unit))
    body = "## Plan reference\n\nplan `TestPlan` -- PR 1"

    assert orchestrate._shipped_on_github(
        {title: [(5, "https://gh/pr/5", body)]}, unit, "testplan",
    ) == (5, "https://gh/pr/5")


def test_a_reference_match_with_no_title_agreement_is_recognized_when_files_corroborate(tmp_path):
    """`generate_pr_summary()` rewrites the PR title from the actual diff,
    so a merged PR's real title can share no words at all with what
    `build_pr_title()` recomputes from the plan's `title:` -- the
    condition observed directly on target-repo plan 53 PR 4
    (merged title "버퍼드 경로 콘텐츠 캡처 배선" vs. the plan's own
    "버퍼드 경로가 검사 대상 본문을 캡처한다"). `pr_titles` never keys
    such a PR under anything this run's `title` would find, so only the
    last-resort reference+files pass (`workdir` given) can recognize it."""
    from reasona import gh_pr
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="4", title="dev fix cycle", files=["src/capture.rs"], depends_on=[])
    reference = gh_pr.plan_unit_reference("53-audit-content-retention-plan", "4")
    body = f"## Plan reference\n\nplan `53-audit-content-retention-plan` -- PR 4\n\n{reference}"
    merged = {"refactor: an entirely unrelated wording": [(1406, "https://gh/pr/1406", body)]}

    result = orchestrate._match_unit_pr(
        merged, unit, "53-audit-content-retention-plan", workdir=tmp_path,
        pr_changed_files_fn=lambda workdir, number: {"src/capture.rs", "src/other.rs"},
    )
    assert result == (1406, "https://gh/pr/1406")


def test_a_reference_match_with_no_files_overlap_is_not_claimed(tmp_path):
    """The reference line alone names a POSITION (`plan_name`, `index`),
    not this unit's CONTENT -- a plan revised in place can repoint one
    index at different work between merges. Without files overlap to
    corroborate, a bare reference match must not be trusted."""
    from reasona import gh_pr
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="4", title="dev fix cycle", files=["src/capture.rs"], depends_on=[])
    reference = gh_pr.plan_unit_reference("53-audit-content-retention-plan", "4")
    body = f"## Plan reference\n\n{reference}"
    merged = {"refactor: an entirely unrelated wording": [(1406, "https://gh/pr/1406", body)]}

    result = orchestrate._match_unit_pr(
        merged, unit, "53-audit-content-retention-plan", workdir=tmp_path,
        pr_changed_files_fn=lambda workdir, number: {"src/unrelated.rs"},
    )
    assert result == (None, None)


def test_the_reference_only_fallback_is_skipped_without_a_workdir():
    """`workdir=None` (the default, matching every pre-existing caller) must
    degrade to exactly the old title-gated behavior -- no `pr_changed_files`
    call, no last-resort match, even for a body that WOULD satisfy it."""
    from reasona import gh_pr
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="4", title="dev fix cycle", files=["src/capture.rs"], depends_on=[])
    reference = gh_pr.plan_unit_reference("53-audit-content-retention-plan", "4")
    body = f"## Plan reference\n\n{reference}"
    merged = {"refactor: an entirely unrelated wording": [(1406, "https://gh/pr/1406", body)]}

    def _boom(workdir, number):
        raise AssertionError("pr_changed_files_fn must not be called without a workdir")

    result = orchestrate._match_unit_pr(
        merged, unit, "53-audit-content-retention-plan", pr_changed_files_fn=_boom,
    )
    assert result == (None, None)


# --- one unit's crash must not discard every other unit's outcome ---------

def test_a_unit_that_raises_becomes_a_blocked_outcome_naming_the_exception():
    """A unit runs inside a future, and an exception left uncaught there
    reaches `fut.result()` and takes the whole run down -- losing every
    other unit's already-collected outcome and the run summary with them.
    Plan 54-2 lost a run this way to a `TypeError` from a null field in a
    reviewer's JSON, after two of its units had already shipped."""
    up = _up("1")
    outcome = orchestrate.unit_crash_outcome(up, TypeError("'NoneType' object is not iterable"))

    assert outcome.status == "blocked"
    assert "TypeError" in outcome.reason
    assert "NoneType" in outcome.reason
    assert outcome.stage_name == "pr-1"


# --- cycle-0 gets fix rounds before it gives the unit back ----------------

def test_a_red_cycle0_check_is_fixed_and_the_unit_proceeds_to_review(tmp_path):
    """The skeleton compiles and leaves one assertion red. Aborting there
    hands a person work that one dev round closes, and it hands it over
    the cheapest signal in the pipeline: a failing assertion is the
    sharpest review input there is, and no reviewer ever saw it.

    Worse, the two actors are split so that neither can act. Cycle-0's
    prompt tells `dev` NOT to run the CI command -- the gate runs it
    afterwards -- so `dev` never learns its own output failed, and the
    abort means review never gets to say so."""
    workdir = _repo(tmp_path)
    marker = workdir / "fixed.flag"
    # Red until the fix dispatch writes the marker, green afterwards.
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "ci:\n"
        f'  fast: "test -f {marker}"\n'
    )
    cycle_fn, ship_fn = _recorder()

    def _fixer(**kwargs):
        marker.write_text("fixed\n")
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, run_role_fn=_fixer)

    assert [o.status for o in result.outcomes if o.stage_name == "pr-1"] == ["shipped"]
    assert cycle_fn.calls  # review ran, which is the point


def test_a_cycle0_check_that_never_goes_green_still_blocks(tmp_path):
    """The negative case: the budget is bounded, and a skeleton that
    cannot be fixed still hands the unit back rather than looping."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "ci:\n"
        '  fast: "false"\n'
    )
    cycle_fn, ship_fn = _recorder()
    attempts = {"n": 0}

    def _useless(**kwargs):
        attempts["n"] += 1
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, run_role_fn=_useless)

    assert result.outcomes[0].status == "blocked"
    assert cycle_fn.calls == []
    # The WHOLE budget, not merely "at most": `<=` would also pass a loop
    # that gave up after one round, which is the other way to strand a
    # unit that one more dispatch would have closed.
    assert attempts["n"] == config_file.RUN_PLAN_DEFAULTS["cycle0_cycles"]


def test_the_cycle0_ci_budget_is_the_operators_to_widen(tmp_path):
    """Measured on project-e plan 55 §PR 7: a unit blocked here with every
    configured cap at 0% used, because this loop counted its rounds in a
    module constant no `reasona.yml` could reach. The two rounds it did
    spend each closed a REAL defect and surfaced the next -- a converging
    loop cut off at a number the operator had no way to raise."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "ci:\n"
        '  fast: "false"\n'
        "run_plan:\n"
        "  cycle0_cycles: 4\n"
    )
    cycle_fn, ship_fn = _recorder()
    attempts = {"n": 0}

    def _useless(**kwargs):
        attempts["n"] += 1
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, run_role_fn=_useless)

    assert result.outcomes[0].status == "blocked"
    assert attempts["n"] == 4


def test_a_cycle0_failure_that_never_changes_stops_before_the_budget_is_gone(tmp_path):
    """A fix ran, the gate re-ran, and the output is byte-identical -- the
    fix changed nothing the check can see, so the rounds after it are the
    same round again. Stop there rather than spending the rest of the
    allowance reproducing it."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "ci:\n"
        '  fast: "echo the-same-failure-every-time && false"\n'
        "run_plan:\n"
        "  cycle0_cycles: 6\n"
    )
    cycle_fn, ship_fn = _recorder()
    attempts = {"n": 0}

    def _useless(**kwargs):
        attempts["n"] += 1
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, run_role_fn=_useless)

    assert result.outcomes[0].status == "blocked"
    # One round spent, then the repeat is seen -- not six.
    assert attempts["n"] == 1
    assert "unchanged" in result.outcomes[0].reason


def test_the_cycle0_ci_budget_is_bounded_by_the_shared_total(tmp_path):
    """Routing through `FixBudget` is what makes `total_fix_cycles` the
    ceiling it was always meant to be: a per-stage cap raised past the
    shared total must not let this one loop spend more than the unit's
    whole allowance."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "ci:\n"
        '  fast: "false"\n'
        "run_plan:\n"
        "  cycle0_cycles: 9\n"
        "  total_fix_cycles: 3\n"
    )
    cycle_fn, ship_fn = _recorder()
    attempts = {"n": 0}

    def _useless(**kwargs):
        attempts["n"] += 1
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, run_role_fn=_useless)

    assert result.outcomes[0].status == "blocked"
    assert attempts["n"] == 3


def test_the_cycle0_fix_dispatch_is_told_what_failed(tmp_path):
    """Re-dispatching with the same prompt reproduces the same no-op --
    the failing output has to reach the role that can act on it, the way
    later stages already feed findings into a fix dispatch."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "ci:\n"
        '  fast: "echo assertion-failed-here && false"\n'
    )
    cycle_fn, ship_fn = _recorder()
    prompts: list[str] = []

    def _spy(**kwargs):
        prompts.append(kwargs.get("prompt", ""))
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, run_role_fn=_spy)

    assert prompts and "assertion-failed-here" in prompts[0]


# A fan of three independent units behind one root, so the number that run
# together is exactly the live `job` cap and nothing else.
FAN_PLAN = """\
---
plan: fan
pr_units:
  - index: 1
    title: "root"
    files: [crates/core/src/lib.rs]
  - index: 2
    title: "leaf a"
    depends_on: [1]
    files: [crates/a/src/x.rs]
  - index: 3
    title: "leaf b"
    depends_on: [1]
    files: [crates/b/src/x.rs]
  - index: 4
    title: "leaf c"
    depends_on: [1]
    files: [crates/c/src/x.rs]
---

## PR 1: root

- [ ] define it

## PR 2: leaf a

- [ ] use it

## PR 3: leaf b

- [ ] use it

## PR 4: leaf c

- [ ] use it
"""


def _live_job(monkeypatch, cell):
    """`config_file.resolve_option` with `job` answered from `cell` -- the
    operator's `reasona.yml` edit, without a file to write."""
    from reasona import config_file

    real = config_file.resolve_option

    def _resolve(scope, name, **kw):
        return cell["value"] if name == "job" else real(scope, name, **kw)

    monkeypatch.setattr(config_file, "resolve_option", _resolve)


def test_raising_job_mid_run_widens_concurrency(tmp_path, monkeypatch):
    """Live-resolver branch only (§3.108: `job=None`) -- `job` is the one
    option an operator wants to change while watching a run: too low
    wastes wall clock, too high floods the machine, and neither is
    knowable until units are actually in flight. A caller-given `job` is
    the cap verbatim, so `job=None` is the only branch that reads the live
    value at all.

    Started at 2 and raised to 3 while the root unit is still running. All
    three leaves must then reach a barrier together, which a cap that never
    moved cannot do -- and neither can a thread pool sized to the starting
    `job`, which is why the pool is sized to the plan instead."""
    import threading

    barrier = threading.Barrier(3, timeout=5)
    cell = {"value": 2}
    _live_job(monkeypatch, cell)

    def cycle_fn(**kw):
        if kw["stage_name"] == "pr-1":
            cell["value"] = 3  # the operator edits reasona.yml here
        if kw["stage_name"] in ("pr-2", "pr-3", "pr-4"):
            barrier.wait()
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, plan=FAN_PLAN, job=None)
    assert result.passed


def test_lowering_job_mid_run_narrows_concurrency(tmp_path, monkeypatch):
    """Live-resolver branch only (§3.108: `job=None`) -- the other
    direction, and the reason the cap is COMPARED against the in-flight
    count rather than consumed from a pool of slot tokens: a lowered cap
    takes effect on units not yet dispatched, with no bookkeeping for
    slots already handed out."""
    import threading

    barrier = threading.Barrier(3, timeout=0.3)
    broke = []
    cell = {"value": 3}
    _live_job(monkeypatch, cell)

    def cycle_fn(**kw):
        if kw["stage_name"] == "pr-1":
            cell["value"] = 2
        if kw["stage_name"] in ("pr-2", "pr-3", "pr-4"):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                broke.append(kw["stage_name"])
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    _run(tmp_path, cycle_fn, ship_fn, plan=FAN_PLAN, job=None)
    assert broke  # the cap dropped before the leaves were dispatched


# --- a re-run starts fresh; a resync inside one run does not ------------------

def test_a_rerun_starts_every_unit_on_a_fresh_budget(tmp_path):
    """target-repo plan 56: PR-5 failed with review 5/8 spent and
    PR-7 blocked with final 6/6 spent. Re-running is the human act that
    says "try again" -- and with the previous run's spend still standing,
    the second run had almost nothing left to spend and would stop in the
    same place. The operator's only recourse was to raise a cap or delete
    the ledger by hand, neither of which is what re-running means.

    `run_pr_cycle()` reads the budget out of the ledger it is resuming
    from, so the reset happens once, at the top of the run, before any
    unit is dispatched."""
    from reasona import ledger

    workdir = _repo(tmp_path)
    ledger.save_progress(
        workdir, "testplan", "pr-1",
        {
            "phase": "review", "review_cycle": 5,
            "budget": {"review_cycles": 5, "total_used": 5},
            "recurrence": {"escalated": 3},
            "review_convergence": {"counts": [9, 7, 3, 3, 9]},
        },
    )
    ledger.mark_unit_terminal(workdir, "testplan", "pr-1", status="failed", reason="not converging")
    seen = {}

    def cycle_fn(**kw):
        # What the real `run_pr_cycle()` would load for this unit.
        seen[kw["stage_name"]] = ledger.load_progress(workdir, "testplan", kw["stage_name"])
        return _pass_cycle()

    _, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir)

    pr1 = seen["pr-1"]
    assert "budget" not in pr1 and "recurrence" not in pr1
    assert "review_convergence" not in pr1
    # Where it got to is not an allowance -- the unit still resumes from
    # its own checkpoint rather than re-reviewing from cycle 1.
    assert pr1["phase"] == "review" and pr1["review_cycle"] == 5


def test_a_resync_inside_one_run_still_drains_the_same_budget(tmp_path):
    """The reset is per RUN, not per dispatch. A substantive resync calls
    `run_pr_cycle()` again inside the same run, and that retry must keep
    draining the pool rather than refill it -- the budget is never reset
    mid-PR, and refilling it per resync round is the defect
    docs/ARCHITECTURE.md 3.23 records."""
    from reasona.cycle_gate import FixBudget
    from reasona.final_phase import NEEDS_REVIEW, TailResult

    carried = []
    spent = FixBudget(review_cycles=3, total_used=3)

    def cycle_fn(**kw):
        carried.append(kw["carried_budget"])
        return CycleResult(verdict="PASS", stage="scan", reason="clean", budget=spent)

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    tail_calls = []

    def tail_fn(**kw):
        stage = kw["stage_name"]
        tail_calls.append(stage)
        if stage == "pr-1" and tail_calls.count("pr-1") == 1:
            return TailResult(stage_name=stage, status=NEEDS_REVIEW, reason="substantive conflict")
        return _tail_ok(stage)

    _run(tmp_path, cycle_fn, ship_fn, ship=True, final_stage_fn=tail_fn)

    assert carried[1] == spent, "the resync retry refilled the pool instead of draining it"


# --- resume sync ------------------------------------------------------------
#
# A resumed unit REUSES the worktree it was cut in
# (`worktree.ensure_unit_worktree()` returns an existing directory
# untouched), so its tree is frozen at whatever `base` pointed at when the
# run that created it started. A fresh unit meets the current base for free
# at cut time; these tests pin that a resumed one is given the same thing
# back, before review looks at its diff.


def _sync_recorder(result=("ok", "in sync"), spend=0):
    from reasona.cycle_gate import FixBudget

    calls = []

    def sync_fn(**kw):
        # `budget` is mutated in place by every real caller, so the call
        # record keeps a copy of what it looked like on ENTRY.
        calls.append({**kw, "budget_at_entry": FixBudget.from_dict(kw["budget"].to_dict())})
        for _ in range(spend):
            kw["budget"].spend("sync")
        status, reason = result
        return status, reason, [], False, False

    sync_fn.calls = calls
    return sync_fn


def _stale_worktree(workdir, stage_name):
    """The directory `worktree.unit_worktree_path()` reports -- its mere
    existence is what tells `_process_unit()` this unit is resuming into a
    tree someone else cut."""
    path = workdir / ".worktrees" / "testplan" / stage_name
    path.mkdir(parents=True)
    return path


def test_a_resumed_units_stale_worktree_is_synced_first(tmp_path):
    workdir = _repo(tmp_path)
    _stale_worktree(workdir, "pr-1")
    cycle_fn, ship_fn = _recorder()
    sync_fn = _sync_recorder()

    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, sync_cycle_fn=sync_fn)

    assert [c["stage_name"] for c in sync_fn.calls] == ["pr-1"], (
        "only the unit whose worktree already existed is resynced"
    )
    assert sync_fn.calls[0]["base"] == "origin/main"


def test_a_failed_resume_sync_warns_and_proceeds(tmp_path):
    """Never a block. The operator is re-running BECAUSE the unit stopped;
    refusing it a second time over a conflict the ship stage already knows
    how to handle leaves them with no way forward at all."""
    workdir = _repo(tmp_path)
    _stale_worktree(workdir, "pr-1")
    cycle_fn, ship_fn = _recorder()
    sync_fn = _sync_recorder(result=("blocked", "sync budget exhausted"))

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, sync_cycle_fn=sync_fn)

    assert result.passed
    assert "pr-1" in [c["stage_name"] for c in cycle_fn.calls]


def test_a_stop_during_the_resume_sync_stops_the_unit(tmp_path):
    workdir = _repo(tmp_path)
    _stale_worktree(workdir, "pr-1")
    cycle_fn, ship_fn = _recorder()
    sync_fn = _sync_recorder(result=("stopped", "stop requested"))

    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, sync_cycle_fn=sync_fn)

    stopped = [u for u in result.outcomes if u.status == "stopped"]
    assert [u.stage_name for u in stopped] == ["pr-1"]
    assert "pr-1" not in [c["stage_name"] for c in cycle_fn.calls]


def test_the_resume_sync_spends_the_units_own_budget(tmp_path):
    """One ceiling bounds the unit, whatever stage spends it. A private
    pool here would let a conflict-heavy restart dispatch dev without
    `total_fix_cycles` ever seeing it."""
    from reasona import ledger
    from reasona.cycle_gate import FixBudget

    workdir = _repo(tmp_path)
    _stale_worktree(workdir, "pr-1")
    ledger.save_progress(
        workdir, "testplan", "pr-1",
        {"phase": "review", "review_cycle": 2, "budget": FixBudget(review_cycles=2, total_used=2).to_dict()},
    )
    carried = []
    checkpointed = []

    def cycle_fn(**kw):
        carried.append(kw["carried_budget"])
        checkpointed.append(ledger.load_progress(workdir, "testplan", kw["stage_name"]))
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    sync_fn = _sync_recorder(spend=1)
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, sync_cycle_fn=sync_fn)

    # The run reset this unit's allowances first (`ledger.reset_allowances()`),
    # so the sync opens on a full one -- and what it spends is what cycle-0
    # and review inherit.
    assert sync_fn.calls[0]["budget_at_entry"] == FixBudget()
    assert carried[0].sync_cycles == 1 and carried[0].total_used == 1
    # ... and it is checkpointed, so review -- which prefers the ledger's own
    # `progress` over the carried budget on a resumed unit -- sees it too.
    assert checkpointed[0]["budget"]["sync_cycles"] == 1


# --- restart_units ----------------------------------------------------------
#
# `--restart` means "keep what shipped, redo the rest from scratch". What it
# has to undo is spread across three places -- the ledger, the local
# worktree, and an open PR on GitHub -- and leaving any one of them behind
# is what made the flag re-develop merged units, or leave a PR pointing at a
# branch the re-run no longer builds on.


def _pr_listing(*entries):
    """`gh_pr.list_open_pr_titles()`'s shape: title -> [(number, url, body)],
    built the way `_match_unit_pr()` reads it -- title AND the body's own
    `plan_unit_reference()` line, since a title alone is not identity."""
    from reasona import gh_pr
    titles = {}
    for number, unit in entries:
        title = gh_pr.build_pr_title(*gh_pr.resolve_type_subject(unit))
        titles.setdefault(title, []).append(
            (number, f"https://github.com/o/r/pull/{number}",
             gh_pr.plan_unit_reference("testplan", unit.index)),
        )
    return titles


def _restart(workdir, units, *, open_prs=None, close_result=(True, "closed, branch deleted")):
    removed = []
    closed = []

    def close_fn(_workdir, pr_number, *, comment):
        closed.append((pr_number, comment))
        return close_result

    reset = orchestrate.restart_units(
        workdir, "testplan", units,
        remove_worktree_fn=lambda w, p, s: removed.append(s),
        open_pr_titles_fn=lambda _w: (open_prs or {}),
        close_pr_fn=close_fn,
    )
    return reset, removed, closed


def test_restart_keeps_a_shipped_unit_whole(tmp_path):
    from reasona import ledger

    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    ledger.mark_unit_terminal(workdir, "testplan", "pr-1", status="shipped", reason="earlier run")

    reset, removed, closed = _restart(workdir, units)

    assert "pr-1" not in reset and "pr-1" not in removed
    assert ledger.unit_status(workdir, "testplan", "pr-1") == "shipped", (
        "the shipped record is the cheap half of 'already merged' -- clearing it "
        "leaves the GitHub listing as the only source, and an unreachable gh then "
        "re-develops a merged unit"
    )
    assert closed == []


def test_restart_wipes_an_unfinished_unit(tmp_path):
    from reasona import ledger

    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    ledger.mark_unit_terminal(workdir, "testplan", "pr-1", status="shipped", reason="earlier run")
    ledger.mark_dev_dispatched(workdir, "testplan", "pr-2")

    reset, removed, _ = _restart(workdir, units)

    assert reset == ["pr-2", "pr-3"] and removed == ["pr-2", "pr-3"]
    assert ledger.dev_already_dispatched(workdir, "testplan", "pr-2") is False


def test_restart_closes_an_unfinished_units_open_pr(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    by_stage = {u.stage_name: u for u in units}

    reset, removed, closed = _restart(
        workdir, units, open_prs=_pr_listing((7, by_stage["pr-2"].unit)),
    )

    assert [n for n, _ in closed] == [7]
    assert "restart" in closed[0][1].lower()
    assert "pr-2" in reset and "pr-2" in removed


def test_restart_leaves_a_unit_whose_pr_it_could_not_close(tmp_path):
    """Wiping the local half while the PR stays open produces exactly the
    state `_open_pr_blocker()` refuses to guess about -- and the operator
    would have lost the worktree that was their way back."""
    from reasona import ledger

    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    by_stage = {u.stage_name: u for u in units}
    ledger.mark_dev_dispatched(workdir, "testplan", "pr-2")

    reset, removed, _ = _restart(
        workdir, units,
        open_prs=_pr_listing((7, by_stage["pr-2"].unit)),
        close_result=(False, "gh pr close failed: not authenticated"),
    )

    assert "pr-2" not in reset and "pr-2" not in removed
    assert ledger.dev_already_dispatched(workdir, "testplan", "pr-2") is True
    assert "pr-3" in reset, "one unit's failure does not abandon the others"


def test_restart_discards_a_reset_units_warmed_sessions(tmp_path):
    """A session is a conversation about the plan revision that has just
    been discarded. Resuming it would have the re-run's first dispatch
    answer from the superseded document."""
    from reasona import ledger, session_store

    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    ledger.mark_unit_terminal(workdir, "testplan", "pr-1", status="shipped", reason="earlier run")
    for stage in ("pr-1", "pr-2"):
        session_store.save_session(
            workdir, "testplan", stage, "main", "review", 1, f"{stage}-session",
            tool="codex", model="codex:o1:high", warmed_at="2026-08-25T00:00:00Z",
        )

    _restart(workdir, units)

    assert session_store.load_session(workdir, "testplan", "pr-2", "main", "review", 1) is None
    kept = session_store.load_session(workdir, "testplan", "pr-1", "main", "review", 1)
    assert kept is not None, "a shipped unit is not reset, so nothing of it is discarded"


def _cycle0_gate_calls(tmp_path, monkeypatch, ci_yaml):
    """Every `ci_gate.run_fast()` call cycle-0 makes, as kwargs. The gate
    itself is unit-tested against real git in test_ci_gate.py; what matters
    here is what this module hands it."""
    workdir = _repo(tmp_path)
    (workdir / ".reasona" / "reasona.yml").write_text(
        "dev-profile: rust-dev\n"
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        "ci:\n" + ci_yaml
    )
    calls = []

    def _fake_run_fast(workdir_arg, command, **kw):
        calls.append({"command": command, **kw})
        return orchestrate.ci_gate.CiRun(orchestrate.ci_gate.CiOutcome.PASS, "")

    def _never_discard(*a, **kw):
        raise AssertionError("cycle-0 IS a unit's first commit -- a revert would destroy the skeleton")

    monkeypatch.setattr(cycles_log, "head_sha", lambda workdir: "base00")
    monkeypatch.setattr(orchestrate.ci_gate, "run_fast", _fake_run_fast)
    monkeypatch.setattr(orchestrate.ci_gate, "discard", _never_discard)
    cycle_fn, ship_fn = _recorder()
    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, plan=MIXED_PLAN)
    return calls


def test_cycle0_formats_before_the_gate_reads_the_skeleton(tmp_path, monkeypatch):
    """The formatter is the baseline's other job -- `_apply_formatter()`
    needs a sha to know the dispatch committed something to amend, and
    cycle-0 used to pass none because it must not REVERT. The two are now
    separate, so cycle-0 absorbs a formatting break instead of spending a
    fix round on it.

    Measured (target-repo plan 56 PR-10): both cycle-0 rounds went
    to rustfmt, and the unit was blocked holding a clippy failure and a
    fixture error dev had never been shown -- a fail-fast CI chain reveals
    one layer per round."""
    calls = _cycle0_gate_calls(
        tmp_path, monkeypatch, '  fast: "true"\n  format: "make fmt"\n',
    )

    assert calls, "cycle-0 ran no gate at all"
    for call in calls:
        assert call["format_command"] == "make fmt"
        assert call["pre_fix_head"] == "base00"


def test_cycle0_passes_no_formatter_when_none_is_configured(tmp_path, monkeypatch):
    """The negative case: no `ci: format:` key means no formatter, never an
    invented default command."""
    calls = _cycle0_gate_calls(tmp_path, monkeypatch, '  fast: "true"\n')

    assert calls and all(c["format_command"] is None for c in calls)


# --- docs/plans/07-contract-gate.md PR 4: --accept-plan-change / --reject-plan-change ---

from reasona import ledger as _ledger_mod  # noqa: E402 -- appended section, module-scope import
from reasona import worktree as _worktree_mod  # noqa: E402
from reasona.plan_contract import PlanChangeResolution  # noqa: E402


def _hold_record(**overrides):
    record = {"base_sha": "base-sha", "base_blob": "base-blob", "head_sha": "head-sha", "head_blob": "head-blob",
              "entries": []}
    record.update(overrides)
    return record


def test_no_flags_resolves_to_nothing(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    result = orchestrate._resolve_plan_change_flags(
        workdir=workdir, plan_name="testplan", units=units, accept=None, reject=None, run_scope=None,
    )
    assert result.resolution_by_index == {}
    assert result.accepted_units == {}
    assert result.scope is None


def test_a_unit_under_both_flags_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    with pytest.raises(PlanError, match="both"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=["1"], run_scope=None,
        )


def test_an_unknown_unit_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    with pytest.raises(PlanError, match="does not match any PR unit"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["99"], reject=None, run_scope=None,
        )


def test_a_unit_outside_the_run_scope_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-3", _hold_record())
    with pytest.raises(PlanError, match="outside this run's scope"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=None, reject=["3"], run_scope={"1", "2"},
        )


def test_reject_with_no_hold_record_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    with pytest.raises(PlanError, match="no hold record"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=None, reject=["1"], run_scope=None,
        )


def test_accept_with_no_hold_record_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    with pytest.raises(PlanError, match="no hold record"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
        )


def test_reject_with_no_worktree_left_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    # No worktree at all under `.worktrees/testplan/pr-1` -- never created.
    with pytest.raises(PlanError, match="no worktree left"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=None, reject=["1"], run_scope=None,
        )


def test_accept_with_no_worktree_left_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    with pytest.raises(PlanError, match="held blob cannot be read"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
        )


def _git(args, cwd, **kw):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, **kw)


def _accept_worktree(workdir, plan_name, stage_name, text) -> str:
    """A real git repo at this unit's real worktree path, with `text`
    written into its object database as a blob (never committed -- `git
    hash-object -w` is enough for `git cat-file blob <sha>` to read it
    back, which is all `--accept-plan-change`'s own validation does).
    Returns the blob sha."""
    path = _worktree_mod.unit_worktree_path(workdir, plan_name, stage_name)
    path.mkdir(parents=True)
    _git(["init", "-q"], path)
    _git(["config", "user.email", "t@t"], path)
    _git(["config", "user.name", "t"], path)
    (path / "plan.md").write_text(text)
    return _git(["hash-object", "-w", "plan.md"], path).stdout.strip()


def test_accept_reads_validates_and_resolves_the_held_text(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    accepted_text = MIXED_PLAN.replace('title: "shared contract"', 'title: "shared contract, accepted"')
    blob = _accept_worktree(workdir, "testplan", "pr-1", accepted_text)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))

    result = orchestrate._resolve_plan_change_flags(
        workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
    )

    assert result.resolution_by_index == {"1": PlanChangeResolution.ACCEPT}
    assert result.accepted_units["1"].unit.title == "shared contract, accepted"
    assert result.scope == {"1"}


def test_an_accepted_plan_change_joins_the_authorized_plan(tmp_path):
    """Accepting a held change is the operator's decision: only that unit's
    own diff, base blob to head blob, joins what the run-plan-end audit
    compares against."""
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    plan_history.record(workdir, "testplan", "run-plan-start", plan_history.Source.OPERATOR, MIXED_PLAN)
    accepted_text = MIXED_PLAN.replace('title: "shared contract"', 'title: "shared contract, accepted"')
    head = _accept_worktree(workdir, "testplan", "pr-1", accepted_text)
    unit_dir = _worktree_mod.unit_worktree_path(workdir, "testplan", "pr-1")
    (unit_dir / "base.md").write_text(MIXED_PLAN)
    base = _git(["hash-object", "-w", "base.md"], unit_dir).stdout.strip()
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=head, base_blob=base))

    orchestrate._resolve_plan_change_flags(
        workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
    )

    assert plan_history.authorized(workdir, "testplan") == accepted_text


def test_an_unreadable_base_blob_still_accepts_but_authorizes_nothing(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    plan_history.record(workdir, "testplan", "run-plan-start", plan_history.Source.OPERATOR, MIXED_PLAN)
    accepted_text = MIXED_PLAN.replace('title: "shared contract"', 'title: "shared contract, accepted"')
    head = _accept_worktree(workdir, "testplan", "pr-1", accepted_text)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=head))

    result = orchestrate._resolve_plan_change_flags(
        workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
    )

    assert result.resolution_by_index == {"1": PlanChangeResolution.ACCEPT}
    assert plan_history.authorized(workdir, "testplan") == MIXED_PLAN


def test_accept_with_a_blob_that_does_not_parse_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    blob = _accept_worktree(workdir, "testplan", "pr-1", "not a plan at all, no frontmatter")
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))

    with pytest.raises(PlanError, match="does not parse"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
        )


def test_accept_with_no_unit_at_the_named_index_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    only_pr2 = MIXED_PLAN.replace(
        '  - index: 1\n    title: "shared contract"\n    files: [crates/core/src/lib.rs]\n', "",
    ).replace("## PR 1: shared contract\n\n- [ ] define it\n\n", "")
    blob = _accept_worktree(workdir, "testplan", "pr-1", only_pr2)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))

    with pytest.raises(PlanError, match="carries no unit at index"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
        )


def test_accept_with_an_undecided_open_decision_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    units = resolve_plan_units(MIXED_PLAN, workdir)
    undecided = MIXED_PLAN + "\n## Open decisions (human)\n\n- [key: x] A question?\n  - Default if unresolved: y\n"
    blob = _accept_worktree(workdir, "testplan", "pr-1", undecided)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))

    with pytest.raises(PlanError, match="does not validate"):
        orchestrate._resolve_plan_change_flags(
            workdir=workdir, plan_name="testplan", units=units, accept=["1"], reject=None, run_scope=None,
        )


# --- _apply_reject_resolutions ------------------------------------------------

_PLAN_REL = "docs/plans/x.md"

_BASE_PLAN_TEXT = """\
---
pr_units:
  - index: "1"
    title: "First unit"
---

# Sample plan

## PR 1: First unit

**Items**:

- [ ] Do the first thing.
"""
_HELD_PLAN_TEXT = _BASE_PLAN_TEXT.replace("thing.", "thing, changed.")


def _reject_worktree(workdir, plan_name, stage_name, base_text, head_text, *, rel=_PLAN_REL) -> Path:
    """A real git repo at this unit's real worktree path -- `base_text`
    committed first and branched as `origin/main` (what `base=` below
    points at), `head_text` committed on top as `HEAD` -- the shape
    `_apply_reject_resolutions()`'s own `git merge-base HEAD <base>` reads.
    `base_text=None` commits no plan document at the base at all."""
    path = _worktree_mod.unit_worktree_path(workdir, plan_name, stage_name)
    (path / rel).parent.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.email", "t@t"], path)
    _git(["config", "user.name", "t"], path)
    # The host's own global git config may set `core.autocrlf` -- this repo
    # must not inherit it, or a CRLF `base_text`/`head_text` normalizes to
    # LF on `git add` here, before `_apply_reject_resolutions()` ever runs,
    # which would mask exactly the byte-fidelity bug this fixture exists to
    # reproduce.
    _git(["config", "core.autocrlf", "false"], path)
    (path / "seed.txt").write_text("seed\n")
    if base_text is not None:
        (path / rel).write_text(base_text)
    _git(["add", "-A"], path)
    _git(["commit", "-qm", "base"], path)
    _git(["branch", "origin/main"], path)
    if head_text != base_text:
        (path / rel).write_text(head_text)
        _git(["add", "-A"], path)
        _git(["commit", "-qm", "edit plan"], path)
    return path


def _reject(workdir, *, plan_path, base="origin/main", resolution=PlanChangeResolution.REJECT):
    orchestrate._apply_reject_resolutions(
        workdir=workdir, plan_name="testplan", units=[_up("1")],
        resolution_by_index={"1": resolution}, plan_path=plan_path, base=base,
    )


def _head(path) -> str:
    return _git(["rev-parse", "HEAD"], path).stdout.strip()


def test_reject_restores_commits_and_clears_the_hold(tmp_path):
    """The CLI hands `run_plan()` an ABSOLUTE plan path; the restore must
    make it repository-relative before any git call."""
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())

    _reject(workdir, plan_path=str((workdir / _PLAN_REL).resolve()))

    assert (worktree_path / _PLAN_REL).read_text() == _BASE_PLAN_TEXT
    assert "restore plan document" in _git(["log", "--oneline", "-1"], worktree_path).stdout
    assert _git(["status", "--porcelain"], worktree_path).stdout == ""
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") is None


def test_reject_restores_crlf_line_endings_byte_for_byte(tmp_path):
    """The restore must reproduce the merge base's bytes exactly. Reading
    the blob through `_shell.run()` (`subprocess.run(..., text=True)`,
    universal newlines) and writing it back with `Path.write_text()` would
    silently turn a CRLF-committed plan document into LF -- a restore that
    reads clean via `Path.read_text()` (which itself normalizes newlines
    on read) but diffs against the merge base at the byte level."""
    crlf_base = _BASE_PLAN_TEXT.replace("\n", "\r\n")
    crlf_held = _HELD_PLAN_TEXT.replace("\n", "\r\n")
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", crlf_base, crlf_held)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())

    _reject(workdir, plan_path=str((workdir / _PLAN_REL).resolve()))

    assert (worktree_path / _PLAN_REL).read_bytes() == crlf_base.encode()
    assert _git(["status", "--porcelain"], worktree_path).stdout == ""


def test_reject_on_an_already_matching_document_commits_nothing_but_clears_the_hold(tmp_path):
    """A double-apply (the restore already landed) must not create an empty
    commit -- and must still clear the hold, since nothing is left to
    restore."""
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _BASE_PLAN_TEXT)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    before = _head(worktree_path)

    _reject(workdir, plan_path=str(workdir / _PLAN_REL))

    assert _head(worktree_path) == before
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") is None


def test_apply_reject_resolutions_skips_units_not_resolved_reject(tmp_path):
    """An ACCEPT-resolved unit's plan document must not be touched by this
    function -- only REJECT triggers a restore."""
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)

    _reject(workdir, plan_path=str(workdir / _PLAN_REL), resolution=PlanChangeResolution.ACCEPT)

    assert (worktree_path / _PLAN_REL).read_text() == _HELD_PLAN_TEXT


def test_apply_reject_resolutions_with_no_reject_needs_no_plan_path(tmp_path):
    _reject(_repo(tmp_path), plan_path=None, resolution=PlanChangeResolution.ACCEPT)  # must not raise


def _assert_reject_refused(workdir, worktree_path, *, plan_path, base="origin/main", match):
    """A failed restore raises before scheduling, and leaves the hold
    record and the unit's committed plan document as they were."""
    held = _hold_record()
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", held)
    before = _head(worktree_path)

    with pytest.raises(PlanError, match=match):
        _reject(workdir, plan_path=plan_path, base=base)

    assert _head(worktree_path) == before
    assert _git(["show", f"HEAD:{_PLAN_REL}"], worktree_path).stdout == _HELD_PLAN_TEXT
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") == held


def test_reject_with_no_plan_path_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _assert_reject_refused(workdir, worktree_path, plan_path=None, match="reject-plan-change 1")


def test_reject_with_a_failing_merge_base_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _assert_reject_refused(
        workdir, worktree_path, plan_path=str(workdir / _PLAN_REL), base="origin/missing", match="merge-base",
    )
    assert (worktree_path / _PLAN_REL).read_text() == _HELD_PLAN_TEXT


def _drop_base_tree(worktree_path: Path) -> None:
    """Delete the base commit's root tree object -- `git merge-base` still
    answers (it reads commits only), but reading the document at the base
    genuinely fails."""
    tree = _git(["rev-parse", "origin/main^{tree}"], worktree_path).stdout.strip()
    (worktree_path / ".git" / "objects" / tree[:2] / tree[2:]).unlink()


def test_reject_with_an_unreadable_base_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _drop_base_tree(worktree_path)
    _assert_reject_refused(workdir, worktree_path, plan_path=str(workdir / _PLAN_REL), match="could not read")
    assert (worktree_path / _PLAN_REL).read_text() == _HELD_PLAN_TEXT


def test_reject_of_a_plan_the_unit_added_restores_its_absence(tmp_path):
    """PR 3 holds a plan document absent at the merge base and present at
    `HEAD`; rejecting that change deletes it, commits the deletion and
    clears the hold."""
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", None, _HELD_PLAN_TEXT)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    before = _head(worktree_path)

    _reject(workdir, plan_path=str(workdir / _PLAN_REL))

    assert not (worktree_path / _PLAN_REL).exists()
    assert _head(worktree_path) != before
    assert "restore plan document" in _git(["log", "--oneline", "-1"], worktree_path).stdout
    assert _git(["ls-tree", "HEAD", "--", _PLAN_REL], worktree_path).stdout == ""
    assert _git(["status", "--porcelain"], worktree_path).stdout == ""
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") is None


def test_reject_commits_only_the_plan_document(tmp_path):
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    (worktree_path / "staged.txt").write_text("unrelated\n")
    _git(["add", "staged.txt"], worktree_path)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())

    _reject(workdir, plan_path=str(workdir / _PLAN_REL))

    changed = _git(["show", "--name-only", "--format=", "HEAD"], worktree_path).stdout.split()
    assert changed == [_PLAN_REL]
    assert "A  staged.txt" in _git(["status", "--porcelain"], worktree_path).stdout


def test_reject_with_a_failing_commit_is_refused(tmp_path):
    workdir = _repo(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    hook = worktree_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _assert_reject_refused(workdir, worktree_path, plan_path=str(workdir / _PLAN_REL), match="committing")


def test_reject_invalidates_pr_url_and_progress_before_clearing_the_hold(tmp_path):
    """A process killed right after `_apply_reject_resolutions()` returns --
    before `run_plan()`'s own dispatch (`_run_units_concurrently()` ->
    `_process_unit()`) ever reaches this unit -- must not leave a stale
    `pr_url`/`progress` behind: the hold is gone (a repeated
    `--reject-plan-change` would refuse with "no hold record"), so a bare
    resume is the operator's only path back in, and it must not trust a
    resume-merge checkpoint recorded under the contract this call just
    rejected."""
    workdir = _repo(tmp_path)
    _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})

    _reject(workdir, plan_path=str((workdir / _PLAN_REL).resolve()))

    assert _ledger_mod.known_pr_url(workdir, "testplan", "pr-1") is None
    assert _ledger_mod.load_progress(workdir, "testplan", "pr-1") is None
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") is None


def test_a_bare_resume_after_an_interrupted_reject_still_reviews_again(tmp_path):
    """End-to-end regression for the same interruption: simulate the driver
    dying right after `_apply_reject_resolutions()` (called directly, the
    same preparation step `run_plan()` runs before any dispatch) by never
    invoking `run_plan()` itself for that call, then resume with a PLAIN
    re-run -- no `--reject-plan-change` at all, since the hold it required
    is already gone. Before the fix, the surviving `pr_url` and `scan`
    checkpoint sent this straight to the resume-merge path and `cycle_fn`
    was never called."""
    workdir, plan_file = _repo_with_origin(tmp_path)
    _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})
    orchestrate._apply_reject_resolutions(
        workdir=workdir, plan_name="testplan", units=[_up("1")],
        resolution_by_index={"1": PlanChangeResolution.REJECT}, plan_path=plan_file, base="origin/main",
    )
    cycle_fn, tail_fn, cycle_calls, _tails = _dispatch_recorder()

    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=tail_fn, plan_path=plan_file,
    )

    assert "pr-1" in [c["stage_name"] for c in cycle_calls]


# --- run_plan()-level wiring ---------------------------------------------------

def _repo_with_origin(tmp_path):
    """`_repo()` as a real git repository with an `origin`, so
    `_stale_plan_reason()`'s fetch succeeds for a `plan_path` inside it;
    the plan file is written after the seed commit, so `origin/main` does
    not carry it (the tolerated not-yet-on-base case)."""
    repo = _repo(tmp_path)
    _git(["init", "-q", "-b", "main"], repo)
    _git(["config", "user.email", "t@t"], repo)
    _git(["config", "user.name", "t"], repo)
    (repo / ".gitignore").write_text(".worktrees/\n.reasona/\n")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "init"], repo)
    origin = tmp_path / "origin.git"
    _git(["clone", "-q", "--bare", str(repo), str(origin)], tmp_path)
    _git(["remote", "add", "origin", str(origin)], repo)
    _git(["fetch", "-q", "origin"], repo)
    plan_file = repo / _PLAN_REL
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(MIXED_PLAN)
    return repo, str(plan_file)


def _dispatch_recorder():
    cycle_calls, tail_calls = [], []

    def cycle_fn(**kw):
        cycle_calls.append(kw)
        return _pass_cycle()

    def tail_fn(**kw):
        tail_calls.append(kw["stage_name"])
        return _tail_ok(kw["stage_name"])

    return cycle_fn, tail_fn, cycle_calls, tail_calls


def test_a_re_reviewed_unit_hands_its_open_pr_url_to_the_cycle(tmp_path):
    """A resync changed the open PR's diff, so the unit is reviewed again
    while its PR stays open: review/scan get that PR's URL, so a finding
    filed under it is judged as one about the PR, not the tree."""
    workdir = _repo(tmp_path)
    url = "https://github.com/x/y/pull/1"
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", url)
    _ledger_mod.mark_pr_needs_review(workdir, "testplan", "pr-1")
    cycle_fn, tail_fn, cycle_calls, _tails = _dispatch_recorder()

    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=tail_fn,
    )

    calls = {c["stage_name"]: c for c in cycle_calls}
    assert calls["pr-1"]["open_pr_url"] == url
    assert calls["pr-3"]["open_pr_url"] is None


INDEPENDENT_PLAN = MIXED_PLAN.replace(
    '  - index: 3\n    title: "python consumer"\n    depends_on: [1]\n',
    '  - index: 3\n    title: "python consumer"\n',
)


def test_accept_plan_change_restricts_the_run_to_named_units(tmp_path):
    """docs/plans/07-contract-gate.md PR 4: an ACCEPT run executes only
    the units it names; a dependent of the accepted unit AND a unit with no
    ordering against it both settle `stopped` without a dispatch or a
    final stage."""
    assert INDEPENDENT_PLAN != MIXED_PLAN
    workdir = _repo(tmp_path)
    blob = _accept_worktree(workdir, "testplan", "pr-1", INDEPENDENT_PLAN)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))
    cycle_fn, tail_fn, cycle_calls, tail_calls = _dispatch_recorder()

    result = _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), plan=INDEPENDENT_PLAN, workdir_override=workdir,
        ship=True, final_stage_fn=tail_fn, accept_plan_change=["1"],
    )

    assert [c["stage_name"] for c in cycle_calls] == ["pr-1"]
    assert tail_calls == ["pr-1"]
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-1": "shipped", "pr-2": "stopped", "pr-3": "stopped"}
    for stage in ("pr-2", "pr-3"):
        reason = next(o.reason for o in result.outcomes if o.stage_name == stage)
        assert "accept-plan-change" in reason and "re-run" in reason


_ACCEPTED_TEXT = MIXED_PLAN.replace(
    '  - index: 1\n    title: "shared contract"\n    files: [crates/core/src/lib.rs]\n',
    '  - index: 1\n    title: "shared contract"\n    files: [crates/core/src/accepted.rs]\n'
    '    depends_on: [2]\n'
    '    acceptance:\n      - id: AC-1-9\n        cmd: "true"\n        expect: exit0\n',
).replace(
    '  - index: 2\n    title: "rust consumer"\n    depends_on: [1]\n    files: [crates/flow/src/x.rs]\n',
    '  - index: 2\n    title: "rust consumer"\n    files: [crates/flow/src/x.rs]\n',
).replace("- [ ] define it\n", "- [ ] define it, as accepted\n")


def test_accept_plan_change_substitutes_the_accepted_unit_plan(tmp_path):
    """The accepted section, `files:`, acceptance criteria and `depends_on`
    -- none of which the startup plan carries -- are what the review, the
    ship gate and the scheduler use for the named units."""
    assert "AC-1-9" in _ACCEPTED_TEXT and "depends_on: [2]" in _ACCEPTED_TEXT
    workdir = _repo(tmp_path)
    for stage in ("pr-1", "pr-2"):
        blob = _accept_worktree(workdir, "testplan", stage, _ACCEPTED_TEXT)
        _ledger_mod.save_contract_hold(workdir, "testplan", stage, _hold_record(head_blob=blob))
    cycle_calls = []
    gated = {}

    def cycle_fn(**kw):
        cycle_calls.append(kw)
        return _pass_cycle()

    def ship_fn(workdir_, stage_name, **kw):
        path = _ledger_mod.unit_dir(workdir, "testplan", stage_name) / "acceptance.json"
        gated[stage_name] = json.loads(path.read_text()) if path.is_file() else None
        return _pass_ship()

    _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, accept_plan_change=["1", "2"])

    assert [c["stage_name"] for c in cycle_calls] == ["pr-2", "pr-1"]  # accepted depends_on
    pr1 = next(c for c in cycle_calls if c["stage_name"] == "pr-1")
    assert "as accepted" in pr1["pr_section"]
    assert pr1["files"] == ["crates/core/src/accepted.rs"]
    assert [c["id"] for c in gated["pr-1"]["criteria"]] == ["AC-1-9"]


def test_accept_plan_change_serializes_on_the_accepted_shared_source_file(tmp_path):
    """Two accepted units the startup plan keeps apart, but whose accepted
    `files:` share a source file, never run at once under a
    `shared_source_job` of 1."""
    import threading
    import time

    shared = MIXED_PLAN.replace("crates/flow/src/x.rs", "crates/flow/src/shared.rs").replace(
        "services/api/ingest.py", "crates/flow/src/shared.rs",
    )
    workdir = _repo_with_shared_source_job(tmp_path, 1)
    _ledger_mod.mark_unit_terminal(workdir, "testplan", "pr-1", status="shipped", reason="earlier run")
    for stage in ("pr-2", "pr-3"):
        blob = _accept_worktree(workdir, "testplan", stage, shared)
        _ledger_mod.save_contract_hold(workdir, "testplan", stage, _hold_record(head_blob=blob))
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def cycle_fn(**kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.3)
        with lock:
            state["now"] -= 1
        return _pass_cycle()

    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir,
        accept_plan_change=["2", "3"], job=2,
    )

    assert state["peak"] == 1


def _dispatch_recorder_with_progress_snapshot(workdir, plan_name, stage_name):
    """Like `_dispatch_recorder()`, except `cycle_fn` also snapshots the
    ledger's OWN `progress` checkpoint at the moment of dispatch -- the
    point where the real (non-mocked) `run_pr_cycle()` would have decided
    `resuming_into_scan` off exactly this state. `mark_unit_terminal()`
    clears `progress` on a later "shipped" outcome regardless of this
    resolution's own checkpoint handling, so asserting on the ledger AFTER
    `_run()` returns cannot tell the two apart -- only a snapshot taken
    at dispatch time can."""
    cycle_calls, tail_calls, progress_snapshots = [], [], []

    def cycle_fn(**kw):
        if kw["stage_name"] == stage_name:
            progress_snapshots.append(_ledger_mod.load_progress(workdir, plan_name, stage_name))
        cycle_calls.append(kw)
        return _pass_cycle()

    def tail_fn(**kw):
        tail_calls.append(kw["stage_name"])
        return _tail_ok(kw["stage_name"])

    return cycle_fn, tail_fn, cycle_calls, tail_calls, progress_snapshots


def test_accept_plan_change_forces_a_resumed_unit_back_through_review(tmp_path):
    workdir = _repo(tmp_path)
    blob = _accept_worktree(workdir, "testplan", "pr-1", MIXED_PLAN)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    # A unit held after scan passed leaves exactly this checkpoint behind --
    # the REAL `run_pr_cycle()` (not this test's mocked `cycle_fn`) reads it
    # straight off the ledger and resumes INTO scan, skipping review, unless
    # the resolution invalidates the checkpoint too.
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})
    cycle_fn, tail_fn, cycle_calls, _tails, progress_snapshots = (
        _dispatch_recorder_with_progress_snapshot(workdir, "testplan", "pr-1")
    )

    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=tail_fn, accept_plan_change=["1"],
    )

    assert [c["stage_name"] for c in cycle_calls] == ["pr-1"]  # reviewed again despite the known PR url
    # The stale scan-phase checkpoint must be gone BEFORE dispatch --
    # otherwise `run_pr_cycle()` would resume straight into scan for real.
    assert progress_snapshots == [None]


def test_an_accepted_change_whose_re_review_blocked_is_reviewed_again_on_resume(tmp_path):
    """The re-review an accepted change forces checkpoints under the accepted
    contract; if it blocks, the next plain resume must not read that match
    as a passed review of the open PR."""
    workdir = _repo(tmp_path)
    blob = _accept_worktree(workdir, "testplan", "pr-1", MIXED_PLAN)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})

    def blocked_re_review(**kw):
        _ledger_mod.save_progress(workdir, "testplan", "pr-1", _checkpoint_under(workdir, kw["stage_name"]))
        return _abort_cycle()

    _run(
        tmp_path, blocked_re_review, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]), accept_plan_change=["1"],
    )
    resumed, _ = _recorder()
    _run(
        tmp_path, resumed, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=lambda **kw: _tail_ok(kw["stage_name"]),
    )

    assert "pr-1" in [c["stage_name"] for c in resumed.calls]


def test_accept_plan_change_clears_the_scan_checkpoint_without_ship(tmp_path):
    """`--no-ship` never records a PR url, so the checkpoint clear must key
    on the resolution alone."""
    workdir = _repo(tmp_path)
    blob = _accept_worktree(workdir, "testplan", "pr-1", MIXED_PLAN)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})
    cycle_fn, _tail_fn, cycle_calls, _tails, progress_snapshots = (
        _dispatch_recorder_with_progress_snapshot(workdir, "testplan", "pr-1")
    )

    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=False,
        accept_plan_change=["1"],
    )

    assert [c["stage_name"] for c in cycle_calls] == ["pr-1"]
    assert progress_snapshots == [None]


def test_an_unresolved_unit_keeps_its_scan_checkpoint(tmp_path):
    """No resolution flag: the checkpoint is the resume position and must
    reach dispatch untouched."""
    workdir = _repo(tmp_path)
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})
    cycle_fn, _tail_fn, _calls, _tails, progress_snapshots = (
        _dispatch_recorder_with_progress_snapshot(workdir, "testplan", "pr-1")
    )

    _run(tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=False)

    assert progress_snapshots[0]["phase"] == "scan"


def test_reject_plan_change_restores_and_forces_a_resumed_unit_back_through_review(tmp_path):
    """Both resolutions force the unit back through review -- `known_pr_url`
    is dropped without consulting `_manifest_changed()` -- and the review
    runs on the restored text, from the absolute plan path the CLI hands
    over."""
    workdir, plan_file = _repo_with_origin(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    # Same stale scan-phase checkpoint a held unit leaves behind on the
    # REJECT path -- the section a rejected change restores never touches
    # this unit's fingerprint, so `_manifest_changed()` alone would never
    # catch it.
    _ledger_mod.save_progress(workdir, "testplan", "pr-1", {"phase": "scan", "scan_cycle": 2})
    cycle_fn, tail_fn, cycle_calls, _tails, progress_snapshots = (
        _dispatch_recorder_with_progress_snapshot(workdir, "testplan", "pr-1")
    )

    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=tail_fn, reject_plan_change=["1"], plan_path=plan_file,
    )

    assert "pr-1" in [c["stage_name"] for c in cycle_calls]
    assert (worktree_path / _PLAN_REL).read_text() == _BASE_PLAN_TEXT
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") is None
    # Same guard as the ACCEPT case above: the checkpoint must be gone
    # BEFORE dispatch, not merely by the time the run finishes.
    assert progress_snapshots == [None]


def test_a_failed_reject_restore_dispatches_nothing(tmp_path):
    workdir, plan_file = _repo_with_origin(tmp_path)
    worktree_path = _reject_worktree(workdir, "testplan", "pr-1", _BASE_PLAN_TEXT, _HELD_PLAN_TEXT)
    _drop_base_tree(worktree_path)
    held = _hold_record()
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", held)
    cycle_fn, tail_fn, cycle_calls, tail_calls = _dispatch_recorder()

    with pytest.raises(PlanError, match="reject-plan-change 1"):
        _run(
            tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
            final_stage_fn=tail_fn, reject_plan_change=["1"], plan_path=plan_file,
        )

    assert cycle_calls == [] and tail_calls == []
    assert (worktree_path / _PLAN_REL).read_text() == _HELD_PLAN_TEXT
    assert _ledger_mod.read_contract_hold(workdir, "testplan", "pr-1") == held


def test_a_never_held_unit_is_unaffected_by_another_units_accept_flag(tmp_path):
    workdir = _repo(tmp_path)
    blob = _accept_worktree(workdir, "testplan", "pr-1", MIXED_PLAN)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))
    _ledger_mod.mark_unit_terminal(workdir, "testplan", "pr-3", status="shipped", reason="earlier run")

    cycle_fn, ship_fn = _recorder()
    result = _run(tmp_path, cycle_fn, ship_fn, workdir_override=workdir, accept_plan_change=["1"])

    statuses = {o.stage_name: o.status for o in result.outcomes}
    # pr-3 already shipped -- unaffected by pr-1's accept scope, reported as shipped, not stopped
    assert statuses["pr-3"] == "shipped"


def test_a_plain_rerun_of_a_held_unit_is_not_affected_by_the_hold_record(tmp_path):
    """No flag at all -- a plain re-run reads no acceptance back from the
    ledger; `known_pr_url`'s ordinary `_manifest_changed()` check still
    applies, unaffected by a stale hold record sitting in the ledger."""
    workdir = _repo(tmp_path)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record())
    _ledger_mod.mark_pr_created(workdir, "testplan", "pr-1", "https://github.com/x/y/pull/1")
    seen = []

    def tail_fn(**kw):
        seen.append((kw["stage_name"], kw["plan_change_resolution"]))
        return _tail_ok(kw["stage_name"])

    cycle_fn, _t, cycle_calls, _tails = _dispatch_recorder()
    _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), workdir_override=workdir, ship=True,
        final_stage_fn=tail_fn,
    )

    assert "pr-1" not in [c["stage_name"] for c in cycle_calls]  # resume-merge mode, unaffected
    assert ("pr-1", None) in seen  # no acceptance reaches the merge check


UNORDERED_PLAN = """\
---
plan: unordered
pr_units:
  - index: 1
    title: "first"
    files: [crates/a/src/lib.rs]
  - index: 2
    title: "second"
    files: [crates/b/src/lib.rs]
---

## PR 1: first

- [ ] one

## PR 2: second

- [ ] two
"""


def test_until_pr_filters_on_the_accepted_depends_on(tmp_path):
    """`--until-pr 1 --accept-plan-change 1` where the accepted text makes
    PR 1 depend on a PR 2 that has not shipped: the filtering closure is
    recomputed on the accepted contract, so PR 2 is part of the run, settles
    `stopped` outside the accept scope, and PR 1 is never dispatched ahead
    of it."""
    accepted = UNORDERED_PLAN.replace(
        '    title: "first"\n', '    title: "first"\n    depends_on: [2]\n',
    )
    assert accepted != UNORDERED_PLAN
    workdir = _repo(tmp_path)
    blob = _accept_worktree(workdir, "testplan", "pr-1", accepted)
    _ledger_mod.save_contract_hold(workdir, "testplan", "pr-1", _hold_record(head_blob=blob))
    cycle_fn, tail_fn, cycle_calls, tail_calls = _dispatch_recorder()

    result = _run(
        tmp_path, cycle_fn, lambda *a, **kw: _pass_ship(), plan=UNORDERED_PLAN, workdir_override=workdir,
        ship=True, final_stage_fn=tail_fn, until_pr=["1"], accept_plan_change=["1"],
    )

    assert cycle_calls == [] and tail_calls == []
    statuses = {o.stage_name: o.status for o in result.outcomes}
    assert statuses == {"pr-2": "stopped", "pr-1": "skipped"}


def _doc_move_plan_repo(tmp_path):
    """A repo whose plan's PR 1 moves a section out of `docs/deployment.md`
    while `config/engine_boot.yaml`, outside every unit's files:, names it."""
    from reasona import ledger

    repo = _repo(tmp_path)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## Ports\nx\n")
    (repo / "config").mkdir()
    (repo / "config" / "engine_boot.yaml").write_text("# see docs/deployment.md\n")
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text(
        "---\nplan: p\nindex_family: arabic\npr_units:\n"
        "  - index: 1\n    title: \"Move the ports section\"\n    type: docs\n    depends_on: []\n"
        "    files: [docs/deployment.md]\n---\n\n## PR 1: Move the ports section\n\n**Items**:\n"
        "- [ ] move the ports section out of docs/deployment.md\n\n**Design / cross-PR notes**: n\n\n"
        "**Tests (positive + negative)**: t\n\n**Rollback**: revert\n"
    )
    for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                 ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo, plan, ledger


def test_startup_reports_doc_references_a_pending_unit_has_left_unaccounted(tmp_path, capsys):
    """A plan's refine-plan advisory reads the tree it was written against;
    other plans merging before run-plan starts add referencers it never saw."""
    from reasona.orchestrate import _report_unaccounted_doc_references

    repo, plan, _ = _doc_move_plan_repo(tmp_path)
    units = resolve_plan_units(plan.read_text(), repo)

    _report_unaccounted_doc_references(repo, "p", str(plan), units)

    assert "PR 1: 1 moved doc(s)" in capsys.readouterr().err


def test_startup_reports_nothing_for_a_shipped_unit(tmp_path, capsys):
    from reasona.orchestrate import _report_unaccounted_doc_references

    repo, plan, ledger = _doc_move_plan_repo(tmp_path)
    units = resolve_plan_units(plan.read_text(), repo)
    ledger.mark_unit_terminal(repo, "p", units[0].stage_name, status="shipped", reason="merged")
    capsys.readouterr()

    _report_unaccounted_doc_references(repo, "p", str(plan), units)

    assert "moved doc(s)" not in capsys.readouterr().err


_SHARED_RULE = "## Doc move rules [shared: docs-move]\n\nLeave an index at the old path.\n\n"


def test_cycle0_dev_prompt_carries_the_units_shared_sections(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch

    repo = _repo(tmp_path)
    plan = _cycle0_plan().replace("files: [crates/a.rs]\n", "files: [crates/a.rs]\n    shared: [docs-move]\n").replace(
        "## PR 1: x", _SHARED_RULE + "## PR 1: x",
    )
    prompts = []

    def fake_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        prompts.append(prompt)
        write_result_log(log_path, _CYCLE0_ANSWER_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    ok, reason = orchestrate.dispatch_unit_cycle0(
        workdir=repo, worktree_path=repo, plan_name="testplan", stage_name="pr-1",
        plan_text=plan, only_index="1",
    )

    assert ok, reason
    assert "Leave an index at the old path." in prompts[0]


def test_each_unit_s_cycle_gets_only_its_own_shared_sections(tmp_path):
    plan = MIXED_PLAN.replace(
        "    files: [crates/flow/src/x.rs]\n", "    files: [crates/flow/src/x.rs]\n    shared: [docs-move]\n",
    ).replace("## PR 1: shared contract", _SHARED_RULE + "## PR 1: shared contract")
    cycle_fn, ship_fn = _recorder()

    _run(tmp_path, cycle_fn, ship_fn, plan=plan)

    shared = {c["stage_name"]: c["pr_shared"] for c in cycle_fn.calls}
    assert list(shared["pr-2"]) == ["docs-move"]
    assert shared["pr-1"] == {} and shared["pr-3"] == {}


@pytest.mark.parametrize(("b", "shares"), [
    (["crates/x/tests/it/main.rs"], False),                         # only the exempt file
    (["crates/x/tests/it/main.rs", "crates/x/src/lib.rs"], True),   # and a source file beside it
])
def test_an_exempt_file_does_not_count_toward_the_source_cap(tmp_path, b, shares):
    a = ["crates/x/tests/it/main.rs", "crates/x/src/lib.rs"]
    unit = lambda files: SimpleNamespace(unit=SimpleNamespace(files=files))

    assert orchestrate._at_source_cap(unit(a), [unit(b)], 1, tmp_path, ("*/tests/it/main.rs",)) is shares


def test_units_sharing_only_an_exempt_file_run_at_once(tmp_path):
    """`run_plan.shared_source_exempt` names the shared file: with a cap
    of 1, pr-2 and pr-3 must both reach the barrier."""
    import threading

    repo = _repo_with_shared_source_job(tmp_path, 1)
    with (repo / ".reasona" / "reasona.yml").open("a") as f:
        f.write('  shared_source_exempt: ["crates/*/src/shared.rs"]\n')
    barrier = threading.Barrier(2, timeout=5)

    def cycle_fn(**kw):
        if kw["stage_name"] in ("pr-2", "pr-3"):
            barrier.wait()
        return _pass_cycle()

    def ship_fn(workdir, stage_name, **kw):
        return _pass_ship()

    result = _run(tmp_path, cycle_fn, ship_fn, plan=SHARED_FILE_PLAN, job=2, workdir_override=repo)
    assert result.passed


# --- a remediation unit's command scanner --------------------------------------


def _run_one(tmp_path, workdir, cycle_fn, *, base="origin/main", command_scan=None):
    from reasona.orchestrate import _run_units_concurrently

    _, ship_fn = _recorder()
    return _run_units_concurrently(
        units=[_up("complete-1")], job=1, workdir=workdir, plan_name="testplan", plan_text="",
        resolved=_RESOLVED, log_base=tmp_path / "run", base=base, ship=False, merge=False,
        skip_dev=False, dev_flag=None, gh_review_max_wait_seconds=None,
        ensure_worktree_fn=_fake_ensure_worktree, remove_worktree_fn=_fake_remove_worktree,
        dispatch_cycle0_fn=_fake_dispatch_cycle0, run_pr_cycle_fn=cycle_fn, ship_gate_fn=ship_fn,
        final_stage_fn=None, sync_cycle_fn=None, warm_sessions_fn=_fake_warm_sessions,
        run_role_fn=_fake_run_role, known={"complete-1"}, merged_pr_titles={}, open_pr_titles={},
        command_scan=command_scan,
    )


def test_a_command_scanner_reaches_the_units_cycle(tmp_path):
    cycle_fn, _ = _recorder()
    scan = object()

    _run_one(tmp_path, _repo(tmp_path), cycle_fn, command_scan=scan)

    assert cycle_fn.calls[0]["command_scan"] is scan


def test_a_plan_unit_cycle_gets_no_command_scanner(tmp_path):
    cycle_fn, _ = _recorder()

    _run_one(tmp_path, _repo(tmp_path), cycle_fn)

    assert "command_scan" not in cycle_fn.calls[0]


def _left_cycle(**kw):
    return CycleResult(verdict="PASS", stage="scan", reason="clean", accepted_failure="RUSTSEC-2026-0002\n")


def test_a_unit_that_left_every_failure_and_committed_nothing_ships_nothing(tmp_path):
    repo, _ = _repo_with_origin(tmp_path)

    [outcome] = _run_one(tmp_path, repo, _left_cycle, base="HEAD", command_scan=object())

    assert outcome.status == "blocked"
    assert outcome.reason == "scan: nothing to ship -- every failure was left unresolved"


def test_a_remediation_unit_the_command_passes_without_a_commit_ships_nothing(tmp_path):
    repo, _ = _repo_with_origin(tmp_path)
    cycle_fn, _ = _recorder()

    [outcome] = _run_one(tmp_path, repo, cycle_fn, base="HEAD", command_scan=object())

    assert outcome.status == "blocked"
    assert outcome.reason == "scan: nothing to ship -- the command needed no change"


def test_a_plan_unit_with_no_commit_is_not_held_as_nothing_to_ship(tmp_path):
    repo, _ = _repo_with_origin(tmp_path)
    cycle_fn, _ = _recorder()

    [outcome] = _run_one(tmp_path, repo, cycle_fn, base="HEAD")

    assert not outcome.reason.startswith("scan: nothing to ship")


def test_a_unit_that_left_a_failure_but_committed_a_fix_goes_on(tmp_path):
    repo, _ = _repo_with_origin(tmp_path)
    (repo / "fix.txt").write_text("fix\n")
    _git(["add", "fix.txt"], repo)
    _git(["commit", "-qm", "fix"], repo)

    [outcome] = _run_one(tmp_path, repo, _left_cycle, base="origin/main", command_scan=object())

    assert outcome.reason != "scan: nothing to ship -- every failure was left unresolved"
