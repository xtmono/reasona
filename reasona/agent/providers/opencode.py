"""opencode CLI provider.

**Never pass `--format json`.** dev-ralf's dispatch.md records an upstream
hang (anomalyco/opencode#32506, open and stale): the answer is persisted to
SQLite and never emitted on stdout, so a dispatch either lingers or times
out. `kilo`, a fork adopted as a workaround on 2026-08-14, turned out to
carry the identical defect and was reverted 2026-08-23 -- this project does
not add `kilo` as a provider for the same reason.

PIPE only -- `--pty` causes a TUI hang on this tool (dispatch.md, same
section). Progress goes to stderr via `--print-logs`, captured through
`merge_logs=True` and interleaved into the output file as
`{"type":"log",...}` JSON lines; `extract_result` drops those and keeps the
rest as the answer text.

No `--session` -- single-shot, same as every other provider here.
"""
from __future__ import annotations

import json

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, strip_done_marker

BINARY = "opencode"


class OpencodeProvider(Provider):
    name = "opencode"
    exec_spec = ExecSpec(mode=Mode.PIPE, merge_logs=True)

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str,
        model: str = "",
        effort: str = "",
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "run", "--dangerously-skip-permissions"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--variant", effort]
        cmd += ["--print-logs", "--log-level", "INFO", prompt]
        return cmd

    def extract_result(self, raw_output: str) -> str:
        lines = []
        for line in strip_done_marker(raw_output).splitlines():
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                lines.append(line)
                continue
            if isinstance(event, dict) and event.get("type") == "log":
                continue
            lines.append(line)
        return "\n".join(lines).strip()
