import json

from reasona import cycles_log, ledger
from reasona.dashboard_state import collect_refine_plan_state, collect_state
from reasona.plan import finding_key
from reasona.plan import state as plan_state


def _write_cycle_record(workdir, **fields):
    path = cycles_log.cycles_path(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(fields) + "\n")

PLAN = """\
---
plan: sample
pr_units:
  - index: 1
    title: "shared contract"
    files: [src/a.py]
  - index: 2
    title: "consumer one"
    depends_on: [1]
    files: [src/b.py]
  - index: 3
    title: "consumer two"
    depends_on: [1]
    files: [src/c.py]
  - index: 4
    title: "final assembly"
    depends_on: [2, 3]
    files: [src/d.py]
---

## PR 1: shared contract

- [ ] do it

## PR 2: consumer one

- [ ] do it

## PR 3: consumer two

- [ ] do it

## PR 4: final assembly

- [ ] do it
"""


def test_collect_state_reports_every_unit_pending_before_any_run(tmp_path):
    state = collect_state(tmp_path, "sample", PLAN)
    assert state["plan_name"] == "sample"
    assert [u["index"] for u in state["units"]] == ["1", "2", "3", "4"]
    for u in state["units"]:
        assert u["status"] == "pending"
        assert u["dev_done"] is False


def test_collect_state_assigns_layout_levels_from_depends_on(tmp_path):
    state = collect_state(tmp_path, "sample", PLAN)
    by_index = {u["index"]: u for u in state["units"]}
    assert by_index["1"]["level"] == 0
    assert by_index["2"]["level"] == 1
    assert by_index["3"]["level"] == 1
    assert by_index["4"]["level"] == 2  # depends on two level-1 units


def test_collect_state_reports_depends_on_filtered_to_units_in_this_plan(tmp_path):
    state = collect_state(tmp_path, "sample", PLAN)
    by_index = {u["index"]: u for u in state["units"]}
    assert by_index["4"]["depends_on"] == ["2", "3"]
    assert by_index["1"]["depends_on"] == []


def test_collect_state_reflects_a_dispatched_units_ledger(tmp_path):
    ledger.mark_dev_dispatched(tmp_path, "sample", "pr-1")
    ledger.save_progress(tmp_path, "sample", "pr-1", {"phase": "review", "review_cycle": 2})

    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["dev_done"] is True
    assert unit["status"] == "running"  # no terminal status yet, but progress exists
    assert unit["phase"] == "review"
    assert unit["review_cycle"] == 2


def test_collect_state_reflects_a_terminal_status(tmp_path):
    ledger.mark_unit_terminal(tmp_path, "sample", "pr-1", status="shipped", reason="review + acceptance clean")

    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["status"] == "shipped"
    assert unit["reason"] == "review + acceptance clean"


def test_collect_state_normalizes_every_escalation_shape(tmp_path):
    ledger.save_progress(tmp_path, "sample", "pr-1", {"recurrence": {"escalated": True}})
    ledger.save_progress(tmp_path, "sample", "pr-2", {"recurrence": {"escalated": 2}})
    ledger.save_progress(tmp_path, "sample", "pr-3", {"recurrence": {"escalated": ["k1"]}})
    ledger.save_progress(tmp_path, "sample", "pr-4", {})

    state = collect_state(tmp_path, "sample", PLAN)
    by_index = {u["index"]: u for u in state["units"]}
    assert by_index["1"]["escalation"] == 1
    assert by_index["2"]["escalation"] == 2
    assert by_index["3"]["escalation"] == 1
    assert by_index["4"]["escalation"] == 0


def test_collect_state_surfaces_pr_url_and_issue_number(tmp_path):
    ledger.mark_pr_created(tmp_path, "sample", "pr-1", "https://github.com/x/y/pull/9")
    ledger.mark_issue_created(tmp_path, "sample", "pr-1", 42)

    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["pr_url"] == "https://github.com/x/y/pull/9"
    assert unit["issue_number"] == 42


def test_collect_state_tags_its_own_mode(tmp_path):
    assert collect_state(tmp_path, "sample", PLAN)["mode"] == "run-plan"


def test_collect_state_reports_no_last_event_ts_before_any_cycle_record(tmp_path):
    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["last_event_ts"] is None


def test_collect_state_surfaces_a_units_latest_cycle_record_time(tmp_path):
    _write_cycle_record(tmp_path, plan_name="sample", stage_name="pr-1", ts=100.0)
    _write_cycle_record(tmp_path, plan_name="sample", stage_name="pr-1", ts=200.0)
    _write_cycle_record(tmp_path, plan_name="sample", stage_name="pr-2", ts=150.0)

    state = collect_state(tmp_path, "sample", PLAN)
    by_index = {u["index"]: u for u in state["units"]}
    assert by_index["1"]["last_event_ts"] == 200.0  # the LATER of two records, not the first
    assert by_index["2"]["last_event_ts"] == 150.0
    assert by_index["3"]["last_event_ts"] is None  # no record for this unit at all


def test_collect_state_ignores_a_malformed_cycle_record_line(tmp_path):
    path = cycles_log.cycles_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"plan_name": "sample", "stage_name": "pr-1", "ts": 100.0}\nnot json at all\n')

    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["last_event_ts"] == 100.0


def test_collect_state_ignores_a_stale_record_from_a_different_plans_same_stage_name(tmp_path):
    """a GitHub issue: most plans in this repo share the generic
    `pr-1`/`pr-2`/`pr-3` stage names, so an earlier, already-shipped OTHER
    plan's own `pr-1` record must never be read as this plan's latest
    event -- even when its timestamp is more recent."""
    _write_cycle_record(tmp_path, plan_name="other-plan", stage_name="pr-1", ts=999999.0)
    _write_cycle_record(tmp_path, plan_name="sample", stage_name="pr-1", ts=100.0)

    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["last_event_ts"] == 100.0


