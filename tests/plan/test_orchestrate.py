import dataclasses
import json
import pathlib
import shutil
import subprocess
from pathlib import Path

import pytest

from reasona import config_file, plan_history, run_artifacts, session_store
from reasona.agent import dispatch as agent_dispatch
from reasona.agent import warmup as warmup_mod
from reasona.plan import finding_key, orchestrate, roles
from reasona.plan import report as plan_report
from reasona.plan.model_config import ResolvedModel
from tests.conftest import out_for_log


def _group(rundir: Path, stem: str) -> run_artifacts.DispatchGroup:
    """The `DispatchGroup` for a direct `dispatch_role()` test call, built
    FORWARD through the one builder every real call site goes through
    (docs/ARCHITECTURE.md §3.92/§3.93). These tests exercise
    `dispatch_role()`'s retry/session/timeout logic rather than the
    builder's own naming, so `stem` is folded into `model` purely to keep
    two calls from this file distinct -- the actual phase/cycle/kind below
    are arbitrary, valid placeholders. `out_for_log()` is how a fake that
    only sees `log_path` (a real `agent_dispatch.run_role()` fake's own
    kwarg) finds the matching `.out` path under whatever shape the builder
    produces."""
    return run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=rundir, phase="main", cycle="c0", kind="dev", model=f"test:{stem}:high",
        ),
    )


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

def _answer(out_path: Path, text: str) -> None:
    """A fake dispatch's final answer, appended to the log `out_path`
    belongs to, which `dispatch_role()` reads (§3.386): one event in each
    shape the adapters these tests name answer in -- `claude`, `codex` and
    `muse` -- each read only by its own provider. `out_path` is written
    too, for an adapter nobody registered."""
    prefix, _, model = out_path.name.removesuffix(".txt").rpartition("-out_")
    log_path = out_path.parent / f"{prefix}-log_{model}.log"
    events = (
        {"type": "result", "result": text},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"payload_type": "run.terminal.completed", "payload": {"text": text}},
    )
    with log_path.open("a", encoding="utf-8") as log:
        log.writelines(json.dumps(event) + "\n" for event in events)
    out_path.write_text(text, encoding="utf-8")


REVIEW_PASS = """=== reasona-plan-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
=== END ==="""

DEV_PASS = """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed it
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""

DEV_FAIL = """=== reasona-plan-dev RESULT ===
RESULT: FAIL
CHANGES: could not apply the change
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""


def review_fail(desc: str, ref: str | None = None) -> str:
    ref_part = f"{ref} — " if ref else ""
    return f"""=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- {ref_part}{desc}
NON_BLOCKING:
=== END ==="""


def _no_lint(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)


def _init_git_repo(path):
    """A repo with an `origin` whose `main` this one can be branched from.

    `RUN_WORKTREE_BASE` is `origin/main`, so a repo with no remote falls
    through to `setup()`'s run-in-place path and never creates the run
    worktree these tests are about. The remote is a local bare clone --
    nothing here talks to a network.
    """
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "t@t.example"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "root"], cwd=str(path), check=True)

    remote = pathlib.Path(path).parent / f"{pathlib.Path(path).name}.origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=str(path), check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=str(path), check=True)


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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 0


def test_run_reports_progress_to_the_console_as_state_changes(tmp_path, monkeypatch, capsys):
    """refine-plan drove the same dev<->review loop as run-plan with NO
    console output at all -- an operator watching a long `refine-plan`
    invocation saw nothing between start and the final `plan_report`
    summary. `console.report()` calls threaded through `run()` fix that,
    matching `run-plan`'s own per-unit progress lines."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"

    err = capsys.readouterr().err
    assert "[plan]" in err
    assert "dispatching review cycle 0" in err
    assert "review cycle 0 verdict: PASS (BLOCKING 0, NON_BLOCKING 0)" in err
    assert "entering final-audit phase" in err
    assert "converged" in err
    assert "pid=" in err
    assert "max_cycles=8" in err
    assert "1 PR unit(s) declared" in err


def test_run_writes_a_run_meta_file_with_this_processs_pid_and_paths(tmp_path, monkeypatch):
    import os

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    meta_path = tmp_path / ".reasona" / "log" / "plan" / "plan" / "run_meta.json"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["pid"] == os.getpid()
    assert meta["max_cycles"] == 8
    assert meta["repo_root"] == str(tmp_path)


def test_a_reviewer_failure_triggers_one_dev_fix_cycle_then_converges(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 1


def test_a_review_verdict_is_checkpointed_before_dev_fix_starts(tmp_path, monkeypatch):
    """Regression for a resumed run re-dispatching an already-completed
    review: a kill -9 mid dev_fix used to lose the review's own verdict
    entirely (state.json was only saved AFTER dev_fix finished), forcing a
    full reviewer re-dispatch on restart even though `cycles.jsonl` already
    had the FAIL recorded. `state.dev_pending`/`pending_dev_findings` now
    checkpoint the verdict the moment it is computed, before dev_fix is
    ever dispatched."""
    from reasona.plan import state as plan_state

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def crash_before_dev(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer":
            return review_fail("missing a negative test", ref=f"{plan}:9")
        if label == "consolidate":
            return DEV_PASS
        raise RuntimeError("simulated kill -9 mid dev_fix")

    monkeypatch.setattr(orchestrate, "dispatch_role", crash_before_dev)
    try:
        orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
        assert False, "expected the simulated crash to propagate"
    except RuntimeError:
        pass

    st = plan_state.load(tmp_path / ".reasona" / "log" / "plan" / "plan" / "state.json")
    assert st.dev_pending is True
    assert st.cycle == 0
    assert st.phase == "review"
    assert st.pending_dev_findings  # the FAIL verdict's own findings, not lost

    review_calls = []

    def resume(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer":
            review_calls.append((label, cycle))
            return REVIEW_PASS
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", resume)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    # cycle 0's review is never re-dispatched (it was already checkpointed
    # before the crash) -- only cycle 1's review + the final-audit pass.
    assert all(label != "review-0" or c != 0 for label, c in review_calls)
    assert any(label == "review-0" and c == 1 for label, c in review_calls)


def test_incomplete_when_max_cycles_exhausted_with_a_persistent_finding(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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


def test_consolidation_is_given_the_format_gate_advisories(tmp_path, monkeypatch):
    """consolidate runs before any dev fix, the one other place advisories
    reach; an edge over a shared doc is its goal 3 to drop."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    monkeypatch.setattr(
        orchestrate.check_plan, "check",
        lambda path, root=None, exempt=(): {"verdict": "PASS", "violations": [], "advisories": ["an advisory for consolidation"]},
    )
    prompts = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            prompts.append(prompt)
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path, max_cycles=1)
    assert prompts and "- an advisory for consolidation" in prompts[0]


