import json
import os
from pathlib import Path

import pytest

from reasona import console, session_store
from reasona.agent import dispatch, exhaustion, warmup
from reasona.agent.env import filtered_env
from reasona.agent.providers import claude as claude_provider
from reasona.agent.providers import codex as codex_provider
from reasona.agent.providers import muse as muse_provider
from reasona.agent.providers.base import SessionExistence
from reasona.agent.runner import DONE_MARKER_PREFIX, Mode, RunResult
from reasona.model_config import ResolvedModel


def _model(*, adapter="claude", model="opus", effort="high", role="reviewer"):
    return ResolvedModel(role=role, model=model, adapter=adapter, effort=effort, source="flag")


class _Spy:
    """Fake `runner.run` -- records every call, returns a scripted rc, and
    writes `outfile` unless told not to (simulating the defensive "no
    output" branch)."""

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


# ---- role timeouts ----------------------------------------------------------


def test_dev_shaped_role_gets_the_long_timeout():
    assert dispatch.role_dispatch_timeout("backend") == dispatch.DEV_ROLE_DISPATCH_TIMEOUT_SECONDS


def test_review_shaped_role_gets_the_short_timeout():
    assert dispatch.role_dispatch_timeout("reviewer") == dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS
    assert dispatch.role_dispatch_timeout("compliance") == dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS


def test_limits_overrides_the_dev_shaped_timeout():
    """target-repo plan 52 PR 1: an atomic type-migration PR ran
    the dev role out its full hardcoded hour with the compile clean and
    every test green, purely for lack of time. `limits` (the same
    `config_file.resolve_dev_limits()` shape `cycle_gate.FixBudget.
    can_spend()` already takes) is what lets a project raise this without
    editing installed source."""
    assert dispatch.role_dispatch_timeout("backend", {"dev_dispatch_timeout_s": 7200}) == 7200


def test_limits_overrides_the_review_shaped_timeout():
    assert dispatch.role_dispatch_timeout("reviewer", {"review_dispatch_timeout_s": 3600}) == 3600


def test_limits_missing_the_relevant_key_falls_back_to_the_module_constant():
    assert dispatch.role_dispatch_timeout("backend", {"review_dispatch_timeout_s": 3600}) == (
        dispatch.DEV_ROLE_DISPATCH_TIMEOUT_SECONDS
    )


def test_no_limits_falls_back_to_the_module_constants():
    assert dispatch.role_dispatch_timeout("backend", None) == dispatch.DEV_ROLE_DISPATCH_TIMEOUT_SECONDS


