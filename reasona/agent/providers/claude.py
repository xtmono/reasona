"""claude CLI provider.

`claude -p` buffers its entire reply until the process ends, so a role that
prints nothing for a long stretch looks identical to a hung one --
`--output-format stream-json --verbose` turns that into a stream of JSON
events instead, which is why this project reads it over PIPE rather than PTY:
the streaming problem stream-json exists to solve is a terminal-buffering
problem, and PIPE never buffers on a terminal.

dev-ralf and the former framework both extract the final answer with an external wrapper
(`render_claude.jq`, `claude_wrapper_script.py`) because neither of their
orchestrators can parse JSON directly. reasona's driver is Python, so
`extract_result` does the same `type == "result"` -> `result` lookup in
plain `json.loads`, with no subprocess or `jq` dependency added for it.

No session flags (`--session-id`/`--resume`) are built here -- every
dispatch in this project is single-shot (see the plan's background section,
*What this plan does not adopt*).

**`max_turns`, via `extra`, maps to `claude`'s own `--max-turns` flag.**
the former framework's turn-budget formula (`legacy_dispatch.py`'s own module
docstring: `max_turns = effort_base_turns[effort] * scope_multipliers[scope]`)
was itself only ever a `claude`-adapter concept -- no other adapter in that
formula's own account computed one. PR 4's `budget.py` declares the value;
this is the one provider with a real flag to carry it, so it is the one
provider that reads the kwarg. Every other provider ignores it via its own
`**extra`.
"""
from __future__ import annotations

import json

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider

BINARY = "claude"


class ClaudeProvider(Provider):
    name = "claude"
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
        cmd = [
            binary,
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        max_turns = extra.get("max_turns")
        if max_turns:
            cmd += ["--max-turns", str(max_turns)]
        cmd.append(prompt)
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
            if isinstance(event, dict) and event.get("type") == "result":
                result = event.get("result") or ""
        return result
