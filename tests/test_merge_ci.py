"""`reasona.merge_ci` -- the base branch's own CI verdict on what a run merged.

The behaviour under test is a report, so every case here is about what a
reader is told: a red base branch must be named, and a green one must not
be described in a way that hides a run still going.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from reasona import merge_ci


@dataclass
class _Tail:
    stage_name: str
    merge_sha: str | None


@dataclass
class _Outcome:
    tail: _Tail | None


def _gh(rows_by_sha: dict[str, list[dict]], *, calls: list | None = None):
    """A `_shell.run` stand-in answering `gh run list --commit <sha>`.

    A sha absent from `rows_by_sha` answers with an empty list, which is
    what `gh` returns for a commit no workflow has picked up yet.
    """

    def _run(cmd, workdir, *, timeout=0, retries=0):
        sha = cmd[cmd.index("--commit") + 1]
        if calls is not None:
            calls.append(sha)
        return 0, json.dumps(rows_by_sha.get(sha, [])), ""

    return _run


def _row(name, conclusion, status="completed", url="https://run/1"):
    return {"name": name, "status": status, "conclusion": conclusion, "url": url}


# ── verdict: what one commit's runs mean ────────────────────────────────


def test_a_failing_run_on_the_merge_commit_is_reported_as_failed():
    """양성 -- the case this module exists for: the PR was green, the base
    branch was not."""
    got = merge_ci.verdict(
        Path("."), "pr-6", "abc12345",
        run_fn=_gh({"abc12345": [_row("test (engine)", "failure")]}),
    )

    assert got.state == merge_ci.FAILURE
    assert got.failed == ("test (engine)",)
    assert not got.green


def _dependabot(conclusion):
    """A Dependabot update job: GitHub attaches it to the base branch's
    newest commit with event `dynamic`, whatever that commit merged."""
    return {**_row("go_modules in /. - Update #1684437991", conclusion, url="https://run/dependabot"),
            "event": "dynamic"}


def test_a_dependabot_run_on_the_merge_commit_is_not_its_ci():
    got = merge_ci.verdict(
        Path("."), "pr-1", "8c5c921b",
        run_fn=_gh({"8c5c921b": [_dependabot("failure"), {**_row("ci", "success"), "event": "push"}]}),
    )

    assert got.green
    assert got.failed == ()


def test_a_red_push_run_beside_a_dependabot_run_is_still_reported():
    got = merge_ci.verdict(
        Path("."), "pr-1", "8c5c921b",
        run_fn=_gh({"8c5c921b": [_dependabot("success"),
                                 {**_row("ci", "failure", url="https://run/ci"), "event": "push"}]}),
    )

    assert got.state == merge_ci.FAILURE
    assert got.failed == ("ci",)
    assert got.url == "https://run/ci"


def test_a_commit_with_only_a_dependabot_run_has_no_verdict_yet():
    got = merge_ci.verdict(Path("."), "pr-1", "8c5c921b", run_fn=_gh({"8c5c921b": [_dependabot("failure")]}))

    assert got.state == merge_ci.UNKNOWN


def test_an_all_green_merge_commit_is_reported_green():
    """음성 -- a clean base branch must not be dressed up as a finding."""
    got = merge_ci.verdict(
        Path("."), "pr-7", "def67890",
        run_fn=_gh({"def67890": [_row("test (engine)", "success"),
                                 _row("audit", "success")]}),
    )

    assert got.green
    assert got.failed == ()


def test_a_run_still_going_is_pending_not_green():
    """A run with no conclusion yet is the one shape that must never round
    up to green -- that is the exact reading this module was built to stop
    anyone making by eye."""
    got = merge_ci.verdict(
        Path("."), "pr-8", "aaa11111",
        run_fn=_gh({"aaa11111": [_row("test (engine)", None, status="in_progress")]}),
    )

    assert got.state == merge_ci.PENDING
    assert not got.green


def test_a_commit_with_no_runs_is_unknown_not_green():
    """No workflow on the base branch, or none created yet. Reported as the
    absence it is."""
    got = merge_ci.verdict(Path("."), "pr-9", "bbb22222", run_fn=_gh({}))

    assert got.state == merge_ci.UNKNOWN
    assert not got.green


def test_a_failure_beside_a_still_running_check_reports_the_failure():
    """The commit is red whatever the straggler concludes, so waiting for it
    would only delay a verdict that cannot change."""
    got = merge_ci.verdict(
        Path("."), "pr-10", "ccc33333",
        run_fn=_gh({"ccc33333": [_row("lint", None, status="in_progress"),
                                 _row("test (engine)", "failure")]}),
    )

    assert got.state == merge_ci.FAILURE
    assert got.failed == ("test (engine)",)


def test_gh_failing_outright_is_unknown_rather_than_green():
    def _broken(cmd, workdir, *, timeout=0, retries=0):
        return 1, "", "gh: not authenticated"

    got = merge_ci.verdict(Path("."), "pr-11", "ddd44444", run_fn=_broken)

    assert got.state == merge_ci.UNKNOWN


def test_gh_missing_from_path_ends_the_wait_immediately():
    """project-d report (plan 01, 2026-09-23): `gh` went missing from
    `PATH` mid-run. `_shell.run()`'s own `FileNotFoundError` handling
    returns exactly `(127, "", "gh: not found on PATH")` -- a fact that
    cannot change between polls within this one process, unlike a
    transient network failure the wait exists to ride out. The old code
    folded this into the same `UNKNOWN`-forever-retried bucket as "gh ran
    but had nothing to say yet" and polled for the FULL `wait_s` (1200s in
    the real incident) before returning the identical `UNKNOWN` it could
    have returned instantly."""
    clock = [0.0]
    calls = {"n": 0}

    def _missing(cmd, workdir, *, timeout=0, retries=0):
        calls["n"] += 1
        return 127, "", "gh: not found on PATH"

    got = merge_ci.verdict(
        Path("."), "pr-18", "abc12345",
        wait_s=1200, poll_s=15, run_fn=_missing,
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )

    assert got.state == merge_ci.UNKNOWN
    assert calls["n"] == 1  # one attempt, not one every 15s until the deadline
    assert clock[0] == 0.0  # never slept


# ── verdict: a run a later push cancelled ───────────────────────────────


def _cancelled(created="2026-10-01T02:15:24Z"):
    return {"name": "CI", "workflowName": "CI", "status": "completed",
            "conclusion": "cancelled", "url": "https://run/1",
            "createdAt": created, "headBranch": "main", "event": "push"}


def _later(sha, conclusion, created, status="completed"):
    return {"headSha": sha, "status": status, "conclusion": conclusion,
            "createdAt": created, "url": f"https://run/{sha}"}


def _gh_branch(rows_by_sha: dict[str, list[dict]], branch_runs: list[dict],
               *, queries: list | None = None):
    """`_gh` plus `gh run list --workflow W --branch B` answering
    `branch_runs`, newest first as `gh` returns them."""
    by_commit = _gh(rows_by_sha)

    def _run(cmd, workdir, *, timeout=0, retries=0):
        if "--commit" in cmd:
            return by_commit(cmd, workdir, timeout=timeout, retries=retries)
        if queries is not None:
            queries.append(cmd)
        return 0, json.dumps(branch_runs), ""

    return _run


def test_a_cancelled_run_a_later_green_push_superseded_is_not_failed():
    """project-e plan 64 (2026-10-01): ten merges were reported FAILED, every one
    a run `cancel-in-progress` dropped when the next merge pushed. The base
    branch's next concluded run was green."""
    queries: list = []
    got = merge_ci.verdict(
        Path("."), "pr-10", "e91246c9",
        run_fn=_gh_branch(
            {"e91246c9": [_cancelled()]},
            [_later("f915bc22", "success", "2026-10-01T03:46:12Z"),
             _later("489085a6", "cancelled", "2026-10-01T03:39:17Z"),
             _later("e91246c9", "cancelled", "2026-10-01T02:15:24Z"),
             _later("0ld00000", "failure", "2026-10-01T01:00:00Z")],
            queries=queries,
        ),
    )

    assert got.state == merge_ci.SUPERSEDED
    assert got.superseded_by == "f915bc22"
    assert not got.green
    assert queries[0][queries[0].index("--workflow") + 1] == "CI"
    assert queries[0][queries[0].index("--branch") + 1] == "main"