def test_run_role_s_limits_reaches_the_actual_subprocess_timeout(tmp_path):
    """End to end, not just `role_dispatch_timeout()` in isolation: a
    caller-resolved `limits` dict must reach the actual `timeout=` the
    runner is invoked with, the value that kills the process."""
    spy = _Spy()
    dispatch.run_role(
        role="backend", prompt="hi", model=_model(adapter="claude", effort="high"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
        limits={"dev_dispatch_timeout_s": 9000},
    )
    assert spy.calls[0]["timeout"] == 9000


def test_run_role_reports_a_timeout_via_console_distinct_from_an_ordinary_failure(tmp_path, monkeypatch):
    """rc=124 read identically to any other nonzero exit before this --
    `error_detail`'s own `dispatch exit=124` requires knowing 124 is this
    module's own timeout convention, by hand, to mean anything at all.

    `runner.run()` reports the kill it performed (`RunResult.timed_out`);
    the log's own marker is punctuation for a human reading the file, and
    is never what this classification is taken from."""
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    spy = _Spy(rc=124, outfile_text="partial\n[TIMED OUT after 9000s]\n", timed_out=True)
    dispatch.run_role(
        role="backend", prompt="hi", model=_model(adapter="claude", effort="high"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
        limits={"dev_dispatch_timeout_s": 9000},
    )
    assert any(stage == "backend" and "timed out after 9000s" in msg for stage, msg in reports)


def test_run_role_does_not_report_a_timeout_for_an_ordinary_nonzero_exit(tmp_path, monkeypatch):
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    spy = _Spy(rc=1)
    dispatch.run_role(
        role="backend", prompt="hi", model=_model(adapter="claude", effort="high"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert not any("timed out" in msg for _, msg in reports)


# ---- no turn budget in argv --------------------------------------------------


def test_no_turn_budget_is_placed_in_argv_for_a_provider_that_once_carried_one(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="claude", effort="high"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    cmd = spy.calls[0]["cmd"]
    assert "--max-turns" not in cmd


@pytest.mark.parametrize("effort", ["xhigh", "auto"])
def test_an_effort_value_outside_the_old_five_key_table_still_carries_no_turn_cap(tmp_path, effort):
    """`omp --thinking` accepts values (`xhigh`, `auto`, ...) the deleted
    `budget.py` table did not recognize, so it used to silently hand such a
    dispatch a 50-turn cap instead of the deeper reasoning the operator
    asked for. With the turn budget gone entirely, `effort` reaches `omp`
    unmodified and no cap is placed on the dispatch at all."""
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="omp", effort=effort),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    cmd = spy.calls[0]["cmd"]
    assert "--max-turns" not in cmd
    assert "--thinking" in cmd
    assert cmd[cmd.index("--thinking") + 1] == effort


# ---- prompt argv vs file -----------------------------------------------------


def test_short_prompt_goes_straight_into_argv(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="a short prompt", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert "a short prompt" in spy.calls[0]["cmd"]


def test_short_prompt_is_still_logged_to_the_sibling_file_for_later_debugging(tmp_path):
    """Real incident: a short `--resume` follow-up prompt (well under
    `PROMPT_ARGV_THRESHOLD`) reached argv directly and left no trace on
    disk once its process exited -- `log_path` only ever captures the
    CLI's own stream events, never the command line it was invoked with.
    Debugging that dispatch after the fact could not recover what was
    actually asked. The sibling `.prompt.txt` is now written every time,
    independent of which branch decides what argv itself carries."""
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="a short prompt", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    prompt_file = tmp_path / "r-c0.prompt.txt"
    assert prompt_file.is_file()
    assert prompt_file.read_text() == "a short prompt"


def test_long_prompt_is_written_to_a_file_and_argv_carries_a_pointer(tmp_path):
    spy = _Spy()
    long_prompt = "x" * (dispatch.PROMPT_ARGV_THRESHOLD + 1)
    dispatch.run_role(
        role="reviewer", prompt=long_prompt, model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    cmd = spy.calls[0]["cmd"]
    assert long_prompt not in cmd
    prompt_file = tmp_path / "r-c0.prompt.txt"
    assert prompt_file.is_file()
    assert prompt_file.read_text() == long_prompt
    assert any(str(prompt_file) in arg for arg in cmd)


def test_a_long_prompt_still_goes_whole_into_argv_for_a_tool_that_reads_no_paths(tmp_path):
    """The offload replaces the prompt with a filename to open. `ocr`
    (`reads_paths = False`) has nothing to open it with, and a review
    prompt clears the threshold routinely -- offloading would hand ocr's
    `--background` a path instead of the assignment, the same dead end
    `--background-file` hit in `1b08b61`."""
    spy = _Spy()
    long_prompt = "x" * (dispatch.PROMPT_ARGV_THRESHOLD + 1)
    dispatch.run_role(
        role="ocr_reviewer", prompt=long_prompt, model=_model(adapter="ocr", model=""),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert long_prompt in spy.calls[0]["cmd"]


def test_a_short_prompt_also_goes_whole_into_argv_for_a_tool_that_reads_no_paths(tmp_path):
    """Same guarantee as above, at the other end of the length range --
    the pointer offload never fires for `ocr` regardless of prompt
    length, since the threshold check that would trigger it is gated on
    `reads_paths` before it ever runs."""
    spy = _Spy()
    short_prompt = "review this diff"
    prompt_path = tmp_path / "r-c0.prompt.txt"
    dispatch.run_role(
        role="ocr_reviewer", prompt=short_prompt, model=_model(adapter="ocr", model=""),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=prompt_path,
    )
    assert short_prompt in spy.calls[0]["cmd"]
    assert not any(str(prompt_path) in arg for arg in spy.calls[0]["cmd"])


def test_ocr_dispatch_writes_its_prompt_file_with_the_whole_prompt(tmp_path):
    """`ocr` cannot open a path the driver names, so it is given its
    prompt inline in argv -- but the sibling `.prompt.txt` is written for
    it too, unconditionally, the same as for every other provider. The
    file exists for a human reading the run afterwards; the pointer (never
    offered to `ocr`, see the tests above) exists for the agent -- the two
    are independent."""
    spy = _Spy()
    long_prompt = "x" * (dispatch.PROMPT_ARGV_THRESHOLD + 1)
    dispatch.run_role(
        role="ocr_reviewer", prompt=long_prompt, model=_model(adapter="ocr", model=""),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    prompt_file = tmp_path / "r-c0.prompt.txt"
    assert prompt_file.is_file()
    assert prompt_file.read_text() == long_prompt


# ---- env filtering ------------------------------------------------------------


def test_run_role_passes_a_filtered_env_to_the_runner(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent-session")
    monkeypatch.setenv("PATH", "/usr/bin")
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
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
        prompt_path=tmp_path / "r-c0.prompt.txt",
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
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert not result.ok
    assert "no output" in result.stderr_tail
    assert result.classification.kind == dispatch.DispatchKind.TRANSIENT
    assert result.classification.consecutive_empty == 1


@pytest.mark.parametrize("write_outfile", [True, False])
def test_run_role_records_the_wall_clock_start_of_the_dispatch(tmp_path, write_outfile):
    """`started_at` is taken before the child runs, on both return paths --
    a row written after a parallel batch ends cannot otherwise tell when
    this dispatch began."""
    import time

    class _ClockSpy(_Spy):
        def __call__(self, cmd, **kwargs):
            self.ran_at = time.time()
            time.sleep(0.01)
            return super().__call__(cmd, **kwargs)

    spy = _ClockSpy(write_outfile=write_outfile)
    before = time.time()
    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert before <= result.started_at <= spy.ran_at
    assert result.duration_seconds >= 0.01


def test_a_directly_built_dispatch_result_has_no_start_time():
    assert dispatch.DispatchResult(returncode=0, stderr_tail="").started_at is None


def test_nonzero_exit_still_returns_a_normal_result_with_the_log_tail(tmp_path):
    spy = _Spy(rc=1, outfile_text="something went wrong\n")
    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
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
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert result.returncode == 127
    assert not result.ok


# ---- retry policy ---------------------------------------------------------------


# ---- retry backoff ---------------------------------------------------------


# ---- dispatch classification ------------------------------------------------


_HEALTHY_LOG = (
    "Role report\n"
    "This dispatch completed its assignment and wrote its findings to the "
    "expected output file without incident, well past the empty-log floor.\n"
    f"\n{DONE_MARKER_PREFIX} 0 ===\n"
)

_MARKER_TEXTS = [
    "out_of_credits",
    "usage limit",
    "rate limit",
    "quota",
]


def test_classify_a_normal_dispatch_as_completed(tmp_path):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(_HEALTHY_LOG)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


@pytest.mark.parametrize("marker_text", _MARKER_TEXTS)
def test_classify_each_named_marker_as_model_unavailable_verbatim(tmp_path, marker_text):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(f"tool error: {marker_text} -- dispatch aborted\n{DONE_MARKER_PREFIX} 1 ===\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == marker_text


def test_classify_auth_401_and_403_as_model_unavailable(tmp_path):
    for code, log_name in (("401", "a.log"), ("403", "b.log")):
        log_path = tmp_path / log_name
        log_path.write_text(f"HTTP {code} from upstream\n{DONE_MARKER_PREFIX} 1 ===\n")
        classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
        assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
        assert classification.marker == f"HTTP {code}"


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 401 from upstream",
        "HTTP/1.1 401 from upstream",
        "status 401 returned",
        "status code 401 returned",
        "401 Unauthorized",
        "401 Forbidden",
    ],
)
def test_classify_401_with_real_http_auth_context_as_model_unavailable(tmp_path, message):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(f"{message}\n{DONE_MARKER_PREFIX} 1 ===\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker in message


@pytest.mark.parametrize(
    "harmless_line",
    [
        # claude/codex's own `usage` field, surfaced verbatim to a
        # plain-transcript provider's scan (or surviving JSON-provider
        # redaction, which drops role-authored TEXT, never numeric
        # metadata, except for `claude`, whose allowlist drops `usage`
        # too) -- a dispatch that happened to use exactly 401 output
        # tokens or 403 input tokens must never be misread as an auth
        # failure.
        '"usage":{"input_tokens":12,"output_tokens":401}',
        '"usage":{"input_tokens":403,"output_tokens":12}',
        # a grep/rg-style match line
        "dispatch.py:401: def run_role(",
        "dispatch.py:403: def classify_dispatch(",
        # a Python traceback frame
        '  File "dispatch.py", line 403, in run_role',
        # a diff hunk header
        "@@ -401,6 +403,8 @@ def run_role():",
    ],
)
def test_classify_a_bare_401_or_403_integer_is_not_model_unavailable(tmp_path, harmless_line):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(
        "Role report\n"
        "This dispatch completed its assignment without incident.\n"
        f"{harmless_line}\n"
        f"{DONE_MARKER_PREFIX} 0 ===\n"
    )
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_quota_inside_an_ordinary_word_is_not_model_unavailable(tmp_path):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(
        "Role report\n"
        "This dispatch completed its assignment without incident.\n"
        "A blockquotation of the relevant RFC section follows below.\n"
        f"{DONE_MARKER_PREFIX} 0 ===\n"
    )
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_a_first_essentially_empty_log_as_transient_with_count_one(tmp_path):
    # An essentially-empty log feeds the SAME per-role streak as a missing
    # log -- this is the path a real dispatch actually produces (`runner.run`
    # always creates `outfile`), so it is what makes the streak reachable in
    # practice rather than only via the defensive missing-file branch.
    tracker = dispatch.DispatchTracker()
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(f"\n{DONE_MARKER_PREFIX} 0 ===\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, tracker=tracker)
    assert classification.kind == dispatch.DispatchKind.TRANSIENT
    assert classification.consecutive_empty == 1


def test_classify_a_second_consecutive_essentially_empty_log_as_model_unavailable_with_count_two(tmp_path):
    tracker = dispatch.DispatchTracker()
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(f"\n{DONE_MARKER_PREFIX} 0 ===\n")
    dispatch.classify_dispatch(role="reviewer", log_path=log_path, tracker=tracker)
    second = dispatch.classify_dispatch(role="reviewer", log_path=log_path, tracker=tracker)
    assert second.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert second.consecutive_empty == 2


def test_classify_a_first_empty_dispatch_as_transient_with_count_one(tmp_path):
    tracker = dispatch.DispatchTracker()
    classification = dispatch.classify_dispatch(
        role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker,
    )
    assert classification.kind == dispatch.DispatchKind.TRANSIENT
    assert classification.consecutive_empty == 1


def test_classify_a_second_consecutive_empty_dispatch_as_model_unavailable_with_count_two(tmp_path):
    tracker = dispatch.DispatchTracker()
    dispatch.classify_dispatch(role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker)
    second = dispatch.classify_dispatch(role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker)
    assert second.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert second.consecutive_empty == 2


def test_classify_counter_is_keyed_per_role(tmp_path):
    tracker = dispatch.DispatchTracker()
    dispatch.classify_dispatch(role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker)
    other_role = dispatch.classify_dispatch(role="dev", log_path=tmp_path / "missing.log", tracker=tracker)
    assert other_role.kind == dispatch.DispatchKind.TRANSIENT
    assert other_role.consecutive_empty == 1


def test_classify_different_tracker_keys_under_the_same_role_do_not_share_a_streak(tmp_path):
    # `pr_cycle.py`'s multi-reviewer FULL route dispatches several
    # concurrently-configured reviewers all under `role="reviewer"` but a
    # distinct `label` each (`"reviewer"`, `"reviewer_2"`, ...) -- the
    # SAME shape its own ledger keys by (`file_key = label or role`,
    # `pr_cycle.py:205`). Without `tracker_key`, an empty dispatch from
    # one reviewer's model plus an empty dispatch from a wholly different
    # one would together trip the 2nd-consecutive-empty trigger even
    # though neither model individually failed twice.
    tracker = dispatch.DispatchTracker()
    first = dispatch.classify_dispatch(
        role="reviewer", tracker_key="reviewer", log_path=tmp_path / "missing.log", tracker=tracker,
    )
    second = dispatch.classify_dispatch(
        role="reviewer", tracker_key="reviewer_2", log_path=tmp_path / "missing.log", tracker=tracker,
    )
    assert first.kind == dispatch.DispatchKind.TRANSIENT
    assert first.consecutive_empty == 1
    assert second.kind == dispatch.DispatchKind.TRANSIENT
    assert second.consecutive_empty == 1

    # A SECOND empty dispatch under the SAME `tracker_key` -- not the same
    # bare `role` -- is what actually reaches MODEL_UNAVAILABLE.
    third = dispatch.classify_dispatch(
        role="reviewer", tracker_key="reviewer", log_path=tmp_path / "missing.log", tracker=tracker,
    )
    assert third.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert third.consecutive_empty == 2


def test_run_role_tracker_key_defaults_to_the_bare_role(tmp_path):
    # Omitting `tracker_key` (today's only call shape -- this PR wires up
    # no long-lived tracker of its own) keeps recording under the bare
    # `role`, exactly as before this fix.
    tracker = dispatch.DispatchTracker()

    class _AlwaysEmpty:
        def __call__(self, cmd, **kwargs):
            Path(kwargs["outfile"]).write_text(f"\n{DONE_MARKER_PREFIX} 1 ===\n")
            return RunResult(rc=1, timed_out=False)

    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=_AlwaysEmpty(), tracker=tracker,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    second = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c1.log", run_process_fn=_AlwaysEmpty(), tracker=tracker,
        prompt_path=tmp_path / "r-c1.prompt.txt",
    )
    assert second.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert second.classification.consecutive_empty == 2


def test_classify_a_role_that_answers_resets_its_own_count(tmp_path):
    tracker = dispatch.DispatchTracker()
    dispatch.classify_dispatch(role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker)

    healthy = tmp_path / "healthy.log"
    healthy.write_text(_HEALTHY_LOG)
    answered = dispatch.classify_dispatch(role="reviewer", log_path=healthy, tracker=tracker)
    assert answered.kind == dispatch.DispatchKind.COMPLETED
    assert answered.consecutive_empty == 0

    again = dispatch.classify_dispatch(role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker)
    assert again.kind == dispatch.DispatchKind.TRANSIENT
    assert again.consecutive_empty == 1


def test_classify_marker_match_preserves_the_logs_own_casing(tmp_path):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(f"RATE LIMIT exceeded, aborting\n{DONE_MARKER_PREFIX} 1 ===\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "RATE LIMIT"


def test_marker_match_does_not_touch_the_empty_streak_counter(tmp_path):
    # A marker match (worker.md's credit/quota/auth row) and the
    # empty-dispatch streak (worker.md's 2nd-consecutive-empty row) are
    # different triggers -- a log with real content plus a marker word is
    # not "empty" for the streak's purposes, so it must neither advance
    # nor reset that counter. The streak here still reaches 2 across
    # dispatches 1 and 3, proving dispatch 2 (a marker match) left it
    # untouched rather than resetting it back to 0.
    tracker = dispatch.DispatchTracker()
    missing = tmp_path / "missing.log"
    dispatch.classify_dispatch(role="reviewer", log_path=missing, tracker=tracker)

    marker_log = tmp_path / "marker.log"
    marker_log.write_text(f"tool error: quota exceeded, aborting the dispatch entirely\n{DONE_MARKER_PREFIX} 1 ===\n")
    marker_classification = dispatch.classify_dispatch(role="reviewer", log_path=marker_log, tracker=tracker)
    assert marker_classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert marker_classification.marker == "quota"
    assert marker_classification.consecutive_empty == 0

    third = dispatch.classify_dispatch(role="reviewer", log_path=missing, tracker=tracker)
    assert third.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert third.consecutive_empty == 2


# A reviewer's OWN finding text legitimately says "the endpoint enforces no
# rate limit". Inside claude's `--output-format stream-json` that text
# reaches the SAME raw log this module scans (not a separate artifact file
# this module never opens), and it reaches it through THREE different event
# shapes -- each covered by its own test below, because the fix that only
# handled the first one regressed twice on the other two.
_REPORT_TEXT = (
    "MUST_FIX:\n"
    "- [MEDIUM] api/routes.py:12 rate_limit_missing\n"
    "  || contract: the endpoint enforces no rate limit\n"
    "  || scenario: a client can call it without bound\n"
    "  || fix: add a rate limit middleware\n\n"
    "VERDICT: FAIL\n"
)


def _write_stream(log_path, events, rc=0):
    log_path.write_text(
        "\n".join(json.dumps(e) for e in events) + f"\n{DONE_MARKER_PREFIX} {rc} ===\n"
    )
    return log_path


def test_classify_excludes_a_report_echoed_as_both_assistant_text_and_result(tmp_path):
    # Shape 1: claude writes the final answer TWICE -- once as the
    # `assistant` text block that produced it, once again in the terminal
    # `result` event. Removing a single positional occurrence leaves the
    # other one in the scan's view.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": _REPORT_TEXT}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": _REPORT_TEXT},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_excludes_a_report_written_through_a_write_tool_call(tmp_path):
    # Shape 2: the findings prose goes out as a `Write` tool call's
    # `input.content`, and the final answer is only a short summary --
    # so `extract_result()` never sees the report text at all.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "toolu_1", "name": "Write",
            "input": {"file_path": "/tmp/review.md", "content": _REPORT_TEXT},
        }]}},
        {"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": "toolu_1", "content": "File created successfully.",
        }]}},
        {"type": "result", "subtype": "success", "result": "Wrote the review to /tmp/review.md."},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_excludes_source_code_a_role_read_through_a_tool_result(tmp_path):
    # Shape 3: the marker word is in neither the role's answer nor its
    # tool call, but in a file the role READ -- ordinary source code that
    # happens to say `quota`, returned as a `tool_result` block. Nothing
    # about it is a dispatch-level failure.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "toolu_2", "name": "Read",
            "input": {"file_path": "billing/limits.py"},
        }]}},
        {"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": "toolu_2",
            "content": "if usage > project.quota:\n    raise Denied('over budget')",
        }]}},
        {"type": "result", "subtype": "success", "result": "Read billing/limits.py; no findings."},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_still_catches_a_marker_in_a_system_event(tmp_path):
    # The three exclusions above must not swallow a REAL tool-level
    # marker that appears in an event the role did not author.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "system", "subtype": "error", "error": "usage limit reached for this account"},
        {"type": "result", "subtype": "success", "result": "Reviewed the diff, no findings."},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "usage limit"


def test_classify_still_catches_a_marker_in_a_failed_result_event(tmp_path):
    # An aborted run reports its own reason in the SAME `result` field a
    # successful run echoes the answer in -- `is_error` is what separates
    # the two, so the exclusion must be conditional on it.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "system", "subtype": "init"},
        {"type": "result", "subtype": "error_during_execution", "is_error": True,
         "result": "Claude AI usage limit reached|1735689600"},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "usage limit"


def test_classify_an_allowed_dispatch_as_completed_despite_overage_disabled(tmp_path):
    # An org with paid overage disabled carries `overageStatus: "rejected"`
    # on EVERY `rate_limit_event` (routine per-session telemetry, not a
    # failure report), including one whose own `status` reads "allowed"
    # and whose dispatch went on to write a complete review. Only `status`
    # is read, so the overage fields decide nothing.
    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "system", "subtype": "init"},
        {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour",
            "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled",
            "isUsingOverage": False,
        }},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": _REPORT_TEXT}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": _REPORT_TEXT},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_an_allowed_warning_dispatch_as_completed(tmp_path):
    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.93,
        }},
        {"type": "result", "subtype": "success", "is_error": False, "result": _REPORT_TEXT},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


@pytest.mark.parametrize(
    "overage",
    [{"overageStatus": "rejected"}, {"overageStatus": "allowed"}, {}],
    ids=["overage-rejected", "overage-allowed", "no-overage-field"],
)
def test_classify_still_catches_a_rejected_rate_limit_event(tmp_path, overage):
    # The verdict is `rate_limit_info.status` alone: whatever the account's
    # overage setting says, including nothing at all, a `rejected` status is
    # a genuine block.
    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", **overage}},
        {"type": "result", "subtype": "success", "result": "never reached"},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "rate_limit_info.status=rejected"


def test_classify_a_rejected_event_after_allowed_ones_as_model_unavailable(tmp_path):
    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning"}},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
        {"type": "result", "subtype": "success", "result": "never reached"},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "rate_limit_info.status=rejected"


