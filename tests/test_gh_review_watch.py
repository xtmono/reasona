import json

from reasona import gh_review_watch as watch


# --- parse_ci -------------------------------------------------------------------

def _commit(rollup_state, contexts=None, page_info=None):
    contexts_conn = {"nodes": contexts or []}
    if page_info is not None:
        contexts_conn["pageInfo"] = page_info
    return {
        "commits": {
            "nodes": [{
                "commit": {
                    "oid": "abc123",
                    "statusCheckRollup": {
                        "state": rollup_state,
                        "contexts": contexts_conn,
                    },
                },
            }],
        },
    }


def test_parse_ci_success_is_passing():
    assert watch.parse_ci(_commit("SUCCESS"))["state"] == "passing"


def test_parse_ci_failure_is_failing_with_names():
    contexts = [{"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"}]
    result = watch.parse_ci(_commit("FAILURE", contexts))
    assert result["state"] == "failing"
    assert result["failing_checks"] == ["lint"]


def test_parse_ci_failure_with_no_contexts_falls_back_to_rollup_label():
    result = watch.parse_ci(_commit("FAILURE"))
    assert result["state"] == "failing"
    assert result["failing_checks"] == ["<rollup=FAILURE>"]


def test_parse_ci_pending():
    assert watch.parse_ci(_commit("PENDING"))["state"] == "pending"


def test_parse_ci_no_commits_is_unknown():
    assert watch.parse_ci({"commits": {"nodes": []}})["state"] == "unknown"


def test_parse_ci_no_ci_configured_is_treated_as_passing():
    pr_data = {
        "commits": {"nodes": [{"commit": {"oid": "x", "statusCheckRollup": {"state": None, "contexts": {"nodes": []}}}}]},
    }
    assert watch.parse_ci(pr_data)["state"] == "passing"


def test_parse_ci_pending_check_run_is_pending_not_failing():
    contexts = [{"__typename": "CheckRun", "name": "slow-job", "status": "IN_PROGRESS", "conclusion": ""}]
    result = watch.parse_ci(_commit("PENDING", contexts))
    assert result["pending_checks"] == ["slow-job"]
    assert result["failing_checks"] == []


# --- parse_ci: a check from a workflow someone turned off ------------------------

def _run_of(workflow_state):
    return {"checkSuite": {"workflowRun": {"databaseId": 1, "workflow": {"state": workflow_state}}}}


def test_a_disabled_workflows_failed_check_does_not_gate():
    """An Actions quota run that never started stays on the head as FAILURE
    after the workflow is disabled, and no new run will ever replace it."""
    contexts = [
        {"__typename": "CheckRun", "name": "changes", "status": "COMPLETED", "conclusion": "FAILURE",
         **_run_of("DISABLED_MANUALLY")},
        {"__typename": "CheckRun", "name": "rust-ci", "status": "COMPLETED", "conclusion": "SKIPPED",
         **_run_of("DISABLED_MANUALLY")},
    ]
    result = watch.parse_ci(_commit("FAILURE", contexts))
    assert result["state"] == "passing"
    assert result["failing_checks"] == []
    assert result["contexts"] == []


def test_an_active_workflows_failed_check_still_gates():
    contexts = [
        {"__typename": "CheckRun", "name": "changes", "status": "COMPLETED", "conclusion": "FAILURE",
         **_run_of("ACTIVE")},
    ]
    result = watch.parse_ci(_commit("FAILURE", contexts))
    assert result["state"] == "failing"
    assert result["failing_checks"] == ["changes"]


def test_the_checks_left_beside_a_disabled_workflow_decide_the_state():
    disabled = {"__typename": "CheckRun", "name": "changes", "status": "COMPLETED", "conclusion": "FAILURE",
                **_run_of("DISABLED_MANUALLY")}
    pending = {"__typename": "CheckRun", "name": "review", "status": "IN_PROGRESS", "conclusion": "",
               **_run_of("ACTIVE")}
    external = {"__typename": "CheckRun", "name": "external", "status": "COMPLETED", "conclusion": "FAILURE"}
    legacy = {"__typename": "StatusContext", "context": "legacy", "state": "ERROR"}

    assert watch.parse_ci(_commit("FAILURE", [disabled, pending]))["state"] == "pending"
    assert watch.parse_ci(_commit("FAILURE", [disabled, external]))["failing_checks"] == ["external"]
    assert watch.parse_ci(_commit("FAILURE", [disabled, legacy]))["state"] == "failing"


def test_a_truncated_walk_keeps_the_rollup_despite_a_disabled_workflow():
    """The rollup counts contexts past the page cap that this walk never
    read; a red one among them must not be recomputed away."""
    contexts = [
        {"__typename": "CheckRun", "name": "changes", "status": "COMPLETED", "conclusion": "FAILURE",
         **_run_of("DISABLED_MANUALLY")},
    ]
    result = watch.parse_ci(_commit("FAILURE", contexts, page_info={"hasNextPage": True}))
    assert result["state"] == "failing"


# --- parse_ci: ci["contexts"] -----------------------------------------------------

def _check_run(name, status="COMPLETED", conclusion="SUCCESS", **extra):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, **extra}


def _status_context(context, state, **extra):
    return {"__typename": "StatusContext", "context": context, "state": state, **extra}


def test_context_entries_carry_isrequired_true_false_or_absent():
    contexts = [
        _check_run("changes", isRequired=True),
        _check_run("labeler", isRequired=False),
        _check_run("no-answer"),
    ]
    entries = watch.parse_ci(_commit("SUCCESS", contexts))["contexts"]
    assert entries[0]["required"] is True
    assert entries[1]["required"] is False
    assert "required" not in entries[2]


def test_status_context_entry_uses_context_name_state_and_no_producer():
    contexts = [_status_context("legacy", "SUCCESS")]
    entry = watch.parse_ci(_commit("SUCCESS", contexts))["contexts"][0]
    assert entry == {"name": "legacy", "ok": True, "producer": None}


def test_check_run_producer_is_check_suite_app_id_or_none():
    with_app = _check_run("changes", checkSuite={"app": {"databaseId": 15368}})
    no_suite = _check_run("labeler")
    no_app = _check_run("linter", checkSuite={"app": None})
    entries = watch.parse_ci(_commit("SUCCESS", [with_app, no_suite, no_app]))["contexts"]
    assert entries[0]["producer"] == 15368
    assert entries[1]["producer"] is None
    assert entries[2]["producer"] is None
    assert all("producer" in e for e in entries)


def test_check_run_ok_enumeration():
    ok_conclusions = ("SUCCESS", "NEUTRAL", "SKIPPED")
    fail_conclusions = ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE")
    for conclusion in ok_conclusions:
        contexts = [_check_run("c", conclusion=conclusion)]
        assert watch.parse_ci(_commit("SUCCESS", contexts))["contexts"][0]["ok"] is True
    for conclusion in fail_conclusions:
        contexts = [_check_run("c", conclusion=conclusion)]
        assert watch.parse_ci(_commit("FAILURE", contexts))["contexts"][0]["ok"] is False


def test_check_run_not_completed_is_never_ok():
    contexts = [_check_run("c", status="IN_PROGRESS", conclusion="SUCCESS")]
    assert watch.parse_ci(_commit("PENDING", contexts))["contexts"][0]["ok"] is False


def test_status_context_ok_enumeration():
    for state in ("EXPECTED", "PENDING", "ERROR", "FAILURE"):
        contexts = [_status_context("c", state)]
        assert watch.parse_ci(_commit("FAILURE", contexts))["contexts"][0]["ok"] is False
    contexts = [_status_context("c", "SUCCESS")]
    assert watch.parse_ci(_commit("SUCCESS", contexts))["contexts"][0]["ok"] is True


