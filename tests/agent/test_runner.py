import json
import os
import sys
import time

import pytest

from reasona.agent import runner
from reasona.agent.runner import Mode

_DONE_RE_PREFIX = "=== REASONA-AGENT DONE"


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def test_normal_exit_writes_output_and_returns_exit_code(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import sys; sys.stdout.write('hello\\n'); sys.exit(3)"),
        cwd=str(tmp_path),
        timeout=10,
        outfile=str(outfile),
        mode=Mode.PIPE,
    ).rc
    assert rc == 3
    text = _read(outfile)
    assert "hello" in text
    assert f"{_DONE_RE_PREFIX} 3 ===" in text


def test_pty_mode_strips_ansi_and_carriage_returns(tmp_path):
    outfile = tmp_path / "out.log"
    code = (
        "import sys; "
        "sys.stdout.write('\\x1b[31mHELLO\\x1b[0m\\r\\n'); "
        "sys.stdout.flush()"
    )
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PTY).rc
    assert rc == 0
    text = _read(outfile)
    assert "\x1b" not in text
    assert "\r" not in text
    assert "HELLO" in text


def test_pty_reports_configured_window_size(tmp_path):
    outfile = tmp_path / "out.log"
    code = "import os, sys; sz = os.get_terminal_size(sys.stdout.fileno()); print(f'columns={sz.columns} lines={sz.lines}')"
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PTY).rc
    assert rc == 0
    text = _read(outfile)
    assert "columns=200 lines=50" in text


def test_merge_logs_interleaves_stderr_as_json_and_keeps_long_stdout_line_whole(tmp_path):
    outfile = tmp_path / "out.log"
    long_payload = json.dumps({"type": "result", "text": "x" * 5000})
    code = (
        "import sys; "
        f"sys.stdout.write({long_payload!r} + chr(10)); sys.stdout.flush(); "
        "sys.stderr.write('progress line\\n'); sys.stderr.flush()"
    )
    rc = runner.run(
        _py(code), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PIPE, merge_logs=True
    ).rc
    assert rc == 0
    lines = [ln for ln in _read(outfile).splitlines() if ln]
    stdout_lines = [ln for ln in lines if ln == long_payload]
    assert len(stdout_lines) == 1

    log_lines = [json.loads(ln) for ln in lines if ln.startswith('{"type":"log"')]
    assert any(entry["text"] == "progress line" for entry in log_lines)


def test_korean_output_crossing_read_boundaries_is_not_corrupted_pipe(tmp_path):
    outfile = tmp_path / "out.log"
    code = "import sys; sys.stdout.write('가나다라마바사아자차' * 40000); sys.stdout.flush()"
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PIPE).rc
    assert rc == 0
    text = _read(outfile)
    assert text.count("�") == 0


def test_korean_output_crossing_read_boundaries_is_not_corrupted_pty(tmp_path):
    outfile = tmp_path / "out.log"
    code = "import sys; sys.stdout.write('가나다라마바사아자차' * 40000); sys.stdout.flush()"
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PTY).rc
    assert rc == 0
    text = _read(outfile)
    assert text.count("�") == 0


def test_timeout_is_reported_as_124(tmp_path):
    """The bug this closes: a killed dispatch's log used to end exactly
    like an ordinary exit-124 child's would -- `DONE 124` alone does not
    say WHICH one happened. A real incident (a peer session's forensic
    read of an 8-hour ship stage) had no way to tell "killed for running
    long" apart from "happened to exit 124" without knowing this module's
    own 124-means-timeout convention by hand."""
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import time; time.sleep(30)"), cwd=str(tmp_path), timeout=1, outfile=str(outfile), mode=Mode.PIPE
    ).rc
    assert rc == 124
    text = _read(outfile)
    assert f"{_DONE_RE_PREFIX} 124 ===" in text
    assert "[TIMED OUT after 1s]" in text


def test_timeout_marker_also_written_under_merge_logs(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import time; time.sleep(30)"), cwd=str(tmp_path), timeout=1, outfile=str(outfile),
        mode=Mode.PIPE, merge_logs=True,
    ).rc
    assert rc == 124
    assert "[TIMED OUT after 1s]" in _read(outfile)


def test_timeout_marker_also_written_under_pty(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import time; time.sleep(30)"), cwd=str(tmp_path), timeout=1, outfile=str(outfile), mode=Mode.PTY,
    ).rc
    assert rc == 124
    assert "[TIMED OUT after 1s]" in _read(outfile)


def test_a_normal_nonzero_exit_of_124_gets_no_timeout_marker(tmp_path):
    """124 the CHILD's own exit code (not this module's timeout kill) must
    not be mistaken for one -- the marker is only ever written on the
    branch that actually killed the process for running past `timeout`."""
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import sys; sys.exit(124)"), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PIPE,
    ).rc
    assert rc == 124
    assert "TIMED OUT" not in _read(outfile)


