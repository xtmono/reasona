import re
from pathlib import Path

from reasona import pr_cycle
from reasona.finding_adapter import ReviewResult, RoleStatus, parse_text_contract
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult, run_pr_cycle
from tests.conftest import write_result_log

_RESOLVED = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
    "review": ResolvedModel("review", "opus", "claude", "high", "default"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "medium", "default"),
    "bugbot": ResolvedModel("bugbot", "deepseek-v4-pro", "kilo", "high", "default"),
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
    "\nVERDICT: FAIL\n"
)


def _recording_role_fn(script):
    calls = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        calls.append({
            "role": role, "title": title, "prompt": prompt, "model": model.model,
            "cycle": cycle, "files": files,
        })
        idx = len(calls) - 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    _fn.calls = calls
    return _fn




_FIX_THEN_PASS = [
    parse_text_contract(MUST_FIX_TEXT),           # review c1
    ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
    parse_text_contract(PASS_TEXT),               # review/recheck c2
    parse_text_contract(PASS_TEXT),               # bugbot
    parse_text_contract(PASS_TEXT),               # compliance
]


def test_bounded_route_uses_the_recheck_model_and_prompt(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    fn = _recording_role_fn(_FIX_THEN_PASS)

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"
    reviewer_calls = [c for c in fn.calls if c["role"] == "reviewer"]
    assert reviewer_calls[0]["model"] == "opus"        # full review, expensive model
    assert reviewer_calls[1]["model"] == "sonnet"      # bounded recheck, cheaper model
    assert "recheck" in reviewer_calls[1]["title"]
    # the bounded prompt states the confirm+regression contract and carries
    # the exact findings being confirmed, verbatim
    assert "BOUNDED recheck" in reviewer_calls[1]["prompt"]
    assert "|| contract: c" in reviewer_calls[1]["prompt"]


def test_dev_fix_dispatch_carries_the_manifest_files_as_owned_files(tmp_path, rust_dev_prompts, monkeypatch):
    """Real incident (project-e plan 49 PR2, 2026-08-22, docs/ARCHITECTURE.md
    §3.21): the former framework's own janitor attributes a completed task's work by
    `git diff` scoped to `owned_files` when no commit matches by task id.
    Passing `run_pr_cycle(files=...)` through to the dev-fix dispatch's
    `run_role_fn(files=...)` (-> `write_role_plan`'s `files:` step field ->
    the former framework's `Task.owned_files`) is what gives that fallback real ground
    to stand on."""
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    fn = _recording_role_fn(_FIX_THEN_PASS)
    manifest_files = ["src/a.rs", "src/b.rs"]

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=manifest_files,
    )

    assert result.verdict == "PASS"
    dev_calls = [c for c in fn.calls if c["role"] == "backend"]
    assert len(dev_calls) == 1
    assert dev_calls[0]["files"] == manifest_files


