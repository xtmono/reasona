import json
import os

import pytest

from reasona.agent.providers import codex, registry
from reasona.agent.providers.base import (
    Provider,
    SessionExistence,
    SessionNotSupportedError,
    UnknownProviderError,
    redact_json_lines,
)


# ---- registry -----------------------------------------------------------


def test_registry_knows_every_target_tool():
    assert set(registry.names()) == {
        "claude", "codex", "agy", "cursor", "opencode", "omp", "ocr", "muse",
    }


def test_registry_rejects_unknown_provider_name():
    with pytest.raises(UnknownProviderError):
        registry.get("not-a-real-tool")


# ---- argv construction: model/effort presence and absence ---------------


@pytest.mark.parametrize("name", ["claude", "codex", "agy", "cursor", "opencode", "omp", "muse"])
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
        ("cursor", "high"),
        ("muse", "high"),
    ],
)
def test_build_command_differs_with_and_without_effort(name, effort_value):
    provider = registry.get(name)
    bare = provider.build_command(prompt="do the thing")
    with_effort = provider.build_command(prompt="do the thing", effort=effort_value)
    assert bare != with_effort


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


def test_cursor_binary_is_cursor_agent():
    cmd = registry.get("cursor").build_command(prompt="hi")
    assert cmd[0] == "cursor-agent"
    assert "--force" in cmd and "--trust" in cmd


def test_cursor_argv_appends_effort_as_a_model_suffix_not_its_own_flag():
    cmd = registry.get("cursor").build_command(prompt="hi", model="claude-sonnet-5", effort="thinking-high")
    assert "--reasoning-effort" not in cmd
    assert "--effort" not in cmd
    i = cmd.index("--model")
    assert cmd[i + 1] == "claude-sonnet-5-thinking-high"


def test_cursor_argv_uses_bare_effort_as_the_model_when_no_model_is_given():
    cmd = registry.get("cursor").build_command(prompt="hi", effort="thinking-high")
    i = cmd.index("--model")
    assert cmd[i + 1] == "thinking-high"


def test_muse_argv_uses_yolo_json_and_reasoning_effort_flag():
    cmd = registry.get("muse").build_command(prompt="hi", model="m1", effort="high")
    assert cmd[0] == "muse"
    assert "--yolo" in cmd
    assert "--json" in cmd
    i = cmd.index("--reasoning-effort")
    assert cmd[i + 1] == "high"
    assert cmd[-1] == "hi"


def test_muse_argv_carries_no_base_url_flag_when_env_var_is_unset(monkeypatch):
    monkeypatch.delenv("MUSE_BASE_URL", raising=False)
    cmd = registry.get("muse").build_command(prompt="hi")
    assert "--base-url" not in cmd


def test_muse_argv_carries_base_url_flag_only_when_env_var_is_set(monkeypatch):
    monkeypatch.setenv("MUSE_BASE_URL", "https://muse.internal")
    cmd = registry.get("muse").build_command(prompt="hi")
    i = cmd.index("--base-url")
    assert cmd[i + 1] == "https://muse.internal"


def test_omp_argv_uses_thinking_for_effort():
    cmd = registry.get("omp").build_command(prompt="hi", effort="high")
    assert "--thinking" in cmd and "high" in cmd
    assert "--auto-approve" in cmd


def test_ocr_derives_minute_budget_from_outer_second_budget():
    cmd = registry.get("ocr").build_command(prompt="", workdir="/repo", timeout_seconds=600)
    i = cmd.index("--timeout")
    assert cmd[i + 1] == "10"  # 600s / 60


def test_ocr_argv_carries_the_prompt_as_background_text():
    cmd = registry.get("ocr").build_command(prompt="review context here", workdir="/repo", timeout_seconds=120)
    assert "--background" in cmd
    assert "review context here" in cmd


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


def test_muse_extract_result_reads_the_last_terminal_completed_event():
    raw = "\n".join([
        json.dumps({"payload_type": "run.reasoning", "payload": {"text": "thinking"}}),
        json.dumps({"payload_type": "run.terminal.completed", "payload": {"text": "final answer"}}),
    ])
    assert registry.get("muse").extract_result(raw) == "final answer"


# ---- result extraction: negative paths -------------------------------------


@pytest.mark.parametrize("name", ["claude", "codex", "opencode", "omp", "ocr", "agy", "cursor", "muse"])
def test_extract_result_on_empty_output_returns_empty_string(name):
    assert registry.get(name).extract_result("") == ""


@pytest.mark.parametrize("name", ["claude", "codex", "muse"])
def test_extract_result_on_broken_json_returns_empty_string_not_an_exception(name):
    assert registry.get(name).extract_result("{not json at all") == ""


# ---- diagnostic surface for PR 4's marker scan -----------------------------


@pytest.mark.parametrize("name", ["agy", "cursor", "opencode", "omp", "ocr"])
def test_plain_transcript_providers_expose_their_whole_log_as_diagnostic(name):
    # No structure in such a log separates the tool's own words from the
    # role's, and losing a genuine exhaustion marker is the worse of the
    # two failures -- so the default is to keep everything.
    raw = "starting\nERROR: out_of_credits\nthe answer\n=== REASONA-AGENT DONE 1 ==="
    assert registry.get(name).diagnostic_text(raw) == raw


def test_muse_uses_the_default_diagnostic_text_pass_through():
    # `muse`'s log is JSON lines like `claude`/`codex`, but this provider
    # does not yet override `diagnostic_text` to split role- from
    # tool-authored payloads -- the base class's verbatim pass-through
    # applies, same as the plain-transcript providers above.
    raw = "\n".join([
        json.dumps({"payload_type": "run.reasoning", "payload": {"text": "out_of_credits"}}),
        "=== REASONA-AGENT DONE 1 ===",
    ])
    assert registry.get("muse").diagnostic_text(raw) == raw


#: An event type `_DIAGNOSTIC_KEYS` does not name.
_UNNAMED_EVENT_TYPE = "stream_event"

#: One case per `_DIAGNOSTIC_KEYS` row plus one for an unnamed event type:
#: an event carrying every key its row keeps and a `rate limit` under keys
#: no row names, and the exact key set that must come out.
_KEY_CASES = [
    ("system", {
        "type": "system", "subtype": "api_retry", "error": "rate limit exceeded", "error_status": 429,
        "cwd": "/repo", "commands": ["rate limit"], "some_future_field": "rate limit",
    }, {"type", "subtype", "error", "error_status"}),
    ("assistant", {
        "type": "assistant", "error": "rate_limit", "is_api_error_message": True,
        "message": {"content": [{"type": "text", "text": "rate limit"}]},
        "wire_tool_inputs": {"t1": {"new_string": "rate limit"}}, "some_future_field": "rate limit",
    }, {"type", "error", "is_api_error_message"}),
    ("user", {
        "type": "user", "message": {"content": [{"type": "tool_result", "content": "rate limit"}]},
        "tool_use_result": {"originalFile": "rate limit"},
    }, set()),
    ("result_succeeded", {
        "type": "result", "subtype": "success", "is_error": False, "api_error_status": None,
        "terminal_reason": "completed", "result": "rate limit", "errors": ["rate limit"],
        "usage": {"output_tokens": 401}, "some_future_field": "rate limit",
    }, {"type", "subtype", "is_error", "api_error_status", "terminal_reason"}),
    ("result_failed", {
        "type": "result", "subtype": "error_during_execution", "is_error": True, "api_error_status": 429,
        "terminal_reason": "aborted", "result": "usage limit", "errors": ["usage limit"],
        "usage": {"output_tokens": 401}, "some_future_field": "rate limit",
    }, {"type", "subtype", "is_error", "api_error_status", "terminal_reason", "result", "errors"}),
    ("rate_limit_event", {
        "type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}, "some_future_field": "rate limit",
    }, set()),
    ("unnamed_event_type", {
        "type": _UNNAMED_EVENT_TYPE, "subtype": "x", "error": "boom", "errors": ["boom"],
        "event": {"delta": "rate limit"}, "some_future_field": "rate limit",
    }, {"type", "subtype", "error", "errors"}),
]


def _output_keys(event):
    out = registry.get("claude").diagnostic_text(json.dumps(event))
    return {key for line in out.splitlines() for key in json.loads(line)}


@pytest.mark.parametrize(("event", "kept"), [pytest.param(e, k, id=i) for i, e, k in _KEY_CASES])
def test_claude_diagnostic_keys_are_exactly_the_rows_kept_set(event, kept):
    assert _output_keys(event) == kept


def test_claude_diagnostic_keys_have_a_case_per_row_and_no_other():
    from reasona.agent.providers import claude

    assert _UNNAMED_EVENT_TYPE not in claude._DIAGNOSTIC_KEYS
    assert {e["type"] for _, e, _ in _KEY_CASES} - {_UNNAMED_EVENT_TYPE} == set(claude._DIAGNOSTIC_KEYS)


def test_claude_diagnostic_keys_keep_an_api_retrys_error_and_status():
    event = {"type": "system", "subtype": "api_retry", "attempt": 1, "error_status": 429,
             "error": "rate limit exceeded"}
    out = registry.get("claude").diagnostic_text(json.dumps(event))
    assert json.loads(out) == {"type": "system", "subtype": "api_retry", "error_status": 429,
                               "error": "rate limit exceeded"}


