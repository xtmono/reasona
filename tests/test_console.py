import threading
import time

import pytest

from reasona import console

# 2026-10-02 05:03:11 UTC -- a different calendar hour in Seoul (14:03),
# so a stamp rendered in UTC instead of local time fails the assertion.
_EPOCH = 1790917391


@pytest.fixture
def seoul_clock(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Seoul")
    time.tzset()
    monkeypatch.setattr(console, "_clock", lambda: _EPOCH)
    yield
    monkeypatch.undo()
    time.tzset()


def teardown_function(_fn):
    console.set_enabled(True)  # tests must not leak a disabled state to the next one
    console.set_log_file(None)


def test_report_prefixes_the_stage_name(capsys, seoul_clock):
    console.report("pr-3", "worktree ready")
    err = capsys.readouterr().err
    assert err == "2026-10-02T14:03:11+09:00 [pr-3] worktree ready\n"


def test_report_appends_the_same_line_to_the_log_file(tmp_path, capsys, seoul_clock):
    log = tmp_path / "dev" / "plan" / console.RUN_LOG
    console.set_log_file(log)
    console.report("pr-1", "first")
    console.report("pr-2", "second")
    assert log.read_text(encoding="utf-8") == capsys.readouterr().err == (
        "2026-10-02T14:03:11+09:00 [pr-1] first\n"
        "2026-10-02T14:03:11+09:00 [pr-2] second\n"
    )


def test_report_writes_no_file_without_a_log_file(tmp_path, capsys):
    console.report("pr-1", "terminal only")
    assert "terminal only" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_quiet_still_records_to_the_log_file(tmp_path, capsys):
    log = tmp_path / console.RUN_LOG
    console.set_log_file(log)
    console.set_enabled(False)
    console.report("pr-1", "recorded")
    assert capsys.readouterr().err == ""
    assert log.read_text(encoding="utf-8").endswith(" [pr-1] recorded\n")


def test_unwritable_log_file_never_fails_report(tmp_path, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    console.set_log_file(blocker / console.RUN_LOG)
    console.report("pr-1", "still printed")
    assert "still printed" in capsys.readouterr().err


def test_report_goes_to_stderr_not_stdout(capsys):
    console.report("pr-1", "dispatching cycle-0 (dev)...")
    out, err = capsys.readouterr()
    assert out == ""
    assert "dispatching cycle-0" in err


def test_set_enabled_false_silences_report(capsys):
    console.set_enabled(False)
    console.report("pr-1", "should not appear")
    assert capsys.readouterr().err == ""


def test_set_enabled_true_restores_report(capsys):
    console.set_enabled(False)
    console.set_enabled(True)
    console.report("pr-1", "back on")
    assert "back on" in capsys.readouterr().err


def test_report_from_concurrent_threads_never_interleaves_a_single_line(capsys):
    # `orchestrate._run_units_concurrently()` runs same-wave PR units on
    # threads of one process -- two threads' `print()` calls racing without
    # a lock can interleave a single line's own bytes.
    def worker(stage):
        for _ in range(50):
            console.report(stage, "x" * 200)

    threads = [threading.Thread(target=worker, args=(f"pr-{i}",)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 200
    for line in lines:
        assert " [pr-" in line
        assert line.endswith("x" * 200)


# --- the end-of-run summary --------------------------------------------------------

def test_summary_appends_a_stamped_block_per_call(tmp_path, capsys, seoul_clock):
    """A rerun's summary lands below the first one, each under its own
    stamp -- the console copy is gone after a reboot, the log is not."""
    log = tmp_path / console.RUN_LOG
    console.set_log_file(log)
    console.summary("plan run: 1 shipped\n  [shipped] pr-1")
    console.summary("plan run: 0 shipped")
    assert log.read_text(encoding="utf-8") == (
        "2026-10-02T14:03:11+09:00 [summary]\n"
        "plan run: 1 shipped\n  [shipped] pr-1\n"
        "2026-10-02T14:03:11+09:00 [summary]\n"
        "plan run: 0 shipped\n"
    )
    assert capsys.readouterr().err == "plan run: 1 shipped\n  [shipped] pr-1\nplan run: 0 shipped\n"


def test_quiet_still_prints_the_summary(tmp_path, capsys):
    """`--quiet` silences progress lines; the summary is the run's answer."""
    console.set_enabled(False)
    console.summary("plan run: 1 shipped")
    assert capsys.readouterr().err == "plan run: 1 shipped\n"
    assert list(tmp_path.iterdir()) == []


def test_summary_record_appends_one_json_line_beside_the_log(tmp_path, seoul_clock):
    import json

    console.set_log_file(tmp_path / console.RUN_LOG)
    console.summary_record({"command": "run-plan", "shipped": 1})
    console.summary_record({"command": "run-plan", "shipped": 0})
    rows = [json.loads(r) for r in (tmp_path / console.SUMMARY_LOG).read_text(encoding="utf-8").splitlines()]
    assert rows == [
        {"at": "2026-10-02T14:03:11+09:00", "command": "run-plan", "shipped": 1},
        {"at": "2026-10-02T14:03:11+09:00", "command": "run-plan", "shipped": 0},
    ]


def test_summary_record_writes_nothing_without_a_log_file(tmp_path):
    console.summary_record({"command": "run-plan"})
    assert list(tmp_path.iterdir()) == []