def test_full_route_keeps_the_expensive_review_model(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL")
    fn = _recording_role_fn(_FIX_THEN_PASS)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    reviewer_calls = [c for c in fn.calls if c["role"] == "reviewer"]
    assert [c["model"] for c in reviewer_calls] == ["opus", "opus"]
    assert "BOUNDED recheck" not in reviewer_calls[1]["prompt"]


def test_route_defaults_to_full_outside_a_git_repo(tmp_path):
    """`tmp_path` is not a git repo, so routing is unanswerable -- the
    conservative answer is FULL, never a narrowed review on an unverified
    premise."""
    assert pr_cycle._safe_recheck_route(tmp_path, "deadbeef", {"src/a.rs"}) == "FULL"


def test_route_defaults_to_full_when_pre_fix_head_is_unknown(tmp_path):
    assert pr_cycle._safe_recheck_route(tmp_path, None, {"src/a.rs"}) == "FULL"


def test_route_defaults_to_full_when_no_finding_files(tmp_path):
    assert pr_cycle._safe_recheck_route(tmp_path, "deadbeef", set()) == "FULL"


def test_scan_bounded_route_restricts_scope_in_the_prompt(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    monkeypatch.setattr(pr_cycle, "_changed_files", lambda *a, **k: {"src/a.rs"})
    script = [
        parse_text_contract(PASS_TEXT),   # review c1 passes straight away
        parse_text_contract(MUST_FIX_TEXT),  # bugbot c1
        parse_text_contract(PASS_TEXT),   # compliance c1
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),   # bugbot c2
        parse_text_contract(PASS_TEXT),   # compliance c2
    ]
    fn = _recording_role_fn(script)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    bugbot_calls = [c for c in fn.calls if c["role"] == "bugbot"]
    assert "SCOPE RESTRICTION" not in bugbot_calls[0]["prompt"]
    assert "SCOPE RESTRICTION" in bugbot_calls[1]["prompt"]
    assert "- src/a.rs" in bugbot_calls[1]["prompt"]


def test_cycles_log_is_written_for_every_dispatch_and_decision(tmp_path, rust_dev_prompts, monkeypatch):
    from reasona import cycles_log

    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL")
    fn = _recording_role_fn(_FIX_THEN_PASS)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    rows = cycles_log.read_records(tmp_path)
    dispatches = [r for r in rows if r.get("kind") != "decision"]
    decisions = [r for r in rows if r.get("kind") == "decision"]

    assert [r["role"] for r in dispatches] == [
        "reviewer", "backend", "reviewer", "bugbot", "compliance",
    ]
    assert [d["action"] for d in decisions] == ["spawn_fix", "pass", "pass"]
    # the review that found something records its finding key, so attribution
    # can later ask which role caught it first
    first = dispatches[0]
    assert first["must_fix_count"] == 1
    assert first["findings"][0]["path"] == "src/a.rs"


def test_the_path_given_to_the_agent_is_absolute(tmp_path, monkeypatch):
    """The agent runs in a per-task worktree, so a relative `rundir` would
    resolve against THAT tree -- observed, back when the agent was told to
    write its output to a path inside it: it wrote into its own worktree,
    spent its remaining time hunting for the file the driver was asking
    about, and hit the wall-clock timeout while the driver reported ERROR.
    The role is no longer told any path at all (`pr_cycle.run_role()` now
    extracts its answer from the dispatch log instead), but `log_path` --
    where that log itself lands, and where `raw_output_path` is later
    written from it -- still has to be absolute for the identical reason.
    """
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    seen = {}

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        seen["log_path"] = log_path
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)
    monkeypatch.chdir(tmp_path)

    r = pc.run_role(
        workdir=Path("."), role="reviewer", index=1, title="t", prompt="p",
        model=_RESOLVED["review"], rundir=Path("./run"), cycle=1,
    )

    assert seen["log_path"].is_absolute()
    assert r.review_result.gate() == "PASS"


def test_re_dispatching_one_cycle_keeps_the_previous_attempt_instead_of_deleting_it(tmp_path, monkeypatch):
    """A `--restart`, or a resume re-running a cycle that was interrupted
    before its checkpoint, dispatches a name that is already on disk. That
    used to `unlink()` the previous occupant -- discarding the evidence at
    the two moments it is worth most. The name is still freed before the
    dispatch writes; the file that held it moves to `.prev1`.
    """
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    answers = iter(["first answer\n\nRESULT\nVERDICT: PASS\n", PASS_TEXT])

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        prompt_path.write_text(prompt, encoding="utf-8")
        write_result_log(log_path, next(answers))
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)
    rundir = tmp_path / "run"

    for prompt in ("first prompt", "second prompt"):
        pc.run_role(
            workdir=tmp_path, role="reviewer", index=1, title="t", prompt=prompt,
            model=_RESOLVED["review"], rundir=rundir, cycle=1,
        )

    stem = "main-c1-review1"
    model = "claude_opus_high"
    assert "first answer" not in (rundir / f"{stem}-out_{model}.txt").read_text()
    assert (rundir / f"{stem}-out_{model}.prev1.txt").read_text().startswith("first answer")
    # The whole group moved together, so `.prev1` is one readable dispatch:
    # the prompt that was sent, and the log it produced.
    assert "first prompt" in (rundir / f"{stem}-prompt_{model}.prev1.txt").read_text()
    assert "second prompt" in (rundir / f"{stem}-prompt_{model}.txt").read_text()
    assert "first answer" in (rundir / f"{stem}-log_{model}.prev1.log").read_text()


