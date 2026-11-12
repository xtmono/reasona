"""Run a single external CLI process with a wall-clock timeout.

In-process port of dev-ralf's `tools/run.py`. dev-ralf ships that as a
standalone script because its orchestrator is an LLM that can only touch
processes through Bash. reasona's driver is already Python, so this is a
plain function call -- there is no reason to add a wrapper process on top of
the process this already needs to run.

Output model: the raw child output goes ONLY to `outfile`. Nothing is ever
written to this process's own stdout/stderr -- unlike dev-ralf's `--live`,
this project has no orchestrator watching a terminal, so there is nothing
that flag would serve, only an extra branch to test.

Exit codes: the child's own exit code is returned as-is, except:
  124 -- wall-clock timeout expired (coreutils convention, matches dev-ralf)
  127 -- the executable could not be found (`FileNotFoundError`), reported as
         a return code so a missing CLI is a normal failure branch for the
         caller instead of an uncaught exception.

Done marker: `=== REASONA-AGENT DONE <rc> ===`, not dev-ralf's
`=== DEV-RALF DONE <rc> ===`. Both tools can leave logs in the same
repository, and a shared marker would make it impossible to tell which tool
wrote a given line.
"""
from __future__ import annotations

import codecs
import enum
import fcntl
import json
import os
import re
import select
import signal
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Mapping
from typing import NamedTuple

#: Public so a provider's result extraction (PR 2) can strip the marker line
#: without duplicating the literal -- a second copy of this string would be
#: exactly the kind of two-authorities-for-one-fact drift `squash.RECORD_ONLY`
#: exists to avoid for a different fact.
DONE_MARKER_PREFIX = "=== REASONA-AGENT DONE"
_DONE_MARKER = DONE_MARKER_PREFIX + " {rc} ==="

#: Written right before the DONE marker whenever this call's own wall-clock
#: `timeout` elapsed and the child was killed for it. Without it a killed
#: dispatch's log ends exactly like any other failure -- `DONE 124` names
#: the SAME numeric code an ordinary exit-124 child would produce -- so a
#: person reading the file (a peer session's forensic read of an 8-hour ship
#: stage, the incident that added it) cannot tell "killed for running long"
#: from "exited 124 immediately".
#:
#: ⚠ **Punctuation for a reader, never data for a caller.** This module
#: writes it into the CHILD's own output stream, and that stream carries
#: whatever files the agent read -- `docs/ARCHITECTURE.md` documents this
#: very marker, so any role that opens that file quotes it verbatim. Code
#: that recovered the fact by searching for it therefore reported roles
#: killed while they exited 0 well inside budget, and `pr_cycle`'s dev-fix
#: loop re-dispatched finished work as unfinished. `run()` returns
#: `RunResult.timed_out` instead: the runner performed the kill, so it
#: states the fact rather than reading it back out of the agent's transcript.
_TIMEOUT_MARKER = "[TIMED OUT after {timeout}s]"


class RunResult(NamedTuple):
    """What `run()` observed about the child it just supervised.

    `timed_out` is the fact `rc` alone cannot carry: 124 is this module's
    timeout convention AND a code a child may return by itself, and the two
    call for opposite responses downstream
    (`pr_cycle._status_for_failed_dispatch()`). The runner holds it as a
    local on the branch that actually killed the process, so it is reported
    here directly -- never recovered from the log, which the agent also
    writes into. See `_TIMEOUT_MARKER`'s own note for what that cost.
    """

    rc: int
    timed_out: bool

# A read()-boundary-safe grace period: a child that exits without closing a
# pipe it leaked to a grandchild never produces EOF, so waiting for EOF alone
# would hang for the rest of the timeout even though the child is long gone.
_EXIT_GRACE = 2.0

# How long a process group gets to act on SIGTERM before SIGKILL follows.
_KILL_GRACE = 2.0