def test_unpublished_conclusion_or_state_is_not_ok():
    contexts = [_check_run("c", conclusion=None)]
    assert watch.parse_ci(_commit("FAILURE", contexts))["contexts"][0]["ok"] is False
    contexts = [_status_context("c", None)]
    assert watch.parse_ci(_commit("FAILURE", contexts))["contexts"][0]["ok"] is False


def test_skipped_and_stale_stay_out_of_failing_and_pending():
    contexts = [_check_run("skipped-job", conclusion="SKIPPED"), _check_run("stale-job", conclusion="STALE")]
    result = watch.parse_ci(_commit("SUCCESS", contexts))
    assert [e["ok"] for e in result["contexts"]] == [True, False]
    assert result["failing_checks"] == []
    assert result["pending_checks"] == []


def test_contexts_do_not_move_existing_verdict_fields():
    contexts = [_check_run("changes", isRequired=True, checkSuite={"app": {"databaseId": 1}})]
    result = watch.parse_ci(_commit("SUCCESS", contexts))
    assert result["state"] == "passing"
    assert result["failing_checks"] == []
    assert result["failing_details"] == []
    assert result["pending_checks"] == []
    assert result["head_sha"] == "abc123"


def test_no_contexts_yields_empty_contexts_list():
    result = watch.parse_ci(_commit("SUCCESS"))
    assert result["contexts"] == []


# --- parse_ci: ci["contexts_truncated"] --------------------------------------------

def test_no_pageinfo_at_all_is_not_truncated():
    """A hand-built double, or a snapshot stored before this walk existed,
    carries no `pageInfo` -- it must read as not truncated, not as unknown."""
    result = watch.parse_ci(_commit("SUCCESS"))
    assert result["contexts_truncated"] is False


def test_exhausted_full_page_is_not_truncated():
    """100 nodes with `hasNextPage` false is EXHAUSTED, not truncated --
    reading a page length of 100 as truncation is the boundary this PR
    exists to avoid re-introducing."""
    contexts = [_check_run(f"c{i}") for i in range(100)]
    result = watch.parse_ci(_commit("SUCCESS", contexts, page_info={"hasNextPage": False, "endCursor": "x"}))
    assert result["contexts_truncated"] is False


def test_hasnextpage_true_on_final_pageinfo_is_truncated():
    """The walk's own final `pageInfo` (as `_paginate()` returns it after
    hitting its 50-page cap) still reads `hasNextPage: True` -- that is
    exactly the residue `contexts_truncated` exists to mark."""
    contexts = [_check_run("c")]
    result = watch.parse_ci(_commit("SUCCESS", contexts, page_info={"hasNextPage": True, "endCursor": "y"}))
    assert result["contexts_truncated"] is True


# --- parse_compliance_review -----------------------------------------------------

def _comment(body, login="claude", typename="Bot", created="2026-01-01T00:00:00Z"):
    return {"databaseId": 1, "createdAt": created, "body": body, "author": {"__typename": typename, "login": login}}


def test_compliance_missing_when_no_marker_matches():
    assert watch.parse_compliance_review([])["state"] == "missing"


def test_compliance_reads_the_heading_the_workflow_posts():
    """The heading a `Reasona - Compliance Review` workflow tells its
    reviewer to post. No repository's name is part of it."""
    body = "### Reasona - Compliance Review\n\nNo rule violations.\n\nVERDICT: FAIL"
    assert watch.parse_compliance_review([_comment(body)])["state"] == "fail"


def test_compliance_ignores_a_bugbot_comment_with_a_verdict():
    body = "### Reasona - Bugbot Analysis\n\nVERDICT: FAIL"
    assert watch.parse_compliance_review([_comment(body)])["state"] == "missing"


def test_compliance_result_block_pass():
    body = "prose\n=== compliance RESULT ===\nVERDICT: PASS\n=== END ===\nReasona - Compliance Review"
    result = watch.parse_compliance_review([_comment(body)])
    assert result["state"] == "pass"


def test_compliance_result_block_fail():
    body = "Reasona - Compliance Review\n=== compliance RESULT ===\nVERDICT: FAIL\n=== END ==="
    assert watch.parse_compliance_review([_comment(body)])["state"] == "fail"


def test_compliance_bare_verdict_line_fail_outranks_bold_pass_elsewhere():
    """A per-criterion table cell like `**PASS**` earlier in the body must
    not flip a bare trailing `VERDICT: FAIL` line."""
    body = "Reasona - Compliance Review\n| commits | **PASS** |\nVERDICT: FAIL\n"
    assert watch.parse_compliance_review([_comment(body)])["state"] == "fail"


def test_compliance_heuristic_pass_lgtm():
    body = "Reasona - Compliance Review\nLGTM"
    assert watch.parse_compliance_review([_comment(body)])["state"] == "pass"


def test_compliance_heuristic_fail_bold():
    body = "Reasona - Compliance Review\nVerdict: **FAIL** -- 2 blocking"
    assert watch.parse_compliance_review([_comment(body)])["state"] == "fail"


def test_compliance_marker_present_but_no_verdict_is_missing():
    body = "Reasona - Compliance Review\nstill working on it..."
    assert watch.parse_compliance_review([_comment(body)])["state"] == "missing"


def test_compliance_uses_the_latest_comment_by_created_at():
    old = _comment("Reasona - Compliance Review\nVERDICT: FAIL", created="2026-01-01T00:00:00Z")
    new = _comment("Reasona - Compliance Review\nVERDICT: PASS", created="2026-01-02T00:00:00Z")
    assert watch.parse_compliance_review([old, new])["state"] == "pass"


def test_compliance_in_progress_placeholder_does_not_erase_earlier_real_fail():
    """Real incident (a PR, 2026-08-22): a re-review round posts a
    `... round N in progress` placeholder -- matching the marker, but with
    no VERDICT of its own -- before its own result exists. The earlier
    round's real FAIL must still be reported, not overwritten by
    `state: "missing"`."""
    fail = _comment("Reasona - Compliance Review\nVERDICT: FAIL", created="2026-08-22T02:08:01Z")
    in_progress = _comment(
        "Reasona - Compliance Review -- round 2 in progress\n- [x] Round-cap check",
        created="2026-08-22T02:45:25Z",
    )
    result = watch.parse_compliance_review([fail, in_progress])
    assert result["state"] == "fail"
    assert result["round_in_progress"] is True


def test_compliance_no_round_in_progress_when_latest_has_the_verdict():
    only = _comment("Reasona - Compliance Review\nVERDICT: PASS")
    result = watch.parse_compliance_review([only])
    assert result["state"] == "pass"
    assert result["round_in_progress"] is False


def test_compliance_missing_state_also_reports_round_in_progress_false():
    result = watch.parse_compliance_review([])
    assert result["round_in_progress"] is False


def test_compliance_bot_authored_wins_over_body_only_match():
    """A non-bot account whose body happens to contain the marker text
    must not outrank an actual bot-authored artefact."""
    fake = _comment("Reasona - Compliance Review\nVERDICT: FAIL", login="random-user", typename="User")
    real = _comment("Reasona - Compliance Review\nVERDICT: PASS", login="claude", typename="Bot")
    result = watch.parse_compliance_review([fake, real])
    assert result["state"] == "pass"


def test_compliance_non_bot_comment_counts_under_its_heading():
    body = "### Reasona - Compliance Review\n\nVERDICT: FAIL"
    result = watch.parse_compliance_review([_comment(body, login="random-user", typename="User")])
    assert result["state"] == "fail"


