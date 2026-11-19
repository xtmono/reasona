import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from reasona.agent import runner
from reasona.agent.runner import Mode
from tests.procs import gone_within

_DONE_RE_PREFIX = "=== REASONA-AGENT DONE"


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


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


def test_pty_keeps_output_of_a_child_that_exits_before_the_runner_lets_go(tmp_path, monkeypatch):
    """macOS discards unread pty output when the runner's close of the
    slave is the last one, and the master then reads EOF with no data. Under
    load a quick child exits before that close; holding the close until the
    child has written and exited makes that order certain."""
    import pty

    outfile = tmp_path / "out.log"
    written = tmp_path / "written"
    code = (
        "import sys; "
        "sys.stdout.write('HELLO\\n'); sys.stdout.flush(); "
        f"open({str(written)!r}, 'w').close()"
    )
    real_openpty, real_close = pty.openpty, os.close
    slaves = []

    def openpty():
        master, slave = real_openpty()
        slaves.append(slave)
        return master, slave

    def close_after_exit(fd):
        if fd in slaves:
            slaves.remove(fd)
            deadline = time.monotonic() + 10
            while not written.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.3)
        real_close(fd)

    monkeypatch.setattr(pty, "openpty", openpty)
    monkeypatch.setattr(runner.os, "close", close_after_exit)
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PTY).rc
    assert rc == 0
    assert "HELLO" in _read(outfile)


def test_pty_returns_promptly_when_a_grandchild_keeps_the_terminal(tmp_path):
    """The runner holds the slave open itself, so no EOF ends the read
    loop. A grandchild that keeps the terminal open does not make it wait."""
    outfile = tmp_path / "out.log"
    code = (
        "import subprocess, sys; "
        "subprocess.Popen(['sleep', '5'], stdout=sys.stdout, close_fds=False); "
        "sys.stdout.write('HELLO\\n'); sys.stdout.flush(); "
        "sys.exit(0)"
    )
    start = time.monotonic()
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PTY).rc
    assert rc == 0
    assert time.monotonic() - start < 5, "runner waited for the grandchild instead of the child"
    assert "HELLO" in _read(outfile)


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

    assert gone_within(gc_pid, 3), "grandchild process survived the timeout"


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
    assert gone_within(int(pidfile.read_text()), 3), "a process the child started survived its exit"


#: Longer than the 1.5 s these tests allow, so a grace paid by mistake
#: fails them. The suite's own grace is too short to tell apart.
_MEASURED_KILL_GRACE = 5.0


def test_a_normal_exit_that_left_nothing_pays_no_kill_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_KILL_GRACE", _MEASURED_KILL_GRACE)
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


# --- a stop signal to reasona takes every live agent with it ----------------