def test_classify_a_structured_answer_neither_advances_nor_resets_the_empty_streak(tmp_path):
    tracker = dispatch.DispatchTracker()
    dispatch.classify_dispatch(role="reviewer", log_path=tmp_path / "missing.log", tracker=tracker)
    assert tracker.consecutive_empty == {"reviewer": 1}

    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
        {"type": "result", "subtype": "success", "result": "never reached"},
    ], rc=1)
    blocked = dispatch.classify_dispatch(
        role="reviewer", log_path=log_path, adapter="claude", tracker=tracker,
    )
    assert blocked.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert blocked.consecutive_empty == 0
    assert tracker.consecutive_empty == {"reviewer": 1}


def test_classify_a_lost_conversation_without_a_rejected_event_is_not_model_unavailable(tmp_path):
    # `09-session-liveness` handles this failure; classifying it as an
    # unavailable model would turn every lost conversation into a hard abort.
    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "system", "subtype": "init", "session_id": "s1"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
        {"type": "result", "subtype": "error_during_execution", "is_error": True,
         "errors": ["No conversation found with session ID: 6f1c0d5e-0000-4000-8000-000000000000"]},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind != dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker is None


def test_classify_an_overloaded_failed_result_is_not_model_unavailable(tmp_path):
    # `is_error` is also true for a transient overload, which is not an
    # exhausted account.
    log_path = _write_stream(tmp_path / "r-c1.log", [
        {"type": "system", "subtype": "init"},
        {"type": "result", "subtype": "error_during_execution", "is_error": True,
         "result": "API Error: 529 Overloaded"},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind != dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker is None


#: An event of each type, whose only marker text sits under a key the
#: allowlist does not name -- an unseen field must default to not scanned.
@pytest.mark.parametrize("event", [
    {"type": "system", "subtype": "init", "some_future_field": "rate limit"},
    {"type": "assistant", "message": {"content": []}, "some_future_field": "rate limit"},
    {"type": "user", "some_future_field": "rate limit"},
    {"type": "result", "subtype": "success", "is_error": False, "some_future_field": "rate limit"},
    {"type": "result", "subtype": "success", "is_error": False, "result": "rate limit"},
    {"type": "rate_limit_event", "some_future_field": "rate limit"},
    {"type": "stream_event", "event": {"delta": "rate limit"}, "some_future_field": "rate limit"},
], ids=lambda e: "-".join(str(k) for k in e if k != "type") or e["type"])
def test_classify_a_marker_under_an_unnamed_key_as_completed(tmp_path, event):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "system", "subtype": "init"},
        event,
        {"type": "result", "subtype": "success", "is_error": False, "result": "VERDICT: PASS"},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_a_marker_in_an_unnamed_event_types_error_as_model_unavailable(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "stream_event", "error": "usage limit reached for this account"},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "usage limit"


#: The two strings this plan retires from `_MARKER_PATTERNS`, each as the
#: (key, value) pair a `claude` event would nest and the text a plain
#: transcript would quote.
_RETIRED_MARKERS = [
    pytest.param({"overageStatus": "rejected"}, '"overageStatus":"rejected"', id="overageStatus"),
    pytest.param(
        {"overageDisabledReason": "org_level_disabled"}, "overageDisabledReason", id="overageDisabledReason",
    ),
]


@pytest.mark.parametrize(("nested", "text"), _RETIRED_MARKERS)
def test_classify_a_plain_transcript_quoting_a_retired_marker_as_completed(tmp_path, nested, text):
    log_path = tmp_path / "agy-c0.log"
    log_path.write_text(f"{_HEALTHY_LOG}note: the account config reads {text}\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="agy")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


@pytest.mark.parametrize(("nested", "text"), _RETIRED_MARKERS)
def test_classify_a_claude_system_error_holding_a_retired_marker_as_completed(tmp_path, nested, text):
    # The shape this plan gives up deliberately: the retired strings nested
    # in a `system` event's `error`, which the scan still reads but no
    # longer matches. The allowed-event test above cannot stand in for it,
    # because the whole `rate_limit_event` is dropped before the scan.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "system", "subtype": "error", "error": {**nested, "code": "billing_blocked"}},
        {"type": "result", "subtype": "success", "is_error": False, "result": _REPORT_TEXT},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_a_clean_edit_dispatch_as_completed_despite_a_fixture_marker(tmp_path):
    # The exact incident this closes: a dev role's `Edit` on this
    # project's own `tests/plan/test_orchestrate.py` -- which already
    # quotes `marker="out_of_credits"` as an unrelated test fixture --
    # carried that file's full prior content in `tool_use_result.
    # originalFile`. The dispatch itself finished with a clean RESULT:
    # PASS, but the marker scan saw the fixture literal anyway and
    # classified it MODEL_UNAVAILABLE.
    log_path = _write_stream(tmp_path / "backend-c1.log", [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "t1", "name": "Edit",
            "input": {"file_path": "tests/plan/test_orchestrate.py"},
        }]}},
        {"type": "user",
         "message": {"content": [{"tool_use_id": "t1", "type": "tool_result", "content": "File updated."}]},
         "tool_use_result": {
             "filePath": "tests/plan/test_orchestrate.py",
             "originalFile": 'def test_x():\n    marker="out_of_credits"\n',
         }},
        {"type": "result", "subtype": "success", "is_error": False, "result": _REPORT_TEXT},
    ])
    classification = dispatch.classify_dispatch(role="backend", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_still_catches_a_marker_in_non_json_output(tmp_path):
    # A tool that dies before emitting well-formed events writes plain
    # text to the same log. An unparseable line is kept in the scan
    # target precisely so this case stays visible.
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(
        json.dumps({"type": "system", "subtype": "init"})
        + "\nfatal: request failed with HTTP 403 (authentication rejected)\n"
        + f"{DONE_MARKER_PREFIX} 1 ===\n"
    )
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "HTTP 403"


@pytest.mark.parametrize("adapter", ["agy", "cursor", "ocr", "omp", "opencode"])
def test_classify_scans_the_whole_log_of_a_plain_transcript_provider(tmp_path, adapter):
    # These providers write a plain transcript, so their ENTIRE log is
    # diagnostic surface and nothing is excluded from the scan. The
    # earlier fix derived the exclusion by subtracting `extract_result()`,
    # which for these providers returns essentially the whole log --
    # emptying the scan target and disabling marker detection outright.
    log_path = tmp_path / f"{adapter}-c0.log"
    log_path.write_text(
        f"{adapter}: starting session\n"
        "ERROR: out_of_credits -- your account balance is exhausted, aborting\n"
        f"{DONE_MARKER_PREFIX} 1 ===\n"
    )
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter=adapter)
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "out_of_credits"


def test_classify_excludes_a_codex_agent_message_but_keeps_an_error_item(tmp_path):
    log_path = _write_stream(tmp_path / "own.log", [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": _REPORT_TEXT}},
        {"type": "turn.completed"},
    ])
    own = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert own.kind == dispatch.DispatchKind.COMPLETED

    error_log = _write_stream(tmp_path / "err.log", [
        {"type": "item.completed", "item": {"type": "error", "message": "rate limit exceeded"}},
    ], rc=1)
    tool_error = dispatch.classify_dispatch(role="reviewer", log_path=error_log, adapter="codex")
    assert tool_error.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert tool_error.marker == "rate limit"


@pytest.mark.parametrize("item_type", [
    "agent_message", "command_execution", "file_change", "mcp_tool_call", "todo_list", "web_search",
    "collab_tool_call",
])
def test_classify_a_codex_item_carrying_marker_words_is_completed(tmp_path, item_type):
    # Every item type but `error` is dropped whole, `error` and `text` keys
    # included: a tool's error returned to the role sits inside an item too.
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "thread.started", "thread_id": "rate limit"},
        {"type": "item.completed", "item": {
            "type": item_type, "text": "rate limit", "command": "grep quota", "query": "usage limit",
            "error": {"message": "quota exceeded"}, "items": [{"text": "out_of_credits"}],
        }},
        {"type": "turn.completed", "usage": {"input_tokens": 401}},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.COMPLETED


def test_classify_a_codex_error_event_keeps_its_message_and_drops_its_other_keys(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "error", "message": "Under-development features enabled", "detail": "rate limit"},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.COMPLETED

    failed_log = _write_stream(tmp_path / "failed-c0.log", [
        {"type": "turn.failed", "error": {"message": "usage limit reached", "detail": "Under-development features enabled"}},
    ], rc=1)
    failed = dispatch.classify_dispatch(role="reviewer", log_path=failed_log, adapter="codex")
    assert failed.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert failed.marker == "usage limit"


#: project-d plan 06 pr-18 (2026-10-06): the websocket was refused, codex
#: fell back to HTTPS, and the turn completed.
_WS_403 = "unexpected status 403 Forbidden: Unknown error, url: wss://chatgpt.com/backend-api/codex/responses"
_RECOVERED_403 = [
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {"type": "error", "message": f"Reconnecting... 5/5 ({_WS_403})"},
    {"type": "item.completed", "item": {"type": "error", "message": f"Falling back from WebSockets to HTTPS transport. {_WS_403}"}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "VERDICT: PASS"}},
]


def test_classify_a_codex_error_its_turn_recovered_from_as_completed(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [*_RECOVERED_403, {"type": "turn.completed"}])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


#: project-e plan 66 pr-18 (2026-10-13): codex failed the turn before its first
#: message, and the unit was blocked.
_AT_CAPACITY = "Selected model is at capacity. Please try a different model."
_CAPACITY_FAILURE = [
    {"type": "error", "message": _AT_CAPACITY},
    {"type": "turn.failed", "error": {"message": _AT_CAPACITY}},
]
_PROGRESS_MESSAGE = {"type": "item.completed", "item": {"type": "agent_message", "text": "I will compare the remaining references."}}


@pytest.mark.parametrize("before_failure", [
    pytest.param([], id="at-turn-start"),
    pytest.param([_PROGRESS_MESSAGE], id="mid-turn"),
])
def test_classify_a_codex_turn_failed_at_capacity_as_at_capacity(tmp_path, before_failure):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "turn.started"},
        *before_failure,
        *_CAPACITY_FAILURE,
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == f"message={_AT_CAPACITY}"
    assert classification.at_capacity
    assert not classification.exhausted


#: project-e plan 53 pr-7 (2026-09-03): the API was overloaded past the CLI's own
#: ten retries, and the error text was read as the reviewer's answer.
_OVERLOADED_RESULT = {
    "type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
    "api_error_status": 529,
    "result": "API Error: 529 Overloaded. This is a server-side issue, usually temporary.",
}


def test_classify_a_claude_overloaded_result_as_at_capacity(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "system", "subtype": "api_retry", "attempt": 10, "error_status": 529, "error": "overloaded"},
        _OVERLOADED_RESULT,
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "api_error_status=529"
    assert classification.at_capacity
    assert not classification.exhausted


def test_classify_a_claude_role_quoting_the_overloaded_error_as_completed(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "result", "subtype": "success", "is_error": False,
         "result": f"MUST_FIX:\n- the client retries `{_OVERLOADED_RESULT['result']}` forever"},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert not classification.at_capacity


#: project-d plan 01 pr-19 (2026-09-23): the token had been revoked, and
#: `HTTP 401` is not how the CLI words it.
_REVOKED_RESULT = {
    "type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
    "api_error_status": 401,
    "result": "Failed to authenticate. API Error: 401 OAuth access token has been revoked.",
}


