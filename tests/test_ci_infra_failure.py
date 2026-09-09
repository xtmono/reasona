"""Issue #79: a CI job that crashed on GitHub's own infrastructure must not
reach a dev agent as "CI is failing, apply the smallest targeted fix"."""

from pathlib import Path

import pytest

from reasona import cycles_log, gh_review, gh_review_watch as watch


OCTOKIT_CRASH = """
2026-09-02T11:04:18.1Z ##[group]Run bugbot
2026-09-02T11:04:41.9Z HttpError: Server Error, status: 502
2026-09-02T11:04:41.9Z     at /home/runner/work/_actions/bugbot/dist/index.js:9182:21
2026-09-02T11:04:41.9Z     at processTicksAndRejections (node:internal/process/task_queues:95:5)
2026-09-02T11:04:41.9Z ##[error]Server Error
"""

REAL_TEST_FAILURE = """
2026-09-02T11:04:18.1Z ##[group]Run cargo test
2026-09-02T11:04:41.9Z ---- envelope::tests::rejects_short_text stdout ----
2026-09-02T11:04:41.9Z thread 'main' panicked at crates/target-scan/src/envelope.rs:212
2026-09-02T11:04:41.9Z assertion `left == right` failed
2026-09-02T11:04:41.9Z ##[error]Process completed with exit code 101.
"""

#: Distinct from `None`, which `_watch_with_unresolved_ci()`'s `required`
#: and `required_gh` params must accept as a real, injected value -- a
#: default of `None` itself would make "not injected" and "answered None"
#: indistinguishable.
_UNSET = object()


# --- classify_ci_failure(): conclusion first, log only when it has to -----------


@pytest.mark.parametrize("conclusion", ["STARTUP_FAILURE", "CANCELLED"])
def test_a_conclusion_that_means_the_job_never_judged_the_code_is_infra(conclusion):
    """The log is not even read for these. A job that failed to start, or
    was cancelled, reported nothing ABOUT the code -- there is no verdict
    in it to hand a dev agent, whatever its output happens to say."""
    assert watch.classify_ci_failure(conclusion, REAL_TEST_FAILURE) == watch.CiFailure.INFRA


def test_a_crash_talking_to_github_is_infra():
    assert watch.classify_ci_failure("FAILURE", OCTOKIT_CRASH) == watch.CiFailure.INFRA


def test_a_test_that_actually_failed_is_code():
    assert watch.classify_ci_failure("FAILURE", REAL_TEST_FAILURE) == watch.CiFailure.CODE


def test_an_unreadable_log_is_treated_as_code_not_infra():
    """The safe default is the expensive one. Calling an unknown failure
    `INFRA` would rerun it forever and never tell anyone; calling it
    `CODE` costs one fix cycle and surfaces immediately."""
    for log in ("", "   ", "no such run"):
        assert watch.classify_ci_failure("FAILURE", log) == watch.CiFailure.CODE


def test_a_suite_whose_own_output_mentions_a_502_is_still_code():
    """A test named for HTTP 502 handling, or an assertion printing a 502
    response, is the code being judged -- not the judge crashing."""
    log = REAL_TEST_FAILURE + "\n---- http::tests::retries_on_502 stdout ----\nexpected 502, got 200\n"
    assert watch.classify_ci_failure("FAILURE", log) == watch.CiFailure.CODE


def test_timed_out_is_code_because_a_slow_suite_is_a_real_finding():
    """TIMED_OUT was in the old CI_FAIL_CONCLUSIONS set with the rest. It
    stays a code failure: a suite that outgrew its limit is exactly the
    kind of thing a fix cycle should see."""
    assert watch.classify_ci_failure("TIMED_OUT", "") == watch.CiFailure.CODE


# --- the watch loop reruns instead of dispatching --------------------------------


class _Gh:
    """Scripted `gh` double: records argv, answers `run list`/`run view`/
    `run rerun` from the script it was built with."""

    def __init__(self, *, run_id="9001", log=OCTOKIT_CRASH):
        self.calls = []
        self.run_id = run_id
        self.log = log

    def __call__(self, cmd, workdir, *, timeout=300, retries=0):
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "run", "list"]:
            return 0, f"{self.run_id}\n", ""
        if cmd[:3] == ["gh", "run", "view"] and "--log-failed" in cmd:
            return 0, self.log, ""
        if cmd[:3] == ["gh", "run", "rerun"]:
            return 0, "", ""
        return 0, "", ""

    def argv(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


def test_an_infra_failure_is_rerun_and_never_becomes_a_fix_prompt(monkeypatch, tmp_path):
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "bugbot", "conclusion": "FAILURE"}], base="origin/main",
    )

    assert plan.rerun == ["bugbot"]
    assert plan.fix_prompt is None
    assert gh.argv("gh", "run", "rerun"), "the failed job was never re-dispatched"
    assert ["gh", "run", "rerun", "9001", "--failed"] in gh.calls