def test_run_role_forwards_the_role_name_to_the_dispatcher(tmp_path, monkeypatch):
    """`run_role()` no longer picks a timeout itself -- it forwards `role` to
    `reasona.agent.dispatch.run_role`, which resolves dev-vs-review
    timeouts on its own (covered by that module's own tests). This only
    checks the role name travels unchanged."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    seen = {}

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        seen["role"] = role
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="no output")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    pc.run_role(
        workdir=tmp_path, role="backend", title="t", prompt="p",
        model=_RESOLVED["dev"], rundir=tmp_path / "run", cycle=1,
    )
    assert seen["role"] == "backend"

    pc.run_role(
        workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )
    assert seen["role"] == "reviewer"


def test_a_missing_output_file_records_why_not_just_that(tmp_path, monkeypatch):
    """`cycle_gate` collapses every ERROR into the same abort string, so an
    agent that died on its turn budget and one whose adapter was
    misconfigured read identically. The run's exit code and stderr tail are
    the only diagnostic available once no final answer was ever extracted."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        # A real dispatch always creates its log (the runner opens `outfile`
        # before anything else); dying mid-turn leaves it with no
        # `type: "result"` event to extract, not the log missing outright.
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type": "system"}\n')
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="agent exhausted its turn budget")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    r = pc.run_role(
        workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )

    assert r.review_result.role_status.value == "ERROR"
    assert "exit=1" in r.error_detail
    assert "turn budget" in r.error_detail


# --- PR 5: PR 4's classification consumed at the dispatch boundary --------

def test_model_unavailable_classification_raises_with_role_model_and_marker(tmp_path, monkeypatch):
    """A marker match (`DispatchKind.MODEL_UNAVAILABLE`) is the hard
    blocker `worker.md` names: `run_role()` never returns an ordinary
    `RoleRunResult` for it -- it raises `ModelUnavailableAbort` naming the
    role, the resolved `agent:model:effort`, and the marker verbatim, so
    the unit's caller (`run_pr_cycle`) can abort at once instead of routing
    it through `cycle_gate` like an ordinary ERROR."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona.agent.runner import RunResult
    from reasona import pr_cycle as pc
    import pytest

    monkeypatch.setattr(
        agent_dispatch, "run_role",
        lambda **k: agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="",
            classification=agent_dispatch.DispatchClassification(
                agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="usage limit",
            ),
        ),
    )

    with pytest.raises(pc.ModelUnavailableAbort) as exc_info:
        pc.run_role(
            workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
            model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
        )

    reason = exc_info.value.reason
    assert "usage limit" in reason
    assert "reviewer" in reason
    assert "claude:sonnet:medium" not in reason  # sanity: not the recheck model
    assert "claude:opus:high" in reason  # the resolved review agent:model:effort
    assert exc_info.value.model is _RESOLVED["review"]
    assert exc_info.value.result.review_result.role_status.value == "ERROR"


def test_model_unavailable_from_a_second_consecutive_empty_dispatch_names_the_count(tmp_path, monkeypatch):
    """No literal marker text this time -- the trigger is the second
    consecutive empty/unparseable dispatch on the same role. This drives
    the REAL `agent_dispatch.run_role()` classification arithmetic (only
    the low-level process runner is faked, writing an essentially-empty
    log both times) with the SAME `DispatchTracker` passed into TWO
    `pc.run_role()` calls -- proving `run_role()` actually threads a
    caller-supplied tracker through to `agent_dispatch.run_role(tracker=...,
    tracker_key=...)` rather than merely accepting a pre-built
    `DispatchClassification` a test injected directly (which is true
    regardless of whether the tracker plumbing works at all)."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona.agent.runner import RunResult
    from reasona import pr_cycle as pc
    import pytest

    def fake_run_process(cmd, *, cwd, timeout, outfile, mode, merge_logs=False, env=None):
        Path(outfile).write_text("x")  # <= ESSENTIALLY_EMPTY_LOG_BYTES -- "essentially empty"
        return RunResult(rc=0, timed_out=False)

    monkeypatch.setattr(agent_dispatch, "run_process", fake_run_process)

    tracker = agent_dispatch.DispatchTracker()

    first = pc.run_role(
        workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1, tracker=tracker,
    )
    assert first.review_result.role_status.value == "INCONCLUSIVE"  # 1st empty -- TRANSIENT, not the hard blocker

    with pytest.raises(pc.ModelUnavailableAbort) as exc_info:
        pc.run_role(
            workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
            model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=2, tracker=tracker,
        )

    assert "2" in exc_info.value.reason
    assert "consecutive" in exc_info.value.reason


