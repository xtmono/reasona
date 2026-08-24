import subprocess
from pathlib import Path

from reasona import session_store
from reasona.agent import dispatch as agent_dispatch
from reasona.agent import warmup as warmup_mod
from reasona.plan import finding_key, orchestrate, roles
from reasona.plan.model_config import ResolvedModel

VALID_PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
    type: feat
    depends_on: []
    files: [src/x.py]
---

## PR 1: Add a feature

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""

TWO_PR_SHARED_FILE_PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "First half"
    type: feat
    depends_on: []
    files: [src/shared.py]
  - index: 2
    title: "Second half"
    type: feat
    depends_on: []
    files: [src/shared.py]
---

## PR 1: First half

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert

## PR 2: Second half

**Items**:
- [ ] do the other thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""

BROKEN_PLAN = VALID_PLAN.replace('title: "Add a feature"', 'title: "Add a feature."').replace(
    "## PR 1: Add a feature\n", "## PR 1: Add a feature.\n"
)

REVIEW_PASS = """=== plan-ralf-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
=== END ==="""

DEV_PASS = """=== plan-ralf-dev RESULT ===
RESULT: PASS
CHANGES: fixed it
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""

DEV_FAIL = """=== plan-ralf-dev RESULT ===
RESULT: FAIL
CHANGES: could not apply the change
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""


def review_fail(desc: str, ref: str | None = None) -> str:
    ref_part = f"{ref} — " if ref else ""
    return f"""=== plan-ralf-review RESULT ===
VERDICT: FAIL
BLOCKING:
- {ref_part}{desc}
NON_BLOCKING:
=== END ==="""


def _no_lint(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)


def _init_git_repo(path):
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "t@t.example"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(path), check=True)


def test_paths_for_uses_reasona_plan_not_tmp_plan_ralf(tmp_path):
    """Renamed from `.tmp/plan-ralf/<plan_name>/` -- a repo that runs both
    reasona and reasona-plan against the same --workdir needs the two
    tools' runtime state to never collide even though they now share the
    same `.reasona/` root (see docs/ARCHITECTURE.md §10); the tool-name
    segment is the disambiguator, reasona keeps `.reasona/dev/`."""
    plan = tmp_path / "my-plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")

    paths = orchestrate.paths_for(str(plan), tmp_path)

    assert paths.rundir == tmp_path / ".reasona" / "log" / "plan" / "my-plan"
    assert paths.state_path == tmp_path / ".reasona" / "log" / "plan" / "my-plan" / "state.json"
    assert not (tmp_path / ".tmp").exists()