def test_a_code_failure_still_becomes_a_fix_prompt(monkeypatch, tmp_path):
    gh = _Gh(log=REAL_TEST_FAILURE)
    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "unit-tests", "conclusion": "FAILURE"}], base="origin/main",
    )

    assert plan.rerun == []
    assert plan.fix_prompt is not None
    assert "panicked" in plan.fix_prompt
    assert not gh.argv("gh", "run", "rerun"), "a real failure must not be rerun away"


def test_a_mixed_cycle_reruns_one_and_dispatches_the_other(monkeypatch, tmp_path):
    """Both happening at once is the case a per-check decision exists for:
    the crashed job gets rerun, and the genuinely failing one still
    reaches the dev agent in the same cycle."""
    def gh(cmd, workdir, *, timeout=300, retries=0):
        if cmd[:3] == ["gh", "run", "list"]:
            return 0, ("9001\n" if "bugbot" in " ".join(cmd) else "9002\n"), ""
        if cmd[:3] == ["gh", "run", "view"]:
            return 0, (OCTOKIT_CRASH if cmd[3] == "9001" else REAL_TEST_FAILURE), ""
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")

    plan = gh_review.plan_ci_response(
        tmp_path,
        [{"name": "bugbot", "conclusion": "FAILURE"},
         {"name": "unit-tests", "conclusion": "FAILURE"}],
        base="origin/main",
    )

    assert plan.rerun == ["bugbot"]
    assert plan.fix_prompt is not None
    assert "unit-tests" in plan.fix_prompt
    assert "bugbot" not in plan.fix_prompt, "the crashed job's log must not reach the dev agent"


def test_a_check_that_keeps_crashing_is_handed_over_rather_than_rerun_forever(monkeypatch, tmp_path):
    """Unbounded reruns spend the stall budget silently and tell nobody.
    Past the cap the check stops being rerun -- and it still does not
    become a fix prompt, because it is still not a code defect."""
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")

    checks = [{"name": "bugbot", "conclusion": "FAILURE"}]
    seen = {}
    for _ in range(gh_review.MAX_GH_RERUNS):
        plan = gh_review.plan_ci_response(tmp_path, checks, base="origin/main", rerun_counts=seen)
        assert plan.rerun == ["bugbot"]

    plan = gh_review.plan_ci_response(tmp_path, checks, base="origin/main", rerun_counts=seen)
    assert plan.rerun == []
    assert plan.fix_prompt is None
    assert plan.unresolved == ["bugbot"]


def test_the_rerun_count_is_kept_per_check(monkeypatch, tmp_path):
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")
    seen = {}
    gh_review.plan_ci_response(tmp_path, [{"name": "a", "conclusion": "FAILURE"}], base="origin/main", rerun_counts=seen)
    gh_review.plan_ci_response(tmp_path, [{"name": "b", "conclusion": "FAILURE"}], base="origin/main", rerun_counts=seen)
    assert seen == {"a": 1, "b": 1}


def test_a_check_with_no_resolvable_run_id_falls_through_to_a_fix_prompt(monkeypatch, tmp_path):
    """Without a run id there is nothing to rerun and no log to classify.
    That is the unknown case, and the unknown case is CODE."""
    def gh(cmd, workdir, *, timeout=300, retries=0):
        return (0, "", "") if cmd[:3] == ["gh", "run", "list"] else (1, "", "no run")
    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "mystery", "conclusion": "FAILURE"}], base="origin/main",
    )
    assert plan.rerun == []
    assert plan.fix_prompt is not None
    assert "could not resolve a run id" in plan.fix_prompt


# --- parse_ci keeps the conclusion so the decision can be made at all -----------


def test_a_snapshot_without_failing_details_still_gets_its_fix_cycle():
    """A stored snapshot, or a double built before `parse_ci()` grew the
    field, carries only bare `failing_checks`. Reading the new field alone
    would turn a failing CI into a SILENT SKIP -- worse than the
    misdiagnosis this whole change is about."""
    ci = {"state": "failing", "failing_checks": ["lint", "unit-tests"]}
    assert gh_review._failing_details(ci) == [
        {"name": "lint", "conclusion": ""},
        {"name": "unit-tests", "conclusion": ""},
    ]


