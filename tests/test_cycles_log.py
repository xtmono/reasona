import json

from reasona import cycles_log
from reasona.finding_adapter import Disposition, DispositionBasis, Finding, ReviewResult, RoleStatus, Severity
from reasona.model_config import ResolvedModel


def _result(*findings) -> ReviewResult:
    return ReviewResult(role_status=RoleStatus.COMPLETE, findings=list(findings))


def _finding(
    path="src/a.rs", symbol="foo", contract="c", disposition=Disposition.MUST_FIX,
    disposition_basis=DispositionBasis.JUDGED,
):
    return Finding(
        disposition=disposition, severity=Severity.HIGH, path=path, line=10,
        symbol=symbol, contract=contract, scenario="s", fix="f",
        disposition_basis=disposition_basis,
    )


def test_dispatch_row_carries_finding_keys_and_counts(tmp_path):
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"),
        result=_result(_finding(), _finding(path="src/b.rs", disposition=Disposition.ADVISORY)),
    )

    rows = cycles_log.read_records(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["stage"] == "review"
    assert row["role"] == "reviewer"
    assert (row["adapter"], row["model"], row["effort"]) == ("claude", "opus", "high")
    assert row["gate"] == "FIX_REQUIRED"
    assert row["must_fix_count"] == 1
    assert row["advisory_count"] == 1
    # The key is what makes a finding followable across cycles and roles --
    # this is the join column every attribution query depends on.
    assert all(f["key"] for f in row["findings"])
    assert {f["path"] for f in row["findings"]} == {"src/a.rs", "src/b.rs"}


def test_dispatch_row_carries_disposition_basis_per_finding(tmp_path):
    """The one field that makes a later measurement pass possible: was this
    MUST_FIX a reviewer's own judgment, or read straight off ocr's fixed
    severity table with no judgment at all (docs/ARCHITECTURE.md §3.49)."""
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"),
        result=_result(
            _finding(path="src/a.rs", disposition_basis=DispositionBasis.JUDGED),
            _finding(path="src/b.rs", disposition_basis=DispositionBasis.SEVERITY_MAPPED),
        ),
    )

    rows = cycles_log.read_records(tmp_path)
    by_path = {f["path"]: f["disposition_basis"] for f in rows[0]["findings"]}
    assert by_path["src/a.rs"] == "judged"
    assert by_path["src/b.rs"] == "severity_mapped"


def test_dispatch_row_carries_returncode_duration_and_timed_out(tmp_path):
    """These used to be buried inside `error_detail`'s free text
    (`"dispatch exit=124 ..."`), which requires knowing 124 is this
    project's own timeout convention, by hand, to mean anything -- not a
    queryable field a later measurement pass could group or filter on."""
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(),
        returncode=124, duration_seconds=3600.5, started_at=1790917391.25, timed_out=True,
    )
    row = cycles_log.read_records(tmp_path)[0]
    assert row["returncode"] == 124
    assert row["duration_seconds"] == 3600.5
    assert row["started_at"] == 1790917391.25
    assert row["timed_out"] is True


def test_dispatch_row_defaults_returncode_and_timed_out_when_omitted(tmp_path):
    """A caller with no `RoleRunResult` to read them from (every
    pre-existing test call site) must keep working unchanged."""
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(),
    )
    row = cycles_log.read_records(tmp_path)[0]
    assert row["returncode"] is None
    assert row["started_at"] is None
    assert row["timed_out"] is False


def test_record_dispatch_writes_to_log_workdir_not_workdir(tmp_path):
    """The incident this closes: a PR unit's own worktree gets deleted
    outright by `worktree.remove_unit_worktree()` on a successful merge --
    a record written there is lost forever. `workdir` (git-scoped, for
    `head_sha`) and `log_workdir` (where the file actually lands) must be
    independently controllable, and production callers pass the TOP-LEVEL
    repo as `log_workdir` while `workdir` stays the unit's own worktree."""
    unit_worktree = tmp_path / "worktree"
    unit_worktree.mkdir()
    top_level_repo = tmp_path / "repo"
    top_level_repo.mkdir()

    cycles_log.record_dispatch(
        workdir=unit_worktree, log_workdir=top_level_repo,
        stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(),
    )

    assert not cycles_log.cycles_path(unit_worktree).exists()
    assert cycles_log.cycles_path(top_level_repo).is_file()
    assert cycles_log.read_records(top_level_repo)[0]["role"] == "reviewer"