def test_converges_with_zero_cycles_when_everything_passes_immediately(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 0


def test_run_never_touches_legacy_yaml(tmp_path, monkeypatch):
    """PR 7 (docs/plans/01-native-agent-provider.md) removes the
    legacy.yaml regen+sync `run()` used to do at the top of every run --
    nothing dispatched through `reasona.agent.dispatch` reads it."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert not (tmp_path / ".legacy").exists()
    assert not (tmp_path / "legacy.yaml").exists()


def test_a_reviewer_failure_triggers_one_dev_fix_cycle_then_converges(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 1


def test_incomplete_when_max_cycles_exhausted_with_a_persistent_finding(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=2)
    assert result.outcome == "INCOMPLETE"
    assert result.cycles == 2
    assert result.remaining_blocking  # C-fix: populated even though the run never reached the final phase


def test_a_draft_with_no_manifest_and_no_pr_headings_aborts_without_any_dispatch(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text("   \n\n", encoding="utf-8")
    called = []
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda **kw: called.append(kw) or "")
    result = orchestrate.run(str(plan), workdir=tmp_path)
    assert result.outcome == "ABORT"
    assert "too empty" in result.reason
    assert called == []


def test_a_missing_plan_file_aborts_cleanly_instead_of_raising(tmp_path):
    result = orchestrate.run(str(tmp_path / "does-not-exist.md"), workdir=tmp_path)
    assert result.outcome == "ABORT"
    assert "not found" in result.reason


def test_a_structurally_broken_draft_gets_one_dev_fix_before_consolidation(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(BROKEN_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    seen = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        seen.append((role, label))
        if role == "dev" and label == "dev":
            paths.plan_file.write_text(VALID_PLAN, encoding="utf-8")
            return DEV_PASS
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert ("dev", "dev") in seen


def test_consolidation_runs_exactly_once_even_across_a_resumed_run(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    consolidate_calls = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            consolidate_calls.append(1)
            return DEV_PASS
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=1)
    assert result.outcome == "INCOMPLETE"
    assert len(consolidate_calls) == 1

    # A resumed run (state.json still on disk, cycle > 0) must NOT re-consolidate.
    result2 = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result2.outcome == "CONVERGED"
    assert len(consolidate_calls) == 1


def test_consolidate_result_fail_is_retried_once_before_abort(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    consolidate_calls = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            consolidate_calls.append(1)
            return DEV_FAIL
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "ABORT"
    assert len(consolidate_calls) == 2
    assert "consolidation" in result.reason


def test_a_persistently_failing_format_only_dev_fix_aborts_after_one_retry(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(BROKEN_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_calls = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if label == "dev":
            dev_calls.append(1)
            return DEV_FAIL  # never actually fixes the plan
        if label == "consolidate":
            return DEV_PASS
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "ABORT"
    # 1 dev dispatch at Setup + (1 attempt + 1 retry) inside _drive_format_gate's
    # first iteration, which raises AbortRun immediately on a persistent dev
    # FAIL rather than burning all 3 gate attempts on a dev that cannot respond.
    assert len(dev_calls) == 3


def test_an_escalated_key_is_dropped_on_the_next_review_cycle(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    desc = "a recurring format nit that never actually gets fixed"
    key = finding_key.make_key(str(plan), None, desc)["key"]

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail(desc)
        if role == "plan_reviewer" and label == "final":
            return REVIEW_PASS
        if role == "dev" and label == "dev" and cycle == 0:
            return f"""=== plan-ralf-dev RESULT ===
RESULT: PASS
CHANGES: escalated the recurring nit
CONFLICT: none
ESCALATED: [key: {key}]
SCOPE: n/a
=== END ==="""
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 1


def test_escalation_drop_reads_the_plan_files_own_open_decisions_keys_even_without_state(tmp_path):
    plan = tmp_path / "plan.md"
    desc = "a recurring format nit"
    key = finding_key.make_key(str(plan), None, desc)["key"]
    text = VALID_PLAN + f"""
## Open decisions (human)

- [key: {key}] A stuck finding.
  - escalated: recurred 2 cycles
"""
    plan.write_text(text, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    # state.escalated_keys is empty -- only the plan file itself carries the key.
    assert st.escalated_keys == []
    assert key in orchestrate._effective_escalated_keys(paths, st)


def test_a_plain_open_decision_without_an_escalated_tag_is_not_an_escalation_drop_key(tmp_path):
    """N-1: SKILL.md scopes escalation drop to `escalated: ... [key: ...]`
    entries only -- a plain human decision that happens to carry its own
    `[key: ...]` (e.g. a repo-scoped path with no line number) must not be
    treated as already-escalated."""
    plan = tmp_path / "plan.md"
    desc = "a plain human decision, never escalated"
    key = finding_key.make_key(str(plan), None, desc)["key"]
    text = VALID_PLAN + f"""
## Open decisions (human)

- [key: {key}] A plain decision, not an escalation.
  - decided: go with option A
"""
    plan.write_text(text, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    assert key not in orchestrate._effective_escalated_keys(paths, st)


def test_final_review_logs_findings_with_their_repo_ref_so_oscillation_can_be_detected(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    desc = "the plan claims X but the code contradicts it"
    ref = "crates/target-core/src/verdict.rs:88"

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        return review_fail(desc, ref=ref)

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    final_model = ResolvedModel(role="final_audit", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.final_review(paths=paths, final_model=final_model, pass_number=1, prior=None, dev_changes=None)

    rec = finding_key.recur(str(paths.plan_file), str(paths.cycles_path), ref, desc)
    assert rec["scope"] == "repo"
    assert rec["recurrence"] >= 1


def test_review_all_logs_demoted_repo_scope_findings_so_codedepth_can_reach_the_boundary(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    calls = {"n": 0}

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        return review_fail(f"a fresh code-level nit #{calls['n']}", ref=f"src/fresh_{calls['n']}.py:1")

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r1 = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=1, prior=None, escalated_keys=set(), dev_changes=None)
    assert r1.blocking == []  # demoted at cycle >= 1, not counted toward the verdict
    assert r1.verdict == "PASS"
    assert len(r1.demoted) == 1

    r2 = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=2, prior=None, escalated_keys=set(), dev_changes=None)
    assert r2.codedepth["boundary_reached"] is True


def _review_fail_lines(*lines: str) -> str:
    body = "\n".join(f"- {ln}" for ln in lines)
    return f"""=== plan-ralf-review RESULT ===
VERDICT: FAIL
BLOCKING:
{body}
NON_BLOCKING:
=== END ==="""


def test_codedepth_boundary_dispatches_one_deferral_entry_to_dev_and_only_once(tmp_path, monkeypatch):
    """A-2: once `boundary_reached` fires, the demoted repo-scope findings
    (dropped from `blocking` by code-scope demotion) must still reach the
    dev as a single collapsed deferral entry -- and that entry must fire
    exactly once for the whole run, never once per remaining cycle."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_prompts = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            return DEV_PASS
        if role == "plan_reviewer":
            # a fresh repo-scoped nit every cycle (never repeats -- the
            # code-detail treadmill) plus a plan-level finding that never
            # gets fixed, so the run stays FAIL through every cycle.
            return _review_fail_lines(
                f"src/fresh_{cycle}.py:1 — a fresh code-level nit at cycle {cycle}",
                "the plan omits an edge case",
            )
        dev_prompts.append(prompt)
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=4)
    assert result.outcome == "INCOMPLETE"

    deferral_hits = [p for p in dev_prompts if "reconciliation depth boundary" in p]
    assert len(deferral_hits) == 1  # fired once, not once per remaining cycle
    # the plan-level finding is untouched by the collapse and keeps
    # reaching the dev on every cycle.
    assert all("the plan omits an edge case" in p for p in dev_prompts)