def test_consolidate_result_fail_is_retried_once_before_abort(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    consolidate_calls = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail(desc)
        if role == "plan_reviewer" and label == "final":
            return REVIEW_PASS
        if role == "dev" and label == "dev" and cycle == 0:
            return f"""=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: escalated the recurring nit
CONFLICT: none
ESCALATED: [sig: {finding_key.stamp_key(key)}]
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

- [key: recurring-format-nit] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: {finding_key.stamp_key(key)}]
"""
    plan.write_text(text, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    # state.escalated_keys is empty -- only the plan file itself carries the key.
    assert st.escalated_keys == []
    assert key in orchestrate._effective_escalated_keys(paths, st)


def test_plan_escalated_keys_reads_the_sig_tag_not_the_key_tag(tmp_path):
    plan = tmp_path / "plan.md"
    text = VALID_PLAN + f"""
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: {finding_key.stamp_key('plan-level|foo-bar')}]
"""
    plan.write_text(text, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    assert orchestrate._plan_escalated_keys(paths) == {"plan-level|foo-bar"}


def test_stops_dispatching_once_all_blocking_is_a_human_decision_and_the_last_fix_was_a_no_op(tmp_path, monkeypatch):
    """project-e plan 61: a review kept re-raising the same two BLOCKING findings
    for five cycles running -- both cited an `## Open decisions (human)`
    entry no one had written `decided:` on yet, so dev genuinely had
    nothing to edit each time. `run()` must refuse to dispatch a SECOND
    dev-fix cycle once it already knows the first one changed nothing and
    every remaining BLOCKING item is exactly this kind of human-only
    decision."""
    plan = tmp_path / "plan.md"
    text = VALID_PLAN + (
        "\n## Open decisions (human)\n\n"
        "- [key: my-decision] Needs an author call on retry policy.\n"
    )
    plan.write_text(text, encoding="utf-8")
    entry_line = text.splitlines().index(
        "- [key: my-decision] Needs an author call on retry policy."
    ) + 1
    _no_lint(monkeypatch)
    desc = "Needs a decision [my-decision] before PR 1 can land"
    dev_calls = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail(desc, ref=f"{plan}:{entry_line}")
        if role == "dev" and label == "dev":
            dev_calls.append(cycle)
            return DEV_PASS  # never edits the plan -- only a human can
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert result.outcome == "BLOCKED"
    assert dev_calls == [0]  # cycle 1's review re-raises the same finding; no second dispatch
    assert result.remaining_blocking


def test_a_plan_entrys_signature_alone_drops_the_finding(tmp_path, monkeypatch):
    """End to end with EMPTY run state: the durable half by itself -- an
    `escalated:` entry carrying both tags -- keeps `review_all()` from
    raising the finding its `[sig: ...]` names."""
    plan = tmp_path / "plan.md"
    desc = "a recurring format nit that never actually gets fixed"
    key = finding_key.make_key(str(plan), None, desc)["key"]
    plan.write_text(VALID_PLAN + f"""
## Open decisions (human)

- [key: recurring-format-nit] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: {finding_key.stamp_key(key)}]
""", encoding="utf-8")
    _no_lint(monkeypatch)
    dev_fixes = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail(desc)
        if role == "plan_reviewer":
            return REVIEW_PASS
        if label == "dev":
            dev_fixes.append(cycle)
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert dev_fixes == []


def test_an_entrys_slug_never_drops_a_finding_its_signature_does_not_name(tmp_path):
    """Renaming the entry does not widen the drop: a finding keyed on the
    entry's own slug (`decision|stuck-finding`) is still raised when the
    entry's `[sig: ...]` is a different signature."""
    plan = tmp_path / "plan.md"
    text = VALID_PLAN + f"""
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: {finding_key.stamp_key('plan-level|some-other-signature')}]
"""
    plan.write_text(text, encoding="utf-8")
    line = next(i for i, ln in enumerate(text.splitlines(), 1) if "[key: stuck-finding]" in ln)
    key = finding_key.make_key(str(plan), f"{plan}:{line}", "`[stuck-finding]` keeps recurring")["key"]
    assert key == "decision|stuck-finding"
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    assert not finding_key.covered_by_escalated(key, orchestrate._effective_escalated_keys(paths, st))


def test_plan_escalated_keys_contributes_nothing_when_the_signature_is_missing(tmp_path):
    plan = tmp_path / "plan.md"
    text = VALID_PLAN + """
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
  - escalated: recurred 2 cycles
"""
    plan.write_text(text, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    assert orchestrate._plan_escalated_keys(paths) == set()


def test_record_escalations_reads_the_sig_tag():
    st = orchestrate.state_mod.State(plan_file="p", repo_root="r", plan_name="n", max_cycles=1)
    orchestrate._record_escalations(st, f"[sig: {finding_key.stamp_key('plan-level|foo-bar')}]")
    assert st.escalated_keys == ["plan-level|foo-bar"]
    assert st.key_schema == finding_key.KEY_SCHEMA


def test_record_escalations_drops_a_foreign_schema_value_and_warns():
    st = orchestrate.state_mod.State(plan_file="p", repo_root="r", plan_name="n", max_cycles=1)
    warnings = orchestrate._record_escalations(st, "[sig: k0 plan-level|foo-bar]")
    assert st.escalated_keys == []
    assert st.key_schema == finding_key.KEY_SCHEMA
    assert any("foreign or missing key schema" in w for w in warnings)


#: The two ways a state snapshot's `key_schema` is NOT the current one, and
#: they are not the same case: `""` is every snapshot written before the
#: field existed (the upgrade path), while a recorded FOREIGN id is a run
#: under another release of this field -- a downgrade, or two releases
#: sharing a run directory. A reader that compared ids without also
#: rejecting the empty one, or vice versa, would pass one and fail the
#: other, so both go through every stale-state rule below.
_STALE_STATE_SCHEMAS = ["", "k0"]


@pytest.mark.parametrize("stale_schema", _STALE_STATE_SCHEMAS)
def test_record_escalations_clears_a_list_inherited_under_a_stale_schema(stale_schema):
    st = orchestrate.state_mod.State(
        plan_file="p", repo_root="r", plan_name="n", max_cycles=1,
        escalated_keys=["src/a.py:1"], key_schema=stale_schema,
    )
    orchestrate._record_escalations(st, "none")
    assert st.escalated_keys == []
    assert st.key_schema == finding_key.KEY_SCHEMA


def test_record_escalations_ignores_a_bare_key_tag():
    """The dev's `ESCALATED:` field now reports the signature under
    `[sig: ...]`, never `[key: ...]` -- a value still reported under the old
    tag contributes nothing rather than silently poisoning state with a
    human-readable slug that matches no finding."""
    st = orchestrate.state_mod.State(plan_file="p", repo_root="r", plan_name="n", max_cycles=1)
    orchestrate._record_escalations(st, "[key: plan-level|foo-bar]")
    assert st.escalated_keys == []


def test_a_citation_of_an_escalated_entrys_slug_gets_decision_scope(tmp_path):
    """Once an escalated entry's `[key: ...]` is a kebab-case slug rather
    than a raw signature, `decision_keys_cited()`'s slug-only pattern
    matches a citation of it, so a re-raise gets the reword-proof
    `decision` scope instead of a `plan-level` key a rewording would move."""
    plan = tmp_path / "plan.md"
    text = VALID_PLAN + """
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: plan-level|some-signature]
"""
    plan.write_text(text, encoding="utf-8")
    line = next(i for i, ln in enumerate(text.splitlines(), 1) if "[key: stuck-finding]" in ln)
    key = finding_key.make_key(str(plan), f"{plan}:{line}", "`[stuck-finding]` keeps recurring")
    assert key["scope"] == "decision"
    assert key["key"] == "decision|stuck-finding"


def test_a_plain_open_decision_without_an_escalated_tag_is_not_an_escalation_drop_key(tmp_path):
    """N-1: SKILL.md scopes escalation drop to `escalated: ... [sig: ...]`
    entries only -- a plain human decision whose `[key: ...]` happens to
    spell a finding's key (e.g. a repo-scoped path with no line number) must
    not be treated as already-escalated."""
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return review_fail(desc, ref=ref)

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    final_model = ResolvedModel(role="final_audit", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.final_review(paths=paths, final_model=final_model, pass_number=1, prior=None, dev_changes=None)

    rec = finding_key.recur(str(paths.plan_file), str(paths.cycles_path), ref, desc)
    assert rec["scope"] == "repo"
    assert rec["recurrence"] >= 1


def test_a_symbol_anchored_repo_finding_recurs_across_a_line_move(tmp_path, monkeypatch):
    """`[key: repo-key-anchor]`'s own point: the ref names the same SYMBOL
    both cycles, but the line the finding's own text cites moves (an
    unrelated merge) -- the key still matches, so `_tag_recurrence()` tags
    the second citation ESCALATE."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    ref = "crates/target-core/src/verdict.rs:parse_header"
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        line = 88 if cycle == 0 else 142  # the line moved; the symbol did not
        return review_fail(f"missing null check (line {line})", ref=ref)

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
    review1 = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=1, prior=None, escalated_keys=set(), dev_changes=None)
    # cycle >= 1 code-scope demotion moves a repo-scoped finding out of
    # `.blocking` into `.demoted` -- `run()` feeds both back into
    # `_tag_recurrence()` when the codedepth boundary fires; this test only
    # needs the key, which `review_all()` already computed either way.
    tagged = orchestrate._tag_recurrence(paths, review1.blocking + review1.demoted, set(), cycle=1, phase="review")
    assert tagged[0].key == ref
    assert tagged[0].tag == "ESCALATE"


def test_two_symbols_in_one_file_do_not_recur_as_each_other_end_to_end(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        ref = "crates/target-core/src/verdict.rs:parse_header" if cycle == 0 else "crates/target-core/src/verdict.rs:load_config"
        return review_fail("missing null check", ref=ref)

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
    review1 = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=1, prior=None, escalated_keys=set(), dev_changes=None)
    tagged = orchestrate._tag_recurrence(paths, review1.blocking + review1.demoted, set(), cycle=1, phase="review")
    assert tagged[0].tag != "ESCALATE"


def test_a_repo_ref_carrying_a_line_falls_back_and_warns_through_run(tmp_path, monkeypatch):
    """The fallback warning `review_all()` raises reaches `run()`'s own
    `warnings` -- the one channel `finding_key.append_cycle()` already uses
    for an unkeyable finding, now carrying this substitution too."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            if cycle == 0:
                return review_fail("missing null check", ref="src/config.py:42")  # a LINE, no symbol
            return REVIEW_PASS
        if role == "plan_reviewer" and label == "final":
            return REVIEW_PASS
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert any("falls back" in w for w in result.warnings)


def test_final_reviews_repo_key_fallback_warning_also_reaches_run_warnings(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return REVIEW_PASS
        if role == "plan_reviewer" and label == "final":
            if cycle == 1:
                return review_fail("missing null check", ref="src/config.py:42")  # a LINE, no symbol
            return REVIEW_PASS
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert any("falls back" in w for w in result.warnings)


@pytest.mark.parametrize("stale_schema", _STALE_STATE_SCHEMAS)
def test_effective_escalated_keys_excludes_state_keys_recorded_under_a_stale_schema(tmp_path, stale_schema):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(
        plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name,
        max_cycles=8, escalated_keys=["src/a.py:1"], key_schema=stale_schema,
    )
    assert orchestrate._effective_escalated_keys(paths, st) == set()


def test_effective_escalated_keys_includes_state_keys_recorded_under_the_current_schema(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(
        plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name,
        max_cycles=8, escalated_keys=["src/a.py:foo"], key_schema=finding_key.KEY_SCHEMA,
    )
    assert "src/a.py:foo" in orchestrate._effective_escalated_keys(paths, st)


#: A `state.json` exactly as every release BEFORE the `key_schema` field
#: wrote one: the field is absent, not empty. Written as a literal dict
#: rather than through `state_mod.save()`, which would add the very key
#: these two tests exist to prove is optional.
def _pre_field_snapshot(paths, **overrides) -> dict:
    snapshot = {
        "plan_file": str(paths.plan_file), "repo_root": str(paths.repo_root),
        "plan_name": paths.plan_name, "max_cycles": 8,
        "cycle": 1, "phase": "review", "consolidated": True,
        "reviewer_prior": [{"verdict": "FAIL", "blocking": ["an earlier finding"]}],
        "dev_pending": True, "pending_dev_findings": [],
    }
    snapshot.update(overrides)
    return snapshot


def test_a_state_json_written_before_the_key_schema_field_loads_intact(tmp_path):
    """The half the `key_schema: str = ""` default exists for. A REQUIRED
    field would make `State(**data)` raise on this exact file, which
    `state.load()` turns into "no state yet" -- losing the phase, the
    reviewer context and the checkpointed fix along with the one stale
    field. Every other field must survive, and the schema must read as
    legacy rather than as current."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    pending = [{"ref": "src/config.py:validate_config", "desc": "missing null check",
                "fix": "", "reviewer": 0, "key": "src/config.py:42", "tag": "ESCALATE"}]
    paths.state_path.parent.mkdir(parents=True, exist_ok=True)
    paths.state_path.write_text(
        json.dumps(_pre_field_snapshot(paths, pending_dev_findings=pending)), encoding="utf-8",
    )

    st = orchestrate.state_mod.load(paths.state_path)
    assert st is not None, "a pre-field snapshot must load, never read as `no state yet`"
    assert st.key_schema == ""
    assert st.key_schema != finding_key.KEY_SCHEMA
    assert st.cycle == 1
    assert st.phase == "review"
    assert st.reviewer_prior == [{"verdict": "FAIL", "blocking": ["an earlier finding"]}]
    assert st.dev_pending is True
    assert st.pending_dev_findings == pending


def test_a_resumed_pre_field_snapshots_pending_key_is_recomputed_before_dev_sees_it(tmp_path, monkeypatch):
    """The checkpointed finding carries the key its own release built. Left
    alone it reaches `roles.Finding.line()`, which stamps it as current --
    certifying a string this release cannot produce, for `dev` to copy
    verbatim into a `[sig: ...]` tag. The rest of the checkpoint still has
    to survive: the resumed cycle jumps straight to dev_fix rather than
    re-dispatching the reviewer that already ran."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    paths = orchestrate.paths_for(str(plan), tmp_path)
    desc = "a recurring format nit that never actually gets fixed"
    stale_key = "src/config.py:42"  # a repo key carrying a LINE -- this release builds no such shape
    fresh_key = finding_key.make_key(str(plan), "src/config.py:validate_config", desc)["key"]
    paths.state_path.parent.mkdir(parents=True, exist_ok=True)
    paths.state_path.write_text(json.dumps(_pre_field_snapshot(paths, pending_dev_findings=[
        {"ref": "src/config.py:validate_config", "desc": desc, "fix": "",
         "reviewer": 0, "key": stale_key, "tag": "ESCALATE"},
    ])), encoding="utf-8")

    dispatched, dev_prompts = [], []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        dispatched.append((label, cycle))
        if label == "dev":
            dev_prompts.append(prompt)
            return DEV_PASS
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"

    assert ("review-0", 1) not in dispatched, "the checkpointed review must not be re-dispatched"
    assert dev_prompts, "the resumed cycle still owes its dev fix"
    assert stale_key not in dev_prompts[0]
    assert f"[sig: {finding_key.stamp_key(fresh_key)}]" in dev_prompts[0]
    assert "ESCALATE:" in dev_prompts[0]  # the checkpoint's own tag survives the recompute
    # ... and a symbol-carrying ref recomputes with no substitution to report
    assert not any("loses edit-invariance" in w for w in result.warnings)


def test_a_recomputed_key_that_lands_on_the_fallback_is_named_in_the_same_warning(tmp_path, monkeypatch):
    """`append_cycle()` is the channel that normally reports a repo-scope
    fallback, and a `dev_pending` resume gives it no second chance -- the
    review that raised the finding ran and was logged last run. The
    recompute names the substitution in its OWN warning rather than leaving
    the operator a generic "N recomputed" line, and rather than opening a
    second channel for it."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    paths = orchestrate.paths_for(str(plan), tmp_path)
    desc = "the guard this claim rests on is missing"
    paths.state_path.parent.mkdir(parents=True, exist_ok=True)
    paths.state_path.write_text(json.dumps(_pre_field_snapshot(paths, pending_dev_findings=[
        {"ref": "src/config.py:42", "desc": desc, "fix": "",  # a LINE, not a symbol
         "reviewer": 0, "key": "src/config.py:42", "tag": None},
    ])), encoding="utf-8")

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return DEV_PASS if label == "dev" else REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"

    named = [w for w in result.warnings if "loses edit-invariance" in w]
    assert len(named) == 1, "one channel, not a second warning beside the recompute's own"
    assert desc[:60] in named[0]
    assert "recomputed against the current one" in named[0]


def _disjoint_key(plan) -> str:
    """The key a repo path spelled exactly like the current schema id
    produces -- `k1|<signature>`, the one string a prefix rule could not
    tell from a stamped value, which is why the frame is a SPACE."""
    key = finding_key.make_key(str(plan), f"{finding_key.KEY_SCHEMA}:42", "missing null check")["key"]
    assert key.startswith(f"{finding_key.KEY_SCHEMA}|")
    return key


def test_a_key_shaped_like_the_schema_id_round_trips_through_the_plan_reader(tmp_path):
    plan = tmp_path / "plan.md"
    key = _disjoint_key(plan)
    plan.write_text(VALID_PLAN + f"""
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: {finding_key.stamp_key(key)}]
""", encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    assert orchestrate._plan_escalated_keys(paths) == {key}


def test_a_key_shaped_like_the_schema_id_round_trips_through_the_state_reader(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    key = _disjoint_key(plan)
    st = orchestrate.state_mod.State(plan_file="p", repo_root="r", plan_name="n", max_cycles=1)
    orchestrate._record_escalations(st, f"[sig: {finding_key.stamp_key(key)}]")
    assert st.escalated_keys == [key]


def test_the_same_disjoint_key_presented_unframed_is_rejected_by_both_readers(tmp_path):
    """A legacy value that happens to equal `<KEY_SCHEMA>|<signature>` must
    be REJECTED, never read as a stamped key whose payload is the signature
    alone -- the split is on the first SPACE, and this value carries none."""
    plan = tmp_path / "plan.md"
    key = _disjoint_key(plan)
    plan.write_text(VALID_PLAN + f"""
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
  - escalated: recurred 2 cycles
  - [sig: {key}]
""", encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    assert orchestrate._plan_escalated_keys(paths) == set()

    st = orchestrate.state_mod.State(plan_file="p", repo_root="r", plan_name="n", max_cycles=1)
    warnings = orchestrate._record_escalations(st, f"[sig: {key}]")
    assert st.escalated_keys == []
    assert warnings


def test_a_framed_plan_value_matches_no_bare_key_for_a_reader_without_the_frame(tmp_path):
    """Revert direction, half one: the reverted release reads a `[sig: ...]`
    value WHOLE and compares it against the keys it builds. A framed value
    equals none of them, so the entry behind it re-escalates once -- no
    operator step, and no chance of a wrong match."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    key = finding_key.make_key(str(plan), None, "a recurring format nit")["key"]
    framed = finding_key.stamp_key(key)
    assert framed != key
    assert not finding_key.covered_by_escalated(key, {framed})


def test_a_state_json_written_under_this_schema_is_no_state_yet_to_a_reverted_loader(tmp_path):
    """Revert direction, half two: the reverted `state.load()` builds
    `State(**data)` from a field set with no `key_schema`, so the persisted
    field makes that call raise `TypeError` -- which that loader already
    turns into "no state yet", discarding the snapshot rather than keeping
    a stale escalated key. Stated as the LIMIT it is, not as a safety."""
    paths = orchestrate.paths_for(str(tmp_path / "plan.md"), tmp_path)
    st = orchestrate.state_mod.State(
        plan_file="p", repo_root="r", plan_name="n", max_cycles=8, key_schema=finding_key.KEY_SCHEMA,
    )
    orchestrate.state_mod.save(st, paths.state_path)
    data = json.loads(paths.state_path.read_text(encoding="utf-8"))
    assert "key_schema" in data

    reverted = dataclasses.make_dataclass(
        "RevertedState",
        [(f.name, object, dataclasses.field(default=None))
         for f in dataclasses.fields(orchestrate.state_mod.State) if f.name != "key_schema"],
    )
    with pytest.raises(TypeError):
        reverted(**data)

    # ... and that raise is what the loader already reads as "no state yet",
    # which is the behaviour the limit above rests on.
    unknown = dict(data, a_field_no_release_defines=1)
    paths.state_path.write_text(json.dumps(unknown), encoding="utf-8")
    assert orchestrate.state_mod.load(paths.state_path) is None


@pytest.mark.parametrize("stale_schema", _STALE_STATE_SCHEMAS)
def test_run_warns_once_when_resumed_state_escalated_keys_are_under_a_stale_schema(tmp_path, monkeypatch, stale_schema):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    paths = orchestrate.paths_for(str(plan), tmp_path)
    st = orchestrate.state_mod.State(
        plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name,
        max_cycles=8, consolidated=True, escalated_keys=["src/a.py:1"], key_schema=stale_schema,
    )
    orchestrate.state_mod.save(st, paths.state_path)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert sum("recorded under key schema" in w for w in result.warnings) == 1


def test_review_all_logs_demoted_repo_scope_findings_so_codedepth_can_reach_the_boundary(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        return review_fail(f"a fresh code-level nit #{calls['n']}", ref=f"src/fresh_{calls['n']}.py:1")

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r1 = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=1, prior=None, escalated_keys=set(), dev_changes=None)
    assert r1.blocking == []  # demoted at cycle >= 1, not counted toward the verdict
    assert r1.verdict == "PASS"
    assert len(r1.demoted) == 1

    r2 = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=2, prior=None, escalated_keys=set(), dev_changes=None)
    assert r2.codedepth["boundary_reached"] is True


#: `confirm_regression.md` says to prefix a finding `REGRESSION:` without
#: saying where, and the RESULT line already opens with the ref. A reviewer
#: on project-d plan 07 wrote the tag after the ref; the finding was
#: demoted and the cycle passed with a real plan defect in it.
@pytest.mark.parametrize("line", [
    "REGRESSION: src/labels.py:find — the fix left masked input unmatched",
    "src/labels.py:find — REGRESSION: the fix left masked input unmatched",
    "src/labels.py:find — regression: the fix left masked input unmatched",
])
def test_a_regression_tag_keeps_a_repo_finding_blocking_wherever_it_is_written(tmp_path, monkeypatch, line):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return _review_fail_lines(line)

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r = orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=2, prior=None, escalated_keys=set(), dev_changes=None)
    assert r.verdict == "FAIL"
    assert [(f.ref, f.desc, f.tag) for f in r.blocking] == [
        ("src/labels.py:find", "the fix left masked input unmatched", "REGRESSION"),
    ]
    assert r.demoted == []


def test_regression_named_inside_a_description_is_not_a_tag():
    f = orchestrate._parse_finding("src/labels.py:find — a REGRESSION: test would catch this", 0)
    assert f.tag is None
    assert f.desc == "a REGRESSION: test would catch this"


def _review_fail_lines(*lines: str) -> str:
    body = "\n".join(f"- {ln}" for ln in lines)
    return f"""=== reasona-plan-review RESULT ===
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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
    # PR 1 item 1: a code-scope-demoted finding (present at cycle 1, before
    # the boundary fires) is never threaded into the dev-fix prompt's
    # NON_BLOCKING block -- only a reviewer's own `r.non_blocking` items are.
    assert not any("(code-scope demoted)" in p for p in dev_prompts)


def test_codedepth_boundary_keeps_a_regression_finding_for_dev(tmp_path, monkeypatch):
    """A `REGRESSION:` repo finding stays blocking (§3.286); the collapse at
    the boundary folds only the code-detail findings, never that one."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_prompts = []
    regression = "REGRESSION: the split dropped src/scan_set.py from PR 1 files"

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            return DEV_PASS
        if role == "plan_reviewer":
            lines = [f"src/fresh_{cycle}.py:1 — a fresh code-level nit at cycle {cycle}"]
            if cycle >= 1:
                lines.append(f"src/scan_set.py:build — {regression}")
            return _review_fail_lines(*lines)
        dev_prompts.append(prompt)
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path, max_cycles=4)

    boundary = [p for p in dev_prompts if "reconciliation depth boundary" in p]
    assert len(boundary) == 1
    assert "dropped src/scan_set.py" in boundary[0]
    assert "a fresh code-level nit" not in boundary[0]


def test_advisories_are_threaded_into_the_dev_fix_prompt(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(TWO_PR_SHARED_FILE_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    seen_prompts = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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


def test_advisory_findings_includes_a_doc_move_check_hit(tmp_path):
    """`_advisory_findings()` also runs `doc_move_check.check()` against the
    target repo -- project-e plan 60 PR 6's own defect (a moved section's dangling
    pointer, only found once `run-plan` was already mid-execution) caught
    here instead, at `refine-plan` time, while the fix is still free."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs").mkdir()
    (repo / "docs" / "old.md").write_text("# Old\n", encoding="utf-8")
    (repo / "config.yaml").write_text("# see docs/old.md\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    plan = repo / "plan.md"
    plan.write_text(
        """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Move the old section"
    type: docs
    depends_on: []
    files: [docs/old.md]
---

## PR 1: Move the old section

**Items**:
- [ ] move the old section out of docs/old.md

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
""",
        encoding="utf-8",
    )

    paths = orchestrate.paths_for(str(plan), repo)
    findings = orchestrate._advisory_findings(paths)

    assert any("docs/old.md" in f.desc and "config.yaml" in f.desc for f in findings)
    assert all(f.tag == "ADVISORY" for f in findings)


def test_unaddressed_non_blocking_accumulates_across_review_cycles(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            if cycle == 0:
                return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
            return """=== reasona-plan-review RESULT ===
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


def test_this_cycles_non_blocking_is_threaded_into_the_dev_fix_prompt_not_the_backlog(tmp_path, monkeypatch):
    """PR 1: `dev_fix()` gets THIS cycle's fresh NON_BLOCKING list, never the
    accumulated `st.unaddressed_non_blocking` backlog -- cycle 0 raises
    BLOCKING + "suggestion A", cycle 1's review still FAILs on a fresh
    BLOCKING item and raises "suggestion B" instead. Cycle 1's dev prompt
    must see "suggestion B" but never "suggestion A" -- re-presenting the
    whole backlog every cycle is exactly what item 5 rules out."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_prompts_by_cycle = {}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            dev_prompts_by_cycle[cycle] = prompt
            return DEV_PASS
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 1:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something else to fix
NON_BLOCKING:
- suggestion B
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert "suggestion A" in dev_prompts_by_cycle[0]
    assert "suggestion B" in dev_prompts_by_cycle[1]
    assert "suggestion A" not in dev_prompts_by_cycle[1]


def test_dev_fix_prompt_carries_no_non_blocking_block_when_the_cycle_raised_none(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_prompts = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            dev_prompts.append(prompt)
            return DEV_PASS
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("missing a negative test")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert dev_prompts  # at least one dev-fix cycle happened
    assert all("never gates RESULT" not in p for p in dev_prompts)


def test_non_blocking_closed_is_recorded_on_the_result_and_named_in_the_report(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            return """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed the blocking item
CONFLICT: none
ESCALATED: none
SCOPE: n/a
NON_BLOCKING_CLOSED: folded suggestion A into PR 1
=== END ==="""
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.non_blocking_closed == ["cycle 0: folded suggestion A into PR 1"]
    st = orchestrate.state_mod.load(result.paths.state_path)
    assert "suggestion A" in st.unaddressed_non_blocking  # PR 1 does not touch this accumulation

    from reasona.plan import report

    text = report.render(result)
    assert "Some of the above were, in fact, closed during the run: cycle 0: folded suggestion A into PR 1" in text


def test_non_blocking_closed_survives_a_resumed_run_after_max_cycles(tmp_path, monkeypatch):
    """MEDIUM review finding on orchestrate.py:1260: `non_blocking_closed`
    must have the same lifetime as `state.unaddressed_non_blocking`, the
    list it annotates. `reasona refine-plan draft.md --max-cycles 1`:
    cycle 0's reviewer FAILs with BLOCKING + NON_BLOCKING, the dev fixes
    the BLOCKING item and closes the NON_BLOCKING one in the same pass, and
    the run goes INCOMPLETE right there (`max_cycles` exhausted) before
    ever converging. A LATER `run()` call resuming from that same
    `state.json` must still report cycle 0's closure -- not silently drop
    it because THIS invocation's own local list started empty."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            return """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed the blocking item
CONFLICT: none
ESCALATED: none
SCOPE: n/a
NON_BLOCKING_CLOSED: folded suggestion A into PR 1
=== END ==="""
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)

    first = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=1)
    assert first.outcome == "INCOMPLETE"
    assert first.non_blocking_closed == ["cycle 0: folded suggestion A into PR 1"]

    second = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert second.outcome == "CONVERGED"
    assert second.non_blocking_closed == ["cycle 0: folded suggestion A into PR 1"]

    from reasona.plan import report

    text = report.render(second)
    assert "Some of the above were, in fact, closed during the run: cycle 0: folded suggestion A into PR 1" in text


def test_a_restart_clears_the_non_blocking_closed_log_too(tmp_path, monkeypatch):
    """`--restart` drops every runtime artifact this run wrote, including
    the new persisted closure log -- otherwise a restarted run would report
    a closure from a cycle the restart exists to discard."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            return """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed the blocking item
CONFLICT: none
ESCALATED: none
SCOPE: n/a
NON_BLOCKING_CLOSED: folded suggestion A into PR 1
=== END ==="""
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)

    first = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=1)
    assert first.non_blocking_closed == ["cycle 0: folded suggestion A into PR 1"]

    restarted = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=1, restart=True)
    assert restarted.non_blocking_closed == ["cycle 0: folded suggestion A into PR 1"]  # rewritten fresh by cycle 0, not doubled


def test_non_blocking_closed_never_affects_dev_result_or_retry_behavior(tmp_path, monkeypatch):
    """Negative path: a non-empty `NON_BLOCKING_CLOSED` alongside a RESULT
    FAIL is retried exactly as a plain RESULT FAIL is -- the field is
    report-only and must never influence `dr.result`/retry."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    dev_calls = []
    fail_with_non_blocking_closed = """=== reasona-plan-dev RESULT ===
RESULT: FAIL
CHANGES: could not apply the change
CONFLICT: none
ESCALATED: none
SCOPE: n/a
NON_BLOCKING_CLOSED: folded suggestion A into PR 1
=== END ==="""

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            dev_calls.append(1)
            return fail_with_non_blocking_closed
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- suggestion A
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "ABORT"
    assert len(dev_calls) == 2  # one attempt + one retry, same as a plain RESULT FAIL


def test_an_unkeyable_finding_surfaces_a_warning_in_the_run_result(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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
    text = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "never-written"),
        paths=paths, cycle=0,
    )

    assert len(calls) == 3  # up to 3 attempts total, worker.md:129
    assert calls[0]["timeout"] == config_file.REFINE_PLAN_DEFAULTS["dev_dispatch_timeout_s"]
    assert all(c["model"] is model for c in calls)  # the model string is never swapped, any attempt
    assert "exit=124" in text
    assert "dispatch failed" in text


def test_dispatch_role_logs_to_cycles_log(tmp_path, monkeypatch):
    """The pre-existing gap this closes: the entire refine-plan pipeline used
    its own, unrelated `cycles.jsonl` (`finding_key.append_cycle()`,
    PARSED review findings for convergence tracking only) and never
    recorded a dispatch's own raw outcome (returncode/duration/timed_out)
    to `cycles_log` -- the shared, repo-wide substrate run-plan's own
    pipeline already writes to."""
    from reasona import cycles_log
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    def fake_run_role(**kw):
        return agent_dispatch.DispatchResult(
            returncode=0, stderr_tail="", duration_seconds=2.5, started_at=1790917391.0, timed_out=False,
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "never-written"),
        paths=paths, cycle=0,
    )

    rows = cycles_log.read_records(paths.workdir)
    assert any(
        r["stage_name"] == orchestrate.CYCLES_LOG_STAGE_NAME and r["duration_seconds"] == 2.5
        and r["started_at"] == 1790917391.0 for r in rows
    )


def test_dispatch_role_uses_the_review_timeout_for_plan_reviewer(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []

    def fake_run_role(**kw):
        calls.append(kw)
        _answer(result_path, REVIEW_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="review", model="x", adapter="claude", effort="high", source="default")
    group = _group(paths.logdir, "never-written")
    result_path = group.out
    orchestrate.dispatch_role(
        phase="main",
        role="plan_reviewer", label="review-1", prompt="p", model=model, group=group,
        paths=paths, cycle=0,
    )

    assert calls[0]["timeout"] == config_file.REFINE_PLAN_DEFAULTS["review_dispatch_timeout_s"]


def test_dispatch_role_reads_dev_dispatch_timeout_from_reasona_yaml(tmp_path, monkeypatch):
    """target-repo plan 52 PR 1: the same dispatch-timeout gap
    this project's own `reasona.agent.dispatch.role_dispatch_timeout()`
    closed with a `limits` parameter -- `dispatch_role()` resolves
    `refine_plan: dev_dispatch_timeout_s`/`review_dispatch_timeout_s` fresh
    from `paths.workdir`'s `reasona.yml` and passes the result through."""
    from reasona.agent import dispatch as agent_dispatch

    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "refine_plan:\n  dev_dispatch_timeout_s: 9000\n"
    )
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []

    def fake_run_role(**kw):
        calls.append(kw)
        _answer(result_path, REVIEW_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    group = _group(paths.logdir, "never-written")
    result_path = group.out
    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=group, paths=paths, cycle=0,
    )

    assert calls[0]["timeout"] == 9000


def test_dispatch_role_succeeds_on_a_later_attempt_and_the_cycle_continues_normally(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []
    monkeypatch.setattr("time.sleep", lambda s: None)
    group = _group(paths.logdir, "answers-late")
    result_path = group.out

    def fake_run_role(**kw):
        calls.append(kw)
        if len(calls) < 2:
            return agent_dispatch.DispatchResult(returncode=1, stderr_tail="flaked")
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=group, paths=paths, cycle=0,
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
    group = _group(paths.logdir, "bolded-verdict")
    result_path = group.out

    UNPARSEABLE_VERDICT = """=== reasona-plan-review RESULT ===
**VERDICT: FAIL**
BLOCKING:
- plan.md:9 — a real finding the reviewer actually raised
NON_BLOCKING:
=== END ==="""

    def fake_run_role(**kw):
        calls.append(kw)
        _answer(result_path, UNPARSEABLE_VERDICT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="plan_reviewer", model="opus", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        phase="main",
        role="plan_reviewer", label="review-0", prompt="p", model=model, group=group, paths=paths, cycle=0,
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
    group = _group(paths.logdir, "consolidate")
    result_path = group.out
    monkeypatch.setattr("time.sleep", lambda s: None)
    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")

    def first_call(**kw):
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", first_call)
    text1 = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="consolidate", prompt="p", model=model, group=group, paths=paths, cycle=0,
    )
    assert roles.parse_dev_result(text1).result == "PASS"
    assert result_path.exists()  # the stale file this 2nd call must not trust

    def second_call_never_writes(**kw):
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="crashed before writing")

    monkeypatch.setattr(agent_dispatch, "run_role", second_call_never_writes)
    text2 = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="consolidate", prompt="p", model=model, group=group, paths=paths, cycle=0,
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
    group = _group(paths.logdir, "bolded-result")
    result_path = group.out

    UNPARSEABLE_RESULT = """=== reasona-plan-dev RESULT ===
**RESULT: PASS**
CHANGES: rewrote PR 3's Tests section
CONFLICT: none
ESCALATED: none
SCOPE: substantive
=== END ==="""

    def fake_run_role(**kw):
        calls.append(kw)
        _answer(result_path, UNPARSEABLE_RESULT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=group, paths=paths, cycle=0,
    )

    assert len(calls) == 3  # same bound the review side gets, not 1
    dr = roles.parse_dev_result(text)
    assert dr.role_status is roles.RoleStatus.INCONCLUSIVE

    try:
        orchestrate._require_conclusive_dev(
            dr, dev_model=model, what="dev fix produced no readable RESULT block", text=text,
            attempts=orchestrate._dispatch_attempts(paths),
        )
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        reason = str(e)

    assert "INCONCLUSIVE" in reason  # never "dev could not apply the fix"
    assert "could not apply" not in reason


# ---- `dispatch_role()` confirms a locally minted session (PR 1) --------------


def test_dispatch_role_confirms_a_locally_minted_session_after_a_successful_dispatch(tmp_path, monkeypatch):
    """`claude` is `warmup_required = False`: `resolve_session()` withholds
    the entry until something confirms the id was actually used --
    `dispatch_role()` is that something, once an attempt returns a readable
    answer. `created_in` is the reviewer's own worktree (`cwd=`), distinct
    from the run root the entry itself is anchored under."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    reviewer_worktree = tmp_path / "reviewer-wt"
    reviewer_worktree.mkdir()
    group = _group(paths.logdir, "confirm-positive")
    result_path = group.out
    dispatched_in = []

    def fake_run_role(**kw):
        dispatched_in.append(kw["workdir"])
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main", role="dev", label="dev", prompt="p", model=model, group=group,
        paths=paths, cycle=0, cwd=reviewer_worktree, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    stored = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    assert dispatched_in == [reviewer_worktree]
    assert stored is not None
    # Stored relative to the repo; read back against it, it names the
    # reviewer's own worktree, never the repo root.
    assert paths.workdir / stored["created_in"] == reviewer_worktree
    assert paths.workdir / stored["created_in"] != paths.workdir
    assert not (reviewer_worktree / ".reasona").exists()  # anchored under the run root, not the worktree


def test_dispatch_role_confirms_exactly_once_across_an_unparseable_then_successful_retry(tmp_path, monkeypatch):
    """The retry loop this project has: attempt 1 creates the conversation
    (its log echoes the id, as `claude`'s init event does, but its result is
    unparseable), so attempt 2 resumes that same conversation
    (`new_session=False`) and succeeds. The confirm must run exactly once,
    after the parseable attempt -- never for attempt 1."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)
    group = _group(paths.logdir, "confirm-retry")
    result_path = group.out
    calls = []

    UNPARSEABLE = """=== reasona-plan-dev RESULT ===
**RESULT: PASS**
CHANGES: n/a
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""

    confirms = []
    real_confirm = agent_dispatch.confirm_session

    def spy_confirm(**kw):
        confirms.append((len(calls), kw))
        real_confirm(**kw)

    def fake_run_role(**kw):
        calls.append(kw)
        if len(calls) < 2:
            kw["log_path"].write_text(f'{{"type":"system","subtype":"init","session_id":"{kw["session_id"]}"}}\n')
            _answer(result_path, UNPARSEABLE)
        else:
            _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    monkeypatch.setattr(agent_dispatch, "confirm_session", spy_confirm)

    reviewer_worktree = tmp_path / "reviewer-wt"
    reviewer_worktree.mkdir()
    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main", role="dev", label="dev", prompt="p", model=model, group=group,
        paths=paths, cycle=0, cwd=reviewer_worktree, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(calls) == 2
    assert [c["new_session"] for c in calls] == [True, False]  # attempt 2 resumes, never re-creates
    assert calls[0]["session_id"] == calls[1]["session_id"]
    assert len(confirms) == 1
    assert confirms[0][0] == 2  # after the parseable attempt, never after attempt 1
    stored = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    assert stored is not None
    assert stored["session_id"] == calls[0]["session_id"]  # attempt 2 resumed attempt 1's id
    # Stored relative to the repo; read back against it, it names the
    # reviewer's own worktree, never the repo root.
    assert paths.workdir / stored["created_in"] == reviewer_worktree
    assert paths.workdir / stored["created_in"] != paths.workdir


def test_dispatch_role_confirms_a_muse_dispatch_with_no_id_echo_in_the_log(tmp_path, monkeypatch):
    """`muse`'s `extract_result()` reads a `run.terminal.completed` payload
    and never promises the id appears in the log at all -- confirmed here
    all the same, since the confirm is gated on `created_locally`, never on
    the id-in-log evidence `claude`'s own demotion check reads."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    group = _group(paths.logdir, "confirm-muse")
    result_path = group.out

    def fake_run_role(**kw):
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="muse", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main", role="dev", label="dev", prompt="p", model=model, group=group,
        paths=paths, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    stored = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    assert stored is not None
    assert stored["tool"] == "muse"


@pytest.mark.parametrize("adapter", ["claude", "muse"])
def test_dispatch_role_confirms_nothing_when_every_attempt_stays_unparseable(tmp_path, monkeypatch, adapter):
    """The negative half: a call that created a conversation and then
    exhausted every retry unparsed must confirm nothing, so the next
    `dispatch_role()` call for this role resolves a fresh id rather than
    resuming a conversation that never produced a real answer. For
    `claude`, attempt 1's log echoes the id -- the conversation WAS
    established, so later attempts resume it (`new_session=False`) -- and
    still nothing is confirmed. `muse` writes a log carrying no id echo at
    all: an absent echo must not be read as evidence in either direction."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)
    group = _group(paths.logdir, "confirm-never-parsed")
    result_path = group.out

    UNPARSEABLE = """=== reasona-plan-dev RESULT ===
**RESULT: PASS**
CHANGES: n/a
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""

    calls = []
    logs = []

    def fake_run_role(**kw):
        calls.append(kw)
        if adapter == "claude" and len(calls) == 1:
            log_text = f'{{"type":"system","subtype":"init","session_id":"{kw["session_id"]}"}}\n'
        else:
            log_text = '{"payload_type":"run.terminal.completed","payload":{"text":"garbled"}}\n'
        kw["log_path"].write_text(log_text)
        logs.append(log_text)
        _answer(result_path, UNPARSEABLE)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter=adapter, effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main", role="dev", label="dev", prompt="p", model=model, group=group,
        paths=paths, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(calls) == orchestrate._dispatch_attempts(paths)  # every attempt spent, none parsed
    if adapter == "claude":
        assert [c["new_session"] for c in calls] == [True] + [False] * (len(calls) - 1)
    else:
        assert all(c["new_session"] for c in calls)
        assert all(calls[0]["session_id"] not in text for text in logs)
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    ) is None


def _dispatch_answering(tmp_path, monkeypatch, *, answer, written):
    """`dispatch_role()`'s text for a `claude` reviewer whose final answer is
    `answer` and that wrote `written` to its result file (`None`: no file)."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        log_path = Path(kw["log_path"])
        log_path.write_text(json.dumps({"type": "result", "result": answer}) + "\n", encoding="utf-8")
        if written is not None:
            out_for_log(log_path).write_text(written, encoding="utf-8")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="plan_reviewer", model="opus", adapter="claude", effort="high", source="default")
    group = _group(paths.logdir, "review-c1")
    text = orchestrate.dispatch_role(
        phase="main", role="plan_reviewer", label="review-1", prompt="p", model=model,
        group=group, paths=paths, cycle=1,
    )
    return text, group


def test_dispatch_role_reads_the_report_from_the_final_answer(tmp_path, monkeypatch):
    """§3.386: a refine-plan role answers in its response text, the same
    channel run-plan's roles use."""
    text, group = _dispatch_answering(tmp_path, monkeypatch, answer=REVIEW_PASS, written=None)

    assert roles.parse_review_result(text).verdict == "PASS"
    assert group.out.read_text(encoding="utf-8") == REVIEW_PASS


def test_dispatch_role_does_not_read_a_report_written_to_a_file(tmp_path, monkeypatch):
    """A file the role wrote is not its answer: the answer here says only
    that it wrote one."""
    text, _ = _dispatch_answering(tmp_path, monkeypatch, answer="Wrote the result file.", written=REVIEW_PASS)

    assert not roles.parse_review_result(text).parsed


def test_dispatch_role_confirms_nothing_for_a_resumed_session(tmp_path, monkeypatch):
    """A second `dispatch_role()` call reusing an already-confirmed session
    (`created_locally` is `False`, since `resolve_session()` found the
    stored entry) must not re-confirm -- pinned here by asserting
    `warmed_at` never moves off the first confirm."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    group = _group(paths.logdir, "confirm-reuse")
    result_path = group.out

    def fake_run_role(**kw):
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    common = dict(
        phase="main", role="dev", label="dev", prompt="p", model=model, group=group,
        paths=paths, session_role=orchestrate.DEV_SESSION_ROLE,
    )
    orchestrate.dispatch_role(cycle=0, **common)
    first = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    orchestrate.dispatch_role(cycle=1, **common)
    second = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )

    assert second["warmed_at"] == first["warmed_at"]
    assert second["session_id"] == first["session_id"]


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
    try:
        orchestrate.dispatch_role(
            phase="main",
            role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "never-written"),
            paths=paths, cycle=0,
        )
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        reason = str(e)

    assert len(calls) == 1  # no retry attempted
    assert "dev" in reason
    assert "claude:opus:high" in reason  # resolved agent:model:effort spec
    assert "out_of_credits" in reason  # the marker's own verbatim text


@pytest.mark.parametrize(("configured", "expected"), [
    ("refine_plan:\n  exhausted_retries: 3\n  exhausted_retry_wait_s: 60\n", (3, 60)),
    ("", (15, 1200)),
])
def test_refine_plan_hands_its_exhausted_retry_limits_to_the_dispatch(tmp_path, monkeypatch, configured, expected):
    """`run_role()` waits out an exhausted account by the `limits` it gets;
    refine-plan passed none, so its own `refine_plan:` keys never applied."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    (tmp_path / ".reasona").mkdir(exist_ok=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(configured)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    seen = []

    def fake_run_role(**kw):
        seen.append(kw.get("limits") or {})
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="boom",
            classification=agent_dispatch.DispatchClassification(agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="usage limit"),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    with pytest.raises(orchestrate.AbortRun):
        orchestrate.dispatch_role(
            phase="main", role="dev", label="dev", prompt="p", model=model,
            group=_group(paths.logdir, "never-written"), paths=paths, cycle=0,
        )

    assert (seen[0].get("exhausted_retries"), seen[0].get("exhausted_retry_wait_s")) == expected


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
    try:
        orchestrate.dispatch_role(
            phase="main",
            role="plan_reviewer", label="review-0", prompt="p", model=model,
            group=_group(paths.logdir, "never-written"), paths=paths, cycle=0,
        )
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake_full(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake_full)
    result2 = orchestrate.run(
        str(plan2), workdir=tmp_path, review_flags=["claude:opus:high", "claude:sonnet:high"], max_cycles=8,
    )
    assert result2.outcome == "CONVERGED"
    from reasona.plan import state as state_mod

    st2 = state_mod.load(result2.paths.state_path)
    assert st2.reviewers_answered == st2.reviewers_configured == 2


# ---- a reviewer still at capacity after its retries ----------------------------

_TWO_REVIEWERS = ["claude:opus:high", "claude:sonnet:high"]


def _run_with_reviewers(tmp_path, monkeypatch, answer, *, review_flags=_TWO_REVIEWERS):
    """A refine-plan run whose reviewer `label` answers `answer(label)`: a
    RESULT text, or an exception to raise."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    seen: list[str] = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role != "plan_reviewer":
            return DEV_PASS
        if phase != "main":
            return REVIEW_PASS

        seen.append(label)
        said = answer(label)
        if isinstance(said, Exception):
            raise said
        return said

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, review_flags=review_flags, max_cycles=8)
    return result, seen


def _at_capacity(label):
    return orchestrate.AtCapacity(f"plan_reviewer MODEL_UNAVAILABLE at claude:opus:high: api_error_status=529 ({label})")


def test_a_reviewer_still_at_capacity_is_left_out_and_the_review_goes_on(tmp_path, monkeypatch):
    """The other reviewer answered, so the cycle is judged on it. The run
    says so where it ends: the outcome line, and a line naming who was left
    out, kept in the state so a resumed run still reports it."""
    from reasona.plan import report
    from reasona.plan import state as state_mod

    result, seen = _run_with_reviewers(
        tmp_path, monkeypatch, lambda label: _at_capacity(label) if label == "review-0" else REVIEW_PASS,
    )

    assert result.outcome == "CONVERGED"
    st = state_mod.load(result.paths.state_path)
    assert (st.reviewers_answered, st.reviewers_configured) == (1, 2)
    assert st.reviewers_left_out == ["cycle 0: reviewer 0 (claude:opus:high)"]
    text = report.render(result)
    assert "reduced reviewer set: 1/2" in text
    assert "left out at capacity: cycle 0: reviewer 0 (claude:opus:high)" in text


def test_a_run_whose_reviewers_all_answered_reports_nobody_left_out(tmp_path, monkeypatch):
    from reasona.plan import report
    from reasona.plan import state as state_mod

    result, _ = _run_with_reviewers(tmp_path, monkeypatch, lambda label: REVIEW_PASS)

    assert result.outcome == "CONVERGED"
    assert state_mod.load(result.paths.state_path).reviewers_left_out == []
    assert "left out at capacity" not in report.render(result)


def test_every_reviewer_at_capacity_aborts_the_run(tmp_path, monkeypatch):
    """Nobody answered, so there is nothing to judge the cycle on."""
    result, _ = _run_with_reviewers(tmp_path, monkeypatch, _at_capacity)

    assert result.outcome == "ABORT"
    assert "api_error_status=529" in result.reason


def test_a_lone_reviewer_at_capacity_aborts_the_run(tmp_path, monkeypatch):
    result, _ = _run_with_reviewers(tmp_path, monkeypatch, _at_capacity, review_flags=["claude:opus:high"])

    assert result.outcome == "ABORT"
    assert "api_error_status=529" in result.reason


def test_an_unreadable_reviewer_still_halts_the_cycle_beside_one_left_out(tmp_path, monkeypatch):
    """Leaving a reviewer out for capacity does not relax the rule for one
    that answered unreadably: its findings may be in that output."""
    result, _ = _run_with_reviewers(
        tmp_path, monkeypatch,
        lambda label: _at_capacity(label) if label == "review-0" else "the agent produced nothing readable",
    )

    assert result.outcome == "ABORT"
    assert "INCONCLUSIVE" in result.reason
    assert "reviewer 1" in result.reason
    assert "reviewer 0" not in result.reason


def test_a_reviewer_on_an_exhausted_account_still_aborts_the_run(tmp_path, monkeypatch):
    """Only capacity is left out. Any other hard blocker ends the run."""
    result, _ = _run_with_reviewers(
        tmp_path, monkeypatch,
        lambda label: orchestrate.AbortRun("plan_reviewer MODEL_UNAVAILABLE: out_of_credits") if label == "review-0" else REVIEW_PASS,
    )

    assert result.outcome == "ABORT"
    assert "out_of_credits" in result.reason


@pytest.mark.parametrize(("at_capacity", "blocker"), [(True, "AtCapacity"), (False, "AbortRun")])
def test_dispatch_role_names_a_capacity_blocker_apart_from_any_other(tmp_path, monkeypatch, at_capacity, blocker):
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    def fake_run_role(**kw):
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="",
            classification=agent_dispatch.DispatchClassification(
                agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="api_error_status=529", at_capacity=at_capacity,
            ),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    with pytest.raises(orchestrate.AbortRun) as raised:
        orchestrate.dispatch_role(
            phase="main", role="dev", label="dev", prompt="p", model=model,
            group=_group(paths.logdir, "never-written"), paths=paths, cycle=0,
        )

    assert type(raised.value).__name__ == blocker


def test_all_reviewers_inconclusive_aborts_with_the_resolved_specs_named(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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


def test_a_non_git_repo_falls_back_to_sequential_review_dispatch(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    seen_cwds = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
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

    def fake_warm(*, model, workdir, log_path, limits=None):
        warm_calls.append({"model": model, "workdir": workdir})
        return warmup_mod.WarmupOutcome(
            ok=True, tool=model.adapter, spec=f"{model.adapter}:{model.model}:{model.effort}", session_id="sess-dev",
        )

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    run_role_calls = []

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        log_path = Path(kw["log_path"])
        result_path = out_for_log(log_path)
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")

    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c0"), paths=paths, cycle=0,
        session_role=orchestrate.DEV_SESSION_ROLE,
    )
    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c1"), paths=paths, cycle=1,
        session_role=orchestrate.DEV_SESSION_ROLE,
    )

    assert len(warm_calls) == 1  # warmed once -- the 2nd cycle finds it already in the store
    assert run_role_calls[0]["session_id"] == "sess-dev"
    assert run_role_calls[1]["session_id"] == "sess-dev"  # resumed, not re-warmed
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    )["session_id"] == "sess-dev"
    # dispatch_role() never mutates the prompt it was given, session or not --
    # the confirm+regression restatement (reasona/plan/roles.py, untouched
    # by this PR) reaches the CLI exactly as the caller built it.
    assert run_role_calls[0]["prompt"] == "p"
    assert run_role_calls[1]["prompt"] == "p"


def _attempts_after_no_result(tmp_path, monkeypatch, *, role, session_role, answer):
    """`(paths, warmups, each attempt's session_id)` for a dispatch whose
    first attempt exits cleanly having written no result -- every attempt,
    when `answer` is `None` -- with a `codex` session warmed anew on every
    warmup."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    warms = {"n": 0}

    def fake_warm(*, model, workdir, log_path, limits=None):
        warms["n"] += 1
        return warmup_mod.WarmupOutcome(
            ok=True, tool=model.adapter, spec=f"{model.adapter}:{model.model}:{model.effort}",
            session_id=f"sess-{warms['n']}",
        )

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)
    sessions: list[str] = []

    def _fake_run_role(**kw):
        sessions.append(kw["session_id"])
        if answer is not None and len(sessions) > 1:
            _answer(out_for_log(Path(kw["log_path"])), answer)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role=role, model="gpt", adapter="codex", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main", role=role, label=role, prompt="p", model=model,
        group=_group(paths.logdir, f"{role}-c1"), paths=paths, cycle=1, session_role=session_role,
    )
    return paths, warms["n"], sessions


