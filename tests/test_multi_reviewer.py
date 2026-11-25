"""Multi-reviewer + OCR co-reviewer dispatch in `pr_cycle.run_pr_cycle`'s
FULL-route review cycle -- items 2 and 4 of the dev-ralf parity gap
(docs/ARCHITECTURE.md). Both share the same mechanism: dispatch every
requested reviewer CONCURRENTLY (PR 9; sequential through PR 5/PR 8) -- an
`ocr` reviewer is just an ordinary `review_all` element whose adapter
happens to be `"ocr"`, from a `,ocr` marker the operator wrote
(`model_spec.AGENT_NAMES` includes `"ocr"`; there is no separate
co-reviewer path or `review_ocr_requested` flag anymore, PR 5) -- merge
their `ReviewResult`s via `finding_adapter.merge()`, and evaluate the
merged result exactly as a single reviewer's result was evaluated before.
"""

import threading
from pathlib import Path

import pytest

from reasona import ledger, pr_cycle
from reasona.agent import dispatch as agent_dispatch
from reasona.cycle_gate import MAX_INCONCLUSIVE_ATTEMPTS
from reasona.finding_adapter import MISSING_BLOCK_CAUSE, ReviewResult, RoleStatus, parse_text_contract
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import ModelUnavailableAbort, RoleRunResult, run_pr_cycle
from tests.conftest import write_result_log

_RESOLVED_BASE = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
    "review": ResolvedModel("review", "opus", "claude", "high", "default"),
    "bugbot": ResolvedModel("bugbot", "deepseek-v4-pro", "kilo", "high", "default"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "high", "default"),
    "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "default"),
    "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "default"),
}

PASS_TEXT = "VERDICT: PASS\n"
MUST_FIX_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] src/a.rs:10 foo\n"
    "  || contract: c\n"
    "  || scenario: s\n"
    "  || fix: f\n"
    "\n"
    "VERDICT: FAIL\n"
)


def _recording_role_fn(script_by_role_key):
    """Returns findings keyed by `label or role` -- lets a test script a
    different verdict per dispatched reviewer within the SAME cycle
    (unlike `_stub_role_fn` in test_pr_cycle.py, which scripts by call
    order only). Records every (role, label, model.adapter) triple seen.
    """
    calls = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        key = label or role
        calls.append((role, label, model.adapter))
        result = script_by_role_key.get(key, parse_text_contract(PASS_TEXT))
        return RoleRunResult(role=key, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    return _fn, calls


def test_single_reviewer_default_dispatches_once(tmp_path, rust_dev_prompts):
    """No `review_all` key at all (old-shape `resolved` dict, as every
    pre-existing caller still passes) -- exactly one reviewer dispatch,
    unchanged from before this feature existed.
    """
    fn, calls = _recording_role_fn({
        "reviewer": parse_text_contract(PASS_TEXT),
        "bugbot": parse_text_contract(PASS_TEXT),
        "compliance": parse_text_contract(PASS_TEXT),
    })
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED_BASE, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    review_calls = [c for c in calls if c[0] == "reviewer"]
    assert len(review_calls) == 1


def test_multiple_reviewers_all_pass_merges_to_pass(tmp_path, rust_dev_prompts):
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    fn, calls = _recording_role_fn({
        "reviewer": parse_text_contract(PASS_TEXT),
        "reviewer_2": parse_text_contract(PASS_TEXT),
        "bugbot": parse_text_contract(PASS_TEXT),
        "compliance": parse_text_contract(PASS_TEXT),
    })
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    review_calls = [c for c in calls if c[1] in ("reviewer", "reviewer_2")]
    # PR 9: both reviewers dispatch concurrently, so the order they are
    # actually CALLED in is not guaranteed -- only that both were, each
    # under its own label and its own resolved model.
    assert {(c[1], c[2]) for c in review_calls} == {("reviewer", "claude"), ("reviewer_2", "codex")}


def test_any_reviewer_must_fix_blocks_the_merged_verdict(tmp_path, rust_dev_prompts):
    """`finding_adapter.merge()`'s own contract: ANY reviewer's MUST_FIX
    survives into the merged result, even when the other reviewer(s) came
    back clean -- this test only confirms the multi-reviewer dispatch
    actually feeds `merge()` all of them, not `merge()`'s own logic (that
    is covered by tests/test_finding_adapter.py already).
    """
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    fn, calls = _recording_role_fn({
        "reviewer": parse_text_contract(PASS_TEXT),
        "reviewer_2": parse_text_contract(MUST_FIX_TEXT),
        "backend": parse_text_contract(PASS_TEXT),
    })
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )
    # A fix cycle was dispatched (the merged review carried a MUST_FIX),
    # never a bare unconditional PASS despite reviewer #1 alone passing.
    fix_calls = [c for c in calls if c[0] == "backend"]
    assert len(fix_calls) >= 1


