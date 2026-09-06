"""`cycles_query`'s reader for the `ci_event` rows.

The rows exist so someone can answer "was this run's green a real green"
without grepping a JSONL file by hand. These pin both halves of that: the
answer shows up when there is one, and nothing shows up when there is not.
"""

from __future__ import annotations

from reasona import cycles_log, cycles_query


def _record(workdir, *, event, check, stage="pr-6", attempts=2):
    cycles_log.record_ci_event(
        workdir=workdir, plan_name="p", stage_name=stage,
        event=event, check=check, attempts=attempts,
    )


def test_reruns_and_skips_are_read_back_in_order(tmp_path):
    """양성 -- recorded order is the order the watch decided, which is what
    a reader reconstructing the run needs."""
    _record(tmp_path, event="rerun", check="test (engine)")
    _record(tmp_path, event="skipped", check="bugbot")

    got = cycles_query.ci_events(tmp_path)

    assert [(e.event, e.check, e.attempts) for e in got] == [
        ("rerun", "test (engine)", 2),
        ("skipped", "bugbot", 2),
    ]
    assert got[0].stage_name == "pr-6"


def test_other_row_kinds_are_not_read_as_ci_events(tmp_path):
    """음성 -- the log is shared by four other row kinds."""
    cycles_log.record_ship(
        workdir=tmp_path, plan_name="p", stage_name="pr-6",
        passed=True, gates={"final_stage": True}, reason="squash-merged",
    )

    assert cycles_query.ci_events(tmp_path) == []


def test_the_teardown_line_names_the_checks(tmp_path):
    """양성 -- the run-plan teardown is where an unattended run gets read."""
    _record(tmp_path, event="rerun", check="test (engine)")
    _record(tmp_path, event="skipped", check="bugbot")

    line = cycles_query.ci_events_line(tmp_path)

    assert "test (engine)" in line
    assert "bugbot" in line
    assert "re-dispatched" in line
    assert "skipped" in line


def test_the_teardown_line_is_empty_on_an_ordinary_run(tmp_path):
    """음성, and the load-bearing one -- a line printed after every run is a
    line readers learn to skip, and this one only matters when it speaks."""
    assert cycles_query.ci_events_line(tmp_path) == ""


def test_the_report_shows_ci_events_even_with_no_findings(tmp_path):
    """A run that reported no findings but skipped a check is exactly the
    shape worth seeing, so the report's own empty-log shortcut must not
    swallow it."""
    _record(tmp_path, event="skipped", check="bugbot")

    text = cycles_query.render(tmp_path)

    assert "no records yet" not in text
    assert "bugbot" in text


def test_the_report_says_nothing_about_ci_events_when_there_are_none(tmp_path):
    """음성 -- an ordinary report gains no new noise."""
    cycles_log.record_ship(
        workdir=tmp_path, plan_name="p", stage_name="pr-6",
        passed=True, gates={"final_stage": True}, reason="squash-merged",
    )

    assert "ci events" not in cycles_query.render(tmp_path)