def test_a_reviewer_that_wrote_no_result_is_retried_in_a_new_conversation(tmp_path, monkeypatch):
    """§3.385: a conversation that refused to report refuses again when
    resumed, until the attempts run out and the run aborts."""
    _, _, sessions = _attempts_after_no_result(
        tmp_path, monkeypatch, role="plan_reviewer", session_role=orchestrate.REVIEW_SESSION_ROLE,
        answer=REVIEW_PASS,
    )

    assert sessions == ["sess-1", "sess-2"]


def test_a_dev_that_wrote_no_result_resumes_its_conversation(tmp_path, monkeypatch):
    """dev's conversation holds the edits it made; only a reviewer's retry starts over."""
    _, _, sessions = _attempts_after_no_result(
        tmp_path, monkeypatch, role="dev", session_role=orchestrate.DEV_SESSION_ROLE, answer=DEV_PASS,
    )

    assert sessions == ["sess-1", "sess-1"]


def test_a_reviewer_that_never_writes_a_result_leaves_no_session_to_resume(tmp_path, monkeypatch):
    """No warmup after the last attempt, and no stored refusal for a resumed run."""
    paths, warmups, sessions = _attempts_after_no_result(
        tmp_path, monkeypatch, role="plan_reviewer", session_role=orchestrate.REVIEW_SESSION_ROLE, answer=None,
    )

    assert sessions == ["sess-1", "sess-2", "sess-3"]
    assert warmups == 3
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.REVIEW_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    ) is None