def test_evidence_correction_dispatches_use_distinct_labels_per_reviewer(tmp_path, rust_dev_prompts):
    """The tracker-collision bug this closes: `_dispatch_reviewer_set()`
    dispatches every `review_all` element under the bare `role="reviewer"`,
    so two independently-resolved reviewer models (here claude and codex)
    both reporting an incomplete-evidence MUST_FIX used to make BOTH their
    evidence-correction dispatches carry the SAME label
    (`"reviewer-evidence-correction-1"`), which is also the
    `agent_dispatch.DispatchTracker` key -- an empty correction dispatch
    from claude and an empty one from a completely different codex model
    would then add up to one shared streak. Each reviewer's own label
    (`"reviewer"`/`"reviewer_2"`) must now flow into its correction
    dispatch's label, keeping the two on separate streaks (and separate
    raw-output/log files).
    """
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    incomplete_must_fix = (
        "MUST_FIX:\n"
        "- [HIGH] src/a.rs:10 foo\n"
        "  || note: incomplete, no contract/scenario/fix\n"
        "\nVERDICT: FAIL\n"
    )
    fn, calls = _recording_role_fn({
        "reviewer": parse_text_contract(incomplete_must_fix),
        "reviewer_2": parse_text_contract(incomplete_must_fix),
    })
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )

    correction_labels = [label for _role, label, _adapter in calls if label and "evidence-correction" in label]
    assert "reviewer-evidence-correction-1" in correction_labels
    assert "reviewer_2-evidence-correction-1" in correction_labels
    # every correction dispatch this run made keeps its own reviewer's
    # label as the prefix -- none collapse onto a shared bare "reviewer" key
    assert all(
        label.startswith("reviewer-evidence-correction-") or label.startswith("reviewer_2-evidence-correction-")
        for label in correction_labels
    )


def test_ocr_element_in_review_all_dispatches_the_ocr_reviewer_once(tmp_path, rust_dev_prompts):
    """`claude:opus:high,ocr` resolves (`model_config.resolve_spec_list`) to
    two `review_all` entries -- an ordinary claude one and one whose
    `adapter` is `"ocr"`. Both dispatch through the SAME loop; the `ocr`
    one keeps its own `ocr_reviewer` role/label (`finding_adapter` needs the
    role name to pick its JSON parser over the `||` text contract), and both
    results merge -- exactly what the old hardcoded co-reviewer path
    produced for the same inputs.
    """
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "claude-opus-4-6", "ocr", "", "flag"),
    ]
    fn, calls = _recording_role_fn({
        "reviewer": parse_text_contract(PASS_TEXT),
        "ocr_reviewer": parse_text_contract(PASS_TEXT),
        "bugbot": parse_text_contract(PASS_TEXT),
        "compliance": parse_text_contract(PASS_TEXT),
    })
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    review_calls = [c for c in calls if c[1] in ("reviewer", "ocr_reviewer")]
    # PR 9: both entries dispatch concurrently -- call order is not
    # guaranteed, only that both fired, each under its own label.
    assert {c[1] for c in review_calls} == {"reviewer", "ocr_reviewer"}
    ocr_calls = [c for c in calls if c[1] == "ocr_reviewer"]
    assert len(ocr_calls) == 1
    assert ocr_calls[0][2] == "ocr"


def test_cycles_log_records_the_resolved_model_for_the_ocr_row_not_default(tmp_path, rust_dev_prompts):
    """The old hardcoded co-reviewer wrote the literal `model: "default"`
    into `cycles.jsonl`. The real resolved model must land there instead --
    it already does, automatically, once the ocr reviewer is just another
    `review_all` element carrying its own resolved `ResolvedModel`.
    """
    from reasona import cycles_log

    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "claude-opus-4-6", "ocr", "", "flag"),
    ]
    fn, _ = _recording_role_fn({
        "reviewer": parse_text_contract(PASS_TEXT),
        "ocr_reviewer": parse_text_contract(PASS_TEXT),
        "bugbot": parse_text_contract(PASS_TEXT),
        "compliance": parse_text_contract(PASS_TEXT),
    })
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    rows = cycles_log.read_records(tmp_path)
    ocr_rows = [r for r in rows if r.get("role") == "ocr_reviewer"]
    assert len(ocr_rows) == 1
    assert ocr_rows[0]["model"] == "claude-opus-4-6"
    assert ocr_rows[0]["model"] != "default"