def test_compliance_ignores_reasona_own_reply():
    """reasona answers a compliance FAIL with `Re: [Compliance Review](...)
    -- fixed in <sha>`. Its bullets are written by a model and may hold
    `**FAIL**`; the reply is not a verdict."""
    body = (
        "Re: [Compliance Review](https://github.com/o/r/pull/1#issuecomment-9) -- fixed in abc1234:\n\n"
        "- Return **FAIL** when the token is empty"
    )
    result = watch.parse_compliance_review([_comment(body, login="operator", typename="User")])
    assert result["state"] == "missing"


def test_compliance_ignores_a_person_mentioning_it_in_prose():
    body = "The compliance review looks fine to me. LGTM"
    result = watch.parse_compliance_review([_comment(body, login="random-user", typename="User")])
    assert result["state"] == "missing"


# --- parse_bugbot_analysis --------------------------------------------------------

def _review(body, login="github-actions", typename="Bot", submitted="2026-01-01T00:00:00Z", state="COMMENTED"):
    return {
        "databaseId": 2, "state": state, "submittedAt": submitted, "body": body,
        "author": {"__typename": typename, "login": login},
    }


def test_bugbot_missing_when_no_marker():
    assert watch.parse_bugbot_analysis([], [])["state"] == "missing"


def test_bugbot_clean_header():
    result = watch.parse_bugbot_analysis([_review("## 🟢 [Claude] BugBot Analysis\nNo bugs found.")], [])
    assert result["state"] == "clean"


def test_bugbot_found_header():
    result = watch.parse_bugbot_analysis([_review("## 🔴 BugBot Analysis\n### Detailed findings\n1. issue")], [])
    assert result["state"] == "found"


def test_bugbot_clean_phrase_not_flipped_by_the_word_findings():
    """'Notable observations / findings' in a clean body must not trigger
    FOUND via a bare 'findings' token."""
    body = "BugBot Analysis\nNo bugs found. Notable observations / findings: none."
    assert watch.parse_bugbot_analysis([_review(body)], [])["state"] == "clean"


def test_bugbot_quantitative_found_phrase():
    assert watch.parse_bugbot_analysis([_review("BugBot Analysis\n3 bugs found")], [])["state"] == "found"


def test_bugbot_dismissed_review_is_ignored():
    dismissed = _review("## 🔴 BugBot Analysis\n### Detailed findings\n1. x", state="DISMISSED")
    assert watch.parse_bugbot_analysis([dismissed], [])["state"] == "missing"


def test_bugbot_also_matches_issue_comments_not_just_reviews():
    comment = _comment("## 🟢 [Claude] BugBot Analysis\nNo bugs found.", login="claude", typename="Bot")
    assert watch.parse_bugbot_analysis([], [comment])["state"] == "clean"


def test_bugbot_submitted_at_is_populated():
    result = watch.parse_bugbot_analysis([_review("## 🟢 [Claude] BugBot Analysis\nNo bugs found.")], [])
    assert result["submitted_at"] == "2026-01-01T00:00:00Z"


# --- classify() decision tree -----------------------------------------------------

def _snap(ci="passing", compliance="pass", bugbot="clean"):
    return {
        "ci": {"state": ci}, "compliance": {"state": compliance}, "bugbot": {"state": bugbot},
    }


def test_classify_terminal_when_all_three_pass():
    assert watch.classify(_snap()) == "terminal"


def test_classify_ci_failing_is_actionable_regardless_of_bots():
    assert watch.classify(_snap(ci="failing", compliance="missing", bugbot="missing")) == "actionable"


def test_classify_ci_pending_is_continue_even_if_bots_would_be_actionable():
    """CI must gate the bot artefacts -- a stale artefact from a prior head
    SHA could otherwise mis-classify while CI is still in flight."""
    assert watch.classify(_snap(ci="pending", compliance="fail", bugbot="found")) == "continue"


def test_classify_compliance_fail_is_actionable():
    assert watch.classify(_snap(compliance="fail")) == "actionable"


def test_classify_bugbot_found_is_actionable():
    assert watch.classify(_snap(bugbot="found")) == "actionable"


def test_classify_missing_bot_artefact_is_continue():
    assert watch.classify(_snap(compliance="missing")) == "continue"
    assert watch.classify(_snap(bugbot="missing")) == "continue"


# --- classify() with `configured` (a gate this target repo has no workflow for) ---

def test_classify_missing_is_continue_when_the_gate_IS_configured():
    """Default behavior, and the explicit case -- unchanged from the
    unqualified test above."""
    configured = {"compliance": True, "bugbot": True}
    assert watch.classify(_snap(compliance="missing"), configured=configured) == "continue"
    assert watch.classify(_snap(bugbot="missing"), configured=configured) == "continue"


def test_classify_missing_is_terminal_when_the_gate_is_NOT_configured():
    """A repo with no workflow that could ever post this artefact must not
    wait on it forever -- `missing` from an unconfigured gate is treated
    the same way CI's own `rollup_state is None and not contexts` case
    already is (`parse_ci()`'s "no CI configured -> passing")."""
    configured = {"compliance": False, "bugbot": True}
    assert watch.classify(_snap(compliance="missing"), configured=configured) == "terminal"
    configured = {"compliance": True, "bugbot": False}
    assert watch.classify(_snap(bugbot="missing"), configured=configured) == "terminal"
    configured = {"compliance": False, "bugbot": False}
    assert watch.classify(_snap(compliance="missing", bugbot="missing"), configured=configured) == "terminal"


def test_classify_a_configured_gates_real_verdict_still_governs_even_when_unconfigured_elsewhere():
    """`configured=False` only changes what `missing` means -- a REAL fail/
    found verdict from a gate that DID post one is still actionable,
    whether or not the other gate is configured."""
    configured = {"compliance": True, "bugbot": False}
    assert watch.classify(_snap(compliance="fail", bugbot="missing"), configured=configured) == "actionable"


# --- take_snapshot / fetch_snapshot_raw (mocked gh) -------------------------------

def test_take_snapshot_raises_on_a_closed_pr(tmp_path, monkeypatch):
    def _fake_run(args, work_dir, timeout=None):
        payload = {"data": {"repository": {"pullRequest": {
            "state": "MERGED", "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "reviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "commits": {"nodes": []},
        }}}}
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    try:
        watch.take_snapshot("o", "r", 1, tmp_path)
        assert False, "expected FetchError"
    except watch.FetchError as exc:
        assert "pr not open" in str(exc)


def test_take_snapshot_terminal_end_to_end(tmp_path, monkeypatch):
    def _fake_run(args, work_dir, timeout=None):
        payload = {"data": {"repository": {"pullRequest": {
            "state": "OPEN",
            "comments": {"nodes": [_comment("Reasona - Compliance Review\nVERDICT: PASS")], "pageInfo": {"hasNextPage": False}},
            "reviews": {"nodes": [_review("## 🟢 [Claude] BugBot Analysis\nNo bugs found.")], "pageInfo": {"hasNextPage": False}},
            **_commit("SUCCESS"),
        }}}}
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    snap = watch.take_snapshot("o", "r", 1, tmp_path)
    assert watch.classify(snap) == "terminal"


# --- a gate run that finished without a verdict ----------------------------------

GATE_START = "2026-10-29T02:55:42Z"
BEFORE_START = "2026-10-29T02:00:00Z"
AFTER_START = "2026-10-29T02:58:00Z"


def _gate_check(workflow, status="COMPLETED", started=GATE_START, run_id=77):
    return _check_run(
        "review-job", status=status, conclusion="SUCCESS" if status == "COMPLETED" else None,
        startedAt=started,
        checkSuite={"app": {"databaseId": 15368}, "workflowRun": {
            "databaseId": run_id, "workflow": {"name": workflow, "state": "ACTIVE"},
        }},
    )


