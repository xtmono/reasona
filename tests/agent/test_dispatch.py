from pathlib import Path

import pytest

from reasona.agent import dispatch
from reasona.agent.env import filtered_env
from reasona.agent.runner import Mode
from reasona.model_config import ResolvedModel


def _model(*, adapter="claude", model="opus", effort="high", role="reviewer"):
    return ResolvedModel(role=role, model=model, adapter=adapter, effort=effort, source="flag")


class _Spy:
    """Fake `runner.run` -- records every call, returns a scripted rc, and
    writes `outfile` unless told not to (simulating the defensive "no
    output" branch)."""

    def __init__(self, rc=0, write_outfile=True, outfile_text="ok\n"):
        self.rc = rc
        self.write_outfile = write_outfile
        self.outfile_text = outfile_text
        self.calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append({"cmd": cmd, **kwargs})
        if self.write_outfile:
            Path(kwargs["outfile"]).write_text(self.outfile_text)
        return self.rc


# ---- role timeouts ----------------------------------------------------------


def test_dev_shaped_role_gets_the_long_timeout():
    assert dispatch.role_dispatch_timeout("backend") == dispatch.DEV_ROLE_DISPATCH_TIMEOUT_SECONDS


def test_review_shaped_role_gets_the_short_timeout():
    assert dispatch.role_dispatch_timeout("reviewer") == dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS
    assert dispatch.role_dispatch_timeout("compliance") == dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS


# ---- turn budget in argv -----------------------------------------------------


def test_turn_budget_is_reflected_in_argv_for_a_provider_that_supports_it(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="claude", effort="high"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    cmd = spy.calls[0]["cmd"]
    assert "--max-turns" in cmd
    assert cmd[cmd.index("--max-turns") + 1] == "100"  # budget.turn_budget("high")


# ---- prompt argv vs file -----------------------------------------------------


def test_short_prompt_goes_straight_into_argv(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="a short prompt", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    assert "a short prompt" in spy.calls[0]["cmd"]


def test_long_prompt_is_written_to_a_file_and_argv_carries_a_pointer(tmp_path):
    spy = _Spy()
    long_prompt = "x" * (dispatch.PROMPT_ARGV_THRESHOLD + 1)
    dispatch.run_role(
        role="reviewer", prompt=long_prompt, model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    cmd = spy.calls[0]["cmd"]
    assert long_prompt not in cmd
    prompt_file = tmp_path / "r-c0.prompt.txt"
    assert prompt_file.is_file()
    assert prompt_file.read_text() == long_prompt
    assert any(str(prompt_file) in arg for arg in cmd)


# ---- env filtering ------------------------------------------------------------


def test_run_role_passes_a_filtered_env_to_the_runner(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent-session")
    monkeypatch.setenv("PATH", "/usr/bin")
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    passed_env = spy.calls[0]["env"]
    assert "CLAUDE_CODE_SESSION_ID" not in passed_env
    assert passed_env.get("PATH") == "/usr/bin"


def test_filtered_env_strips_denylisted_vars_and_keeps_everything_else():
    base = {
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "CLAUDE_CODE_SESSION_ID": "s1",
        "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
        "DEV_RALF_DEV_MODEL": "claude:opus",
        "PLAN_RALF_REVIEW_MODEL": "codex:o1",
        "SOME_OTHER_VAR": "kept",
    }
    result = filtered_env(base)
    assert result == {"PATH": "/usr/bin", "HOME": "/home/x", "SOME_OTHER_VAR": "kept"}


# ---- exec_spec is respected ---------------------------------------------------


def test_run_role_passes_the_providers_exec_spec_to_the_runner(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="opencode"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    call = spy.calls[0]
    assert call["mode"] is Mode.PIPE
    assert call["merge_logs"] is True


# ---- output-file / exit-code handling -----------------------------------------


def test_missing_output_file_is_reported_as_an_error_not_a_silent_success(tmp_path):
    spy = _Spy(rc=0, write_outfile=False)
    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    assert not result.ok
    assert "no output" in result.stderr_tail


def test_nonzero_exit_still_returns_a_normal_result_with_the_log_tail(tmp_path):
    spy = _Spy(rc=1, outfile_text="something went wrong\n")
    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    assert result.returncode == 1
    assert not result.ok
    assert "something went wrong" in result.stderr_tail


def test_a_process_that_cannot_be_found_is_a_result_object_not_an_exception(tmp_path):
    # runner.run itself already reports a missing executable as rc=127
    # (PR 1) rather than raising -- this asserts dispatch.run_role does not
    # add an exception path of its own on top of that.
    spy = _Spy(rc=127, outfile_text="\n=== REASONA-AGENT DONE 127 ===\n")
    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    assert result.returncode == 127
    assert not result.ok


# ---- retry policy ---------------------------------------------------------------


def test_default_retry_count_is_zero():
    assert dispatch.DEFAULT_MAX_RETRIES == 0


def test_retry_never_changes_the_model_across_attempts(tmp_path):
    seen_models = []

    class _ModelSpy:
        def __call__(self, cmd, **kwargs):
            seen_models.append(cmd)
            Path(kwargs["outfile"]).write_text("fail\n")
            return 1

    spy = _ModelSpy()
    model = _model(model="opus", adapter="claude", effort="high")
    result = dispatch.run_role_with_retry(
        max_retries=2,
        role="reviewer", prompt="hi", model=model,
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
    )
    assert not result.ok
    assert len(seen_models) == 3  # initial attempt + 2 retries
    for cmd in seen_models:
        assert "opus" in cmd  # the same model string, every attempt


def test_retry_stops_as_soon_as_a_dispatch_succeeds(tmp_path):
    calls = {"n": 0}

    class _EventuallyOk:
        def __call__(self, cmd, **kwargs):
            calls["n"] += 1
            Path(kwargs["outfile"]).write_text("ok\n")
            return 0 if calls["n"] == 2 else 1

    result = dispatch.run_role_with_retry(
        max_retries=5,
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=_EventuallyOk(),
    )
    assert result.ok
    assert calls["n"] == 2