def test_review_all_with_only_ocr_dispatches_exactly_one_reviewer(tmp_path, rust_dev_prompts):
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [ResolvedModel("review", "claude-opus-4-6", "ocr", "", "flag")]
    fn, calls = _recording_role_fn({
        "ocr_reviewer": parse_text_contract(PASS_TEXT),
        "bugbot": parse_text_contract(PASS_TEXT),
        "compliance": parse_text_contract(PASS_TEXT),
    })
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    ocr_calls = [c for c in calls if c[1] == "ocr_reviewer"]
    assert len(ocr_calls) == 1
    assert not any(c[1] == "reviewer" for c in calls)


def test_no_ocr_entry_does_not_dispatch_ocr(tmp_path, rust_dev_prompts):
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [ResolvedModel("review", "sonnet", "claude", "high", "flag")]
    fn, calls = _recording_role_fn({
        "reviewer": parse_text_contract(PASS_TEXT),
        "bugbot": parse_text_contract(PASS_TEXT),
        "compliance": parse_text_contract(PASS_TEXT),
    })
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert not any(c[1] == "ocr_reviewer" for c in calls)


def test_bounded_route_never_fans_out_to_multiple_review_all_reviewers(tmp_path, rust_dev_prompts, monkeypatch):
    """The cheap bounded re-check exists to re-confirm a small,
    already-identified finding set, not to re-open full independent
    review -- so it dispatches from `recheck_all`, not `review_all`, and
    stays single-reviewer here since `recheck_all` is not configured
    (defaults to the one `resolved["recheck"]`) even though `review_all`
    itself carries two reviewers including an `ocr` one.
    """
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "claude-opus-4-6", "ocr", "", "flag"),
    ]
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1 (reviewer #1 -- fan-out still happens on c1)
        parse_text_contract(MUST_FIX_TEXT),  # review c1 (ocr_reviewer)
        pr_cycle.ReviewResult(role_status=pr_cycle.RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),      # recheck c2 -- must be the ONLY c2 review-role call
        parse_text_contract(PASS_TEXT),      # bugbot
        parse_text_contract(PASS_TEXT),      # compliance
    ]
    calls = []

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        calls.append((cycle, role, label))
        idx = len(calls) - 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=label or role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )
    assert result.verdict == "PASS"
    cycle2_review_calls = [c for c in calls if c[0] == 2 and c[1] in ("reviewer", "ocr_reviewer")]
    assert len(cycle2_review_calls) == 1
    assert cycle2_review_calls[0][1] == "reviewer"
    assert not any(c[1] == "ocr_reviewer" for c in calls if c[0] == 2)


def test_bounded_recheck_dispatches_every_recheck_all_element_and_merges(tmp_path, rust_dev_prompts, monkeypatch):
    """`recheck_all` gets the same list treatment `review_all` already had
    (`multi-roles`, decided (ii)) -- two configured recheck reviewers
    dispatch twice on a BOUNDED cycle and merge into one verdict, the same
    "several roles, one merged verdict" shape review's own fan-out uses.
    """
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    resolved = dict(_RESOLVED_BASE)
    resolved["recheck_all"] = [
        ResolvedModel("recheck", "sonnet", "claude", "medium", "flag"),
        ResolvedModel("recheck", "o1", "codex", "medium", "flag"),
    ]
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1
        pr_cycle.ReviewResult(role_status=pr_cycle.RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),      # recheck c2 [reviewer]
        parse_text_contract(PASS_TEXT),      # recheck c2 [reviewer_2]
        parse_text_contract(PASS_TEXT),      # bugbot
        parse_text_contract(PASS_TEXT),      # compliance
    ]
    calls = []

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        calls.append((cycle, role, label, model.adapter))
        idx = len(calls) - 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=label or role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )
    assert result.verdict == "PASS"
    cycle2_recheck_calls = [c for c in calls if c[0] == 2 and c[2] in ("reviewer", "reviewer_2")]
    # PR 9: the recheck fan-out dispatches concurrently too -- only the
    # (label, model) pairing is guaranteed, not the call order.
    assert {(c[2], c[3]) for c in cycle2_recheck_calls} == {("reviewer", "claude"), ("reviewer_2", "codex")}


def test_review_all_fan_out_dispatches_concurrently_not_sequentially(tmp_path, rust_dev_prompts):
    """The property PR 9 actually adds: both `review_all` reviewers are
    genuinely IN FLIGHT at once, not merely dispatched in an order that
    happens to be unobservable. Each dispatch blocks on a shared
    `threading.Barrier(2)` before returning -- a sequential loop (dispatch
    #1, wait for it to return, THEN dispatch #2) would deadlock, since #1
    can never reach the barrier's release condition until #2 has also
    called `.wait()`, and #2 never starts until #1 returns. `Barrier`'s
    own timeout turns that deadlock into a prompt test failure instead of
    a hang.
    """
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    barrier = threading.Barrier(2, timeout=5)

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "reviewer":
            barrier.wait()  # only returns once BOTH reviewers have reached it
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"