#: What `run()` returns for a dispatch refused because reasona is stopping
#: -- 128 + SIGINT, a shell's code for an interrupted command.
STOPPED_RC = 130

#: Every agent process group this process started and has not reaped yet:
#: what a stop signal must take down, since `start_new_session` puts each
#: beyond any signal sent to reasona or its terminal.
_live: set[int] = set()
_live_lock = threading.Lock()

#: Set by `_on_stop()`. `run()` starts nothing after it.
_stopping = threading.Event()

# Matches ANSI CSI sequences, OSC strings, carriage returns, and BEL.
# Applied to DECODED TEXT, never to raw bytes -- see TextSink for why.
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;]*[A-Za-z]"  # CSI sequences  e.g. ESC[0m  ESC[2J
    r"|\x1b\][^\x07]*\x07"  # OSC strings    e.g. ESC]0;title BEL
    r"|\x1b[()][A-Z0-9]"  # Charset shifts
    r"|\r"  # carriage return (PTY uses CRLF)
    r"|\x07"  # BEL
)

# A tail that MIGHT be the start of an escape sequence the next read
# completes. Held back rather than emitted, so a sequence split across reads
# is still stripped instead of leaking half of itself into the log.
_PARTIAL_ESC_RE = re.compile(r"\x1b(?:\[[0-9;]*|\][^\x07]*|[()][A-Z0-9]?)?$")


class Mode(str, enum.Enum):
    """Which channel the child's output is captured through.

    the former framework's own adapters never open a PTY (`openpty`/`import pty` appear
    zero times across its installed adapter set) -- every one of them redirects
    stdout to a log file. PTY exists only for tools that buffer everything
    until they detect a terminal; providers request it explicitly (PR 2), the
    runner never chooses on its own.
    """

    PIPE = "pipe"
    PTY = "pty"


class TextSink:
    """Turns byte reads into text without splitting characters or ANSI sequences.

    The obvious form -- `chunk.decode("utf-8", errors="replace")` per
    `os.read()` -- corrupts any multi-byte character that straddles a read
    boundary, and every read is a boundary. Measured on 340,000 characters of
    Korean through a PTY: 1642 U+FFFD replacement characters, roughly one
    corrupted character per 207 -- this repository's output is mostly Korean,
    so porting the per-chunk decode would inherit that corruption.

    An incremental decoder holds a partial sequence until the bytes that
    finish it arrive. Line buffering would fix the same thing, but at the
    cost of the live view: a tool that prints a progress line with no newline
    would stop streaming entirely. This keeps byte-level streaming and still
    never emits half a character.

    ANSI stripping moves to the decoded text for the same reason, with
    `_PARTIAL_ESC_RE` holding back a tail that could still turn into a
    sequence.
    """

    def __init__(self, *, strip_ansi: bool) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._strip = strip_ansi
        self._carry = ""

    def feed(self, chunk: bytes, *, final: bool = False) -> str:
        text = self._carry + self._decoder.decode(chunk, final)
        self._carry = ""
        if not self._strip:
            return text
        if not final:
            m = _PARTIAL_ESC_RE.search(text)
            if m:
                self._carry, text = text[m.start() :], text[: m.start()]
        return _ANSI_RE.sub("", text)

    def close(self) -> str:
        """Anything still held back, emitted verbatim."""
        return self.feed(b"", final=True)