def test_run_pr_cycle_shares_one_dispatch_tracker_across_the_units_whole_life(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The bug this closes: `run_pr_cycle()`'s default `run_role_fn`
    (`run_role`) used to call `agent_dispatch.run_role()` with no `tracker`
    at all, so `agent_dispatch.run_role()` built a THROWAWAY one on every
    single call (`agent/dispatch.py`: `tracker = tracker if tracker is not
    None else DispatchTracker()`) -- the per-role consecutive-empty streak
    could never advance past 1, and `MODEL_UNAVAILABLE`'s "second
    consecutive empty" trigger was unreachable from the real dispatch path
    no matter how many empty dispatches actually happened. This test never
    overrides `run_role_fn` (every other test in this file substitutes its
    own stub, which bypasses this wiring entirely) and asserts every
    dispatch the cycle makes -- review, bugbot, compliance -- receives the
    IDENTICAL tracker object.
    """
    from reasona.agent import dispatch as agent_dispatch

    seen_trackers = []

    def fake_run(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        seen_trackers.append(tracker)
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev",
    )

    assert result.verdict == "PASS"
    assert len(seen_trackers) >= 3  # review + bugbot + compliance, at least
    assert seen_trackers[0] is not None
    assert all(t is seen_trackers[0] for t in seen_trackers)


def test_evidence_correction_tracker_key_differs_across_review_and_recheck_stages(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """Regression: `_dispatch_reviewer_set()` is the ONE loop both the FULL
    review fan-out (`review_all`) and the BOUNDED recheck fan-out
    (`recheck_all`) call, so a review cycle's first reviewer and a LATER
    recheck cycle's first reviewer both dispatch (and, when either reports
    incomplete evidence, both correct) under the bare label
    `"reviewer"`/`"reviewer-evidence-correction-1"` even though `review`
    and `recheck` are two INDEPENDENTLY resolved models (opus vs sonnet
    here). Sharing one `DispatchTracker` streak across the two would let an
    empty correction dispatch from one and an empty one from the other add
    up to a false `MODEL_UNAVAILABLE`. `run_pr_cycle()`'s default
    `run_role_fn` wiring folds the dispatched model's own identity into the
    streak key, so the two correction dispatches below -- same bare label,
    different models -- must resolve to two DIFFERENT tracker keys.
    """
    from reasona.agent import dispatch as agent_dispatch

    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")

    # No || evidence fields at all -- `finding_adapter`'s v1-fallback rule
    # flags this `contract_incomplete=True`, which is what triggers a
    # correction dispatch in the first place.
    incomplete_must_fix = "MUST_FIX:\n- [HIGH] src/a.rs:10 foo\n\nVERDICT: FAIL\n"

    seen = []  # (role, out_path stem, tracker_key)
    state = {"reviewer_incomplete_count": 0}

    def fake_run(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        seen.append((role, log_path.stem, tracker_key))
        # `tracker_key` is `f"{label or role}:{adapter}:{model}:{effort}"`
        # (`run_pr_cycle()`'s own default `run_role_fn` wiring) -- the bare
        # "reviewer" dispatch's key STARTS WITH "reviewer:", while its own
        # correction dispatch's label is "reviewer-evidence-correction-<n>",
        # never a plain "reviewer:" prefix. Naming-independent, unlike
        # parsing `log_path`'s own stem.
        is_bare_reviewer = (tracker_key or "").split(":", 1)[0] == "reviewer"
        # The FIRST bare "reviewer" dispatch (the FULL review's own, opus)
        # and the SECOND (the BOUNDED recheck's own, sonnet -- `_safe_
        # recheck_route` is mocked to BOUNDED above, so cycle 2 onward
        # always takes that path) each report an incomplete MUST_FIX,
        # triggering exactly one correction dispatch apiece; every bare
        # "reviewer" dispatch after that answers clean so the run converges
        # instead of escalating/failing indefinitely. Only the bare
        # "reviewer" dispatch's OWN report drives this -- its own
        # correction dispatch always answers PASS, its content irrelevant
        # to this test.
        if is_bare_reviewer and state["reviewer_incomplete_count"] < 2:
            state["reviewer_incomplete_count"] += 1
            text = incomplete_must_fix
        else:
            text = PASS_TEXT
        write_result_log(log_path, text)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev",
    )

    assert result.verdict != "ABORT"  # no false MODEL_UNAVAILABLE from the collision this closes
    correction_keys = [k for _role, _stem, k in seen if k and "evidence-correction" in k]
    assert len(correction_keys) == 2  # one from the FULL review, one from the BOUNDED recheck
    assert len(set(correction_keys)) == 2  # opus's and sonnet's correction dispatches, distinct


def test_a_bounded_recheck_correction_carries_the_recheck_suffix(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """A recheck's reviewers dispatch under `suffix=("recheck",)`, so the
    evidence corrections they trigger have to carry it too -- otherwise the
    correction sits next to `main-c<n>-review1-recheck-out_...` under a name
    that reads as a FULL review's correction. Nothing collides either way (a
    bounded cycle's number is always strictly greater than the full cycle it
    followed), so this pins legibility. `build_group()` concatenates the
    pair in `SUFFIX_ORDER`, `recheck` ahead of `evidence_correction<n>`.
    """
    from reasona.agent import dispatch as agent_dispatch

    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")

    incomplete_must_fix = "MUST_FIX:\n- [HIGH] src/a.rs:10 foo\n\nVERDICT: FAIL\n"
    seen: list[str] = []
    state = {"reviewer_incomplete_count": 0}

    def fake_run(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        seen.append(log_path.stem)
        is_bare_reviewer = (tracker_key or "").split(":", 1)[0] == "reviewer"
        # Same two-incomplete script the tracker-key test above uses: the
        # FULL review's own reviewer and the BOUNDED recheck's own each
        # report one incomplete MUST_FIX, so this run produces exactly one
        # correction of each kind and then converges.
        if is_bare_reviewer and state["reviewer_incomplete_count"] < 2:
            state["reviewer_incomplete_count"] += 1
            text = incomplete_must_fix
        else:
            text = PASS_TEXT
        write_result_log(log_path, text)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev",
    )

    corrections = [stem for stem in seen if "evidence_correction1" in stem]
    assert len(corrections) == 2
    recheck_corrections = [s for s in corrections if "-recheck-evidence_correction1-" in s]
    plain_corrections = [s for s in corrections if "recheck" not in s]
    # positive: the recheck's own correction says so
    assert len(recheck_corrections) == 1
    # negative: the full review's correction gains no suffix it never had
    assert len(plain_corrections) == 1


def test_transient_classification_keeps_the_existing_error_route(tmp_path, monkeypatch):
    """A TRANSIENT classification (or a test double with no classification
    at all, `classification=None`) is NOT the hard blocker -- `run_role()`
    never raises for it, and it falls straight through to the pre-existing
    missing-output `RoleStatus.ERROR` path, unchanged, so `cycle_gate`
    still owns the retry/abort decision for it."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    monkeypatch.setattr(
        agent_dispatch, "run_role",
        lambda **k: agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="no output",
            classification=agent_dispatch.DispatchClassification(
                agent_dispatch.DispatchKind.TRANSIENT, consecutive_empty=1,
            ),
        ),
    )

    r = pc.run_role(
        workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )

    assert r.review_result.role_status.value == "ERROR"


