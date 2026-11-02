import json

import pytest

from reasona import plan_history
from reasona.plan_history import Source

PLAN = "65-3-sample-plan"

_HEAD = """\
---
pr_units:
  - index: 1
    title: x
---

## PR 1: x

- The retry budget follows [key: retry-cap].

Unrelated body text.

## Open decisions (human)

"""

_RETRY = (
    "- [key: retry-cap] What is the per-PR retry budget?\n"
    "  - Options: (i) 3 (ii) 5\n"
    "  - decided: (i) -- the operator's own choice\n"
)

_SCOPE = (
    "- [key: scope] Does PR 1 cover the CLI?\n"
    "  - Options: (i) yes (ii) no\n"
)

ORIGINAL = _HEAD + _RETRY + _SCOPE


@pytest.fixture
def clock(monkeypatch):
    now = [1790917391.0]
    monkeypatch.setattr(plan_history, "_clock", lambda: now[0])
    return now


def _index(tmp_path):
    lines = (plan_history.history_dir(tmp_path, PLAN) / plan_history.INDEX).read_text(encoding="utf-8")
    return [json.loads(line) for line in lines.splitlines()]


def test_the_first_operator_record_is_the_authorized_plan(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)

    assert plan_history.authorized(tmp_path, PLAN) == ORIGINAL
    [entry] = _index(tmp_path)
    assert entry["event"] == "refine-plan-start" and entry["source"] == "operator"
    assert (plan_history.history_dir(tmp_path, PLAN) / entry["file"]).read_text(encoding="utf-8") == ORIGINAL


def test_no_operator_record_means_no_audit(tmp_path, clock):
    assert plan_history.audit(tmp_path, PLAN, "refine-plan-converged", ORIGINAL) is None


def test_an_untouched_plan_audits_clean(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)
    noted = ORIGINAL.replace(_SCOPE, "  - note: PR 1 is now PR 2\n" + _SCOPE)

    audit = plan_history.audit(tmp_path, PLAN, "refine-plan-converged", noted)

    assert audit.drift.clean and audit.detail is None
    assert "1 decided, none changed" in audit.render()


def test_a_reworded_decision_is_reported_with_its_detail(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)
    reworded = ORIGINAL.replace("(i) 3 (ii) 5", "(i) 3 (ii) 5 (iii) a config key")

    audit = plan_history.audit(tmp_path, PLAN, "refine-plan-converged", reworded)

    assert list(audit.drift.reworded) == ["retry-cap"]
    assert "reworded: [key: retry-cap]" in audit.render()
    assert "(iii) a config key" in audit.detail.read_text(encoding="utf-8")
    assert audit.as_record()["reworded"] == ["retry-cap"]


_REWORDED = ORIGINAL.replace("(i) 3 (ii) 5", "(i) 3 (ii) 5 (iii) a config key")


def test_a_first_audit_lists_its_drift_without_an_earlier_one(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, ORIGINAL)

    out = plan_history.audit(tmp_path, PLAN, "ship-plan-merged", _REWORDED).render()

    assert out.splitlines()[1:] == ["  reworded: [key: retry-cap]"]


def test_drift_an_earlier_audit_reported_is_listed_apart_from_new_drift(tmp_path, clock):
    """project-e plan 66-3: ship-plan and two run-plan ends listed the same 20
    decisions, so a drift a run added would have read as one more of them."""
    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.audit(tmp_path, PLAN, "ship-plan-merged", _REWORDED)
    cited = _REWORDED.replace("follows [key: retry-cap].", "follows [key: retry-cap], five retries.")

    out = plan_history.audit(tmp_path, PLAN, "run-plan-end", cited).render()

    assert out.splitlines()[1:] == [
        "  new since ship-plan-merged:",
        "    body citing a decision changed: [key: retry-cap] (-1 +1)",
        "  unchanged since ship-plan-merged:",
        "    reworded: [key: retry-cap]",
    ]


def test_an_audit_with_nothing_new_says_so(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.audit(tmp_path, PLAN, "ship-plan-merged", _REWORDED)

    out = plan_history.audit(tmp_path, PLAN, "run-plan-end", _REWORDED).render()

    assert out.splitlines()[1:] == [
        "  new since ship-plan-merged: none",
        "  unchanged since ship-plan-merged:",
        "    reworded: [key: retry-cap]",
    ]


def test_a_decision_reworded_again_is_new(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.audit(tmp_path, PLAN, "ship-plan-merged", _REWORDED)

    out = plan_history.audit(tmp_path, PLAN, "run-plan-end", _REWORDED.replace("a config key", "an env var")).render()

    assert out.splitlines()[1:] == ["  new since ship-plan-merged:", "    reworded: [key: retry-cap]"]


def test_a_dev_revision_stays_unauthorized_across_a_later_operator_edit(tmp_path, clock):
    """A run's units revised the plan, and the operator edits it before
    starting the run again; only their own edit joins the authorized plan."""
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL)
    revised = ORIGINAL.replace("(i) 3 (ii) 5", "(i) 3 (ii) 5 (iii) a config key").replace(
        "follows [key: retry-cap].", "follows [key: retry-cap], five retries."
    )
    plan_history.record(tmp_path, PLAN, "run-plan-end", Source.REASONA, revised)
    edited = revised + "  - decided: (ii)\n"
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, edited)

    audit = plan_history.audit(tmp_path, PLAN, "run-plan-end", edited)

    assert list(audit.drift.reworded) == ["retry-cap"]
    assert list(audit.drift.body) == ["retry-cap"]
    assert audit.drift.self_decided == {}
    assert plan_history.authorized(tmp_path, PLAN) == ORIGINAL + "  - decided: (ii)\n"


