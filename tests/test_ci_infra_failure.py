"""Issue #79: a CI job that crashed on GitHub's own infrastructure must not
reach a dev agent as "CI is failing, apply the smallest targeted fix"."""

from pathlib import Path

import pytest

from reasona import base_ci, cycles_log, gh_review, gh_review_watch as watch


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


#: What `actions/labeler` printed when GitHub's API failed under it
#: (target-repo PR #1594, while `gh pr create` got a 502): the
#: request error and nothing after it -- no status text to match.
BARE_HTTP_ERROR = "labeler\tRun actions/labeler@v7\t2026-09-13T08:50:48.1598351Z ##[error]HttpError\n"


def test_an_action_request_error_with_no_message_is_infra():
    assert watch.classify_ci_failure("FAILURE", BARE_HTTP_ERROR) == watch.CiFailure.INFRA


def test_an_action_request_error_that_names_its_status_is_still_code():
    """`Not Found` is an answer about this repository -- a config file the
    PR moved or deleted -- so it goes to a fix, not a rerun."""
    log = BARE_HTTP_ERROR.replace("HttpError", "HttpError: Not Found")
    assert watch.classify_ci_failure("FAILURE", log) == watch.CiFailure.CODE


#: 61-dev's plan-61 report, §PR 4: a build step's own `protoc` download hit a
#: transient 504 from GitHub's release CDN -- nothing about this PR's code,
#: but the scan step read it as a fixable failure and dispatched a dev-fix
#: that edited an unrelated CI workflow file and was discarded as an
#: out-of-scope edit.
PROTOC_DOWNLOAD_504 = """
2026-09-20T03:12:04.0Z ##[group]Run curl -sSL -o protoc.zip https://github.com/protocolbuffers/protobuf/releases/download/v25.1/protoc-25.1-linux-x86_64.zip
2026-09-20T03:12:34.1Z curl: (22) The requested URL returned error: 504
2026-09-20T03:12:34.1Z ##[error]Process completed with exit code 22.
"""

WGET_DOWNLOAD_502 = """
2026-09-20T03:12:04.0Z ##[group]Run wget -O protoc.zip https://example.com/protoc.zip
2026-09-20T03:12:34.1Z --2026-09-20 03:12:34--  https://example.com/protoc.zip
2026-09-20T03:12:34.1Z ERROR 502: Bad Gateway.
"""

DNS_RESOLUTION_FAILURE = """
2026-09-20T03:12:04.0Z ##[group]Run curl -sSL -o deps.tar.gz https://mirror.example.com/deps.tar.gz
2026-09-20T03:12:04.5Z curl: (6) Could not resolve host: mirror.example.com
2026-09-20T03:12:04.5Z ##[error]Process completed with exit code 6.
"""


@pytest.mark.parametrize("log", [PROTOC_DOWNLOAD_504, WGET_DOWNLOAD_502, DNS_RESOLUTION_FAILURE])
def test_a_download_step_hitting_a_transient_network_failure_is_infra(log):
    assert watch.classify_ci_failure("FAILURE", log) == watch.CiFailure.INFRA


def test_a_suite_asserting_on_a_504_response_body_is_still_code():
    """A test that exercises this PR's own HTTP-error handling must not be
    mistaken for a crashed download -- there is a real assertion in here to
    fix, unlike a build tool failing to fetch a dependency."""
    log = REAL_TEST_FAILURE + "\n---- http::tests::retries_on_504 stdout ----\nexpected 504, got 200\n"
    assert watch.classify_ci_failure("FAILURE", log) == watch.CiFailure.CODE


# --- the watch loop reruns instead of dispatching --------------------------------


def _reads_job_log(cmd):
    return cmd[:2] == ["gh", "api"] and cmd[-1].endswith("/logs")


class _Gh:
    """Scripted `gh` double: records argv, answers `run view`/`run rerun`
    from the script it was built with."""

    def __init__(self, *, log=OCTOKIT_CRASH):
        self.calls = []
        self.log = log

    def __call__(self, cmd, workdir, *, timeout=300, retries=0):
        self.calls.append(cmd)
        if _reads_job_log(cmd):
            return 0, self.log, ""
        if cmd[:3] == ["gh", "run", "rerun"]:
            return 0, "", ""
        return 0, "", ""

    def argv(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


def test_an_infra_failure_is_rerun_and_never_becomes_a_fix_prompt(monkeypatch, tmp_path):
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "bugbot", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}], base="origin/main",
    )

    assert plan.rerun == ["bugbot"]
    assert plan.fix_prompt is None
    assert gh.argv("gh", "run", "rerun"), "the failed job was never re-dispatched"
    assert ["gh", "run", "rerun", "9001", "--failed"] in gh.calls