def test_failing_details_wins_when_the_snapshot_has_both():
    ci = {
        "state": "failing",
        "failing_checks": ["lint"],
        "failing_details": [{"name": "lint", "conclusion": "STARTUP_FAILURE"}],
    }
    assert gh_review._failing_details(ci) == [{"name": "lint", "conclusion": "STARTUP_FAILURE"}]


def test_parse_ci_carries_each_failing_checks_conclusion():
    """`failing_checks` was a list of bare names, which made the
    infra-vs-code call impossible downstream -- the conclusion had already
    been thrown away by the time anything could act on it."""
    data = {"commits": {"nodes": [{"commit": {
        "oid": "abc",
        "statusCheckRollup": {"state": "FAILURE", "contexts": {"nodes": [
            {"__typename": "CheckRun", "name": "bugbot", "status": "COMPLETED", "conclusion": "STARTUP_FAILURE"},
            {"__typename": "CheckRun", "name": "unit-tests", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]}},
    }}]}}
    ci = watch.parse_ci(data)
    assert ci["state"] == "failing"
    assert ci["failing_checks"] == ["bugbot", "unit-tests"]
    assert ci["failing_details"] == [
        {"name": "bugbot", "conclusion": "STARTUP_FAILURE"},
        {"name": "unit-tests", "conclusion": "FAILURE"},
    ]


# --- a GitHub issue: what happens once the reruns are spent --------------------------


def test_the_rerun_cap_comes_from_the_limits_not_a_constant(monkeypatch, tmp_path):
    """An operator raising `gh_rerun_attempts` mid-run must reach the very
    next poll. A module constant could only ever reach the next process."""
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")

    checks = [{"name": "bugbot", "conclusion": "FAILURE"}]
    seen = {}
    for _ in range(4):
        plan = gh_review.plan_ci_response(
            tmp_path, checks, base="origin/main", rerun_counts=seen, max_reruns=4,
        )
        assert plan.rerun == ["bugbot"]
    plan = gh_review.plan_ci_response(
        tmp_path, checks, base="origin/main", rerun_counts=seen, max_reruns=4,
    )
    assert plan.unresolved == ["bugbot"]


def test_stop_is_the_default_so_a_gate_never_silently_stops_being_one(tmp_path, monkeypatch):
    result = _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="stop")
    assert result.passed is False
    assert "bugbot" in result.reason
    assert "re-dispatch" in result.reason


def test_skip_proceeds_and_names_what_it_skipped(tmp_path, monkeypatch):
    """The escape hatch for a check broken outside this repository. It must
    still be visible -- a check that stops counting without saying so is
    how a gate quietly disappears.

    Visible in the cycles log rather than in the returned result: the run
    that has to answer "was this PR's green a real green" happens long
    after this call returned, so the durable row is the one that has to
    carry it. `GhReviewResult` used to carry a copy that no caller ever
    read, which is what left the fact unobservable in practice."""
    import json

    result = _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="skip")
    assert result.passed is True
    assert "bugbot" in result.reason

    rows = [
        json.loads(line)
        for line in cycles_log.cycles_path(tmp_path).read_text(encoding="utf-8").splitlines()
        if line
    ]
    skips = [r for r in rows if r.get("kind") == "ci_event" and r["event"] == "skipped"]
    assert [r["check"] for r in skips] == ["bugbot"]


class _Dispatched(Exception):
    """Raised by the test's fix-role double to prove the dev agent was
    reached, without building a whole `RoleRunResult`."""


def test_skip_never_covers_a_check_that_actually_failed_on_the_code(tmp_path, monkeypatch):
    """`skip` forgives a check that never judged the PR. A check that DID
    judge it and said no is not unresolved, and no policy value excuses it
    -- it still reaches the dev agent as something to fix."""
    with pytest.raises(_Dispatched):
        _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="skip", log=REAL_TEST_FAILURE)


# --- skip cannot force a check the merge REQUIRES green (docs/plans/06-required-checks.md PR 5) ---


#: What `run_gh_review()` refuses with once `skip` names a required check.
#: Pinned as one constant because the point of the two cases below is that
#: the string does NOT vary with which mechanism made the check required.
REQUIRED_REFUSAL = (
    "required and still red: bugbot -- no merge is possible while a required check "
    "is red, and `gh_unresolved: skip` cannot force one green."
)