def test_recheck_all_fan_out_dispatches_concurrently_not_sequentially(tmp_path, rust_dev_prompts, monkeypatch):
    """Same property as the FULL route's fan-out, for the BOUNDED recheck
    fan-out (`recheck_all`) -- worker.md: a `bounded` recheck fans out
    "the same fan-out as *Multi-reviewer (N >= 2)*"."""
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    resolved = dict(_RESOLVED_BASE)
    resolved["recheck_all"] = [
        ResolvedModel("recheck", "sonnet", "claude", "medium", "flag"),
        ResolvedModel("recheck", "o1", "codex", "medium", "flag"),
    ]
    barrier = threading.Barrier(2, timeout=5)
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1
        pr_cycle.ReviewResult(role_status=pr_cycle.RoleStatus.COMPLETE),  # dev fix
    ]
    calls = []

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        calls.append((cycle, role, label))
        idx = len(calls) - 1
        if idx < len(script):
            return RoleRunResult(role=label or role, cycle=cycle, review_result=script[idx], raw_output_path=Path("/dev/null"))
        if role == "reviewer" and cycle == 2:
            barrier.wait()  # both recheck reviewers must be in flight together
        return RoleRunResult(role=label or role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )
    assert result.verdict == "PASS"


def test_merge_never_runs_before_the_whole_fan_out_returns(tmp_path, rust_dev_prompts):
    """Negative path for worker.md's "Barrier before merge": one reviewer
    is slow (a `threading.Event` held until released), the other is
    instant and reports a MUST_FIX. If the merge ran over a partial
    fan-out, it could evaluate before the slow reviewer's PASS is even
    known and still produce a correct-looking (FAIL) verdict by accident
    -- so this asserts the slow reviewer's dispatch is observed to have
    STARTED (not merely queued) before `run_pr_cycle` returns, which is
    only possible if the driver waited for it.
    """
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    slow_started = threading.Event()
    release_slow = threading.Event()

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        key = label or role
        if key == "reviewer":
            # the fast one -- reports a MUST_FIX immediately
            return RoleRunResult(role=key, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT), raw_output_path=Path("/dev/null"))
        if key == "reviewer_2":
            slow_started.set()
            release_slow.wait(timeout=5)
            return RoleRunResult(role=key, cycle=cycle, review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=key, cycle=cycle, review_result=pr_cycle.ReviewResult(role_status=pr_cycle.RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))

    def _release_after_a_beat():
        assert slow_started.wait(timeout=5)  # the slow dispatch really did start
        release_slow.set()

    releaser = threading.Thread(target=_release_after_a_beat)
    releaser.start()
    try:
        result = run_pr_cycle(
            workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
            profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
        )
    finally:
        releaser.join(timeout=5)
    # the merged verdict reflects BOTH reviewers, not a verdict computed
    # the instant the fast one returned
    assert slow_started.is_set()


def test_bounded_cycle_with_fewer_dispatches_than_review_all_is_recorded_as_smaller(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """A merged verdict over two `review_all` reviewers and the same verdict
    over the single default recheck reviewer are not the same evidence --
    `cycles.jsonl` must record that this BOUNDED cycle's dispatched set (1)
    is smaller than the resolved `review_all` set (2), not read back as an
    ordinary complete cycle.
    """
    from reasona import cycles_log

    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    resolved = dict(_RESOLVED_BASE)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1 [reviewer]
        parse_text_contract(MUST_FIX_TEXT),  # review c1 [reviewer_2]
        pr_cycle.ReviewResult(role_status=pr_cycle.RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),      # recheck c2 -- only one dispatched
        parse_text_contract(PASS_TEXT),      # bugbot
        parse_text_contract(PASS_TEXT),      # compliance
    ]
    calls = []

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        calls.append((cycle, role, label))
        idx = len(calls) - 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=label or role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )
    rows = cycles_log.read_records(tmp_path)
    smaller = [
        r for r in rows
        if r.get("kind") == "decision" and r.get("action") == "reviewer_set_smaller" and r.get("cycle") == 2
    ]
    assert len(smaller) == 1
    assert "1/2" in smaller[0]["reason"]
    # cycle 1 dispatched the FULL configured set (2/2) -- never flagged smaller
    assert not any(
        r.get("kind") == "decision" and r.get("action") == "reviewer_set_smaller" and r.get("cycle") == 1
        for r in rows
    )


# --- session reuse across a multi-reviewer fan-out (PR 5) -------------------

