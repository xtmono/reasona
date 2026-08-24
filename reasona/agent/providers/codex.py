"""codex CLI provider.

dev-ralf's cycle invocation (`codex exec resume ... -o "$tmpfile"`) writes the
final answer to a SEPARATE file from the streamed PTY output, because its
warmup phase captured a `thread_id` to `resume` and dev-ralf's orchestrator
needs to watch a live stream in a terminal. The two-file split does not
apply here: nothing in this project watches a terminal, so `build_command`
always streams JSONL to stdout over PIPE and never needs `-o` or a PTY, on a
first dispatch or a resumed one alike. dev-ralf's own WARMUP invocation is
what `build_warmup_command` below is ported from:

    codex exec --dangerously-bypass-approvals-and-sandbox ${model:+-m "$model"} --json "$prompt"

A resumed cycle dispatch (`docs/plans/01-2-session-reuse.md` PR 1) changes
the subcommand rather than adding a flag: `exec resume <session_id> ...`,
carrying `thread_id` captured from the warmup dispatch's
`{"type":"thread.started","thread_id":"..."}` line (PR 2's job, not this
one's).
"""
from __future__ import annotations

import json

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, redact_json_lines

BINARY = "codex"

#: `item` types whose payload the ROLE authored or pulled in: its own
#: message, its reasoning, the commands it ran and their output, the patches
#: it applied, and the tool calls it made. An `error` item is the tool's own
#: report and is never redacted -- that is the one this scan exists to read.
_ROLE_ITEM_TYPES = (
    "agent_message",
    "reasoning",
    "command_execution",
    "file_change",
    "patch_apply",
    "mcp_tool_call",
    "todo_list",
    "web_search",
)

#: Payload keys carried by those items, across the shapes codex uses for
#: them: `text` for a message or a reasoning block, `command` and its
#: `aggregated_output`/`output` for a shell call (source code a role grepped
#: can quote a marker word), `arguments`/`result` for a tool call,
#: `changes`/`diff` for a patch, `query` for a `web_search` item, and
#: `items` for a `todo_list` item -- a role's own todo text ("add rate
#: limit handling") is exactly the kind of self-quoted marker word this
#: redaction exists to strip, and without this key it survives untouched.
_ROLE_AUTHORED_ITEM_KEYS = (
    "text",
    "command",
    "aggregated_output",
    "output",
    "arguments",
    "result",
    "changes",
    "diff",
    "query",
    "items",
)


def _redact_event(event: dict) -> dict:
    """One JSONL event with the role's own words removed and the tool's own
    left intact.
    """
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") not in _ROLE_ITEM_TYPES:
        return event
    kept = dict(event)
    kept["item"] = {k: v for k, v in item.items() if k not in _ROLE_AUTHORED_ITEM_KEYS}
    return kept


class CodexProvider(Provider):
    name = "codex"
    exec_spec = ExecSpec(mode=Mode.PIPE)

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str,
        model: str = "",
        effort: str = "",
        session_id: str = "",
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "exec"]
        if session_id:
            cmd.append("resume")
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
        if model and model != "default":
            cmd += ["-m", model]
        if effort:
            cmd += ["-c", f"model_reasoning_effort={effort}"]
        cmd.append("--json")
        if session_id:
            cmd.append(session_id)
        cmd.append(prompt)
        return cmd

    def build_warmup_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str = "",
        model: str = "",
        effort: str = "",
        **extra: object,
    ) -> list[str]:
        # Same shape as a first cycle dispatch -- no `resume`, no `-o` (this
        # provider never builds one), one output file over PIPE either way.
        return self.build_command(binary=binary, prompt=prompt, model=model, effort=effort)

    def extract_result(self, raw_output: str) -> str:
        result = ""
        for line in raw_output.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item")
            if event.get("type") == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message":
                    result = item.get("text") or result
        return result

    def diagnostic_text(self, raw_output: str) -> str:
        return redact_json_lines(raw_output, _redact_event)