def test_a_code_failure_still_becomes_a_fix_prompt(monkeypatch, tmp_path):
    gh = _Gh(log=REAL_TEST_FAILURE)
    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "unit-tests", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}], base="origin/main",
    )

    assert plan.rerun == []
    assert plan.fix_prompt is not None
    assert "panicked" in plan.fix_prompt
    assert not gh.argv("gh", "run", "rerun"), "a real failure must not be rerun away"


def test_a_code_failures_log_is_kept_whole_and_its_prompt_carries_the_end(monkeypatch, tmp_path):
    """The 57-dev report: which e2e scenario failed was never found. The
    prompt carried the log's first lines, cargo prints its failure summary
    last, and the log itself was kept nowhere."""
    log = "\n".join(f"compile line {i}" for i in range(1000)) + "\nfailures:\n    route_e2e::scenario_7\n"
    monkeypatch.setattr(gh_review._shell, "run", _Gh(log=log))

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "unit-tests", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}],
        base="origin/main", log_dir=tmp_path / "logs",
    )

    kept = tmp_path / "logs" / "gh-ci-79001.log"
    assert kept.read_text() == log
    assert "route_e2e::scenario_7" in plan.fix_prompt
    assert "compile line 0\n" not in plan.fix_prompt
    assert str(kept) in plan.fix_prompt


def test_a_code_failures_log_is_not_written_without_a_log_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(gh_review._shell, "run", _Gh(log=REAL_TEST_FAILURE))

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "unit-tests", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}], base="origin/main",
    )

    assert "panicked" in plan.fix_prompt
    assert list(tmp_path.iterdir()) == []


def test_a_mixed_cycle_reruns_one_and_dispatches_the_other(monkeypatch, tmp_path):
    """Both happening at once is the case a per-check decision exists for:
    the crashed job gets rerun, and the genuinely failing one still
    reaches the dev agent in the same cycle."""
    def gh(cmd, workdir, *, timeout=300, retries=0):
        if _reads_job_log(cmd):
            return 0, (OCTOKIT_CRASH if cmd[-1].endswith("/79001/logs") else REAL_TEST_FAILURE), ""
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path,
        [{"name": "bugbot", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"},
         {"name": "unit-tests", "conclusion": "FAILURE", "run_id": "9002", "job_id": "79002"}],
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

    checks = [{"name": "bugbot", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}]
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
    seen = {}
    gh_review.plan_ci_response(tmp_path, [{"name": "a", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}], base="origin/main", rerun_counts=seen)
    gh_review.plan_ci_response(tmp_path, [{"name": "b", "conclusion": "FAILURE", "run_id": "9002", "job_id": "79002"}], base="origin/main", rerun_counts=seen)
    assert seen == {"a": 1, "b": 1}


def test_a_check_with_no_actions_run_falls_through_to_a_fix_prompt(monkeypatch, tmp_path):
    """A `StatusContext`, or another app's check run, carries no run: there
    is nothing to rerun and no log to classify. That is the unknown case,
    and the unknown case is CODE."""
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "mystery", "conclusion": "FAILURE"}], base="origin/main",
    )
    assert plan.rerun == []
    assert plan.fix_prompt is not None
    assert "no GitHub Actions run behind this check" in plan.fix_prompt
    assert gh.calls == []


def test_a_check_is_rerun_through_its_own_run_even_when_its_workflow_is_named_otherwise(monkeypatch, tmp_path):
    """A check is a job (`labeler`); `gh run list` names workflows (`Label
    PRs`). Looking the run up by the check's name found nothing for every
    job named unlike its workflow, so the crash was never classified and
    reached a dev agent as a bare "could not resolve a run id" -- which
    pushed an unrelated workflow edit (target-repo PR #1594)."""
    gh = _Gh(log=BARE_HTTP_ERROR)
    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "labeler", "conclusion": "FAILURE", "run_id": "34748464078", "job_id": "734748464078"}],
        base="origin/main",
    )

    assert plan.fix_prompt is None
    assert plan.rerun == ["labeler"]
    assert ["gh", "run", "rerun", "34748464078", "--failed"] in gh.calls
    assert not gh.argv("gh", "run", "list")


