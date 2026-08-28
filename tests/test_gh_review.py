from pathlib import Path

from reasona import gh_review, gh_review_watch as watch
from reasona.cycle_gate import GH_REVIEW_MAX_CYCLE, FixBudget
from reasona.finding_adapter import ReviewResult, RoleStatus
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult

_RESOLVED = {"dev": ResolvedModel("dev", "sonnet", "claude", "high", "d")}


def _snap(ci="passing", compliance="pass", bugbot="clean", comp_body="", bug_body=""):
    return {
        "ci": {"state": ci, "failing_checks": ["lint"] if ci == "failing" else []},
        "compliance": {"state": compliance, "body": comp_body, "comment_id": 1},
        "bugbot": {"state": bugbot, "body": bug_body, "review_id": 2},
    }


def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
    return RoleRunResult(role=role, cycle=cycle,
                         review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                         raw_output_path=Path("/dev/null"))


def _run(tmp_path, monkeypatch, snapshots, *, push_ok=True, budget=None, **kw):
    """`snapshots` is an iterable of pre-built snapshot dicts, consumed one
    per `take_snapshot()` call -- the caller controls exactly what each
    poll sees, so the loop's own control flow is what's under test."""
    it = iter(snapshots)

    def _fake_snapshot(owner, name, pr, work_dir):
        try:
            return next(it)
        except StopIteration:
            raise AssertionError("watcher called more times than snapshots provided")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    monkeypatch.setattr(watch, "classify", watch.classify)  # real classifier, fake data

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return (0, "", "") if push_ok else (1, "", "rejected")
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "abc1234", ""
        return 0, "", ""  # gh api reply posts etc.

    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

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


def test_owner_repo_from_pr_url_parses_the_standard_shape():
    assert gh_review.owner_repo_from_pr_url("https://github.com/o/r/pull/7") == ("o", "r")


def test_owner_repo_from_pr_url_returns_none_on_a_malformed_url():
    assert gh_review.owner_repo_from_pr_url("not a url") is None


def test_run_gh_review_passes_immediately_when_terminal(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, [_snap()])
    assert result.passed
    assert result.watcher_calls == 1
    assert result.fix_commits == []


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


def test_run_gh_review_detects_configured_gates_from_the_workdirs_own_workflows(tmp_path, monkeypatch):
    """No `configured_gates` override -- `run_gh_review()` reads
    `.github/workflows/` under `workdir` itself, matching a real unit's
    own worktree checkout."""
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "bugbot.yml").write_text("name: Claude BugBot Analysis\non: pull_request\n")
    # No compliance-review workflow present -- compliance stays unconfigured.
    result = _run(tmp_path, monkeypatch, [_snap(compliance="missing")])
    assert result.passed


def test_run_gh_review_reports_a_bad_pr_url_without_polling(tmp_path, monkeypatch):
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="not-a-url", pr_num=1, pr_title="t", resolved=_RESOLVED,
        rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn,
    )
    assert not result.passed
    assert "owner/repo" in result.reason


def test_run_gh_review_dispatches_a_fix_on_ci_failure_then_passes(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, [_snap(ci="failing"), _snap()])
    assert result.passed
    assert result.watcher_calls == 2
    assert len(result.fix_commits) == 1
    assert result.dispatches[0].role == "backend"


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

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "abc1234", ""
        if cmd[:3] == ["gh", "api", "-X"]:
            posted.append(cmd[-1])
        return 0, "", ""

    it = iter([_snap(compliance="fail", comp_body="fix this"), _snap()])
    monkeypatch.setattr(watch, "take_snapshot", lambda owner, name, pr, work_dir: next(it))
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


def test_run_gh_review_pr_not_open_blocks_immediately(tmp_path, monkeypatch):
    def _fake_snapshot(owner, name, pr, work_dir):
        raise watch.FetchError("pr not open: MERGED")

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)
    result = gh_review.run_gh_review(
        workdir=tmp_path, pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved=_RESOLVED, rundir=tmp_path / "r", budget=FixBudget(), run_role_fn=_fn,
    )
    assert not result.passed and "pr not open" in result.reason


def test_run_gh_review_a_transient_fetch_error_is_retried_not_terminal(tmp_path, monkeypatch):
    calls = {"n": 0}

    def _fake_snapshot(owner, name, pr, work_dir):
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
    def _fake_snapshot(owner, name, pr, work_dir):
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

    def _fake_snapshot(owner, name, pr, work_dir):
        return next(snapshots)

    monkeypatch.setattr(watch, "take_snapshot", _fake_snapshot)

    def _fake_shell_run(cmd, workdir, **kw2):
        if cmd[:2] == ["git", "push"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "abc1234", ""
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", _fake_shell_run)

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


def _run_recording_shell(tmp_path, monkeypatch, snapshots, *, rev_list_count="0", merge_ok=True, **kw):
    """Same shape as `_run()`, but records every `git` command so tests can
    assert ordering/absence of the sync calls -- `_run()`'s own fake shell
    ignores everything but push/rev-parse."""
    it = iter(snapshots)

    def _fake_snapshot(owner, name, pr, work_dir):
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
