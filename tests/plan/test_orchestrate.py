import subprocess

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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert not (tmp_path / ".legacy").exists()
    assert not (tmp_path / "legacy.yaml").exists()


def test_a_reviewer_failure_triggers_one_dev_fix_cycle_then_converges(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake_full(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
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

    def fake(*, role, label, prompt, model, result_path, paths, cycle, cwd=None):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r1 = orchestrate.run(str(plan), workdir=tmp_path)
    assert r1.paths.state_path.is_file()
    r2 = orchestrate.run(str(plan), workdir=tmp_path, restart=True)
    assert r2.outcome == "CONVERGED"
