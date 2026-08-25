import threading

from reasona import console


def teardown_function(_fn):
    console.set_enabled(True)  # tests must not leak a disabled state to the next one


def test_report_prefixes_the_stage_name(capsys):
    console.report("pr-3", "worktree ready")
    err = capsys.readouterr().err
    assert err == "[pr-3] worktree ready\n"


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
        assert line.startswith("[pr-")
        assert line.endswith("x" * 200)
