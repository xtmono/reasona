from pathlib import Path

import pytest

from reasona import gh_review, gh_review_watch as watch
from reasona.cycle_gate import GH_REVIEW_MAX_CYCLE, MAX_TOTAL_FIX_CYCLES, FixBudget
from reasona.finding_adapter import ReviewResult, RoleStatus
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult

_RESOLVED = {"dev": ResolvedModel("dev", "sonnet", "claude", "high", "d")}


def _snap(ci="passing", compliance="pass", bugbot="clean", comp_body="", bug_body="", head_sha=None):
    """`head_sha` defaults to None -- what `parse_ci()` yields when the
    commit node is absent, and what `_awaiting_verdict_for_push()` treats
    as unverifiable. Every test that does not care about push-staleness
    therefore classifies exactly as it did before that guard existed;
    only the tests that pass a real `head_sha` exercise it."""
    return {
        "head_sha": head_sha,
        "ci": {"state": ci, "failing_checks": ["lint"] if ci == "failing" else []},
        "compliance": {"state": compliance, "body": comp_body, "comment_id": 1},
        "bugbot": {"state": bugbot, "body": bug_body, "review_id": 2},
    }


def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
    return RoleRunResult(role=role, cycle=cycle,
                         review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                         raw_output_path=Path("/dev/null"))


@pytest.fixture(autouse=True)
def _both_gates_active(monkeypatch):
    """Every test here is about the watch loop, not about gate discovery --
    which has its own suite (`tests/test_workflow_state.py`). Both gates
    active is what this file has always assumed; before `active_gates()`
    existed, the tree scan's own default said the same thing. A test that
    wants otherwise passes `configured_gates=`, which short-circuits
    before the query."""
    monkeypatch.setattr(
        watch, "active_gates",
        lambda owner, name, work_dir, **kw: {"compliance": True, "bugbot": True},
    )


def _shell_run_landing_commits(*, push_ok=True):
    """Fake `_shell.run` where every push lands a genuinely NEW commit.

    `_dispatch_fix_and_push()` now compares the `git rev-parse` SHA it
    captured BEFORE the dispatch ran against the one it captures after the
    push, and only credits/charges a "landed commit" when they differ --
    a single constant SHA for every call (this fake's old shape) would
    look identical to a no-op push under that check. Each `rev-parse` call
    here returns a fresh value instead, so every dispatch in a test that
    uses this fake is read as having landed a real commit, matching what
    these tests actually intend to simulate."""
    counter = {"n": 0}

    def _fake(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return (0, "", "") if push_ok else (1, "", "rejected")
        if cmd[:2] == ["git", "rev-parse"]:
            counter["n"] += 1
            return 0, f"sha{counter['n']}", ""
        return 0, "", ""  # gh run view/rerun, gh api reply posts etc.

    return _fake


def _run(tmp_path, monkeypatch, snapshots, *, push_ok=True, budget=None, **kw):
    """`snapshots` is an iterable of pre-built snapshot dicts, consumed one
    per `take_snapshot()` call -- the caller controls exactly what each
    poll sees, so the loop's own control flow is what's under test."""
    it = iter(snapshots)

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        try:
            return next(it)
        except StopIteration:
            raise AssertionError("watcher called more times than snapshots provided")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(watch, "classify", watch.classify)  # real classifier, fake data
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits(push_ok=push_ok))

    return gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget if budget is not None else FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn, **kw,
    )


def test_parse_fixed_bullets_extracts_every_fixed_line():
    text = "report text\n\nFIXED: a\nnot a bullet\nFIXED:  b  \n"
    assert gh_review._parse_fixed_bullets(text) == ["a", "b"]


def test_parse_fixed_bullets_empty_when_none_present():
    assert gh_review._parse_fixed_bullets("just a report, no FIXED lines") == []


# --- apply_skips: the verdict change PR 3's contexts walk produces ------------------

def _ci(state, failing_checks):
    return {"state": state, "failing_checks": failing_checks}


def test_apply_skips_declines_when_a_failing_check_beyond_the_old_window_is_unskipped():
    """Before the contexts connection was walked to exhaustion, a failing
    check beyond the first page was invisible to `failing_checks`, so
    `apply_skips()` could force `passing` past it. After the walk it is
    visible and named here, and the override must decline -- this is the
    fix that walk owns, not a behavioural regression."""
    snap = {"ci": _ci("failing", ["lint", "check-from-a-later-page"])}
    forced = gh_review.apply_skips(snap, skipped=["lint"])
    assert forced["ci"]["state"] == "failing"


def test_apply_skips_still_forces_passing_when_every_failing_check_across_pages_is_skipped():
    """The escape hatch keeps working once told the truth about what it
    covers: naming every visible failing check, wherever the walk found
    it, still terminates the watch."""
    snap = {"ci": _ci("failing", ["lint", "check-from-a-later-page"])}
    forced = gh_review.apply_skips(snap, skipped=["lint", "check-from-a-later-page"])
    assert forced["ci"]["state"] == "passing"


# --- required_among: which of a skip's names the merge actually requires -----------


def test_required_among_returns_the_names_present_as_keys_in_order():
    ci = {"required": {"changes": 1, "lint": 2}}
    assert gh_review.required_among(ci, ["lint", "changes", "unit-tests"]) == ["lint", "changes"]


def test_required_among_multiplicity_does_not_matter_membership_does():
    """One required producer is enough to make a name unskippable -- this
    is a membership test on the mapping's keys, never a count."""
    ci = {"required": {"changes": 1}}
    assert gh_review.required_among(ci, ["changes"]) == ["changes"]


@pytest.mark.parametrize("required", [None, {}, "missing"])
def test_required_among_is_empty_when_the_answer_is_not_positive_evidence(required):
    """An absent key, `None` (unreadable), and an empty mapping are none of
    them positive evidence that a check is required -- only positive
    evidence may block a run."""
    ci = {} if required == "missing" else {"required": required}
    assert gh_review.required_among(ci, ["changes"]) == []


def test_parse_deferred_bullets_extracts_every_deferred_line():
    text = "report text\n\nDEFERRED: a\nnot a bullet\nDEFERRED:  b  \n"
    assert gh_review._parse_deferred_bullets(text) == ["a", "b"]


def test_parse_deferred_bullets_empty_when_none_present():
    assert gh_review._parse_deferred_bullets("just a report, no DEFERRED lines") == []


def test_ci_fix_prompt_carries_the_sweep_instruction(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_review._shell, "run", lambda cmd, workdir, **kw: (1, "", ""))
    prompt = gh_review.plan_ci_response(tmp_path, [{"name": "lint", "conclusion": "FAILURE"}]).fix_prompt
    assert "git diff --name-only origin/main...HEAD" in prompt
    assert "sweep this PR's own changed files" in prompt


def test_compliance_fix_prompt_carries_the_sweep_instruction():
    prompt = gh_review._compliance_fix_prompt("body text")
    assert "git diff --name-only origin/main...HEAD" in prompt
    assert "sweep this PR's own changed files" in prompt
    assert "body text" in prompt


def test_bugbot_fix_prompt_carries_the_sweep_instruction():
    prompt = gh_review._bugbot_fix_prompt("body text")
    assert "git diff --name-only origin/main...HEAD" in prompt
    assert "sweep this PR's own changed files" in prompt
    assert "body text" in prompt


def test_fix_prompts_sweep_against_a_non_default_base_when_threaded_in(tmp_path, monkeypatch):
    """The sweep's own `git diff --name-only <base>...HEAD` must follow a
    non-default `base` rather than hardcoding `origin/main` -- a worktree
    run against `--base origin/release-2026.09` diverged from THAT branch,
    not `origin/main`, and sweeping against the wrong one silently expands
    (or shrinks) the diff range the fixing dispatch is told to sweep."""
    monkeypatch.setattr(gh_review._shell, "run", lambda cmd, workdir, **kw: (1, "", ""))
    custom_base = "origin/release-2026.09"
    ci_prompt = gh_review.plan_ci_response(
        tmp_path, [{"name": "lint", "conclusion": "FAILURE"}], base=custom_base,
    ).fix_prompt
    compliance_prompt = gh_review._compliance_fix_prompt("body text", base=custom_base)
    bugbot_prompt = gh_review._bugbot_fix_prompt("body text", base=custom_base)
    for prompt in (ci_prompt, compliance_prompt, bugbot_prompt):
        assert f"git diff --name-only {custom_base}...HEAD" in prompt
        assert "origin/main" not in prompt


def test_owner_repo_from_pr_url_parses_the_standard_shape():
    assert gh_review.owner_repo_from_pr_url("https://github.com/o/r/pull/7") == ("o", "r")


def test_owner_repo_from_pr_url_returns_none_on_a_malformed_url():
    assert gh_review.owner_repo_from_pr_url("not a url") is None


def test_run_gh_review_passes_immediately_when_terminal(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, [_snap()])
    assert result.passed
    assert result.watcher_calls == 1
    assert result.fix_commits == []
    assert result.deferred_notes == []  # no backlog -- unchanged from before this PR


def test_run_gh_review_without_initial_head_sha_never_settles_a_first_poll(tmp_path, monkeypatch):
    """Unchanged prior behavior when the caller gives no `initial_head_sha`
    (every pre-existing caller): a `passing` first poll on a KNOWN head is
    still accepted immediately, ambiguous-green settle window aside --
    there is nothing to hold it against without a seed."""
    result = _run(tmp_path, monkeypatch, [_snap(head_sha="abc1234def5678")])
    assert result.passed
    assert result.watcher_calls == 1


def test_run_gh_review_holds_a_passing_first_poll_within_the_settle_window_given_initial_head_sha(tmp_path, monkeypatch):
    """The PR-creating push happens before `run_gh_review()` is ever
    called, so its settle window would otherwise never cover it --
    `initial_head_sha` (see its own docstring on `run_gh_review()`) closes
    that gap by seeding `last_pushed_sha` from the push the caller already
    knows it just made. A `passing` snapshot on that exact head, with
    nothing else to signal a genuine SUCCESS, must be held for the settle
    window rather than accepted on the very first poll -- the same
    ambiguous-green protection an ACTIONABLE cycle's own push already
    gets."""
    result = _run(
        tmp_path, monkeypatch,
        [_snap(head_sha="abc1234def5678"), _snap(head_sha="abc1234def5678")],
        initial_head_sha="abc1234",
    )
    assert result.passed
    assert result.watcher_calls == 2  # held one extra poll by the settle window


def test_run_gh_review_terminal_when_an_unconfigured_gates_missing_artefact_is_ignored(tmp_path, monkeypatch):
    """A target repo with no compliance-review workflow leaves compliance
    stuck at `missing` forever -- without gate detection this would never
    reach terminal (the exact stall reproduced against a real repo with
    neither workflow installed). `configured_gates` marks it unconfigured,
    so `missing` there no longer blocks the poll from finishing."""
    result = _run(
        tmp_path, monkeypatch, [_snap(compliance="missing")],
        configured_gates={"compliance": False, "bugbot": True},
    )
    assert result.passed
    assert "compliance" in result.reason and "skipped" in result.reason


def test_run_gh_review_asks_github_which_gates_it_must_wait_on(tmp_path, monkeypatch):
    """No `configured_gates` override -- `run_gh_review()` asks GitHub. A
    gate GitHub will not run is not waited on, so a `missing` compliance
    artefact reaches a terminal verdict instead of stalling forever.

    Replaces a test that pinned a scan of `.github/workflows/` under
    `workdir`. A file on disk never meant GitHub would run it."""
    monkeypatch.setattr(
        watch, "active_gates",
        lambda owner, name, work_dir, **kw: {"compliance": False, "bugbot": True},
    )
    result = _run(tmp_path, monkeypatch, [_snap(compliance="missing")])
    assert result.passed


def test_run_gh_review_stops_when_github_cannot_say_which_gates_exist(tmp_path, monkeypatch):
    """`run_gh` already retried a transient failure. One that survives it
    means GitHub is unreachable, and reading that as "no gates" would pass
    the PR by claiming checks nobody could ask about do not apply."""
    def _boom(owner, name, work_dir, **kw):
        raise watch.FetchError(f"could not list workflows for {owner}/{name}: rc=1")

    monkeypatch.setattr(watch, "active_gates", _boom)
    result = _run(tmp_path, monkeypatch, [_snap()])
    assert not result.passed
    assert "could not list workflows" in result.reason


def test_run_gh_review_reports_a_bad_pr_url_without_polling(tmp_path, monkeypatch):
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="not-a-url", pr_num=1, pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn,
    )
    assert not result.passed
    assert "owner/repo" in result.reason


def test_run_gh_review_reports_progress_via_console(tmp_path, monkeypatch):
    """The poll loop -- potentially the longest wait in the whole pipeline
    (`max_wait_seconds`) -- carried no `console.report()` at all before
    this. A state change and each fix dispatch must now be visible."""
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()])
    assert result.passed
    msgs = [m for _, m in reports]
    assert any("polling CI/bot checks" in m for m in msgs)
    assert any("state changed" in m for m in msgs)
    assert any("dispatching fix" in m and "ci=failing" in m for m in msgs)


def test_run_gh_review_dispatches_a_fix_on_ci_failure_then_passes(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()])
    assert result.passed
    assert result.watcher_calls == 2
    assert len(result.fix_commits) == 1
    assert result.dispatches[0].role == "backend"


def test_run_gh_review_logs_its_fix_dispatch_to_cycles_log(tmp_path, monkeypatch):
    """The pre-existing gap this closes: `_dispatch_fix_and_push()`'s
    dispatch (both the ordinary fix cycle here and the backlog-only cycle)
    was never recorded to `cycles_log` at all -- only its raw per-dispatch
    log file existed."""
    from reasona import cycles_log

    _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()], stage_name="pr-1", plan_name="myplan")
    rows = cycles_log.read_records(tmp_path)
    assert any(r["stage"] == "review" and r.get("role") == "backend" for r in rows)


def test_run_gh_review_threads_its_own_base_into_the_dispatched_sweep(tmp_path, monkeypatch):
    """`run_gh_review()`'s own `base` parameter must reach the fix prompt's
    sweep instruction, not the `origin/main` default -- a caller running
    against a non-default base (a release branch, say) needs the sweep's
    `git diff` bounded to the branch this PR actually diverged from."""
    captured_prompts = []

    def _fn_capture(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        captured_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn_capture, base="origin/release-2026.09",
    )
    assert result.passed
    assert len(captured_prompts) == 1
    assert "git diff --name-only origin/release-2026.09...HEAD" in captured_prompts[0]
    assert "origin/main" not in captured_prompts[0]


# --- required checks (PR 1: watch.fetch_required_checks, asked once per call) -----


def test_run_gh_review_reports_required_checks_once_when_readable(tmp_path, monkeypatch):
    """Beside `GitHub gates active`, the readable non-empty answer -- and
    exactly once, even though this run polls twice."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()])
    assert result.passed
    required_msgs = [m for _, m in reports if "required checks" in m]
    assert required_msgs == ["gh-review: required checks -- changes"]


def test_run_gh_review_reports_none_for_a_definite_empty_required_mapping(tmp_path, monkeypatch):
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {})
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    result = _run(tmp_path, monkeypatch, [_snap()])
    assert result.passed
    required_msgs = [m for _, m in reports if "required checks" in m]
    assert required_msgs == ["gh-review: required checks -- none"]


def test_run_gh_review_reports_unreadable_required_checks_instead_of_the_answer(tmp_path, monkeypatch):
    """`fetch_required_checks()` returning `None` reports the unreadable
    line INSTEAD of the readable one, once, and changes nothing else --
    the run still reaches the outcome it would reach without this fetch."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: None)
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()])
    assert result.passed
    required_msgs = [m for _, m in reports if "required checks" in m]
    assert required_msgs == ["gh-review: required checks -- could not be read from GitHub"]