# ---- `dispatch_role()` classifies a lost conversation as `SESSION_LOST` --
# (docs/plans/09-session-liveness.md PR 3) -- through the SAME production
# `claude` provider probe `dispatch_role()`'s own resolve-time check
# already uses, not a stub of the probe itself.
# ---------------------------------------------------------------------------


def _claude_project_dir(tmp_path, monkeypatch, created_in: str) -> Path:
    from reasona.agent.providers import claude as claude_provider

    config_root = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    project_dir = config_root / "projects" / claude_provider._encode_project_key(created_in)
    project_dir.mkdir(parents=True)
    return project_dir


def test_dispatch_role_records_session_lost_through_the_production_provider(tmp_path, monkeypatch):
    """The conversation disappears DURING the attempt -- present when
    `resolve_session()`'s own resume check ran, gone by the time this
    attempt's own failed-dispatch probe asks again."""
    from reasona import cycles_log

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    model = ResolvedModel(role="dev", model="sonnet", adapter="claude", effort="high", source="default")
    created_in = str(paths.worktree)
    project_dir = _claude_project_dir(tmp_path, monkeypatch, created_in)
    id_file = project_dir / "sess-1.jsonl"
    id_file.write_text("{}\n")
    session_store.save_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        "sess-1", tool="claude", model=f"{model.adapter}:{model.model}:{model.effort}",
        warmed_at="2026-08-25T00:00:00Z", created_in=created_in, half=orchestrate.SESSION_HALF,
    )

    def fake_run_role(**kw):
        # Only the FIRST attempt actually removes the conversation --
        # `dispatch_role()` retries up to three times on a failed dispatch,
        # and `missing_ok=True` keeps the later attempts from raising on an
        # already-gone file; they probe an entry the first attempt's own
        # probe already dropped (NOT_KNOWN, recorded as ERROR), which does
        # not disturb the SESSION_LOST assertion below.
        id_file.unlink(missing_ok=True)
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c0"),
        paths=paths, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    rows = cycles_log.read_records(paths.workdir)
    assert any(r["role_status"] == "SESSION_LOST" for r in rows)
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    ) is None


def test_dispatch_role_provider_switch_does_not_misread_the_old_tools_entry(tmp_path, monkeypatch):
    """A role switches provider (`muse` -> `claude`). The real
    `agent_dispatch.resolve_session()` mints a fresh `claude` id locally on
    the tool-mismatch path (`claude`'s `warmup_required = False`) without
    saving it, so the store still holds the OLD `muse` entry until
    `confirm_session()` replaces it. If the fresh attempt fails, the
    failed-dispatch probe must not ask `claude`'s provider about the stale
    `muse` id -- that would misread a possibly still-live muse conversation
    as this attempt's own claude conversation being gone, and drop it
    besides. Nothing here stubs `resolve_session()` itself, so the
    tool-mismatch path runs for real -- `created_in` below names a REAL
    claude project directory that exists (so the pre-fix code would have
    asked `claude`'s real provider about `"muse-sess-1"`, found no such id
    file inside it, and answered ABSENT; a NOT_KNOWN from a merely-missing
    `CLAUDE_CONFIG_DIR` would prove nothing)."""
    from reasona import cycles_log

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    model = ResolvedModel(role="dev", model="sonnet", adapter="claude", effort="high", source="default")
    created_in = str(paths.worktree)
    _claude_project_dir(tmp_path, monkeypatch, created_in)
    session_store.save_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        "muse-sess-1", tool="muse", model="muse:m:high",
        warmed_at="2026-08-25T00:00:00Z", created_in=created_in, half=orchestrate.SESSION_HALF,
    )

    def fake_run_role(**kw):
        assert kw["session_id"] != "muse-sess-1"  # a fresh claude id, not the stale muse one
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c0"),
        paths=paths, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    rows = cycles_log.read_records(paths.workdir)
    assert all(r["role_status"] != "SESSION_LOST" for r in rows)
    # The stale muse entry is untouched -- it names a different
    # conversation than the one this attempt resolved, so it is neither
    # confirmed nor dropped by the failed probe.
    entry = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    assert entry["session_id"] == "muse-sess-1"
    assert entry["tool"] == "muse"


def test_dispatch_role_leaves_a_present_session_classified_as_error(tmp_path, monkeypatch):
    """Negative: the conversation is still there -- a failed attempt on it
    is a genuine, unrelated failure and must record `ERROR`, unchanged."""
    from reasona import cycles_log

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    model = ResolvedModel(role="dev", model="sonnet", adapter="claude", effort="high", source="default")
    created_in = str(paths.worktree)
    project_dir = _claude_project_dir(tmp_path, monkeypatch, created_in)
    (project_dir / "sess-1.jsonl").write_text("{}\n")  # left in place -- PRESENT
    session_store.save_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        "sess-1", tool="claude", model=f"{model.adapter}:{model.model}:{model.effort}",
        warmed_at="2026-08-25T00:00:00Z", created_in=created_in, half=orchestrate.SESSION_HALF,
    )

    def fake_run_role(**kw):
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)

    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c0"),
        paths=paths, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    rows = cycles_log.read_records(paths.workdir)
    assert all(r["role_status"] == "ERROR" for r in rows)
    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    ) is not None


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

    UNPARSEABLE_RESULT = """=== reasona-plan-dev RESULT ===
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
        result_path = out_for_log(log_path)
        # A REAL dispatch every attempt -- `claude`'s own leading
        # `{"type":"system","subtype":"init",...}` event echoes the session
        # id verbatim into the log, the positive evidence the fix keys off.
        log_path.write_text(
            f'{{"type":"system","subtype":"init","session_id":"{SESSION_ID}"}}\n', encoding="utf-8",
        )
        if len(run_role_calls) == 1:
            _answer(result_path, UNPARSEABLE_RESULT)  # real dispatch, unparseable RESULT
        else:
            _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    text = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c0"), paths=paths, cycle=0,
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
        result_path = out_for_log(log_path)
        log_path.write_text(f'{{"type":"system","subtype":"init","session_id":"{SESSION_ID}"}}\n', encoding="utf-8")
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "dev-c0"), paths=paths, cycle=0,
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

    def fake_warm(*, model, workdir, log_path, limits=None):
        warm_cwds.append(Path(workdir))
        return warmup_mod.WarmupOutcome(
            ok=True, tool=model.adapter, spec=f"{model.adapter}:{model.model}:{model.effort}",
            session_id=f"sess-{len(warm_cwds)}",
        )

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    run_role_calls = []

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        log_path = Path(kw["log_path"])
        result_path = out_for_log(log_path)
        _answer(result_path, REVIEW_PASS)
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
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.REVIEW_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    )
    entry_2 = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.REVIEW_SESSION_ROLE, 2, half=orchestrate.SESSION_HALF,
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
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "final", agent_dispatch.FINAL_AUDIT_ROLE, 1, "pre-existing",
        tool="claude", model="claude:m:high", warmed_at="2026-08-25T00:00:00Z", half=orchestrate.SESSION_HALF,
    )

    run_role_calls = []
    result_path = paths.logdir / "final-c1-review1-out_claude_opus_high.txt"  # matches final_review()'s own naming

    def _fake_run_role(**kw):
        run_role_calls.append(kw)
        _answer(result_path, REVIEW_PASS)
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

    def fake_warm(*, model, workdir, log_path, limits=None):
        warm_calls.append(1)
        return warmup_mod.WarmupOutcome(ok=True, tool=model.adapter, spec="codex:opus:high", session_id="sess-dev")

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    def _fake_run_role(**kw):
        log_path = Path(kw["log_path"])
        result_path = out_for_log(log_path)
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")

    paths1 = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths1)
    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths1.logdir, "dev-c0"),
        paths=paths1, cycle=0, session_role=orchestrate.DEV_SESSION_ROLE,
    )

    # A brand-new `RunPaths`, exactly what a restarted process re-derives.
    paths2 = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths2)
    text2 = orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model, group=_group(paths2.logdir, "dev-c1"),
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
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1, "sess-dev",
        tool="codex", model="codex:m:high", warmed_at="2026-08-25T00:00:00Z", half=orchestrate.SESSION_HALF,
    )

    orchestrate.clear_run(paths)

    assert session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    ) is None
    assert not paths.state_path.exists()
    assert not paths.cycles_path.exists()
    assert not paths.draft_orig.exists()


def test_restart_sets_the_previous_record_aside_rather_than_deleting_it(tmp_path):
    """The 57-dev report: re-checking a finished run takes `--restart`,
    and `--restart` deleted the only record of the run it replaced."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    paths.state_path.write_text('{"cycle": 4}', encoding="utf-8")
    paths.cycles_path.write_text('{"cycle": 1}\n', encoding="utf-8")

    orchestrate.clear_run(paths)

    kept = list((paths.rundir / orchestrate.RESTARTED_DIR).iterdir())
    assert len(kept) == 1
    assert (kept[0] / paths.state_path.name).read_text(encoding="utf-8") == '{"cycle": 4}'
    assert (kept[0] / paths.cycles_path.name).read_text(encoding="utf-8") == '{"cycle": 1}\n'
    assert (kept[0] / paths.draft_orig.name).is_file()


def test_a_restart_with_no_record_sets_nothing_aside(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)

    orchestrate.clear_run(paths)

    assert not (paths.rundir / orchestrate.RESTARTED_DIR).exists()


def test_a_warmup_failure_aborts_the_run_naming_the_role_and_resolved_spec(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_warm(*, model, workdir, log_path, limits=None):
        return warmup_mod.WarmupOutcome(
            ok=False, tool=model.adapter, spec="codex:m:high", reason="warmup exited 1", raw_tail="boom",
        )

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)

    run_role_calls = []
    monkeypatch.setattr(agent_dispatch, "run_role", lambda **kw: run_role_calls.append(kw))

    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")
    try:
        orchestrate.dispatch_role(
            phase="main",
            role="dev", label="dev", prompt="p", model=model, group=_group(paths.logdir, "never-written"),
            paths=paths, cycle=0,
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
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1, half=orchestrate.SESSION_HALF,
    ) is None


# ---------------------------------------------------------------------------
# The run's own worktree (docs/plans/01-3-make-plan-worktree.md PR 2) --
# `setup()` creates it, every dispatch defaults into it, `plan-delivery`
# copies back and removes it on CONVERGED only, and `nongit-fallback`
# skips it entirely on a non-git target.
# ---------------------------------------------------------------------------


def _git_repo_with_plan(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    plan = repo / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    # Pushed, not just committed: the run worktree is cut from
    # `origin/main` (`RUN_WORKTREE_BASE`), so a local-only commit leaves
    # the worktree without the document these tests are about.
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=str(repo), check=True)
    return repo, plan


_SECTION = "\n## Open decisions (human)\n\n- [key: retry] What retry policy?\n  - Default if unresolved: none\n"


