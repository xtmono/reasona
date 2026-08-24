"""Shared shape every CLI provider implements.

A provider knows two things only -- how to build the child's argv and how to
pull the answer out of whatever it wrote -- and nothing about process
lifetime, timeouts, or log paths. That split is deliberate: PR 1's `runner`
owns the process, PR 4 owns the log-path convention, and keeping providers to
pure functions means every one of them is testable without ever spawning the
real CLI.
"""
from __future__ import annotations

from dataclasses import dataclass

from reasona.agent.runner import DONE_MARKER_PREFIX, Mode


@dataclass(frozen=True)
class ExecSpec:
    """How the runner should capture a provider's output.

    `mode` and `merge_logs` are declared by the provider, not chosen by the
    runner -- PIPE is the default everywhere; PTY is requested only by the
    tools that buffer their entire output until they detect a terminal
    (`claude -p` without `stream-json`, `agy`, `cursor`), and only `opencode`
    needs `merge_logs` (its progress goes to stderr as `--print-logs`).
    """

    mode: Mode
    merge_logs: bool = False


def strip_done_marker(text: str) -> str:
    """Drop `runner`'s `=== REASONA-AGENT DONE <rc> ===` trailer line.

    Shared by every provider whose `extract_result` returns raw text
    (`agy`/`cursor`/`opencode`/`omp`/`ocr`) -- the marker is a runner-level
    fact, not a per-tool one, so it is stripped once here rather than in each
    provider. `claude`/`codex` parse line-oriented JSON instead, and the
    marker line is simply not valid JSON, so it is skipped without needing
    this helper.
    """
    return "\n".join(
        line for line in text.splitlines() if not line.startswith(DONE_MARKER_PREFIX)
    ).strip()


class UnknownProviderError(LookupError):
    """Raised by the registry for a provider name it does not carry."""


class Provider:
    """One CLI agent tool. Every method here is a pure function."""

    #: Registry key, e.g. "claude". Set on each concrete subclass.
    name: str = ""
    #: How the runner should capture this provider's output.
    exec_spec: ExecSpec

    def build_command(
        self,
        *,
        binary: str,
        prompt: str,
        model: str = "",
        effort: str = "",
        **extra: object,
    ) -> list[str]:
        """Construct argv for a single, single-shot invocation. Never spawns
        anything -- callers pass the result to `reasona.agent.runner.run`.
        """
        raise NotImplementedError

    def extract_result(self, raw_output: str) -> str:
        """Pull the agent's final answer out of `outfile`'s full text.

        Must never raise on empty or malformed input -- an extraction error
        is a missing answer, not a crash, so every implementation returns
        `""` rather than propagating a parse exception.
        """
        raise NotImplementedError