def test_record_dispatch_log_workdir_defaults_to_workdir(tmp_path):
    """Callers that have not been updated to pass `log_workdir` (most of
    the existing test suite) keep working exactly as before."""
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(),
    )
    assert cycles_log.cycles_path(tmp_path).is_file()


def test_finding_key_is_stable_across_line_shifts(tmp_path):
    """A fix that shifts line numbers must not make the same finding look
    new -- otherwise recurrence attribution silently under-counts."""
    a = _finding()
    b = _finding()
    b.line = 998
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(a),
    )
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=2,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(b),
    )
    rows = cycles_log.read_records(tmp_path)
    assert rows[0]["findings"][0]["key"] == rows[1]["findings"][0]["key"]
    assert rows[0]["findings"][0]["line"] != rows[1]["findings"][0]["line"]


def test_decision_row_records_which_rule_ended_the_cycle(tmp_path):
    cycles_log.record_decision(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=3,
        action="fail", reason="not converging", escalated_model=None,
    )
    row = cycles_log.read_records(tmp_path)[0]
    assert row["kind"] == "decision"
    assert row["action"] == "fail"
    assert row["reason"] == "not converging"
    # Absent by default: a caller with no gate decision to report (the
    # guard-trip rows) must not leave a row that reads as "compared nothing".
    assert row["evidence"] is None


def test_decision_row_carries_the_keys_the_escalation_rules_compared(tmp_path):
    """`escalation_trigger` says WHICH rule fired; without what it fired
    ON, a quiet trigger and a dead one produce identical rows."""
    evidence = {
        "must_fix_keys": 2, "recurring_keys": ["abc123"], "convergent_keys": [],
        "route_full": False, "escalations_spent": 1,
    }
    cycles_log.record_decision(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=3,
        action="spawn_fix_escalated", reason="observed_recurrence",
        escalation_trigger="observed_recurrence", evidence=evidence,
    )
    assert cycles_log.read_records(tmp_path)[0]["evidence"] == evidence


def test_logging_never_raises_on_unwritable_path(tmp_path):
    """Instrumentation must not be able to fail a PR cycle."""
    blocked = tmp_path / "afile"
    blocked.write_text("not a directory")
    cycles_log.record_dispatch(
        workdir=blocked, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(),
    )
    assert cycles_log.read_records(blocked) == []


def test_malformed_trailing_line_does_not_poison_history(tmp_path):
    cycles_log.record_dispatch(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=1,
        role="reviewer", model=ResolvedModel("r", "opus", "claude", "high", "flag"), result=_result(),
    )
    with cycles_log.cycles_path(tmp_path).open("a") as f:
        f.write('{"partial": tru')  # killed mid-write
    rows = cycles_log.read_records(tmp_path)
    assert len(rows) == 1
    assert rows[0]["role"] == "reviewer"


def test_records_are_one_json_object_per_line(tmp_path):
    for c in (1, 2):
        cycles_log.record_dispatch(
            workdir=tmp_path, stage_name="pr-1", stage="scan", cycle=c,
            role="bugbot", model=ResolvedModel("r", "deepseek-v4-pro", "kilo", "high", "flag"), result=_result(),
        )
    lines = cycles_log.cycles_path(tmp_path).read_text().strip().splitlines()
    assert len(lines) == 2
    for line in lines:
        json.loads(line)  # each line independently parseable


def test_a_discarded_runs_preserved_log_path_is_queryable(tmp_path):
    """The entry point to a forensic read of this pipeline is a
    `cycles.jsonl` query, not an `ls` of a dispatch directory that holds
    dozens of files per unit. So the path to a discarded run's preserved CI
    output belongs in the record beside the `error_detail` that led a
    reader there -- otherwise whoever does not already know the file exists
    concludes the output is gone, which is exactly what happened when a
    truncated `error_detail` was the only trace."""
    cycles_log.record_dispatch(
        workdir=tmp_path, plan_name="plan", stage_name="pr-1", stage="review", cycle=1,
        role="backend", model=ResolvedModel("r", "m", "a", "high", "flag"),
        result=ReviewResult(role_status=RoleStatus.COMPLETE),
        error_detail="ci-fast failed: ... -- reverted to pre-fix HEAD",
        ci_discard_log="/runs/pr-1/ci-discard-39f5b503aa11.log",
    )
    rows = [json.loads(l) for l in cycles_log.cycles_path(tmp_path).read_text().strip().splitlines()]
    assert rows[-1]["ci_discard_log"] == "/runs/pr-1/ci-discard-39f5b503aa11.log"