def test_classify_a_claude_rejected_credential_as_model_unavailable(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [_REVOKED_RESULT], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "api_error_status=401"
    assert not classification.exhausted
    assert not classification.at_capacity


def test_a_rejected_credential_is_never_waited_on(tmp_path):
    script = _Script("\n".join([json.dumps(_REVOKED_RESULT), f"{DONE_MARKER_PREFIX} 1 ==="]) + "\n", _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 1
    assert waits == []
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE


def test_an_exhausted_account_is_not_at_capacity(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
    ], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="claude")
    assert classification.exhausted
    assert not classification.at_capacity


def test_classify_a_codex_role_quoting_the_capacity_message_as_completed(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": f"MUST_FIX:\n- the retry swallows `{_AT_CAPACITY}`"}},
        {"type": "turn.completed"},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


@pytest.mark.parametrize("ending", [
    pytest.param([{"type": "turn.failed", "error": {"message": "stream disconnected"}}], id="turn-failed"),
    pytest.param([], id="no-turn-end"),
    pytest.param([{"type": "turn.completed"}, {"type": "turn.started"}, _RECOVERED_403[2]], id="next-turn-open"),
])
def test_classify_a_codex_error_no_completed_turn_followed_as_model_unavailable(tmp_path, ending):
    log_path = _write_stream(tmp_path / "r-c0.log", [*_RECOVERED_403, *ending], rc=1)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "status 403"


_CREDITS_TEXT = "Your workspace is out of credits. Add credits to continue."


def test_classify_a_codex_credits_report_its_turn_recovered_from_as_completed(tmp_path):
    log_path = _write_stream(tmp_path / "r-c0.log", [
        {"type": "turn.started"},
        {"type": "error", "message": _CREDITS_TEXT},
        {"type": "turn.completed"},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.COMPLETED


def _codex_credit_log(tmp_path, event):
    return _write_stream(tmp_path / "codex-c0.log", [
        {"type": "thread.started", "thread_id": "t1"},
        event,
    ], rc=1)


@pytest.mark.parametrize(("event", "field"), [
    pytest.param({"type": "error", "message": _CREDITS_TEXT}, "message", id="error"),
    pytest.param({"type": "turn.failed", "error": {"message": _CREDITS_TEXT}}, "error.message", id="turn.failed"),
    *[
        pytest.param(
            {"type": event_type, "item": {"type": "error", "message": _CREDITS_TEXT}},
            "item.message",
            id=f"{event_type}/error",
        )
        for event_type in codex_provider._ITEM_EVENTS
    ],
])
def test_classify_a_codex_out_of_credits_report_as_model_unavailable(tmp_path, event, field):
    classification = dispatch.classify_dispatch(
        role="reviewer", log_path=_codex_credit_log(tmp_path, event), adapter="codex",
    )
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == f"{field}={_CREDITS_TEXT}"


@pytest.mark.parametrize("event", [
    pytest.param({"type": "item.retried", "item": {"type": "error", "message": _CREDITS_TEXT}}, id="unnamed-event"),
    pytest.param({"type": "item.completed", "item": {"type": "agent_message", "text": _CREDITS_TEXT}}, id="agent_message"),
    pytest.param({"type": "error", "message": "no credits left, see the credits page"}, id="credits-alone"),
    pytest.param({"type": "error", "message": 401}, id="not-a-string"),
])
def test_classify_a_codex_log_without_the_cli_own_credits_report_as_completed(tmp_path, event):
    log_path = _codex_credit_log(tmp_path, event)
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="codex")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


@pytest.mark.parametrize("adapter", ["agy", "cursor", "ocr", "omp", "opencode"])
def test_classify_a_plain_transcript_quoting_out_of_credits_as_completed(tmp_path, adapter):
    log_path = tmp_path / f"{adapter}-c0.log"
    log_path.write_text(f"{_HEALTHY_LOG}note: the user's account was out of credits last week\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter=adapter)
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


@pytest.mark.parametrize("adapter", ["agy", "cursor", "ocr", "omp", "opencode"])
def test_classify_a_plain_transcript_quoting_the_capacity_report_as_completed(tmp_path, adapter):
    log_path = tmp_path / f"{adapter}-c0.log"
    log_path.write_text(f"{_HEALTHY_LOG}note: the retry swallows `{_AT_CAPACITY}`\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter=adapter)
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_classify_a_muse_log_quoting_out_of_credits_as_completed(tmp_path):
    log_path = _write_stream(tmp_path / "muse-c0.log", [
        {"type": "message", "text": f"The reviewer quoted a log line: {_CREDITS_TEXT}"},
        {"type": "error", "message": _CREDITS_TEXT},
    ])
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter="muse")
    assert classification.kind == dispatch.DispatchKind.COMPLETED
    assert classification.marker is None


def test_out_of_credits_is_not_a_shared_marker():
    assert not any(pattern.search("out of credits") for pattern in dispatch._MARKER_PATTERNS)


def test_classify_with_an_unknown_adapter_falls_back_to_the_whole_log(tmp_path):
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(f"tool error: out_of_credits, aborting\n{DONE_MARKER_PREFIX} 1 ===\n")
    classification = dispatch.classify_dispatch(
        role="reviewer", log_path=log_path, adapter="not-a-real-tool",
    )
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "out_of_credits"


def test_classify_with_no_adapter_given_scans_the_whole_log(tmp_path):
    # `adapter=None` (the default) means "no provider context" -- the scan
    # target is the untouched log, matching `run_role()`'s own behaviour
    # before this fix for any caller that predates passing `adapter`.
    log_path = tmp_path / "r-c0.log"
    log_path.write_text(json.dumps({"type": "result", "result": "quota"}) + f"\n{DONE_MARKER_PREFIX} 0 ===\n")
    classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path)
    assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert classification.marker == "quota"


def test_run_role_attaches_classification_and_nonzero_exit_with_content_is_still_completed(tmp_path):
    spy = _Spy(rc=1, outfile_text=_HEALTHY_LOG)
    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert not result.ok
    assert result.classification.kind == dispatch.DispatchKind.COMPLETED


# ---- session id/new_session threaded into run_role (PR 4) --------------------


def test_run_role_with_no_session_id_emits_no_session_flag(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="codex"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    cmd = spy.calls[0]["cmd"]
    assert "resume" not in cmd


def test_run_role_forwards_a_continuing_session_id_to_the_provider(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="codex"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
        session_id="sess-abc", new_session=False,
    )
    cmd = spy.calls[0]["cmd"]
    assert "resume" in cmd
    assert "sess-abc" in cmd


def test_run_role_claude_new_session_emits_session_id_flag_not_resume(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="claude"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
        session_id="claude-sess-1", new_session=True,
    )
    cmd = spy.calls[0]["cmd"]
    assert "--session-id" in cmd
    assert "claude-sess-1" in cmd
    assert "--resume" not in cmd


def test_run_role_claude_continuing_emits_resume_flag_not_session_id(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="claude"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
        session_id="claude-sess-1", new_session=False,
    )
    cmd = spy.calls[0]["cmd"]
    assert "--resume" in cmd
    assert "claude-sess-1" in cmd
    assert "--session-id" not in cmd


@pytest.mark.parametrize("new_session", [True, False])
def test_run_role_never_emits_both_claude_session_flags_together(tmp_path, new_session):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="claude"),
        workdir=tmp_path, log_path=tmp_path / f"r-{new_session}.log", run_process_fn=spy,
        prompt_path=tmp_path / f"r-{new_session}.prompt.txt",
        session_id="claude-sess-1", new_session=new_session,
    )
    cmd = spy.calls[0]["cmd"]
    assert not ("--session-id" in cmd and "--resume" in cmd)


def test_run_role_still_forwards_model_effort_and_timeout_unchanged_alongside_session_args(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(adapter="omp", model="m1", effort="xhigh"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
        session_id="sess-x", new_session=False,
    )
    cmd = spy.calls[0]["cmd"]
    assert "m1" in cmd
    assert "xhigh" in cmd
    assert spy.calls[0]["timeout"] == dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS


# ---- ocr's --background: the same review prompt every other reviewer gets --
#
# ocr has no worktree access and no session to steer turn by turn, so a
# pointer at some doc for it to go read is inert -- it can only act on argv
# content directly. `-b/--background` ("optional requirement/business
# context for the review") is the one place that content can go, so
# `OcrProvider.build_command()` forwards the SAME `prompt` string every
# session-based reviewer role already receives, verbatim.


def test_run_role_passes_the_review_prompt_as_ocrs_background_text(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="Review this diff for correctness.", model=_model(adapter="ocr"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    cmd = spy.calls[0]["cmd"]
    assert "--background" in cmd
    assert "Review this diff for correctness." in cmd
    assert "--background-file" not in cmd


def test_run_role_omits_ocrs_background_flag_when_prompt_is_empty(tmp_path):
    spy = _Spy()
    dispatch.run_role(
        role="reviewer", prompt="", model=_model(adapter="ocr"),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    cmd = spy.calls[0]["cmd"]
    assert "--background" not in cmd


# ---- resolve_session(): one place decides warm-or-reuse (PR 4) ---------------


def _warm_stub(outcomes):
    """A `warm_fn` stub: pops the next scripted `WarmupOutcome` off
    `outcomes` and records every call it was given, so a test can assert
    both the result and whether a warmup happened at all."""
    calls = []

    def _warm(*, model, workdir, log_path):
        calls.append({"model": model, "workdir": workdir, "log_path": log_path})
        return outcomes.pop(0)

    _warm.calls = calls
    return _warm


def _outcome(*, session_id="sess-1", tool="codex", model="opus", effort="high", ok=True, **kwargs):
    """`spec` mirrors `_model()`'s own defaults (`model="opus"`,
    `effort="high"`) so a scripted outcome's stored spec matches what
    `resolve_session()` computes from the `_model(adapter=tool)` a test
    dispatches with, unless a test overrides `model`/`effort` to exercise
    the mismatch path on purpose."""
    return warmup.WarmupOutcome(ok=ok, tool=tool, spec=f"{tool}:{model}:{effort}", session_id=session_id, **kwargs)


def test_resolve_session_warms_once_and_stores_the_id(tmp_path):
    warm = _warm_stub([_outcome(session_id="sess-1")])
    result = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    assert isinstance(result, dispatch.SessionResolution)
    assert result.session_id == "sess-1"
    assert result.new_session is False
    assert len(warm.calls) == 1
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert stored["session_id"] == "sess-1"
    assert stored["tool"] == "codex"
    # The warmup route cannot recover the creating cwd, so it never writes one.
    assert "created_in" not in stored


def test_resolve_session_reuses_a_stored_id_with_no_warmup(tmp_path):
    warm = _warm_stub([_outcome(session_id="sess-1")])
    first = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    assert second.session_id == first.session_id == "sess-1"
    assert second.new_session is False
    assert len(warm.calls) == 1  # warmed once on the first call, reused on the second


def test_resolve_session_warms_fresh_when_the_stored_entry_is_a_different_tool(tmp_path):
    """A prior run stored a session warmed under `codex`; this call resolves
    the same role/index against `claude` instead (an operator switching
    `--review` mid-plan after `codex` ran out of credits). The stored entry
    must not be handed to `claude`'s `build_command` -- that tool never
    created the conversation the stored id names, which is exactly the
    observed `No conversation found with session ID: ...` failure a
    same-tool reuse produces."""
    warm = _warm_stub([_outcome(tool="codex", session_id="sess-codex"), _outcome(tool="claude", session_id="sess-claude")])
    first = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:01Z",
    )
    assert first.session_id == "sess-codex"
    assert second.session_id == "sess-claude"
    assert len(warm.calls) == 2  # a mismatched entry warms fresh instead of resuming
    # `claude` is `warmup_required = False`: this resolve alone does not
    # overwrite the stored entry -- only `confirm_session()`, once the real
    # dispatch actually uses `sess-claude`, replaces it (see
    # `confirm_session()`'s own tests for that replace path).
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert stored["session_id"] == "sess-codex"


def test_resolve_session_keeps_the_conversation_when_only_the_model_changed(tmp_path):
    """`claude` declares `session_model_swappable`: `--resume <id>` and
    `--model <m>` are independent flags in its `build_command`, so the new
    model continues the SAME conversation. That is what an escalation
    wants -- the stronger model inherits everything the weaker one already
    tried, instead of starting from a blank turn.

    The re-point branch only fires against a STORED entry, and `claude`
    (`warmup_required = False`) no longer gets one from `resolve_session()`
    alone -- the confirm in between is what the real dispatch site would
    have done after using `first.session_id` successfully."""
    first = dispatch.resolve_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=first.session_id,
        created_in=str(tmp_path), now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="claude", model="opus", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T00:00:01Z",
    )
    assert second.session_id == first.session_id
    assert second.new_session is False


def test_resolve_session_records_the_model_it_is_now_resuming_under(tmp_path):
    """The entry has to keep saying what is actually running on that
    conversation. Left at the old spec it reads as a warmup that never
    happened, and the next mismatch check compares against a model no
    dispatch is using. `warmed_at` and `session_id` stay put -- the
    conversation was not re-created, only re-pointed."""
    first = dispatch.resolve_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=first.session_id,
        created_in=str(tmp_path), now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.resolve_session(
        model=_model(adapter="claude", model="opus", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T09:99:99Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1)
    assert stored["model"] == "claude:opus:high"
    assert stored["session_id"] == first.session_id
    assert stored["tool"] == "claude"
    assert stored["warmed_at"] == "2026-08-25T00:00:00Z"


def test_resolve_session_warms_fresh_on_a_model_change_for_a_non_swappable_provider(tmp_path):
    """`session_model_swappable` is opt-in, and `codex` has not opted in:
    nothing here has verified that `codex exec resume <id> -m <model>`
    actually honors the new model rather than replaying the conversation's
    own. Unverified means the pre-existing behavior stands -- warm fresh."""
    warm = _warm_stub([
        _outcome(tool="codex", model="opus", session_id="sess-opus"),
        _outcome(tool="codex", model="sonnet", session_id="sess-sonnet"),
    ])
    dispatch.resolve_session(
        model=_model(adapter="codex", model="opus", effort="high"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="codex", model="sonnet", effort="high"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:01Z",
    )
    assert second.session_id == "sess-sonnet"
    assert len(warm.calls) == 2


def test_resolve_session_never_swaps_across_tools_even_when_swappable(tmp_path):
    """`session_model_swappable` relaxes the MODEL half of the match and
    nothing else. A `claude` id names a conversation `omp` never created,
    so the tool check stays absolute in both directions. Confirmed after
    the first resolve so the second one has a real stored entry to reject
    on tool alone, rather than trivially finding none at all."""
    warm = _warm_stub([_outcome(tool="omp", model="deepseek_v4_pro", session_id="sess-omp")])
    first = dispatch.resolve_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=first.session_id,
        now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="omp", model="deepseek_v4_pro", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:01Z",
    )
    assert second.session_id == "sess-omp"
    assert len(warm.calls) == 1  # the mismatched claude entry warms fresh instead of resuming


def test_resolve_session_second_reviewer_index_warms_its_own(tmp_path):
    warm = _warm_stub([_outcome(session_id="sess-1"), _outcome(session_id="sess-2")])
    first = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "w1.log", index=1,
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "w2.log", index=2,
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    assert first.session_id == "sess-1"
    assert second.session_id == "sess-2"
    assert len(warm.calls) == 2


def test_resolve_session_claude_generates_locally_with_no_warmup_dispatch(tmp_path):
    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    assert result.session_id
    assert result.new_session is True


def test_resolve_session_claude_saves_no_entry_until_confirmed(tmp_path):
    """PR 1's own fix: a `provider.warmup_required = False` resolve (`claude`,
    `muse`) must not write a store entry by itself -- `warm_fn` only minted
    the id locally, nothing has used it yet, and an entry written here would
    outlive a dispatch that then died, exactly the observed tombstone this
    split removes."""
    dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None


def test_resolve_session_claude_without_a_confirm_mints_a_fresh_id_every_time(tmp_path):
    """The negative this split is FOR: with no `confirm_session()` call in
    between (the dispatch that would have made one never happened, or
    failed), nothing was ever saved -- so a second resolve for the same key
    finds no entry and mints an unrelated id, `new_session=True` again,
    rather than incorrectly reusing/continuing anything."""
    first = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    assert first.new_session is True
    assert second.new_session is True
    assert second.session_id != first.session_id


def test_resolve_session_claude_confirmed_then_continues(tmp_path):
    """The positive counterpart: once the dispatch that used the first id
    confirms it, the NEXT resolve finds the entry and reuses it."""
    first = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=first.session_id,
        created_in=str(tmp_path), now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    second = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    assert first.new_session is True
    assert second.new_session is False
    assert second.session_id == first.session_id


def test_resolve_session_ocr_gets_no_session_and_never_touches_the_store(tmp_path):
    result = dispatch.resolve_session(
        model=_model(adapter="ocr"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    assert result.session_id == ""
    assert result.new_session is False
    assert not session_store.session_dir(tmp_path, "plan", "pr-1").exists()


def test_resolve_session_final_audit_never_reads_or_writes_the_store(tmp_path):
    # Pre-seeded as if some OTHER dispatch had warmed under this exact key,
    # to prove final_audit does not read it even though the key namespace
    # overlaps -- a real read here would silently turn "always fresh" into
    # "resumes whatever a prior warmup happened to leave behind".
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", dispatch.FINAL_AUDIT_ROLE, 1, "pre-existing",
        tool="claude", model="claude:m:high", warmed_at="2026-08-25T00:00:00Z",
    )
    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role=dispatch.FINAL_AUDIT_ROLE, phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    assert result.session_id == ""
    assert result.new_session is False


# ---- probe_and_drop_session() / resolve_session()'s liveness check --------
# (docs/plans/09-session-liveness.md PR 2)


def _reports(monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: calls.append((stage, msg)))
    return calls


def _claude_project_dir(tmp_path, monkeypatch, created_in: str) -> Path:
    config_root = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    project_dir = config_root / "projects" / claude_provider._encode_project_key(created_in)
    project_dir.mkdir(parents=True)
    return project_dir


def test_probe_and_drop_session_with_no_entry_answers_not_known_and_reports_nothing(tmp_path, monkeypatch):
    reports = _reports(monkeypatch)
    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )
    assert answer is SessionExistence.NOT_KNOWN
    assert reports == []


def test_probe_and_drop_session_present_leaves_the_entry_and_reports_nothing(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    project_dir = _claude_project_dir(tmp_path, monkeypatch, created_in)
    (project_dir / "sess-1.jsonl").write_text("{}\n")
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )
    reports = _reports(monkeypatch)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    assert answer is SessionExistence.PRESENT
    assert reports == []
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)["session_id"] == "sess-1"


def test_probe_and_drop_session_asks_for_a_gap_only_after_not_known(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    project_dir = _claude_project_dir(tmp_path, monkeypatch, created_in)
    (project_dir / "sess-1.jsonl").write_text("{}\n")
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    def _no_gap(self, session_id, *, created_in):
        raise AssertionError("session_gap() must not run on a PRESENT answer")

    monkeypatch.setattr(claude_provider.ClaudeProvider, "session_gap", _no_gap)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    assert answer is SessionExistence.PRESENT


def test_probe_and_drop_session_absent_drops_the_entry_and_reports_once_naming_the_path(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    _claude_project_dir(tmp_path, monkeypatch, created_in)  # no sess-1.jsonl inside -- ABSENT
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )
    entry_path = session_store.session_entry_path(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    reports = _reports(monkeypatch)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    assert answer is SessionExistence.ABSENT
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None
    assert len(reports) == 1
    stage, message = reports[0]
    assert stage == "reviewer"
    assert str(entry_path) in message


def _confirm(repo: Path, created_in: Path) -> None:
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=repo,
        plan_name="plan", stage_name="pr-1", session_id="sess-1", created_in=created_in,
    )


def _probe(repo: Path) -> SessionExistence:
    return dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=repo,
        plan_name="plan", stage_name="pr-1",
    )


def test_confirm_session_records_a_cwd_inside_the_repo_relative_to_it(tmp_path):
    repo = tmp_path / "repo"
    _confirm(repo, repo / ".worktrees" / "plan" / "pr-1")

    entry = session_store.load_session(repo, "plan", "pr-1", "main", "reviewer", 1)
    assert entry["created_in"] == str(Path(".worktrees") / "plan" / "pr-1")


def test_confirm_session_keeps_a_cwd_outside_the_repo_absolute(tmp_path):
    repo = tmp_path / "repo"
    _confirm(repo, tmp_path / "elsewhere")

    entry = session_store.load_session(repo, "plan", "pr-1", "main", "reviewer", 1)
    assert entry["created_in"] == str(tmp_path / "elsewhere")


def test_a_moved_repo_probes_its_conversation_under_the_new_path(tmp_path, monkeypatch):
    """The repo is renamed after the session was confirmed, and `claude`'s
    conversation directory is moved with it. The entry must lead the probe
    to the new path, where a resume from the new cwd will look."""
    old_repo = tmp_path / "old-name"
    _confirm(old_repo, old_repo / ".worktrees" / "plan" / "pr-1")
    new_repo = tmp_path / "new-name"
    old_repo.rename(new_repo)
    project_dir = _claude_project_dir(tmp_path, monkeypatch, str(new_repo / ".worktrees" / "plan" / "pr-1"))
    (project_dir / "sess-1.jsonl").write_text("{}\n")

    assert _probe(new_repo) is SessionExistence.PRESENT


def test_a_moved_repo_drops_a_conversation_missing_under_the_new_path(tmp_path, monkeypatch):
    old_repo = tmp_path / "old-name"
    _confirm(old_repo, old_repo / ".worktrees" / "plan" / "pr-1")
    new_repo = tmp_path / "new-name"
    old_repo.rename(new_repo)
    _claude_project_dir(tmp_path, monkeypatch, str(new_repo / ".worktrees" / "plan" / "pr-1"))  # no sess-1.jsonl

    assert _probe(new_repo) is SessionExistence.ABSENT
    assert session_store.load_session(new_repo, "plan", "pr-1", "main", "reviewer", 1) is None


def test_probe_and_drop_session_not_known_resumes_and_reports_once_with_the_reason(tmp_path, monkeypatch):
    """An entry with no `created_in` is the shape `[key: probe-unknown-default]`
    itself names -- the `claude` probe cannot derive a project key from
    nothing, so it answers NOT_KNOWN rather than treating a missing value as
    absence."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )
    reports = _reports(monkeypatch)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    assert answer is SessionExistence.NOT_KNOWN
    # Not known changes no resolution and drops no entry.
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)["session_id"] == "sess-1"
    assert len(reports) == 1
    stage, message = reports[0]
    assert stage == "reviewer"
    assert "created_in" in message


def test_probe_and_drop_session_a_provider_with_no_probe_of_its_own_names_that_as_the_reason(tmp_path, monkeypatch):
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="muse", model="muse:m:high", warmed_at="2026-08-25T00:00:00Z", created_in=str(tmp_path),
    )
    reports = _reports(monkeypatch)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="muse", model="m", effort="high"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    assert answer is SessionExistence.NOT_KNOWN
    assert len(reports) == 1
    assert "muse" in reports[0][1]


def test_probe_and_drop_session_expected_session_id_mismatch_answers_not_known(tmp_path, monkeypatch):
    """A post-failure probe (PR 3) names the id its OWN dispatch resolved.
    A provider switch (`muse` -> `claude`) mints a fresh `claude` id locally
    without saving it, leaving the OLD `muse` entry stored under this key
    until `confirm_session()` replaces it. Asking `claude`'s provider about
    the stale `muse` id would misread that (possibly still live) muse
    conversation as this dispatch's fresh claude conversation being gone --
    `expected_session_id` must stop that before the provider is even asked."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "muse-sess-1",
        tool="muse", model="muse:m:high", warmed_at="2026-08-25T00:00:00Z", created_in=str(tmp_path),
    )
    reports = _reports(monkeypatch)

    def _no_probe(self, session_id, *, created_in):
        raise AssertionError("session_exists() must not run on a mismatched entry")

    monkeypatch.setattr(claude_provider.ClaudeProvider, "session_exists", _no_probe)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", expected_session_id="claude-sess-fresh",
    )

    assert answer is SessionExistence.NOT_KNOWN
    assert reports == []
    # The mismatched (muse) entry is untouched -- it names a different
    # conversation than the one this probe was asked about, so it is
    # neither confirmed nor dropped.
    entry = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert entry["session_id"] == "muse-sess-1"
    assert entry["tool"] == "muse"


def test_probe_and_drop_session_expected_session_id_match_still_probes(tmp_path, monkeypatch):
    """`expected_session_id` narrows the check; it never widens it -- an
    entry whose tool and id already agree with the caller's own resolution
    is probed exactly as it would be with no `expected_session_id` at all."""
    created_in = str(tmp_path / "unit-worktree")
    _claude_project_dir(tmp_path, monkeypatch, created_in)  # no sess-1.jsonl -- ABSENT
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", expected_session_id="sess-1",
    )

    assert answer is SessionExistence.ABSENT
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None


def test_resolve_session_absent_drops_the_stale_entry_and_warms_a_fresh_one(tmp_path, monkeypatch):
    """The positive `[key: probe-scope]` case: tool and model already
    match, but the provider says the conversation itself is gone. Treated
    exactly like a missing entry -- warmed fresh, `new_session=True`."""
    created_in = str(tmp_path / "unit-worktree")
    _claude_project_dir(tmp_path, monkeypatch, created_in)  # no sess-old.jsonl -- ABSENT
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-old",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )
    reports = _reports(monkeypatch)

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )

    assert result.new_session is True
    assert result.session_id != "sess-old"
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None
    assert len(reports) == 1


