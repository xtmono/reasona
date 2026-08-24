"""codex CLI provider.

dev-ralf's cycle invocation (`codex exec resume ... -o "$tmpfile"`) writes the
final answer to a SEPARATE file from the streamed PTY output, because its
warmup phase captured a `thread_id` to `resume` and dev-ralf's orchestrator
needs to watch a live stream in a terminal. Neither applies here: this
project's dispatch is single-shot (no `resume`, no `thread_id` to carry
across calls -- see the plan's background section), and nothing here watches
a terminal. dev-ralf's own WARMUP invocation is closer to what this project
actually wants and already avoids the two-file split:

    codex exec --dangerously-bypass-approvals-and-sandbox ${model:+-m "$model"} --json "$prompt"

`--json` streams JSONL to stdout, so this provider captures it over PIPE --
one output file, like every other provider -- and never needs `-o` or a PTY.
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
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "exec", "--dangerously-bypass-approvals-and-sandbox"]
        if model and model != "default":
            cmd += ["-m", model]
        if effort:
            cmd += ["-c", f"model_reasoning_effort={effort}"]
        cmd += ["--json", prompt]
        return cmd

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