def _snapshot_of(tmp_path, monkeypatch, *, comments=(), reviews=(), contexts=(), rollup="SUCCESS"):
    def _fake_run(args, work_dir, timeout=None):
        payload = {"data": {"repository": {"pullRequest": {
            "state": "OPEN",
            "comments": {"nodes": list(comments), "pageInfo": {"hasNextPage": False}},
            "reviews": {"nodes": list(reviews), "pageInfo": {"hasNextPage": False}},
            **_commit(rollup, list(contexts)),
        }}}}
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    return watch.take_snapshot("o", "r", 1, tmp_path)


COMPLIANCE_PASS = "### Reasona - Compliance Review\nVERDICT: PASS"
BUGBOT_CLEAN = "## 🟢 [Claude] BugBot Analysis\nNo bugs found."


def test_a_finished_compliance_run_with_only_an_older_verdict_has_no_verdict(tmp_path, monkeypatch):
    """The run's own report never posted; the PASS on the page predates the
    run, so it is a verdict on some earlier head."""
    snap = _snapshot_of(
        tmp_path, monkeypatch,
        comments=[_comment(COMPLIANCE_PASS, created=BEFORE_START)],
        reviews=[_review(BUGBOT_CLEAN)],
        contexts=[_gate_check("Reasona - Compliance Review")],
    )
    assert snap["compliance"]["state"] == "no_verdict"
    assert snap["compliance"]["run_id"] == "77"
    assert watch.classify(snap) == "no_verdict"


def test_a_finished_compliance_run_with_its_own_verdict_passes(tmp_path, monkeypatch):
    snap = _snapshot_of(
        tmp_path, monkeypatch,
        comments=[_comment(COMPLIANCE_PASS, created=AFTER_START)],
        reviews=[_review(BUGBOT_CLEAN)],
        contexts=[_gate_check("Reasona - Compliance Review")],
    )
    assert snap["compliance"]["state"] == "pass"
    assert watch.classify(snap) == "terminal"


def test_a_verdict_edited_after_the_run_started_counts_as_that_runs(tmp_path, monkeypatch):
    """A workflow may keep one comment and rewrite it each run."""
    comment = {**_comment(COMPLIANCE_PASS, created=BEFORE_START), "lastEditedAt": AFTER_START}
    snap = _snapshot_of(
        tmp_path, monkeypatch, comments=[comment], reviews=[_review(BUGBOT_CLEAN)],
        contexts=[_gate_check("Reasona - Compliance Review")],
    )
    assert snap["compliance"]["state"] == "pass"


def test_a_compliance_run_still_in_progress_keeps_waiting(tmp_path, monkeypatch):
    snap = _snapshot_of(
        tmp_path, monkeypatch, reviews=[_review(BUGBOT_CLEAN)],
        contexts=[_gate_check("Reasona - Compliance Review", status="IN_PROGRESS")], rollup="PENDING",
    )
    assert snap["compliance"]["state"] == "missing"
    assert watch.classify(snap) == "continue"


def test_a_finished_bugbot_run_without_its_report_has_no_verdict(tmp_path, monkeypatch):
    snap = _snapshot_of(
        tmp_path, monkeypatch,
        comments=[_comment(COMPLIANCE_PASS, created=AFTER_START)],
        reviews=[_review(BUGBOT_CLEAN, submitted=BEFORE_START)],
        contexts=[_gate_check("Reasona - Compliance Review"), _gate_check("Reasona - Bugbot Analysis", run_id=78)],
    )
    assert snap["compliance"]["state"] == "pass"
    assert snap["bugbot"]["state"] == "no_verdict"
    assert snap["bugbot"]["run_id"] == "78"
    assert watch.classify(snap) == "no_verdict"


def test_a_workflow_outside_the_naming_contract_scopes_nothing(tmp_path, monkeypatch):
    snap = _snapshot_of(
        tmp_path, monkeypatch,
        comments=[_comment(COMPLIANCE_PASS, created=BEFORE_START)], reviews=[_review(BUGBOT_CLEAN)],
        contexts=[_gate_check("Compliance Review")],
    )
    assert snap["compliance"]["state"] == "pass"


def test_classify_a_real_finding_outranks_the_other_gates_missing_verdict():
    assert watch.classify(_snap(compliance="fail", bugbot="no_verdict")) == "actionable"
    assert watch.classify(_snap(compliance="no_verdict", bugbot="found")) == "actionable"


def test_classify_no_verdict_waits_while_ci_is_still_pending():
    assert watch.classify(_snap(ci="pending", compliance="no_verdict")) == "continue"


def test_split_repo_rejects_a_malformed_string():
    import pytest
    with pytest.raises(ValueError):
        watch.split_repo("not-a-repo-string")


# --- _paginate (mocked gh) ----------------------------------------------------------

def _page_response(kind, nodes, has_next, cursor="c"):
    return 0, json.dumps({"data": {"repository": {"pullRequest": {
        kind: {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}},
    }}}}), ""


def test_paginate_walks_pages_until_exhausted(tmp_path, monkeypatch):
    pages = [_page_response("comments", [{"n": 2}], True, "c2"), _page_response("comments", [{"n": 3}], False)]

    def _fake_run(args, work_dir, timeout=None):
        return pages.pop(0)

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    nodes, page = watch._paginate(
        "o", "r", 1, tmp_path, watch.MORE_COMMENTS_QUERY,
        {"nodes": [{"n": 1}], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}, "comments",
    )
    assert nodes == [{"n": 1}, {"n": 2}, {"n": 3}]
    assert page["hasNextPage"] is False


def test_paginate_stops_at_cap_with_hasnextpage_still_true(tmp_path, monkeypatch):
    """The 50-page cap this generalization must not move: a connection
    that never runs out keeps walking exactly 50 follow-up pages, and its
    returned `pageInfo` still says more remain."""
    def _fake_run(args, work_dir, timeout=None):
        return _page_response("comments", [{}], True, "same")

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    nodes, page = watch._paginate(
        "o", "r", 1, tmp_path, watch.MORE_COMMENTS_QUERY,
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c0"}}, "comments",
    )
    assert len(nodes) == 50
    assert page["hasNextPage"] is True


def test_paginate_raises_fetcherror_on_failed_page(tmp_path, monkeypatch):
    def _fake_run(args, work_dir, timeout=None):
        return 1, "", "502 Bad Gateway"

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    try:
        watch._paginate(
            "o", "r", 1, tmp_path, watch.MORE_COMMENTS_QUERY,
            {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c0"}}, "comments",
        )
        assert False, "expected FetchError"
    except watch.FetchError:
        pass


def test_paginate_uses_custom_extractor_for_a_nested_connection(tmp_path, monkeypatch):
    """`contexts` sits under `commits.nodes[].commit.statusCheckRollup`,
    not directly on `pullRequest` -- the shape the generalized
    `_paginate()` must reach via `extract=` rather than its `kind`
    default."""
    def _fake_run(args, work_dir, timeout=None):
        return 0, json.dumps({"data": {"repository": {"pullRequest": {
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {
                "contexts": {"nodes": [{"name": "second"}], "pageInfo": {"hasNextPage": False, "endCursor": "x"}},
            }}}]},
        }}}}), ""

    monkeypatch.setattr(watch, "run_gh", _fake_run)
    nodes, page = watch._paginate(
        "o", "r", 1, tmp_path, watch.MORE_CONTEXTS_QUERY,
        {"nodes": [{"name": "first"}], "pageInfo": {"hasNextPage": True, "endCursor": "c0"}}, "contexts",
        extract=watch._contexts_connection,
    )
    assert nodes == [{"name": "first"}, {"name": "second"}]
    assert page["hasNextPage"] is False