def test_resolve_session_present_resumes_and_leaves_the_entry_untouched(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    project_dir = _claude_project_dir(tmp_path, monkeypatch, created_in)
    (project_dir / "sess-1.jsonl").write_text("{}\n")
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    def _poisoned_warm(**kwargs):
        raise AssertionError("warm_fn must not be called on a PRESENT probe answer")

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=_poisoned_warm,
    )

    assert result.session_id == "sess-1"
    assert result.new_session is False
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert stored["session_id"] == "sess-1"
    assert stored["warmed_at"] == "2026-08-25T00:00:00Z"


def test_resolve_session_not_known_with_created_in_resumes_without_dropping_the_entry(tmp_path, monkeypatch):
    """`created_in` present but the claude probe still cannot resolve it (no
    project directory set up here) -- an entry that reaches the probe at
    all resumes exactly as before PR 4."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z",
        created_in=str(tmp_path / "unit-worktree"),
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))  # no project dir -- NOT_KNOWN

    def _poisoned_warm(**kwargs):
        raise AssertionError("warm_fn must not be called on a NOT_KNOWN probe answer")

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=_poisoned_warm,
    )

    assert result.session_id == "sess-1"
    assert result.new_session is False
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)["session_id"] == "sess-1"


# ---- `_pre_plan_entry()` / `resolve_session()`'s pre-plan check (PR 4) -----
# (docs/plans/09-session-liveness.md PR 4)


def test_pre_plan_entry_true_for_a_locally_minted_entry_with_no_created_in():
    provider = claude_provider.ClaudeProvider()
    assert dispatch._pre_plan_entry(provider, {"tool": "claude", "model": "claude:opus:high"}) is True


def test_pre_plan_entry_false_once_created_in_is_present():
    provider = claude_provider.ClaudeProvider()
    entry = {"tool": "claude", "model": "claude:opus:high", "created_in": "/unit-worktree"}
    assert dispatch._pre_plan_entry(provider, entry) is False


def test_pre_plan_entry_true_for_muse_too_the_rule_is_the_route_not_a_claude_special_case():
    provider = muse_provider.MuseProvider()
    assert dispatch._pre_plan_entry(provider, {"tool": "muse", "model": "muse:m:high"}) is True


def test_pre_plan_entry_false_for_a_warmup_required_entry_regardless_of_created_in():
    """`codex`'s route never writes `created_in` at any age, so its absence
    says nothing about when the entry was written."""
    provider = codex_provider.CodexProvider()
    assert dispatch._pre_plan_entry(provider, {"tool": "codex", "model": "codex:opus:high"}) is False


def test_resolve_session_pre_plan_claude_entry_is_dropped_without_the_probe_being_consulted(tmp_path, monkeypatch):
    """A `claude` entry with no `created_in` predates PR 1
    (docs/plans/09-session-liveness.md): `confirm_session()` is the only
    writer on this route and it always records the field. This is read
    from the entry itself -- the probe is never asked."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-old",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )
    monkeypatch.setattr(
        claude_provider.ClaudeProvider, "session_exists",
        lambda self, session_id, *, created_in: (_ for _ in ()).throw(AssertionError("probe must not run")),
    )
    entry_path = session_store.session_entry_path(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    reports = _reports(monkeypatch)
    warm = _warm_stub([_outcome(tool="claude", session_id="sess-fresh")])

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=warm,
    )

    assert result.session_id == "sess-fresh"
    assert result.new_session is True
    # The claude/muse warmup route saves nothing at resolve time (§3.152) --
    # the drop leaves the key with no entry at all, not a replacement one.
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None
    assert len(reports) == 1
    stage, message = reports[0]
    assert stage == "reviewer"
    assert str(entry_path) in message
    assert "predates" in message


