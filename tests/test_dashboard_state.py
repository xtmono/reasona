from reasona import ledger
from reasona.dashboard_state import collect_state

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