def test_claude_diagnostic_keys_keep_a_failed_results_text_and_errors():
    event = {"type": "result", "subtype": "error_during_execution", "is_error": True,
             "result": "Claude AI usage limit reached", "errors": ["No conversation found"]}
    out = json.loads(registry.get("claude").diagnostic_text(json.dumps(event)))
    assert out["result"] == "Claude AI usage limit reached"
    assert out["errors"] == ["No conversation found"]


def test_claude_diagnostic_keys_drop_a_successful_results_text():
    event = {"type": "result", "subtype": "success", "is_error": False, "result": "out_of_credits"}
    out = registry.get("claude").diagnostic_text(json.dumps(event))
    assert "out_of_credits" not in out


@pytest.mark.parametrize("is_error", ["false", "true", 1])
def test_claude_diagnostic_keys_drop_a_results_text_unless_is_error_is_true(is_error):
    # Only a JSON `true` marks a failed `result`; any other truthy value
    # leaves `result` as the role's answer.
    event = {"type": "result", "subtype": "success", "is_error": is_error, "result": "out_of_credits"}
    out = registry.get("claude").diagnostic_text(json.dumps(event))
    assert "out_of_credits" not in out


def test_claude_diagnostic_keys_keep_an_unnamed_types_error_and_drop_its_other_keys():
    event = {"type": _UNNAMED_EVENT_TYPE, "error": "quota exceeded", "event": "rate limit"}
    out = registry.get("claude").diagnostic_text(json.dumps(event))
    assert "quota exceeded" in out
    assert "rate limit" not in out


def test_claude_diagnostic_keys_drop_a_user_event_whole():
    event = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "usage limit"}]}}
    assert registry.get("claude").diagnostic_text(json.dumps(event)) == ""


def test_claude_diagnostic_keys_keep_the_done_marker_and_a_non_json_line_verbatim():
    raw = "\n".join([
        "fatal: something went wrong",
        json.dumps({"type": "user", "message": {"content": "rate limit"}}),
        "=== REASONA-AGENT DONE 0 ===",
    ])
    out = registry.get("claude").diagnostic_text(raw)
    assert out == "fatal: something went wrong\n=== REASONA-AGENT DONE 0 ==="


def test_claude_diagnostic_keys_survive_a_type_that_is_not_a_string():
    event = {"type": ["assistant"], "error": "boom", "message": "rate limit"}
    out = registry.get("claude").diagnostic_text(json.dumps(event))
    assert json.loads(out) == {"type": ["assistant"], "error": "boom"}


def test_claude_diagnostic_text_drops_an_edit_tool_use_results_original_file():
    # The false positive this closes, observed live: a dev role's `Edit`
    # tool call attaches the edited file's FULL PRIOR CONTENT as
    # `tool_use_result.originalFile`, a top-level sibling of `message`. The
    # allowlist drops the `user` event whole, so no key of it is scanned. A dev
    # role editing this project's OWN test suite -- which quotes every
    # exhaustion marker verbatim as fixture data -- carried
    # `marker="out_of_credits"` straight into the scan through this field,
    # even though the dispatch itself finished clean.
    raw = json.dumps({
        "type": "user",
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "File updated."},
        ]},
        "tool_use_result": {
            "filePath": "tests/plan/test_orchestrate.py",
            "oldString": "x = 1", "newString": "x = 2",
            "originalFile": 'marker="out_of_credits"\nrate limit\nquota\n',
        },
    })
    out = registry.get("claude").diagnostic_text(raw)
    assert "out_of_credits" not in out
    assert "rate limit" not in out
    assert "quota" not in out
    assert "File updated." not in out  # message.content is still redacted too
    assert "tests/plan/test_orchestrate.py" not in out  # the whole field is dropped


def test_claude_diagnostic_text_drops_wire_tool_inputs():
    # The false positive this closes, observed live: the CLI attaches
    # `wire_tool_inputs` as a top-level sibling of `message` on an
    # `assistant` event, carrying an Edit tool call's full `old_string`/
    # `new_string` -- a second, unredacted copy of the same tool-call
    # arguments `message.content[].input` already carries (and here
    # already stripped). A dev role's `Edit` on this project's OWN
    # `tests/test_gh_pr.py`, writing a mock fixture whose string literal
    # was `"rate limited"`, carried that literal straight into the scan
    # through this field, even though the dispatch itself finished with a
    # clean `RESULT: PASS`.
    raw = json.dumps({
        "type": "assistant",
        "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Edit", "input": {}},
        ]},
        "wire_tool_inputs": {
            "t1": {
                "file_path": "tests/test_gh_pr.py",
                "old_string": "x = 1",
                "new_string": 'mock.return_value = "rate limited"',
            },
        },
    })
    out = registry.get("claude").diagnostic_text(raw)
    assert "rate limited" not in out
    assert "tests/test_gh_pr.py" not in out  # the whole field is dropped


def test_claude_diagnostic_text_keeps_a_failed_results_own_reason():
    raw = json.dumps({
        "type": "result", "subtype": "error_during_execution",
        "is_error": True, "result": "Claude AI usage limit reached",
    })
    assert "usage limit" in registry.get("claude").diagnostic_text(raw)


@pytest.mark.parametrize("status", ["allowed", "allowed_warning", "rejected"])
def test_claude_diagnostic_text_holds_no_rate_limit_event_line(status):
    # Account telemetry, whatever its status: the verdict is read from the
    # field by `structured_marker()`, and every other key is not diagnostic.
    raw = "\n".join([
        json.dumps({"type": "system", "subtype": "error", "error": "upstream failed"}),
        json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": status, "resetsAt": 1787634600, "rateLimitType": "five_hour",
                "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled",
            },
        }),
    ])
    out = registry.get("claude").diagnostic_text(raw)
    assert "rate_limit_event" not in out
    assert "overage" not in out
    assert "upstream failed" in out  # the CLI's own diagnostics stay


#: `system` events carrying data rather than the CLI's diagnostics: the
#: installed command/skill catalog, the role's own task text, a hook's output.
_SYSTEM_PAYLOAD_EVENTS = [
    # Observed live: a compliance role that ended `VERDICT: PASS` was blocked
    # as rate-limited because a skill's description reads "rate limits".
    {"type": "system", "subtype": "commands_changed", "commands": [
        {"name": "slack", "description": "Handles rate limits (tier/ratelimited/Retry-After)"},
    ]},
    {"type": "system", "subtype": "init", "cwd": "/repo",
     "skills": ["quota-report"], "slash_commands": ["quota-report"], "agents": ["quota"],
     "plugins": [{"name": "quota", "path": "/p/quota"}], "tools": ["mcp__quota__read"],
     "mcp_servers": [{"name": "quota", "status": "connected"}], "terminal_slash_commands": ["quota"]},
    {"type": "system", "subtype": "task_started", "task_id": "t1",
     "description": "Check the rate limit handling"},
    {"type": "system", "subtype": "task_notification", "task_id": "t1", "status": "completed",
     "summary": "Check the rate limit handling"},
    {"type": "system", "subtype": "background_tasks_changed", "tasks": [
        {"task_id": "t1", "description": "Check the rate limit handling"},
    ]},
    {"type": "system", "subtype": "hook_response", "hook_event": "SessionStart", "exit_code": 0,
     "output": "usage limit notes", "stdout": "usage limit notes", "stderr": "usage limit notes"},
]


@pytest.mark.parametrize("event", _SYSTEM_PAYLOAD_EVENTS, ids=lambda e: e["subtype"])
def test_claude_diagnostic_text_drops_a_system_events_payload(event):
    from reasona.agent import dispatch

    out = registry.get("claude").diagnostic_text(json.dumps(event))
    assert dispatch._scan_markers(out) is None
    assert event["subtype"] in out  # the event itself stays


def test_claude_diagnostic_text_keeps_a_system_events_own_diagnostics():
    raw = "\n".join([
        json.dumps({"type": "system", "subtype": "error", "error": "Claude AI usage limit reached"}),
        json.dumps({"type": "system", "subtype": "api_retry", "attempt": 1, "error_status": 429,
                    "error": "rate limit exceeded"}),
    ])
    out = registry.get("claude").diagnostic_text(raw)
    assert "usage limit" in out
    assert "rate limit exceeded" in out


@pytest.mark.parametrize(("result", "kind"), [
    ({"type": "result", "subtype": "success", "is_error": False, "result": "VERDICT: PASS"},
     "COMPLETED"),
    ({"type": "result", "subtype": "error_during_execution", "is_error": True,
      "result": "Claude AI usage limit reached"},
     "MODEL_UNAVAILABLE"),
])
def test_claude_classifies_by_the_result_not_the_command_catalog(tmp_path, result, kind):
    from reasona.agent import dispatch
    from reasona.agent.runner import DONE_MARKER_PREFIX

    log_path = tmp_path / "claude.log"
    log_path.write_text("\n".join([
        json.dumps(_SYSTEM_PAYLOAD_EVENTS[0]),
        json.dumps(result),
        f"{DONE_MARKER_PREFIX} 0 ===",
    ]) + "\n")
    classification = dispatch.classify_dispatch(role="compliance", log_path=log_path, adapter="claude")
    assert classification.kind == dispatch.DispatchKind[kind]