# --- fetch_snapshot_raw: contexts pagination (mocked gh) -----------------------------

def _dispatch_by_query(snapshot_payload, *, contexts_pages=(), comments_pages=(), reviews_pages=()):
    """Routes a `watch.run_gh(args, ...)` call to the scripted page queue
    matching which connection's `MORE_*_QUERY` the call names -- the
    initial `SNAPSHOT_QUERY` call (no `after=` argument) always returns
    `snapshot_payload`, and each follow-up call consumes its queue in
    order, one call per page."""
    queues = {
        "contexts": list(contexts_pages), "comments": list(comments_pages), "reviews": list(reviews_pages),
    }

    def _fake(args, work_dir, timeout=None):
        query = next(a for a in args if a.startswith("query="))
        if not any(a.startswith("after=") for a in args):
            return 0, json.dumps(snapshot_payload), ""
        for kind in queues:
            if f"{kind}(first: 100, after:" in query:
                return queues[kind].pop(0)
        raise AssertionError(f"unrouted follow-up query: {query[:80]}")

    return _fake


def _contexts_page(nodes, has_next, cursor="cx"):
    return 0, json.dumps({"data": {"repository": {"pullRequest": {
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "contexts": {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}},
        }}}]},
    }}}}), ""


def _open_pr_payload(*, first_page_contexts, first_page_has_next=True, first_page_cursor="cx", head_sha="abc123",
                     rollup_state="FAILURE"):
    return {"data": {"repository": {"pullRequest": {
        "state": "OPEN",
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "reviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "commits": {"nodes": [{"commit": {
            "oid": head_sha,
            "statusCheckRollup": {
                "state": rollup_state,
                "contexts": {
                    "nodes": first_page_contexts,
                    "pageInfo": {"hasNextPage": first_page_has_next, "endCursor": first_page_cursor},
                },
            },
        }}]},
    }}}}


def test_contexts_connection_paginates_across_pages(tmp_path, monkeypatch):
    """The two-page contexts connection this walk exists for -- every node
    of both pages lands in `ci["contexts"]`, which the unpaginated query
    could not produce."""
    payload = _open_pr_payload(first_page_contexts=[_check_run("first")])
    fake = _dispatch_by_query(payload, contexts_pages=[_contexts_page([_check_run("second")], False)])
    monkeypatch.setattr(watch, "run_gh", fake)

    snap = watch.take_snapshot("o", "r", 1, tmp_path)
    names = [e["name"] for e in snap["ci"]["contexts"]]
    assert names == ["first", "second"]


def test_second_page_fields_and_verdict_effects(tmp_path, monkeypatch):
    """A record on the SECOND page carrying `isRequired` and an app id
    gets the same `required`/`producer` treatment a first-page record
    would (the negative case for a `MORE_CONTEXTS_QUERY` selecting fewer
    fields, where the entry would still exist and still be wrong), and a
    failing/pending check on that same page reaches `failing_checks`
    and `pending_checks` exactly as a first-page one would."""
    second_page = [
        _check_run("required-on-page-2", isRequired=True, checkSuite={"app": {"databaseId": 42}}),
        _check_run("failing-on-page-2", conclusion="FAILURE"),
        _check_run("pending-on-page-2", status="IN_PROGRESS", conclusion=""),
    ]
    payload = _open_pr_payload(first_page_contexts=[_check_run("first", conclusion="FAILURE")])
    fake = _dispatch_by_query(payload, contexts_pages=[_contexts_page(second_page, False)])
    monkeypatch.setattr(watch, "run_gh", fake)

    snap = watch.take_snapshot("o", "r", 1, tmp_path)
    ci = snap["ci"]
    entries = {e["name"]: e for e in ci["contexts"]}
    assert entries["required-on-page-2"]["required"] is True
    assert entries["required-on-page-2"]["producer"] == 42
    assert "failing-on-page-2" in ci["failing_checks"]
    assert "pending-on-page-2" in ci["pending_checks"]
    assert ci["contexts_truncated"] is False


def test_walk_hitting_page_cap_marks_contexts_truncated(tmp_path, monkeypatch):
    payload = _open_pr_payload(first_page_contexts=[_check_run("first")])

    def _fake(args, work_dir, timeout=None):
        if not any(a.startswith("after=") for a in args):
            return 0, json.dumps(payload), ""
        return _contexts_page([_check_run("more")], True, cursor="same")

    monkeypatch.setattr(watch, "run_gh", _fake)
    snap = watch.take_snapshot("o", "r", 1, tmp_path)
    ci = snap["ci"]
    assert ci["contexts_truncated"] is True
    # 1 (initial) + 50 (cap) = 51 records walked
    assert len(ci["contexts"]) == 51


def test_contexts_page_fetch_failure_raises_fetcherror(tmp_path, monkeypatch):
    payload = _open_pr_payload(first_page_contexts=[_check_run("first")])

    def _fake(args, work_dir, timeout=None):
        if not any(a.startswith("after=") for a in args):
            return 0, json.dumps(payload), ""
        return 1, "", "502 Bad Gateway"

    monkeypatch.setattr(watch, "run_gh", _fake)
    try:
        watch.take_snapshot("o", "r", 1, tmp_path)
        assert False, "expected FetchError"
    except watch.FetchError:
        pass


def test_head_sha_stays_first_pages_commit_across_a_moving_head(tmp_path, monkeypatch):
    """`MORE_CONTEXTS_QUERY` re-reads `commits(last: 1)` per page, so a
    push landing mid-walk makes a later page describe a different commit.
    The snapshot's `head_sha` still comes from the FIRST page's commit --
    the existing stale-head guards then see one snapshot on that head."""
    payload = _open_pr_payload(first_page_contexts=[_check_run("first")], head_sha="original-sha")

    def _fake(args, work_dir, timeout=None):
        if not any(a.startswith("after=") for a in args):
            return 0, json.dumps(payload), ""
        return 0, json.dumps({"data": {"repository": {"pullRequest": {
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {
                "contexts": {"nodes": [_check_run("second")], "pageInfo": {"hasNextPage": False, "endCursor": "x"}},
            }}}]},
        }}}}), ""

    monkeypatch.setattr(watch, "run_gh", _fake)
    snap = watch.take_snapshot("o", "r", 1, tmp_path)
    assert snap["head_sha"] == "original-sha"


def test_comments_and_reviews_still_paginate_through_generalized_paginate(tmp_path, monkeypatch):
    """The generalization must not move `comments`/`reviews` behaviour.
    The compliance/bugbot verdicts only exist on the SECOND page here, so
    a `snap` reading them proves both connections were actually walked,
    not just their first page."""
    payload = {"data": {"repository": {"pullRequest": {
        "state": "OPEN",
        "comments": {"nodes": [_comment("hello")], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
        "reviews": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "r1"}},
        **_commit("SUCCESS"),
    }}}}
    fake = _dispatch_by_query(
        payload,
        comments_pages=[_page_response("comments", [_comment("Reasona - Compliance Review\nVERDICT: PASS")], False)],
        reviews_pages=[_page_response("reviews", [_review("## 🟢 [Claude] BugBot Analysis\nNo bugs found.")], False)],
    )
    monkeypatch.setattr(watch, "run_gh", fake)

    snap = watch.take_snapshot("o", "r", 1, tmp_path)
    assert snap["compliance"]["state"] == "pass"
    assert snap["bugbot"]["state"] == "clean"


# --- fetch_required_checks (mocked gh) ---------------------------------------------

def _branch_doc(required_status_checks):
    """The classic source's answer: the branch document, carrying
    `required_status_checks` under `protection` -- the one part of it
    `fetch_required_checks()` reads."""
    return 0, json.dumps({"name": "main", "protected": True, "protection": {
        "enabled": True, "required_status_checks": required_status_checks,
    }}), ""