def test_a_log_github_will_not_serve_is_retried_then_handed_over_never_fixed(monkeypatch, tmp_path):
    """GitHub not answering says nothing about the code, and no dev edit
    brings it back. The read is retried within the rerun cap and interval,
    and past the cap the check is unresolved -- which ends the unit under
    `gh_unresolved: stop` -- never a fix prompt and never a rerun of a job
    nobody has judged."""
    calls = []

    def gh(cmd, workdir, *, timeout=300, retries=0):
        calls.append(cmd)
        if _reads_job_log(cmd):
            return 1, "", "HTTP 502: Bad Gateway"
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", gh)
    now = [1000.0]
    counts, last = {}, {}
    checks = [{"name": "labeler", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}]

    def plan():
        return gh_review.plan_ci_response(
            tmp_path, checks, rerun_counts=counts, rerun_at=last,
            max_reruns=2, rerun_interval_s=300, now_fn=lambda: now[0],
        )

    assert plan().unread == ["labeler"]
    now[0] += 60
    assert plan().unread == []          # inside the interval: a wait, not an attempt
    now[0] += 240
    assert plan().unread == ["labeler"]
    final = plan()
    assert final.unresolved == ["labeler"]
    assert final.fix_prompt is None
    assert not [c for c in calls if c[:3] == ["gh", "run", "rerun"]]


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


def test_parse_ci_carries_the_actions_run_behind_each_failing_check():
    """The run to rerun and the job to read come with the check itself. A
    check no workflow produced, and a `StatusContext`, have neither."""
    data = {"commits": {"nodes": [{"commit": {
        "oid": "abc",
        "statusCheckRollup": {"state": "FAILURE", "contexts": {"nodes": [
            {"__typename": "CheckRun", "name": "labeler", "status": "COMPLETED", "conclusion": "FAILURE",
             "databaseId": 734748464078,
             "checkSuite": {"app": {"databaseId": 15368}, "workflowRun": {"databaseId": 34748464078}}},
            {"__typename": "CheckRun", "name": "external", "status": "COMPLETED", "conclusion": "FAILURE",
             "checkSuite": {"app": {"databaseId": 7}, "workflowRun": None}},
            {"__typename": "StatusContext", "context": "legacy", "state": "FAILURE"},
        ]}},
    }}]}}
    assert watch.parse_ci(data)["failing_details"] == [
        {"name": "labeler", "conclusion": "FAILURE", "run_id": "34748464078", "job_id": "734748464078"},
        {"name": "external", "conclusion": "FAILURE"},
        {"name": "legacy", "conclusion": "FAILURE"},
    ]


def test_both_context_queries_ask_for_the_run_behind_a_check():
    """`MORE_CONTEXTS_QUERY` pages the same connection, so a check past the
    first page must not arrive without its run, that run's workflow name
    and state, or its start time."""
    for query in (watch.SNAPSHOT_QUERY, watch.MORE_CONTEXTS_QUERY):
        assert "workflowRun { databaseId workflow { name state } }" in query
        assert "startedAt\n" in query
        assert "conclusion\n                    databaseId\n" in query


# --- a GitHub issue: what happens once the reruns are spent --------------------------


def test_the_rerun_cap_comes_from_the_limits_not_a_constant(monkeypatch, tmp_path):
    """An operator raising `gh_rerun_attempts` mid-run must reach the very
    next poll. A module constant could only ever reach the next process."""
    gh = _Gh()
    monkeypatch.setattr(gh_review._shell, "run", gh)

    checks = [{"name": "bugbot", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}]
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