def run(
    cmd: list[str],
    *,
    cwd: str,
    timeout: int,
    outfile: str,
    mode: Mode = Mode.PIPE,
    merge_logs: bool = False,
    env: dict[str, str] | None = None,
) -> RunResult:
    """Run `cmd`, writing its output to `outfile`; report what happened.

    mode=PIPE (default) -- capture stdout via a pipe; PTY-only corruption
                            does not apply.
    mode=PTY             -- run under a PTY with an explicit window size,
                             stripping ANSI control sequences before they
                             reach `outfile`.
    merge_logs=True (PIPE only) -- also capture stderr and interleave each
                             line into `outfile` as a `{"type":"log",...}`
                             JSON line, so a line-oriented JSON renderer can
                             surface progress logs without corrupting result
                             parsing. Each fd is buffered independently so a
                             long stdout JSON line is never split by an
                             interleaved stderr line. Ignored under PTY.
    env=None (default) -- inherit this process's own environment, same as a
                             bare `subprocess.Popen`. Pass a dict (e.g.
                             `reasona.agent.env.filtered_env()`) to run
                             the child under a different one instead -- PR 4
                             uses this to strip variables that would confuse
                             a nested agent CLI about which session it is.
    """
    if _stopping.is_set():
        with open(outfile, "w") as fout:
            fout.write(f"\n{_DONE_MARKER.format(rc=STOPPED_RC)}\n")
        return RunResult(rc=STOPPED_RC, timed_out=False)

    try:
        if mode is Mode.PTY:
            return _run_pty(cmd, cwd=cwd, timeout=timeout, outfile=outfile, env=env)
        if merge_logs:
            return _run_pipe_merged(cmd, cwd=cwd, timeout=timeout, outfile=outfile, env=env)
        return _run_pipe(cmd, cwd=cwd, timeout=timeout, outfile=outfile, env=env)
    except FileNotFoundError:
        with open(outfile, "a") as fout:
            fout.write(f"\n{_DONE_MARKER.format(rc=127)}\n")
        # Never launched, so never killed for wall clock.
        return RunResult(rc=127, timed_out=False)


#: The fd a `stderr=None` child inherits -- the OS-level stderr, not
#: whatever object `sys.stderr` is rebound to.
_STDERR_FD = 2


def _run_pipe(cmd: list[str], *, cwd: str, timeout: int, outfile: str, env: dict[str, str] | None = None) -> RunResult:
    # The child shares this process's stderr pipe, and a blocking flag set
    # on it is shared too: `claude -p` leaves it non-blocking, so a large
    # render to stderr afterwards dies on EAGAIN. Set it back to blocking,
    # not to a saved value: a concurrent unit's child may have flipped it
    # before this one looked.
    try:
        return _run_pipe_inherit(cmd, cwd=cwd, timeout=timeout, outfile=outfile, env=env)
    finally:
        os.set_blocking(_STDERR_FD, True)


def _run_pipe_inherit(
    cmd: list[str], *, cwd: str, timeout: int, outfile: str, env: dict[str, str] | None = None
) -> RunResult:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=None,  # inherit -- not captured, not interleaved
        stdin=subprocess.PIPE,
        env=env,
        # New session => child is its own process-group leader, so
        # killpg(child.pid) reaps the whole tree, including grandchildren
        # (e.g. a test server the child spawned), not just the direct child --
        # on a timeout, and again once the child has exited on its own.
        start_new_session=True,
    )
    _track(proc.pid)
    proc.stdin.close()

    sink = TextSink(strip_ansi=False)
    deadline = time.monotonic() + timeout
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    exited_at: float | None = None
    rc: int | None = None
    timed_out = False

    with open(outfile, "w") as fout:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_tree(proc.pid)
                proc.wait()
                rc = 124
                timed_out = True
                break

            if exited_at is None and proc.poll() is not None:
                exited_at = time.monotonic()
            if exited_at is not None and time.monotonic() - exited_at > _EXIT_GRACE:
                rc = proc.returncode
                break

            wait_for = min(remaining, 1.0)
            if exited_at is not None:
                wait_for = min(wait_for, 0.2)
            ready, _, _ = select.select([fd], [], [], wait_for)
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    proc.wait()
                    rc = proc.returncode
                    break
                fout.write(sink.feed(chunk))
                fout.flush()

        if not timed_out:
            _kill_tree(proc.pid, _Leader.REAPED)

        tail = sink.close()
        if tail:
            fout.write(tail)
        if timed_out:
            fout.write(f"\n{_TIMEOUT_MARKER.format(timeout=timeout)}\n")
        fout.write(f"\n{_DONE_MARKER.format(rc=rc)}\n")

    _untrack(proc.pid)
    return RunResult(rc=rc, timed_out=timed_out)


