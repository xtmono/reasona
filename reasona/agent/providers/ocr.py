"""ocr CLI provider -- the one reviewer genuinely absent from the former framework.

Command construction ported unchanged from `reasona/adapters/ocr.py`'s
`build_ocr_command` (that module is left in place for PR 9 to remove -- see
the plan's PR 2 items). Stateless: `ocr` re-diffs `origin/main..HEAD` itself,
so `prompt` is accepted (interface contract) but never placed in argv.

`--timeout` is ocr's own per-file budget in MINUTES, independent of the
outer wall-clock timeout in SECONDS that PR 1's runner enforces. Left
unset, a large file can hit ocr's internal 10-minute default and silently
come back `"classification":"timeout"` even with outer budget left, so this
provider always derives it from the caller's `timeout_seconds` (via
`extra`) rather than letting ocr fall back to its own default.

Plain stdout, no PTY, no `--merge-logs` -- nothing goes to stderr.
`extract_result` strips only the runner's own done-marker line; what remains
is the single JSON object `ocr` printed.

No session concept (`supports_session = False`, like the sources' own
exemption): a stateless tool that re-diffs `origin/main..HEAD` on every
dispatch has no conversation to resume, so a `session_id` here is a caller
error -- the same way `effort` is silently ignored above but a `session_id`
is not, since a dropped effort changes nothing observable while a dropped
session id would silently desync a caller's bookkeeping from what actually
ran.
"""
from __future__ import annotations

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, SessionNotSupportedError, strip_done_marker

BINARY = "ocr"


class OcrProvider(Provider):
    name = "ocr"
    exec_spec = ExecSpec(mode=Mode.PIPE)
    supports_session = False
    warmup_required = False

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str = "",
        model: str = "",
        effort: str = "",
        session_id: str = "",
        **extra: object,
    ) -> list[str]:
        if session_id:
            raise SessionNotSupportedError(
                f"ocr has no session support; got session_id={session_id!r}"
            )
        workdir = extra.get("workdir", ".")
        timeout_seconds = int(extra.get("timeout_seconds", 0) or 0)
        timeout_minutes = max(1, timeout_seconds // 60) if timeout_seconds else 10
        background = extra.get("background", "")

        cmd = [
            binary, "review",
            "--repo", str(workdir),
            "--from", "origin/main",
            "--to", "HEAD",
            "--format", "json",
            "--audience", "agent",
            "--timeout", str(timeout_minutes),
        ]
        if model and model != "default":
            cmd += ["--model", model]
        if background:
            cmd += ["--background", str(background)]
        return cmd

    def extract_result(self, raw_output: str) -> str:
        return strip_done_marker(raw_output)