def _start_sleeper(tmp_path, name):
    """A child `run()` supervises from a worker thread, as a unit does."""
    pidfile = tmp_path / f"{name}.pid"
    code = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    thread = threading.Thread(
        target=runner.run, args=(_py(code),),
        kwargs={"cwd": str(tmp_path), "timeout": 60, "outfile": str(tmp_path / f"{name}.log")},
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return thread, int(pidfile.read_text())


@pytest.mark.parametrize(("signum", "raised"), [(signal.SIGTERM, SystemExit), (signal.SIGINT, KeyboardInterrupt)])
def test_a_stop_signal_kills_every_live_agent(tmp_path, fresh_stop, signum, raised):
    """The 57-dev report: killing reasona left its `claude -p` children
    running. Each sits in a session of its own (`start_new_session`), so
    no signal sent to reasona or its terminal's group ever reaches it."""
    threads = [_start_sleeper(tmp_path, f"agent{i}") for i in range(2)]

    with pytest.raises(raised):
        runner._on_stop(signum, None)

    for thread, pid in threads:
        thread.join(10)
        assert not thread.is_alive()
        assert gone_within(pid, 3), "an agent outlived the signal that stopped reasona"


def test_nothing_starts_once_reasona_is_stopping(tmp_path, fresh_stop):
    """A unit's thread outlives the signal long enough to reach its next
    dispatch; that dispatch must not start an agent nothing will reap."""
    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    outfile = tmp_path / "late.log"
    result = runner.run(_py("print('started')"), cwd=str(tmp_path), timeout=10, outfile=str(outfile))

    assert result.rc == runner.STOPPED_RC
    assert "started" not in _read(outfile)


def test_a_finished_agent_is_no_longer_tracked(tmp_path, fresh_stop):
    runner.run(_py("pass"), cwd=str(tmp_path), timeout=10, outfile=str(tmp_path / "out.log"))
    assert runner._live == set()


def test_reap_on_stop_handles_interrupt_terminate_and_hangup(monkeypatch):
    installed = {}
    monkeypatch.setattr(runner.signal, "signal", lambda sig, handler: installed.setdefault(sig, handler))

    runner.reap_on_stop()

    assert installed == {s: runner._on_stop for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}


@pytest.mark.parametrize("child_code", ["import os; os.set_blocking(2, False)", "pass"])
def test_pipe_child_leaves_inherited_stderr_blocking(tmp_path, child_code):
    """The bug this closes: `claude -p` sets the stderr it inherits to
    non-blocking, and that flag belongs to the shared pipe, so reasona's
    own stderr stayed non-blocking after the child exited -- a 58KB
    `make-prd` advisory render then died on EAGAIN (BlockingIOError)."""
    read_end, write_end = os.pipe()
    saved = os.dup(2)
    os.dup2(write_end, 2)
    try:
        rc = runner.run(_py(child_code), cwd=str(tmp_path), timeout=30, outfile=str(tmp_path / "out.log"), mode=Mode.PIPE).rc
        blocking = os.get_blocking(2)
    finally:
        os.dup2(saved, 2)
        for fd in (saved, read_end, write_end):
            os.close(fd)

    assert rc == 0
    assert blocking


# --- a shell command's whole tree goes with it ------------------------------

def test_capture_returns_the_output_and_the_exit_code(tmp_path):
    result = runner.capture("echo out; echo err >&2; exit 3", cwd=str(tmp_path), timeout=10)
    assert result == runner.Captured(rc=3, output="out\nerr\n", timed_out=False)


def test_capture_can_leave_stderr_out(tmp_path):
    result = runner.capture(
        "echo out; echo err >&2", cwd=str(tmp_path), timeout=10, stderr=runner.Stderr.DISCARDED,
    )
    assert result.output == "out\n"


def test_a_capture_timeout_kills_what_the_shell_started(tmp_path):
    """project-e plan 65 pr-5: `subprocess.run(shell=True, timeout=...)` killed
    only `/bin/sh`. The `cargo fix` it had started kept the build lock, and
    the next full CI waited on that lock for its whole 3600s."""
    pidfile = tmp_path / "gc.pid"
    result = runner.capture(
        f"echo started; sleep 30 & echo $! > {pidfile}; wait", cwd=str(tmp_path), timeout=1,
    )

    assert result.timed_out is True
    assert result.rc == 124
    assert result.output == "started\n", "what the command printed before the kill was lost"
    assert gone_within(int(pidfile.read_text()), 3), "the shell's child survived the timeout"


def test_a_capture_that_exits_kills_what_it_left_running(tmp_path):
    """The leftover holds the output pipe too, as a background build does:
    the capture must neither wait for it nor leave it behind."""
    pidfile = tmp_path / "gc.pid"
    start = time.monotonic()
    result = runner.capture(f"sleep 30 & echo $! > {pidfile}; exit 0", cwd=str(tmp_path), timeout=30)

    assert result == runner.Captured(rc=0, output="", timed_out=False)
    assert time.monotonic() - start < 10
    assert gone_within(int(pidfile.read_text()), 3), "a process the command started survived its exit"


def test_a_capture_that_left_nothing_pays_no_kill_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_KILL_GRACE", _MEASURED_KILL_GRACE)
    start = time.monotonic()
    assert runner.capture("true", cwd=str(tmp_path), timeout=30).rc == 0
    assert time.monotonic() - start < 1.5


def test_a_stop_signal_kills_a_running_capture(tmp_path, fresh_stop):
    """A capture sits in a session of its own like an agent, out of reach
    of Ctrl-C to reasona's terminal, so a stop must reap it the same way."""
    pidfile = tmp_path / "sh.pid"
    thread = threading.Thread(
        target=runner.capture, args=(f"echo $$ > {pidfile}; sleep 30",),
        kwargs={"cwd": str(tmp_path), "timeout": 60},
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    thread.join(10)
    assert not thread.is_alive()
    assert gone_within(int(pidfile.read_text()), 3)
    assert runner._live == set()



def test_capture_passes_the_environment_it_is_given(tmp_path):
    result = runner.capture(
        'echo "$REASONA_PLAN"', cwd=str(tmp_path), timeout=10, env={"REASONA_PLAN": "007-pii-labels"},
    )
    assert result.output == "007-pii-labels\n"


def test_capture_after_a_stop_is_killed_by_default(tmp_path, fresh_stop):
    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    result = runner.capture(f"sleep 1; echo ran > {tmp_path / 'ran'}", cwd=str(tmp_path), timeout=10)

    assert result.rc != 0
    assert not (tmp_path / "ran").exists()


def test_capture_after_a_stop_runs_when_asked(tmp_path, fresh_stop):
    """A run's teardown is the one command meant to run after the stop."""
    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    result = runner.capture("echo ran", cwd=str(tmp_path), timeout=10, after_stop=runner.AfterStop.RUN)

    assert result == runner.Captured(rc=0, output="ran\n", timed_out=False)


def test_a_second_stop_kills_a_capture_that_runs_after_the_first(tmp_path, fresh_stop):
    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)
    pidfile = tmp_path / "sh.pid"
    thread = threading.Thread(
        target=runner.capture, args=(f"echo $$ > {pidfile}; sleep 30",),
        kwargs={"cwd": str(tmp_path), "timeout": 60, "after_stop": runner.AfterStop.RUN},
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    thread.join(10)
    assert not thread.is_alive()
    assert gone_within(int(pidfile.read_text()), 3)


# --- what an agent started outside its own group goes with it ---------------

def _stray_code(pidfile) -> str:
    """A child that starts a process in a group of its own, as codex does
    for each shell command, then waits."""
    return (
        "import subprocess, time; "
        "gc = subprocess.Popen(['sleep', '30'], start_new_session=True); "
        f"open({str(pidfile)!r}, 'w').write(str(gc.pid)); "
        "time.sleep(30)"
    )


def _wait_for(pidfile) -> int:
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return int(pidfile.read_text())


def test_a_timeout_kills_what_the_child_started_outside_its_group(tmp_path):
    """Measured: codex runs a shell command in a group of its own, and that
    command outlived the codex a timeout had killed."""
    pidfile = tmp_path / "stray.pid"
    result = runner.run(
        _py(_stray_code(pidfile)), cwd=str(tmp_path), timeout=2, outfile=str(tmp_path / "out.log"),
    )
    assert result.timed_out is True
    assert gone_within(int(pidfile.read_text()), 3), "a process outside the child's group survived the timeout"


def test_a_capture_timeout_kills_what_left_the_shell_group(tmp_path):
    pidfile = tmp_path / "stray.pid"
    code = _stray_code(pidfile).replace("'", '"')
    result = runner.capture(f"{sys.executable} -c '{code}'", cwd=str(tmp_path), timeout=2)
    assert result.timed_out is True
    assert gone_within(int(pidfile.read_text()), 3)


def test_a_stop_signal_kills_what_an_agent_started_outside_its_group(tmp_path, fresh_stop):
    pidfile = tmp_path / "stray.pid"
    thread = threading.Thread(
        target=runner.run, args=(_py(_stray_code(pidfile)),),
        kwargs={"cwd": str(tmp_path), "timeout": 60, "outfile": str(tmp_path / "out.log")},
    )
    thread.start()
    stray = _wait_for(pidfile)

    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    thread.join(10)
    assert gone_within(stray, 3), "a process outside the agent's group outlived the stop"


def test_a_timeout_leaves_processes_outside_the_child_alone(tmp_path):
    """Siblings -- another unit's agent, reasona's own group -- are never
    under the child, whichever group they sit in."""
    own_group = subprocess.Popen(["sleep", "30"])
    own_session = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        runner.run(
            _py(_stray_code(tmp_path / "stray.pid")), cwd=str(tmp_path), timeout=2,
            outfile=str(tmp_path / "out.log"),
        )
        assert own_group.poll() is None
        assert own_session.poll() is None
    finally:
        own_group.kill()
        own_session.kill()
        own_group.wait()
        own_session.wait()


def _table(**procs):
    return {int(pid[1:]): runner._Proc(*fields) for pid, fields in procs.items()}


def test_a_stray_whose_pid_was_reused_is_never_signalled(monkeypatch):
    """Between collecting a stray and signalling it, its pid may pass to an
    unrelated process; the start time tells the two apart."""
    sent = []
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: sent.append(pid))
    monkeypatch.setattr(runner.os, "killpg", lambda pgid, sig: sent.append(-pgid))
    monkeypatch.setattr(runner, "_ps_table", lambda: _table(p500=(1, 500, "later")))

    runner._signal_strays({500: runner._Proc(400, 500, "earlier")}, signal.SIGKILL)
    assert sent == []


def test_a_stray_is_signalled_with_the_group_it_leads(monkeypatch):
    sent = []
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: sent.append(pid))
    monkeypatch.setattr(runner.os, "killpg", lambda pgid, sig: sent.append(-pgid))
    monkeypatch.setattr(runner, "_ps_table", lambda: _table(p500=(1, 500, "t"), p501=(500, 500, "t")))

    runner._signal_strays({500: runner._Proc(400, 500, "t")}, signal.SIGTERM)
    assert sorted(sent) == [-500, 500, 501]


def test_reasonas_own_group_is_never_signalled_as_a_stray(monkeypatch):
    own = os.getpgrp()
    sent = []
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: sent.append(pid))
    monkeypatch.setattr(runner.os, "killpg", lambda pgid, sig: sent.append(-pgid))
    monkeypatch.setattr(runner, "_ps_table", lambda: {own: runner._Proc(1, own, "t")})

    runner._signal_strays({own: runner._Proc(1, own, "t")}, signal.SIGTERM)
    assert -own not in sent


def test_strays_are_only_collected_under_a_child_of_this_process():
    """A pid that is not our child may be an unrelated process that took a
    reaped child's pid; nothing under it is ours."""
    table = _table(p700=(1, 700, "t"), p701=(700, 701, "t"))
    assert runner._strays(700, table) == {}

    table = _table(p700=(os.getpid(), 700, "t"), p701=(700, 701, "t"), p702=(700, 700, "t"))
    assert set(runner._strays(700, table)) == {701}
