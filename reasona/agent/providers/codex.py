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

from .base import ExecSpec, Provider

BINARY = "codex"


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