#: An event type and an item type `_DIAGNOSTIC_KEYS` and
#: `_ITEM_DIAGNOSTIC_KEYS` do not name.
_UNNAMED_CODEX_EVENT_TYPE = "turn.retried"
_UNNAMED_CODEX_ITEM_TYPE = "collab_tool_call"


def _codex_item_event(item_type, **item):
    return {
        "type": "item.completed", "thread_id": "t1",
        "item": {"id": "i1", "type": item_type, "text": "rate limit", "error": "quota exceeded", **item},
    }


#: One case per row of each table plus one for an unnamed event type and one
#: for an unnamed item type: an event carrying every key its row keeps and a
#: marker under keys no row names, and the exact JSON that must come out --
#: `None` for a dropped line.
_CODEX_KEY_CASES = [
    ("error", {
        "type": "error", "message": "rate limit exceeded", "code": "quota exceeded",
    }, {"type": "error", "message": "rate limit exceeded"}),
    ("turn.failed", {
        "type": "turn.failed", "thread_id": "t1",
        "error": {"message": "out_of_credits", "code": "quota exceeded"},
    }, {"type": "turn.failed", "error": {"message": "out_of_credits"}}),
    ("thread.started", {
        "type": "thread.started", "thread_id": "rate limit",
    }, {"type": "thread.started"}),
    ("turn.started", {
        "type": "turn.started", "turn_id": "rate limit",
    }, {"type": "turn.started"}),
    ("turn.completed", {
        "type": "turn.completed", "usage": {"input_tokens": 401, "output_tokens": 403},
    }, {"type": "turn.completed"}),
    *[
        (f"{event_type}/error", {
            **_codex_item_event("error", message="rate limit exceeded"), "type": event_type,
        }, {"type": event_type, "item": {"type": "error", "message": "rate limit exceeded"}})
        for event_type in ("item.started", "item.updated", "item.completed")
    ],
    *[
        (f"item.completed/{item_type}", _codex_item_event(item_type), None)
        for item_type in (
            "agent_message", "reasoning", "command_execution", "file_change",
            "patch_apply", "mcp_tool_call", "todo_list", "web_search",
        )
    ],
    ("unnamed_event_type", {
        "type": _UNNAMED_CODEX_EVENT_TYPE, "subtype": "x", "error": "boom", "errors": ["boom"],
        "delta": "rate limit",
    }, {"type": _UNNAMED_CODEX_EVENT_TYPE, "subtype": "x", "error": "boom", "errors": ["boom"]}),
    ("unnamed_item_type", _codex_item_event(_UNNAMED_CODEX_ITEM_TYPE), None),
]


@pytest.mark.parametrize(("event", "kept"), [pytest.param(e, k, id=i) for i, e, k in _CODEX_KEY_CASES])
def test_codex_diagnostic_keys_are_exactly_the_rows_kept_set(event, kept):
    out = registry.get("codex").diagnostic_text(json.dumps(event))
    assert (json.loads(out) if out else None) == kept


def test_codex_diagnostic_keys_have_a_case_per_row_and_no_other():
    from reasona.agent.providers import codex

    assert _UNNAMED_CODEX_EVENT_TYPE not in codex._DIAGNOSTIC_KEYS
    assert _UNNAMED_CODEX_ITEM_TYPE not in codex._ITEM_DIAGNOSTIC_KEYS
    events = {e["type"] for _, e, _ in _CODEX_KEY_CASES}
    items = {e["item"]["type"] for _, e, _ in _CODEX_KEY_CASES if "item" in e}
    assert events - {_UNNAMED_CODEX_EVENT_TYPE} == set(codex._DIAGNOSTIC_KEYS)
    assert items - {_UNNAMED_CODEX_ITEM_TYPE} == set(codex._ITEM_DIAGNOSTIC_KEYS)


def test_codex_diagnostic_keys_drop_an_mcp_tool_calls_error_with_the_item():
    event = _codex_item_event("mcp_tool_call", error={"message": "quota exceeded"})
    assert registry.get("codex").diagnostic_text(json.dumps(event)) == ""


def test_codex_diagnostic_keys_drop_an_unnamed_item_types_error():
    event = _codex_item_event(_UNNAMED_CODEX_ITEM_TYPE, error={"message": "rate limit"})
    assert registry.get("codex").diagnostic_text(json.dumps(event)) == ""


def test_codex_diagnostic_keys_drop_an_item_event_without_an_item_type():
    for item in (None, "rate limit", {"error": "rate limit"}, {"type": ["error"], "message": "rate limit"}):
        event = {"type": "item.completed", "item": item}
        assert registry.get("codex").diagnostic_text(json.dumps(event)) == "", item


def test_codex_diagnostic_keys_drop_a_turn_failed_error_that_is_not_an_object():
    event = {"type": "turn.failed", "error": "rate limit"}
    assert json.loads(registry.get("codex").diagnostic_text(json.dumps(event))) == {"type": "turn.failed"}


def test_codex_diagnostic_keys_keep_the_done_marker_and_a_non_json_line_verbatim():
    raw = "\n".join([
        "fatal: something went wrong",
        json.dumps(_codex_item_event("agent_message")),
        "=== REASONA-AGENT DONE 0 ===",
    ])
    out = registry.get("codex").diagnostic_text(raw)
    assert out == "fatal: something went wrong\n=== REASONA-AGENT DONE 0 ==="


def test_codex_diagnostic_keys_survive_a_type_that_is_not_a_string():
    event = {"type": ["item.completed"], "error": "boom", "message": "rate limit"}
    out = registry.get("codex").diagnostic_text(json.dumps(event))
    assert json.loads(out) == {"type": ["item.completed"], "error": "boom"}


def test_codex_diagnostic_text_drops_agent_text_and_command_output():
    raw = "\n".join([
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "quota"}}),
        json.dumps({"type": "item.completed", "item": {
            "type": "command_execution", "command": "grep -rn rate limit .",
            "aggregated_output": "billing.py: if usage > project.quota:",
        }}),
        json.dumps({"type": "item.completed", "item": {"type": "error", "message": "out_of_credits"}}),
    ])
    out = registry.get("codex").diagnostic_text(raw)
    assert "quota" not in out
    assert "rate limit" not in out
    assert "out_of_credits" in out


def test_codex_diagnostic_text_drops_todo_list_and_web_search_payloads():
    # `todo_list`'s `items` and `web_search`'s `query` are both named in
    # `todo_list` and `web_search` items once kept their payload -- a dev
    # role's own todo text ("add rate limit handling") or search query
    # survived and could be misread as a tool-level marker. The item table
    # drops both event types whole.
    raw = "\n".join([
        json.dumps({"type": "item.completed", "item": {
            "type": "todo_list",
            "items": [{"text": "Add rate limit handling to the client", "completed": False}],
        }}),
        json.dumps({"type": "item.completed", "item": {
            "type": "web_search", "query": "how to raise our quota with the 401 provider",
        }}),
        json.dumps({"type": "item.completed", "item": {"type": "error", "message": "out_of_credits"}}),
    ])
    out = registry.get("codex").diagnostic_text(raw)
    assert "rate limit" not in out
    assert "quota" not in out
    assert "401" not in out
    assert "out_of_credits" in out


@pytest.mark.parametrize("name", ["claude", "codex", "agy", "cursor", "opencode", "omp", "ocr", "muse"])
def test_diagnostic_text_never_raises_on_empty_or_malformed_output(name):
    provider = registry.get(name)
    assert provider.diagnostic_text("") == ""
    assert "{not json at all" in provider.diagnostic_text("{not json at all")


def test_opencode_extract_result_on_broken_json_falls_back_to_the_raw_text():
    # opencode's answer is plain text, not JSON -- only the interleaved
    # `--merge-logs` lines are JSON, so a non-JSON line is kept verbatim
    # rather than treated as a parse failure.
    assert registry.get("opencode").extract_result("{not json at all") == "{not json at all"


# ---- regression: the diagnostic rewrite must not mangle compact JSON ------


def test_redact_json_lines_preserves_compact_json_markers():
    # `redact_json_lines()` re-renders a kept event via `json.dumps()` --
    # its DEFAULT separators insert a space after every colon and comma,
    # and `ensure_ascii` rewrites non-ASCII into `\uXXXX`, neither of which
    # a real CLI (Node's `JSON.stringify`, Rust's `serde_json`) does. A
    # quoted `marker` must read exactly as the log does. These lines are
    # hand-written COMPACT JSON, not built via `json.dumps` (which would
    # already insert the same space and hide the regression).
    lines = {
        # A claude "system" event keeps its `error` field.
        "claude": '{"type":"system","subtype":"error","error":{"message":"사용 한도 초과: rate limit","code":"billing_blocked"}}',
        # A codex `error` item keeps `item.type` and `item.message`, so the
        # whole event is kept unchanged.
        "codex": '{"type":"item.completed","item":{"type":"error","message":"사용 한도 초과: rate limit"}}',
    }
    for adapter, line in lines.items():
        assert redact_json_lines(line, lambda event: event) == line, adapter
        assert registry.get(adapter).diagnostic_text(line) == line, adapter


# ---- structured verdict -------------------------------------------------------


def _rate_limit_event(status, **info):
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": status, **info}})


def test_base_provider_structured_marker_is_none_for_any_input():
    provider = Provider()
    assert provider.structured_marker("") is None
    assert provider.structured_marker("{not json") is None
    assert provider.structured_marker(_rate_limit_event("rejected")) is None


