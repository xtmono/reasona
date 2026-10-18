"""Warm one role's session on its resolved tool, and return the id or the
reason it could not be obtained.

Ported from dev-ralf/plan-ralf's warmup stage
(`docs/plans/01-2-session-reuse.md` PR 2): before a role's first cycle
dispatch, most tools need one throwaway dispatch (or, for `cursor`, one
plain command) to mint a conversation this project can later resume. Which
id lands where differs per tool -- see `_EXTRACTORS` below -- so, like
`extract_result`, extraction is a pure function per tool: testable against a
captured sample with no CLI present.

This module owns exactly the warmup dispatch, its timeout and its retries; the
disposition of a failure (abort the unit, abort the run, ...) belongs to
PR 5/PR 6, never to this module. `claude` and `cursor` are the two tools
that never go through a *prompt* dispatch here: `claude`'s id is generated
locally (`Provider.warmup_required` is `False`), and `cursor`'s comes from
a plain `agent create-chat` command with no prompt of its own.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from reasona import console
from reasona.agent import env as env_mod
from reasona.agent import exhaustion
from reasona.agent.providers import registry
from reasona.agent.providers.base import iter_json_lines, strip_done_marker
from reasona.agent.runner import run as run_process
from reasona.agent.runner import wait_unless_stopped
from reasona.model_config import ResolvedModel

#: The sources' own warmup budget -- independent of `dispatch.py`'s
#: per-role `ROLE_DISPATCH_TIMEOUT_SECONDS`/`DEV_ROLE_DISPATCH_TIMEOUT_SECONDS`,
#: which bound a role's actual work and have no bearing on a throwaway
#: dispatch whose only job is minting a session id. dev-ralf's warmup
#: dispatch is a trivial "Reply READY and do nothing else." one-liner --
#: 120s was never needed for it, so dev-ralf dropped it to 60s (`fc8b4f1`).
#: plan-ralf's own warmup budget was left unchanged upstream, still 120s --
#: this constant is run-plan-side only, no `plan/orchestrate.py` mirror.
WARMUP_TIMEOUT_SECONDS = 60

#: A warmup the runner killed at that timeout is tried this many times in
#: all, this many seconds apart. project-e plans 66-1 and 66-6: three codex
#: warmups timed out, each blocked its unit, and each cleared when the run
#: was started again.
WARMUP_ATTEMPTS = 3
WARMUP_RETRY_WAIT_SECONDS = 10

#: A trivial prompt -- the warmup dispatch exists to mint a session, not to
#: do any of the role's real work, so it asks for nothing more than an
#: acknowledgement.
_WARMUP_PROMPT = "Reply with a single word once your session is ready. Do nothing else."


class WarmupNotSupportedError(ValueError):
    """Raised when `warm()` is asked to warm a provider that declares
    `supports_session = False` (`ocr`, which re-diffs the repository fresh
    on every dispatch and has no conversation to establish). A caller
    error, not a no-op -- the same disposition `providers.base.
    SessionNotSupportedError` gives a session id handed to `build_command`.
    """


class OnCapacity(Enum):
    """What `warm()` does with a provider that has no capacity for the model."""

    #: Wait it out, as a dispatch does (`exhaustion.at_capacity()`).
    WAIT = "wait"
    #: Return the failure at once: the caller has a later warmup that waits.
    RETURN = "return"


@dataclass(frozen=True)
class WarmupOutcome:
    """One warmup's result -- a distinct outcome from `dispatch.py`'s
    three-way `DispatchClassification`, never folded into it (see this
    module's own docstring and the plan's *Design / cross-PR notes*).

    `tool` and `spec` (the resolved `agent:model:effort` triple) are set on
    every outcome, success or failure, so a caller reporting a failure
    never has to re-derive which model it was warming. `session_id` is set
    only when `ok`; `reason` and `raw_tail` are set only when not --
    `raw_tail` is the warmup dispatch's own log tail, verbatim, never an
    empty string substituted for "no id found".
    """

    ok: bool
    tool: str
    spec: str
    session_id: str = ""
    reason: str = ""
    raw_tail: str = ""
    #: The warmup failed because the provider had no capacity for the model:
    #: still none when its retries ran out, or none on the one try
    #: `OnCapacity.RETURN` allows.
    at_capacity: bool = False
    #: The runner killed the warmup at `WARMUP_TIMEOUT_SECONDS`.
    timed_out: bool = False


def _spec(model: ResolvedModel) -> str:
    """The resolved `agent:model:effort` triple, matching
    `plan/orchestrate.py`'s own `_spec()` -- every abort/failure message
    across this project names a model the same way."""
    return f"{model.adapter}:{model.model}:{model.effort}"


def _extract_codex(raw_output: str) -> str:
    """`thread_id` from the `{"type":"thread.started","thread_id":"..."}`
    line codex's warmup dispatch emits."""
    for event in iter_json_lines(raw_output):
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            if thread_id:
                return str(thread_id)
    return ""