def test_a_cancelled_run_whose_next_concluded_run_failed_stays_failed():
    """음성 -- the base branch went red after this merge; superseding is
    not a pass."""
    got = merge_ci.verdict(
        Path("."), "pr-10", "e91246c9",
        run_fn=_gh_branch(
            {"e91246c9": [_cancelled()]},
            [_later("f915bc22", "success", "2026-10-01T03:46:12Z"),
             _later("17635754", "failure", "2026-10-01T02:18:41Z")],
        ),
    )

    assert got.state == merge_ci.FAILURE
    assert got.failed == ("CI",)


def test_a_cancelled_run_whose_next_run_failed_points_at_that_run():
    """양성 -- the cancelled run's own page shows a cancel, not the failure
    that decided the verdict. The red successor's sha and run are named."""
    got = merge_ci.verdict(
        Path("."), "pr-11", "87c50fc7",
        run_fn=_gh_branch(
            {"87c50fc7": [_cancelled()]},
            [_later("07fb2e83", "success", "2026-10-01T04:18:22Z"),
             _later("71897c56", "failure", "2026-10-01T02:28:58Z")],
        ),
    )

    assert got.state == merge_ci.FAILURE
    assert got.next_red == "71897c56"
    assert got.url == "https://run/71897c56"


def test_render_names_the_red_run_after_a_cancel():
    text = merge_ci.render([
        merge_ci.MergeCiVerdict("pr-11", "87c50fc7aa", merge_ci.FAILURE, ("CI",),
                                url="https://run/71897c56", next_red="71897c56bb"),
    ])

    assert text.splitlines()[1] == (
        "  pr-11: FAILED (CI; cancelled, next run red 71897c56)  87c50fc7  https://run/71897c56"
    )