@pytest.mark.parametrize("name", [n for n in registry.names() if n != "claude"])
def test_structured_marker_is_none_for_every_provider_but_claude(name):
    assert registry.get(name).structured_marker(_rate_limit_event("rejected")) is None


@pytest.mark.parametrize("overage", [{"overageStatus": "rejected"}, {"overageStatus": "allowed"}, {}])
def test_claude_structured_marker_names_the_rejected_field_and_value(overage):
    raw = _rate_limit_event("rejected", **overage)
    assert registry.get("claude").structured_marker(raw) == "rate_limit_info.status=rejected"


def test_claude_structured_marker_finds_a_rejected_event_wherever_it_sits():
    raw = "\n".join([
        _rate_limit_event("allowed"),
        json.dumps({"type": "system", "subtype": "init"}),
        "{not json",
        _rate_limit_event("allowed_warning"),
        json.dumps({"type": "rate_limit_event"}),
        _rate_limit_event("rejected"),
        json.dumps({"type": "result", "subtype": "success", "result": "done"}),
    ])
    assert registry.get("claude").structured_marker(raw) == "rate_limit_info.status=rejected"


@pytest.mark.parametrize("status", ["allowed", "allowed_warning"])
def test_claude_structured_marker_skips_every_other_status(status):
    raw = _rate_limit_event(status, overageStatus="rejected", overageDisabledReason="org_level_disabled")
    assert registry.get("claude").structured_marker(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{not json at all",
        json.dumps({"type": "rate_limit_event"}),
        json.dumps({"type": "rate_limit_event", "rate_limit_info": "rejected"}),
        json.dumps({"type": "rate_limit_event", "rate_limit_info": {}}),
        json.dumps({"type": "result", "rate_limit_info": {"status": "rejected"}}),
        json.dumps(["rate_limit_event"]),
    ],
    ids=["empty", "malformed", "no-info", "info-not-a-dict", "no-status", "other-event-type", "not-an-object"],
)
def test_claude_structured_marker_is_none_and_never_raises_on_unusable_input(raw):
    assert registry.get("claude").structured_marker(raw) is None


_CREDITS_TEXT = "Your workspace is out of credits. Add credits to continue."

#: The two top-level shapes `codex` reports an exhausted workspace in, as the
#: field `structured_marker()` names and the event carrying it. The third, an
#: `error` item, reads once per event type in `codex._ITEM_EVENTS`.
_CODEX_CREDIT_FIELDS = [
    pytest.param("message", {"type": "error", "message": _CREDITS_TEXT}, id="error"),
    pytest.param(
        "error.message", {"type": "turn.failed", "error": {"message": _CREDITS_TEXT}}, id="turn.failed",
    ),
]


def _codex_error_item_event(event_type, message=_CREDITS_TEXT):
    return {"type": event_type, "item": {"id": "i1", "type": "error", "message": message}}


@pytest.mark.parametrize(("field", "event"), _CODEX_CREDIT_FIELDS)
def test_codex_structured_marker_names_the_field_and_quotes_the_text(field, event):
    assert registry.get("codex").structured_marker(json.dumps(event)) == f"{field}={_CREDITS_TEXT}"


@pytest.mark.parametrize("event_type", codex._ITEM_EVENTS)
def test_codex_structured_marker_reads_an_error_item_in_every_item_event(event_type):
    raw = json.dumps(_codex_error_item_event(event_type))
    assert registry.get("codex").structured_marker(raw) == f"item.message={_CREDITS_TEXT}"


#: project-e plan 66 pr-18 (2026-10-13): the turn failed before its first message.
_CAPACITY_TEXT = "Selected model is at capacity. Please try a different model."


@pytest.mark.parametrize(("field", "event"), [
    pytest.param("message", {"type": "error", "message": _CAPACITY_TEXT}, id="error"),
    pytest.param("error.message", {"type": "turn.failed", "error": {"message": _CAPACITY_TEXT}}, id="turn.failed"),
])
def test_codex_capacity_marker_names_the_field_and_quotes_the_text(field, event):
    assert registry.get("codex").capacity_marker(json.dumps(event)) == f"{field}={_CAPACITY_TEXT}"


def test_codex_capacity_is_not_an_exhausted_account():
    raw = json.dumps({"type": "turn.failed", "error": {"message": _CAPACITY_TEXT}})
    assert registry.get("codex").structured_marker(raw) is None


def test_codex_capacity_marker_skips_a_report_its_turn_recovered_from():
    raw = "\n".join(json.dumps(e) for e in [
        {"type": "turn.started"},
        {"type": "error", "message": _CAPACITY_TEXT},
        {"type": "turn.completed"},
    ])
    assert registry.get("codex").capacity_marker(raw) is None


@pytest.mark.parametrize("event", [
    pytest.param({"type": "error", "message": "the sandbox pool is at capacity"}, id="capacity-of-something-else"),
    pytest.param({"type": "error", "message": _CREDITS_TEXT}, id="out-of-credits"),
    pytest.param({"type": "item.completed", "item": {"type": "agent_message", "text": _CAPACITY_TEXT}}, id="role-text"),
    pytest.param({"type": "error", "message": 529}, id="not-a-string"),
])
def test_codex_capacity_marker_skips_what_is_not_the_cli_own_capacity_report(event):
    assert registry.get("codex").capacity_marker(json.dumps(event)) is None


#: project-e plan 53 pr-7 (2026-09-03): ten `api_retry` events, then this result.
#: Its `result` text was read as the reviewer's answer.
_CLAUDE_OVERLOADED = {
    "type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
    "api_error_status": 529,
    "result": "API Error: 529 Overloaded. This is a server-side issue, usually temporary.",
}


def test_claude_capacity_marker_reads_an_overloaded_result():
    raw = "\n".join(json.dumps(e) for e in [
        {"type": "system", "subtype": "api_retry", "attempt": 10, "error_status": 529, "error": "overloaded"},
        _CLAUDE_OVERLOADED,
    ])
    assert registry.get("claude").capacity_marker(raw) == "api_error_status=529"


@pytest.mark.parametrize("events", [
    pytest.param([dict(_CLAUDE_OVERLOADED, api_error_status=429)], id="session-limit"),
    pytest.param([dict(_CLAUDE_OVERLOADED, api_error_status=401)], id="auth"),
    pytest.param([dict(_CLAUDE_OVERLOADED, is_error=False)], id="not-an-error"),
    pytest.param([dict(_CLAUDE_OVERLOADED, api_error_status="529")], id="status-is-text"),
    pytest.param(
        [{"type": "system", "subtype": "api_retry", "attempt": 3, "error_status": 529, "error": "overloaded"},
         {"type": "result", "subtype": "success", "is_error": False, "result": "VERDICT: PASS"}],
        id="retried-and-answered",
    ),
    pytest.param(
        [_CLAUDE_OVERLOADED, {"type": "result", "subtype": "success", "is_error": False, "result": "VERDICT: PASS"}],
        id="a-later-turn-answered",
    ),
    pytest.param(
        [{"type": "result", "subtype": "success", "is_error": False, "result": _CLAUDE_OVERLOADED["result"]}],
        id="role-quotes-the-error",
    ),
], )
def test_claude_capacity_marker_skips_what_is_not_an_overloaded_last_result(events):
    raw = "\n".join(json.dumps(e) for e in events)
    assert registry.get("claude").capacity_marker(raw) is None


# ---- every turn's answer ------------------------------------------------------

def _claude_result(text, *, is_error=False, **extra):
    return {"type": "result", "subtype": "success", "is_error": is_error, "result": text, **extra}


def test_claude_answers_are_every_turn_text_oldest_first():
    """project-d plan 07 pr-21: the review, then two notes that a
    background wait had ended. Each turn ends on its own `result`."""
    raw = "\n".join(json.dumps(e) for e in [
        {"type": "system", "subtype": "init"},
        _claude_result("MUST_FIX:\n\nADVISORY:\n"),
        _claude_result("The background wait ended. The review stands."),
        _claude_result(""),
    ])
    assert registry.get("claude").answers(raw) == [
        "MUST_FIX:\n\nADVISORY:\n", "The background wait ended. The review stands.",
    ]


def test_claude_answers_leave_out_a_turn_that_ended_in_error():
    raw = "\n".join(json.dumps(e) for e in [
        _claude_result("API Error: 529 Overloaded.", is_error=True, api_error_status=529),
        _claude_result("VERDICT: PASS"),
    ])
    assert registry.get("claude").answers(raw) == ["VERDICT: PASS"]


@pytest.mark.parametrize("name", ["agy", "codex", "cursor", "muse", "omp", "opencode"])
def test_a_provider_of_one_turn_answers_with_its_result(name):
    provider = registry.get(name)
    raw = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "VERDICT: PASS"}})
    only = provider.extract_result(raw)
    assert provider.answers(raw) == ([only] if only.strip() else [])
    assert provider.answers("") == []


@pytest.mark.parametrize("raw", ["", "{not json at all", json.dumps(["error"]), '{"type":"result","is_err'])
def test_claude_answers_are_empty_and_never_raise_on_unusable_input(raw):
    assert registry.get("claude").answers(raw) == []


# ---- a rejected credential ------------------------------------------------------