def test_run_gh_review_a_nonempty_required_answer_does_not_change_the_verdict(tmp_path, monkeypatch):
    """This PR changes no verdict -- `classify()` and the merge path see
    exactly what they see today, whatever `fetch_required_checks()` says."""
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 2})
    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()])
    assert result.passed
    assert result.watcher_calls == 2
    assert len(result.fix_commits) == 1


# --- required_never_reported: what a refused merge is still waiting on ----------


def test_required_never_reported_reads_the_base_branch_and_the_pr_head(monkeypatch):
    asked = {}

    def _required(owner, name, branch, work_dir, **k):
        asked["required"] = (owner, name, branch)
        return {"changes": 1}

    def _snapshot(owner, name, pr, work_dir, **k):
        asked["snapshot"] = (owner, name, pr)
        return {"ci": {"state": "passing", "contexts": [], "contexts_truncated": False}}

    monkeypatch.setattr(watch, "fetch_required_checks", _required)
    monkeypatch.setattr(watch, "take_snapshot", _snapshot)
    missing = gh_review.required_never_reported(
        Path("."), pr_url="https://github.com/o/r/pull/4", pr_num=4, base="origin/main",
    )
    assert missing == ["changes"]
    assert asked == {"required": ("o", "r", "main"), "snapshot": ("o", "r", 4)}


def test_required_never_reported_is_unknown_when_github_cannot_answer(monkeypatch):
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})

    def _fail(*a, **k):
        raise watch.FetchError("gh api graphql failed")

    monkeypatch.setattr(watch, "take_snapshot", _fail)
    url = "https://github.com/o/r/pull/4"
    assert gh_review.required_never_reported(Path("."), pr_url=url, pr_num=4, base="origin/main") is None
    assert gh_review.required_never_reported(Path("."), pr_url="not-a-pr", pr_num=4, base="origin/main") is None


# --- required checks (PR 4: apply_required, the synthetic hold) -----------------


def _snap_req(*, ci_state="passing", contexts=None, truncated=False, head_sha=None,
              compliance="pass", bugbot="clean"):
    snap = _snap(ci=ci_state, compliance=compliance, bugbot=bugbot, head_sha=head_sha)
    snap["ci"]["contexts"] = contexts if contexts is not None else []
    snap["ci"]["contexts_truncated"] = truncated
    return snap


def test_run_gh_review_no_required_checks_is_unaffected(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {})
    result = _run(tmp_path, monkeypatch, [_snap_req()])
    assert result.passed
    assert result.watcher_calls == 1


def test_run_gh_review_required_checks_all_satisfied_does_not_hold(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    snap = _snap_req(contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}])
    result = _run(tmp_path, monkeypatch, [snap])
    assert result.passed
    assert result.watcher_calls == 1


def test_run_gh_review_required_hold_outlasts_the_old_settle_window_poll_fallback(tmp_path, monkeypatch):
    """A required check missing on the pushed head used to be
    indistinguishable from a genuine SUCCESS and accepted after
    `POST_PUSH_SETTLE_POLLS` extra matching polls (the no-cadence settle
    window fallback `poll_interval_seconds=0` exercises). After this PR
    the same shape is held by `apply_required()`'s own hold instead -- the
    watch must still be polling well past where the old settle window
    alone would have released it. This is the assertion that the PR
    changed an outcome, not only a label."""
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    held = _snap_req(head_sha="abc1234def5678")
    satisfied = _snap_req(
        head_sha="abc1234def5678",
        contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}],
    )
    snapshots = [held] * (gh_review.POST_PUSH_SETTLE_POLLS + 2) + [satisfied]
    result = _run(tmp_path, monkeypatch, snapshots, initial_head_sha="abc1234")
    assert result.passed
    assert result.watcher_calls == len(snapshots)


def test_run_gh_review_required_hold_releases_on_its_own_bound(tmp_path, monkeypatch):
    """Once `REQUIRED_HOLD_SECONDS` is spent, the state is rewritten back
    to `passing`, `classify()` reaches `terminal`, and `run_gh_review()`
    returns `passed=True` -- the stall branch's timeout never fires, so
    the merge is still attempted."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    monkeypatch.setattr(gh_review, "REQUIRED_HOLD_SECONDS", 0)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    result = _run(tmp_path, monkeypatch, [_snap_req(head_sha="abc1234def5678")])
    assert result.passed
    assert result.watcher_calls == 1
    hold_lines = [m for m in reports if "required check hold" in m]
    assert any(m == "gh-review: required check hold -- waiting on changes" for m in hold_lines)
    assert any("bound" in m and "merge attempt proceeding" in m for m in hold_lines)


def test_run_gh_review_a_released_hold_reports_once_while_a_gate_still_waits(tmp_path, monkeypatch):
    """The release rewrites the state on EVERY poll that follows it --
    `apply_required()` is a pure transform and re-synthesises the same
    hold out of the same snapshot -- but reports the start and the end
    once apiece. A watch whose compliance gate is still `missing` polls on
    past the release, and a per-poll start/end pair there would make the
    operator log unable to say how many holds the watch actually paid."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    monkeypatch.setattr(gh_review, "REQUIRED_HOLD_SECONDS", 0)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    waiting = _snap_req(head_sha="abc1234def5678", compliance="missing")
    result = _run(tmp_path, monkeypatch, [waiting, waiting, _snap_req(head_sha="abc1234def5678")])
    assert result.passed
    assert result.watcher_calls == 3

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- 0s bound spent, merge attempt proceeding",
    ]
    # The rewrite itself is not latched: every poll after the release must
    # still reach `classify()` as `passing`, or the watch would fall back
    # behind a hold its bound already paid for.
    assert all("ci=pending" not in m for m in reports if "state changed" in m)


def test_run_gh_review_a_spent_hold_is_not_re_paid_when_a_no_op_push_resets_the_clock(tmp_path, monkeypatch):
    """The bound is spent per observed HEAD, and a push that moved no head
    is not a new head. Every real caller seeds `last_pushed_sha` with
    GitHub's full oid while `_dispatch_fix_and_push()` reports
    `git rev-parse --short`, so a fix dispatch that lands no commit still
    re-pins it and zeroes `head_first_seen_at`. The settle window needs
    that clock re-seeded; the hold must NOT read the re-seed as a new head
    -- doing so charges the same SHA a second full `REQUIRED_HOLD_SECONDS`
    and prints a second start/end pair for one hold."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    monkeypatch.setattr(gh_review, "REQUIRED_HOLD_SECONDS", 120)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    full_sha = "abc1234def5678901234567890123456789012ab"
    clock = {"t": 1000.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    # The hold is paid while compliance is still failing, so the release
    # runs straight into an actionable cycle whose dispatch changes
    # nothing -- the shape that produces the no-op push.
    held = _snap_req(head_sha=full_sha, compliance="fail")
    snapshots = iter([held, held, _snap_req(head_sha=full_sha)])
    increments = iter([0.0, 200.0, 10.0])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += next(increments, 70.0)
        return next(snapshots, _snap_req(head_sha=full_sha))

    def _fake_shell(cmd, workdir, **kw):
        # Same short sha before and after the push: the dispatch landed no
        # commit and origin's head is where it was.
        return (0, full_sha[:7], "") if cmd[:2] == ["git", "rev-parse"] else (0, "", "")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=600, poll_interval_seconds=30,
        initial_head_sha=full_sha, run_role_fn=_fn,
    )
    assert result.passed
    # It does not REPORT again ...
    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- 120s bound spent, merge attempt proceeding",
    ]
    # ... and it does not WAIT again: the two polls after the push are the
    # settle window's own, not a second 120s bound on the same SHA.
    assert result.watcher_calls == 4


def test_run_gh_review_an_unparseable_poll_right_after_a_no_op_push_does_not_reopen_the_hold(
    tmp_path, monkeypatch,
):
    """The push site zeroes `head_first_seen_at` (never
    `last_observed_head_sha`) so the settle window can re-seed on a head
    that did not move. That same re-seed condition (`not
    head_first_seen_at`) also fires on the very next poll if it is
    unparseable -- and if the assignment inside it is not ALSO guarded on
    `head_sha is not None`, `last_observed_head_sha` becomes `None` even
    though `head_changed` itself read `False`. The following real poll
    then compares against `None` instead of the head it actually is,
    reads as a change, and pays `REQUIRED_HOLD_SECONDS` a second time on
    a head that never moved. A no-op push (a compliance dispatch that
    lands no commit) is the ordinary way `head_first_seen_at` gets zeroed
    without the head moving, so this is the realistic trigger order, not
    a contrived one."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    monkeypatch.setattr(gh_review, "REQUIRED_HOLD_SECONDS", 120)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    full_sha = "abc1234def5678901234567890123456789012ab"
    clock = {"t": 1000.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    # Two `held` polls release the hold on its own bound and dispatch the
    # no-op push (compliance fail, no code change landed). `unparseable`
    # is the very next poll -- right where the push zeroed
    # `head_first_seen_at` under an UNCHANGED head. `resolved` (the
    # fallback, repeated) is the same real head with compliance now
    # passing, so the run reaches `terminal` once it is reached.
    held = _snap_req(head_sha=full_sha, compliance="fail")
    unparseable = _snap_req(head_sha=None)
    resolved = _snap_req(head_sha=full_sha)
    snapshots = iter([held, held, unparseable, resolved])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += 200.0
        return next(snapshots, resolved)

    def _fake_shell(cmd, workdir, **kw):
        # Same short sha before and after the push: the dispatch landed no
        # commit and origin's head is where it was.
        return (0, full_sha[:7], "") if cmd[:2] == ["git", "rev-parse"] else (0, "", "")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=1200, poll_interval_seconds=30,
        initial_head_sha=full_sha, run_role_fn=_fn,
    )
    assert result.passed

    # Exactly one start/end pair -- the unparseable poll must not open a
    # second hold on the head the push never actually moved.
    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- 120s bound spent, merge attempt proceeding",
    ]


def test_run_gh_review_required_hold_ends_on_record_appearance(tmp_path, monkeypatch):
    """A real, unfinished record for the awaited context is not a release --
    the snapshot keeps its own state (`pending`, from the genuine record)
    rather than being rewritten to `passing`, and the hold's end line names
    record appearance."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    held = _snap_req(head_sha="abc1234def5678")
    real_pending = _snap_req(ci_state="pending", head_sha="abc1234def5678",
                              contexts=[{"name": "changes", "required": True, "ok": False, "producer": None}])
    satisfied = _snap_req(
        head_sha="abc1234def5678",
        contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}],
    )
    result = _run(tmp_path, monkeypatch, [held, real_pending, satisfied])
    assert result.passed
    assert result.watcher_calls == 3

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- record appearance for changes",
    ]
    # The progress signature must have told the two `pending` polls (the
    # synthetic hold, then the real unfinished record) apart -- otherwise
    # `last_progress` never resets and a check that appears late is timed
    # against a stall interval that started before it existed.
    state_changed = [m for m in reports if "state changed" in m]
    assert len(state_changed) == 3


def test_run_gh_review_required_hold_ends_on_unrelated_ci_failure_not_record_appearance(tmp_path, monkeypatch):
    """A synthetic hold can also stop appearing because the underlying
    rollup itself turns `failing` (an unrelated check going red) --
    `apply_required()` only ever rewrites an otherwise-`passing` rollup, so
    a `failing` one leaves `ci["required_hold"]` unset the same way a
    genuine record appearing does. The end line must not claim record
    appearance for a required name that never got one."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    held = _snap_req()
    unrelated_failure = _snap_req(ci_state="failing")
    satisfied = _snap_req(contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}])
    result = _run(tmp_path, monkeypatch, [held, unrelated_failure, satisfied])
    assert result.passed

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines[0] == "gh-review: required check hold -- waiting on changes"
    assert hold_lines[1] != "gh-review: required check hold ended -- record appearance for changes"
    assert "ci=failing" in hold_lines[1]
    assert "no record for changes" in hold_lines[1]


def test_run_gh_review_required_hold_does_not_claim_appearance_for_a_pre_existing_producer(
    tmp_path, monkeypatch,
):
    """At multiplicity 2, a hold can open with ONE successful required=True
    producer already on the snapshot -- not enough on its own, but present
    from the very first poll. `present_names`'s old bare-presence test
    would see that same, unchanged producer on a later poll and claim
    record appearance the moment an UNRELATED check made CI `pending` --
    `apply_required()` no longer runs its own satisfaction test once the
    rollup stops being otherwise-passing, so nothing re-confirms the
    producer count actually reached 2. The end line must report the
    snapshot's own state instead, since no NEW producer identity arrived."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 2})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    pre_existing = {"name": "changes", "required": True, "ok": True, "producer": "prodA"}
    held = _snap_req(contexts=[pre_existing])
    unrelated_pending = _snap_req(ci_state="pending", contexts=[pre_existing])
    satisfied = _snap_req(contexts=[
        pre_existing,
        {"name": "changes", "required": True, "ok": True, "producer": "prodB"},
    ])
    result = _run(tmp_path, monkeypatch, [held, unrelated_pending, satisfied])
    assert result.passed

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines[0] == "gh-review: required check hold -- waiting on changes"
    assert hold_lines[1] != "gh-review: required check hold ended -- record appearance for changes"
    assert "ci=pending" in hold_lines[1]
    assert "no record for changes" in hold_lines[1]


def test_run_gh_review_required_hold_ends_on_equal_cardinality_replacement(tmp_path, monkeypatch):
    """At multiplicity 2, a hold can open on a producer set of size two --
    one concrete producer plus one unidentified (`None`) entry -- since
    `required_evidence_count()` only credits the concrete identity and
    counts that as one. When the next snapshot replaces the `None` entry
    with a second CONCRETE producer, the raw producer set is still size
    two on both sides, so a cardinality comparison alone cannot tell the
    two apart. The set difference must: `prodB` is a producer identity
    beyond the baseline, so this is a genuine record appearance."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 2})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    held = _snap_req(contexts=[
        {"name": "changes", "required": True, "ok": True, "producer": "prodA"},
        {"name": "changes", "required": True, "ok": False, "producer": None},
    ])
    satisfied = _snap_req(contexts=[
        {"name": "changes", "required": True, "ok": True, "producer": "prodA"},
        {"name": "changes", "required": True, "ok": True, "producer": "prodB"},
    ])
    result = _run(tmp_path, monkeypatch, [held, satisfied])
    assert result.passed
    assert result.watcher_calls == 2

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- record appearance for changes",
    ]


def test_run_gh_review_required_hold_ignores_a_same_named_impostor_on_ci_pending(tmp_path, monkeypatch):
    """A same-named context with `required=False` is the impostor §The
    satisfaction test names -- it can sit on the snapshot completely
    unchanged across polls while an UNRELATED check is what actually moves
    the rollup off `passing`. The end line must not claim record
    appearance for `changes` merely because a context NAMED `changes` is
    present; only a context whose `required` reads `True` counts."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    impostor = {"name": "changes", "required": False, "ok": True, "producer": None}
    held = _snap_req(contexts=[impostor])
    unrelated_pending = _snap_req(ci_state="pending", contexts=[impostor])
    satisfied = _snap_req(contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}])
    result = _run(tmp_path, monkeypatch, [held, unrelated_pending, satisfied])
    assert result.passed

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines[0] == "gh-review: required check hold -- waiting on changes"
    assert hold_lines[1] != "gh-review: required check hold ended -- record appearance for changes"
    assert "ci=pending" in hold_lines[1]
    assert "no record for changes" in hold_lines[1]


def test_run_gh_review_a_hold_superseded_by_a_new_head_reports_its_own_end_line(tmp_path, monkeypatch):
    """A head arriving mid-hold ends the hold on the head it replaces, so
    the new head buys its own bound instead of inheriting a start line and
    a part-paid one. That clearing is also what would swallow the END line:
    the `elif` that reports one cannot see a hold whose flag is already
    down, leaving a start line the log never closes -- and the plan
    reserves the no-end-line case for the stall-budget exit alone, where
    the watch's own stall report says what happened. Here the watch runs
    on to an ordinary verdict, so the head-change exit reports itself."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    held = _snap_req(head_sha="oldhead0aaaa")
    # The new head carries a REAL, unfinished record for the awaited name,
    # so `apply_required()` synthesises no second hold -- without an end
    # line of its own this watch would report a start line and nothing
    # else, the one shape the runbook cannot read.
    real_pending = _snap_req(
        ci_state="pending", head_sha="newhead0bbbb",
        contexts=[{"name": "changes", "required": True, "ok": False, "producer": None}],
    )
    satisfied = _snap_req(
        head_sha="newhead0bbbb",
        contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}],
    )
    result = _run(tmp_path, monkeypatch, [held, real_pending, satisfied])
    assert result.passed
    assert result.watcher_calls == 3

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- head changed to newhead0bbbb",
    ]