def test_render_of_a_plain_failure_is_unchanged():
    """음성 -- no cancel, no successor: the line names the failed run."""
    text = merge_ci.render([
        merge_ci.MergeCiVerdict("pr-6", "abc12345ff", merge_ci.FAILURE, ("test (engine)",),
                                url="https://run/1"),
    ])

    assert text.splitlines()[1] == "  pr-6: FAILED (test (engine))  abc12345  https://run/1"


def test_a_cancelled_run_with_no_later_run_stays_failed():
    """음성 -- only an earlier green exists, which says nothing about this
    commit."""
    got = merge_ci.verdict(
        Path("."), "pr-10", "e91246c9",
        run_fn=_gh_branch(
            {"e91246c9": [_cancelled()]},
            [_later("e91246c9", "cancelled", "2026-10-01T02:15:24Z"),
             _later("0ld00000", "success", "2026-10-01T01:00:00Z")],
        ),
    )

    assert got.state == merge_ci.FAILURE
    assert got.next_red is None
    assert got.url == "https://run/1"


def test_a_cancelled_run_whose_successor_is_running_is_pending():
    """The last merge's own wait then keeps polling until the successor
    concludes."""
    got = merge_ci.verdict(
        Path("."), "pr-10", "e91246c9",
        run_fn=_gh_branch(
            {"e91246c9": [_cancelled()]},
            [_later("f915bc22", None, "2026-10-01T03:46:12Z", status="in_progress")],
        ),
    )

    assert got.state == merge_ci.PENDING


def test_a_real_failure_beside_a_cancelled_run_is_failed_without_a_lookup():
    """음성 -- one genuinely red check decides the commit."""
    queries: list = []
    got = merge_ci.verdict(
        Path("."), "pr-10", "e91246c9",
        run_fn=_gh_branch(
            {"e91246c9": [_cancelled(), _row("test (engine)", "failure")]},
            [_later("f915bc22", "success", "2026-10-01T03:46:12Z")],
            queries=queries,
        ),
    )

    assert got.state == merge_ci.FAILURE
    assert queries == []


def test_render_names_the_run_that_superseded_a_cancelled_one():
    text = merge_ci.render([
        merge_ci.MergeCiVerdict("pr-10", "e91246c9aa", merge_ci.SUPERSEDED,
                                superseded_by="f915bc2277"),
    ])

    assert "FAILED" not in text
    assert "superseded" in text
    assert "f915bc22" in text


# ── verdict: the wait ───────────────────────────────────────────────────


def test_the_wait_polls_until_a_pending_run_concludes():
    """양성 -- the last merge's run is still going when the run ends, which
    is the whole reason `wait_s` exists."""
    answers = [
        [_row("test (engine)", None, status="in_progress")],
        [_row("test (engine)", None, status="in_progress")],
        [_row("test (engine)", "failure")],
    ]
    clock = [0.0]

    def _run(cmd, workdir, *, timeout=0, retries=0):
        return 0, json.dumps(answers.pop(0)), ""

    got = merge_ci.verdict(
        Path("."), "pr-6", "eee55555",
        wait_s=100, poll_s=10, run_fn=_run,
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )

    assert got.state == merge_ci.FAILURE
    assert answers == []