def test_a_marker_inside_the_dispatched_prompt_is_ignored_before_output_exists(tmp_path, monkeypatch):
    """Negative path: with no `classification` at all (a bare `DispatchResult`,
    the shape every OTHER test double in this file already constructs),
    `run_role()` behaves exactly as it did before PR 4/PR 5 -- the missing
    output file is an ordinary ERROR, never treated as model-unavailable."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    monkeypatch.setattr(
        agent_dispatch, "run_role",
        lambda **k: agent_dispatch.DispatchResult(returncode=1, stderr_tail="rate limit exceeded"),
    )

    r = pc.run_role(
        workdir=tmp_path, role="reviewer", index=1, title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )

    assert r.review_result.role_status.value == "ERROR"
    assert "exit=1" in r.error_detail


def test_a_nonzero_exit_with_real_output_is_recorded_but_not_reclassified(tmp_path, monkeypatch):
    """Real incident (project-e plan 49 PR2, 2026-08-22): the old `legacy run`'s
    post-agent merge-back step could fail AFTER the agent already wrote a
    legitimate output file -- `run_role()` used to only ever look at
    `dispatch.returncode` when the output file was MISSING, so this kind
    of failure left no trace at all. The parsed result must still be
    returned as-is (the output text itself may be perfectly trustworthy);
    only `error_detail` should surface the exit code as a diagnostic."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="merge-back to unit branch failed")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)
    monkeypatch.chdir(tmp_path)

    r = pc.run_role(
        workdir=Path("."), role="backend", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=Path("./run"), cycle=1,
    )

    assert r.review_result.gate() == "PASS"  # the parsed output is untouched
    assert "exit=1" in r.error_detail
    assert "merge-back" in r.error_detail