def test_the_operators_side_wins_a_clash_with_dev(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.record(
        tmp_path, PLAN, "run-plan-end", Source.REASONA,
        ORIGINAL.replace("Unrelated body text.", "Dev's body text."),
    )
    plan_history.record(
        tmp_path, PLAN, "run-plan-start", Source.OPERATOR,
        ORIGINAL.replace("Unrelated body text.", "The operator's body text."),
    )

    authorized = plan_history.authorized(tmp_path, PLAN)

    assert "The operator's body text." in authorized and "Dev's" not in authorized


def test_a_clash_is_reported_and_counted(tmp_path, clock, monkeypatch):
    """A clash resolved to the operator's side keeps what `authorized.md`
    held around it, and nothing said a clash had happened (project-e plan 66-4)."""
    reports = []
    monkeypatch.setattr(plan_history.console, "report", lambda plan, msg: reports.append(msg))
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.record(
        tmp_path, PLAN, "run-plan-end", Source.REASONA,
        ORIGINAL.replace("Unrelated body text.", "Dev's body text."),
    )
    plan_history.record(
        tmp_path, PLAN, "run-plan-start", Source.OPERATOR,
        ORIGINAL.replace("Unrelated body text.", "The operator's body text."),
    )

    assert [e.get("clashes") for e in _index(tmp_path)] == [None, None, 1]
    assert len(reports) == 1 and "run-plan-start" in reports[0] and "1 clash" in reports[0]


def test_a_clean_merge_reports_no_clash(tmp_path, clock, monkeypatch):
    reports = []
    monkeypatch.setattr(plan_history.console, "report", lambda plan, msg: reports.append(msg))
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL)
    revised = ORIGINAL.replace("Unrelated body text.", "Dev's body text.")
    plan_history.record(tmp_path, PLAN, "run-plan-end", Source.REASONA, revised)
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, revised + "  - decided: (ii)\n")

    assert all("clashes" not in e for e in _index(tmp_path))
    assert reports == []


_SKELETON = _HEAD.replace("Unrelated body text.", "A skeleton's body.") + _SCOPE
_CONVERGED = ORIGINAL.replace("follows [key: retry-cap].", "follows [key: retry-cap], five retries.")


def test_the_plan_refine_plan_delivered_is_authorized_whole_by_the_next_operator_record(tmp_path, clock):
    """project-e plan 66-4: the operator's skeleton, refine-plan's rewrite of it,
    and the operator's few edits to that rewrite merged with five clashes
    into a plan neither of them wrote. The operator's file after refine-plan
    delivers is the plan they received and kept."""
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, _SKELETON)
    plan_history.audit(tmp_path, PLAN, "refine-plan-converged", _CONVERGED)
    shipped = _CONVERGED + "  - decided: (ii)\n"

    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, shipped)
    audit = plan_history.audit(tmp_path, PLAN, "ship-plan-merged", shipped)

    assert plan_history.authorized(tmp_path, PLAN) == shipped
    assert audit.drift.clean
    assert "clashes" not in _index(tmp_path)[-2]


def test_a_history_recorded_under_make_plan_still_delivers_whole(tmp_path, clock):
    """A history written before the command was named refine-plan ends on
    `make-plan-converged`, and the next operator record still authorizes
    that plan whole."""
    plan_history.record(tmp_path, PLAN, "make-plan-start", Source.OPERATOR, _SKELETON)
    plan_history.audit(tmp_path, PLAN, "make-plan-converged", _CONVERGED)
    shipped = _CONVERGED + "  - decided: (ii)\n"

    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, shipped)

    assert plan_history.authorized(tmp_path, PLAN) == shipped
    assert _index(tmp_path)[-1]["authorized_whole"] is True


def test_an_unedited_delivered_plan_is_authorized_too(tmp_path, clock):
    """Equal to the record before it, and recorded all the same: skipped,
    the authorized plan would stay the skeleton."""
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, _SKELETON)
    plan_history.audit(tmp_path, PLAN, "refine-plan-converged", _CONVERGED)

    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, _CONVERGED)

    assert plan_history.authorized(tmp_path, PLAN) == _CONVERGED
    assert [e["event"] for e in _index(tmp_path)] == ["refine-plan-start", "refine-plan-converged", "run-plan-start"]