def test_resolve_session_pre_plan_muse_entry_is_dropped_too(tmp_path, monkeypatch):
    """The rule is `muse`'s own route contract, not a `claude` special
    case -- a `muse` entry with no `created_in` is dropped exactly the
    same way."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-old",
        tool="muse", model="muse:m:high", warmed_at="2026-08-25T00:00:00Z",
    )
    monkeypatch.setattr(
        muse_provider.MuseProvider, "session_exists",
        lambda self, session_id, *, created_in: (_ for _ in ()).throw(AssertionError("probe must not run")),
    )
    reports = _reports(monkeypatch)
    warm = _warm_stub([_outcome(tool="muse", session_id="sess-fresh", model="m", effort="high")])

    result = dispatch.resolve_session(
        model=_model(adapter="muse", model="m", effort="high"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=warm,
    )

    assert result.session_id == "sess-fresh"
    assert result.new_session is True
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None
    assert len(reports) == 1


def test_resolve_session_warmup_required_entry_with_no_created_in_still_resumes(tmp_path, monkeypatch):
    """`codex`'s route never writes `created_in` regardless of age, so its
    absence is not this rule's concern -- the entry reaches the probe and
    resumes on its own `NOT_KNOWN` answer exactly as before PR 4."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    (tmp_path / "codex-home").mkdir()
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="codex", model="codex:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )

    def _poisoned_warm(**kwargs):
        raise AssertionError("warm_fn must not be called -- the codex entry is not pre-plan and resumes")

    result = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=_poisoned_warm,
    )

    assert result.session_id == "sess-1"
    assert result.new_session is False
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)["session_id"] == "sess-1"


def test_resolve_session_pre_plan_drop_is_judged_only_once(tmp_path):
    """The `confirm_session()` call that follows a pre-plan drop's fresh
    warmup writes `created_in` -- the same key is a conforming entry from
    then on, and `_pre_plan_entry()` never has reason to fire against it
    again."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-old",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )
    warm = _warm_stub([_outcome(tool="claude", session_id="sess-fresh")])

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=warm,
    )
    assert result.new_session is True

    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=result.session_id,
        created_in=str(tmp_path / "unit-worktree"),
    )

    entry = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert entry["created_in"] == "unit-worktree"  # relative to the repo it sits in
    assert dispatch._pre_plan_entry(claude_provider.ClaudeProvider(), entry) is False


def test_resolve_session_a_tool_mismatch_still_warms_fresh_without_the_probe_being_consulted(tmp_path, monkeypatch):
    """A stored `codex` entry read against a `claude` resolution never
    reaches the tool-matching `if`, so the probe is never asked -- pinned
    here by making the probe itself explode if it were ever reached."""
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-codex",
        tool="codex", model="codex:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )
    monkeypatch.setattr(
        claude_provider.ClaudeProvider, "session_exists",
        lambda self, session_id, *, created_in: (_ for _ in ()).throw(AssertionError("probe must not run")),
    )
    warm = _warm_stub([_outcome(tool="claude", session_id="sess-claude")])

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=warm,
    )

    assert result.session_id == "sess-claude"


def test_resolve_session_swappable_repoint_asks_the_probe_and_repoints_on_present(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    project_dir = _claude_project_dir(tmp_path, monkeypatch, created_in)
    (project_dir / "sess-1.jsonl").write_text("{}\n")
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "dev", 1, "sess-1",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    result = dispatch.resolve_session(
        model=_model(adapter="claude", model="opus", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )

    assert result.session_id == "sess-1"
    assert result.new_session is False
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1)
    assert stored["model"] == "claude:opus:high"
    assert stored["created_in"] == created_in


def test_resolve_session_swappable_repoint_warms_fresh_instead_when_the_probe_says_absent(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    _claude_project_dir(tmp_path, monkeypatch, created_in)  # no sess-old.jsonl -- ABSENT
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "dev", 1, "sess-old",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    result = dispatch.resolve_session(
        model=_model(adapter="claude", model="opus", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )

    assert result.new_session is True
    assert result.session_id != "sess-old"
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1) is None


def _cli_option_strings(parser) -> list[str]:
    import argparse

    options: list[str] = []
    for action in parser._actions:
        options.extend(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                options.extend(_cli_option_strings(sub))
    return options


def test_no_cli_option_exposes_a_session_drop():
    """`[key: session-drop-flag]`: `session_store.drop()` is internal only --
    no option on any `reasona` subcommand reaches it."""
    from reasona.cli import build_parser

    options = _cli_option_strings(build_parser())
    assert options  # the walk really reached the parser's options
    assert [o for o in options if "drop" in o or "session" in o] == []


def test_probe_and_drop_session_reports_a_codex_gap_without_blaming_created_in(tmp_path, monkeypatch):
    """A `codex` entry comes from the warmup route and never carries
    `created_in`; `codex` never reads it either. A missing sessions tree is
    the real cause and the one the report names."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    (tmp_path / "codex-home").mkdir()
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="codex", model="codex:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )
    reports = _reports(monkeypatch)

    answer = dispatch.probe_and_drop_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    assert answer is SessionExistence.NOT_KNOWN
    assert len(reports) == 1
    message = reports[0][1]
    assert "codex" in message
    assert "sessions tree" in message
    assert "created_in" not in message


def test_probe_and_drop_session_reports_claude_missing_root_and_missing_project_dir_differently(tmp_path, monkeypatch):
    created_in = str(tmp_path / "unit-worktree")
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )
    reports = _reports(monkeypatch)
    probe_kwargs = dict(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1",
    )

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-such-root"))
    dispatch.probe_and_drop_session(**probe_kwargs)
    config_root = tmp_path / "claude-config"
    (config_root / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    dispatch.probe_and_drop_session(**probe_kwargs)

    assert len(reports) == 2
    assert "config root" in reports[0][1]
    assert "project directory" in reports[1][1]
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)["session_id"] == "sess-1"


@pytest.mark.parametrize("layout", ["no config root", "no project directory"])
def test_resolve_session_resumes_when_claude_storage_cannot_be_located(tmp_path, monkeypatch, layout):
    """A bad project-key derivation looks exactly like a missing directory,
    so neither case may ever present as absence: both resume unchanged."""
    config_root = tmp_path / "claude-config"
    if layout == "no project directory":
        (config_root / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-1",
        tool="claude", model="claude:opus:high", warmed_at="2026-08-25T00:00:00Z",
        created_in=str(tmp_path / "unit-worktree"),
    )

    def _poisoned_warm(**kwargs):
        raise AssertionError("warm_fn must not be called on a NOT_KNOWN probe answer")

    result = dispatch.resolve_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log", warm_fn=_poisoned_warm,
    )

    assert result.session_id == "sess-1"
    assert result.new_session is False
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)["session_id"] == "sess-1"


# ---- resolve_session(): negative paths ----------------------------------------


def test_resolve_session_surfaces_a_warmup_failure_unchanged(tmp_path):
    failure = _outcome(ok=False, session_id="", reason="warmup exited 1", raw_tail="boom")
    warm = _warm_stub([failure])
    result = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm,
    )
    assert result is failure
    assert isinstance(result, warmup.WarmupOutcome)
    assert not isinstance(result, dispatch.SessionResolution)
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1) is None


def test_resolve_session_half_routes_the_plan_half_under_its_own_root(tmp_path):
    """`docs/plans/01-2-session-reuse.md` PR 6: `half` defaults to `"dev"`
    (every call site above is unaffected), but the plan half passes
    `half="plan"` so its session state lands under
    `.reasona/log/plan/...`, never under the dev half's own
    `.reasona/log/dev/...` root."""
    warm = _warm_stub([_outcome(session_id="sess-1")])
    result = dispatch.resolve_session(
        model=_model(adapter="codex"), role="review", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z", half="plan",
    )
    assert result.session_id == "sess-1"
    assert session_store.load_session(tmp_path, "plan", "", "main", "review", 1, half="plan")["session_id"] == "sess-1"
    assert session_store.load_session(tmp_path, "plan", "", "main", "review", 1, half="dev") is None
    expected = tmp_path / ".reasona" / "log" / "plan" / "plan" / "sessions" / "main-review-1.json"
    assert expected.is_file()


def test_resolve_session_warm_cwd_dispatches_the_warmup_in_a_different_directory_than_the_store_root(tmp_path):
    """The plan half warms a reviewer's session inside that reviewer's own
    throwaway worktree, while the session id still lives under the run's
    persistent `workdir` -- `warm_cwd` lets the warmup dispatch itself run
    somewhere other than the store's own root."""
    reviewer_worktree = tmp_path / "review-worktree"
    reviewer_worktree.mkdir()
    warm = _warm_stub([_outcome(session_id="sess-1")])
    dispatch.resolve_session(
        model=_model(adapter="codex"), role="review", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z", half="plan", warm_cwd=reviewer_worktree,
    )
    assert warm.calls[0]["workdir"] == reviewer_worktree
    # the store entry is still anchored under the persistent `workdir`, not the worktree
    assert session_store.load_session(tmp_path, "plan", "", "main", "review", 1, half="plan")["session_id"] == "sess-1"
    assert not (reviewer_worktree / ".reasona").exists()


