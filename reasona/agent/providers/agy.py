"""agy (Antigravity CLI) provider.

Ported from dev-ralf `reference/dispatch.md` -> *Cycle invocation*, minus
`--conversation "$session_id"` -- this project's dispatch is single-shot
(see the plan's background section). Plain-text output, so it needs a PTY:
without `--output-format stream-json` (reserved for warmup's `conversation_id`
capture, not used here since there is no session to resume), `agy -p` buffers
like `claude -p` does without `stream-json`.
"""
from __future__ import annotations

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, strip_done_marker

BINARY = "agy"


class AgyProvider(Provider):
    name = "agy"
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
        cmd = [binary, "-p", prompt, "--dangerously-skip-permissions"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        return cmd

    def extract_result(self, raw_output: str) -> str:
        return strip_done_marker(raw_output)
