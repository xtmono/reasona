"""agy (Antigravity CLI) provider.

Ported from dev-ralf `reference/dispatch.md` -> *Cycle invocation*, whose
`--conversation "$session_id"` this provider's `build_command` now also
carries (`docs/plans/01-2-session-reuse.md` PR 1) once a caller has one to
resume. Plain-text output, so it needs a PTY: without `--output-format
stream-json`, `agy -p` buffers like `claude -p` does without `stream-json`.

`build_warmup_command` is its own builder rather than a delegation to
`build_command` -- the warmup dispatch is the one shape that DOES need
`--output-format stream-json`, ported from the sources' own "one `agy -p …
--output-format stream-json` dispatch", since that is where
`{"event":"init","conversation_id":"…"}` shows up for PR 2 to parse. The
cycle dispatch never needs it: `extract_result` reads plain text, not
stream-json, once a session already exists.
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
        session_id: str = "",
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "-p", prompt, "--dangerously-skip-permissions"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        if session_id:
            cmd += ["--conversation", session_id]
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
        cmd = [
            binary,
            "-p",
            prompt,
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
        ]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        return cmd

    def extract_result(self, raw_output: str) -> str:
        return strip_done_marker(raw_output)