def test_authorizing_the_delivered_plan_reports_what_it_authorizes(tmp_path, clock, monkeypatch):
    reports = []
    monkeypatch.setattr(plan_history.console, "report", lambda plan, msg: reports.append(msg))
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.audit(tmp_path, PLAN, "refine-plan-converged", _CONVERGED)

    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, _CONVERGED)

    entry = _index(tmp_path)[-1]
    assert entry["authorized_whole"] is True
    assert len(reports) == 1
    assert "ship-plan-start" in reports[0] and "1 decision change" in reports[0]
    detail = reports[0].split("detail: ")[1].rstrip(")")
    assert "[key: retry-cap]" in open(detail, encoding="utf-8").read()


def _delivered_detail(tmp_path, monkeypatch, converged, shipped):
    """The detail authorizing `shipped`, delivered as `converged`, writes."""
    reports = []
    monkeypatch.setattr(plan_history.console, "report", lambda plan, msg: reports.append(msg))
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.audit(tmp_path, PLAN, "refine-plan-converged", converged)
    reports.clear()

    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, shipped)

    detail = reports[0].split("detail: ")[1].rstrip(")")
    return open(detail, encoding="utf-8").read()


def test_a_decision_the_operator_typed_after_delivery_is_not_self_decided(tmp_path, clock, monkeypatch):
    """project-e plan 66-8: two decisions the operator answered after refine-plan
    converged were listed as decided without the operator."""
    detail = _delivered_detail(tmp_path, monkeypatch, _CONVERGED, _CONVERGED + "  - decided: (ii)\n")

    assert "Decided without the operator" not in detail


def test_a_decision_the_operator_changed_after_delivery_is_not_self_decided(tmp_path, clock, monkeypatch):
    detail = _delivered_detail(
        tmp_path, monkeypatch, _CONVERGED + "  - decided: (i)\n", _CONVERGED + "  - decided: (ii)\n",
    )

    assert "Decided without the operator" not in detail


def test_a_decision_refine_plan_delivered_is_self_decided(tmp_path, clock, monkeypatch):
    converged = _CONVERGED + "  - decided: (ii)\n"

    detail = _delivered_detail(tmp_path, monkeypatch, converged, converged)

    assert "## Decided without the operator\n\n- [key: scope] decided: (ii)" in detail


def test_an_operator_record_after_the_authorized_delivery_merges_again(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.audit(tmp_path, PLAN, "refine-plan-converged", _CONVERGED)
    plan_history.record(tmp_path, PLAN, "ship-plan-start", Source.OPERATOR, _CONVERGED)
    by_dev = _CONVERGED.replace("Unrelated body text.", "Dev's body text.")
    plan_history.audit(tmp_path, PLAN, "run-plan-end", by_dev)

    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, by_dev + "  - decided: (ii)\n")

    assert plan_history.authorized(tmp_path, PLAN) == _CONVERGED + "  - decided: (ii)\n"
    assert "authorized_whole" not in _index(tmp_path)[-1]


def test_an_accepted_change_joins_the_authorized_plan_alone(tmp_path, clock):
    """A held unit's plan change, accepted: only its own diff from the
    unit's base is the operator's -- not what another unit merged before
    it synced."""
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL)
    other_unit = ORIGINAL.replace("follows [key: retry-cap].", "follows [key: retry-cap], five retries.")
    held = other_unit + "  - decided: (i)\n"

    plan_history.accept(tmp_path, PLAN, "run-plan-accepted-pr-2", base=other_unit, text=held)
    audit = plan_history.audit(tmp_path, PLAN, "run-plan-end", held)

    assert plan_history.authorized(tmp_path, PLAN) == ORIGINAL + "  - decided: (i)\n"
    assert audit.drift.self_decided == {}
    assert list(audit.drift.body) == ["retry-cap"]


def test_a_record_equal_to_the_last_one_is_skipped(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.record(tmp_path, PLAN, "refine-plan-decisions", Source.OPERATOR, ORIGINAL)

    assert len(_index(tmp_path)) == 1


def test_records_in_the_same_second_keep_their_own_files(tmp_path, clock):
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL)
    plan_history.record(tmp_path, PLAN, "run-plan-start", Source.OPERATOR, ORIGINAL + "\nmore\n")

    files = [e["file"] for e in _index(tmp_path)]
    assert len(set(files)) == 2


def test_a_record_that_cannot_be_written_never_raises(tmp_path, clock):
    blocker = tmp_path / ".reasona"
    blocker.write_text("not a directory", encoding="utf-8")

    plan_history.record(tmp_path, PLAN, "refine-plan-start", Source.OPERATOR, ORIGINAL)

    assert plan_history.audit(tmp_path, PLAN, "refine-plan-converged", ORIGINAL) is None