# A branch with no classic protection, as measured on shared-repo: the
# ruleset-only and unprotected shape alike.
_CLASSIC_NONE = (0, json.dumps({"name": "main", "protected": True, "protection": {
    "enabled": False,
    "required_status_checks": {"enforcement_level": "off", "contexts": [], "checks": []},
}}), "")
_FEATURE_403 = (1, "", "gh: Upgrade to GitHub Pro or make this repository public to enable this feature (HTTP 403)")


def _gh_for(ruleset, classic):
    """Routes a `watch.run_gh(args, ...)` call to a scripted `(rc, out,
    err)` by which of the two required-checks sources `args` names --
    `fetch_required_checks()` always asks both, once each."""
    def _fake(args, work_dir, timeout=None):
        target = args[1]
        if "rules/branches" in target:
            return ruleset
        if target.startswith("repos/o/r/branches/") and "/protection" not in target:
            return classic
        raise AssertionError(f"unexpected gh call: {args}")
    return _fake


def _rule_pages(*pages):
    """`gh api --paginate --slurp` wraps every page of the rulesets
    source in an OUTER array, so a faithful stub is `[[rule, ...],
    [rule, ...]]` -- one argument here per PAGE. `_rule_pages([])` is
    what the real `200 []` answer slurps to: one page, carrying
    nothing."""
    return 0, json.dumps([list(page) for page in pages]), ""


_RULESET_EMPTY = _rule_pages([])  # the "200 []" case: nothing targets this branch


def _rs_rule(*checks):
    """One ruleset `required_status_checks` rule. Each of `checks` is
    either a bare context name (no `integration_id`) or a
    `(context, integration_id)` pair."""
    def _entry(c):
        context, integration_id = c if isinstance(c, tuple) else (c, None)
        entry = {"context": context}
        if integration_id is not None:
            entry["integration_id"] = integration_id
        return entry
    return {"type": "required_status_checks",
            "parameters": {"required_status_checks": [_entry(c) for c in checks]}}


def _classic_checks(*checks):
    def _entry(c):
        context, app_id = c if isinstance(c, tuple) else (c, None)
        entry = {"context": context}
        if app_id is not None:
            entry["app_id"] = app_id
        return entry
    return _branch_doc({"checks": [_entry(c) for c in checks]})


def _classic_contexts(*names):
    return _branch_doc({"contexts": list(names)})


def test_required_checks_ruleset_entry_with_integration_id(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("changes", 15368))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_ruleset_entry_without_integration_id(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule("changes")])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_classic_checks_with_real_app_id(tmp_path, monkeypatch):
    classic = _classic_checks(("changes", 15368))
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_classic_checks_with_null_app_id(tmp_path, monkeypatch):
    classic = _branch_doc({"checks": [{"context": "changes", "app_id": None}]})
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_classic_deprecated_contexts_only(tmp_path, monkeypatch):
    classic = _classic_contexts("changes")
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_classic_checks_wins_over_contexts_in_same_body(tmp_path, monkeypatch):
    classic = _branch_doc({"checks": [{"context": "x"}], "contexts": ["y"]})
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"x": 1}


def test_required_checks_a_rule_only_on_page_two_still_counts(tmp_path, monkeypatch):
    """This plan's own premature pass, reached through the source rather
    than the rollup: a branch whose ONLY `required_status_checks` rule
    sits on page 2 requires that check exactly as much as page 1 would,
    and a read stopping at the first page answers an empty mapping.

    Page 1 also pins the skip that has to come FIRST: a rule of another
    type carries no `parameters` of the shape this source reads, and
    that is an ordinary answer rather than an unreadable one."""
    ruleset = _rule_pages([{"type": "deletion"}], [_rs_rule(("changes", 1))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_identities_are_one_set_across_the_page_boundary(tmp_path, monkeypatch):
    """Both pages carry rules, and the pages are one rule list before
    anything is classified: an identity repeated across the boundary is
    one requirement written twice, and a second producer under the same
    name on the other page is a second requirement."""
    ruleset = _rule_pages(
        [_rs_rule(("changes", 1), ("lint", 9))],
        [_rs_rule(("changes", 1), ("changes", 2))],
    )
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 2, "lint": 1}


def test_required_checks_a_failure_after_page_one_is_never_page_ones_answer(tmp_path, monkeypatch):
    """A half-read source is an unread one. `gh` exits non-zero with page
    1 already on stdout, and the requirement that page carried must not
    become the aggregate -- reading it would restore this plan's own bug
    with a page number attached."""
    ruleset = (1, json.dumps([[_rs_rule(("changes", 1))]]), "gh: Server Error (HTTP 500)")
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_a_malformed_page_after_page_one_is_unreadable(tmp_path, monkeypatch):
    """The same rule for a page that arrives and is not an array at all:
    page 1's `changes` is a partial answer, so the aggregate is `None`."""
    ruleset = (0, json.dumps([[_rs_rule(("changes", 1))], "not-a-page"]), "")
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_rulesets_body_that_does_not_parse_is_unreadable(tmp_path, monkeypatch):
    ruleset = (0, "not json", "")
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_a_ruleset_rule_with_no_parameters_object_is_unreadable(tmp_path, monkeypatch):
    """A `200` matching no row of the normative table is the unreadable
    VALUE, never a raise: the caller falls back to today's behaviour and
    reports it, where an exception would end the whole watch."""
    ruleset = _rule_pages([{"type": "required_status_checks", "parameters": "unexpected"}])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_an_unhashable_ruleset_producer_is_unreadable(tmp_path, monkeypatch):
    """An identity is a SET member, so a producer JSON gave as an array
    is a body matching no row rather than a value to normalize."""
    rule = {"type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "changes", "integration_id": [1]}]}}
    monkeypatch.setattr(watch, "run_gh", _gh_for(_rule_pages([rule]), _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_a_classic_context_that_is_not_a_string_is_unreadable(tmp_path, monkeypatch):
    """The same contract on the other source, where an unvalidated
    `context` would reach the set as an unhashable key."""
    classic = _branch_doc({"checks": [{"context": ["changes"], "app_id": 1}]})
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_two_rules_both_contribute(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("a", 1)), _rs_rule(("b", 2))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"a": 1, "b": 1}


def test_required_checks_same_context_same_producer_collapses_to_one(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("changes", 1), ("changes", 1))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_same_context_different_producers_is_two(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("changes", 1), ("changes", 2))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 2}


def test_required_checks_repeated_name_in_deprecated_contexts_collapses_to_one(tmp_path, monkeypatch):
    classic = _classic_contexts("changes", "changes")
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_cross_source_different_producers_is_two(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("changes", "app-A"))])
    classic = _classic_checks(("changes", "app-B"))
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 2}


def test_required_checks_cross_source_same_identity_collapses_to_one(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("changes", "app-A"))])
    classic = _classic_checks(("changes", "app-A"))
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_producer_less_beside_pinned_in_one_source_is_absorbed(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule("changes", ("changes", 5))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_producer_less_beside_pinned_across_sources_is_absorbed(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule("changes")])
    classic = _classic_checks(("changes", 7))
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_producer_less_alone_is_multiplicity_one(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule("changes")])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_both_sources_readable_with_different_contexts(tmp_path, monkeypatch):
    ruleset = _rule_pages([_rs_rule(("a", 1))])
    classic = _classic_checks(("b", 2))
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"a": 1, "b": 1}


