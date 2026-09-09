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


def test_normal_exit_writes_output_and_returns_exit_code(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import sys; sys.stdout.write('hello\\n'); sys.exit(3)"),
        cwd=str(tmp_path),
        timeout=10,
        outfile=str(outfile),
        mode=Mode.PIPE,
    )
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
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PTY)
    assert rc == 0
    text = _read(outfile)
    assert "\x1b" not in text
    assert "\r" not in text
    assert "HELLO" in text


def test_pty_reports_configured_window_size(tmp_path):
    outfile = tmp_path / "out.log"
    code = "import os, sys; sz = os.get_terminal_size(sys.stdout.fileno()); print(f'columns={sz.columns} lines={sz.lines}')"
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PTY)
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
    )
    assert rc == 0
    lines = [ln for ln in _read(outfile).splitlines() if ln]
    stdout_lines = [ln for ln in lines if ln == long_payload]
    assert len(stdout_lines) == 1

    log_lines = [json.loads(ln) for ln in lines if ln.startswith('{"type":"log"')]
    assert any(entry["text"] == "progress line" for entry in log_lines)


def test_korean_output_crossing_read_boundaries_is_not_corrupted_pipe(tmp_path):
    outfile = tmp_path / "out.log"
    code = "import sys; sys.stdout.write('가나다라마바사아자차' * 40000); sys.stdout.flush()"
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PIPE)
    assert rc == 0
    text = _read(outfile)
    assert text.count("�") == 0


def test_korean_output_crossing_read_boundaries_is_not_corrupted_pty(tmp_path):
    outfile = tmp_path / "out.log"
    code = "import sys; sys.stdout.write('가나다라마바사아자차' * 40000); sys.stdout.flush()"
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PTY)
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
    )
    assert rc == 124
    text = _read(outfile)
    assert f"{_DONE_RE_PREFIX} 124 ===" in text
    assert "[TIMED OUT after 1s]" in text


def test_timeout_marker_also_written_under_merge_logs(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import time; time.sleep(30)"), cwd=str(tmp_path), timeout=1, outfile=str(outfile),
        mode=Mode.PIPE, merge_logs=True,
    )
    assert rc == 124
    assert "[TIMED OUT after 1s]" in _read(outfile)


def test_timeout_marker_also_written_under_pty(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import time; time.sleep(30)"), cwd=str(tmp_path), timeout=1, outfile=str(outfile), mode=Mode.PTY,
    )
    assert rc == 124
    assert "[TIMED OUT after 1s]" in _read(outfile)


def test_a_normal_nonzero_exit_of_124_gets_no_timeout_marker(tmp_path):
    """124 the CHILD's own exit code (not this module's timeout kill) must
    not be mistaken for one -- the marker is only ever written on the
    branch that actually killed the process for running past `timeout`."""
    outfile = tmp_path / "out.log"
    rc = runner.run(
        _py("import sys; sys.exit(124)"), cwd=str(tmp_path), timeout=10, outfile=str(outfile), mode=Mode.PIPE,
    )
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
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=1, outfile=str(outfile), mode=Mode.PIPE)
    assert rc == 124

    text = _read(outfile)
    digits = "".join(ch for ch in text.splitlines()[0] if ch.isdigit()) if text else ""
    assert digits, f"grandchild pid was not captured in output: {text!r}"
    gc_pid = int(digits)

    deadline = time.monotonic() + 3
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(gc_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.1)
    assert not alive, "grandchild process survived the timeout"


def test_returns_promptly_when_child_exits_but_leaks_a_fd_to_a_grandchild(tmp_path):
    outfile = tmp_path / "out.log"
    code = (
        "import subprocess, sys; "
        "subprocess.Popen(['sleep', '5'], stdout=sys.stdout, close_fds=False); "
        "sys.exit(0)"
    )
    start = time.monotonic()
    rc = runner.run(_py(code), cwd=str(tmp_path), timeout=30, outfile=str(outfile), mode=Mode.PIPE)
    elapsed = time.monotonic() - start
    assert rc == 0
    assert elapsed < 5, "runner waited for the full timeout instead of draining within the exit grace"


def test_nonexistent_executable_is_reported_as_exit_code_not_an_exception(tmp_path):
    outfile = tmp_path / "out.log"
    rc = runner.run(
        ["/nonexistent/binary-xyz-does-not-exist"], cwd=str(tmp_path), timeout=5, outfile=str(outfile), mode=Mode.PIPE
    )
    assert rc == 127


def test_a_log_that_merely_quotes_the_marker_is_not_a_timeout():
    """The marker is written by the runner AFTER the child's own output is
    closed, so it can only ever be the last thing before `DONE`. Anywhere
    else it is the agent quoting it, and the agent's transcript carries
    whatever files the agent read. `docs/ARCHITECTURE.md` documents this
    very marker, so a role that reads that file -- routine for any unit
    touching it -- used to report itself killed for wall clock while
    exiting 0 well inside its budget. Downstream that is not cosmetic:
    `pr_cycle`'s dev-fix loop re-dispatches a timed-out fix with a notice
    telling it to resume work it had in fact finished."""
    quoted = (
        "read docs/ARCHITECTURE.md\n"
        "When `timed_out`, `[TIMED OUT after {timeout}s]` is written to the log.\n"
        "\n=== REASONA-AGENT DONE 0 ===\n"
    )
    assert runner.was_timed_out(quoted) is False


def test_a_real_kill_is_still_read_as_a_timeout_even_when_quoted_earlier():
    """The positive case, and the one that pins WHICH occurrence counts: a
    log that both quotes the marker and ends with a real one is a real
    timeout. Reading the last occurrence rather than any occurrence is the
    whole rule."""
    both = (
        "the doc says `[TIMED OUT after {timeout}s]` is the marker\n"
        "\n[TIMED OUT after 3600s]\n"
        "\n=== REASONA-AGENT DONE 124 ===\n"
    )
    assert runner.was_timed_out(both) is True


def test_a_kill_whose_log_lost_its_done_marker_still_reads_as_a_timeout():
    """A truncated log -- the process died before `DONE` was written -- has
    no completion marker to anchor on. The timeout marker is still the last
    thing in it, so the tail rule holds without the anchor."""
    truncated = "partial work\n\n[TIMED OUT after 1800s]\n"
    assert runner.was_timed_out(truncated) is True