def test_timeout_kills_grandchild_processes(tmp_path):
    outfile = tmp_path / "out.log"
    code = (
        "import subprocess, sys, time; "
        "gc = subprocess.Popen(['sleep', '30']); "
        "sys.stdout.write(str(gc.pid)); sys.stdout.flush(); "
        "time.sleep(30)"
    )
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=1, outfile=str(outfile), mode=Mode.PIPE).rc
    assert rc == 124

    text = _read(outfile)
    digits = "".join(ch for ch in text.splitlines()[0] if ch.isdigit()) if text else ""
    assert digits, f"grandchild pid was not captured in output: {text!r}"
    gc_pid = int(digits)

    assert _gone_within(gc_pid, 3), "grandchild process survived the timeout"


# --- a child that exits on its own takes what it started with it ------------

@pytest.mark.parametrize(
    ("mode", "merge_logs"), [(Mode.PIPE, False), (Mode.PIPE, True), (Mode.PTY, False)],
)
def test_a_normal_exit_kills_what_the_child_left_running(tmp_path, mode, merge_logs):
    """project-e plan 56 PR-7: a bugbot agent's 22 load-test loops outlived its
    dispatch and held the host at 100% CPU. Only the timeout branch reaped
    the group, so a child that exited on its own left everything it started.
    The grandchild ignores SIGHUP, as a `nohup`ed loop does, so a PTY
    session leader's exit cannot take it down by accident."""
    pidfile = tmp_path / "gc.pid"
    code = (
        "import signal, subprocess, sys; "
        "signal.signal(signal.SIGHUP, signal.SIG_IGN); "
        "gc = subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"open({str(pidfile)!r}, 'w').write(str(gc.pid)); "
        "sys.exit(0)"
    )
    result = runner.run(
        _py(code), cwd=str(tmp_path), timeout=30, outfile=str(tmp_path / "out.log"),
        mode=mode, merge_logs=merge_logs,
    )
    assert result == runner.RunResult(rc=0, timed_out=False)
    assert _gone_within(int(pidfile.read_text()), 3), "a process the child started survived its exit"


def test_a_normal_exit_that_left_nothing_pays_no_kill_grace(tmp_path):
    start = time.monotonic()
    rc = runner.run(
        _py("import sys; sys.exit(0)"), cwd=str(tmp_path), timeout=30, outfile=str(tmp_path / "out.log"),
    ).rc
    assert rc == 0
    assert time.monotonic() - start < 1.5, "an empty process group was waited on as if it held survivors"


def test_the_cleanup_after_an_exit_never_signals_the_reaped_pid(monkeypatch):
    """Once waited, the child's pid can belong to an unrelated process.
    The group id cannot: it stays reserved while any member carries it."""
    def no_group(pgid, sig):
        raise ProcessLookupError

    signalled = []
    monkeypatch.setattr(runner.os, "killpg", no_group)
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: signalled.append((pid, sig)))
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)

    runner._kill_tree(4242, runner._Leader.REAPED)
    assert signalled == []

    runner._kill_tree(4242)
    assert signalled == [(4242, runner.signal.SIGTERM), (4242, runner.signal.SIGKILL)]


def test_returns_promptly_when_child_exits_but_leaks_a_fd_to_a_grandchild(tmp_path):
    outfile = tmp_path / "out.log"
    code = (
        "import subprocess, sys; "
        "subprocess.Popen(['sleep', '5'], stdout=sys.stdout, close_fds=False); "
        "sys.exit(0)"
    )
    start = time.monotonic()
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PIPE).rc
    elapsed = time.monotonic() - start
    assert rc == 0
    assert elapsed < 5, "runner waited for the full timeout instead of draining within the exit grace"


def test_nonexistent_executable_is_reported_as_exit_code_not_an_exception(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        ["/nonexistent/binary-xyz-does-not-exist"], cwd=str(tmp_path), timeout=5, outfile=str(outfile), mode=Mode.PIPE
    ).rc
    assert rc == 127


# --- the runner reports its own actions; it never reads them back ----------

def test_run_reports_a_kill_it_performed_without_consulting_the_log():
    """`run()` KILLED the child -- it holds that fact directly, so it says
    so. The caller never re-derives it from text, which is the whole point:
    the log carries whatever files the agent read, and one of them
    documents this very marker."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        outfile = os.path.join(tmp, "out.log")
        result = runner.run(
            _py("import time; time.sleep(30)"),
            cwd=tmp, timeout=1, outfile=outfile, mode=Mode.PIPE,
        )
    assert result.rc == 124
    assert result.timed_out is True


def test_run_does_not_report_a_childs_own_124_as_a_kill():
    """The negative that `rc` alone can never answer: 124 is also a code a
    child may return by itself, and the two call for opposite responses
    downstream (`pr_cycle._status_for_failed_dispatch()`)."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        outfile = os.path.join(tmp, "out.log")
        result = runner.run(
            _py("import sys; sys.exit(124)"),
            cwd=tmp, timeout=10, outfile=outfile, mode=Mode.PIPE,
        )
    assert result.rc == 124
    assert result.timed_out is False


def test_a_missing_executable_is_not_reported_as_a_kill():
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        outfile = os.path.join(tmp, "out.log")
        result = runner.run(
            ["/nonexistent/binary-xyz-does-not-exist"],
            cwd=tmp, timeout=5, outfile=outfile, mode=Mode.PIPE,
        )
    assert result.rc == 127
    assert result.timed_out is False