def test_two_reviewers_get_distinct_sessions_and_resume_them_on_the_next_cycle(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """Exercises `run_pr_cycle()`'s REAL (non-stubbed) `run_role_fn=run_role`
    path -- each of the two `review_all` reviewers must resolve its OWN
    session by index (`resolve_unit_session()`'s own `model.role`+index
    key), and a SECOND cycle of the same reviewer must resume the id its
    first cycle created rather than minting a new one.
    """
    calls = []

    def fake_dispatch_run_role(
        *, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None,
        session_id="", new_session=False, prompt_path=None,
    ):
        # `tracker_key` is `f"{label or role}:{adapter}:{model}:{effort}"`
        # -- naming-independent, unlike parsing `log_path`'s own stem.
        label = (tracker_key or role).split(":", 1)[0]
        cyc = sum(1 for l, _, _, _ in calls if l == label) + 1  # this label's own Nth dispatch so far
        calls.append((label, cyc, session_id, new_session))
        must_fix = label in ("reviewer", "reviewer_2") and cyc == 1
        write_result_log(log_path, MUST_FIX_TEXT if must_fix else PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    resolved = {
        "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        "review": ResolvedModel("review", "opus", "claude", "high", "default"),
        "review_all": [
            ResolvedModel("review", "opus", "claude", "high", "default"),
            ResolvedModel("review", "opus", "claude", "high", "default"),
        ],
        "recheck": ResolvedModel("recheck", "sonnet", "claude", "high", "default"),
        "bugbot": ResolvedModel("bugbot", "sonnet", "claude", "high", "default"),
        "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "default"),
        "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "default"),
    }

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=resolved,
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
    )
    assert result.verdict == "PASS"

    by_label = {}
    for label, cyc, sid, new in calls:
        by_label.setdefault(label, []).append((cyc, sid, new))

    r1 = sorted(by_label["reviewer"])
    r2 = sorted(by_label["reviewer_2"])
    assert len(r1) == 2 and len(r2) == 2

    _c1, sid1_first, new1_first = r1[0]
    _c1b, sid2_first, new2_first = r2[0]
    assert sid1_first and sid2_first
    assert sid1_first != sid2_first  # distinct sessions per index
    assert new1_first is True and new2_first is True  # first dispatch of each creates (claude)

    _c2, sid1_second, new1_second = r1[1]
    _c2b, sid2_second, new2_second = r2[1]
    assert sid1_second == sid1_first and new1_second is False
    assert sid2_second == sid2_first and new2_second is False


# --- the scan batch: bugbot and compliance in one concurrent dispatch -----------


def test_scan_dispatches_bugbot_and_compliance_concurrently(tmp_path, rust_dev_prompts):
    """Both scanners are in flight at once: each blocks on a shared
    `Barrier(2)`, which a bugbot-then-compliance loop can never release."""
    barrier = threading.Barrier(2, timeout=2)

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role in ("bugbot", "compliance"):
            barrier.wait()
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED_BASE, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"


def test_scan_records_bugbot_before_compliance_whichever_answers_first(tmp_path, rust_dev_prompts):
    """Declaration order, never completion order: compliance returns while
    bugbot is still held, and bugbot's result is still recorded first."""
    compliance_done = threading.Event()

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role == "bugbot":
            compliance_done.wait(timeout=2)
        if role == "compliance":
            compliance_done.set()
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED_BASE, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert compliance_done.is_set()
    assert [r.role for r in result.role_results if r.role in ("bugbot", "compliance")] == ["bugbot", "compliance"]


def test_a_docs_only_scan_dispatches_compliance_alone(tmp_path, rust_dev_prompts):
    fn, calls = _recording_role_fn({})

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED_BASE, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["docs/a.md"],
    )

    assert result.verdict == "PASS"
    assert [c[0] for c in calls if c[0] in ("bugbot", "compliance")] == ["compliance"]


# --- the bugbot list: several bugbots beside the one compliance ------------------

_TWO_BUGBOTS = [
    ResolvedModel("bugbot", "gpt", "codex", "xhigh", "config:project:bugbot"),
    ResolvedModel("bugbot", "opus", "claude", "high", "config:project:bugbot"),
]


def _with_two_bugbots() -> dict:
    resolved = dict(_RESOLVED_BASE)
    resolved["bugbot"] = _TWO_BUGBOTS[0]
    resolved["bugbot_all"] = list(_TWO_BUGBOTS)
    return resolved


def test_every_bugbot_all_element_dispatches_under_its_own_label(tmp_path, rust_dev_prompts):
    fn, calls = _recording_role_fn({})

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_with_two_bugbots(), rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    scan_calls = sorted(c for c in calls if c[0] in ("bugbot", "compliance"))
    assert scan_calls == [
        ("bugbot", "bugbot", "codex"), ("bugbot", "bugbot_2", "claude"), ("compliance", "compliance", "claude"),
    ]


def test_bugbot_all_and_compliance_are_in_flight_together(tmp_path, rust_dev_prompts):
    barrier = threading.Barrier(3, timeout=2)

    def fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        if role in ("bugbot", "compliance"):
            barrier.wait()
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_with_two_bugbots(), rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )

    assert result.verdict == "PASS"


