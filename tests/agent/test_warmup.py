import json
from pathlib import Path

import pytest

from reasona.agent import warmup
from reasona.agent.runner import Mode, RunResult
from reasona.model_config import ResolvedModel


def _model(*, adapter, model="m", effort="high", role="reviewer"):
    return ResolvedModel(role=role, model=model, adapter=adapter, effort=effort, source="flag")


class _Spy:
    """Fake `runner.run` -- records every call, returns a scripted rc, and
    writes `outfile` unless told not to (mirrors `test_dispatch.py`'s own
    `_Spy`, the pattern this project already uses to test a dispatch
    without spawning a real CLI)."""

    def __init__(self, rc=0, write_outfile=True, outfile_text="ok\n", timed_out=False):
        self.rc = rc
        self.write_outfile = write_outfile
        self.outfile_text = outfile_text
        # The real `runner.run()` reports the kill it performed; `outfile`
        # is the agent's own stream and is never where the fact comes from.
        # Scripting the two independently is what lets a test write the
        # marker into the log WITHOUT the runner having killed anything.
        self.timed_out = timed_out
        self.calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append({"cmd": cmd, **kwargs})
        if self.write_outfile:
            Path(kwargs["outfile"]).write_text(self.outfile_text)
        return RunResult(rc=self.rc, timed_out=self.timed_out)


# ---- per-tool extraction: captured real warmup samples ---------------------


def test_extract_codex_reads_thread_id_from_thread_started_line():
    raw = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "thread-abc123"}),
        json.dumps({"type": "turn.completed"}),
        "=== REASONA-AGENT DONE 0 ===",
    ])
    assert warmup.extract_session_id("codex", raw) == "thread-abc123"


def test_extract_agy_reads_conversation_id_from_init_event():
    raw = "\n".join([
        json.dumps({"event": "init", "conversation_id": "conv-987"}),
        json.dumps({"event": "message", "text": "hi"}),
        "=== REASONA-AGENT DONE 0 ===",
    ])
    assert warmup.extract_session_id("agy", raw) == "conv-987"


def test_extract_opencode_reads_session_id_from_merged_log_line():
    raw = "\n".join([
        json.dumps({"type": "log", "text": "starting up"}),
        json.dumps({"type": "log", "text": "session.id=ses_abcXYZ123 step=1"}),
        "ok",
        "=== REASONA-AGENT DONE 0 ===",
    ])
    assert warmup.extract_session_id("opencode", raw) == "ses_abcXYZ123"


def test_extract_omp_reads_id_from_leading_session_event():
    raw = "\n".join([
        json.dumps({"type": "session", "id": "omp-sess-1"}),
        "Working...",
        "ready",
        "=== REASONA-AGENT DONE 0 ===",
    ])
    assert warmup.extract_session_id("omp", raw) == "omp-sess-1"


def test_extract_cursor_reads_the_whole_create_chat_output():
    raw = "chat-id-555\n=== REASONA-AGENT DONE 0 ==="
    assert warmup.extract_session_id("cursor", raw) == "chat-id-555"


# ---- per-tool extraction: negative paths ------------------------------------


@pytest.mark.parametrize("tool", ["codex", "agy", "opencode", "omp"])
def test_extract_returns_empty_string_when_no_id_present(tool):
    raw = "\n".join(["just some ordinary output", "nothing id-shaped here", "=== REASONA-AGENT DONE 0 ==="])
    assert warmup.extract_session_id(tool, raw) == ""


def test_extract_cursor_returns_empty_string_only_when_output_is_truly_empty():
    # cursor's id IS its whole output -- there is no "id-shaped" check to
    # apply, so the only negative case is no output at all.
    assert warmup.extract_session_id("cursor", "\n=== REASONA-AGENT DONE 0 ===\n") == ""


@pytest.mark.parametrize("tool", ["codex", "agy", "omp"])
def test_extract_returns_empty_string_on_truncated_or_malformed_json(tool):
    raw = '{"type": "thread.started", "thread_id": "cut off mid'
    assert warmup.extract_session_id(tool, raw) == ""


def test_extract_omp_ignores_a_session_event_that_is_not_leading():
    # The rule is the LEADING event specifically -- a session event that
    # shows up after some other line is not this one.
    raw = "\n".join([
        json.dumps({"type": "status", "text": "starting"}),
        json.dumps({"type": "session", "id": "omp-sess-1"}),
    ])
    assert warmup.extract_session_id("omp", raw) == ""


def test_extract_omp_does_not_skip_a_malformed_leading_line_to_find_a_later_session_event():
    # A malformed leading line fails outright -- it must not be treated as
    # skippable noise that lets a well-formed session event further down
    # the log stand in for "leading".
    raw = "\n".join([
        "{not valid json at all",
        json.dumps({"type": "session", "id": "omp-sess-1"}),
    ])
    assert warmup.extract_session_id("omp", raw) == ""