def test_resolve_session_after_a_driver_restart_reuses_the_stored_id_rather_than_warming_again(tmp_path):
    # Simulates what a resumed process sees: an id a prior process already
    # warmed and saved, with no in-memory state carried over -- only the
    # store on disk.
    session_store.save_session(
        tmp_path, "plan", "pr-1", "main", "reviewer", 1, "sess-from-before-restart",
        tool="codex", model="codex:opus:high", warmed_at="2026-08-25T00:00:00Z",
    )
    warm = _warm_stub([])  # must never be called
    result = dispatch.resolve_session(
        model=_model(adapter="codex"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm,
    )
    assert result.session_id == "sess-from-before-restart"
    assert result.new_session is False
    assert warm.calls == []


# ---- confirm_session(): the write withheld from a locally minted id (PR 1) --


def test_confirm_session_writes_the_entry_with_created_in(tmp_path):
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-1",
        created_in=tmp_path / "unit-worktree", now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert stored["session_id"] == "sess-1"
    assert stored["tool"] == "claude"
    assert stored["created_in"] == "unit-worktree"  # relative to the repo it sits in


def test_confirm_session_for_the_same_session_id_is_a_no_op(tmp_path):
    """A later or redundant confirmation of the SAME conversation must never
    move `warmed_at`/`created_in` off the first confirm."""
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-1",
        created_in="worktree-1", now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-1",
        created_in="worktree-2", now_fn=lambda: "2026-08-25T09:00:00Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert stored["warmed_at"] == "2026-08-25T00:00:00Z"
    assert stored["created_in"] == "worktree-1"


def test_confirm_session_for_a_different_session_id_replaces_the_entry(tmp_path):
    """A confirm naming a DIFFERENT id is the tool/model-mismatch path's own
    terminal write -- the entry it replaces is already stale, and a blanket
    no-op would leave it resuming into the wrong tool forever."""
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-old",
        created_in="worktree-old", now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-new",
        created_in="worktree-new", now_fn=lambda: "2026-08-25T09:00:00Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert stored["session_id"] == "sess-new"
    assert stored["created_in"] == "worktree-new"
    assert stored["warmed_at"] == "2026-08-25T09:00:00Z"


def test_confirm_session_omits_created_in_when_not_given(tmp_path):
    dispatch.confirm_session(
        model=_model(adapter="muse"), role="reviewer", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-1",
        now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "reviewer", 1)
    assert "created_in" not in stored


def test_confirm_session_a_muse_call_confirms_with_no_id_echo_involved(tmp_path):
    """The scenario item 8 of the plan exists for: `muse` never promises its
    id appears anywhere `confirm_session()`'s caller could read back out of
    a log, so the call itself carries the id directly rather than deriving
    it from one."""
    dispatch.confirm_session(
        model=_model(adapter="muse", model="m", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id="sess-muse",
        created_in="reviewer-worktree", now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1)
    assert stored["session_id"] == "sess-muse"
    assert stored["tool"] == "muse"
    assert stored["created_in"] == "reviewer-worktree"


def test_resolve_session_model_repoint_preserves_created_in_from_a_confirmed_entry(tmp_path):
    """`created_in` is written only by `confirm_session()` (never by the
    warmup route), so the re-point branch must forward it from `existing`
    rather than drop it -- dropping it would silently disable PR 2's
    `claude` probe on the very first `dev` -> `dev_escalation` escalation."""
    first = dispatch.resolve_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=first.session_id,
        created_in="unit-worktree", now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    dispatch.resolve_session(
        model=_model(adapter="claude", model="opus", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T09:00:00Z",
    )
    stored = session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1)
    assert stored["model"] == "claude:opus:high"
    assert stored["created_in"] == "unit-worktree"


def test_resolve_session_pre_plan_check_runs_before_a_model_repoint_is_even_considered(tmp_path):
    """A confirm that (unrealistically, since a real dispatch site always
    supplies `created_in`) left the entry with none is the very shape PR 4
    reads as pre-plan -- caught and dropped ahead of the model-repoint
    branch even though the model also differs, since `_pre_plan_entry()`
    never looks at the stored model at all. Superseded by PR 4: before this
    plan, `resolve_session()` re-pointed such an entry and forwarded its
    missing `created_in` unchanged; that shape is now judged pre-plan
    before the re-point branch is ever reached."""
    first = dispatch.resolve_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
    )
    dispatch.confirm_session(
        model=_model(adapter="claude", model="sonnet", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", session_id=first.session_id,
        now_fn=lambda: "2026-08-25T00:00:00Z",  # no `created_in` given
    )
    second = dispatch.resolve_session(
        model=_model(adapter="claude", model="opus", effort="high"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        now_fn=lambda: "2026-08-25T09:00:00Z",
    )
    assert second.new_session is True
    assert second.session_id != first.session_id
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1) is None


# ---- resolve_session(): `phase` (docs/plans/03-run-log-naming.md PR 5) -------


def test_resolve_session_two_phases_of_the_same_role_and_index_keep_separate_ids(tmp_path):
    """Every fix dispatch `pr_cycle.run_pr_cycle()` makes resolves
    `role == "dev"` regardless of which phase asked for it -- a `main` fix
    and a `bugbot` fix on the same unit must warm and keep two independent
    conversations rather than colliding on one."""
    warm = _warm_stub([_outcome(session_id="sess-main"), _outcome(session_id="sess-bugbot")])
    main_resolution = dispatch.resolve_session(
        model=_model(adapter="codex"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    bugbot_resolution = dispatch.resolve_session(
        model=_model(adapter="codex"), role="dev", phase="bugbot", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    assert main_resolution.session_id == "sess-main"
    assert bugbot_resolution.session_id == "sess-bugbot"
    assert len(warm.calls) == 2  # each phase warms its own -- neither reuses the other's
    assert session_store.load_session(tmp_path, "plan", "pr-1", "main", "dev", 1)["session_id"] == "sess-main"
    assert session_store.load_session(tmp_path, "plan", "pr-1", "bugbot", "dev", 1)["session_id"] == "sess-bugbot"
    names = {p.name for p in session_store.session_dir(tmp_path, "plan", "pr-1").iterdir()}
    assert names == {"main-dev-1.json", "bugbot-dev-1.json"}


def test_resolve_session_a_later_dispatch_in_a_different_phase_never_reads_this_phases_entry(tmp_path):
    """The negative of the above, from the other phase's own call: warming
    `main` first must not let a LATER `compliance` dispatch of the same
    role/index resolve as a reuse of `main`'s conversation."""
    warm = _warm_stub([_outcome(session_id="sess-main"), _outcome(session_id="sess-compliance")])
    dispatch.resolve_session(
        model=_model(adapter="codex"), role="dev", phase="main", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    compliance_resolution = dispatch.resolve_session(
        model=_model(adapter="codex"), role="dev", phase="compliance", workdir=tmp_path,
        plan_name="plan", stage_name="pr-1", log_path=tmp_path / "warmup.log",
        warm_fn=warm, now_fn=lambda: "2026-08-25T00:00:00Z",
    )
    assert compliance_resolution.session_id == "sess-compliance"  # a fresh warmup, not "sess-main"
    assert len(warm.calls) == 2


# --- a timeout is determined by the runner's marker, not by exit 124 -------

def test_a_child_that_merely_exits_124_is_not_reported_as_timed_out(tmp_path):
    """`runner.py`'s own note: a child's exit code can coincidentally BE
    124 with nothing to do with a timeout, and rc alone cannot tell the two
    apart -- which is why `RunResult` carries the runner's own answer
    beside it. Reading rc here ignored that answer."""
    def _exits_124(cmd, **kwargs):
        Path(kwargs["outfile"]).write_text("ran fast, chose to exit 124\n")
        return RunResult(rc=124, timed_out=False)

    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=_exits_124,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert result.returncode == 124
    assert result.timed_out is False


def test_a_dispatch_the_runner_killed_for_time_is_reported_as_timed_out(tmp_path):
    """The positive case: the runner says it performed the kill."""
    def _killed(cmd, **kwargs):
        Path(kwargs["outfile"]).write_text("partial work\n[TIMED OUT after 3600s]\n")
        return RunResult(rc=124, timed_out=True)

    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=_killed,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert result.timed_out is True


def test_a_log_quoting_the_kill_marker_is_not_a_kill(tmp_path):
    """The defect this closes, kept as a case. A role that opens
    `docs/ARCHITECTURE.md` -- routine, and every unit of plan 06 declared
    it -- quotes the kill marker verbatim into its own stream. When the
    fact was recovered by searching that stream, the role reported itself
    killed while exiting 0 well inside budget, and `pr_cycle`'s dev-fix
    loop re-dispatched finished work as unfinished up to three times.
    Nothing reads the marker back any more; the runner reports what it
    did, so the quote decides nothing wherever it appears."""
    def _quotes_the_doc(cmd, **kwargs):
        Path(kwargs["outfile"]).write_text(
            "read docs/ARCHITECTURE.md\n"
            "when timed_out, `[TIMED OUT after 3600s]` is written to the log\n"
            "\n[TIMED OUT after 3600s]\n"
            f"\n{DONE_MARKER_PREFIX} 0 ===\n"
        )
        return RunResult(rc=0, timed_out=False)

    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(),
        workdir=tmp_path, log_path=tmp_path / "r-c0.log", run_process_fn=_quotes_the_doc,
        prompt_path=tmp_path / "r-c0.prompt.txt",
    )
    assert result.timed_out is False


# ---- waiting out an exhausted account ---------------------------------------


def _system_error(text: str) -> str:
    return json.dumps({"type": "system", "subtype": "error", "error": text}) + f"\n{DONE_MARKER_PREFIX} 1 ===\n"


_EXHAUSTED_LOG = _system_error("usage limit reached for this account")


class _Script:
    """Fake `runner.run` writing one scripted log per dispatch, the last
    one repeating."""

    def __init__(self, *logs: str):
        self.logs = list(logs)
        self.calls = 0

    def __call__(self, cmd, **kwargs):
        text = self.logs[min(self.calls, len(self.logs) - 1)]
        self.calls += 1
        Path(kwargs["outfile"]).write_text(text)
        return RunResult(rc=0, timed_out=False)


def _run_waiting(tmp_path, script, *, limits=None, stop_after=None, model=None):
    waits: list[int] = []

    def _wait(seconds):
        waits.append(seconds)
        return stop_after is not None and len(waits) >= stop_after

    result = dispatch.run_role(
        role="reviewer", prompt="hi", model=model or _model(), workdir=tmp_path,
        log_path=tmp_path / "r-c0.log", prompt_path=tmp_path / "r-c0.prompt.txt",
        run_process_fn=script, limits=limits, wait_fn=_wait,
    )
    return result, waits


def test_an_exhausted_account_is_waited_out_and_the_dispatch_rerun(tmp_path):
    script = _Script(_EXHAUSTED_LOG, _EXHAUSTED_LOG, _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 3
    assert waits == [exhaustion.RECHECK_SECONDS, exhaustion.RETRY_WAIT_SECONDS]
    assert result.classification.kind == dispatch.DispatchKind.COMPLETED


def test_a_limit_that_clears_within_minutes_costs_one_short_wait(tmp_path):
    """project-e plan 66-3: two claude dispatches refused at 22:25 waited 20
    minutes each, while the same account served other dispatches from
    22:26."""
    script = _Script(_EXHAUSTED_LOG, _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 2
    assert waits == [exhaustion.RECHECK_SECONDS]
    assert result.classification.kind == dispatch.DispatchKind.COMPLETED


def test_a_model_at_capacity_is_waited_out_and_the_dispatch_rerun(tmp_path):
    at_capacity = "\n".join(json.dumps(e) for e in [{"type": "turn.started"}, *_CAPACITY_FAILURE])
    script = _Script(at_capacity + f"\n{DONE_MARKER_PREFIX} 1 ===\n", _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script, model=_model(adapter="codex"))

    assert script.calls == 2
    assert waits == [exhaustion.CAPACITY_WAIT_SECONDS]
    assert result.classification.kind == dispatch.DispatchKind.COMPLETED


def test_a_model_at_capacity_is_given_half_an_hour_whatever_the_limits_say(tmp_path):
    """Six waits of five minutes. `exhausted_*` are an exhausted account's
    limits, set for a five-hour reset, and do not reach this wait."""
    at_capacity = "\n".join(json.dumps(e) for e in [{"type": "turn.started"}, *_CAPACITY_FAILURE])
    script = _Script(at_capacity + f"\n{DONE_MARKER_PREFIX} 1 ===\n")

    result, waits = _run_waiting(
        tmp_path, script, model=_model(adapter="codex"),
        limits={"exhausted_retry_wait_s": 60, "exhausted_retries": 2},
    )

    assert script.calls == 7
    assert waits == [300] * 6
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert result.classification.at_capacity


_NEW_SESSION = "0dd62b16-65a4-435e-a93f-55757d685c97"


def _overloaded_log(*, started: bool) -> str:
    """A `claude` dispatch that ended overloaded. `started`: the CLI got as
    far as its `init` event, which echoes the session id."""
    events = [{"type": "system", "subtype": "init", "session_id": _NEW_SESSION}] if started else []
    return "\n".join(json.dumps(e) for e in [*events, _OVERLOADED_RESULT]) + f"\n{DONE_MARKER_PREFIX} 1 ===\n"


def _session_flags_over_a_capacity_wait(tmp_path, first_log):
    commands: list[list[str]] = []
    script = _Script(first_log, _HEALTHY_LOG)

    def _run(cmd, **kwargs):
        commands.append(list(cmd))
        return script(cmd, **kwargs)

    dispatch.run_role(
        role="reviewer", prompt="hi", model=_model(), workdir=tmp_path,
        log_path=tmp_path / "r-c0.log", prompt_path=tmp_path / "r-c0.prompt.txt",
        run_process_fn=_run, wait_fn=lambda seconds: False,
        session_id=_NEW_SESSION, new_session=True,
    )
    return [flag for cmd in commands for flag in cmd if flag in ("--session-id", "--resume")]


def test_a_rerun_resumes_the_conversation_its_first_attempt_created(tmp_path):
    """project-e plan 53 pr-7: bugbot's first dispatch ended overloaded, and its
    next one resumed the same session id -- the turn that failed had created
    the conversation. `--session-id` a second time would be refused."""
    flags = _session_flags_over_a_capacity_wait(tmp_path, _overloaded_log(started=True))
    assert flags == ["--session-id", "--resume"]


def test_a_rerun_creates_the_conversation_its_first_attempt_never_started(tmp_path):
    """No `init` event, no conversation: resuming it would fail as surely."""
    flags = _session_flags_over_a_capacity_wait(tmp_path, _overloaded_log(started=False))
    assert flags == ["--session-id", "--session-id"]


def test_the_default_retries_span_five_hours(tmp_path):
    script = _Script(_EXHAUSTED_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 17
    assert waits == [120] + [1200] * 15
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert result.classification.exhausted


def test_limits_set_the_wait_and_the_retry_count(tmp_path):
    script = _Script(_EXHAUSTED_LOG)

    result, waits = _run_waiting(
        tmp_path, script, limits={"exhausted_retry_wait_s": 60, "exhausted_retries": 2},
    )

    assert script.calls == 3
    assert waits == [60, 60]
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE


def test_a_rejected_rate_limit_event_is_waited_out_too(tmp_path):
    rejected = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}})
    script = _Script(rejected + f"\n{DONE_MARKER_PREFIX} 1 ===\n", _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 2
    assert result.classification.kind == dispatch.DispatchKind.COMPLETED


def test_an_auth_failure_is_never_waited_on(tmp_path):
    """Time does not fix a rejected credential; it stays the immediate hard
    blocker it always was."""
    script = _Script(_system_error("HTTP 401 Unauthorized"), _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 1
    assert waits == []
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE
    assert not result.classification.exhausted


def test_a_healthy_dispatch_never_waits(tmp_path):
    script = _Script(_HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 1
    assert waits == []


def test_a_stop_during_the_wait_ends_the_retries(tmp_path):
    script = _Script(_EXHAUSTED_LOG, _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script, stop_after=1)

    assert script.calls == 1
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE


def test_each_wait_is_reported(tmp_path, monkeypatch):
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    _run_waiting(tmp_path, _Script(_EXHAUSTED_LOG, _EXHAUSTED_LOG, _HEALTHY_LOG))

    assert any("checking again in 2 min" in m and "usage limit" in m for m in reports)
    assert any("retry 1/15 in 20 min" in m and "usage limit" in m for m in reports)


# ---- the credentials a claude dispatch runs on --------------------------------

#: The variables `claude -p` reads a credential from, ahead of its login.
#: Measured 2026-11-18 (CLI 2.1.326): with both set the API key is used,
#: with the token alone the token, with neither the login.
_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")

#: A `claude` turn refused for want of credit, in the shape `claude`
#: 2.1.322's own source ends that turn on.
_NO_CREDIT_LOG = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"},
    {"type": "assistant", "error": "billing_error",
     "message": {"content": [{"type": "text", "text": "Credit balance is too low"}]}},
    {"type": "result", "subtype": "success", "is_error": True, "result": "Credit balance is too low"},
]) + f"\n{DONE_MARKER_PREFIX} 1 ===\n"

#: `claude -p` on an invalid key, measured 2026-11-11 (CLI 2.1.322).
_REJECTED_KEY_LOG = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"},
    {"type": "assistant", "error": "authentication_failed", "is_api_error_message": True,
     "api_error_status": 401,
     "message": {"content": [{"type": "text", "text": "Invalid API key · Fix external API key"}]}},
    {"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
     "api_error_status": 401, "result": "Invalid API key · Fix external API key"},
]) + f"\n{DONE_MARKER_PREFIX} 1 ===\n"


class _EnvScript(_Script):
    """`_Script` that also records each dispatch's credential variables."""

    def __init__(self, *logs: str):
        super().__init__(*logs)
        self.credentials: list[dict[str, str | None]] = []

    def __call__(self, cmd, **kwargs):
        self.credentials.append({var: kwargs["env"].get(var) for var in _CREDENTIAL_VARS})
        return super().__call__(cmd, **kwargs)


@pytest.fixture
def no_credentials(monkeypatch):
    for var in (*_CREDENTIAL_VARS, "ANTHROPIC_API_KEY1", "ANTHROPIC_API_KEY2"):
        # setenv first: a variable `env_section.apply()` sets is then
        # removed again at the end, not left to the next test.
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)


def test_a_claude_dispatch_gets_the_credentials_as_set(tmp_path, monkeypatch, no_credentials):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token")
    script = _EnvScript(_HEALTHY_LOG)

    _run_waiting(tmp_path, script)

    assert script.credentials == [{"ANTHROPIC_API_KEY": "key", "CLAUDE_CODE_OAUTH_TOKEN": "token"}]


def test_a_token_edited_mid_run_reaches_the_next_dispatch(tmp_path, monkeypatch, no_credentials):
    from reasona import env_section

    checkout = tmp_path / "checkout"
    (checkout / ".reasona").mkdir(parents=True)
    cfg = checkout / ".reasona" / "reasona.yml"
    cfg.write_text("env:\n  CLAUDE_CODE_OAUTH_TOKEN: token-1\n")
    env_section.apply(checkout)
    script = _EnvScript(_HEALTHY_LOG, _HEALTHY_LOG)

    _run_waiting(tmp_path, script)
    cfg.write_text("env:\n  CLAUDE_CODE_OAUTH_TOKEN: token-2\n")
    _run_waiting(tmp_path, script)

    assert [c["CLAUDE_CODE_OAUTH_TOKEN"] for c in script.credentials] == ["token-1", "token-2"]


def test_numbered_key_variables_are_not_passed_as_the_key(tmp_path, monkeypatch, no_credentials):
    monkeypatch.setenv("ANTHROPIC_API_KEY1", "key-one")
    monkeypatch.setenv("ANTHROPIC_API_KEY2", "key-two")
    script = _EnvScript(_HEALTHY_LOG)

    _run_waiting(tmp_path, script)

    assert script.credentials == [{"ANTHROPIC_API_KEY": None, "CLAUDE_CODE_OAUTH_TOKEN": None}]


def test_a_rejected_key_is_a_hard_blocker(tmp_path, monkeypatch, no_credentials):
    """Nothing moves the dispatch off a key the API rejected."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    script = _EnvScript(_REJECTED_KEY_LOG, _HEALTHY_LOG)

    result, waits = _run_waiting(tmp_path, script)

    assert script.calls == 1
    assert waits == []
    assert result.classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE


def test_a_key_out_of_credit_is_not_run_again(tmp_path, monkeypatch, no_credentials):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    script = _EnvScript(_NO_CREDIT_LOG, _HEALTHY_LOG)

    _, waits = _run_waiting(tmp_path, script)

    assert script.calls == 1
    assert waits == []


# ---- compacting a long resumed conversation (§3.384) ------------------------


def _transcript_path(tmp_path, monkeypatch, workdir, session_id):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    project_dir = tmp_path / "cfg" / "projects" / claude_provider._encode_project_key(os.path.realpath(workdir))
    project_dir.mkdir(parents=True)
    return project_dir / f"{session_id}.jsonl"


def _call_line(context):
    """A transcript line for one API call whose context is `context` tokens."""
    usage = {"input_tokens": 1, "cache_creation_input_tokens": 999, "cache_read_input_tokens": context - 1_100,
             "output_tokens": 100}
    return json.dumps({"type": "assistant", "message": {"id": "m", "usage": usage}}) + "\n"


class _CompactingSpy(_Spy):
    """`_Spy` that also does what `claude -p --resume <id> /compact` does to
    the transcript: append a compaction boundary, unless told it fails."""

    def __init__(self, transcript, *, compacts=True, compact_rc=0):
        super().__init__()
        self.transcript = transcript
        self.compacts = compacts
        self.compact_rc = compact_rc

    def __call__(self, cmd, **kwargs):
        result = super().__call__(cmd, **kwargs)
        if cmd[-1] != "/compact":
            return result
        if self.compacts:
            boundary = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"postTokens": 15_000}}
            with self.transcript.open("a") as f:
                f.write(json.dumps(boundary) + "\n")
        return RunResult(rc=self.compact_rc, timed_out=False)


def _resume(tmp_path, spy, *, adapter="claude", new_session=False, session_id="sess-1"):
    workdir = tmp_path / "wt"
    return dispatch.run_role(
        role="dev", prompt="fix the findings", model=_model(adapter=adapter, role="dev"),
        workdir=workdir, log_path=tmp_path / "r-c2.log", run_process_fn=spy,
        prompt_path=tmp_path / "r-c2.prompt.txt", session_id=session_id, new_session=new_session,
    )


@pytest.fixture
def long_conversation(tmp_path, monkeypatch):
    (tmp_path / "wt").mkdir()
    transcript = _transcript_path(tmp_path, monkeypatch, tmp_path / "wt", "sess-1")
    transcript.write_text(_call_line(dispatch.COMPACT_ABOVE_TOKENS + 1))
    return transcript


def test_a_resumed_conversation_above_the_limit_is_compacted_before_the_prompt(tmp_path, monkeypatch, long_conversation):
    reports = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    spy = _CompactingSpy(long_conversation)

    _resume(tmp_path, spy)

    compact, role = (call["cmd"] for call in spy.calls)
    assert compact[-3:] == ["--resume", "sess-1", "/compact"]
    assert role[-3:] == ["--resume", "sess-1", "fix the findings"]
    assert spy.calls[0]["outfile"] != spy.calls[1]["outfile"]
    assert (tmp_path / "r-c2.log").read_text() == "ok\n"
    assert reports == [("dev", "compacted the conversation from 300,001 to 15,000 tokens")]


def test_a_resumed_conversation_at_the_limit_is_resumed_whole(tmp_path, monkeypatch, long_conversation):
    """음성 -- the limit itself does not trigger a compaction."""
    long_conversation.write_text(_call_line(dispatch.COMPACT_ABOVE_TOKENS))
    spy = _CompactingSpy(long_conversation)

    _resume(tmp_path, spy)

    assert [call["cmd"][-1] for call in spy.calls] == ["fix the findings"]


def test_a_new_conversation_is_never_compacted(tmp_path, long_conversation):
    """음성 -- `--session-id` creates the conversation; there is nothing to compact."""
    spy = _CompactingSpy(long_conversation)

    _resume(tmp_path, spy, new_session=True)

    assert [call["cmd"][-1] for call in spy.calls] == ["fix the findings"]


def test_a_conversation_of_unknown_size_is_resumed_whole(tmp_path, long_conversation):
    """음성 -- no transcript for the id, so no size to compare."""
    spy = _CompactingSpy(long_conversation)

    _resume(tmp_path, spy, session_id="sess-2")

    assert [call["cmd"][-1] for call in spy.calls] == ["fix the findings"]


def test_a_provider_without_compaction_is_resumed_whole(tmp_path, long_conversation):
    """음성 -- codex names no compaction prompt."""
    spy = _CompactingSpy(long_conversation)

    _resume(tmp_path, spy, adapter="codex")

    assert len(spy.calls) == 1
    assert "/compact" not in spy.calls[0]["cmd"]


@pytest.mark.parametrize("compacts, compact_rc", [(False, 0), (True, 1)])
def test_a_failed_compaction_is_reported_and_the_prompt_still_runs(tmp_path, monkeypatch, long_conversation, compacts, compact_rc):
    reports = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    spy = _CompactingSpy(long_conversation, compacts=compacts, compact_rc=compact_rc)

    result = _resume(tmp_path, spy)

    assert [call["cmd"][-1] for call in spy.calls] == ["/compact", "fix the findings"]
    assert result.ok
    assert len(reports) == 1
    assert reports[0][1].startswith("compacting the conversation (300,001 tokens) failed -- resuming it whole")
