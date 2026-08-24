"""cursor CLI provider.

The executable is `agent`, not `cursor-agent` -- dev-ralf's dispatch.md names
it explicitly (`| 4 | cursor | external CLI (executable agent) |`). Ported
from its cycle invocation, which also carries `--resume "$session_id"` once
a caller has a session to resume (`docs/plans/01-2-session-reuse.md` PR 1).
Plain-text output over PTY, same reasoning as `agy`: `agent -p` without a
JSON output mode buffers on a terminal.

`cursor`'s session id does not come from a prompt dispatch at all -- the
sources obtain it from a plain `agent create-chat` command, which is what
`build_warmup_command` below returns unchanged; parsing its output for the
id is PR 2's job, not this one's.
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
        session_id: str = "",
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "-p", "--force", "--trust"]
        if model and model != "default":
            cmd += ["--model", model]
        if session_id:
            cmd += ["--resume", session_id]
        cmd.append(prompt)
        return cmd

    def build_warmup_command(self, *, binary: str = BINARY, **extra: object) -> list[str]:
        return [binary, "create-chat"]

    def extract_result(self, raw_output: str) -> str:
        return strip_done_marker(raw_output)