@pytest.mark.parametrize("source", ["ruleset", "classic"])
def test_skip_blocks_the_unit_when_the_named_check_is_required(tmp_path, monkeypatch, source):
    """GitHub still refuses to merge a PR whose required check is red, so
    `gh_unresolved: skip` cannot buy anything past it -- the unit blocks,
    naming the check, on the first observation rather than forcing a
    guaranteed merge refusal.

    Both cases script the two remote sources themselves and run the real
    `fetch_required_checks()`, because "source-neutral" is a claim about
    the two MECHANISMS a repository can require a check through: a ruleset
    (`integration_id`) and classic branch protection (`app_id`). A
    repository on classic protection reaches the same wall, and an
    assumption that only holds for the rulesets response shape would
    silently restore this plan's own bug for every repository configured
    the other way -- which stubbing the merged mapping could never catch.
    The reason string is identical either way, which is what source
    neutrality has to mean in practice."""
    from tests.test_gh_review_watch import (
        _CLASSIC_404, _RULESET_EMPTY, _classic_checks, _gh_for, _rule_pages, _rs_rule,
    )

    required_gh = {
        # Required by a ruleset; the classic endpoint says the branch is
        # not protected at all (the measured `target-repo` shape).
        "ruleset": _gh_for(_rule_pages([_rs_rule(("bugbot", 15368))]), _CLASSIC_404),
        # The mirror image: no ruleset targets the branch, and classic
        # protection is what requires the check.
        "classic": _gh_for(_RULESET_EMPTY, _classic_checks(("bugbot", 15368))),
    }[source]

    result = _watch_with_unresolved_ci(
        tmp_path, monkeypatch, policy="skip", required_gh=required_gh,
    )
    assert result.passed is False
    assert result.reason == REQUIRED_REFUSAL

    import json

    rows = [
        json.loads(line)
        for line in cycles_log.cycles_path(tmp_path).read_text(encoding="utf-8").splitlines()
        if line
    ]
    skips = [r for r in rows if r.get("kind") == "ci_event" and r["event"] == "skipped"]
    assert skips == []


def test_skip_blocking_is_a_result_not_a_raised_exception(tmp_path, monkeypatch):
    """A required-check refusal is a `blocked` unit outcome
    (`GhReviewResult(passed=False, ...)`), never an exception escaping the
    unit's future -- `unit_crash_outcome()` documents why that would cost
    every other unit's collected outcome. `tests/test_orchestrate.py` is
    where that result is followed the rest of the way to a `blocked` unit
    whose dependents are skipped and whose independent siblings ship."""
    result = _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="skip", required={"bugbot": 1})
    assert isinstance(result, gh_review.GhReviewResult)
    assert result.passed is False


def test_skip_still_proceeds_past_a_check_that_is_not_the_required_one(tmp_path, monkeypatch):
    """A required check exists on this branch, but it is not the one
    `skip` is being asked to forgive -- the escape hatch keeps working for
    everything it was built for."""
    result = _watch_with_unresolved_ci(
        tmp_path, monkeypatch, policy="skip", required={"some-other-check": 1},
    )
    assert result.passed is True
    assert "bugbot" in result.reason


def test_skip_proceeds_when_the_required_answer_is_an_empty_mapping(tmp_path, monkeypatch):
    """A definite empty mapping -- nothing is required on this branch --
    is not positive evidence of anything, so `skip` behaves exactly as it
    did before required checks existed."""
    result = _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="skip", required={})
    assert result.passed is True


def test_skip_proceeds_when_the_required_answer_is_unreadable(tmp_path, monkeypatch):
    """`None` -- the answer could not be read from GitHub -- is not
    positive evidence either. `[key: unreadable-required]`'s decided
    fallback: today's behaviour, not a manufactured block."""
    result = _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="skip", required=None)
    assert result.passed is True