def test_run_gh_review_blocks_when_an_external_push_replaces_a_confirmed_head(tmp_path, monkeypatch):
    """Once the expected (pushed) head has been confirmed at least once
    (`matching_polls > 0`), a further head change to a DIFFERENT head this
    loop never pushed must not let `apply_required()` open a fresh hold on
    the replacement -- that hold's own bound spending would announce a
    merge attempt `_awaiting_verdict_for_push()` can never let proceed,
    since nothing re-pins `last_pushed_sha` to an external push and every
    verdict stays pinned against the head this run actually pushed. The
    watch must stop and report the replacement instead, closing whatever
    hold was open on the head it replaces."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    expected = "expectedhead1234567890"
    confirmed = _snap_req(head_sha=expected)  # required record still missing -- opens a hold on the expected head
    replaced = _snap_req(head_sha="externalpush000000001")  # a DIFFERENT head this loop never pushed
    result = _run(tmp_path, monkeypatch, [confirmed, replaced], initial_head_sha=expected)

    assert not result.passed
    assert "blocked" in result.reason
    assert expected in result.reason
    assert "externalpush" in result.reason

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- head changed to externalpush",
    ]


def test_run_gh_review_a_replacement_before_the_pushed_head_is_confirmed_never_opens_a_hold(
    tmp_path, monkeypatch,
):
    """`test_run_gh_review_blocks_when_an_external_push_replaces_a_confirmed_head`
    covers a replacement AFTER the pushed head H was confirmed at least
    once (`matching_polls > 0`). Before H is ever confirmed, a stale head
    the loop never pushed can itself be replaced by a second, still
    non-matching head -- `matching_polls` stays 0 throughout, so that
    early-return guard never fires. Opening a required-check hold on
    either non-matching head anyway would spend `REQUIRED_HOLD_SECONDS`,
    report a merge attempt `_awaiting_verdict_for_push()` can never accept
    for a head that is not H, and repeat the same synthetic pending/passing
    rewrite every poll after -- never settling into a stable signature, so
    only the SHA pin resolved before the hold machinery runs (not the
    stall budget, which needs a stable signature to even measure against)
    stops this from spinning. Neither head may report a hold start line,
    and the watch must still end through the ordinary stall branch."""
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    from reasona import console

    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    clock = {"t": 0.0}
    calls = {"n": 0}

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += 40.0
        calls["n"] += 1
        head = "oldstalehead1" if calls["n"] == 1 else "externalnhead1"
        return _snap_req(head_sha=head)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=100, poll_interval_seconds=0, run_role_fn=_fn,
        initial_head_sha="expectedhhead1",
    )
    assert not result.passed
    assert "timeout" in result.reason

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == []


def test_run_gh_review_an_unparseable_head_mid_hold_does_not_double_pay_the_bound(tmp_path, monkeypatch):
    """`parse_ci()` yields `head_sha=None` for a snapshot whose response
    carries no commit node -- not evidence the head moved, only that this
    one poll could not name it. A `None` poll mid-hold must not read as a
    head change: doing so would clear `required_hold_spent`, re-seed the
    clock, and open a SECOND hold on the very same real head the next poll
    returns, in violation of `required_hold_spent`'s own one-bound-per-
    observed-head invariant. Exactly one start line and one end line for
    one real head, however many unparseable polls interrupt it."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    monkeypatch.setattr(gh_review, "REQUIRED_HOLD_SECONDS", 300)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    # Deliberately not 0.0 -- see the sibling clocked tests above for why a
    # fake clock starting at zero reads its own first seed as unseeded.
    clock = {"t": 1000.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    held = _snap_req(head_sha="abc1234def5678")
    unparseable = _snap_req(head_sha=None)
    snapshots = iter([held, unparseable, held])
    increments = iter([0.0, 150.0, 150.0])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += next(increments)
        return next(snapshots)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=30, run_role_fn=_fn,
    )
    assert result.passed
    assert result.watcher_calls == 3

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == [
        "gh-review: required check hold -- waiting on changes",
        "gh-review: required check hold ended -- 300s bound spent, merge attempt proceeding",
    ]


def test_run_gh_review_stall_budget_cuts_a_required_hold_short(tmp_path, monkeypatch):
    """The watch's own stall budget, not the hold's bound, ends this run --
    the ordinary stall branch fires, with the hold's start line reported
    and no end line of its own (the watch's own stall report already says
    what happened)."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    clock = {"t": 0.0}

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += 40.0
        return _snap_req(head_sha="abc1234def5678")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=100, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    assert "timeout" in result.reason

    hold_lines = [m for m in reports if "required check hold" in m]
    assert hold_lines == ["gh-review: required check hold -- waiting on changes"]


def test_run_gh_review_required_hold_bound_is_reseeded_on_the_pushed_head(tmp_path, monkeypatch):
    """`REQUIRED_HOLD_SECONDS`, like the settle window, is measured from
    the first poll that observed the CURRENT head, re-seeded whenever the
    observed head changes -- not only where a push landed. An OLDER head
    observed first must not donate its own elapsed real time to the
    pushed head's clock: without the re-seed, the pushed head's own hold
    would read as already-spent the instant it first appears.

    Both clocks are pinned here, not just the hold's: `initial_head_sha`
    seeds `last_pushed_sha` and `poll_interval_seconds` is the real
    cadence, so `_awaiting_verdict_for_push()`'s case 2 runs on the last
    poll off the SAME re-seeded timestamp -- the settle window is measured
    from the pushed head's own first sighting too, which is what makes the
    one timestamp legitimate for both."""
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    # Deliberately not 0.0: `head_first_seen_at` uses falsiness to mean
    # "no head observed yet", so a fake clock starting at zero would read
    # its own first seed as unseeded.
    clock = {"t": 1000.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    snapshots = iter([
        _snap_req(head_sha="oldhead0000"),
        _snap_req(head_sha="pushedhead12"),
        _snap_req(head_sha="pushedhead12"),
        _snap_req(
            head_sha="pushedhead12",
            contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}],
        ),
    ])
    increments = iter([0.0, 250.0, 290.0, 5.0])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += next(increments)
        return next(snapshots)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=30, initial_head_sha="pushedhead12", run_role_fn=_fn,
    )
    assert result.passed
    # 4, not 3 -- a required-hold clock that failed to re-seed on the
    # pushed head's own first sighting would read the OLDER head's
    # elapsed time as its own (540s against a 300s bound) and release one
    # poll early.
    assert result.watcher_calls == 4


def test_run_gh_review_a_push_that_moved_no_head_restarts_the_settle_clock(tmp_path, monkeypatch):
    """A push site zeroes `head_first_seen_at` without touching the head
    it last OBSERVED, so a push that landed no new commit -- or one GitHub
    has not published yet -- leaves the observed head exactly where it
    was. Re-seeding on a head CHANGE alone would then never restart the
    clock, and the read is unguarded: `settle_elapsed` would be measured
    from 0.0 -- the monotonic clock's own origin -- and read as already
    spent on every poll, so `_awaiting_verdict_for_push()`'s case 2 would
    accept an ambiguous `passing` the instant it appears rather than hold
    it, the vacuous green the settle window exists to close.

    Every real caller passes `initial_head_sha` as GitHub's full 40-char
    oid (`final_phase.remote_head()`, `cycles_log.head_sha()`) while
    `_dispatch_fix_and_push()` reports `git rev-parse --short`, so a
    no-op push re-pins `last_pushed_sha` and takes that reset on a head
    that never moved -- this is the ordinary shape, not a corner.

    The cadence must be REAL here (`poll_interval_seconds=30`): at 0 the
    settle window falls back to counting polls and never reads the clock
    this covers."""
    from reasona import console

    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {})
    monkeypatch.setattr(console, "report", lambda stage, msg: None)
    full_sha = "abc1234def5678901234567890123456789012ab"
    clock = {"t": 1000.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    snapshots = iter([_snap(ci="failing", head_sha=full_sha)])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += 30.0
        return next(snapshots, _snap(head_sha=full_sha))

    def _fake_shell(cmd, workdir, **kw):
        # Every `rev-parse` answers the SAME short sha: the dispatch landed
        # no commit, so origin's head is where it was before the push.
        return (0, full_sha[:7], "") if cmd[:2] == ["git", "rev-parse"] else (0, "", "")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=600, poll_interval_seconds=30,
        initial_head_sha=full_sha, run_role_fn=_fn,
    )
    assert result.passed
    assert "timeout" not in result.reason
    # One actionable poll, then the settle window measured from the poll
    # that re-seeded the clock: 0s, 30s, and 60s -- exhausted, accepted.
    assert result.watcher_calls == 4


def test_run_gh_review_passes_the_resolved_timeout_and_stripped_branch(tmp_path, monkeypatch):
    """`base`'s remote-tracking prefix comes off before the call, and the
    timeout is this scope's resolved `gh_timeout_s` -- not
    `watch.GH_TIMEOUT`, `active_gates()`'s own fallback."""
    calls = []

    def _fake_required(owner, name, branch, work_dir, *, timeout):
        calls.append((owner, name, branch, timeout))
        return {}

    monkeypatch.setattr(watch, "fetch_required_checks", _fake_required)
    cfg = tmp_path / ".reasona"
    cfg.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg / "reasona.yml"
    cfg_file.write_text("run_plan:\n  gh_timeout_s: 77\n")

    result = _run(tmp_path, monkeypatch, [_snap()], base="origin/main")
    assert result.passed
    assert calls == [("o", "r", "main", 77)]
    assert watch.GH_TIMEOUT != 77


def test_run_gh_review_dispatches_one_fix_covering_both_actionable_signals(tmp_path, monkeypatch):
    """A round where BOTH compliance and bugbot are actionable in the same
    snapshot must dispatch ONE fix and do ONE push, not two."""
    result = _run(
        tmp_path, monkeypatch,
        [_snap(compliance="fail", comp_body="fix this", bugbot="found", bug_body="and this"), _snap()],
    )
    assert result.passed
    assert len(result.fix_commits) == 1
    assert len(result.dispatches) == 1


def test_run_gh_review_posts_the_llm_written_fixed_bullets_in_the_bot_reply(tmp_path, monkeypatch):
    """The fixing dispatch's own `FIXED:` lines (`_FIXED_BULLETS_INSTRUCTION`)
    become the reply comment's bullets -- not a bare "fixed in <sha>" line
    with no description of what was actually fixed."""
    out = tmp_path / "raw.txt"
    out.write_text(
        "some markdown report\n\nFIXED: renamed the leaking helper\nFIXED: added a regression test\n",
        encoding="utf-8",
    )

    def _fn_with_bullets(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        assert "FIXED:" in prompt
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out)

    posted = []
    sha_counter = {"n": 0}

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            sha_counter["n"] += 1
            return 0, f"sha{sha_counter['n']}", ""
        if cmd[:3] == ["gh", "api", "-X"]:
            posted.append(cmd[-1])
        return 0, "", ""

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn_with_bullets,
    )
    assert result.passed
    assert len(posted) == 1
    assert "renamed the leaking helper" in posted[0]
    assert "added a regression test" in posted[0]


def test_run_gh_review_budget_exhausted_reports_blocked(tmp_path, monkeypatch):
    snapshots = [_snap(ci="failing") for _ in range(GH_REVIEW_MAX_CYCLE + 1)]
    result = _run(tmp_path, monkeypatch, snapshots)
    assert not result.passed
    assert f"{GH_REVIEW_MAX_CYCLE} cycles" in result.reason


def test_run_gh_review_reads_dev_limits_from_repo_workdir_not_the_unit_worktree(tmp_path, monkeypatch):
    """`repo_workdir` is the top-level target repo -- `workdir`'s own
    `.reasona/reasona.yml` is only a synced COPY (`worktree.
    _sync_reasona_config()`), not the source of truth. A `gh_review_max_
    cycle` override that lives ONLY in `repo_workdir` must still be
    honored -- proves the fix for the gap this module used to have (no
    `repo_workdir` parameter at all -- ARCHITECTURE.md §3.46)."""
    unit_worktree = tmp_path / "worktree"
    unit_worktree.mkdir()
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("run_plan:\n  gh_review_max_cycle: 1\n")

    snapshots = [_snap(ci="failing") for _ in range(GH_REVIEW_MAX_CYCLE + 1)]
    result = _run(unit_worktree, monkeypatch, snapshots, repo_workdir=repo)
    assert not result.passed
    assert "1 cycles" in result.reason  # the overridden cap, not GH_REVIEW_MAX_CYCLE's default of 3


def test_run_gh_review_pr_not_open_blocks_immediately(tmp_path, monkeypatch):
    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        raise watch.FetchError("pr not open: MERGED")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn,
    )
    assert not result.passed and "pr not open" in result.reason


def test_run_gh_review_a_transient_fetch_error_is_retried_not_terminal(tmp_path, monkeypatch):
    calls = {"n": 0}

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise watch.FetchError("gh api graphql failed: rc=1")
        return _snap()

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)

    def _fake_shell_run(cmd, workdir, **kw):
        return 0, "abc1234", ""

    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    assert calls["n"] == 2


def _ticking_clock(monkeypatch, step: float) -> None:
    clock = {"t": 1000.0}

    def _tick():
        clock["t"] += step
        return clock["t"]

    monkeypatch.setattr(gh_review.time, "monotonic", _tick)


def test_a_failing_snapshot_fetch_is_reported_once_and_its_recovery_counted(tmp_path, monkeypatch):
    """A fetch failure used to be retried without a line in the log, so
    forty minutes of failed polls read exactly like forty minutes of
    GitHub answering `pending`."""
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    calls = {"n": 0}

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise watch.FetchError("gh api graphql failed: rc=1")
        return _snap()

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", lambda cmd, workdir, **kw: (0, "abc1234", ""))
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    failing = [m for m in reports if "snapshot fetch failing" in m]
    assert failing == ["gh-review: snapshot fetch failing -- gh api graphql failed: rc=1"]
    assert "gh-review: snapshot fetch recovered after 3 failed poll(s)" in reports


def test_a_timeout_while_every_fetch_fails_names_the_fetch_error(tmp_path, monkeypatch):
    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        raise watch.FetchError("graphql errors: Something went wrong")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    _ticking_clock(monkeypatch, 30.0)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=100, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    assert result.reason.startswith("timeout: no progress for 100s (snapshot fetch failing for the last ")
    assert result.reason.endswith("poll(s): graphql errors: Something went wrong)")
    assert "pending state" not in result.reason


def test_a_timeout_on_a_readable_pending_head_keeps_its_reason_and_reports_no_fetch_failure(tmp_path, monkeypatch):
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: _snap(ci="pending"))
    _ticking_clock(monkeypatch, 30.0)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=100, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.reason == "timeout: no progress for 100s (pending state)"
    assert not any("snapshot fetch" in m for m in reports)


def _no_verdict(snap: dict, gate: str, run_id: str = "77") -> dict:
    return {**snap, gate: {"state": "no_verdict", "body": "", "run_id": run_id}}


def test_a_gate_run_that_finished_without_a_verdict_stops_the_watch(tmp_path, monkeypatch):
    """Waiting on it is waiting on nothing: the run is over and its report
    never came. The stop names the gate and the run to rerun."""
    monkeypatch.setattr(
        watch, "take_snapshot",
        lambda owner, name, pr, work_dir, gh_timeout=None: _no_verdict(_snap(), "compliance"),
    )
    _ticking_clock(monkeypatch, 30.0)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=1200, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    assert result.reason.startswith("compliance finished without a verdict")
    assert "run 77" in result.reason
    assert result.elapsed_sec < 1200


