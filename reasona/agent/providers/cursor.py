"""cursor CLI provider.

The executable is `cursor-agent` -- `target-dev-plugins` commit `fe59a06`
corrected dev-ralf's dispatch.md, which had named it `agent` (an old,
retired name for the same binary). Ported from its cycle invocation, which
also carries `--resume "$session_id"` once a caller has a session to resume
(`docs/plans/01-2-session-reuse.md` PR 1). Plain-text output over PTY, same
reasoning as `agy`: `cursor-agent -p` without a JSON output mode buffers on
a terminal.

`cursor-agent` has no dedicated effort flag -- unlike every other provider
here, `effort` is not its own flag but a suffix appended to the model
string, joined with `-`, and the combined string is what `--model` takes
(e.g. model `claude-sonnet-5` + effort `thinking-high` -> `--model
claude-sonnet-5-thinking-high`). Confirmed against the live CLI.

`cursor`'s session id does not come from a prompt dispatch at all -- the
sources obtain it from a plain `cursor-agent create-chat` command, which is
what `build_warmup_command` below returns unchanged; parsing its output for
the id is PR 2's job, not this one's.
"""
from __future__ import annotations

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, strip_done_marker

BINARY = "cursor-agent"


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
        combined_model = model if model and model != "default" else ""
        if effort:
            combined_model = f"{combined_model}-{effort}" if combined_model else effort
        if combined_model:
            cmd += ["--model", combined_model]
        if session_id:
            cmd += ["--resume", session_id]
        cmd.append(prompt)
        return cmd

    def build_warmup_command(self, *, binary: str = BINARY, **extra: object) -> list[str]:
        return [binary, "create-chat"]

    def extract_result(self, raw_output: str) -> str:
        return strip_done_marker(raw_output)