def test_required_checks_measured_pair_is_the_release_case(tmp_path, monkeypatch):
    """The exact pair recorded in docs/plans/06-required-checks.md's
    "Measured inputs": a ruleset requiring `changes` and the classic
    source saying the branch carries no classic protection at all. The
    aggregate must be `changes` at multiplicity 1 -- never `None`, which
    would leave the whole feature inert while every other AC still
    passes."""
    ruleset = _rule_pages([_rs_rule(("changes", 15368))])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"changes": 1}


def test_required_checks_read_without_admin_rights(tmp_path, monkeypatch):
    """Measured on shared-repo with a pull-only token: the classic
    `protection/required_status_checks` sub-resource is admin-gated and
    answers `Not Found (HTTP 404)`, while the branch document carries the
    same `required_status_checks` body to any reader. Reading the
    sub-resource made every non-admin answer `None`, so the ruleset's
    required checks never held a merge."""
    ruleset = _rule_pages([_rs_rule(("visual-regression", 15368), "build-and-lint")])
    branch = (0, json.dumps({"name": "main", "protected": True, "protection": {
        "enabled": False,
        "required_status_checks": {"enforcement_level": "off", "contexts": [], "checks": []},
    }}), "")

    def _fake(args, work_dir, timeout=None):
        target = args[1]
        if "rules/branches" in target:
            return ruleset
        if target.endswith("/protection/required_status_checks"):
            return 1, "", "gh: Not Found (HTTP 404)"
        if target == "repos/o/r/branches/main":
            return branch
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(watch, "run_gh", _fake)
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {"visual-regression": 1, "build-and-lint": 1}