def test_a_verdict_arriving_within_the_grace_window_is_taken(tmp_path, monkeypatch):
    snaps = iter([_no_verdict(_snap(), "bugbot", "78"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(snaps))
    _ticking_clock(monkeypatch, 1.0)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=1200, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed, result.reason


def test_run_gh_review_timeout_reports_blocked(tmp_path, monkeypatch):
    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        return _snap(ci="pending")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=0, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed and "timeout" in result.reason


def test_run_gh_review_resets_the_wall_clock_on_progress_instead_of_accumulating(tmp_path, monkeypatch):
    """Regression: `max_wait_seconds` used to bound elapsed time measured
    from the run's own start, charged the same whether a poll made real
    progress or not. A PR needing several genuinely-converging fix cycles
    (each cycle's dispatch + CI re-run costs real wall time) could exhaust
    that cumulative budget even though every cycle moved the PR closer to
    green -- the better-converging PR died first. Progress (the watched
    signals changing, or a fix actually pushed) must reset the clock
    instead of accumulating toward the same fixed budget."""
    clock = [0.0]

    def _fake_monotonic():
        clock[0] += 400.0  # each call costs real wall time, as a live watcher/dispatch would
        return clock[0]

    monkeypatch.setattr(gh_review.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(gh_review.time, "sleep", lambda s: None)

    snapshots = iter([
        _snap(ci="failing"),  # cycle 1: actionable -- dispatch + push
        _snap(ci="passing", compliance="pass", bugbot="clean"),  # terminal after the fix
    ])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        return next(snapshots)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    # A genuinely landed commit (differing pre/post SHA) -- `_dispatch_fix_
    # and_push()`'s own landed-commit check must not be what gates this
    # reset; a real push resets the stall clock same as it always has.
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        # Two calls to `_fake_monotonic()` already cost 800s against a 900s
        # budget before the terminal snapshot is even read -- a cumulative
        # clock times this run out; a stall clock, reset by each snapshot's
        # changed signal state, never lets any single gap reach 900s.
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed, result.reason


def test_run_gh_review_a_failed_push_blocks_without_looping_forever(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, [_snap(ci="failing")], push_ok=False)
    assert not result.passed
    assert "git push failed" in result.reason


def test_run_gh_review_spends_the_gh_review_budget_stage(tmp_path, monkeypatch):
    budget = FixBudget()
    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()], budget=budget)
    assert result.passed
    assert budget.review_cycles == 1  # charged to the review stage
    assert budget.total_used == 1


def test_run_gh_review_carries_deferred_notes_into_the_next_actionable_prompt(tmp_path, monkeypatch):
    """`DEFERRED:` lines a cycle's fix dispatch writes are offered back on
    the NEXT actionable cycle's prompt, a line ahead of the CI/compliance/
    bugbot sections."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: something\nDEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: something else\n", encoding="utf-8")
    prompts_seen = []

    def _fn_capture(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        prompts_seen.append(prompt)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    it = iter([_snap(ci="failing"), _snap(ci="failing"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn_capture,
    )
    assert result.passed
    assert len(prompts_seen) == 2
    assert "a leftover nit" not in prompts_seen[0]
    assert "a leftover nit" in prompts_seen[1]
    assert "still open from an earlier cycle" in prompts_seen[1]
    assert result.deferred_notes == []  # cycle 2's dispatch reported none


_DECLINED = (
    "DEFERRED: CI test(libs) `cargo metadata --offline` 실패 -- 이 PR 변경과 무관, CI 재실행 필요\n"
)


def _shell_run_no_commit(cmd, workdir, **kw):
    """Fake `_shell.run` where HEAD never moves: a dispatch commits nothing."""
    if cmd[:2] == ["git", "rev-parse"]:
        return 0, "sha0", ""
    return 0, "", ""


def _shell_run_heads(heads):
    """Fake `_shell.run` whose `git rev-parse` answers `heads` in turn --
    two per dispatch, before and after: equal is no commit."""
    it = iter(heads)

    def _fake(cmd, workdir, **kw):
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, next(it), ""
        return 0, "", ""

    return _fake


def _watch_fixes(tmp_path, monkeypatch, snapshots, outputs, shell):
    """`run_gh_review()` over `snapshots`, its n-th fix dispatch answering
    with `outputs[n]`. Returns the result and the prompts dispatched."""
    prompts = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, **_):
        prompts.append(prompt)
        out = tmp_path / f"raw{len(prompts)}.txt"
        out.write_text(outputs[len(prompts) - 1], encoding="utf-8")
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out)

    it = iter(snapshots)
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", shell)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    return result, prompts


def test_a_ci_failure_a_fix_deferred_without_a_commit_is_not_sent_again(tmp_path, monkeypatch):
    """target-repo plan 66-3, PR 9: fix c1 judged the failing
    `test (libs)` outside the unit, changed nothing and deferred it. The
    head and its CI were the same, so c2 got the same request and removed
    `--offline` -- the scope judgement c1 had made, reversed by asking
    again. PR 14 took three asks."""
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap(ci="failing")], [_DECLINED], _shell_run_no_commit,
    )

    assert len(prompts) == 1
    assert result.passed is False
    assert "lint" in result.reason
    assert "CI 재실행 필요" in result.reason


def test_a_deferral_that_came_with_a_commit_is_fixed_again(tmp_path, monkeypatch):
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap(ci="failing"), _snap()],
        [_DECLINED, "FIXED: x\n"], _shell_run_landing_commits(),
    )

    assert len(prompts) == 2
    assert result.passed, result.reason


def test_a_fix_with_no_commit_and_no_deferral_is_fixed_again(tmp_path, monkeypatch):
    """No `DEFERRED:` line is no scope judgement -- a dispatch that ran out
    of time or wrote nothing -- so the failure is asked about again."""
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap(ci="failing"), _snap()],
        ["", "FIXED: x\n"], _shell_run_no_commit,
    )

    assert len(prompts) == 2
    assert result.passed, result.reason


def test_a_deferred_ci_failure_that_clears_does_not_block(tmp_path, monkeypatch):
    """The deferral still rides as backlog once every gate is green."""
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap(), _snap()], [_DECLINED, ""], _shell_run_no_commit,
    )

    assert sum("CI is failing" in p for p in prompts) == 1
    assert result.passed, result.reason


def test_a_deferral_does_not_outlive_a_green_ci(tmp_path, monkeypatch):
    """CI went green and a backlog cleanup moved the head: a later failure
    of the same check is a new one, not the deferred one."""
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap(), _snap(ci="failing"), _snap()],
        [_DECLINED, "FIXED: nit\n", "FIXED: x\n"], _shell_run_heads(["a", "a", "a", "b", "b", "c"]),
    )

    assert sum("CI is failing" in p for p in prompts) == 2
    assert result.passed, result.reason


def test_a_different_check_failing_after_a_deferral_is_fixed(tmp_path, monkeypatch):
    other = _snap(ci="failing")
    other["ci"]["failing_checks"] = ["unit-tests"]
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch, [_snap(ci="failing"), other, _snap()],
        [_DECLINED, "FIXED: x\n"], _shell_run_no_commit,
    )

    assert len(prompts) == 2
    assert result.passed, result.reason


def test_a_deferral_from_a_fix_without_ci_does_not_block_ci(tmp_path, monkeypatch):
    """A compliance-only cycle's deferral says nothing about a CI failure
    that shows up later."""
    result, prompts = _watch_fixes(
        tmp_path, monkeypatch,
        [_snap(compliance="fail", comp_body="fix this"), _snap(ci="failing"), _snap()],
        ["DEFERRED: a leftover nit\n", "FIXED: x\n", "FIXED: nit\n"], _shell_run_no_commit,
    )

    assert len(prompts) >= 2
    assert result.passed, result.reason


def test_run_gh_review_terminal_with_backlog_dispatches_a_backlog_only_cycle(tmp_path, monkeypatch):
    """`terminal` with a non-empty backlog and budget remaining is the ONE
    case that does not return immediately -- one more cycle, built from
    `deferred_notes` alone, before re-polling from the top."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: closed the leftover nit\n", encoding="utf-8")
    prompts_seen = []

    def _fn_capture(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        prompts_seen.append(prompt)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    # cycle 1: compliance fail (actionable, reports a DEFERRED item)
    # poll 2: terminal, backlog still open -> a backlog-only cycle
    # poll 3: terminal, backlog now empty -> returns
    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap(), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn_capture,
    )
    assert result.passed
    assert result.watcher_calls == 3
    assert len(prompts_seen) == 2  # the actionable cycle + the backlog-only cycle
    assert "CI is failing" not in prompts_seen[1]
    assert "a leftover nit" in prompts_seen[1]
    assert "already passed" in prompts_seen[1]
    assert result.deferred_notes == []
    assert len(result.fix_commits) == 2

    # §3.76: the FIXED:/DEFERRED: shape is now stated once before the
    # content (findings/backlog) and once after, on both the actionable
    # cycle (prompts_seen[0]) and the backlog-only cycle (prompts_seen[1]) --
    # the latter's front notice must still land AFTER
    # `ship_plan._BACKLOG_ONLY_PROMPT_PREFIX`'s own leading sentence, never
    # before it, or `ship_plan.py`'s `prompt.startswith(...)` classification
    # breaks.
    for prompt in prompts_seen:
        front_idx = prompt.index("Before anything else")
        back_idx = prompt.index("After making the fix(es) above")
        assert front_idx < back_idx
    assert prompts_seen[1].index("already passed") < prompts_seen[1].index("Before anything else")


def test_run_gh_review_terminal_with_backlog_and_budget_exhausted_passes_with_deferred_notes(tmp_path, monkeypatch):
    """Budget exhaustion never turns a passing run into a failing one over
    backlog alone -- the items ride into `deferred_notes` unresolved."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    budget = FixBudget(total_used=MAX_TOTAL_FIX_CYCLES - 1)  # gh_review_cap() == 1 -- exhausted after cycle 1
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget,
        poll_interval_seconds=0, run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert result.reason == "ci green, compliance pass, bugbot clean"
    assert result.deferred_notes == ["a leftover nit"]


def test_run_gh_review_backlog_only_cycle_spends_the_review_budget_same_as_any_other(tmp_path, monkeypatch):
    """The backlog-closing cycle spends from the SAME `review`-stage budget
    an ordinary content-fix cycle does -- no separate, unbounded allowance."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: closed it\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap(), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    budget = FixBudget()
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget,
        poll_interval_seconds=0, run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert budget.review_cycles == 2  # the actionable cycle + the backlog-only cycle
    assert budget.total_used == 2
    assert len(result.fix_commits) == 2


def test_run_gh_review_terminal_with_backlog_skips_the_extra_cycle_when_wall_clock_is_short(tmp_path, monkeypatch):
    """The backlog-only cycle is gated on wall-clock remaining, not just
    cycle budget -- a role dispatch is not cheap, and spending one with
    barely any of `max_wait_seconds` left would blow past the caller's
    timeout for a purely non-blocking cleanup that gates nothing."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    # `max_wait_seconds` far smaller than `poll_interval_seconds` guarantees
    # `remaining <= poll_interval_seconds` regardless of the test's own
    # (near-zero) real elapsed time -- the gate must block on that alone.
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=1, poll_interval_seconds=100, run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert result.deferred_notes == ["a leftover nit"]  # backlog untouched, not re-derived
    assert len(result.dispatches) == 1  # only the actionable cycle -- no backlog-only cycle


def test_run_gh_review_a_no_op_dispatch_does_not_spend_budget_or_record_a_phantom_commit(tmp_path, monkeypatch):
    """A dispatch that changes nothing still pushes the current HEAD with
    exit 0 ("Everything up-to-date"), and `git rev-parse` afterward still
    resolves to a real SHA -- the SAME one as before the dispatch.
    `_dispatch_fix_and_push()` must not read that as a landed fix."""
    def _fn_no_change(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "abc1234", ""  # the SAME sha before and after -- nothing new landed
        return 0, "", ""

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    budget = FixBudget()
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget,
        poll_interval_seconds=0, run_role_fn=_fn_no_change,
    )
    assert result.passed
    assert result.fix_commits == []  # no phantom entry for a commit that was never new
    assert budget.total_used == 0  # not charged for zero actual work


def _awaiting(snap, sha, *, matching_polls=0):
    return gh_review._awaiting_verdict_for_push(snap, sha, matching_polls=matching_polls)


def test_awaiting_verdict_answers_false_before_any_push_has_landed():
    """No push yet -- nothing to be premature relative to, so the snapshot
    classifies exactly as it did before this guard existed."""
    assert _awaiting(_snap(head_sha="deadbeefcafe"), "") is False


def test_awaiting_verdict_answers_false_on_an_unresolvable_head_sha():
    """`parse_ci()` yields `head_sha: None` when the commit node is absent.
    Unverifiable is not the same as premature -- never worse than the
    behaviour that predates this guard."""
    assert _awaiting(_snap(head_sha=None), "abc1234") is False


def test_awaiting_verdict_matches_a_short_sha_against_githubs_full_oid():
    """`git rev-parse --short HEAD` yields 7+ chars; GitHub's `oid` is the
    full 40 -- a prefix test, not equality. `ci="failing"` keeps this test
    about SHA matching alone, not the separate settle-window behaviour."""
    assert _awaiting(_snap(head_sha="abc1234def5678", ci="failing"), "abc1234") is False
    assert _awaiting(_snap(head_sha="999999900000", ci="failing"), "abc1234") is True


def test_awaiting_verdict_holds_a_passing_verdict_within_the_settle_window():
    """Matching the SHA is necessary but NOT sufficient. GitHub publishes
    the new head before creating its workflow run, and a `passing` verdict
    from that window is indistinguishable, from the snapshot alone, from a
    genuine SUCCESS -- so a `passing` verdict on our own pushed head is
    held until the settle window is spent. These calls pass no cadence, so
    the window degenerates to `POST_PUSH_SETTLE_POLLS` matching polls."""
    on_head_passing = _snap(head_sha="abc1234def5678", ci="passing")
    assert _awaiting(on_head_passing, "abc1234", matching_polls=0) is True
    assert _awaiting(on_head_passing, "abc1234", matching_polls=1) is True


def test_awaiting_verdict_accepts_a_passing_verdict_once_the_settle_window_is_exhausted():
    """Bounded, not open-ended: once the settle window is spent (here, with
    no cadence, at `POST_PUSH_SETTLE_POLLS` matching polls), a
    still-`passing` verdict is accepted anyway
    -- this is what keeps a repo whose workflow creation is merely slow
    (or one with no CI at all, where `passing` never becomes anything
    else) from being held for the caller's entire remaining budget."""
    on_head_passing = _snap(head_sha="abc1234def5678", ci="passing")
    assert _awaiting(on_head_passing, "abc1234", matching_polls=gh_review.POST_PUSH_SETTLE_POLLS) is False


def test_settle_window_is_measured_in_real_wall_clock_not_poll_count():
    """A poll COUNT cannot express `POST_PUSH_SETTLE_SECONDS`: `n`
    consecutive polls span only `n - 1` sleeps, so any count derived from
    the cadence releases the ambiguous verdict a full interval early. Real
    elapsed seconds is the bound, and the poll count no longer moves it at
    a real cadence."""
    just_short = gh_review.POST_PUSH_SETTLE_SECONDS - 0.001
    assert gh_review._settle_window_exhausted(
        matching_polls=99, settle_elapsed_seconds=just_short, poll_interval_seconds=30,
    ) is False
    assert gh_review._settle_window_exhausted(
        matching_polls=1, settle_elapsed_seconds=gh_review.POST_PUSH_SETTLE_SECONDS,
        poll_interval_seconds=30,
    ) is True