def _resumable(tmp_path):
    """A git target whose refine-plan run already has its worktree -- what a
    resume finds. The operator's draft carries one open decision."""
    repo, plan = _git_repo_with_plan(tmp_path)
    plan.write_text(VALID_PLAN + _SECTION, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    return repo, plan, paths


def test_a_resume_takes_the_operators_decision_into_the_run(tmp_path):
    """The 57-dev report: a decision made mid-run had no way in. The
    operator's own file was read nowhere until convergence overwrote it,
    and the guard reverted an edit to the run's copy."""
    repo, plan, _ = _resumable(tmp_path)
    plan.write_text(VALID_PLAN + _SECTION + "  - decided: exponential\n", encoding="utf-8")

    resumed = orchestrate.paths_for(str(plan), repo)
    warnings = orchestrate.setup(resumed)

    assert "decided: exponential" in resumed.plan_file.read_text(encoding="utf-8")
    assert resumed.draft_orig.read_text(encoding="utf-8") == plan.read_text(encoding="utf-8")
    assert any("retry" in w for w in warnings)


def test_a_decision_resume_keeps_as_baseline_the_text_it_read(tmp_path, monkeypatch):
    """An edit saved right after the resume read the operator's file is in
    neither the run's revision nor -- read a second time -- anywhere the
    next resume would see it; convergence would then drop it. The baseline
    and the history record are the text the decision came from."""
    repo, plan, _ = _resumable(tmp_path)
    decided = VALID_PLAN + _SECTION + "  - decided: exponential\n"
    plan.write_text(decided, encoding="utf-8")
    real = orchestrate.open_decisions.take_decisions

    def _then_edit(*args):
        result = real(*args)
        plan.write_text("A later edit.\n" + decided, encoding="utf-8")
        return result

    monkeypatch.setattr(orchestrate.open_decisions, "take_decisions", _then_edit)
    resumed = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(resumed)

    assert resumed.draft_orig.read_text(encoding="utf-8") == decided
    hdir = plan_history.history_dir(repo, "plan")
    last = json.loads((hdir / plan_history.INDEX).read_text(encoding="utf-8").splitlines()[-1])
    assert last["event"] == "refine-plan-decisions"
    assert (hdir / last["file"]).read_text(encoding="utf-8") == decided


def test_a_resume_refuses_an_operator_edit_beyond_a_decision(tmp_path):
    repo, plan, paths = _resumable(tmp_path)
    plan.write_text(VALID_PLAN + "\nAn operator note.\n" + _SECTION + "  - decided: exponential\n", encoding="utf-8")

    resumed = orchestrate.paths_for(str(plan), repo)
    with pytest.raises(orchestrate.AbortRun, match="outside"):
        orchestrate.setup(resumed)

    assert paths.plan_file.read_text(encoding="utf-8") == VALID_PLAN + _SECTION


_CONVERGED = VALID_PLAN + "\nA converged body line.\n" + _SECTION


def _reseeded(tmp_path):
    """A rerun after convergence: the revision was copied back over the
    operator's file and the run worktree removed, so this `setup()` cuts a
    new worktree from the converged text."""
    repo, plan, _ = _resumable(tmp_path)
    plan.write_text(_CONVERGED, encoding="utf-8")
    orchestrate.worktree.remove_run_worktree(repo, "plan", segment=orchestrate.worktree.RunSegment.REFINE)
    orchestrate.setup(orchestrate.paths_for(str(plan), repo))
    return repo, plan


def test_a_resume_after_a_reseed_reads_no_edit_in_the_seeded_text(tmp_path):
    """66-plan, project-e plan 66-6: the rerun seeded its worktree from the
    converged text and kept the first start as the baseline. Its resume
    read the whole converged revision as an operator edit and aborted."""
    repo, plan = _reseeded(tmp_path)

    resumed = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(resumed)

    assert resumed.plan_file.read_text(encoding="utf-8") == _CONVERGED
    assert resumed.draft_orig.read_text(encoding="utf-8") == _CONVERGED


def test_a_resume_after_a_reseed_still_refuses_a_later_edit(tmp_path):
    repo, plan = _reseeded(tmp_path)
    plan.write_text("An operator note.\n" + _CONVERGED, encoding="utf-8")

    with pytest.raises(orchestrate.AbortRun, match="outside"):
        orchestrate.setup(orchestrate.paths_for(str(plan), repo))


def test_a_reseed_adds_nothing_to_the_plan_history(tmp_path):
    """The converged text is reasona's revision: recorded as the operator's,
    dev's body would read as authorized."""
    repo, plan, _ = _resumable(tmp_path)
    plan.write_text(_CONVERGED, encoding="utf-8")
    orchestrate.worktree.remove_run_worktree(repo, "plan", segment=orchestrate.worktree.RunSegment.REFINE)
    hdir = plan_history.history_dir(repo, "plan")
    before = {p.name: p.read_bytes() for p in hdir.iterdir()}

    orchestrate.setup(orchestrate.paths_for(str(plan), repo))

    assert {p.name: p.read_bytes() for p in hdir.iterdir()} == before


def test_run_ends_on_a_refused_operator_edit_before_dispatching_anything(tmp_path, monkeypatch):
    repo, plan, _ = _resumable(tmp_path)
    plan.write_text(VALID_PLAN + "\nAn operator note.\n" + _SECTION, encoding="utf-8")
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda **kw: pytest.fail("nothing may be dispatched"))

    result = orchestrate.run(str(plan), workdir=repo)

    assert result.outcome == "ABORT"
    assert "only `decided:`" in result.reason


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout


def test_a_resume_refuses_a_decision_written_only_into_the_runs_copy(tmp_path):
    """62-1-dev, project-e plan 62-1: the operator wrote `decided: (i)` into the
    run worktree's copy. Nothing protects a decision there -- the final
    reviewer called it unexplained, dev removed it, and the delivered plan
    had none. The run says where a decision goes instead."""
    repo, plan, paths = _resumable(tmp_path)
    paths.plan_file.write_text(VALID_PLAN + _SECTION + "  - decided: exponential\n", encoding="utf-8")

    resumed = orchestrate.paths_for(str(plan), repo)
    with pytest.raises(orchestrate.AbortRun, match=r"\[key: retry\].*write it into"):
        orchestrate.setup(resumed)


def test_a_resume_accepts_a_decision_the_runs_last_commit_holds(tmp_path):
    repo, plan, paths = _resumable(tmp_path)
    paths.plan_file.write_text(VALID_PLAN + _SECTION + "  - decided: exponential\n", encoding="utf-8")
    _git(paths.worktree, "add", "-A")
    _git(paths.worktree, "commit", "-q", "-m", "refine-plan: dev fix (cycle 1)")

    resumed = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(resumed)

    assert "decided: exponential" in resumed.plan_file.read_text(encoding="utf-8")


def test_a_resume_commits_the_operators_decision_on_its_own(tmp_path):
    """Left uncommitted, the operator's decision showed in the next
    reviewer's `git diff` and then inside dev's commit, as dev's."""
    repo, plan, paths = _resumable(tmp_path)
    (paths.worktree / "scratch.txt").write_text("dev's leftover\n", encoding="utf-8")
    plan.write_text(VALID_PLAN + _SECTION + "  - decided: exponential\n", encoding="utf-8")

    resumed = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(resumed)

    assert _git(resumed.worktree, "log", "-1", "--format=%s") == "refine-plan: operator decisions [key: retry]\n"
    assert _git(resumed.worktree, "status", "--porcelain") == "?? scratch.txt\n"