def test_a_must_fix_from_the_second_bugbot_alone_earns_a_fix(tmp_path, rust_dev_prompts):
    """The first bugbot and compliance pass; the merged scan still carries
    the second bugbot's MUST_FIX."""
    fn, calls = _recording_role_fn({"bugbot_2": parse_text_contract(MUST_FIX_TEXT)})

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_with_two_bugbots(), rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )

    assert [c for c in calls if c[0] == "backend"]


def test_two_clean_bugbots_earn_no_fix(tmp_path, rust_dev_prompts):
    fn, calls = _recording_role_fn({})

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_with_two_bugbots(), rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    assert result.scan_cycles == 1
    assert not [c for c in calls if c[0] == "backend"]


def test_a_docs_only_unit_dispatches_no_bugbot_of_a_list(tmp_path, rust_dev_prompts):
    fn, calls = _recording_role_fn({})

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_with_two_bugbots(), rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["docs/a.md"],
    )

    assert not [c for c in calls if c[0] == "bugbot"]


def test_each_bugbots_evidence_correction_carries_its_own_label(tmp_path, rust_dev_prompts):
    incomplete_must_fix = (
        "MUST_FIX:\n"
        "- [HIGH] src/a.rs:10 foo\n"
        "  || note: incomplete, no contract/scenario/fix\n"
        "\nVERDICT: FAIL\n"
    )
    fn, calls = _recording_role_fn({
        "bugbot": parse_text_contract(incomplete_must_fix),
        "bugbot_2": parse_text_contract(incomplete_must_fix),
    })

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_with_two_bugbots(), rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src/a.rs"],
    )

    corrections = {(label, adapter) for _role, label, adapter in calls if label and "evidence-correction" in label}
    assert ("bugbot-evidence-correction-1", "codex") in corrections
    assert ("bugbot_2-evidence-correction-1", "claude") in corrections