def _watch_with_unresolved_ci(
    tmp_path, monkeypatch, *, policy, log=OCTOKIT_CRASH, required=_UNSET, required_gh=_UNSET,
):
    """Drive `run_gh_review()` against a PR whose only failing check keeps
    crashing, with the reruns spent after one attempt.

    Caps come from `reasona.yaml`, re-read on every poll -- so the test
    writes the file rather than injecting a dict, exercising the same
    resolution path an operator's edit takes.

    Two ways to say what the branch requires, and they answer different
    questions. `required` stands in for `watch.fetch_required_checks()`'s
    ANSWER, for a case that is about the mapping's own contract (empty,
    unreadable, a name nothing requires). `required_gh` scripts
    `watch.run_gh` instead and lets the real fetch run, for a case that is
    about which remote MECHANISM required the check -- a stubbed mapping
    cannot tell a ruleset from classic protection, because the two are
    already merged by the time it exists.

    Left at their defaults, the real fetch runs against the stubbed `gh`
    below, which parses no identities out of it and answers `None`
    (unreadable) -- the same fallback an operator without admin rights on
    the classic endpoint sees."""
    import yaml as _yaml

    from reasona import gh_review_watch as w

    if required is not _UNSET:
        monkeypatch.setattr(w, "fetch_required_checks", lambda *a, **k: required)
    if required_gh is not _UNSET:
        # Only `_ruleset_identities()`/`_classic_identities()` reach
        # `run_gh` from this harness -- `take_snapshot` and `active_gates`,
        # its other two callers, are stubbed out below.
        monkeypatch.setattr(w, "run_gh", required_gh)

    cfg = tmp_path / ".reasona"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "reasona.yaml").write_text(
        _yaml.safe_dump({"run_plan": {
            "gh_rerun_attempts": 1, "gh_review_max_wait_s": 1, "gh_unresolved": policy,
        }}),
        encoding="utf-8",
    )

    snap = {
        "ci": {"state": "failing", "failing_checks": ["bugbot"],
               "failing_details": [{"name": "bugbot", "conclusion": "FAILURE"}],
               "head_sha": "abc"},
        "compliance": {"state": "pass", "body": ""},
        "bugbot": {"state": "clean", "body": ""},
    }
    monkeypatch.setattr(w, "take_snapshot", lambda *a, **k: snap)
    # Gate discovery has its own suite; this harness is about what happens
    # once a check has already failed.
    monkeypatch.setattr(w, "active_gates", lambda o, n, wd, **kw: {"compliance": True, "bugbot": True})
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "issue/1-x")
    monkeypatch.setattr(gh_review, "_sync_with_origin_main", lambda *a, **k: None)

    def gh(cmd, workdir, *, timeout=300, retries=0):
        if cmd[:3] == ["gh", "run", "list"]:
            return 0, "9001\n", ""
        if cmd[:3] == ["gh", "run", "view"]:
            return 0, log, ""
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    from reasona.cycle_gate import FixBudget
    from reasona.model_config import ResolvedModel

    def _fix(**kw):
        # A crashed job must never get here; a real failure always must.
        if log is OCTOKIT_CRASH:
            raise AssertionError("a dev fix was dispatched for a crashed job")
        raise _Dispatched

    return gh_review.run_gh_review(
        workdir=Path(tmp_path), pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved={"dev": ResolvedModel("dev", "sonnet", "claude", "high", "d")},
        rundir=Path(tmp_path) / "r", budget=FixBudget(),
        run_role_fn=_fix, poll_interval_seconds=0,
    )


def test_the_policy_is_read_fresh_on_every_poll_not_once_at_startup():
    """`gh_unresolved` used to be threaded by hand from the CLI through five
    signatures, and a hop that forgot it silently defaulted to "stop". It is
    resolved where the caps are instead -- so the chain cannot rot, and an
    operator can flip a run already stalled on a check that will never
    answer.
    """
    import inspect

    from reasona import cli, final_phase, orchestrate, ship_plan

    for fn in (orchestrate.run_plan, orchestrate._run_units_concurrently,
               orchestrate._process_unit, final_phase.run_final_stage,
               gh_review.run_gh_review, ship_plan.run_ship_plan):
        assert "gh_unresolved" not in inspect.signature(fn).parameters, fn.__qualname__

    # Resolved beside the caps, from the same live config read.
    src = inspect.getsource(gh_review.run_gh_review)
    assert 'resolve_option(\n            scope, "gh_unresolved"' in src

    # And the flag still wins, through the pin every entry point sets.
    assert "_pin_option_flags(args, config_file.RUN_PLAN)" in inspect.getsource(cli)
    assert "_pin_option_flags(args, config_file.SHIP_PLAN)" in inspect.getsource(cli)


def test_a_flag_pinned_policy_beats_the_config_file_it_is_re_read_from():
    from reasona import config_file

    config_file.pin_options(config_file.RUN_PLAN, {"gh_unresolved": "skip"})
    assert config_file.resolve_option(
        config_file.RUN_PLAN, "gh_unresolved",
        project_cfg={"run_plan": {"gh_unresolved": "stop"}}, env={}) == "skip"
