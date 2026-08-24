"""omp (Oh My Pi) CLI provider.

Command construction ported unchanged from `reasona/adapters/omp.py`'s
`build_omp_command` (that module is left in place for PR 9 to remove -- see
the plan's PR 2 items). PIPE mode -- dispatch.md flags `--pty` as untested
and treats omp as carrying the same TUI-hang risk as `opencode`/`kilo` until
proven otherwise. No `--merge-logs`: omp writes nothing to stderr.

A run prints one transient `Working...` status line before the final answer;
`extract_result` drops that line, same as dev-ralf's own `grep -v
'^Working\\.\\.\\.$'`. `build_command` carries `--resume <session_id>` once a
caller has one to resume (`docs/plans/01-2-session-reuse.md` PR 1); the id
itself comes from the leading `{"type":"session",...}` event of a warmup
dispatch, which is PR 2's job to parse.

`build_warmup_command` is its own builder rather than a delegation to
`build_command` -- the sources' own warmup shape is "one `omp -p --mode
json` dispatch", and `--mode json` is what puts that leading
`{"type":"session",...}` event on stdout in the first place. The cycle
dispatch never needs it: `extract_result` reads plain text, not that event
stream, once a session already exists.
"""
from __future__ import annotations

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, strip_done_marker

BINARY = "omp"
_WORKING_LINE = "Working..."


class OmpProvider(Provider):
    name = "omp"
    exec_spec = ExecSpec(mode=Mode.PIPE)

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
        cmd = [binary, "-p", "--auto-approve"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--thinking", effort]
        if session_id:
            cmd += ["--resume", session_id]
        cmd.append(prompt)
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
        cmd = [binary, "-p", "--auto-approve", "--mode", "json"]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--thinking", effort]
        cmd.append(prompt)
        return cmd

    def extract_result(self, raw_output: str) -> str:
        text = strip_done_marker(raw_output)
        lines = [ln for ln in text.splitlines() if ln != _WORKING_LINE]
        return "\n".join(lines).strip()