@pytest.mark.parametrize("tool", ["codex", "agy", "opencode", "omp", "cursor"])
def test_extract_never_raises_on_empty_input(tool):
    assert warmup.extract_session_id(tool, "") == ""


# ---- warm(): claude generates locally, no process started ------------------


def test_claude_warm_generates_a_local_id_with_no_process_started(tmp_path):
    spy = _Spy()
    outcome = warmup.warm(
        model=_model(adapter="claude"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert outcome.ok
    assert outcome.tool == "claude"
    assert outcome.session_id
    assert spy.calls == []  # no dispatch at all


def test_claude_warm_generates_a_different_id_each_call(tmp_path):
    ids = {
        warmup.warm(
            model=_model(adapter="claude"), workdir=tmp_path, log_path=tmp_path / f"warmup{i}.log",
            run_process_fn=_Spy(),
        ).session_id
        for i in range(5)
    }
    assert len(ids) == 5


# ---- warm(): cursor obtains its id from create-chat -------------------------


def test_cursor_warm_returns_the_create_chat_id(tmp_path):
    spy = _Spy(outfile_text="cursor-chat-id-1\n")
    outcome = warmup.warm(
        model=_model(adapter="cursor"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert outcome.ok
    assert outcome.session_id == "cursor-chat-id-1"
    assert spy.calls[0]["cmd"] == ["cursor-agent", "create-chat"]


def test_cursor_warm_fails_on_a_nonzero_exit_instead_of_returning_the_error_text_as_an_id(tmp_path):
    # `cursor`'s extractor has no id-shaped check of its own -- it returns
    # whatever `agent create-chat` printed. A failed dispatch (not logged
    # in, network error, ...) must not let that error text pass for a
    # session id just because the returncode was never inspected.
    spy = _Spy(rc=1, outfile_text="Error: not logged in. Run `agent login`.\n")
    outcome = warmup.warm(
        model=_model(adapter="cursor"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert outcome.ok is False
    assert outcome.session_id == ""
    assert "not logged in" in outcome.raw_tail
    assert "1" in outcome.reason


# ---- warm(): the 120s warmup timeout, not a role timeout --------------------


def test_warm_uses_the_60s_warmup_timeout_not_a_role_timeout(tmp_path):
    spy = _Spy(outfile_text=json.dumps({"type": "thread.started", "thread_id": "t1"}) + "\n")
    warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert spy.calls[0]["timeout"] == 60
    assert warmup.WARMUP_TIMEOUT_SECONDS == 60


def test_warm_builds_the_warmup_argv_not_the_cycle_argv(tmp_path):
    spy = _Spy(outfile_text=json.dumps({"type": "thread.started", "thread_id": "t1"}) + "\n")
    warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    cmd = spy.calls[0]["cmd"]
    assert "resume" not in cmd  # warmup argv, never a resumed cycle dispatch
    assert "-o" not in cmd


def test_opencode_warm_never_carries_session_flag(tmp_path):
    spy = _Spy(outfile_text=json.dumps({"type": "log", "text": "session.id=ses_1"}) + "\n")
    warmup.warm(
        model=_model(adapter="opencode"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    cmd = spy.calls[0]["cmd"]
    assert "--session" not in cmd


def test_warm_uses_the_providers_own_exec_spec_mode_and_merge_logs(tmp_path):
    spy = _Spy(outfile_text=json.dumps({"type": "log", "text": "session.id=ses_1"}) + "\n")
    warmup.warm(
        model=_model(adapter="opencode"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    call = spy.calls[0]
    assert call["mode"] is Mode.PIPE
    assert call["merge_logs"] is True


# ---- warm(): ocr is a caller error, not a no-op -----------------------------


def test_warming_ocr_is_rejected_as_a_caller_error(tmp_path):
    spy = _Spy()
    with pytest.raises(warmup.WarmupNotSupportedError):
        warmup.warm(
            model=_model(adapter="ocr"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
            run_process_fn=spy,
        )
    assert spy.calls == []  # nothing attempted


# ---- warm(): failure paths ---------------------------------------------------


def test_warm_failure_reports_the_raw_tail_not_an_empty_string(tmp_path):
    spy = _Spy(outfile_text="nothing id-shaped here\n=== REASONA-AGENT DONE 0 ===\n")
    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert not outcome.ok
    assert outcome.raw_tail
    assert "nothing id-shaped here" in outcome.raw_tail
    assert outcome.tool == "codex"
    assert outcome.spec == "codex:m:high"


def test_warm_failure_on_truncated_output_reported_the_same_way(tmp_path):
    spy = _Spy(outfile_text='{"type": "thread.started", "thread_id": "cut off mid')
    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert not outcome.ok
    assert outcome.raw_tail
    assert outcome.reason


def test_warm_never_retries_on_any_failure_path(tmp_path):
    spy = _Spy(outfile_text="no id here")
    warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert len(spy.calls) == 1


def test_warm_timeout_reported_as_a_failure_naming_the_timeout(tmp_path, monkeypatch):
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    spy = _Spy(rc=124, outfile_text="\n[TIMED OUT after 60s]\n=== REASONA-AGENT DONE 124 ===\n", timed_out=True)
    waits: list[float] = []
    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy, wait_fn=lambda s: waits.append(s) and False,
    )
    assert not outcome.ok
    assert "timed out after 60s" in outcome.reason
    assert "3 attempts" in outcome.reason
    assert len(spy.calls) == 3
    assert waits == [10, 10]
    assert all(call["timeout"] == 60 for call in spy.calls)
    assert any("timed out after 60s" in msg for _, msg in reports)


class _TimesOutThen:
    """Fake `runner.run`: killed at the timeout `timeouts` times, then a
    codex warmup that yields its thread id."""

    def __init__(self, timeouts: int):
        self.timeouts = timeouts
        self.calls = 0

    def __call__(self, cmd, **kwargs):
        self.calls += 1
        if self.calls <= self.timeouts:
            Path(kwargs["outfile"]).write_text("[TIMED OUT after 60s]\n")
            return RunResult(rc=124, timed_out=True)
        Path(kwargs["outfile"]).write_text(_CODEX_OK)
        return RunResult(rc=0, timed_out=False)


def test_a_warmup_that_timed_out_is_tried_again_and_yields_its_session(tmp_path):
    """project-e plans 66-1 and 66-6: three codex warmups timed out at 60s, each
    blocked its unit, and each cleared when the run was started again."""
    run = _TimesOutThen(timeouts=2)
    waits: list[float] = []

    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=run, wait_fn=lambda s: waits.append(s) and False,
    )

    assert outcome.ok, outcome.reason
    assert outcome.session_id == "thread-abc123"
    assert run.calls == 3
    assert waits == [10, 10]


def test_a_stop_during_the_wait_ends_the_warmup_retries(tmp_path):
    run = _TimesOutThen(timeouts=1)

    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=run, wait_fn=lambda s: True,
    )

    assert not outcome.ok
    assert "timed out" in outcome.reason
    assert run.calls == 1


def test_a_warmup_that_succeeds_at_once_never_waits(tmp_path):
    run = _TimesOutThen(timeouts=0)
    waits: list[float] = []

    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=run, wait_fn=lambda s: waits.append(s) and False,
    )

    assert outcome.ok
    assert run.calls == 1
    assert waits == []


def test_warm_failure_never_retries_on_a_timeout(tmp_path):
    spy = _Spy(rc=124, outfile_text="\n=== REASONA-AGENT DONE 124 ===\n")
    warmup.warm(
        model=_model(adapter="cursor"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=spy,
    )
    assert len(spy.calls) == 1


def test_a_warmup_child_that_merely_exits_124_is_not_called_a_timeout(tmp_path):
    """Same rule as `dispatch.run_role()`: the runner reports the kill it
    performed, and 124 is also a code a child returns on its own."""
    def _exits_124(cmd, **kwargs):
        Path(kwargs["outfile"]).write_text("Error: not logged in\n")
        return RunResult(rc=124, timed_out=False)

    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path,
        log_path=tmp_path / "w.log", run_process_fn=_exits_124,
    )
    assert outcome.ok is False
    assert "timed out" not in outcome.reason
    assert "exited 124" in outcome.reason


def test_a_warmup_the_runner_killed_is_called_a_timeout(tmp_path):
    """The positive case."""
    def _killed(cmd, **kwargs):
        Path(kwargs["outfile"]).write_text("[TIMED OUT after 120s]\n")
        return RunResult(rc=124, timed_out=True)

    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path,
        log_path=tmp_path / "w.log", run_process_fn=_killed, wait_fn=lambda s: False,
    )
    assert outcome.ok is False
    assert "timed out" in outcome.reason


def test_a_warmup_log_quoting_the_kill_marker_is_not_a_timeout(tmp_path):
    """The same defect `dispatch.run_role()` carried: the log is the
    agent's own stream, and a tool whose output happens to contain the
    marker -- an error message quoting it, a doc the agent printed -- must
    not turn a plain failure into a reported kill."""
    def _quotes_it(cmd, **kwargs):
        Path(kwargs["outfile"]).write_text(
            "Error: the runner writes `[TIMED OUT after 120s]` on a kill\n"
        )
        return RunResult(rc=1, timed_out=False)

    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path,
        log_path=tmp_path / "w.log", run_process_fn=_quotes_it,
    )
    assert outcome.ok is False
    assert "timed out" not in outcome.reason
    assert "exited 1" in outcome.reason


# ---- waiting out an exhausted account ---------------------------------------


_CODEX_OK = "\n".join([
    json.dumps({"type": "thread.started", "thread_id": "thread-abc123"}),
    json.dumps({"type": "turn.completed"}),
    "=== REASONA-AGENT DONE 0 ===",
])


def _codex_error(text: str) -> str:
    return json.dumps({"type": "error", "message": text}) + "\n=== REASONA-AGENT DONE 1 ===\n"


class _Script:
    """Fake `runner.run` writing one scripted log per warmup, the last one
    repeating; a log carrying no thread id exits 1, as a failed warmup does."""

    def __init__(self, *logs: str):
        self.logs = list(logs)
        self.calls = 0

    def __call__(self, cmd, **kwargs):
        text = self.logs[min(self.calls, len(self.logs) - 1)]
        self.calls += 1
        Path(kwargs["outfile"]).write_text(text)
        return RunResult(rc=0 if "thread-" in text else 1, timed_out=False)


def _warm_waiting(tmp_path, script, *, limits=None, **kwargs):
    waits: list[float] = []
    outcome = warmup.warm(
        model=_model(adapter="codex"), workdir=tmp_path, log_path=tmp_path / "warmup.log",
        run_process_fn=script, limits=limits, wait_fn=lambda s: waits.append(s) and False, **kwargs,
    )
    return outcome, waits


def test_an_exhausted_warmup_is_waited_out_and_rerun(tmp_path):
    """project-e plan 63 PR 14 was blocked at its codex warmup; an exhausted
    account there ended the unit before any dispatch could wait."""
    script = _Script(_codex_error("You are out of credits"), _CODEX_OK)

    outcome, waits = _warm_waiting(tmp_path, script)

    assert script.calls == 2
    assert waits == [120]
    assert outcome.ok and outcome.session_id == "thread-abc123"


def test_a_warmup_at_capacity_is_waited_out_and_rerun(tmp_path):
    """project-e plan 63 PR 14: the recheck's codex warmup failed with the model
    at capacity."""
    script = _Script(_codex_error("Selected model is at capacity. Please try a different model."), _CODEX_OK)

    outcome, waits = _warm_waiting(tmp_path, script)

    assert script.calls == 2
    assert waits == [300]
    assert outcome.ok and outcome.session_id == "thread-abc123"


def test_a_warmup_still_at_capacity_after_half_an_hour_fails_saying_so(tmp_path):
    script = _Script(_codex_error("Selected model is at capacity. Please try a different model."))

    outcome, waits = _warm_waiting(tmp_path, script)

    assert script.calls == 7
    assert waits == [300] * 6
    assert not outcome.ok
    assert outcome.at_capacity


def test_a_warmup_told_to_return_on_capacity_does_not_wait(tmp_path):
    """The batch ahead of cycle 0 leaves the wait to the role's first
    dispatch, which warms again."""
    script = _Script(_codex_error("Selected model is at capacity. Please try a different model."), _CODEX_OK)

    outcome, waits = _warm_waiting(tmp_path, script, on_capacity=warmup.OnCapacity.RETURN)

    assert script.calls == 1
    assert waits == []
    assert not outcome.ok
    assert outcome.at_capacity


def test_a_warmup_told_to_return_on_capacity_still_waits_out_an_exhausted_account(tmp_path):
    script = _Script(_codex_error("You are out of credits"), _CODEX_OK)

    outcome, waits = _warm_waiting(tmp_path, script, on_capacity=warmup.OnCapacity.RETURN)

    assert script.calls == 2
    assert waits == [120]
    assert outcome.ok


def test_an_exhausted_warmup_fails_once_the_retries_run_out(tmp_path):
    script = _Script(_codex_error("You are out of credits"))

    outcome, waits = _warm_waiting(tmp_path, script, limits={"exhausted_retries": 2, "exhausted_retry_wait_s": 60})

    assert script.calls == 3
    assert waits == [60, 60]
    assert not outcome.ok
    assert not outcome.at_capacity


def test_a_warmup_failing_for_another_reason_is_not_waited_on(tmp_path):
    script = _Script(_codex_error("HTTP 401 Unauthorized"), _CODEX_OK)

    outcome, waits = _warm_waiting(tmp_path, script)

    assert script.calls == 1
    assert waits == []
    assert not outcome.ok