def test_settle_window_holds_the_full_60s_at_the_default_cadence():
    """The exact regression a poll count caused: at 30s, two matching polls
    are only 30 real seconds apart -- half of what GitHub needs -- yet the
    old `ceil(60 / 30) == 2` count accepted them."""
    assert gh_review._settle_window_exhausted(
        matching_polls=gh_review.POST_PUSH_SETTLE_POLLS, settle_elapsed_seconds=30.0,
        poll_interval_seconds=gh_review.POLL_INTERVAL_SECONDS,
    ) is False


def test_settle_window_falls_back_to_the_poll_count_with_no_cadence():
    """A caller that never sleeps (`poll_interval_seconds <= 0` -- tests
    polling a fake watcher back to back) accrues no real time at all, so
    waiting on wall-clock would spin. That mode alone settles on
    `POST_PUSH_SETTLE_POLLS`."""
    assert gh_review._settle_window_exhausted(
        matching_polls=gh_review.POST_PUSH_SETTLE_POLLS - 1, settle_elapsed_seconds=0.0,
        poll_interval_seconds=0,
    ) is False
    assert gh_review._settle_window_exhausted(
        matching_polls=gh_review.POST_PUSH_SETTLE_POLLS, settle_elapsed_seconds=0.0,
        poll_interval_seconds=-5,
    ) is True


def test_awaiting_verdict_settle_window_reads_the_callers_real_elapsed_time():
    """`_awaiting_verdict_for_push()` must decide case 2 on
    `settle_elapsed_seconds`, not on how many polls a fast-polling caller
    managed to fit into the same window."""
    on_head_passing = _snap(head_sha="abc1234def5678", ci="passing")
    assert gh_review._awaiting_verdict_for_push(
        on_head_passing, "abc1234", matching_polls=50,
        settle_elapsed_seconds=gh_review.POST_PUSH_SETTLE_SECONDS - 1, poll_interval_seconds=5,
    ) is True
    assert gh_review._awaiting_verdict_for_push(
        on_head_passing, "abc1234", matching_polls=1,
        settle_elapsed_seconds=gh_review.POST_PUSH_SETTLE_SECONDS, poll_interval_seconds=5,
    ) is False


def test_backlog_cycle_floor_is_one_push_and_verify_round():
    """`_backlog_cycle_floor()` must not silently drift from its terms: the
    branch's dispatch and push, plus the settle window that push pays --
    one round, what it actually spends before it can return. Called with
    no measured settle yet (0.0), it must fall back to exactly the
    baseline guess."""
    assert gh_review._PUSH_AND_VERIFY_ROUND_SECONDS == (
        gh_review._BACKLOG_DISPATCH_AND_PUSH_SECONDS + gh_review.POST_PUSH_SETTLE_SECONDS
    )
    assert gh_review._backlog_cycle_floor(0.0) == gh_review._PUSH_AND_VERIFY_ROUND_SECONDS


def test_backlog_cycle_floor_rises_with_a_slower_than_assumed_settle():
    """The settle half of the floor must reflect what THIS run's settle
    window actually cost once it is known, not the constant guess -- a
    repo whose settle genuinely runs long already proved the next round
    will not be faster, and guessing past that measured number reopens the
    exact underestimate the settle window exists to close."""
    slow_settle = gh_review.POST_PUSH_SETTLE_SECONDS + 120
    assert gh_review._backlog_cycle_floor(slow_settle) == (
        gh_review._BACKLOG_DISPATCH_AND_PUSH_SECONDS + slow_settle
    )
    # A settle FASTER than the guess never lowers the floor below baseline.
    fast_settle = gh_review.POST_PUSH_SETTLE_SECONDS - 30
    assert gh_review._backlog_cycle_floor(fast_settle) == gh_review._PUSH_AND_VERIFY_ROUND_SECONDS


def test_backlog_cycle_floor_rises_with_a_slower_than_assumed_dispatch():
    """The dispatch-and-push half of the floor must reflect what THIS
    run's own `_dispatch_fix_and_push()` call actually cost once it is
    known, not the constant guess -- a fix that touched a lot of files
    already proved the next dispatch will not be faster, and guessing
    past that measured number reopens the exact underestimate this exists
    to close, just on the dispatch side instead of the settle side."""
    slow_dispatch = gh_review._BACKLOG_DISPATCH_AND_PUSH_SECONDS + 300
    assert gh_review._backlog_cycle_floor(0.0, slow_dispatch) == (
        slow_dispatch + gh_review.POST_PUSH_SETTLE_SECONDS
    )
    # A dispatch FASTER than the guess never lowers the floor below baseline.
    fast_dispatch = gh_review._BACKLOG_DISPATCH_AND_PUSH_SECONDS - 60
    assert gh_review._backlog_cycle_floor(0.0, fast_dispatch) == gh_review._PUSH_AND_VERIFY_ROUND_SECONDS


def test_backlog_cycle_floor_still_clears_after_an_ordinary_actionable_cycle():
    """The floor must leave the plan's fifth item reachable on the ONLY
    path that reaches it. A `terminal` poll with backlog is preceded by an
    actionable cycle, which itself costs a full push-and-verify round, so a
    floor the default budget cannot clear after paying that round skips the
    branch every time -- a guard that deletes the behaviour it guards."""
    remaining_after_one_cycle = (
        gh_review.DEFAULT_MAX_WAIT_SECONDS - gh_review._PUSH_AND_VERIFY_ROUND_SECONDS
    )
    assert remaining_after_one_cycle > gh_review._backlog_cycle_floor(0.0)


def test_run_gh_review_backlog_floor_ignores_a_wait_paid_by_no_push_of_this_run(tmp_path, monkeypatch):
    """`_backlog_cycle_floor()`'s `settle_elapsed_seconds` must stay pinned
    to what THIS run's own last push paid, never to how long the loop sat
    waiting on a head this run never pushed (a required-check hold, or any
    other genuinely long CI-pending wait, on the initial head). This PR
    widened `head_first_seen_at` to seed on any observed head change, not
    only a pushed one -- without a decoupled clock feeding the floor, a
    long wait here would silently inflate it and skip the optional
    backlog-only cleanup on a run that never got the chance to measure a
    real push at all."""
    monkeypatch.setattr(watch, "fetch_required_checks", lambda *a, **k: {"changes": 1})
    monkeypatch.setattr(gh_review, "REQUIRED_HOLD_SECONDS", 300)

    floors: list[float] = []
    real_floor = gh_review._backlog_cycle_floor

    def _spy(settle_elapsed_seconds, dispatch_and_push_seconds=0.0):
        floors.append(settle_elapsed_seconds)
        return real_floor(settle_elapsed_seconds, dispatch_and_push_seconds)

    monkeypatch.setattr(gh_review, "_backlog_cycle_floor", _spy)

    # Deliberately not 0.0: `head_first_seen_at` uses falsiness to mean "no
    # head observed yet" (see `test_run_gh_review_required_hold_bound_is_
    # reseeded_on_the_pushed_head`), so a fake clock starting at zero would
    # read its own first seed as unseeded and never accumulate real time.
    clock = {"t": 1000.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    held = _snap_req(head_sha="abc1234def5678")
    satisfied = _snap_req(
        head_sha="abc1234def5678",
        contexts=[{"name": "changes", "required": True, "ok": True, "producer": None}],
    )
    # ~300s of real wall-clock accrues across these polls -- with no push
    # ever landing in this run, the OLD `head_first_seen_at` (only seeded
    # on a head matching a push THIS run made) would have stayed 0.0
    # throughout.
    snapshots = iter([held, held, held, satisfied])
    increments = iter([0.0, 100.0, 100.0, 100.0])

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        clock["t"] += next(increments)
        return next(snapshots)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    assert floors  # the floor WAS computed on the terminal poll
    assert floors[-1] == 0.0


def test_awaiting_verdict_never_holds_an_unambiguous_failing_or_pending_verdict():
    """`failing`/`pending`, whatever produced them, are unambiguous
    evidence CI already ran for this head and are never held here, even on
    the very first matching poll. `apply_required()`'s synthetic `pending`
    for a required check with no record is held by its own bound, not by
    this window."""
    on_head_failing = _snap(head_sha="abc1234def5678", ci="failing")
    on_head_pending = _snap(head_sha="abc1234def5678", ci="pending")
    assert _awaiting(on_head_failing, "abc1234", matching_polls=0) is False
    assert _awaiting(on_head_pending, "abc1234", matching_polls=0) is False


def test_run_gh_review_does_not_accept_a_green_snapshot_that_predates_the_fix_push(tmp_path, monkeypatch):
    """The whole reason these signals are a separate check is that they ran
    against the PR's CURRENT head. For a window after a fix push, GitHub
    still reports the PREVIOUS head -- green for the code the fix already
    replaced. Taking that at face value would return `passed=True` on a
    verdict that never saw the fix."""
    # `_shell_run_landing_commits()` hands out sha1, sha2, ... per rev-parse
    # call; cycle 1 reads sha1 (pre-dispatch) then sha2 (post-push), so the
    # landed sha this run pins against is "sha2".
    snapshots = [
        _snap(compliance="fail", comp_body="fix this", head_sha="sha1aaaa"),  # actionable
        _snap(head_sha="sha1aaaa"),   # all green, but STALE -- predates the push
        _snap(head_sha="sha2bbbb"),   # right head at last, but `passing` -- settle window
        _snap(head_sha="sha2bbbb"),   # settle window exhausted -- accepted
    ]
    it = iter(snapshots)
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    # 4 polls, not 2 -- the stale snapshot AND the still-settling one on the
    # right head were both held, not accepted.
    assert result.watcher_calls == 4
    assert len(result.dispatches) == 1  # neither held poll re-dispatched


def test_run_gh_review_times_out_rather_than_passing_on_a_forever_stale_snapshot(tmp_path, monkeypatch):
    """A push GitHub never observes must time out -- `max_wait_seconds`
    bounds the staleness wait exactly as it bounds any other pending
    state, never hanging and never passing on the pre-fix verdict."""
    def _snapshots():
        yield _snap(compliance="fail", comp_body="fix this", head_sha="sha1aaaa")
        while True:  # green forever, but always on the pre-fix head
            yield _snap(head_sha="sha1aaaa")

    it = _snapshots()
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    # Deterministic clock -- every `monotonic()` call advances 200s, so the
    # 900s budget is provably exhausted regardless of how many times the
    # loop happens to read it.
    clock = {"t": 0.0}

    def _tick():
        clock["t"] += 200.0
        return clock["t"]

    monkeypatch.setattr(gh_review.time, "monotonic", _tick)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    assert "timeout" in result.reason


def test_run_gh_review_does_not_pass_on_vacuous_green_before_the_new_heads_ci_starts(tmp_path, monkeypatch):
    """The false pass this closes: GitHub reports the NEW head, but its
    workflows do not exist yet, so `parse_ci()` reports `passing` with
    nothing behind it -- indistinguishable, from this snapshot alone, from
    a genuine SUCCESS. `classify()` treats CI as the prerequisite signal,
    so trusting that ambiguous pass immediately would drag the PREVIOUS
    head's still-visible compliance/bugbot artefacts through to
    `terminal` -- `passed=True` on a verdict produced before the fix
    existed. The settle window (`POST_PUSH_SETTLE_POLLS`) holds it instead."""
    snapshots = [
        # real CI verdict on the pre-fix head -- compliance is failing
        _snap(compliance="fail", comp_body="fix this", head_sha="sha1aaaa"),
        # right head, `passing`, but still inside the settle window
        _snap(head_sha="sha2bbbb"),
        # settle window exhausted -- accepted
        _snap(head_sha="sha2bbbb"),
    ]
    it = iter(snapshots)
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    # 3 polls, not 2 -- the ambiguous `passing` snapshot on the right head
    # was held for exactly one extra poll before the settle window resolved.
    assert result.watcher_calls == 3
    assert len(result.dispatches) == 1


def test_run_gh_review_does_not_hang_forever_on_a_permanently_passing_head(tmp_path, monkeypatch):
    """A `passing` verdict on our own pushed head that NEVER becomes
    anything else -- a repo with no CI configured at all, or one whose
    workflow creation is simply stuck -- must not be held for the
    caller's entire remaining budget: it resolves once `matching_polls`
    reaches `POST_PUSH_SETTLE_POLLS`, bounded and independent of
    `max_wait_seconds`."""
    def _snapshots():
        yield _snap(compliance="fail", comp_body="fix this", head_sha="sha1aaaa")
        while True:
            yield _snap(head_sha="sha2bbbb")  # passing forever, on the right head

    it = _snapshots()
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    # 1 actionable poll + exactly `POST_PUSH_SETTLE_POLLS` settle polls --
    # resolved on its own bound, not on `max_wait_seconds`.
    assert result.watcher_calls == 1 + gh_review.POST_PUSH_SETTLE_POLLS


def test_run_gh_review_backlog_floor_is_the_branchs_cost_not_one_poll(tmp_path, monkeypatch):
    """`remaining` above one poll interval but below what the branch costs
    must NOT enter it -- the old one-poll floor let a ~30s remainder start
    a multi-minute role dispatch and overshoot the caller's deadline."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    # 100s left: comfortably above `poll_interval_seconds` (30) -- which the
    # old floor would have accepted -- and well below the branch's own cost.
    assert 30 < 100 < gh_review._backlog_cycle_floor(0.0)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=100, poll_interval_seconds=30, run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert result.deferred_notes == ["a leftover nit"]  # rides out unresolved
    assert len(result.dispatches) == 1  # only the actionable cycle


def test_run_gh_review_backlog_cycle_leaves_a_cycle_to_repair_what_it_breaks(tmp_path, monkeypatch):
    """The backlog-only cycle must not spend the LAST cycle. Its push can
    break a head every gating signal had already passed, and the
    `actionable` classification of that broken head would then find no
    cycle left to repair it -- `fix budget exhausted`, `passed=False`,
    caused entirely by optional cleanup the plan calls non-blocking."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    budget = FixBudget(total_used=MAX_TOTAL_FIX_CYCLES - 2)  # gh_review_cap() == 2 -- one cycle left after cycle 1
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget,
        poll_interval_seconds=0, run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert result.reason == "ci green, compliance pass, bugbot clean"
    assert result.deferred_notes == ["a leftover nit"]  # rides out unresolved
    assert len(result.dispatches) == 1  # only the actionable cycle


def test_run_gh_review_backlog_cycle_runs_after_an_ordinary_actionable_cycle(tmp_path, monkeypatch):
    """The path the plan's fifth item actually travels: an actionable cycle
    pays a full push-and-verify round, THEN a `terminal` poll finds the
    backlog still open. On the default `max_wait_seconds` that leaves ~600s
    -- which a two-round floor sits exactly on and rejects, skipping the
    branch every time it could ever run."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: closed the leftover nit\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap(), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    # Deterministic clock: 75s per read puts the `terminal` poll at 300s
    # elapsed -- one push-and-verify round, exactly what the preceding
    # actionable cycle costs in the real world.
    clock = {"t": 0.0}

    def _tick():
        clock["t"] += 75.0
        return clock["t"]

    monkeypatch.setattr(gh_review.time, "monotonic", _tick)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=gh_review.DEFAULT_MAX_WAIT_SECONDS, poll_interval_seconds=0,
        run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert len(result.dispatches) == 2  # the actionable cycle AND the backlog-only cycle
    assert result.deferred_notes == []  # the backlog was actually closed


def test_run_gh_review_backlog_push_site_resets_the_stall_clock(tmp_path, monkeypatch):
    """The backlog-only cycle's OWN push site must reset `last_progress`
    the instant its push lands, mirroring the ordinary actionable cycle's
    push site. Without that reset, a slow-but-successful backlog dispatch
    -- however long it legitimately takes -- reads as `max_wait_seconds`
    of silence to the very next loop iteration's stall check and times out
    a run that just landed a real commit."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: closed it\n", encoding="utf-8")

    clock = {"t": 0.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    def _fn_slow_backlog_dispatch(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if cycle == 2:  # the backlog-only cycle -- slow, but it SUCCEEDS
            clock["t"] += 950.0  # exceeds max_wait_seconds -- proves this is not stall
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap(), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn_slow_backlog_dispatch,
    )
    assert result.passed
    assert "timeout" not in result.reason
    assert len(result.dispatches) == 2  # both cycles ran; the 950s dispatch did not trip the stall clock


def test_run_gh_review_backlog_floor_uses_the_actionable_cycles_own_measured_dispatch(tmp_path, monkeypatch):
    """The backlog-cycle entry check must gate on the STALL clock (reset by
    every landed push), never on cumulative wall-clock since this call
    started. A preceding actionable dispatch that took 500s of real
    wall-clock but LANDED a fix is progress, not stall -- the actionable
    push site resets `last_progress` the instant it lands -- so the
    backlog cycle's entry check must still see a nearly-full stall budget
    afterward and correctly enter it, not read `500s` as `500s eaten out
    of max_wait_seconds` the way a cumulative clock would."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\nFIXED: fixed compliance\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: closed the leftover nit\n", encoding="utf-8")

    clock = {"t": 0.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    def _fn_slow_dispatch(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if cycle == 1:
            clock["t"] += 500.0  # the one, real actionable dispatch this run pays
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap(), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn_slow_dispatch,
    )
    assert result.passed
    assert len(result.dispatches) == 2  # the backlog cycle WAS entered -- stall reset by the landed fix
    assert result.deferred_notes == []  # and closed it


def test_run_gh_review_posts_no_bot_reply_when_the_dispatch_landed_nothing(tmp_path, monkeypatch):
    """`_post_reply()` claims "fixed in <sha>". A dispatch that changed
    nothing leaves `short_sha` empty -- a legitimate outcome -- and posting
    "fixed in " with a blank sha would tell the bot a fix landed when none
    did, permanently, in a comment nothing later retracts."""
    posted = []

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "abc1234", ""  # unchanged before and after -- nothing landed
        if cmd[:3] == ["gh", "api", "-X"]:
            posted.append(cmd[-1])
        return 0, "", ""

    it = iter([
        _snap(compliance="fail", comp_body="fix this", bugbot="found", bug_body="and this"),
        _snap(),
    ])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    assert result.fix_commits == []
    assert posted == []  # neither the compliance nor the bugbot reply went out


def test_run_gh_review_backlog_overrun_still_passes_when_the_dispatch_landed_nothing(tmp_path, monkeypatch):
    """A backlog-only dispatch that makes no change does not supersede the
    certified head -- HEAD never moved, so the earlier `terminal`
    certification is STILL sound even though this no-op dispatch alone
    runs long enough to exhaust `max_wait_seconds`. This is the one case
    `reached_terminal` legitimately survives to the timeout check."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: fixed compliance\nDEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")  # no FIXED -- nothing changed

    clock = {"t": 0.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    def _fn_noop_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if cycle == 2:  # the backlog-only cycle -- its dispatch alone blows the budget
            clock["t"] += 1000.0
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    # cycle 1's rev-parse pair differs (sha1 -> sha2, a real landed commit);
    # cycle 2's pair is identical (sha2 -> sha2) -- a genuine no-op push.
    rev_parse_shas = iter(["sha1", "sha2", "sha2", "sha2"])

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, next(rev_parse_shas), ""
        return 0, "", ""

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn_noop_backlog,
    )
    assert result.passed
    assert "backlog cleanup" in result.reason
    assert result.fix_commits == ["sha2"]  # only cycle 1 landed -- cycle 2 was a true no-op