def test_two_bugbots_get_distinct_sessions_logs_and_resume_them_next_cycle(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The real `run_role` path: each bugbot resolves its own session by
    index and writes its own log, and the scan cycle after a fix resumes
    the id the first one created."""
    calls = []

    def fake_dispatch_run_role(
        *, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None,
        session_id="", new_session=False, prompt_path=None,
    ):
        label = (tracker_key or role).split(":", 1)[0]
        cyc = sum(1 for l, *_ in calls if l == label) + 1
        calls.append((label, cyc, session_id, new_session, Path(log_path).name))
        write_result_log(log_path, MUST_FIX_TEXT if (label, cyc) == ("bugbot_2", 1) else PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)
    opus = ResolvedModel("bugbot", "opus", "claude", "high", "default")
    sonnet = ResolvedModel("bugbot", "sonnet", "claude", "high", "default")
    resolved = dict(_RESOLVED_BASE, bugbot=opus, bugbot_all=[opus, sonnet])

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=resolved,
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    first = sorted(c for c in calls if c[0] == "bugbot")
    second = sorted(c for c in calls if c[0] == "bugbot_2")
    assert len(first) == 2 and len(second) == 2
    assert first[0][2] and second[0][2] and first[0][2] != second[0][2]
    assert (first[0][3], second[0][3]) == (True, True)
    assert (first[1][2], first[1][3]) == (first[0][2], False)
    assert (second[1][2], second[1][3]) == (second[0][2], False)
    assert first[0][4].startswith("bugbot-c1-review1-")
    assert second[0][4].startswith("bugbot-c1-review2-")


#: What a turn cut short hands over: its last progress message, with no
#: section and no VERDICT line. project-e plan 66 pr-59 (2026-10-12) -- codex
#: failed the turn at capacity and this was read as a review with nothing
#: to fix.
NOTE_TEXT = "I confirmed the two keys are gone. I will compare the remaining references next.\n"


def _dispatch_writing(monkeypatch, answer, sessions=None):
    """The real `run_role` path, each dispatch's log carrying
    `answer(label, nth)` as its final answer. Returns the labels seen;
    `sessions`, when given, collects each label's `(session_id,
    new_session)` in dispatch order."""
    labels: list[str] = []

    def fake_dispatch_run_role(
        *, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None,
        session_id="", new_session=False, prompt_path=None,
    ):
        label = (tracker_key or role).split(":", 1)[0]
        labels.append(label)
        if sessions is not None:
            sessions.setdefault(label, []).append((session_id, new_session))
        write_result_log(log_path, answer(label, labels.count(label)))
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)
    return labels


#: `_RESOLVED_BASE`, every role on a registered adapter -- the real
#: `run_role` path looks the provider up.
_ON_CLAUDE = dict(_RESOLVED_BASE, bugbot=ResolvedModel("bugbot", "opus", "claude", "high", "default"))


def _two_reviewers() -> dict:
    return dict(_ON_CLAUDE, review_all=[
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "sonnet", "claude", "high", "flag"),
    ])


@pytest.mark.parametrize("cut_short", ["reviewer_2", "bugbot", "compliance"])
def test_a_role_that_wrote_no_block_is_dispatched_again_not_read_as_clean(
    tmp_path, rust_dev_prompts, monkeypatch, cut_short,
):
    """Its first answer is a progress note. The other roles of the stage
    pass, and the stage still does not: the role is dispatched again."""
    labels = _dispatch_writing(
        monkeypatch, lambda label, nth: NOTE_TEXT if (label, nth) == (cut_short, 1) else PASS_TEXT,
    )

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_two_reviewers(),
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    assert labels.count(cut_short) == 2
    held = [r for r in result.role_results if r.role == cut_short][0]
    assert held.review_result.role_status is RoleStatus.INCONCLUSIVE
    assert MISSING_BLOCK_CAUSE in held.error_detail


@pytest.mark.parametrize("cut_short, answered", [
    ("reviewer_2", "reviewer"), ("bugbot", "compliance"), ("compliance", "bugbot"),
])
def test_a_role_that_wrote_no_block_is_retried_in_a_new_conversation(
    tmp_path, rust_dev_prompts, monkeypatch, cut_short, answered,
):
    """§3.385: a recheck answered with a
    refusal and no block, and every retry resumed the conversation that
    held the refusal -- three more refusals and an abort. A new
    conversation on the same prompt passed. A role that answered keeps
    its conversation."""
    sessions: dict = {}
    _dispatch_writing(
        monkeypatch, lambda label, nth: NOTE_TEXT if (label, nth) == (cut_short, 1) else PASS_TEXT, sessions,
    )

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_two_reviewers(),
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    (held_id, _), (retry_id, retry_new) = sessions[cut_short]
    assert retry_new and retry_id != held_id
    (kept_id, _), (resumed_id, resumed_new) = sessions[answered][:2]
    assert not resumed_new and resumed_id == kept_id


def test_a_reviewer_that_never_writes_a_block_aborts_naming_the_cause(tmp_path, rust_dev_prompts, monkeypatch):
    _dispatch_writing(monkeypatch, lambda label, nth: NOTE_TEXT if label == "reviewer_2" else PASS_TEXT)

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_two_reviewers(),
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"],
    )

    assert (result.verdict, result.stage) == ("ABORT", "review")
    assert result.review_cycles == MAX_INCONCLUSIVE_ATTEMPTS + 1
    assert MISSING_BLOCK_CAUSE in result.reason


def test_a_dev_fix_reported_in_prose_is_not_held(tmp_path, rust_dev_prompts, monkeypatch):
    """Only a verdict needs a block. Dev answers a fix in its own words,
    and that answer is neither re-dispatched nor marked inconclusive."""
    def _answer(label, nth):
        if label == "reviewer":
            return MUST_FIX_TEXT if nth == 1 else PASS_TEXT
        return "Rotated the token inside the same transaction.\n" if label == "backend" else PASS_TEXT

    labels = _dispatch_writing(monkeypatch, _answer)

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=dict(_ON_CLAUDE),
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    assert labels.count("backend") == 1
    fix = [r for r in result.role_results if r.role == "backend"][0]
    assert fix.review_result.role_status is RoleStatus.COMPLETE


# ---- a role still at capacity after its retries ------------------------------

_CAPACITY_REASON = "model unavailable for role 'reviewer' (codex:o1:high): message=Selected model is at capacity."


def _unavailable_fn(unavailable, *, at_capacity=True, script=None):
    """`_recording_role_fn`, except that `unavailable(label, nth)` dispatches
    raise the hard blocker a dispatch out of retries raises."""
    seen: list[str] = []

    def _fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        key = label or role
        seen.append(key)
        nth = seen.count(key)
        if unavailable(key, nth):
            raise ModelUnavailableAbort(
                RoleRunResult(
                    role=key, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.ERROR),
                    raw_output_path=Path("/dev/null"), error_detail=_CAPACITY_REASON,
                ),
                reason=_CAPACITY_REASON, model=model, at_capacity=at_capacity,
            )
        text = (script or {}).get((key, nth), PASS_TEXT)
        return RoleRunResult(
            role=key, cycle=cycle, review_result=parse_text_contract(text), raw_output_path=Path("/dev/null"),
        )

    return _fn, seen


def _cycle(tmp_path, resolved, fn):
    return run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=resolved,
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        run_role_fn=fn, files=["src/a.rs"],
    )


def _two_vendors() -> dict:
    return dict(_RESOLVED_BASE, review_all=[
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ])


def _two_of_each() -> dict:
    return dict(_two_vendors(), bugbot=_TWO_BUGBOTS[0], bugbot_all=list(_TWO_BUGBOTS))


@pytest.mark.parametrize(("label", "stage", "spec"), [
    ("reviewer_2", "review", "codex:o1:high"),
    ("bugbot", "scan", "codex:gpt:xhigh"),
    ("bugbot_2", "scan", "claude:opus:high"),
])
def test_a_role_still_at_capacity_is_skipped_and_its_stage_goes_on(tmp_path, rust_dev_prompts, label, stage, spec):
    """One of several roles asked the same question gave out. Another of
    them answered, so the stage is judged on it, and the skip is on record
    for the closing report."""
    fn, seen = _unavailable_fn(lambda key, nth: key == label)

    result = _cycle(tmp_path, _two_of_each(), fn)

    assert result.verdict == "PASS"
    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == [
        {"stage": stage, "cycle": 1, "role": label, "model": spec, "reason": _CAPACITY_REASON},
    ]
    skipped = [r for r in result.role_results if r.role == label]
    assert [r.review_result.role_status for r in skipped] == [RoleStatus.ERROR]


@pytest.mark.parametrize(("resolved", "gave_out"), [
    (_two_of_each, ("compliance",)),
    (_two_of_each, ("bugbot", "bugbot_2")),
    (_two_vendors, ("bugbot",)),
])
def test_a_scan_role_nobody_stands_in_for_blocks_the_unit(tmp_path, rust_dev_prompts, resolved, gave_out):
    """Compliance has no second, and neither has a bugbot whose every
    sibling gave out. The other scanner answering a different question
    does not cover for it."""
    fn, seen = _unavailable_fn(lambda key, nth: key in gave_out)

    result = _cycle(tmp_path, resolved(), fn)

    assert (result.verdict, result.stage) == ("ABORT", "scan")
    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == []
    answered = {"bugbot", "bugbot_2", "compliance"} & set(seen) - set(gave_out)
    assert answered <= {r.role for r in result.role_results}


def test_every_reviewer_at_capacity_blocks_the_unit(tmp_path, rust_dev_prompts):
    """Nobody answered, so there is nothing to go on with."""
    fn, _ = _unavailable_fn(lambda key, nth: key in ("reviewer", "reviewer_2"))

    result = _cycle(tmp_path, _two_vendors(), fn)

    assert (result.verdict, result.stage) == ("ABORT", "review")
    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == []


def test_a_lone_reviewer_at_capacity_blocks_the_unit(tmp_path, rust_dev_prompts):
    fn, _ = _unavailable_fn(lambda key, nth: key == "reviewer")

    result = _cycle(tmp_path, dict(_RESOLVED_BASE), fn)

    assert (result.verdict, result.stage) == ("ABORT", "review")
    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == []


def test_a_reviewer_on_an_exhausted_account_still_blocks_the_unit(tmp_path, rust_dev_prompts):
    """Only a provider short of capacity is skipped. Any other hard
    blocker ends the unit as it always did, whoever else answered."""
    fn, _ = _unavailable_fn(lambda key, nth: key == "reviewer_2", at_capacity=False)

    result = _cycle(tmp_path, _two_vendors(), fn)

    assert (result.verdict, result.stage) == ("ABORT", "review")
    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == []


def test_a_skipped_reviewer_is_dispatched_again_on_the_next_cycle(tmp_path, rust_dev_prompts):
    fn, seen = _unavailable_fn(
        lambda key, nth: (key, nth) == ("reviewer_2", 1),
        script={("reviewer", 1): MUST_FIX_TEXT},
    )

    result = _cycle(tmp_path, _two_vendors(), fn)

    assert result.verdict == "PASS"
    assert seen.count("reviewer_2") == 2
    assert [e["cycle"] for e in ledger.read_skipped_roles(tmp_path, "plan", "pr-1")] == [1]


def test_a_dispatch_classified_at_capacity_is_what_gets_skipped(tmp_path, rust_dev_prompts, monkeypatch):
    """The real `run_role` path: the dispatch comes back classified at
    capacity, and the batch reads that off the blocker it raises."""
    def fake_dispatch_run_role(
        *, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None,
        session_id="", new_session=False, prompt_path=None,
    ):
        label = (tracker_key or role).split(":", 1)[0]
        if label != "reviewer_2":
            write_result_log(log_path, PASS_TEXT)
            return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

        Path(log_path).write_text("")
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="",
            classification=agent_dispatch.DispatchClassification(
                agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="api_error_status=529", at_capacity=True,
            ),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_two_reviewers(),
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"],
    )

    assert result.verdict == "PASS"
    [entry] = ledger.read_skipped_roles(tmp_path, "plan", "pr-1")
    assert (entry["stage"], entry["role"], entry["model"]) == ("review", "reviewer_2", "claude:sonnet:high")
    assert "api_error_status=529" in entry["reason"]
