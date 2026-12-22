import itertools
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from reasona import ci_gate  # noqa: F401
from reasona import config_file, final_phase, gh_pr, gh_review, recurrence_judge
from reasona.cycle_gate import (
    FINAL_CONVERGENCE_WINDOW,
    MAX_ESCALATIONS,
    MAX_FINAL_CYCLES,
    MAX_FINAL_PHASE_ROUNDS,
    MAX_INCONCLUSIVE_ATTEMPTS,
    MAX_SHIP_CYCLES,
    MAX_SYNC_CYCLES,
    FixBudget,
    RecurrenceTracker,
)
from reasona.finding_adapter import MISSING_BLOCK_CAUSE, ReviewResult, RoleStatus, parse_text_contract
from reasona.final_phase import (
    BLOCKED,
    MERGED,
    NEEDS_REVIEW,
    PR_OPEN,
    STOPPED,
    build_squash_message,
    is_up_to_date,
    run_final_stage,
    sync_head_to_remote,
    sync_main,
)
from reasona import cycles_log, ledger, orchestrate, plan_contract
from reasona.model_config import ResolvedModel
from reasona.plan_compile import PlanError, PRUnit
from reasona.plan_contract import (
    BODY_LIMIT,
    FIXED_TEXT_LIMIT,
    ContractChange,
    PlanChangeResolution,
    build_hold_record,
    change_entry,
    diff_contract,
)
from reasona.pr_cycle import (
    UNCOMMITTED_FIX_LEAD,
    RoleRunResult,
    _current_unit_manifest,
    _manifest_changed,
    _manifest_fingerprint,
)
from reasona.ship_gate import GateOutcome, ShipDecision

_UNIT = PRUnit(index="1", title="add subtract()", section="## PR 1: add subtract()\n\n- [ ] x\n")

_RESOLVED = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "d"),
    "review": ResolvedModel("review", "opus", "claude", "high", "d"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "medium", "d"),
    "bugbot": ResolvedModel("bugbot", "x", "kilo", "high", "d"),
    "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "d"),
    "final_audit": ResolvedModel("final_audit", "opus", "claude", "high", "d"),
    "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "d"),
}

PASS_TEXT = "VERDICT: PASS\n"
MUST_FIX_TEXT = (
    "MUST_FIX:\n- [HIGH] src/a.py:1 f\n  || contract: c\n  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
)
#: A finding about the PR's own metadata, not repository content -- one of
#: the spellings `_pr_meta_fix_authorized()` accepts. Every description-fix
#: test below needs one of these in the cycle's MUST_FIX list: a
#: `PR-DESCRIPTION-FIX` block no current finding asked for is ignored, so
#: `MUST_FIX_TEXT` (a code-only finding) is not enough to reach the
#: behavior these tests are actually about.
PR_META_MUST_FIX_TEXT = (
    "MUST_FIX:\n- [HIGH] PR description\n  || contract: c\n  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
)
#: One cycle, two findings of different kinds -- a PR-metadata one
#: (authorizing a `PR-DESCRIPTION-FIX` block) alongside an ordinary code
#: one, so a single dispatch can land the description half while its code
#: half is discarded by the CI gate.
MIXED_MUST_FIX_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] PR description\n  || contract: c\n  || scenario: s\n  || fix: x\n"
    "- [HIGH] src/a.py:1 f\n  || contract: c\n  || scenario: s\n  || fix: x\n"
    "\nVERDICT: FAIL\n"
)


def _pass_ship():
    return ShipDecision("pr-1", True, [GateOutcome("review", True, "PASS")])


def _fail_ship():
    return ShipDecision("pr-1", False, [GateOutcome("acceptance", False, "AC-1 failed")])


# --- squash message ---------------------------------------------------------

def test_message_is_built_and_independently_guarded():
    msg, reason = build_squash_message(unit_type="feat", title="add subtract()")
    assert msg.title == "feat: add subtract()"
    assert reason == "ok"


def test_a_plain_message_is_the_subject_alone():
    msg, reason = build_squash_message(
        unit_type="feat", title="Fix the parser: handle tabs", style=config_file.TitleStyle.PLAIN,
    )
    assert msg.title == "Fix the parser: handle tabs"
    assert reason == "ok"


def test_a_plain_title_the_guard_refuses_falls_back_to_the_built_one():
    msg, reason = build_squash_message(
        unit_type="feat", title="feat: handle tabs", fallback=("feat", "Handle tabs"),
        style=config_file.TitleStyle.PLAIN,
    )
    assert msg.title == "Handle tabs"


def test_a_title_violation_blocks_rather_than_being_repaired():
    """`guard` re-derives validity without consulting `build`; a disagreement
    is a defect in the pair, never something to hand-edit around."""
    msg, reason = build_squash_message(unit_type="feat", title="add subtract() #42")
    assert msg is None
    assert "rejected by its own guard" in reason


def test_a_trailer_only_body_is_cleaned_by_the_builder_not_the_guard():
    # squash.build() strips a trailer line outright while cleaning the
    # body, so guard() finds nothing left to object to -- the
    # body ends up empty either way, but via the builder doing its job, not
    # via the TITLE_ONLY fallback below.
    msg, reason = build_squash_message(
        unit_type="fix", title="repair parser",
        body_lines=["Co-authored-by: someone <x@y>"],
    )
    assert msg is not None and msg.body == ""
    assert reason == "ok"


def test_audit_blocks_when_the_profile_defines_no_prompt(tmp_path):
    """B-7: a missing final_audit prompt is treated the same as a missing
    review/compliance prompt (_missing_prompt_reason -> ABORT/blocked), not
    silently passed -- this stage only runs after a fix already happened,
    so silently passing here means the PR's last-line audit never ran and
    left no trace."""
    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="nonexistent", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(),
        run_role_fn=lambda **kw: pytest.fail("must not dispatch"),
    )
    assert passed is False and dispatches == []
    assert "final_audit" in reason


def test_run_final_audit_stops_before_its_own_dispatch_when_a_stop_is_pending(tmp_path, rust_dev_prompts):
    """`FinalPhaseStopped` is raised right before the cycle's own audit
    dispatch -- checked at the same point `dev_limits` is re-resolved.
    `run_final_phase()`'s own test covers the caught-and-translated-to-
    `"stopped"` half; this one is `run_final_audit()` in isolation."""
    from reasona import ledger

    ledger.request_stop(tmp_path, "plan", reason="pausing")

    with pytest.raises(final_phase.FinalPhaseStopped) as exc_info:
        final_phase.run_final_audit(
            workdir=tmp_path, stage_name="pr-1", pr_title="t",
            profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
            budget=FixBudget(), recurrence=RecurrenceTracker(),
            run_role_fn=lambda **kw: pytest.fail("must not dispatch"),
            plan_name="plan",
        )
    assert exc_info.value.dispatches == []
    # No longer cleared here -- `orchestrate.run_plan()` is the one place
    # that clears it now, once every unit in the run has settled, so it
    # stays visible to any other in-flight or not-yet-ready unit that
    # still needs to see it this run.
    assert ledger.stop_requested(tmp_path, "plan") is not None


def test_audit_runs_on_the_final_audit_model(tmp_path, rust_dev_prompts):
    seen = {}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        seen["model"] = model.model
        seen["role"] = role
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed
    assert seen["model"] == "opus"  # resolved["final_audit"]


#: 61-dev's plan 61 PR 11 report: the final audit demanded `make ci` -- this
#: project's configured `ci.full` -- while dev's own dispatch prompt forbids
#: running anything but `ci.fast`. `finding_adapter.demote_forbidden_ci_
#: findings()` has its own unit coverage (`tests/test_finding_adapter.py`);
#: this is the wiring into `run_final_audit()` itself.
_FORBIDDEN_CI_MUST_FIX = """\
MUST_FIX:
- [MEDIUM] PR body
  || contract: CONTRIBUTING.md requires make ci evidence for the whole change.
  || scenario: the body only shows an earlier HEAD's make ci result.
  || fix: run make ci at the current HEAD and record the actual result.

VERDICT: FAIL
"""


def test_a_must_fix_demanding_the_forbidden_ci_full_command_never_blocks_the_audit(tmp_path, rust_dev_prompts):
    (tmp_path / ".reasona").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "ci:\n  fast: cargo check\n  full: make ci\n", encoding="utf-8",
    )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=parse_text_contract(_FORBIDDEN_CI_MUST_FIX),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed, reason


def test_audit_role_picks_up_a_mid_call_model_switch_via_a_fresh_local_session(
    tmp_path, rust_dev_prompts,
):
    """`_warm_audit_session()` warms ONE local (never `session_store`-
    backed) session id -- but `run_final_audit()` still refreshes
    `final_audit` per cycle like every other role now does
    (`resolve_models_fn`), it just never hands a changed model to the
    EXISTING session id. A mismatch re-warms a brand new local session
    instead (docs/ARCHITECTURE.md §3.50) -- proven here by a switch mid-
    call landing on the very next cycle, with a genuinely NEW session id
    and `new_session=True` on that cycle (not just cycle 1), and the
    session then staying stable (resumed) for any cycle after that."""
    seen_audit_models: list[str] = []
    seen_sessions: list[tuple[str, bool]] = []  # (session_id, new_session) per audit dispatch
    switch = {"flip": False}

    def _resolve_models():
        if not switch["flip"]:
            return _RESOLVED
        swapped = dict(_RESOLVED)
        swapped["final_audit"] = ResolvedModel("final_audit", "gpt-5-final", "codex", "high", "runtime")
        return swapped

    def _fn(*, workdir, role, prompt, model, rundir, cycle, session_id="", new_session=False,
             label=None, **_):
        if role == "compliance":
            seen_audit_models.append(model.model)
            seen_sessions.append((session_id, new_session))
            switch["flip"] = True  # flip right after cycle 1's own audit dispatch
            # A DIFFERENT finding each cycle so RecurrenceTracker never
            # escalates -- unrelated to what this test isolates. cycle 3
            # PASSes to end the loop after two MUST_FIX cycles.
            result = parse_text_contract(
                PASS_TEXT if cycle >= 3 else
                MUST_FIX_TEXT.replace("src/a.py:1 f", f"src/a.py:{cycle} f{cycle}")
            )
        else:  # backend -- the dev-fix dispatch, unrelated to this test
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
        resolve_models_fn=_resolve_models,
    )
    assert passed
    assert seen_audit_models == ["opus", "gpt-5-final", "gpt-5-final"]

    cycle1_session, cycle1_new = seen_sessions[0]
    cycle2_session, cycle2_new = seen_sessions[1]
    cycle3_session, cycle3_new = seen_sessions[2]
    assert cycle1_new is True  # the very first dispatch, as always
    assert cycle2_new is True  # the switch landed here -- also a fresh session, not cycle 1 only
    assert cycle2_session != cycle1_session  # a genuinely NEW local session, not the old one reused
    assert cycle3_new is False  # no further switch -- cycle 2's new session is resumed normally
    assert cycle3_session == cycle2_session


def test_audit_prompt_carries_the_pr_and_worktree_identity(tmp_path, rust_dev_prompts):
    """R-1: final_audit's prompt was the only role dispatch carrying NO PR
    unit/worktree identity at all -- unlike review/recheck/bugbot/compliance,
    which now get it via pr_cycle._pr_unit_context_block()."""
    seen = {}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        seen["prompt"] = prompt
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="PR 4: Add caching",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert "PR 4: Add caching" in seen["prompt"]
    assert str(tmp_path) in seen["prompt"]


def test_audit_findings_spend_the_final_stage_budget(tmp_path, rust_dev_prompts):
    """The `final` stage had no producer until now; MAX_FINAL_CYCLES bounds
    the audit's own fix loop."""
    budget = FixBudget()

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        result = (
            parse_text_contract(MUST_FIX_TEXT) if role == "compliance"
            else ReviewResult(role_status=RoleStatus.COMPLETE)
        )
        return RoleRunResult(role=role, cycle=cycle, review_result=result,
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is False
    assert budget.final_cycles > 0


def test_final_audit_logs_its_dev_fix_dispatch_to_cycles_log(tmp_path, rust_dev_prompts):
    """The pre-existing gap this closes: only the audit's OWN compliance
    dispatch was ever recorded to `cycles_log` -- the `_run_dev_fix()`
    dispatch it triggers on a MUST_FIX never was, unlike review/scan's
    identical fix dispatches (already logged via `pr_cycle.py`'s own
    `_log()`)."""
    from reasona import cycles_log

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    rows = cycles_log.read_records(tmp_path)
    assert any(r["stage"] == "final" and r.get("role", "").startswith("backend") for r in rows)


def _add_origin(workdir: Path) -> Path:
    """A local bare repo wired as `origin` -- `git push` needs a real
    remote to push TO, and a local path works identically to a real
    GitHub remote for `git push`'s own purposes, with no network. Placed
    as a SIBLING of `workdir` (not inside it): `workdir` is a git working
    tree its own fake fix cycle runs `git add -A` in, which would other-
    wise pick up the bare repo as an untracked directory."""
    bare = workdir.parent / f"{workdir.name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, text=True)
    _run_git("git", "remote", "add", "origin", str(bare), cwd=workdir)
    return bare


def _commits_on_remote(bare: Path) -> list[str]:
    result = subprocess.run(
        ["git", "log", "--format=%H", "refs/heads/main"], cwd=str(bare),
        capture_output=True, text=True,
    )
    return result.stdout.splitlines()


def test_final_audit_mirrors_a_landed_fix_commit_to_its_backup_ref(tmp_path, rust_dev_prompts):
    """Real incident (target-repo): a fix that exists only inside
    a worktree dies with it -- 269 such commits had to be recovered by
    `git fsck`. This phase no longer pushes to the PR branch per fix (that
    woke `bugbot`/`compliance` on a state nothing reads); it mirrors to a
    ref outside `refs/heads/`, which survives worktree removal and `git
    gc` while raising no `pull_request` event."""
    _init_repo(tmp_path)
    bare = _add_origin(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    local_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), capture_output=True, text=True,
    ).stdout.strip()
    # Reachable from the backup ref -- and NOT from any branch, so no
    # `pull_request` event and no bot wakeup.
    mirrored = subprocess.run(
        ["git", "rev-parse", final_phase.backup_ref_for(None, "pr-1")], cwd=str(bare),
        capture_output=True, text=True,
    ).stdout.strip()
    assert mirrored == local_head
    assert local_head not in _commits_on_remote(bare)


def test_final_audit_does_not_block_when_the_backup_mirror_fails(tmp_path, rust_dev_prompts):
    """The mirror is durability, not correctness -- correctness is enforced
    once, at `run_final_stage()`'s pre-merge push gate. A failed mirror
    costs the safety net for that window and must not fail an otherwise
    clean audit."""
    _init_repo(tmp_path)
    _run_git("git", "remote", "add", "origin", str(tmp_path.parent / "does-not-exist.git"), cwd=tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason


def test_final_audit_fails_fast_when_a_fix_cycle_lands_no_commit(tmp_path, rust_dev_prompts):
    """Real incident (target-repo PR #1454): a fix cycle that
    lands no new commit (dev decided there was nothing to change, or its
    commit never happened) leaves the NEXT cycle staring at the identical
    PR the previous cycle already reported -- re-dispatching yet another
    fix cycle only repeats the same no-op. This must fail on the very next
    FIX_REQUIRED verdict, not after burning the full escalation budget on
    identical repeats."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                                 raw_output_path=Path("/dev/null"))
        # Dev "fixes" without ever touching git -- no commit lands.
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is False
    assert "made no new commit" in reason
    # The check compares LOCAL HEAD. Naming the remote sent a reader to the
    # push step on target-repo plan 56 PR 2, where the real cause
    # was an edit that was never committed.
    assert "remote" not in reason
    # Cycle 1's audit + fix, cycle 2's audit -- blocked on cycle 2's own
    # verdict, never dispatching a THIRD fix cycle over the same no-op.
    audit_dispatches = [d for d in dispatches if d.is_final_audit]
    assert len(audit_dispatches) == 2


# --- the PR's own description: dev returns a block, the orchestrator writes it

# One definition of "a body `gh_pr.validate_pr_meta()` accepts", imported
# rather than copied: the skeleton it checks is `gh_pr`'s own, and a second
# copy here would drift the moment that changes.
from tests.test_gh_pr import _clean_pr_body  # noqa: E402


def _dev_raw(tmp_path, text, name="dev-raw.txt"):
    """A dev raw-output file, placed OUTSIDE the unit worktree.

    Production writes a dispatch's raw output under the run directory, which
    is never the worktree the fix is judged in. A fixture that writes it
    inside `workdir` instead leaves an untracked file there, so
    `_run_dev_fix()` records uncommitted work and `evaluate()` grants the
    uncommitted-work retry -- and a negative test about the DESCRIPTION path
    then passes on a retry no production run would have granted.
    """
    path = tmp_path.parent / f"{tmp_path.name}-raw" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _description_fix_block(tmp_path, title="fix: corrected title", body=None, name="dev-raw.txt", lead=""):
    """A dev raw output carrying a `PR-DESCRIPTION-FIX` block --
    `gh_pr.parse_description_fix()`'s own input shape. The default pair
    passes `validate_pr_meta()` for issue 1, which is what the apply path
    requires before it writes anything."""
    body = _clean_pr_body(1) if body is None else body
    return _dev_raw(
        tmp_path,
        f"{lead}=== PR-DESCRIPTION-FIX ===\nTITLE: {title}\nBODY:\n{body}\n=== END PR-DESCRIPTION-FIX ===\n",
        name,
    )


def _dev_dispatches(dispatches):
    return [d for d in dispatches if not d.is_final_audit]


@pytest.mark.usefixtures("pr_issue_on")
def test_a_description_only_fix_counts_as_landed_despite_no_commit(tmp_path, rust_dev_prompts, monkeypatch):
    """Real incident (target-repo PR #1454): three of the findings
    were about the PR's own DESCRIPTION. `gh_pr.repair_pr()` is the only way
    to fix one and it makes no commit, so judging "did this fix land" by
    HEAD alone fails the very fix the finding asked for -- the same
    fast-fail that exists to catch a genuine no-op. The PR's title+body is
    the other surface the audit re-reads, so a move there counts too. Dev
    itself never touches the PR: it returns a `PR-DESCRIPTION-FIX` block,
    which `run_final_audit()` applies outside the agent."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    repair_calls = []

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        repair_calls.append((pr_url, title, body, issue_num))
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    block = _description_fix_block(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PR_META_MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        # Dev returns the block -- no commit, by design.
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert repair_calls == [("https://gh/pr/1", "fix: corrected title", _clean_pr_body(1).strip(), 1)]
    # The fix landed on the PR's metadata alone -- nothing was left behind
    # in the worktree, so no uncommitted-work retry is in play here.
    assert [d.uncommitted_paths for d in _dev_dispatches(dispatches)] == [()]


#: A body `validate_pr_meta()` accepts when the PR closes no issue.
_ISSUELESS_BODY = "## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n\n## Plan reference\nnone"


def test_without_pr_issue_a_description_fix_lands_on_the_unit_branch(tmp_path, rust_dev_prompts, monkeypatch):
    """`pr.issue` off: the branch was never renamed and the PR closes no
    issue, so the block is validated without a closing line and written."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "reasona/plan/pr-1", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    repair_calls = []

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        repair_calls.append((title, body, issue_num))
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    block = _description_fix_block(tmp_path, body=_ISSUELESS_BODY)
    fix_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PR_META_MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        fix_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, _dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed is True, reason
    assert repair_calls == [("fix: corrected title", _ISSUELESS_BODY, None)]
    assert "=== PR-DESCRIPTION-FIX ===" in fix_prompts[0]
    assert "Closes" not in fix_prompts[0]


def test_without_pr_issue_a_refused_block_names_no_closing_line(tmp_path, rust_dev_prompts, monkeypatch):
    """The refusal a dev role reads names only the conditions that apply:
    a missing heading, never a `Closes` line the PR does not carry."""
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    fix_prompts, _dev = _failing_apply_run(
        tmp_path, monkeypatch, issue_branch=False,
        block=_description_fix_block(tmp_path, body=_ISSUELESS_BODY.replace("## Test\nz\n\n", "")),
    )

    assert len(fix_prompts) >= 2
    assert "was NOT applied" in fix_prompts[1]
    assert "in this order: `## Changes`, `## Why we need this`, `## Test`, `## Plan reference`" in fix_prompts[1]
    assert "Closes" not in fix_prompts[1]


#: A PR template the repository keeps, and a body that follows it.
_TEMPLATE = "# PR\n\n<!-- fill this in -->\n\n## Summary\n\n## Risk\n\n- [ ] reviewed\n"
_TEMPLATED_BODY = "## Summary\nx\n\n## Risk\nlow\n\n- [ ] reviewed\n\n## Plan reference\nnone"


def test_a_description_fix_block_is_held_to_the_repository_template(tmp_path, rust_dev_prompts, monkeypatch):
    """The block instruction names the repository template's headings and
    the configured language, and a block keeping only the default headings
    is refused with the template's headings named."""
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "pull_request_template.md").write_text(_TEMPLATE, encoding="utf-8")
    (tmp_path / ".reasona" / "reasona.yml").write_text("pr:\n  language: ko\n", encoding="utf-8")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    fix_prompts, _dev = _failing_apply_run(
        tmp_path, monkeypatch, issue_branch=False, block=_description_fix_block(tmp_path, body=_ISSUELESS_BODY),
    )

    assert "in this order: `## Summary`, `## Risk`, `## Plan reference`" in fix_prompts[0]
    assert "written in this language: ko" in fix_prompts[0]
    assert "was NOT applied" in fix_prompts[1]
    assert "in this order: `## Summary`, `## Risk`, `## Plan reference`" in fix_prompts[1].split("was NOT applied", 1)[1]


def test_a_description_fix_block_following_the_template_is_written(tmp_path, rust_dev_prompts, monkeypatch):
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "pull_request_template.md").write_text(_TEMPLATE, encoding="utf-8")
    calls = []

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, template, **kw):
        calls.append(template.headings())
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    _failing_apply_run(
        tmp_path, monkeypatch, issue_branch=False, block=_description_fix_block(tmp_path, body=_TEMPLATED_BODY),
    )
    assert calls and calls[0] == ("Summary", "Risk", "Plan reference")


def test_a_description_fix_block_is_held_to_the_plain_title_style(tmp_path, rust_dev_prompts, monkeypatch):
    """Under `pr.title: plain` the block instruction asks for the subject
    alone, a `type:` title is refused naming that rule, and a plain one is
    written with the style handed to `repair_pr()`."""
    (tmp_path / ".reasona" / "reasona.yml").write_text("pr:\n  title: plain\n", encoding="utf-8")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    fix_prompts, _dev = _failing_apply_run(
        tmp_path, monkeypatch, issue_branch=False,
        block=_description_fix_block(tmp_path, title="fix: corrected title", body=_ISSUELESS_BODY),
    )
    assert "the subject alone with no type prefix" in fix_prompts[0]
    assert "`<type>: <subject>`" not in fix_prompts[0]
    assert "no type prefix, opening with a capital letter" in fix_prompts[1].split("was NOT applied", 1)[1]



def test_a_plain_description_fix_block_is_written_under_the_plain_title_style(tmp_path, rust_dev_prompts, monkeypatch):
    (tmp_path / ".reasona" / "reasona.yml").write_text("pr:\n  title: plain\n", encoding="utf-8")
    calls = []

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, title_style, **kw):
        calls.append((title, title_style))
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    _failing_apply_run(
        tmp_path, monkeypatch, issue_branch=False,
        block=_description_fix_block(tmp_path, title="Correct the title", body=_ISSUELESS_BODY),
    )
    assert calls and calls[0] == ("Correct the title", config_file.TitleStyle.PLAIN)


_PLAN = "66-3-retired-history-comment-cleanup-plan"


def _audit_with_description_fix(tmp_path, monkeypatch, block):
    """One final audit whose dev returns `block` against a MUST_FIX filed
    under the PR description, with every `repair_pr()` call recorded."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    repair_calls = []

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        repair_calls.append((title, body))
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PR_META_MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", plan_name=_PLAN,
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    return repair_calls


def test_a_description_fix_body_loses_plan_references_but_keeps_its_identity_line(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """Dev writes a whole PR body, and nothing it writes went through the
    scrub `generate_pr_summary()`'s output does: a bullet about this plan's
    own `files:` edit and a local path reached the PR as written. The
    `## Plan reference` line is the unit's identity
    (`find_duplicate_pr()`), so it keeps the plan name."""
    reference = gh_pr.plan_unit_reference(_PLAN, "7")
    body = (
        "## Changes\n- Drop the retired comment\n- plan 66-3의 PR 7 files: 목록 확장\n"
        "- Read /Users/someone/notes.md for context\n\n"
        "## Why we need this\ny\n\n## Test\nz\n\n"
        f"## Plan reference\n{reference}\n\nCloses #1\n"
    )
    calls = _audit_with_description_fix(tmp_path, monkeypatch, _description_fix_block(tmp_path, body=body))

    assert len(calls) == 1
    written = calls[0][1]
    assert "Drop the retired comment" in written
    assert "목록 확장" not in written
    assert "/Users/" not in written and "<local path>" in written
    assert reference in written


def test_a_description_fix_title_naming_the_plan_is_rejected(tmp_path, rust_dev_prompts, monkeypatch):
    """A title is not cut into a broken subject: one naming this unit's plan
    or a unit number is refused, and dev is told why."""
    block = _description_fix_block(tmp_path, title="fix: finish plan 66-3 PR 7")
    calls = _audit_with_description_fix(tmp_path, monkeypatch, block)

    assert calls == []


def test_a_clean_description_fix_is_written_unchanged(tmp_path, rust_dev_prompts, monkeypatch):
    calls = _audit_with_description_fix(tmp_path, monkeypatch, _description_fix_block(tmp_path))

    assert calls == [("fix: corrected title", _clean_pr_body(1).strip())]


def test_a_confirmed_description_fix_still_counts_as_landed_when_the_post_fix_read_fails(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """`repair_pr()` already confirms the edit landed via its OWN post-edit
    read (`gh_pr._view_meta()`) before this orchestrator ever reaches its
    SEPARATE, later `pr_meta()` call for `post_fix_meta` -- an unrelated
    transient `gh` failure on THAT read must not erase evidence the fix
    already confirmed. Before this, an unreadable post-fix read left
    `meta_moved` (and so `last_fix_landed`) `False`, and the identical
    MUST_FIX surviving to the next cycle was fast-failed by `evaluate()`'s
    `unchanged_since_last_fix` no-op check even though the description fix
    that answered it had, in fact, landed."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    reads = {"n": 0}

    def _pr_meta(_workdir):
        reads["n"] += 1
        if reads["n"] == 3:
            # The post-fix read this test is about -- separate from, and
            # AFTER, `repair_pr()`'s own already-confirmed write below.
            return None
        return meta["pair"]

    monkeypatch.setattr(final_phase, "pr_meta", _pr_meta)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    block = _description_fix_block(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PR_META_MUST_FIX_TEXT if cycle <= 2 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    # If `last_fix_landed` had wrongly read `False` here, `evaluate()`'s
    # `unchanged_since_last_fix` branch would have ended the stage as a
    # no-op right after cycle 1 -- a second dev dispatch (cycle 2) proves
    # the confirmed fix was credited instead.
    assert {d.cycle for d in _dev_dispatches(dispatches)} == {1, 2}


def test_a_description_fix_matching_the_current_pair_is_rejected_without_writing(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """A block that already matches the PR's current title and body -- dev
    copied the `Current title:`/`Current body:` shown to it, or found
    nothing left to change -- must not count as landed. `repair_pr()`
    writes before it validates, so even a no-op write comes back `True`
    once GitHub confirms it, and crediting that as `_DESC_APPLIED` would
    make `last_fix_landed` `True` for a cycle where nothing moved: the
    `unchanged_since_last_fix` fast-fail this test's siblings above rely on
    would never fire, and a dev that keeps returning the same unchanged
    block would spend the stage's whole fix budget on it. This must be
    refused BEFORE `repair_pr()` is ever called."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    current_pair = ("fix: corrected title", _clean_pr_body(1).strip())
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: current_pair)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    repair_calls = []
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: repair_calls.append((a, k)) or (True, "repaired after 1 attempt(s)"))
    block = _description_fix_block(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PR_META_MUST_FIX_TEXT),
                                 raw_output_path=Path("/dev/null"))
        # Dev keeps returning the same block every cycle -- the PR already
        # carries it, so there is nothing left for it to change.
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    # Never written: the no-op guard refuses before `repair_pr()` runs.
    assert repair_calls == []
    # The identical MUST_FIX finding never moves the tree or the PR's
    # metadata, so the stage's own no-op fast-fail ends it, rather than
    # burning the fix budget on a block that could never land anything.
    assert passed is False


def test_a_dev_result_with_no_block_calls_no_repair_pr(tmp_path, rust_dev_prompts, monkeypatch):
    """The ordinary cycle: dev fixes code, says nothing about the
    description, and nothing outside the agent touches the PR."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    repair_calls = []
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: repair_calls.append((a, k)) or (True, "ok"))
    raw = _dev_raw(tmp_path, "- fixed: src/a.py\n")

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=raw)

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert repair_calls == []


def test_a_block_is_refused_when_no_finding_is_about_the_pr_itself(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """A `PR-DESCRIPTION-FIX` block is dev's answer to a finding, never a
    finding of its own. This cycle's audit reports only a code finding
    (`MUST_FIX_TEXT`: `src/a.py:1 f`) -- nothing about the PR's own title or
    body -- so a structurally valid block dev returns anyway must not
    reach `gh`: nothing this cycle found justifies writing to the PR. Dev
    keeps returning the identical block every cycle (it never touches the
    worktree either), so the stage's own no-op fast-fail is what ends it --
    the same way an unauthorized no-op does for a plain code finding."""
    _init_repo(tmp_path)
    _add_code_file(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("old title", "old body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    block = _description_fix_block(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    # Never written -- the PR's metadata never moved, and the same code
    # finding recurring with no landed fix is what ends the stage.
    assert final_phase.pr_meta(tmp_path) == ("old title", "old body")
    assert passed is False
    # Treated as no block at all: no retry allowance, no second dispatch
    # asking for the block again -- the stage ends on its own no-op check
    # after the one fix it would have run anyway.
    assert "made no new commit" in reason
    assert len([d for d in dispatches if not d.is_final_audit]) == 1


def _add_code_file(workdir: Path) -> None:
    """A real `src/a.py` -- the file `MUST_FIX_TEXT` names -- for a stub dev
    that commits a code fix to it each cycle."""
    (workdir / "src").mkdir(exist_ok=True)
    (workdir / "src" / "a.py").write_text("x = 1\n")
    _run_git("git", "add", "-A", cwd=workdir)
    _run_git("git", "commit", "-q", "-m", "code", cwd=workdir)


def _one_finding(line: str, contract: str = "c") -> str:
    return (
        f"MUST_FIX:\n{line}\n  || contract: {contract}\n  || scenario: s\n  || fix: x\n\n"
        "VERDICT: FAIL\n"
    )


@pytest.mark.parametrize(
    "line",
    [
        "- [HIGH] PR description",
        "- [HIGH] PR title",
        "- [HIGH] PR body",
        "- [HIGH] pr Description",
        "- [HIGH] PR:1 description",
        # This PR's own URL stands in for `PR` -- whatever words its
        # repository name holds, and allowing a trailing slash or case.
        "- [HIGH] https://example.invalid/org/ci-infra/pull/12 description",
        "- [HIGH] https://example.invalid/org/ci-infra/pull/12/ body",
        "- [HIGH] https://example.invalid/Org/CI-Infra/pull/12 title",
        # A section of the body named after the subject -- the audit wrote
        # these on a real run, and the block answering them was dropped.
        "- [MEDIUM] PR body Changes",
        "- [MEDIUM] PR body Plan reference",
        "- [HIGH] PR title wording",
        "- [HIGH] https://example.invalid/org/ci-infra/pull/12 description Test section",
    ],
)
def test_the_documented_pr_metadata_location_authorizes_a_block(line):
    findings = parse_text_contract(_one_finding(line)).must_fix
    assert final_phase._pr_meta_fix_authorized(findings, pr_url=_OWN_PR_URL)


#: The PR the authorization tests are run for.
_OWN_PR_URL = "https://example.invalid/org/ci-infra/pull/12"


@pytest.mark.parametrize(
    "line, contract",
    [
        # Repository content, existing or not -- a review asking for a
        # missing test file is the case that must never write to the PR.
        ("- [HIGH] tests/missing_regression.py", "add a regression test for the description path"),
        ("- [HIGH] src/does_not_exist.py", "c"),
        ("- [HIGH] a.txt description", "the title is wrong"),
        # Any other location that is not the documented one.
        ("- [HIGH] PR checks", "required checks must pass before the body is reviewed"),
        ("- [HIGH] PR labels", "c"),
        ("- [HIGH] PR summary", "c"),
        ("- [HIGH] Pull request", "c"),
        ("- [HIGH] PR", "the description is wrong"),
        ("- [HIGH] PR-description", "c"),
        ("- [HIGH] somewhere-else description", "c"),
        # A subject word anywhere but right after the location.
        ("- [HIGH] PR checks body", "c"),
        ("- [HIGH] PR bodyguard section", "c"),
        ("- [HIGH] src/a.py body text", "c"),
        # Another page of this PR, or its URL with no subject.
        ("- [HIGH] https://example.invalid/org/ci-infra/pull/12/checks description", "c"),
        ("- [HIGH] https://example.invalid/org/ci-infra/pull/12", "the description is wrong"),
        # Some OTHER PR's description -- a linked PR, another repository,
        # another number -- is not this PR's.
        ("- [HIGH] https://example.invalid/other/repo/pull/12 description", "c"),
        ("- [HIGH] https://example.invalid/org/ci-infra/pull/13 description", "c"),
        ("- [HIGH] https://example.invalid/org/ci-infra/issues/12 description", "c"),
        # Decorated forms of the marker, which the item parser reads as a
        # different path.
        ("- [HIGH] `PR description`", "c"),
        ("- [HIGH] **PR description**", "c"),
    ],
)
def test_a_block_is_not_authorized_by_any_other_location(line, contract):
    """The gate accepts the marker the audit is told to use and nothing it
    would have to guess at: a missing file is not PR metadata, neither is a
    spelling the audit was never given, and neither is another PR's URL."""
    findings = parse_text_contract(_one_finding(line, contract)).must_fix
    assert not final_phase._pr_meta_fix_authorized(findings, pr_url=_OWN_PR_URL)


def test_no_url_location_is_authorized_when_this_pr_has_no_url():
    findings = parse_text_contract(_one_finding(f"- [HIGH] {_OWN_PR_URL} description")).must_fix
    assert not final_phase._pr_meta_fix_authorized(findings, pr_url="")


def test_the_audit_is_told_where_to_file_a_pr_metadata_finding(tmp_path, rust_dev_prompts):
    """The location the gate accepts is stated in the audit's own prompt,
    appended by `run_final_audit()` -- so it reaches every profile, an
    operator's override of `final_audit.md` included."""
    _init_repo(tmp_path)
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audit_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert "[PR metadata findings]" in audit_prompts[0]
    # The example is the plain item shape the gate reads, not a decorated one.
    assert "\n- [HIGH] PR description" in audit_prompts[0]
    assert "no backticks" in audit_prompts[0]
    example = parse_text_contract(_one_finding("- [HIGH] PR description")).must_fix
    assert final_phase._pr_meta_fix_authorized(example, pr_url="")


# --- the PR's own title/body in the audit's prompt trailer ------------------

def test_pr_meta_trailer_renders_the_pair_and_the_auditable_sentence():
    assert final_phase._pr_meta_trailer(None, None) == ""
    assert final_phase._pr_meta_trailer("https://gh/pr/1", None) == "[PR title/body]: could not be read\n"
    rendered = final_phase._pr_meta_trailer("https://gh/pr/1", ("t", "b"))
    assert "[PR title]: t" in rendered
    assert "[PR body]:\nb" in rendered
    assert final_phase._PR_META_AUDITABLE_LINE in rendered


def test_the_audit_prompt_trailer_carries_the_prs_title_and_body(tmp_path, rust_dev_prompts, monkeypatch):
    """`run_final_audit()` reads the PR's current title and body once per
    cycle and appends them to the trailer beside `[Current PR unit]`/
    `[Worktree]`, together with the sentence sanctioning a finding about
    the pair itself -- the one thing `final_audit.md` never carries on its
    own (it scopes the audit to the worktree's diff and names no PR
    metadata)."""
    _init_repo(tmp_path)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("fix: the title", "the body text"))
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audit_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    prompt = audit_prompts[0]
    assert "[Current PR unit]: t" in prompt
    assert "[Worktree]:" in prompt
    assert "[PR title]: fix: the title" in prompt
    assert "[PR body]:\nthe body text" in prompt
    assert final_phase._PR_META_AUDITABLE_LINE in prompt
    assert prompt.index("[Current PR unit]") < prompt.index("[PR title]")


def test_an_operator_override_of_final_audit_md_still_receives_the_trailer(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The pair and its auditable sentence are appended by `run_final_audit()`
    itself, never baked into `final_audit.md` -- so an operator's own
    project-layer override of that file receives them exactly like the
    packaged copy would."""
    (rust_dev_prompts / "final_audit.md").write_text("Operator's own custom audit instructions.\n")
    _init_repo(tmp_path)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("t", "b"))
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audit_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    prompt = audit_prompts[0]
    assert "Operator's own custom audit instructions." in prompt
    assert "[PR title]: t" in prompt
    assert final_phase._PR_META_AUDITABLE_LINE in prompt


def test_a_finding_raised_from_the_trailer_alone_reaches_the_fix_loop(tmp_path, rust_dev_prompts, monkeypatch):
    """The audit needs no `gh` call of its own: told the pair in its own
    prompt trailer, a finding about it (`PR_META_MUST_FIX_TEXT`) reaches
    dev's fix dispatch as an ordinary MUST_FIX -- the trailer alone, not a
    live read by the audit agent, is what makes this possible."""
    _init_repo(tmp_path)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("wrong title", "body mentions nothing real"))
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("gh_pr.repair_pr must not run here"))

    fix_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PR_META_MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        fix_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=_dev_raw(tmp_path, "- fixed: PR description\n"))

    passed, reason, _dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert len(fix_prompts) == 1
    assert "PR description" in fix_prompts[0]


_THREE_CODE_FINDINGS_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] src/a.py:1 f\n  || contract: c\n  || scenario: s\n  || fix: x\n"
    "- [HIGH] src/b.py:1 f\n  || contract: c\n  || scenario: s\n  || fix: x\n"
    "- [HIGH] src/c.py:1 f\n  || contract: c\n  || scenario: s\n  || fix: x\n"
    "\nVERDICT: FAIL\n"
)


def test_the_metadata_read_happens_once_per_cycle_not_per_finding(tmp_path, rust_dev_prompts, monkeypatch):
    """`_THREE_CODE_FINDINGS_TEXT` reports THREE findings in the same
    cycle, none of them about the PR's own description -- so
    `_apply_description_fix()` parses no block and makes no `pr_meta()`
    call of its own, isolating the two reads a fix cycle costs
    (the trailer read before dispatch, the post-fix comparison read) from
    finding count. A per-finding read would scale with 3; this checks it
    does not."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    events: list[str] = []

    def _pr_meta(_w):
        events.append("meta")
        return ("t", "b")

    def _existing_pr_url(_w):
        events.append("url")
        return "https://gh/pr/1"

    monkeypatch.setattr(final_phase, "pr_meta", _pr_meta)
    monkeypatch.setattr(final_phase, "existing_pr_url", _existing_pr_url)
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("no description block is returned"))

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        events.append(f"{role}-c{cycle}")
        if role == "compliance":
            text = _THREE_CODE_FINDINGS_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        fixed = "- fixed: src/a.py\n- fixed: src/b.py\n- fixed: src/c.py\n"
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=_dev_raw(tmp_path, fixed))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    # One URL read and one metadata read before each audit dispatch, plus
    # cycle 1's post-fix verification read -- never one per finding.
    assert events == [
        "url", "meta", "compliance-c1", "backend-c1", "meta",
        "url", "meta", "compliance-c2",
    ]


def test_a_resumed_cycle_carries_the_pair_read_that_cycle(tmp_path, rust_dev_prompts, monkeypatch):
    """A resumed session remembers the title and body cycle 1 was shown,
    which is the description BEFORE any fix. The confirmation cycle gets
    the short follow-up, and with it the pair read at its own start."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("fix: old title", "old body text")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(final_phase, "_warm_audit_session", lambda **kw: "audit-session")
    audit_calls: list[tuple[str, bool]] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, new_session=False,
            label=None, **_):
        if role == "compliance":
            audit_calls.append((prompt, new_session))
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        meta["pair"] = ("fix: new title", "new body text")
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=_dev_raw(tmp_path, "- fixed: src/a.py\n"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert "[PR title]: fix: old title" in audit_calls[0][0]
    resumed_prompt, resumed_new_session = audit_calls[1]
    assert resumed_new_session is False
    assert resumed_prompt.startswith("Follow-up audit (cycle 2)")
    assert "[Current PR unit]" not in resumed_prompt
    assert "[PR title]: fix: new title" in resumed_prompt
    assert "[PR body]:\nnew body text" in resumed_prompt
    assert final_phase._PR_META_AUDITABLE_LINE in resumed_prompt
    assert "old title" not in resumed_prompt


@pytest.mark.parametrize(
    "cycle2_url, cycle2_meta, read_notice",
    [
        (None, ("fix: new title", "new body text"), False),
        ("https://gh/pr/1", None, True),
    ],
    ids=["readable-then-no-url", "readable-then-failed-read"],
)
def test_a_resumed_cycle_without_a_pair_revokes_the_earlier_one(
    tmp_path, rust_dev_prompts, monkeypatch, cycle2_url, cycle2_meta, read_notice,
):
    """Cycle 1 was shown a pair and the sanction to judge it; the resumed
    session keeps both. A cycle 2 that has no pair of its own must say the
    kept one is stale -- without printing a pair or a sanction."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    state = {"url": "https://gh/pr/1", "meta": ("fix: old title", "old body text")}
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: state["url"])
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: state["meta"] if state["url"] else pytest.fail("no URL"))
    monkeypatch.setattr(final_phase, "_warm_audit_session", lambda **kw: "audit-session")
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            audit_prompts.append(prompt)
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        # Changed after the post-fix read, so only cycle 2's own read sees it.
        state["pending"] = (cycle2_url, cycle2_meta)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=_dev_raw(tmp_path, "- fixed: src/a.py\n"))

    real_push_backup = final_phase.push_backup

    def _push_backup(*args, **kwargs):
        # The mirror of a landed fix runs after the post-fix reads; switch the
        # stubs there so cycle 2's pre-dispatch read is the first to see it.
        if "pending" in state:
            state["url"], state["meta"] = state.pop("pending")
        return real_push_backup(*args, **kwargs)

    monkeypatch.setattr(final_phase, "push_backup", _push_backup)

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert final_phase._PR_META_AUDITABLE_LINE in audit_prompts[0]
    assert final_phase._PR_META_STALE_LINE not in audit_prompts[0]

    resumed = audit_prompts[1]
    assert resumed.startswith("Follow-up audit (cycle 2)")
    assert final_phase._PR_META_STALE_LINE in resumed
    assert "[PR title]" not in resumed
    assert "[PR body]" not in resumed
    assert final_phase._PR_META_AUDITABLE_LINE not in resumed
    assert ("could not be read" in resumed) is read_notice


def _audit_losing_the_pair_after_a_description_finding(tmp_path, monkeypatch, *, lost, answers):
    """Cycle 1 reads a pair and reports `PR description`; dev commits a
    code change and returns no block. From cycle 2 the pair is `lost`
    (`"no-url"` or `"failed-read"`) until `answers` says otherwise.
    `answers(cycle)` returns `(audit_text, pair_available_after_dev)`."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    state = {"url": "https://gh/pr/1", "meta": ("fix: old title", "old body text")}
    unavailable = (None, None) if lost == "no-url" else ("https://gh/pr/1", None)
    available = ("https://gh/pr/1", ("fix: new title", "new body text"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: state["url"])
    # The post-fix verification read runs whatever the URL; with none, `gh`
    # finds no PR either.
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: state["meta"] if state["url"] else None)
    monkeypatch.setattr(final_phase, "_warm_audit_session", lambda **kw: "audit-session")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("no block is returned"))
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        text, available_after = answers(cycle)
        if role == "compliance":
            audit_prompts.append(prompt)
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text(f"fixed {cycle}\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        state["pending"] = available if available_after else unavailable
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=_dev_raw(tmp_path, "- fixed: PR description\n"))

    real_head_sha = cycles_log.head_sha

    def _head_sha(workdir):
        # After the post-fix metadata read, so the next cycle's pre-dispatch
        # read is the first to see the switch.
        if "pending" in state:
            state["url"], state["meta"] = state.pop("pending")
        return real_head_sha(workdir)

    monkeypatch.setattr(cycles_log, "head_sha", _head_sha)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    return passed, reason, dispatches, audit_prompts


def test_a_landed_description_fix_survives_a_transient_read_failure(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """Cycle 1's real `PR-DESCRIPTION-FIX` block lands
    (`last_meta_landed=True`). Cycle 2's `pr_meta()` read fails
    transiently and the audit re-reports the same finding anyway -- a
    re-report settles nothing when the write already landed, so the
    cycle is held INCONCLUSIVE rather than fed to the ordinary fix budget
    and recurrence rules. Once the read recovers, the audit sees the
    already-landed correction and the unit passes."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    reads = {"n": 0}

    def _pr_meta(workdir):
        reads["n"] += 1
        return None if reads["n"] == 4 else meta["pair"]

    monkeypatch.setattr(final_phase, "pr_meta", _pr_meta)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    block = _description_fix_block(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PASS_TEXT if cycle >= 3 else PR_META_MUST_FIX_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    audits = [d for d in dispatches if d.is_final_audit]
    assert audits[0].review_result.gate() == "FIX_REQUIRED"
    assert audits[1].review_result.gate() == "INCONCLUSIVE"
    assert len(_dev_dispatches(dispatches)) == 1


@pytest.mark.parametrize("lost", ["no-url", "failed-read"])
def test_a_pass_that_drops_an_unconfirmable_description_finding_never_passes(
    tmp_path, rust_dev_prompts, monkeypatch, lost,
):
    """With no current pair, a PASS cannot have confirmed the previous
    `PR description` finding. The follow-up asks for it to be reported
    again, but a report no longer settles anything on its own -- the
    orchestrator holds the cycle INCONCLUSIVE from its own record when
    the audit drops it anyway, the finding stays listed, and the stage
    ends on the bounded retry."""
    def _answers(cycle):
        return (PR_META_MUST_FIX_TEXT if cycle == 1 else PASS_TEXT), False

    passed, reason, dispatches, audit_prompts = _audit_losing_the_pair_after_a_description_finding(
        tmp_path, monkeypatch, lost=lost, answers=_answers,
    )
    assert passed is False
    assert "inconclusive retry budget exhausted" in reason
    audits = [d for d in dispatches if d.is_final_audit]
    assert audits[0].review_result.gate() == "FIX_REQUIRED"
    assert all(d.review_result.gate() == "INCONCLUSIVE" for d in audits[1:])
    assert "could not be confirmed fixed" in audits[1].error_detail
    assert len(_dev_dispatches(dispatches)) == 1
    for follow_up in audit_prompts[1:]:
        assert final_phase._PR_META_STALE_LINE in follow_up
        assert "the orchestrator decides from its own record" in follow_up
        assert "\n- PR description\n" in follow_up
        assert "[PR title]" not in follow_up
        assert final_phase._PR_META_AUDITABLE_LINE not in follow_up
    assert ("could not be read" in audit_prompts[1]) is (lost == "failed-read")


@pytest.mark.parametrize("lost", ["no-url", "failed-read"])
def test_a_re_reported_unconfirmable_description_finding_reaches_the_fix_loop(
    tmp_path, rust_dev_prompts, monkeypatch, lost,
):
    """No fix has ever landed here (`last_meta_landed` stays `False`), so
    a re-report is read the ordinary way: an ordinary FIX_REQUIRED,
    handled by the fix budget, not held INCONCLUSIVE. Once the pair is
    readable again, a PASS ends it."""
    def _answers(cycle):
        return (PR_META_MUST_FIX_TEXT if cycle <= 2 else PASS_TEXT), cycle >= 2

    passed, reason, dispatches, audit_prompts = _audit_losing_the_pair_after_a_description_finding(
        tmp_path, monkeypatch, lost=lost, answers=_answers,
    )
    audits = [d for d in dispatches if d.is_final_audit]
    assert audits[1].review_result.gate() == "FIX_REQUIRED"
    assert len(_dev_dispatches(dispatches)) >= 2
    assert final_phase._PR_META_STALE_LINE in audit_prompts[1]
    if len(audit_prompts) > 2:
        assert final_phase._PR_META_STALE_LINE not in audit_prompts[2]
        assert "[PR title]: fix: new title" in audit_prompts[2]


_NEW_CODE_FINDING_TEXT = _one_finding("- [HIGH] src/new.py:1 broken")


@pytest.mark.parametrize("lost", ["no-url", "failed-read"])
def test_a_held_cycle_keeps_the_new_finding_it_reported(tmp_path, rust_dev_prompts, monkeypatch, lost):
    """Cycle 2 cannot read the pair, drops `PR description`, and reports a
    new code regression. The hold must not discard that regression: it
    stays on cycle 2's result and is listed beside the description finding
    on every later follow-up, and the unit never passes on it."""
    def _answers(cycle):
        if cycle == 1:
            return PR_META_MUST_FIX_TEXT, False
        return (_NEW_CODE_FINDING_TEXT if cycle == 2 else PASS_TEXT), False

    passed, reason, dispatches, audit_prompts = _audit_losing_the_pair_after_a_description_finding(
        tmp_path, monkeypatch, lost=lost, answers=_answers,
    )
    assert passed is False
    audits = [d for d in dispatches if d.is_final_audit]
    assert audits[1].review_result.gate() == "INCONCLUSIVE"
    assert [f.path for f in audits[1].review_result.must_fix] == ["src/new.py"]
    assert len(audit_prompts) >= 3
    for follow_up in audit_prompts[2:]:
        assert "\n- src/new.py:1 broken\n" in follow_up
        assert "\n- PR description\n" in follow_up
        assert "2 MUST_FIX" in follow_up


def test_pending_meta_findings_ignores_what_this_cycle_reported():
    """`_pending_meta_findings()` takes no report from this cycle at all --
    every PR-metadata finding in `prev_must` stays pending regardless of
    subject or spelling, and a non-metadata (repository-path) finding is
    never one of them."""
    prev = parse_text_contract(PR_META_MUST_FIX_TEXT).must_fix
    url_prev = parse_text_contract(_one_finding(f"- [HIGH] {_OWN_PR_URL} title")).must_fix
    code = parse_text_contract(MUST_FIX_TEXT).must_fix

    assert final_phase._pending_meta_findings(prev, pr_url=_OWN_PR_URL) == prev
    assert final_phase._pending_meta_findings(prev + code, pr_url=_OWN_PR_URL) == prev
    assert final_phase._pending_meta_findings(url_prev, pr_url=_OWN_PR_URL) == url_prev
    assert final_phase._pending_meta_findings(url_prev, pr_url="") == []
    assert final_phase._pending_meta_findings(code, pr_url=_OWN_PR_URL) == []
    assert final_phase._pending_meta_findings([], pr_url=_OWN_PR_URL) == []


def test_a_description_finding_re_reported_under_another_spelling_is_not_held():
    prev = parse_text_contract(PR_META_MUST_FIX_TEXT).must_fix
    body = parse_text_contract(_one_finding("- [HIGH] PR body")).must_fix
    url = parse_text_contract(_one_finding(f"- [HIGH] {_OWN_PR_URL} title")).must_fix
    code = parse_text_contract(MUST_FIX_TEXT).must_fix
    assert final_phase._unconfirmed_meta_findings(prev, body, pr_url=_OWN_PR_URL) == []
    assert final_phase._unconfirmed_meta_findings(prev, url, pr_url=_OWN_PR_URL) == prev
    url_body = parse_text_contract(_one_finding(f"- [HIGH] {_OWN_PR_URL} description")).must_fix
    assert final_phase._unconfirmed_meta_findings(prev, url_body, pr_url=_OWN_PR_URL) == []
    assert final_phase._unconfirmed_meta_findings(prev, code, pr_url=_OWN_PR_URL) == prev
    assert final_phase._unconfirmed_meta_findings(prev, [], pr_url=_OWN_PR_URL) == prev


def _findings(*lines: str) -> list:
    text = "MUST_FIX:\n" + "".join(
        f"{line}\n  || contract: {contract}\n  || scenario: s\n  || fix: x\n" for line, contract in lines
    ) + "\nVERDICT: FAIL\n"
    return parse_text_contract(text).must_fix


def test_one_re_reported_metadata_finding_does_not_confirm_another():
    """A `PR title` and a separate `PR body` finding: re-reporting only the
    title leaves the body pending, and the other way round."""
    prev = _findings(("- [HIGH] PR title", "title wrong"), ("- [HIGH] PR body", "body wrong"))
    title_only = _findings(("- [HIGH] PR title", "title wrong"))
    body_only = _findings(("- [HIGH] PR description", "body still wrong"))
    both = _findings(("- [HIGH] PR body", "x"), ("- [HIGH] PR title", "y"))

    assert [f.symbol for f in final_phase._unconfirmed_meta_findings(prev, title_only, pr_url="")] == ["body"]
    assert [f.symbol for f in final_phase._unconfirmed_meta_findings(prev, body_only, pr_url="")] == ["title"]
    assert final_phase._unconfirmed_meta_findings(prev, both, pr_url="") == []


def test_findings_sharing_a_subject_are_matched_one_to_one():
    prev = _findings(
        ("- [HIGH] PR description", "cites a missing section"),
        ("- [HIGH] PR description", "omits the config change"),
    )
    one = _findings(("- [HIGH] PR description", "omits the config change"))
    two = _findings(("- [HIGH] PR body", "a"), ("- [HIGH] PR description", "b"))

    left = final_phase._unconfirmed_meta_findings(prev, one, pr_url="")
    assert [f.contract for f in left] == ["cites a missing section"]
    assert final_phase._unconfirmed_meta_findings(prev, two, pr_url="") == []


def test_a_held_cycle_keeps_a_body_finding_the_audit_did_not_re_report(tmp_path, rust_dev_prompts, monkeypatch):
    """End to end: cycle 1 reports a title and a body finding; cycle 2
    cannot read the pair and re-reports only the title. No fix has ever
    landed here, so this is matched the ordinary way: the title is
    confirmed by its own re-report, but the body -- never mentioned again
    -- is not, and the cycle is held on it alone."""
    title_and_body = "".join([
        "MUST_FIX:\n",
        "- [HIGH] PR title\n  || contract: t\n  || scenario: s\n  || fix: x\n",
        "- [HIGH] PR body\n  || contract: b\n  || scenario: s\n  || fix: x\n",
        "\nVERDICT: FAIL\n",
    ])

    def _answers(cycle):
        if cycle == 1:
            return title_and_body, False
        return _one_finding("- [HIGH] PR title", "t"), False

    passed, reason, dispatches, audit_prompts = _audit_losing_the_pair_after_a_description_finding(
        tmp_path, monkeypatch, lost="failed-read", answers=_answers,
    )
    assert passed is False
    audits = [d for d in dispatches if d.is_final_audit]
    assert audits[1].review_result.gate() == "INCONCLUSIVE"
    assert "PR body" in audits[1].error_detail
    assert "PR title" not in audits[1].error_detail
    assert "\n- PR body\n" in audit_prompts[2]
    assert "\n- PR title\n" in audit_prompts[2]


def test_union_findings_deduplicates_by_key():
    a = parse_text_contract(MIXED_MUST_FIX_TEXT).must_fix
    b = parse_text_contract(PR_META_MUST_FIX_TEXT).must_fix
    merged = final_phase._union_findings(a, b)
    assert [f.key() for f in merged] == [f.key() for f in a]


def test_a_non_resumed_follow_up_without_a_pair_carries_the_stale_notice():
    findings = parse_text_contract(PR_META_MUST_FIX_TEXT).must_fix
    prompt = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=findings, resumed=False,
        pr_meta_state=final_phase._PrMetaState.ABSENT,
    )
    assert prompt.startswith("BASE")
    assert prompt.rstrip().endswith(final_phase._PR_META_STALE_LINE)


def test_a_body_quoting_the_auditable_sentence_does_not_decide_the_state():
    """The stale notice follows `pr_meta_state`, never the trailer text."""
    trailer = final_phase._pr_meta_trailer("https://gh/pr/1", ("t", final_phase._PR_META_AUDITABLE_LINE))
    absent = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=[], resumed=True, pr_meta_trailer="",
        pr_meta_state=final_phase._PrMetaState.ABSENT,
    )
    present = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=[], resumed=True, pr_meta_trailer=trailer,
        pr_meta_state=final_phase._PrMetaState.PRESENT,
    )
    assert final_phase._PR_META_STALE_LINE in absent
    assert final_phase._PR_META_STALE_LINE not in present


def test_a_resumed_cycle_with_a_pair_carries_no_stale_notice():
    trailer = final_phase._pr_meta_trailer("https://gh/pr/1", ("t", "b"))
    prompt = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=[], resumed=True, pr_meta_trailer=trailer,
        pr_meta_state=final_phase._PrMetaState.PRESENT,
    )
    assert final_phase._PR_META_STALE_LINE not in prompt
    assert prompt.endswith(trailer)


def test_a_non_resumed_follow_up_carries_the_trailer_too():
    prompt = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=[], resumed=False, pr_meta_trailer="TRAILER\n",
        pr_meta_state=final_phase._PrMetaState.PRESENT,
    )
    assert final_phase._PR_META_STALE_LINE not in prompt
    assert prompt.startswith("BASETRAILER\n")
    assert "Follow-up audit (cycle 2)" in prompt


def test_a_line_less_finding_keeps_its_location_in_the_follow_up():
    """`PR description` has no line. Listed back as `PR:None description`
    and repeated by the audit, it would no longer authorize a block."""
    findings = parse_text_contract(MIXED_MUST_FIX_TEXT).must_fix
    follow_up = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=findings, resumed=True,
        pr_meta_state=final_phase._PrMetaState.PRESENT,
    )
    assert "None" not in follow_up
    assert "\n- PR description\n" in follow_up
    assert "\n- src/a.py:1 f\n" in follow_up

    listed = next(line for line in follow_up.splitlines() if line.startswith("- PR"))
    repeated = parse_text_contract(_one_finding(f"- [HIGH] {listed[2:]}")).must_fix
    assert final_phase._pr_meta_fix_authorized(repeated, pr_url="https://gh/pr/1")


def test_a_failed_metadata_read_shows_could_not_be_read_and_raises_nothing(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    _init_repo(tmp_path)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: None)
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audit_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert "[PR title/body]: could not be read" in audit_prompts[0]
    assert "[PR title]" not in audit_prompts[0]
    assert final_phase._PR_META_AUDITABLE_LINE not in audit_prompts[0]


def test_no_pr_url_yields_no_metadata_lines_and_the_audit_still_runs(tmp_path, rust_dev_prompts, monkeypatch):
    _init_repo(tmp_path)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: None)
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: pytest.fail("must not be called with no PR URL"))
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audit_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert "[PR title" not in audit_prompts[0]
    assert "could not be read" not in audit_prompts[0]
    assert final_phase._PR_META_AUDITABLE_LINE not in audit_prompts[0]
    # Identity trailer and the location-marker line still reach the prompt.
    assert "[Current PR unit]: t" in audit_prompts[0]
    assert "[PR metadata findings]" in audit_prompts[0]


def test_a_url_located_description_finding_reaches_the_write(tmp_path, rust_dev_prompts, monkeypatch):
    """End to end: a finding filed under the PR's own URL, in a repository
    whose name holds an attribute word, is applied once and the audit ends
    clean."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: _OWN_PR_URL)
    repair_calls = []

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        repair_calls.append(title)
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)

    passed, reason, _prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path), pass_from=2,
        must_fix_text=_one_finding(
            f"- [HIGH] {_OWN_PR_URL} description",
            "the description cites a section the plan does not have",
        ),
    )
    assert passed is True, reason
    assert repair_calls == ["fix: corrected title"]


def test_a_finding_about_another_prs_description_never_writes_here(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """End to end: the audit names a linked PR's description, under that
    PR's URL. Dev returns a block anyway; it is ignored, and this PR's
    description is never touched."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("old title", "old body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: _OWN_PR_URL)
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path), pass_from=2,
        must_fix_text=_one_finding(
            "- [HIGH] https://example.invalid/other/repo/pull/12 description",
            "the linked PR's description is out of date",
        ),
    )
    assert passed is True, reason
    assert final_phase.pr_meta(tmp_path) == ("old title", "old body")


def test_an_ignored_block_is_named_in_the_next_prompt(tmp_path, rust_dev_prompts, monkeypatch):
    """Dev is told once why its block went unused -- otherwise nothing
    explains why a block it keeps sending never lands -- without being
    asked to build one again or getting a retry for it."""
    _init_repo(tmp_path)
    _add_code_file(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("old title", "old body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    block = _description_fix_block(tmp_path)

    def _answer(cycle):
        # A real code fix each cycle, so the stage keeps going.
        (tmp_path / "src" / "a.py").write_text(f"x = {cycle + 1}\n")
        _run_git("git", "commit", "-q", "-am", f"fix {cycle}", cwd=tmp_path)
        return block

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _answer, must_fix_text=MUST_FIX_TEXT,
    )

    assert passed is True, reason
    assert len(fix_prompts) == 2
    assert "was not used" not in fix_prompts[0]
    assert "was not used" in fix_prompts[1]
    assert "build the block AGAIN" not in fix_prompts[1]


def _failing_apply_run(tmp_path, monkeypatch, *, block, issue_branch=True):
    """Drive two fix cycles whose description block is never applied, and
    return every fix prompt and dev dispatch the audit produced."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    if issue_branch:
        _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    fix_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = PASS_TEXT if cycle >= 3 else PR_META_MUST_FIX_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        fix_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    _passed, _reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    return fix_prompts, _dev_dispatches(dispatches)


def test_a_failed_description_repair_applies_nothing_and_notes_it_next_cycle(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """`repair_pr()` failing (a `gh` error, a violation that persisted) must
    not silently drop the finding: the reason rides into the NEXT fix
    cycle's prompt, and the finding itself stays open for the reviewer to
    re-report, exactly as an unfixed code finding would.

    The second dispatch exists because an unapplied block earns its own
    bounded retry. Nothing else could have earned it here -- dev committed
    nothing, left nothing uncommitted, and the PR's metadata never moved, so
    `evaluate()`'s generic no-op fast-fail is exactly what the retry has to
    step past."""
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: (False, "gh pr edit failed: boom"))
    fix_prompts, dev_dispatches = _failing_apply_run(
        tmp_path, monkeypatch, block=_description_fix_block(tmp_path),
    )

    assert len(fix_prompts) >= 2
    assert "was NOT applied" not in fix_prompts[0]
    assert "was NOT applied" in fix_prompts[1]
    assert "gh pr edit failed: boom" in fix_prompts[1]
    # The retry came from the description path, not from work left lying in
    # the worktree -- the accident that used to grant it.
    assert [d.uncommitted_paths for d in dev_dispatches] == [(), ()]
    assert UNCOMMITTED_FIX_LEAD not in fix_prompts[1]


@pytest.mark.usefixtures("pr_issue_on")
def test_a_block_that_fails_the_pre_write_check_is_never_written(tmp_path, rust_dev_prompts, monkeypatch):
    """`repair_pr()` writes first and validates second, so a block missing
    its `Closes #N` line would already BE the PR's description by the time
    the violation was reported -- and nothing revalidates PR metadata
    between the final audit and the merge. The same `validate_pr_meta()`
    therefore runs before the write, and a block that fails it is never
    handed to `gh` at all."""
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    no_closes = _clean_pr_body(1).replace("Closes #1\n", "")
    fix_prompts, _dev = _failing_apply_run(
        tmp_path, monkeypatch, block=_description_fix_block(tmp_path, body=no_closes),
    )

    assert len(fix_prompts) >= 2
    assert "was NOT applied" in fix_prompts[1]
    # Named as the conditions themselves. `P4`/`P9` are the validator's own
    # vocabulary and mean nothing to the role reading this prompt -- which
    # is the same reason the block instruction never prints a code either.
    assert "last non-blank line must be `Closes #<N>`" in fix_prompts[1]
    assert "P4" not in fix_prompts[1] and "P9" not in fix_prompts[1]


@pytest.mark.usefixtures("pr_issue_on")
def test_no_resolvable_issue_number_applies_nothing_and_notes_it_next_cycle(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """`repair_pr()` needs an issue number, resolved live from the checked-
    out `issue/<N>-<slug>` branch. A branch this pipeline never renamed onto
    that shape (still on its initial branch here) leaves nothing to
    resolve -- the block is not applied, `repair_pr()` is never called, and
    the reason still reaches the next fix prompt."""
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    fix_prompts, dev_dispatches = _failing_apply_run(
        tmp_path, monkeypatch, block=_description_fix_block(tmp_path), issue_branch=False,
    )

    assert len(fix_prompts) >= 2
    assert "no issue number resolved" in fix_prompts[1]
    assert [d.uncommitted_paths for d in dev_dispatches] == [(), ()]


def test_a_description_finding_accounted_on_its_own_line_is_not_unaccounted(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """A description finding's location is not a repository path, and
    `fix_account` drops an account location carrying neither `.` nor `/`.
    So dev writing exactly the line the prompt asks for -- `- fixed: PR
    description` -- used to leave that finding permanently `unaccounted`,
    the silent-omission signal the whole accounting block exists to make
    visible."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: (True, "repaired after 1 attempt(s)"))
    block = _description_fix_block(tmp_path, lead="- fixed: PR description\n\n")
    description_finding = (
        "MUST_FIX:\n"
        "- [HIGH] PR description\n"
        "  || contract: the description must not cite a section that does not exist\n"
        "  || scenario: it cites §9, which the plan does not have\n"
        "  || fix: name the section that carries the change\n"
        "\nVERDICT: FAIL\n"
    )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = description_finding if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    account = _dev_dispatches(dispatches)[0].fix_account
    assert account["unaccounted"] == []
    assert account["fixed"] == 1
    # And the same value is what the run's own log carries.
    from reasona import cycles_log

    row = next(
        r for r in cycles_log.read_records(tmp_path)
        if r.get("role", "").startswith("backend") and r.get("fix_account")
    )
    assert row["fix_account"]["unaccounted"] == []


@pytest.mark.usefixtures("pr_issue_on")
def test_the_fix_prompt_names_the_pr_when_one_exists(tmp_path, rust_dev_prompts, monkeypatch):
    """Dev is the only role allowed to write anything, so it is the one that
    has to be told the description is reachable at all -- the reviewer that
    raised the finding was already doing its half (re-reading the live PR
    each cycle). Nothing said so before this. Dev itself runs no `gh`
    command; it gets the current title/body and returns a block instead."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/7-x", cwd=tmp_path)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/7")
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("current title", "current body"))

    prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        prompts.append(prompt)
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    fix_prompts = [p for p in prompts if "PR-DESCRIPTION-FIX" in p]
    assert fix_prompts, "the fix dispatch must say how to correct the PR's own description"
    assert "gh pr edit" not in fix_prompts[0]
    assert "current title" in fix_prompts[0]
    assert "current body" in fix_prompts[0]
    # What the orchestrator checks before writing, so a block can satisfy it.
    assert "## Why we need this" in fix_prompts[0]
    assert "Closes #7" in fix_prompts[0]


def test_the_fix_prompt_carries_the_prs_real_multiline_body(tmp_path, rust_dev_prompts, monkeypatch):
    """Read at the real command seam, not through a stubbed helper: the
    metadata read is one `gh pr view --json title,body` call, and the body
    that reaches dev must be the Markdown GitHub holds. Read through jq's
    `@tsv` it arrived as a single line with every newline spelled `\\n`, so
    dev was asked to correct a body it had never seen -- and a body rebuilt
    from that escaped line fails `validate_pr_meta()`'s heading and
    `Closes #N` checks, which is a fix that can never land."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/12-x", cwd=tmp_path)

    body = "## Changes\n- a\n\n## Why we need this\nb\n\n## Test\nc\n\n## Plan reference\nnone\n\nCloses #12"
    real_run = final_phase._run

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "view"]:
            if "title,body" in cmd:
                return 0, json.dumps({"title": "feat: x", "body": body}), ""
            return 0, "https://gh/pr/12\n", ""
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _fake_run)
    prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        prompts.append(prompt)
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    fix_prompt = next(p for p in prompts if "PR-DESCRIPTION-FIX" in p)
    assert body in fix_prompt
    assert "\\n" not in fix_prompt.split("Current body:")[1]
    # Two reads of an unmoved description still compare equal, so the
    # landed-fix check keeps working off the same single read.
    assert final_phase.pr_meta_fingerprint(("feat: x", body)) == final_phase.pr_meta_fingerprint(
        final_phase.pr_meta(tmp_path)
    )


#: The title `_description_fix_block()` returns by default -- the fake
#: GitHub below keys off it to mangle dev's write and only dev's.
_DEV_BLOCK_TITLE = "fix: corrected title"


def _gh_seam(monkeypatch, *, view_title_body):
    """Stub `gh pr edit` / `gh pr view` at the command seam both
    `final_phase` and `gh_pr` actually run them through, passing every other
    command (all the git ones) to the real runner.

    `view_title_body()` returns `(code, out, err)` for one `gh pr view
    --json title,body` call. Every recorded edit lands in the returned
    list, in order."""
    edits: list[tuple[str, str]] = []
    real_run = final_phase._run

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append((cmd[cmd.index("--title") + 1], cmd[cmd.index("--body") + 1]))
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            if "title,body" in cmd:
                return view_title_body()
            return 0, "https://gh/pr/1\n", ""
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _fake_run)
    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    return edits


def _audit_over_two_fix_cycles(
    tmp_path, block, *, statuses=None, pass_from=3, must_fix_text=PR_META_MUST_FIX_TEXT, commit=False,
    plan_name=None,
):
    """`run_final_audit()` with a stub audit that reports `must_fix_text`
    until `pass_from`, and a stub dev that returns `block` and commits
    nothing, or one commit per fix when `commit`. `statuses` maps a cycle
    number to a `RoleStatus` for the audit role, for a cycle that has to
    come back INCONCLUSIVE rather than verdict."""
    fix_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            status = (statuses or {}).get(cycle)
            if status is not None:
                return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=status),
                                     raw_output_path=Path("/dev/null"))
            text = PASS_TEXT if cycle >= pass_from else must_fix_text
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        fix_prompts.append(prompt)
        if commit:
            (Path(workdir) / "a.txt").write_text(f"fix {cycle}\n")
            _run_git("git", "add", "-A", cwd=workdir)
            _run_git("git", "commit", "-q", "-m", f"fix {cycle}", cwd=workdir)
        # A callable `block` answers per cycle, for a dev that composes a
        # different block the second time -- which is what the retry
        # addendum asks of it.
        raw = block(cycle) if callable(block) else block
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=raw)

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn, plan_name=plan_name,
    )
    return passed, reason, fix_prompts


def test_a_write_rejected_after_it_landed_is_put_back(tmp_path, rust_dev_prompts, monkeypatch):
    """`repair_pr()` runs `gh pr edit` BEFORE it validates the result, so a
    pair it ends up rejecting may already be the PR's description by the
    time it says so. Once that edit has landed, a post-edit read that
    differs from what was requested cannot be told apart from an
    operator's own edit racing it -- `repair_pr()` reports that as `False`,
    never `None`, since `None` is reserved for a path that never wrote.
    `_settle_failed_repair()` then finds the live pair belongs to neither
    the previous baseline nor this call's own confirmed write, so it
    refuses to restore over it: the phase stops with the differing pair
    left exactly as GitHub reported it, rather than merging over a
    description nobody approved."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)
    before = ("feat: before", _clean_pr_body(1))
    held = {"title": before[0], "body": before[1]}

    def _view():
        return 0, json.dumps(held), ""

    edits = _gh_seam(monkeypatch, view_title_body=_view)
    real_fake = final_phase._run

    def _mangling_run(cmd, workdir, **kw):
        result = real_fake(cmd, workdir, **kw)
        if cmd[:3] == ["gh", "pr", "edit"]:
            title, body = edits[-1]
            # GitHub ends up holding dev's pair minus its closing line --
            # a post-write state `validate_pr_meta()` rejects, which
            # `repair_pr()` can only discover after the write.
            held["title"] = title
            held["body"] = body.replace("Closes #1", "") if title == _DEV_BLOCK_TITLE else body
        return result

    monkeypatch.setattr(final_phase, "_run", _mangling_run)
    monkeypatch.setattr(gh_pr._shell, "run", _mangling_run)

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path),
    )

    assert passed is False
    assert "could not be left in a known state" in reason
    # The mangled write is left exactly as GitHub reported it -- unsafe to
    # restore over, since `repair_pr()` never confirmed the pair was its
    # own.
    assert held["title"] == _DEV_BLOCK_TITLE
    assert "Closes #1" not in held["body"]
    # Exactly the one write: no restore is attempted over an unattributed
    # pair.
    assert len(edits) == 1
    assert len(fix_prompts) == 1


def test_a_write_that_cannot_be_confirmed_stops_the_phase(tmp_path, rust_dev_prompts, monkeypatch):
    """The other half of the same failure: `gh pr edit` succeeds and every
    confirming read after it fails. Nothing can say what the PR's
    description now is, so nothing can restore it either -- the one state
    no further fix cycle improves. The phase stops with the reason on the
    unit rather than carrying an unknown description to the merge."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)
    views = {"n": 0}

    def _view():
        views["n"] += 1
        # The three reads that stand BEFORE the write lands -- the cycle's
        # own baseline read, `_apply_description_fix()`'s own re-read
        # immediately before calling `repair_pr()`, and `repair_pr()`'s own
        # `expected`-baseline precondition read immediately before its
        # first `gh pr edit` -- without any of which nothing would be
        # written at all. Every read after the write fails, which is the
        # case this test is about.
        if views["n"] <= 3:
            return 0, json.dumps({"title": "feat: before", "body": _clean_pr_body(1)}), ""
        return 1, "", "rate limited"

    _gh_seam(monkeypatch, view_title_body=_view)

    passed, reason, _prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path),
    )

    assert passed is False
    assert "could not be left in a known state" in reason


def test_a_failed_repair_is_not_restored_over_an_unrelated_operator_edit(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """`repair_pr()` returning `False` means it wrote at least once, but not
    WHAT the PR now carries is necessarily this call's own doing --
    `_settle_failed_repair()` re-reads it fresh. If that read comes back
    neither the untouched baseline nor a pair `repair_pr()` recorded as its
    own (`owned`), it cannot be attributed to this repair (an operator's own
    edit landed in the gap instead), so nothing is written back over it:
    the phase stops rather than guessing."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        # This call did write, but an operator's own edit is what the PR
        # carries by the time the failure is settled -- neither `current`
        # nor the pair this call was asked to write.
        meta["pair"] = ("feat: an operator's own edit", "operator's own body")
        return False, "pr-meta violation persisted after 3 repair attempt(s): [...]"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    block = _description_fix_block(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PR_META_MUST_FIX_TEXT),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=block)

    passed, reason, _dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed is False
    assert "could not be left in a known state" in reason
    assert "neither its previous one nor one this repair wrote" in reason
    # Never written back: the operator's edit still stands.
    assert meta["pair"] == ("feat: an operator's own edit", "operator's own body")


def test_a_block_is_refused_when_this_cycle_could_not_read_the_description(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """With no baseline there is nothing to correct against and nothing to
    restore to. The prompt already tells dev the description could not be
    read and to say so rather than guess -- but a prompt is an instruction,
    not a guarantee, and a block that comes back anyway must not be written
    over a description nobody here has seen."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: None)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))
    monkeypatch.setattr(
        gh_pr, "restore_pr_meta", lambda *a, **k: pytest.fail("restore_pr_meta must not be called"),
    )

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path),
    )

    # Refused, not unsafe: nothing was written, so the next cycle gets the
    # reason and the finding stays open. A description that is never
    # readable can never be confirmed fixed either, so the stage ends on
    # its bounded inconclusive retry rather than on a clean PASS.
    assert len(fix_prompts) >= 2
    assert "no baseline" in fix_prompts[1] or "could not be read this cycle" in fix_prompts[1]
    assert passed is False
    assert "inconclusive retry budget exhausted" in reason
    assert "known state" not in reason


def test_a_description_changed_during_the_dispatch_is_never_overwritten(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """Dev cannot touch the PR, but a person can, and the pair dev was shown
    was read before the dispatch. Writing the correction now would drop that
    edit silently, and a failed write would then have the settle step read
    the operator's version as its own and "restore" the one it replaced.

    The caller's own re-read (`_apply_description_fix()`'s `live != current`
    check) only catches an edit that lands BEFORE it runs. An edit landing
    in the gap between that check and `repair_pr()`'s own `gh pr edit` is
    invisible to it -- so this interleaves the operator's edit at the ACTUAL
    mutation seam (`gh_pr._shell.run`, which backs `repair_pr()`'s own
    `expected`-baseline precondition), not at the caller's stubbed read, and
    asserts the write never happens: `repair_pr()` is never mocked away here
    for exactly that reason.

    Refusing the stale write is only half of it: the retry that follows
    accepts the operator's pair as its baseline, so a dev that resends its
    first answer unchanged would overwrite the edit on the SECOND cycle
    instead. The retry prompt therefore carries the live pair and asks for
    the block to be built again from it -- this test follows that through
    to the real `gh pr edit` `repair_pr()` finally issues."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    reads = {"n": 0}
    # The operator changes the TITLE, which no finding asked about: it is
    # the change that has to survive dev's fix to the body.
    operator_title = "feat: the title the operator wrote"
    before = ("feat: before", _clean_pr_body(1))
    operator = (operator_title, _clean_pr_body(1))
    corrected_body = _clean_pr_body(1).replace("## Changes\nx", "## Changes\nwhat this PR really does")
    # One shared "what GitHub actually holds" -- both `final_phase.pr_meta`
    # (the caller's own reads, stubbed below since it never calls `_run`)
    # and `gh_pr._shell.run` (the real mutation seam `repair_pr()` itself
    # uses) read and write through this SAME state, rather than two
    # independently scripted stubs that could each tell a different story.
    live = {"pair": before}
    edits: list[tuple[str, str]] = []

    def _pr_meta(_workdir):
        # Cycle 1: the cycle's own baseline read, then the caller's own
        # re-read immediately before calling `repair_pr()` -- BOTH still
        # see `before`, so this check alone is satisfied and would let an
        # unconditional write through. The operator's edit becomes visible
        # to everything else (`gh_pr._shell.run` below) the INSTANT this
        # second read returns -- strictly after it, never at it.
        reads["n"] += 1
        if reads["n"] == 2:
            live["pair"] = operator
            return before
        return before if reads["n"] == 1 else live["pair"]

    def _fake_gh_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            pair = (cmd[cmd.index("--title") + 1], cmd[cmd.index("--body") + 1])
            edits.append(pair)
            live["pair"] = pair
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"] and "title,body" in cmd:
            return 0, json.dumps({"title": live["pair"][0], "body": live["pair"][1]}), ""
        return 0, "", ""

    monkeypatch.setattr(final_phase, "pr_meta", _pr_meta)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr._shell, "run", _fake_gh_run)
    monkeypatch.setattr(
        gh_pr, "restore_pr_meta", lambda *a, **k: pytest.fail("restore_pr_meta must not be called"),
    )

    # Cycle 1 answers from the description it was shown; cycle 2 rebuilds
    # from the one the retry prompt prints, which is the operator's.
    blocks = {
        1: _description_fix_block(tmp_path, body=corrected_body, name="dev-raw-1.txt"),
        2: _description_fix_block(
            tmp_path, title=operator_title, body=corrected_body, name="dev-raw-2.txt",
        ),
    }

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, lambda cycle: blocks[min(cycle, 2)],
    )

    assert passed is True, reason
    # Cycle 1's write never happened: `repair_pr()`'s own precondition saw
    # the operator's pair where `before` was expected and refused before
    # ever calling `gh pr edit` -- so the FIRST edit recorded is cycle 2's.
    assert len(edits) == 1
    assert len(fix_prompts) >= 2
    assert "stale baseline" in fix_prompts[1]
    # That prompt carries the live pair and asks for the block to be built
    # from it again, rather than for the last answer to be resent.
    assert operator_title in fix_prompts[1]
    assert "build the block AGAIN" in fix_prompts[1]
    # And what finally reaches the PR keeps the operator's title while
    # carrying dev's correction to the body.
    assert edits[0][0] == operator_title
    assert "what this PR really does" in edits[0][1]
    assert live["pair"] == edits[0]


def test_a_cycle_that_cannot_print_the_description_keeps_the_retry_and_its_reason(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The retry note tells dev to rebuild its block from the `Current
    title:`/`Current body:` the prompt prints. A cycle whose PR URL read
    fails prints neither -- no block instruction, no pair -- and applies no
    block either, so spending the reason and the retry there would lose
    both. They wait for the next dispatch that can use them."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    url_reads = {"n": 0}

    def _existing_pr_url(_workdir):
        url_reads["n"] += 1
        return None if url_reads["n"] == 2 else "https://gh/pr/1"

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", _existing_pr_url)
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: (False, "gh pr edit failed: boom"))

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path), pass_from=4,
    )

    assert len(fix_prompts) == 3, reason
    assert "was NOT applied" not in fix_prompts[0]
    # Cycle 2 had no PR URL: nothing to rebuild from, so no note.
    assert "PR-DESCRIPTION-FIX" not in fix_prompts[1]
    assert "was NOT applied" not in fix_prompts[1]
    # Cycle 3 can print the pair again, and receives the note it was owed.
    assert "was NOT applied" in fix_prompts[2]
    assert "gh pr edit failed: boom" in fix_prompts[2]
    assert "Current title: title" in fix_prompts[2]


def test_a_landed_code_fix_does_not_withdraw_a_pending_description_retry(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """Cycle 1's block is refused. Cycle 2 cannot print the description (no
    PR URL) but dev commits a separate CODE fix, so HEAD moves. That code
    fix says nothing about the block still waiting: cycle 3 -- the first
    prompt able to carry the reason -- must still get `evaluate()`'s
    allowance, or recurrence/escalation could end the stage first."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    url_reads = {"n": 0}

    def _existing_pr_url(_workdir):
        url_reads["n"] += 1
        return None if url_reads["n"] == 2 else "https://gh/pr/1"

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", _existing_pr_url)
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: (False, "gh pr edit failed: boom"))

    allowances: list[bool] = []
    real_evaluate = final_phase.evaluate

    def _evaluate(*args, **kwargs):
        allowances.append(kwargs.get("desc_fix_retry", False))
        return real_evaluate(*args, **kwargs)

    monkeypatch.setattr(final_phase, "evaluate", _evaluate)
    block = _description_fix_block(tmp_path)

    def _answer(cycle):
        if cycle == 2:
            (tmp_path / "a.txt").write_text("a code fix\n")
            _run_git("git", "add", "-A", cwd=tmp_path)
            _run_git("git", "commit", "-q", "-m", "code fix", cwd=tmp_path)
        return block

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(tmp_path, _answer, pass_from=4)

    assert len(fix_prompts) == 3, reason
    # Cycles 2 and 3 both ran with the reason pending and undelivered.
    assert allowances[1:3] == [True, True]
    assert "was NOT applied" not in fix_prompts[1]
    assert "was NOT applied" in fix_prompts[2]


@pytest.mark.usefixtures("pr_issue_on")
@pytest.mark.parametrize("branch_state", ["unrenamed", "detached"])
def test_a_branch_with_no_issue_number_settles_the_pending_reason(
    tmp_path, rust_dev_prompts, monkeypatch, branch_state,
):
    """Without an issue number the prompt FORBIDS a block, so it is no place
    to ask for one "again": the pending reason is told once in words that
    agree with that prompt, and spent. A detached HEAD, where there is no
    branch to read at all, takes the same path rather than raising out of
    the final phase."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    if branch_state == "detached":
        _run_git("git", "checkout", "-q", "--detach", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: pytest.fail("repair_pr must not be called"))

    # Dev returns a block even though the prompt told it not to.
    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path),
    )

    assert passed is True, reason
    assert len(fix_prompts) == 2
    assert "Do not end your final message with a `PR-DESCRIPTION-FIX` block" in fix_prompts[1]
    assert "was NOT applied" in fix_prompts[1]
    assert "no issue number resolved" in fix_prompts[1]
    assert "cannot accept a block either" in fix_prompts[1]
    assert "build the block AGAIN" not in fix_prompts[1]


def test_an_inconclusive_cycle_keeps_the_description_retry_and_its_reason(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The retry an unapplied block earns is spent where a fix dispatch
    receives the reason, not where `evaluate()` is asked. An audit cycle
    that comes back INCONCLUSIVE dispatches no fix at all, so marking the
    retry used there would burn it on a cycle that carried the reason
    nowhere -- and the next MUST_FIX cycle would then hit the generic
    unchanged-tree fast-fail with the addendum never delivered."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    monkeypatch.setattr(final_phase, "pr_meta", lambda w: ("title", "body"))
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: (False, "gh pr edit failed: boom"))

    passed, reason, fix_prompts = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path),
        # MUST_FIX, then an inconclusive cycle that dispatches no fix, then
        # MUST_FIX again -- the cycle that must still receive the reason.
        statuses={2: RoleStatus.INCONCLUSIVE}, pass_from=4,
    )

    assert len(fix_prompts) == 2, reason
    assert "was NOT applied" not in fix_prompts[0]
    assert "was NOT applied" in fix_prompts[1]
    assert "gh pr edit failed: boom" in fix_prompts[1]


def test_pr_meta_absorbs_a_transient_read_failure(tmp_path, monkeypatch):
    """This read decides `_DESC_UNSAFE`, which stops the phase and blocks
    the unit -- the state named "the one case no retry can improve". A
    single 502 must not be what decides it, so the read carries the same
    retry budget its siblings do (`gh_pr._view_meta()`, this module's own
    `gh auth status` check)."""
    from reasona import _shell

    attempts = {"n": 0}

    def _once(cmd, workdir, timeout):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return 1, "", "HTTP 502: Bad Gateway (https://api.example.invalid/graphql)"
        return 0, json.dumps({"title": "feat: x", "body": "b"}), ""

    monkeypatch.setattr(_shell, "_once", _once)
    monkeypatch.setattr(_shell.time, "sleep", lambda _seconds: None)

    assert final_phase.pr_meta(tmp_path) == ("feat: x", "b")
    assert attempts["n"] == 2


def test_pr_meta_does_not_retry_a_conclusive_failure(tmp_path, monkeypatch):
    """The other half of the same budget: a PR that does not exist answers
    the same way on every attempt, and spending the wall clock on it is
    what `_shell.is_transient()` exists to prevent."""
    from reasona import _shell

    attempts = {"n": 0}

    def _once(cmd, workdir, timeout):
        attempts["n"] += 1
        return 1, "", "no pull requests found for branch"

    monkeypatch.setattr(_shell, "_once", _once)
    monkeypatch.setattr(_shell.time, "sleep", lambda _seconds: pytest.fail("no backoff here"))

    assert final_phase.pr_meta(tmp_path) is None
    assert attempts["n"] == 1


@pytest.mark.parametrize("payload", ["null", "[]", '"a string"', "3"])
def test_pr_meta_reads_json_that_is_not_an_object_as_unreadable(tmp_path, monkeypatch, payload):
    """A zero exit carrying valid JSON of the wrong shape parses cleanly and
    then has no `.get()`. That is an unreadable answer like any other --
    never an AttributeError out of the final phase."""
    monkeypatch.setattr(final_phase, "_run", lambda cmd, workdir, **kw: (0, payload, ""))
    assert final_phase.pr_meta(tmp_path) is None
    assert final_phase.pr_meta_fingerprint(final_phase.pr_meta(tmp_path)) is None


def test_final_audit_reports_progress_via_console(tmp_path, rust_dev_prompts, monkeypatch):
    """The blind window this closes: `console.report()` -- the driver's own
    progress channel -- carried nothing for `final_audit`'s own cycle loop,
    so an operator watching a live run saw no signal between "PR opened"
    and the eventual result, however many cycles a large PR's audit took
    (52-dev, plan 52 PR 6: 5-6 rounds, ~1-2h each, no signal in between)."""
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True
    msgs = [m for stage, m in reports if stage == "pr-1"]
    assert any("dispatching cycle 1" in m for m in msgs)
    assert any("MUST_FIX found, dispatching fix" in m for m in msgs)
    assert any("dispatching cycle 2" in m for m in msgs)
    assert any("clean after cycle 2" in m for m in msgs)


def test_final_audit_labels_its_own_dispatch_by_round_and_marks_it(tmp_path, rust_dev_prompts):
    """The bug this closes: a forensic read of a real 8-hour ship stage
    found `compliance-c1.log`'s content was from a LATER round -- the
    SCAN stage's own bare `role="compliance"` dispatch and `run_final_
    audit()`'s own (cycle numbers reset every round) both write
    `compliance-c{cycle}.log` with no distinguishing label, so a later
    round's cycle 1 silently overwrote the round that actually triggered
    the fix, and that evidence was unrecoverable. The label must carry
    `round_num`, and only the compliance dispatch itself -- never the
    `_run_dev_fix()` fix dispatch this same call also makes -- gets
    `is_final_audit = True`."""
    seen_labels: list[tuple[str, str | None]] = []
    seen_naming: list[tuple[str, str | None, str | None, str | None, int | None]] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None,              phase="main", name_scope=None, index=None, **_):
        seen_labels.append((role, label))
        seen_naming.append((role, label, phase, name_scope, index))
        if role == "compliance":
            text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    passed, _, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
        round_num=3,
    )
    assert passed is True
    assert ("compliance", "final-audit-r3") in seen_labels
    assert any(role == "backend" and label == "backend-final-r3" for role, label in seen_labels)
    # docs/plans/03-run-log-naming.md's own naming fields, threaded through
    # `run_final_audit(round_num=3)`'s audit dispatch -- `final-r3-c<n>-
    # review1-...`, distinct from round 1's own `final-r1-c<n>-review1-...`.
    assert ("compliance", "final-audit-r3", "final", "r3", 1) in seen_naming

    audit_dispatches = [d for d in dispatches if d.is_final_audit]
    fix_dispatches = [d for d in dispatches if not d.is_final_audit]
    assert len(audit_dispatches) == 2  # cycle 1 (MUST_FIX) + cycle 2 (clean)
    assert len(fix_dispatches) == 1


def test_an_audit_naming_a_fresh_finding_every_cycle_exits_on_non_convergence(
    tmp_path, rust_dev_prompts,
):
    """The gap this stage carried until now. `observed_recurrence` needs two
    cycles to name a finding in near-identical words, so an audit reporting
    ONE new MUST_FIX per cycle -- a different file each time, never
    fewer -- satisfies no escalation trigger at all and used to run to
    `MAX_FINAL_CYCLES`. The measured shape, too: this repo's final stage
    produced the majority of its cross-cycle repeats while being the only
    stage that passed `evaluate()` no `ConvergenceTracker`.

    §3.53: `diverging` now escalates at the window before it fails, so this
    audit gets `MAX_ESCALATIONS` further attempts -- under a stronger model
    and a repo-wide sweep (`role_prompt.fix_task(broaden_sweep=True)`) --
    before the eventual stop-the-world exit this test still checks for.
    """
    budget = FixBudget()
    seen_cycles = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        seen_cycles.append(cycle)
        # Same COUNT, a brand-new key: no recurrence, and the audit is a
        # single role routing no recheck, so no other trigger either.
        text = (
            f"MUST_FIX:\n- [HIGH] src/c{cycle}.py:1 f{cycle}\n  || contract: c{cycle}\n"
            f"  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
        )
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed is False
    assert "not converging" in reason
    assert max(seen_cycles) == FINAL_CONVERGENCE_WINDOW + MAX_ESCALATIONS
    assert budget.final_cycles < MAX_FINAL_CYCLES
    assert budget.review_cycles == 0  # the audit spends its OWN stage


# --- final audit: worktree guard, single-role step -------------------------


def _run_git(*args, cwd):
    subprocess.run(list(args), cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_repo(path: Path) -> None:
    _run_git("git", "init", "-q", "-b", "main", cwd=path)
    _run_git("git", "config", "user.email", "t@t.test", cwd=path)
    _run_git("git", "config", "user.name", "t", cwd=path)
    (path / "a.txt").write_text("original\n")
    _run_git("git", "add", "-A", cwd=path)
    _run_git("git", "commit", "-q", "-m", "init", cwd=path)


def test_final_audit_single_role_step_still_gets_its_own_guard_pair(tmp_path, rust_dev_prompts, monkeypatch):
    """final_audit dispatches exactly one role, but it is still a STEP --
    it gets its own snapshot/check pair rather than being skipped because
    there is only one dispatch to bracket (PR 10)."""
    _init_repo(tmp_path)
    from reasona.agent import worktree_guard

    enforce_calls = {"n": 0}
    real_enforce = worktree_guard.enforce

    def _counting_enforce(*, workdir, before):
        enforce_calls["n"] += 1
        return real_enforce(workdir=workdir, before=before)

    monkeypatch.setattr(final_phase.worktree_guard, "enforce", _counting_enforce)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, _, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True
    assert len(dispatches) == 1
    assert enforce_calls["n"] == 1


def test_final_audit_guard_trip_is_inconclusive_not_error_and_retries(tmp_path, rust_dev_prompts):
    """A guard trip on the audit's own step is classified INCONCLUSIVE, not
    ERROR, produces no Finding, and gets a bounded retry of the SAME step
    (its own `guard_inconclusive` counter, separate from an ordinary
    role-reported INCONCLUSIVE's `final_inconclusive` -- see the sibling
    test below); a clean re-run recovers to PASS."""
    _init_repo(tmp_path)
    calls = {"n": 0}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        calls["n"] += 1
        if calls["n"] == 1:
            (Path(workdir) / "rogue.txt").write_text("written by final_audit\n")
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True
    assert not (tmp_path / "rogue.txt").exists()  # clean -fd caught it
    assert len(dispatches) == 2  # tripped attempt, then a clean retry
    tripped = dispatches[0]
    assert tripped.review_result.role_status is RoleStatus.INCONCLUSIVE
    assert tripped.review_result.role_status is not RoleStatus.ERROR
    assert tripped.review_result.findings == []
    assert tripped.guard_tripped is True


def test_final_audit_guard_trip_exhausts_its_budget_and_aborts_naming_the_step(tmp_path, rust_dev_prompts):
    _init_repo(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (Path(workdir) / "rogue.txt").write_text("written by final_audit\n")
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is False
    assert "final_audit" in reason
    assert len(dispatches) == 3  # MAX_INCONCLUSIVE_ATTEMPTS, all guard-tripped
    assert all(d.guard_tripped for d in dispatches)
    assert all(d.review_result.role_status is RoleStatus.INCONCLUSIVE for d in dispatches)
    assert not (tmp_path / "rogue.txt").exists()


def test_final_audit_ordinary_inconclusive_now_retries_and_can_recover(tmp_path, rust_dev_prompts):
    """The bug this closes: an ordinary role-reported INCONCLUSIVE (e.g. a
    dispatch that exits 0 but leaves a truncated/missing output file, no
    guard trip involved) used to be treated as an immediate hard stop --
    `run_final_audit()` always passed `inconclusive_attempts=0` to
    `evaluate()`, so `cycle_gate.evaluate()` could never see more than
    "attempt 1/N" and this stage's own `if decision.action ==
    "inconclusive_retry"` branch returned False on the very first one,
    unlike `pr_cycle.py`'s review/scan loops, which retry the same cycle
    on this exact verdict. A single transient INCONCLUSIVE dispatch now
    retries instead, and a clean second attempt still recovers to PASS."""
    _init_repo(tmp_path)
    calls = {"n": 0}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        calls["n"] += 1
        if calls["n"] == 1:
            return RoleRunResult(
                role=role, cycle=cycle,
                review_result=ReviewResult(role_status=RoleStatus.INCONCLUSIVE),
                raw_output_path=Path("/dev/null"),
            )
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    assert len(dispatches) == 2  # the inconclusive attempt, then a clean retry
    assert dispatches[0].review_result.role_status is RoleStatus.INCONCLUSIVE
    assert dispatches[0].guard_tripped is False


def test_final_audit_ordinary_inconclusive_exhausts_its_own_budget_and_aborts(tmp_path, rust_dev_prompts):
    """An ordinary INCONCLUSIVE that never clears aborts once
    `inconclusive_attempts` reaches the configured cap -- the SAME cap
    `cycle_gate.evaluate()` already enforces for review/scan, now actually
    reached here instead of firing on the very first attempt."""
    _init_repo(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(
            role=role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.INCONCLUSIVE),
            raw_output_path=Path("/dev/null"),
        )

    passed, reason, dispatches = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is False
    assert "inconclusive retry budget exhausted" in reason
    # MAX_INCONCLUSIVE_ATTEMPTS retries, then the abort itself on the next
    # cycle -- same off-by-one `pr_cycle.py`'s review/scan loops have,
    # since `evaluate()` checks the counter BEFORE this loop increments it.
    assert len(dispatches) == MAX_INCONCLUSIVE_ATTEMPTS + 1
    assert all(d.review_result.role_status is RoleStatus.INCONCLUSIVE for d in dispatches)
    assert all(not d.guard_tripped for d in dispatches)


#: project-e plan 65 pr-30 (2026-10-02): the audit's turn failed 85 seconds in,
#: this note was read as an audit with nothing to fix, and the round went
#: on to the ship gate.
_AUDIT_NOTE = "지정된 지시서를 읽고, 이번 검토에서 요구한 범위만 확인하겠습니다."


def _audit_answering(tmp_path, texts):
    """`run_final_audit()` over an audit whose n-th dispatch answers
    `texts[n]`, the last one repeating."""
    _init_repo(tmp_path)
    calls = {"n": 0}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        text = texts[min(calls["n"], len(texts) - 1)]
        calls["n"] += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    return final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )


def test_final_audit_that_wrote_no_block_is_dispatched_again_not_read_as_clean(tmp_path, rust_dev_prompts):
    passed, reason, dispatches = _audit_answering(tmp_path, [_AUDIT_NOTE, PASS_TEXT])

    assert passed is True, reason
    assert len(dispatches) == 2
    assert dispatches[0].review_result.role_status is RoleStatus.INCONCLUSIVE
    assert MISSING_BLOCK_CAUSE in dispatches[0].error_detail
    assert dispatches[1].review_result.role_status is RoleStatus.COMPLETE


def test_final_audit_that_never_writes_a_block_aborts_naming_the_cause(tmp_path, rust_dev_prompts):
    passed, reason, dispatches = _audit_answering(tmp_path, [_AUDIT_NOTE])

    assert passed is False
    assert len(dispatches) == MAX_INCONCLUSIVE_ATTEMPTS + 1
    assert MISSING_BLOCK_CAUSE in reason


def _audit_sessions(tmp_path, texts):
    """Each audit dispatch's `(session_id, new_session, prompt)` over audits
    answering `texts` in turn, with a dev fix between them."""
    _init_repo(tmp_path)
    seen: list[tuple[str, bool, str]] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, session_id="", new_session=False, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        seen.append((session_id, new_session, prompt))
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(texts[len(seen) - 1]),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True, reason
    return seen


def test_an_audit_that_wrote_no_block_is_retried_in_a_new_conversation(tmp_path, rust_dev_prompts):
    """§3.385: a conversation that refused to answer refuses again when
    resumed. The retry gets a session of its own and the whole audit
    prompt, and still confirms the finding the cycle before it reported."""
    seen = _audit_sessions(tmp_path, [MUST_FIX_TEXT, _AUDIT_NOTE, PASS_TEXT])

    (first, _, _), (held, _, _), (retry, retry_new, retry_prompt) = seen
    assert held == first                     # cycle 2 confirms cycle 1 in its session
    assert retry and retry != held and retry_new is True
    assert seen[0][2].split("\n", 1)[0] in retry_prompt
    assert "src/a.py:1" in retry_prompt


def test_guard_trip_does_not_erase_the_previous_cycle_findings(tmp_path, rust_dev_prompts):
    """A guard trip replaces the cycle's result with an EMPTY INCONCLUSIVE.
    The follow-up prompt must still name the last real cycle's MUST_FIX --
    carrying the guard's empty result forward would have the next cycle
    verify "(none)" and pass a finding nobody ever fixed."""
    _init_repo(tmp_path)
    audits = {"n": 0}
    prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role != "compliance":  # the dev fix dispatch between audit cycles
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))

        audits["n"] += 1
        prompts.append(prompt)
        if audits["n"] == 2:
            (Path(workdir) / "rogue.txt").write_text("written by final_audit\n")

        text = PASS_TEXT if audits["n"] >= 3 else MUST_FIX_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True
    assert audits["n"] == 3  # cycle 1 finds, cycle 2 guard-trips, cycle 3 confirms

    third = prompts[2]
    assert "src/a.py:1" in third  # cycle 1's finding, still listed
    assert "(none)" not in third


def test_the_audit_keeps_one_session_across_its_own_cycles(tmp_path, rust_dev_prompts):
    """The audit is independent of the reviewer that passed the unit -- a
    per-UNIT property, satisfied by giving it a session of its own. Its
    later cycles confirm its OWN prior finding, so they resume that
    session rather than starting over: a fresh whole-PR audit every cycle
    is what exhausted the final budget without ever converging."""
    _init_repo(tmp_path)
    seen: list[tuple[str, bool]] = []
    audits = {"n": 0}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, session_id="", new_session=False, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        audits["n"] += 1
        seen.append((session_id, new_session))
        text = PASS_TEXT if audits["n"] >= 2 else MUST_FIX_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is True
    assert len(seen) == 2
    assert seen[0][0] and seen[0][1] is True    # cycle 1 creates it
    assert seen[1][0] == seen[0][0]             # cycle 2 resumes the SAME one
    assert seen[1][1] is False


def test_a_resumed_follow_up_does_not_resend_the_whole_pr_audit(tmp_path, rust_dev_prompts):
    """Appending "do not rescan the whole PR" to the whole-PR audit prompt
    puts two opposed instructions in one context. On a resumed session the
    model already holds cycle 1's analysis, so the follow-up stands alone."""
    _init_repo(tmp_path)
    prompts: list[str] = []
    audits = {"n": 0}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, session_id="", new_session=False, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        audits["n"] += 1
        prompts.append(prompt)
        text = PASS_TEXT if audits["n"] >= 2 else MUST_FIX_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    opening = prompts[0].split("\n", 1)[0]
    assert opening not in prompts[1]        # the audit prompt is not repeated
    assert "src/a.py:1" in prompts[1]       # what cycle 2 must confirm
    assert "Follow-up audit (cycle 2)" in prompts[1]


_SECOND_MUST_FIX_TEXT = (
    "MUST_FIX:\n- [HIGH] src/b.py:1 g\n  || contract: c\n  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
)


def _audit_round(tmp_path, round_num: int, verdicts: list[str]) -> list[tuple[str, bool]]:
    """One `run_final_audit()` round whose audits answer `verdicts` in turn;
    returns each dev fix dispatch's `(session_id, new_session)`."""
    fixes: list[tuple[str, bool]] = []
    audits = {"n": 0}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, session_id="", new_session=False, **_):
        if role == recurrence_judge.ROLE:
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        if role != "compliance":
            fixes.append((session_id, new_session))
            (Path(workdir) / "a.txt").write_text(f"fix {len(fixes)} of round {round_num}\n")
            _run_git("git", "commit", "-qam", f"fix {len(fixes)}", cwd=workdir)
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = verdicts[audits["n"]]
        audits["n"] += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn, round_num=round_num,
    )
    assert passed is True, reason
    return fixes


def test_the_audit_fix_keeps_one_session_within_a_round(tmp_path, rust_dev_prompts):
    """A fix answering the audit's follow-up resumes the conversation of the
    fix before it, so dev still knows what it changed one cycle ago."""
    _init_repo(tmp_path)
    fixes = _audit_round(tmp_path, 1, [MUST_FIX_TEXT, _SECOND_MUST_FIX_TEXT, PASS_TEXT])

    assert len(fixes) == 2
    assert fixes[0][0] and fixes[0][1] is True     # the first fix creates it
    assert fixes[1] == (fixes[0][0], False)        # the second resumes it


def test_each_round_starts_a_fresh_fix_session(tmp_path, rust_dev_prompts):
    """A new round follows a sync or ship fix that changed the tree; dev's
    memory of the previous round describes a tree that is gone."""
    _init_repo(tmp_path)
    first = _audit_round(tmp_path, 1, [MUST_FIX_TEXT, PASS_TEXT])
    second = _audit_round(tmp_path, 2, [_SECOND_MUST_FIX_TEXT, PASS_TEXT])

    assert first[0][1] is True and second[0][1] is True
    assert first[0][0] != second[0][0]


def _fix_result(status: RoleStatus) -> RoleRunResult:
    return RoleRunResult(role="backend", cycle=1, review_result=ReviewResult(role_status=status),
                         raw_output_path=Path("/dev/null"))


def _fix_session(tmp_path, outcomes: list):
    """A `_FixSession` whose warmups answer `outcomes` in turn, and the
    `(session_id, new_session)` every dispatch through it received."""
    from reasona.agent import warmup

    warms = iter(outcomes)

    def _warm(*, model, workdir, log_path, limits=None):
        ok, session_id = next(warms)
        return warmup.WarmupOutcome(ok=ok, tool=model.adapter, spec="s", session_id=session_id,
                                    reason="" if ok else "warmup failed")

    session = final_phase._FixSession(workdir=tmp_path, rundir=tmp_path / "r", round_num=1, warm_fn=_warm)
    seen: list[tuple[str, bool]] = []

    def _with_status(status: RoleStatus):
        def _fn(*, session_id="", new_session=False, **_):
            seen.append((session_id, new_session))
            return _fix_result(status)
        return session.wrap(_fn)

    return _with_status, seen


def test_a_fix_that_did_not_complete_leaves_no_session_to_resume(tmp_path):
    """A dispatch that produced no usable result may never have created its
    conversation; resuming that id would fail on a conversation that does
    not exist, so the next fix starts its own."""
    with_status, seen = _fix_session(tmp_path, [(True, "s1"), (True, "s2")])
    dev = _RESOLVED["dev"]

    with_status(RoleStatus.INCONCLUSIVE)(model=dev)
    with_status(RoleStatus.COMPLETE)(model=dev)
    with_status(RoleStatus.COMPLETE)(model=dev)

    assert seen == [("s1", True), ("s2", True), ("s2", False)]


def test_a_fix_on_another_tool_starts_its_own_session(tmp_path):
    """An escalation on the same tool keeps the conversation (claude swaps
    the model on resume); a different tool never resumes another tool's id."""
    with_status, seen = _fix_session(tmp_path, [(True, "s1"), (True, "s2")])
    run = with_status(RoleStatus.COMPLETE)

    run(model=_RESOLVED["dev"])
    run(model=_RESOLVED["dev_escalation"])
    run(model=ResolvedModel("dev", "gpt", "codex", "high", "d"))

    assert seen == [("s1", True), ("s1", False), ("s2", False)]


def test_a_failed_fix_warmup_dispatches_without_a_session(tmp_path):
    """A warmup failure is no reason to block a PR at its last gate; the fix
    runs session-less, as every final fix did before."""
    with_status, seen = _fix_session(tmp_path, [(False, "")])

    with_status(RoleStatus.COMPLETE)(model=ResolvedModel("dev", "gpt", "codex", "high", "d"))

    assert seen == [("", False)]


def test_ship_and_conflict_fixes_carry_no_session(tmp_path):
    """Only the audit's own fixes share a conversation; a ship-gate fix and
    a merge-conflict fix stay one fresh dispatch each."""
    calls: list[dict] = []

    def _fn(**kwargs):
        calls.append(kwargs)
        return _fix_result(RoleStatus.COMPLETE)

    final_phase._run_ship_fix(
        workdir=tmp_path, decision=ShipDecision(stage_name="pr-1", passed=False),
        dev_model=_RESOLVED["dev"], rundir=tmp_path / "r", cycle=1, run_role_fn=_fn, label="l", round_num=1,
    )
    final_phase._run_conflict_fix(
        workdir=tmp_path, base="main", conflicted_files=["a.txt"],
        dev_model=_RESOLVED["dev"], rundir=tmp_path / "r", cycle=1, run_role_fn=_fn, label="l",
        phase="final", name_scope="r1",
    )

    assert len(calls) == 2
    assert all("session_id" not in c and "new_session" not in c for c in calls)


def _audit_prompts_after_dev_account(tmp_path, dev_dir, account: str) -> list[str]:
    """Audit prompts of a two-cycle run whose one dev fix wrote `account`."""
    _init_repo(tmp_path)
    dev_out = dev_dir / "dev-out.txt"
    dev_out.write_text(account, encoding="utf-8")
    prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, session_id="", new_session=False, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=dev_out)
        prompts.append(prompt)
        text = PASS_TEXT if len(prompts) >= 2 else MUST_FIX_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    return prompts


def test_the_follow_up_carries_devs_reason_for_a_declined_finding(tmp_path, tmp_path_factory, rust_dev_prompts):
    """A fresh look at each cycle never saw why dev declined: the same
    finding came back, the fix no-op'd, and the unit blocked on a request
    the CI gate forbids dev to satisfy."""
    reason = "the CI gate forbids a project-wide build before committing"
    prompts = _audit_prompts_after_dev_account(
        tmp_path, tmp_path_factory.mktemp("dev"), f"- not fixed: src/a.py:1 -- {reason}\n",
    )
    assert len(prompts) == 2
    assert reason in prompts[1]
    assert reason not in prompts[0]


def test_the_follow_up_carries_no_decline_for_a_fixed_finding(tmp_path, tmp_path_factory, rust_dev_prompts):
    prompts = _audit_prompts_after_dev_account(tmp_path, tmp_path_factory.mktemp("dev"), "- fixed: src/a.py:1\n")
    assert len(prompts) == 2
    assert final_phase._DECLINED_HEADER not in prompts[1]


# --- composition ------------------------------------------------------------

def _stub(monkeypatch, *, gh=None, sync=(True, "ok"), up=(True, "ok"),
          pr=("https://gh/pr/1", "PR created"), merged=(True, "squash-merged"),
          gh_pr_passed=True, gh_pr_reason="ok", gh_review_passed=True, gh_review_reason="ok",
          gh_pr_title=None, gh_pr_body_lines=None, merge_state="CLEAN", head_sync=(True, "ok"),
          real_audit=False, gh_pr_title_style=config_file.TitleStyle.CONVENTIONAL):
    monkeypatch.setattr(final_phase, "gh_available", lambda w: gh)
    # Every unit now gets its whole-PR audits; a test about something else
    # gets them clean, and only one that exercises the audit asks for it.
    if not real_audit:
        monkeypatch.setattr(final_phase, "run_final_audit", lambda **kw: (True, "clean", []))
    monkeypatch.setattr(final_phase, "sync_main", lambda w, *, base: sync)
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda w, *, base: up)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: merged)
    # A head-mismatch retry (`is_head_mismatch_failure()`) fast-forwards this
    # worktree to the new remote head before re-entering the round loop --
    # these fixtures have no remote, so it is stubbed to "already synced";
    # its own real-git behavior has its own tests below.
    monkeypatch.setattr(final_phase, "sync_head_to_remote", lambda w: head_sync)
    # The pre-merge readiness read (`gh pr view --json mergeStateStatus`)
    # `run_final_stage()` now makes before every `squash_merge()` call --
    # stubbed here, the way `remote_head` below already is, so a read
    # inserted before the merge does not spawn a real `gh pr view` in
    # every merge-path test.
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: merge_state)
    # The fresh required-check read `unmergeable_reason()` makes after a
    # race-classified refusal, stubbed for the same reason.
    monkeypatch.setattr(gh_review, "required_never_reported", lambda *a, **k: None)
    # The pre-merge push gate reads `origin`'s own sha for this branch.
    # These fixtures have no remote, so it is stubbed to "already in sync"
    # -- the gate's own behaviour has its own tests below.
    monkeypatch.setattr(
        final_phase, "remote_head",
        lambda w: (cycles_log.head_sha(w) or "stub-head", "issue/1-x"),
    )
    monkeypatch.setattr(
        gh_pr, "run_gh_pr",
        lambda **kw: gh_pr.GhPrResult(
            passed=gh_pr_passed, reason=gh_pr_reason,
            pr_url=pr[0] if gh_pr_passed else None, pr_num=1, issue_num=1, branch="issue/1-x",
            title=gh_pr_title, body_lines=gh_pr_body_lines, title_style=gh_pr_title_style,
        ),
    )
    monkeypatch.setattr(
        gh_review, "run_gh_review",
        lambda **kw: gh_review.GhReviewResult(passed=gh_review_passed, reason=gh_review_reason),
    )


def _ship_fn(*, passed=True, reason="ok"):
    outcome = GateOutcome("review", passed, reason)

    def fn(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        return ShipDecision(stage_name=stage_name, passed=passed, outcomes=[outcome])

    return fn


def _tail(tmp_path, ship_gate_fn=None, **kw):
    return run_final_stage(
        workdir=tmp_path, stage_name="pr-1", pr_title="add subtract()",
        unit_type="feat", unit=_UNIT, profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        cycle_verdict="PASS", ship_gate_fn=ship_gate_fn or _ship_fn(),
        budget=FixBudget(), recurrence=RecurrenceTracker(), **kw,
    )


def test_a_failing_ship_gate_dispatches_a_bounded_fix_before_blocking(tmp_path, monkeypatch):
    """ship_gate now runs only after sync/final_audit have settled (see
    final_phase.run_final_phase()), so a failing verdict is discovered AFTER
    those steps, not instead of reaching them -- and, unlike the old
    immediate-terminal behaviour, it gets its own bounded dev-fix attempts
    (`run_ship_cycle()`, `MAX_SHIP_CYCLES`) before the unit is reported
    `blocked`, exactly like every other check in this pipeline."""
    _stub(monkeypatch)
    dispatched = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        dispatched.append(cycle)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    r = _tail(
        tmp_path, ship_gate_fn=_ship_fn(passed=False, reason="AC-1 failed"), run_role_fn=_fn,
    )
    assert r.status == BLOCKED and "ship gate did not pass" in r.reason
    assert dispatched == list(range(1, MAX_SHIP_CYCLES + 1))


def test_the_ship_fix_console_line_names_what_failed(tmp_path, monkeypatch):
    """run.log used to say only "1 criteria failing"; a timeout was in
    `cycles.jsonl` alone."""
    from reasona import console

    _stub(monkeypatch)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    _tail(tmp_path, ship_gate_fn=_ship_fn(passed=False, reason="1/4 criteria failed: AC-3 (timed out after 2700s)"),
          run_role_fn=_fn)
    fix_lines = [m for m in reports if "dispatching fix cycle 1" in m and m.startswith("ship gate")]
    assert fix_lines and "AC-3 (timed out after 2700s)" in fix_lines[0]


def test_run_ship_cycle_stops_dispatching_once_ship_gate_passes(tmp_path):
    """A dev fix that actually resolves the failing criterion must not
    burn the rest of the `ship` budget -- `run_ship_cycle()` re-checks
    `ship_gate_fn` after every fix and returns as soon as it passes."""
    calls = {"n": 0}

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        calls["n"] += 1
        return _ship_fn(passed=calls["n"] > 1, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    budget = FixBudget()

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    decision, changed, dispatches = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=budget, cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn,
    )
    assert decision.passed and changed is True
    assert len(dispatches) == 1 and budget.ship_cycles == 1


def _ship_fix_reports(tmp_path, monkeypatch, fix_path: str | None, *, checks: str = "all") -> list[str]:
    """Reports from one failing ship gate, one ship fix that commits
    `fix_path` (or nothing), and a passing re-check."""
    from reasona import console

    (tmp_path / ".gitignore").write_text(".reasona/\n")
    _init_repo(tmp_path)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        f"ci:\n  fast: 'true'\n  doc: 'true'\n  checks: {checks}\n"
    )
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    calls = {"n": 0}

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        calls["n"] += 1
        return _ship_fn(passed=calls["n"] > 1, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if fix_path:
            target = Path(workdir) / fix_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixed\n")
            _run_git("git", "add", "-A", cwd=workdir)
            _run_git("git", "commit", "-q", "-m", "ship fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    decision, _, _ = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn,
    )
    assert decision.passed, decision.reason
    return reports


def test_a_ship_fix_that_changes_source_runs_ci_fast(tmp_path, monkeypatch):
    """A ship fix is checked like every other dev fix: the acceptance
    re-check runs only the criteria that failed, not the build."""
    reports = _ship_fix_reports(tmp_path, monkeypatch, "src/lib.py")
    assert any("ship fix c1: running source CI check" in m for m in reports)


def test_a_markdown_only_ship_fix_runs_ci_doc(tmp_path, monkeypatch):
    reports = _ship_fix_reports(tmp_path, monkeypatch, "docs/a.md")
    assert any("ship fix c1: running doc CI check" in m for m in reports)


def test_ci_checks_pr_keeps_the_ship_fix_ci(tmp_path, monkeypatch):
    reports = _ship_fix_reports(tmp_path, monkeypatch, "src/lib.py", checks="pr")
    assert any("ship fix c1: running source CI check" in m for m in reports)


def test_ci_checks_gh_skips_the_ship_fix_ci(tmp_path, monkeypatch):
    reports = _ship_fix_reports(tmp_path, monkeypatch, "src/lib.py", checks="gh")
    assert not any("running source CI check" in m for m in reports)
    assert any("skipped by ci.checks=gh" in m for m in reports)


def test_a_ship_fix_that_commits_nothing_runs_no_ci(tmp_path, monkeypatch):
    reports = _ship_fix_reports(tmp_path, monkeypatch, None)
    assert not any("CI check" in m for m in reports)


def test_run_ship_cycle_mirrors_a_landed_fix_commit_to_its_backup_ref(tmp_path):
    """This loop re-checks its own verdict by running the plan's acceptance
    criteria LOCALLY, so it needs no PR-branch push to see its own fix --
    and one per fix would only wake the review bots on a state nothing
    reads. It mirrors instead; `run_final_stage()`'s pre-merge gate is what
    puts these commits on the PR branch."""
    _init_repo(tmp_path)
    bare = _add_origin(tmp_path)
    calls = {"n": 0}

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        calls["n"] += 1
        return _ship_fn(passed=calls["n"] > 1, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "ship fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    decision, changed, dispatches = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn,
    )
    assert decision.passed, decision.reason
    local_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), capture_output=True, text=True,
    ).stdout.strip()
    mirrored = subprocess.run(
        ["git", "rev-parse", final_phase.backup_ref_for(None, "pr-1")], cwd=str(bare),
        capture_output=True, text=True,
    ).stdout.strip()
    assert mirrored == local_head
    assert local_head not in _commits_on_remote(bare)


def test_run_ship_cycle_does_not_block_when_the_backup_mirror_fails(tmp_path):
    """The mirror is durability, not correctness -- a failed one must not
    fail an otherwise passing ship gate. `run_final_stage()`'s pre-merge
    gate is where a missing commit is actually caught."""
    _init_repo(tmp_path)
    _run_git("git", "remote", "add", "origin", str(tmp_path.parent / "does-not-exist.git"), cwd=tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (Path(workdir) / "a.txt").write_text("fixed\n")
        _run_git("git", "add", "-A", cwd=workdir)
        _run_git("git", "commit", "-q", "-m", "ship fix", cwd=workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    calls = {"n": 0}

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        calls["n"] += 1
        return _ship_fn(passed=calls["n"] > 1, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    decision, changed, dispatches = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn,
    )
    assert decision.passed is True, decision.reason


def test_run_ship_cycle_labels_its_fix_by_round_and_reports_each_attempt(tmp_path, monkeypatch):
    """Collision this closes: `_run_ship_fix()` used to dispatch under the
    bare `role="backend"`, no label -- colliding with sync's conflict-fix
    and `final_audit`'s own fix under the same `backend-c{cycle}.log`
    whenever their independent `cycle` counters coincided. Also verifies
    the acceptance-check itself -- otherwise invisible, a plain blocking
    subprocess call with no dispatch log of its own -- now reports via
    `console.report()` before each attempt (the real incident: a multi-hour
    gap in every dispatch log with nothing to show it was `ship_gate`, not
    a stuck process, blocking that whole time)."""
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    seen_labels: list[str | None] = []
    seen_naming: list[tuple[str | None, str | None]] = []

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        return _ship_fn(passed=len(seen_labels) > 0, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None,              phase="main", name_scope=None, **_):
        seen_labels.append(label)
        seen_naming.append((phase, name_scope))
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    decision, changed, dispatches = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn, round_num=2,
    )
    assert decision.passed and seen_labels == ["ship-fix-r2"]
    # docs/plans/03-run-log-naming.md's own naming fields: `run_ship_cycle
    # (round_num=2)`'s ship fix carries `phase="final", name_scope="r2"`.
    assert seen_naming == [("final", "r2")]
    msgs = [m for stage, m in reports if stage == "pr-1"]
    assert any("evaluating acceptance criteria" in m for m in msgs)


def test_run_ship_cycle_logs_its_fix_dispatch_to_cycles_log(tmp_path):
    """The pre-existing gap this closes: `_run_ship_fix()`'s dispatch was
    never recorded to `cycles_log` at all -- only its raw per-dispatch log
    file existed, unlike review/scan's identical fix dispatches."""
    from reasona import cycles_log

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        return _ship_fn(passed=flaky_ship_gate.calls > 0, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    flaky_ship_gate.calls = 0

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        flaky_ship_gate.calls += 1
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn,
    )
    rows = cycles_log.read_records(tmp_path)
    assert any(r["stage"] == "ship" and r.get("role", "").startswith("backend") for r in rows)


def test_run_final_audit_still_dispatches_under_a_drain_request(tmp_path, rust_dev_prompts):
    """`stop --drain` lets the in-flight unit finish, so its final audit
    still dispatches where a plain stop would raise before it."""
    from reasona import ledger

    class _Dispatched(Exception):
        pass

    def _fn(**kw):
        raise _Dispatched

    ledger.request_stop(tmp_path, "plan", mode=ledger.StopMode.DRAIN)

    with pytest.raises(_Dispatched):
        final_phase.run_final_audit(
            workdir=tmp_path, stage_name="pr-1", pr_title="t",
            profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
            budget=FixBudget(), recurrence=RecurrenceTracker(),
            run_role_fn=_fn, plan_name="plan",
        )


def test_run_ship_cycle_stops_before_its_own_fix_dispatch_when_a_stop_is_pending(tmp_path):
    """A failing criterion was just confirmed (`ship_gate_fn` returned
    `passed=False`) -- `FinalPhaseStopped` is raised right before the fix
    dispatch that would otherwise follow."""
    from reasona import ledger

    ledger.request_stop(tmp_path, "plan", reason="pausing")

    with pytest.raises(final_phase.FinalPhaseStopped) as exc_info:
        final_phase.run_ship_cycle(
            workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
            rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
            ship_gate_fn=_ship_fn(passed=False, reason="AC-1 failed"),
            run_role_fn=lambda **kw: pytest.fail("must not dispatch"),
            plan_name="plan",
        )
    assert exc_info.value.dispatches == []
    # No longer cleared here -- `orchestrate.run_plan()` is the one place
    # that clears it now, once every unit in the run has settled, so it
    # stays visible to any other in-flight or not-yet-ready unit that
    # still needs to see it this run.
    assert ledger.stop_requested(tmp_path, "plan") is not None


def test_run_sync_cycle_stops_before_the_conflict_fix_dispatch_when_a_stop_is_pending(tmp_path):
    """A real conflict was just confirmed -- `run_sync_cycle()` returns
    `"stopped"` (not `"blocked"`) right before the fix dispatch that would
    otherwise follow, its first tuple element already a plain status
    string so no exception is needed here (unlike `run_final_audit()`/
    `run_ship_cycle()`, whose first element is a bare `bool`/`ShipDecision`
    with no room for a third state -- see `FinalPhaseStopped`'s own
    docstring)."""
    from reasona import ledger

    work = _repo_with_conflicting_origin(tmp_path)
    ledger.request_stop(work, "plan", reason="pausing")

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=lambda **kw: pytest.fail("must not dispatch"),
        plan_name="plan",
    )
    assert status == "stopped"
    assert dispatches == [] and changed is False
    # No longer cleared here -- `orchestrate.run_plan()` is the one place
    # that clears it now, once every unit in the run has settled, so it
    # stays visible to any other in-flight or not-yet-ready unit that
    # still needs to see it this run.
    assert ledger.stop_requested(work, "plan") is not None


def test_a_substantive_pre_ship_sync_stops_before_gh_pr_or_gh_review_run(tmp_path, monkeypatch):
    """A SUBSTANTIVE conflict at the PRE-ship sync (the sync to main
    that runs FIRST, before any CI) must stop `run_final_stage()` right
    there -- gh-pr/gh-review/squash-merge must never run against code
    review/scan never saw."""
    monkeypatch.setattr(final_phase, "gh_available", lambda w: None)
    monkeypatch.setattr(
        final_phase, "run_sync_cycle",
        lambda **kw: ("ok", "ok", [], True, True),  # substantive=True
    )
    monkeypatch.setattr(gh_pr, "run_gh_pr", lambda **kw: pytest.fail("must not create a PR"))
    monkeypatch.setattr(gh_review, "run_gh_review", lambda **kw: pytest.fail("must not watch gh-review"))
    monkeypatch.setattr(final_phase, "run_final_phase", lambda **kw: pytest.fail("must not run the final phase"))

    r = _tail(tmp_path)
    assert r.status == final_phase.NEEDS_REVIEW
    assert "substantive" in r.reason
    assert r.blocked is False  # distinct status -- not the generic BLOCKED


def test_a_substantive_final_phase_sync_stops_before_squash_merge(tmp_path, monkeypatch):
    """A SUBSTANTIVE conflict at the FINAL PHASE's own sync (the
    residual-race catcher, positioned after gh-pr/gh-review) must also
    surface as `NEEDS_REVIEW` -- even though gh-pr/gh-review already ran by
    the time it is found."""
    _stub(monkeypatch)
    monkeypatch.setattr(
        final_phase, "run_final_phase",
        lambda **kw: (None, "needs_review", [], "sync resolved a substantive merge conflict"),
    )
    monkeypatch.setattr(final_phase, "build_squash_message", lambda **kw: pytest.fail("must not build squash message"))

    r = _tail(tmp_path)
    assert r.status == final_phase.NEEDS_REVIEW
    assert "substantive" in r.reason
    assert r.pr_url == "https://gh/pr/1"  # gh-pr/gh-review already ran, unlike the pre-ship case above


def test_missing_gh_blocks_before_an_audit_is_spent(tmp_path, monkeypatch):
    _stub(monkeypatch, gh="gh CLI is not on PATH")
    monkeypatch.setattr(final_phase, "sync_main", lambda w, *, base: pytest.fail("must not sync"))
    r = _tail(tmp_path)
    assert r.status == BLOCKED and "not on PATH" in r.reason


def test_gh_unavailable_reason_tells_the_operator_the_run_resumes(tmp_path, monkeypatch):
    """project-d report (plan 01, 2026-09-23): `mise` updated `gh` mid-run
    and deleted the old install directory the run's own inherited `PATH`
    still pointed at, blocking pr-18 and cascading 9 dependents to
    `skipped`. The environment fix and resume (`ledger` picks up exactly
    where it left off) worked -- but the BLOCKED reason text itself gave no
    hint that a plain re-run of the same command was the recovery path,
    which is the one piece of information an operator staring at this
    reason mid-incident actually needs."""
    monkeypatch.setattr(final_phase.shutil, "which", lambda cmd: None)
    reason = final_phase.gh_available(tmp_path)
    assert reason is not None
    assert "not on PATH" in reason
    assert "re-run" in reason


def test_a_non_conflict_sync_failure_blocks(tmp_path, monkeypatch):
    """A fetch failure (no conflicting paths to point dev at) is not
    something a dev-fix can resolve -- unlike a real conflict, it still
    blocks immediately rather than entering the sync fix loop."""
    _stub(monkeypatch, sync=(False, "git fetch origin failed: could not resolve host"))
    r = _tail(tmp_path)
    assert r.status == BLOCKED and "could not resolve host" in r.reason


def test_merge_is_opt_in_and_stops_at_the_open_pr(tmp_path, monkeypatch):
    """A squash-merge rewrites a real default branch; the caller has to ask."""
    _stub(monkeypatch)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))
    r = _tail(tmp_path)
    assert r.status == PR_OPEN
    assert r.pr_url == "https://gh/pr/1"
    assert "merge not requested" in r.reason


def test_a_stop_that_lands_during_the_final_phase_holds_the_merge(tmp_path, monkeypatch):
    """The merge is the only irreversible step in a unit, and every other
    stop check sits on a FAILURE path -- a unit clean at every gate used to
    run from its last scan cycle straight through `squash_merge()` with no
    stop point at all. Measured on plan 06: a stop requested at 23:16 was
    honored at 00:00, two units later, because both were clean throughout.
    Checked BEFORE the readiness wait, so a unit about to stop never pays
    `merge_readiness_wait_s` first."""
    from reasona import ledger

    _stub(monkeypatch)

    def _phase(**kw):
        # The realistic shape: the operator hits stop while gh-review is
        # polling, i.e. after this unit's own gates have all passed.
        ledger.request_stop(tmp_path, "plan", reason="pausing")
        return _ship_fn()(tmp_path, "pr-1", cycle_verdict="PASS"), "passed", [], "ok"

    monkeypatch.setattr(final_phase, "run_final_phase", _phase)
    monkeypatch.setattr(
        final_phase, "merge_state", lambda w, n: pytest.fail("must not wait on merge readiness"),
    )
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_name="plan")

    assert r.status == STOPPED
    # The PR stays open and green -- the state an operator who asked to
    # stop wants to inspect, and the one `orchestrate.run_plan()` resumes
    # cheapest from (its `known_pr_url` branch skips review/scan entirely).
    assert r.pr_url == "https://gh/pr/1"


def test_merge_true_squash_merges(tmp_path, monkeypatch):
    _stub(monkeypatch)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED and r.squash_message.title == "feat: add subtract()"


def test_merge_readiness_is_asked_before_the_merge_on_every_path(tmp_path, monkeypatch):
    """`_stub()`'s own `remote_head` keeps `origin` in sync with the
    worktree, so every `_tail(..., merge=True)` test in this file already
    exercises the `pushed_now=False` path -- readiness still has to be
    asked there too, since a required check can be pending on a head an
    EARLIER round pushed."""
    _stub(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(
        final_phase, "merge_state", lambda w, n: (calls.append("merge_state"), "CLEAN")[1],
    )
    monkeypatch.setattr(
        final_phase, "squash_merge", lambda w, m, **_kw: (calls.append("squash_merge"), (True, "squash-merged"))[1],
    )
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert calls == ["merge_state", "squash_merge"]


def test_the_merge_gets_the_pr_and_the_gh_review_wait(tmp_path, monkeypatch):
    """A merge queue makes `squash_merge()` wait on GitHub CI for the
    merge group, so it asks the PR by number and waits as long as
    `gh_review_max_wait_s` lets any GitHub CI wait."""
    _stub(monkeypatch)
    seen: dict = {}
    monkeypatch.setattr(
        final_phase, "squash_merge", lambda w, m, **kw: (seen.update(kw), (True, "squash-merged"))[1],
    )
    r = _tail(tmp_path, merge=True, gh_review_max_wait_seconds=777)
    assert r.status == MERGED
    assert seen["pr_num"] == 1 and seen["queue_wait_seconds"] == 777


def test_an_unreadable_readiness_state_does_not_block_the_merge(tmp_path, monkeypatch):
    """`None` -- `gh` could not answer -- is "cannot tell", never "ready",
    but it must not become a second gate either: the wait ends on that one
    poll and the merge is attempted regardless."""
    _stub(monkeypatch, merge_state=None)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED


def test_a_readiness_wait_exhaustion_is_reported_but_does_not_block_the_merge(tmp_path, monkeypatch):
    """The wait narrows a race; it must never become a second gate that can
    block a mergeable PR -- `is_merge_race_failure()` already handles the
    refusal if this wait guessed wrong."""
    from reasona import console

    _stub(monkeypatch)
    monkeypatch.setattr(
        final_phase, "await_merge_readiness",
        lambda w, n, *, max_wait_seconds, sleep_fn=None: ("BLOCKED", True),
    )
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert any("readiness" in msg.lower() and "BLOCKED" in msg for _, msg in reports)


def test_a_readiness_exhaustion_names_the_state_it_ended_on(tmp_path, monkeypatch):
    """The two pending states mean different things to whoever reads the
    log -- a required check that never reported, versus GitHub never
    settling the merge at all -- so the message carries the one the wait
    actually ended on rather than naming `BLOCKED` for both."""
    from reasona import console

    _stub(monkeypatch)
    monkeypatch.setattr(
        final_phase, "await_merge_readiness",
        lambda w, n, *, max_wait_seconds, sleep_fn=None: ("UNKNOWN", True),
    )
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert any("readiness" in msg.lower() and "UNKNOWN" in msg for _, msg in reports)
    assert not any("BLOCKED" in msg for _, msg in reports)


def test_squash_message_uses_the_llm_generated_pr_title_when_available(tmp_path, monkeypatch):
    """`gh_pr_result.title` (LLM-generated via `generate_pr_summary()`, see
    docs/ARCHITECTURE.md) drives the squash-merge commit title too -- the
    plan's own `unit_type`/`pr_title` (`_stub`'s "feat"/"add subtract()")
    are only the fallback when no PR-title summary was produced."""
    _stub(monkeypatch, gh_pr_title="fix: correct the actual bug")
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert r.squash_message.title == "fix: correct the actual bug"


def test_a_plain_pr_title_reaches_the_squash_message_whole(tmp_path, monkeypatch):
    """Under `pr.title: plain` the PR's title is the squash subject as it
    stands: its colon is part of the subject, not a type separator."""
    _stub(monkeypatch, gh_pr_title="Fix the parser: handle tabs", gh_pr_title_style=config_file.TitleStyle.PLAIN)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert r.squash_message.title == "Fix the parser: handle tabs"


def test_a_plain_unit_without_a_pr_title_squashes_under_the_built_plain_title(tmp_path, monkeypatch):
    _stub(monkeypatch, gh_pr_title_style=config_file.TitleStyle.PLAIN)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert r.squash_message.title == "Add subtract()"


def test_squash_message_uses_the_llm_generated_pr_body_when_available(tmp_path, monkeypatch):
    """`gh_pr_result.body_lines` (the PR's own LLM-written `CHANGES` section)
    drives the squash-merge commit body."""
    _stub(monkeypatch, gh_pr_body_lines=["Adds the subtract() helper.", "Covers the zero case."])
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert "Adds the subtract() helper." in r.squash_message.body
    assert "Covers the zero case." in r.squash_message.body


def test_squash_message_body_stays_empty_without_a_pr_summary(tmp_path, monkeypatch):
    """No LLM summary was produced (`gh_pr_body_lines` unset, the same as
    `_stub`'s default) -- the squash body stays empty rather than inventing
    content, same as before body_lines existed."""
    _stub(monkeypatch)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert r.squash_message.body == ""


def test_up_to_date_is_rechecked_immediately_before_merging(tmp_path, monkeypatch):
    """Base can advance between the final phase settling and the actual
    merge call; merging a PR that no longer contains its base is how a
    green PR lands red."""
    _stub(monkeypatch, up=(False, "branch is behind origin/main -- re-run sync"))
    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED and "behind origin/main" in r.reason


def test_a_failed_merge_call_blocks_rather_than_reporting_success(tmp_path, monkeypatch):
    _stub(monkeypatch, merged=(False, "gh pr merge failed: not mergeable"))
    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED and "not mergeable" in r.reason


def test_a_merge_race_that_clears_on_retry_succeeds(tmp_path, monkeypatch):
    """The squash-merge classification: a not-up-to-date /
    merge-conflict race re-enters the final phase round loop rather than
    failing outright -- if the SECOND attempt finds base no longer moving,
    it merges. `run_final_phase` is called once per retry, proving the
    WHOLE final phase re-runs, not just a bare merge retry."""
    _stub(monkeypatch, merged=(False, "gh pr merge failed: not mergeable"))
    calls = {"phase": 0, "merge": 0}

    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    def flaky_merge(w, m, **_kw):
        calls["merge"] += 1
        return (False, "gh pr merge failed: not mergeable") if calls["merge"] == 1 else (True, "squash-merged")

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)
    monkeypatch.setattr(final_phase, "squash_merge", flaky_merge)

    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert calls["phase"] == 2
    assert calls["merge"] == 2


def test_a_head_mismatch_on_merge_reverifies_every_gate_then_merges(tmp_path, monkeypatch):
    """A push landing between the plan-contract check and this call moves
    the PR's head out from under `--match-head-commit`; the round must
    re-enter from the top (`run_final_phase` called again, not just the
    merge retried) rather than merging code no gate in this round has
    seen (docs/plans/07-contract-gate.md PR 3)."""
    _stub(monkeypatch, merged=(False, "gh pr merge failed: Head branch was modified. Review and try the merge again."))
    calls = {"phase": 0, "merge": 0}

    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    def flaky_merge(w, m, **_kw):
        calls["merge"] += 1
        if calls["merge"] == 1:
            return False, "gh pr merge failed: Head branch was modified. Review and try the merge again."
        return True, "squash-merged"

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)
    monkeypatch.setattr(final_phase, "squash_merge", flaky_merge)

    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert calls["phase"] == 2
    assert calls["merge"] == 2


def test_a_head_mismatch_on_merge_re_runs_gh_review_before_reverifying(tmp_path, monkeypatch):
    """The new remote head a head-mismatch retry fast-forwards to came from
    somewhere other than this round's own push gate -- `run_gh_review()`
    at the top of this function saw only the OLD head, and re-entering at
    `run_final_phase()` never calls it again. Counting calls proves the
    resync path reviews the new head itself, rather than letting it merge
    with its CI/bot findings unread (docs/plans/07-contract-gate.md PR 3)."""
    _stub(monkeypatch, merged=(False, "gh pr merge failed: Head branch was modified. Review and try the merge again."))
    calls = {"review": 0, "merge": 0}

    def counting_review(**kw):
        calls["review"] += 1
        return gh_review.GhReviewResult(passed=True, reason="ok")

    def flaky_merge(w, m, **_kw):
        calls["merge"] += 1
        if calls["merge"] == 1:
            return False, "gh pr merge failed: Head branch was modified. Review and try the merge again."
        return True, "squash-merged"

    monkeypatch.setattr(gh_review, "run_gh_review", counting_review)
    monkeypatch.setattr(final_phase, "squash_merge", flaky_merge)

    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert calls["review"] == 2  # initial review on A, resync review on the new head B
    assert calls["merge"] == 2


def test_a_head_mismatch_blocked_by_the_resync_review_does_not_merge(tmp_path, monkeypatch):
    """The resync review is a real gate, not a formality -- a MUST_FIX on
    the new head blocks the same way the post-push watch already does,
    instead of falling through to `squash_merge()` on content the resync
    review just rejected."""
    _stub(
        monkeypatch,
        merged=(False, "gh pr merge failed: Head branch was modified. Review and try the merge again."),
    )
    reviews = {"n": 0}

    def failing_resync_review(**kw):
        reviews["n"] += 1
        # The initial review (before the loop) passes, same as every other
        # merging fixture above -- only the RESYNC review, on the new head
        # the head-mismatch retry fast-forwards to, finds a MUST_FIX.
        passed = reviews["n"] == 1
        return gh_review.GhReviewResult(passed=passed, reason="ok" if passed else "MUST_FIX on the new head")

    monkeypatch.setattr(gh_review, "run_gh_review", failing_resync_review)
    merges = {"n": 0}

    def counting_merge(w, m, **_kw):
        merges["n"] += 1
        return False, "gh pr merge failed: Head branch was modified. Review and try the merge again."

    monkeypatch.setattr(final_phase, "squash_merge", counting_merge)

    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED and "MUST_FIX on the new head" in r.reason
    assert merges["n"] == 1  # the first, mismatched attempt only -- never retried


@pytest.mark.parametrize(("failure", "status"), [
    (gh_review.Failure.NEEDS_REVIEW, NEEDS_REVIEW),
    (gh_review.Failure.STOPPED, STOPPED),
    (gh_review.Failure.BLOCKED, BLOCKED),
])
def test_a_failed_gh_review_routes_by_its_failure(tmp_path, monkeypatch, failure, status):
    """A substantive conflict resolution inside the watch re-runs review
    and scan, as the pre-ship sync's does; a stop honored there stops."""
    _stub(monkeypatch)
    monkeypatch.setattr(
        gh_review, "run_gh_review",
        lambda **kw: gh_review.GhReviewResult(passed=False, reason="sync", failure=failure),
    )
    assert _tail(tmp_path, merge=True).status == status


def test_a_resync_review_that_resolved_substantively_asks_for_review(tmp_path, monkeypatch):
    _stub(
        monkeypatch,
        merged=(False, "gh pr merge failed: Head branch was modified. Review and try the merge again."),
    )
    reviews = {"n": 0}

    def resync_review(**kw):
        reviews["n"] += 1
        if reviews["n"] == 1:
            return gh_review.GhReviewResult(passed=True, reason="ok")
        return gh_review.GhReviewResult(passed=False, reason="sync", failure=gh_review.Failure.NEEDS_REVIEW)

    monkeypatch.setattr(gh_review, "run_gh_review", resync_review)
    assert _tail(tmp_path, merge=True).status == NEEDS_REVIEW


def test_a_head_mismatch_that_never_clears_exhausts_the_round_cap(tmp_path, monkeypatch):
    from reasona.cycle_gate import MAX_FINAL_PHASE_ROUNDS

    _stub(monkeypatch, merged=(False, "gh pr merge failed: Head branch was modified. Review and try the merge again."))
    calls = {"phase": 0}
    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)

    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED and "head branch was modified" in r.reason.lower()
    assert calls["phase"] == MAX_FINAL_PHASE_ROUNDS


def test_a_head_mismatch_blocks_immediately_when_it_cannot_reverify(tmp_path, monkeypatch):
    """Re-entering the round loop on a head-mismatch reruns every gate
    against this worktree's OWN HEAD -- reverifying the new remote head, as
    the retry claims, requires first fast-forwarding to it
    (`sync_head_to_remote()`). When that fast-forward itself fails, looping
    would only rerun every gate against the same stale HEAD and hit the
    same push-gate mismatch again next round, burning the round cap on a
    retry that can never actually reverify anything -- so this blocks on
    the first round instead (docs/plans/07-contract-gate.md PR 3)."""
    _stub(
        monkeypatch,
        merged=(False, "gh pr merge failed: Head branch was modified. Review and try the merge again."),
        head_sync=(False, "git fetch origin issue/1-x failed: could not resolve host"),
    )
    calls = {"phase": 0}
    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)

    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED
    assert "head branch was modified" in r.reason.lower()
    assert "could not reverify" in r.reason.lower()
    assert calls["phase"] == 1


def test_a_race_that_never_clears_exhausts_the_round_cap(tmp_path, monkeypatch):
    from reasona.cycle_gate import MAX_FINAL_PHASE_ROUNDS

    _stub(monkeypatch, merged=(False, "gh pr merge failed: not mergeable"))
    calls = {"phase": 0}
    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)

    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED and "not mergeable" in r.reason
    assert calls["phase"] == MAX_FINAL_PHASE_ROUNDS


def test_a_race_refusal_on_a_required_check_never_reported_blocks_at_once(tmp_path, monkeypatch):
    """Measured on the test repository PR #4: a required status nothing ever
    posts held the watch for its bound, and every merge attempt after it
    was refused as `not mergeable`. With no record of the check on the
    head, no round can change that, so the first refusal blocks and names
    the check."""
    _stub(monkeypatch)
    monkeypatch.setattr(gh_review, "required_never_reported", lambda *a, **k: ["changes"])
    calls = {"phase": 0, "merge": 0}
    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    def refused(w, m, **_kw):
        calls["merge"] += 1
        return False, "gh pr merge failed: not mergeable"

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)
    monkeypatch.setattr(final_phase, "squash_merge", refused)

    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED
    assert "changes" in r.reason and "not mergeable" in r.reason
    assert calls == {"phase": 1, "merge": 1}


def test_a_race_refusal_with_every_required_check_recorded_still_retries(tmp_path, monkeypatch):
    """A record that exists can still settle -- the propagation race
    target-repo PR #1522 met -- so that refusal keeps its retry."""
    _stub(monkeypatch)
    monkeypatch.setattr(gh_review, "required_never_reported", lambda *a, **k: [])
    calls = {"merge": 0}

    def flaky_merge(w, m, **_kw):
        calls["merge"] += 1
        return (False, "gh pr merge failed: not mergeable") if calls["merge"] == 1 else (True, "squash-merged")

    monkeypatch.setattr(final_phase, "squash_merge", flaky_merge)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert calls["merge"] == 2


def test_a_non_race_merge_failure_never_retries(tmp_path, monkeypatch):
    """Auth/permission/PR-state failures are NOT the race class -- they
    must block on the first attempt, exactly like before this change."""
    _stub(monkeypatch, merged=(False, "gh pr merge failed: permission denied"))
    calls = {"phase": 0}
    real_run_final_phase = final_phase.run_final_phase

    def counting_phase(**kw):
        calls["phase"] += 1
        return real_run_final_phase(**kw)

    monkeypatch.setattr(final_phase, "run_final_phase", counting_phase)

    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED and "permission denied" in r.reason
    assert calls["phase"] == 1


def test_an_up_to_date_race_that_clears_on_retry_succeeds(tmp_path, monkeypatch):
    _stub(monkeypatch)
    calls = {"up": 0}

    def flaky_up(w, *, base):
        calls["up"] += 1
        return (False, "branch is behind origin/main -- re-run sync") if calls["up"] == 1 else (True, "ok")

    monkeypatch.setattr(final_phase, "is_up_to_date", flaky_up)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert calls["up"] == 2


def test_a_failing_gh_pr_blocks_before_gh_review_runs(tmp_path, monkeypatch):
    _stub(monkeypatch, gh_pr_passed=False, gh_pr_reason="pr-meta violation: ['P4']")
    monkeypatch.setattr(gh_review, "run_gh_review", lambda **kw: pytest.fail("must not run gh-review"))
    r = _tail(tmp_path)
    assert r.status == BLOCKED and "pr-meta violation" in r.reason


def test_a_failing_gh_review_blocks_before_squash_message_is_built(tmp_path, monkeypatch):
    _stub(monkeypatch, gh_review_passed=False, gh_review_reason="fix budget exhausted (3 cycles)")
    monkeypatch.setattr(final_phase, "build_squash_message", lambda **kw: pytest.fail("must not build squash message"))
    r = _tail(tmp_path)
    assert r.status == BLOCKED and "fix budget exhausted" in r.reason
    assert r.pr_url == "https://gh/pr/1"  # the PR itself still exists, just not merge-ready


def test_gh_review_receives_the_units_own_base_not_a_hardcoded_default(tmp_path, monkeypatch):
    """`run_final_stage`'s own `base` -- the unit's real merge target,
    already threaded to `sync_main`/`is_up_to_date`/`gh_pr.run_gh_pr` --
    must reach `gh_review.run_gh_review()` too. Without it, a worktree run
    against a non-default base (`--base origin/release-2026.09`) would
    have its gh-review fix dispatches sweep against a hardcoded
    `origin/main` instead of the branch this PR actually diverged from."""
    _stub(monkeypatch)
    captured = {}

    def _capture_base(**kw):
        captured["base"] = kw.get("base")
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _capture_base)
    _tail(tmp_path, base="origin/release-2026.09")
    assert captured["base"] == "origin/release-2026.09"


def test_gh_review_receives_the_units_pushed_head_sha(tmp_path, monkeypatch):
    """`run_gh_review()`'s own `initial_head_sha` docstring is why its
    settle window needs the sha the caller just pushed rather than starting
    blind on the push that created the PR, the one push `run_gh_review()`
    never observes on its own. With `origin` in sync with the worktree,
    that sha is this unit's own head."""
    _stub(monkeypatch)
    # What the fixture declares `origin` holds for this branch. Asserted
    # against directly rather than against `cycles_log.head_sha()`: this fixture's
    # worktree has no commit of its own, so both sides used to read `None`
    # and the comparison passed without ever pinning anything.
    in_sync_sha = final_phase.remote_head(tmp_path)[0]
    captured = {}

    def _capture_head(**kw):
        captured["initial_head_sha"] = kw.get("initial_head_sha")
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _capture_head)
    _tail(tmp_path)
    assert captured["initial_head_sha"] == in_sync_sha


def test_gh_review_is_seeded_from_origin_not_a_local_only_head(tmp_path, monkeypatch):
    """The seed describes `origin`, never local HEAD -- the sha the caller
    knows it pushed. `create_pr()` pushes a reused PR to local HEAD, so the
    two normally agree. Where they do not, seeding local HEAD pins
    `run_gh_review()`'s settle window to a commit GitHub can never report
    on, so `_awaiting_verdict_for_push()` answers True on every poll and the
    watch spends its whole `max_wait_seconds` before blocking -- on a PR
    whose checks were green throughout (target-repo
    `54-1-recovered-review-fixes-plan` pr-1/pr-2, 2026-09-07, four
    consecutive runs)."""
    _stub(monkeypatch)
    monkeypatch.setattr(final_phase, "remote_head", lambda w: ("0ffbeef0" * 5, "issue/1-x"))
    captured = {}

    def _capture_head(**kw):
        captured["initial_head_sha"] = kw.get("initial_head_sha")
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _capture_head)
    _tail(tmp_path)
    assert captured["initial_head_sha"] == "0ffbeef0" * 5
    assert captured["initial_head_sha"] != cycles_log.head_sha(tmp_path)


def test_gh_review_is_given_the_units_declared_files(tmp_path, monkeypatch):
    """What a gh-review fix may touch beyond the PR's own diff
    (`gh_review.FixScope`), on both the first watch and the post-push one."""
    _stub(monkeypatch)
    seen = []

    def _capture(**kw):
        seen.append(kw.get("declared_files"))
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _capture)
    unit = PRUnit(index="1", title="add subtract()", files=["src/"], section=_UNIT.section)
    run_final_stage(
        workdir=tmp_path, stage_name="pr-1", pr_title="add subtract()",
        unit_type="feat", unit=unit, profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        cycle_verdict="PASS", ship_gate_fn=_ship_fn(), budget=FixBudget(), recurrence=RecurrenceTracker(),
    )
    assert seen == [["src/"]]


def _last_round_with_a_pushed_head(monkeypatch, *, watch_fixes: bool) -> list:
    """A single final-phase round whose pre-merge push lands, followed by a
    post-push watch that does or does not commit a fix of its own. Returns
    the list `squash_merge()` appends to."""
    _stub(monkeypatch)
    real_limit = final_phase.config_file.resolve_limit
    monkeypatch.setattr(
        final_phase.config_file, "resolve_limit",
        lambda scope, key, **kw: 1 if key in ("final_phase_rounds", "final_audit_passes") else real_limit(scope, key, **kw),
    )
    head = {"sha": "local-1"}
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: head["sha"])
    monkeypatch.setattr(final_phase, "remote_head", lambda w: ("origin-0", "issue/1-x"))
    real_run = final_phase._run
    monkeypatch.setattr(
        final_phase, "_run",
        lambda cmd, w, **kw: (0, "", "") if cmd[:2] == ["git", "push"] else real_run(cmd, w, **kw),
    )
    watches = {"n": 0}

    def _watch(**kw):
        watches["n"] += 1
        if watches["n"] == 1 and watch_fixes:  # a merging unit's one watch runs after the push
            head["sha"] = "fixed-2"
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _watch)
    merges: list = []
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: (merges.append(m), (True, "squash-merged"))[1])
    return merges


def test_a_fix_the_last_rounds_post_push_watch_makes_is_not_merged(tmp_path, monkeypatch):
    """A fix the post-push watch commits re-enters the round so final_audit
    and ship_gate see it. The last round cannot re-enter, and it used to
    fall through to the merge with that fix unexamined."""
    merges = _last_round_with_a_pushed_head(monkeypatch, watch_fixes=True)
    r = _tail(tmp_path, merge=True)
    assert r.status == BLOCKED
    assert "last final-phase round" in r.reason
    assert merges == []


def test_the_last_round_still_merges_when_its_post_push_watch_fixed_nothing(tmp_path, monkeypatch):
    merges = _last_round_with_a_pushed_head(monkeypatch, watch_fixes=False)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert len(merges) == 1


def _ordered_watch_and_audit(monkeypatch, *, final_phase_commits: bool) -> list[str]:
    """One merging unit whose final phase does or does not leave a commit
    `origin` lacks. Returns the order the final audit, the pre-merge push and
    the GitHub CI watches ran in."""
    _stub(monkeypatch)
    events: list[str] = []
    head = {"local": "pushed-0", "origin": "pushed-0"}
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: head["local"])
    monkeypatch.setattr(final_phase, "remote_head", lambda w: (head["origin"], "issue/1-x"))

    def _audit(**kw):
        # The round runs its whole-PR audit more than once; one entry is enough.
        if events[-1:] != ["final_audit"]:
            events.append("final_audit")
        if final_phase_commits:
            head["local"] = "audit-fix-1"
        return True, "clean", []

    monkeypatch.setattr(final_phase, "run_final_audit", _audit)
    real_run = final_phase._run

    def _push(cmd, w, **kw):
        if cmd[:2] != ["git", "push"]:
            return real_run(cmd, w, **kw)
        events.append("push")
        head["origin"] = head["local"]
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _push)

    def _watch(**kw):
        events.append(f"watch:{kw['initial_head_sha']}")
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _watch)
    return events


def test_a_merging_unit_waits_on_github_ci_once_for_its_final_head(tmp_path, monkeypatch):
    """The PR's first push used to be watched before the final phase, and
    the final phase's own commits then made GitHub CI run again. The watch
    now waits for the final phase, so only the head that is merged is
    watched."""
    events = _ordered_watch_and_audit(monkeypatch, final_phase_commits=True)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert events == ["final_audit", "push", "watch:audit-fix-1"]


def test_a_merging_unit_with_no_final_phase_commit_still_watches_its_pr(tmp_path, monkeypatch):
    """Nothing to push still leaves the PR's first push unwatched; the watch
    runs on it before the merge."""
    events = _ordered_watch_and_audit(monkeypatch, final_phase_commits=False)
    r = _tail(tmp_path, merge=True)
    assert r.status == MERGED
    assert events == ["final_audit", "watch:pushed-0"]


def test_a_no_merge_unit_still_watches_before_its_final_phase(tmp_path, monkeypatch):
    """`--no-merge` never pushes the final phase's commits, so its one watch
    stays where it was: on the PR's first push, before the final phase."""
    events = _ordered_watch_and_audit(monkeypatch, final_phase_commits=True)
    r = _tail(tmp_path, merge=False)
    assert r.status == PR_OPEN
    assert events == ["watch:pushed-0", "final_audit"]


# --- undeclared-files advisory ----------------------------------------------
#
# The 61-dev report: `crates/target-config/tests/deploy_config_drift.rs` was
# touched by six PR units in one plan, and fewer than two of them declared it
# in `files:` -- `check_plan.py`'s format gate only compares declared file
# sets against each other, so an actual under-declaration like this goes
# uncaught. `_report_undeclared_files()` is the fix: report it (never block)
# at the one point the unit's real diff and its own `files:` are both known.

def test_a_file_outside_files_is_reported_not_blocked(monkeypatch):
    reports = []
    from reasona import console
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    unit = PRUnit(index="1", title="x", files=["src/a.rs"])
    final_phase._report_undeclared_files("pr-1", unit, ["src/a.rs", "src/b.rs"])

    assert len(reports) == 1
    stage, msg = reports[0]
    assert stage == "pr-1"
    assert "src/b.rs" in msg
    assert "src/a.rs" not in msg


def test_a_directory_declaration_covers_a_file_beneath_it(monkeypatch):
    reports = []
    from reasona import console
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    unit = PRUnit(index="1", title="x", files=["src/"])
    final_phase._report_undeclared_files("pr-1", unit, ["src/a.rs", "src/nested/b.rs"])

    assert reports == []


def test_no_files_declared_at_all_reports_nothing(monkeypatch):
    reports = []
    from reasona import console
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    unit = PRUnit(index="1", title="x", files=[])
    final_phase._report_undeclared_files("pr-1", unit, ["src/a.rs"])

    assert reports == []


def test_files_the_unit_widened_are_reported_as_widened_not_undeclared(monkeypatch):
    """project-e plan 65-1: 89 files read as undeclared, of which 71 the unit had
    added to its own `files:` and 17 were the plan document
    that addition is written in. One was really undeclared."""
    reports = []
    from reasona import console
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    unit = PRUnit(index="1", title="x", files=["src/a.rs"])
    plan = "docs/plans/65-1.md"
    live = ["src/a.rs", "src/widened.rs", plan]
    final_phase._report_undeclared_files(
        "pr-1", unit, ["src/a.rs", "src/widened.rs", plan, "src/stray.rs"], live,
    )

    [widened, undeclared] = reports
    assert "widened `files:` by 1 file(s)" in widened and "src/widened.rs" in widened
    assert "touched 1 file(s)" in undeclared and "src/stray.rs" in undeclared
    assert plan not in widened + undeclared
    assert "src/widened.rs" not in undeclared


def test_a_unit_that_widened_nothing_reports_nothing_widened(monkeypatch):
    reports = []
    from reasona import console
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    unit = PRUnit(index="1", title="x", files=["src/a.rs"])
    final_phase._report_undeclared_files("pr-1", unit, ["src/a.rs"], ["src/a.rs", "docs/plans/p.md"])

    assert reports == []


def test_run_final_stage_reports_undeclared_files_before_the_merge(tmp_path, monkeypatch):
    """End to end: `capture_changed_files()`'s own result feeds straight
    into the advisory, and the merge still goes through -- this never
    blocks."""
    _stub(monkeypatch)
    monkeypatch.setattr(final_phase, "capture_changed_files", lambda w, base="origin/main": ["src/a.rs", "src/stray.rs"])
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: (True, "squash-merged"))
    reports = []
    from reasona import console
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    unit = PRUnit(index="1", title="add subtract()", files=["src/a.rs"], section=_UNIT.section)
    r = run_final_stage(
        workdir=tmp_path, stage_name="pr-1", pr_title="add subtract()",
        unit_type="feat", unit=unit, profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        cycle_verdict="PASS", ship_gate_fn=_ship_fn(), budget=FixBudget(), recurrence=RecurrenceTracker(),
        merge=True,
    )

    assert r.status == MERGED
    assert any("src/stray.rs" in msg for _, msg in reports)


def test_a_gh_review_fix_commit_is_re_verified_by_the_final_audit(tmp_path, monkeypatch, rust_dev_prompts):
    """The actual defect this reorder fixes: gh-review's own fix commit
    (a CI failure / compliance fail / bugbot found repair) used to reach
    squash-merge with NOTHING re-verifying it -- the sync/final_audit/
    ship_gate round loop ran BEFORE gh-pr/gh-review, not after. Confirms
    the audit now runs after gh-review and before merge
    (docs/ARCHITECTURE.md §3.14.5)."""
    _stub(monkeypatch, real_audit=True)

    def _gh_review_that_made_a_fix(**kw):
        kw["budget"].spend("review")  # what a real FIX_COMMITS>0 return does (charged to `review`)
        return gh_review.GhReviewResult(passed=True, reason="ci green after 1 fix", fix_commits=["abc123"])

    monkeypatch.setattr(gh_review, "run_gh_review", _gh_review_that_made_a_fix)

    audit_calls = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            audit_calls.append(cycle)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    r = run_final_stage(
        workdir=tmp_path, stage_name="pr-1", pr_title="add subtract()",
        unit_type="feat", unit=_UNIT, profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        cycle_verdict="PASS", ship_gate_fn=_ship_fn(), budget=FixBudget(), recurrence=RecurrenceTracker(),
        merge=True, run_role_fn=_fn,
    )
    assert r.status == MERGED
    assert audit_calls  # the audit actually ran -- it used to never be reached after gh-review


def test_a_failing_audit_blocks_the_squash_but_the_pr_already_exists(tmp_path, monkeypatch, rust_dev_prompts):
    """`final_audit` now runs AFTER gh-pr/gh-review (docs/ARCHITECTURE.md
    §3.14.5) -- so a failing
    audit blocks the SQUASH-MERGE, not PR creation. The PR itself legitimately
    exists by the time the audit runs."""
    _stub(monkeypatch, real_audit=True)
    budget = FixBudget()

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.ERROR),
                             raw_output_path=Path("/dev/null"))

    r = run_final_stage(
        workdir=tmp_path, stage_name="pr-1", pr_title="add subtract()",
        unit_type="feat", unit=_UNIT, profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        cycle_verdict="PASS", ship_gate_fn=_ship_fn(), budget=budget, recurrence=RecurrenceTracker(),
        merge=True, run_role_fn=_fn,
    )
    assert r.status == BLOCKED and "final audit" in r.reason
    assert r.pr_url == "https://gh/pr/1"


# --- run_final_phase: the sync -> final_audit -> ship_gate round loop -------

def _one_clean_audit_pass(monkeypatch, workdir):
    """For a test about sync and ship: one whole-PR pass, always clean, so
    the audit adds no round of its own."""
    (workdir / ".reasona").mkdir(exist_ok=True)
    (workdir / ".reasona" / "reasona.yml").write_text("run_plan:\n  final_audit_passes: 1\n")
    monkeypatch.setattr(final_phase, "run_final_audit", lambda **kw: (True, "clean", []))


def test_final_phase_stops_immediately_on_a_substantive_sync_resolution(tmp_path, monkeypatch):
    """A SUBSTANTIVE conflict resolution must not let final_audit or
    ship_gate run against code review/scan never saw -- `run_final_phase()`
    returns `"needs_review"` the moment sync reports it, before dispatching
    either."""
    audit_calls = []
    ship_calls = []

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], True, True))
    monkeypatch.setattr(
        final_phase, "run_final_audit",
        lambda **kw: (audit_calls.append(1), (True, "ok", []))[1],
    )

    def ship_fn(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        ship_calls.append(1)
        return _ship_fn()(workdir, stage_name, cycle_verdict=cycle_verdict)

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=ship_fn,
    )
    assert status == "needs_review"
    assert decision is None
    assert audit_calls == [] and ship_calls == []
    assert "substantive" in reason


def test_final_phase_reruns_from_sync_when_a_round_changed_something(tmp_path, monkeypatch):
    """A round in which sync had to resolve a conflict means that round's
    ship_gate verdict already covers code final_audit never saw -- the
    whole sequence must run again until a round changes nothing."""
    calls = {"sync": 0, "ship": 0}

    def fake_sync(**kw):
        calls["sync"] += 1
        return "ok", "ok", [], calls["sync"] == 1, False  # only round 1 "changes" anything, never substantive

    def ship_fn(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        calls["ship"] += 1
        return _ship_fn()(workdir, stage_name, cycle_verdict=cycle_verdict)

    monkeypatch.setattr(final_phase, "run_sync_cycle", fake_sync)
    _one_clean_audit_pass(monkeypatch, tmp_path)

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=ship_fn,
    )
    assert status == "passed" and decision.passed
    assert calls == {"sync": 2, "ship": 2}


def test_final_phase_gives_up_if_it_never_settles(tmp_path, monkeypatch):
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], True, False))
    _one_clean_audit_pass(monkeypatch, tmp_path)
    ship_calls = []

    def ship_fn(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        ship_calls.append(1)
        return _ship_fn()(workdir, stage_name, cycle_verdict=cycle_verdict)

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=ship_fn,
    )
    assert status == "blocked" and "did not converge" in reason
    assert len(ship_calls) == MAX_FINAL_PHASE_ROUNDS


def test_final_phase_does_not_carry_a_resolved_round_s_findings_into_the_next(tmp_path, rust_dev_prompts, monkeypatch):
    """target-repo: round 1's `final_audit` finds A, fixes
    it, and PASSes cleanly -- but `evaluate()` never records a PASS cycle's
    count, so A's last FIX_REQUIRED cycle stays in the window
    `run_final_phase()` threads across rounds. Round 2 then finds an
    UNRELATED B, in each of its first two cycles -- only 2 real cycles of
    B, never the 3 `diverging()` requires -- and the stale window (A's
    cycle plus B's two) used to read that as B failing to converge. Each
    round must judge only its own findings."""
    state = {"round": 0}
    # Whether that cycle reports a (single, unrelated-across-rounds)
    # MUST_FIX or reads clean, per round. Round 3 exists only so the fixed
    # code's round 2 (one cycle longer than the buggy code's premature
    # fail) has somewhere to land: a round that fixes nothing (dispatches
    # == [clean read]) is what ends the outer loop.
    plan = {1: [True, False], 2: [True, True, False], 3: [False]}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        if cycle == 1:
            state["round"] += 1
        has_finding = plan[state["round"]][cycle - 1]
        if not has_finding:
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        finding = "A" if state["round"] == 1 else "B"
        text = (
            f"MUST_FIX:\n- [HIGH] src/{finding}{cycle}.py:1 f{cycle}\n  || contract: c{finding}{cycle}\n"
            f"  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
        )
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))

    # Matches the real incident: earlier stages had already spent both
    # escalations before `final` ever started, so a `diverging` trigger
    # here has no escalate step left to absorb it -- it fails outright the
    # instant it fires, which is exactly what makes the stale cross-round
    # window observable rather than merely costing one extra cycle.
    recurrence = RecurrenceTracker(escalation_count=MAX_ESCALATIONS)

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=recurrence, cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=_fn,
    )
    assert status == "passed", reason
    assert state["round"] == 3


def test_run_final_phase_converges_across_many_rounds_of_distinct_findings(tmp_path, rust_dev_prompts, monkeypatch):
    """target-repo: a large PR's `final_audit` raised a
    DIFFERENT, genuine finding every round -- each one fixed and PASSed
    cleanly within its own round -- and used to fail at
    `final_phase_rounds` (3) purely on ROUND COUNT, even though nothing was
    actually stuck. Four rounds of distinct findings, the fourth reading
    clean, must reach a normal "passed" finish."""
    state = {"round": 0}
    plan = {1: [True, False], 2: [True, False], 3: [True, False], 4: [False]}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        if cycle == 1:
            state["round"] += 1
        has_finding = plan[state["round"]][cycle - 1]
        if not has_finding:
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        r = state["round"]
        text = (
            f"MUST_FIX:\n- [HIGH] docs/r{r}.md:1 sym{r}\n  || contract: distinct finding for round {r}\n"
            f"  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
        )
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=_fn,
    )
    assert status == "passed", reason
    assert state["round"] == 4


def test_run_final_phase_blocks_when_the_same_finding_key_recurs_across_rounds(tmp_path, rust_dev_prompts, monkeypatch):
    """The genuine non-convergence the round-count cap used to (over-broadly)
    catch: round 1's `final_audit` reports finding K, fixes it, and PASSes.
    Round 2 reports the IDENTICAL finding (same path/symbol/contract, so the
    same `Finding.key()`) -- it never actually went away. This must block
    immediately, on the recurrence itself, not only once some round cap or
    the total fix-cycle budget eventually runs out."""
    state = {"round": 0}
    plan = {1: [True, False], 2: [True, False]}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        if cycle == 1:
            state["round"] += 1
        has_finding = plan[state["round"]][cycle - 1]
        if not has_finding:
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        # Same path/symbol/contract every time it appears -- same key,
        # regardless of which round or cycle raised it.
        text = (
            "MUST_FIX:\n- [HIGH] docs/recurring.md:1 sym\n  || contract: the same finding every time\n"
            "  || scenario: s\n  || fix: x\n\nVERDICT: FAIL\n"
        )
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=_fn,
    )
    assert status == "blocked"
    assert "recurred" in reason
    assert state["round"] == 2


def test_run_final_phase_reports_stopped_not_blocked_when_final_audit_honors_a_stop(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """`run_final_audit()` raises `FinalPhaseStopped` right before its own
    dispatch (a pending stop, checked at loop entry); `run_final_phase()`
    catches it and reports `"stopped"`, not `"blocked"` -- nothing here
    actually failed."""
    from reasona import ledger

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))

    ledger.request_stop(tmp_path, "plan", reason="pausing")

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=lambda **kw: pytest.fail("must not dispatch"),
        plan_name="plan",
    )

    assert status == "stopped"
    assert decision is None
    # No longer cleared here -- `orchestrate.run_plan()` is the one place
    # that clears it now, once every unit in the run has settled, so it
    # stays visible to any other in-flight or not-yet-ready unit that
    # still needs to see it this run.
    assert ledger.stop_requested(tmp_path, "plan") is not None


def test_run_final_phase_stops_at_a_round_boundary_before_any_step_runs(
    tmp_path, monkeypatch,
):
    """The round loop's own entry check, distinct from the three inside
    sync/final_audit/ship_gate: each of those only fires when its step is
    about to spend a FIX cycle, so a round whose audit is skipped (already
    clean at this head) and whose ship gate passes first try reaches the
    merge without meeting any of them."""
    from reasona import ledger

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: pytest.fail("must not sync"))

    ledger.request_stop(tmp_path, "plan", reason="pausing")

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=lambda **kw: pytest.fail("must not dispatch"),
        plan_name="plan",
    )

    assert status == "stopped"
    assert decision is None and dispatches == []
    assert ledger.stop_requested(tmp_path, "plan") is not None


# --- git helpers against a real repo ----------------------------------------

def _repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], cwd=tmp_path, check=True)
    return tmp_path


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _rev_parse(cwd, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _rev_parse_head(cwd) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_run_final_phase_skips_a_redispatch_when_head_sha_already_cleanly_audited(
    tmp_path, monkeypatch,
):
    """The incident this closes: a unit stopped mid-final-phase and resumed
    always restarted the round loop at round 1 and re-dispatched
    `final_audit` from scratch, even when sync found nothing new and an
    earlier (since-stopped) run had already gotten a clean PASS at this
    EXACT `head_sha` -- pure cost, no new information, on every resume.
    `_load_final_audit_clean_sha()` is what a resumed round 1 checks
    against; a match must skip the dispatch entirely."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.save_progress(
        repo, "plan", "pr-1", {"final_audit_clean_sha": _rev_parse_head(repo), "final_audit_passes": 2},
    )

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    monkeypatch.setattr(
        final_phase, "run_final_audit",
        lambda **kw: pytest.fail("must not re-dispatch -- head_sha already cleanly audited"),
    )

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=repo, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        plan_name="plan",
    )

    assert status == "passed", reason
    assert decision.passed


def test_run_final_phase_redispatches_when_the_checkpointed_sha_does_not_match(
    tmp_path, monkeypatch,
):
    """The other half of the same check: a STALE checkpoint (code changed
    since the last clean audit -- the ordinary case on a unit's very first
    run, or after a genuine fix/sync landed) must never suppress a real
    audit."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.save_progress(repo, "plan", "pr-1", {"final_audit_clean_sha": "not-the-real-sha", "final_audit_passes": 2})

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    calls = {"n": 0}

    def fake_audit(**kw):
        calls["n"] += 1
        return True, "clean", []

    monkeypatch.setattr(final_phase, "run_final_audit", fake_audit)

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=repo, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        plan_name="plan",
    )

    assert status == "passed", reason
    assert calls["n"] == 1


def _counting_audit(calls, *, fix_on=()):
    """A `run_final_audit` stub recording each call's round; a pass listed
    in `fix_on` reports a fix (more than the one clean read)."""
    def fake_audit(**kw):
        calls.append(kw["round_num"])
        read = RoleRunResult(role="compliance", cycle=1, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))
        return True, "clean", [read, read] if len(calls) in fix_on else [read]
    return fake_audit


def _run_phase(repo, tmp_path, ship_fn=None, budget=None):
    return final_phase.run_final_phase(
        workdir=repo, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget or FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=ship_fn or _ship_fn(),
        plan_name="plan",
    )


def test_a_unit_with_no_fix_gets_two_whole_pr_audits_in_separate_rounds(tmp_path, monkeypatch):
    """A whole-PR audit reports part of what is there: on project-e plans 60-66 a
    fresh second audit raised MUST_FIX on 45% of units whose first had
    passed. Every unit gets two, each in its own round and so its own fresh
    session, fix or no fix -- 44 of 296 units used to merge unaudited."""
    repo = _repo(tmp_path)
    calls, ships = [], []
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    monkeypatch.setattr(final_phase, "run_final_audit", _counting_audit(calls))

    def ship_fn(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        ships.append(1)
        return _ship_fn()(workdir, stage_name, cycle_verdict=cycle_verdict)

    decision, status, _, reason = _run_phase(repo, tmp_path, ship_fn)

    assert status == "passed", reason
    assert calls == [1, 2]
    assert ships == [1], "the ship gate waits for the last whole-PR audit"


def test_a_fix_in_the_last_audit_is_verified_not_hunted_again(tmp_path, monkeypatch):
    """The cap that keeps the phase converging: a third whole-PR audit would
    find something new about as often as the second, so after the second
    pass's own fix loop settles, the next round skips the audit."""
    repo = _repo(tmp_path)
    calls = []
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    monkeypatch.setattr(final_phase, "run_final_audit", _counting_audit(calls, fix_on=(2,)))

    decision, status, _, reason = _run_phase(repo, tmp_path)

    assert status == "passed", reason
    assert calls == [1, 2]


def test_the_audit_count_comes_from_reasona_yaml(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / ".reasona").mkdir()
    (repo / ".reasona" / "reasona.yml").write_text("run_plan:\n  final_audit_passes: 3\n")
    calls = []
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    monkeypatch.setattr(final_phase, "run_final_audit", _counting_audit(calls))

    _, status, _, reason = _run_phase(repo, tmp_path)

    assert status == "passed", reason
    assert calls == [1, 2, 3]


def test_a_resumed_unit_owes_only_the_audits_it_has_not_had(tmp_path, monkeypatch):
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.save_progress(repo, "plan", "pr-1", {
        "final_audit_clean_sha": _rev_parse_head(repo), "final_audit_passes": 1,
    })
    calls = []
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    monkeypatch.setattr(final_phase, "run_final_audit", _counting_audit(calls))

    _, status, _, reason = _run_phase(repo, tmp_path)

    assert status == "passed", reason
    assert len(calls) == 1
    assert ledger.load_progress(repo, "plan", "pr-1")["final_audit_passes"] == 2


def test_code_that_moved_after_both_audits_is_audited_whole_again(tmp_path, monkeypatch):
    """A merge from main after the two passes still earns a whole-PR audit,
    as before: the count is a floor, not a ceiling."""
    from reasona import ledger

    repo = _repo(tmp_path)
    ledger.save_progress(repo, "plan", "pr-1", {
        "final_audit_clean_sha": "an-older-head", "final_audit_passes": 2,
    })
    calls = []
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    monkeypatch.setattr(final_phase, "run_final_audit", _counting_audit(calls))

    _, status, _, reason = _run_phase(repo, tmp_path)

    assert status == "passed", reason
    assert len(calls) == 1


def test_run_final_phase_checkpoints_the_clean_sha_after_a_passing_audit(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The write half: once a round's `final_audit` genuinely runs and
    PASSes, the resulting `head_sha` is checkpointed so the NEXT run (if
    this one is stopped before shipping) can skip re-auditing unchanged
    code."""
    from reasona import ledger

    repo = _repo(tmp_path)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))

    decision, status, dispatches, reason = final_phase.run_final_phase(
        workdir=repo, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=_fn, plan_name="plan",
    )

    assert status == "passed", reason
    progress = ledger.load_progress(repo, "plan", "pr-1")
    assert progress["final_audit_clean_sha"] == _rev_parse_head(repo)


def _repo_with_conflicting_origin(tmp_path):
    """A work repo whose `origin/main` and local `main` both changed the
    same line of the same file differently -- a real, unresolved merge
    conflict for `run_sync_cycle` to encounter."""
    seed, origin, work, other = (tmp_path / n for n in ("seed", "origin.git", "work", "other"))
    seed.mkdir()
    _git(["init", "-q", "-b", "main"], seed)
    (seed / "a.txt").write_text("base\n")
    _git(["add", "-A"], seed)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], seed)
    _git(["clone", "-q", "--bare", str(seed), str(origin)], tmp_path)

    # `work` clones and diverges FIRST, before origin/main moves --
    # otherwise its clone would already contain `other`'s change and the
    # two histories would never actually conflict on fetch.
    _git(["clone", "-q", str(origin), str(work)], tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], tmp_path)
    (work / "a.txt").write_text("from work\n")
    _git(["-C", str(work), "commit", "-qam", "work change"], tmp_path)

    _git(["clone", "-q", str(origin), str(other)], tmp_path)
    _git(["-C", str(other), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(other), "config", "user.name", "t"], tmp_path)
    (other / "a.txt").write_text("from origin\n")
    _git(["-C", str(other), "commit", "-qam", "origin change"], tmp_path)
    _git(["-C", str(other), "push", "-q", "origin", "main"], tmp_path)
    return work


UNIT_BRANCH = "reasona/demo-plan/pr-3"


def _unit_branch_behind_origin(tmp_path, *, edited: str, seed_text: str = "base\n", origin_text: str = "from origin\n"):
    """A work repo on a unit branch named the way `worktree.py` names one,
    with `origin/main` moved on `a.txt` (`seed_text` -> `origin_text`) after
    the branch diverged. The unit commits to `edited`: `"a.txt"` conflicts
    with origin, `"b.txt"` does not."""
    seed, origin, work, other = (tmp_path / n for n in ("seed", "origin.git", "work", "other"))
    seed.mkdir()
    _git(["init", "-q", "-b", "main"], seed)
    (seed / "a.txt").write_text(seed_text)
    _git(["add", "-A"], seed)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], seed)
    _git(["clone", "-q", "--bare", str(seed), str(origin)], tmp_path)

    _git(["clone", "-q", str(origin), str(work)], tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], tmp_path)
    _git(["-C", str(work), "checkout", "-q", "-b", UNIT_BRANCH], tmp_path)
    (work / edited).write_text("from unit\n")
    _git(["-C", str(work), "add", "-A"], tmp_path)
    _git(["-C", str(work), "commit", "-qm", "unit change"], tmp_path)

    _git(["clone", "-q", str(origin), str(other)], tmp_path)
    _git(["-C", str(other), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(other), "config", "user.name", "t"], tmp_path)
    (other / "a.txt").write_text(origin_text)
    _git(["-C", str(other), "commit", "-qam", "origin change"], tmp_path)
    _git(["-C", str(other), "push", "-q", "origin", "main"], tmp_path)
    return work


def _head_message(cwd, rev: str = "HEAD") -> str:
    return subprocess.run(
        ["git", "log", "-1", "--format=%B", rev], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_sync_main_titles_the_merge_after_base_not_the_branch(tmp_path):
    """git's default merge title names the current branch, and a unit
    branch's name carries the plan's name and unit number -- what a target
    repository's commit-message rules can forbid."""
    work = _unit_branch_behind_origin(tmp_path, edited="b.txt")

    ok, reason = sync_main(work, base="origin/main")

    assert ok is True, reason
    assert _head_message(work) == "Merge origin/main"
    assert _rev_parse(work, "HEAD^2") == _rev_parse(work, "origin/main")


def test_sync_main_conflict_concluded_with_no_edit_keeps_the_base_title(tmp_path):
    """dev concludes a conflicted merge with `git commit --no-edit`, which
    takes the title `sync_main()` left in `MERGE_MSG`."""
    work = _unit_branch_behind_origin(tmp_path, edited="a.txt")

    ok, reason = sync_main(work, base="origin/main")
    assert ok is False and "merge conflict" in reason

    (work / "a.txt").write_text("resolved\n")
    _git(["add", "a.txt"], work)
    _git(["commit", "-q", "--no-edit"], work)

    assert _head_message(work).splitlines()[0] == "Merge origin/main"
    assert UNIT_BRANCH not in _head_message(work)


def test_sync_main_makes_no_merge_commit_when_already_up_to_date(tmp_path):
    work = _unit_branch_behind_origin(tmp_path, edited="b.txt")
    _git(["fetch", "-q", "origin"], work)
    _git(["merge", "-q", "-m", "earlier sync", "origin/main"], work)
    head = _rev_parse(work, "HEAD")

    ok, reason = sync_main(work, base="origin/main")

    assert ok is True, reason
    assert _rev_parse(work, "HEAD") == head


def _unit_on_five_lines(tmp_path):
    """A unit branch behind `origin/main`, which changed the first of five
    lines of `a.txt`."""
    return _unit_branch_behind_origin(
        tmp_path, edited="b.txt", seed_text="1\n2\n3\n4\n5\n", origin_text="one\n2\n3\n4\n5\n",
    )


def _leave_a_change_behind(work):
    """A staged edit to the last line of `a.txt` that no commit carries, the
    way a formatter's fold left one."""
    (work / "a.txt").write_text((work / "a.txt").read_text().replace("5\n", "five\n"))
    _git(["add", "a.txt"], work)


def test_sync_main_commits_a_change_left_behind_before_merging(tmp_path):
    """project-c: a staged edit no commit carried blocked the pre-ship
    merge -- "Your local changes to the following files would be
    overwritten by merge" -- until an operator committed it by hand."""
    work = _unit_on_five_lines(tmp_path)
    head = _rev_parse(work, "HEAD")
    _leave_a_change_behind(work)

    ok, reason = sync_main(work, base="origin/main")

    assert ok is True, reason
    assert "left uncommitted" in reason and "a.txt" in reason
    assert _head_message(work) == "Merge origin/main"
    assert _rev_parse(work, "HEAD^1^") == head
    assert _head_message(work, "HEAD^1") == ci_gate.LEFT_BEHIND_SUBJECT


def test_sync_main_without_a_change_left_behind_says_nothing_of_one(tmp_path):
    work = _unit_branch_behind_origin(tmp_path, edited="b.txt")

    ok, reason = sync_main(work, base="origin/main")

    assert ok is True, reason
    assert "left uncommitted" not in reason
    assert _rev_parse(work, "HEAD^1") != _rev_parse(work, "HEAD^2")
    assert _head_message(work, "HEAD^1") == "unit change"


def test_sync_cycle_commits_a_change_left_behind_before_reading_the_merge(tmp_path, capsys):
    """Committed before the pre-merge head is taken: otherwise the commit
    reads as base bringing a change into the unit's own files."""
    work = _unit_on_five_lines(tmp_path)
    _git(["fetch", "-q", "origin"], work)
    _git(["merge", "-q", "-m", "earlier sync", "origin/main"], work)
    _leave_a_change_behind(work)

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=lambda **kw: pytest.fail("must not dispatch dev"),
    )

    assert status == "ok", reason
    assert _head_message(work, "HEAD") == ci_gate.LEFT_BEHIND_SUBJECT
    err = capsys.readouterr().err
    assert "sync: committed 1 file(s) left uncommitted in the worktree: a.txt" in err
    assert "base changed this unit's source files" not in err


def test_sync_cycle_ok_without_dispatch_when_already_in_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(final_phase, "sync_main", lambda w, *, base: (True, "up to date with base"))
    budget = FixBudget()
    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=tmp_path, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=lambda **kw: pytest.fail("must not dispatch dev"),
    )
    assert status == "ok" and dispatches == [] and changed is False and budget.sync_cycles == 0


def test_sync_cycle_resolves_a_real_conflict_via_dev(tmp_path):
    work = _repo_with_conflicting_origin(tmp_path)
    budget = FixBudget()

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "ok" and changed is True
    assert budget.sync_cycles == 1
    assert len(dispatches) == 1
    assert (work / "a.txt").read_text() == "resolved\n"


def test_sync_cycle_mirrors_a_resolved_conflict_to_its_backup_ref(tmp_path):
    """A conflict resolution that exists only inside a worktree dies with
    it. Mirrored to a ref outside `refs/heads/` so it survives, without
    raising the `pull_request` event a PR-branch push would -- the PR
    branch gets these commits once, at `run_final_stage()`'s pre-merge
    gate."""
    work = _repo_with_conflicting_origin(tmp_path)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve,
    )
    assert status == "ok", reason
    local_head = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True,
    ).stdout.strip()
    mirrored = subprocess.run(
        ["git", "-C", str(work), "ls-remote", "origin", final_phase.backup_ref_for(None, None)],
        capture_output=True, text=True,
    ).stdout.split()[0]
    assert mirrored == local_head
    # The branch itself is untouched -- no `pull_request` event, no bots.
    branch_head = subprocess.run(
        ["git", "-C", str(work), "ls-remote", "origin", "main"], capture_output=True, text=True,
    ).stdout.split()[0]
    assert branch_head != local_head


def test_sync_cycle_does_not_block_when_the_backup_mirror_fails(tmp_path, monkeypatch):
    """The mirror is durability, not correctness -- a failed one must not
    turn a resolved conflict into a blocked sync. `run_final_stage()`'s
    pre-merge gate is where an unpushed commit is actually caught."""
    work = _repo_with_conflicting_origin(tmp_path)

    real_run = final_phase._run

    def _run_but_fail_push(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "push"]:
            return 1, "", "simulated push failure"
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(final_phase, "_run", _run_but_fail_push)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve,
    )
    assert status == "ok", reason
    assert changed is True
    assert (work / "a.txt").read_text() == "resolved\n"


def test_conflict_fix_prompt_states_the_conflict_kind_shape_before_the_file_list_too():
    """§3.76: the `CONFLICT_KIND:` shape used to be stated only after the
    conflicted-file list -- stated again up front now, same convention as
    every other findings-then-format prompt in this project."""
    prompt = final_phase._build_conflict_fix_prompt("origin/main", ["a.txt", "b.txt"])
    front_idx = prompt.index("Before you start")
    listed_idx = prompt.index("a.txt")
    back_idx = prompt.index("When you are completely done")
    assert front_idx < listed_idx < back_idx


def test_sync_cycle_logs_its_conflict_fix_to_cycles_log_when_given_a_stage_name(tmp_path):
    """The pre-existing gap this closes: `_run_dev_fix()`'s own dispatches
    inside `run_final_audit()`/`run_ship_cycle()` were already recorded to
    `cycles_log`, but `run_sync_cycle()`'s conflict-fix never was -- only
    its raw per-dispatch log file existed. `stage_name`, when given,
    records this call's own fix dispatches the same way."""
    from reasona import cycles_log

    work = _repo_with_conflicting_origin(tmp_path)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve, stage_name="pr-1",
    )
    rows = cycles_log.read_records(work)
    assert any(r["stage"] == "sync" and r["stage_name"] == "pr-1" for r in rows)


def test_sync_cycle_labels_its_conflict_fix_by_the_callers_own_scope(tmp_path):
    """Collision this closes: `_run_conflict_fix()` used to dispatch under
    the bare `role="backend"`, no label -- colliding with `final_audit`'s
    own fix and `ship_gate`'s own fix under the same `backend-c{cycle}.log`
    whenever their independent `cycle` counters coincided. The default
    label (`"sync"`) is unchanged for a caller that omits it; a caller
    that gives one (e.g. `run_final_phase()`'s round-scoped `"sync-r2"`)
    gets it as the filename prefix instead."""
    work = _repo_with_conflicting_origin(tmp_path)
    seen_labels: list[str | None] = []

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        seen_labels.append(label)
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve, label="sync-r2",
    )
    assert seen_labels == ["sync-r2-conflict"]


def test_sync_cycle_names_its_conflict_fix_by_round_num_not_by_label(tmp_path):
    """docs/plans/03-run-log-naming.md's own naming fields, distinct from
    the `label` identity `test_sync_cycle_labels_its_conflict_fix_by_the_
    callers_own_scope` already pins: `run_sync_cycle(round_num=2)`'s
    conflict-fix dispatch carries `phase="final", name_scope="r2"` --
    `run_final_phase()`'s own round loop always passes both `label`
    (identity) and `round_num` (naming) together, but the two are
    independent parameters and only `round_num` drives the file name."""
    work = _repo_with_conflicting_origin(tmp_path)
    seen_naming: list[tuple[str | None, str | None]] = []

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None,                  phase="main", name_scope=None, **_):
        seen_naming.append((phase, name_scope))
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve, label="sync-r2", round_num=2,
    )
    assert seen_naming == [("final", "r2")]


def test_pre_ship_sync_names_its_conflict_fix_final_preship_with_no_scope(tmp_path):
    """The pre-ship sync (`run_final_stage()`'s own call, `round_num`
    omitted) has no round of its own -- `phase="final-preship"`, never a
    `final` scope, per the plan's own note: "it runs after the last round
    has finished and has no round of its own"."""
    work = _repo_with_conflicting_origin(tmp_path)
    seen_naming: list[tuple[str | None, str | None]] = []

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None,                  phase="main", name_scope=None, **_):
        seen_naming.append((phase, name_scope))
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve, label="sync-preship",
    )
    assert seen_naming == [("final-preship", None)]


def test_parse_conflict_kind_mechanical():
    assert final_phase.parse_conflict_kind("did stuff\nCONFLICT_KIND: mechanical\n") == "mechanical"


def test_parse_conflict_kind_substantive():
    assert final_phase.parse_conflict_kind("did stuff\nCONFLICT_KIND: substantive\n") == "substantive"


def test_parse_conflict_kind_is_case_insensitive():
    assert final_phase.parse_conflict_kind("CONFLICT_KIND: Mechanical\n") == "mechanical"


def test_parse_conflict_kind_defaults_to_substantive_when_missing():
    """Fail-safe default -- an unanswerable question about whether a
    conflict resolution was semantic must never silently skip re-review,
    the same "never narrow on missing evidence" rule `_safe_recheck_route()`
    already follows."""
    assert final_phase.parse_conflict_kind("no marker here at all\n") == "substantive"


def test_sync_cycle_captures_a_mechanical_self_report(tmp_path):
    work = _repo_with_conflicting_origin(tmp_path)
    budget = FixBudget()
    raw = tmp_path / "raw.txt"
    raw.write_text("resolved via import reorder\nCONFLICT_KIND: mechanical\n")

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=raw)

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "ok" and changed is True
    assert substantive is False


def test_sync_cycle_captures_a_substantive_self_report(tmp_path):
    work = _repo_with_conflicting_origin(tmp_path)
    budget = FixBudget()
    raw = tmp_path / "raw.txt"
    raw.write_text("combined both sides' logic\nCONFLICT_KIND: substantive\n")

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=raw)

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "ok" and changed is True
    assert substantive is True


def test_sync_cycle_resolves_ci_fast_from_repo_workdir_not_the_worktree(tmp_path, monkeypatch):
    """`ci: fast:` is a repo-wide operator setting -- `.reasona/
    reasona.yml` inside this unit's own worktree (`workdir` here) is only
    a synced COPY of the top-level repo's (`worktree._sync_reasona_
    config()`), not the source of truth. `repo_workdir`, when given, must
    be what actually gets read."""
    work = _repo_with_conflicting_origin(tmp_path)
    repo = tmp_path / "top-level-repo"
    repo.mkdir()

    seen = {}

    def _fake_load_project(workdir):
        seen["workdir"] = workdir
        return {}

    monkeypatch.setattr(final_phase.config_file, "load_project", _fake_load_project)
    monkeypatch.setattr(final_phase.ci_gate, "run_fast", lambda *a, **kw: ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""))

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    budget = FixBudget()
    final_phase.run_sync_cycle(
        workdir=work, repo_workdir=repo, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert seen["workdir"] == repo


def test_sync_cycle_reports_its_ci_check_via_console(tmp_path, monkeypatch):
    """`ci_gate.run_fast()` after a conflict resolution is a plain blocking
    subprocess call with no dispatch log of its own -- same invisible-block
    class as §3.70's ship_gate fix."""
    from reasona import console

    work = _repo_with_conflicting_origin(tmp_path)
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    monkeypatch.setattr(final_phase.config_file, "load_project", lambda _w: {"ci": {"fast": "FAST"}})
    monkeypatch.setattr(final_phase.ci_gate, "classify_change", lambda workdir, base: "source")
    monkeypatch.setattr(final_phase.ci_gate, "run_fast", lambda *a, **kw: ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""))

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve,
    )
    msgs = [m for _, m in reports]
    assert any("CI check on the merge commit" in m for m in msgs)


def _merge_commit_ci_commands(
    tmp_path, monkeypatch, change_kind: str, *, checks: str = "all", scope=None,
) -> tuple[list[str], list[str]]:
    """Commands the sync CI ran after one conflict resolution, and the
    console reports, with the unit's diff classified as `change_kind`."""
    from reasona import console

    work = _repo_with_conflicting_origin(tmp_path)
    ran: list[str] = []
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    monkeypatch.setattr(
        final_phase.config_file, "load_project",
        lambda _w: {"ci": {"fast": "FAST", "doc": "DOC", "checks": checks}},
    )
    monkeypatch.setattr(final_phase.ci_gate, "classify_change", lambda workdir, base: change_kind)

    def _fake_run_fast(workdir, command, **kw):
        if command:  # `run_fast()` runs nothing for an unset command
            ran.append(command)
        return ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")

    monkeypatch.setattr(final_phase.ci_gate, "run_fast", _fake_run_fast)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    scope_kw = {"ci_scope": scope} if scope is not None else {}
    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve, **scope_kw,
    )
    return ran, reports


def test_sync_ci_runs_ci_doc_on_the_merge_commit_of_a_markdown_only_unit(tmp_path, monkeypatch):
    """A unit that changed only markdown has no source of its own to meet
    the base's code, so the merge commit gets the same check the unit's
    fixes do."""
    ran, reports = _merge_commit_ci_commands(tmp_path, monkeypatch, "doc")
    assert ran == ["DOC"]
    assert any("running doc CI check on the merge commit" in m for m in reports)


def test_sync_ci_still_runs_ci_fast_on_the_merge_commit_of_a_source_unit(tmp_path, monkeypatch):
    ran, _ = _merge_commit_ci_commands(tmp_path, monkeypatch, "source")
    assert ran == ["FAST"]


def test_ci_checks_pr_skips_the_pre_ship_sync_ci(tmp_path, monkeypatch):
    """The full check runs right after the pre-ship sync, on the same tree."""
    ran, reports = _merge_commit_ci_commands(
        tmp_path, monkeypatch, "source", checks="pr", scope=ci_gate.CiScope.BEFORE_PR,
    )
    assert ran == []
    assert any("skipped by ci.checks=pr" in m for m in reports)
    assert not any("running" in m for m in reports)


def test_sync_ci_reports_no_run_when_no_check_applies(tmp_path, monkeypatch):
    """A unit with neither source nor docs gets no check on its merge
    commit, so the console must not claim one ran."""
    ran, reports = _merge_commit_ci_commands(tmp_path, monkeypatch, "neither")
    assert ran == []
    assert not any("CI check on the merge commit" in m for m in reports)


def test_ci_checks_pr_keeps_a_final_round_sync_ci(tmp_path, monkeypatch):
    ran, _ = _merge_commit_ci_commands(
        tmp_path, monkeypatch, "source", checks="pr", scope=ci_gate.CiScope.FROM_PR,
    )
    assert ran == ["FAST"]


def test_ci_checks_gh_skips_a_final_round_sync_ci(tmp_path, monkeypatch):
    ran, _ = _merge_commit_ci_commands(
        tmp_path, monkeypatch, "source", checks="gh", scope=ci_gate.CiScope.FROM_PR,
    )
    assert ran == []


def test_sync_cycle_retries_the_fix_when_ci_fast_fails_after_resolution(tmp_path, monkeypatch):
    """N-B: a mechanical sync runs $CI_FAST, commits, then retries the
    merge. A conflict resolution that passes but leaves the branch
    CI-red must not be accepted as resolved -- and, unlike a normal dev
    fix cycle, must NOT be reverted (that would destroy the merge
    resolution itself). Simulate one CI failure followed by a pass."""
    work = _repo_with_conflicting_origin(tmp_path)
    calls = {"n": 0}

    def _fake_run_fast(workdir, command, *, pre_fix_head, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "boom")
        return ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")

    def _never_discard(*a, **kw):
        raise AssertionError("reverting here destroys the merge resolution itself")

    monkeypatch.setattr(final_phase.ci_gate, "run_fast", _fake_run_fast)
    monkeypatch.setattr(final_phase.ci_gate, "discard", _never_discard)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, suffix=(), **_):
        if suffix == ("sync", "conflict"):
            (workdir / "a.txt").write_text("resolved\n")
            _git(["add", "a.txt"], workdir)
            _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    budget = FixBudget()
    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "ok" and changed is True
    assert calls["n"] == 2  # first CI check failed, the retry passed
    assert len(dispatches) == 2  # the conflict fix, then the CI fix
    assert (work / "a.txt").read_text() == "resolved\n"


def test_sync_cycle_blocks_when_ci_fast_never_passes_after_resolution(tmp_path, monkeypatch):
    """Each run fails DIFFERENTLY, which is the shape that earns every
    round: a loop whose failures keep changing is converging. An unchanging
    one now stops earlier -- `ci_gate.is_repeat_failure()`, and the test
    below it."""
    work = _repo_with_conflicting_origin(tmp_path)
    runs = {"n": 0}

    def _differently_broken(*a, **kw):
        runs["n"] += 1
        return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, f"still broken, step {runs['n']}")

    monkeypatch.setattr(final_phase.ci_gate, "run_fast", _differently_broken)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, suffix=(), **_):
        if suffix == ("sync", "conflict"):
            (workdir / "a.txt").write_text("resolved\n")
            _git(["add", "a.txt"], workdir)
            _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    budget = FixBudget()
    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "blocked"
    assert "sync CI failed" in reason
    assert budget.sync_cycles == MAX_SYNC_CYCLES
    # The failure the unit blocks on, which no round was left to answer, is
    # kept whole and named in the reason.
    import re

    kept = re.search(r"\(full output: ([^)]+)\)", reason)
    assert kept and Path(kept.group(1)).read_text().startswith("still broken")
    # the resolution commit is untouched -- a CI-gate revert never ran
    assert (work / "a.txt").read_text() == "resolved\n"


def test_sync_cycle_stops_when_the_merge_ci_failure_never_changes(tmp_path, monkeypatch):
    """The repeat rule at the sync gate. A merge whose CI failure is
    byte-identical after a fix is not going to be fixed by the next one,
    and the sync budget is shared with everything after it."""
    work = _repo_with_conflicting_origin(tmp_path)
    monkeypatch.setattr(
        final_phase.ci_gate, "run_fast",
        lambda *a, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "the same failure every time"),
    )

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, suffix=(), **_):
        if suffix == ("sync", "conflict"):
            (workdir / "a.txt").write_text("resolved\n")
            _git(["add", "a.txt"], workdir)
            _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    budget = FixBudget()
    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "blocked"
    assert "unchanged by the last fix" in reason
    # One CI fix spent, not the whole sync allowance.
    assert budget.sync_cycles < MAX_SYNC_CYCLES


def test_sync_cycle_blocks_naming_the_host_when_the_host_keeps_failing_its_ci(tmp_path, monkeypatch):
    """A full disk fails the sync CI before and after its one rerun: no
    dev is asked to fix it, and the reason says the host is what failed."""
    work = _repo_with_conflicting_origin(tmp_path)
    host = "error: couldn't create a temp dir: No space left on device (os error 28)\n"
    monkeypatch.setattr(
        final_phase.ci_gate, "run_fast",
        lambda *a, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, host, output=host),
    )
    monkeypatch.setattr(final_phase.ci_fix, "wait_unless_stopped", lambda seconds: False)
    suffixes = []

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, suffix=(), **_):
        suffixes.append(suffix)
        if suffix == ("sync", "conflict"):
            (workdir / "a.txt").write_text("resolved\n")
            _git(["add", "a.txt"], workdir)
            _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    budget = FixBudget()
    status, reason, _dispatches, _changed, _substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_resolve,
    )
    assert status == "blocked"
    assert "No space left on device" in reason and "fix the host" in reason
    assert ("sync", "ci") not in suffixes


_LINES = "".join(f"line {n}\n" for n in range(1, 11))


def _repo_with_moved_origin(tmp_path, *, origin_edits: dict[str, str]):
    """A work repo whose branch changed `src/a.rs` line 1 and `notes.md`
    line 1, while `origin/main` moved on with `origin_edits` (path ->
    content). Every edit stays clear of the work branch's own lines, so the
    sync merges with no conflict."""
    seed, origin, work, other = (tmp_path / n for n in ("seed", "origin.git", "work", "other"))
    (seed / "src").mkdir(parents=True)
    for name in ("src/a.rs", "src/b.rs", "notes.md"):
        (seed / name).write_text(_LINES)
    _git(["init", "-q", "-b", "main"], seed)
    _git(["add", "-A"], seed)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], seed)
    _git(["clone", "-q", "--bare", str(seed), str(origin)], tmp_path)

    for clone in (work, other):
        _git(["clone", "-q", str(origin), str(clone)], tmp_path)
        _git(["-C", str(clone), "config", "user.email", "t@t"], tmp_path)
        _git(["-C", str(clone), "config", "user.name", "t"], tmp_path)

    for name in ("src/a.rs", "notes.md"):
        (work / name).write_text(_LINES.replace("line 1\n", "work 1\n"))
    _git(["-C", str(work), "commit", "-qam", "work change"], tmp_path)

    for name, content in origin_edits.items():
        (other / name).write_text(content)
    _git(["-C", str(other), "commit", "-qam", "origin change"], tmp_path)
    _git(["-C", str(other), "push", "-q", "origin", "main"], tmp_path)
    return work


_LAST_LINE_EDIT = _LINES.replace("line 10\n", "origin 10\n")


def _clean_sync(tmp_path, monkeypatch, origin_edits, ci_results, run_role_fn=None):
    """`run_sync_cycle()` over `_repo_with_moved_origin()`, with `ci.fast`
    answering `ci_results` in turn. Returns the call's result, the work
    repo and the commands CI ran."""
    work = _repo_with_moved_origin(tmp_path, origin_edits=origin_edits)
    ran: list[str] = []
    results = iter(ci_results)
    monkeypatch.setattr(final_phase.config_file, "load_project", lambda _w: {"ci": {"fast": "FAST"}})

    def _fake_run_fast(workdir, command, **kw):
        if command:
            ran.append(command)
        return next(results)

    monkeypatch.setattr(final_phase.ci_gate, "run_fast", _fake_run_fast)
    result = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        run_role_fn=run_role_fn or (lambda **kw: pytest.fail("must not dispatch dev")),
    )
    return result, work, ran


_CI_PASS = ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")


def test_a_clean_sync_into_a_source_file_the_unit_changed_runs_ci(tmp_path, monkeypatch):
    """Two units editing one source file may run at once. A merge with no
    conflict can still break the build -- one renames a name the other
    still calls -- and nothing else builds the merged tree before it
    ships."""
    (status, _, dispatches, changed, _), _, ran = _clean_sync(
        tmp_path, monkeypatch, {"src/a.rs": _LAST_LINE_EDIT}, [_CI_PASS],
    )
    assert status == "ok" and ran == ["FAST"]
    assert dispatches == [] and changed is False


def test_a_clean_sync_into_other_files_runs_no_ci(tmp_path, monkeypatch):
    (status, _, _, changed, _), _, ran = _clean_sync(
        tmp_path, monkeypatch, {"src/b.rs": _LAST_LINE_EDIT}, [],
    )
    assert status == "ok" and ran == [] and changed is False


def test_a_clean_sync_into_a_shared_doc_runs_no_ci(tmp_path, monkeypatch):
    """Units sharing only a doc always ran at once and synced with no
    check; that stays as it was."""
    (status, _, _, _, _), _, ran = _clean_sync(
        tmp_path, monkeypatch, {"notes.md": _LAST_LINE_EDIT}, [],
    )
    assert status == "ok" and ran == []


def test_a_clean_sync_whose_ci_fails_is_fixed_and_marked_changed(tmp_path, monkeypatch):
    """The fix is new code on top of what final_audit read, so `changed`
    asks the caller to audit again."""
    def _fix(*, workdir, role, cycle, **_):
        (workdir / "src" / "b.rs").write_text("fixed\n")
        _git(["commit", "-qam", "fix"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    (status, _, dispatches, changed, _), work, ran = _clean_sync(
        tmp_path, monkeypatch, {"src/a.rs": _LAST_LINE_EDIT},
        [ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "boom"), _CI_PASS], run_role_fn=_fix,
    )
    assert status == "ok" and ran == ["FAST", "FAST"]
    assert len(dispatches) == 1 and changed is True
    assert (work / "src" / "b.rs").read_text() == "fixed\n"


def test_a_clean_sync_whose_ci_never_passes_blocks(tmp_path, monkeypatch):
    runs = iter(range(100))
    failures = [ci_gate.CiRun(ci_gate.CiOutcome.FAIL, f"broken {next(runs)}") for _ in range(MAX_SYNC_CYCLES + 1)]
    (status, reason, _, _, _), _, _ = _clean_sync(
        tmp_path, monkeypatch, {"src/a.rs": _LAST_LINE_EDIT}, failures,
        run_role_fn=lambda *, role, cycle, **_: RoleRunResult(
            role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        ),
    )
    assert status == "blocked" and "sync CI failed" in reason


def test_sync_cycle_gives_up_after_its_budget_is_exhausted(tmp_path):
    work = _repo_with_conflicting_origin(tmp_path)
    budget = FixBudget()

    def _never_resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    status, reason, dispatches, changed, substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, run_role_fn=_never_resolve,
    )
    assert status == "blocked"
    assert budget.sync_cycles == MAX_SYNC_CYCLES
    assert len(dispatches) == MAX_SYNC_CYCLES
    # never left mid-merge -- the last cleanup abort must have run
    code = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=work, capture_output=True,
    ).returncode
    assert code != 0


def _repo_with_origin(tmp_path):
    """A `work` repo freshly cloned from a bare `origin` -- the minimal
    fixture for `is_up_to_date()`'s own fetch behavior, distinct from
    `_repo_with_conflicting_origin` which pre-diverges the two on purpose."""
    seed, origin, work = (tmp_path / n for n in ("seed", "origin.git", "work"))
    seed.mkdir()
    _git(["init", "-q", "-b", "main"], seed)
    (seed / "a.txt").write_text("base\n")
    _git(["add", "-A"], seed)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], seed)
    _git(["clone", "-q", "--bare", str(seed), str(origin)], tmp_path)
    _git(["clone", "-q", str(origin), str(work)], tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], tmp_path)
    return origin, work


def test_up_to_date_against_a_real_repo(tmp_path):
    _origin, work = _repo_with_origin(tmp_path)
    ok, reason = is_up_to_date(work, base="origin/main")
    assert ok is True and "contains base" in reason


def test_up_to_date_reports_a_missing_base_as_a_comparison_failure(tmp_path):
    _origin, work = _repo_with_origin(tmp_path)
    ok, reason = is_up_to_date(work, base="origin/nonexistent")
    assert ok is False and "could not compare" in reason


def test_up_to_date_fetches_base_before_comparing(tmp_path):
    """The bug this closes: `is_up_to_date()` used to compare HEAD against
    whatever the local `origin/main` ref last pointed to, never fetching
    it itself -- in `run_final_stage()`'s real call site that ref is
    however stale `final_audit`/`ship_gate`'s own several-minute runtime
    left it. A commit landed on the real remote during that window used
    to go undetected and get silently squash-merged over. Pushed from a
    THIRD clone so `work` can only see it via this call's own fetch."""
    origin, work = _repo_with_origin(tmp_path)

    other = tmp_path / "other"
    _git(["clone", "-q", str(origin), str(other)], tmp_path)
    _git(["-C", str(other), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(other), "config", "user.name", "t"], tmp_path)
    (other / "a.txt").write_text("from other\n")
    _git(["-C", str(other), "commit", "-qam", "other change"], tmp_path)
    _git(["-C", str(other), "push", "-q", "origin", "main"], tmp_path)

    ok, reason = is_up_to_date(work, base="origin/main")
    assert ok is False and "behind" in reason


def test_sync_reports_a_missing_remote_rather_than_pretending(tmp_path):
    repo = _repo(tmp_path)
    ok, reason = sync_main(repo, base="origin/main")
    assert ok is False and "fetch" in reason


def test_sync_head_to_remote_fast_forwards_to_a_head_pushed_elsewhere(tmp_path):
    """The bug this closes: a squash-merge rejected because the PR's real
    head moved past this worktree's own HEAD used to re-enter the round
    loop without ever updating that HEAD, so every gate re-ran against the
    same stale content and the push gate hit the identical mismatch again
    next round (docs/plans/07-contract-gate.md PR 3, MEDIUM). Pushed from a
    THIRD clone so `work` can only see it via this call's own fetch."""
    origin, work = _repo_with_origin(tmp_path)
    other = tmp_path / "other"
    _git(["clone", "-q", str(origin), str(other)], tmp_path)
    _git(["-C", str(other), "config", "user.email", "t@t"], tmp_path)
    _git(["-C", str(other), "config", "user.name", "t"], tmp_path)
    (other / "a.txt").write_text("from other\n")
    _git(["-C", str(other), "commit", "-qam", "moved ahead"], tmp_path)
    _git(["-C", str(other), "push", "-q", "origin", "main"], tmp_path)
    remote_sha = _rev_parse_head(other)

    ok, reason = sync_head_to_remote(work)
    assert ok is True
    assert _rev_parse_head(work) == remote_sha


def test_sync_head_to_remote_reports_a_missing_remote_rather_than_pretending(tmp_path):
    repo = _repo(tmp_path)
    ok, reason = sync_head_to_remote(repo)
    assert ok is False and "fetch" in reason


def test_squash_falls_back_to_the_deterministic_title():
    """A derived title the guard rejects must not end the unit -- the
    constructed one is always valid, so one deterministic retry closes it."""
    from reasona.final_phase import build_squash_message
    msg, reason = build_squash_message(
        unit_type="nonsense-type", title="x", body_lines=["매트릭스로 갱신"],
        fallback=("deps", "rayon 워크스페이스 의존성을 추가"),
    )
    assert msg is not None, reason
    assert msg.title == "deps: rayon 워크스페이스 의존성을 추가"


def test_squash_still_blocks_when_the_fallback_also_fails():
    from reasona.final_phase import build_squash_message
    msg, reason = build_squash_message(
        unit_type="nonsense-type", title="x", body_lines=[],
        fallback=("also-nonsense", "y"),
    )
    assert msg is None
    assert "rejected by its own guard" in reason


def test_every_manifest_type_survives_to_a_squash_message():
    """The set gh_pr accepts and the set squash.guard accepts must be one set --
    `deps`/`revert`/`style` were in the first and not the second, which
    dead-ended those units at the last step."""
    from reasona.final_phase import build_squash_message
    from reasona.gh_pr import _CC_TYPES
    for t in sorted(_CC_TYPES):
        msg, reason = build_squash_message(unit_type=t, title="do the thing", body_lines=[])
        assert msg is not None, f"{t}: {reason}"

def test_squash_fallback_adopted_when_primary_title_exceeds_limit():
    """Derived title >100 columns must fail T3 first, then the deterministic
    fallback (gh_pr.build_pr_title truncated at a word boundary) is adopted
    and returned with width <=100. Covers the fallback-not-wired regression."""
    from reasona.final_phase import build_squash_message
    from reasona import gh_pr, squash
    # Primary title: an oversized subject that bypasses gh_pr truncation.
    overlong_subject = "word " * 30  # ~150 columns with prefix
    primary_title = f"feat: {overlong_subject.strip()}"
    assert squash.display_width(primary_title) > squash._TITLE_WIDTH_LIMIT
    # Fallback is the deterministic truncated title split into (type, subject).
    fallback_title = gh_pr.build_pr_title("feat", overlong_subject.strip())
    assert squash.display_width(fallback_title) <= squash._TITLE_WIDTH_LIMIT
    ft, _, fs = fallback_title.partition(":")
    fallback = (ft.strip(), fs.strip())
    msg, reason = build_squash_message(
        unit_type="feat", title=overlong_subject.strip(), body_lines=["- ok"],
        fallback=fallback,
    )
    assert msg is not None, reason
    assert squash.display_width(msg.title) <= squash._TITLE_WIDTH_LIMIT
    assert msg.title == fallback_title
    # CJK variant: same fallback adoption with wide glyphs.
    cjk_overlong = "한 " * 60  # each "한" = 2 cols
    cjk_fallback_title = gh_pr.build_pr_title("feat", cjk_overlong.strip())
    assert squash.display_width(cjk_fallback_title) <= squash._TITLE_WIDTH_LIMIT
    cft, _, cfs = cjk_fallback_title.partition(":")
    cjk_fallback = (cft.strip(), cfs.strip())
    cjk_msg, cjk_reason = build_squash_message(
        unit_type="feat", title=cjk_overlong.strip(), body_lines=["- ok"],
        fallback=cjk_fallback,
    )
    assert cjk_msg is not None, cjk_reason
    assert squash.display_width(cjk_msg.title) <= squash._TITLE_WIDTH_LIMIT
    assert cjk_msg.title == cjk_fallback_title


def test_the_audit_fix_loop_uses_ci_doc_for_a_markdown_only_change(tmp_path, monkeypatch, rust_dev_prompts):
    """§3.40 named three CI-gate dispatch points and this stage was the one
    it missed. Without `ci_doc_command`/`base`, `_run_dev_fix()` classifies
    against a `None` base, resolves to "source", and always picks
    `ci.fast` -- a markdown-only unit's LAST fix running the source build
    command its earlier fixes were spared."""
    (tmp_path / ".reasona").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  fast: exit 1\n  doc: exit 0\n")
    monkeypatch.setattr(
        final_phase.ci_gate, "classify_change", lambda workdir, base: "doc",
    )
    ran: list[str | None] = []
    monkeypatch.setattr(
        final_phase.ci_gate, "run_fast",
        lambda workdir, command, **kw: (ran.append(command), ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""))[1],
    )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = MUST_FIX_TEXT if _fn.calls == 0 else PASS_TEXT
        _fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    _fn.calls = 0
    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed
    assert ran == ["exit 0"]  # ci.doc, never ci.fast


def _audit_fix_ci_commands(tmp_path, monkeypatch, checks: str) -> list[str | None]:
    (tmp_path / ".reasona").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(f"ci:\n  fast: exit 0\n  checks: {checks}\n")
    monkeypatch.setattr(final_phase.ci_gate, "classify_change", lambda workdir, base: "source")
    ran: list[str | None] = []
    monkeypatch.setattr(
        final_phase.ci_gate, "run_fast",
        lambda workdir, command, **kw: (ran.append(command), ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""))[1],
    )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = MUST_FIX_TEXT if _fn.calls == 0 else PASS_TEXT
        _fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    _fn.calls = 0
    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed
    return ran


def test_ci_checks_pr_keeps_the_audit_fix_ci(tmp_path, monkeypatch, rust_dev_prompts):
    assert _audit_fix_ci_commands(tmp_path, monkeypatch, "pr") == ["exit 0"]


def test_ci_checks_gh_skips_the_audit_fix_ci(tmp_path, monkeypatch, rust_dev_prompts):
    assert _audit_fix_ci_commands(tmp_path, monkeypatch, "gh") == []


def test_the_audit_fix_loop_passes_the_base_it_was_given(tmp_path, monkeypatch, rust_dev_prompts):
    """The classification is only as good as the ref it diffs against, and
    `run_final_phase()` is the only caller that knows which one this unit's
    worktree was cut from."""
    seen = {}
    monkeypatch.setattr(
        final_phase.ci_gate, "classify_change",
        lambda workdir, base: (seen.__setitem__("base", base), "neither")[1],
    )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = MUST_FIX_TEXT if _fn.calls == 0 else PASS_TEXT
        _fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    _fn.calls = 0
    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), base="origin/release",
        run_role_fn=_fn,
    )
    assert seen["base"] == "origin/release"


# --- create_pr: a gh error that did or did not create the PR ---------------

class _GhCreate:
    """Scripted `_run`: `gh pr create` answers from `creates` in order, and
    `gh pr view` finds a PR once `exists_after` creates have been tried."""

    def __init__(self, creates, *, exists_after=None):
        self.creates = list(creates)
        self.exists_after = exists_after
        self.calls = []

    def tried(self):
        return sum(1 for c in self.calls if c[:3] == ["gh", "pr", "create"])

    def __call__(self, cmd, workdir, timeout=None, **_):
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            found = self.exists_after is not None and self.tried() >= self.exists_after
            return (0, "https://gh/pr/9\n", "") if found else (1, "", "no pull requests found")
        if cmd[:3] == ["gh", "pr", "create"]:
            return self.creates.pop(0)
        return 0, "", ""


_HTTP_502 = (1, "", "HTTP 502: Bad Gateway (https://api.github.com/graphql)")


def _create(tmp_path, monkeypatch, gh):
    monkeypatch.setattr(final_phase, "_run", gh)
    monkeypatch.setattr(final_phase.time, "sleep", lambda s: None)
    return final_phase.create_pr(tmp_path, title="t", body="b", head="issue/1-x", base="main")


def test_a_pr_gh_created_before_failing_is_taken_not_blocked(tmp_path, monkeypatch):
    """target-repo plan 57: `gh pr create` answered 502 after
    GitHub had created the PR. The unit blocked, every later PR was
    skipped, and only the next run found the PR."""
    gh = _GhCreate([_HTTP_502], exists_after=1)

    url, _ = _create(tmp_path, monkeypatch, gh)

    assert url == "https://gh/pr/9"
    assert gh.tried() == 1  # a second create would only fail on the duplicate
    assert ["gh", "pr", "view", "issue/1-x", "--json", "url", "--jq", ".url"] in gh.calls


def test_a_failed_pr_create_is_tried_again(tmp_path, monkeypatch):
    gh = _GhCreate([_HTTP_502, (0, "https://gh/pr/10\n", "")])

    url, reason = _create(tmp_path, monkeypatch, gh)

    assert url == "https://gh/pr/10"
    assert reason == "PR created"


def test_a_pr_create_that_keeps_failing_still_fails(tmp_path, monkeypatch):
    gh = _GhCreate([_HTTP_502] * final_phase._PR_CREATE_ATTEMPTS)

    url, reason = _create(tmp_path, monkeypatch, gh)

    assert url is None
    assert "gh pr create failed" in reason and "502" in reason
    assert gh.tried() == final_phase._PR_CREATE_ATTEMPTS


# --- create_pr: a reused PR carries local HEAD -------------------------------

def _pr_branch(tmp_path, *, ahead: int):
    """A unit worktree on `issue/1-x`, pushed to a bare `origin`, then
    `ahead` commits further locally -- a re-run whose sync and fixes made
    commits the PR has not seen."""
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", str(origin)], tmp_path)
    work = tmp_path / "work"
    _git(["init", "-q", "-b", "issue/1-x", str(work)], tmp_path)
    _git(["remote", "add", "origin", str(origin)], work)
    for i in range(ahead + 1):
        (work / "a.txt").write_text(f"v{i}\n")
        _git(["add", "-A"], work)
        _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", f"c{i}"], work)
        if i == 0:
            _git(["push", "-q", "origin", "HEAD"], work)
    return work, origin


def _gh_finds_pr(monkeypatch, *, open_pr: bool):
    """`gh pr view` answers from a fake; every git call runs for real."""
    calls = []
    real_run = final_phase._run

    def _run(cmd, workdir, **kw):
        calls.append(cmd)
        if cmd[0] == "gh":
            return (0, "https://gh/pr/9\n", "") if open_pr else (1, "", "no pull requests found")
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _run)
    return calls


def _origin_head(origin) -> str:
    return _rev_parse(origin, "refs/heads/issue/1-x")


@pytest.mark.parametrize("open_pr, known", [(True, None), (False, "https://gh/pr/9")])
def test_a_reused_pr_is_given_the_local_commits_it_lacks(tmp_path, monkeypatch, open_pr, known):
    """A re-run's gh-review read CI two days old: the reused PR's head never
    got the five commits the run's sync, review and scan had made."""
    work, origin = _pr_branch(tmp_path, ahead=2)
    _gh_finds_pr(monkeypatch, open_pr=open_pr)

    url, reason = final_phase.create_pr(work, title="t", body="b", head="issue/1-x", base="main", known_pr_url=known)

    assert url == "https://gh/pr/9"
    assert _origin_head(origin) == _rev_parse_head(work)
    assert "pushed" in reason


def test_a_reused_pr_already_at_local_head_is_not_pushed(tmp_path, monkeypatch):
    work, origin = _pr_branch(tmp_path, ahead=0)
    calls = _gh_finds_pr(monkeypatch, open_pr=True)

    url, reason = final_phase.create_pr(work, title="t", body="b", head="issue/1-x", base="main")

    assert url == "https://gh/pr/9"
    assert reason == "reused existing PR"
    assert not [c for c in calls if c[:2] == ["git", "push"]]


def test_a_reused_pr_whose_branch_moved_elsewhere_is_not_forced(tmp_path, monkeypatch):
    """A `--restart` re-cut leaves local HEAD off origin's line: the push is
    refused, and nothing is forced over what the PR holds."""
    work, origin = _pr_branch(tmp_path, ahead=1)
    # origin: c0 -> remote (another checkout); local: c0 -> c1.
    side = tmp_path / "side"
    subprocess.run(["git", "clone", "-q", "-b", "issue/1-x", str(origin), str(side)], check=True)
    (side / "a.txt").write_text("remote\n")
    _git(["add", "-A"], side)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "remote"], side)
    _git(["push", "-q", "origin", "HEAD"], side)
    before = _origin_head(origin)
    _gh_finds_pr(monkeypatch, open_pr=True)

    url, reason = final_phase.create_pr(work, title="t", body="b", head="issue/1-x", base="main")

    assert url is None
    assert "git push failed" in reason and "https://gh/pr/9" in reason
    assert _origin_head(origin) == before


# --- fast_forward_base: the operator's own checkout ------------------------

def _origin_repo(tmp_path):
    """A clone with `origin` one commit ahead of the local checkout."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(["init", "-q", "-b", "main"], origin)
    (origin / "a.txt").write_text("v1\n")
    _git(["add", "-A"], origin)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], origin)

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)

    (origin / "a.txt").write_text("v2\n")
    _git(["add", "-A"], origin)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ahead"], origin)
    return clone


def test_fast_forward_base_advances_a_clean_checked_out_base(tmp_path):
    clone = _origin_repo(tmp_path)
    before = _rev_parse_head(clone)

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok, detail
    assert _rev_parse_head(clone) != before
    assert (clone / "a.txt").read_text() == "v2\n"


def test_fast_forward_base_refuses_a_dirty_checked_out_base(tmp_path):
    """The operator's uncommitted work must not silently end up sitting on
    a base it was never written against."""
    clone = _origin_repo(tmp_path)
    (clone / "a.txt").write_text("my work in progress\n")
    before = _rev_parse_head(clone)

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok is False
    assert "uncommitted" in detail
    assert _rev_parse_head(clone) == before
    assert (clone / "a.txt").read_text() == "my work in progress\n"


def test_fast_forward_base_moves_the_ref_alone_when_base_is_not_checked_out(tmp_path):
    """Off the base branch there is no working tree to move, so a dirty
    repo is irrelevant -- the ref updates and nothing else does."""
    clone = _origin_repo(tmp_path)
    _git(["checkout", "-q", "-b", "side"], clone)
    (clone / "scratch.txt").write_text("untracked\n")
    before_main = _rev_parse(clone, "main")

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok, detail
    assert "ref only" in detail
    assert _rev_parse(clone, "main") != before_main
    assert _rev_parse_head(clone) == _rev_parse(clone, "side")  # still on side


def test_fast_forward_base_refuses_a_diverged_local_base(tmp_path):
    """A local base carrying its own unpushed commits is the operator's
    state to resolve; `--ff-only` never overwrites it."""
    clone = _origin_repo(tmp_path)
    (clone / "mine.txt").write_text("local only\n")
    _git(["add", "-A"], clone)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "mine"], clone)
    before = _rev_parse_head(clone)

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok is False
    assert _rev_parse_head(clone) == before


def _origin_adds_plan(tmp_path):
    """`_origin_repo()` with `origin` also adding `plan.md`."""
    clone = _origin_repo(tmp_path)
    origin = tmp_path / "origin"
    (origin / "plan.md").write_text("converged\n")
    _git(["add", "-A"], origin)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ship plan"], origin)
    return clone


def test_fast_forward_base_takes_dirty_files_that_already_match_the_base(tmp_path):
    """The 57-dev report: refine-plan leaves its converged plan in the
    operator's checkout, ship-plan merges those same bytes (and delivers
    them there itself), and the fast-forward was refused over a working
    tree that differed from the base in nothing."""
    clone = _origin_adds_plan(tmp_path)
    (clone / "a.txt").write_text("v2\n")         # tracked, edited to the base's bytes
    (clone / "plan.md").write_text("converged\n")  # untracked, the base's bytes

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok, detail
    assert _rev_parse_head(clone) == _rev_parse(clone, "origin/main")
    status = subprocess.run(["git", "status", "--porcelain"], cwd=clone, capture_output=True, text=True, check=True)
    assert status.stdout == ""


def test_fast_forward_base_keeps_untracked_files_the_base_does_not_touch(tmp_path):
    """Plan 09's run: two draft plans sat untracked in the operator's
    checkout, every unit's fast-forward was skipped over them, and the
    next run-plan refused to start because the checkout's plan no longer
    matched `origin`. A fast-forward never touches a path the incoming
    commits do not, so such a file is not in its way."""
    clone = _origin_adds_plan(tmp_path)
    (clone / "notes.txt").write_text("mine\n")  # not in the base at all

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok, detail
    assert _rev_parse_head(clone) == _rev_parse(clone, "origin/main")
    assert (clone / "notes.txt").read_text() == "mine\n"


def test_fast_forward_base_refuses_an_untracked_file_the_base_would_overwrite(tmp_path):
    clone = _origin_adds_plan(tmp_path)
    (clone / "plan.md").write_text("my own draft\n")  # the base adds plan.md with other bytes
    before = _rev_parse_head(clone)

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok is False
    assert "uncommitted" in detail
    assert _rev_parse_head(clone) == before
    assert (clone / "plan.md").read_text() == "my own draft\n"


def test_fast_forward_base_still_refuses_a_tracked_edit_beside_an_untracked_file(tmp_path):
    clone = _origin_adds_plan(tmp_path)
    (clone / "a.txt").write_text("my work in progress\n")
    (clone / "notes.txt").write_text("mine\n")
    before = _rev_parse_head(clone)

    ok, detail = final_phase.fast_forward_base(clone)

    assert ok is False
    assert _rev_parse_head(clone) == before


def _audit_with_one_fix(tmp_path, monkeypatch, *, ci_unfinished):
    """`run_final_audit()` over an audit that reports a MUST_FIX once and is
    clean after it, with a fix whose gate ended `ci_unfinished`. Returns its
    result, how many audits ran, and what the fix was called with."""
    _init_repo(tmp_path)
    audits: list[int] = []
    fix_kw: dict = {}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audits.append(cycle)
        text = MUST_FIX_TEXT if len(audits) == 1 else "VERDICT: PASS\n"
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        fix_kw.update(kw)
        fix = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                            raw_output_path=Path("/dev/null"))
        fix.ci_unfinished = ci_unfinished
        return fix

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_dev_fix)
    result = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    return result, audits, fix_kw


def test_an_audit_fix_whose_ci_never_finished_blocks_the_unit(tmp_path, rust_dev_prompts, monkeypatch):
    """Nothing local runs between a final-audit fix and the merge: the full
    check ran before the PR opened. A fix kept without a finished check is
    not handed to another audit that could pass it."""
    (passed, reason, dispatches), audits, fix_kw = _audit_with_one_fix(
        tmp_path, monkeypatch, ci_unfinished="did not finish: timed out after 900s",
    )

    assert passed is False
    assert "did not finish: timed out after 900s" in reason
    assert len(audits) == 1
    assert [d.role for d in dispatches][-1] == "backend"
    assert fix_kw["on_unfinished"] is ci_gate.OnUnfinished.RERUN


def test_an_audit_fix_whose_ci_finished_goes_on_to_the_next_audit(tmp_path, rust_dev_prompts, monkeypatch):
    (passed, _reason, _dispatches), audits, _ = _audit_with_one_fix(tmp_path, monkeypatch, ci_unfinished=None)

    assert passed is True
    assert len(audits) == 2


def _ship_cycle_with_one_fix(tmp_path, monkeypatch, *, ci_unfinished):
    """`run_ship_cycle()` over a gate that fails once and passes after it,
    with a ship fix whose CI ended `ci_unfinished`. Returns the decision, how
    many times the gate was asked, and what the fix's CI was called with."""
    asked = {"n": 0}
    gate_kw: dict = {}

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        asked["n"] += 1
        return _ship_fn(passed=asked["n"] > 1, reason="AC-1 failed")(workdir, stage_name, cycle_verdict=cycle_verdict)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    def _fake_gate_fix(result, **kw):
        gate_kw.update(kw)
        result.ci_unfinished = ci_unfinished

    monkeypatch.setattr(final_phase, "_gate_fix", _fake_gate_fix)
    decision, _changed, dispatches = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_fn,
    )
    return decision, asked["n"], gate_kw, dispatches


def test_a_ship_fix_whose_ci_never_finished_blocks_the_unit(tmp_path, monkeypatch):
    """The acceptance re-check runs only the criteria that failed, so it
    would pass a ship fix whose build nobody finished checking."""
    decision, asked, gate_kw, dispatches = _ship_cycle_with_one_fix(
        tmp_path, monkeypatch, ci_unfinished="did not finish: timed out after 900s",
    )

    assert decision.passed is False
    assert "did not finish: timed out after 900s" in decision.reason
    assert asked == 1
    assert len(dispatches) == 1
    assert gate_kw["on_unfinished"] is ci_gate.OnUnfinished.RERUN


def test_a_ship_fix_whose_ci_finished_is_checked_against_the_gate_again(tmp_path, monkeypatch):
    decision, asked, _, _ = _ship_cycle_with_one_fix(tmp_path, monkeypatch, ci_unfinished=None)

    assert decision.passed is True
    assert asked == 2


def test_the_retry_after_a_discard_carries_the_ci_output_that_caused_it(tmp_path, rust_dev_prompts, monkeypatch):
    """A discarded fix used to end the unit on a question dev was never
    asked: the CI output that provoked the revert went into an operator
    note and never into a prompt, so a re-dispatch would repeat the same
    mistake blind. The retry `cycle_gate.evaluate()` now grants is only
    worth dispatching if it can say which check failed."""
    _init_repo(tmp_path)
    prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "compliance":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                                 raw_output_path=Path("/dev/null"))
        prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    # Every fix dispatch commits nothing and reports a discarded commit --
    # the exact shape a CI-gate revert leaves behind.
    def _fake_dev_fix(**kw):
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.ci_discarded = "c44a7a4820fbd6db824ceb298b5e46328a64526e"
        result.ci_discard_tail = "E   assert widget_count == 3\nFAILED tests/test_widget.py"
        prompts.append(kw.get("addendum") or "")
        return result

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_dev_fix)
    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    carried = [p for p in prompts if "FAILED tests/test_widget.py" in p]
    assert carried, "the retry after a discard carried no CI output"
    assert "reverted away" in carried[0]


def test_a_discarded_code_fix_still_gets_its_retry_when_the_same_dispatch_lands_a_description_fix(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """One dispatch can correct the PR's own description AND make a code
    commit the CI gate then discards. `meta_moved` used to force
    `last_fix_landed` `True` regardless of the code commit's fate, so the
    surviving code finding's `unchanged_since_last_fix` read `False` next
    cycle and skipped `cycle_gate.evaluate()`'s discard-retry branch
    entirely -- the finding went straight to recurrence/escalation instead
    of the one bounded retry a discard earns. `last_meta_landed` now
    carries the metadata evidence to `evaluate()` separately, so the
    discard retry still fires for the surviving code finding."""
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)

    meta = {"pair": ("old title", "old body")}
    monkeypatch.setattr(final_phase, "pr_meta", lambda w: meta["pair"])
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: "https://gh/pr/1")

    def _repair_pr(workdir, *, pr_url, title, body, issue_num, **kw):
        meta["pair"] = (title, body)
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)
    block = _description_fix_block(tmp_path)
    prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        # Cycle 1 reports both findings; the description half is fixed by
        # it, so cycle 2 onward reports only the surviving code finding --
        # a reviewer does not keep flagging a description it can now read
        # as correct.
        text = MIXED_MUST_FIX_TEXT if cycle == 1 else MUST_FIX_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=block)
        result.ci_discarded = "c44a7a4820fbd6db824ceb298b5e46328a64526e"
        result.ci_discard_tail = "E   assert widget_count == 3\nFAILED tests/test_widget.py"
        prompts.append(kw.get("addendum") or "")
        return result

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_dev_fix)
    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    # The description half landed (the PR's title/body moved), and the
    # discard retry still reached a second dispatch carrying the CI output
    # for the surviving code finding -- neither surface's outcome erased
    # the other's.
    assert meta["pair"] == ("fix: corrected title", _clean_pr_body(1).strip())
    carried = [p for p in prompts if "FAILED tests/test_widget.py" in p]
    assert carried, "the discard retry never reached a fix prompt"
    assert passed is False
    assert "repeat the same discard" in reason


def test_a_final_audit_fixs_discard_log_is_recorded(tmp_path, rust_dev_prompts, monkeypatch):
    """`cycles.jsonl` is where a forensic read starts. The review and scan
    fixes recorded where their discarded CI output was kept; the final
    audit's fix recorded nothing, so its discard log could only be found by
    listing the run directory."""
    import json

    from reasona import cycles_log

    _init_repo(tmp_path)

    def _fn(*, role, cycle, **_):
        text = MUST_FIX_TEXT if role == "compliance" else ""
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.ci_discarded = "c44a7a4820fbd6db824ceb298b5e46328a64526e"
        result.ci_discard_tail = "FAILED tests/test_widget.py"
        result.ci_discard_log = str(tmp_path / "r" / "ci-discard-c44a7a4820fb.log")
        return result

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_dev_fix)
    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    rows = [json.loads(line) for line in cycles_log.cycles_path(tmp_path).read_text().splitlines()]
    fixes = [r for r in rows if r.get("role") == "backend"]
    assert fixes and all(r["ci_discard_log"] == str(tmp_path / "r" / "ci-discard-c44a7a4820fb.log") for r in fixes)


def test_a_discard_retry_is_granted_once_not_every_cycle(tmp_path, rust_dev_prompts, monkeypatch):
    """The bound. Each cycle re-reports the same discard, so without a
    spent-flag the audit would hand out an informed retry forever and
    never reach the block that ends the unit."""
    _init_repo(tmp_path)
    addenda: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.ci_discarded = "c44a7a4820fbd6db824ceb298b5e46328a64526e"
        result.ci_discard_tail = "boom"
        addenda.append(kw.get("addendum") or "")
        return result

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_dev_fix)
    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )
    assert passed is False
    assert "repeat the same discard" in reason
    assert len([a for a in addenda if a]) == 1


def test_a_required_check_still_reporting_classifies_as_a_race():
    """Measured on target-repo PR #1522: every stage passed, the
    pre-merge push landed, and `gh pr merge` was refused with

        GraphQL: Repository rule violations found
        Required status check "changes" is expected.

    The check was SUCCESS minutes later -- the push had created a new
    commit and the merge ran before its required check reported. That is
    the exact race this classifier's own comment names ("a required check
    still finishing its propagation when `gh pr merge` is called"), yet no
    marker matched it, so the unit went terminal and two dependents stalled
    behind it."""
    assert final_phase.is_merge_race_failure(
        'GraphQL: Repository rule violations found\nRequired status check "changes" is expected.'
    )


def test_a_permanent_rule_violation_still_blocks_immediately():
    """Negative case, and the reason the marker is the specific phrase
    rather than `rule violations found`. A ruleset can refuse a merge for
    a condition no amount of waiting changes; classifying that as a race
    would spend every round re-attempting something that cannot succeed."""
    assert not final_phase.is_merge_race_failure(
        "GraphQL: Repository rule violations found\nChanges must be made through a pull request."
    )
    assert not final_phase.is_merge_race_failure(
        "GraphQL: Resource not accessible by integration"
    )


def test_a_merge_that_landed_is_not_reported_as_failed(monkeypatch):
    """Measured on target-repo PR #1522, under 141bc3a: `gh pr
    merge` merged the PR, then failed its own LOCAL cleanup with

        fatal: 'main' is already used by worktree at '<repo>'

    and exited non-zero. Every unit merge runs inside a per-unit worktree
    where the base branch is checked out elsewhere, so that cleanup can
    never succeed there. reasona read the exit code alone, called a merged
    PR blocked, and left the worktree standing while two dependent units
    waited on a unit that had in fact shipped.

    The exit code answers "did the command finish", not "did the PR
    merge". Whenever they disagree, GitHub is asked."""
    calls: list[list[str]] = []

    def _run(cmd, workdir, timeout=None, **_):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "merge"]:
            return 1, "", "failed to run git: fatal: 'main' is already used by worktree at '/r'"
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, "MERGED", ""
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    merged, reason = final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=1, queue_wait_seconds=600,
    )
    assert merged is True
    assert "squash-merged" in reason
    assert any(c[:3] == ["gh", "pr", "view"] for c in calls), "the merge state was never confirmed"


def test_a_merge_that_did_not_land_still_fails(monkeypatch):
    """Negative case: the confirmation must not turn every refusal into a
    success. A PR GitHub still reports as OPEN after a non-zero merge is a
    real failure, and its reason has to survive intact -- `is_merge_race_
    failure()` classifies on that text."""
    def _run(cmd, workdir, timeout=None, **_):
        if cmd[:3] == ["gh", "pr", "merge"]:
            return 1, "", "GraphQL: Required status check \"changes\" is expected."
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, "OPEN", ""
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    merged, reason = final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=1, queue_wait_seconds=600,
    )
    assert merged is False
    assert "Required status check" in reason
    assert final_phase.is_merge_race_failure(reason)


def test_an_unreadable_merge_state_keeps_the_failure(monkeypatch):
    """A confirmation that cannot be read is not a confirmation. `gh pr
    view` failing leaves the original verdict standing rather than
    upgrading a failure to a success on no evidence."""
    def _run(cmd, workdir, timeout=None, **_):
        if cmd[:3] == ["gh", "pr", "merge"]:
            return 1, "", "some other failure"
        if cmd[:3] == ["gh", "pr", "view"]:
            return 1, "", "gh: not authenticated"
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    merged, reason = final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=1, queue_wait_seconds=600,
    )
    assert merged is False
    assert "some other failure" in reason


def test_the_branch_is_retired_without_gh_touching_the_local_checkout(monkeypatch):
    """`--delete-branch` was how this path retired a merged branch, and it
    is what broke the merge above: it deletes the remote branch AND then
    checks the base branch out locally to delete the local one, which a
    per-unit worktree can never allow. The remote deletion is the part
    worth keeping, so it is asked for directly -- the same
    `git push origin --delete` `ship_plan.py` has always used."""
    calls: list[list[str]] = []

    def _run(cmd, workdir, timeout=None, **_):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "merge"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "issue/12-a-unit", ""
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    merged, _ = final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=1, queue_wait_seconds=600,
    )
    assert merged is True
    assert not any("--delete-branch" in c for c in calls), "gh still performs its own local cleanup"
    assert ["git", "push", "origin", "--delete", "issue/12-a-unit"] in calls


def test_squash_merge_pins_the_verified_head_when_given(monkeypatch):
    """`match_head_commit` must reach `gh pr merge` as `--match-head-commit`
    -- otherwise a head pushed after the plan-contract check read
    `local_sha` merges unverified (docs/plans/07-contract-gate.md PR 3)."""
    calls: list[list[str]] = []

    def _run(cmd, workdir, timeout=None, **_):
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    merged, _ = final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=1, queue_wait_seconds=600,
        match_head_commit="deadbeef",
    )
    assert merged is True
    merge_call = next(c for c in calls if c[:3] == ["gh", "pr", "merge"])
    assert "--match-head-commit" in merge_call
    assert merge_call[merge_call.index("--match-head-commit") + 1] == "deadbeef"


def test_squash_merge_omits_match_head_commit_when_not_given(monkeypatch):
    """No sha, no flag -- `run_final_stage()`'s own `local_sha is None`
    case must not send `gh` a literal `None`."""
    calls: list[list[str]] = []

    def _run(cmd, workdir, timeout=None, **_):
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=1, queue_wait_seconds=600,
    )
    merge_call = next(c for c in calls if c[:3] == ["gh", "pr", "merge"])
    assert "--match-head-commit" not in merge_call


def _merge_call(monkeypatch, body: str) -> list[str]:
    calls: list[list[str]] = []

    def _run(cmd, workdir, timeout=None, **_):
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(final_phase, "_run", _run)
    final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=body), pr_num=1, queue_wait_seconds=600,
    )
    return next(c for c in calls if c[:3] == ["gh", "pr", "merge"])


def test_squash_merge_sends_an_empty_body_rather_than_githubs_default(monkeypatch):
    """An empty body is sent as `--body ""`. Without the flag GitHub falls
    back to the repository's default squash body, which under
    `COMMIT_MESSAGES` is every branch commit's message -- exactly the text
    a dropped body (`TITLE_ONLY`) was dropped to keep off the base branch."""
    merge_call = _merge_call(monkeypatch, "")
    assert "--body" in merge_call
    assert merge_call[merge_call.index("--body") + 1] == ""


def test_squash_merge_sends_a_built_body_verbatim(monkeypatch):
    merge_call = _merge_call(monkeypatch, "- subtract() helper 추가")
    assert merge_call[merge_call.index("--body") + 1] == "- subtract() helper 추가"


# --- merge queue -------------------------------------------------------------

_BRANCH = "issue/12-a-unit"


def _pr_read(state, entry=None, *, auto=False):
    """The GraphQL body `squash_merge()` reads after `gh pr merge`."""
    pr = {
        "state": state,
        "autoMergeRequest": {"enabledAt": "2026-10-01T00:00:00Z"} if auto else None,
        "mergeQueueEntry": {"state": entry[0], "position": entry[1]} if entry else None,
    }
    return json.dumps({"data": {"repository": {"pullRequest": pr}}})


def _queue_run(calls, reads, *, merge=(0, "", "")):
    """A `_run` fake: `gh pr merge` answers `merge`; each GraphQL read
    takes the next of `reads` -- a body, or a `(code, body)` pair."""
    reads = iter(reads)

    def _run(cmd, workdir, timeout=None, **_):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "merge"]:
            return merge
        if cmd[:3] == ["gh", "api", "graphql"]:
            read = next(reads)
            return (*read, "") if isinstance(read, tuple) else (0, read, "")
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, _BRANCH, ""
        return 0, "", ""

    return _run


def _merge(monkeypatch, calls, reads, *, merge=(0, "", ""), wait=600):
    """`squash_merge()` against `_queue_run()`; returns its verdict and the
    sleeps it took."""
    sleeps: list[int] = []
    monkeypatch.setattr(final_phase, "_run", _queue_run(calls, reads, merge=merge))
    merged, reason = final_phase.squash_merge(
        Path("/x"), final_phase.SquashMessage(title="t", body=""), pr_num=7,
        queue_wait_seconds=wait, sleep_fn=sleeps.append,
    )
    return merged, reason, sleeps


def _deleted(calls):
    return ["git", "push", "origin", "--delete", _BRANCH] in calls


def test_a_merge_with_no_queue_reads_once_and_never_waits(monkeypatch):
    """No merge queue: `gh pr merge` merges on the spot, so the one read
    after it says MERGED and the merge goes on exactly as before -- no
    wait, the branch retired."""
    calls: list[list[str]] = []
    merged, reason, sleeps = _merge(monkeypatch, calls, [_pr_read("MERGED")])
    assert merged is True and reason == "squash-merged"
    assert sleeps == []
    assert sum(c[:3] == ["gh", "api", "graphql"] for c in calls) == 1
    assert _deleted(calls)


def test_an_unreadable_queue_read_keeps_the_merge_verdict(monkeypatch):
    """A read that fails is no evidence of a queue: a zero exit stays a
    merge, as it was before the read existed."""
    calls: list[list[str]] = []
    merged, _, sleeps = _merge(monkeypatch, calls, [(1, "")])
    assert merged is True and sleeps == []
    assert _deleted(calls)


def test_a_queued_merge_is_awaited_until_it_lands(monkeypatch):
    """Under a merge queue `gh pr merge` only enqueues and exits 0.
    Retiring the branch then would close the PR, so the branch goes only
    after GitHub reports MERGED. A read that fails mid-wait is not an
    answer either way; the wait goes on."""
    calls: list[list[str]] = []
    reads = [
        _pr_read("OPEN", ("AWAITING_CHECKS", 1)), (1, ""),
        _pr_read("OPEN", ("MERGEABLE", 1)), _pr_read("MERGED"),
    ]
    merged, reason, sleeps = _merge(monkeypatch, calls, reads)
    assert merged is True and reason == "squash-merged"
    assert len(sleeps) == 3
    last_read = max(i for i, c in enumerate(calls) if c[:3] == ["gh", "api", "graphql"])
    assert calls.index(["git", "push", "origin", "--delete", _BRANCH]) > last_read


def test_auto_merge_is_awaited_like_a_queue_entry(monkeypatch):
    """With required checks still pending, `gh pr merge` on a queue branch
    enables auto-merge instead of enqueuing -- GitHub merges it later
    all the same."""
    calls: list[list[str]] = []
    merged, _, _ = _merge(monkeypatch, calls, [_pr_read("OPEN", auto=True), _pr_read("MERGED")])
    assert merged is True and _deleted(calls)


def test_a_queued_pr_after_a_nonzero_exit_is_awaited(monkeypatch):
    """`gh` can enqueue and still exit non-zero on a later step, as it did
    on PR #1522's local cleanup. The queue entry is what counts."""
    calls: list[list[str]] = []
    merged, _, _ = _merge(
        monkeypatch, calls, [_pr_read("OPEN", ("QUEUED", 2)), _pr_read("MERGED")],
        merge=(1, "", "failed to run git"),
    )
    assert merged is True


def test_a_pr_that_leaves_the_queue_unmerged_is_a_merge_race(monkeypatch):
    """GitHub drops a PR whose merge-group CI fails or conflicts with the
    entries ahead. That is the base moving under it -- the round loop
    syncs and tries again -- and the branch must stay."""
    calls: list[list[str]] = []
    merged, reason, _ = _merge(monkeypatch, calls, [_pr_read("OPEN", ("QUEUED", 1)), _pr_read("OPEN")])
    assert merged is False
    assert final_phase.is_merge_race_failure(reason)
    assert not _deleted(calls)


def test_a_queue_that_stops_moving_ends_on_the_stall_budget(monkeypatch):
    """A merge-group check that never reports holds the entry where it
    is. The wait ends after `queue_wait_seconds` with no change, as a
    plain failure, not a race to retry; the PR is left queued."""
    calls: list[list[str]] = []
    merged, reason, sleeps = _merge(
        monkeypatch, calls, itertools.repeat(_pr_read("OPEN", ("AWAITING_CHECKS", 1))), wait=60,
    )
    assert merged is False
    assert "merge queue" in reason
    assert not final_phase.is_merge_race_failure(reason)
    assert sum(sleeps) == 60
    assert not _deleted(calls)


def test_queue_progress_resets_the_stall_budget(monkeypatch):
    """Entries ahead merging move this one up. Each move is progress, so
    a queue longer than the budget still lands."""
    calls: list[list[str]] = []
    reads = [_pr_read("OPEN", ("QUEUED", n)) for n in (3, 2, 1)] + [_pr_read("MERGED")]
    merged, _, sleeps = _merge(monkeypatch, calls, reads, wait=30)
    assert merged is True
    assert sum(sleeps) > 30


def test_is_head_mismatch_failure_recognizes_ghs_own_text():
    """The exact refusal `--match-head-commit` produces when the PR's head
    has moved since the sha it was pinned to -- confirmed against GitHub's
    real merge-endpoint behavior for an `expectedHeadOid` mismatch."""
    assert final_phase.is_head_mismatch_failure(
        "gh pr merge failed: Head branch was modified. Review and try the merge again."
    )
    assert not final_phase.is_head_mismatch_failure("gh pr merge failed: not mergeable")


# --- merge readiness ---------------------------------------------------------

def test_merge_state_reads_mergeStateStatus(monkeypatch):
    def _run(cmd, workdir, timeout=None, **_):
        assert cmd == ["gh", "pr", "view", "7", "--json", "mergeStateStatus"]
        return 0, '{"mergeStateStatus": "BLOCKED"}', ""

    monkeypatch.setattr(final_phase, "_run", _run)
    assert final_phase.merge_state(Path("/x"), 7) == "BLOCKED"


def test_merge_state_is_none_on_a_nonzero_exit(monkeypatch):
    monkeypatch.setattr(final_phase, "_run", lambda *a, **k: (1, "", "gh: not authenticated"))
    assert final_phase.merge_state(Path("/x"), 7) is None


def test_merge_state_is_none_on_malformed_json(monkeypatch):
    monkeypatch.setattr(final_phase, "_run", lambda *a, **k: (0, "{not json", ""))
    assert final_phase.merge_state(Path("/x"), 7) is None


def test_merge_state_is_none_on_an_empty_body(monkeypatch):
    monkeypatch.setattr(final_phase, "_run", lambda *a, **k: (0, "", ""))
    assert final_phase.merge_state(Path("/x"), 7) is None


def test_merge_state_is_none_when_the_key_is_missing(monkeypatch):
    """A well-formed JSON object that simply carries no `mergeStateStatus`
    key -- the one shape "returns `None`" satisfies by accident if the
    implementation only handles the happy path."""
    monkeypatch.setattr(final_phase, "_run", lambda *a, **k: (0, "{}", ""))
    assert final_phase.merge_state(Path("/x"), 7) is None


def test_await_merge_readiness_polls_until_blocked_clears(monkeypatch):
    """Positive: a state that reads `BLOCKED` twice and then `CLEAN`
    returns after three polls with `CLEAN` and no budget exhaustion."""
    states = iter(["BLOCKED", "BLOCKED", "CLEAN"])
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: next(states))
    sleeps: list[float] = []
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=120, sleep_fn=sleeps.append,
    )
    assert (state, exhausted) == ("CLEAN", False)
    assert sleeps == [final_phase._MERGE_READINESS_POLL_SECONDS] * 2


def test_await_merge_readiness_polls_once_when_already_clear(monkeypatch):
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: "CLEAN")
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=120, sleep_fn=lambda s: pytest.fail("must not sleep"),
    )
    assert (state, exhausted) == ("CLEAN", False)


def test_await_merge_readiness_exhausts_its_budget_while_still_blocked(monkeypatch):
    """Negative, failing today: a state that stays `BLOCKED` for the whole
    budget still ends the wait (the caller's `squash_merge()` is reached
    regardless -- see the `run_final_stage()`-level tests above) and
    reports the exhaustion to its caller rather than looping forever."""
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: "BLOCKED")
    sleeps: list[float] = []
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=25, sleep_fn=sleeps.append,
    )
    assert (state, exhausted) == ("BLOCKED", True)
    assert sleeps == [final_phase._MERGE_READINESS_POLL_SECONDS] * 3


def test_await_merge_readiness_does_not_wait_on_a_dirty_state(monkeypatch):
    """Negative: `DIRTY` ends the wait immediately rather than being waited
    on, since it is not the pending case -- only `BLOCKED` is."""
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: "DIRTY")
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=120, sleep_fn=lambda s: pytest.fail("must not sleep"),
    )
    assert (state, exhausted) == ("DIRTY", False)


def test_await_merge_readiness_polls_until_unknown_resolves(monkeypatch):
    """Positive: `UNKNOWN` -- GitHub's answer while it is still recomputing
    mergeability -- is waited on exactly like `BLOCKED`.

    It is the state closest to the race this function narrows: the
    pre-merge push has just moved the head, and GitHub has not finished
    deciding what that head means. It also resolves on its own within
    seconds, where a wait costs two polls and NOT waiting costs a whole
    final-phase round (sync, ship gate, another bounded `gh-review` poll)
    out of `final_phase_rounds`.
    """
    states = iter(["UNKNOWN", "UNKNOWN", "CLEAN"])
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: next(states))
    sleeps: list[float] = []
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=120, sleep_fn=sleeps.append,
    )
    assert (state, exhausted) == ("CLEAN", False)
    assert sleeps == [final_phase._MERGE_READINESS_POLL_SECONDS] * 2


def test_await_merge_readiness_exhausts_its_budget_while_still_unknown(monkeypatch):
    """A state that never resolves ends the wait on the budget, the same
    as a permanent `BLOCKED` -- the caller reaches `squash_merge()` either
    way and `is_merge_race_failure()` backstops the refusal."""
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: "UNKNOWN")
    sleeps: list[float] = []
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=25, sleep_fn=sleeps.append,
    )
    assert (state, exhausted) == ("UNKNOWN", True)
    assert sleeps == [final_phase._MERGE_READINESS_POLL_SECONDS] * 3


def test_await_merge_readiness_does_not_wait_on_a_settled_unmergeable_state(monkeypatch):
    """Negative, the boundary the two pending states are drawn against:
    `UNSTABLE` is GitHub's settled answer that the PR IS mergeable with a
    non-required check red. Waiting on it would spend the whole budget on
    a state that is not going to change into anything better."""
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: "UNSTABLE")
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=120, sleep_fn=lambda s: pytest.fail("must not sleep"),
    )
    assert (state, exhausted) == ("UNSTABLE", False)


def test_await_merge_readiness_does_not_loop_on_an_unreadable_state(monkeypatch):
    """`None` ends the wait on that poll instead of looping -- an
    unreadable answer cannot resolve to anything else on retry within
    this function's own knowledge."""
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: None)
    state, exhausted = final_phase.await_merge_readiness(
        Path("/x"), 1, max_wait_seconds=120, sleep_fn=lambda s: pytest.fail("must not sleep"),
    )
    assert (state, exhausted) == (None, False)


def test_a_ci_fix_prompt_says_the_gate_stops_at_the_first_failure():
    """A project's CI is normally a fail-fast chain, so the output handed
    to a fix dispatch shows ONE layer and dev reasonably reads it as THE
    problem -- then returns having cleared it, and the next round reveals
    the next. Measured on target-repo plan 55: `pr-8` cycle-0 hit
    three layers with a budget of two and blocked one round short of the
    only real defect (issue #36). One sentence stops a clean round from
    reading as a finished job."""
    from reasona import ci_fix

    prompt = ci_fix.build_ci_fix_prompt("something failed", "the tail")
    assert "stops at the first" in prompt
    assert "the tail" in prompt and "something failed" in prompt


def test_a_final_audit_fix_left_uncommitted_gets_one_named_retry_then_blocks(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """target-repo plan 56 PR 2, exactly: final-audit cycle 5
    edited `docs/deployment.md` and never committed, and cycle 6 blocked
    the unit as a no-op with PRs 3 through 12 behind it. Now the next
    dispatch is told which file it left and gets one retry to commit it;
    a second omission blocks with a reason that points at the worktree,
    where the recovery actually is."""
    repo = _repo(tmp_path)
    addenda: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        addenda.append(kw.get("addendum") or "")
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.uncommitted_paths = ("docs/deployment.md",)
        return result

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_dev_fix)
    passed, reason, _ = final_phase.run_final_audit(
        workdir=repo, stage_name="pr-2", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed is False
    assert "still in the worktree" in reason
    assert len(addenda) == 2
    assert "docs/deployment.md" in addenda[1]


def test_sync_ci_formats_the_resolution_and_never_reverts_it(tmp_path, monkeypatch):
    """The sync gate passed no baseline for one reason -- reverting here
    would destroy the very resolution just committed, since the only
    earlier state is the unresolved conflict. That also switched off the
    formatter, for no reason of its own: the gate now only judges, and
    nothing here calls `ci_gate.discard()`."""
    work = _repo_with_conflicting_origin(tmp_path)
    (work / ".reasona").mkdir(exist_ok=True)
    (work / ".reasona" / "reasona.yml").write_text('ci:\n  fast: "true"\n  format: "make fmt"\n')

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    calls = []

    def _fake_run_fast(workdir_arg, command, **kw):
        calls.append(kw)
        return final_phase.ci_gate.CiRun(final_phase.ci_gate.CiOutcome.PASS, "")

    def _never_discard(*a, **kw):
        raise AssertionError("the resolution must never be reverted")

    monkeypatch.setattr(final_phase.ci_gate, "run_fast", _fake_run_fast)
    monkeypatch.setattr(final_phase.ci_gate, "discard", _never_discard)

    status, _reason, _dispatches, _changed, _substantive = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve,
    )

    assert status == "ok"
    assert calls, "the sync gate never ran"
    assert calls[0]["format_command"] == "make fmt"
    assert calls[0]["pre_fix_head"] is not None, "the resolution commit is what gets formatted"


def test_sync_ci_passes_no_formatter_when_none_is_configured(tmp_path, monkeypatch):
    """The negative case -- no `ci: format:` key, no formatter command."""
    work = _repo_with_conflicting_origin(tmp_path)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    calls = []
    monkeypatch.setattr(
        final_phase.ci_gate, "run_fast",
        lambda workdir_arg, command, **kw: calls.append(kw) or final_phase.ci_gate.CiRun(
            final_phase.ci_gate.CiOutcome.PASS, "",
        ),
    )

    final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve,
    )

    assert calls and calls[0]["format_command"] is None


def test_the_audit_fix_loop_formats_before_its_gate_too(tmp_path, monkeypatch, rust_dev_prompts):
    """The fourth CI-gate dispatch point, and the one §3.112's own sweep
    missed: every other gate that follows a dev fix folds the formatter in
    first, so a formatting break costs no round and hides no layer behind
    it. This one did not, which is the same defect in the stage whose cap
    is shared with the audit rounds themselves."""
    (tmp_path / ".reasona").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        'ci:\n  fast: "true"\n  format: "make fmt"\n'
    )
    seen = []
    monkeypatch.setattr(
        final_phase.ci_gate, "run_fast",
        lambda workdir, command, **kw: (seen.append(kw), ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""))[1],
    )

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = MUST_FIX_TEXT if _fn.calls == 0 else PASS_TEXT
        _fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    _fn.calls = 0
    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed
    assert seen and seen[0]["format_command"] == "make fmt"


def test_the_audit_fix_hands_its_gate_the_budget_and_the_repair_cap(tmp_path, monkeypatch, rust_dev_prompts):
    """The audit's fix gate repairs a CI failure on top of the fix like the
    review/scan gates do -- given the unit's budget and the limits carrying
    `ci_repair_rounds`, or it would revert at once."""
    seen = []

    def _fake_fix(**kw):
        seen.append(kw)
        return RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(final_phase, "_run_dev_fix", _fake_fix)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        text = MUST_FIX_TEXT if _fn.calls == 0 else PASS_TEXT
        _fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    _fn.calls = 0
    budget = FixBudget()
    passed, _, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=budget, recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert passed
    assert seen and seen[0]["budget"] is budget
    assert "ci_repair_rounds" in seen[0]["limits"]


def test_the_sync_loop_reports_where_its_budget_stands(tmp_path, capsys):
    """`sync_cycles` was raised 3 -> 6 on the mechanism alone, with no
    measured case (ARCHITECTURE §3.112), and the operator chose to run it
    and watch. That observation was blind: of the stages that spend a fix
    allowance, cycle-0's loop and the pre-PR gate's both print `(<stage>
    n/cap, total n/cap)` at every dispatch, and this one printed only a
    cycle number. A cap nobody can see reached is a cap nobody can judge."""
    work = _repo_with_conflicting_origin(tmp_path)

    def _resolve(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        (workdir / "a.txt").write_text("resolved\n")
        _git(["add", "a.txt"], workdir)
        _git(["commit", "-q", "--no-edit"], workdir)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    status, _reason, _d, _c, _s = final_phase.run_sync_cycle(
        workdir=work, pr_title="t", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), run_role_fn=_resolve,
    )

    assert status == "ok"
    err = capsys.readouterr().err
    from reasona.cycle_gate import MAX_TOTAL_FIX_CYCLES

    assert f"(sync 1/{MAX_SYNC_CYCLES}, total 1/{MAX_TOTAL_FIX_CYCLES})" in err, err


# --- unmergeable_reason: a pending required review ------------------------------


def _unmergeable(monkeypatch, *, pending, missing=None):
    monkeypatch.setattr(gh_review, "review_pending", lambda *a, **k: pending)
    monkeypatch.setattr(gh_review, "required_never_reported", lambda *a, **k: missing)
    return final_phase.unmergeable_reason(
        Path("."), pr_url="https://github.com/o/r/pull/4", pr_num=4, base="origin/main",
        refusal="not mergeable: the base branch policy prohibits the merge",
    )


def test_a_pending_review_is_named_as_the_reason_the_merge_cannot_clear(monkeypatch):
    reason = _unmergeable(monkeypatch, pending="REVIEW_REQUIRED")
    assert reason is not None
    assert "REVIEW_REQUIRED" in reason
    assert "approve" in reason.lower()


def test_an_approved_pr_falls_through_to_the_required_check_logic(monkeypatch):
    assert _unmergeable(monkeypatch, pending=None, missing=None) is None
    reason = _unmergeable(monkeypatch, pending=None, missing=["changes"])
    assert reason is not None
    assert "changes" in reason and "never reported" in reason


# --- PR 3: the plan-contract check --------------------------------------------

_BASE_PLAN = """\
---
pr_units:
  - index: "1"
    title: "add subtract()"
---

# Sample plan

## PR 1: add subtract()

**Items**:

- [ ] Add subtract().
"""


def _plan_repo(tmp_path: Path, *, base_text: str | None, head_text: str | None) -> None:
    """A real git history for the plan-contract check to read: `base_text`
    committed first (tagged `base-ref`, what `base=` below points at), then
    `head_text` committed on top as `HEAD`. `None` on either side commits
    nothing there -- the "absent" cases `_plan_contract_diff()` handles."""
    _init_repo(tmp_path)
    if base_text is not None:
        (tmp_path / "plan.md").write_text(base_text)
        _run_git("git", "add", "-A", cwd=tmp_path)
        _run_git("git", "commit", "-q", "-m", "plan", cwd=tmp_path)
    _run_git("git", "branch", "base-ref", cwd=tmp_path)
    if head_text is not None and head_text != base_text:
        (tmp_path / "plan.md").write_text(head_text)
        _run_git("git", "add", "-A", cwd=tmp_path)
        _run_git("git", "commit", "-q", "-m", "edit plan", cwd=tmp_path)
    elif head_text is not None and base_text is None:
        (tmp_path / "plan.md").write_text(head_text)
        _run_git("git", "add", "-A", cwd=tmp_path)
        _run_git("git", "commit", "-q", "-m", "add plan", cwd=tmp_path)


def test_plan_contract_blocking_change_holds_the_merge(tmp_path, monkeypatch):
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == BLOCKED
    assert "blocking:" in r.reason
    assert "Two ways out" in r.reason
    assert len(posted) == 1  # the hold still posts its one comment


def test_plan_contract_reported_only_change_merges_and_is_noted(tmp_path, monkeypatch):
    head = _BASE_PLAN.replace(
        "- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add a docstring.\n",
    )
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == MERGED
    assert "reported:\n  - PR 1 Items: entry added" in r.reason
    assert len(posted) == 1


def test_plan_contract_no_change_merges_with_no_comment(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == MERGED
    assert "plan contract" not in r.reason
    assert posted == []


def test_plan_contract_absent_at_both_sides_skips_and_still_merges(tmp_path, monkeypatch, capsys):
    _plan_repo(tmp_path, base_text=None, head_text=None)
    _stub(monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == MERGED
    assert "absent at both the merge base and HEAD" in capsys.readouterr().err


def test_plan_contract_added_on_this_branch_blocks_with_the_whole_document(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=None, head_text=_BASE_PLAN)
    _stub(monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == BLOCKED
    assert "added on this unit's own branch" in r.reason


def test_plan_contract_comment_carries_a_head_sha_marker(tmp_path, monkeypatch):
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))

    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert len(posted) == 1
    call = posted[0]
    head_sha = cycles_log.head_sha(tmp_path)
    assert call["marker"] == f"<!-- reasona:plan-contract:{head_sha} -->"
    assert call["marker"] in call["body"]
    assert call["owner_repo"] == ("o", "r")


def test_plan_contract_under_no_merge_lists_but_never_blocks_or_comments(tmp_path, monkeypatch):
    """Under `no_merge` the phase returns at its open PR before the push
    gate -- the check still runs (both lists reach the `PR_OPEN` reason)
    but posts no comment (the head is still local-only) and holds nothing
    (the run is already stopping at the open PR `no_merge` rests on)."""
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.\n- [ ] Add a docstring.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, plan_path="plan.md", base="base-ref")  # merge=False, the default

    assert r.status == PR_OPEN
    assert "blocking:\n  - PR 1 Items: entry changed" in r.reason
    assert "reported:\n  - PR 1 Items: entry added" in r.reason


def test_plan_contract_with_no_plan_path_is_a_no_op(tmp_path, monkeypatch):
    """Every pre-existing caller passes no `plan_path` -- the check must
    stay fully inert for them, not merely absent-and-skipped (no git call
    at all)."""
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN.replace("subtract", "add"))
    _stub(monkeypatch)
    r = _tail(tmp_path, merge=True, base="base-ref")  # no plan_path
    assert r.status == MERGED
    assert "plan contract" not in r.reason


# --- PR 4: the ledger hold record, and --accept-plan-change at the merge -----

def test_plan_contract_blocking_change_records_the_hold(tmp_path, monkeypatch):
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: None)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert record is not None
    assert record["head_blob"]  # a real blob sha was read
    categories = {e["category"] for e in record["entries"]}
    assert "unit-item-changed" in categories  # blocking AND reported both recorded


def test_plan_contract_hold_is_a_no_op_without_a_plan_name(tmp_path, monkeypatch):
    """Every pre-existing caller of `run_final_stage()` passes no
    `plan_name` -- the hold record must not be written for them (there is
    no unit ledger to write it into)."""
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: None)

    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")  # no plan_name

    assert not (tmp_path / ".reasona" / "log" / "dev").exists()


def test_a_merge_clears_a_pre_existing_hold_record(tmp_path, monkeypatch):
    """PR 4's own Item: a merge clears the record. Simulates a unit that
    was held on an earlier run (whose record is still on disk) and now
    merges cleanly -- the stale record must not survive the merge."""
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="x", base_blob="x", head_sha="y", head_blob="y", blocking=[], reported=[],
    ))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None


def test_plan_contract_accept_resolution_merges_on_identity_match(tmp_path, monkeypatch):
    """`--accept-plan-change`: the recorded identity set (computed from the
    SAME delta, over mismatched -- stale -- blobs, so only the identity
    path can pass this) still equals the fresh one, so the unit merges
    even though the delta is `blocking`."""
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))

    blocking, reported = diff_contract(_BASE_PLAN, head, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="stale-base", base_blob="stale-blob", head_sha="stale-head", head_blob="stale-blob-2",
        blocking=blocking, reported=reported,
    ))

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == MERGED
    assert "accepted this change via --accept-plan-change 1" in r.reason
    head_sha = cycles_log.head_sha(tmp_path)
    assert len(posted) == 1  # the acceptance comment, not a hold comment
    assert posted[0]["marker"] == f"<!-- reasona:plan-contract-accepted:{head_sha} -->"
    assert "accepted this change via --accept-plan-change 1" in posted[0]["body"]
    assert "Two ways out" not in posted[0]["body"]
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None  # the merge clears it


def test_plan_contract_accept_resolution_holds_again_on_a_changed_delta(tmp_path, monkeypatch):
    """The held record is for a DIFFERENT edit than what `HEAD` now
    carries -- neither the blob fast path nor identity equality can pass
    this, so the unit is held again with the fresh list, and the reason
    names the stale acceptance."""
    stale_head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), the old way.")
    stale_blocking, stale_reported = diff_contract(_BASE_PLAN, stale_head, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=stale_blocking, reported=stale_reported,
    ))

    fresh_head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), a NEW way entirely.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=fresh_head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == BLOCKED
    assert "accepted via --accept-plan-change 1" in r.reason
    assert len(posted) == 1

    fresh_record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert fresh_record is not None
    fresh_blocking, _fresh_reported = diff_contract(_BASE_PLAN, fresh_head, "1")
    assert {e["head_digest"] for e in fresh_record["entries"]} == {c.head_digest for c in fresh_blocking}


_ACCEPT_PLAN = """\
---
pr_units:
  - index: "1"
    title: "add subtract()"
    acceptance:
      - id: AC-1-1
        cmd: "true"
        expect: exit0
  - index: "2"
    title: "other"
---

# Sample plan

## PR 1: add subtract()

**Items**:

- [ ] Add subtract().

## PR 2: other

**Items**:

- [ ] Other thing.
"""
_ADDED_ITEM = ("- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add a docstring.\n")
_CHANGED_ITEM = ("Add subtract().", "Add subtract(), differently.")
_ADDED_CRITERION = (
    '        expect: exit0\n  - index: "2"',
    '        expect: exit0\n      - id: AC-1-2\n        cmd: "ruff check"\n        expect: exit0\n'
    '  - index: "2"',
)
_OTHER_UNIT_EDIT = ("Other thing.", "Other thing, merged by PR 2.")


def _blob_of(text: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "hash-object", "--stdin"], input=text, cwd=str(cwd), check=True, capture_output=True, text=True,
    ).stdout.strip()


def _deduping_post_comment(existing: list[str], posted: list[dict]):
    """`gh_review.post_comment()`'s marker contract over an in-memory PR:
    nothing is posted when the marker already appears in a comment."""
    def _post(_workdir, **kw):
        marker = kw.get("marker")
        if marker and any(marker in body for body in existing):
            return
        existing.append(kw["body"])
        posted.append(kw)

    return _post


def _accept_run(
    tmp_path, monkeypatch, *, base_text, head_text, record_base, record_head, real_blobs=False, existing=None,
):
    """`run_final_stage()` under `ACCEPT`, with the hold recorded for the
    delta `record_base` -> `record_head` and the repository at
    `base_text` -> `head_text`. Stale blobs force the identity path unless
    `real_blobs` asks for the recorded pair's own. `base_text=None` and
    `head_text=None` reuse a repository the caller already built."""
    if base_text is not None or head_text is not None:
        _plan_repo(tmp_path, base_text=base_text, head_text=head_text)
    blocking, reported = diff_contract(record_base, record_head, "1")
    blobs = (
        (_blob_of(record_base, tmp_path), _blob_of(record_head, tmp_path)) if real_blobs
        else ("stale-base-blob", "stale-head-blob")
    )
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob=blobs[0], head_sha="h", head_blob=blobs[1],
        blocking=blocking, reported=reported,
    ))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted = []
    merged = []
    monkeypatch.setattr(gh_review, "post_comment", _deduping_post_comment([] if existing is None else existing, posted))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: merged.append(1) or (True, "squash-merged"))
    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )
    return r, posted, merged


def _assert_held_again(tmp_path, r, posted, merged, *, fresh_base, fresh_head):
    assert r.status == BLOCKED
    assert merged == []
    assert "accepted via --accept-plan-change 1" in r.reason
    assert len(posted) == 1 and "accepted via --accept-plan-change 1" in posted[0]["body"]
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert record is not None
    fresh_blocking, fresh_reported = diff_contract(fresh_base, fresh_head, "1")
    assert [e["location"] for e in record["entries"]] == [
        c.location for c in fresh_blocking + fresh_reported
    ]


def test_accept_holds_when_an_accepted_added_item_is_withdrawn_to_an_empty_delta(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_ADDED_ITEM)
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=_ACCEPT_PLAN,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=_ACCEPT_PLAN, fresh_head=_ACCEPT_PLAN)
    assert "withdrawn since the acceptance" in r.reason
    held = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert held["entries"] == []

    # A plain re-run at the same head reads no acceptance back and is held
    # again, even though its own delta is empty.
    rerun = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    assert rerun.status == BLOCKED
    assert "still held" in rerun.reason
    assert merged == []
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") == held


def test_a_later_commit_after_a_withdrawal_hold_is_judged_afresh(tmp_path, monkeypatch):
    """The recorded hold names one head; a later commit (a by-hand restore)
    moves it, and the unchanged document then merges and clears the hold."""
    accepted = _ACCEPT_PLAN.replace(*_ADDED_ITEM)
    r, _posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=_ACCEPT_PLAN,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    assert r.status == BLOCKED
    (tmp_path / "other.txt").write_text("restore\n")
    _run_git("git", "add", "-A", cwd=tmp_path)
    _run_git("git", "commit", "-q", "-m", "manual restore", cwd=tmp_path)

    rerun = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert rerun.status == MERGED and merged == [1]
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None


def test_accept_holds_when_an_accepted_new_criterion_is_withdrawn_to_an_empty_delta(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_ADDED_CRITERION)
    assert accepted != _ACCEPT_PLAN
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=_ACCEPT_PLAN,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=_ACCEPT_PLAN, fresh_head=_ACCEPT_PLAN)
    assert "AC-1-2" in r.reason


def test_accept_holds_when_an_accepted_added_item_is_withdrawn_and_the_rest_kept(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_CHANGED_ITEM).replace(
        "- [ ] Add subtract(), differently.\n", "- [ ] Add subtract(), differently.\n- [ ] Add a docstring.\n",
    )
    kept = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=kept,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=_ACCEPT_PLAN, fresh_head=kept)


def test_accept_holds_when_an_accepted_new_criterion_is_withdrawn_and_the_rest_kept(tmp_path, monkeypatch):
    kept = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    accepted = kept.replace(*_ADDED_CRITERION)
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=kept,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=_ACCEPT_PLAN, fresh_head=kept)


def test_accept_holds_on_an_item_added_after_the_acceptance(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    later = accepted.replace(
        "- [ ] Add subtract(), differently.\n", "- [ ] Add subtract(), differently.\n- [ ] Add a docstring.\n",
    )
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=later,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=_ACCEPT_PLAN, fresh_head=later)


def test_accept_holds_on_a_criterion_added_after_the_acceptance(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    later = accepted.replace(*_ADDED_CRITERION)
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=later,
        record_base=_ACCEPT_PLAN, record_head=accepted,
    )
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=_ACCEPT_PLAN, fresh_head=later)


def test_accept_holds_when_the_same_head_value_is_reached_from_a_different_base(tmp_path, monkeypatch):
    """Only the head half of the recorded blob pair matches, so the fast
    path does not fire; the base digest differs, so identity does not
    either."""
    accepted = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    other_base = _ACCEPT_PLAN.replace("Add subtract().", "Add subtract(), v0.")
    _plan_repo(tmp_path, base_text=other_base, head_text=accepted)
    head_sha = cycles_log.head_sha(tmp_path)
    # The original hold's comment for this same head is already on the PR.
    existing = [f"<!-- reasona:plan-contract:{head_sha} -->\n\noriginal hold"]
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=None, head_text=None,
        record_base=_ACCEPT_PLAN, record_head=accepted, real_blobs=True, existing=existing,
    )
    assert cycles_log.head_sha(tmp_path) == head_sha
    _assert_held_again(tmp_path, r, posted, merged, fresh_base=other_base, fresh_head=accepted)
    assert "plan-contract-stale-acceptance" in posted[0]["marker"]

    # The same stale acceptance again, at the same base and head, posts
    # nothing further (the first hold replaced the record, so the stale
    # one is put back to repeat the situation exactly).
    blocking, reported = diff_contract(_ACCEPT_PLAN, accepted, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob=_blob_of(_ACCEPT_PLAN, tmp_path), head_sha="h",
        head_blob=_blob_of(accepted, tmp_path), blocking=blocking, reported=reported,
    ))
    again = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )
    assert again.status == BLOCKED
    assert len(posted) == 1 and len(existing) == 2


def test_accept_merges_on_the_blob_fast_path(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    r, _posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_ACCEPT_PLAN, head_text=accepted,
        record_base=_ACCEPT_PLAN, record_head=accepted, real_blobs=True,
    )
    assert r.status == MERGED and merged == [1]


def test_accept_merges_when_another_units_merge_moved_both_blobs(tmp_path, monkeypatch):
    """Another unit's plan edit merged and the branch synced: both blobs
    moved, the delta did not, so the identity sets are equal."""
    accepted = _ACCEPT_PLAN.replace(*_CHANGED_ITEM)
    moved_base = _ACCEPT_PLAN.replace(*_OTHER_UNIT_EDIT)
    moved_head = accepted.replace(*_OTHER_UNIT_EDIT)
    r, _posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=moved_base, head_text=moved_head,
        record_base=_ACCEPT_PLAN, record_head=accepted, real_blobs=True,
    )
    assert r.status == MERGED and merged == [1]
    assert "accepted this change via --accept-plan-change 1" in r.reason


def test_accept_hold_with_no_verified_head_posts_no_comment(tmp_path, monkeypatch):
    accepted = _ACCEPT_PLAN.replace(*_ADDED_ITEM)
    _plan_repo(tmp_path, base_text=_ACCEPT_PLAN, head_text=_ACCEPT_PLAN)
    blocking, reported = diff_contract(_ACCEPT_PLAN, accepted, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="x", head_sha="h", head_blob="y", blocking=blocking, reported=reported,
    ))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(final_phase, "remote_head", lambda w: ("stub-origin", "issue/1-x"))
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)
    monkeypatch.setattr(final_phase, "_run", _no_push_run())
    posted = []
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: posted.append(kw))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == BLOCKED
    assert "no PR comment posted" in r.reason
    assert posted == []


def _no_push_run():
    real_run = final_phase._run

    def _run(cmd, workdir, **kw):
        if cmd[:2] == ["git", "push"]:
            pytest.fail("no local head -- the push gate must not push")
        return real_run(cmd, workdir, **kw)

    return _run


def _lagging_origin(tmp_path: Path, monkeypatch, events: list):
    """A real bare `origin` that starts empty, so `remote_head()` lags the
    local head until the push gate sends it -- every push, comparison and
    comment is appended to `events` in the order it happened."""
    bare = _add_origin(tmp_path)

    def _origin_sha():
        out = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "refs/heads/main"], cwd=str(bare),
            capture_output=True, text=True,
        ).stdout.strip()
        return out or "0" * 40

    monkeypatch.setattr(final_phase, "remote_head", lambda w: (_origin_sha(), "main"))
    real_run = final_phase._run

    def _run(cmd, workdir, **kw):
        if cmd[:3] == ["git", "push", "origin"]:
            events.append(("push", None))
        if cmd[:2] == ["git", "merge-base"]:
            events.append(("compare", cycles_log.head_sha(workdir)))
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _run)
    monkeypatch.setattr(
        gh_review, "post_comment",
        lambda w, **kw: events.append(("comment", (kw["marker"], _origin_sha()))),
    )


def _commit_plan(workdir: Path, text: str, message: str) -> None:
    (workdir / "plan.md").write_text(text)
    _run_git("git", "add", "-A", cwd=workdir)
    _run_git("git", "commit", "-q", "-m", message, cwd=workdir)


def test_plan_contract_reads_a_final_audit_plan_edit_only_after_it_is_pushed(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    events: list = []
    _lagging_origin(tmp_path, monkeypatch, events)
    rounds = {"n": 0}

    def _phase(**kw):
        rounds["n"] += 1
        if rounds["n"] == 1:
            _commit_plan(tmp_path, _BASE_PLAN.replace("Add subtract().", "Add subtract(), audited."), "audit fix")
        return _ship_fn()(tmp_path, "pr-1", cycle_verdict="PASS"), "passed", [], "ok"

    monkeypatch.setattr(final_phase, "run_final_phase", _phase)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == BLOCKED
    kinds = [k for k, _ in events]
    assert kinds == ["push", "compare", "comment"]
    marker, remote_sha = events[2][1]
    assert marker == f"<!-- reasona:plan-contract:{remote_sha} -->"
    assert remote_sha == cycles_log.head_sha(tmp_path)


def test_plan_contract_never_reads_a_head_the_post_push_watch_replaced(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    events: list = []
    _lagging_origin(tmp_path, monkeypatch, events)
    reviews = {"n": 0}

    def _review(**kw):
        reviews["n"] += 1
        if reviews["n"] == 1:  # the post-push watch, a merging unit's first, commits a fix and pushes it itself
            _commit_plan(tmp_path, _BASE_PLAN.replace("Add subtract().", "Add subtract(), reviewed."), "gh fix")
        return gh_review.GhReviewResult(passed=True, reason="ok")

    monkeypatch.setattr(gh_review, "run_gh_review", _review)
    phases = {"n": 0}

    def _phase(**kw):
        phases["n"] += 1
        if phases["n"] == 1:
            _commit_plan(tmp_path, _BASE_PLAN.replace("Add subtract().", "Add subtract(), audited."), "audit fix")
        return _ship_fn()(tmp_path, "pr-1", cycle_verdict="PASS"), "passed", [], "ok"

    monkeypatch.setattr(final_phase, "run_final_phase", _phase)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == BLOCKED
    assert phases["n"] == 2  # the watch's fix re-entered the round
    compares = [sha for kind, sha in events if kind == "compare"]
    assert compares == [cycles_log.head_sha(tmp_path)]
    assert [k for k, _ in events] == ["push", "push", "compare", "comment"]


def test_plan_contract_comment_is_posted_once_per_head_across_runs(tmp_path, monkeypatch):
    from reasona import _shell

    head = _BASE_PLAN.replace("- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add a docstring.\n")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    comments: list[str] = []
    real = _shell.run

    def _fake(cmd, workdir, **kw):
        if cmd[:2] != ["gh", "api"]:
            return real(cmd, workdir, **kw)
        if "-X" in cmd:
            comments.append(cmd[-1].removeprefix("body="))
            return 0, "", ""
        return 0, "\n".join(comments), ""

    monkeypatch.setattr(gh_review._shell, "run", _fake)

    first = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")
    second = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert first.status == MERGED and second.status == MERGED
    assert len(comments) == 1


def test_plan_contract_an_unreadable_merge_base_holds_the_merge(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="no-such-ref")

    assert r.status == BLOCKED
    assert "could not be read" in r.reason


def test_plan_contract_an_unreadable_object_holds_the_merge(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)
    real_run = final_phase._run

    def _run(cmd, workdir, **kw):
        if cmd[:2] == ["git", "show"]:
            return 128, "", "fatal: bad object"
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _run)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == BLOCKED
    assert "bad object" in r.reason


def test_plan_contract_without_a_verified_head_holds_and_posts_nothing(tmp_path, monkeypatch):
    """The comment's marker must name the held head; with no head sha to
    name, an unmarked comment would repeat on every re-run, so a unit with a
    BLOCKING change and no verified head is held and nothing is posted."""
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == BLOCKED
    assert "head sha could not be read" in r.reason


def test_plan_contract_reported_only_without_a_verified_head_still_merges(tmp_path, monkeypatch):
    """With only `reported` changes the merge proceeds even when no head
    sha was verified -- the missing marker only means no comment can be
    deduplicated later, never a reason to hold a merge nothing blocks."""
    head = _BASE_PLAN.replace("- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add a docstring.\n")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref")

    assert r.status == MERGED
    assert "reported:\n  - PR 1 Items: entry added" in r.reason


# --- docs/plans/11-plan-self-correction.md PR 1: a hold's body is one comment --

def _delta(count: int, tier: str, *, prefix: str = "entry", width: int = 60) -> list[ContractChange]:
    """`count` distinct plan-contract entries, `width` characters of
    description each -- a delta no plan document has to produce for real."""
    return [
        ContractChange(
            category="unit-item-changed", tier=tier, location=f"unit:1:{prefix}:{tier}#{i}",
            description=f"{prefix} {i:05d} " + "x" * width, base_digest=f"b{i}", head_digest=f"h{i}",
        )
        for i in range(count)
    ]


def _fixed_delta(monkeypatch, blocking: list[ContractChange], reported: list[ContractChange]) -> None:
    """The plan-contract check finds exactly this delta, over a real git
    history that carries an ordinary plan edit. No commit is attributed:
    the stubbed delta is not what any step of that history produced."""
    monkeypatch.setattr(plan_contract, "diff_contract", lambda base, head, unit_index: (blocking, reported))
    monkeypatch.setattr(final_phase, "_plan_steps", lambda *a, **k: [])  # no commit is found for a stubbed delta


def _listed(c: ContractChange) -> dict:
    """`c` as the final stage records it: a stubbed delta's entries carry no commit."""
    return change_entry(plan_contract.with_provenance([c], [None])[0])


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _recording_post(posted: list[dict]):
    return lambda w, **kw: posted.append(kw)


def _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported):
    head = _BASE_PLAN.replace("Add subtract().", "Add subtract(), differently.")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    _fixed_delta(monkeypatch, blocking, reported)
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))
    return posted


_LISTING_FILE = ".reasona/log/dev/plan/pr-1/ledger.json"


def test_a_many_entry_hold_posts_a_bounded_comment_and_records_every_entry(tmp_path, monkeypatch):
    blocking, reported = _delta(1500, "blocking"), _delta(1500, "reported")
    assert sum(_size(c.description) for c in blocking + reported) > BODY_LIMIT
    posted = _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    assert len(posted) == 1
    comment = posted[0]["body"]
    assert _size(comment) <= BODY_LIMIT
    assert comment.startswith(posted[0]["marker"])
    assert "Two ways out" in comment
    assert comment.splitlines()[-1].startswith("entries not listed: ")
    assert f"the `contract_listing` record of {_LISTING_FILE}" in comment
    assert comment.endswith(r.reason[r.reason.index("entries not listed"):])  # the reason is the same body

    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["body"] == "hold"
    assert listing["head_sha"] == cycles_log.head_sha(tmp_path)
    assert listing["blocking"] == [_listed(c) for c in blocking]
    assert listing["reported"] == [_listed(c) for c in reported]
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is not None  # the hold itself is unchanged


def test_a_small_hold_lists_every_entry_and_names_no_listing_in_its_comment(tmp_path, monkeypatch):
    blocking, reported = _delta(2, "blocking"), _delta(2, "reported")
    posted = _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    assert "not listed" not in posted[0]["body"] and "not listed" not in r.reason
    assert all(c.description in r.reason for c in blocking + reported)
    # The record is written for every body that carries entries, small ones too.
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1")["blocking"] == [_listed(c) for c in blocking]


def test_a_hold_without_a_verified_head_bounds_its_reason(tmp_path, monkeypatch):
    blocking = _delta(2500, "blocking")
    posted = _bounded_plan_repo(tmp_path, monkeypatch, blocking, [])
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)
    monkeypatch.setattr(final_phase, "_run", _no_push_run())

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    assert posted == []
    assert _size(r.reason) <= BODY_LIMIT
    assert "the head sha could not be read" in r.reason
    assert r.reason.splitlines()[-1].startswith("entries not listed: ")
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert len(listing["blocking"]) == 2500
    assert listing["head_sha"] is None  # `HEAD` is the ref that was read, not a revision that stays put


def test_a_worst_case_stale_acceptance_posts_one_bounded_comment(tmp_path, monkeypatch):
    """The fresh delta and the withdrawn list would each render near the
    limit on their own; the comment joins them and is bounded as a whole."""
    accepted = _delta(700, "blocking", prefix="gone")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=accepted, reported=[],
    ))
    fresh = _delta(700, "blocking", prefix="fresh")
    posted = _bounded_plan_repo(tmp_path, monkeypatch, fresh, [])
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == BLOCKED
    assert len(posted) == 1
    comment = posted[0]["body"]
    assert "plan-contract-stale-acceptance" in posted[0]["marker"]
    assert comment.startswith(posted[0]["marker"])
    assert _size(comment) <= BODY_LIMIT
    assert "was accepted via --accept-plan-change 1 earlier" in comment
    assert "Two ways out" in comment
    assert "withdrawn since the acceptance:" in comment
    count = comment.splitlines()[-1]
    assert "withdrawn" in count and "blocking" in count and _LISTING_FILE in count
    assert _size(r.reason) <= BODY_LIMIT

    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["body"] == "stale_acceptance"
    assert listing["blocking"] == [_listed(c) for c in fresh]
    assert listing["withdrawn"] == [change_entry(c) for c in accepted]  # the unlisted ones included


def test_a_small_stale_acceptance_lists_every_entry_and_no_count_line(tmp_path, monkeypatch):
    accepted = _delta(2, "blocking", prefix="gone")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=accepted, reported=[],
    ))
    fresh = _delta(2, "blocking", prefix="fresh")
    posted = _bounded_plan_repo(tmp_path, monkeypatch, fresh, [])

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == BLOCKED
    assert all(c.description in posted[0]["body"] for c in accepted + fresh)
    assert "not listed" not in posted[0]["body"]


def test_a_large_accepted_delta_posts_a_bounded_acceptance_and_keeps_its_listing(tmp_path, monkeypatch):
    blocking, reported = _delta(1500, "blocking"), _delta(1500, "reported")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=blocking, reported=reported,
    ))
    posted = _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported)

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == MERGED
    assert len(posted) == 1
    comment = posted[0]["body"]
    assert posted[0]["marker"].startswith("<!-- reasona:plan-contract-accepted:")
    assert _size(comment) <= BODY_LIMIT
    assert "accepted this change via --accept-plan-change 1" in comment
    assert "Two ways out" not in comment
    assert comment.splitlines()[-1].startswith("entries not listed: ") and _LISTING_FILE in comment.splitlines()[-1]
    assert _size(r.reason.split("\n", 1)[1]) <= BODY_LIMIT  # the run summary line is the same body

    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None  # the merge cleared it
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["body"] == "acceptance"
    assert listing["blocking"] == [_listed(c) for c in blocking]
    assert listing["reported"] == [_listed(c) for c in reported]


def test_a_still_held_rerun_bounds_its_recorded_list(tmp_path, monkeypatch):
    """A stale acceptance whose fresh delta is reported-only leaves a hold
    whose entries a plain re-run reads back from the ledger."""
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN.replace("Add subtract().", "Add it."))
    head_sha = cycles_log.head_sha(tmp_path)
    reported = _delta(2500, "reported")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="x", head_sha=head_sha, head_blob="y", blocking=[], reported=reported,
    ))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    _fixed_delta(monkeypatch, [], [])
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("a re-run posts nothing"))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    assert "still held" in r.reason
    assert _size(r.reason) <= BODY_LIMIT
    assert "recorded:" in r.reason
    assert "Two ways out" in r.reason
    assert r.reason.splitlines()[-1].startswith("entries not listed: ") and "reported" in r.reason.splitlines()[-1]
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["body"] == "still_held"
    assert listing["recorded"] == [change_entry(c) for c in reported]


def test_a_still_held_rerun_with_no_recorded_entries_keeps_the_earlier_listing(tmp_path, monkeypatch):
    """An acceptance withdrawn to an empty delta: the stale-acceptance body
    listed what was withdrawn, and the re-run's body has no entries of its
    own -- it must not replace that listing with an empty one."""
    accepted = _delta(3, "blocking", prefix="gone")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=accepted, reported=[],
    ))
    posted = _bounded_plan_repo(tmp_path, monkeypatch, [], [])
    first = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )
    assert first.status == BLOCKED and len(posted) == 1
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["withdrawn"] == [change_entry(c) for c in accepted]

    rerun = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert rerun.status == BLOCKED and "still held" in rerun.reason
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1") == listing


def test_a_merged_reason_with_no_verified_head_stays_within_the_limit(tmp_path, monkeypatch):
    """No verified head means no marker to reserve room for, and the merge's
    own line leads the reason: the whole `TailResult.reason` is the bounded
    body."""
    reported = _delta(12000, "reported", width=0)  # one-line entries leave the composer under 14 bytes of slack
    posted = _bounded_plan_repo(tmp_path, monkeypatch, [], reported)
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)
    monkeypatch.setattr(final_phase, "_run", _no_push_run())

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    assert posted == []
    assert r.reason.startswith("squash-merged\n")
    assert _size(r.reason) <= BODY_LIMIT
    assert r.reason.splitlines()[-1].startswith("entries not listed: ")
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["reported"] == [_listed(c) for c in reported]
    assert listing["head_sha"] is None


def test_an_oversized_merge_reason_is_clipped_and_the_reason_stays_within_the_limit(tmp_path, monkeypatch):
    reported = _delta(2500, "reported")
    _bounded_plan_repo(tmp_path, monkeypatch, [], reported)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: (True, "merged: " + "y" * 90_000))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    assert r.reason.startswith("merged: yyy")
    assert "[clipped]" in r.reason
    assert _size(r.reason) <= BODY_LIMIT
    assert r.reason.splitlines()[-1].startswith("entries not listed: ")


def test_a_small_merge_reason_is_kept_whole(tmp_path, monkeypatch):
    _bounded_plan_repo(tmp_path, monkeypatch, [], _delta(3, "reported"))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: (True, "squash-merged"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    assert r.reason.startswith("squash-merged\n")
    assert "[clipped]" not in r.reason


def test_an_oversized_reported_only_delta_never_holds_the_unit(tmp_path, monkeypatch):
    reported = _delta(2500, "reported")
    posted = _bounded_plan_repo(tmp_path, monkeypatch, [], reported)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: (False, "merge refused"))

    first = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert first.status == BLOCKED and first.reason == "merge refused"
    assert len(posted) == 1
    assert _size(posted[0]["body"]) <= BODY_LIMIT
    assert posted[0]["body"].splitlines()[-1].startswith("entries not listed: ")
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None  # information only
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["body"] == "reported"
    assert listing["blocking"] == []
    assert listing["reported"] == [_listed(c) for c in reported]

    # Neither flag reads the listing: with no `contract_hold`, both refuse.
    units = orchestrate.resolve_plan_units(_BASE_PLAN, tmp_path)
    for accept, reject in ((["1"], None), (None, ["1"])):
        with pytest.raises(PlanError, match="no hold record"):
            orchestrate._resolve_plan_change_flags(
                workdir=tmp_path, plan_name="plan", units=units, accept=accept, reject=reject,
                run_scope=None,
            )

    # The merge failed and the unit is re-run: it is not held, and the
    # listing still names every reported entry.
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: (True, "squash-merged"))
    second = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert second.status == MERGED
    assert "still held" not in second.reason
    assert _size(second.reason.split("\n", 1)[1]) <= BODY_LIMIT
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1")["reported"] == [_listed(c) for c in reported]


def test_the_no_merge_reason_is_bounded_and_records_the_listing(tmp_path, monkeypatch):
    blocking, reported = _delta(1500, "blocking"), _delta(1500, "reported")
    _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported)
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))

    r = _tail(tmp_path, plan_path="plan.md", base="base-ref", plan_name="plan")  # merge=False

    assert r.status == PR_OPEN
    assert "merge not requested" in r.reason
    assert _size(r.reason) <= BODY_LIMIT
    assert r.reason.splitlines()[-1].startswith("entries not listed: ")
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert listing["body"] == "no_merge"
    assert listing["head_sha"] == cycles_log.head_sha(tmp_path)
    assert listing["blocking"] == [_listed(c) for c in blocking]
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None


def test_an_oversized_gh_reason_is_clipped_and_the_no_merge_note_stays_whole(tmp_path, monkeypatch):
    blocking, reported = _delta(2, "blocking"), _delta(2, "reported")
    _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"), gh_pr_reason="r" * (FIXED_TEXT_LIMIT * 2))

    r = _tail(tmp_path, plan_path="plan.md", base="base-ref", plan_name="plan")  # merge=False

    assert r.status == PR_OPEN
    assert "[clipped]; merge not requested (pass merge=True to squash-merge)" in r.reason
    assert "r" * FIXED_TEXT_LIMIT not in r.reason
    assert _size(r.reason) <= BODY_LIMIT


def test_a_small_gh_reason_is_kept_whole_before_the_no_merge_note(tmp_path, monkeypatch):
    blocking, reported = _delta(2, "blocking"), _delta(2, "reported")
    _bounded_plan_repo(tmp_path, monkeypatch, blocking, reported)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"), gh_pr_reason="PR created")

    r = _tail(tmp_path, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.reason.startswith("PR created; merge not requested (pass merge=True to squash-merge)")
    assert "[clipped]" not in r.reason


def test_the_no_merge_listing_names_the_head_the_check_read(tmp_path, monkeypatch):
    """HEAD moving after the check read it must not relabel the listing."""
    blocking = _delta(2, "blocking")
    _bounded_plan_repo(tmp_path, monkeypatch, blocking, [])
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))
    read_sha = cycles_log.head_sha(tmp_path)
    real_head_sha, real_read_blob = cycles_log.head_sha, final_phase._read_plan_blob
    state = {"read": False}

    def _read_blob(workdir, rev, path):
        state["read"] = True
        return real_read_blob(workdir, rev, path)

    monkeypatch.setattr(final_phase, "_read_plan_blob", _read_blob)
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: "moved-sha" if state["read"] else real_head_sha(w))

    r = _tail(tmp_path, plan_path="plan.md", base="base-ref", plan_name="plan")  # merge=False

    assert r.status == PR_OPEN
    assert state["read"]
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1")["head_sha"] == read_sha


@pytest.mark.parametrize("merge", [False, True])
def test_an_unverified_head_is_read_once_and_the_listing_records_null(tmp_path, monkeypatch, merge):
    """The caller's captured head read returns `None`; a retry from inside
    the check would succeed. The check must not retry, so it renders the
    symbolic `HEAD` and the listing's `null` matches what was rendered."""
    reported = _delta(2, "reported")
    _bounded_plan_repo(tmp_path, monkeypatch, [], reported)
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))
    monkeypatch.setattr(final_phase, "_run", _no_push_run())
    real_head_sha, real_read_blob = cycles_log.head_sha, final_phase._read_plan_blob
    retries = []

    def _head(w):
        if sys._getframe(1).f_code.co_name == "_plan_contract_diff":
            retries.append(1)
            return real_head_sha(w)
        return None

    head_revs = []

    def _read_blob(workdir, rev, path):
        head_revs.append(rev)
        return real_read_blob(workdir, rev, path)

    monkeypatch.setattr(cycles_log, "head_sha", _head)
    monkeypatch.setattr(final_phase, "_read_plan_blob", _read_blob)

    _tail(tmp_path, merge=merge, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert retries == []
    assert head_revs and head_revs[-1] == "HEAD"
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1")["head_sha"] is None


def test_a_delta_with_no_entries_writes_no_listing(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1") is None


# --- docs/plans/11-plan-self-correction.md PR 2: a hold shows the changed text --

_EXCERPT_INDENT = " " * 6
# The provenance line `_plan_repo()`'s one plan edit renders as.
_PROVENANCE_PATTERN = r"commit: [0-9a-f]{7} edit plan"
_GRAMMAR_BASE = _BASE_PLAN.replace(
    "Add subtract().", "The grammar is optional indent, an optional - bullet marker, then the tag.",
)
_GRAMMAR_HEAD = _GRAMMAR_BASE.replace("optional indent", "indentation required")
_BASE_LINE = "base: … ] The grammar is optional indent, an optional - bullet …"
_HEAD_LINE = "head: … ] The grammar is indentation required, an optional - bullet …"
# The same lines as rendered in a body: `]` is escaped so no link can open across them.
_RENDERED_BASE_LINE = _BASE_LINE.replace("]", "\\]")
_RENDERED_HEAD_LINE = _HEAD_LINE.replace("]", "\\]")


def _assert_excerpt(text: str) -> None:
    assert re.search(
        re.escape("  - PR 1 Items: entry changed\n")
        + f"{_EXCERPT_INDENT}{_PROVENANCE_PATTERN}\n"
        + re.escape(f"{_EXCERPT_INDENT}{_RENDERED_BASE_LINE}\n{_EXCERPT_INDENT}{_RENDERED_HEAD_LINE}"),
        text,
    ), text


def _grammar_repo(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_GRAMMAR_BASE, head_text=_GRAMMAR_HEAD)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))
    return posted


def test_the_blocked_reason_and_the_hold_comment_carry_the_same_excerpt(tmp_path, monkeypatch):
    posted = _grammar_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    _assert_excerpt(r.reason)
    assert len(posted) == 1
    _assert_excerpt(posted[0]["body"])
    assert "Two ways out" in r.reason  # the ways out follow the excerpt
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    (entry,) = record["entries"]
    assert entry["excerpt"] == [_BASE_LINE, _HEAD_LINE]


def test_the_hold_record_identity_is_unchanged_by_the_excerpt(tmp_path, monkeypatch):
    _grammar_repo(tmp_path, monkeypatch)
    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    blocking, reported = diff_contract(_GRAMMAR_BASE, _GRAMMAR_HEAD, "1")
    legacy = [{k: v for k, v in e.items() if k != "excerpt"} for e in record["entries"]]

    assert [plan_contract.entry_identity(e) for e in record["entries"]] == [c.identity for c in blocking + reported]
    assert [plan_contract.entry_identity(e) for e in legacy] == [c.identity for c in blocking + reported]


def test_the_no_merge_reason_carries_the_excerpt(tmp_path, monkeypatch):
    _grammar_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("must not post"))

    r = _tail(tmp_path, plan_path="plan.md", base="base-ref", plan_name="plan")  # merge=False

    assert r.status == PR_OPEN
    _assert_excerpt(r.reason)


def test_the_run_summary_line_and_comment_of_a_reported_only_delta_carry_the_excerpt(tmp_path, monkeypatch):
    head = _BASE_PLAN.replace("- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add a docstring.\n")
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=head)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    expected = (
        rf"  - PR 1 Items: entry added\n{_EXCERPT_INDENT}{_PROVENANCE_PATTERN}\n"
        rf"{_EXCERPT_INDENT}head: - \\\[ \\\] Add a docstring\."
    )
    assert re.search(expected, r.reason) and re.search(expected, posted[0]["body"])
    assert "base: " not in r.reason  # an added Item has no base side


def test_the_acceptance_comment_carries_the_excerpt(tmp_path, monkeypatch):
    posted = _grammar_repo(tmp_path, monkeypatch)
    blocking, reported = diff_contract(_GRAMMAR_BASE, _GRAMMAR_HEAD, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=blocking, reported=reported,
    ))

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == MERGED
    assert posted[0]["marker"].startswith("<!-- reasona:plan-contract-accepted:")
    _assert_excerpt(posted[0]["body"])
    _assert_excerpt(r.reason)


def test_a_still_held_rerun_renders_the_excerpt_from_the_ledger_record(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_GRAMMAR_BASE, head_text=_GRAMMAR_HEAD)
    head_sha = cycles_log.head_sha(tmp_path)
    blocking, reported = diff_contract(_GRAMMAR_BASE, _GRAMMAR_HEAD, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="x", head_sha=head_sha, head_blob="y", blocking=blocking, reported=reported,
    ))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    _fixed_delta(monkeypatch, [], [])  # nothing fresh to block on: the recorded hold is what holds
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("a re-run posts nothing"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED and "still held" in r.reason
    assert f"recorded:\n  - PR 1 Items: entry changed\n{_EXCERPT_INDENT}{_RENDERED_BASE_LINE}" in r.reason
    assert f"{_EXCERPT_INDENT}{_RENDERED_HEAD_LINE}" in r.reason
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1")["recorded"][0]["excerpt"] == [_BASE_LINE, _HEAD_LINE]


def test_a_still_held_rerun_of_a_record_without_excerpts_renders_its_descriptions(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_GRAMMAR_BASE, head_text=_GRAMMAR_HEAD)
    head_sha = cycles_log.head_sha(tmp_path)
    blocking, reported = diff_contract(_GRAMMAR_BASE, _GRAMMAR_HEAD, "1")
    record = build_hold_record(
        base_sha="b", base_blob="x", head_sha=head_sha, head_blob="y", blocking=blocking, reported=reported,
    )
    record["entries"] = [{k: v for k, v in e.items() if k != "excerpt"} for e in record["entries"]]
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", record)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    _fixed_delta(monkeypatch, [], [])
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("a re-run posts nothing"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED and "still held" in r.reason
    assert "recorded:\n  - PR 1 Items: entry changed\n" in r.reason
    assert "base: " not in r.reason and "head: " not in r.reason


def test_a_stale_acceptances_withdrawn_list_renders_the_excerpt_from_the_ledger_record(tmp_path, monkeypatch):
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_GRAMMAR_BASE, head_text=_GRAMMAR_BASE,
        record_base=_GRAMMAR_BASE, record_head=_GRAMMAR_HEAD,
    )

    assert r.status == BLOCKED and merged == []
    assert f"withdrawn since the acceptance:\n  - PR 1 Items: entry changed\n{_EXCERPT_INDENT}{_RENDERED_BASE_LINE}" in r.reason
    assert f"{_EXCERPT_INDENT}{_RENDERED_HEAD_LINE}" in posted[0]["body"]


def test_a_worst_case_stale_acceptance_posts_the_withdrawn_list_without_excerpts_first(tmp_path, monkeypatch):
    """Descriptions fit, excerpts do not: the withdrawn list, last in the
    comment, gives up its excerpts before the fresh delta gives up any."""
    def _entries(count: int, tier: str, prefix: str) -> list[ContractChange]:
        return [
            ContractChange(
                category="unit-manifest", tier=tier, location=f"unit:1:{prefix}#{i}",
                description=f"{prefix} {i:05d}", base_digest=f"b{i}", head_digest=f"h{i}",
                base_value="a" * 700, head_value="b" * 700,
            )
            for i in range(count)
        ]

    accepted = _entries(60, "blocking", "gone")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="stale-base-blob", head_sha="h", head_blob="stale-head-blob",
        blocking=accepted, reported=[],
    ))
    fresh = _entries(30, "blocking", "fresh")
    posted = _bounded_plan_repo(tmp_path, monkeypatch, fresh, [])
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == BLOCKED
    comment = posted[0]["body"]
    assert _size(comment) <= BODY_LIMIT
    assert "not listed" not in comment
    lines = comment.splitlines()

    def _kept(prefix: str) -> list[bool]:
        kept = []
        for i, line in enumerate(lines):
            if not line.startswith(f"  - {prefix}"):
                continue
            block = itertools.takewhile(lambda under: under.startswith(_EXCERPT_INDENT), lines[i + 1:])
            kept.append(any(under.startswith(f"{_EXCERPT_INDENT}base: ") for under in block))
        return kept

    assert _kept("fresh") == [True] * 30
    gone = _kept("gone")
    assert len(gone) == 60 and 0 < sum(gone) < 60
    assert ledger.read_contract_listing(tmp_path, "plan", "pr-1")["withdrawn"] == [change_entry(c) for c in accepted]


def test_an_excerpt_with_an_unclosed_fence_and_comment_leaves_the_ways_out_readable(tmp_path, monkeypatch):
    hostile = _GRAMMAR_BASE.replace("optional indent", "optional ``` indent <!-- never closed")
    _plan_repo(tmp_path, base_text=hostile, head_text=hostile.replace("optional ```", "required ```"))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    for text in (r.reason, posted[0]["body"]):
        assert "```" not in text
        assert text.count("<!--") == text.count("-->") == (1 if text.startswith("<!--") else 0)
        assert "Two ways out" in text


# --- docs/plans/11-plan-self-correction.md PR 3: a hold names the commit behind each change --

_THREE_ITEMS = _BASE_PLAN.replace(
    "- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add add().\n- [ ] Add multiply().\n",
)
_UNATTRIBUTED_LINE = f"{_EXCERPT_INDENT}commit: unattributed"


def _run_git_out(*args, cwd) -> str:
    return subprocess.run(list(args), cwd=str(cwd), check=True, capture_output=True, text=True).stdout


def _sha_of(workdir: Path, rev: str = "HEAD") -> str:
    return _run_git_out("git", "rev-parse", rev, cwd=workdir).strip()


def _provenance_of(workdir: Path, rev: str, subject: str) -> str:
    return f"{_EXCERPT_INDENT}commit: {_sha_of(workdir, rev)[:plan_contract.SHORT_SHA_LENGTH]} {subject}"


def _recording_git(monkeypatch) -> list[list[str]]:
    """Every git command `final_phase._run` is asked for, in order, still run for real."""
    real_run, commands = final_phase._run, []

    def _run(cmd, workdir, **kw):
        commands.append(list(cmd))
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _run)
    return commands


def _three_commit_repo(tmp_path, monkeypatch):
    """Base, then two commits on the plan: the first rewrites the first Item,
    the second appends one."""
    _plan_repo(tmp_path, base_text=_THREE_ITEMS, head_text=_THREE_ITEMS)
    _commit_plan(tmp_path, _THREE_ITEMS.replace("Add subtract().", "Add subtract(), revised."), "Revise the first Item")
    revised = (tmp_path / "plan.md").read_text()
    _commit_plan(tmp_path, revised.replace("Add multiply().\n", "Add multiply().\n- [ ] Add divide().\n"), "Append a fourth Item")
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))
    return posted


def test_the_blocked_reason_and_the_hold_comment_name_the_commit_behind_each_entry(tmp_path, monkeypatch):
    posted = _three_commit_repo(tmp_path, monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    changed = f"  - PR 1 Items: entry changed\n{_provenance_of(tmp_path, 'HEAD~1', 'Revise the first Item')}\n"
    added = f"  - PR 1 Items: entry added\n{_provenance_of(tmp_path, 'HEAD', 'Append a fourth Item')}\n"
    for text in (r.reason, posted[0]["body"]):
        assert changed in text and added in text
        assert "Two ways out" in text
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert [e["provenance"] for e in record["entries"]] == [
        f"commit: {_sha_of(tmp_path, rev)[:7]} {subject}"
        for rev, subject in (("HEAD~1", "Revise the first Item"), ("HEAD", "Append a fourth Item"))
    ]


def test_the_walk_lists_the_plan_commits_on_the_units_own_history_from_the_merge_base(tmp_path, monkeypatch):
    _three_commit_repo(tmp_path, monkeypatch)
    commands = _recording_git(monkeypatch)

    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    listing = [c for c in commands if c[:2] == ["git", "rev-list"]]
    assert listing == [[
        "git", "rev-list", "--reverse", "--first-parent", f"{_sha_of(tmp_path, 'base-ref')}..{_sha_of(tmp_path)}",
        "--", "plan.md",
    ]]


def test_a_still_held_rerun_renders_the_provenance_from_the_ledger_record(tmp_path, monkeypatch):
    _three_commit_repo(tmp_path, monkeypatch)
    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    _fixed_delta(monkeypatch, [], [])  # nothing fresh to block on: the recorded hold is what holds

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED and "still held" in r.reason
    assert f"recorded:\n  - PR 1 Items: entry changed\n{_provenance_of(tmp_path, 'HEAD~1', 'Revise the first Item')}\n" in r.reason
    assert _provenance_of(tmp_path, "HEAD", "Append a fourth Item") in r.reason
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert [e["provenance"] for e in listing["recorded"]] == [e["provenance"] for e in
                                                             ledger.read_contract_hold(tmp_path, "plan", "pr-1")["entries"]]


def test_a_stale_acceptances_fresh_delta_and_withdrawn_list_show_their_provenance(tmp_path, monkeypatch):
    _three_commit_repo(tmp_path, monkeypatch)
    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    withdrawn = {**record["entries"][0], "description": "PR 1 Items: entry withdrawn", "head_digest": "gone"}
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", {
        **record, "base_blob": "stale-base-blob", "head_blob": "stale-head-blob",
        "entries": [*record["entries"], withdrawn],
    })

    r = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )

    assert r.status == BLOCKED
    revised = _provenance_of(tmp_path, "HEAD~1", "Revise the first Item")
    assert f"  - PR 1 Items: entry changed\n{revised}\n" in r.reason  # the fresh delta
    assert f"withdrawn since the acceptance:\n  - PR 1 Items: entry withdrawn\n{revised}" in r.reason  # the record


def _sync_repo(tmp_path, monkeypatch):
    """A unit commit, then main moves (an Item appended after the unit's edit)
    and is merged into the unit the way `sync_main()` does: `base-ref` is main's
    new tip, the merge base the check reads."""
    _plan_repo(tmp_path, base_text=_THREE_ITEMS, head_text=_THREE_ITEMS)
    _run_git("git", "checkout", "-q", "-b", "unit", cwd=tmp_path)
    _commit_plan(tmp_path, _THREE_ITEMS.replace("Add subtract().", "Add subtract(), revised."), "Revise the first Item")
    _run_git("git", "checkout", "-q", "-b", "main-moved", "base-ref", cwd=tmp_path)
    _commit_plan(tmp_path, _THREE_ITEMS.replace("Add multiply().\n", "Add multiply().\n- [ ] Add modulo().\n"), "Main appends an Item")
    _run_git("git", "checkout", "-q", "unit", cwd=tmp_path)
    _run_git("git", "branch", "-f", "base-ref", "main-moved", cwd=tmp_path)
    _run_git("git", "merge", "-q", "-m", "Merge origin/main", "base-ref", cwd=tmp_path)
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: None)


def test_a_change_made_before_a_sync_merge_names_its_own_commit_not_the_merge(tmp_path, monkeypatch):
    _sync_repo(tmp_path, monkeypatch)
    commands = _recording_git(monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    unit_commit = _sha_of(tmp_path, "HEAD^1")
    assert f"  - PR 1 Items: entry changed\n{_EXCERPT_INDENT}commit: {unit_commit[:7]} Revise the first Item\n" in r.reason
    assert "Merge origin/main" not in r.reason and "Main appends an Item" not in r.reason
    walked = [c for c in commands if c[:2] == ["git", "rev-list"]]
    assert len(walked) == 1
    steps = _run_git_out("git", "rev-list", "--first-parent", walked[0][4], "--", "plan.md", cwd=tmp_path).split()
    assert steps == [_sha_of(tmp_path), unit_commit]  # the merge is a step too; main's own commit is not
    assert _sha_of(tmp_path, "main-moved") not in steps


def _skipped(capsys, cause: str) -> None:
    err = capsys.readouterr().err
    assert "plan contract: attribution skipped -- " in err and cause in err, err


def _assert_unchanged_hold(tmp_path, posted, r, *, entries: int = 2) -> None:
    """Every tier and the hold decision as they were: held, recorded, one comment, and every entry unattributed."""
    assert r.status == BLOCKED and "blocking:" in r.reason and "Two ways out" in r.reason
    assert r.reason.count(_UNATTRIBUTED_LINE) == entries
    assert "commit: " + _sha_of(tmp_path)[:7] not in r.reason
    assert len(posted) == 1 and posted[0]["body"].count(_UNATTRIBUTED_LINE) == entries
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert [e["provenance"] for e in record["entries"]] == ["commit: unattributed"] * entries
    blocking, reported = diff_contract(_THREE_ITEMS, (tmp_path / "plan.md").read_text(), "1")
    assert [plan_contract.entry_identity(e) for e in record["entries"]] == [c.identity for c in blocking + reported]


def test_a_delta_past_the_commit_limit_skips_attribution_with_a_console_line(tmp_path, monkeypatch, capsys):
    posted = _three_commit_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(final_phase, "PLAN_STEP_LIMIT", 1)
    reads = []
    real_read = final_phase._read_plan_blob
    monkeypatch.setattr(final_phase, "_read_plan_blob", lambda w, rev, path: reads.append(rev) or real_read(w, rev, path))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    _skipped(capsys, "2 commits changed plan.md, more than the limit of 1")
    _assert_unchanged_hold(tmp_path, posted, r)
    assert len(reads) == 2  # the merge base and the head: no step was read


def test_a_failing_commit_listing_skips_attribution_with_a_console_line(tmp_path, monkeypatch, capsys):
    posted = _three_commit_repo(tmp_path, monkeypatch)
    real_run = final_phase._run

    def _run(cmd, workdir, **kw):
        if cmd[:2] == ["git", "rev-list"]:
            return 128, "", "fatal: bad revision"
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(final_phase, "_run", _run)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    _skipped(capsys, "bad revision")
    _assert_unchanged_hold(tmp_path, posted, r)


def test_a_commit_at_which_the_document_is_absent_skips_attribution_with_a_console_line(tmp_path, monkeypatch, capsys):
    """A delete and re-add: the plan is present at the merge base and at the
    head, and absent at the commit between."""
    _plan_repo(tmp_path, base_text=_THREE_ITEMS, head_text=_THREE_ITEMS)
    _run_git("git", "rm", "-q", "plan.md", cwd=tmp_path)
    _run_git("git", "commit", "-q", "-m", "Delete the plan", cwd=tmp_path)
    _commit_plan(tmp_path, _THREE_ITEMS.replace("Add subtract().", "Add subtract(), revised."), "Restore it, revised")
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    _skipped(capsys, "not read as present")
    _assert_unchanged_hold(tmp_path, posted, r, entries=1)


def test_a_commit_at_which_the_document_is_unreadable_skips_attribution_with_a_console_line(tmp_path, monkeypatch, capsys):
    posted = _three_commit_repo(tmp_path, monkeypatch)
    real_read = final_phase._read_plan_blob
    head_sha = _sha_of(tmp_path)

    def _read(workdir, rev, path):
        if rev == f"{head_sha}^1":
            return final_phase._PlanBlob.UNREADABLE, "git show failed: bad object"
        return real_read(workdir, rev, path)

    monkeypatch.setattr(final_phase, "_read_plan_blob", _read)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    _skipped(capsys, "bad object")
    _assert_unchanged_hold(tmp_path, posted, r)


def test_an_exception_inside_the_walk_is_caught_with_the_same_result(tmp_path, monkeypatch, capsys):
    posted = _three_commit_repo(tmp_path, monkeypatch)

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(plan_contract, "attribute_changes", _boom)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    _skipped(capsys, "RuntimeError: boom")
    _assert_unchanged_hold(tmp_path, posted, r)


def test_a_reported_only_delta_stays_reported_when_attribution_is_skipped(tmp_path, monkeypatch, capsys):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN.replace("- [ ] Add subtract().\n", "- [ ] Add subtract().\n- [ ] Add a docstring.\n"))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: None)
    monkeypatch.setattr(final_phase, "PLAN_STEP_LIMIT", 0)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    _skipped(capsys, "more than the limit of 0")
    assert r.status == MERGED and "reported:" in r.reason
    assert f"  - PR 1 Items: entry added\n{_UNATTRIBUTED_LINE}\n" in r.reason
    assert ledger.read_contract_hold(tmp_path, "plan", "pr-1") is None


def test_an_empty_delta_lists_no_commits_at_all(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)
    commands = _recording_git(monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == MERGED
    assert not [c for c in commands if c[:2] in (["git", "rev-list"], ["git", "log"])]


def test_an_unreadable_side_renders_unattributed_without_walking_commits(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_BASE_PLAN, head_text=_BASE_PLAN)
    _stub(monkeypatch)
    commands = _recording_git(monkeypatch)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="no-such-ref")

    assert r.status == BLOCKED and "could not be read" in r.reason
    assert _UNATTRIBUTED_LINE in r.reason
    assert not [c for c in commands if c[:2] == ["git", "rev-list"]]


def test_a_subject_holding_a_backtick_fence_and_a_comment_renders_inertly(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_THREE_ITEMS, head_text=_THREE_ITEMS)
    _commit_plan(tmp_path, _THREE_ITEMS.replace("Add subtract().", "Add subtract(), revised."), "Fix ``` <!-- never closed")
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    for text in (r.reason, posted[0]["body"]):
        assert "```" not in text and "Fix \\`\\`\\` &lt;!-- never closed" in text
        assert text.count("<!--") == text.count("-->") == (1 if text.startswith("<!--") else 0)
        assert "Two ways out" in text


def test_an_acceptance_recorded_without_provenance_still_matches_and_merges(tmp_path, monkeypatch):
    """A hold recorded before this change carries no provenance; the same
    delta, now attributed, still compares equal to it."""
    r, posted, merged = _accept_run(
        tmp_path, monkeypatch, base_text=_GRAMMAR_BASE, head_text=_GRAMMAR_HEAD,
        record_base=_GRAMMAR_BASE, record_head=_GRAMMAR_HEAD,
    )

    assert r.status == MERGED and merged == [1]
    assert "accepted this change via --accept-plan-change 1" in r.reason
    assert posted[0]["marker"].startswith("<!-- reasona:plan-contract-accepted:")
    assert re.search(rf"  - PR 1 Items: entry changed\n{_EXCERPT_INDENT}{_PROVENANCE_PATTERN}\n", posted[0]["body"])


def test_a_still_held_rerun_of_a_record_without_provenance_renders_its_descriptions(tmp_path, monkeypatch):
    _plan_repo(tmp_path, base_text=_GRAMMAR_BASE, head_text=_GRAMMAR_HEAD)
    head_sha = cycles_log.head_sha(tmp_path)
    blocking, reported = diff_contract(_GRAMMAR_BASE, _GRAMMAR_HEAD, "1")
    ledger.save_contract_hold(tmp_path, "plan", "pr-1", build_hold_record(
        base_sha="b", base_blob="x", head_sha=head_sha, head_blob="y", blocking=blocking, reported=reported,
    ))
    _stub(monkeypatch, pr=("https://github.com/o/r/pull/1", "PR created"))
    _fixed_delta(monkeypatch, [], [])
    monkeypatch.setattr(gh_review, "post_comment", lambda w, **kw: pytest.fail("a re-run posts nothing"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED and "still held" in r.reason
    assert f"recorded:\n  - PR 1 Items: entry changed\n{_EXCERPT_INDENT}{_RENDERED_BASE_LINE}" in r.reason
    assert "commit: " not in r.reason


def test_a_body_over_the_limit_keeps_every_provenance_line_and_drops_excerpts_first(tmp_path, monkeypatch):
    def _entries(count: int) -> list[ContractChange]:
        return [
            ContractChange(
                category="unit-manifest", tier="blocking", location=f"unit:1:files#{i}",
                description=f"entry {i:05d}", base_digest=f"b{i}", head_digest=f"h{i}",
                base_value="a" * 700, head_value="b" * 700,
            )
            for i in range(count)
        ]

    posted = _bounded_plan_repo(tmp_path, monkeypatch, _entries(80), [])
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    comment = posted[0]["body"]
    assert _size(comment) <= BODY_LIMIT and "not listed" not in comment
    assert comment.count(_UNATTRIBUTED_LINE) == 80
    assert 0 < comment.count(f"{_EXCERPT_INDENT}base: ") < 80


# --- docs/plans/11-plan-self-correction.md PR 4: a change made by a final-audit fix is labelled --

_MADE_DURING = "made during the final-audit fix of round 1, cycle 1, by its dispatch or one of its CI-fix rounds"
_ANSWERED = re.compile(r"answer|resolv|address|fixes (?:the )?finding|in response", re.IGNORECASE)
_PLAN_MUST_FIX = {"path": "plan.md", "line": 12, "declined": False}


def _edit_second_item(workdir: Path, subject: str = "Correct the second Item") -> None:
    _commit_plan(workdir, (workdir / "plan.md").read_text().replace("Add add().", "Add add(), corrected."), subject)


def _dispatch_then_ci_fix(workdir: Path) -> None:
    _add_code_file(workdir)  # the fix's own dispatch, which touches no plan
    _edit_second_item(workdir, "Repair the failing gate")  # a CI-fix round of its gate


def _fix_repo(tmp_path, monkeypatch, inside):
    """Base, a plan edit made outside any fix, then `inside(workdir)`'s commits:
    `(posted, pre_fix_head, post_fix_head)` around them."""
    _plan_repo(tmp_path, base_text=_THREE_ITEMS, head_text=_THREE_ITEMS)
    _commit_plan(tmp_path, _THREE_ITEMS.replace("Add subtract().", "Add subtract(), revised."), "Revise the first Item")
    pre = _sha_of(tmp_path)
    inside(tmp_path)
    post = _sha_of(tmp_path)
    _stub(monkeypatch, pr=("https://example.invalid/o/r/pull/1", "PR created"))
    monkeypatch.setattr(gh_review, "owner_repo_from_pr_url", lambda url: ("o", "r"))  # the placeholder host has none
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **_kw: pytest.fail("must not merge"))
    return posted, pre, post


def _record_fix(tmp_path, pre: str, post: str, must_fix: list[dict], *, round_num: int = 1, cycle: int = 1) -> None:
    """A fix as a previous process left it in the ledger."""
    ledger.save_progress(tmp_path, "plan", "pr-1", {final_phase._FINAL_AUDIT_FIXES_KEY: [{
        "round": round_num, "cycle": cycle, "pre_fix_head": pre, "post_fix_head": post, "must_fix": must_fix,
    }]})


def _labelled(locations: str) -> str:
    """The label line as a body renders it: `MUST_FIX`'s underscore escaped."""
    return f"{_EXCERPT_INDENT}{_MADE_DURING}; dispatched for plan-document MUST\\_FIX at {locations}"


def _labels_in(text: str) -> list[str]:
    return [line for line in text.splitlines() if "made during" in line]


def _held_delta_identities(tmp_path) -> None:
    """The recorded hold's identities are the fresh delta's: no label changed them."""
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    blocking, reported = diff_contract(_THREE_ITEMS, (tmp_path / "plan.md").read_text(), "1")
    assert [plan_contract.entry_identity(e) for e in record["entries"]] == [c.identity for c in blocking + reported]


def test_a_commit_made_during_a_recorded_fix_renders_its_label_and_one_outside_it_does_not(tmp_path, monkeypatch):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    inside = _provenance_of(tmp_path, "HEAD", "Correct the second Item")
    outside = _provenance_of(tmp_path, "HEAD~1", "Revise the first Item")
    for text in (r.reason, posted[0]["body"]):
        assert f"  - PR 1 Items: entry changed\n{inside}\n{_labelled('plan.md:12')}\n" in text
        assert f"  - PR 1 Items: entry changed\n{outside}\n{_EXCERPT_INDENT}base: " in text
        assert len(_labels_in(text)) == 1
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    assert [e["fix_label"] for e in record["entries"]] == [
        None, {"round": 1, "cycle": 1, "locations": [{"path": "plan.md", "line": 12, "declined": False}]},
    ]
    assert record["entries"][0]["provenance"].count("\n") == 0 and record["entries"][1]["provenance"].count("\n") == 1
    _held_delta_identities(tmp_path)


def test_a_plan_edit_committed_by_a_ci_fix_round_of_the_fix_renders_the_same_label(tmp_path, monkeypatch):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _dispatch_then_ci_fix)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    repair = _provenance_of(tmp_path, "HEAD", "Repair the failing gate")
    assert f"  - PR 1 Items: entry changed\n{repair}\n{_labelled('plan.md:12')}\n" in r.reason
    assert len(_labels_in(r.reason)) == 1


def test_a_still_held_rerun_and_a_stale_acceptance_render_the_label_from_the_ledger(tmp_path, monkeypatch):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])
    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    record = ledger.read_contract_hold(tmp_path, "plan", "pr-1")
    _fixed_delta(monkeypatch, [], [])  # nothing fresh to block on: the recorded hold is what holds

    still_held = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert still_held.status == BLOCKED and "still held" in still_held.reason
    assert _labelled("plan.md:12") in still_held.reason
    assert len(_labels_in(still_held.reason)) == 1
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    assert [e["fix_label"] for e in listing["recorded"]] == [e["fix_label"] for e in record["entries"]]

    ledger.save_contract_hold(tmp_path, "plan", "pr-1", {**record, "base_blob": "stale", "head_blob": "stale"})
    stale = _tail(
        tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan",
        plan_change_resolution=PlanChangeResolution.ACCEPT,
    )
    assert "withdrawn since the acceptance:" in stale.reason
    assert _labelled("plan.md:12") in stale.reason


def test_a_must_fix_path_with_a_leading_dot_slash_matches_the_plan_path(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [{**_PLAN_MUST_FIX, "path": "./plan.md"}])

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert _labelled("plan.md:12") in r.reason


@pytest.mark.parametrize(
    ("finding", "plan_path", "matches"),
    [
        ("docs/plans/x.md", "docs/plans/x.md", True),
        ("./docs/plans/x.md", "docs/plans/x.md", True),
        ("docs/plans/x.md", "./docs/plans/x.md", True),
        ("docs/./plans/../plans/x.md", "docs/plans/x.md", True),
        ("docs/plans/y.md", "docs/plans/x.md", False),
        ("plans/x.md", "docs/plans/x.md", False),
        ("PR", "docs/plans/x.md", False),
    ],
)
def test_both_paths_are_compared_as_repo_relative_posix_paths(finding, plan_path, matches):
    fix = {"round": 1, "cycle": 1, "must_fix": [{"path": finding, "line": 3, "declined": False}]}

    label = final_phase._fix_label(fix, plan_path)

    assert [loc.line for loc in label.locations] == ([3] if matches else [])
    assert all(loc.path == "docs/plans/x.md" for loc in label.locations)


def test_a_plan_document_must_fix_the_fix_declined_renders_marked_as_declined(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [
        {**_PLAN_MUST_FIX, "declined": True}, {**_PLAN_MUST_FIX, "line": 30},
        {"path": "src/a.py", "line": 1, "declined": True},
    ])

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert _labelled("plan.md:12 (declined), plan.md:30") in r.reason
    assert "plan.md:30 (declined)" not in r.reason and "src/a.py" not in r.reason


def test_a_fix_with_more_plan_locations_than_the_cap_renders_the_rest_as_a_count_within_the_bound(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    lines = list(range(1, plan_contract.FIX_LOCATION_LIMIT + 4))
    _record_fix(tmp_path, pre, post, [{**_PLAN_MUST_FIX, "line": n, "declined": n == 2} for n in lines])
    posted: list[dict] = []
    monkeypatch.setattr(gh_review, "post_comment", _recording_post(posted))

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    shown = ", ".join(f"plan.md:{n}" + (" (declined)" if n == 2 else "") for n in lines[: plan_contract.FIX_LOCATION_LIMIT])
    for text in (r.reason, posted[0]["body"]):
        assert _labelled(shown) + ", and 3 more\n" in text + "\n"
        assert f"plan.md:{lines[plan_contract.FIX_LOCATION_LIMIT]}" not in text
        assert _size(text) <= BODY_LIMIT
    listing = ledger.read_contract_listing(tmp_path, "plan", "pr-1")
    labelled = [e for e in listing["blocking"] if e["fix_label"]]
    assert len(labelled) == 1
    assert labelled[0]["fix_label"]["locations"] == [
        {"path": "plan.md", "line": n, "declined": n == 2} for n in lines
    ]


def test_a_commit_made_outside_any_recorded_fix_renders_its_sha_and_subject_alone(tmp_path, monkeypatch):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _add_code_file)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])
    _edit_second_item(tmp_path)  # after the fix's post_fix_head

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED
    assert "made during" not in r.reason and "made during" not in posted[0]["body"]
    assert f"  - PR 1 Items: entry changed\n{_provenance_of(tmp_path, 'HEAD', 'Correct the second Item')}\n{_EXCERPT_INDENT}base: " in r.reason
    assert all("\n" not in e["provenance"] and e["fix_label"] is None for e in ledger.read_contract_hold(tmp_path, "plan", "pr-1")["entries"])


def test_a_fix_whose_must_fix_named_no_plan_document_path_renders_no_plan_location(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [{"path": "src/a.py", "line": 1, "declined": False}])

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    (label,) = _labels_in(r.reason)
    assert label.strip() == _MADE_DURING
    assert "dispatched for" not in r.reason and "src/a.py" not in r.reason
    entry = ledger.read_contract_hold(tmp_path, "plan", "pr-1")["entries"][1]
    assert entry["fix_label"] == {"round": 1, "cycle": 1, "locations": []}


def test_no_label_says_a_commit_answered_a_finding_in_a_rendered_body(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [{**_PLAN_MUST_FIX, "declined": True}, {**_PLAN_MUST_FIX, "line": 30}])

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    (label,) = _labels_in(r.reason)
    assert not _ANSWERED.search(label), label
    assert "dispatched for" in label and "made during" in label


def test_a_review_checkpoint_saved_after_the_fix_replaces_the_record_and_the_label_goes_with_it(tmp_path, monkeypatch):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])
    ledger.save_progress(tmp_path, "plan", "pr-1", {"phase": "review", "review_cycle": 2})  # what `_checkpoint()` saves

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.status == BLOCKED and "blocking:" in r.reason
    assert "made during" not in r.reason and "made during" not in posted[0]["body"]
    inside = _provenance_of(tmp_path, "HEAD", "Correct the second Item")
    assert f"  - PR 1 Items: entry changed\n{inside}\n{_EXCERPT_INDENT}base: " in r.reason
    assert final_phase._load_final_audit_fixes(tmp_path, "plan", "pr-1") == []


def test_an_unattributed_entry_gets_no_label_though_a_fix_is_recorded(tmp_path, monkeypatch):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])
    monkeypatch.setattr(final_phase, "PLAN_STEP_LIMIT", 1)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    assert r.reason.count(_UNATTRIBUTED_LINE) == 2 and "made during" not in r.reason
    _held_delta_identities(tmp_path)


def test_an_unreadable_fix_record_skips_its_label_with_a_console_line_and_leaves_the_hold_as_it_was(
    tmp_path, monkeypatch, capsys,
):
    posted, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])
    progress = ledger.load_progress(tmp_path, "plan", "pr-1")
    progress[final_phase._FINAL_AUDIT_FIXES_KEY] = [
        {**progress[final_phase._FINAL_AUDIT_FIXES_KEY][0], "pre_fix_head": "0" * 40},  # not in this history
        {"round": "one", "cycle": 1, "pre_fix_head": pre, "post_fix_head": post, "must_fix": []},
        "not a record", {"round": 1, "cycle": 1, "pre_fix_head": pre},
    ]
    ledger.save_progress(tmp_path, "plan", "pr-1", progress)

    r = _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")

    err = capsys.readouterr().err
    assert err.count("plan contract: fix label skipped -- ") == 3  # the unknown head, and two that do not read as a fix
    assert f"git rev-list {'0' * 40}..{post} failed" in err and "a fix record that does not read as one" in err
    assert r.status == BLOCKED and "Two ways out" in r.reason and len(posted) == 1
    assert "made during" not in r.reason
    _held_delta_identities(tmp_path)


def test_the_fix_range_is_listed_once_per_recorded_fix_and_not_at_all_without_one(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _edit_second_item)
    commands = _recording_git(monkeypatch)

    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    assert [c for c in commands if c[:2] == ["git", "rev-list"] and ".." in c[2] and "--first-parent" not in c] == []

    commands.clear()
    _record_fix(tmp_path, pre, post, [_PLAN_MUST_FIX])
    _tail(tmp_path, merge=True, plan_path="plan.md", base="base-ref", plan_name="plan")
    assert [c for c in commands if "--first-parent" not in c and c[:2] == ["git", "rev-list"]] == [
        ["git", "rev-list", f"{pre}..{post}", "--"],
    ]


def test_the_range_of_a_fix_holds_the_commits_after_its_pre_fix_head_up_to_its_post_fix_head(tmp_path, monkeypatch):
    _, pre, post = _fix_repo(tmp_path, monkeypatch, _dispatch_then_ci_fix)
    _commit_plan(tmp_path, (tmp_path / "plan.md").read_text().replace("Add multiply().", "Add multiply(), later."), "After the fix")
    inside = _run_git_out("git", "rev-list", f"{pre}..{post}", cwd=tmp_path).split()

    assert final_phase._fix_commits(tmp_path, {"pre_fix_head": pre, "post_fix_head": post}) == set(inside)
    assert len(inside) == 2
    assert pre not in inside and post in inside and _sha_of(tmp_path) not in inside
    assert final_phase._fix_commits(tmp_path, {"pre_fix_head": post, "post_fix_head": post}) == set()


# --- the fix loop's record ------------------------------------------------------

_FIX_MUST_FIX_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] ./plan.md:12 f\n  || contract: c1\n  || scenario: s\n  || fix: x\n"
    "- [HIGH] src/a.py:1 g\n  || contract: c2\n  || scenario: s\n  || fix: x\n"
    "\nVERDICT: FAIL\n"
)
_OTHER_PROGRESS = {
    "final_audit_clean_sha": "cafe" * 10, "phase": "scan", "review_cycle": 2, "scan_cycle": 1,
    "budget": {"total_used": 3},
}


_FIX_ACCOUNT = "- not fixed: ./plan.md -- the wording is deliberate\n- fixed: src/a.py\n"


def _fix_loop(
    tmp_path, tmp_path_factory, *, commit: bool, cycles: int = 1, progress=None,
    must_fix_text: str = _FIX_MUST_FIX_TEXT, account: str = _FIX_ACCOUNT,
) -> tuple[str, str]:
    """`run_final_audit()` over `cycles` fix cycles, round 2, whose stub dev
    writes `account` (by default it declines `./plan.md` and fixes
    `src/a.py`), committing when `commit`. Returns the head before and after."""
    _init_repo(tmp_path)
    if progress is not None:
        ledger.save_progress(tmp_path, "plan", "pr-1", dict(progress))
    account_path = tmp_path_factory.mktemp("dev") / "dev-out.txt"
    account_path.write_text(account, encoding="utf-8")
    audits: list[int] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, **_):
        if role != "compliance":
            if commit:
                (Path(workdir) / "a.txt").write_text(f"fix {cycle}\n")
                _run_git("git", "add", "-A", cwd=workdir)
                _run_git("git", "commit", "-q", "-m", f"fix {cycle}", cwd=workdir)
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=account_path)
        audits.append(cycle)
        text = PASS_TEXT if len(audits) > cycles else must_fix_text
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    before = _sha_of(tmp_path)
    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
        plan_name="plan", round_num=2,
    )
    assert passed is True, reason
    return before, _sha_of(tmp_path)


def _recorded_fixes(tmp_path) -> list[dict]:
    return final_phase._load_final_audit_fixes(tmp_path, "plan", "pr-1")


def test_a_fix_that_moved_the_head_is_recorded_with_its_heads_and_every_must_fix(tmp_path, tmp_path_factory, rust_dev_prompts):
    before, after = _fix_loop(tmp_path, tmp_path_factory, commit=True)

    assert before != after
    assert _recorded_fixes(tmp_path) == [{
        "round": 2, "cycle": 1, "pre_fix_head": before, "post_fix_head": after,
        "must_fix": [
            {"path": "./plan.md", "line": 12, "declined": True},
            {"path": "src/a.py", "line": 1, "declined": False},
        ],
    }]


def test_every_fix_of_a_round_is_recorded_under_the_one_key(tmp_path, tmp_path_factory, rust_dev_prompts):
    before, after = _fix_loop(tmp_path, tmp_path_factory, commit=True, cycles=2)

    fixes = _recorded_fixes(tmp_path)
    assert [(f["round"], f["cycle"]) for f in fixes] == [(2, 1), (2, 2)]
    assert fixes[0]["pre_fix_head"] == before and fixes[1]["post_fix_head"] == after
    assert fixes[0]["post_fix_head"] == fixes[1]["pre_fix_head"]
    assert list(ledger.load_progress(tmp_path, "plan", "pr-1")) == [final_phase._FINAL_AUDIT_FIXES_KEY]


def test_a_fix_whose_head_did_not_move_writes_no_record(tmp_path, tmp_path_factory, rust_dev_prompts):
    before, after = _fix_loop(tmp_path, tmp_path_factory, commit=False, progress=_OTHER_PROGRESS)

    assert before == after
    assert ledger.load_progress(tmp_path, "plan", "pr-1") == _OTHER_PROGRESS


def test_a_fix_whose_head_could_not_be_read_writes_no_record(tmp_path, tmp_path_factory, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)

    _fix_loop(tmp_path, tmp_path_factory, commit=True, progress=_OTHER_PROGRESS)

    assert ledger.load_progress(tmp_path, "plan", "pr-1") == _OTHER_PROGRESS


@pytest.mark.parametrize(("pre", "post"), [(None, "b" * 40), ("a" * 40, None), (None, None), ("a" * 40, "a" * 40)])
def test_a_fix_missing_a_head_or_holding_one_head_twice_writes_no_record(tmp_path, pre, post):
    ledger.save_progress(tmp_path, "plan", "pr-1", dict(_OTHER_PROGRESS))

    final_phase._save_final_audit_fix(
        tmp_path, "plan", "pr-1", round_num=1, cycle=1, pre_fix_head=pre, post_fix_head=post, must_fix=[], account=[],
    )

    assert ledger.load_progress(tmp_path, "plan", "pr-1") == _OTHER_PROGRESS


def test_a_fix_without_a_plan_name_writes_no_record(tmp_path):
    final_phase._save_final_audit_fix(
        tmp_path, None, "pr-1", round_num=1, cycle=1, pre_fix_head="a" * 40, post_fix_head="b" * 40,
        must_fix=[], account=[],
    )

    assert not (tmp_path / ".reasona").exists()


def test_recording_a_fix_leaves_every_other_progress_key_intact(tmp_path, tmp_path_factory, rust_dev_prompts):
    _fix_loop(tmp_path, tmp_path_factory, commit=True, progress=_OTHER_PROGRESS)

    progress = ledger.load_progress(tmp_path, "plan", "pr-1")
    assert {k: v for k, v in progress.items() if k != final_phase._FINAL_AUDIT_FIXES_KEY} == _OTHER_PROGRESS
    assert progress["final_audit_clean_sha"] == _OTHER_PROGRESS["final_audit_clean_sha"]
    assert len(progress[final_phase._FINAL_AUDIT_FIXES_KEY]) == 1


def test_the_clean_sha_checkpoint_after_a_fix_keeps_the_record(tmp_path):
    final_phase._save_final_audit_fix(
        tmp_path, "plan", "pr-1", round_num=1, cycle=1, pre_fix_head="a" * 40, post_fix_head="b" * 40,
        must_fix=[], account=[],
    )

    final_phase._save_final_audit_clean_sha(tmp_path, "plan", "pr-1", "c" * 40)

    progress = ledger.load_progress(tmp_path, "plan", "pr-1")
    assert progress["final_audit_clean_sha"] == "c" * 40
    assert [f["post_fix_head"] for f in _recorded_fixes(tmp_path)] == ["b" * 40]


def _plan_must_fix_text(*locations: str) -> str:
    return "MUST_FIX:\n" + "".join(
        f"- [HIGH] {location} f\n  || contract: c{n}\n  || scenario: s\n  || fix: x\n"
        for n, location in enumerate(locations)
    ) + "\nVERDICT: FAIL\n"


def test_only_the_path_the_fix_declined_is_marked_declined(tmp_path, tmp_path_factory, rust_dev_prompts):
    _fix_loop(
        tmp_path, tmp_path_factory, commit=True, must_fix_text=_plan_must_fix_text("plan.md:12", "other.md:30"),
        account="- not fixed: plan.md:12 -- the wording is deliberate\n- fixed: other.md:30\n",
    )

    (fix,) = _recorded_fixes(tmp_path)
    assert [(f["path"], f["declined"]) for f in fix["must_fix"]] == [("plan.md", True), ("other.md", False)]


def test_a_decline_naming_a_path_alone_marks_no_finding_among_several_at_that_path(
    tmp_path, tmp_path_factory, rust_dev_prompts,
):
    _fix_loop(
        tmp_path, tmp_path_factory, commit=True, must_fix_text=_plan_must_fix_text("plan.md:12", "plan.md:30"),
        account="- not fixed: plan.md -- the wording is deliberate\n",
    )

    (fix,) = _recorded_fixes(tmp_path)
    assert [f["declined"] for f in fix["must_fix"]] == [False, False]


def test_a_decline_written_at_a_shifted_line_marks_the_one_finding_at_that_path(
    tmp_path, tmp_path_factory, rust_dev_prompts,
):
    _fix_loop(
        tmp_path, tmp_path_factory, commit=True, must_fix_text=_plan_must_fix_text("plan.md:12"),
        account="- not fixed: plan.md:14 -- the wording is deliberate\n",
    )

    (fix,) = _recorded_fixes(tmp_path)
    assert [f["declined"] for f in fix["must_fix"]] == [True]


def test_a_decline_written_at_a_shifted_line_marks_no_finding_among_several_at_that_path(
    tmp_path, tmp_path_factory, rust_dev_prompts,
):
    _fix_loop(
        tmp_path, tmp_path_factory, commit=True, must_fix_text=_plan_must_fix_text("plan.md:12", "plan.md:30"),
        account="- not fixed: plan.md:14 -- the wording is deliberate\n",
    )

    (fix,) = _recorded_fixes(tmp_path)
    assert [f["declined"] for f in fix["must_fix"]] == [False, False]


def test_a_decline_at_the_exact_line_marks_only_that_finding_when_the_other_was_fixed(
    tmp_path, tmp_path_factory, rust_dev_prompts,
):
    _fix_loop(
        tmp_path, tmp_path_factory, commit=True, must_fix_text=_plan_must_fix_text("plan.md:12", "plan.md:30"),
        account="- not fixed: plan.md:12 -- the wording is deliberate\n- fixed: plan.md:30\n",
    )

    (fix,) = _recorded_fixes(tmp_path)
    assert [(f["line"], f["declined"]) for f in fix["must_fix"]] == [(12, True), (30, False)]


def test_a_fixed_finding_at_a_path_is_never_marked_declined_by_a_path_alone_decline(
    tmp_path, tmp_path_factory, rust_dev_prompts,
):
    _fix_loop(
        tmp_path, tmp_path_factory, commit=True, must_fix_text=_plan_must_fix_text("plan.md:12", "plan.md:30"),
        account="- not fixed: plan.md -- the wording is deliberate\n- fixed: plan.md:30\n",
    )

    (fix,) = _recorded_fixes(tmp_path)
    assert [(f["line"], f["declined"]) for f in fix["must_fix"]] == [(12, False), (30, False)]


def _declined(finding_texts, account_lines, index=0) -> bool:
    must_fix = parse_text_contract(_plan_must_fix_text(*finding_texts)).must_fix
    account = [
        final_phase.fix_account.AccountLine(outcome, location, paths=paths, reason=reason)
        for outcome, location, paths, reason in account_lines
    ]
    return final_phase._declined_finding(must_fix[index], must_fix, account)


@pytest.mark.parametrize(
    ("paths", "declined"),
    [(["plan.md"], True), (["other.md", "plan.md"], True), (["other.md"], False), ([], False)],
)
def test_a_declined_line_names_the_one_finding_at_a_path_by_that_path(paths, declined):
    assert _declined(["plan.md:12"], [("not_fixed", "plan.md:14", paths, "r")]) is declined


def test_a_declined_line_without_a_reason_declines_no_finding():
    assert _declined(["plan.md:12"], [("not_fixed", "plan.md", ["plan.md"], None)]) is False


def test_a_fixed_line_and_a_declined_line_for_the_one_finding_at_a_path_mark_nothing():
    account = [("not_fixed", "plan.md:12", ["plan.md"], "r"), ("fixed", "plan.md", ["plan.md"], None)]

    assert _declined(["plan.md:12"], account) is False


def test_a_declined_line_at_the_exact_line_names_one_of_several_findings_at_a_path():
    account = [("not_fixed", "a.md, plan.md:30", ["a.md", "plan.md"], "r")]

    assert [_declined(["plan.md:12", "plan.md:30"], account, index=n) for n in (0, 1)] == [False, True]


def test_a_line_sent_for_two_findings_at_a_path_names_neither():
    account = [("not_fixed", "plan.md:12", ["plan.md"], "r")]

    assert [_declined(["plan.md:12", "plan.md:12"], account, index=n) for n in (0, 1)] == [False, False]


def test_a_line_number_of_another_path_does_not_name_a_finding():
    account = [("not_fixed", "docs/plan.md:12", ["docs/plan.md"], "r")]

    assert _declined(["plan.md:12", "plan.md:30"], account) is False


def test_no_declined_line_declines_no_finding():
    assert _declined(["plan.md:12"], []) is False


@pytest.mark.parametrize("digits", ["9" * 5000, "9" * 10, "1" + "0" * 4999])
def test_an_oversized_line_number_in_a_declined_line_names_no_finding(digits):
    account = [("not_fixed", f"plan.md:{digits}", ["plan.md"], "r")]

    assert [_declined(["plan.md:12", "plan.md:30"], account, index=n) for n in (0, 1)] == [False, False]


def test_a_committed_fix_followed_by_an_unsafe_description_repair_is_still_recorded(
    tmp_path, monkeypatch, rust_dev_prompts,
):
    _init_repo(tmp_path)
    _add_origin(tmp_path)
    _run_git("git", "checkout", "-b", "issue/1-x", cwd=tmp_path)
    held = {"title": "feat: before", "body": _clean_pr_body(1)}
    edits = _gh_seam(monkeypatch, view_title_body=lambda: (0, json.dumps(held), ""))
    real_fake = final_phase._run

    def _mangling_run(cmd, workdir, **kw):
        result = real_fake(cmd, workdir, **kw)
        if cmd[:3] == ["gh", "pr", "edit"]:
            title, body = edits[-1]
            held["title"] = title
            held["body"] = body.replace("Closes #1", "") if title == _DEV_BLOCK_TITLE else body
        return result

    monkeypatch.setattr(final_phase, "_run", _mangling_run)
    monkeypatch.setattr(gh_pr._shell, "run", _mangling_run)
    ledger.save_progress(tmp_path, "plan", "pr-1", dict(_OTHER_PROGRESS))
    before = _sha_of(tmp_path)

    passed, reason, _ = _audit_over_two_fix_cycles(
        tmp_path, _description_fix_block(tmp_path), must_fix_text=MIXED_MUST_FIX_TEXT, commit=True, plan_name="plan",
    )

    assert passed is False and "could not be left in a known state" in reason
    (fix,) = _recorded_fixes(tmp_path)
    assert (fix["round"], fix["cycle"], fix["pre_fix_head"], fix["post_fix_head"]) == (1, 1, before, _sha_of(tmp_path))
    assert fix["pre_fix_head"] != fix["post_fix_head"]
    assert [f["path"] for f in fix["must_fix"]] == ["PR", "src/a.py"]
    progress = ledger.load_progress(tmp_path, "plan", "pr-1")
    assert {k: v for k, v in progress.items() if k != final_phase._FINAL_AUDIT_FIXES_KEY} == _OTHER_PROGRESS


# --- cycle-1-only audit checks ----------------------------------------------

def test_cycle1_checks_ride_only_the_full_audit_cycle():
    """Cycle 2+ confirms the previous cycle's own MUST_FIX and must not hunt
    again -- a check the full audit already ran does not belong there."""
    first = final_phase._audit_cycle_prompt(
        "BASE", cycle=1, prev_must=[], resumed=False,
        pr_meta_state=final_phase._PrMetaState.ABSENT, cycle1_checks="CHECKS\n",
    )
    follow_up = final_phase._audit_cycle_prompt(
        "BASE", cycle=2, prev_must=[], resumed=False,
        pr_meta_state=final_phase._PrMetaState.ABSENT, cycle1_checks="CHECKS\n",
    )
    assert "CHECKS" in first
    assert "CHECKS" not in follow_up


_WIDENED = [{"path": "crates/target-audit/src/sink.rs", "commit": "1b344c08", "cycle": 2}]


def test_widened_files_trailer_asks_the_audit_to_judge_each_file():
    """62-dev, project-e plan 62 PR 13 (2026-09-24): a gh-review fix may now add
    a file to its own `files:`. No reviewer judged that -- the audit
    decides whether each one is needed and within the unit's purpose."""
    trailer = final_phase._widened_files_trailer(_WIDENED)
    assert "crates/target-audit/src/sink.rs" in trailer and "1b344c08" in trailer
    assert "MUST_FIX" in trailer and "revert" in trailer


def test_widened_files_trailer_keeps_a_needed_fix_outside_the_units_purpose():
    """62-dev, project-e plan 62 PR 13 (2026-09-24): the audit reverted a
    gh-review fix for a race PR 8 had introduced, because the fix lay
    outside PR 13's purpose -- and the flaky test then failed on main.
    Only a change the fix does not need is reverted; a needed one outside
    the unit's purpose is kept and reported as ADVISORY."""
    trailer = final_phase._widened_files_trailer(_WIDENED)
    assert "ADVISORY" in trailer
    assert "do not ask for it to be reverted" in trailer


def test_no_widened_files_means_no_trailer():
    assert final_phase._widened_files_trailer([]) == ""


def test_run_final_audit_reads_the_widened_files_from_the_ledger(tmp_path, rust_dev_prompts, monkeypatch):
    from reasona import ledger

    _init_repo(tmp_path)
    ledger.record_widened_files(tmp_path, "plan", "pr-1", ["crates/target-audit/src/sink.rs"], commit="1b344c08", cycle=2)
    monkeypatch.setattr(final_phase, "existing_pr_url", lambda w: None)
    audit_prompts: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        audit_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn, plan_name="plan",
    )

    assert passed is True, reason
    assert "crates/target-audit/src/sink.rs (commit 1b344c08)" in audit_prompts[0]


def test_live_manifest_reads_the_worktrees_widened_entry_and_the_plan_path(tmp_path):
    """What `run_final_stage()` hands gh-review as `FixScope.live`: this
    unit's CURRENT `files:` from the worktree's plan -- not the run's
    startup snapshot -- plus the plan document, where the widening lands."""
    from reasona.plan_compile import PRUnit

    (tmp_path / "docs" / "plans").mkdir(parents=True)
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.write_text(
        "---\nplan: p\npr_units:\n"
        '  - index: "13"\n    title: "x"\n    files: [src/a.rs, src/sink.rs]\n'
        "---\n\n## PR 13: x\n\n- [ ] x\n"
    )
    unit = PRUnit(index="13", title="x", files=["src/a.rs"], section="x")

    read = final_phase._live_manifest(tmp_path, tmp_path, "docs/plans/p.md", unit, "pr-13", "base")

    assert read is not None
    got = read()
    assert "docs/plans/p.md" in got and "src/a.rs" in got


def test_no_plan_means_no_live_manifest(tmp_path):
    from reasona.plan_compile import PRUnit

    unit = PRUnit(index="1", title="x", files=[], section="x")
    assert final_phase._live_manifest(tmp_path, tmp_path, None, unit, "pr-1", "base") is None


# --- the checkpoint's fingerprint after a final-stage fix -----------------------

_ENTRY_PLAN = (
    "---\nplan: p\npr_units:\n"
    '  - index: "1"\n    title: "x"\n    files: [src/a.rs]\n'
    "---\n\n## PR 1: x\n\n- [ ] x\n"
)
_ENTRY_PLAN_PATH = "docs/plans/p.md"
_ENTRY_UNIT = PRUnit(index="1", title="x", files=["src/a.rs"], section="- [ ] x")


def _live_entry(tmp_path) -> tuple[list[str] | None, str | None]:
    """The unit's entry as a resumed run reads it."""
    return _current_unit_manifest(
        workdir=tmp_path, log_workdir=tmp_path, plan_path=str(tmp_path / _ENTRY_PLAN_PATH), pr_index="1",
        stage_name="pr-1", base_branch="base", fallback_files=["src/a.rs"], fallback_section="- [ ] x",
    )


def _resume_reads_a_change(tmp_path) -> bool:
    files, section = _live_entry(tmp_path)
    return _manifest_changed(ledger.load_progress(tmp_path, "plan", "pr-1"), files=files, section=section)


def _entry_repo(tmp_path) -> str:
    """A unit whose plan entry declares only src/a.rs, committed on `base`,
    under a scan checkpoint fingerprinted from that entry. Returns the
    fingerprint."""
    _init_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    plan = tmp_path / _ENTRY_PLAN_PATH
    plan.parent.mkdir(parents=True)
    plan.write_text(_ENTRY_PLAN)
    _run_git("git", "add", "-A", cwd=tmp_path)
    _run_git("git", "commit", "-q", "-m", "add src/a.rs and the plan", cwd=tmp_path)
    _run_git("git", "branch", "base", cwd=tmp_path)
    fingerprint = _manifest_fingerprint(*_live_entry(tmp_path))
    ledger.save_progress(tmp_path, "plan", "pr-1", {"phase": "scan", "manifest_fingerprint": fingerprint})
    return fingerprint


def _widen(workdir: Path) -> None:
    """The fix a final-stage dev makes: declare and create src/b.rs."""
    (workdir / "src" / "b.rs").write_text("new\n")
    plan = workdir / _ENTRY_PLAN_PATH
    plan.write_text(plan.read_text().replace("files: [src/a.rs]", "files: [src/a.rs, src/b.rs]"))
    _run_git("git", "add", "-A", cwd=workdir)
    _run_git("git", "commit", "-q", "-m", "fix: declare src/b.rs", cwd=workdir)


def _edit_code(workdir: Path) -> None:
    """A fix that leaves the plan entry as it was."""
    (workdir / "src" / "a.rs").write_text("fixed\n")
    _run_git("git", "add", "-A", cwd=workdir)
    _run_git("git", "commit", "-q", "-m", "fix: src/a.rs", cwd=workdir)


def _auditing(fix):
    """A `run_role_fn` whose audit reports a MUST_FIX once and whose dev
    applies `fix`."""
    audits: list[int] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, **_):
        if role == "backend":
            fix(Path(workdir))
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        if role == "compliance":
            audits.append(cycle)
        text = MUST_FIX_TEXT if role == "compliance" and len(audits) == 1 else PASS_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    return _fn


def _audit_under_entry(tmp_path, fix) -> None:
    passed, reason, _ = final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_auditing(fix),
        plan_name="plan", base="base",
        entry_fingerprint=final_phase._entry_fingerprint(
            tmp_path, tmp_path, _ENTRY_PLAN_PATH, _ENTRY_UNIT, "pr-1", "base", "plan",
        ),
    )
    assert passed is True, reason


#: project-e plan 66 PR 18: a final-audit fix added two files to its unit's
#: `files:`, the run stopped before the merge, and the resumed run read a
#: contract change since the PR opened -- review, scan and both audits
#: again, 70 minutes.
def test_a_final_audit_fix_that_widens_its_own_files_resumes_under_one_contract(tmp_path, rust_dev_prompts, monkeypatch):
    _entry_repo(tmp_path)
    _stub(monkeypatch, real_audit=True)

    result = run_final_stage(
        workdir=tmp_path, stage_name="pr-1", pr_title="x", unit_type="feat", unit=_ENTRY_UNIT,
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r", cycle_verdict="PASS",
        ship_gate_fn=_ship_fn(), budget=FixBudget(), recurrence=RecurrenceTracker(),
        plan_name="plan", plan_path=_ENTRY_PLAN_PATH, base="base", run_role_fn=_auditing(_widen),
    )

    assert result.status != BLOCKED, result.reason
    assert _live_entry(tmp_path)[0] == ["src/a.rs", "src/b.rs"]
    assert not _resume_reads_a_change(tmp_path)


def test_a_ship_fix_that_widens_its_own_files_resumes_under_one_contract(tmp_path):
    _entry_repo(tmp_path)
    asked = {"n": 0}

    def flaky_ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        asked["n"] += 1
        return _ship_fn(passed=asked["n"] > 1, reason="AC-1 failed")(workdir, stage_name, cycle_verdict=cycle_verdict)

    decision, _changed, _dispatches = final_phase.run_ship_cycle(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), cycle_verdict="PASS",
        ship_gate_fn=flaky_ship_gate, run_role_fn=_auditing(_widen), plan_name="plan",
        entry_fingerprint=final_phase._entry_fingerprint(
            tmp_path, tmp_path, _ENTRY_PLAN_PATH, _ENTRY_UNIT, "pr-1", "base", "plan",
        ),
    )

    assert decision.passed is True, decision.reason
    assert not _resume_reads_a_change(tmp_path)


def test_a_fix_that_leaves_the_entry_alone_leaves_the_checkpoint_alone(tmp_path, rust_dev_prompts):
    fingerprint = _entry_repo(tmp_path)

    _audit_under_entry(tmp_path, _edit_code)

    assert ledger.load_progress(tmp_path, "plan", "pr-1")["manifest_fingerprint"] == fingerprint
    assert not _resume_reads_a_change(tmp_path)


def test_a_checkpoint_under_another_contract_stays_under_it(tmp_path, rust_dev_prompts):
    """A change the checkpoint already missed is not the fix's to carry: the
    resumed run still reviews it."""
    _entry_repo(tmp_path)
    stale = _manifest_fingerprint(["src/a.rs"], "an older section")
    ledger.save_progress(tmp_path, "plan", "pr-1", {"phase": "scan", "manifest_fingerprint": stale})

    _audit_under_entry(tmp_path, _widen)

    assert ledger.load_progress(tmp_path, "plan", "pr-1")["manifest_fingerprint"] == stale
    assert _resume_reads_a_change(tmp_path)


@pytest.mark.parametrize(("plan_path", "plan_name"), [(None, "plan"), (_ENTRY_PLAN_PATH, None)])
def test_no_plan_or_no_ledger_means_no_entry_fingerprint(tmp_path, plan_path, plan_name):
    assert final_phase._entry_fingerprint(tmp_path, tmp_path, plan_path, _ENTRY_UNIT, "pr-1", "base", plan_name) is None


def test_widened_files_trailer_treats_a_weakened_check_as_no_fix():
    trailer = final_phase._widened_files_trailer(_WIDENED)
    assert "weaken" in trailer and "#[ignore]" in trailer


def test_the_audit_warmup_waits_by_the_repo_root_s_run_plan_limits(tmp_path, monkeypatch, rust_dev_prompts):
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("run_plan:\n  exhausted_retry_wait_s: 30\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen = []

    def fake_warm_audit(**kw):
        seen.append(kw["limits"])
        return "audit-session"

    monkeypatch.setattr(final_phase, "_warm_audit_session", fake_warm_audit)

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    final_phase.run_final_audit(
        workdir=tmp_path, repo_workdir=repo, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(), run_role_fn=_fn,
    )

    assert seen[0]["exhausted_retry_wait_s"] == 30


def _audit_finding_text(contract: str) -> str:
    return (
        "MUST_FIX:\n"
        "- [HIGH] src/a.rs:4 parse\n"
        f"  || contract: {contract}\n"
        "  || scenario: s\n"
        "  || fix: f\n"
        "\n"
        "VERDICT: FAIL\n"
    )


def _restating_audit_fn(tmp_path, judge_answer, dev_models, judge_calls):
    """The audit raises one defect, then the same defect in other words,
    then passes; the recurrence judge answers `judge_answer`."""
    contracts = {1: "parse must reject an empty header", 2: "an empty header must not be accepted by parse"}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **kwargs):
        out = Path("/dev/null")
        if role == "compliance":
            text = _audit_finding_text(contracts[cycle]) if cycle in contracts else PASS_TEXT
            result = parse_text_contract(text)
        elif role == recurrence_judge.ROLE:
            judge_calls.append({"model": model, "cycle": cycle, **kwargs})
            out = tmp_path / f"judge-c{cycle}.txt"
            out.write_text(judge_answer)
            result = ReviewResult(role_status=RoleStatus.COMPLETE)
        else:
            dev_models.append(model)
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=out)

    return _fn


def test_a_restated_audit_finding_escalates_the_next_fix(tmp_path, rust_dev_prompts):
    """§3.275 in the final audit's own fix loop: the dev model judges in a
    fresh session, and its pairing escalates the next fix."""
    dev_models, judge_calls = [], []

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(),
        run_role_fn=_restating_audit_fn(tmp_path, '[{"id": "C1", "same_as": ["P1"]}]', dev_models, judge_calls),
    )

    assert [m.model for m in dev_models[:2]] == ["sonnet", "opus"]
    assert [c["model"] for c in judge_calls] == [_RESOLVED["dev"]]
    assert judge_calls[0]["phase"] == "final" and judge_calls[0]["name_scope"] == "r1"
    assert "session_id" not in judge_calls[0]
    from reasona import cycles_log
    judged = [r for r in cycles_log.read_records(tmp_path) if r.get("role") == recurrence_judge.ROLE]
    assert [(r["stage"], r["cycle"]) for r in judged] == [("final", 2)]


def test_an_audit_finding_the_judge_calls_new_is_fixed_by_dev(tmp_path, rust_dev_prompts):
    dev_models, judge_calls = [], []

    final_phase.run_final_audit(
        workdir=tmp_path, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(),
        run_role_fn=_restating_audit_fn(tmp_path, '[{"id": "C1", "same_as": []}]', dev_models, judge_calls),
    )

    assert [m.model for m in dev_models[:2]] == ["sonnet", "sonnet"]
    assert len(judge_calls) == 1


def _round_restating_fn(tmp_path, judge_answer, judge_calls):
    """Round 1's audit raises a defect and round 2's raises it again in
    other words; each round's next cycle and round 3 read clean."""
    state = {"round": 0}
    contracts = {1: "parse must reject an empty header", 2: "an empty header must not be accepted by parse"}

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **kwargs):
        out = Path("/dev/null")
        if role == recurrence_judge.ROLE:
            judge_calls.append({"model": model, "cycle": cycle, **kwargs})
            out = tmp_path / f"judge-{len(judge_calls)}.txt"
            out.write_text(judge_answer)
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=out)
        if role != "compliance":
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=out)
        if cycle == 1:
            state["round"] += 1
        raised = cycle == 1 and state["round"] in contracts
        text = _audit_finding_text(contracts[state["round"]]) if raised else PASS_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text), raw_output_path=out)

    return _fn


def _run_two_restating_rounds(tmp_path, monkeypatch, judge_answer):
    from reasona import cycles_log
    monkeypatch.setattr(final_phase, "run_sync_cycle", lambda **kw: ("ok", "ok", [], False, False))
    judge_calls = []
    _, status, _, reason = final_phase.run_final_phase(
        workdir=tmp_path, stage_name="pr-1", pr_title="t", profile="rust-dev",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        recurrence=RecurrenceTracker(), cycle_verdict="PASS", ship_gate_fn=_ship_fn(),
        run_role_fn=_round_restating_fn(tmp_path, judge_answer, judge_calls), plan_name="plan",
    )
    rows = [r for r in cycles_log.read_records(tmp_path) if r.get("kind") == "round_recurrence"]
    return status, reason, judge_calls, rows


def test_a_round_restating_an_earlier_round_is_recorded_not_blocked(tmp_path, rust_dev_prompts, monkeypatch):
    """§3.275: across final rounds the judge only records. Blocking stays
    on verbatim keys."""
    status, reason, judge_calls, rows = _run_two_restating_rounds(
        tmp_path, monkeypatch, '[{"id": "C1", "same_as": ["P1"]}]',
    )

    assert status == "passed", reason
    assert len(rows) == 1
    row = rows[0]
    assert (row["round"], row["compared"], row["judged"]) == (2, 1, 1)
    assert len(row["restated_keys"]) == 1
    [call] = judge_calls
    assert call["model"] == _RESOLVED["dev"]
    assert (call["phase"], call["name_scope"], call["cycle"]) == ("final", "r2", 0)
    assert "session_id" not in call
    from reasona import cycles_log
    judged = [r for r in cycles_log.read_records(tmp_path) if r.get("role") == recurrence_judge.ROLE]
    assert [(r["stage"], r["cycle"]) for r in judged] == [("final", 0)]


def test_a_round_the_judge_calls_new_is_recorded_with_no_pairing(tmp_path, rust_dev_prompts, monkeypatch):
    status, reason, _, rows = _run_two_restating_rounds(tmp_path, monkeypatch, '[{"id": "C1", "same_as": []}]')

    assert status == "passed", reason
    assert [r["restated_keys"] for r in rows] == [{}]


def test_an_unusable_round_judgment_is_recorded_as_such(tmp_path, rust_dev_prompts, monkeypatch):
    status, reason, _, rows = _run_two_restating_rounds(tmp_path, monkeypatch, "no answer")

    assert status == "passed", reason
    assert [r["restated_keys"] for r in rows] == [None]


# -- the top-level repo's `run_plan:` limits reach the final stage's dispatches --
#
# A unit's own worktree carries no `.reasona/reasona.yml` (§3.58), so a
# dispatch that read its limits there ran on the stock defaults: project-c
# set `dev_dispatch_timeout_s: 7200` and its final-audit fix still timed out at
# 3600s.


def _split_repo(tmp_path):
    """A unit worktree with no config beside a top-level repo whose
    `run_plan:` limits differ from every default."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text(
        "run_plan:\n  dev_dispatch_timeout_s: 9000\n  review_dispatch_timeout_s: 4000\n"
    )
    return worktree, repo


def _capture_limits(monkeypatch, text):
    """Each real dispatch's `limits`, keyed by role, answering `text`."""
    from reasona.agent import dispatch as agent_dispatch
    from tests.conftest import write_result_log

    seen = {}

    def fake(*, role, log_path, limits=None, **_):
        seen[role] = limits
        write_result_log(log_path, text)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake)
    return seen


def test_the_final_audit_dispatch_reads_the_top_level_repo_s_limits(tmp_path, monkeypatch):
    worktree, repo = _split_repo(tmp_path)
    seen = _capture_limits(monkeypatch, PASS_TEXT)

    final_phase.run_final_audit(
        workdir=worktree, repo_workdir=repo, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(),
    )

    assert seen["compliance"]["review_dispatch_timeout_s"] == 4000


def test_the_final_audit_dispatch_without_a_top_level_repo_keeps_the_defaults(tmp_path, monkeypatch):
    worktree, _ = _split_repo(tmp_path)
    seen = _capture_limits(monkeypatch, PASS_TEXT)

    final_phase.run_final_audit(
        workdir=worktree, stage_name="pr-1", pr_title="t",
        profile="rust-dev", resolved=_RESOLVED, rundir=tmp_path / "r",
        budget=FixBudget(), recurrence=RecurrenceTracker(),
    )

    assert seen["compliance"]["review_dispatch_timeout_s"] == 1800


def test_a_ship_fix_dispatch_reads_the_top_level_repo_s_limits(tmp_path, monkeypatch):
    worktree, repo = _split_repo(tmp_path)
    seen = _capture_limits(monkeypatch, "done\n")
    calls = {"n": 0}

    def ship_gate(workdir, stage_name, *, cycle_verdict, log_workdir=None, plan_name=None):
        calls["n"] += 1
        return _ship_fn(passed=calls["n"] > 1, reason="AC-1 failed")(
            workdir, stage_name, cycle_verdict=cycle_verdict
        )

    final_phase.run_ship_cycle(
        workdir=worktree, repo_workdir=repo, stage_name="pr-1", pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        cycle_verdict="PASS", ship_gate_fn=ship_gate,
    )

    assert seen["backend"]["dev_dispatch_timeout_s"] == 9000


def test_a_sync_conflict_fix_dispatch_reads_the_top_level_repo_s_limits(tmp_path, monkeypatch):
    work = _repo_with_conflicting_origin(tmp_path)
    _, repo = _split_repo(tmp_path)
    seen = _capture_limits(monkeypatch, "done\n")

    final_phase.run_sync_cycle(
        workdir=work, repo_workdir=repo, pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(),
    )

    assert seen["backend"]["dev_dispatch_timeout_s"] == 9000