def test_advisories_are_threaded_into_the_dev_fix_prompt(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(TWO_PR_SHARED_FILE_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    seen_prompts = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            seen_prompts.append(prompt)
            paths.plan_file.write_text(VALID_PLAN, encoding="utf-8")
            return DEV_PASS
        if role == "dev" and label == "consolidate":
            return DEV_PASS
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("missing a negative test")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert any("ADVISORY" in p and "share source" in p for p in seen_prompts)


def test_unaddressed_non_blocking_accumulates_across_review_cycles(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            if cycle == 0:
                return """=== plan-ralf-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
            return """=== plan-ralf-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
- suggestion B
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    st = orchestrate.state_mod.load(result.paths.state_path)
    assert "suggestion A" in st.unaddressed_non_blocking
    assert "suggestion B" in st.unaddressed_non_blocking


def test_an_unkeyable_finding_surfaces_a_warning_in_the_run_result(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("a a a")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert any("tokenize to nothing" in w for w in result.warnings)


def test_dispatch_role_retries_up_to_three_attempts_total_with_the_model_untouched(tmp_path, monkeypatch):
    """PR 6 (docs/plans/01-1-model-spec-parser.md): worker.md:129's bound is
    NOT a single delegated retry -- it is up to 3 attempts total, owned by
    THIS call site (`agent_dispatch.run_role_with_retry`'s own default stays
    0, per `## Open decisions (human)` -> `retry-policy`)."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        calls.append(kw)
        return agent_dispatch.DispatchResult(returncode=124, stderr_tail="timed out")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    result_path = paths.logdir / "never-written.txt"
    text = orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
    )

    assert len(calls) == 3  # up to 3 attempts total, worker.md:129
    assert calls[0]["timeout"] == orchestrate.ROLE_TIMEOUT
    assert all(c["model"] is model for c in calls)  # the model string is never swapped, any attempt
    assert "exit=124" in text
    assert "dispatch failed" in text


def test_dispatch_role_succeeds_on_a_later_attempt_and_the_cycle_continues_normally(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)
    result_path = paths.logdir / "answers-late.txt"

    def fake_run_role(**kw):
        calls.append(kw)
        if len(calls) < 2:
            return agent_dispatch.DispatchResult(returncode=1, stderr_tail="flaked")
        result_path.write_text(DEV_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
    )

    assert len(calls) == 2  # the 2nd attempt answered -- the 3rd is never spent
    dr = roles.parse_dev_result(text)
    assert dr.result == "PASS"
    assert dr.role_status is roles.RoleStatus.COMPLETE


def test_a_present_but_unparseable_result_block_still_retries_instead_of_returning_early(tmp_path, monkeypatch):
    """Reproduces the exact reported gap: a reviewer writes a RESULT block
    to `result_path` on the FIRST attempt, but its `VERDICT:` line is
    rendered `**VERDICT: FAIL**` (bolded) and never matches the parser. The
    artifact EXISTS, so a retry loop that stops on `result_path.exists()`
    alone returns immediately after exactly 1 dispatch -- the bug. Retry
    continuation must be judged on whether the block actually PARSED."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)
    result_path = paths.logdir / "bolded-verdict.txt"

    UNPARSEABLE_VERDICT = """=== plan-ralf-review RESULT ===
**VERDICT: FAIL**
BLOCKING:
- plan.md:9 — a real finding the reviewer actually raised
NON_BLOCKING:
=== END ==="""

    def fake_run_role(**kw):
        calls.append(kw)
        result_path.write_text(UNPARSEABLE_VERDICT, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="plan_reviewer", model="opus", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        role="plan_reviewer", label="review-0", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
    )

    assert len(calls) == 3  # all 3 attempts spent -- the block never became parseable
    r = roles.parse_review_result(text)
    assert r.role_status is roles.RoleStatus.INCONCLUSIVE  # never silently read as a real answer


def test_a_stale_result_path_from_an_earlier_attempt_never_masks_a_failed_retry(tmp_path, monkeypatch):
    """The 1st attempt writes a real (parseable) artifact, then a SECOND,
    independent `dispatch_role()` call re-dispatches the SAME role/label
    (`consolidate()`'s own RESULT-FAIL retry reuses one `result_path`) --
    if the retried attempt crashes before writing anything, the stale file
    from the FIRST call must not be read back as if it were the retry's own
    answer."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    result_path = paths.logdir / "consolidate.result.txt"
    monkeypatch.setattr("time.sleep", lambda s: None)
    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")

    def first_call(**kw):
        result_path.write_text(DEV_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", first_call)
    text1 = orchestrate.dispatch_role(
        role="dev", label="consolidate", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
    )
    assert roles.parse_dev_result(text1).result == "PASS"
    assert result_path.exists()  # the stale file this 2nd call must not trust

    def second_call_never_writes(**kw):
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="crashed before writing")

    monkeypatch.setattr(agent_dispatch, "run_role", second_call_never_writes)
    text2 = orchestrate.dispatch_role(
        role="dev", label="consolidate", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
    )

    dr2 = roles.parse_dev_result(text2)
    assert dr2.role_status is roles.RoleStatus.INCONCLUSIVE  # not the 1st call's stale PASS
    assert "crashed before writing" in text2


def test_a_dev_block_with_an_unreadable_result_line_also_spends_all_three_attempts(tmp_path, monkeypatch):
    """The dev-side twin of the bolded-VERDICT case above: dev writes a full
    block whose `RESULT:` line is `**RESULT: PASS**`, so the artifact EXISTS
    and every other field reads fine. Retry continuation is judged on
    `parsed`, so this must spend the same 3 attempts the review side does --
    and `_require_conclusive_dev()` must then abort as INCONCLUSIVE rather
    than let the fallback `FAIL` be read as dev's real answer."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)
    result_path = paths.logdir / "bolded-result.txt"

    UNPARSEABLE_RESULT = """=== plan-ralf-dev RESULT ===
**RESULT: PASS**
CHANGES: rewrote PR 3's Tests section
CONFLICT: none
ESCALATED: none
SCOPE: substantive
=== END ==="""

    def fake_run_role(**kw):
        calls.append(kw)
        result_path.write_text(UNPARSEABLE_RESULT, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
    )

    assert len(calls) == 3  # same bound the review side gets, not 1
    dr = roles.parse_dev_result(text)
    assert dr.role_status is roles.RoleStatus.INCONCLUSIVE

    try:
        orchestrate._require_conclusive_dev(dr, dev_model=model, what="dev fix produced no readable RESULT block", text=text)
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        reason = str(e)

    assert "INCONCLUSIVE" in reason  # never "dev could not apply the fix"
    assert "could not apply" not in reason


def test_a_marker_halts_the_run_immediately_naming_role_spec_and_marker_with_no_retry(tmp_path, monkeypatch):
    """worker.md:129 item 3: an exhaustion/auth marker never routes through
    the retry above -- it is a hard blocker, detected and acted on at the
    FIRST dispatch, not after burning the remaining attempts."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        calls.append(kw)
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="boom",
            classification=agent_dispatch.DispatchClassification(agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="out_of_credits"),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    result_path = paths.logdir / "never-written.txt"
    try:
        orchestrate.dispatch_role(role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0)
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        reason = str(e)

    assert len(calls) == 1  # no retry attempted
    assert "dev" in reason
    assert "claude:opus:high" in reason  # resolved agent:model:effort spec
    assert "out_of_credits" in reason  # the marker's own verbatim text


def test_a_second_consecutive_empty_dispatch_halts_the_same_way_with_no_marker(tmp_path, monkeypatch):
    """worker.md:129 item 3's other trigger: 2 consecutive empty/garbled
    dispatches on one role is the hard blocker too, even with no marker."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        calls.append(kw)
        count = len(calls)
        kind = agent_dispatch.DispatchKind.MODEL_UNAVAILABLE if count >= 2 else agent_dispatch.DispatchKind.TRANSIENT
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="empty",
            classification=agent_dispatch.DispatchClassification(kind, consecutive_empty=count),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="plan_reviewer", model="sonnet", adapter="claude", effort="medium", source="default")
    result_path = paths.logdir / "never-written.txt"
    try:
        orchestrate.dispatch_role(role="plan_reviewer", label="review-0", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0)
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        reason = str(e)

    assert len(calls) == 2  # halted on the 2nd consecutive empty, 3rd never spent
    assert all(c["model"] is model for c in calls)  # never swapped
    assert "plan_reviewer" in reason
    assert "claude:sonnet:medium" in reason
    assert "2 consecutive" in reason


def test_a_reviewer_with_no_artifact_is_classified_inconclusive_and_dev_is_never_dispatched(tmp_path, monkeypatch):
    """A single configured reviewer whose dispatch never produces a
    readable RESULT block leaves review_all() nothing to act on --
    worker.md:113: do NOT dispatch dev on an inconclusive cycle."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_calls = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "dev":
            if label == "dev":  # the actual fix-cycle dispatch, not consolidation
                dev_calls.append(1)
            return DEV_PASS
        return "the agent produced nothing readable"  # no RESULT block at all

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert result.outcome == "ABORT"
    assert "INCONCLUSIVE" in result.reason
    assert dev_calls == []  # dev fix never dispatched for an inconclusive review cycle
    # never turned into a Finding / an escalation-worthy plan-file entry:
    assert "block-missing" not in plan.read_text(encoding="utf-8")
    assert "## Open decisions (human)" not in plan.read_text(encoding="utf-8")


def test_one_inconclusive_reviewer_out_of_two_still_halts_the_whole_cycle(tmp_path, monkeypatch):
    """dev-ralf's Design-note history for this PR records that "retry once,
    then proceed on whichever reviewers answered" was the FIRST answer to
    `dispatch-failure-disposition` and was explicitly rejected once
    worker.md:113 was read -- the confirmed rule is halt, not relax. A
    silently reduced verdict (computed only from reviewer 1's PASS) could
    drop a real BLOCKING finding reviewer 0 actually raised but whose
    RESULT block failed to parse -- so ANY reviewer left INCONCLUSIVE aborts
    the WHOLE cycle, never just the missing one."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label == "review-0":
            return "the agent produced nothing readable"
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(
        str(plan), workdir=tmp_path, review_flags=["claude:opus:high", "claude:sonnet:high"], max_cycles=8,
    )

    assert result.outcome == "ABORT"
    assert "INCONCLUSIVE" in result.reason
    assert "reviewer 0" in result.reason
    assert "claude:opus:high" in result.reason  # the specific missing reviewer's own spec
    assert "reviewer 1" not in result.reason  # the reviewer that DID answer is not named as missing

    # Control run: both reviewers answer -- converges normally, on the full set.
    plan2 = tmp_path / "plan2.md"
    plan2.write_text(VALID_PLAN, encoding="utf-8")

    def fake_full(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake_full)
    result2 = orchestrate.run(
        str(plan2), workdir=tmp_path, review_flags=["claude:opus:high", "claude:sonnet:high"], max_cycles=8,
    )
    assert result2.outcome == "CONVERGED"
    from reasona.plan import state as state_mod

    st2 = state_mod.load(result2.paths.state_path)
    assert st2.reviewers_answered == st2.reviewers_configured == 2


def test_all_reviewers_inconclusive_aborts_with_the_resolved_specs_named(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer":
            return "nothing readable"
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(
        str(plan), workdir=tmp_path, review_flags=["claude:opus:high", "claude:sonnet:high"], max_cycles=8,
    )
    assert result.outcome == "ABORT"
    assert "INCONCLUSIVE" in result.reason
    assert "claude:opus:high" in result.reason
    assert "claude:sonnet:high" in result.reason


def test_concurrent_reviewers_each_get_their_own_git_worktree(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    plan = repo / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    _no_lint(monkeypatch)
    seen_cwds = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            seen_cwds.append(cwd)
            assert cwd is not None and cwd.is_dir() and cwd != paths.repo_root
            return REVIEW_PASS
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(
        str(plan), workdir=repo, review_flags=["claude:opus:high", "codex:gpt-5.6-sol"], max_cycles=8,
    )
    assert result.outcome == "CONVERGED"
    assert len(seen_cwds) == 2
    assert len(set(seen_cwds)) == 2


def test_make_reviewer_worktree_needs_no_seed_file_at_all(tmp_path):
    """PR 7 (docs/plans/01-native-agent-provider.md): `dispatch_role()` now
    spawns the agent CLI directly with `cwd=wt` -- nothing it runs reads a
    `.legacy/legacy.yaml`, so the worktree carries no seed file even
    when the source repo HAS a `.reasona/legacy-template.yaml` (a stale
    leftover from before this migration) sitting right there to copy."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "plan.md").write_text(VALID_PLAN, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    # Left UNTRACKED, matching every target repo's real .gitignore -- a
    # plain `git worktree add` never carries an untracked file across on
    # its own, which is exactly what makes this test meaningful.
    (repo / ".reasona").mkdir()
    (repo / ".reasona" / "legacy-template.yaml").write_text(
        "role_model_policy:\n  reviewer:\n    provider: claude\n"
    )

    paths = orchestrate.paths_for(str(repo / "plan.md"), repo)
    wt = orchestrate._make_reviewer_worktree(paths, 0)

    assert wt is not None and wt.is_dir()
    assert not (wt / ".reasona").exists()
    assert not (wt / ".legacy").exists()
    assert not (wt / "legacy.yaml").exists()


def test_a_non_git_repo_falls_back_to_sequential_review_dispatch(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    seen_cwds = []

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            seen_cwds.append(cwd)
            return REVIEW_PASS
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(
        str(plan), workdir=tmp_path, review_flags=["claude:opus:high", "codex:gpt-5.6-sol"], max_cycles=8,
    )
    assert result.outcome == "CONVERGED"
    assert seen_cwds == [None, None]  # no worktree isolation attempted -- not a git repo


def test_restart_clears_state_and_reruns_from_scratch(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r1 = orchestrate.run(str(plan), workdir=tmp_path)
    assert r1.paths.state_path.is_file()
    r2 = orchestrate.run(str(plan), workdir=tmp_path, restart=True)
    assert r2.outcome == "CONVERGED"


# ---------------------------------------------------------------------------
# Session reuse (docs/plans/01-2-session-reuse.md PR 6) -- dispatch_role()'s
# own session_role/session_index wiring, exercised with the REAL
# resolve_session()/session_store so a warm-once-then-resume claim is
# actually proven by the store, not merely asserted against a stub.
#
# The confirm+regression prompt text itself (the plan's own "Keep the
# confirm+regression prompt text as it is") is NOT re-tested here:
# reasona/plan/roles.py is untouched by this PR's diff, and
# tests/plan/test_roles.py already pins its content down --
# test_review_prompt_on_cycle_one_appends_confirm_regression_with_prior_findings
# and test_final_review_prompt_pass_two_resumes_with_prior_context both
# assert the restated prior findings appear verbatim. The dev-session test
# below additionally asserts dispatch_role() passes `prompt` through to
# `run_role()` byte-for-byte, session or not, so the session wiring itself
# is proven not to touch prompt content.
# ---------------------------------------------------------------------------


def test_dispatch_role_warms_the_dev_session_once_and_resumes_it_on_a_later_cycle(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    warm_calls = []

    def fake_warm(*, model, workdir, log_path):
        warm_calls.append({"model": model, "workdir": workdir})
        return warmup_mod.WarmupOutcome(ok=True, tool=model.adapter, spec="codex:m:high", session_id="sess-dev")

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    run_role_calls = []

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        log_path = Path(kw["log_path"])
        result_path = log_path.parent / (log_path.stem + ".result.txt")
        result_path.write_text(DEV_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")

    result_c0 = paths.logdir / "dev-c0.result.txt"
    orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_c0, paths=paths, cycle=0,
        session_role=orchestrate.DEV_SESSION_ROLE,
    )
    result_c1 = paths.logdir / "dev-c1.result.txt"
    orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_c1, paths=paths, cycle=1,
        session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(warm_calls) == 1  # warmed once -- the 2nd cycle finds it already in the store
    assert run_role_calls[0]["session_id"] == "sess-dev"
    assert run_role_calls[1]["session_id"] == "sess-dev"  # resumed, not re-warmed
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, orchestrate.DEV_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    )["session_id"] == "sess-dev"
    # dispatch_role() never mutates the prompt it was given, session or not --
    # the confirm+regression restatement (reasona/plan/roles.py, untouched
    # by this PR) reaches the CLI exactly as the caller built it.
    assert run_role_calls[0]["prompt"] == "p"
    assert run_role_calls[1]["prompt"] == "p"


def test_dispatch_role_never_recreates_a_claude_session_on_a_retry_within_the_same_call(tmp_path, monkeypatch):
    """Regression: `new_session` used to be resolved ONCE outside the retry
    loop and passed unchanged to every attempt. `claude` (the plan half's
    own default adapter -- model_config.py's `_DEFAULTS`) is the only
    adapter `resolve_session()` ever returns `new_session=True` for, so a
    retry after an unparseable-but-real attempt 1 used to re-emit
    `--session-id <id>` a SECOND time -- which the claude CLI rejects
    outright ("Session ID ... is already in use", empty output), collapsing
    worker.md's guaranteed 3 attempts to effectively 1 and escalating a
    healthy credential to a false MODEL_UNAVAILABLE abort."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    SESSION_ID = "sess-claude-fixed"
    monkeypatch.setattr(
        warmup_mod, "warm",
        lambda **kw: warmup_mod.WarmupOutcome(ok=True, tool="claude", spec="claude:opus:high", session_id=SESSION_ID),
    )

    UNPARSEABLE_RESULT = """=== plan-ralf-dev RESULT ===
**RESULT: PASS**
CHANGES: rewrote something
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""

    run_role_calls = []

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        log_path = Path(kw["log_path"])
        result_path = log_path.parent / (log_path.stem + ".result.txt")
        # A REAL dispatch every attempt -- `claude`'s own leading
        # `{"type":"system","subtype":"init",...}` event echoes the session
        # id verbatim into the log, the positive evidence the fix keys off.
        log_path.write_text(
            f'{{"type":"system","subtype":"init","session_id":"{SESSION_ID}"}}\n', encoding="utf-8",
        )
        if len(run_role_calls) == 1:
            result_path.write_text(UNPARSEABLE_RESULT, encoding="utf-8")  # real dispatch, unparseable RESULT
        else:
            result_path.write_text(DEV_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    result_path = paths.logdir / "dev-c0.result.txt"
    text = orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
        session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(run_role_calls) == 2  # attempt 1 unparseable, attempt 2 answers -- the 3rd never spent
    assert run_role_calls[0]["session_id"] == SESSION_ID
    assert run_role_calls[0]["new_session"] is True  # attempt 1 CREATES the conversation
    assert run_role_calls[1]["new_session"] is False  # attempt 2 must RESUME, never re-create
    assert run_role_calls[0]["session_id"] == run_role_calls[1]["session_id"]  # the SAME id throughout
    assert roles.parse_dev_result(text).result == "PASS"


def test_dispatch_role_does_not_flip_to_resume_when_the_first_attempt_shows_no_evidence_a_session_was_established(tmp_path, monkeypatch):
    """The guard's other half. `agent/runner.py`'s `_run_pipe()` and its
    siblings always `open(outfile, "w")` BEFORE the child is even spawned
    (and the binary-not-found path still appends a done marker), so a log
    file merely EXISTING is never evidence a conversation was established --
    attempt 1 can leave a real log with no trace of the session id at all
    (a spawn failure, an in-flight auth-token refresh that kills the CLI
    before its own leading `system`/`init` event is ever written). Attempt 2
    must still be allowed to CREATE with `--session-id`, not `--resume` an
    id nothing has ever established."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    SESSION_ID = "sess-claude-fixed"
    monkeypatch.setattr(
        warmup_mod, "warm",
        lambda **kw: warmup_mod.WarmupOutcome(ok=True, tool="claude", spec="claude:opus:high", session_id=SESSION_ID),
    )

    run_role_calls = []

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        log_path = Path(kw["log_path"])
        if len(run_role_calls) == 1:
            # A log EXISTS (matching runner.run()'s own guarantee) but names
            # no session -- the CLI never got far enough to print its own
            # leading init event.
            log_path.write_text("spawn failed: auth token refresh in flight\n", encoding="utf-8")
            return agent_dispatch.DispatchResult(returncode=1, stderr_tail="spawn failed")
        result_path = log_path.parent / (log_path.stem + ".result.txt")
        log_path.write_text(f'{{"type":"system","subtype":"init","session_id":"{SESSION_ID}"}}\n', encoding="utf-8")
        result_path.write_text(DEV_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    result_path = paths.logdir / "dev-c0.result.txt"
    orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
        session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(run_role_calls) == 2
    assert run_role_calls[0]["new_session"] is True
    assert run_role_calls[1]["new_session"] is True  # attempt 1 never reached the CLI -- still safe to create


def test_review_all_warms_two_reviewers_concurrently_in_their_own_worktrees_and_resumes_their_own_sessions(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    plan = repo / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)

    warm_cwds = []

    def fake_warm(*, model, workdir, log_path):
        warm_cwds.append(Path(workdir))
        return warmup_mod.WarmupOutcome(
            ok=True, tool=model.adapter, spec="codex:m:high", session_id=f"sess-{len(warm_cwds)}",
        )

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    run_role_calls = []

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        log_path = Path(kw["log_path"])
        result_path = log_path.parent / (log_path.stem + ".result.txt")
        result_path.write_text(REVIEW_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    reviewers = [
        ResolvedModel(role="review", model="m1", adapter="codex", effort="high", source="default"),
        ResolvedModel(role="review", model="m2", adapter="codex", effort="high", source="default"),
    ]
    result = orchestrate.review_all(
        paths=paths, reviewers=reviewers, cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert result.verdict == "PASS"
    assert len(warm_cwds) == 2  # each reviewer warmed once
    assert len(set(warm_cwds)) == 2  # each in its OWN worktree, never repo_root/paths.workdir
    assert paths.repo_root not in warm_cwds

    entry_1 = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, orchestrate.REVIEW_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    )
    entry_2 = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, orchestrate.REVIEW_SESSION_ROLE, 2, half=orchestrate.SESSION_HALF,
    )
    assert entry_1["session_id"] != entry_2["session_id"]  # a reviewer never resumes another reviewer's session

    by_label_cycle0 = {kw["tracker_key"]: kw["session_id"] for kw in run_role_calls}

    # A LATER cycle must resume each reviewer's own session by id, warming
    # neither reviewer again -- prior only regression-tested cycle 0.
    result2 = orchestrate.review_all(
        paths=paths, reviewers=reviewers, cycle=1,
        prior=[{"verdict": "PASS", "blocking": []}, {"verdict": "PASS", "blocking": []}],
        escalated_keys=set(), dev_changes=None,
    )

    assert result2.verdict == "PASS"
    assert len(warm_cwds) == 2  # still 2 -- no new warmup on cycle 1
    # every cycle-1 call resumed the SAME id its own reviewer used on cycle 0,
    # index-aligned by `tracker_key` ("review-0"/"review-1"), never swapped.
    cycle1_calls = run_role_calls[2:]
    assert len(cycle1_calls) == 2
    for kw in cycle1_calls:
        assert kw["session_id"] == by_label_cycle0[kw["tracker_key"]]
        assert kw["new_session"] is False
    assert {kw["session_id"] for kw in cycle1_calls} == {entry_1["session_id"], entry_2["session_id"]}


def test_final_review_dispatches_with_no_session_and_never_touches_the_store(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    # Pre-seed an entry under the exact key `final_audit` would collide with
    # if it ever read the store, so a real read here would be caught.
    session_store.save_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, agent_dispatch.FINAL_AUDIT_ROLE, 1, "pre-existing",
        tool="claude", model="claude:m:high", warmed_at="2026-08-25T00:00:00Z", half=orchestrate.SESSION_HALF,
    )

    run_role_calls = []
    result_path = paths.logdir / "final-p1.result.txt"  # matches final_review()'s own naming exactly

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        result_path.write_text(REVIEW_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    final_model = ResolvedModel(role="final_audit", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.final_review(paths=paths, final_model=final_model, pass_number=1, prior=None, dev_changes=None)

    assert len(run_role_calls) == 1
    assert run_role_calls[0]["session_id"] == ""  # always fresh, never the pre-seeded id
    assert run_role_calls[0]["new_session"] is False


def test_session_ids_persist_and_are_reused_across_a_driver_restart(tmp_path, monkeypatch):
    """Simulates what a resumed process sees: `paths_for()` recomputed from
    scratch (no in-memory state carried over) still resumes the id the
    prior process warmed and saved to disk."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    monkeypatch.setattr("time.sleep", lambda s: None)

    warm_calls = []

    def fake_warm(*, model, workdir, log_path):
        warm_calls.append(1)
        return warmup_mod.WarmupOutcome(ok=True, tool=model.adapter, spec="codex:m:high", session_id="sess-dev")

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    def _fake_run_role(**kw):
        log_path = Path(kw["log_path"])
        result_path = log_path.parent / (log_path.stem + ".result.txt")
        result_path.write_text(DEV_PASS, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")

    paths1 = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths1)
    orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=paths1.logdir / "dev-c0.result.txt",
        paths=paths1, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    # A brand-new `RunPaths`, exactly what a restarted process re-derives.
    paths2 = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths2)
    text2 = orchestrate.dispatch_role(
        role="dev", label="dev", prompt="p", model=model, result_path=paths2.logdir / "dev-c1.result.txt",
        paths=paths2, cycle=1, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(warm_calls) == 1  # never warmed a 2nd time
    assert roles.parse_dev_result(text2).result == "PASS"


def test_restart_clears_plan_half_session_ids_alongside_other_run_state(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    session_store.save_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, orchestrate.DEV_SESSION_ROLE, 1, "sess-dev",
        tool="codex", model="codex:m:high", warmed_at="2026-08-25T00:00:00Z", half=orchestrate.SESSION_HALF,
    )

    orchestrate.clear_run(paths)

    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, orchestrate.DEV_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    ) is None
    assert not paths.state_path.exists()
    assert not paths.cycles_path.exists()
    assert not paths.draft_orig.exists()


def test_a_warmup_failure_aborts_the_run_naming_the_role_and_resolved_spec(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_warm(*, model, workdir, log_path):
        return warmup_mod.WarmupOutcome(
            ok=False, tool=model.adapter, spec="codex:m:high", reason="warmup exited 1", raw_tail="boom",
        )

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    run_role_calls = []
    monkeypatch.setattr(agent_dispatch, "run_role", lambda **kw: run_role_calls.append(kw))

    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")
    result_path = paths.logdir / "never-written.txt"
    try:
        orchestrate.dispatch_role(
            role="dev", label="dev", prompt="p", model=model, result_path=result_path, paths=paths, cycle=0,
            session_role=orchestrate.DEV_SESSION_ROLE,
        )
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        reason = str(e)

    assert run_role_calls == []  # aborted before spending any of the retry attempts
    assert orchestrate.DEV_SESSION_ROLE in reason
    assert "codex:m:high" in reason  # the resolved spec
    assert "warmup exited 1" in reason
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, orchestrate.DEV_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    ) is None