def _extract_agy(raw_output: str) -> str:
    """`conversation_id` from the `{"event":"init","conversation_id":"..."}`
    line agy's `--output-format stream-json` warmup dispatch emits."""
    for event in iter_json_lines(raw_output):
        if event.get("event") == "init":
            conversation_id = event.get("conversation_id")
            if conversation_id:
                return str(conversation_id)
    return ""


#: `opencode` never writes the id to stdout at all -- it surfaces as
#: `session.id=ses_...` in the `--print-logs` stderr, which the runner's
#: `merge_logs` interleaves into the same outfile as
#: `{"type":"log","text":"..."}` lines. A plain regex over the whole
#: output finds it regardless of which line it landed on, and survives
#: JSON-string escaping unchanged since the id itself contains nothing
#: that escaping would alter.
_OPENCODE_SESSION_RE = re.compile(r"session\.id=(ses_[A-Za-z0-9_-]+)")


def _extract_opencode(raw_output: str) -> str:
    match = _OPENCODE_SESSION_RE.search(raw_output)
    return match.group(1) if match else ""


def _extract_omp(raw_output: str) -> str:
    """`id` from the LEADING `{"type":"session",...}` event `omp --mode
    json`'s warmup dispatch emits -- only the first non-blank line is
    read, unlike `iter_json_lines`'s tolerant skip-and-continue: a
    malformed or otherwise-shaped leading line fails outright rather than
    letting a session event further down the log stand in for "leading".
    """
    for line in raw_output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return ""
        if not isinstance(event, dict) or event.get("type") != "session":
            return ""
        session_id = event.get("id")
        return str(session_id) if session_id else ""
    return ""


def _extract_cursor(raw_output: str) -> str:
    """`cursor`'s id is the entirety of `agent create-chat`'s own output --
    it is not a prompt dispatch and prints nothing else."""
    return strip_done_marker(raw_output).strip()


#: One pure extractor per tool that goes through a warmup prompt dispatch
#: -- `claude` (generated locally, `_generate_local_session_id()`) and
#: `ocr` (`WarmupNotSupportedError`) are deliberately absent.
_EXTRACTORS = {
    "codex": _extract_codex,
    "agy": _extract_agy,
    "opencode": _extract_opencode,
    "omp": _extract_omp,
    "cursor": _extract_cursor,
}


def extract_session_id(tool: str, raw_output: str) -> str:
    """`raw_output` (a warmup dispatch's full log text) parsed for `tool`'s
    session id, per the per-tool rule in `_EXTRACTORS`. Returns `""` on any
    failure to find one -- truncated, malformed, or simply absent -- never
    raises. `KeyError` only for a tool with no warmup extractor at all
    (`claude`/`ocr`/an unknown name), which is a caller bug, not a parse
    failure this function should paper over.
    """
    return _EXTRACTORS[tool](raw_output)


def _generate_local_session_id() -> str:
    """`claude`'s id -- generated by this project itself rather than read
    out of a dispatch, the same `uuidgen`-equivalent the sources use."""
    return str(uuid.uuid4())


def warm(
    *,
    model: ResolvedModel,
    workdir: Path,
    log_path: Path,
    run_process_fn=None,
    limits: dict | None = None,
    wait_fn=None,
    on_capacity: OnCapacity = OnCapacity.WAIT,
) -> WarmupOutcome:
    """Warm `model`'s role's session and return its id, or the reason it
    could not be obtained.

    `model.role` is not otherwise read here -- the create-or-continue
    decision and the store lookup are PR 3/PR 4's job, not this module's;
    `warm()` always performs one warmup, unconditionally, when called.

    Raises `WarmupNotSupportedError` for a provider that declares
    `supports_session = False` (`ocr`) -- a caller error, since asking to
    warm a tool with no session concept is a bug in the caller, not a
    runtime outcome to report. A warmup that failed on an exhausted account
    or a model at capacity is waited out and re-run (`exhaustion.retry()`,
    with `limits` and `wait_fn`); a warmup killed at its timeout is tried
    again (`_retry_timeouts()`); any other failure is a setup failure,
    never retried, and the caller aborts on it directly. `on_capacity`
    takes the capacity wait away, and only that one.
    """
    provider = registry.get(model.adapter)
    tool = model.adapter
    spec = _spec(model)

    if not provider.supports_session:
        raise WarmupNotSupportedError(
            f"{tool} has no session support; warming it is a caller error"
        )

    if not provider.warmup_required:
        return WarmupOutcome(ok=True, tool=tool, spec=spec, session_id=_generate_local_session_id())

    def _once() -> tuple[WarmupOutcome, exhaustion.Outage | None]:
        outcome, raw_output = _retry_timeouts(
            provider, model=model, workdir=workdir, log_path=log_path, run_process_fn=run_process_fn,
            wait=wait_fn or wait_unless_stopped,
        )
        if outcome.ok:
            return outcome, None

        found = exhaustion.outage(raw_output, provider, limits)
        at_capacity = found is not None and found.kind is exhaustion.OutageKind.CAPACITY
        outcome = replace(outcome, at_capacity=at_capacity)
        if at_capacity and on_capacity is OnCapacity.RETURN:
            return outcome, None

        return outcome, found

    return exhaustion.retry(_once, label=tool, spec=spec, wait_fn=wait_fn)