def test_claude_auth_marker_reads_a_rejected_credential():
    """project-d plan 01 pr-19 (2026-09-23)."""
    raw = json.dumps(_claude_result(
        "Failed to authenticate. API Error: 401 OAuth access token has been revoked.",
        is_error=True, api_error_status=401,
    ))
    assert registry.get("claude").auth_marker(raw) == "api_error_status=401"


@pytest.mark.parametrize("events", [
    pytest.param([_claude_result("API Error: 529 Overloaded.", is_error=True, api_error_status=529)], id="overloaded"),
    pytest.param([_claude_result("session limit", is_error=True, api_error_status=429)], id="session-limit"),
    pytest.param([_claude_result("the server answers 401", api_error_status=401)], id="not-an-error"),
    pytest.param([_claude_result("x", is_error=True, api_error_status="401")], id="status-is-text"),
    pytest.param(
        [_claude_result("x", is_error=True, api_error_status=401), _claude_result("VERDICT: PASS")],
        id="a-later-turn-answered",
    ),
])
def test_claude_auth_marker_skips_what_is_not_a_rejected_last_result(events):
    raw = "\n".join(json.dumps(e) for e in events)
    assert registry.get("claude").auth_marker(raw) is None


@pytest.mark.parametrize("name", ["agy", "codex", "cursor", "muse", "ocr", "omp", "opencode"])
def test_a_provider_with_no_typed_auth_report_has_no_auth_marker(name):
    raw = json.dumps(_claude_result("x", is_error=True, api_error_status=401))
    assert registry.get(name).auth_marker(raw) is None


@pytest.mark.parametrize("raw", ["", "{not json at all", json.dumps(["error"]), '{"type":"result","is_err'])
def test_claude_auth_marker_is_none_and_never_raises_on_unusable_input(raw):
    assert registry.get("claude").auth_marker(raw) is None


# ---- a turn the CLI itself reports as failed ----------------------------------

#: project-d plan 01 pr-19 (2026-09-23): this was read as dev's report of
#: its fix.
_CLAUDE_REVOKED = {
    "type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
    "api_error_status": 401,
    "result": "Failed to authenticate. API Error: 401 OAuth access token has been revoked.",
}
_CLAUDE_ANSWER = {"type": "result", "subtype": "success", "is_error": False, "result": "- fixed: src/a.rs:10 foo"}


def test_claude_failed_turn_is_the_error_its_last_result_reports():
    raw = json.dumps(_CLAUDE_REVOKED)
    assert registry.get("claude").failed_turn(raw) == _CLAUDE_REVOKED["result"]


def test_claude_failed_turn_falls_back_to_the_subtype_when_the_result_has_no_text():
    raw = json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True})
    assert registry.get("claude").failed_turn(raw) == "error_during_execution"


@pytest.mark.parametrize("events", [
    pytest.param([_CLAUDE_ANSWER], id="answered"),
    pytest.param([_CLAUDE_REVOKED, _CLAUDE_ANSWER], id="a-later-turn-answered"),
    pytest.param([{"type": "assistant", "error": "server_error"}], id="no-result"),
    pytest.param([dict(_CLAUDE_ANSWER, is_error="true")], id="flag-is-text"),
])
def test_claude_failed_turn_is_none_when_the_last_result_is_an_answer(events):
    raw = "\n".join(json.dumps(e) for e in events)
    assert registry.get("claude").failed_turn(raw) is None


_CODEX_PROGRESS = {"type": "item.completed", "item": {"type": "agent_message", "text": "I will compare the references."}}
_CODEX_FAILED = {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}}


def test_codex_failed_turn_is_the_error_the_last_turn_ended_on():
    raw = "\n".join(json.dumps(e) for e in [{"type": "turn.started"}, _CODEX_PROGRESS, _CODEX_FAILED])
    assert registry.get("codex").failed_turn(raw) == "stream disconnected before completion"


@pytest.mark.parametrize("events", [
    pytest.param([{"type": "turn.started"}, _CODEX_PROGRESS, {"type": "turn.completed"}], id="completed"),
    pytest.param(
        [{"type": "turn.started"}, _CODEX_FAILED, {"type": "turn.started"}, _CODEX_PROGRESS, {"type": "turn.completed"}],
        id="a-later-turn-completed",
    ),
    pytest.param([{"type": "turn.started"}, {"type": "error", "message": "Reconnecting... 2/5"}, {"type": "turn.completed"}],
                 id="recovered-error"),
    pytest.param([{"type": "turn.started"}, _CODEX_PROGRESS], id="log-ends-inside-the-turn"),
])
def test_codex_failed_turn_is_none_unless_the_last_turn_failed(events):
    raw = "\n".join(json.dumps(e) for e in events)
    assert registry.get("codex").failed_turn(raw) is None


def test_codex_failed_turn_names_a_failure_that_carries_no_message():
    raw = json.dumps({"type": "turn.failed", "error": "boom"})
    assert registry.get("codex").failed_turn(raw) == "turn.failed"


@pytest.mark.parametrize("name", ["agy", "cursor", "muse", "ocr", "omp", "opencode"])
def test_a_plain_transcript_provider_reports_no_failed_turn(name):
    raw = "\n".join(json.dumps(e) for e in [_CLAUDE_REVOKED, _CODEX_FAILED])
    assert registry.get(name).failed_turn(raw) is None


@pytest.mark.parametrize("name", ["claude", "codex"])
@pytest.mark.parametrize("raw", ["", "{not json at all", json.dumps(["error"]), '{"type":"turn.fai'])
def test_failed_turn_is_none_and_never_raises_on_unusable_input(name, raw):
    assert registry.get(name).failed_turn(raw) is None


@pytest.mark.parametrize("name", ["agy", "cursor", "muse", "ocr", "omp", "opencode"])
def test_a_provider_with_no_measured_capacity_report_has_no_capacity_marker(name):
    raw = f"{_CAPACITY_TEXT}\n{_CLAUDE_OVERLOADED['result']}\n"
    assert registry.get(name).capacity_marker(raw) is None


@pytest.mark.parametrize("name", ["claude", "codex"])
@pytest.mark.parametrize("raw", ["", "{not json at all", json.dumps(["error"]), '{"type":"result","is_err'])
def test_capacity_marker_is_none_and_never_raises_on_unusable_input(name, raw):
    assert registry.get(name).capacity_marker(raw) is None


def test_codex_item_events_are_rows_of_the_event_table():
    assert set(codex._ITEM_EVENTS) <= set(codex._DIAGNOSTIC_KEYS)


@pytest.mark.parametrize("text", ["OUT OF CREDITS", "Out Of Credits."])
def test_codex_structured_marker_matches_the_phrase_case_insensitively(text):
    raw = json.dumps({"type": "error", "message": text})
    assert registry.get("codex").structured_marker(raw) == f"message={text}"


def test_codex_structured_marker_returns_the_first_field_in_log_order():
    raw = "\n".join([
        json.dumps({"type": "error", "message": "Under-development features enabled"}),
        json.dumps({"type": "turn.failed", "error": {"message": _CREDITS_TEXT}}),
        json.dumps({"type": "error", "message": "out of credits, again"}),
    ])
    assert registry.get("codex").structured_marker(raw) == f"error.message={_CREDITS_TEXT}"


def test_codex_structured_marker_skips_an_error_item_in_an_unnamed_event_type():
    assert "item.retried" not in codex._DIAGNOSTIC_KEYS
    raw = json.dumps(_codex_error_item_event("item.retried"))
    assert registry.get("codex").structured_marker(raw) is None


@pytest.mark.parametrize("item_type", ["agent_message", "command_execution", "mcp_tool_call", "collab_tool_call"])
def test_codex_structured_marker_skips_an_item_that_is_not_an_error(item_type):
    event = {"type": "item.completed", "item": {
        "type": item_type, "text": _CREDITS_TEXT, "message": _CREDITS_TEXT,
        "aggregated_output": _CREDITS_TEXT, "error": {"message": _CREDITS_TEXT},
    }}
    assert registry.get("codex").structured_marker(json.dumps(event)) is None


@pytest.mark.parametrize("event_type", ["thread.started", "turn.started", "turn.completed", "turn.retried"])
def test_codex_structured_marker_skips_every_other_event_type(event_type):
    event = {"type": event_type, "message": _CREDITS_TEXT, "error": {"message": _CREDITS_TEXT}}
    assert registry.get("codex").structured_marker(json.dumps(event)) is None


@pytest.mark.parametrize("value", [401, ["out of credits"], None, {"text": "out of credits"}, True])
def test_codex_structured_marker_skips_a_field_that_is_not_a_string(value):
    events = [
        {"type": "error", "message": value},
        {"type": "turn.failed", "error": {"message": value}},
        _codex_error_item_event("item.completed", message=value),
    ]
    assert registry.get("codex").structured_marker("\n".join(json.dumps(e) for e in events)) is None


@pytest.mark.parametrize("event", [
    {"type": "turn.failed"},
    {"type": "turn.failed", "error": _CREDITS_TEXT},
    {"type": "turn.failed", "error": ["out of credits"]},
    {"type": "item.completed"},
    {"type": "item.completed", "item": _CREDITS_TEXT},
    {"type": "item.completed", "item": {"type": ["error"], "message": _CREDITS_TEXT}},
    {"type": ["error"], "message": _CREDITS_TEXT},
], ids=[
    "no-error", "error-is-text", "error-is-a-list", "no-item", "item-is-text", "item-type-is-a-list",
    "event-type-is-a-list",
])
def test_codex_structured_marker_skips_a_shape_that_is_not_the_cli_own_report(event):
    assert registry.get("codex").structured_marker(json.dumps(event)) is None


