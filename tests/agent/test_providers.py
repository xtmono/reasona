import json

import pytest

from reasona.agent.providers import registry
from reasona.agent.providers.base import UnknownProviderError


# ---- registry -----------------------------------------------------------


def test_registry_knows_every_target_tool():
    assert set(registry.names()) == {
        "claude", "codex", "agy", "cursor", "opencode", "omp", "ocr",
    }


def test_registry_rejects_unknown_provider_name():
    with pytest.raises(UnknownProviderError):
        registry.get("not-a-real-tool")


# ---- argv construction: model/effort presence and absence ---------------


@pytest.mark.parametrize("name", ["claude", "codex", "agy", "cursor", "opencode", "omp"])
def test_build_command_differs_with_and_without_model(name):
    provider = registry.get(name)
    bare = provider.build_command(prompt="do the thing")
    with_model = provider.build_command(prompt="do the thing", model="opus")
    assert bare != with_model
    assert "opus" in with_model


@pytest.mark.parametrize(
    "name,effort_value",
    [
        ("claude", "high"),
        ("codex", "high"),
        ("opencode", "high"),
        ("agy", "high"),
        ("omp", "high"),
    ],
)
def test_build_command_differs_with_and_without_effort(name, effort_value):
    provider = registry.get(name)
    bare = provider.build_command(prompt="do the thing")
    with_effort = provider.build_command(prompt="do the thing", effort=effort_value)
    assert bare != with_effort


@pytest.mark.parametrize("name", ["cursor", "ocr"])
def test_effort_is_ignored_by_tools_with_no_effort_concept(name):
    provider = registry.get(name)
    bare = provider.build_command(prompt="do the thing", workdir=".", timeout_seconds=600)
    with_effort = provider.build_command(prompt="do the thing", effort="high", workdir=".", timeout_seconds=600)
    assert bare == with_effort


# ---- per-tool argv shape --------------------------------------------------


def test_claude_argv_uses_stream_json():
    cmd = registry.get("claude").build_command(prompt="hi", model="opus", effort="high")
    assert cmd[0] == "claude"
    assert "--output-format" in cmd and "stream-json" in cmd
    assert "--effort" in cmd and "high" in cmd
    assert cmd[-1] == "hi"


def test_codex_argv_uses_json_and_reasoning_effort_flag():
    cmd = registry.get("codex").build_command(prompt="hi", model="o1", effort="high")
    assert cmd[0] == "codex"
    assert "--json" in cmd
    assert "-c" in cmd and "model_reasoning_effort=high" in cmd
    assert "--dangerously-bypass-approvals-and-sandbox" in cmd


def test_opencode_argv_never_contains_format_json():
    for model in ("", "gpt", "sonnet"):
        for effort in ("", "high"):
            cmd = registry.get("opencode").build_command(prompt="hi", model=model, effort=effort)
            joined = " ".join(cmd)
            assert "--format" not in joined
            assert "json" not in cmd  # no bare "json" value anywhere in argv


def test_opencode_argv_uses_variant_for_effort():
    cmd = registry.get("opencode").build_command(prompt="hi", effort="high")
    assert "--variant" in cmd and "high" in cmd


def test_cursor_binary_is_agent_not_cursor_agent():
    cmd = registry.get("cursor").build_command(prompt="hi")
    assert cmd[0] == "agent"
    assert "--force" in cmd and "--trust" in cmd


def test_omp_argv_uses_thinking_for_effort():
    cmd = registry.get("omp").build_command(prompt="hi", effort="high")
    assert "--thinking" in cmd and "high" in cmd
    assert "--auto-approve" in cmd


def test_ocr_derives_minute_budget_from_outer_second_budget():
    cmd = registry.get("ocr").build_command(prompt="", workdir="/repo", timeout_seconds=600)
    i = cmd.index("--timeout")
    assert cmd[i + 1] == "10"  # 600s / 60


def test_ocr_argv_carries_no_prompt():
    cmd = registry.get("ocr").build_command(prompt="ignored entirely", workdir="/repo", timeout_seconds=120)
    assert "ignored entirely" not in cmd


# ---- exec_spec declarations ------------------------------------------------


def test_pty_tools_are_agy_and_cursor_only():
    from reasona.agent.runner import Mode

    pty_tools = {n for n in registry.names() if registry.get(n).exec_spec.mode is Mode.PTY}
    assert pty_tools == {"agy", "cursor"}


def test_only_opencode_requests_merge_logs():
    merge_tools = {n for n in registry.names() if registry.get(n).exec_spec.merge_logs}
    assert merge_tools == {"opencode"}


# ---- result extraction: real-shaped samples --------------------------------


def test_claude_extract_result_reads_stream_json_result_field():
    raw = "\n".join([
        json.dumps({"type": "assistant", "message": {"content": "..."}}),
        json.dumps({"type": "result", "result": "the answer"}),
        "=== REASONA-AGENT DONE 0 ===",
    ])
    assert registry.get("claude").extract_result(raw) == "the answer"


def test_codex_extract_result_reads_last_agent_message():
    raw = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "thinking"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "final answer"}}),
        json.dumps({"type": "turn.completed"}),
    ])
    assert registry.get("codex").extract_result(raw) == "final answer"


def test_opencode_extract_result_drops_merged_log_lines():
    raw = "\n".join([
        json.dumps({"type": "log", "text": "session.id=ses_123 step=1"}),
        "the real answer, line one",
        json.dumps({"type": "log", "text": "step=2"}),
        "line two",
        "=== REASONA-AGENT DONE 0 ===",
    ])
    result = registry.get("opencode").extract_result(raw)
    assert "session.id" not in result
    assert "step=" not in result
    assert "the real answer, line one" in result
    assert "line two" in result


def test_omp_extract_result_drops_working_status_line():
    raw = "Working...\nthe real answer\n=== REASONA-AGENT DONE 0 ==="
    assert registry.get("omp").extract_result(raw) == "the real answer"


def test_ocr_extract_result_drops_only_the_done_marker():
    raw = '{"status":"ok","comments":[],"failed":[]}\n=== REASONA-AGENT DONE 0 ==='
    assert registry.get("ocr").extract_result(raw) == '{"status":"ok","comments":[],"failed":[]}'


def test_agy_and_cursor_extract_result_strip_done_marker_only():
    raw = "plain text answer\nacross two lines\n=== REASONA-AGENT DONE 0 ==="
    assert registry.get("agy").extract_result(raw) == "plain text answer\nacross two lines"
    assert registry.get("cursor").extract_result(raw) == "plain text answer\nacross two lines"


# ---- result extraction: negative paths -------------------------------------


@pytest.mark.parametrize("name", ["claude", "codex", "opencode", "omp", "ocr", "agy", "cursor"])
def test_extract_result_on_empty_output_returns_empty_string(name):
    assert registry.get(name).extract_result("") == ""


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_extract_result_on_broken_json_returns_empty_string_not_an_exception(name):
    assert registry.get(name).extract_result("{not json at all") == ""


def test_opencode_extract_result_on_broken_json_falls_back_to_the_raw_text():
    # opencode's answer is plain text, not JSON -- only the interleaved
    # `--merge-logs` lines are JSON, so a non-JSON line is kept verbatim
    # rather than treated as a parse failure.
    assert registry.get("opencode").extract_result("{not json at all") == "{not json at all"