def _run_pipe_merged(
    cmd: list[str], *, cwd: str, timeout: int, outfile: str, env: dict[str, str] | None = None
) -> RunResult:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    _track(proc.pid)
    proc.stdin.close()

    deadline = time.monotonic() + timeout
    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)
    exited_at: float | None = None
    rc: int | None = None
    timed_out = False

    buffers: dict[int, bytes] = {out_fd: b"", err_fd: b""}
    open_fds = {out_fd, err_fd}

    with open(outfile, "w") as fout:

        def emit_line(fd: int, line: bytes) -> None:
            if fd == out_fd:
                fout.write(line.decode("utf-8", errors="replace") + "\n")
            else:
                msg = line.decode("utf-8", errors="replace")
                fout.write(
                    json.dumps({"type": "log", "text": msg}, ensure_ascii=False, separators=(",", ":"))
                    + "\n"
                )
            fout.flush()

        while open_fds:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_tree(proc.pid)
                proc.wait()
                rc = 124
                timed_out = True
                break

            if exited_at is None and proc.poll() is not None:
                exited_at = time.monotonic()
            if exited_at is not None and time.monotonic() - exited_at > _EXIT_GRACE:
                for fd in list(open_fds):
                    if buffers[fd]:
                        emit_line(fd, buffers[fd])
                        buffers[fd] = b""
                rc = proc.returncode
                break

            wait_for = min(remaining, 1.0)
            if exited_at is not None:
                wait_for = min(wait_for, 0.2)
            ready, _, _ = select.select(list(open_fds), [], [], wait_for)
            for fd in ready:
                try:
                    chunk = os.read(fd, 65536)
                except (BlockingIOError, OSError):
                    open_fds.discard(fd)
                    continue

                if not chunk:
                    if buffers[fd]:
                        emit_line(fd, buffers[fd])
                        buffers[fd] = b""
                    open_fds.discard(fd)
                    continue

                buffers[fd] += chunk
                while b"\n" in buffers[fd]:
                    line, buffers[fd] = buffers[fd].split(b"\n", 1)
                    emit_line(fd, line)

        if rc is None:
            proc.wait()
            rc = proc.returncode
        if not timed_out:
            _kill_tree(proc.pid, _Leader.REAPED)
        if timed_out:
            fout.write(f"\n{_TIMEOUT_MARKER.format(timeout=timeout)}\n")
        fout.write(f"\n{_DONE_MARKER.format(rc=rc)}\n")

    _untrack(proc.pid)
    return RunResult(rc=rc, timed_out=timed_out)