def test_a_log_github_will_not_serve_ends_the_unit_without_a_fix(tmp_path, monkeypatch):
    """The same end as a job that keeps crashing: GitHub not answering is
    retried within the cap, then the unit fails naming the check -- a dev
    agent never sees it."""
    result = _watch_with_unresolved_ci(tmp_path, monkeypatch, policy="stop", view_code=1)
    assert result.passed is False
    assert "bugbot" in result.reason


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
        _CLASSIC_NONE, _RULESET_EMPTY, _classic_checks, _gh_for, _rule_pages, _rs_rule,
    )

    required_gh = {
        # Required by a ruleset; the branch document carries no classic
        # protection at all (the measured `target-repo` shape).
        "ruleset": _gh_for(_rule_pages([_rs_rule(("bugbot", 15368))]), _CLASSIC_NONE),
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
    tmp_path, monkeypatch, *, policy, log=OCTOKIT_CRASH, required=_UNSET, required_gh=_UNSET, view_code=0,
    **unit,
):
    """Drive `run_gh_review()` against a PR whose only failing check keeps
    crashing, with the reruns spent after one attempt.

    Caps come from `reasona.yml`, re-read on every poll -- so the test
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
    (unreadable) -- the fallback a GitHub outage produces."""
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
    (cfg / "reasona.yml").write_text(
        _yaml.safe_dump({"run_plan": {
            "gh_rerun_attempts": 1, "gh_review_max_wait_s": 1, "gh_unresolved": policy,
        }}),
        encoding="utf-8",
    )

    snap = {
        "ci": {"state": "failing", "failing_checks": ["bugbot"],
               "failing_details": [{"name": "bugbot", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}],
               "head_sha": "abc"},
        "compliance": {"state": "pass", "body": ""},
        "bugbot": {"state": "clean", "body": ""},
    }
    monkeypatch.setattr(w, "take_snapshot", lambda *a, **k: snap)
    # Gate discovery has its own suite; this harness is about what happens
    # once a check has already failed.
    monkeypatch.setattr(w, "active_gates", lambda o, n, wd, **kw: {"compliance": True, "bugbot": True})
    monkeypatch.setattr(gh_review, "_sync_with_origin_main", lambda *a, **k: None)

    def gh(cmd, workdir, *, timeout=300, retries=0):
        if _reads_job_log(cmd):
            return (view_code, "", "HTTP 502: Bad Gateway") if view_code else (0, log, "")
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", gh)
    monkeypatch.setattr(gh_review.time, "sleep", lambda _s: None)

    from reasona.cycle_gate import FixBudget
    from reasona.model_config import ResolvedModel

    def _fix(**kw):
        # A crashed job must never get here; a real failure always must.
        if log is OCTOKIT_CRASH or view_code:
            raise AssertionError("a dev fix was dispatched for a job nobody could judge")
        raise _Dispatched

    return gh_review.run_gh_review(
        workdir=Path(tmp_path), pr_url="https://github.com/o/r/pull/7", pr_num=7, pr_title="t",
        resolved={"dev": ResolvedModel("dev", "sonnet", "claude", "high", "d")},
        rundir=Path(tmp_path) / "r", budget=FixBudget(),
        run_role_fn=_fix, poll_interval_seconds=0, **unit,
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


# --- a failed job's log is read from the job, not from its run ----------------

#: A job log as the jobs endpoint serves it: every step, then the runner's
#: cleanup. A `curl` failure a setup step retried past, a failing step, and
#: the post-job lines `gh run view --log-failed` never printed.
JOB_LOG = """\
2026-10-14T23:33:24Z ##[group]Run taiki-e/install-action@cargo-audit
2026-10-14T23:33:25Z curl: (56) Recv failure: Connection reset by peer
2026-10-14T23:33:26Z retrying in 1s; installed cargo-audit
2026-10-14T23:33:45Z ##[group]Run make audit
2026-10-14T23:33:55Z error: 4 vulnerabilities found!
2026-10-14T23:33:55Z make: *** [Makefile:346: audit] Error 1
2026-10-14T23:33:55Z ##[error]Process completed with exit code 2.
2026-10-14T23:33:55Z Post job cleanup.
2026-10-14T23:33:55Z Cleaning up orphan processes
"""


def test_only_the_failed_step_of_a_job_log_is_kept():
    """`gh run view --log-failed` printed the failed steps alone. The job
    log carries every step and the cleanup after them: a setup step's
    recovered `curl` error would read as a crashed job, and the cleanup
    would fill the tail a fix prompt carries."""
    kept = watch.failed_steps(JOB_LOG)

    assert kept.splitlines()[0].endswith("##[group]Run make audit")
    assert kept.splitlines()[-1].endswith("##[error]Process completed with exit code 2.")
    assert "curl:" not in kept
    assert "Cleaning up" not in kept
    assert watch.classify_ci_failure("FAILURE", kept) is watch.CiFailure.CODE


def test_every_failed_step_is_kept():
    log = JOB_LOG + "2026-10-14T23:34:00Z ##[group]Run make lint\nlint broke\n##[error]Process completed with exit code 1.\n"

    kept = watch.failed_steps(log)

    assert "4 vulnerabilities" in kept and "lint broke" in kept
    assert "Post job cleanup" not in kept


def test_a_job_log_without_an_error_line_is_kept_whole():
    log = "2026-10-14T23:33:24Z something went wrong\n"
    assert watch.failed_steps(log) == log


def test_a_failed_jobs_log_is_read_from_the_job(monkeypatch, tmp_path):
    """`gh run view` refuses any log of a run still in progress, `--job`
    or not (gh 2.101.0), so a job that failed early waited on the slowest
    one -- target-repo plan 66-2 (2026-10-15): `audit` failed at
    08:33:57, `test (libs)` ran until 08:41:44, and two refused reads
    spent `gh_rerun_attempts` and blocked the unit at 08:40:14 as GitHub
    failing to answer. The jobs endpoint served a finished job of an
    in-progress run (measured 2026-10-15)."""
    gh = _Gh(log=JOB_LOG)
    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "audit", "conclusion": "FAILURE", "run_id": "38654800651", "job_id": "116161979204"}],
        base="origin/main",
    )

    assert ["gh", "api", "--allow-escape-sequences",
            "repos/{owner}/{repo}/actions/jobs/116161979204/logs"] in gh.calls
    assert not gh.argv("gh", "run", "view")
    assert "4 vulnerabilities found" in plan.fix_prompt
    assert "Cleaning up orphan processes" not in plan.fix_prompt
    assert plan.unread == []