@pytest.mark.parametrize("message", ["credits", "capacity", "the sandbox pool is at capacity"])
def test_codex_structured_marker_does_not_match_a_neighbouring_text(message):
    raw = json.dumps({"type": "error", "message": message})
    assert registry.get("codex").structured_marker(raw) is None


@pytest.mark.parametrize("raw", ["", "{not json at all", json.dumps(["error"]), '{"type":"error","message":"out of cred'])
def test_codex_structured_marker_is_none_and_never_raises_on_unusable_input(raw):
    assert registry.get("codex").structured_marker(raw) is None


@pytest.mark.parametrize("name", [n for n in registry.names() if n != "codex"])
def test_structured_marker_ignores_a_codex_shaped_report_for_every_provider_but_codex(name):
    raw = "\n".join(json.dumps(e) for e in [
        {"type": "error", "message": _CREDITS_TEXT},
        _codex_error_item_event("item.completed"),
    ])
    assert registry.get(name).structured_marker(raw) is None


# ---- session support declaration -------------------------------------------


def test_supports_session_is_false_only_for_ocr():
    exempt = {n for n in registry.names() if not registry.get(n).supports_session}
    assert exempt == {"ocr"}


def test_warmup_required_is_false_only_for_claude_ocr_and_muse():
    # `claude` and `muse` both generate their id locally; `ocr` has no
    # session concept at all -- none of the three goes through a warmup
    # dispatch to obtain one.
    exempt = {n for n in registry.names() if not registry.get(n).warmup_required}
    assert exempt == {"claude", "ocr", "muse"}


def test_session_model_swappable_is_opt_in_and_only_claude_has_opted_in():
    # Every provider's `build_command` happens to emit its model flag
    # independently of its resume flag, so argv shape alone would let all of
    # them in. That is not the bar: the tool has to be observed HONORING the
    # new model rather than replaying the one its conversation was created
    # with, and only `claude` has been. Adding a name here means that check
    # was done -- never that the argv looked right.
    swappable = {n for n in registry.names() if registry.get(n).session_model_swappable}
    assert swappable == {"claude"}


def test_a_provider_that_cannot_hold_a_session_is_never_marked_swappable():
    """`ocr` re-diffs the repository on every dispatch. A model swap on a
    conversation it does not have is a contradiction, not a no-op."""
    for name in registry.names():
        provider = registry.get(name)
        if not provider.supports_session:
            assert not provider.session_model_swappable, name


# ---- session flags: cycle argv, one form per tool --------------------------


@pytest.mark.parametrize(
    "name,flag",
    [
        ("agy", "--conversation"),
        ("cursor", "--resume"),
        ("opencode", "--session"),
        ("omp", "--resume"),
        ("muse", "--session-id"),
    ],
)
def test_cycle_argv_carries_session_in_its_own_flag(name, flag):
    provider = registry.get(name)
    bare = provider.build_command(prompt="hi")
    resumed = provider.build_command(prompt="hi", session_id="sid-123")
    assert flag not in bare
    i = resumed.index(flag)
    assert resumed[i + 1] == "sid-123"


def test_codex_cycle_argv_uses_resume_subcommand_not_a_flag():
    bare = registry.get("codex").build_command(prompt="hi", model="o1", effort="high")
    resumed = registry.get("codex").build_command(
        prompt="hi", model="o1", effort="high", session_id="thread-abc"
    )
    assert "resume" not in bare
    assert bare[0:2] == ["codex", "exec"]
    assert resumed[0:3] == ["codex", "exec", "resume"]
    assert "thread-abc" in resumed
    assert resumed.index("thread-abc") == len(resumed) - 2  # right before the prompt
    assert resumed[-1] == "hi"


def test_claude_emits_session_id_flag_on_creation_and_resume_flag_on_continuation():
    provider = registry.get("claude")
    created = provider.build_command(prompt="hi", session_id="sid-1", new_session=True)
    continued = provider.build_command(prompt="hi", session_id="sid-1", new_session=False)
    assert "--session-id" in created and "sid-1" in created
    assert "--resume" not in created
    assert "--resume" in continued and "sid-1" in continued
    assert "--session-id" not in continued


def test_claude_bare_argv_carries_no_session_flag_at_all():
    cmd = registry.get("claude").build_command(prompt="hi")
    assert "--session-id" not in cmd
    assert "--resume" not in cmd


# ---- session flags: negative paths ------------------------------------------


def test_claude_never_emits_both_session_id_and_resume_in_one_argv():
    for new_session in (True, False):
        cmd = registry.get("claude").build_command(
            prompt="hi", session_id="sid-1", new_session=new_session
        )
        assert not ({"--session-id", "--resume"} <= set(cmd))


def test_ocr_rejects_a_session_id_instead_of_dropping_it():
    with pytest.raises(SessionNotSupportedError):
        registry.get("ocr").build_command(
            prompt="ignored", workdir="/repo", timeout_seconds=120, session_id="sid-1"
        )


#: The exact tokens each provider inserts into `with_session`'s argv for a
#: continuation with `session_id="sid-1"`, in insertion order -- used below
#: to strip precisely those tokens and assert the remainder is
#: byte-for-byte (and order-for-order) identical to the bare argv, rather
#: than the weaker "still a subset" check a stray reordering or duplicate
#: flag could slip past.
_SESSION_TOKENS = {
    "claude": ["--resume", "sid-1"],
    "codex": ["resume", "sid-1"],
    "agy": ["--conversation", "sid-1"],
    "cursor": ["--resume", "sid-1"],
    "opencode": ["--session", "sid-1"],
    "omp": ["--resume", "sid-1"],
    "muse": ["--session-id", "sid-1"],
}


@pytest.mark.parametrize("name", ["claude", "codex", "agy", "cursor", "opencode", "omp", "muse"])
def test_non_session_flags_are_unchanged_when_a_session_id_is_added(name):
    # This unit adds arguments to an argv; it must not change any existing
    # model/effort/approval-bypass/output-format flag, or their order.
    provider = registry.get(name)
    bare = provider.build_command(prompt="hi", model="m", effort="high")
    with_session = provider.build_command(
        prompt="hi", model="m", effort="high", session_id="sid-1"
    )
    stripped = list(with_session)
    for token in _SESSION_TOKENS[name]:
        stripped.remove(token)  # first occurrence only -- exactly one inserted token per name
    assert stripped == bare


# ---- warmup argv -------------------------------------------------------------


def test_codex_warmup_argv_matches_a_first_cycle_dispatch_and_has_no_resume_or_dash_o():
    cmd = registry.get("codex").build_warmup_command(prompt="warmup", model="o1")
    assert "resume" not in cmd
    assert "-o" not in cmd
    assert cmd[-1] == "warmup"


def test_agy_warmup_argv_carries_no_conversation_flag_but_does_stream_json():
    # The cycle argv is plain text; only the warmup dispatch needs
    # `--output-format stream-json` to put `conversation_id` on stdout for
    # PR 2 to parse -- so a delegation to `build_command` (which never
    # builds this flag) would silently produce an unparseable warmup.
    cmd = registry.get("agy").build_warmup_command(prompt="warmup")
    assert "--conversation" not in cmd
    assert "warmup" in cmd
    assert "--output-format" in cmd and "stream-json" in cmd


def test_omp_warmup_argv_carries_no_resume_flag_but_does_mode_json():
    # Same shape of bug as `agy` above: `--mode json` is what puts the
    # leading `{"type":"session",...}` event on stdout for PR 2 to parse,
    # and only the warmup dispatch needs it.
    cmd = registry.get("omp").build_warmup_command(prompt="warmup")
    assert "--resume" not in cmd
    assert cmd[-1] == "warmup"
    assert "--mode" in cmd and "json" in cmd


def test_opencode_warmup_argv_carries_neither_session_nor_format_json():
    cmd = registry.get("opencode").build_warmup_command(prompt="warmup", effort="high")
    joined = " ".join(cmd)
    assert "--session" not in cmd
    assert "--format" not in joined
    assert "json" not in cmd


def test_cursor_warmup_argv_is_the_create_chat_command_not_a_prompt_dispatch():
    cmd = registry.get("cursor").build_warmup_command()
    assert cmd == ["cursor-agent", "create-chat"]


@pytest.mark.parametrize("name", ["claude", "ocr", "muse"])
def test_claude_ocr_and_muse_have_no_warmup_dispatch(name):
    # `claude` and `muse` generate their id locally; `ocr` has no session
    # concept at all -- none of the three goes through a warmup prompt
    # dispatch.
    with pytest.raises(NotImplementedError):
        registry.get(name).build_warmup_command(prompt="warmup")


# ---- session_exists(): base default and the providers with no probe -------
# (docs/plans/09-session-liveness.md PR 2)


def test_base_provider_answers_not_known_and_never_raises():
    assert Provider().session_exists("sess-1", created_in="/some/dir") is SessionExistence.NOT_KNOWN


def test_base_provider_gap_names_the_missing_probe():
    assert "no session probe implemented" in Provider().session_gap("sess-1", created_in="/some/dir")


