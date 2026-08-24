"""cursor CLI provider.

The executable is `agent`, not `cursor-agent` -- dev-ralf's dispatch.md names
it explicitly (`| 4 | cursor | external CLI (executable agent) |`). Ported
from its cycle invocation, minus `--resume "$session_id"` (single-shot, same
as every other provider here). Plain-text output over PTY, same reasoning as
`agy`: `agent -p` without a JSON output mode buffers on a terminal.
"""
from __future__ import annotations

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, strip_done_marker

BINARY = "agent"


class CursorProvider(Provider):
    name = "cursor"
    exec_spec = ExecSpec(mode=Mode.PTY)

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str,
        model: str = "",
        effort: str = "",
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "-p", "--force", "--trust"]
        if model and model != "default":
            cmd += ["--model", model]
        cmd.append(prompt)
        return cmd

    def extract_result(self, raw_output: str) -> str:
        return strip_done_marker(raw_output)
