"""Shared shape every CLI provider implements.

A provider knows one CLI tool's own conventions -- its argv, where it puts
its answer, which part of its output is tool-level diagnostic surface rather
than the role's own words, what verdict its events carry in a typed field,
and where its sessions live on disk; `Provider` lists the methods -- and
nothing about process lifetime, timeouts, or log paths. No method spawns the
CLI or writes; the session probes read the tool's on-disk store. That split
is deliberate: PR 1's `runner` owns the process, PR 4 owns the log-path
convention, and keeping providers free of both means every one of them is
testable without ever spawning the real CLI.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum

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


def iter_json_lines(raw_output: str):
    """Yield each line of `raw_output` decoded as a JSON object, skipping
    any line that is not one (the done-marker line, a stray non-JSON
    write, a truncated final line) -- the same tolerance
    `extract_result`/`diagnostic_text` apply to a JSONL provider's log, and
    for the identical reason: a malformed line is evidence to skip, never a
    crash.
    """
    for line in raw_output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(event, dict):
            yield event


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
        # colon, so a quoted `marker` would read differently from the log
        # it came from. `ensure_ascii=False` for the same reason: a
        # non-ASCII marker or role text must round-trip unescaped, not get
        # rewritten into a `\uXXXX` form the raw log never contained.
        kept.append(json.dumps(redacted, separators=(",", ":"), ensure_ascii=False))
    return "\n".join(kept)


class SessionExistence(str, Enum):
    """`Provider.session_exists()`'s answer -- three-valued, never a bool.
    "The provider cannot tell" (`NOT_KNOWN`) and "it is gone" (`ABSENT`) call
    for opposite responses from `dispatch.probe_and_drop_session()`:
    collapsing them into one falsy value would make a probe that simply
    cannot judge its own storage indistinguishable from one that checked and
    found nothing, discarding a live conversation on the strength of a stub.
    """

    PRESENT = "present"
    ABSENT = "absent"
    NOT_KNOWN = "not_known"


#: `Provider.session_gap()`'s answer when a re-check no longer lands on
#: NOT_KNOWN -- the storage changed between `session_exists()` and the report.
STORAGE_CHANGED_GAP = "its session storage changed during the probe"


class UnknownProviderError(LookupError):
    """Raised by the registry for a provider name it does not carry."""


class SessionNotSupportedError(ValueError):
    """Raised when a session id is handed to a provider that declares
    `supports_session = False` (`ocr`, which re-diffs the repository fresh
    on every dispatch and has no conversation to continue). A caller error,
    not something the provider silently drops.
    """


class Provider:
    """One CLI agent tool. No method spawns the CLI or writes anything; the
    session probes (`session_exists()`, `session_gap()`) read the tool's
    on-disk store. `build_command()` and `build_warmup_command()` construct
    argv, `extract_result()` pulls the answer out of a log,
    `diagnostic_text()` and `structured_marker()` are the two views
    `dispatch.classify_dispatch()` reads, and the two session probes ask
    where a conversation lives.
    """

    #: Registry key, e.g. "claude". Set on each concrete subclass.
    name: str = ""
    #: How the runner should capture this provider's output.
    exec_spec: ExecSpec
    #: Whether this tool has a resumable session concept at all. False only
    #: for `ocr`; every other provider declares `True` even though the
    #: shape of the flag each one takes differs. A caller that only needs to
    #: decide *whether* to warm/resume a session reads this instead of
    #: hand-listing which providers are exempt.
    supports_session: bool = True
    #: Whether a session id for this tool must come from a `build_warmup_command`
    #: dispatch. `True` for every provider that supports a session, except
    #: `claude`: its id is generated by this project itself
    #: (`build_command`'s `new_session` picks the session-creating flag on a
    #: unit's first dispatch instead), so it never goes through a warmup
    #: dispatch and `build_warmup_command` is simply not implemented for it.
    #: Meaningless when `supports_session` is `False` (`ocr`, which is also
    #: never warmed); declared `False` there too rather than left at the
    #: default, so a caller does not have to check both attributes to learn
    #: "never call `build_warmup_command` on this one".
    warmup_required: bool = True
    #: Whether a conversation this tool holds survives a change of model.
    #: `True` only where `build_command` emits the model flag independently
    #: of the resume flag AND the tool has been observed to honor it; the
    #: default is `False`, so a provider nobody has checked keeps the
    #: conservative behavior of warming a fresh session on any model change.
    #: What this buys, where it is on: an escalation (`dev` -> `dev_escalation`)
    #: continues the conversation the weaker model already built instead of
    #: re-arguing the same PR from a blank turn. It relaxes the MODEL half of
    #: `dispatch.resolve_session()`'s match and nothing else -- a stored id
    #: from a DIFFERENT tool names a conversation this one never created, and
    #: that check stays absolute regardless of this flag.
    session_model_swappable: bool = False
    #: Whether this tool is an agent with filesystem access -- one that can
    #: open a path the driver names in its prompt. `True` for every session
    #: provider; `False` only for `ocr`, which reviews the diff it re-computes
    #: itself and has no read tool pointed at the worktree. Two things in
    #: `dispatch.run_role()`/`pr_cycle.run_role()` are conditional on it: a
    #: long prompt may be offloaded to a file and replaced by a pointer at it
    #: (`_prompt_for_argv`), and a role's result is collected by telling it to
    #: write a handoff file. Both are pointers, and a provider that cannot
    #: follow one gets neither -- its prompt goes in argv whole, and the
    #: driver reads its stdout instead.
    reads_paths: bool = True
    #: Environment variables that may hold an API key for this tool, in the
    #: order a dispatch tries them (`agent.api_keys`). Empty: the tool runs
    #: on whatever login it has.
    api_key_vars: tuple[str, ...] = ()
    #: The variable the tool itself reads an API key from; the chosen key's
    #: value is passed to it under this name.
    api_key_env: str = ""

    def build_command(
        self,
        *,
        binary: str,
        prompt: str,
        model: str = "",
        effort: str = "",
        session_id: str = "",
        new_session: bool = False,
        **extra: object,
    ) -> list[str]:
        """Construct argv for a single, single-shot invocation. Never spawns
        anything -- callers pass the result to `reasona.agent.runner.run`.

        `session_id`, when non-empty, resumes that tool's own conversation
        in whatever form the tool takes it -- a flag with its own name, or
        (`codex`) a different subcommand. `new_session` only changes
        anything for `claude`, the one provider whose id is generated by
        this project rather than by the tool: `True` emits the
        session-creating flag, `False` (the default) the resuming one. Every
        other provider treats any non-empty `session_id` as a resume, since
        their ids only ever come from a prior warmup dispatch (PR 2) that
        already created the session.
        """
        raise NotImplementedError

    def build_warmup_command(
        self,
        *,
        binary: str = "",
        prompt: str = "",
        model: str = "",
        effort: str = "",
        **extra: object,
    ) -> list[str]:
        """Argv for the one-time dispatch (or, for `cursor`, plain command)
        that establishes a session, for providers whose id is not generated
        locally. Not implemented for `claude` (id generated locally -- see
        `build_command`'s `new_session`) or `ocr` (`supports_session` is
        `False`); calling it there is a caller error.
        """
        raise NotImplementedError

    def extract_result(self, raw_output: str) -> str:
        """Pull the agent's final answer out of `outfile`'s full text.

        Must never raise on empty or malformed input -- an extraction error
        is a missing answer, not a crash, so every implementation returns
        `""` rather than propagating a parse exception.
        """
        raise NotImplementedError

    def answers(self, raw_output: str) -> list[str]:
        """The text each turn of the dispatch ended on, oldest first, blank
        ones and turns that ended in error left out.

        `extract_result()` is the last of them, and usually the only one. A
        CLI that runs a further turn by itself -- `claude`, when a command
        the role left in the background finishes after it answered -- ends
        that turn on a text of its own, and the answer is then an earlier
        one. `pr_cycle` picks.

        The default is the one text `extract_result()` returns: a provider
        whose dispatch is one turn has nothing else to offer.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        text = self.extract_result(raw_output)
        return [text] if text.strip() else []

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
        are JSON lines that mark each event's origin explicitly. Each
        keeps only its CLI's named diagnostic keys (docs/ARCHITECTURE.md
        §3.162); every other key, the role's words included, is dropped.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return raw_output

    def structured_marker(self, raw_output: str) -> str | None:
        """Evidence that this account is exhausted or rejected, read from a
        typed field of the CLI's own events, or `None`.

        `dispatch._classify_log_text()` asks this before it scans
        `diagnostic_text()` for markers. A non-`None` answer names the field
        and the value the CLI wrote (`claude`:
        `rate_limit_info.status=rejected`) rather than quoting a matched
        phrase. The default returns `None`: a provider whose log carries no
        such field is classified by the marker scan alone.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return None

    def auth_marker(self, raw_output: str) -> str | None:
        """Evidence that the credential was rejected, read from a typed
        field of the CLI's own events, or `None`.

        The third typed verdict, after `structured_marker()` and
        `capacity_marker()`, and the only one time does not clear:
        `dispatch` never waits on it. It exists for a rejection the text
        scan cannot see -- `claude` reports a revoked token as `API Error:
        401`, which is none of the forms `_http_status_pattern()` reads.

        The default returns `None`: a provider with no such field is
        classified by the marker scan alone.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return None

    def credit_marker(self, raw_output: str) -> str | None:
        """Evidence that the API refused the dispatch's API key for want of
        credit, read from a typed field of the CLI's own events, or `None`.

        `dispatch.run_role()` acts on this, as on `auth_marker()`, only for a
        dispatch that ran on one of `api_key_vars`: it moves to the next key
        at once, since credit does not come back by waiting. The default
        returns `None`.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return None

    def failed_turn(self, raw_output: str) -> str | None:
        """What the CLI reports the dispatch's last turn failed on, or `None`
        when that turn completed or the log does not say.

        A turn that failed leaves text behind all the same -- the progress
        message it had written by then, or the error itself -- and
        `extract_result()` returns that text. It is not the role's answer:
        `pr_cycle` asks this first and hands nothing over when a failure is
        reported.

        The default returns `None`: a plain transcript carries no event that
        says how a turn ended.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return None

    def capacity_marker(self, raw_output: str) -> str | None:
        """Evidence that the provider could not serve the model for want of
        capacity, read from a typed field of the CLI's own events, or `None`.

        Not `structured_marker()`'s answer: an exhausted account stays
        exhausted until its limit resets, and a provider short of capacity
        answers again within minutes, so `dispatch` gives the two different
        waits. The marker names the field and the value the CLI wrote.

        The default returns `None`: a provider with no measured capacity
        report has nothing to read, and guessing one from a plain
        transcript would match a role writing about a queue.

        Must never raise on empty or malformed input, for the same reason
        `extract_result` must not.
        """
        return None

    def session_exists(self, session_id: str, *, created_in: str | None) -> SessionExistence:
        """Whether `session_id`'s conversation is still on this tool's own
        disk -- `dispatch.probe_and_drop_session()`'s one question, asked
        from `resolve_session()`'s reuse branch before a stored id is handed
        back to `build_command` for another `--resume`.

        Follows `extract_result`/`diagnostic_text`'s convention, not
        `build_command`/`build_warmup_command`'s: bad or unresolvable input
        here is a missing answer, not a caller error, because a provider
        with no established on-disk layout (every session-supporting
        provider but `claude`/`codex`) is an ordinary case this gets called
        against on every resume, not a mistake. The default therefore
        returns `SessionExistence.NOT_KNOWN` and never raises; `claude` and
        `codex` override it with their own on-disk layouts, and must keep
        that same never-raise, NOT_KNOWN-on-the-unresolvable contract for
        every input they cannot resolve to a definite answer.

        `created_in`, when the caller's stored entry has one, is the
        directory the conversation was created in -- `claude`'s override
        needs it to derive the on-disk project key; `codex` finds its file
        by id alone and ignores it.
        """
        return SessionExistence.NOT_KNOWN

    def session_gap(self, session_id: str, *, created_in: str | None) -> str:
        """Why `session_exists()` answered NOT_KNOWN for these same inputs --
        the report line's reason, asked by `dispatch.probe_and_drop_session()`
        only after that answer. The provider names it because only the
        provider knows its own layout: `claude` can tell a missing config
        root from a missing project directory, and `codex` never reads
        `created_in` at all. Reads only; never writes, never raises.
        """
        return f"no session probe implemented for '{self.name}'"