def test_plan_reviewers_are_told_the_operators_decided_keys(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN + "\n## Open decisions (human)\n\n- [key: operator-picked] Which?\n  - decided: (i)\n", encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    prompts = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        prompts.append(prompt)
        return review_fail("anything", ref="plan.md:1")

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    model = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.review_all(paths=paths, reviewers=[model], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
    orchestrate.final_review(paths=paths, final_model=model, pass_number=1, prior=None, dev_changes=None)

    assert len(prompts) == 2
    assert all("decided these keys: `operator-picked`" in p for p in prompts)


def test_plan_reviewers_are_given_the_format_gate_advisories(tmp_path, monkeypatch):
    """A reviewer that sees the candidate edges judges them in one pass,
    instead of finding them a few per cycle."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    monkeypatch.setattr(
        orchestrate.check_plan, "check",
        lambda path, root=None, exempt=(): {"verdict": "PASS", "violations": [], "advisories": ["an advisory for the reviewer"]},
    )
    prompts = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        prompts.append(prompt)
        return review_fail("anything", ref="plan.md:1")

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    model = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.review_all(paths=paths, reviewers=[model], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
    orchestrate.final_review(paths=paths, final_model=model, pass_number=1, prior=None, dev_changes=None)

    assert len(prompts) == 2
    assert all("- an advisory for the reviewer" in p for p in prompts)


def test_setup_creates_the_run_worktree_with_the_plan_document_inside_it(tmp_path):
    repo, plan = _git_repo_with_plan(tmp_path)

    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)

    assert paths.worktree == orchestrate.worktree.run_worktree_path(repo, "plan")
    assert paths.worktree.is_dir() and paths.worktree != paths.repo_root
    assert paths.plan_file == paths.worktree / "plan.md"
    assert paths.plan_file.read_text() == VALID_PLAN
    assert paths.operator_plan_file == plan  # the operator's own file -- untouched, never mutated


def test_setup_seeds_the_worktree_from_the_operators_uncommitted_edit_not_the_stale_committed_version(tmp_path):
    """review0 CRITICAL finding (orchestrate.py:446): the plan file is
    already git-tracked (`_git_repo_with_plan()` commits it once), then the
    operator edits it further WITHOUT committing and runs refine-plan.
    `git worktree add` checks out whatever is COMMITTED at `base` -- so the
    freshly created worktree already has a copy of the plan file at that
    stale commit, and checking `wt_plan_file.exists()` alone (the original
    condition) would skip the real seed, silently running the whole
    revision -- and, on CONVERGED, the copy-back -- against the stale text,
    discarding the operator's own uncommitted edit."""
    repo, plan = _git_repo_with_plan(tmp_path)
    revised = VALID_PLAN + "\n<!-- operator's own uncommitted edit -->\n"
    plan.write_text(revised, encoding="utf-8")  # uncommitted -- git status is dirty

    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)

    assert paths.plan_file.read_text() == revised  # NOT the stale committed VALID_PLAN
    assert paths.draft_orig.read_text() == revised  # the baseline captured matches too


def test_restart_reseeds_the_worktree_from_the_operators_latest_uncommitted_edit(tmp_path):
    """The same bug, via `--restart` (`clear_run()` -> fresh `setup()`):
    the README says use `--restart` specifically when the draft itself
    changed, so a stale reseed here defeats the one thing `--restart`
    exists to do."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    assert paths.plan_file.read_text() == VALID_PLAN

    revised = VALID_PLAN + "\n<!-- a further uncommitted revision -->\n"
    plan.write_text(revised, encoding="utf-8")
    orchestrate.clear_run(paths)

    paths2 = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths2)

    assert paths2.plan_file.read_text() == revised


def test_the_rerun_hint_names_the_operators_own_file_not_the_worktree_copy(tmp_path, monkeypatch):
    """review0 HIGH finding (report.py:133): printing `paths.plan_file`
    (the worktree copy) would have the operator re-run `refine-plan` against
    the worktree itself; `paths_for()` would then resolve `repo_root` to
    the worktree, `operator_plan_file == plan_file`, and a later CONVERGED
    would hit `SameFileError` in `_finish_converged()`'s `shutil.copy()`."""
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("a persistent nit", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=2)

    assert result.outcome == "INCOMPLETE"
    assert result.paths.plan_file != result.paths.operator_plan_file  # sanity: really used a worktree copy

    from reasona.plan import report as plan_report

    rerun_line = next(ln for ln in plan_report.render(result).splitlines() if ln.startswith("re-run:"))
    assert str(plan) in rerun_line
    assert str(result.paths.worktree) not in rerun_line


def test_a_zero_commit_git_repo_falls_back_to_running_in_place_instead_of_crashing(tmp_path, monkeypatch):
    """review0 HIGH finding (orchestrate.py:443), scenario (a): a git repo
    with no commit and no remote has nothing for `RUN_WORKTREE_BASE` to
    resolve, so
    `ensure_run_worktree()` raises `RuntimeError`. `setup()` is called
    OUTSIDE `run()`'s own try/except block (module-level `run()`, before
    its `try:`), so letting that escape would exit `run()` with an
    uncaught traceback -- `_cmd_refine_plan()` has no handling around it --
    instead of a `RunResult`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    # Deliberately NOT `_init_git_repo()`: this test is about a repo with
    # nothing for `RUN_WORKTREE_BASE` to resolve, and that factory makes a
    # root commit and an `origin` precisely so the base DOES resolve.
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
    plan = repo / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "CONVERGED"  # never crashes -- falls back to running in place
    assert any("run worktree" in w for w in result.warnings)
    assert result.paths.plan_file == result.paths.operator_plan_file == plan
    assert not (repo / ".worktrees").is_dir()  # no partial worktree left behind either


def test_a_leftover_worktree_branch_falls_back_to_running_in_place_instead_of_crashing(tmp_path, monkeypatch):
    """review0 HIGH finding (orchestrate.py:443), scenario (b): the
    operator manually deletes a leftover worktree directory from a prior
    run (not via `git worktree remove`) -- the branch survives, and a
    fresh `git worktree add -b <same branch>` fails with 'a branch named
    ... already exists'. Must fall back, not crash `run()`."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths0 = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths0)
    run_worktree = paths0.worktree
    subprocess.run(["rm", "-rf", str(run_worktree)], check=True)
    assert not run_worktree.is_dir()
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "CONVERGED"
    assert any("run worktree" in w for w in result.warnings)
    assert result.paths.plan_file == result.paths.operator_plan_file == plan


def test_a_hand_edit_between_resumed_runs_ends_the_resume_and_stays_in_place(tmp_path, monkeypatch):
    """final_audit HIGH finding (orchestrate.py:962 / setup): a RESUMED run
    (`existed=True`) never reseeds the worktree from `operator_plan_file`,
    by design -- so an edit the operator makes to their OWN file between
    two runs is read nowhere, and CONVERGED's copy-back then overwrote it
    with a revision based on the pre-edit text. It used to be warned about
    and the run carried on; an edit that is not a decision now ends the
    resume before anything runs, and the operator's file keeps it."""
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake_incomplete(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("a persistent nit", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake_incomplete)
    r1 = orchestrate.run(str(plan), workdir=repo, max_cycles=2)
    assert r1.outcome == "INCOMPLETE"

    hand_edit = plan.read_text() + "\n<!-- operator's own hand edit between runs -->\n"
    plan.write_text(hand_edit, encoding="utf-8")
    r2 = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert r2.outcome == "ABORT"
    assert str(plan) in r2.reason
    assert plan.read_text(encoding="utf-8") == hand_edit
    assert r2.worktree_path is not None and r2.worktree_path.is_dir()


def test_a_hand_edit_made_while_a_run_goes_is_backed_up_before_the_copy_back(tmp_path, monkeypatch):
    """A resume checks the operator's file once, at its start. An edit made
    after that is still overwritten on CONVERGED, so it is backed up first
    and stays recoverable."""
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)
    hand_edit = VALID_PLAN + "\n<!-- operator's own hand edit mid-run -->\n"

    def fake_pass(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        plan.write_text(hand_edit, encoding="utf-8")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake_pass)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "CONVERGED"
    backup = result.paths.rundir / "operator.pre-copyback.md"
    assert backup.read_text(encoding="utf-8") == hand_edit


def test_a_draft_too_empty_abort_never_creates_a_worktree_so_a_later_fix_reseeds_cleanly(tmp_path, monkeypatch):
    """final_audit HIGH finding (orchestrate.py:986 / run): an ABORT for
    'draft too empty' happens before the dev role is ever dispatched --
    there is no partial revision worth keeping. Previously it still
    created (and kept) a run worktree; a subsequent run, after the
    operator filled in a real PR section, would resume that SAME empty
    worktree (`existed=True` skips reseeding) and repeat the identical
    ABORT forever regardless of what the operator's file now says."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    plan = repo / "plan.md"
    plan.write_text("# just a title, no PRs\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    r1 = orchestrate.run(str(plan), workdir=repo, max_cycles=8)
    assert r1.outcome == "ABORT"
    assert "too empty" in r1.reason
    assert r1.worktree_path is None
    assert not orchestrate.worktree.run_worktree_path(repo, "plan").is_dir()  # no worktree left behind at all

    plan.write_text(VALID_PLAN, encoding="utf-8")  # the operator fixes their OWN file
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r2 = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert r2.outcome == "CONVERGED"  # reseeds cleanly instead of repeating the same ABORT


def test_setup_skips_the_worktree_entirely_on_a_non_git_target(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")

    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    assert paths.worktree == paths.repo_root
    assert paths.plan_file == paths.operator_plan_file == plan
    assert not (tmp_path / ".worktrees").exists()


def test_draft_orig_is_written_outside_the_run_worktree(tmp_path):
    repo, plan = _git_repo_with_plan(tmp_path)

    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)

    assert paths.draft_orig.is_file()
    assert paths.worktree not in paths.draft_orig.parents


def test_dev_fix_dispatches_with_the_run_worktree_as_its_working_directory(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    seen_workdirs = []

    def fake_run_role(**kw):
        seen_workdirs.append(kw["workdir"])
        log_path = Path(kw["log_path"])
        result_path = out_for_log(log_path)
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert seen_workdirs == [paths.worktree]
    assert paths.worktree != paths.repo_root


def test_dev_fix_reverts_a_decided_tag_dev_wrote_on_its_own(tmp_path, monkeypatch):
    """The 57-dev/plan-10 report: `refine-plan`'s own dev role wrote
    `decided:` onto an Open-decisions entry it had no business deciding --
    deciding is the operator's step. The fake below plays that dev,
    editing the plan file exactly as a real dispatch would before it ever
    reports its RESULT; `dev_fix()` must undo it before returning."""
    repo, plan, paths = _resumable(tmp_path)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        text = paths.plan_file.read_text(encoding="utf-8")
        text = text.replace(
            "- [key: retry] What retry policy?\n  - Default if unresolved: none\n",
            "- [key: retry] What retry policy?\n  - Default if unresolved: none\n  - decided: none -- obviously right\n",
        )
        paths.plan_file.write_text(text, encoding="utf-8")
        log_path = Path(kw["log_path"])
        _answer(out_for_log(log_path), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    dr = orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert dr.self_decided_reverted == ("retry",)
    assert "decided:" not in paths.plan_file.read_text(encoding="utf-8")


def test_dev_fix_leaves_an_operator_made_decision_alone(tmp_path, monkeypatch):
    """Not dev's own turn to have decided anything -- the decision was
    already on the plan file before `dev_fix()` ever dispatched, from an
    earlier legitimate operator resume."""
    repo, plan = _git_repo_with_plan(tmp_path)
    decided_section = _SECTION.replace(
        "  - Default if unresolved: none\n", "  - Default if unresolved: none\n  - decided: exponential\n",
    )
    plan.write_text(VALID_PLAN + decided_section, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        log_path = Path(kw["log_path"])
        _answer(out_for_log(log_path), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    dr = orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert dr.self_decided_reverted == ()
    assert "decided: exponential" in paths.plan_file.read_text(encoding="utf-8")


def test_dev_fix_restores_an_operator_decision_dev_dropped(tmp_path, monkeypatch):
    """62-1-dev, project-e plan 62-1: consolidation split a PR and the run's copy
    lost the operator's `decided:`. dev never takes a decision away."""
    repo, plan = _git_repo_with_plan(tmp_path)
    decided_section = _SECTION.replace(
        "  - Default if unresolved: none\n", "  - Default if unresolved: none\n  - decided: exponential\n",
    )
    plan.write_text(VALID_PLAN + decided_section, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        text = paths.plan_file.read_text(encoding="utf-8")
        paths.plan_file.write_text(text.replace("  - decided: exponential\n", ""), encoding="utf-8")
        _answer(out_for_log(Path(kw["log_path"])), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert "decided: exponential" in paths.plan_file.read_text(encoding="utf-8")


def test_dev_fix_lets_dev_write_back_the_operators_own_decision(tmp_path, monkeypatch):
    """The run's copy already lost the decision before this turn; dev
    restoring the operator's choice is not dev deciding."""
    repo, plan = _git_repo_with_plan(tmp_path)
    decided_section = _SECTION.replace(
        "  - Default if unresolved: none\n", "  - Default if unresolved: none\n  - decided: exponential\n",
    )
    plan.write_text(VALID_PLAN + decided_section, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    paths.plan_file.write_text(VALID_PLAN + _SECTION, encoding="utf-8")
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        text = paths.plan_file.read_text(encoding="utf-8")
        paths.plan_file.write_text(
            text.replace("  - Default if unresolved: none\n",
                         "  - Default if unresolved: none\n  - decided: exponential\n"),
            encoding="utf-8",
        )
        _answer(out_for_log(Path(kw["log_path"])), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    dr = orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert dr.self_decided_reverted == ()
    assert "decided: exponential" in paths.plan_file.read_text(encoding="utf-8")


def test_dev_fix_keeps_a_decided_entry_and_reports_what_it_cannot_keep(tmp_path, monkeypatch, capsys):
    """65-plan, project-e plans 60-64-1: dev reworded decided entries and changed
    the body implementing them without asking. The entry is put back; a
    `revisits:` entry and a changed citing paragraph are reported."""
    repo, plan = _git_repo_with_plan(tmp_path)
    cited = VALID_PLAN.replace("- [ ] do the thing", "- [ ] retry three times (`[key: retry]`)")
    plan.write_text(cited + _SECTION + "  - decided: exponential\n", encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        text = paths.plan_file.read_text(encoding="utf-8")
        text = text.replace("What retry policy?", "What retry policy, per PR?")
        text = text.replace("retry three times", "retry five times")
        text += "- [key: retry-revisit] Five retries or three?\n  - escalated: review wants five\n  - revisits: [key: retry]\n"
        paths.plan_file.write_text(text, encoding="utf-8")
        _answer(out_for_log(Path(kw["log_path"])), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    text = paths.plan_file.read_text(encoding="utf-8")
    assert "- [key: retry] What retry policy?\n" in text
    assert "retry five times" in text  # reported, never reverted
    err = capsys.readouterr().err
    assert "decided entry [key: retry]" in err
    assert "revisit [key: retry] in [key: retry-revisit]" in err
    assert "body text citing the decided [key: retry]" in err


def test_dev_fix_writes_where_body_text_citing_a_decision_changed(tmp_path, monkeypatch, capsys):
    """66-plan (project-e plan 66): the warning named the key only; it now names
    a file holding the section and the changed lines."""
    repo, plan = _git_repo_with_plan(tmp_path)
    cited = VALID_PLAN.replace("- [ ] do the thing", "- [ ] retry three times (`[key: retry]`)")
    plan.write_text(cited + _SECTION + "  - decided: exponential\n", encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        text = paths.plan_file.read_text(encoding="utf-8")
        paths.plan_file.write_text(text.replace("retry three times", "retry five times"), encoding="utf-8")
        _answer(out_for_log(Path(kw["log_path"])), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    err = capsys.readouterr().err
    detail = paths.logdir / "decided-body-changes.md"
    assert str(detail) in err
    written = detail.read_text(encoding="utf-8")
    assert "[key: retry]" in written and "## PR 1:" in written
    assert "[-three-]{+five+}" in written


def test_dev_fix_reports_nothing_when_dev_leaves_decisions_alone(tmp_path, monkeypatch, capsys):
    repo, plan = _git_repo_with_plan(tmp_path)
    cited = VALID_PLAN.replace("- [ ] do the thing", "- [ ] retry three times (`[key: retry]`)")
    plan.write_text(cited + _SECTION + "  - decided: exponential\n", encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        text = paths.plan_file.read_text(encoding="utf-8")
        paths.plan_file.write_text(text.replace("**Rollback**: revert", "**Rollback**: git revert"), encoding="utf-8")
        _answer(out_for_log(Path(kw["log_path"])), DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    err = capsys.readouterr().err
    assert "[key: retry]" not in err


def test_dev_fix_from_final_review_requires_a_pass_number(tmp_path):
    """Without this, a caller that forgets `pass_number` would silently
    reach `DispatchDescriptor(cycle="cNone", ...)` -- a non-empty `cycle`
    the descriptor's own empty-cycle guard cannot catch."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    with pytest.raises(ValueError, match="pass_number"):
        orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[], from_final_review=True)


def test_dev_fix_main_and_final_phases_resolve_two_different_sessions(tmp_path, monkeypatch):
    """PR 5 Tests, plan-half positive/negative pair: "two phases dispatching
    the same role/index resolve two distinct entries and two distinct ids,
    in each half" / "the two halves never read each other's, whatever the
    phase." Before `dispatch_role()` took `phase` as a required argument
    forwarded from its caller, both a `main`-phase review fix and a
    `final`-phase one resolved through `_WARMUP_NAMING[DEV_SESSION_ROLE][0]
    == "main"` regardless of which one actually dispatched, so the SECOND
    call below would have resumed the FIRST call's session instead of
    minting its own."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def fake_run_role(**kw):
        log_path = Path(kw["log_path"])
        result_path = out_for_log(log_path)
        _answer(result_path, DEV_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=1, blocking=[])
    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[], from_final_review=True, pass_number=1)

    main_entry = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "main", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    final_entry = session_store.load_session(
        paths.workdir, paths.plan_name, orchestrate.SESSION_STAGE, "final", orchestrate.DEV_SESSION_ROLE, 1,
        half=orchestrate.SESSION_HALF,
    )
    assert main_entry is not None
    assert final_entry is not None
    assert main_entry["session_id"] != final_entry["session_id"]


def test_a_single_reviewer_dispatches_in_the_run_worktree_not_the_checkout(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    monkeypatch.setattr("time.sleep", lambda s: None)

    seen_workdirs = []

    def fake_run_role(**kw):
        seen_workdirs.append(kw["workdir"])
        log_path = Path(kw["log_path"])
        result_path = out_for_log(log_path)
        _answer(result_path, REVIEW_PASS)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)

    # a single reviewer never gets its own throwaway worktree -- it dispatches
    # via `dispatch_role()`'s own default, which is now the run worktree, not
    # `paths.repo_root` (the operator's checkout).
    assert seen_workdirs == [paths.worktree]
    assert paths.worktree != paths.repo_root


def test_concurrent_reviewer_worktrees_are_branched_off_the_run_worktree_not_the_checkout(tmp_path, monkeypatch):
    """The PR item this proves: per-reviewer throwaway worktrees are now
    branched off `paths.worktree`, not `paths.repo_root` -- a commit that
    exists ONLY in the run worktree (never reaches the checkout) must still
    be visible to a concurrently-dispatched reviewer."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)

    (paths.worktree / "run-only.txt").write_text("only in the run worktree\n")
    subprocess.run(["git", "add", "-A"], cwd=str(paths.worktree), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "dev edit"], cwd=str(paths.worktree), check=True)
    assert not (repo / "run-only.txt").exists()  # never reached the checkout

    seen_cwds = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            seen_cwds.append(cwd)
            assert cwd is not None and (cwd / "run-only.txt").is_file()
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    reviewers = [
        ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default"),
        ResolvedModel(role="review", model="sonnet", adapter="claude", effort="high", source="default"),
    ]
    orchestrate.review_all(paths=paths, reviewers=reviewers, cycle=0, prior=None, escalated_keys=set(), dev_changes=None)

    assert len(seen_cwds) == 2
    assert all(c != paths.repo_root for c in seen_cwds)


def test_a_commit_lands_in_the_worktree_after_every_dev_authored_write(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- edit -->\n")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)

    def _log_count():
        out = subprocess.run(
            ["git", "log", "--oneline"], cwd=str(paths.worktree), capture_output=True, text=True, check=True,
        ).stdout
        return len(out.strip().splitlines())

    before = _log_count()
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")
    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert _log_count() == before + 1


def test_the_run_worktree_is_removed_after_a_converged_copy_back(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev":
            paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- edit -->\n")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "CONVERGED"
    assert result.worktree_path is None
    run_worktree = orchestrate.worktree.run_worktree_path(repo, "plan")
    assert not run_worktree.is_dir()
    assert "<!-- edit -->" in plan.read_text()  # the finished document landed on the operator's own file


def test_a_delivery_failure_on_convergence_aborts_cleanly_instead_of_crashing(tmp_path, monkeypatch):
    """final_audit MEDIUM advisory (orchestrate.py:962, closed alongside
    the BLOCKING fixes above): `_finish_converged()` runs inside `run()`'s
    own `try`/`except AbortRun` block, but used to let a plain `OSError`
    (the operator's file went read-only, disk full) escape uncaught, past
    any `RunResult` `_cmd_refine_plan()` could report -- the same class of
    gap commit 60c558b already closed for `setup()`'s own worktree
    creation."""
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)

    real_write = Path.write_text

    def failing_write(self, *a, **kw):
        if self == plan:
            raise OSError("simulated: destination is read-only")
        return real_write(self, *a, **kw)

    monkeypatch.setattr(Path, "write_text", failing_write)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "ABORT"
    assert "simulated: destination is read-only" in result.reason
    run_worktree = orchestrate.worktree.run_worktree_path(repo, "plan")
    assert run_worktree.is_dir()  # the finished document is still safe there, not lost


def test_the_run_worktree_is_kept_on_incomplete_and_the_report_names_its_path(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("a persistent nit", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=2)

    assert result.outcome == "INCOMPLETE"
    run_worktree = orchestrate.worktree.run_worktree_path(repo, "plan")
    assert result.worktree_path == run_worktree
    assert run_worktree.is_dir()

    from reasona.plan import report as plan_report

    assert str(run_worktree) in plan_report.render(result)


def test_the_run_worktree_is_kept_on_abort_and_the_checkouts_own_copy_stays_byte_identical(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            return "garbage, no RESULT block at all"
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "ABORT"
    run_worktree = orchestrate.worktree.run_worktree_path(repo, "plan")
    assert result.worktree_path == run_worktree
    assert run_worktree.is_dir()

    from reasona.plan import report as plan_report

    assert str(run_worktree) in plan_report.render(result)
    # negative: nothing is EVER copied back on ABORT -- the operator's own
    # checkout must stay exactly what they wrote, byte for byte.
    assert plan.read_text() == VALID_PLAN


def test_operators_checkout_stays_untouched_mid_run_even_with_a_single_reviewer(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)
    original = plan.read_text()
    checkpoints = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev":
            paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- mid-run edit -->\n")
        checkpoints.append(plan.read_text())
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=repo, max_cycles=8)

    assert result.outcome == "CONVERGED"
    assert checkpoints  # the fake actually ran
    assert all(c == original for c in checkpoints)  # untouched at every single dispatch during the run
    assert "<!-- mid-run edit -->" in plan.read_text()  # only the FINAL copy-back changes it


def test_resumed_setup_reuses_the_existing_run_worktree_rather_than_creating_a_second(tmp_path):
    repo, plan = _git_repo_with_plan(tmp_path)

    paths1 = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths1)
    (paths1.worktree / "progress.txt").write_text("mid-run progress\n")

    paths2 = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths2)

    assert paths2.worktree == paths1.worktree
    assert (paths2.worktree / "progress.txt").is_file()  # in-progress work survives, not recreated
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=str(repo), capture_output=True, text=True, check=True,
    ).stdout
    assert out.count("worktree ") == 2  # the main checkout plus the ONE run worktree -- no second created


def test_restart_removes_the_existing_run_worktree_before_recreating_it(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("a persistent nit", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r1 = orchestrate.run(str(plan), workdir=repo, max_cycles=1)
    assert r1.outcome == "INCOMPLETE"
    run_worktree = orchestrate.worktree.run_worktree_path(repo, "plan")
    assert run_worktree.is_dir()
    (run_worktree / "leftover.txt").write_text("stale progress\n")

    r2 = orchestrate.run(str(plan), workdir=repo, max_cycles=1, restart=True)
    assert r2.outcome == "INCOMPLETE"
    assert not (run_worktree / "leftover.txt").exists()  # fresh worktree, old progress gone


def test_restart_warns_when_the_existing_worktree_cannot_be_removed(tmp_path, monkeypatch):
    """final_audit MEDIUM advisory (orchestrate.py:206, closed alongside
    the BLOCKING fixes above): `remove_run_worktree()` never raises on a
    failed removal (`_shell.run()`'s own contract), so a locked/busy
    worktree would otherwise be silently REUSED by the very next
    `setup()` call (`existed` reads true) -- defeating what `--restart`
    was asked to do, with no warning anywhere."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    assert paths.worktree.is_dir()

    monkeypatch.setattr(orchestrate.worktree, "remove_run_worktree", lambda workdir, plan_name, *, segment: None)  # simulate a failed removal
    warnings = orchestrate.clear_run(paths)

    assert any("could not remove" in w for w in warnings)
    assert paths.worktree.is_dir()  # still there -- the removal really did "fail"


# ---------------------------------------------------------------------------
# worktree_guard on the plan half (PR 3) -- `review_all()`/`final_review()`
# each wrap their WHOLE dispatch batch in one capture()/enforce() pair, a
# guard trip untrusts every reviewer the step ran and retries the step
# whole, and a nongit target falls back to hashing the plan document since
# `worktree_guard` itself is git-only.
# ---------------------------------------------------------------------------


def test_a_clean_review_step_passes_through_untouched(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    monkeypatch.setattr(orchestrate, "dispatch_role", lambda **kw: REVIEW_PASS)
    result = orchestrate.review_all(
        paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert result.verdict == "PASS"
    assert result.warnings == []


def test_review_step_guard_trip_reverts_a_tracked_file_edit_and_retries_clean(tmp_path, monkeypatch):
    """A reviewer that "helpfully" edits a tracked file mid-step gets that
    edit reverted (`git reset --hard` + `clean -fd`), the whole attempt is
    discarded (never fed into the verdict), and the step is retried within
    its own three-attempt budget -- the NEXT attempt, being clean, produces
    the real verdict."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    tracked = paths.worktree / "plan.md"

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            tracked.write_text(tracked.read_text() + "\n<!-- a reviewer's own edit -->\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.review_all(
        paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert calls["n"] == 2  # attempt 1 tripped, attempt 2 was clean
    assert result.verdict == "PASS"
    assert "<!-- a reviewer's own edit -->" not in tracked.read_text()  # reverted
    assert any("worktree guard tripped" in w for w in result.warnings)


def test_review_step_guard_trip_never_reverts_the_devs_own_uncommitted_edit(tmp_path, monkeypatch):
    """HIGH final-audit finding (orchestrate.py:276): `_commit_worktree()`
    is best-effort AND SILENT (a failing pre-commit hook, `commit.
    gpgsign=true` with nothing to sign with, a missing `user.email`/`user.
    name`), so the dev's latest revision can still be sitting UNCOMMITTED
    in the worktree when a reviewer trips the guard. `worktree_guard.
    enforce()`'s `git reset --hard <captured HEAD>` alone would wind the
    plan document back to its last COMMIT -- silently destroying the dev's
    whole revision, not just the tripping reviewer's stray edit. The guard
    must restore the dev's own uncommitted content after the revert, the
    same way it already restores the plan document on the non-git path."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    tracked = paths.worktree / "plan.md"

    # Simulate a dev fix whose `_commit_worktree()` silently no-op'd (a
    # failing pre-commit hook) -- the dev's edit is real but UNCOMMITTED,
    # so `git status --porcelain` is dirty when the reviewer step captures.
    dev_edit = tracked.read_text() + "\n<!-- dev's uncommitted revision -->\n"
    tracked.write_text(dev_edit)

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            tracked.write_text(tracked.read_text() + "\n<!-- a reviewer's own stray edit -->\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.review_all(
        paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert calls["n"] == 2  # attempt 1 tripped, attempt 2 was clean
    assert result.verdict == "PASS"
    assert any("worktree guard tripped" in w for w in result.warnings)
    final = tracked.read_text()
    assert "<!-- dev's uncommitted revision -->" in final  # the dev's own edit survives
    assert "<!-- a reviewer's own stray edit -->" not in final  # the reviewer's edit is still reverted


def test_review_step_guard_trip_reverts_a_rogue_commit(tmp_path, monkeypatch):
    """A reviewer that commits mid-step has `HEAD` restored, not just its
    working-tree edit undone."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    def _head():
        return subprocess.run(
            ["git", "-C", str(paths.worktree), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
        ).stdout.strip()

    head_before = _head()
    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            (paths.worktree / "rogue.txt").write_text("committed by a read-only role\n")
            subprocess.run(["git", "-C", str(paths.worktree), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(paths.worktree), "commit", "-q", "-m", "rogue commit"], check=True,
            )
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.review_all(
        paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert result.verdict == "PASS"
    assert _head() == head_before  # the rogue commit is gone, HEAD restored
    assert not (paths.worktree / "rogue.txt").exists()


def test_review_step_guard_trip_removes_a_file_a_reviewer_created(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    created = paths.worktree / "notes-from-a-reviewer.md"

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            created.write_text("a reviewer is not supposed to create files either\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)

    assert not created.exists()  # `clean -fd` caught the untracked file


def test_review_step_guard_revert_leaves_a_gitignored_path_alone(tmp_path, monkeypatch):
    """`clean -fd` (never `-x`/`-X`) must never remove a `.gitignore`d
    path -- a per-worktree build/cache directory the role never wrote to."""
    repo, plan = _git_repo_with_plan(tmp_path)
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add gitignore"], check=True)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    ignored_dir = paths.worktree / "ignored"
    ignored_dir.mkdir()
    (ignored_dir / "cache.bin").write_text("survives\n", encoding="utf-8")
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            (paths.worktree / "rogue.txt").write_text("tripped it\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)

    assert (ignored_dir / "cache.bin").exists()  # never touched


def test_review_step_guard_trip_retries_then_aborts_after_three_attempts(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        (paths.worktree / "rogue.txt").write_text("still writing\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    try:
        orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
        assert False, "expected AbortRun"
    except orchestrate.AbortRun as e:
        assert "worktree guard tripped" in str(e)

    assert calls["n"] == config_file.REFINE_PLAN_DEFAULTS["inconclusive_attempts"]  # the three-attempt budget, then abort
    assert not (paths.worktree / "rogue.txt").exists()


def test_review_step_guard_captures_once_per_step_not_once_per_reviewer(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    reviewers = [
        ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default"),
        ResolvedModel(role="review", model="sonnet", adapter="claude", effort="high", source="default"),
    ]
    capture_calls = {"n": 0}
    real_capture = orchestrate._guard_capture

    def _counting_capture(paths):
        capture_calls["n"] += 1
        return real_capture(paths)

    monkeypatch.setattr(orchestrate, "_guard_capture", _counting_capture)
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda **kw: REVIEW_PASS)

    result = orchestrate.review_all(
        paths=paths, reviewers=reviewers, cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert result.verdict == "PASS"
    assert capture_calls["n"] == 1  # two reviewer dispatches, ONE snapshot/check pair


def test_final_review_step_gets_its_own_guard_pair_and_reverts_a_trip(tmp_path, monkeypatch):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    final_model = ResolvedModel(role="final_audit", model="opus", adapter="claude", effort="high", source="default")

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            (paths.worktree / "rogue.txt").write_text("a final-audit role should not write either\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    r, warnings = orchestrate.final_review(paths=paths, final_model=final_model, pass_number=1, prior=None, dev_changes=None)

    assert r.verdict == "PASS"
    assert calls["n"] == 2
    assert not (paths.worktree / "rogue.txt").exists()
    assert any("worktree guard tripped" in w for w in warnings)


def test_dev_role_edits_and_commits_are_never_guarded(tmp_path, monkeypatch):
    """The dev role writes the document and is exempt -- neither `dev_fix()`
    nor `consolidate()` ever wraps its dispatch in a `worktree_guard` pair."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    dev_model = ResolvedModel(role="dev", model="opus", adapter="claude", effort="high", source="default")

    capture_calls = {"n": 0}
    real_capture = orchestrate._guard_capture

    def _counting_capture(paths):
        capture_calls["n"] += 1
        return real_capture(paths)

    monkeypatch.setattr(orchestrate, "_guard_capture", _counting_capture)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- dev edit -->\n")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[])

    assert capture_calls["n"] == 0
    assert "<!-- dev edit -->" in paths.plan_file.read_text()


def test_nongit_target_guard_hashes_the_plan_document_and_restores_it_on_a_mismatch(tmp_path, monkeypatch):
    """`nongit-fallback` (decided (i)): `worktree_guard.capture()`/
    `enforce()` are git-only -- `_git()` swallows a failed command into
    `None`, so on a non-git target `before`/`after` both read back as the
    SAME empty `WorktreeState` on every call and a real violation would
    never be seen. A non-git run must use the narrower, plan-document-hash
    check instead of silently skipping the guard."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    assert not paths.is_git_repo
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- a reviewer's own edit -->\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.review_all(
        paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert calls["n"] == 2
    assert result.verdict == "PASS"
    assert "<!-- a reviewer's own edit -->" not in paths.plan_file.read_text()


def test_nongit_target_guard_never_touches_git_at_all(tmp_path, monkeypatch):
    """The nongit fallback must never invoke `reset`/`clean` -- there is no
    worktree this project created to reset outside a git repo, and the
    operator's own directory may hold work this run knows nothing about."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")

    git_calls = {"n": 0}
    real_run = subprocess.run

    def _spy_run(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            git_calls["n"] += 1
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", _spy_run)

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- edit -->\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.review_all(paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)

    assert git_calls["n"] == 0


def test_worktree_creation_failure_fallback_guard_never_resets_the_operator_checkout(tmp_path, monkeypatch):
    """CRITICAL fix: `paths.is_git_repo` alone cannot distinguish a real run
    worktree from `setup()`'s own creation-failure fallback (a leftover
    branch from a manually deleted worktree dir, scenario (b) above) --
    both leave `paths.is_git_repo` `True`, but the fallback never moves
    `paths.worktree` away from `paths.repo_root`, so `paths.worktree` IS
    the operator's own checkout. `_guard_capture()`/`_guard_enforce()` must
    branch on `_has_run_worktree(paths)`, not `paths.is_git_repo`, or a
    guard trip in this state runs `git reset --hard`/`git clean -fd`
    straight against the operator's checkout -- destroying uncommitted work
    that has nothing to do with this run."""
    repo, plan = _git_repo_with_plan(tmp_path)
    operator_owned = repo / "operator_owned.txt"
    operator_owned.write_text("committed baseline\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add operator_owned.txt"], cwd=str(repo), check=True)

    paths0 = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths0)
    subprocess.run(["rm", "-rf", str(paths0.worktree)], check=True)  # leftover branch survives

    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)  # ensure_run_worktree() fails (branch already exists) -> falls back in place
    assert paths.is_git_repo
    assert not orchestrate._has_run_worktree(paths)
    assert paths.worktree == paths.repo_root == repo

    # Work of the operator's own that this run never touched and knows nothing about.
    operator_owned.write_text("committed baseline\nan uncommitted operator edit\n", encoding="utf-8")
    untracked = repo / "operator_scratch.txt"
    untracked.write_text("operator's own untracked scratch file\n", encoding="utf-8")

    reviewer = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
    git_calls = {"n": 0}
    real_run = subprocess.run

    def _spy_run(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            git_calls["n"] += 1
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", _spy_run)

    calls = {"n": 0}

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        calls["n"] += 1
        if calls["n"] == 1:
            paths.plan_file.write_text(paths.plan_file.read_text() + "\n<!-- a reviewer's own edit -->\n")
        return REVIEW_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.review_all(
        paths=paths, reviewers=[reviewer], cycle=0, prior=None, escalated_keys=set(), dev_changes=None,
    )

    assert calls["n"] == 2  # attempt 1 tripped (plan doc hash mismatch), attempt 2 was clean
    assert result.verdict == "PASS"
    assert any("worktree guard tripped" in w for w in result.warnings)
    assert git_calls["n"] == 0  # never invoked git -- routed into the plan-hash fallback, not `git reset`/`clean`
    assert "<!-- a reviewer's own edit -->" not in plan.read_text()  # the reviewer's own edit IS reverted
    assert operator_owned.read_text() == "committed baseline\nan uncommitted operator edit\n"  # survives untouched
    assert untracked.is_file()  # survives untouched -- never `git clean -fd`ed


def _write_limits(root, **limits):
    """`<root>/.reasona/reasona.yml` with a `refine_plan:` block -- the file
    `_limit()` re-reads at every judgment."""
    (root / ".reasona").mkdir(parents=True, exist_ok=True)
    body = "refine_plan:\n" + "".join(f"  {k}: {v}\n" for k, v in limits.items())
    (root / ".reasona" / "reasona.yml").write_text(body, encoding="utf-8")


def test_cycles_from_reasona_yaml_caps_the_loop(tmp_path, monkeypatch):
    """`--max-cycles` was the only way to reach this cap, and a flag is
    fixed for the life of the process. Unflagged, the loop reads
    `refine_plan.cycles` instead."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _write_limits(tmp_path, cycles=2)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path)

    assert result.outcome == "INCOMPLETE"
    assert result.cycles == 2  # not REFINE_PLAN_DEFAULTS["cycles"], which is 8
    assert result.max_cycles is None  # nothing was pinned -- report.py must not echo a flag


def test_raising_cycles_mid_run_keeps_the_loop_going(tmp_path, monkeypatch):
    """The point of resolving per cycle rather than once: an operator
    watching a run that is converging but about to run out raises the key
    and THIS run keeps going. Resolved once at entry, the raise could only
    ever reach the next launch."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _write_limits(tmp_path, cycles=2)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            # Cycle 1 is where a run capped at 2 would have been its last.
            if cycle == 1:
                _write_limits(tmp_path, cycles=4)
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path)

    assert result.outcome == "INCOMPLETE"
    assert result.cycles == 4


def _write_cfg(root, text):
    (root / ".reasona").mkdir(parents=True, exist_ok=True)
    (root / ".reasona" / "reasona.yml").write_text(text, encoding="utf-8")


def test_plan_models_edited_mid_run_reach_the_next_cycle(tmp_path, monkeypatch):
    """`plan-models:` re-read per cycle, as `refine_plan.cycles` is: an
    operator moves a role to another model without restarting the run."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _write_cfg(tmp_path, "refine_plan:\n  cycles: 2\nplan-models:\n  dev: claude:sonnet:high\n  review: claude:sonnet:high\n")
    seen = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        seen.append((role, cycle, model.model))
        if role == "plan_reviewer" and label.startswith("review-"):
            if cycle == 0:
                _write_cfg(tmp_path, "refine_plan:\n  cycles: 2\nplan-models:\n  dev: claude:opus:high\n  review: claude:opus:high\n")
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path)

    reviews = [(c, m) for r, c, m in seen if r == "plan_reviewer"]
    assert reviews[0] == (0, "sonnet")
    assert (1, "opus") in reviews
    assert (1, "sonnet") not in reviews


def test_plan_models_unchanged_keep_every_cycle_on_one_model(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _write_cfg(tmp_path, "refine_plan:\n  cycles: 2\nplan-models:\n  review: claude:sonnet:high\n")
    seen = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        seen.append((role, model.model))
        if role == "plan_reviewer" and label.startswith("review-"):
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    orchestrate.run(str(plan), workdir=tmp_path)

    assert {m for r, m in seen if r == "plan_reviewer"} == {"sonnet"}


def test_an_explicit_max_cycles_pins_the_run_against_the_config(tmp_path, monkeypatch):
    """The flag still wins where it is given -- and keeps winning for the
    whole run, so an operator who pinned a cap is not overridden by a
    `reasona.yml` edit they did not make."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _write_limits(tmp_path, cycles=8)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            _write_limits(tmp_path, cycles=8)
            return review_fail("missing a negative test", ref=f"{plan}:9")
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=1)

    assert result.cycles == 1
    assert result.max_cycles == 1


def test_format_fix_cap_comes_from_reasona_yaml(tmp_path, monkeypatch):
    """SKILL.md FORMAT_GATE's per-cycle bound, reachable without editing
    the installed package."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _write_limits(tmp_path, format_fixes=1)
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    seen = {}

    def fake_gate(paths_, dev_model, cycle, *, max_attempts, from_final_review=False, pass_number=None):
        seen["max_attempts"] = max_attempts
        return {}, ()

    monkeypatch.setattr(orchestrate, "_drive_format_gate", fake_gate)
    monkeypatch.setattr(orchestrate, "dev_fix", lambda **kw: roles.DevResult(result="PASS", changes="c"))
    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    orchestrate._dev_fix_and_gate(paths, model, 1, [roles.Finding(ref=None, desc="d")])

    assert seen["max_attempts"] == 1


def test_a_final_passs_format_fix_carries_that_passs_own_number(tmp_path, monkeypatch):
    """`_drive_format_gate()`'s own `dev_fix()` calls used to leave
    `from_final_review`/`pass_number` at their defaults, so a format-only
    fix driven by the final pass named under `main-c{st.cycle}-dev-...`
    instead of `final-c{pass_number}-dev-...` -- misattributed to the
    main phase even though nothing in the run actually collided (`st.cycle`
    keeps climbing through the final phase and is never reused). Call-site
    regression: `_dev_fix_and_gate(..., from_final_review=True, ...)`
    routes its primary fix correctly already; this pins that the format
    gate follow-up it drives gets the same two kwargs."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    calls = []

    def fake_dev_fix(**kw):
        calls.append((kw.get("from_final_review", False), kw.get("pass_number")))
        return roles.DevResult(result="PASS", changes="c")

    reports = [{"verdict": "FAIL", "violations": ["v"]}, {"verdict": "PASS", "violations": []}]

    def fake_gate(plan_file, worktree):
        return reports.pop(0)

    monkeypatch.setattr(orchestrate, "dev_fix", fake_dev_fix)
    monkeypatch.setattr(orchestrate.format_gate, "gate", fake_gate)
    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")

    orchestrate._dev_fix_and_gate(
        paths, model, 1, [roles.Finding(ref=None, desc="d")],
        from_final_review=True, pass_number=3,
    )

    # call 0: the primary fix `_dev_fix_and_gate()` dispatches directly;
    # call 1: the format gate's own follow-up fix -- both must carry the
    # SAME final pass identity, not fall back to phase="main".
    assert calls == [(True, 3), (True, 3)]


def test_dispatch_attempt_budget_comes_from_reasona_yaml(tmp_path, monkeypatch):
    """worker.md:129's three-attempt rule, keyed on the dev half's existing
    `inconclusive_attempts` rather than a second `plan_`-prefixed spelling
    of the same rule."""
    from reasona.agent import dispatch as agent_dispatch

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _write_limits(tmp_path, inconclusive_attempts=5)
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    calls = []

    def fake_run_role(**kw):
        calls.append(kw)
        return agent_dispatch.DispatchResult(returncode=124, stderr_tail="timed out")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run_role)
    model = ResolvedModel(role="dev", model="x", adapter="claude", effort="high", source="default")
    orchestrate.dispatch_role(
        phase="main",
        role="dev", label="dev", prompt="p", model=model,
        group=_group(paths.logdir, "never-written"), paths=paths, cycle=0,
    )

    assert len(calls) == 5


# --- the operator's checkout is left aligned with the base, like run/ship --

def _behind_origin_repo(tmp_path):
    """A repo whose `origin/main` carries a commit the local checkout lacks."""
    repo, plan = _git_repo_with_plan(tmp_path)
    clone = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(_origin_of(repo)), str(clone)], check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(clone), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(clone), check=True)
    (clone / "moved-on.txt").write_text("landed while the plan was being written\n")
    subprocess.run(["git", "add", "-A"], cwd=str(clone), check=True)
    subprocess.run(["git", "commit", "-qm", "someone else's merge"], cwd=str(clone), check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=str(clone), check=True)
    return repo, plan


def _origin_of(repo):
    return subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=str(repo),
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _head_sha(repo, ref="HEAD"):
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=str(repo), capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_a_converged_run_carries_the_operator_checkout_up_to_the_base(tmp_path):
    """The document is authored and reviewed against `origin/main`
    (`RUN_WORKTREE_BASE`), and then delivered into a checkout that may be
    behind it -- so the operator reads a plan written against code their
    working tree does not have. `run-plan` and `ship-plan` both close that
    gap after they merge; this is the same close for the command that
    delivers by copying instead of merging."""
    repo, plan = _behind_origin_repo(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    # The revision the run produced. Without it the copy-back writes
    # identical bytes, git reports a clean tree either way, and the
    # fast-forward would succeed from either side of the copy -- so the
    # ORDER this function exists to fix would go unexercised.
    revised = VALID_PLAN + "\n<!-- revised by the run -->\n"
    paths.plan_file.write_text(revised, encoding="utf-8")
    behind = _head_sha(repo)

    warnings = orchestrate._finish_converged(paths)

    assert _head_sha(repo) != behind
    assert (repo / "moved-on.txt").is_file()
    assert plan.read_text() == revised  # delivered
    assert warnings == []


def test_the_document_is_delivered_even_when_the_base_cannot_be_advanced(tmp_path):
    """The negative case, and the one that decides the ORDER: a dirty
    checkout refuses the fast-forward, and the copy-back must still
    happen -- the finished document is the deliverable, the base sync is a
    convenience. Reported as a warning so the operator knows which tree
    they are reading it against."""
    repo, plan = _behind_origin_repo(tmp_path)
    # Untracked at a path the incoming commit adds, with other bytes -- the
    # fast-forward would overwrite it, so it refuses.
    (repo / "moved-on.txt").write_text("the operator is mid-edit\n")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    revised = VALID_PLAN + "\n<!-- revised by the run -->\n"
    paths.plan_file.write_text(revised, encoding="utf-8")
    behind = _head_sha(repo)

    warnings = orchestrate._finish_converged(paths)

    assert _head_sha(repo) == behind  # refused, nothing overwritten
    assert (repo / "moved-on.txt").read_text() == "the operator is mid-edit\n"
    # The CONTENT, not merely the file: the operator's own copy already
    # existed, so `is_file()` alone would pass with the delivery skipped.
    assert plan.read_text() == revised
    assert len(warnings) == 1 and "uncommitted" in warnings[0]


def _main_revises_plan(tmp_path, repo, edit):
    """Another clone lands `edit(text)` of the plan on `origin/main` -- a PR
    unit revising the plan while refine-plan runs. `text` is the file as
    committed, line endings included."""
    clone = tmp_path / "unit"
    subprocess.run(["git", "clone", "-q", str(_origin_of(repo)), str(clone)], check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(clone), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(clone), check=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=str(clone), check=True)
    doc = clone / "plan.md"
    doc.write_bytes(edit(doc.read_bytes().decode("utf-8")).encode("utf-8"))
    subprocess.run(["git", "commit", "-qam", "unit revises the plan"], cwd=str(clone), check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=str(clone), check=True)


def test_a_converged_plan_keeps_what_main_revised_during_the_run(tmp_path):
    """66-plan (plan 56 #1572's shape): copy-back advanced the checkout to
    `origin/main` and then wrote the run's revision, cut from the older
    base, over a plan main had revised meanwhile. HEAD then matched main, so
    ship-plan saw nothing to absorb and shipped the revert."""
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    _main_revises_plan(tmp_path, repo, lambda t: t + "\n<!-- main's revision -->\n")
    paths.plan_file.write_text(VALID_PLAN.replace("do the thing", "do the thing well"), encoding="utf-8")

    warnings = orchestrate._finish_converged(paths)

    delivered = plan.read_text(encoding="utf-8")
    assert "do the thing well" in delivered and "<!-- main's revision -->" in delivered
    assert any("merged" in w and "plan.md" in w for w in warnings)


def test_a_converged_plan_conflicting_with_mains_revision_is_not_delivered(tmp_path):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    _main_revises_plan(tmp_path, repo, lambda t: t.replace("do the thing", "do the thing on main"))
    paths.plan_file.write_text(VALID_PLAN.replace("do the thing", "do the thing in the run"), encoding="utf-8")

    with pytest.raises(orchestrate.AbortRun, match="conflict"):
        orchestrate._finish_converged(paths)

    assert "do the thing in the run" not in plan.read_text(encoding="utf-8")
    assert paths.plan_file.is_file()  # the finished document stays in the run worktree


def _crlf(text: str) -> bytes:
    return text.replace("\n", "\r\n").encode("utf-8")


def _only_crlf(data: bytes) -> bool:
    return data.count(b"\n") == data.count(b"\r\n")


def _crlf_repo_with_plan(tmp_path):
    """`_git_repo_with_plan()` with the plan committed in CRLF, and git
    told not to convert it -- the host's own config may say otherwise."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=str(repo), check=True)
    plan = repo / "plan.md"
    plan.write_bytes(_crlf(VALID_PLAN))
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=str(repo), check=True)
    return repo, plan


def test_a_converged_crlf_plan_is_delivered_in_crlf(tmp_path):
    """Copy-back read the revision with `read_text()` and wrote it with
    `write_text()`: every line of a CRLF plan turned LF, and the whole file
    showed as changed in what shipped."""
    repo, plan = _crlf_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    paths.plan_file.write_bytes(_crlf(VALID_PLAN.replace("do the thing", "do the thing well")))

    orchestrate._finish_converged(paths)

    assert plan.read_bytes() == _crlf(VALID_PLAN.replace("do the thing", "do the thing well"))


def test_a_converged_lf_plan_is_delivered_without_cr(tmp_path):
    repo, plan = _git_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    paths.plan_file.write_text(VALID_PLAN.replace("do the thing", "do the thing well"), encoding="utf-8")

    orchestrate._finish_converged(paths)

    assert b"\r" not in plan.read_bytes()


def test_a_crlf_plan_main_revised_during_the_run_merges_into_the_converged_plan(tmp_path):
    """The revision was LF text and the blobs CRLF bytes, so every line
    conflicted and a converged plan was never delivered."""
    repo, plan = _crlf_repo_with_plan(tmp_path)
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    _main_revises_plan(tmp_path, repo, lambda t: t + "\r\n<!-- main's revision -->\r\n")
    paths.plan_file.write_bytes(_crlf(VALID_PLAN.replace("do the thing", "do the thing well")))

    orchestrate._finish_converged(paths)

    delivered = plan.read_bytes()
    assert b"do the thing well" in delivered and b"<!-- main's revision -->" in delivered
    assert _only_crlf(delivered)


def test_a_resume_takes_a_decision_from_a_crlf_plan_in_crlf(tmp_path):
    repo, plan = _crlf_repo_with_plan(tmp_path)
    plan.write_bytes(_crlf(VALID_PLAN + _SECTION))
    orchestrate.setup(orchestrate.paths_for(str(plan), repo))
    plan.write_bytes(_crlf(VALID_PLAN + _SECTION + "  - decided: exponential\n"))

    resumed = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(resumed)

    run_copy = resumed.plan_file.read_bytes()
    assert b"decided: exponential" in run_copy and _only_crlf(run_copy)
    assert resumed.draft_orig.read_bytes() == plan.read_bytes()


def test_a_decided_entry_dev_changed_is_restored_in_crlf(tmp_path):
    repo, plan = _crlf_repo_with_plan(tmp_path)
    decided = VALID_PLAN + _SECTION + "  - decided: exponential\n"
    plan.write_bytes(_crlf(decided))
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    before = paths.plan_file.read_text(encoding="utf-8")
    paths.plan_file.write_bytes(_crlf(decided.replace("exponential", "linear")))

    orchestrate._guard_decided_entries(paths, before)

    assert paths.plan_file.read_bytes() == _crlf(decided)


def test_a_decision_dev_made_is_reverted_in_crlf(tmp_path):
    repo, plan = _crlf_repo_with_plan(tmp_path)
    plan.write_bytes(_crlf(VALID_PLAN + _SECTION))
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    before = paths.plan_file.read_text(encoding="utf-8")
    paths.plan_file.write_bytes(_crlf(VALID_PLAN + _SECTION + "  - decided: linear\n"))

    orchestrate._revert_self_decided(paths, before, before)

    after = paths.plan_file.read_bytes()
    assert b"decided:" not in after and _only_crlf(after)


def _review_paths(tmp_path, monkeypatch, desc: str):
    """A set-up run whose every review/final dispatch raises `desc`."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        return review_fail(desc)

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    return paths


_REVIEWER = ResolvedModel(role="review", model="opus", adapter="claude", effort="high", source="default")
_FINAL = ResolvedModel(role="final_audit", model="opus", adapter="claude", effort="high", source="default")


def test_a_review_finding_is_not_escalated_on_the_cycle_that_first_raises_it(tmp_path, monkeypatch):
    """`review_all()` logs the cycle before `_tag_recurrence()` looks it up,
    so the finding must not count its own record as a recurrence. Measured
    on plan 07 (2026-09-15): 40 of 41 findings escalated on first sight."""
    paths = _review_paths(tmp_path, monkeypatch, "the rollback note omits the config migration")

    r0 = orchestrate.review_all(paths=paths, reviewers=[_REVIEWER], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
    tagged = orchestrate._tag_recurrence(paths, r0.blocking, set(), cycle=0, phase="review")

    assert [f.tag for f in tagged] == [None]


def test_a_review_finding_raised_again_next_cycle_is_escalated(tmp_path, monkeypatch):
    paths = _review_paths(tmp_path, monkeypatch, "the rollback note omits the config migration")

    orchestrate.review_all(paths=paths, reviewers=[_REVIEWER], cycle=0, prior=None, escalated_keys=set(), dev_changes=None)
    r1 = orchestrate.review_all(paths=paths, reviewers=[_REVIEWER], cycle=1, prior=None, escalated_keys=set(), dev_changes=None)
    tagged = orchestrate._tag_recurrence(paths, r1.blocking, set(), cycle=1, phase="review")

    assert [f.tag for f in tagged] == ["ESCALATE"]


def test_a_final_finding_is_not_escalated_on_the_pass_that_first_raises_it(tmp_path, monkeypatch):
    desc = "the plan claims a default the config file contradicts"
    paths = _review_paths(tmp_path, monkeypatch, desc)

    fr, _ = orchestrate.final_review(paths=paths, final_model=_FINAL, pass_number=1, prior=None, dev_changes=None)
    parsed = [orchestrate._parse_finding(b, None) for b in fr.blocking]
    tagged = orchestrate._tag_recurrence(paths, parsed, set(), cycle=1, phase="final")

    assert [f.tag for f in tagged] == [None]


def test_a_final_finding_a_review_cycle_already_raised_is_escalated(tmp_path, monkeypatch):
    """Final<->reviewer oscillation: a review record with the same cycle
    number as the final pass is still a prior record, not the pass's own."""
    desc = "the plan claims a default the config file contradicts"
    paths = _review_paths(tmp_path, monkeypatch, desc)

    orchestrate.review_all(paths=paths, reviewers=[_REVIEWER], cycle=1, prior=None, escalated_keys=set(), dev_changes=None)
    fr, _ = orchestrate.final_review(paths=paths, final_model=_FINAL, pass_number=1, prior=None, dev_changes=None)
    parsed = [orchestrate._parse_finding(b, None) for b in fr.blocking]
    tagged = orchestrate._tag_recurrence(paths, parsed, set(), cycle=1, phase="final")

    assert [f.tag for f in tagged] == ["ESCALATE"]


DECISION_PLAN = VALID_PLAN + """
## Open decisions (human)

- [key: sandbox-cli-gate] How is a CLI release kept from failing open?
  - Default if unresolved: (i)
- [key: main-checkout-writes] What may a main-checkout dispatch write?
  - Default if unresolved: (i)
"""


def _decision_plan(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(DECISION_PLAN, encoding="utf-8")
    line = next(
        i for i, ln in enumerate(DECISION_PLAN.splitlines(), 1)
        if "[key: sandbox-cli-gate]" in ln
    )
    return plan, f"{plan}:{line}"


def test_a_reworded_escalated_decision_finding_is_dropped(tmp_path, monkeypatch):
    """The six-cycle loop measured on plan 07 (2026-09-16): one operator
    choice re-raised each cycle in different words, never matching the
    escalated key it was already recorded under."""
    plan, ref = _decision_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            if cycle == 0:
                return review_fail("`[sandbox-cli-gate]` applies its default but carries no `decided:`", ref)
            return review_fail(
                "the escalation entry cannot substitute for the operator's choice on "
                "`[sandbox-cli-gate]` -- record `decided:` in the original entry",
                ref,
            )
        if role == "plan_reviewer" and label == "final":
            return REVIEW_PASS
        if role == "dev" and label == "dev" and cycle == 0:
            return f"""=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: recorded the operator choice as an escalation
CONFLICT: none
ESCALATED: [sig: {finding_key.stamp_key('decision|sandbox-cli-gate')}]
SCOPE: n/a
=== END ==="""
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 1


def test_a_finding_about_another_decision_is_not_dropped(tmp_path, monkeypatch):
    """The negative half: escalating one decision must not silence a
    finding about a different one."""
    plan, ref = _decision_plan(tmp_path)
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            if cycle == 0:
                return review_fail("`[sandbox-cli-gate]` carries no `decided:`", ref)
            if cycle == 1:
                return review_fail("`[main-checkout-writes]` carries no `decided:` either", ref)
            return REVIEW_PASS
        if role == "plan_reviewer" and label == "final":
            return REVIEW_PASS
        if role == "dev" and label == "dev" and cycle == 0:
            return f"""=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: recorded one operator choice as an escalation
CONFLICT: none
ESCALATED: [sig: {finding_key.stamp_key('decision|sandbox-cli-gate')}]
SCOPE: n/a
=== END ==="""
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    assert result.outcome == "CONVERGED"
    assert result.cycles == 2


def test_copy_back_keeps_a_decision_the_operator_made_during_the_run(tmp_path):
    """62-1-dev, project-e plan 62-1: an operator decision vanished from the
    delivered plan. The copy-back wrote the run's revision over the
    operator's file whole, so a `decided:` the operator added while the
    run went -- one no dev dispatch followed -- was lost without a word."""
    repo, plan = _git_repo_with_plan(tmp_path)
    plan.write_text(VALID_PLAN + _SECTION, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    plan.write_text(
        VALID_PLAN + _SECTION.replace(
            "  - Default if unresolved: none\n", "  - Default if unresolved: none\n  - decided: exponential\n",
        ),
        encoding="utf-8",
    )

    orchestrate._finish_converged(paths)

    assert "decided: exponential" in plan.read_text(encoding="utf-8")


def test_refine_plan_hands_its_exhausted_retry_limits_to_the_warmup(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    (tmp_path / ".reasona").mkdir(exist_ok=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("refine_plan:\n  exhausted_retries: 3\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    seen = []

    def fake_warm(*, model, workdir, log_path, limits=None):
        seen.append(limits)
        return warmup_mod.WarmupOutcome(ok=False, tool=model.adapter, spec="codex:m:high", reason="x", raw_tail="")

    monkeypatch.setattr(warmup_mod, "warm", fake_warm)
    model = ResolvedModel(role="dev", model="opus", adapter="codex", effort="high", source="default")
    with pytest.raises(orchestrate.AbortRun):
        orchestrate.dispatch_role(
            phase="main", role="dev", label="dev", prompt="p", model=model,
            group=_group(paths.logdir, "never-written"), paths=paths, cycle=0,
            session_role=orchestrate.DEV_SESSION_ROLE,
        )

    assert seen == [{"exhausted_retries": 3, "exhausted_retry_wait_s": 1200}]


# ---------------------------------------------------------------------------
# Decision drift (plan_history): the converged plan against the one the
# operator authorized -- the original, plus every decision they made since.
# ---------------------------------------------------------------------------

_CITED = VALID_PLAN + "\nRetries follow [key: retry].\n" + _SECTION + "  - decided: exponential\n"


def _converge(tmp_path, monkeypatch, plan_text, *, dev_edit=None):
    repo, plan = _git_repo_with_plan(tmp_path)
    plan.write_text(plan_text, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and dev_edit:
            paths.plan_file.write_text(dev_edit(paths.plan_file.read_text(encoding="utf-8")), encoding="utf-8")
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    return repo, plan, orchestrate.run(str(plan), workdir=repo, max_cycles=8)


def test_a_converged_run_reports_body_text_dev_changed_under_a_decision(tmp_path, monkeypatch):
    """65-plan, project-e plans 60-64-1: the body implementing a decision changed
    without the operator, and the run's guard only logged it mid-run."""
    _, _, result = _converge(
        tmp_path, monkeypatch, _CITED,
        dev_edit=lambda text: text.replace("follow [key: retry].", "follow [key: retry], capped at 3."),
    )

    assert result.outcome == "CONVERGED"
    assert list(result.decision_audit.drift.body) == ["retry"]
    assert "body citing a decision changed: [key: retry]" in plan_report.render(result)


def test_a_converged_run_dev_left_alone_reports_its_decisions_clean(tmp_path, monkeypatch):
    _, _, result = _converge(tmp_path, monkeypatch, _CITED)

    assert result.decision_audit.drift.clean
    assert "1 decided, none changed" in plan_report.render(result)


def test_a_decision_taken_on_resume_joins_the_authorized_plan(tmp_path):
    repo, plan, _ = _resumable(tmp_path)
    plan.write_text(VALID_PLAN + _SECTION + "  - decided: exponential\n", encoding="utf-8")

    orchestrate.setup(orchestrate.paths_for(str(plan), repo))

    assert "decided: exponential" in plan_history.authorized(repo, "plan")


def test_a_decision_made_while_the_run_goes_joins_the_authorized_plan(tmp_path):
    repo, plan = _git_repo_with_plan(tmp_path)
    plan.write_text(VALID_PLAN + _SECTION, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), repo)
    orchestrate.setup(paths)
    plan.write_text(VALID_PLAN + _SECTION + "  - decided: exponential\n", encoding="utf-8")

    orchestrate._finish_converged(paths)

    assert "decided: exponential" in plan_history.authorized(repo, "plan")


def test_a_run_started_before_the_history_existed_seeds_it_from_its_baseline(tmp_path):
    repo, plan, paths = _resumable(tmp_path)
    shutil.rmtree(plan_history.history_dir(repo, "plan"))

    orchestrate.setup(orchestrate.paths_for(str(plan), repo))

    assert plan_history.authorized(repo, "plan") == paths.draft_orig.read_text(encoding="utf-8")


HOUSE_MARK = "HOUSE-PLAN-PROFILE"


def _house_profile(workdir: Path, role_names) -> None:
    """A project-layer plan profile whose every prompt carries `HOUSE_MARK`."""
    profile_dir = workdir / ".reasona" / "prompts" / "house-plan"
    profile_dir.mkdir(parents=True)
    for role in role_names:
        (profile_dir / f"{role}.md").write_text(f"{HOUSE_MARK} {role} $plan_file\n", encoding="utf-8")


def _capture_prompts(monkeypatch) -> list[str]:
    prompts: list[str] = []

    def fake(*, role, prompt, **kw):
        prompts.append(prompt)
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    return prompts


def test_run_dispatches_the_prompts_of_the_profile_reasona_yaml_names(tmp_path, monkeypatch):
    from reasona.plan import prompt_profile

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _house_profile(tmp_path, prompt_profile.ROLES)
    (tmp_path / ".reasona" / "reasona.yml").write_text("plan-profile: house-plan\n", encoding="utf-8")
    prompts = _capture_prompts(monkeypatch)

    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert result.outcome == "CONVERGED"
    assert prompts and all(HOUSE_MARK in p for p in prompts)


def test_run_keeps_the_default_profile_when_nothing_names_one(tmp_path, monkeypatch):
    """A profile directory that merely exists is not a selection."""
    from reasona.plan import prompt_profile

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _house_profile(tmp_path, prompt_profile.ROLES)
    monkeypatch.delenv("REASONA_PLAN_PROFILE", raising=False)
    prompts = _capture_prompts(monkeypatch)

    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert result.outcome == "CONVERGED"
    assert prompts and not any(HOUSE_MARK in p for p in prompts)


def test_the_profile_flag_beats_the_env_var_and_reasona_yaml(tmp_path, monkeypatch):
    from reasona.plan import prompt_profile

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _house_profile(tmp_path, prompt_profile.ROLES)
    (tmp_path / ".reasona" / "reasona.yml").write_text("plan-profile: from-yaml\n", encoding="utf-8")
    monkeypatch.setenv("REASONA_PLAN_PROFILE", "from-env")
    prompts = _capture_prompts(monkeypatch)

    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8, profile_flag="house-plan")

    assert result.outcome == "CONVERGED"
    assert prompts and all(HOUSE_MARK in p for p in prompts)


def test_run_aborts_before_any_dispatch_when_the_profile_lacks_a_role(tmp_path, monkeypatch):
    """A profile is never completed from another one's files, so a missing
    role would otherwise surface as a crash at the stage that needs it."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    _house_profile(tmp_path, ["review"])
    prompts = _capture_prompts(monkeypatch)

    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8, profile_flag="house-plan")

    assert result.outcome == "ABORT"
    assert "house-plan" in result.reason
    assert prompts == []


def _stop_plan_run(tmp_path, monkeypatch, *, stop_mode=None, after_pr=None):
    """A run whose cycle-0 review FAILs and whose cycle-0 dev fix files a
    `reasona stop` request mid-dispatch, the way an operator in another
    terminal would. Returns the run's result, the review cycles dispatched
    and the plan path."""
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    review_cycles = []

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-"):
            review_cycles.append(cycle)
            return review_fail("missing a negative test", ref=f"{plan}:9") if cycle == 0 else REVIEW_PASS
        if role == "dev" and label == "dev" and cycle == 0:
            kwargs = {"mode": stop_mode} if stop_mode else {}
            ledger.request_stop(tmp_path, plan.stem, targets=after_pr, **kwargs)
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    return result, review_cycles, plan


def test_a_stop_request_ends_refine_plan_at_the_next_cycle_boundary(tmp_path, monkeypatch):
    """`reasona stop` against a plan refine-plan is converging: the dev fix
    in flight finishes and checkpoints, no further review is dispatched,
    and the run ends STOPPED. The marker it honored is removed, so a later
    run-plan of the same plan does not stop on it."""
    from reasona import ledger

    result, review_cycles, plan = _stop_plan_run(tmp_path, monkeypatch)

    assert result.outcome == "STOPPED"
    assert result.cycles == 1
    assert review_cycles == [0]
    assert ledger.stop_requested(tmp_path, plan.stem) is None
    assert "STOPPED" in plan_report.render(result)


def test_a_stopped_refine_plan_resumes_from_its_checkpoint(tmp_path, monkeypatch):
    """A plain re-run after a STOPPED run picks up at the cycle it stopped
    at -- cycle 1's review -- rather than starting the loop over."""
    result, review_cycles, plan = _stop_plan_run(tmp_path, monkeypatch)
    assert result.outcome == "STOPPED"

    resumed = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)

    assert resumed.outcome == "CONVERGED"
    assert review_cycles == [0, 1]


@pytest.mark.parametrize("stop_kwargs", [{"stop_mode": "drain"}, {"after_pr": ["1"]}])
def test_a_unit_boundary_stop_request_does_not_end_refine_plan(tmp_path, monkeypatch, stop_kwargs):
    """`stop --drain` and `stop --after-pr` act at run-plan's unit boundary
    alone (`ledger.halts_in_flight()`), which refine-plan has none of: the
    run converges and leaves the marker for the run-plan it was meant for."""
    from reasona import ledger

    if "stop_mode" in stop_kwargs:
        stop_kwargs = {"stop_mode": ledger.StopMode.DRAIN}
    result, review_cycles, plan = _stop_plan_run(tmp_path, monkeypatch, **stop_kwargs)

    assert result.outcome == "CONVERGED"
    assert review_cycles == [0, 1]
    assert ledger.stop_requested(tmp_path, plan.stem) is not None
