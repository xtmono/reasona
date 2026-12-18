import json
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from reasona.cli import main


def test_compile_plan_dumps_parsed_units_when_out_is_given(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n")
    out = tmp_path / "units.yaml"
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["compile-plan", str(plan), "-o", str(out), "--workdir", str(workdir)])
    assert rc == 0

    dumped = yaml.safe_load(out.read_text())
    assert dumped[0]["index"] == "1"
    assert dumped[0]["title"] == "bootstrap"


def test_compile_plan_without_out_just_validates(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["compile-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0


# Two units whose only shared file is a doc, with an edge between them.
_DOC_EDGE_PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "First"
    type: feat
    depends_on: []
    files: [docs/a.md]
  - index: 2
    title: "Second"
    type: feat
    depends_on: [1]
    files: [docs/a.md]
---
""" + "".join(
    f"\n## PR {i}: {t}\n\n**Items**:\n- [ ] x\n\n**Design / cross-PR notes**: n\n\n"
    "**Tests (positive + negative)**: t\n\n**Rollback**: r\n"
    for i, t in ((1, "First"), (2, "Second"))
)


@pytest.mark.parametrize("out", [False, True])
def test_compile_plan_prints_the_plan_advisories(tmp_path, capsys, out):
    """64-plan: the operator reads them before refine-plan, not as a
    BLOCKING review finding a cycle later."""
    plan = tmp_path / "plan.md"
    plan.write_text(_DOC_EDGE_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    extra = ["-o", str(tmp_path / "units.yaml")] if out else []
    rc = main(["compile-plan", str(plan), "--workdir", str(workdir), *extra])

    assert rc == 0
    assert "ADVISORY: PR 2 depends_on 1 shares only non-source" in capsys.readouterr().err


def test_compile_plan_prints_no_advisory_for_a_clean_plan(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text(_DOC_EDGE_PLAN.replace("depends_on: [1]", "depends_on: []").replace(
        "files: [docs/a.md]\n---", "files: [docs/b.md]\n---"))
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    assert main(["compile-plan", str(plan), "--workdir", str(workdir)]) == 0
    err = capsys.readouterr().err
    assert "plan valid: 2 unit(s)" in err
    assert "ADVISORY" not in err


def test_compile_plan_missing_plan_file_is_a_clean_error_not_a_traceback(tmp_path, capsys):
    """Real incident (project-e 51-identity-attribute-model-plan, 2026-08-27): a
    relative `plan_file` given alongside a `--workdir` pointing elsewhere
    resolves against the CWD, not `--workdir` -- `FileNotFoundError` from
    the unguarded `Path(args.plan_file).read_text(...)` reached the user
    as a raw traceback instead of a message naming the path."""
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["compile-plan", "does/not/exist.md", "--workdir", str(workdir)])
    assert rc == 1
    assert "does/not/exist.md" in capsys.readouterr().err


def test_run_plan_missing_plan_file_is_a_clean_error_not_a_traceback(tmp_path, capsys):
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["run-plan", "does/not/exist.md", "--workdir", str(workdir)])
    assert rc == 1
    assert "does/not/exist.md" in capsys.readouterr().err


def test_run_plan_normalizes_a_relative_plan_file_against_workdir(tmp_path, monkeypatch):
    """Real incident (target-repo, 55-part-input-window-plan): a
    long-running `run-plan` process inherits its OS-level CWD from whatever
    shell invoked it -- not necessarily `workdir`. When that shell's CWD was
    itself a PR unit's own worktree, and that exact worktree was removed by
    the unit's own post-ship cleanup mid-run, the process's CWD inode
    vanished and every OTHER unit's thread crashed the next time it called
    `Path(<relative plan_path>).resolve()` (which falls back to
    `os.getcwd()`) -- `dispatch_unit_cycle0`'s own display-string build.
    A relative `plan_file` must resolve against `workdir` once, up front
    (mirroring `_cmd_ship_plan`'s identical fix), so no downstream `.resolve()`
    call ever depends on the invoking shell's CWD staying valid."""
    from reasona import orchestrate

    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    workdir = tmp_path / "target-repo"
    (workdir / "docs" / "plans").mkdir(parents=True)
    plan_rel = "docs/plans/09-sample.md"
    (workdir / plan_rel).write_text("## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n")

    seen = {}

    def _fake_run_plan(*, plan_path, **kw):
        seen["plan_path"] = plan_path
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", plan_rel, "--workdir", str(workdir)])

    assert rc == 0
    assert seen["plan_path"] == str((workdir / plan_rel).resolve())


def test_run_plan_refuses_a_second_run_already_in_progress(tmp_path, capsys):
    from reasona import run_lock

    plan, workdir = _plan(tmp_path)
    with run_lock.acquire(workdir, "plan", "run-plan"):
        rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 1
    assert "already running against plan" in capsys.readouterr().err


def test_dashboard_missing_plan_file_is_a_clean_error_not_a_traceback(tmp_path, capsys):
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["dashboard", "does/not/exist.md", "--workdir", str(workdir), "--no-open"])
    assert rc == 1
    assert "does/not/exist.md" in capsys.readouterr().err


# --- run-plan dispatches cycle-0 itself --------------------------------------

def _plan(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    return plan, workdir


def _shipped_result():
    from reasona.orchestrate import PlanRunResult, UnitOutcome

    return PlanRunResult(outcomes=[UnitOutcome(stage_name="pr-1", profile="rust-dev", status="shipped", reason="ok")])


def test_run_plan_defaults_to_ship_and_merge(tmp_path, monkeypatch):
    """PR creation and merge are on by default -- shipping a passing plan
    the whole way to a merged PR is run-plan's own point; --no-ship/--no-merge
    opt OUT for the cases that want a preview or a hand-reviewed PR."""
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["ship"] = kw["ship"]
        seen["merge"] = kw["merge"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0
    assert seen == {"ship": True, "merge": True}


def test_run_plan_warns_of_a_stale_citation_before_it_starts(tmp_path, monkeypatch, capsys):
    """66-plan: a converged plan can lose what it cites to plans merged
    since; run-plan says so before coding against it."""
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    plan.write_text(plan.read_text() + "- [ ] keep plan 99 §PR 3 as is\n")
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 0

    assert "WARNING: plan 99 §PR 3 is cited, but no plan 99 is in this directory" in capsys.readouterr().err


def test_run_plan_records_progress_lines_in_the_plans_run_log(tmp_path, monkeypatch, capsys):
    """The run's own progress lines land beside its ledgers, so an audit
    after the run reads when each step happened without a stderr redirect;
    the file is released once the run returns."""
    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)

    def _fake_run_plan(**kw):
        console.report("pr-1", "worktree ready")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"])
    console.report("pr-9", "after the run")

    assert rc == 0
    text = (ledger.run_dir(workdir, "plan") / console.RUN_LOG).read_text(encoding="utf-8")
    assert text.splitlines()[0].endswith(" [pr-1] worktree ready")
    assert "after the run" not in text
    console.set_enabled(True)


def test_run_plan_keeps_each_runs_summary_in_its_log(tmp_path, monkeypatch, capsys):
    """The summary printed once at the end is the only record of what the
    run shipped; a console copy under /tmp did not survive a reboot."""
    import json

    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"])
    main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"])

    rundir = ledger.run_dir(workdir, "plan")
    log = (rundir / console.RUN_LOG).read_text(encoding="utf-8")
    assert log.count(" [summary]\nplan run: 1 shipped, 0 failed, 0 blocked, 0 skipped\n") == 2
    assert "plan report (reporting only" in log
    assert "post-merge CI" in log

    rows = [json.loads(r) for r in (rundir / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert rows[0]["command"] == "run-plan"
    assert rows[0]["plan"] == "plan"
    assert (rows[0]["shipped"], rows[0]["failed"], rows[0]["blocked"], rows[0]["skipped"]) == (1, 0, 0, 0)
    assert rows[0]["outcomes"] == [{"stage": "pr-1", "profile": "rust-dev", "status": "shipped", "reason": "ok"}]
    assert rows[0]["reports"][0].startswith("plan report (reporting only")
    assert rows[0]["reports"][-1].startswith("post-merge CI")
    console.set_enabled(True)


_RUN_PLAN_DECIDED = "\nRetries follow [key: retry].\n\n## Open decisions (human)\n\n- [key: retry] Retry?\n  - decided: none\n"


def _run_plan_with_decision(tmp_path, monkeypatch, edit):
    import json

    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    plan.write_text(plan.read_text() + _RUN_PLAN_DECIDED)

    def _fake_run_plan(**kw):
        plan.write_text(edit(plan.read_text()))
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)
    main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"])
    console.set_enabled(True)
    rundir = ledger.run_dir(workdir, "plan")
    [row] = [json.loads(r) for r in (rundir / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()]
    return row, (rundir / console.RUN_LOG).read_text(encoding="utf-8")


def test_run_plan_reports_decision_drift_against_the_plan_it_started_from(tmp_path, monkeypatch, capsys):
    """A unit's merge changed the body citing a decision; the plan the run
    started from is the operator's."""
    row, log = _run_plan_with_decision(
        tmp_path, monkeypatch, lambda text: text.replace("follow [key: retry].", "follow [key: retry], twice."),
    )

    assert row["decisions"]["body"] == {"retry": [1, 1]}
    assert "body citing a decision changed: [key: retry]" in log


def test_run_plan_reports_its_decisions_clean_when_no_unit_touched_them(tmp_path, monkeypatch, capsys):
    row, log = _run_plan_with_decision(tmp_path, monkeypatch, lambda text: text + "\nA unit's own note.\n")

    assert row["decisions"]["decided"] == 1 and row["decisions"]["body"] == {}
    assert "1 decided, none changed" in log


def test_run_plan_run_log_follows_rundir(tmp_path, monkeypatch):
    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    rundir = tmp_path / "elsewhere"

    def _fake_run_plan(**kw):
        console.report("pr-1", "worktree ready")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    main(["run-plan", str(plan), "--workdir", str(workdir), "--rundir", str(rundir), "--quiet"])

    assert (rundir / console.RUN_LOG).is_file()
    assert not (ledger.run_dir(workdir, "plan") / console.RUN_LOG).exists()
    console.set_enabled(True)


def test_refine_plan_records_progress_lines_in_the_plans_run_log(tmp_path, monkeypatch):
    from reasona import console
    from reasona.plan import orchestrate as plan_orchestrate

    plan = tmp_path / "plan.md"
    plan.write_text(_REFINE_PLAN_VALID_PLAN, encoding="utf-8")

    def _fake_run(*_a, **_kw):
        console.report("refine-plan", "cycle 1 dev")
        return plan_orchestrate.RunResult(outcome="CONVERGED", cycles=1)

    monkeypatch.setattr(plan_orchestrate, "run", _fake_run)

    main(["refine-plan", str(plan), "--workdir", str(tmp_path), "--quiet"])
    console.report("pr-9", "after the run")

    log = plan_orchestrate.paths_for(str(plan), tmp_path).rundir / console.RUN_LOG
    text = log.read_text(encoding="utf-8")
    assert text.splitlines()[0].endswith(" [refine-plan] cycle 1 dev")
    assert "after the run" not in text
    console.set_enabled(True)


def test_refine_plan_keeps_its_summary_in_its_log(tmp_path, monkeypatch, capsys):
    import json

    from reasona import console
    from reasona.plan import orchestrate as plan_orchestrate, report as plan_report

    plan = tmp_path / "plan.md"
    plan.write_text(_REFINE_PLAN_VALID_PLAN, encoding="utf-8")
    result = plan_orchestrate.RunResult(outcome="CONVERGED", cycles=1)
    monkeypatch.setattr(plan_orchestrate, "run", lambda *_a, **_kw: result)

    main(["refine-plan", str(plan), "--workdir", str(tmp_path), "--quiet"])

    rundir = plan_orchestrate.paths_for(str(plan), tmp_path).rundir
    assert (rundir / console.RUN_LOG).read_text(encoding="utf-8").endswith(
        " [summary]\n" + plan_report.render(result) + "\n"
    )
    rows = [json.loads(r) for r in (rundir / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert (rows[0]["command"], rows[0]["plan"], rows[0]["outcome"], rows[0]["cycles"]) == (
        "refine-plan", "plan", "CONVERGED", 1,
    )
    console.set_enabled(True)


def test_refine_plan_keeps_its_decision_audit_in_its_summary_record(tmp_path, monkeypatch, capsys):
    import json

    from reasona import console, open_decisions, plan_history
    from reasona.plan import orchestrate as plan_orchestrate

    plan = tmp_path / "plan.md"
    plan.write_text(_REFINE_PLAN_VALID_PLAN, encoding="utf-8")
    decided = "\n## Open decisions (human)\n\n- [key: retry] Retry policy?\n  - decided: none\n"
    audit = plan_history.Audit(open_decisions.drift(decided, decided), tmp_path, None)
    result = plan_orchestrate.RunResult(outcome="CONVERGED", cycles=1, decision_audit=audit)
    monkeypatch.setattr(plan_orchestrate, "run", lambda *_a, **_kw: result)

    main(["refine-plan", str(plan), "--workdir", str(tmp_path), "--quiet"])

    rundir = plan_orchestrate.paths_for(str(plan), tmp_path).rundir
    [row] = [json.loads(r) for r in (rundir / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()]
    assert row["decisions"] == audit.as_record()
    console.set_enabled(True)


def test_run_plan_no_merge_stops_at_the_open_pr(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["ship"] = kw["ship"]
        seen["merge"] = kw["merge"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--no-merge"])
    assert rc == 0
    assert seen == {"ship": True, "merge": False}


def test_run_plan_no_ship_also_disables_merge(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["ship"] = kw["ship"]
        seen["merge"] = kw["merge"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    # --no-ship alone (no --no-merge) must still disable merge -- merging
    # requires the ship stage that just got turned off.
    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--no-ship"])
    assert rc == 0
    assert seen == {"ship": False, "merge": False}


def test_run_plan_teardown_reads_the_plan_file_a_unit_amended_mid_run(tmp_path, monkeypatch, capsys):
    """A unit can amend its own manifest entry mid-run (e.g. to declare a
    file it turned out to need) and land that amendment in the plan file
    on disk before the run finishes. Teardown's completeness/scope report
    must score against that CURRENT file, not the `plan_text` read at the
    top of this call -- otherwise a unit's own legitimate self-correction
    is reported as if it never happened."""
    from reasona import orchestrate
    from reasona.plan_report import CompletenessReport

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        # Simulate a unit amending the plan file DURING the run, after
        # `plan_text` was already read at the top of `_cmd_run_plan()`.
        plan.write_text(
            "## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] `amended_mid_run`\n"
        )
        return _shipped_result()

    def _fake_completeness(workdir, units, *, plan_path=None):
        seen["sections"] = [u.section for u in units]
        return CompletenessReport()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)
    monkeypatch.setattr("reasona.plan_report.completeness", _fake_completeness)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0
    assert any("amended_mid_run" in s for s in seen["sections"])


def test_run_plan_until_pr_reaches_orchestrate_as_a_list(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["until_pr"] = kw["until_pr"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--until-pr", "2"])
    assert rc == 0
    assert seen == {"until_pr": ["2"]}


def test_run_plan_until_pr_splits_a_comma_separated_list(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["until_pr"] = kw["until_pr"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--until-pr", "2, 3"])
    assert rc == 0
    assert seen == {"until_pr": ["2", "3"]}


def test_run_plan_without_until_pr_passes_none(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["until_pr"] = kw["until_pr"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0
    assert seen == {"until_pr": None}


def test_run_plan_job_defaults_to_12(tmp_path, monkeypatch):
    """`cli.py` always passes `run_plan()` the live-resolver branch
    (`job=None`, §3.108) -- `job` is a branch selector now, not a value,
    so `--job`'s own CLI default (12) is observed
    through the unpinned live resolution, not through the `run_plan()`
    argument."""
    from reasona import config_file, orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["job"] = kw["job"]
        seen["pin"] = config_file.option_pin(config_file.RUN_PLAN, "job")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0
    assert seen["job"] is None
    assert seen["pin"] is None  # unpinned -- a live read falls through to the default, 12
    assert config_file.RUN_PLAN.options["job"] == 12


def test_run_plan_job_flag_reaches_orchestrate(tmp_path, monkeypatch):
    """`--job` still wins on the live-resolver branch: `cli.py` passes
    `job=None` and pins `--job`'s own value, which `_run_units_
    concurrently()` reads back via `config_file.resolve_option()` at
    every scheduling round (§3.108) -- observed here the same way, rather
    than through the `run_plan()` argument."""
    from reasona import config_file, orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["job"] = kw["job"]
        # `project_cfg` names a WIDER `job` than the flag -- the pin must
        # still win over the file it is re-read beside, not just over the
        # default, or the flag would be advisory on a real repo that also
        # configures `run_plan: job:`.
        seen["resolved"] = config_file.resolve_option(
            config_file.RUN_PLAN, "job",
            project_cfg={"run_plan": {"job": 9}}, global_cfg={}, env={},
        )
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--job", "1"])
    assert rc == 0
    assert seen["job"] is None
    assert seen["resolved"] == 1


def test_ship_plan_gh_unresolved_flag_wins_over_the_file_it_is_re_read_beside(tmp_path, monkeypatch):
    """`gh_unresolved` is re-read inside `run_gh_review()`, so its flag
    reaches that read through a pin, as `--job` does for run-plan."""
    from reasona import config_file, ship_plan
    from reasona.ship_plan import ShipPlanResult

    plan = tmp_path / "09-sample.md"
    plan.write_text("# irrelevant\n")
    seen = {}

    def _fake_run_ship_plan(**kw):
        seen["resolved"] = config_file.resolve_option(
            config_file.SHIP_PLAN, "gh_unresolved",
            project_cfg={"ship_plan": {"gh_unresolved": "stop"}}, global_cfg={}, env={},
        )
        return ShipPlanResult(plan_path=str(plan), passed=True, reason="merged")

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    rc = main(["ship-plan", str(plan), "--workdir", str(tmp_path), "--gh-unresolved", "skip"])
    assert rc == 0
    assert seen["resolved"] == "skip"


def test_run_plan_gh_review_max_wait_defaults_to_unpinned(tmp_path, monkeypatch):
    """Not 1200: a number here would be indistinguishable from an operator
    typing `--gh-review-max-wait 1200`, which `run_gh_review()` reads as
    "pin this run" and stops re-reading `run_plan.gh_review_max_wait_s`
    per poll. The 1200 lives in `config_file.DEFAULT_LIMITS`."""
    from reasona import config_file, orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["gh_review_max_wait_seconds"] = kw["gh_review_max_wait_seconds"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0
    assert seen == {"gh_review_max_wait_seconds": None}
    assert config_file.RUN_PLAN_DEFAULTS["gh_review_max_wait_s"] == 1200


def test_run_plan_gh_review_max_wait_flag_reaches_orchestrate(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["gh_review_max_wait_seconds"] = kw["gh_review_max_wait_seconds"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--gh-review-max-wait", "120"])
    assert rc == 0
    assert seen == {"gh_review_max_wait_seconds": 120}


def test_run_plan_review_flag_given_once_is_a_single_reviewer(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["resolved"] = kw["resolved"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--review", "claude:opus"])
    assert rc == 0
    assert [r.model for r in seen["resolved"]["review_all"]] == ["opus"]


def test_run_plan_review_flag_repeated_resolves_multiple_reviewers(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["resolved"] = kw["resolved"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main([
        "run-plan", str(plan), "--workdir", str(workdir),
        "--review", "claude:opus:high", "--review", "codex:o1:max,ocr",
    ])
    assert rc == 0
    reviewers = seen["resolved"]["review_all"]
    # "codex:o1:max,ocr" is one flag value carrying a comma -- split_specs
    # reads it as two independent specs, not a single spec plus an OCR
    # marker, so this one repeated flag resolves to three reviewers total.
    assert [r.model for r in reviewers] == ["opus", "o1", ""]
    assert [r.adapter for r in reviewers] == ["claude", "codex", "ocr"]
    assert seen["resolved"]["review"].model == "opus"  # first stays the single-value representative
    assert "review_ocr_requested" not in seen["resolved"]


def test_run_plan_skip_dev_reaches_orchestrate(tmp_path, monkeypatch):
    """Cycle-0 dispatch (per unit, ledger-checked) now lives entirely in
    `orchestrate.run_plan()` -- `cli.py` only threads `--skip-dev` through
    as a plain kwarg."""
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["skip_dev"] = kw["skip_dev"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--skip-dev"])
    assert rc == 0
    assert seen == {"skip_dev": True}


def test_run_plan_dev_flag_reaches_orchestrate(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["dev_flag"] = kw["dev_flag"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--dev", "claude:opus"])
    assert rc == 0
    assert seen["dev_flag"] == "claude:opus"


# --- ledger-based resume ------------------------------------------------------

def test_run_plan_restart_resets_the_unfinished_units_only(tmp_path, monkeypatch):
    """`--restart` discards the unfinished work and the run that follows is
    an ordinary one. The flag used to suppress the ledger entirely, which
    switched off both sources of "this unit already merged" -- the ledger
    record and the `gh pr list --state merged` sweep -- so it re-developed
    units GitHub already showed as done."""
    from reasona import ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    ledger.mark_unit_terminal(workdir, "plan", "pr-1", status="shipped", reason="an earlier run")
    reset = {}

    def _fake_restart_units(workdir, plan_name, units, **kw):
        reset["stages"] = [u.stage_name for u in units]
        return reset["stages"]

    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())
    monkeypatch.setattr(orchestrate, "restart_units", _fake_restart_units)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--restart"])
    assert rc == 0
    assert reset["stages"] == ["pr-1"]
    assert ledger.unit_status(workdir, "plan", "pr-1") == "shipped", (
        "the CLI itself must not clear anything -- restart_units() decides what survives"
    )


def test_run_plan_restart_is_scoped_by_until_pr(tmp_path, monkeypatch):
    """`--until-pr` names the closure the run will execute. Discarding a
    worktree, or closing a PR, for a unit outside it is destroying work the
    operator did not ask about."""
    from reasona import orchestrate

    plan = tmp_path / "plan.md"
    plan.write_text(
        "## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n\n"
        "## PR 2: consumer\ntype: feat\ndepends_on: 1\n\n- [ ] y\n\n"
        "## PR 3: unrelated\ntype: feat\ndepends_on: none\n\n- [ ] z\n"
    )
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    reset = {}

    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())
    monkeypatch.setattr(
        orchestrate, "restart_units",
        lambda workdir, plan_name, units, **kw: reset.setdefault("stages", [u.stage_name for u in units]),
    )

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--restart", "--until-pr", "2"])
    assert rc == 0
    assert reset["stages"] == ["pr-1", "pr-2"], "PR 3 is outside the closure and must be left alone"


def test_run_plan_skip_pr_reaches_orchestrate_as_a_list(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["skip_pr"] = kw["skip_pr"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)
    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--skip-pr", "2, 3"]) == 0
    assert seen == {"skip_pr": ["2", "3"]}


def test_run_plan_restart_leaves_a_skipped_unit_alone(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan = tmp_path / "plan.md"
    plan.write_text(
        "## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n\n"
        "## PR 2: consumer\ntype: feat\ndepends_on: 1\n\n- [ ] y\n\n"
        "## PR 3: sibling\ntype: feat\ndepends_on: 1\n\n- [ ] z\n"
    )
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    reset = {}

    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())
    monkeypatch.setattr(
        orchestrate, "restart_units",
        lambda workdir, plan_name, units, **kw: reset.setdefault("stages", [u.stage_name for u in units]),
    )

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--restart", "--until-pr", "2", "--skip-pr", "3"])
    assert rc == 0
    assert reset["stages"] == ["pr-1", "pr-2"]


# --- docs/plans/07-contract-gate.md PR 4: --accept-plan-change / --reject-plan-change ---

def test_run_plan_accept_plan_change_reaches_orchestrate_as_a_list(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["accept_plan_change"] = kw["accept_plan_change"]
        seen["reject_plan_change"] = kw["reject_plan_change"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--accept-plan-change", "2, 3"])
    assert rc == 0
    assert seen["accept_plan_change"] == ["2", "3"]
    assert seen["reject_plan_change"] is None


def test_run_plan_reject_plan_change_reaches_orchestrate_as_a_list(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["accept_plan_change"] = kw["accept_plan_change"]
        seen["reject_plan_change"] = kw["reject_plan_change"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--reject-plan-change", "4"])
    assert rc == 0
    assert seen["accept_plan_change"] is None
    assert seen["reject_plan_change"] == ["4"]


def test_run_plan_without_either_flag_passes_none_for_both(tmp_path, monkeypatch):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["accept_plan_change"] = kw["accept_plan_change"]
        seen["reject_plan_change"] = kw["reject_plan_change"]
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    rc = main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 0
    assert seen == {"accept_plan_change": None, "reject_plan_change": None}


def _held_unit_evidence(workdir):
    """A unit worktree directory and a ledger carrying a hold record --
    what `--restart` would discard and a resolution reads."""
    from reasona import ledger, worktree

    path = worktree.unit_worktree_path(workdir, "plan", "pr-1")
    path.mkdir(parents=True)
    (path / "marker.txt").write_text("evidence\n")
    record = {"base_sha": "b", "base_blob": "bb", "head_sha": "h", "head_blob": "hh", "entries": []}
    ledger.save_contract_hold(workdir, "plan", "pr-1", record)
    ledger_file = ledger.unit_dir(workdir, "plan", "pr-1") / "ledger.json"
    return path, record, ledger_file, ledger_file.read_text()


@pytest.mark.parametrize("flag", ["--accept-plan-change", "--reject-plan-change"])
@pytest.mark.parametrize("value", ["1", "", " , "])
def test_run_plan_restart_with_a_resolution_flag_is_refused(tmp_path, monkeypatch, capsys, flag, value):
    """docs/plans/07-contract-gate.md PR 4: refused in `cli._cmd_run_plan()`,
    BEFORE `orchestrate.restart_units()` runs -- asserted on the worktree
    and the ledger, not on the exit code alone. Keyed on the flag being
    given, so an empty value cannot slip past it."""
    from reasona import ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    path, record, ledger_file, ledger_before = _held_unit_evidence(workdir)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: pytest.fail("must not run"))

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--restart", flag, value])

    assert rc == 1
    err = capsys.readouterr().err
    assert ("--restart cannot be combined" in err) if value.strip(" ,") else ("needs at least one unit index" in err)
    assert (path / "marker.txt").is_file()
    assert ledger_file.read_text() == ledger_before
    assert ledger.read_contract_hold(workdir, "plan", "pr-1") == record


@pytest.mark.parametrize("flag", ["--accept-plan-change", "--reject-plan-change"])
@pytest.mark.parametrize("value", ["", " , "])
def test_run_plan_resolution_flag_without_an_index_is_refused(tmp_path, monkeypatch, capsys, flag, value):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: pytest.fail("must not run"))

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), flag, value])

    assert rc == 1
    assert "needs at least one unit index" in capsys.readouterr().err


def test_run_plan_restart_alone_is_unaffected(tmp_path, monkeypatch):
    """The refusal is only for `--restart` COMBINED with a resolution flag
    -- plain `--restart` must keep working exactly as before."""
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())
    monkeypatch.setattr(orchestrate, "restart_units", lambda workdir, plan_name, units, **kw: [])

    rc = main(["run-plan", str(plan), "--workdir", str(workdir), "--restart"])
    assert rc == 0


# --- workdir resolution ------------------------------------------------------

def _args(**kw):
    import argparse
    return argparse.Namespace(**kw)


def test_absent_workdir_resolves_to_an_absolute_cwd(tmp_path, monkeypatch):
    """`--workdir` omitted means the current directory, but ABSOLUTE.

    A relative workdir propagates into the path handed to an agent, and an
    agent runs inside a per-task git worktree where a relative path resolves
    against THAT tree -- observed live as an agent writing its report into
    its own worktree and dying on `error_max_turns` while the driver recorded
    ERROR.
    """
    from reasona.cli import _workdir

    monkeypatch.chdir(tmp_path)
    got = _workdir(_args(workdir=None))
    assert got.is_absolute()
    assert got == tmp_path.resolve()


def test_a_relative_workdir_is_resolved(tmp_path, monkeypatch):
    from reasona.cli import _workdir

    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path)
    assert _workdir(_args(workdir="sub")) == (tmp_path / "sub").resolve()


def test_an_absolute_workdir_is_preserved(tmp_path):
    from reasona.cli import _workdir

    assert _workdir(_args(workdir=str(tmp_path))) == tmp_path.resolve()


# --- refine-plan runs in its own worktree (docs/plans/01-3-make-plan-worktree.md PR 2) ----

_REFINE_PLAN_VALID_PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
    type: feat
    depends_on: []
    files: [src/x.py]
---

## PR 1: Add a feature

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""

_REFINE_PLAN_REVIEW_PASS = """=== reasona-plan-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
=== END ==="""

_REFINE_PLAN_DEV_PASS = """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed it
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""


def _refine_plan_fake_dispatch(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
    return _REFINE_PLAN_REVIEW_PASS if role == "plan_reviewer" else _REFINE_PLAN_DEV_PASS


def test_refine_plan_converges_by_copying_the_finished_document_back_and_removing_the_worktree(tmp_path, monkeypatch):
    import subprocess

    from reasona.plan import orchestrate as plan_orchestrate

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "t@t.example"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), check=True)
    plan = repo / "plan.md"
    plan.write_text(_REFINE_PLAN_VALID_PLAN, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(plan_orchestrate, "dispatch_role", _refine_plan_fake_dispatch)

    rc = main(["refine-plan", str(plan), "--workdir", str(repo)])

    assert rc == 0
    assert not plan_orchestrate.worktree.run_worktree_path(repo, "plan").is_dir()
    assert plan.read_text() == _REFINE_PLAN_VALID_PLAN  # dev never changed it, so the copy-back is a no-op content-wise


def test_refine_plan_on_a_non_git_target_runs_in_place_without_a_worktree(tmp_path, monkeypatch):
    from reasona.plan import orchestrate as plan_orchestrate

    plan = tmp_path / "plan.md"
    plan.write_text(_REFINE_PLAN_VALID_PLAN, encoding="utf-8")

    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(plan_orchestrate, "dispatch_role", _refine_plan_fake_dispatch)

    rc = main(["refine-plan", str(plan), "--workdir", str(tmp_path)])

    assert rc == 0
    assert not (tmp_path / ".worktrees").exists()


# --- reasona stop ---------------------------------------------------------

def test_stop_writes_a_pending_request_the_ledger_can_see(tmp_path):
    from reasona import ledger

    plan, workdir = _plan(tmp_path)
    rc = main(["stop", str(plan), "--workdir", str(workdir), "--reason", "checking something"])

    assert rc == 0
    stop = ledger.stop_requested(workdir, "plan")
    assert stop is not None
    assert stop["reason"] == "checking something"


def test_stop_clear_cancels_a_pending_request(tmp_path):
    from reasona import ledger

    plan, workdir = _plan(tmp_path)
    ledger.request_stop(workdir, "plan", reason="x")

    rc = main(["stop", str(plan), "--workdir", str(workdir), "--clear"])

    assert rc == 0
    assert ledger.stop_requested(workdir, "plan") is None


def test_stop_on_a_missing_plan_file_fails_without_writing_anything(tmp_path):
    from reasona import ledger

    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    rc = main(["stop", str(tmp_path / "never-written.md"), "--workdir", str(workdir)])

    assert rc == 1
    assert ledger.stop_requested(workdir, "never-written") is None


_STOP_FORK_PLAN = """\
---
plan: mixed
pr_units:
  - index: 1
    title: shared contract
    files: [crates/core/src/lib.rs]
  - index: 2
    title: rust consumer
    depends_on: [1]
    files: [crates/flow/src/x.rs]
  - index: 3
    title: python consumer
    depends_on: [1]
    files: [services/api/ingest.py]
---

## PR 1: shared contract

- [ ] define it

## PR 2: rust consumer

- [ ] use it

## PR 3: python consumer

- [ ] use it
"""


def test_stop_after_pr_writes_the_validated_closure(tmp_path):
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["stop", str(plan), "--workdir", str(workdir), "--after-pr", "1"])

    assert rc == 0
    stop = ledger.stop_requested(workdir, "plan")
    assert stop["targets"] == ["1"]


def test_stop_after_pr_splits_a_comma_separated_list(tmp_path):
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["stop", str(plan), "--workdir", str(workdir), "--after-pr", "2, 3"])

    assert rc == 0
    assert ledger.stop_requested(workdir, "plan")["targets"] == ["2", "3"]


def test_stop_after_pr_rejects_an_unknown_index_without_writing_anything(tmp_path):
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["stop", str(plan), "--workdir", str(workdir), "--after-pr", "99"])

    assert rc == 1
    assert ledger.stop_requested(workdir, "plan") is None


def test_stop_after_pr_rejects_naming_only_one_branch_of_a_fork(tmp_path, capsys):
    """Same rule `--until-pr` enforces (`orchestrate.resolve_named_pr_
    closure()`, shared): pr-2 and pr-3 both depend on pr-1 but not on each
    other -- naming only pr-2 leaves pr-3 half-decided."""
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["stop", str(plan), "--workdir", str(workdir), "--after-pr", "2"])

    assert rc == 1
    assert ledger.stop_requested(workdir, "plan") is None
    assert "--skip-pr" not in capsys.readouterr().err, "stop has no --skip-pr to suggest"


def test_stop_without_after_pr_is_unconditional(tmp_path):
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["stop", str(plan), "--workdir", str(workdir)])

    assert rc == 0
    assert ledger.stop_requested(workdir, "plan")["targets"] == []
    assert ledger.stop_requested(workdir, "plan")["mode"] == "now"


def test_stop_drain_writes_a_drain_request(tmp_path):
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    rc = main(["stop", str(plan), "--workdir", str(workdir), "--drain"])

    assert rc == 0
    stop = ledger.stop_requested(workdir, "plan")
    assert stop["mode"] == "drain"
    assert stop["targets"] == []


def test_stop_drain_and_after_pr_cannot_be_combined(tmp_path):
    from reasona import ledger

    plan = tmp_path / "plan.md"
    plan.write_text(_STOP_FORK_PLAN)
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    with pytest.raises(SystemExit):
        main(["stop", str(plan), "--workdir", str(workdir), "--drain", "--after-pr", "1"])
    assert ledger.stop_requested(workdir, "plan") is None


# --- ship-plan ----------------------------------------------------------------

def test_ship_plan_help_exits_0(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["ship-plan", "--help"])
    assert exc.value.code == 0


def test_ship_plan_normalizes_workdir_to_an_absolute_path(tmp_path, monkeypatch):
    from reasona import ship_plan

    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    plan = tmp_path / "plan.md"
    plan.write_text("# irrelevant\n")

    seen = {}

    def _fake_run_ship_plan(*, plan_file, workdir, **kw):
        seen["workdir"] = workdir
        from reasona.ship_plan import ShipPlanResult

        return ShipPlanResult(plan_path=plan_file, passed=True, reason="ok")

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    rc = main(["ship-plan", str(plan), "--workdir", "sub"])

    assert rc == 0
    assert seen["workdir"] == (tmp_path / "sub").resolve()
    assert seen["workdir"].is_absolute()


def test_ship_plan_keeps_its_summary_and_progress_in_its_own_log(tmp_path, monkeypatch, capsys):
    """ship-plan printed its result to stderr alone, so a reboot that took
    the console copy took the only record. It now keeps a `run.log` and a
    `summary.jsonl` like run-plan and refine-plan, in its own stage directory
    so a run-plan of the same plan never shares the file."""
    import json

    from reasona import console, ledger, ship_plan
    from reasona.ship_plan import ShipPlanResult

    plan = tmp_path / "09-sample.md"
    plan.write_text("# irrelevant\n")
    result = ShipPlanResult(
        plan_path=str(plan), passed=True, reason="merged", pr_url="https://gh/pr/5", merged=True,
        merge_reason="squash-merged", merge_sha="abc123",
    )

    def _fake_run_ship_plan(**kw):
        console.report("ship-plan", "preflight passed")
        return result

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    assert main(["ship-plan", str(plan), "--workdir", str(tmp_path)]) == 0

    logdir = ledger.unit_dir(tmp_path, "09-sample", ship_plan.STAGE_NAME)
    text = (logdir / console.RUN_LOG).read_text(encoding="utf-8")
    assert " [ship-plan] preflight passed" in text
    assert text.endswith(" [summary]\n" + result.render() + "\n")
    [row] = [json.loads(r) for r in (logdir / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()]
    assert (row["command"], row["plan"], row["passed"], row["pr_url"], row["merged"], row["merge_sha"]) == (
        "ship-plan", "09-sample", True, "https://gh/pr/5", True, "abc123",
    )
    assert not (ledger.run_dir(tmp_path, "09-sample") / console.SUMMARY_LOG).exists()
    assert result.render() in capsys.readouterr().err


def test_ship_plan_normalizes_a_relative_plan_file_against_workdir(tmp_path, monkeypatch):
    """`ship_plan.run_ship_plan()` requires its `plan_file` to name the same
    file `preflight()`/`_ship_set_path()` read/normalize (see both of their
    own docstrings), which a relative `plan_file` only does while the
    process CWD is `workdir` -- not guaranteed here, since `--workdir` can
    point anywhere. A relative `plan_file` must resolve against `workdir`,
    not the CWD `_cmd_ship_plan` happens to run from."""
    from reasona import ship_plan

    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    workdir = tmp_path / "target-repo"
    (workdir / "docs" / "plans").mkdir(parents=True)
    plan_rel = "docs/plans/09-sample.md"
    (workdir / plan_rel).write_text("# irrelevant\n")

    seen = {}

    def _fake_run_ship_plan(*, plan_file, workdir, **kw):
        seen["plan_file"] = plan_file
        from reasona.ship_plan import ShipPlanResult

        return ShipPlanResult(plan_path=plan_file, passed=True, reason="ok")

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    rc = main(["ship-plan", plan_rel, "--workdir", str(workdir)])

    assert rc == 0
    assert seen["plan_file"] == str((workdir / plan_rel).resolve())


def test_ship_plan_refuses_a_second_run_already_in_progress(tmp_path, capsys):
    from reasona import run_lock

    plan = tmp_path / "plan.md"
    plan.write_text("# irrelevant\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    with run_lock.acquire(workdir, "plan", "ship-plan"):
        rc = main(["ship-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 1
    assert "already running against plan" in capsys.readouterr().err


def test_ship_plan_dev_flag_reaches_model_resolution(tmp_path, monkeypatch):
    """`_cmd_ship_plan` resolves models itself (`resolve_all(...,
    flags={"dev": args.dev})`) and hands the already-resolved dict to
    `run_ship_plan()` -- `--dev` never reaches `run_ship_plan()`'s own
    `dev_flag` parameter directly, so the only place this flag's effect is
    observable is the `resolve_all()` call itself."""
    from reasona import model_config, ship_plan

    plan = tmp_path / "plan.md"
    plan.write_text("# irrelevant\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    seen = {}

    def _fake_resolve_all(*, workdir, flags=None):
        seen["flags"] = flags
        return {}

    def _fake_run_ship_plan(*, plan_file, workdir, **kw):
        from reasona.ship_plan import ShipPlanResult

        return ShipPlanResult(plan_path=plan_file, passed=True, reason="ok")

    monkeypatch.setattr(model_config, "resolve_all", _fake_resolve_all)
    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    rc = main(["ship-plan", str(plan), "--workdir", str(workdir), "--dev", "opus"])

    assert rc == 0
    assert seen["flags"] == {"dev": "opus"}


def test_ship_plan_no_merge_flag_reaches_the_driver(tmp_path, monkeypatch):
    from reasona import ship_plan

    plan = tmp_path / "plan.md"
    plan.write_text("# irrelevant\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    seen = {}

    def _fake_run_ship_plan(*, plan_file, workdir, merge, **kw):
        seen["merge"] = merge
        from reasona.ship_plan import ShipPlanResult

        return ShipPlanResult(plan_path=plan_file, passed=True, reason="ok")

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    rc = main(["ship-plan", str(plan), "--workdir", str(workdir), "--no-merge"])

    assert rc == 0
    assert seen["merge"] is False


def test_ship_plan_returns_1_on_failure(tmp_path, monkeypatch):
    from reasona import ship_plan

    plan = tmp_path / "plan.md"
    plan.write_text("# irrelevant\n")
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    def _fake_run_ship_plan(*, plan_file, workdir, **kw):
        from reasona.ship_plan import ShipPlanResult

        return ShipPlanResult(plan_path=plan_file, passed=False, reason="nope")

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)

    rc = main(["ship-plan", str(plan), "--workdir", str(workdir)])

    assert rc == 1


# --- generated limit flags ----------------------------------------------------

@pytest.mark.parametrize("command,section", [
    ("run-plan", "run_plan"), ("refine-plan", "refine_plan"), ("ship-plan", "ship_plan"),
])
def test_every_cap_a_command_reads_has_exactly_one_flag(command, section):
    """Generated FROM the scope, so a key added to the defaults cannot ship
    without its flag -- and an aliased key (`--max-cycles`,
    `--gh-review-max-wait`) must not gain a second spelling."""
    from reasona import cli, config_file

    scope = {"run_plan": config_file.RUN_PLAN, "refine_plan": config_file.REFINE_PLAN,
             "ship_plan": config_file.SHIP_PLAN}[section]
    sub = cli.build_parser()._subparsers._group_actions[0].choices[command]
    aliases = cli._LIMIT_FLAG_ALIASES.get(section, {})

    generated = {a.dest[len("limit_"):] for a in sub._actions if a.dest.startswith("limit_")}
    assert generated == set(scope.defaults) - set(aliases)

    # The aliased keys are reachable, just under their established names.
    dests = {a.dest for a in sub._actions}
    for key, alias_dest in aliases.items():
        assert key in scope.defaults
        assert alias_dest in dests
        assert f"limit_{key}" not in dests


def test_gh_unresolved_help_names_the_required_check_exception():
    """`--help` must not go on promising that `skip` proceeds without any
    unresolved check -- an operator reading it needs to know a required
    check is reported and blocks instead (docs/plans/06-required-checks.md
    PR 5)."""
    from reasona import cli

    sub = cli.build_parser()._subparsers._group_actions[0].choices["run-plan"]
    action = next(a for a in sub._actions if a.dest == "opt_gh_unresolved")
    assert "required" in action.help


def test_a_limit_flag_reaches_the_resolver(tmp_path, monkeypatch):
    """End to end: the flag outranks a project reasona.yml that sets the
    same key."""
    from reasona import config_file, orchestrate

    plan, workdir = _plan(tmp_path)
    (workdir / ".reasona").mkdir(parents=True, exist_ok=True)
    (workdir / ".reasona" / "reasona.yml").write_text("run_plan:\n  review_cycles: 9\n")
    seen = {}

    def _fake_run_plan(**kw):
        seen["review_cycles"] = config_file.resolve_limit(
            config_file.RUN_PLAN, "review_cycles",
            project_cfg=config_file.load_project(workdir), global_cfg={}, env={},
        )
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)
    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--review-cycles", "2"]) == 0
    assert seen["review_cycles"] == 2

    seen.clear()
    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 0
    assert seen["review_cycles"] == 9  # unflagged, the file is back in charge


def test_a_command_line_pin_does_not_leak_into_the_next_command(tmp_path, monkeypatch):
    """Pins are process state. `_pin_limit_flags()` writes the whole scope
    every time, so an unflagged run must CLEAR what a flagged one set --
    not inherit it."""
    from reasona import config_file, orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    main(["run-plan", str(plan), "--workdir", str(workdir), "--scan-cycles", "2"])
    assert config_file.flag_pin(config_file.RUN_PLAN, "scan_cycles") == 2

    main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert config_file.flag_pin(config_file.RUN_PLAN, "scan_cycles") is None


# --- no_ship / no_merge as settings -------------------------------------------


def _ship_merge(tmp_path, monkeypatch, argv_extra, *, cfg=None, env=None):
    """What `run-plan` resolved `ship`/`merge` to for this invocation."""
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    if cfg is not None:
        (workdir / ".reasona").mkdir(parents=True, exist_ok=True)
        (workdir / ".reasona" / "reasona.yml").write_text(cfg, encoding="utf-8")
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    seen = {}

    def _fake_run_plan(**kw):
        seen.update(ship=kw["ship"], merge=kw["merge"])
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)
    assert main(["run-plan", str(plan), "--workdir", str(workdir), *argv_extra]) == 0
    return seen


def test_no_merge_resolves_from_the_project_config(tmp_path, monkeypatch):
    seen = _ship_merge(tmp_path, monkeypatch, [], cfg="run_plan:\n  no_merge: true\n")
    assert seen == {"ship": True, "merge": False}


def test_no_ship_from_the_config_also_disables_merge(tmp_path, monkeypatch):
    seen = _ship_merge(tmp_path, monkeypatch, [], cfg="run_plan:\n  no_ship: true\n")
    assert seen == {"ship": False, "merge": False}


def test_the_env_var_switches_a_configured_no_merge_off(tmp_path, monkeypatch):
    """The bool-option contract: a generated `--no-merge` is `store_true`
    and cannot switch a file's `true` back off, so the env layer above it
    is how one run opts out."""
    seen = _ship_merge(
        tmp_path, monkeypatch, [],
        cfg="run_plan:\n  no_merge: true\n", env={"REASONA_RUN_PLAN_NO_MERGE": "off"},
    )
    assert seen == {"ship": True, "merge": True}


def test_nothing_set_still_ships_and_merges(tmp_path, monkeypatch):
    assert _ship_merge(tmp_path, monkeypatch, []) == {"ship": True, "merge": True}


def test_a_non_boolean_no_merge_is_a_config_error(tmp_path, monkeypatch):
    """Same treatment as every other bool option: a value this code cannot
    use stops the run rather than being read as "not configured"."""
    from reasona import config_file, orchestrate

    plan, workdir = _plan(tmp_path)
    (workdir / ".reasona").mkdir(parents=True, exist_ok=True)
    (workdir / ".reasona" / "reasona.yml").write_text("run_plan:\n  no_merge: maybe\n", encoding="utf-8")
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())
    with pytest.raises(config_file.ConfigError, match="no_merge"):
        main(["run-plan", str(plan), "--workdir", str(workdir)])


def test_ship_plan_reads_no_merge_from_the_config(tmp_path, monkeypatch):
    from reasona import ship_plan

    plan = tmp_path / "plan.md"
    plan.write_text("# irrelevant\n")
    workdir = tmp_path / "target-repo"
    (workdir / ".reasona").mkdir(parents=True)
    (workdir / ".reasona" / "reasona.yml").write_text("ship_plan:\n  no_merge: true\n", encoding="utf-8")
    seen = {}

    def _fake_run_ship_plan(*, plan_file, workdir, merge, **kw):
        seen["merge"] = merge
        from reasona.ship_plan import ShipPlanResult

        return ShipPlanResult(plan_path=plan_file, passed=True, reason="ok")

    monkeypatch.setattr(ship_plan, "run_ship_plan", _fake_run_ship_plan)
    assert main(["ship-plan", str(plan), "--workdir", str(workdir)]) == 0
    assert seen == {"merge": False}


def test_ship_plan_has_no_no_ship_option(tmp_path):
    from reasona import config_file

    assert "no_ship" not in config_file.SHIP_PLAN_OPTIONS
    assert config_file.SHIP_PLAN_OPTIONS["no_merge"] is False


# --- `prompts --show`: the prompt a role would be given ---------------------------

def test_prompts_show_prints_the_packaged_prompt_exactly(tmp_path, monkeypatch, capsys):
    """Byte for byte, so redirecting it into `.reasona/prompts/<profile>/`
    starts an override from the text that was in force. The packaged layer
    holds a template and its fragments, not a file to copy."""
    from reasona.prompt_profile import resolve_prompt

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")

    rc = main(["prompts", "--workdir", str(tmp_path), "--show", "review", "--profile", "rust-dev"])

    out = capsys.readouterr().out
    assert rc == 0
    assert out == resolve_prompt("review", profile="rust-dev", workdir=tmp_path)
    assert "src/session.rs:142 rotate_token" in out and "$" not in out


def test_prompts_show_follows_the_configured_profile_and_the_project_layer(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    monkeypatch.delenv("REASONA_DEV_PROFILE", raising=False)
    (tmp_path / ".reasona" / "prompts" / "house").mkdir(parents=True)
    (tmp_path / ".reasona" / "prompts" / "house" / "bugbot.md").write_text("house bugbot\n", encoding="utf-8")
    (tmp_path / ".reasona" / "reasona.yml").write_text("dev-profile: house\n", encoding="utf-8")

    rc = main(["prompts", "--workdir", str(tmp_path), "--show", "bugbot"])

    assert rc == 0
    assert capsys.readouterr().out == "house bugbot\n"


def test_prompts_show_fails_for_a_prompt_that_does_not_resolve(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")

    rc = main(["prompts", "--workdir", str(tmp_path), "--show", "review", "--profile", "no-such-profile"])

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "no-such-profile" in captured.err


def test_prompts_without_show_still_lists_profiles(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")

    rc = main(["prompts", "--workdir", str(tmp_path)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "rust-dev: bugbot, compliance, final_audit, recheck, review" in out


def test_prompts_show_includes_what_the_repository_adds(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    profile_dir = tmp_path / ".reasona" / "prompts" / "go-dev"
    profile_dir.mkdir(parents=True)
    (profile_dir / "fragments.yaml").write_text("bugbot_rules: also report a stale write\n", encoding="utf-8")

    rc = main(["prompts", "--workdir", str(tmp_path), "--show", "bugbot", "--profile", "go-dev"])

    assert rc == 0
    assert "also report a stale write" in capsys.readouterr().out


def test_prompts_show_reports_a_fragments_file_it_cannot_use(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    profile_dir = tmp_path / ".reasona" / "prompts" / "go-dev"
    profile_dir.mkdir(parents=True)
    (profile_dir / "fragments.yaml").write_text("language_defects: replaces the Go list\n", encoding="utf-8")

    rc = main(["prompts", "--workdir", str(tmp_path), "--show", "bugbot", "--profile", "go-dev"])

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "language_defects" in captured.err


# --- env: applied to reasona's own environment -----------------------------------

_ENV_NAMES = ("REASONA_TEST_SET", "REASONA_TEST_NUMBER", "REASONA_TEST_UNSET")


@pytest.fixture
def env_names(monkeypatch):
    """Every name these tests touch, registered with `monkeypatch` so what
    `main()` writes into `os.environ` is undone after the test."""
    for name in _ENV_NAMES:
        monkeypatch.setenv(name, "before")
    return _ENV_NAMES


def _write_project_cfg(workdir, text):
    (workdir / ".reasona").mkdir(exist_ok=True)
    (workdir / ".reasona" / "reasona.yml").write_text(text)


def test_env_section_reaches_the_run_and_its_log_names_only(tmp_path, monkeypatch, env_names):
    import os

    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(
        workdir,
        "env:\n  REASONA_TEST_SET: /data/secret-value\n  REASONA_TEST_NUMBER: 3\n  REASONA_TEST_UNSET: null\n",
    )
    seen = {}

    def _fake_run_plan(**kw):
        seen.update({name: os.environ.get(name) for name in env_names})
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    assert seen == {"REASONA_TEST_SET": "/data/secret-value", "REASONA_TEST_NUMBER": "3", "REASONA_TEST_UNSET": None}
    log = (ledger.run_dir(workdir, "plan") / console.RUN_LOG).read_text(encoding="utf-8")
    assert log.splitlines()[0].endswith(
        " [reasona] env: set REASONA_TEST_SET, REASONA_TEST_NUMBER; unset REASONA_TEST_UNSET"
    )
    assert "secret-value" not in log
    console.set_enabled(True)


def test_no_env_section_leaves_the_environment_and_log_alone(tmp_path, monkeypatch, env_names):
    import os

    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen.update({name: os.environ.get(name) for name in env_names})
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    assert seen == {name: "before" for name in env_names}
    log = (ledger.run_dir(workdir, "plan") / console.RUN_LOG).read_text(encoding="utf-8")
    assert "env:" not in log
    console.set_enabled(True)


def test_env_null_for_a_variable_never_set_runs(tmp_path, monkeypatch, env_names):
    """A `null` left for a variable nothing defines -- e.g. a retired
    `ANTHROPIC_API_KEY1` -- is not an error."""
    import os

    from reasona import console, orchestrate

    monkeypatch.delenv("REASONA_TEST_UNSET")
    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, "env:\n  REASONA_TEST_UNSET: null\n")
    seen = {}

    def _fake_run_plan(**kw):
        seen["unset"] = os.environ.get("REASONA_TEST_UNSET", "absent")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    assert seen == {"unset": "absent"}
    console.set_enabled(True)


def test_env_section_applies_to_refine_plan_and_ship_plan_logs(tmp_path, monkeypatch, env_names):
    from reasona import console, ledger, ship_plan
    from reasona.plan import orchestrate as plan_orchestrate

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, "env:\n  REASONA_TEST_SET: /x\n")
    monkeypatch.setattr(plan_orchestrate, "run", lambda *a, **kw: (_ for _ in ()).throw(SystemExit(7)))
    monkeypatch.setattr(ship_plan, "run_ship_plan", lambda **kw: (_ for _ in ()).throw(SystemExit(7)))

    for command in ("refine-plan", "ship-plan"):
        with pytest.raises(SystemExit) as stopped:
            main([command, str(plan), "--workdir", str(workdir)])
        assert stopped.value.code == 7

    refine_log = plan_orchestrate.paths_for(plan, workdir).rundir / console.RUN_LOG
    ship_log = ledger.unit_dir(workdir, "plan", ship_plan.STAGE_NAME) / console.RUN_LOG
    for log in (refine_log, ship_log):
        assert log.read_text(encoding="utf-8").splitlines()[0].endswith(" [reasona] env: set REASONA_TEST_SET")
    console.set_enabled(True)


def test_bad_env_section_stops_before_the_command(tmp_path, monkeypatch, capsys, env_names):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, "env:\n  REASONA_TEST_SET: [a, b]\n")
    ran = []
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: ran.append(1))

    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 1

    assert ran == []
    assert "env" in capsys.readouterr().err


# --- run_plan.setup / run_plan.teardown ------------------------------------------


@pytest.fixture
def run_hooks(monkeypatch):
    """Each run-wide `lifecycle.run()` and each `orchestrate.run_plan()`, in order."""
    from reasona import lifecycle

    calls = []
    monkeypatch.setattr(
        lifecycle, "run",
        lambda hook, *, workdir, plan_name, log_base, tree=None: calls.append((hook.value, plan_name, workdir, log_base)),
    )
    return calls


def test_run_plan_runs_setup_before_the_units_and_teardown_after(tmp_path, monkeypatch, run_hooks):
    from reasona import ledger, orchestrate

    plan, workdir = _plan(tmp_path)

    def _fake_run_plan(**kw):
        run_hooks.append("units")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 0

    log_base = ledger.run_dir(workdir, "plan")
    assert run_hooks == [("setup", "plan", workdir, log_base), "units", ("teardown", "plan", workdir, log_base)]


@pytest.mark.parametrize("stop", [RuntimeError("unit thread crashed"), SystemExit(143), KeyboardInterrupt()])
def test_run_plan_runs_teardown_when_the_run_is_cut_short(tmp_path, monkeypatch, run_hooks, stop):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: (_ for _ in ()).throw(stop))

    with pytest.raises(type(stop)):
        main(["run-plan", str(plan), "--workdir", str(workdir)])

    assert [call[0] for call in run_hooks] == ["setup", "teardown"]


def test_run_plan_runs_teardown_when_the_plan_is_refused(tmp_path, monkeypatch, run_hooks):
    from reasona import orchestrate
    from reasona.plan_compile import PlanError

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: (_ for _ in ()).throw(PlanError("bad manifest")))

    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 1

    assert [call[0] for call in run_hooks] == ["setup", "teardown"]


@pytest.fixture
def completion(monkeypatch, run_hooks):
    """`orchestrate.complete_plan()`'s calls, answering with `completion.result`."""
    from reasona import orchestrate

    state = SimpleNamespace(result=None, calls=[])

    def _complete(*, units, scope, base, ship, merge, **_):
        run_hooks.append("plan_complete")
        state.calls.append({
            "units": [u.stage_name for u in units], "scope": list(scope), "base": base, "ship": ship, "merge": merge,
        })
        return state.result

    monkeypatch.setattr(orchestrate, "complete_plan", _complete)
    return state


def test_run_plan_runs_plan_complete_after_the_units_and_before_teardown(tmp_path, monkeypatch, completion, run_hooks):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: (run_hooks.append("units"), _shipped_result())[1])

    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 0

    assert [c if isinstance(c, str) else c[0] for c in run_hooks] == ["setup", "units", "plan_complete", "teardown"]
    assert completion.calls == [
        {"units": ["pr-1"], "scope": ["pr-1"], "base": "origin/main", "ship": True, "merge": True},
    ]


def test_run_plan_scopes_plan_complete_to_until_pr(tmp_path, monkeypatch, completion):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    plan.write_text(
        "## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n\n"
        "## PR 2: follow-up\ntype: feat\ndepends_on: 1\n\n- [ ] y\n"
    )
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    main(["run-plan", str(plan), "--workdir", str(workdir), "--until-pr", "1"])

    assert completion.calls[0]["units"] == ["pr-1", "pr-2"]
    assert completion.calls[0]["scope"] == ["pr-1"]


def test_run_plan_scopes_plan_complete_to_skip_pr(tmp_path, monkeypatch, completion):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    plan.write_text(
        "## PR 1: bootstrap\ntype: feat\ndepends_on: none\n\n- [ ] x\n\n"
        "## PR 2: follow-up\ntype: feat\ndepends_on: 1\n\n- [ ] y\n"
    )
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    main(["run-plan", str(plan), "--workdir", str(workdir), "--skip-pr", "2"])

    assert completion.calls[0]["scope"] == ["pr-1"]


@pytest.mark.parametrize("passed, code", [(True, 0), (False, 1)])
def test_run_plan_reports_plan_complete_and_fails_on_its_failure(tmp_path, monkeypatch, completion, passed, code):
    from reasona import console, ledger, orchestrate
    from reasona.plan_complete import Completion

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())
    line = "plan_complete: exit 0 in 1.0s" if passed else "plan_complete: FAILED -- exit 2 in 1.0s"
    completion.result = Completion(passed, line, {"status": "passed" if passed else "failed", "exit": 0 if passed else 2})

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == code

    run_dir = ledger.run_dir(workdir, "plan")
    assert line in (run_dir / console.RUN_LOG).read_text(encoding="utf-8")
    record = json.loads((run_dir / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()[-1])
    assert record["plan_complete"] == completion.result.record
    assert line in record["reports"]
    console.set_enabled(True)


def test_run_plan_without_plan_complete_records_none(tmp_path, monkeypatch, completion):
    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    summary = ledger.run_dir(workdir, "plan") / console.SUMMARY_LOG
    assert json.loads(summary.read_text(encoding="utf-8").splitlines()[-1])["plan_complete"] is None
    console.set_enabled(True)


@pytest.mark.parametrize("stop", [RuntimeError("unit thread crashed"), SystemExit(143)])
def test_run_plan_cut_short_does_not_run_plan_complete(tmp_path, monkeypatch, completion, run_hooks, stop):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: (_ for _ in ()).throw(stop))

    with pytest.raises(type(stop)):
        main(["run-plan", str(plan), "--workdir", str(workdir)])

    assert completion.calls == []


def test_run_plan_that_stops_before_its_units_runs_neither(tmp_path, run_hooks):
    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    assert main(["run-plan", str(tmp_path / "missing.md"), "--workdir", str(workdir)]) == 1

    assert run_hooks == []


def test_run_plan_with_no_lifecycle_command_runs_none(tmp_path, monkeypatch):
    """Through the real `lifecycle.run()`: no key, no command, no line."""
    from reasona import console, ledger, orchestrate

    plan, workdir = _plan(tmp_path)
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: _shipped_result())

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    log = (ledger.run_dir(workdir, "plan") / console.RUN_LOG).read_text(encoding="utf-8")
    assert "run_plan.setup" not in log
    assert "run_plan.teardown" not in log
    assert not (ledger.run_dir(workdir, "plan") / "lifecycle").exists()
    console.set_enabled(True)


def test_a_bad_env_section_does_not_keep_a_run_from_being_stopped(tmp_path, env_names):
    """`stop` starts no child process, and is how a running plan is ended."""
    from reasona import ledger

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, "env:\n  REASONA-TEST: x\n")

    assert main(["stop", str(plan), "--workdir", str(workdir)]) == 0

    assert ledger.stop_requested(workdir, "plan")


# --- read_only_paths: the paths every role may read outside its worktree --------


def test_read_only_paths_reach_every_prompt_and_the_log(tmp_path, monkeypatch, env_names):
    from reasona import console, ledger, orchestrate, role_preamble

    plan, workdir = _plan(tmp_path)
    store = tmp_path / "store"
    _write_project_cfg(workdir, f"env:\n  REASONA_TEST_SET: /x\nread_only_paths: [{store}]\n")
    seen = {}

    def _fake_run_plan(**kw):
        seen["dev"] = role_preamble.preamble("dev")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    assert f"\n    {store}\n" in seen["dev"]
    lines = (ledger.run_dir(workdir, "plan") / console.RUN_LOG).read_text(encoding="utf-8").splitlines()
    assert lines[0].endswith(" [reasona] env: set REASONA_TEST_SET")
    assert lines[1].endswith(f" [reasona] read_only_paths: {store}")
    console.set_enabled(True)


def test_no_read_only_paths_leave_prompts_and_log_alone(tmp_path, monkeypatch):
    from reasona import console, ledger, orchestrate, role_preamble

    plan, workdir = _plan(tmp_path)
    seen = {}

    def _fake_run_plan(**kw):
        seen["dev"] = role_preamble.preamble("dev")
        return _shipped_result()

    monkeypatch.setattr(orchestrate, "run_plan", _fake_run_plan)

    assert main(["run-plan", str(plan), "--workdir", str(workdir), "--quiet"]) == 0

    assert "Exception" not in seen["dev"]
    log = (ledger.run_dir(workdir, "plan") / console.RUN_LOG).read_text(encoding="utf-8")
    assert "[reasona] read_only_paths:" not in log
    console.set_enabled(True)


def test_read_only_paths_apply_to_refine_plan_and_ship_plan(tmp_path, monkeypatch):
    from reasona import console, ledger, role_preamble, ship_plan
    from reasona.plan import orchestrate as plan_orchestrate

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, "read_only_paths: [/srv/store]\n")
    seen = []

    def _stop(*a, **kw):
        seen.append(role_preamble.preamble("doc"))
        raise SystemExit(7)

    monkeypatch.setattr(plan_orchestrate, "run", _stop)
    monkeypatch.setattr(ship_plan, "run_ship_plan", _stop)

    for command in ("refine-plan", "ship-plan"):
        with pytest.raises(SystemExit):
            main([command, str(plan), "--workdir", str(workdir)])

    assert len(seen) == 2 and all("\n    /srv/store\n" in p for p in seen)
    refine_log = plan_orchestrate.paths_for(plan, workdir).rundir / console.RUN_LOG
    ship_log = ledger.unit_dir(workdir, "plan", ship_plan.STAGE_NAME) / console.RUN_LOG
    for log in (refine_log, ship_log):
        assert log.read_text(encoding="utf-8").splitlines()[0].endswith(" [reasona] read_only_paths: /srv/store")
    console.set_enabled(True)


def test_read_only_path_in_the_main_checkout_stops_before_the_command(tmp_path, monkeypatch, capsys):
    from reasona import orchestrate

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, f"read_only_paths: [{workdir / '.data'}]\n")
    ran = []
    monkeypatch.setattr(orchestrate, "run_plan", lambda **kw: ran.append(1))

    assert main(["run-plan", str(plan), "--workdir", str(workdir)]) == 1

    assert ran == []
    assert "main checkout" in capsys.readouterr().err


def test_bad_read_only_paths_do_not_keep_a_run_from_being_stopped(tmp_path):
    from reasona import ledger

    plan, workdir = _plan(tmp_path)
    _write_project_cfg(workdir, "read_only_paths: relative\n")

    assert main(["stop", str(plan), "--workdir", str(workdir)]) == 0

    assert ledger.stop_requested(workdir, "plan")


# --- a relative PWD inherited from the launching shell ---

def _repo_with_post_checkout_hook(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
        cwd=repo, check=True,
    )
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho ran >> {tmp_path / 'hook.log'}\n")
    hook.chmod(0o755)
    return repo


def test_main_makes_a_relative_pwd_absolute(tmp_path, monkeypatch):
    """A tmux shell started with `-c <dir>` can export `PWD=.`. git trusts
    `$PWD` when it names the current directory, which `.` always does, so
    it computed `./.git` and ran a new worktree's post-checkout hook as
    `./.git/hooks/post-checkout` from inside the worktree, where `.git` is
    a file."""
    import os

    from reasona import worktree

    repo = _repo_with_post_checkout_hook(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PWD", ".")

    with pytest.raises(SystemExit):
        main(["--version"])

    assert os.environ["PWD"] == os.getcwd()
    worktree._create_worktree_or_raise(repo, repo / ".worktrees" / "p" / "pr-1", "b1", "HEAD", "pr-1")
    assert (tmp_path / "hook.log").read_text() == "ran\n"


def test_main_leaves_an_absolute_pwd_alone(tmp_path, monkeypatch):
    import os

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PWD", "/somewhere/else")

    with pytest.raises(SystemExit):
        main(["--version"])

    assert os.environ["PWD"] == "/somewhere/else"
