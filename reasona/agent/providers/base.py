"""Shared shape every CLI provider implements.

A provider knows three things only -- how to build the child's argv, how to
pull the answer out of whatever it wrote, and which part of that output is
tool-level diagnostic surface rather than the role's own words -- and nothing
about process lifetime, timeouts, or log paths. That split is deliberate:
PR 1's `runner` owns the process, PR 4 owns the log-path convention, and
keeping providers to pure functions means every one of them is testable
without ever spawning the real CLI.
"""
from __future__ import annotations

import json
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


def redact_json_lines(raw_output: str, redact) -> str:
    """`raw_output` re-rendered line by line with `redact` applied to each
    decoded JSON object, for the two providers whose logs are JSON lines.

    `redact(event)` receives one decoded `dict` and returns the dict to keep
    in its place, or `None` to drop that line entirely.

    A line that does not decode to a JSON object -- a done-marker line, a
    stray stderr write, a truncated final line from a killed process -- is
    kept VERBATIM. That is the point: those lines are exactly where a
    dispatch-level failure surfaces when the tool never got far enough to
    emit well-formed events, so a redactor must never be able to hide one by
    failing to understand it.

    Never raises: a malformed log is a log with less structure to redact, not
    an error.
    """
    kept: list[str] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped:
            kept.append(line)
            continue
        try:
            event = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            kept.append(line)
            continue
        if not isinstance(event, dict):
            kept.append(line)
            continue
        redacted = redact(event)
        if redacted is None:
            continue
        # Compact separators, matching what a real CLI actually emits
        # (Node's `JSON.stringify`, Rust's `serde_json`) -- `json.dumps`'s
        # default `(", ", ": ")` separators insert a space after every
        # colon, which silently rewrites `"overageStatus":"rejected"` (one
        # of `worker.md`'s own verbatim markers, scanned for byte-for-byte)
        # into `"overageStatus": "rejected"`, a string the marker scan no
        # longer matches. `ensure_ascii=False` for the same reason: a
        # non-ASCII marker or role text must round-trip unescaped, not get
        # rewritten into a `\uXXXX` form the raw log never contained.
        kept.append(json.dumps(redacted, separators=(",", ":"), ensure_ascii=False))
    return "\n".join(kept)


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

    def diagnostic_text(self, raw_output: str) -> str:
        """The part of `raw_output` a dispatch-level marker scan may read.

        PR 4's `dispatch._scan_target()` is the one caller: it scans for
        exhaustion/auth markers and must see the TOOL's own status chatter
        while never seeing the ROLE's own words, since a reviewer quoting
        "rate limit" as part of what it found is not an exhausted credential.
        Only the provider knows which half of its output is which, so the
        split is declared here rather than guessed by string subtraction at
        the dispatch boundary.

        The default returns `raw_output` untouched, which is correct for
        every provider whose log is a plain transcript
        (`agy`/`cursor`/`opencode`/`omp`/`ocr`): there is no structure in
        such a log to tell the two apart, and losing a genuine marker is the
        worse of the two failures. `claude`/`codex` override it -- their logs
        are JSON lines that mark each event's origin explicitly.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return raw_output