def test_a_dispatch_that_discarded_nothing_records_no_log_path(tmp_path):
    """The negative: a `None` rather than an empty string, so a reader can
    tell "this dispatch discarded nothing" from "it discarded something and
    the path went missing"."""
    cycles_log.record_dispatch(
        workdir=tmp_path, plan_name="plan", stage_name="pr-1", stage="review", cycle=1,
        role="backend", model=ResolvedModel("r", "m", "a", "high", "flag"),
        result=ReviewResult(role_status=RoleStatus.COMPLETE),
    )
    rows = [json.loads(l) for l in cycles_log.cycles_path(tmp_path).read_text().strip().splitlines()]
    assert rows[-1]["ci_discard_log"] is None
    assert rows[-1]["ci_fail_log"] is None


def test_the_failure_a_ci_fix_round_answered_is_queryable(tmp_path):
    """A failure a round repairs is never discarded, so `ci_discard_log`
    never names it -- target-repo plan 55's
    `audit_target_selection` failed once, passed on the rerun, and left only
    a prompt's tail behind."""
    cycles_log.record_dispatch(
        workdir=tmp_path, plan_name="plan", stage_name="pr-1", stage="review", cycle=1,
        role="backend", model=ResolvedModel("r", "m", "a", "high", "flag"),
        result=ReviewResult(role_status=RoleStatus.COMPLETE),
        ci_fail_log="/runs/pr-1/ci-fail-0123456789ab.log",
    )
    rows = [json.loads(l) for l in cycles_log.cycles_path(tmp_path).read_text().strip().splitlines()]
    assert rows[-1]["ci_fail_log"] == "/runs/pr-1/ci-fail-0123456789ab.log"


def test_round_recurrence_row_records_the_judges_pairing(tmp_path):
    """§3.275: a final round's findings judged against earlier rounds'.
    The row carries no `stage`/`cycle`, so per-stage cycle counts
    (`cycles_query.budget_report()`) never read a round number as one."""
    cycles_log.record_round_recurrence(
        workdir=tmp_path, plan_name="p", stage_name="pr-1", round_num=2,
        compared=3, judged=2, restated={"k2": ("k1",)},
    )
    row = cycles_log.read_records(tmp_path)[0]
    assert row["kind"] == "round_recurrence"
    assert (row["plan_name"], row["stage_name"], row["round"]) == ("p", "pr-1", 2)
    assert (row["compared"], row["judged"]) == (3, 2)
    assert row["restated_keys"] == {"k2": ["k1"]}
    assert "stage" not in row and "cycle" not in row


def test_round_recurrence_row_keeps_an_unusable_judgment_apart_from_none_found(tmp_path):
    cycles_log.record_round_recurrence(
        workdir=tmp_path, stage_name="pr-1", round_num=2, compared=1, judged=1, restated=None,
    )
    cycles_log.record_round_recurrence(
        workdir=tmp_path, stage_name="pr-1", round_num=3, compared=1, judged=1, restated={},
    )
    unusable, none_found = cycles_log.read_records(tmp_path)
    assert unusable["restated_keys"] is None
    assert none_found["restated_keys"] == {}


def test_head_sha_reads_the_current_commit(tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c"],
                   cwd=tmp_path, check=True)
    expected = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True,
                              capture_output=True, text=True).stdout.strip()

    assert cycles_log.head_sha(tmp_path) == expected


def test_head_sha_is_none_when_git_does_not_answer_in_time(tmp_path, monkeypatch):
    """A hung `git rev-parse` must read as an unreadable head, not stall
    the driver that asked."""
    import subprocess

    def _hang(cmd, **kw):
        assert kw.get("timeout"), "an unbounded call would hang here for real"
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(cycles_log.subprocess, "run", _hang)

    assert cycles_log.head_sha(tmp_path) is None
