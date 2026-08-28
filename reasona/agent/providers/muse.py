"""muse CLI provider (Meta's Muse Code).

Ported from `target-dev-plugins` commit `fe59a06`, which added this tool to
dev-ralf/plan-ralf's dispatch.md alongside the `cursor` fixes in
`cursor.py`. `--json` emits JSONL events to stdout, so this reads over
PIPE, same as `codex`/`claude`.

`--yolo` is this tool's equivalent of codex's
`--dangerously-bypass-approvals-and-sandbox` / claude's
`--dangerously-skip-permissions`: it disables both approval prompts and the
sandbox. `--disable-approval` alone leaves the sandbox active and can block
real edits/shell commands, so it is not used here.

`--session-id <uuid>` doubles as BOTH create and resume -- confirmed live,
the same id across two separate `muse exec` calls continues that session,
with no warmup/discovery step needed. That is why `warmup_required` is
`False` here, same as `claude`: the id is generated locally
(`agent.warmup._generate_local_session_id`) rather than parsed out of a
warmup dispatch, and `build_warmup_command` is not implemented.

`--base-url` is passed only when `$MUSE_BASE_URL` is set (a self-hosted or
enterprise gateway override) -- an unconditional pass-through would hand the
CLI a literal empty string when the operator never set one.
"""
from __future__ import annotations

import json
import os

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider

BINARY = "muse"


class MuseProvider(Provider):
    name = "muse"
    exec_spec = ExecSpec(mode=Mode.PIPE)
    warmup_required = False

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
        cmd = [binary, "exec", "--yolo", "--json"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--reasoning-effort", effort]
        if session_id:
            cmd += ["--session-id", session_id]
        base_url = os.environ.get("MUSE_BASE_URL")
        if base_url:
            cmd += ["--base-url", base_url]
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
            if not isinstance(event, dict):
                continue
            if event.get("payload_type") != "run.terminal.completed":
                continue
            payload = event.get("payload")
            if isinstance(payload, dict):
                result = payload.get("text") or result
        return result