def test_the_wait_gives_up_and_reports_pending_rather_than_hanging():
    """음성 -- an exhausted wait must still return, and must return the
    honest 'still running' rather than a guess."""
    clock = [0.0]

    got = merge_ci.verdict(
        Path("."), "pr-6", "fff66666",
        wait_s=30, poll_s=10,
        run_fn=_gh({"fff66666": [_row("test (engine)", None, status="queued")]}),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )

    assert got.state == merge_ci.PENDING


def test_no_wait_reads_once():
    calls: list[str] = []

    merge_ci.verdict(
        Path("."), "pr-6", "ggg77777", wait_s=0,
        run_fn=_gh({"ggg77777": [_row("t", None, status="queued")]}, calls=calls),
        sleep_fn=lambda s: (_ for _ in ()).throw(AssertionError("must not sleep")),
    )

    assert calls == ["ggg77777"]


# ── collect: only the last merge is waited for ──────────────────────────


def _workflows(answer):
    """A `_shell.run` stand-in answering `gh workflow list` with `answer`,
    a list of workflow states, or failing outright when it is `None`."""

    def _run(cmd, workdir, *, timeout=0, retries=0):
        assert cmd[:3] == ["gh", "workflow", "list"]
        if answer is None:
            return 1, "", "HTTP 502"
        return 0, json.dumps([{"name": f"w{i}", "state": st} for i, st in enumerate(answer)]), ""

    return _run


def _waits(workflows, wait_s=900):
    waited: list[tuple[str, float]] = []

    def _fake_verdict(workdir, stage_name, sha, *, wait_s, **kwargs):
        waited.append((stage_name, wait_s))
        return merge_ci.MergeCiVerdict(stage_name, sha, merge_ci.SUCCESS)

    original = merge_ci.verdict
    merge_ci.verdict = _fake_verdict
    try:
        merge_ci.collect(
            Path("."),
            [_Outcome(_Tail("pr-1", "a" * 8)),
             _Outcome(_Tail("pr-2", "b" * 8)),
             _Outcome(_Tail("pr-3", "c" * 8))],
            wait_s=wait_s,
            run_fn=_workflows(workflows),
        )
    finally:
        merge_ci.verdict = original
    return waited


def test_only_the_last_merge_is_waited_for():
    """Every earlier unit's run finished while later units were still being
    developed, so spending the wait on them would buy nothing."""
    assert _waits(["active", "disabled_manually"]) == [("pr-1", 0.0), ("pr-2", 0.0), ("pr-3", 900)]


def test_no_wait_when_every_workflow_is_turned_off():
    """project-d turned its workflows off (2026-10-06): no run would
    ever come, and the finished run sat out all 1200s for `no run found`."""
    assert _waits(["disabled_manually", "disabled_inactivity"]) == [
        ("pr-1", 0.0), ("pr-2", 0.0), ("pr-3", 0.0),
    ]
    assert _waits([]) == [("pr-1", 0.0), ("pr-2", 0.0), ("pr-3", 0.0)]


def test_an_unanswered_workflow_list_keeps_the_wait():
    """음성 -- `gh` failing says nothing about the workflows."""
    assert _waits(None)[-1] == ("pr-3", 900)


def test_units_that_never_merged_are_skipped():
    """음성 -- a blocked unit has no merge commit, and inventing a verdict
    for one would report a merge that never happened."""
    got = merge_ci.collect(
        Path("."),
        [_Outcome(None), _Outcome(_Tail("pr-2", None))],
        wait_s=0,
    )

    assert got == []


# ── render ──────────────────────────────────────────────────────────────


def test_render_names_the_failing_check_and_its_run():
    text = merge_ci.render([
        merge_ci.MergeCiVerdict("pr-6", "abc12345def", merge_ci.FAILURE,
                                ("test (engine)",), "https://run/9"),
    ])

    assert "pr-6" in text
    assert "test (engine)" in text
    assert "abc12345" in text
    assert "https://run/9" in text


def test_render_says_so_when_nothing_merged():
    assert "nothing to read" in merge_ci.render([])


def test_build_never_raises():
    """A teardown report that dies takes the run's exit code with it."""

    class _Exploding:
        @property
        def tail(self):
            raise RuntimeError("boom")

    text = merge_ci.build(Path("."), [_Exploding()], wait_s=0)

    assert "could not be read" in text
