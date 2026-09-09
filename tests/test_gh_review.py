from pathlib import Path

import pytest

from reasona import gh_review, gh_review_watch as watch
from reasona.cycle_gate import GH_REVIEW_MAX_CYCLE, FixBudget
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
        return 0, "", ""  # gh run list/view, gh api reply posts etc.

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
    cfg_file = cfg / "reasona.yaml"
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
    `.reasona/reasona.yaml` is only a synced COPY (`worktree.
    _sync_reasona_config()`), not the source of truth. A `gh_review_max_
    cycle` override that lives ONLY in `repo_workdir` must still be
    honored -- proves the fix for the gap this module used to have (no
    `repo_workdir` parameter at all -- ARCHITECTURE.md §3.46)."""
    unit_worktree = tmp_path / "worktree"
    unit_worktree.mkdir()
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yaml").write_text("run_plan:\n  gh_review_max_cycle: 1\n")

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

    budget = FixBudget(total_used=15)  # gh_review_cap() == 1 -- exhausted after cycle 1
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


def test_awaiting_verdict_never_holds_an_unambiguous_failing_or_pending_verdict():
    """`failing`/`pending` cannot come from the no-workflow-yet shape --
    no rollup ever produces either -- so they are unambiguous evidence CI
    already ran for this head and are never held, even on the very first
    matching poll."""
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

    budget = FixBudget(total_used=14)  # gh_review_cap() == 2 -- one cycle left after cycle 1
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

    budget = FixBudget(total_used=14)  # gh_review_cap() == 2 -- exhausted right after cycle 2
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
        poll_interval_seconds=0, run_role_fn=_fn_cycle1,
    )
    assert not result.passed
    assert "sync conflict" in result.reason
    assert result.deferred_notes == ["a leftover nit"]  # NOT wiped by the unrelated sync-failure return


def test_run_gh_review_a_sync_conflict_spends_no_budget(tmp_path, monkeypatch):
    budget = FixBudget()
    result, _, _ = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False, budget=budget,
    )
    assert not result.passed
    assert budget.total_used == 0


def test_run_gh_review_sync_conflict_reason_differs_from_push_failure_and_timeout(tmp_path, monkeypatch):
    conflict_result, _, _ = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")], rev_list_count="2", merge_ok=False,
    )
    push_result = _run(tmp_path, monkeypatch, [_snap(ci="failing")], push_ok=False)
    timeout_result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(),
        max_wait_seconds=0, poll_interval_seconds=0, run_role_fn=_fn,
    )
    reasons = {conflict_result.reason, push_result.reason, timeout_result.reason}
    assert len(reasons) == 3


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
    """`--base origin/develop --ship` must sync THIS loop against develop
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
    assert any(c == ["git", "merge", "--no-edit", "origin/develop"] for c in calls)
    assert not any("origin/main" in " ".join(c) for c in calls)
    assert role_calls


def test_run_gh_review_a_sync_conflict_against_a_caller_supplied_base_names_it_in_the_reason(tmp_path, monkeypatch):
    result, calls, role_calls = _run_recording_shell(
        tmp_path, monkeypatch, [_snap(ci="failing")],
        rev_list_count="2", merge_ok=False, base="origin/develop",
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


def test_stall_budget_comes_from_reasona_yaml_when_no_flag_pinned_one(tmp_path, monkeypatch):
    """`--gh-review-max-wait` was the only way to reach this budget, and a
    flag is fixed for the life of the process. Unpinned, every poll reads
    `run_plan.gh_review_max_wait_s` instead -- `ship-plan`'s only
    operator-facing timeout."""
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yaml").write_text(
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
    cfg = tmp_path / ".reasona" / "reasona.yaml"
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
    pinned a budget is not overridden by a `reasona.yaml` they did not
    edit."""
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yaml").write_text(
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