def _run_pty(cmd: list[str], *, cwd: str, timeout: int, outfile: str, env: dict[str, str] | None = None) -> RunResult:
    import pty

    master_fd, slave_fd = pty.openpty()
    # A fresh openpty() reports 0x0. A tool that asks the terminal how wide it
    # is then falls back to 0 or 80 and hard-wraps its output, and a wrapped
    # log cannot be unwrapped by whatever parses it later.
    try:
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
    except OSError:
        pass

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=slave_fd,
        stderr=slave_fd,
        stdin=subprocess.DEVNULL,
        close_fds=True,
        env=env,
        start_new_session=True,
    )
    _track(proc.pid)

    # The slave stays open here until the output is read. On macOS, when
    # this process makes the last close of the slave, the unread output is
    # discarded and the master reads EOF with no data. A quick child exits
    # before that close under load: 33 of 400 concurrent runs lost their
    # output. With the slave held, no EOF comes, so the loop ends once the
    # child has exited and the master stays quiet, as `_run_pipe` does.
    sink = TextSink(strip_ansi=True)
    deadline = time.monotonic() + timeout
    exited_at: float | None = None
    rc: int | None = None
    timed_out = False

    with open(outfile, "w") as fout:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _kill_tree(proc.pid)
                    proc.wait()
                    rc = 124
                    timed_out = True
                    break

                if exited_at is None and proc.poll() is not None:
                    exited_at = time.monotonic()
                if exited_at is not None and time.monotonic() - exited_at > _EXIT_GRACE:
                    break

                wait_for = min(remaining, 1.0)
                if exited_at is not None:
                    wait_for = min(wait_for, 0.2)
                try:
                    ready, _, _ = select.select([master_fd], [], [], wait_for)
                except (OSError, ValueError):
                    break

                if not ready:
                    if exited_at is not None:
                        break
                    continue

                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                fout.write(sink.feed(chunk))
                fout.flush()

            if rc is None:
                proc.wait()
                rc = proc.returncode
            if not timed_out:
                _kill_tree(proc.pid, _Leader.REAPED)
        finally:
            for fd in (master_fd, slave_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
            fout.write(sink.close())
            if timed_out:
                fout.write(f"\n{_TIMEOUT_MARKER.format(timeout=timeout)}\n")
            fout.write(f"\n{_DONE_MARKER.format(rc=rc)}\n")

    _untrack(proc.pid)
    return RunResult(rc=rc, timed_out=timed_out)


class AfterStop(enum.Enum):
    """What a command started after a stop signal does."""

    #: Killed at once: nothing waits for it, and nothing else would reap it.
    KILL = "kill"
    #: Runs to its end or its timeout. A further stop signal still kills it.
    RUN = "run"


class Stderr(enum.Enum):
    """Where `capture()` sends the command's stderr."""

    #: Into the same pipe as stdout, so the output reads in printed order.
    JOINED = "joined"
    DISCARDED = "discarded"


class Captured(NamedTuple):
    """What `capture()` observed. `rc` is 124 when `timed_out`."""

    rc: int
    output: str
    timed_out: bool


def capture(
    command: str, *, cwd: str, timeout: int, stderr: Stderr = Stderr.JOINED,
    env: Mapping[str, str] | None = None, after_stop: AfterStop = AfterStop.KILL,
) -> Captured:
    """Run shell `command` in a session of its own and return its output.

    A project's CI, formatter and acceptance commands come here instead of
    `subprocess.run(shell=True, timeout=...)`, whose timeout kills only
    `/bin/sh`. project-e plan 65 pr-5: the `cargo fix` a timed-out `ci.format`
    had started kept the build lock, and the next full CI waited on it for
    its whole 3600s. Its group is reaped like an agent's -- on a timeout,
    after an exit, and on a stop. Output is held in memory, not written to
    a file with a done marker as `run()` does: callers read it as text.

    `env`, when given, is the command's whole environment; `None` inherits
    this process's. `after_stop` decides whether a command started after a
    stop signal runs at all.

    Raises `OSError` when the shell cannot start (a missing `cwd`).
    """
    proc = subprocess.Popen(
        command, shell=True, cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if stderr is Stderr.JOINED else subprocess.DEVNULL,
        start_new_session=True,
    )
    _track(proc.pid, after_stop)
    try:
        out, timed_out = _await_capture(proc, timeout)
    finally:
        _untrack(proc.pid)

    rc = 124 if timed_out else proc.returncode
    return Captured(rc=rc, output=out.decode("utf-8", errors="replace"), timed_out=timed_out)


def _await_capture(proc: subprocess.Popen, timeout: int) -> tuple[bytes, bool]:
    """The output and whether the timeout killed the group.

    `communicate()` keeps what it has read across its own timeouts, so the
    loop polls in short slices without losing output.
    """
    deadline = time.monotonic() + timeout
    exited_at: float | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill_tree(proc.pid)
            return _collect(proc), True

        try:
            out, _ = proc.communicate(timeout=min(remaining, 1.0))
        except subprocess.TimeoutExpired:
            pass
        else:
            _kill_tree(proc.pid, _Leader.REAPED)
            return out, False

        # The shell exited but a process it left holds the pipe open.
        if exited_at is None and proc.poll() is not None:
            exited_at = time.monotonic()
        if exited_at is not None and time.monotonic() - exited_at > _EXIT_GRACE:
            _kill_tree(proc.pid, _Leader.REAPED)
            return _collect(proc), False


def _collect(proc: subprocess.Popen) -> bytes:
    """What the command printed, once its group is gone. A process that
    left the group (`setsid`) may still hold the pipe; its output is lost."""
    try:
        out, _ = proc.communicate(timeout=_EXIT_GRACE)
        return out
    except subprocess.TimeoutExpired as exc:
        proc.wait()
        return exc.output or b""


def reap_on_stop() -> None:
    """Make SIGINT, SIGTERM and SIGHUP take every live agent down with
    this process. Main thread only, as `signal.signal()` is."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_stop)


def _on_stop(signum: int, frame) -> None:
    """Kill every live agent's group, then stop as the signal would have.

    The 57-dev report: killing reasona left its `claude -p` children
    running, and Ctrl-C does the same -- the terminal signals its own
    foreground group, and every agent sits in a session of its own. Unit
    threads outlive this handler long enough to reach another dispatch,
    which `_stopping` refuses.
    """
    _stopping.set()
    with _live_lock:
        groups = list(_live)
    table = _ps_table() if groups else {}
    strays = {pid: proc for pgid in groups for pid, proc in _strays(pgid, table).items()}
    # Group-only (`REAPED`): a unit thread may reap its leader meanwhile,
    # and a group id stays reserved while any member still carries it.
    for pgid in groups:
        _signal_tree(pgid, signal.SIGTERM, _Leader.REAPED)
    strays = _signal_strays(strays, signal.SIGTERM)
    if groups:
        time.sleep(_KILL_GRACE)
        for pgid in groups:
            _signal_tree(pgid, signal.SIGKILL, _Leader.REAPED)
        _signal_strays(strays, signal.SIGKILL)

    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


def wait_unless_stopped(seconds: float) -> bool:
    """Sleep `seconds`, ending early on a stop; True when a stop arrived."""
    return _stopping.wait(seconds)


def _track(pid: int, after_stop: AfterStop = AfterStop.KILL) -> None:
    with _live_lock:
        _live.add(pid)
    # Started after the stop's own sweep: nothing else would reap it.
    if _stopping.is_set() and after_stop is AfterStop.KILL:
        _kill_tree(pid)


def _untrack(pid: int) -> None:
    with _live_lock:
        _live.discard(pid)


class _Leader(enum.Enum):
    """Whether the child that leads the group has been waited yet."""

    #: Still ours: its pid can be signalled directly if the group cannot.
    RUNNING = "running"
    #: Exited and waited. Its pid is free for the OS to hand to an unrelated
    #: process, so only the group is signalled -- a group id stays reserved
    #: while any member still carries it.
    REAPED = "reaped"


def _kill_tree(pid: int, leader: _Leader = _Leader.RUNNING) -> None:
    """Send SIGTERM to the process group, then SIGKILL after `_KILL_GRACE`.

    `_Leader.REAPED` is the cleanup after a child that exited on its own.
    Whatever it started is still in its group -- project-e plan 56 PR-7's bugbot
    agent left 22 load-test loops holding the host at 100% CPU, because only
    the timeout branch ever came here. An empty group returns at once.

    A running leader's strays go too (`_strays()`). A reaped leader's are
    already reparented and out of reach.
    """
    # Collected before the first signal: once `pid` is gone, what it left
    # is reparented to init and no longer traceable to it.
    strays = _strays(pid, _ps_table()) if leader is _Leader.RUNNING else {}

    reached = _signal_tree(pid, signal.SIGTERM, leader)
    strays = _signal_strays(strays, signal.SIGTERM)
    if not reached and not strays:
        return

    _await_group_exit(pid, leader)

    _signal_tree(pid, signal.SIGKILL, leader)
    _signal_strays(strays, signal.SIGKILL)


class _Proc(NamedTuple):
    """One `ps` row. `started` tells a process from a later one that took
    its pid."""

    ppid: int
    pgid: int
    started: str


def _ps_table() -> dict[int, _Proc]:
    """Every process on the host by pid, from one `ps` read; empty when
    `ps` cannot answer, which leaves only the group to signal."""
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,lstart="],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}

    table: dict[int, _Proc] = {}
    for line in out.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4:
            continue
        try:
            pid, ppid, pgid = int(fields[0]), int(fields[1]), int(fields[2])
        except ValueError:
            continue
        table[pid] = _Proc(ppid, pgid, fields[3].strip())
    return table


def _below(roots: set[int], table: dict[int, _Proc]) -> dict[int, _Proc]:
    """Every process under `roots` by parentage, roots excluded."""
    children: dict[int, list[int]] = {}
    for pid, proc in table.items():
        children.setdefault(proc.ppid, []).append(pid)

    found: dict[int, _Proc] = {}
    frontier = list(roots)
    while frontier:
        for pid in children.get(frontier.pop(), []):
            if pid not in found:
                found[pid] = table[pid]
                frontier.append(pid)
    return found


def _strays(pid: int, table: dict[int, _Proc]) -> dict[int, _Proc]:
    """What our child `pid` started outside its group, e.g. a codex shell
    command, which codex runs in a group of its own -- `killpg(pid)` never
    reaches it, and it outlived a timed-out codex when measured.

    Only under a child of this process: a pid that is not ours may be an
    unrelated process that took a reaped child's pid.
    """
    root = table.get(pid)
    if root is None or root.ppid != os.getpid():
        return {}
    return {p: proc for p, proc in _below({pid}, table).items() if proc.pgid != pid}


def _signal_strays(strays: dict[int, _Proc], sig: int) -> dict[int, _Proc]:
    """Signal each stray still running as the process collected, what it
    has started since, and any group one of them leads. Returns that set,
    for the next signal.

    A stray's own group holds only its session's processes, so signalling
    it reaches nothing of reasona's -- reasona's own group excepted
    explicitly all the same.
    """
    if not strays:
        return {}

    table = _ps_table()
    alive = {
        pid: table[pid] for pid, seen in strays.items()
        if pid in table and table[pid].started == seen.started
    }
    alive.update(_below(set(alive), table))

    own_group = os.getpgrp()
    for pid, proc in alive.items():
        if proc.pgid == pid and pid != own_group:
            try:
                os.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    return alive


def _await_group_exit(pid: int, leader: _Leader) -> None:
    """Up to `_KILL_GRACE` for SIGTERM to land.

    A running leader stays a group member until it is waited, so its group
    never reads as empty here and the whole grace is spent. A reaped
    leader's group can be seen to empty, so that wait ends as soon as it
    does -- the common case, a survivor that honours SIGTERM.
    """
    if leader is _Leader.RUNNING:
        time.sleep(_KILL_GRACE)
        return

    deadline = time.monotonic() + _KILL_GRACE
    while time.monotonic() < deadline:
        if not _signal_tree(pid, 0, leader):
            return
        time.sleep(0.05)


def _signal_tree(pid: int, sig: int, leader: _Leader) -> bool:
    """Whether `sig` reached the group, or the leader itself while it runs.

    `sig` 0 delivers nothing and only asks whether the target exists.
    """
    try:
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        pass

    if leader is _Leader.REAPED:
        return False

    try:
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False
