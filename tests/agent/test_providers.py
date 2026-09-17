import json

import pytest

from reasona.agent.providers import registry
from reasona.agent.providers.base import SessionNotSupportedError, UnknownProviderError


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


def test_claude_diagnostic_text_drops_role_content_and_keeps_system_events():
    raw = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "cwd": "/repo"}),
        json.dumps({"type": "assistant", "message": {
            "model": "opus", "stop_reason": "tool_use",
            "content": [
                {"type": "text", "text": "quota looks unbounded here"},
                {"type": "tool_use", "id": "t1", "name": "Write",
                 "input": {"content": "rate limit missing"}},
            ],
        }}),
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "usage limit"},
        ]}}),
        json.dumps({"type": "result", "subtype": "success", "result": "out_of_credits"}),
        "=== REASONA-AGENT DONE 0 ===",
    ])
    out = registry.get("claude").diagnostic_text(raw)
    for role_authored in ("quota", "rate limit", "usage limit", "out_of_credits"):
        assert role_authored not in out
    # The scaffolding around them survives -- this is not a blanket drop.
    assert "system" in out and "/repo" in out
    assert "Write" in out and "stop_reason" in out
    assert "=== REASONA-AGENT DONE 0 ===" in out


def test_claude_diagnostic_text_drops_an_edit_tool_use_results_original_file():
    # The false positive this closes, observed live: a dev role's `Edit`
    # tool call attaches the edited file's FULL PRIOR CONTENT as
    # `tool_use_result.originalFile`, a top-level sibling of `message` that
    # `_redact_content`'s walk over `message.content` never reaches. A dev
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


def test_claude_diagnostic_text_drops_an_allowed_rate_limit_events_overage_fields():
    # The false positive this closes, observed live: an org with paid
    # overage disabled carries `overageStatus: "rejected"` on this routine
    # per-session telemetry event REGARDLESS of whether the request itself
    # was allowed -- a dispatch whose own `status` here reads "allowed",
    # and whose transcript went on to a complete review with a real
    # VERDICT, was still classified MODEL_UNAVAILABLE and blocked outright
    # because `overageStatus":"rejected"` is one of worker.md's own
    # verbatim exhaustion markers.
    raw = json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed", "resetsAt": 1787634600, "rateLimitType": "five_hour",
            "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled",
            "isUsingOverage": False,
        },
    })
    out = registry.get("claude").diagnostic_text(raw)
    assert '"overageStatus":"rejected"' not in out
    assert "overageDisabledReason" not in out
    assert '"status":"allowed"' in out


def test_claude_diagnostic_text_keeps_a_rejected_rate_limit_events_markers():
    # The gate's own verdict is `rate_limit_info.status` -- a status other
    # than "allowed" is a genuine block, and stays visible to the scan.
    raw = json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "overageStatus": "rejected"},
    })
    assert '"overageStatus":"rejected"' in registry.get("claude").diagnostic_text(raw)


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
    # `_ROLE_ITEM_TYPES` but were missing from `_ROLE_AUTHORED_ITEM_KEYS`,
    # so redaction for these two item types removed zero keys -- a dev
    # role's own todo text ("add rate limit handling") or search query
    # survived untouched and could be misread as a tool-level marker.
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


def test_redact_json_lines_preserves_compact_json_markers(tmp_path):
    # `redact_json_lines()` re-renders a kept event via `json.dumps()` --
    # its DEFAULT separators insert a space after every colon, which a real
    # CLI (Node's `JSON.stringify`, Rust's `serde_json`) never emits.
    # `"overageStatus":"rejected"`, one of `worker.md`'s own verbatim
    # markers, is exactly the kind of string that space silently destroys.
    # These lines are hand-written COMPACT JSON, not built via `json.dumps`
    # (which would already insert the same space and hide the regression).
    from reasona.agent import dispatch
    from reasona.agent.runner import DONE_MARKER_PREFIX

    marker = '"overageStatus":"rejected"'
    lines = {
        # A claude "system" event keeps its `error` field -- still kept,
        # still re-serialized.
        "claude": '{"type":"system","subtype":"error","error":{"overageStatus":"rejected","code":"billing_blocked"}}',
        # "error" is not in codex's `_ROLE_ITEM_TYPES`, so the whole event
        # is kept unchanged.
        "codex": '{"type":"item.completed","item":{"type":"error","overageStatus":"rejected"}}',
    }
    for adapter, line in lines.items():
        log_path = tmp_path / f"{adapter}.log"
        log_path.write_text(f"{line}\n{DONE_MARKER_PREFIX} 1 ===\n")
        classification = dispatch.classify_dispatch(role="reviewer", log_path=log_path, adapter=adapter)
        assert classification.kind == dispatch.DispatchKind.MODEL_UNAVAILABLE, adapter
        assert classification.marker == marker, adapter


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