def test_run_gh_review_repins_last_pushed_sha_when_a_synced_merge_rides_a_noop_dispatch(tmp_path, monkeypatch):
    """The HIGH-severity scenario this fix closes: cycle 1 lands `c1` (a
    real fix), pinning `last_pushed_sha`. Cycle 2's own
    `_sync_with_origin_main()` call (every actionable cycle syncs `base`
    first) leaves a NEW, still-UNPUSHED merge commit `m1` at HEAD before
    the dispatch even runs -- `_dispatch_fix_and_push()`'s own
    `pre_fix_head` capture already reflects `m1`, so a dispatch that then
    adds nothing of its own (`pre_fix_head == post_sha == "m1"`) reads
    `landed_new_commit=False`. The push still genuinely carries `m1` to
    origin. `last_pushed_sha` must move to `m1`, not stay stuck on `c1`
    -- collapsing `post_sha` into `landed_new_commit` (the prior shape)
    meant it stayed on `c1` forever, so every later, fresh snapshot on
    `m1` read as "predates the push" (case 1, no settle-window escape)
    and was held until `max_wait_seconds` timed out a PR that was
    actually done."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: fixed compliance\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("not fixed: nothing left to change here\n", encoding="utf-8")  # cycle 2: a no-op

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    # cycle 1: pre="sha0", post="c1" -- a real landed commit.
    # cycle 2: pre="m1" (HEAD already moved by this cycle's own sync-merge,
    # BEFORE the dispatch ran), post="m1" -- the dispatch itself is a
    # no-op, but the push still carries "m1" -- a sha origin never saw --
    # to origin.
    rev_parse_shas = iter(["sha0", "c1", "m1", "m1"])

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, next(rev_parse_shas), ""
        return 0, "", ""  # git fetch / rev-list --count -- no sync needed in this fake

    it = iter([
        _snap(compliance="fail", comp_body="fix this"),       # poll 1: actionable -- cycle 1 lands "c1"
        _snap(compliance="fail", comp_body="regressed"),      # poll 2: actionable again -- cycle 2's no-op push lands "m1"
        _snap(head_sha="m1" + "z" * 12),                       # poll 3: fresh "m1" head, `passing` -- settle window opens
        _snap(head_sha="m1" + "z" * 12),                       # poll 4: same head again -- settle window closes, accepted
    ])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert result.passed
    assert result.watcher_calls == 4  # "m1" was accepted via the settle window, never held as an "older head"
    assert result.fix_commits == ["c1"]  # only cycle 1's landed commit -- cycle 2's no-op push is not a "fix"


def test_run_gh_review_backlog_overrun_after_a_landed_push_times_out_not_a_stale_pass(tmp_path, monkeypatch):
    """The mirror case: the backlog-only dispatch DOES land a new commit,
    so `reached_terminal` is cleared the instant that push supersedes the
    certified head -- a verdict on the OLD head does not describe code
    nobody has examined yet. `last_progress` also resets at THIS push site
    (the backlog-only cycle's own, not just the ordinary actionable one),
    so landing the fix itself is never mischarged as stall -- but a
    GENUINE stall afterward (CI stuck `pending` on the new head, no
    further progress) must still time out for real once `max_wait_seconds`
    of real stall elapses, never a stale pass."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("FIXED: closed it\n", encoding="utf-8")

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    def _snapshots():
        yield _snap(compliance="fail", comp_body="fix this")  # poll 1: actionable
        yield _snap()                                          # poll 2: terminal -- backlog dispatched + pushed
        while True:
            yield _snap(ci="pending")  # genuine stall afterward -- never resolves

    it = _snapshots()
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())  # every push lands a new commit

    # 50s per `monotonic()` read -- real wall-clock passing on every poll,
    # so the unresolved `pending` stall genuinely accumulates past
    # `max_wait_seconds` instead of being manufactured by one big jump
    # inside a dispatch call (which landing a fix must NOT be charged as).
    clock = {"t": 0.0}

    def _tick():
        clock["t"] += 50.0
        return clock["t"]

    monkeypatch.setattr(gh_review.time, "monotonic", _tick)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    assert "timeout" in result.reason
    assert len(result.fix_commits) == 2  # both pushes still landed -- neither is undone


def test_run_gh_review_a_reverified_non_terminal_poll_clears_the_stale_latch(tmp_path, monkeypatch):
    """`reached_terminal` must not survive a FRESH classification of the
    SAME head coming back non-terminal -- a re-triggered workflow can flip
    an already-certified head's own verdict with no push from this call at
    all. Without the clear, a later, genuinely stuck actionable cycle
    could read back as a stale pass instead of the timeout it actually is."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: fixed compliance\nDEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")  # no FIXED -- no-op
    out3 = tmp_path / "raw3.txt"
    out3.write_text("not fixed: could not reproduce\n", encoding="utf-8")  # no FIXED -- another no-op

    clock = {"t": 0.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    def _fn_regress(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if cycle == 3:  # the SECOND actionable dispatch -- for the regression -- blows the budget
            clock["t"] += 1000.0
        out = {1: out1, 2: out2, 3: out3}[cycle]
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out)

    # cycle 1 lands sha1->sha2 (a real commit); cycle 2 (backlog-only) AND
    # cycle 3 (the regression-fix attempt) are BOTH no-ops (sha2->sha2) --
    # deliberately so, since a landed cycle-3 commit would ALSO clear the
    # latch at the actionable branch's own push site, leaving this test
    # unable to tell that apart from the classification-based clear this
    # test exists to isolate.
    rev_parse_shas = iter(["sha1", "sha2", "sha2", "sha2", "sha2", "sha2"])

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, next(rev_parse_shas), ""
        return 0, "", ""

    snapshots = [
        _snap(compliance="fail", comp_body="fix this"),      # poll 1: actionable
        _snap(),                                              # poll 2: terminal (backlog: a leftover nit)
        _snap(compliance="fail", comp_body="regressed"),      # poll 3: SAME head, re-verified -- now actionable
    ]
    it = iter(snapshots)
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn_regress,
    )
    assert not result.passed
    assert "timeout" in result.reason
    assert "backlog cleanup" not in result.reason
    assert len(result.dispatches) == 3


def test_run_gh_review_a_still_pending_same_head_poll_does_not_clear_the_latch(tmp_path, monkeypatch):
    """`continue` -- CI/bot workflows still pending on the SAME, unmoved
    head -- is not evidence the certified head regressed, only `actionable`
    is. Clearing the latch on `continue` too would fail a run over nothing
    more than re-polling too fast on code already proven good."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: fixed compliance\nDEFERRED: a leftover nit\n", encoding="utf-8")
    out2 = tmp_path / "raw2.txt"
    out2.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")  # no FIXED -- no-op

    clock = {"t": 0.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    def _fn_noop_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1 if cycle == 1 else out2)

    # cycle 1 lands sha1->sha2 (a real commit); cycle 2 (backlog-only) is a
    # no-op (sha2->sha2) -- HEAD stays at sha2 for poll 3's `continue`.
    rev_parse_shas = iter(["sha1", "sha2", "sha2", "sha2"])

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, next(rev_parse_shas), ""
        return 0, "", ""

    snapshots = [
        _snap(compliance="fail", comp_body="fix this"),  # poll 1: actionable
        _snap(),                                          # poll 2: terminal (backlog: a leftover nit)
        _snap(ci="pending"),                              # poll 3: SAME head, still pending -- continue
        _snap(ci="pending"),                              # poll 4: unchanged from poll 3 -- still continue
    ]
    calls = {"n": 0}

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        calls["n"] += 1
        # Poll 3's `ci="pending"` necessarily differs from poll 2's signature
        # (that difference is what makes `classify()` return `continue`
        # instead of re-certifying `terminal`), so it legitimately resets the
        # stall clock same as any other observed change -- see
        # `_progress_signature()`. Poll 4 repeats the SAME state, so it does
        # NOT reset the clock; the budget is blown right as poll 4 is taken,
        # so the NEXT loop iteration's timeout check is what this test
        # actually exercises -- no 5th snapshot is ever fetched.
        if calls["n"] == 4:
            clock["t"] += 1000.0
        return snapshots[calls["n"] - 1]

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn_noop_backlog,
    )
    assert result.passed
    assert "backlog cleanup" in result.reason
    assert result.watcher_calls == 4


def test_run_gh_review_backlog_push_failure_does_not_fail_an_already_green_run(tmp_path, monkeypatch):
    """A push failure on the OPTIONAL backlog-only cycle is not the same
    event as a push failure on a real content fix (which still fails the
    run, unchanged, in the actionable branch below). The poll that
    authorized this cycle already proved every gating signal green, so
    the backlog simply rides out unresolved."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("DEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_backlog(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1)

    push_calls = {"n": 0}
    sha_calls = {"n": 0}

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            push_calls["n"] += 1
            return (0, "", "") if push_calls["n"] == 1 else (1, "", "rejected")
        if cmd[:2] == ["git", "rev-parse"]:
            # A fresh sha per call -- cycle 1's pre/post capture must differ
            # to be read as a landed commit (`_dispatch_fix_and_push()`'s
            # own before/after comparison), same as `_shell_run_landing_commits()`.
            sha_calls["n"] += 1
            return 0, f"sha{sha_calls['n']}", ""
        return 0, "", ""

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn_backlog,
    )
    assert result.passed
    assert "backlog cleanup push failed" in result.reason
    assert "dev agent error" not in result.reason
    assert result.deferred_notes == ["a leftover nit"]  # rides out unresolved


def test_dispatch_fix_and_push_reports_no_account_when_the_dispatch_errored(tmp_path, monkeypatch):
    """`deferred_bullets` must be `None`, not `[]`, when the dispatch never
    produced output at all -- `error_detail` set. `None` is the caller's
    only way to tell "no account" apart from "a genuine account of zero
    backlog", so `run_gh_review()` can skip replacing `deferred_notes`."""
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    def _fn_error(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.ERROR),
                             raw_output_path=Path("/dev/null"), error_detail="turn budget exhausted")

    _, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, push_err = gh_review._dispatch_fix_and_push(
        workdir=tmp_path, pr_title="t", cycle=1, prompt="fix it",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn_error,
    )
    assert fixed_bullets == []
    assert deferred_bullets is None
    assert push_err is None


def test_dispatch_fix_and_push_reports_zero_backlog_when_the_dispatch_says_so(tmp_path, monkeypatch):
    """The symmetric case: a dispatch that DID run and wrote output with no
    `DEFERRED:` lines in it gave a genuine account of zero backlog -- `[]`,
    not `None` -- which DOES replace `deferred_notes`."""
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())
    out = tmp_path / "raw.txt"
    out.write_text("FIXED: closed everything\n", encoding="utf-8")

    def _fn_clean(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out)

    _, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, push_err = gh_review._dispatch_fix_and_push(
        workdir=tmp_path, pr_title="t", cycle=1, prompt="fix it",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn_clean,
    )
    assert fixed_bullets == ["closed everything"]
    assert deferred_bullets == []


def test_dispatch_fix_and_push_names_its_dispatch_under_the_gh_phase(tmp_path, monkeypatch):
    """docs/plans/03-run-log-naming.md's own "the gh phase closes a
    collision that exists today" -- `_dispatch_fix_and_push()`'s fix
    dispatch must carry `phase="gh"`, distinct from the main phase's own
    `backend`/`dev` fix at the same cycle number in the same rundir (the
    exact overwrite the plan introduces this phase to close)."""
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())
    seen_phases = []

    def _fn_capture_phase(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None,
                           files=None, phase="main", **_):
        seen_phases.append(phase)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    gh_review._dispatch_fix_and_push(
        workdir=tmp_path, pr_title="t", cycle=1, prompt="fix it",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn_capture_phase,
    )
    assert seen_phases == ["gh"]