def test_a_job_that_never_started_is_rerun_without_reading_a_log(monkeypatch, tmp_path):
    """A job that never started has no log on the jobs endpoint. Its
    conclusion settles it alone, so asking for the log would only count a
    404 as GitHub failing to answer and hand a crash over unrerun."""
    calls = []

    def gh(cmd, workdir, *, timeout=300, retries=0):
        calls.append(cmd)
        if _reads_job_log(cmd):
            return 1, "", "gh: HTTP 404"
        return 0, "", ""

    monkeypatch.setattr(gh_review._shell, "run", gh)

    plan = gh_review.plan_ci_response(
        tmp_path, [{"name": "bugbot", "conclusion": "STARTUP_FAILURE", "run_id": "9001", "job_id": "79001"}],
        base="origin/main",
    )

    assert plan.rerun == ["bugbot"]
    assert plan.unread == []
    assert not [c for c in calls if _reads_job_log(c)]


# --- a failure another unit of the run meets the same way ---------------------


@pytest.fixture
def _no_failures(monkeypatch):
    monkeypatch.setattr(base_ci, "_FAILURES", {})


_UNIT_TESTS = [{"name": "unit-tests", "conclusion": "FAILURE", "run_id": "9001", "job_id": "79001"}]


def test_a_failure_no_other_unit_met_still_becomes_a_fix_prompt(monkeypatch, tmp_path, _no_failures):
    monkeypatch.setattr(gh_review._shell, "run", _Gh(log=REAL_TEST_FAILURE))

    plan = gh_review.plan_ci_response(tmp_path, _UNIT_TESTS, plan_name="66-3", stage_name="pr-9")

    assert plan.shared == {}
    assert "panicked" in plan.fix_prompt


def test_a_failure_another_unit_met_the_same_way_is_not_sent_to_a_fix(monkeypatch, tmp_path, _no_failures):
    """target-repo plan 66-3: a runner toolchain update turned one
    test red on six PRs within six minutes, and six dev agents each fixed it
    in their own unit."""
    monkeypatch.setattr(gh_review._shell, "run", _Gh(log=REAL_TEST_FAILURE))
    gh_review.plan_ci_response(tmp_path, _UNIT_TESTS, plan_name="66-3", stage_name="pr-9")

    plan = gh_review.plan_ci_response(
        tmp_path, _UNIT_TESTS, plan_name="66-3", stage_name="pr-14", log_dir=tmp_path / "logs",
    )

    assert plan.shared == {"unit-tests": ["pr-9"]}
    assert plan.fix_prompt is None
    assert "panicked" in (tmp_path / "logs" / "gh-ci-79001.log").read_text()


def test_a_unit_whose_failure_another_unit_shares_is_blocked_without_a_fix(tmp_path, monkeypatch, _no_failures):
    base_ci.record_gh_failure("66-3", "pr-9", "bugbot", REAL_TEST_FAILURE)

    result = _watch_with_unresolved_ci(
        tmp_path, monkeypatch, policy="stop", log=REAL_TEST_FAILURE, plan_name="66-3", stage_name="pr-14",
    )

    assert result.passed is False
    assert "bugbot" in result.reason
    assert "pr-9" in result.reason
    # pr-9 got its fix in its own PR; a base fix as well repeats it.
    assert "if pr-9's PR fixes it, resume once that PR merges" in result.reason
    assert "fix the base" in result.reason