def _retry_timeouts(
    provider, *, model: ResolvedModel, workdir: Path, log_path: Path, run_process_fn, wait,
) -> tuple[WarmupOutcome, str]:
    """`_warm_once()`, tried again while the runner kills it at its
    timeout: `WARMUP_ATTEMPTS` tries in all, `WARMUP_RETRY_WAIT_SECONDS`
    apart. `wait(seconds)` returns True when a stop arrived, which ends the
    tries with the last result."""
    attempt = 1
    while True:
        outcome, raw_output = _warm_once(
            provider, model=model, workdir=workdir, log_path=log_path, run_process_fn=run_process_fn,
        )
        if not outcome.timed_out:
            return outcome, raw_output
        if attempt == WARMUP_ATTEMPTS:
            reason = f"warmup timed out after {WARMUP_TIMEOUT_SECONDS}s, {WARMUP_ATTEMPTS} attempts"
            return replace(outcome, reason=reason), raw_output

        attempt += 1
        console.report(
            model.adapter,
            f"{_spec(model)}: warmup try {attempt}/{WARMUP_ATTEMPTS} in {WARMUP_RETRY_WAIT_SECONDS}s",
        )
        if wait(WARMUP_RETRY_WAIT_SECONDS):
            return outcome, raw_output


def _warm_once(
    provider, *, model: ResolvedModel, workdir: Path, log_path: Path, run_process_fn,
) -> tuple[WarmupOutcome, str]:
    """One warmup dispatch of `warm()`, and the log it wrote."""
    tool = model.adapter
    spec = _spec(model)
    run = run_process_fn or run_process
    workdir = Path(workdir)
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = provider.build_warmup_command(prompt=_WARMUP_PROMPT, model=model.model, effort=model.effort)
    result = run(
        cmd,
        cwd=str(workdir),
        timeout=WARMUP_TIMEOUT_SECONDS,
        outfile=str(log_path),
        mode=provider.exec_spec.mode,
        merge_logs=provider.exec_spec.merge_logs,
        env=env_mod.filtered_env(),
    )

    # Defensive, as in `dispatch.run_role()`: `runner.run` always opens
    # `outfile` before doing anything else, so a missing file should be
    # unreachable in practice -- `raw_output` falls back to `""` rather than
    # raising, so a timeout still names itself as a timeout below even in
    # that unreachable case, instead of being reported as a missing file.
    raw_output = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    tail = raw_output.strip()[-400:] or f"no output at {log_path.name}: warmup produced no log file"

    # The runner's own report, never `result.rc == 124`: a child can exit
    # 124 of its own accord, and calling that a timeout misnames the
    # failure in the reason this returns. Taken from `RunResult`, never
    # recovered from `raw_output` -- that stream is the agent's, and an
    # agent that read the file documenting the marker quotes it verbatim.
    if result.timed_out:
        console.report(tool, f"warmup timed out after {WARMUP_TIMEOUT_SECONDS}s")
        return WarmupOutcome(
            ok=False, tool=tool, spec=spec,
            reason=f"warmup timed out after {WARMUP_TIMEOUT_SECONDS}s",
            raw_tail=tail, timed_out=True,
        ), raw_output

    if result.rc != 0:
        # A nonzero, non-timeout exit (e.g. `agent create-chat` failing with
        # "Error: not logged in") is a failed dispatch regardless of what it
        # printed -- `cursor`'s extractor in particular has no id-shaped
        # check of its own and would otherwise hand the error text back as
        # if it were a session id.
        return WarmupOutcome(
            ok=False, tool=tool, spec=spec,
            reason=f"warmup exited {result.rc}",
            raw_tail=tail,
        ), raw_output

    if not raw_output:
        return WarmupOutcome(
            ok=False, tool=tool, spec=spec,
            reason="warmup produced no log file",
            raw_tail=tail,
        ), raw_output

    session_id = extract_session_id(tool, raw_output)
    if not session_id:
        return WarmupOutcome(
            ok=False, tool=tool, spec=spec,
            reason="warmup produced no session id",
            raw_tail=tail,
        ), raw_output

    return WarmupOutcome(ok=True, tool=tool, spec=spec, session_id=session_id), raw_output
