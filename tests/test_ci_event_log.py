"""`cycles_log.record_ci_event` -- the two ways a check stops grading the code.

Both are decisions the pipeline is entitled to make; neither may be silent.
A rerun that passes looks exactly like a first-try pass, and a skipped check
is rewritten into the CI state as passing by `gh_review.apply_skips()`, so
without these rows nothing downstream can tell either apart from a green.
"""

from __future__ import annotations

import json

from reasona import cycles_log


def _rows(workdir):
    path = cycles_log.cycles_path(workdir)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _ci_rows(workdir):
    return [r for r in _rows(workdir) if r.get("kind") == "ci_event"]


def test_a_rerun_is_recorded_with_its_attempt_count(tmp_path):
    """양성 -- the console line for this scrolls past in a multi-hour run."""
    cycles_log.record_ci_event(
        workdir=tmp_path, plan_name="p", stage_name="pr-6",
        event="rerun", check="test (engine)", attempts=2,
    )

    got = _ci_rows(tmp_path)
    assert len(got) == 1
    assert got[0]["event"] == "rerun"
    assert got[0]["check"] == "test (engine)"
    assert got[0]["attempts"] == 2
    assert got[0]["stage_name"] == "pr-6"


def test_a_skipped_check_is_recorded(tmp_path):
    """양성 -- `apply_skips()` rewrites the CI state to passing, so this row
    is the only surviving trace of the decision."""
    cycles_log.record_ci_event(
        workdir=tmp_path, plan_name="p", stage_name="pr-6",
        event="skipped", check="Security Scan", attempts=2,
    )

    got = _ci_rows(tmp_path)
    assert got[0]["event"] == "skipped"
    assert got[0]["check"] == "Security Scan"


def test_a_run_that_forgave_nothing_writes_no_row(tmp_path):
    """음성 -- the ordinary run must stay quiet, or the row loses all
    signal."""
    cycles_log.record_ship(
        workdir=tmp_path, plan_name="p", stage_name="pr-6",
        passed=True, gates={"final_stage": True}, reason="squash-merged",
    )

    assert _ci_rows(tmp_path) == []


def test_recording_never_raises_on_an_unwritable_log(tmp_path):
    """Every `cycles_log` writer swallows its own failure: an advisory row
    must never take down a run that is otherwise fine."""
    blocked = tmp_path / "file"
    blocked.write_text("not a directory", encoding="utf-8")

    cycles_log.record_ci_event(
        workdir=blocked / "nested", plan_name="p", stage_name="pr-6",
        event="rerun", check="c", attempts=1,
    )