def test_a_zero_exit_with_output_has_no_error_detail(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    r = pc.run_role(
        workdir=tmp_path, role="backend", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )

    assert r.error_detail is None


def test_run_role_carries_returncode_duration_and_timed_out_into_the_result(tmp_path, monkeypatch):
    """`DispatchResult.returncode`/`.duration_seconds`/`.timed_out` used to
    stop at this function's own boundary -- only `error_detail`'s free
    text carried the exit code onward, and duration/timed_out were not
    carried anywhere at all. `cycles_log.record_dispatch()` needs these as
    queryable fields, not text a reader has to already know how to parse."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(
            returncode=124, stderr_tail="", duration_seconds=3600.0, started_at=1790917391.0, timed_out=True,
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)
    monkeypatch.chdir(tmp_path)

    r = pc.run_role(
        workdir=Path("."), role="backend", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=Path("./run"), cycle=1,
    )
    assert r.returncode == 124
    assert r.duration_seconds == 3600.0
    assert r.started_at == 1790917391.0
    assert r.timed_out is True


# --- worktree guard moved to STEP scope (PR 10) -----------------------------
# PR 8 had `pr_cycle.run_role()` capture/enforce `worktree_guard` itself,
# around every single dispatch; PR 10 moves that pair to the CALLER, once
# per step (`run_pr_cycle()`'s review/recheck/scan batches,
# `final_phase.run_final_audit()`'s single-role step) instead of once per
# dispatch. `run_role()` itself no longer inspects or reverts the worktree
# at all -- see tests/agent/test_worktree_guard.py for the guard module's
# own revert/clean-fd/retry behavior, and tests/test_pr_cycle.py /
# tests/test_final_phase.py for the step-scoped integration.

def _init_git_repo(path):
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(path), check=True)
    (path / "a.txt").write_text("original\n")
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(path), check=True)


def test_run_role_no_longer_guards_the_worktree_itself(tmp_path):
    """A read-only role's dispatch mutating the worktree is no longer
    reverted or reclassified BY `run_role()` -- that pair now brackets the
    whole STEP, one layer up, so a single `run_role()` call passes the
    mutation straight through untouched."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        (workdir / "a.txt").write_text("mutated by a reviewer\n")
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    import unittest.mock as mock
    with mock.patch.object(agent_dispatch, "run_role", fake_run):
        r = pc.run_role(
            workdir=repo, role="reviewer", index=1, title="t", prompt="p",
            model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
        )

    assert r.review_result.gate() == "PASS"
    assert r.error_detail is None
    assert (repo / "a.txt").read_text() == "mutated by a reviewer\n"


def test_a_read_only_role_that_leaves_the_worktree_untouched_is_not_flagged(tmp_path):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    import unittest.mock as mock
    with mock.patch.object(agent_dispatch, "run_role", fake_run):
        r = pc.run_role(
            workdir=repo, role="reviewer", index=1, title="t", prompt="p",
            model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
        )

    assert r.review_result.gate() == "PASS"
    assert r.error_detail is None


def test_a_dev_role_commit_is_never_reverted_by_the_guard(tmp_path):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, limits=None, port=8052, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        import subprocess

        (workdir / "b.txt").write_text("added by dev\n")
        subprocess.run(["git", "add", "-A"], cwd=str(workdir), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "dev work"], cwd=str(workdir), check=True)
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    import unittest.mock as mock
    with mock.patch.object(agent_dispatch, "run_role", fake_run):
        r = pc.run_role(
            workdir=repo, role="backend", title="t", prompt="p",
            model=_RESOLVED["dev"], rundir=tmp_path / "run", cycle=1,
        )

    assert r.error_detail is None
    assert (repo / "b.txt").read_text() == "added by dev\n"