def test_required_checks_both_sources_contribute_nothing_is_empty_not_none(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {}


def test_required_checks_one_unreadable_one_readable_nonempty_is_none(tmp_path, monkeypatch):
    ruleset = (1, "", "gh: Server Error (HTTP 500)")
    classic = _classic_checks("b")
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_one_unreadable_one_settling_403_is_empty_not_none(tmp_path, monkeypatch):
    classic = (1, "", "gh: Server Error (HTTP 500)")
    monkeypatch.setattr(watch, "run_gh", _gh_for(_FEATURE_403, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {}


def test_required_checks_free_plan_repository_is_empty(tmp_path, monkeypatch):
    """Measured on this repository: the rulesets source gives the settling
    `403` and the branch document the unprotected shape."""
    monkeypatch.setattr(watch, "run_gh", _gh_for(_FEATURE_403, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) == {}


def test_required_checks_the_classic_source_never_settles_on_a_403(tmp_path, monkeypatch):
    """Only the rulesets source can settle a repository: the branch
    document answers any reader on any plan, so a `403` from it is a
    failed read, never "nothing can be required"."""
    ruleset = _rule_pages([_rs_rule("changes")])
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _FEATURE_403))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_an_empty_body_from_a_zero_exit_is_unreadable_not_a_crash(tmp_path, monkeypatch):
    """`tests/test_ci_infra_failure.py`'s harness answers every unscripted
    `gh` call with `(0, "", "")` -- the shape this fetch must classify as
    unreadable rather than let `json.loads("")` raise past it."""
    empty = (0, "", "")
    monkeypatch.setattr(watch, "run_gh", _gh_for(empty, empty))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_slash_bearing_branch_is_one_path_segment(tmp_path, monkeypatch):
    """A base branch like `release/2026.09` must reach both endpoints as
    ONE percent-encoded path segment -- an un-encoded slash splits the URL
    into extra segments, so neither source ever addresses the real
    branch."""
    seen = []

    def _fake(args, work_dir, timeout=None):
        seen.append(args)
        target = args[1]
        if "rules/branches" in target:
            return _RULESET_EMPTY
        return _CLASSIC_NONE

    monkeypatch.setattr(watch, "run_gh", _fake)
    watch.fetch_required_checks("o", "r", "release/2026.09", tmp_path)

    ruleset_call = next(a for a in seen if "rules/branches" in a[1])
    classic_call = next(a for a in seen if "rules/branches" not in a[1])
    assert ruleset_call[1] == "repos/o/r/rules/branches/release%2F2026.09"
    assert classic_call[1] == "repos/o/r/branches/release%2F2026.09"


def test_required_checks_ruleset_feature_message_under_wrong_status_is_unreadable(tmp_path, monkeypatch):
    """The feature-unavailable COPY can front a status other than `403`
    when the failure is unrelated (a `500` during an outage); only the
    `403` pairing settles the repository as unable to require checks, so
    a mismatched status must fall through to unreadable rather than
    `_UNAVAILABLE`."""
    ruleset = (1, "", "gh: Upgrade to GitHub Pro or make this repository public to enable this feature (HTTP 500)")
    monkeypatch.setattr(watch, "run_gh", _gh_for(ruleset, _CLASSIC_NONE))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_a_failed_branch_read_is_unreadable(tmp_path, monkeypatch):
    """A base branch the document cannot be read for is no answer about its
    protection -- not the empty set an unprotected branch reads as."""
    classic = (1, "", "gh: Branch not found (HTTP 404)")
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


def test_required_checks_a_branch_document_without_protection_is_unreadable(tmp_path, monkeypatch):
    classic = (0, json.dumps({"name": "main", "protected": False}), "")
    monkeypatch.setattr(watch, "run_gh", _gh_for(_RULESET_EMPTY, classic))
    assert watch.fetch_required_checks("o", "r", "main", tmp_path) is None


# --- apply_required: the synthetic hold for a required check with no record ------

def _entry(name, *, required=True, ok=True, producer=None, no_required_key=False):
    entry = {"name": name, "ok": ok, "producer": producer}
    if not no_required_key:
        entry["required"] = required
    return entry


def _held_ci(state="passing", contexts=None, truncated=False):
    return {"ci": {"state": state, "contexts": contexts if contexts is not None else [], "contexts_truncated": truncated}}


def test_unreported_required_names_a_required_check_with_no_record():
    assert watch.unreported_required(_held_ci()["ci"], {"changes": 1}) == ["changes"]


def test_unreported_required_leaves_out_a_record_still_pending():
    """A record that has not finished can still settle, so it is not
    what a refused merge is stuck on."""
    ci = _held_ci(contexts=[_entry("changes", ok=False, producer=1)])["ci"]
    assert watch.unreported_required(ci, {"changes": 1}) == []


def test_unreported_required_counts_a_non_required_record_as_none():
    ci = _held_ci(contexts=[_entry("changes", required=False)])["ci"]
    assert watch.unreported_required(ci, {"changes": 1}) == ["changes"]


def test_unreported_required_nothing_required_is_empty():
    assert watch.unreported_required(_held_ci()["ci"], {}) == []


def test_unreported_required_is_unknown_where_absence_is_no_evidence():
    """An unreadable answer, and the three snapshots `apply_required()`
    leaves alone: none of them shows a check is absent."""
    assert watch.unreported_required(_held_ci()["ci"], None) is None
    assert watch.unreported_required(_held_ci(truncated=True)["ci"], {"changes": 1}) is None
    assert watch.unreported_required({"state": "passing"}, {"changes": 1}) is None
    no_key = _held_ci(contexts=[_entry("lint", no_required_key=True)])["ci"]
    assert watch.unreported_required(no_key, {"changes": 1}) is None


def test_apply_required_holds_an_empty_rollup_for_a_required_context():
    out = watch.apply_required(_held_ci(), {"changes": 1})
    assert out["ci"]["state"] == "pending"
    assert out["ci"]["required_missing"] == ["changes"]
    assert out["ci"]["required_hold"] is True


def test_apply_required_records_the_mapping_verbatim_including_none_and_empty():
    snap = _held_ci()
    assert watch.apply_required(snap, {"changes": 1})["ci"]["required"] == {"changes": 1}
    assert watch.apply_required(snap, {})["ci"]["required"] == {}
    assert watch.apply_required(snap, None)["ci"]["required"] is None


def test_apply_required_no_required_names_leaves_passing_untouched():
    snap = _held_ci()
    assert watch.apply_required(snap, {})["ci"]["state"] == "passing"
    assert watch.apply_required(snap, None)["ci"]["state"] == "passing"


def test_apply_required_holds_when_only_unrelated_contexts_are_present():
    snap = _held_ci(contexts=[_entry("other", required=False)])
    assert watch.apply_required(snap, {"changes": 1})["ci"]["state"] == "pending"


def test_apply_required_does_not_hold_on_a_truncated_walk():
    """Absence from a walk that could not be exhausted is not evidence of
    absence -- PR 3's page-cap residue, not every full page."""
    snap = _held_ci(contexts=[_entry("other", required=False)], truncated=True)
    assert watch.apply_required(snap, {"changes": 1})["ci"]["state"] == "passing"


def test_apply_required_the_impostor_the_unfinished_and_the_met_case():
    met = watch.apply_required(_held_ci(contexts=[_entry("changes")]), {"changes": 1})
    assert met["ci"]["state"] == "passing"

    impostor = watch.apply_required(_held_ci(contexts=[_entry("changes", required=False)]), {"changes": 1})
    assert impostor["ci"]["state"] == "pending"

    unfinished = watch.apply_required(_held_ci(contexts=[_entry("changes", ok=False)]), {"changes": 1})
    assert unfinished["ci"]["state"] == "pending"


def test_apply_required_cardinality_counts_distinct_producers_not_rows():
    def state_for(contexts, need):
        return watch.apply_required(_held_ci(contexts=contexts), {"changes": need})["ci"]["state"]

    assert state_for([_entry("changes", producer=1)], 2) == "pending"
    assert state_for([_entry("changes", producer=1), _entry("changes", producer=1)], 2) == "pending"
    assert state_for([_entry("changes", producer=None), _entry("changes", producer=None)], 2) == "pending"
    assert state_for([_entry("changes", producer=1), _entry("changes", producer=2)], 2) == "passing"
    assert state_for([_entry("changes", producer=1)], 1) == "passing"


def test_apply_required_a_concrete_producer_beside_none_stays_one():
    """One identified producer plus one unidentified record must NOT
    count as two distinct producers -- the unidentified record may be
    another report from the SAME identified producer, and treating it as
    a second one would satisfy a multiplicity the evidence never actually
    established."""
    def state_for(contexts, need):
        return watch.apply_required(_held_ci(contexts=contexts), {"changes": need})["ci"]["state"]

    assert state_for([_entry("changes", producer=1), _entry("changes", producer=None)], 2) == "pending"
    # Two concrete producers beside any number of unidentified records:
    # the concrete count alone already meets multiplicity 2, unaffected
    # by the unidentified record sitting beside them.
    assert state_for(
        [_entry("changes", producer=1), _entry("changes", producer=2), _entry("changes", producer=None)], 2,
    ) == "passing"


def test_apply_required_leaves_a_genuine_pending_or_failing_untouched():
    for state in ("pending", "failing"):
        snap = _held_ci(state=state, contexts=[_entry("changes", required=False)])
        out = watch.apply_required(snap, {"changes": 1})
        assert out["ci"]["state"] == state
        assert "required_hold" not in out["ci"]
        assert "required_missing" not in out["ci"]
        assert out["ci"]["required"] == {"changes": 1}


def test_apply_required_no_contexts_key_at_all_is_unevaluable():
    """A hand-built double or a snapshot stored before this walk existed --
    presence cannot be evaluated, so `rollup.state` stays authoritative."""
    snap = {"ci": {"state": "passing"}}
    out = watch.apply_required(snap, {"changes": 1})
    assert out["ci"]["state"] == "passing"


def test_apply_required_a_context_with_no_required_key_is_unevaluable():
    """A snapshot taken before PR 2 cannot be put through the satisfaction
    test at all."""
    snap = _held_ci(contexts=[_entry("changes", no_required_key=True)])
    out = watch.apply_required(snap, {"changes": 1})
    assert out["ci"]["state"] == "passing"


def test_apply_required_holds_with_a_hundred_unrelated_contexts():
    contexts = [_entry(f"c{i}", required=False) for i in range(100)]
    out = watch.apply_required(_held_ci(contexts=contexts), {"changes": 1})
    assert out["ci"]["state"] == "pending"
    assert out["ci"]["required_hold"] is True


def _required_record_snapshot(conclusion):
    """One required `CheckRun` with that conclusion, put through the real
    `parse_ci()` -- so `ok` is derived by the enumeration under test
    rather than asserted into place by the fixture."""
    contexts = [_check_run("changes", conclusion=conclusion, isRequired=True)]
    return {"ci": watch.parse_ci(_commit("SUCCESS", contexts))}


def test_apply_required_neutral_and_skipped_conclusions_do_not_hold():
    """§The satisfaction test puts `NEUTRAL` and `SKIPPED` in `ok`'s true
    column because GitHub merges on a required check that ends either way.
    Reading them as unsatisfied would charge the hold's whole bound to
    every repository whose required workflow ends in a skip, on a merge
    GitHub was already willing to make."""
    for conclusion in ("NEUTRAL", "SKIPPED"):
        out = watch.apply_required(_required_record_snapshot(conclusion), {"changes": 1})
        assert out["ci"]["state"] == "passing", conclusion
        assert "required_hold" not in out["ci"], conclusion


def test_apply_required_holds_a_required_record_outside_the_ok_column():
    """The other half of the same enumeration: COMPLETED with a conclusion
    in neither column is not evidence the requirement is discharged."""
    out = watch.apply_required(_required_record_snapshot("FAILURE"), {"changes": 1})
    assert out["ci"]["state"] == "pending"
    assert out["ci"]["required_hold"] is True
    assert out["ci"]["required_missing"] == ["changes"]


def test_apply_required_counts_a_required_record_the_second_page_carried(tmp_path, monkeypatch):
    """`apply_required()` reads a flattened `ci["contexts"]` and cannot see
    a page boundary at all, so the multi-page positive case is only
    evidence when the walk actually runs: a required record the
    unpaginated query never saw satisfies the requirement, and its absence
    from both pages holds."""
    payload = _open_pr_payload(
        first_page_contexts=[_check_run("lint", isRequired=False)], rollup_state="SUCCESS",
    )
    on_page_two = _check_run("changes", isRequired=True, checkSuite={"app": {"databaseId": 15368}})
    monkeypatch.setattr(
        watch, "run_gh", _dispatch_by_query(payload, contexts_pages=[_contexts_page([on_page_two], False)]),
    )
    satisfied = watch.apply_required(watch.take_snapshot("o", "r", 1, tmp_path), {"changes": 1})
    assert satisfied["ci"]["state"] == "passing"
    assert "required_hold" not in satisfied["ci"]

    monkeypatch.setattr(
        watch, "run_gh",
        _dispatch_by_query(
            _open_pr_payload(
                first_page_contexts=[_check_run("lint", isRequired=False)], rollup_state="SUCCESS",
            ),
            contexts_pages=[_contexts_page([_check_run("labeler", isRequired=False)], False)],
        ),
    )
    held = watch.apply_required(watch.take_snapshot("o", "r", 1, tmp_path), {"changes": 1})
    assert held["ci"]["state"] == "pending"
    assert held["ci"]["required_missing"] == ["changes"]


def test_apply_required_returns_a_new_snapshot_never_mutates_the_one_given():
    snap = _held_ci()
    original_ci = snap["ci"]
    watch.apply_required(snap, {"changes": 1})
    assert snap["ci"] is original_ci
    assert "required" not in original_ci