def test_session_supporting_providers_other_than_claude_and_codex_are_exactly_the_named_five():
    """Post-condition first, per docs/plans/09-session-liveness.md's "Session
    layouts for the remaining providers": the set derived from the registry
    must equal that paragraph's own enumeration before the second assertion
    (that each one answers "not known") means anything -- a provider
    registered later, and not yet named there, must fail HERE rather than
    silently pass the second check by inheriting the base default."""
    base_answer_providers = {
        name for name in registry.names()
        if registry.get(name).supports_session and name not in ("claude", "codex")
    }
    assert base_answer_providers == {"agy", "cursor", "muse", "omp", "opencode"}


def test_ocr_is_excluded_one_step_before_any_probe_is_reached():
    assert registry.get("ocr").supports_session is False


@pytest.mark.parametrize("name", ["agy", "cursor", "muse", "omp", "opencode"])
def test_each_provider_with_no_probe_of_its_own_answers_not_known(name):
    assert registry.get(name).session_exists("sess-1", created_in="/some/dir") is SessionExistence.NOT_KNOWN


# ---- session_exists(): claude ----------------------------------------------


_PROJECT_KEY_TABLE = [
    # (cwd, expected project key) -- docs/plans/09-session-liveness.md's own
    # "The `claude` project key" table, `<user>` filled in as `alice`.
    (
        "/Users/alice/repository/reasona/.worktrees/04-ship-plan/worktree/pr-1",
        "-Users-alice-repository-reasona--worktrees-04-ship-plan-worktree-pr-1",
    ),
    (
        "/Users/alice/repository/reasona/.reasona/log/plan/07-contract-gate/review-worktrees/review-1",
        "-Users-alice-repository-reasona--reasona-log-plan-07-contract-gate-review-worktrees-review-1",
    ),
    (
        "/Users/alice/repository/reasona/.worktrees/09-session-liveness/_run",
        "-Users-alice-repository-reasona--worktrees-09-session-liveness--run",
    ),
]


@pytest.mark.parametrize("cwd, expected_key", _PROJECT_KEY_TABLE)
def test_claude_session_exists_reports_present_under_the_tabulated_project_key(tmp_path, monkeypatch, cwd, expected_key):
    """Asserted against the EXACT project key the plan tabulates, not just
    "some directory" -- a slash-only transform (missing the dot/underscore
    rewrite) would derive a different directory, find nothing there, and
    silently read as a missing conversation instead of failing this test."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    project_dir = tmp_path / "projects" / expected_key
    project_dir.mkdir(parents=True)
    (project_dir / "sess-1.jsonl").write_text("{}\n")

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.PRESENT


def test_claude_session_exists_reports_absent_when_the_project_directory_exists_but_the_file_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    (tmp_path / "projects" / expected_key).mkdir(parents=True)

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.ABSENT


def _linked_worktree(tmp_path):
    """project-e's layout: `.worktrees` a symlink onto another volume. Returns the
    unit cwd as dispatched (through the link), and the project directories
    keyed by its real path and by the link path as written."""
    from reasona.agent.providers import claude

    (tmp_path / "volume" / "worktrees").mkdir(parents=True)
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / ".worktrees").symlink_to(tmp_path / "volume" / "worktrees")
    cwd = str(tmp_path / "repo" / ".worktrees" / "65-1-plan" / "pr-42")
    projects = tmp_path / "cfg" / "projects"
    real_dir = projects / claude._encode_project_key(os.path.realpath(cwd))
    link_dir = projects / claude._encode_project_key(cwd)
    assert real_dir != link_dir
    return cwd, real_dir, link_dir


@pytest.mark.parametrize("stored_under", ["real", "link"])
def test_claude_session_exists_finds_a_conversation_through_a_symlinked_cwd(tmp_path, monkeypatch, stored_under):
    """`claude` keys a conversation by its cwd's real path; one stored before
    the directory became a link sits under the path as written."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    cwd, real_dir, link_dir = _linked_worktree(tmp_path)
    home = real_dir if stored_under == "real" else link_dir
    home.mkdir(parents=True)
    (home / "sess-1.jsonl").write_text("{}\n")

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.PRESENT


@pytest.mark.parametrize("dirs", ["both", "real-only"])
def test_claude_session_exists_reports_absent_through_a_symlinked_cwd(tmp_path, monkeypatch, dirs):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    cwd, real_dir, link_dir = _linked_worktree(tmp_path)
    real_dir.mkdir(parents=True)
    if dirs == "both":
        link_dir.mkdir(parents=True)

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.ABSENT


def test_claude_session_exists_reports_not_known_when_neither_symlink_key_has_a_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    cwd, _real_dir, _link_dir = _linked_worktree(tmp_path)
    (tmp_path / "cfg" / "projects").mkdir(parents=True)

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.NOT_KNOWN


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the directory mode this test relies on")
def test_claude_session_exists_reports_not_known_when_one_symlink_key_is_unreadable(tmp_path, monkeypatch):
    """음성 -- an unreadable directory may hold the conversation."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    cwd, real_dir, link_dir = _linked_worktree(tmp_path)
    real_dir.mkdir(parents=True)
    link_dir.mkdir(parents=True)
    link_dir.chmod(0o000)
    try:
        assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.NOT_KNOWN
    finally:
        link_dir.chmod(0o700)


# ---- context_tokens(): claude ---------------------------------------------


def _usage_event(prompt, written, read, answer, *, sidechain=False):
    """One transcript line for an API call, each usage field distinct so a
    sum that drops one of them fails."""
    event = {
        "type": "assistant",
        "message": {"id": f"msg-{prompt}", "usage": {
            "input_tokens": prompt, "cache_creation_input_tokens": written,
            "cache_read_input_tokens": read, "output_tokens": answer,
        }},
    }
    if sidechain:
        event["isSidechain"] = True
    return event


def _compact_boundary(post_tokens):
    return {"type": "system", "subtype": "compact_boundary",
            "compactMetadata": {"trigger": "manual", "preTokens": 400_000, "postTokens": post_tokens}}


def _write_transcript(tmp_path, monkeypatch, events, *, session_id="sess-1"):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    project_dir = tmp_path / "projects" / expected_key
    project_dir.mkdir(parents=True)
    lines = [json.dumps(e) for e in events] + ["not json"]
    (project_dir / f"{session_id}.jsonl").write_text("\n".join(lines) + "\n")
    return cwd


def test_claude_context_tokens_is_the_last_calls_prompt_and_answer(tmp_path, monkeypatch):
    cwd = _write_transcript(tmp_path, monkeypatch, [
        {"type": "user", "message": {"content": "fix it"}},
        _usage_event(1, 2_000, 30_000, 400),
        _usage_event(3, 5_000, 300_000, 700),
    ])

    assert registry.get("claude").context_tokens("sess-1", created_in=cwd) == 305_703


def test_claude_context_tokens_after_a_compaction_is_what_it_left(tmp_path, monkeypatch):
    cwd = _write_transcript(tmp_path, monkeypatch, [_usage_event(3, 5_000, 390_000, 700), _compact_boundary(12_000)])

    assert registry.get("claude").context_tokens("sess-1", created_in=cwd) == 12_000


def test_claude_context_tokens_reads_a_call_made_after_the_compaction(tmp_path, monkeypatch):
    cwd = _write_transcript(tmp_path, monkeypatch, [
        _usage_event(3, 5_000, 390_000, 700), _compact_boundary(12_000), _usage_event(2, 70_000, 10_000, 90),
    ])

    assert registry.get("claude").context_tokens("sess-1", created_in=cwd) == 80_092


def test_claude_context_tokens_ignores_a_subagents_calls(tmp_path, monkeypatch):
    """음성 -- a subagent's own context is not the conversation's."""
    cwd = _write_transcript(tmp_path, monkeypatch, [
        _usage_event(3, 5_000, 200_000, 700), _usage_event(1, 1_000, 500_000, 10, sidechain=True),
    ])

    assert registry.get("claude").context_tokens("sess-1", created_in=cwd) == 205_703


def test_claude_context_tokens_is_unknown_without_a_call(tmp_path, monkeypatch):
    """음성 -- a transcript with no usage line says nothing about its size."""
    cwd = _write_transcript(tmp_path, monkeypatch, [{"type": "user", "message": {"content": "hi"}}])

    assert registry.get("claude").context_tokens("sess-1", created_in=cwd) is None


def test_claude_context_tokens_is_unknown_without_the_transcript(tmp_path, monkeypatch):
    cwd = _write_transcript(tmp_path, monkeypatch, [_usage_event(3, 5_000, 390_000, 700)])

    assert registry.get("claude").context_tokens("sess-2", created_in=cwd) is None
    assert registry.get("claude").context_tokens("sess-1", created_in=None) is None
    assert registry.get("claude").context_tokens("../sess-1", created_in=cwd) is None


def test_a_provider_with_no_compaction_reports_no_context_size(tmp_path):
    """음성 -- only `claude` names a compaction prompt today."""
    provider = registry.get("codex")

    assert provider.compact_prompt is None
    assert provider.context_tokens("sess-1", created_in=str(tmp_path)) is None


def test_claude_session_exists_reports_not_known_when_created_in_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert registry.get("claude").session_exists("sess-1", created_in=None) is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_when_the_config_root_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "does-not-exist"))
    assert registry.get("claude").session_exists("sess-1", created_in="/some/dir") is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_when_the_project_directory_is_missing(tmp_path, monkeypatch):
    """A project key that names no directory is not evidence of absence --
    a bad derivation and a conversation that was never created both leave
    no directory, so this must never present as ABSENT."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "projects").mkdir()

    assert registry.get("claude").session_exists("sess-1", created_in="/some/dir") is SessionExistence.NOT_KNOWN


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the directory mode this test relies on")
def test_claude_session_exists_answers_not_known_rather_than_raising_on_an_unreadable_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    project_dir = tmp_path / "projects" / expected_key
    project_dir.mkdir(parents=True)
    project_dir.chmod(0o000)
    try:
        assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.NOT_KNOWN
    finally:
        project_dir.chmod(0o700)