def test_run_gh_review_preserves_deferred_notes_when_a_dispatch_produces_no_account(tmp_path, monkeypatch):
    """`deferred_notes` must only be replaced by a dispatch that actually
    produced an account. An errored dispatch (`error_detail` set, no
    output written) gave no account at all -- reading its absence as "this
    cycle reported zero backlog" would silently wipe an item nothing
    examined this cycle, breaking the "always the fixing dispatch's own
    MOST RECENT `DEFERRED:` account" contract `deferred_notes` documents."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: fixed compliance\nDEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_error_on_cycle_2(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if cycle == 1:
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=out1)
        # cycle 2 -- the dispatch itself failed before writing any output.
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.ERROR),
                             raw_output_path=Path("/dev/null"), error_detail="turn budget exhausted")

    it = iter([
        _snap(compliance="fail", comp_body="fix this"),        # poll 1: actionable -- cycle 1 dispatches
        _snap(compliance="fail", comp_body="still failing"),   # poll 2: actionable -- cycle 2 dispatches (errors)
        _snap(compliance="fail", comp_body="still failing"),   # poll 3: actionable -- budget exhausted here
    ])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    budget = FixBudget(total_used=MAX_TOTAL_FIX_CYCLES - 2)  # gh_review_cap() == 2 -- exhausted right after cycle 2
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=budget,
        poll_interval_seconds=0, run_role_fn=_fn_error_on_cycle_2,
    )
    assert not result.passed
    assert "fix budget exhausted" in result.reason
    assert result.deferred_notes == ["a leftover nit"]  # NOT wiped by cycle 2's account-less dispatch


def _run_recording_shell(tmp_path, monkeypatch, snapshots, *, rev_list_count="0", merge_ok=True, **kw):
    """Same shape as `_run()`, but records every `git` command so tests can
    assert ordering/absence of the sync calls -- `_run()`'s own fake shell
    ignores everything but push/rev-parse."""
    it = iter(snapshots)

    def _fake_snapshot(owner, name, pr, work_dir, gh_timeout=None):
        return next(it)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)

    calls = []
    role_calls = []

    def _fake_shell_run(cmd, workdir, **kw2):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return 0, rev_list_count, ""
        if cmd[:2] == ["git", "merge"] and "--abort" not in cmd:
            return (0, "", "") if merge_ok else (1, "", "CONFLICT")
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "abc1234", ""
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    def _fn_recording(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        role_calls.append(cycle)
        return _fn(workdir=workdir, role=role, title=title, prompt=prompt, model=model,
                   rundir=rundir, cycle=cycle)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=kw.pop("budget", FixBudget()),
        poll_interval_seconds=0, run_role_fn=_fn_recording, **kw,
    )
    return result, calls, role_calls


def test_run_gh_review_syncs_before_dispatching_when_origin_main_moved(tmp_path, monkeypatch):
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap()], rev_list_count="2", merge_ok=True,
    )
    assert result.passed
    merge_idx = next(i for i, c in enumerate(calls) if c[:2] == ["git", "merge"] and "--abort" not in c)
    fetch_idx = next(i for i, c in enumerate(calls) if c[:2] == ["git", "fetch"])
    push_idx = next(i for i, c in enumerate(calls) if c[:2] == ["git", "push"])
    assert fetch_idx < merge_idx < push_idx
    assert role_calls  # run_role_fn was called after the clean merge


def test_run_gh_review_skips_the_merge_when_origin_main_is_unchanged(tmp_path, monkeypatch):
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap()], rev_list_count="0",
    )
    assert result.passed
    assert not any(c[:2] == ["git", "merge"] for c in calls)
    assert role_calls


def test_run_gh_review_a_sync_conflict_blocks_without_dispatching(tmp_path, monkeypatch):
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False,
        sync_conflict=gh_review.SyncConflict.FAIL,
    )
    assert not result.passed
    assert "sync conflict with origin/main" in result.reason
    assert role_calls == []
    assert any(c[:2] == ["git", "merge"] and "--abort" in c for c in calls)


def test_run_gh_review_a_sync_conflict_preserves_an_earlier_cycles_deferred_notes(tmp_path, monkeypatch):
    """`0fcc9d7` established that a standing backlog is never silently
    dropped by an unrelated failure path. A sync conflict discovered on a
    LATER actionable cycle must still report backlog an EARLIER cycle
    already self-reported -- the sync-failure return sits alongside every
    other `GhReviewResult(...)` return in this loop and must carry
    `deferred_notes` the same way they all do, not reset it to `[]` by
    omission."""
    out1 = tmp_path / "raw1.txt"
    out1.write_text("FIXED: fixed compliance\nDEFERRED: a leftover nit\n", encoding="utf-8")

    def _fn_cycle1(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=out1)

    rev_list_calls = {"n": 0}
    sha_calls = {"n": 0}

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "rev-list", "--count"]:
            rev_list_calls["n"] += 1
            # cycle 1's sync check: nothing to merge. cycle 2's: origin/main
            # moved, and the merge below fails -- a genuine conflict.
            return 0, ("0" if rev_list_calls["n"] == 1 else "2"), ""
        if cmd[:2] == ["git", "merge"] and "--abort" not in cmd:
            return 1, "", "CONFLICT"
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            sha_calls["n"] += 1
            return 0, f"sha{sha_calls['n']}", ""
        return 0, "", ""

    it = iter([
        _snap(compliance="fail", comp_body="fix this"),   # poll 1: actionable -- cycle 1 dispatches, lands
        _snap(compliance="fail", comp_body="regressed"),  # poll 2: actionable again -- sync conflict here
    ])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn_cycle1, sync_conflict=gh_review.SyncConflict.FAIL,
    )
    assert not result.passed
    assert "sync conflict" in result.reason
    assert result.deferred_notes == ["a leftover nit"]  # NOT wiped by the unrelated sync-failure return


def test_run_gh_review_a_sync_conflict_spends_no_budget(tmp_path, monkeypatch):
    budget = FixBudget()
    result, _, _ = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False, budget=budget,
        sync_conflict=gh_review.SyncConflict.FAIL,
    )
    assert not result.passed
    assert budget.total_used == 0


def test_run_gh_review_sync_conflict_reason_differs_from_push_failure_and_timeout(tmp_path, monkeypatch):
    conflict_result, _, _ = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False,
        sync_conflict=gh_review.SyncConflict.FAIL,
    )
    push_result = _run(tmp_path, monkeypatch, [_snap(ci="failing")], push_ok=False)
    timeout_result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=0, poll_interval_seconds=0, run_role_fn=_fn,
    )
    reasons = {conflict_result.reason, push_result.reason, timeout_result.reason}
    assert len(reasons) == 3


def _fake_sync_cycle(monkeypatch, status="ok", reason="up to date with base", substantive=False):
    """Stands in for `final_phase.run_sync_cycle()`, recording each call."""
    from reasona import final_phase

    calls = []

    def _fake(**kw):
        calls.append(kw)
        return status, reason, [], True, substantive

    monkeypatch.setattr(final_phase, "run_sync_cycle", _fake)
    return calls


def test_run_gh_review_resolves_a_sync_conflict_and_goes_on_to_the_fix(tmp_path, monkeypatch):
    """run-plan's watch hands a conflict to dev the way every other sync
    point does, instead of failing the unit on it."""
    syncs = _fake_sync_cycle(monkeypatch)
    result, _, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap()], rev_list_count="2", merge_ok=False,
    )
    assert result.passed
    assert len(syncs) == 1
    assert syncs[0]["base"] == "origin/main"
    assert role_calls  # the watch's own fix still ran after the resolution


def test_run_gh_review_a_substantive_resolution_asks_for_review_again(tmp_path, monkeypatch):
    _fake_sync_cycle(monkeypatch, substantive=True)
    result, _, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False,
    )
    assert not result.passed
    assert result.failure is gh_review.Failure.NEEDS_REVIEW
    assert role_calls == []


def test_run_gh_review_an_unresolved_sync_conflict_blocks(tmp_path, monkeypatch):
    _fake_sync_cycle(monkeypatch, status="blocked", reason="sync budget exhausted: merge conflict")
    result, _, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False,
    )
    assert not result.passed
    assert result.failure is gh_review.Failure.BLOCKED
    assert result.reason == "sync budget exhausted: merge conflict"
    assert role_calls == []


def test_run_gh_review_a_stop_before_the_conflict_fix_stops(tmp_path, monkeypatch):
    _fake_sync_cycle(monkeypatch, status="stopped", reason="stop requested -- resume with a plain re-run")
    result, _, _ = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False,
    )
    assert not result.passed
    assert result.failure is gh_review.Failure.STOPPED


def test_run_gh_review_a_clean_merge_never_reaches_the_conflict_resolution(tmp_path, monkeypatch):
    syncs = _fake_sync_cycle(monkeypatch)
    result, _, _ = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap()], rev_list_count="2", merge_ok=True,
    )
    assert result.passed
    assert syncs == []


def test_run_gh_review_does_not_sync_on_a_terminal_poll(tmp_path, monkeypatch):
    """The sync only runs inside the `actionable` branch -- a poll that
    lands straight on `terminal` must never fetch or merge."""
    result, calls, role_calls = _run_recording_shell(tmp_path, monkeypatch, [_snap()], rev_list_count="2")
    assert result.passed
    assert not any(c[:2] == ["git", "fetch"] for c in calls)
    assert not any(c[:2] == ["git", "merge"] for c in calls)
    assert role_calls == []


def test_run_gh_review_does_not_sync_on_a_continue_poll(tmp_path, monkeypatch):
    """A `continue` poll (e.g. CI still pending) must not fetch/merge
    either -- only an `actionable` poll runs the sync step."""
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="pending"), _snap()], rev_list_count="2",
    )
    assert result.passed
    fetch_calls = [c for c in calls if c[:2] == ["git", "fetch"]]
    assert len(fetch_calls) == 0  # second snapshot is terminal, not actionable -- still no sync needed
    assert role_calls == []


def test_run_gh_review_syncs_again_on_a_second_actionable_cycle(tmp_path, monkeypatch):
    """The sync check runs on EVERY actionable cycle, not once per
    `run_gh_review()` call -- a second cycle can hit a base move the first
    cycle's sync did not see yet."""
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap(compliance="fail", comp_body="x"), _snap()],
        rev_list_count="2",
    )
    assert result.passed
    fetch_calls = [c for c in calls if c[:2] == ["git", "fetch"]]
    assert len(fetch_calls) == 2
    assert len(role_calls) == 2


def test_run_gh_review_syncs_against_a_caller_supplied_base(tmp_path, monkeypatch):
    """`--base origin/develop` must sync THIS loop against develop
    too, not silently check `origin/main` regardless of the run's own
    base -- every other base-branch operation in this codebase
    (`final_phase.sync_main()`, `is_up_to_date()`,
    `capture_changed_files()`) already takes the same `base` override."""
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing"), _snap()],
        rev_list_count="2", merge_ok=True, base="origin/develop",
    )
    assert result.passed
    assert any(c[:2] == ["git", "fetch"] and c[2] == "origin" for c in calls)
    assert any(c == ["git", "rev-list", "--count", "HEAD..origin/develop"] for c in calls)
    assert any(c == ["git", "merge", "--no-edit", "-m", "Merge origin/develop", "origin/develop"] for c in calls)
    assert not any("origin/main" in " ".join(c) for c in calls)
    assert role_calls


def test_run_gh_review_a_sync_conflict_against_a_caller_supplied_base_names_it_in_the_reason(tmp_path, monkeypatch):
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")],
        rev_list_count="2", merge_ok=False, base="origin/develop", sync_conflict=gh_review.SyncConflict.FAIL,
    )
    assert not result.passed
    assert result.reason == "dev agent error: sync conflict with origin/develop"
    assert role_calls == []


def test_sync_with_origin_main_defaults_to_origin_main(tmp_path, monkeypatch):
    calls = []

    def _fake_shell_run(cmd, workdir, **kw2):
        calls.append(list(cmd))
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return 0, "0", ""
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)
    assert gh_review._sync_with_origin_main(tmp_path) is None
    assert calls[0] == ["git", "fetch", "origin", "--quiet"]
    assert calls[1] == ["git", "rev-list", "--count", "HEAD..origin/main"]


def test_sync_with_origin_main_titles_the_merge_after_base_not_the_branch(tmp_path):
    """The gh-review loop's own sync merges the same way `sync_main()`
    does: a unit branch's name, which carries the plan's name and unit
    number, stays out of the merge commit's title."""
    from tests.test_final_phase import UNIT_BRANCH, _head_message, _unit_branch_behind_origin

    work = _unit_branch_behind_origin(tmp_path, edited="b.txt")

    assert gh_review._sync_with_origin_main(work) is None
    assert _head_message(work) == "Merge origin/main"
    assert UNIT_BRANCH not in _head_message(work)


def test_stall_budget_comes_from_reasona_yaml_when_no_flag_pinned_one(tmp_path, monkeypatch):
    """`--gh-review-max-wait` was the only way to reach this budget, and a
    flag is fixed for the life of the process. Unpinned, every poll reads
    `run_plan.gh_review_max_wait_s` instead -- `ship-plan`'s only
    operator-facing timeout."""
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "run_plan:\n  gh_review_max_wait_s: 100\n", encoding="utf-8"
    )

    def _snapshots():
        yield _snap(compliance="fail", comp_body="fix this", head_sha="sha1aaaa")
        while True:
            yield _snap(head_sha="sha1aaaa")

    it = _snapshots()
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    clock = {"t": 0.0}

    def _tick():
        clock["t"] += 200.0
        return clock["t"]

    monkeypatch.setattr(gh_review.time, "monotonic", _tick)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    # The configured 100s, not the 1200s default -- one 200s tick exhausts it.
    assert "no progress for 100s" in result.reason


def test_raising_the_stall_budget_mid_watch_rescues_the_run(tmp_path, monkeypatch):
    """The point of reading it per poll rather than once: a watch already
    stalled against a slow CI queue is exactly when an operator raises
    this, and a budget read at entry could only help the NEXT run."""
    (tmp_path / ".reasona").mkdir(parents=True)
    cfg = tmp_path / ".reasona" / "reasona.yml"
    cfg.write_text("run_plan:\n  gh_review_max_wait_s: 100\n", encoding="utf-8")

    # Advanced only where a real watch would burn time -- inside the poll --
    # so each poll's stall is exact rather than a function of how many
    # times the loop happens to read the clock.
    clock = {"t": 0.0}
    monkeypatch.setattr(gh_review.time, "monotonic", lambda: clock["t"])

    polls = {"n": 0}

    def _take(owner, name, pr, work_dir, gh_timeout=None):
        polls["n"] += 1
        if polls["n"] == 1:
            # Raised while the watch is running, before its budget binds.
            cfg.write_text("run_plan:\n  gh_review_max_wait_s: 100000\n", encoding="utf-8")
            return _snap(ci="pending", head_sha="sha1aaaa")
        if polls["n"] == 2:
            # The SAME signature 2000s later: no progress, so the stall
            # clock poll 3 opens on has genuinely run 2000s.
            clock["t"] += 2000.0
            return _snap(ci="pending", head_sha="sha1aaaa")
        return _snap(head_sha="sha1aaaa")

    monkeypatch.setattr(watch, "take_snapshot", _take)
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn,
    )
    # Poll 3 opens on 2000s of stall. Under the raised budget the watch
    # reaches its verdict; under any budget read before the raise -- the
    # configured 100s, or a hardcoded default below 2000 -- it times out.
    assert result.passed
    assert polls["n"] == 3


def test_an_explicit_max_wait_pins_the_watch_against_the_config(tmp_path, monkeypatch):
    """The flag still wins where a caller gave one -- an operator who
    pinned a budget is not overridden by a `reasona.yml` they did not
    edit."""
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "run_plan:\n  gh_review_max_wait_s: 100000\n", encoding="utf-8"
    )

    def _snapshots():
        yield _snap(compliance="fail", comp_body="fix this", head_sha="sha1aaaa")
        while True:
            yield _snap(head_sha="sha1aaaa")

    it = _snapshots()
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())

    clock = {"t": 0.0}

    def _tick():
        clock["t"] += 200.0
        return clock["t"]

    monkeypatch.setattr(gh_review.time, "monotonic", _tick)

    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=900, poll_interval_seconds=0, run_role_fn=_fn,
    )
    assert not result.passed
    assert "no progress for 900s" in result.reason


# --- what a fix leaves uncommitted reaches the push ------------------------