def test_collect_state_ignores_a_pre_plan_name_record_with_no_plan_name_field(tmp_path):
    """A record written before this fix carries no
    `plan_name` key at all -- must not accidentally match a current plan
    named the empty string or `None`."""
    _write_cycle_record(tmp_path, stage_name="pr-1", ts=100.0)  # no plan_name at all

    state = collect_state(tmp_path, "sample", PLAN)
    unit = next(u for u in state["units"] if u["index"] == "1")
    assert unit["last_event_ts"] is None


# ---- collect_refine_plan_state -- the single dev<->review loop, no PR graph ---


def _rundir(workdir):
    return workdir / ".reasona" / "log" / "plan" / "draft"


def test_collect_refine_plan_state_reports_not_started_before_any_run(tmp_path):
    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["mode"] == "refine-plan"
    assert state["plan_name"] == "draft"
    assert state["started"] is False
    assert state["cycle"] == 0
    assert state["timeline"] == []


def test_collect_refine_plan_state_reflects_a_live_state_json(tmp_path):
    rundir = _rundir(tmp_path)
    st = plan_state.State(
        plan_file="draft.md", repo_root=str(tmp_path), plan_name="draft", max_cycles=8,
        cycle=2, phase="review", verdict="FAIL",
        escalated_keys=["k1"], unaddressed_non_blocking=["nit: rename x"],
        last_blocking=["fix the thing"],
    )
    plan_state.save(st, rundir / "state.json")

    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["started"] is True
    assert state["cycle"] == 2
    assert state["phase"] == "review"
    assert state["verdict"] == "FAIL"
    assert state["escalated_keys"] == ["k1"]
    assert state["unaddressed_non_blocking"] == ["nit: rename x"]
    assert state["last_blocking"] == ["fix the thing"]


def test_collect_refine_plan_state_reads_the_cycles_jsonl_tail(tmp_path):
    rundir = _rundir(tmp_path)
    cycles_path = rundir / "cycles.jsonl"
    finding_key.append_cycle(
        "draft.md", str(cycles_path), 0, "review", "FAIL",
        [{"ref": "PR 1", "desc": "missing test coverage for the happy path"}],
    )
    finding_key.append_cycle("draft.md", str(cycles_path), 1, "final", "PASS", [])

    state = collect_refine_plan_state(tmp_path, "draft")
    assert [c["cycle"] for c in state["timeline"]] == [0, 1]
    assert state["timeline"][0]["phase"] == "review"
    assert state["timeline"][0]["verdict"] == "FAIL"
    assert state["timeline"][0]["blocking_count"] == 1
    assert state["timeline"][1]["verdict"] == "PASS"
    assert state["timeline"][1]["blocking_count"] == 0


def test_collect_refine_plan_state_skips_malformed_cycles_lines(tmp_path):
    rundir = _rundir(tmp_path)
    cycles_path = rundir / "cycles.jsonl"
    cycles_path.parent.mkdir(parents=True, exist_ok=True)
    cycles_path.write_text("not json\n", encoding="utf-8")

    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["timeline"] == []


def test_collect_refine_plan_state_reports_finding_descriptions_not_just_counts(tmp_path):
    rundir = _rundir(tmp_path)
    cycles_path = rundir / "cycles.jsonl"
    finding_key.append_cycle(
        "draft.md", str(cycles_path), 0, "review", "FAIL",
        [{"ref": "PR 1", "desc": "missing test coverage for the happy path", "reviewer": 0}],
    )

    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["timeline"][0]["findings"] == [
        {"ref": "PR 1", "desc": "missing test coverage for the happy path", "reviewer": 0}
    ]


def test_collect_refine_plan_state_reads_run_meta_when_present(tmp_path):
    rundir = _rundir(tmp_path)
    rundir.mkdir(parents=True, exist_ok=True)
    (rundir / "run_meta.json").write_text(
        '{"pid": 4242, "started_at": 100.0, "plan_file": "/x/draft.md", '
        '"repo_root": "/x", "worktree": "/x/.worktrees/draft", "max_cycles": 8}',
        encoding="utf-8",
    )

    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["meta"]["pid"] == 4242
    assert state["meta"]["worktree"] == "/x/.worktrees/draft"


def test_collect_refine_plan_state_tolerates_a_missing_or_corrupt_run_meta(tmp_path):
    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["meta"] == {}

    rundir = _rundir(tmp_path)
    rundir.mkdir(parents=True, exist_ok=True)
    (rundir / "run_meta.json").write_text("not json", encoding="utf-8")
    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["meta"] == {}


def test_collect_refine_plan_state_parses_pr_units_off_the_active_draft(tmp_path):
    rundir = _rundir(tmp_path)
    rundir.mkdir(parents=True, exist_ok=True)
    draft = tmp_path / "draft.md"
    draft.write_text(PLAN, encoding="utf-8")
    (rundir / "run_meta.json").write_text(
        json.dumps({"plan_file": str(draft)}), encoding="utf-8",
    )

    state = collect_refine_plan_state(tmp_path, "draft")
    assert [u["pr_index"] for u in state["pr_units"]] == ["1", "2", "3", "4"]
    assert state["pr_units"][3]["pr_depends_on"] == ["2", "3"]
    assert state["pr_units"][0]["files_count"] == 1


def test_collect_refine_plan_state_reports_no_pr_units_before_consolidation(tmp_path):
    state = collect_refine_plan_state(tmp_path, "draft")
    assert state["pr_units"] == []