def test_claude_session_exists_names_a_missing_config_root_and_a_missing_project_directory_apart(tmp_path, monkeypatch):
    """Two distinct reasons the plan lists separately -- a report that merged
    them would not tell the operator which directory to look for."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "does-not-exist"))
    no_root = registry.get("claude").session_gap("sess-1", created_in="/some/dir")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "projects").mkdir()
    no_project = registry.get("claude").session_gap("sess-1", created_in="/some/dir")

    assert "config root" in no_root
    assert "project directory" in no_project
    assert no_root != no_project


def test_claude_session_exists_names_a_missing_created_in_as_the_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert "created_in" in registry.get("claude").session_gap("sess-1", created_in=None)


def _rename_root_after_project_dir_opens(monkeypatch, config_root, moved_root):
    """`os.open` that renames `config_root` right after the probe opens its
    project directory -- the window between the parent and child checks."""
    real_open = os.open
    renamed = []

    def _open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if not renamed and str(path).startswith(str(config_root / "projects")):
            renamed.append(True)
            config_root.rename(moved_root)
        return fd

    monkeypatch.setattr(os, "open", _open)


def test_claude_session_exists_finds_a_live_file_when_the_config_root_is_renamed_mid_probe(tmp_path, monkeypatch):
    """The file is looked up through the directory already opened, so the
    rename cannot make a live conversation read as missing."""
    config_root = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    project_dir = config_root / "projects" / expected_key
    project_dir.mkdir(parents=True)
    (project_dir / "sess-1.jsonl").write_text("{}\n")
    _rename_root_after_project_dir_opens(monkeypatch, config_root, tmp_path / "cfg.moved")

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.PRESENT


def test_claude_session_exists_answers_not_known_when_the_config_root_is_renamed_before_absent(tmp_path, monkeypatch):
    """No file in the opened directory, but the configured path no longer
    names that directory -- the parent was lost mid-probe, so there is no
    positive evidence left to call it ABSENT."""
    config_root = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    (config_root / "projects" / expected_key).mkdir(parents=True)
    _rename_root_after_project_dir_opens(monkeypatch, config_root, tmp_path / "cfg.moved")

    assert registry.get("claude").session_exists("sess-1", created_in=cwd) is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_on_a_path_traversal_session_id(tmp_path, monkeypatch):
    """A stored `session_id` of `../victim` must never let the probe stat a
    file outside the project directory it is confined to."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    (tmp_path / "projects" / expected_key).mkdir(parents=True)
    (tmp_path / "projects" / "victim.jsonl").write_text("{}\n")

    assert registry.get("claude").session_exists("../victim", created_in=cwd) is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_on_a_nul_byte_session_id(tmp_path, monkeypatch):
    """A NUL byte reaching `os.stat()` raises `ValueError`, not `OSError` --
    this must be caught before the stat, not after."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    (tmp_path / "projects" / expected_key).mkdir(parents=True)

    assert registry.get("claude").session_exists("\x00", created_in=cwd) is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_on_a_nul_byte_created_in(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    assert registry.get("claude").session_exists("sess-1", created_in="/some/\x00dir") is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_on_a_non_string_created_in(tmp_path, monkeypatch):
    """A malformed stored entry's `created_in` need not be a string at all
    (e.g. a JSON number) -- `"\\x00" in created_in` must not be reached with
    a value `in` cannot be asked of."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    assert registry.get("claude").session_exists("sess-1", created_in=42) is SessionExistence.NOT_KNOWN


def test_claude_session_exists_reports_not_known_on_a_non_string_session_id(tmp_path, monkeypatch):
    """A malformed stored entry's `session_id` need not be a string either --
    `_is_safe_filename()` must reject it before any membership or encoding
    operation runs on it."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, expected_key = _PROJECT_KEY_TABLE[0]
    (tmp_path / "projects" / expected_key).mkdir(parents=True)

    assert registry.get("claude").session_exists(42, created_in=cwd) is SessionExistence.NOT_KNOWN


def test_claude_session_exists_writes_nothing_anywhere(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd, _ = _PROJECT_KEY_TABLE[0]

    registry.get("claude").session_exists("sess-1", created_in=cwd)

    assert list(tmp_path.rglob("*")) == []


# ---- session_exists(): codex ------------------------------------------------


def test_codex_session_exists_reports_present_at_any_depth_under_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    day_dir = tmp_path / "sessions" / "2026" / "09" / "18"
    day_dir.mkdir(parents=True)
    (day_dir / "rollout-2026-09-18T00-00-00-sess-1.jsonl").write_text("{}\n")

    assert registry.get("codex").session_exists("sess-1", created_in=None) is SessionExistence.PRESENT


def test_codex_session_exists_reports_absent_when_the_tree_exists_without_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "sessions" / "2026" / "09" / "18").mkdir(parents=True)

    assert registry.get("codex").session_exists("sess-1", created_in=None) is SessionExistence.ABSENT


def test_codex_session_exists_treats_a_glob_metacharacter_session_id_literally(tmp_path, monkeypatch):
    """A corrupt `session_id` of `*` must not be read as a wildcard that
    matches every rollout file in the tree -- it names a conversation whose
    literal id does not exist."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    day_dir = tmp_path / "sessions" / "2026" / "09" / "18"
    day_dir.mkdir(parents=True)
    (day_dir / "rollout-2026-09-18T00-00-00-some-other-session.jsonl").write_text("{}\n")

    assert registry.get("codex").session_exists("*", created_in=None) is SessionExistence.ABSENT


def test_codex_session_exists_rejects_a_prefix_suffix_overlap_near_match(tmp_path, monkeypatch):
    """`rollout-sess-1.jsonl` starts with `rollout-` and ends with
    `-sess-1.jsonl`, but the two matches share the same `-` and leave no
    room for the documented timestamp segment -- it is not a real
    `rollout-*-sess-1.jsonl` file and must not report PRESENT."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    day_dir = tmp_path / "sessions" / "2026" / "09" / "18"
    day_dir.mkdir(parents=True)
    (day_dir / "rollout-sess-1.jsonl").write_text("{}\n")

    assert registry.get("codex").session_exists("sess-1", created_in=None) is SessionExistence.ABSENT


def test_codex_session_exists_reports_not_known_when_the_sessions_tree_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert registry.get("codex").session_exists("sess-1", created_in=None) is SessionExistence.NOT_KNOWN


def test_codex_not_known_reasons_name_the_missing_directory_and_never_created_in(tmp_path, monkeypatch):
    """`codex` never reads `created_in`, and its warmup-route entries never
    carry one -- a reason naming it would point the operator at the wrong
    thing entirely."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "does-not-exist"))
    no_root = registry.get("codex").session_gap("sess-1", created_in=None)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    no_tree = registry.get("codex").session_gap("sess-1", created_in=None)

    assert "config root" in no_root
    assert "sessions tree" in no_tree
    assert "created_in" not in no_root + no_tree


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the directory mode this test relies on")
def test_codex_gap_tells_a_denied_sessions_tree_apart_from_a_missing_one(tmp_path, monkeypatch):
    locked = tmp_path / "locked"
    (locked / "codex-home" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(locked / "codex-home"))
    (locked / "codex-home").chmod(0o000)
    try:
        gap = registry.get("codex").session_gap("sess-1", created_in=None)
    finally:
        (locked / "codex-home").chmod(0o700)

    assert "could not be read" in gap


def test_every_provider_returns_the_enum_itself():
    """The plan's API: `session_exists()` returns a `SessionExistence`
    member, never a wrapper around one."""
    for name in registry.names():
        answer = registry.get(name).session_exists("sess-1", created_in=None)
        assert isinstance(answer, SessionExistence)


def test_codex_session_exists_answers_not_known_when_the_tree_is_replaced_mid_walk(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    real_walk = os.walk

    def _walk(top, **kwargs):
        yield from real_walk(top, **kwargs)
        sessions_root.rename(tmp_path / "sessions.moved")
        sessions_root.mkdir()

    monkeypatch.setattr(os, "walk", _walk)

    assert registry.get("codex").session_exists("sess-1", created_in=None) is SessionExistence.NOT_KNOWN


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the directory mode this test relies on")
def test_codex_session_exists_answers_not_known_rather_than_raising_on_an_unreadable_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    sessions_root.chmod(0o000)
    try:
        assert registry.get("codex").session_exists("sess-1", created_in=None) is SessionExistence.NOT_KNOWN
    finally:
        sessions_root.chmod(0o700)