def _run_git(cwd, *args):
    import subprocess

    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _clone_with_origin(tmp_path):
    """A worktree whose `git push origin HEAD` lands in a local bare repo."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    work.mkdir()
    _run_git(tmp_path, "init", "-q", "--bare", str(origin))
    _run_git(work, "init", "-q")
    (work / "a.txt").write_text("v1\n")
    _run_git(work, "add", "-A")
    _run_git(work, "commit", "-qm", "init")
    _run_git(work, "remote", "add", "origin", str(origin))
    _run_git(work, "push", "-q", "origin", "HEAD")
    return work, origin


def _dev(*, commit: bool, leftover: bool):
    """A fix that edits `a.txt` and, with `leftover`, adds `b.txt` it never
    stages -- target-repo plan 56 PR 2's shape."""
    def _fn(*, workdir, role, cycle, **_):
        (workdir / "a.txt").write_text("v2\n")
        if leftover:
            (workdir / "b.txt").write_text("new\n")
        if commit:
            _run_git(workdir, "commit", "-qam", "fix")
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))
    return _fn


def _push_fix(work, tmp_path, monkeypatch, run_role_fn, **kw):
    lines = []
    monkeypatch.setattr(gh_review.console, "report", lambda stage, msg: lines.append(msg))
    gh_review._dispatch_fix_and_push(
        workdir=work, pr_title="t", cycle=1, prompt="p", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=run_role_fn, **kw,
    )
    return lines


def test_a_gh_review_fix_pushes_what_it_left_uncommitted(tmp_path, monkeypatch):
    """A push carries only commits. A fix that committed `a.txt` and left
    `b.txt` in the worktree must still put `b.txt` on the PR's branch."""
    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")

    lines = _push_fix(work, tmp_path, monkeypatch, _dev(commit=True, leftover=True))

    assert "b.txt" in _run_git(origin, "ls-tree", "-r", "--name-only", branch).split()
    assert _run_git(work, "status", "--porcelain") == ""
    assert any("folded 1 uncommitted file(s)" in line for line in lines)


def test_a_gh_review_fix_that_committed_nothing_gets_no_commit_made_for_it(tmp_path, monkeypatch):
    """Only onto a commit the fix made (`ci_gate.fold_uncommitted()`). What
    it left behind is reported rather than dropped without a word."""
    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")
    before = _run_git(origin, "rev-parse", branch)

    lines = _push_fix(work, tmp_path, monkeypatch, _dev(commit=False, leftover=True))

    assert _run_git(origin, "rev-parse", branch) == before
    assert any("2 uncommitted file(s) left out of the push" in line for line in lines)


def test_a_gh_review_fix_that_committed_everything_reports_nothing(tmp_path, monkeypatch):
    work, _ = _clone_with_origin(tmp_path)

    lines = _push_fix(work, tmp_path, monkeypatch, _dev(commit=True, leftover=False))

    assert not any("uncommitted" in line for line in lines)


def test_a_gh_review_fix_that_amends_a_pushed_commit_still_pushes(tmp_path, monkeypatch):
    """project-d pr-20: an amend of a commit already on the PR branch
    made the push non-fast-forward. The fix's tree is recommitted on top
    of where it started, and the push goes through."""
    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")
    before = _run_git(origin, "rev-parse", branch)

    def _amend(*, workdir, role, cycle, **_):
        (workdir / "a.txt").write_text("v2\n")
        _run_git(workdir, "commit", "-qa", "--amend", "-m", "init, reworded")
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    lines = _push_fix(work, tmp_path, monkeypatch, _amend)

    assert _run_git(origin, "rev-parse", f"{branch}^") == before
    assert _run_git(origin, "show", f"{branch}:a.txt") == "v2"
    assert any("rewrote history" in line for line in lines)


def test_a_fix_role_that_commits_its_own_work_gets_nothing_folded(tmp_path, monkeypatch):
    """ship-plan's doc adapter commits exactly the ship-set and checks that
    commit carries nothing else. A fold after that check would amend a
    commit the check already passed."""
    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")

    lines = _push_fix(
        work, tmp_path, monkeypatch, _dev(commit=True, leftover=True), fix_commit=gh_review.FixCommit.ROLE,
    )

    assert "b.txt" not in _run_git(origin, "ls-tree", "-r", "--name-only", branch).split()
    assert not any("uncommitted" in line for line in lines)


# --- a fix stays inside what the PR already is ------------------------------

def _dev_touching(*paths: str):
    """A fix that commits an edit to each of `paths`."""
    def _fn(*, workdir, role, cycle, **_):
        for p in paths:
            target = workdir / p
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fix\n")
        _run_git(workdir, "add", "-A")
        _run_git(workdir, "commit", "-qm", "fix")
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))
    return _fn


#: A PR that changes `a.txt`, for a unit that declared `src/`.
_SCOPE = gh_review.FixScope(changed=frozenset({"a.txt"}), declared=("src/",))


def test_a_gh_review_fix_outside_the_pr_is_kept_but_not_pushed(tmp_path, monkeypatch):
    """target-repo plan 57: a fix for a failing `labeler` check
    rewrote `.github/workflows/labeler.yaml` -- a file the PR never changed
    and its unit never declared -- and reached the PR as the unit's own
    work. Such a fix is pinned under `refs/discarded/` and reset away."""
    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")
    before = _run_git(origin, "rev-parse", branch)

    with pytest.raises(gh_review.FixOutOfScope) as caught:
        _push_fix(
            work, tmp_path, monkeypatch, _dev_touching("a.txt", ".github/workflows/labeler.yaml"), scope=_SCOPE,
        )

    assert caught.value.paths == [".github/workflows/labeler.yaml"]
    assert _run_git(origin, "rev-parse", branch) == before
    assert _run_git(work, "rev-parse", "HEAD") == before
    kept = _run_git(work, "show", "--name-only", "--format=", f"{gh_review.ci_gate.DISCARDED_REF_PREFIX}/{caught.value.kept}")
    assert ".github/workflows/labeler.yaml" in kept.split()


def test_a_gh_review_fix_inside_the_pr_or_its_declared_files_is_pushed(tmp_path, monkeypatch):
    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")

    _push_fix(work, tmp_path, monkeypatch, _dev_touching("a.txt", "src/new.rs"), scope=_SCOPE)

    assert "src/new.rs" in _run_git(origin, "ls-tree", "-r", "--name-only", branch).split()


def test_a_gh_review_fix_may_widen_its_own_manifest_and_the_widening_is_recorded(tmp_path, monkeypatch):
    """62-dev, project-e plan 62 PR 13 (2026-09-24): the PR's own extended test
    exposed a race in a file the unit never declared. Every fix was
    discarded, since the scope was the run's startup manifest. A file the
    fix adds to this unit's CURRENT `files:` is pushed, and recorded for
    `final_audit` to judge -- the plan 57 case is caught there instead."""
    from reasona import ledger

    work, origin = _clone_with_origin(tmp_path)
    branch = _run_git(work, "rev-parse", "--abbrev-ref", "HEAD")
    scope = gh_review.FixScope(
        changed=frozenset({"a.txt"}), declared=("src/",), live=lambda: ("src/", "lib/sink.rs"),
    )

    _push_fix(work, tmp_path, monkeypatch, _dev_touching("a.txt", "lib/sink.rs"), scope=scope,
              plan_name="plan", stage_name="pr-13", log_workdir=tmp_path)

    assert "lib/sink.rs" in _run_git(origin, "ls-tree", "-r", "--name-only", branch).split()
    recorded = ledger.read_widened_files(tmp_path, "plan", "pr-13")
    assert [r["path"] for r in recorded] == ["lib/sink.rs"]
    assert recorded[0]["commit"]


def test_a_widening_fix_still_cannot_touch_a_file_it_did_not_declare(tmp_path, monkeypatch):
    work, _ = _clone_with_origin(tmp_path)
    scope = gh_review.FixScope(
        changed=frozenset({"a.txt"}), declared=("src/",), live=lambda: ("src/", "lib/sink.rs"),
    )
    with pytest.raises(gh_review.FixOutOfScope) as caught:
        _push_fix(work, tmp_path, monkeypatch,
                  _dev_touching("lib/sink.rs", ".github/workflows/labeler.yaml"), scope=scope)
    assert caught.value.paths == [".github/workflows/labeler.yaml"]


def test_a_widenable_scope_tells_dev_how_to_widen(tmp_path, monkeypatch):
    work, _ = _clone_with_origin(tmp_path)
    prompts: list[str] = []

    def _dev(*, workdir, role, cycle, prompt, **_):
        prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    scope = gh_review.FixScope(changed=frozenset({"a.txt"}), declared=(), live=lambda: ())
    _push_fix(work, tmp_path, monkeypatch, _dev, scope=scope)
    _push_fix(work, tmp_path, monkeypatch, _dev, scope=_SCOPE)
    assert "files:" in prompts[0] and "audit" in prompts[0]
    assert "files:" not in prompts[1]


def _dispatch_out_of_scope_on(call: int, scopes: list):
    """A `_dispatch_fix_and_push()` whose `call`-th dispatch strays outside
    the PR; the others land a commit and leave one backlog note."""
    calls = {"n": 0}

    def _fake(**kw):
        calls["n"] += 1
        scopes.append(kw.get("scope"))
        result = RoleRunResult(role="backend", cycle=kw["cycle"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        if calls["n"] == call:
            raise gh_review.FixOutOfScope([".github/workflows/labeler.yaml"], "abc123", result)
        return result, [], ["a leftover nit"], f"sha{calls['n']}", True, None

    return _fake


def _review_with(tmp_path, monkeypatch, snapshots, dispatch, **kw):
    it = iter(snapshots)
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir, gh_timeout=None: next(it))
    monkeypatch.setattr(gh_review._shell, "run", _shell_run_landing_commits())
    monkeypatch.setattr(gh_review, "_dispatch_fix_and_push", dispatch)
    return gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        poll_interval_seconds=0, run_role_fn=_fn, **kw,
    )


def test_a_content_fix_outside_the_pr_fails_the_watch(tmp_path, monkeypatch):
    scopes: list = []
    result = _review_with(
        tmp_path, monkeypatch, [_snap(compliance="fail", comp_body="fix this")],
        _dispatch_out_of_scope_on(1, scopes), declared_files=["src/"],
    )
    assert not result.passed
    assert "outside this PR" in result.reason and "labeler.yaml" in result.reason
    assert len(result.dispatches) == 1
    assert scopes[0].declared == ("src/",)


def test_a_backlog_cleanup_outside_the_pr_is_dropped_and_the_watch_passes(tmp_path, monkeypatch):
    """The backlog cycle runs only once every gate is green -- its fix is
    optional, so straying outside the PR costs the cleanup, not the run."""
    scopes: list = []
    result = _review_with(
        tmp_path, monkeypatch, [_snap(compliance="fail", comp_body="fix this"), _snap()],
        _dispatch_out_of_scope_on(2, scopes), declared_files=["src/"],
    )
    assert result.passed
    assert "backlog cleanup dropped" in result.reason
    assert result.deferred_notes == ["a leftover nit"]


def test_a_watch_given_no_declared_files_checks_no_scope(tmp_path, monkeypatch):
    """ship-plan's fix role checks its own commit; it passes no files."""
    scopes: list = []
    _review_with(tmp_path, monkeypatch, [_snap(compliance="fail", comp_body="fix this")],
                 _dispatch_out_of_scope_on(1, scopes))
    assert scopes == [None]


# --- review_pending: a merge that only a human review can clear ----------------


def _gh_answer(monkeypatch, code, out):
    calls = []

    def _run(cmd, workdir, **k):
        calls.append(cmd)
        return code, out, ""

    monkeypatch.setattr(gh_review._shell, "run", _run)
    return calls


def test_review_pending_returns_the_decision_that_blocks(monkeypatch):
    for decision in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"):
        calls = _gh_answer(monkeypatch, 0, f'{{"reviewDecision": "{decision}"}}')
        assert gh_review.review_pending(Path("."), pr_num=4) == decision
        assert calls[0][:4] == ["gh", "pr", "view", "4"]


def test_an_approved_or_unruled_pr_is_not_pending(monkeypatch):
    _gh_answer(monkeypatch, 0, '{"reviewDecision": "APPROVED"}')
    assert gh_review.review_pending(Path("."), pr_num=4) is None
    # No review rule applies to the base branch: GitHub answers with an
    # empty decision, which is not something a human has to clear.
    _gh_answer(monkeypatch, 0, '{"reviewDecision": ""}')
    assert gh_review.review_pending(Path("."), pr_num=4) is None


def test_an_unreadable_answer_keeps_todays_retry(monkeypatch):
    _gh_answer(monkeypatch, 1, "")
    assert gh_review.review_pending(Path("."), pr_num=4) is None
    _gh_answer(monkeypatch, 0, "not json")
    assert gh_review.review_pending(Path("."), pr_num=4) is None
    _gh_answer(monkeypatch, 0, "{}")
    assert gh_review.review_pending(Path("."), pr_num=4) is None


# --- post_comment: the comment helper PR 3 (`plan_contract`) reuses ----------


def test_post_comment_without_a_marker_posts_blind(monkeypatch):
    """`_post_reply()`'s own contract -- no marker, no listing call, always
    posts."""
    calls = []
    monkeypatch.setattr(gh_review._shell, "run", lambda cmd, workdir, **k: calls.append(cmd) or (0, "", ""))

    gh_review.post_comment(Path("."), owner_repo=("o", "r"), pr_num=9, body="hello")

    assert len(calls) == 1
    assert calls[0][:3] == ["gh", "api", "-X"]
    assert "body=hello" in calls[0]


def test_post_comment_with_a_marker_already_present_posts_nothing(monkeypatch):
    calls = []

    def _run(cmd, workdir, **k):
        calls.append(cmd)
        if "-X" in cmd:
            raise AssertionError("must not post a second time")
        return 0, "existing comment\n<!-- marker-x -->\nmore text", ""

    monkeypatch.setattr(gh_review._shell, "run", _run)

    gh_review.post_comment(
        Path("."), owner_repo=("o", "r"), pr_num=9, body="<!-- marker-x -->\nbody", marker="<!-- marker-x -->",
    )

    assert len(calls) == 1  # only the listing call -- the post never ran


def test_post_comment_with_a_marker_absent_posts_once(monkeypatch):
    calls = []

    def _run(cmd, workdir, **k):
        calls.append(cmd)
        if "-X" in cmd:
            return 0, "", ""
        return 0, "no marker here", ""

    monkeypatch.setattr(gh_review._shell, "run", _run)

    gh_review.post_comment(
        Path("."), owner_repo=("o", "r"), pr_num=9, body="<!-- marker-y -->\nbody", marker="<!-- marker-y -->",
    )

    assert len(calls) == 2  # list, then post
    assert "-X" in calls[1]


def test_post_comment_with_a_marker_skips_the_post_when_listing_fails(monkeypatch):
    """A transient `gh api` failure while listing existing comments must not
    fall through to posting blind -- that would add a second once-per-head
    comment on the very next re-run, once the listing succeeds and still
    finds no marker for a comment that was, in fact, already posted."""
    calls = []

    def _run(cmd, workdir, **k):
        calls.append(cmd)
        if "-X" in cmd:
            raise AssertionError("must not post when the listing failed")
        return 1, "", "gh: rate limited"

    monkeypatch.setattr(gh_review._shell, "run", _run)

    gh_review.post_comment(
        Path("."), owner_repo=("o", "r"), pr_num=9, body="<!-- marker-z -->\nbody", marker="<!-- marker-z -->",
    )

    assert len(calls) == 1  # only the listing call -- the post never ran


def test_post_reply_still_posts_blind_through_post_comment(monkeypatch):
    """`_post_reply()` calls `post_comment()` with no marker, so its own
    fix replies -- keyed by review anchor and short sha -- gain no marker
    line and are never suppressed by a prior comment."""
    calls = []
    monkeypatch.setattr(gh_review._shell, "run", lambda cmd, workdir, **k: calls.append(cmd) or (0, "", ""))

    gh_review._post_reply(
        Path("."), owner_repo=("o", "r"), pr_num=9, label="Compliance Review",
        anchor="issuecomment-1", short_sha="abc123",
    )

    assert len(calls) == 1
    assert "fixed in abc123" in calls[0][-1]
