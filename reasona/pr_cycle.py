"""Drives one PR unit through dev-ralf's actual cycle -- worker.md's
"Pipeline you run": ``develop -> review (max 8 cycles) -> bug+compliance
scan (parallel, max 8 cycles)``. `reasona.ship_gate` and
`reasona.final_phase` pick up after this returns.

**Why this exists instead of a bigger `plan.yaml`.** The number of review
cycles, whether bugbot+compliance even run, and whether a MUST_FIX
recurrence earns a bounded model escalation are all facts only known AFTER a
role's actual output is parsed -- this cannot be predeclared as a fixed
`plan.yaml` DAG (docs/ARCHITECTURE.md §1). the former framework can create follow-up
tasks from inside a run (`POST /tasks/self-create`), but that puts the
decision in the AGENT, which is the one thing this project exists to avoid:
disposition comes from section membership, and budget/recurrence/convergence
from `cycle_gate`, with no model in the loop.

So the driver runs OUTSIDE the agent, one level up. Each role dispatch runs
the tool's own CLI directly through `reasona.agent.dispatch` (PR 5,
docs/plans/01-native-agent-provider.md), and the agent's structured output
comes back through a file the prompt tells it to write.

**Two budget mechanisms, two different failure modes.** The 8/8/16 cycle
caps inherited from dev-ralf are a ceiling, not a cost; what actually spends
is how expensive each cycle is and how many run before a doomed PR gives up:

- *Cost per cycle* -- `cycle_gate.recheck_route()`. When a dev fix touched
  only files already named in the findings it was fixing, the next pass is a
  BOUNDED recheck (confirm + regression, `recheck.md`, the cheaper `recheck`
  model) instead of a full omission hunt. Scan roles get the same treatment
  through a scope suffix rather than a separate prompt, since their prompts
  come from an external skill contract.
- *Number of cycles* -- `cycle_gate.ConvergenceTracker`. `RecurrenceTracker`
  only fires when the SAME finding survives, so a PR emitting fresh findings
  every cycle used to burn the whole stage cap. Non-convergence now exits at
  3 cycles, and a stuck INCONCLUSIVE role at 3 attempts.

Which rule ended a unit is recorded by `cycles_log`, so the caps can
eventually be re-derived from measurement instead of inherited on faith.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable
from functools import partial
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass, field, replace
from pathlib import Path

from reasona import (
    _shell, ci_fix, ci_gate, config_file, console, cycles_log, file_kind, fix_account, ledger, memory,
    plan_compile, recurrence_judge, role_preamble, run_artifacts,
)
from reasona.plan import doc_move_check
from reasona.agent import dispatch as agent_dispatch
from reasona.agent import role_prompt
from reasona.agent import warmup
from reasona.agent import worktree_guard
from reasona.agent.providers import registry
from reasona.agent.providers.base import SessionExistence, UnknownProviderError
from reasona.cycle_gate import (
    ConvergenceTracker,
    FixBudget,
    RecurrenceTracker,
    evaluate,
    recheck_route,
    name_paths,
)
from reasona.file_kind import FileKind
from reasona.finding_adapter import (
    MISSING_BLOCK_CAUSE,
    Disposition,
    Finding,
    ReviewResult,
    RoleStatus,
    Severity,
    convergent_keys,
    demote_pr_meta_findings,
    merge,
    parse_ocr_result,
    parse_role_output,
    prior_location_context,
)
from reasona.model_config import ResolvedModel
from reasona.prompt_profile import available_profiles, resolve_prompt

# The wire shape is a property of the PROMPT, not the role -- see
# `finding_adapter.parse_role_output()`. This module used to keep a
# role -> parser table (`bugbot`/`compliance` -> KV), which was correct only
# for a profile that delegates those roles to dev-ralf's external skills.
# This project's own `rust-dev` profile asks all of them for the `||` text
# contract, and the table turned that valid output into a hard scan abort.


@dataclass
class RoleRunResult:
    role: str
    cycle: int
    review_result: ReviewResult
    raw_output_path: Path
    error_detail: str | None = None
    # Set by `_mark_guard_tripped()` when this dispatch's STEP (not
    # necessarily this dispatch itself) tripped `worktree_guard` -- lets a
    # caller (`run_final_audit()`'s own guard-retry budget) tell a
    # guard-caused INCONCLUSIVE apart from one the role's own output
    # produced, without inspecting `error_detail` text.
    guard_tripped: bool = False
    # Set by `final_phase.run_final_audit()` on its own compliance dispatch
    # only -- never on the `_run_dev_fix()` fix dispatch it may also append
    # to the same list. `.role` alone stopped being a reliable way to
    # identify "this specific dispatch is the audit itself, not one of its
    # fixes" once that dispatch started carrying a round-scoped `label`
    # (`"final-audit-r{round_num}"`, distinguishing it from the SCAN
    # stage's own bare `role="compliance"` dispatch and from an earlier
    # round's identically-numbered cycle -- both of which used to silently
    # overwrite this dispatch's own log file). A hand-rolled test double
    # that builds `RoleRunResult(role=role, ...)` from the bare `role`
    # kwarg (ignoring `label`, unlike the real `pr_cycle.run_role()`)
    # would otherwise see this flip back to matching "compliance" again --
    # this field is set directly by the caller instead, immune to that.
    is_final_audit: bool = False
    # The session id this dispatch resumed or created, when session
    # resolution engaged at all (`run_role()`'s own `plan_name`/`stage_name`
    # gate) -- carried here, not re-derived from `session_store` at logging
    # time, so `_log()` records exactly what THIS dispatch actually used.
    # `""` for a dispatch with no session context (no `plan_name`, a
    # provider with no session support, `final_audit`).
    session_id: str = ""
    # `fix_account.summarize()` of THIS dispatch's own `fixed:`/`not fixed:`
    # lines -- set only on a dev fix dispatch, `None` everywhere else.
    # Carried here rather than re-read at logging time because the raw
    # output file is written under a per-unit worktree that a shipped unit's
    # teardown removes (`cycles_log.record_dispatch()`'s own
    # `workdir`/`log_workdir` note).
    fix_account: dict | None = None
    # The commit `ci_gate.discard()` reverted away after this dispatch, when
    # it discarded one -- pinned under `ci_gate.DISCARDED_REF_PREFIX`, so it
    # is recoverable. Read by `final_phase.run_final_audit()` so the block
    # message can say the fix was MADE AND DISCARDED rather than never made:
    # the two look identical from `HEAD` alone, and only one of them means
    # dev did nothing.
    ci_discarded: str | None = None
    # The CI output that caused that discard. Carried beside the sha
    # because the sha alone tells a later cycle THAT the work was thrown
    # away, never WHY -- and the retry `cycle_gate.evaluate()` grants after
    # a discard is only worth dispatching if it can say which check failed.
    ci_discard_tail: str | None = None
    # Where that CI output was written IN FULL. `ci_discard_tail` is bounded
    # by `ci_gate.TAIL_BYTES` because it goes into a prompt; this path is not
    # bounded at all, because it goes to a person. A scan cycle reverted by
    # a 13-test binary left no record of WHICH test failed once the tail
    # window cut it, and 180 later reruns under load reproduced nothing --
    # there was no original assertion left to compare against.
    ci_discard_log: str | None = None
    # How the gate over this fix ended when it never finished
    # (`CiRun.summary()`), `None` when it finished or did not run. The fix
    # commit is on HEAD all the same, with no verdict on it.
    ci_unfinished: str | None = None
    # Set on a CI-fix round only: where the failing gate output it was sent
    # to repair was kept in full (`ci_fix.run_rounds(preserve_dir=...)`). A
    # failure a round repairs is never discarded, so `ci_discard_log` never
    # names it.
    ci_fail_log: str | None = None
    # What this fix left MODIFIED in the worktree without committing, when it
    # moved HEAD nowhere -- `()` otherwise, including every fix that
    # committed. Read after the CI gate, so it names only what is still
    # there for a retry to act on. See `cycle_gate.evaluate()`'s
    # `last_fix_uncommitted` for why "did nothing" and "did the work,
    # skipped the commit" must not share one verdict.
    uncommitted_paths: tuple[str, ...] = ()
    # The CI-fix rounds `ci_fix.run_rounds()` dispatched on top of this fix
    # when its gate failed, each its own dispatch -- returned for the caller
    # to log beside the fix, since `_run_dev_fix()` has no `cycles_log`
    # context of its own.
    ci_fix_rounds: list["RoleRunResult"] = field(default_factory=list)
    # The model a dev fix actually ran on -- the escalated one when
    # escalated -- set by `_run_dev_fix()` for `cycles_log` to record.
    model: ResolvedModel | None = None
    # `agent_dispatch.DispatchResult.returncode`/`.duration_seconds`/
    # `.timed_out` -- the actual subprocess return, carried through so
    # `_log()`/`cycles_log.record_dispatch()` can persist it as a queryable
    # field rather than leaving it buried inside `error_detail`'s free text
    # (`"dispatch exit=124 ..."`, which requires knowing 124 is this
    # project's own timeout convention to mean anything). `None`/`0.0`/
    # `False` for the `provider is None` file-wait fallback path in
    # `run_role()` below, which never sees a `DispatchResult` at all -- see
    # `docs/ARCHITECTURE.md` §3.73 for the incident this closes.
    # `started_at` is `DispatchResult.started_at`, `None` on the same path.
    returncode: int | None = None
    duration_seconds: float = 0.0
    started_at: float | None = None
    timed_out: bool = False


#: Roles that start a conversation of their own on every dispatch, never one
#: resolved from the unit's session store: the recurrence judge runs on the
#: dev model, so the store would hand it the dev's own fix session.
_FRESH_SESSION_ROLES = frozenset({recurrence_judge.ROLE})


class ModelUnavailableAbort(Exception):
    """Raised by `run_role()` when a dispatch's `DispatchClassification`
    (`reasona.agent.dispatch`) comes back `MODEL_UNAVAILABLE` -- a
    marker match, or the second consecutive empty/unparseable dispatch on
    the same role. Unwinds every loop and helper in `run_pr_cycle()` in
    one throw, so nothing AFTER the raising batch is ever dispatched --
    no dev fix, no next review cycle, no scan stage. A sibling already in
    flight in the SAME concurrent fan-out batch (PR 9) still runs to
    completion, and its result is carried on `.completed` below, not
    silently lost.

    `reason` names the role, the resolved `agent:model:effort`, and the
    verbatim marker (worker.md's own contract for this hard blocker); a
    plain TRANSIENT dispatch never raises this and keeps going through
    `RoleStatus.ERROR` -> `cycle_gate.evaluate()` exactly as before.
    """

    def __init__(
        self, result: RoleRunResult, *, reason: str, model: ResolvedModel, at_capacity: bool = False,
    ):
        super().__init__(reason)
        self.result = result
        self.reason = reason
        self.model = model
        # The provider had no capacity for the model and still had none
        # after `exhaustion.at_capacity()`'s retries. `_dispatch_batch()`
        # goes on without such a role when another of its phase answered.
        self.at_capacity = at_capacity
        # Sibling dispatches from the SAME `_dispatch_reviewer_set()` batch
        # that completed successfully before this one hard-blocked --
        # `_dispatch_reviewer_set()` fills this in so `run_pr_cycle()`'s
        # `except ModelUnavailableAbort` handler can still `_log()` them
        # instead of silently dropping dispatches that actually ran and
        # wrote to `rundir`. Empty for every raise site outside that batch.
        self.completed: list[tuple[RoleRunResult, ResolvedModel]] = []


@dataclass
class CycleResult:
    verdict: str  # "PASS" | "PASS_WITH_NOTES" | "FAIL" | "ABORT" | "INCONCLUSIVE" | "STOPPED"
    stage: str  # "review" | "scan" -- which stage produced the terminal verdict
    reason: str
    review_cycles: int = 0
    scan_cycles: int = 0
    role_results: list[RoleRunResult] = field(default_factory=list)
    # Carried out so the merge tail can continue the SAME budget and
    # recurrence state rather than starting fresh. A final audit that got its
    # own budget would let a PR spend 8+8+2 fix cycles while every stage
    # reports itself within cap, and a fresh RecurrenceTracker would forget
    # that a finding the audit raises had already survived a fix earlier.
    budget: FixBudget | None = None
    recurrence: RecurrenceTracker | None = None
    #: The `command_scan` output the scan stage stopped on: dev declined
    #: it, or a fix left it as it was. `""` when the command passed or
    #: none ran. Not a verdict: the stage still passes, and the caller
    #: reports what is left.
    accepted_failure: str = ""


@dataclass(frozen=True)
class CommandCheck:
    """One run of an operator command that scans beside bugbot and
    compliance (`run_pr_cycle(command_scan=...)`)."""

    passed: bool
    output: str  # the command's output, its end only when long
    detail: str  # "exit 2 in 13.0s"
    #: What dev writes in its account to decline the failure:
    #: `not fixed: <name> -- <why>`.
    name: str = "command"
    #: The command finished on its own, so its exit judges the tree. A
    #: time limit or a command that could not start judges nothing.
    judged: bool = True


def _command_finding(check: CommandCheck, masked: str) -> Finding:
    """A failing command as one MUST_FIX, its output the evidence. The
    description holds the output with the head masked and no timing, so
    the same failure keeps one `Finding.key()` across cycles."""
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path=check.name, line=None, symbol=None,
        contract=f"`{check.name}` must pass; it failed. Its output:\n{masked}",
        scenario=f"`{check.name}` ran over this worktree ({check.detail}) and reported the findings above",
        fix=(
            "Fix the cause of each finding. If no code change can resolve one, account for it as "
            f"`not fixed: {check.name} -- <the findings left and why>`"
        ),
    )


def _without_head(output: str, head: str | None) -> str:
    """`output` with the head commit masked, so two runs over different
    commits compare by what they found."""
    if not head:
        return output
    for width in (len(head), 12, 10, 8, 7):
        output = output.replace(head[:width], "<head>")
    return output


#: What separates the locations one account line names (`a.rs, b.rs`).
_LOCATION_SPLIT_RE = re.compile(r"[\s,]+")


def _declined(name: str, account: list[fix_account.AccountLine]) -> bool:
    """Whether dev's last fix account declined the command `name` itself:
    a location that is exactly `name`, not a path that contains it."""
    return any(
        line.outcome == "not_fixed" and name in _LOCATION_SPLIT_RE.split(line.location.strip())
        for line in account
    )


class _CommandRuns:
    """`command_scan` at most once per head: a cycle that changed nothing
    (a retry, a reconfirmation) reads the last result again."""

    def __init__(self, command_scan: Callable[[Path], CommandCheck], workdir: Path):
        self._scan = command_scan
        self._workdir = workdir
        self._last: tuple[str, CommandCheck] | None = None

    def check(self) -> tuple[CommandCheck, str | None]:
        head = cycles_log.head_sha(self._workdir)
        if head is not None and self._last is not None and self._last[0] == head:
            return self._last[1], head
        check = self._scan(self._workdir)
        if head is not None:
            self._last = (head, check)
        return check, head


def _build_role_description(prompt: str, role: str = "reviewer") -> str:
    """Wraps a role's prompt in the invariants and the closing instruction --
    the single point every role dispatch passes through, so every caller
    (this module's own review/scan prompts, `final_phase`'s conflict/CI-fix
    prompts, `gh_pr`'s PR-summary prompt, `gh_review`'s fix prompt) gets the
    wrap exactly once regardless of whether its own prompt text came from
    `reasona.agent.role_prompt`'s unwrapped task builders or was built
    by hand.

    **The commit-message task-id stamp this used to add is gone.** It
    existed only so the former framework's janitor could attribute a completed task's
    work by `git log --grep=<task_id>` when merge-back needed to find it
    (`docs/ARCHITECTURE.md` §3.21). PR 5 (docs/plans/01-native-agent-
    provider.md) removes the dispatcher that did the merge-back; nothing
    reads this stamp anymore, so it is no longer written.

    **No file-handoff instruction anymore -- give the answer directly.**
    Every role used to be told to write its ENTIRE output to a dedicated
    `raw_output_path` file as an explicit final action; `run_role()` now
    extracts the same text straight from the CLI's own terminal answer
    (`provider.extract_result()`, the identical mechanism `ocr` -- a tool
    with no write access at all -- already used) and writes it to that path
    ITSELF, so every downstream reader keeps working unchanged; only who
    produces the artifact differs. This closes a whole incident class at
    the root rather than mitigating it: a role that revises its own account
    across several `Write` calls to one file can have a LATER write
    silently drop content only an EARLIER write had (a real incident: a
    `not fixed:` line's own `-- <why>` survived one write and was gone from
    the next, with no prompt or content error involved) -- there is no
    longer a separate, re-writable artifact for that to happen to. Verified
    empirically before this change: the CLI's own terminal answer event
    carries a 100KB, 240-item synthetic reply back byte-for-byte with zero
    truncation, well past any real review report's size.

    `role` selects which invariant block opens the prompt
    (`reasona.role_preamble`) -- `backend` gets the commit contract, every
    other role gets the read-only one. It defaults to the review-shaped set
    because that is the safe side of the split: a role wrongly told not to
    write produces a visible refusal, while one wrongly told it may write can
    dirty a worktree nothing expected it to touch.
    """
    return role_preamble.prefix(
        f"{prompt}\n\n"
        "---\n"
        "When you are completely done, give your ENTIRE output above (the "
        "markdown report AND the RESULT block, verbatim, nothing added or "
        "removed) directly as your final answer -- do not write it to a "
        "file, say it as your response text -- then stop.",
        role_preamble.role_kind(role),
    )


#: The `[Worktree]:` identity line `_pr_unit_context_block()` appends to
#: every packaged reviewer prompt.
_WORKTREE_LINE_RE = re.compile(r"^\[Worktree\]: .*\n?", re.MULTILINE)


def _build_ocr_background(prompt: str) -> str:
    """The same reviewer prompt, minus everything that names a path.

    `ocr` gets this instead of `_build_role_description()`'s wrap, as
    `--background` rather than as a turn instruction. Three things that
    wrap adds are true only of an agent with a worktree, and `ocr` is not
    one: `role_preamble`'s invariants (STAY IN THE WORKTREE, ONE OUTPUT
    CHANNEL, DO IT YOURSELF -- it has no worktree, no output file and no
    subagents), the closing file-handoff instruction, and the context
    block's `[Worktree]:` line. Everything `ocr` can actually act on --
    the plan section, the manifest files, the evaluation criteria, the
    `[Current PR unit]:` identity -- passes through untouched.

    They are not merely inert left in. Told to read from a worktree path,
    `ocr`'s review model calls its own `file_read` tool with
    `<worktree>/<file>`, and `ocr` resolves that as `git show HEAD:<path>`
    without relativizing it -- git reads the leading `/` as repo-root-
    relative and every read fails `path '<path>' exists on disk, but not
    in 'HEAD'` (observed on project-e plan 51 PR4: all 14 reads, across a plan
    doc, a YAML config and a Rust test). `--repo` is not the lever there:
    `--repo <abs>` and `--repo .` produce byte-identical `ocr review
    --preview` output and that listing is already repo-relative, so the
    absolute prefix could only have come from this text.
    """
    return _WORKTREE_LINE_RE.sub("", prompt).strip()


def _provider_or_none(adapter: str):
    """The registered provider, or `None` for an adapter nobody registered.

    `run_role()` reads one capability off the provider (`reads_paths`)
    before it dispatches, and an unregistered adapter has none to read. It
    is not this function's job to reject one either: a caller injecting
    `run_role_fn`/`run_process_fn` legitimately names a double that no
    registry entry backs, and a genuinely misconfigured
    `.reasona/reasona.yml` still fails loudly one frame down in
    `agent_dispatch.run_role()`, which looks the same name up for real.
    `None` therefore means "assume the defaults", and the default
    (`reads_paths = True`) is the path every provider but `ocr` takes.
    """
    try:
        return registry.get(adapter)
    except UnknownProviderError:
        return None


def _collect_stdout_result(
    *, provider, dispatch, log_path: Path, raw_output_path: Path,
    file_key: str, cycle: int, session_id: str,
    session_probe_fn=None,
    tracker: agent_dispatch.DispatchTracker | None = None,
    tracker_key: str | None = None,
) -> RoleRunResult:
    """Build a `RoleRunResult` for a provider that prints its result instead
    of writing the handoff file (`reads_paths = False` -- only `ocr`).

    `run_role()`'s ordinary path waits for the agent to write
    `raw_output_path` as its final action. `ocr` never can: it is a diff
    scanner, not an agent with a write tool, so that wait could only ever
    time out into `INCONCLUSIVE` -- which is exactly what it did on every
    `ocr` dispatch this project has ever made (`parse_ocr_result()` had no
    production caller at all, and 01-4-review-ship-hardening pr-1's
    "completed a full turn, real content in its own log, never wrote the
    file" incident is this, not an ambiguous one-off).

    The log holds one JSON object plus the runner's done marker, which
    `provider.extract_result()` strips. It is written out to
    `raw_output_path` so the rest of the pipeline sees the same artifact
    shape every other role produces. Anything unparseable is
    `INCONCLUSIVE` (verification did not run -- bounded retry), never a
    finding and never a silent pass; a nonzero exit stays `ERROR`.

    `session_probe_fn`, when given by `run_role()` (only when THIS call
    resolved the session from the store), is called at most once, exactly
    where the unparseable branch below would otherwise call
    `_status_for_failed_dispatch()` unconditionally -- never on a dispatch
    that produced a usable result, since `probe_and_drop_session()` has its
    own side effect (dropping the entry) that must not fire on an ordinary
    success. `None` (the default) keeps every caller before this parameter
    existed on today's exact classification.

    `tracker`/`tracker_key`, when given, are `run_role()`'s own -- reset to
    0 the moment this call classifies `SESSION_LOST`, the same way an
    answering dispatch resets the streak, so the conversation's own empty
    dispatches never count toward the NEXT (fresh-session) dispatch's
    consecutive-empty streak. `None` leaves the streak untouched, matching
    every caller before this parameter existed.
    """
    def _failed(status: RoleStatus, detail: str) -> RoleRunResult:
        if status is RoleStatus.SESSION_LOST and tracker is not None:
            tracker.record(tracker_key, empty=False)
        return RoleRunResult(
            role=file_key, cycle=cycle,
            review_result=ReviewResult(role_status=status),
            raw_output_path=raw_output_path, error_detail=detail,
            session_id=session_id,
            returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
            started_at=dispatch.started_at, timed_out=dispatch.timed_out,
        )

    if not log_path.is_file():
        return _failed(
            RoleStatus.ERROR,
            f"no output at {log_path.name}; dispatch exit={dispatch.returncode}",
        )

    text = provider.extract_result(log_path.read_text(encoding="utf-8", errors="replace")).strip()
    raw_output_path.write_text(text, encoding="utf-8")

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        session_lost = session_probe_fn is not None and session_probe_fn() is SessionExistence.ABSENT
        status = _status_for_failed_dispatch(dispatch, session_lost=session_lost)
        return _failed(status, f"{provider.name} output is not JSON ({exc}); exit={dispatch.returncode}")

    if not isinstance(payload, dict):
        return _failed(
            RoleStatus.INCONCLUSIVE,
            f"{provider.name} output is {type(payload).__name__}, not a JSON object",
        )

    error_detail = None if dispatch.ok else (
        f"dispatch exit={dispatch.returncode} despite producing output; "
        f"stderr={dispatch.stderr_tail[:200]!r}"
    )
    return RoleRunResult(
        role=file_key, cycle=cycle,
        review_result=parse_ocr_result(payload), raw_output_path=raw_output_path,
        error_detail=error_detail, session_id=session_id,
        returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
        started_at=dispatch.started_at, timed_out=dispatch.timed_out,
    )


def _reads_as_an_answer(text: str) -> bool:
    """Whether `text` carries what a role was asked to end on: a review's
    block (`ReviewResult.missing_block`), or dev's account of a fix
    (`fix_account`). Prose with neither is not told apart from a note."""
    return not parse_role_output(text).missing_block or bool(fix_account.parse(text).lines)


def _answer(provider, log_text: str) -> str:
    """The dispatch's answer: the text its last turn ended on, unless that
    does not read as an answer and an earlier turn's does -- then the most
    recent one that does.

    project-d plan 07 pr-21: a command the role had left in the
    background finished after it answered, `claude` ran one more turn for
    it, and that turn's note ("the wait ended, the report stands") replaced
    the review as the dispatch's answer, and replaced dev's `fixed:` lines
    in the fix after it. Eleven review and seventeen dev dispatches in the
    run logs ended more than one turn. In most the last turn is the answer:
    a progress line came first, or the role restated or revised what it had
    said. So the last turn stands whenever it reads as an answer, and
    whenever no turn does.
    """
    last = provider.extract_result(log_text).strip()
    if _reads_as_an_answer(last):
        return last

    for text in reversed(provider.answers(log_text)):
        if _reads_as_an_answer(text):
            return text.strip()
    return last


def _collect_extracted_text_result(
    *, provider, dispatch, log_path: Path, raw_output_path: Path,
    file_key: str, cycle: int, session_id: str,
    session_probe_fn=None,
    tracker: agent_dispatch.DispatchTracker | None = None,
    tracker_key: str | None = None,
) -> RoleRunResult:
    """Build a `RoleRunResult` from a role's own final answer, extracted
    straight from its dispatch log (`provider.extract_result()`) instead of
    waited for as a separate file the role writes itself.

    The general-purpose sibling of `_collect_stdout_result()` above: that
    one's own `json.loads()` tail is `ocr`-specific (it emits `--input ocr`
    JSON, never having had a write tool to produce anything else with); every
    OTHER role's output is the plain MUST_FIX/ADVISORY/VERDICT text contract
    `parse_role_output()` already reads, whether it used to arrive via a
    written file or (now) the CLI's own terminal answer. See
    `_build_role_description()`'s own docstring for why this replaced the
    file-handoff wait, and the incident it closes.

    `session_probe_fn` -- see `_collect_stdout_result()`'s own docstring;
    the same lazy, at-most-once probe, threaded from `run_role()` alongside
    `session_id`.

    `tracker`/`tracker_key` -- see `_collect_stdout_result()`'s own
    docstring; the same reset on a `SESSION_LOST` classification.
    """
    def _failed(status: RoleStatus, detail: str) -> RoleRunResult:
        if status is RoleStatus.SESSION_LOST and tracker is not None:
            tracker.record(tracker_key, empty=False)
        return RoleRunResult(
            role=file_key, cycle=cycle,
            review_result=ReviewResult(role_status=status),
            raw_output_path=raw_output_path, error_detail=detail,
            session_id=session_id,
            returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
            started_at=dispatch.started_at, timed_out=dispatch.timed_out,
        )

    if not log_path.is_file():
        return _failed(
            RoleStatus.ERROR,
            f"no output at {log_path.name}; dispatch exit={dispatch.returncode}",
        )

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    # What a failed turn left behind is not the role's answer -- a progress
    # message, or the CLI's own error text (project-d plan 01 pr-19: a
    # revoked token's error was recorded as dev's report of its fix).
    failure = provider.failed_turn(log_text)
    text = "" if failure is not None else _answer(provider, log_text)
    raw_output_path.write_text(text, encoding="utf-8")

    if not text:
        # Same ambiguous-miss reasoning the old file-wait path applied to a
        # missing `raw_output_path`: a clean exit with no extractable final
        # answer is not evidence the role/model is down (a real incident
        # already showed a full, substantive turn can end without the
        # expected closing text) -- bounded retry, not a hard blocker. A
        # nonzero exit stays ERROR, same split as every other path here.
        session_lost = session_probe_fn is not None and session_probe_fn() is SessionExistence.ABSENT
        status = _status_for_failed_dispatch(dispatch, session_lost=session_lost)
        why = "no extractable final answer" if failure is None else f"the turn failed with no answer ({failure})"
        return _failed(
            status,
            f"{why}; dispatch exit={dispatch.returncode} "
            f"stderr={dispatch.stderr_tail[:200]!r}",
        )

    error_detail = None if dispatch.ok else (
        f"dispatch exit={dispatch.returncode} despite producing output; "
        f"stderr={dispatch.stderr_tail[:200]!r}"
    )
    return RoleRunResult(
        role=file_key, cycle=cycle,
        review_result=parse_role_output(text), raw_output_path=raw_output_path,
        error_detail=error_detail, session_id=session_id,
        returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
        started_at=dispatch.started_at, timed_out=dispatch.timed_out,
    )


#: Derives a fan-out element's session INDEX from its dispatch label --
#: `"reviewer"`/`"reviewer_2"`/... and `"ocr_reviewer"`/`"ocr_reviewer_2"`/...
#: (`_number_reviewer_elements()`), `"bugbot"`/`"bugbot_2"`/...
#: (`_number_bugbot_elements()`) -- matched at the START of the label so an
#: evidence-correction dispatch's compound label
#: (`"reviewer_2-evidence-correction-1"`, `_correct_incomplete_evidence()`'s
#: own naming) still resolves to the PARENT element's index rather than
#: falling through to the default. `compliance`/`backend`/
#: `backend-escalated` labels never match this pattern at all, which is
#: correct -- none of those roles fan out, so every dispatch of them is
#: legitimately index 1.
_FAN_OUT_SESSION_INDEX_RE = re.compile(r"^(?:(?:ocr_)?reviewer|bugbot)(?:_(\d+))?(?:-|$)")


def _session_index_for(label: str | None, role: str) -> int:
    match = _FAN_OUT_SESSION_INDEX_RE.match(label or role)
    if not match or not match.group(1):
        return 1
    return int(match.group(1))


#: Where a `warm_unit_sessions()` target's warmup log lands, keyed by the
#: session-store role (`ResolvedModel.role`) -- `(phase, kind, suffix)`.
#: `bugbot`/`compliance` warm under their OWN phase, matching the real
#: dispatch they warm ahead of (`run_pr_cycle()`'s scan stage); `recheck`
#: shares `review`'s phase/kind and adds the `recheck` suffix that
#: distinguishes it from a full review warmup -- the one place this
#: repository's own naming makes a bounded recheck visibly different from
#: a full review before either has dispatched anything.
_WARMUP_NAMING: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "dev": ("main", "dev", ()),
    "review": ("main", "review", ()),
    "recheck": ("main", "review", ("recheck",)),
    "bugbot": ("bugbot", "review", ()),
    "compliance": ("compliance", "review", ()),
    # Never reached by `warm_unit_sessions()` in production (`_warmup_
    # targets()`'s own docstring: "`resolve_unit_session()` is never called
    # for it anywhere in this project") -- `agent_dispatch.resolve_session()`
    # exempts this role before `warm_fn`/this path's `log_path` are ever
    # used. Present anyway so `resolve_unit_session()` stays computable for
    # any caller that passes it, matching `plan.orchestrate`'s own mapping.
    # This entry carries NO scope, so it can only ever produce
    # `final-warmup-review1-log_<model>.log` -- never the `final-r<n>-
    # warmup-...` the plan's field table gives a final-audit warmup. The
    # real producer of that name is `final_phase._warm_audit_session()`,
    # which passes `scope=f"r{round_num}"` itself; a future caller reaching
    # THIS entry would get a name outside the table, so route it there
    # instead of extending this map with a round it cannot know.
    agent_dispatch.FINAL_AUDIT_ROLE: ("final", "review", ()),
}


def _warmup_log_path_for(rundir: Path, *, phase: str, model: ResolvedModel, naming_index: int) -> Path:
    """Where one warmup dispatch's log lands. `naming_index` is the FILE
    NAME's index field -- the target's position in its fan-out, from 1 --
    never the session index the store is keyed by; see
    `resolve_unit_session()`'s own docstring for why the two differ.

    `phase` is the caller's own -- `resolve_unit_session()` forwards
    whatever it was given, never re-derived here. `kind`/`suffix` stay a
    `model.role` lookup: unlike `phase`, they never vary by WHICH dispatch
    a role's session serves (a `dev` fix is always `kind="dev"`, a
    `bugbot`/`compliance` fix always `kind="review"`), so there is nothing
    for a caller to disagree with `_WARMUP_NAMING` about there."""
    _phase, kind, suffix = _WARMUP_NAMING[model.role]
    return run_artifacts.warmup_log_path(
        rundir, phase=phase, kind=kind, index=(naming_index if kind == "review" else None),
        suffix=suffix, model=f"{model.adapter}:{model.model}:{model.effort}",
    )


def resolve_unit_session(
    *,
    model: ResolvedModel,
    phase: str,
    index: int,
    naming_index: int,
    workdir: Path,
    repo_workdir: Path,
    plan_name: str,
    stage_name: str,
    rundir: Path,
    resolve_session_fn=agent_dispatch.resolve_session,
    on_capacity: warmup.OnCapacity = warmup.OnCapacity.WAIT,
) -> agent_dispatch.SessionResolution | warmup.WarmupOutcome:
    """The one place `run_role()`, `warm_unit_sessions()`, and
    `orchestrate.dispatch_unit_cycle0()` all go through to resolve
    (warm-or-reuse) one role/index's session for exactly one dispatch.

    Session storage is anchored to `repo_workdir` -- the TOP-LEVEL repo,
    matching `reasona.ledger`'s own convention (`session_store.py`'s own
    module docstring: "anchored the same way `ledger.py` is") -- never
    `workdir` (this unit's own git worktree), which
    `reasona.worktree.remove_unit_worktree()` deletes outright on a
    successful ship. The warmup dispatch ITSELF still has to run inside
    `workdir` though (the plan's own cross-PR note: "a session warmed in one
    unit's worktree has that unit's tree as its context"), so `warm_fn`
    closes over `workdir` and runs the real `warmup.warm()` against it
    regardless of the `workdir` value `resolve_session()` itself forwards
    (that forwarded value is always `repo_workdir`, the storage anchor, not
    a real dispatch directory).

    `model.role` -- not a caller-supplied `role`/`label` string -- is the
    session-store role key: every `review_all` element resolves with
    `role="review"` and every `recheck_all` element with `role="recheck"`
    regardless of the bare `"reviewer"` dispatch role/label
    `_dispatch_reviewer_set()` gives both, so a review fan-out and a
    BOUNDED recheck fan-out never collide even though they share dispatch
    labels; a plain vs. escalated dev fix both resolve `role="dev"` (only
    the model STRING changes on escalation, never `ResolvedModel.role`), so
    an escalated fix correctly resumes the very session cycle-0 created.

    `index` and `naming_index` are two DIFFERENT numbers for one fan-out
    element and neither substitutes for the other. `index` is the SESSION
    index -- `_session_index_for()`'s reading of the `reviewer`/
    `reviewer_2`/`ocr_reviewer` identity label, where `ocr` counts against
    its own separate counter -- and it is what the session store is keyed
    by. `naming_index` is the FILE NAME's index field: the element's
    position in the whole fan-out, from 1, counting `ocr` too, the same
    number `_dispatch_reviewer_set()` names its real dispatches under
    (docs/plans/03-run-log-naming.md's own PR 2 item). Feeding one number
    to both jobs put a warmup log and a cycle log for two DIFFERENT models
    under the same `review1` in one run directory; feeding the naming
    number to the store instead is the older incident
    `_number_reviewer_elements()`'s own docstring records. Roles that never
    fan out (`dev`, `compliance`) pass 1 for both.

    `phase` -- the session-store key's other half
    (docs/plans/03-run-log-naming.md PR 5) -- is the CALLER's own, never
    derived here: `agent.dispatch.resolve_session()`'s own contract is "the
    caller names its own phase; this function never derives one," and this
    function is one of its callers. `warm_unit_sessions()` has no dispatch
    phase of its own (it warms ahead of cycle 0), so it supplies
    `_WARMUP_NAMING[model.role][0]` -- the same value `_warmup_log_path_for()`
    would otherwise fall back to. `run_role()` supplies the real dispatch's
    own `phase` argument instead, which disagrees with that lookup for every
    fix dispatch outside the `main` phase (the scan stage's `bugbot` fix
    resolves `model.role == "dev"`, whose lookup entry is `"main"`). The SAME
    `phase` value this function receives is threaded into
    `_warmup_log_path_for()` too, so a lazily warmed session's warmup log and
    its store entry always name the one phase this call was actually given.

    `on_capacity` reaches the warmup this call may run: a dispatch waits a
    provider at capacity out, `warm_unit_sessions()` does not.
    """
    dispatch_workdir = Path(workdir)

    # The unit worktree carries no `.reasona/` config; the repo root does.
    limits = config_file.resolve_limits(
        config_file.RUN_PLAN, project_cfg=config_file.load_project(repo_workdir), global_cfg=config_file.load_global(),
    )

    def _warm_in_unit_worktree(*, model, workdir, log_path):
        del workdir  # `resolve_session()`'s own anchor is `repo_workdir`; the real warmup dispatch belongs in THIS unit's own worktree instead.
        return warmup.warm(
            model=model, workdir=dispatch_workdir, log_path=log_path, limits=limits, on_capacity=on_capacity,
        )

    return resolve_session_fn(
        model=model, role=model.role, phase=phase, workdir=Path(repo_workdir),
        plan_name=plan_name, stage_name=stage_name,
        log_path=_warmup_log_path_for(rundir, phase=phase, model=model, naming_index=naming_index),
        index=index, warm_fn=_warm_in_unit_worktree,
    )


def _warmup_targets(
    resolved: dict[str, ResolvedModel], files: list[str] | None,
) -> list[tuple[int, int, ResolvedModel]]:
    """Every external role/index this unit should warm before cycle 0 --
    `dev`, each `review_all`/`recheck_all` element by its own index, each
    `bugbot_all` element likewise (unless the unit is docs-only, matching
    `_is_docs_only()`'s own skip in the scan stage), and `compliance`.
    `final_audit` is never in
    this list at all (the plan's own rule: never warmed, always a fresh
    session -- `resolve_unit_session()` is never called for it anywhere in
    this project).

    Filtered to `provider.warmup_required` targets only: a provider with
    `warmup_required = False` (`claude`, `muse`; also `ocr`, via its own
    `supports_session = False`) has no THROWAWAY warmup dispatch to run
    ahead of time -- `warmup.warm()` either mints a local id instantly
    (`claude`, `muse`) or never gets called at all (`ocr`, `resolve_session()`'s
    own exemption). `resolve_session()` no longer saves an entry for either
    of the first two at this call (`confirm_session()` is now the only
    write, and only the real dispatch that goes on to use the id ever calls
    it -- see that function's own docstring), so pre-resolving one of these
    here is no longer UNSAFE the way it once was: a discarded pre-warm here
    can no longer leave behind an entry the real dispatch would wrongly
    `--resume`. It is simply POINTLESS. Nothing is saved for a discarded
    `resolve_session()` result to reuse, so the real first dispatch
    (cycle-0 for `dev`, the first real review/scan dispatch for everything
    else) resolves its session exactly as if this batch had never touched
    it, paying for a `warm_fn` call this batch made and threw away. Leaving
    these roles OUT of this batch means that real first dispatch is the one
    and only call that ever resolves their session, so `new_session` lands
    on the dispatch that actually needs it and no `warm_fn` call goes to
    waste.

    Each entry is `(naming_index, session_index, model)` -- two different
    numbers for one fan-out element, both taken from the same
    `_number_reviewer_elements()` pass so neither can drift from what
    `_dispatch_reviewer_set()` does with it later.

    The SESSION index comes from `_session_index_for()` reading the element's
    identity label, never a bare positional `enumerate()`. A positional count
    is wrong there the moment `ocr` is mixed into the list: `ocr` counts
    against its own separate counter at dispatch time
    (`_dispatch_reviewer_set()`'s `ocr_idx`), so a list like
    `[ocr, codex, opencode]` resolves `codex`'s session as index 1 and
    `opencode`'s as index 2, not 2 and 3.

    The NAMING index is that positional count -- `enumerate(..., start=1)`
    over the whole fan-out, `ocr` included -- because that is what
    `_dispatch_reviewer_set()` puts in a real dispatch's file name. `ocr`
    itself is then dropped by the `warmup_required` filter below, so this
    list holds positions 2 and 3 for the example above: the same `review2`
    and `review3` those two models' own cycle logs will carry.
    """
    targets: list[tuple[int, int, ResolvedModel]] = [(1, 1, resolved["dev"])]
    for position, (role, label, m, _is_ocr) in enumerate(_number_reviewer_elements(
        resolved.get("review_all") or [resolved["review"]],
    ), start=1):
        targets.append((position, _session_index_for(label, role), m))
    for position, (role, label, m, _is_ocr) in enumerate(_number_reviewer_elements(
        resolved.get("recheck_all") or [resolved["recheck"]],
    ), start=1):
        targets.append((position, _session_index_for(label, role), m))
    if not _is_docs_only(files):
        for position, (label, m) in enumerate(_number_bugbot_elements(
            resolved.get("bugbot_all") or [resolved["bugbot"]],
        ), start=1):
            targets.append((position, _session_index_for(label, "bugbot"), m))
    targets.append((1, 1, resolved["compliance"]))
    return [t for t in targets if registry.get(t[2].adapter).warmup_required]


def warm_unit_sessions(
    *,
    workdir: Path,
    repo_workdir: Path,
    plan_name: str,
    stage_name: str,
    resolved: dict[str, ResolvedModel],
    rundir: Path,
    files: list[str] | None = None,
    resolve_session_fn=agent_dispatch.resolve_session,
) -> tuple[bool, str]:
    """Warm every external role's session for this unit, ONCE, before its
    cycle-0 dispatch -- `orchestrate._process_unit()`'s own call, right
    after the unit's worktree is ready and before `dispatch_cycle0_fn`.

    Every target dispatches CONCURRENTLY (a thread pool, one thread per
    target) -- the plan's own reasoning: "sequential warmups of N reviewers
    would serialize N times 120s of setup for no reason." A caller
    resuming a unit whose sessions are already stored pays almost nothing
    for this call: `resolve_unit_session()` finds the existing entry and
    returns without ever invoking `warmup.warm()` again, for every target.

    Returns `(True, "ok")` once every target resolved (warmed fresh or
    reused); `(False, reason)` naming the FIRST target, in DECLARATION
    order (never completion order -- same rule `_dispatch_reviewer_set()`
    follows for its own abort), whose warmup failed. The whole batch still
    runs to completion before this returns -- a sibling that already paid
    for its own warmup dispatch keeps that result on disk even when this
    call reports failure, so a retry of THIS unit does not re-pay for it.

    A provider with no capacity for a target's model is neither waited on
    here nor a failure, whatever the role. That target's first dispatch
    warms it again and waits there, where the unit is blocked or goes on
    without the role. A warmup the runner killed at its timeout on every
    try is left to the first dispatch the same way: a provider that sends
    nothing often answers again while dev's cycle 0 runs, and the first
    dispatch blocks the unit if it still cannot start the session.
    """
    targets = _warmup_targets(resolved, files)
    rundir = Path(rundir)
    rundir.mkdir(parents=True, exist_ok=True)
    if not targets:
        return True, "ok"

    def _warm_one(entry: tuple[int, int, ResolvedModel]):
        naming_index, index, model = entry
        # This batch warms ahead of cycle 0, before any real dispatch names
        # its own phase -- `_WARMUP_NAMING[model.role][0]` is the one
        # authority for what phase a PRE-warmed role's session lands under.
        phase, _kind, _suffix = _WARMUP_NAMING[model.role]
        return resolve_unit_session(
            model=model, phase=phase, index=index, naming_index=naming_index,
            workdir=workdir, repo_workdir=repo_workdir,
            plan_name=plan_name, stage_name=stage_name, rundir=rundir,
            resolve_session_fn=resolve_session_fn,
            # The role's first dispatch warms it again and waits there, once.
            on_capacity=warmup.OnCapacity.RETURN,
        )

    with ThreadPoolExecutor(max_workers=len(targets)) as executor:
        entries = [(target, executor.submit(_warm_one, target)) for target in targets]
        wait_futures([fut for _, fut in entries])

    for (_naming_index, index, model), fut in entries:
        try:
            result = fut.result()
        except Exception as exc:  # noqa: BLE001 -- a warmup thread's own bug
            # must not crash the whole run; report it the same way an
            # unusable worktree already does (`ensure_worktree_fn`'s
            # `RuntimeError`, above) -- a blocked unit, never an uncaught
            # exception escaping `run_plan()`.
            return False, (
                f"warmup failed for role {model.role!r} index {index} "
                f"({model.adapter}:{model.model}:{model.effort}): {exc!r}"
            )
        if isinstance(result, warmup.WarmupOutcome) and not result.ok:
            # Capacity first: a try can print the capacity notice and then
            # hang until killed, and that outcome carries both markers.
            handed_over = "at capacity" if result.at_capacity else "timed out" if result.timed_out else None
            if handed_over:
                # Left for the role's own first dispatch, which warms it
                # again and is where blocking the unit (or, at capacity,
                # going on without the role) is decided (`_dispatch_batch()`).
                console.report(
                    stage_name,
                    f"warmup: {model.role} index {index} ({result.spec}) {handed_over} -- "
                    "left for its first dispatch",
                )
                continue
            return False, (
                f"warmup failed for role {model.role!r} index {index} "
                f"({result.spec}): {result.reason}"
            )
    return True, "ok"


def run_role(
    *,
    workdir: Path,
    role: str,
    title: str,
    prompt: str,
    model: ResolvedModel,
    rundir: Path,
    cycle: int,
    phase: str = "main",
    name_scope: str | None = None,
    index: int | None = None,
    suffix: tuple[str, ...] = (),
    scope: str = "large",
    label: str | None = None,
    files: list[str] | None = None,
    tracker: agent_dispatch.DispatchTracker | None = None,
    tracker_key: str | None = None,
    plan_name: str | None = None,
    stage_name: str | None = None,
    repo_workdir: Path | None = None,
    session_index: int = 1,
    session_id: str = "",
    new_session: bool = False,
    resolve_session_fn=agent_dispatch.resolve_session,
) -> RoleRunResult:
    """Dispatch one role once via this project's own agent dispatcher
    (`reasona.agent.dispatch`), replacing `legacy run` on a one-step
    plan.

    Synchronous: the run drives the agent to completion and exits, so there
    is no polling and no server lifetime to own.

    Returns `role_status=ERROR` -- never a silent PASS -- when the agent's
    output file does not appear, matching worker.md -> *RESULT parsing*:
    "Missing block ... -> cycle FAIL", not "treat as clean". The run's exit
    code and stderr tail are carried in `error_detail` so a turn-budget death
    and a misconfigured adapter are distinguishable; `cycle_gate` collapses
    both into the same abort, which is the right gate decision and a useless
    diagnostic on its own.

    **A dispatch resolved from the store that then produces no usable
    result is checked once more before it earns that `ERROR`.** When
    `plan_name`/`stage_name` resolved this call's own session (never when
    the caller supplied `session_id` directly), the three "no usable
    result" branches (`_collect_stdout_result()`, `_collect_extracted_text_
    result()`, and this function's own `provider is None` fallback below)
    ask `agent_dispatch.probe_and_drop_session()` whether the resumed
    conversation is still there. An `ABSENT` answer classifies
    `RoleStatus.SESSION_LOST` instead of `ERROR`/`INCONCLUSIVE` and drops
    the stale entry, so the retry `cycle_gate.evaluate()` grants for it
    resolves a fresh session rather than resuming a conversation already
    confirmed gone (docs/plans/09-session-liveness.md PR 3).

    **The markerless `MODEL_UNAVAILABLE` streak asks the same probe.** A
    "second consecutive empty dispatch" carries no marker of its own, and a
    resumed conversation that went away between a role's first (TRANSIENT)
    dispatch and its retry produces exactly that streak. So before raising
    `ModelUnavailableAbort` on a markerless classification, a
    store-resolved dispatch asks `probe_and_drop_session()` too; `ABSENT`
    returns `SESSION_LOST` instead of aborting. A marker match (the tool's
    own exhaustion/auth text) and a `PRESENT`/`NOT_KNOWN` answer keep the
    immediate abort unchanged.

    **This function no longer guards the worktree itself.** PR 8 had it
    capture/enforce `reasona.agent.worktree_guard` around every single
    dispatch; PR 10 (docs/plans/01-1-model-spec-parser.md) moved that pair
    to STEP scope instead -- dev-ralf 0.25.0's own contract, one
    snapshot/check pair per step (one dispatch, or one batch of dispatches
    sharing the worktree), not one per `run_role()` call. A per-dispatch
    guard was only ever correct while a step's dispatches ran strictly
    sequentially; the moment two read-only roles share a worktree
    concurrently (PR 9), one role's "after" snapshot would contain the
    other's still-running activity. The caller now owns
    `worktree_guard.capture()`/`worktree_guard.enforce()` around the WHOLE
    step -- see `run_pr_cycle()`'s review/recheck/scan batches and
    `reasona.final_phase.run_final_audit()`'s single-role step -- and,
    on a trip, marks every `RoleRunResult` the step produced (not just the
    dispatch that happened to trip it) `RoleStatus.INCONCLUSIVE` rather
    than `ERROR`, since there is no way to attribute a mid-batch write to
    one of several dispatches sharing one worktree. `dev`/escalated-dev
    dispatches are never wrapped -- they are the one role kind meant to
    write.

    `label`, when given, distinguishes this dispatch's raw-output/log
    filenames and its `RoleRunResult.role` (so `cycles_log` records each
    reviewer separately) from another dispatch made under the SAME `role`
    at the SAME `cycle` -- needed when the review stage runs multiple
    independent reviewers (`role="reviewer"` for all of them) in one cycle.
    `role` itself is unchanged and still selects the dev-vs-review timeout
    and preamble (`reasona.agent.dispatch.role_dispatch_timeout`,
    `reasona.role_preamble.role_kind`), and every reviewer, no matter
    how many, is legitimately the `"reviewer"` role.

    `scope`/`title`/`files` are accepted only for call-site compatibility
    with `final_phase`/`gh_pr`/`gh_review` (every one of them injects this
    function) and no longer change any behavior. `scope` was a the former framework
    plan-step field with no equivalent in the new dispatcher; `title` was
    the plan step's cosmetic label. `files` stopped being forwarded as
    `owned_files` (PR 5 -- the the former framework janitor attribution path it fed no
    longer exists once merge-back does not either), though the plan's OWN
    `files:` declaration is still read elsewhere for parallelism. `port`
    was dropped from this signature entirely in PR 9
    (docs/plans/01-native-agent-provider.md), once every caller stopped
    passing it.

    `tracker`, when given, is the caller's own long-lived
    `agent_dispatch.DispatchTracker` -- passed straight through to
    `agent_dispatch.run_role(tracker=..., tracker_key=...)` so the per-role
    consecutive-empty streak `DispatchKind.MODEL_UNAVAILABLE`'s "second
    consecutive empty" trigger needs actually survives across dispatches.
    `run_pr_cycle()` holds ONE tracker for a unit's whole life and binds it
    onto every dispatch it makes (see that function's own docstring);
    omitting `tracker` here (the default) is what makes
    `agent_dispatch.run_role()` build a throwaway one-shot tracker instead,
    so a caller that only ever makes a single dispatch of a given role
    (`gh_pr`/`gh_review`, a bare unit test) keeps today's behavior -- every
    dispatch reads as a first offense, and `MODEL_UNAVAILABLE` can still
    fire from a marker match, just never from the streak.

    `tracker_key`, when given, REPLACES `file_key` (`label or role`) as the
    streak identity `agent_dispatch.run_role()` records against -- it never
    touches `raw_output_path`/`log_path`/`RoleRunResult.role`, which stay
    keyed by `file_key` exactly as before. This split matters because
    `file_key` alone is not a reliable identity: `_dispatch_reviewer_set()`
    is the ONE loop both the FULL review fan-out (`review_all`) and the
    BOUNDED recheck fan-out (`recheck_all`) call, so a review cycle's first
    reviewer and a LATER recheck cycle's first reviewer both dispatch under
    the bare label `"reviewer"` even though they are two independently
    resolved models (`resolved["review"]` vs `resolved["recheck"]`) --
    sharing one streak would let an empty dispatch from one and an empty
    dispatch from the other add up to a false `MODEL_UNAVAILABLE`, with the
    abort blaming whichever model happened to run second. `run_pr_cycle()`
    folds the dispatched `model`'s own identity into `tracker_key` for
    exactly this reason (see that function's own docstring); omitting it
    here (the default) falls back to `file_key`, unchanged for every other
    caller.

    `name_scope`/`index`/`suffix` are the phase-first naming scheme's own
    fields (docs/plans/03-run-log-naming.md), NAMING inputs only --
    `file_key` (`label or role`) stays the identity `cycles_log`,
    `RoleRunResult.role` and the `DispatchTracker` streak key all use,
    unaffected by any of them. `phase` is that same scheme's fourth field
    AND the session-store key's own segment: it is the value forwarded to
    `resolve_unit_session()` below (docs/ARCHITECTURE.md §3.96), so two
    dispatches of one role/index under two phases resolve two independent
    conversations. Picking it is never cosmetic -- re-phasing a dispatch
    because another value reads better in a file listing abandons that
    dispatch's stored conversation for a fresh one. `kind` is not one of
    these parameters: it is derived from `role` via
    `role_preamble.role_kind()`, the same dev-vs-review split the
    timeout/preamble selection already makes, so a call site never has to
    spell it redundantly. `index` is required by
    `DispatchDescriptor` whenever `kind == "review"` (every reviewer/
    recheck/bugbot/compliance dispatch) and forbidden when `kind ==
    "dev"` -- the field table's own rule.
    """
    del scope, title, files
    # ABSOLUTE, always. The agent runs inside a per-task git worktree, so a
    # relative path in its instructions resolves against THAT tree, not the
    # project root the driver reads from. Live symptom when this was
    # relative: the agent wrote into its own worktree, spent its remaining
    # turns hunting for the file the driver was asking about, and died on
    # `error_max_turns` while the driver reported ERROR.
    rundir = rundir.resolve()
    file_key = label or role
    group = run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=rundir, phase=phase, scope=name_scope, cycle=f"c{cycle}",
            kind=role_preamble.role_kind(role), index=index, suffix=suffix,
            model=f"{model.adapter}:{model.model}:{model.effort}",
        ),
    )
    raw_output_path = group.out
    log_path = group.log
    rundir.mkdir(parents=True, exist_ok=True)
    # Frees all three names this dispatch is about to write, keeping
    # whatever held them as `.prev<N>`. Only ever occupied by a `--restart`
    # or by a resume re-running an interrupted cycle -- see
    # `run_artifacts`'s own docstring for why those two cases are the ones
    # that must not lose their evidence.
    run_artifacts.rotate(*group.paths())

    # Session resolution (`docs/plans/01-2-session-reuse.md` PR 5) only
    # engages with a `(plan_name, stage_name)` to key the store by --
    # `final_phase.py`'s own callers (`sync`/`ship-fix`/`final_audit`) never
    # pass either, so this stays a no-op there and every dispatch keeps
    # today's exact behavior (no session flag reaches the provider at all).
    # `resolve_unit_session()` warms rarely here -- the dedicated
    # pre-cycle-0 batch (`warm_unit_sessions()`) already warmed every role
    # this project pre-warms, so a `main`-phase dispatch ordinarily just
    # finds the stored entry. It still HANDLES a fresh warmup itself, and
    # since the store key gained `phase` (docs/ARCHITECTURE.md §3.96) that
    # is a routine cost rather than an edge case: the batch warms `dev`
    # under `main` only (`_WARMUP_NAMING["dev"]`), so every unit's FIRST
    # `phase="bugbot"` scan fix misses the store and pays a warmup dispatch
    # inline -- the runtime consequence §3.96 records as accepted. The
    # remaining cases are a role this project deliberately never pre-warms
    # (`claude`/`ocr`) and a caller with no warmup phase of its own.
    # An explicit `session_id` means the CALLER owns this conversation and
    # the store has nothing to say about it -- `final_phase.run_final_audit()`
    # keeps its audit's session across its own cycles without ever putting a
    # per-unit, per-run conversation into a store keyed by `plan_name`
    # (which that caller leaves `None`).
    # Recorded at this resolution site, not re-derived below: only a
    # session THIS call resolved from the store (never one the caller
    # handed us) is this call's own to probe after a failed dispatch --
    # `final_phase.run_final_audit()`'s audit conversation is the caller-
    # supplied case above, and stays outside `probe_and_drop_session()`
    # entirely on `run_role()`'s own stated ground: "the CALLER owns this
    # conversation and the store has nothing to say about it."
    session_resolved_from_store = False
    if session_id:
        pass
    elif plan_name and stage_name and role not in _FRESH_SESSION_ROLES:
        session_resolved_from_store = True
        resolution = resolve_unit_session(
            model=model, phase=phase, index=session_index,
            # This dispatch's own naming index, the one its `(prompt, out,
            # log)` group above already carries -- so a warmup this call
            # does have to run lands beside them, not under some other
            # element's number. `None` only on a `dev` kind, which never
            # fans out and whose warmup name has no index field at all.
            naming_index=index if index is not None else 1,
            workdir=workdir,
            repo_workdir=repo_workdir if repo_workdir is not None else workdir,
            plan_name=plan_name, stage_name=stage_name, rundir=rundir,
            resolve_session_fn=resolve_session_fn,
        )
        if isinstance(resolution, warmup.WarmupOutcome):
            # Reuses the SAME hard blocker a dispatch's own MODEL_UNAVAILABLE
            # classification raises below -- a role that cannot even start a
            # conversation is exactly as untrustworthy as one that stopped
            # answering mid-run, and `run_pr_cycle()`/`_dispatch_reviewer_set()`
            # already know how to unwind and report this exception.
            reason = (
                f"session warmup failed for role {model.role!r} "
                f"({resolution.spec}): {resolution.reason}"
            )
            raise ModelUnavailableAbort(
                RoleRunResult(
                    role=file_key, cycle=cycle,
                    review_result=ReviewResult(role_status=RoleStatus.ERROR),
                    raw_output_path=raw_output_path, error_detail=reason,
                ),
                reason=reason, model=model, at_capacity=resolution.at_capacity,
            )
        session_id, new_session = resolution.session_id, resolution.new_session

    # Lazy and at most once: built here (where every field
    # `resolve_unit_session()` resolved under is in scope -- `repo_workdir`,
    # `plan_name`, `stage_name`, this call's own `phase`, `model.role`, and
    # `session_index`), but never CALLED here. A dispatch that succeeds must
    # never reach `probe_and_drop_session()` at all -- it drops the entry on
    # an ABSENT answer, a side effect that has no business firing on an
    # ordinary success -- so this closure is threaded to the collectors
    # below (docs/plans/09-session-liveness.md PR 3) and invoked only from
    # the exact branch that already decides "this dispatch produced no
    # usable result." `None` when this call never resolved from the store.
    # `expected_session_id=session_id` is this call's own resolved id,
    # already assigned from `resolution.session_id` above and never
    # reassigned below -- without it, a provider switch (`resolve_session()`'s
    # tool-mismatch path) leaves the OLD tool's entry stored under this key
    # until `confirm_session()` replaces it, and this probe would ask the
    # NEW tool's provider about the OLD tool's id, misreading a still-live
    # old conversation as this dispatch's conversation being gone.
    session_probe_fn = (
        (lambda: agent_dispatch.probe_and_drop_session(
            model=model, role=model.role, phase=phase,
            workdir=repo_workdir if repo_workdir is not None else workdir,
            plan_name=plan_name, stage_name=stage_name,
            index=session_index, half="dev", expected_session_id=session_id,
        ))
        if session_resolved_from_store else None
    )

    provider = _provider_or_none(model.adapter)
    reads_paths = provider is None or provider.reads_paths
    description = (
        _build_role_description(prompt, role) if reads_paths
        else _build_ocr_background(prompt)
    )

    # `log_workdir`, not `workdir` -- `workdir` here is this unit's own
    # worktree, which carries no `.reasona/reasona.yml` (§3.58); a caller
    # handed the bare function binds `repo_workdir` with `repo_bound()`.
    log_workdir = repo_workdir if repo_workdir is not None else workdir
    dev_limits = config_file.resolve_limits(
        config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
    )
    # Resolved once and reused below -- the SAME key `agent_dispatch.run_role()`
    # records this dispatch's consecutive-empty streak under, so a
    # SESSION_LOST return further down can reset the identical entry rather
    # than a mismatched one.
    resolved_tracker_key = tracker_key or file_key
    dispatch = agent_dispatch.run_role(
        role=role,
        prompt=description,
        model=model, workdir=workdir, log_path=log_path, prompt_path=group.prompt,
        limits=dev_limits,
        tracker=tracker, tracker_key=resolved_tracker_key,
        session_id=session_id, new_session=new_session,
    )

    # A zero exit alone is not positive evidence a conversation exists --
    # it also covers an empty/unparseable log (TRANSIENT, first offense)
    # and an exhaustion/auth marker or repeated-empty streak
    # (MODEL_UNAVAILABLE), neither of which proves the locally minted id
    # was ever actually used. Confirming on `dispatch.ok` alone would
    # store an id the next cycle then resumes as though it existed.
    # `classification is None` (a test double that never wires one up)
    # keeps this the same as today's `dispatch.ok`-only check.
    has_conversation_evidence = dispatch.classification is None or (
        dispatch.classification.kind is agent_dispatch.DispatchKind.COMPLETED
    )

    if new_session and dispatch.ok and has_conversation_evidence and plan_name and stage_name:
        # This dispatch is the one that just used a locally minted id
        # (`claude`/`muse`) for the first time -- `resolve_unit_session()`
        # above never saved an entry for it (`agent_dispatch.resolve_session()`'s
        # own warmup_required split), so this is the only write that will
        # ever record it. `model.role`, not `role`/`file_key`, is the
        # store's own role field (`resolve_unit_session()`'s own docstring
        # covers why the two differ), and `workdir` here is exactly the
        # directory this dispatch just ran in -- the same value
        # `resolve_unit_session()` holds as `dispatch_workdir`. A dispatch
        # that failed (nonzero exit), or one that exited zero with no
        # positive conversation evidence, confirms nothing, so the next
        # resolution mints a fresh id and tries again rather than resuming a
        # conversation this one may never have actually created.
        agent_dispatch.confirm_session(
            model=model, role=model.role, phase=phase,
            workdir=repo_workdir if repo_workdir is not None else workdir,
            plan_name=plan_name, stage_name=stage_name, index=session_index,
            session_id=session_id, created_in=workdir,
        )

    # PR 4's classification (`reasona.agent.dispatch.classify_dispatch`)
    # is the hard blocker -- a marker match or a second consecutive empty
    # dispatch on this role -- checked BEFORE the ordinary missing-output
    # path below so it is never mistaken for an ordinary TRANSIENT ERROR
    # that `cycle_gate` would retry within the stage budget. A TRANSIENT
    # classification (or no classification at all, e.g. a test double)
    # falls straight through to that existing path unchanged.
    if dispatch.classification is not None and (
        dispatch.classification.kind is agent_dispatch.DispatchKind.MODEL_UNAVAILABLE
    ):
        # Markerless streak only: a lost conversation also reads as two
        # empty dispatches in a row, so the probe decides before the abort.
        # A marker is the tool's own outage text and is never second-guessed.
        if (
            not dispatch.classification.marker
            and session_probe_fn is not None
            and session_probe_fn() is SessionExistence.ABSENT
        ):
            # The streak that just tripped this branch was the lost
            # conversation's OWN empty dispatches, not evidence about the
            # model -- left standing, the retry's session-store entry is
            # already dropped by the probe above, so a single empty
            # dispatch on the fresh session would read as a second
            # consecutive empty and reclassify a bounded session retry as
            # a markerless model-unavailable abort. Reset here, the same
            # way an answering dispatch resets it, so the retry starts at 0.
            if tracker is not None:
                tracker.record(resolved_tracker_key, empty=False)
            return RoleRunResult(
                role=file_key, cycle=cycle,
                # Routed through `_status_for_failed_dispatch()` -- never
                # `RoleStatus.SESSION_LOST` spelled out here directly -- so
                # "an ABSENT probe answer means SESSION_LOST" is decided in
                # the one place every other call site already defers to.
                # `session_lost=True` is unconditional here (this branch
                # only reaches this line after confirming ABSENT above), so
                # the returned status is always `SESSION_LOST`.
                review_result=ReviewResult(
                    role_status=_status_for_failed_dispatch(dispatch, session_lost=True),
                ),
                raw_output_path=raw_output_path,
                error_detail=(
                    f"stored conversation {session_id!r} is gone "
                    f"({dispatch.classification.consecutive_empty} consecutive empty dispatches)"
                ),
                session_id=session_id,
                returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
                started_at=dispatch.started_at, timed_out=dispatch.timed_out,
            )
        marker = dispatch.classification.marker or (
            f"{dispatch.classification.consecutive_empty} consecutive empty/unparseable dispatches"
        )
        reason = (
            f"model unavailable for role {role!r} ({model.adapter}:{model.model}:{model.effort}): "
            f"{marker}"
        )
        raise ModelUnavailableAbort(
            RoleRunResult(
                role=file_key, cycle=cycle,
                review_result=ReviewResult(role_status=RoleStatus.ERROR),
                raw_output_path=raw_output_path,
                error_detail=reason, session_id=session_id,
                returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
                started_at=dispatch.started_at, timed_out=dispatch.timed_out,
            ),
            reason=reason, model=model, at_capacity=dispatch.classification.at_capacity,
        )

    if not reads_paths:
        # No agent wrote the handoff file and none ever will -- `ocr` has no
        # write tool, it prints one JSON object and exits. The driver
        # materializes the file from the log itself, so `cycles_log`,
        # `RoleRunResult.raw_output_path` and every diagnostic path keep
        # working unchanged; only who produces it differs.
        return _collect_stdout_result(
            provider=provider, dispatch=dispatch, log_path=log_path,
            raw_output_path=raw_output_path, file_key=file_key,
            cycle=cycle, session_id=session_id, session_probe_fn=session_probe_fn,
            tracker=tracker, tracker_key=resolved_tracker_key,
        )

    if provider is not None:
        # The general case, since `_build_role_description()` stopped
        # asking a role to write its own handoff file -- see that
        # function's own docstring for the incident this closes. Same
        # extraction `_collect_stdout_result()` already used for `ocr`,
        # generalized to the plain MUST_FIX/ADVISORY/VERDICT text contract
        # every other role's output is, instead of `ocr`'s own JSON.
        return _collect_extracted_text_result(
            provider=provider, dispatch=dispatch, log_path=log_path,
            raw_output_path=raw_output_path, file_key=file_key,
            cycle=cycle, session_id=session_id, session_probe_fn=session_probe_fn,
            tracker=tracker, tracker_key=resolved_tracker_key,
        )

    # `provider is None`: no registered adapter to extract from -- a test
    # double naming one nobody registered (`_provider_or_none()`'s own
    # docstring; a real, misconfigured `.reasona/reasona.yml` already
    # fails loudly one frame up, in `agent_dispatch.run_role()`, which
    # looks the same name up for real). Falls back to waiting on
    # `raw_output_path` as a plain file the double's own `run_process_fn`
    # is expected to have written, the only way this path is reachable at
    # all today.
    if not raw_output_path.is_file():
        # A clean exit (dispatch.returncode == 0) with no MODEL_UNAVAILABLE
        # classification above already ruled out is ambiguous, not evidence
        # the role/model is down: a real incident (01-4-review-ship-hardening
        # pr-1, 2026-08-27, independently reproduced on project-e's own ocr
        # reviewer the same day) showed the process completing a full turn
        # -- real, substantive content in its own log -- but never writing
        # this file-handoff step. `RoleStatus.ERROR` earns the immediate
        # `cycle_gate.evaluate()` "role/model unavailable -- hard blocker,
        # never swap" abort with zero retries; `INCONCLUSIVE` gets the same
        # bounded retry a verification failure already does, which is what
        # an ambiguous one-off miss deserves. A nonzero exit stays ERROR --
        # a real crash is not this ambiguous case.
        session_lost = session_probe_fn is not None and session_probe_fn() is SessionExistence.ABSENT
        role_status = _status_for_failed_dispatch(dispatch, session_lost=session_lost)
        if role_status is RoleStatus.SESSION_LOST and tracker is not None:
            tracker.record(resolved_tracker_key, empty=False)
        return RoleRunResult(
            role=file_key, cycle=cycle,
            review_result=ReviewResult(role_status=role_status),
            raw_output_path=raw_output_path,
            error_detail=(
                f"no output at {raw_output_path.name}; "
                f"dispatch exit={dispatch.returncode} "
                f"stderr={dispatch.stderr_tail[:200]!r}"
            ),
            session_id=session_id,
            returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
            started_at=dispatch.started_at, timed_out=dispatch.timed_out,
        )

    text = raw_output_path.read_text(encoding="utf-8")
    # `dispatch.ok` is diagnostic-only here, deliberately not gating on it
    # the way a missing output file does -- a real incident (project-e plan 49
    # PR2, 2026-08-22) showed the agent's own output can be genuinely
    # trustworthy even when the dispatch process itself reports a nonzero
    # exit for an unrelated reason, and `cycle_gate.recheck_route()`'s own
    # fix closes the routing half of that incident; this half makes the
    # underlying dispatch failure visible in `cycles_log` instead of a
    # clean-looking dispatch that quietly produced no code change).
    # Recorded, never raised or re-classified as ERROR -- the parsed
    # `review_result` is still returned as-is.
    error_detail = None if dispatch.ok else (
        f"dispatch exit={dispatch.returncode} despite producing output; "
        f"stderr={dispatch.stderr_tail[:200]!r}"
    )
    return RoleRunResult(
        role=file_key, cycle=cycle,
        review_result=parse_role_output(text), raw_output_path=raw_output_path,
        error_detail=error_detail, session_id=session_id,
        returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
        started_at=dispatch.started_at, timed_out=dispatch.timed_out,
    )


def repo_bound(run_role_fn, repo_workdir: str | Path | None):
    """`run_role` with `repo_workdir` filled in, for a caller that dispatches
    from a unit's own worktree but receives the bare function.

    That worktree carries no `.reasona/reasona.yml` (§3.58), so `run_role()`
    left to default `repo_workdir` to it reads no `run_plan:` limits at all:
    a repo's `dev_dispatch_timeout_s: 7200` became the stock 3600s. Any other
    callable -- a test double, or one already bound -- comes back unchanged,
    the same identity check `run_pr_cycle()` makes before wrapping its own.
    """
    if run_role_fn is not run_role or repo_workdir is None:
        return run_role_fn
    return partial(run_role, repo_workdir=Path(repo_workdir))


def restated_keys(
    previous: list[Finding],
    must_fix: list[Finding],
    *,
    workdir: Path,
    rundir: Path,
    cycle: int,
    phase: str,
    stage_name: str,
    model: ResolvedModel,
    run_role_fn=run_role,
    name_scope: str | None = None,
    log_fn: Callable[[RoleRunResult, ResolvedModel], None] | None = None,
) -> dict[str, tuple[str, ...]] | None:
    """Which of `must_fix` restate a finding of `previous` in other words --
    the previous cycle's MUST_FIX for `RecurrenceTracker.record_cycle(
    restated=...)` (§3.275).

    `model` is the unit's dev model. `run_role()` never resolves a stored
    session for the judge's role (`_FRESH_SESSION_ROLES`), and no session
    id is passed, so every judgment starts a fresh conversation that
    carries nothing from the fixes the dev made. No dispatch when there is
    no previous cycle or every finding repeats an earlier key exactly.
    `log_fn(result, model)`, when given, records the dispatch, an
    unavailable one included.

    Any answer this cannot use -- no output, no readable JSON, an
    unavailable model, a write to the worktree -- returns None, apart
    from `{}` (judged, nothing paired), and the run log says so. A cycle
    then falls back to exact keys, which is how recurrence was judged
    before.
    An unavailable model is not raised here; the next dev dispatch meets
    the same model and stops the unit on its own.
    """
    current = recurrence_judge.candidates({f.key() for f in previous}, must_fix)
    if not previous or not current:
        return {}

    # Read-only like every reviewer: a write is reverted, and an answer from
    # a session that broke that rule is not used.
    guard_before = worktree_guard.capture(workdir)
    try:
        result = run_role_fn(
            workdir=workdir, role=recurrence_judge.ROLE, title="recurrence judge",
            prompt=recurrence_judge.judge_prompt(previous, current), model=model,
            rundir=rundir, cycle=cycle, phase=phase, name_scope=name_scope,
            index=1, suffix=(recurrence_judge.ROLE,),
        )
    except ModelUnavailableAbort as exc:
        if log_fn is not None:
            log_fn(exc.result, model)
        console.report(stage_name, f"cycle {cycle}: recurrence judge unavailable ({exc.reason}) -- exact keys only")
        return None
    finally:
        guard_result = worktree_guard.enforce(workdir=workdir, before=guard_before)
    if log_fn is not None:
        log_fn(result, model)
    if guard_result.violated:
        console.report(stage_name, f"cycle {cycle}: recurrence judge {guard_result.detail} -- exact keys only")
        return None

    path = result.raw_output_path
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    restated = recurrence_judge.parse_restated(text, previous, current)
    if restated is None:
        console.report(stage_name, f"cycle {cycle}: recurrence judge answer unreadable ({path}) -- exact keys only")
        return None
    return restated


def _with_guard_detail(reason: str, guard_result: worktree_guard.GuardResult) -> str:
    """`cycle_gate.evaluate()`'s generic "inconclusive retry budget
    exhausted" reason says nothing about WHY verification never ran -- when
    THIS cycle's own step tripped `worktree_guard`, name that and the
    guard's own `detail` so an aborted unit's cause is diagnosable from the
    `CycleResult.reason` string alone, without having to cross-reference
    `cycles_log`'s per-dispatch `error_detail`. Matches the detail
    `reasona.final_phase.run_final_audit()` already gives on its own
    guard-exhaustion abort. A no-op when this cycle's step did not trip the
    guard -- an ordinary role-reported INCONCLUSIVE keeps its plain reason.
    """
    if not guard_result.violated:
        return reason
    return f"{reason} -- last cycle's worktree guard trip: {guard_result.detail}"


def _hold_missing_block(result: RoleRunResult) -> None:
    """A verdict dispatch that answered with no block is `INCONCLUSIVE`,
    never the clean review `parse_text_contract()` would make of it.

    Called on the dispatches a gate reads a verdict from: review, recheck,
    bugbot and compliance (`_dispatch_batch()`), and the final audit
    (`final_phase.run_final_audit()`). Never on dev, a judge or an evidence
    correction, whose answer is not a review.

    project-e plan 65 pr-30 (2026-10-02): the audit's turn failed 85 seconds in,
    the progress message it had written by then was the dispatch's answer,
    and the round went to the ship gate as `final audit: clean`. A provider
    error, a timeout and a turn that simply ended early all leave the same
    thing behind.
    """
    if not result.review_result.missing_block:
        return

    result.review_result = ReviewResult(role_status=RoleStatus.INCONCLUSIVE, missing_block=True)
    result.error_detail = "; ".join(filter(None, [MISSING_BLOCK_CAUSE, result.error_detail]))


def _mark_guard_tripped(results: list[RoleRunResult], detail: str) -> None:
    """A tripped step untrusts EVERY role dispatched inside it, not just
    whichever dispatch happened to trip the check -- `worktree_guard`'s own
    module docstring: "there is no way to attribute a mid-batch write to
    one of N ... processes sharing the same worktree." Overwrites each
    result's `review_result` with a bare `INCONCLUSIVE` (never `ERROR` --
    `cycle_gate.evaluate()` treats the two very differently: `ERROR` is a
    hard `abort`, `INCONCLUSIVE` gets the same bounded retry a role's own
    uncertain verification already gets), discarding whatever findings the
    role actually reported -- a role that ran inside a worktree another
    role's write may have altered cannot be trusted to have reviewed the
    code this unit actually shipped.
    """
    for result in results:
        result.review_result = ReviewResult(role_status=RoleStatus.INCONCLUSIVE)
        result.error_detail = detail
        result.guard_tripped = True


def _render_findings(findings) -> list[str]:
    """One block per finding with every evidence field verbatim -- shared by
    the dev fix prompt and the bounded recheck prompt so both name findings
    the same way, and neither summarizes.
    """
    lines: list[str] = []
    for f in findings:
        loc = f.path + (f":{f.line}" if f.line else "") + (f" {f.symbol}" if f.symbol else "")
        lines.append(f"- [{f.severity.value if f.severity else '?'}] {loc}")
        if f.contract:
            lines.append(f"  || contract: {f.contract}")
        if f.scenario:
            lines.append(f"  || scenario: {f.scenario}")
        if f.fix:
            lines.append(f"  || fix: {f.fix}")
        if f.note:
            lines.append(f"  || note: {f.note}")
        lines.append("")
    return lines


#: Prepended to a fix prompt when the PREVIOUS attempt at it was killed
#: for wall clock. Its half-finished edits are still in the worktree --
#: deliberately kept, since they are the evidence for why it stalled -- so
#: the resumed dispatch is told what it is looking at rather than left to
#: infer it from a tree that matches neither the base nor a finished fix.
RESUME_NOTICE = (
    "A previous attempt at this same fix was interrupted partway through "
    "and its unfinished edits are still in this worktree. Read the working "
    "tree first, keep what is already correct, and finish the task below."
)


def _build_fix_prompt(
    pr_title: str, findings, ci_command: str | None = None, prior_context: dict | None = None,
    recurring_keys: set[str] | None = None, advisory=None, broaden_sweep: bool = False,
    pr_url: str | None = None, pr_current_title: str | None = None, pr_current_body: str | None = None,
    pr_issue_num: int | None = None,
    addendum: str = "",
) -> str:
    """Delegates to `reasona.agent.role_prompt.fix_task` (PR 3) -- every
    `contract`/`scenario`/`fix` field still reaches dev unedited; only the
    rendering and the CI-gate line moved. The task body only: `run_role()`'s
    own `_build_role_description` wraps every dispatch's prompt in the
    invariant preamble exactly once.

    `advisory`, when given, folds this cycle's non-blocking findings into
    the same dispatch as an optional ask -- see `role_prompt.fix_task()`'s
    own docstring.

    `recurring_keys` and `broaden_sweep` pass straight through to
    `role_prompt.fix_task()` -- see its own docstring for each. So do
    `pr_current_title`/`pr_current_body`/`pr_issue_num` -- see that
    function's own docstring for what a `None` on any of them means.
    """
    return role_prompt.fix_task(
        pr_title=pr_title, findings=findings, ci_command=ci_command, prior_context=prior_context,
        recurring_keys=recurring_keys, advisory=advisory, broaden_sweep=broaden_sweep,
        pr_url=pr_url, pr_current_title=pr_current_title, pr_current_body=pr_current_body,
        pr_issue_num=pr_issue_num,
        addendum=addendum,
    )


def _live_plan_units(
    *, workdir: Path, log_workdir: Path, plan_path: str,
) -> tuple[list[plan_compile.PRUnit], list[str]]:
    """The plan document's units as `workdir` (this unit's own worktree)
    holds it now, with the manifest's `errors`; `([], [])` when it cannot
    be read. A plan with no manifest falls back to its `## PR <N>:`
    headings (`plan_compile.parse_plan_units()`)."""
    try:
        plan_path_relative = Path(plan_path).resolve().relative_to(Path(log_workdir).resolve())
        plan_text = (Path(workdir) / plan_path_relative).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return [], []
    return _parse_plan_units(plan_text)


def _base_plan_units(*, workdir: Path, base_branch: str, plan_rel: str) -> list[plan_compile.PRUnit]:
    """The plan document's units as `base_branch` holds them; `[]` when git
    cannot read it. What another unit owns is the plan every unit merges
    into, never this unit's branch: an edit to a later unit's `files:` here
    (project-e plan 64 PR 16) would hand it lines the plan never gave it."""
    code, text, _ = _shell.run(["git", "show", f"{base_branch}:{plan_rel}"], workdir, timeout=30)
    return _parse_plan_units(text)[0] if code == 0 else []


def _parse_plan_units(plan_text: str) -> tuple[list[plan_compile.PRUnit], list[str]]:
    units, errors = plan_compile.parse_manifest_units(plan_text)
    return (units or plan_compile.parse_plan_units(plan_text)), errors


def _current_unit_manifest(
    *,
    workdir: Path,
    log_workdir: Path,
    plan_path: str | None,
    pr_index: str | None,
    stage_name: str | None,
    base_branch: str | None,
    fallback_files: list[str] | None,
    fallback_section: str | None,
) -> tuple[list[str] | None, str | None]:
    """Re-derive THIS unit's own `files:`/section straight from the plan
    document's CURRENT content in `workdir` (this unit's own worktree --
    where a fix commit that edits the plan document actually lands), so a
    fix that legitimately widens this unit's own manifest entry reaches
    the very next cycle's scope-check prompt. See `run_pr_cycle()`'s own
    docstring for the incident this closes.

    Falls back to `fallback_files`/`fallback_section` (the one-time
    snapshot every caller already has) whenever a live re-read cannot be
    trusted: no `plan_path` (a caller with no PR units to re-derive, e.g.
    a test or `refine-plan`'s own driver), no `pr_index` (same reason), the
    plan file unreadable from `workdir` (never expected for a real git
    worktree, but a read must never raise into the middle of a review/scan
    cycle), or a re-parse that finds no units AT ALL, manifest or prose
    (the frontmatter block itself is unparseable and the document carries
    no `## PR <N>:` headings either -- reverting to "no files declared"
    would read as fully out-of-scope and flag the entire diff, strictly
    worse than keeping the last-known-good snapshot).

    **`errors` from `parse_manifest_units()` are NOT a reason to distrust
    THIS unit's own entry.** That function validates the WHOLE document
    and returns one shared `errors` list, but builds each `pr_units` entry
    independently -- a defect in a DIFFERENT unit's `acceptance:` block, or
    a missing `## PR <M>:` section for unit `M`, sets `errors` non-empty
    globally while THIS unit's own `index`/`files`/`section` parsed fine.
    An earlier version of this function fell back to the cruder prose
    parser (`parse_plan_units()`, which has no manifest data at all) the
    moment `errors` was non-empty for ANY reason -- discarding a perfectly
    good manifest read for THIS unit over a sibling unit's unrelated
    defect. Only genuinely empty `units` (no frontmatter manifest at all)
    falls through to the prose parser now.

    **A newly-added file must be one THIS unit's own commits actually
    touched.** `ci_gate.changed_files(workdir, base_branch)` -- the same
    live diff `_run_dev_fix()`'s own CI classification already reads, never
    cached -- is the guard: a file appearing in the live manifest that was
    NOT already in `fallback_files` AND is not part of this unit's own
    diff is dropped from the trusted set and reported, not silently
    accepted. This is what stops a fix dispatch from declaring a file it
    never even edited to pre-emptively widen its own future scope --
    `add the file` only takes effect for a file the fix ALSO actually
    changed, matching the sanctioned remedy (`compliance.md`'s poc-scope
    check: "add the file to THIS unit's manifest entry [because] it
    genuinely belongs here") rather than a blank check to grow scope.
    A file already in `fallback_files` is never re-checked this way -- it
    was already trusted by an earlier cycle (or the plan author).
    """
    if plan_path is None or pr_index is None:
        return fallback_files, fallback_section
    units, errors = _live_plan_units(workdir=workdir, log_workdir=log_workdir, plan_path=plan_path)
    live = next((u for u in units if u.index == pr_index), None)
    if live is None:
        return fallback_files, fallback_section
    if errors:
        console.report(
            stage_name or pr_index,
            f"plan document has {len(errors)} unrelated defect(s) elsewhere -- "
            f"this unit's own manifest entry still parsed and is trusted",
        )

    fallback_set = set(fallback_files or [])
    added = [f for f in live.files if f not in fallback_set]
    if added and base_branch:
        touched = ci_gate.changed_files(workdir, base_branch)
        untrusted = [f for f in added if f not in touched]
        if untrusted:
            console.report(
                stage_name or pr_index,
                f"manifest widening ignored (not in this unit's own diff): {untrusted}",
            )
            trusted_files = [f for f in live.files if f not in untrusted]
            return trusted_files, live.section
    return list(live.files), live.section


def _pr_unit_context_block(
    *, pr_index: str | None, pr_title: str, workdir: Path, section: str | None,
    files: list[str] | None = None, shared: dict[str, str] | None = None,
) -> str:
    """The plan's own `## PR <N>:` section, plus the unit/worktree identity
    every packaged prompt's closing `[Current PR unit]:`/`[Worktree]:` line
    already asks for -- appended to a role's prompt the same way
    `memory_block` is (a fixed-shape block the role reads, not a
    placeholder substituted into the template text, so it works
    identically against a customized profile that never had dev-ralf's
    `<N>`/`<worktree_path>` markers to begin with).

    `section` is `None` when a unit has no manifest entry to point at
    (defensive -- `plan_compile.py` always sets `PRUnit.section` for a
    validated plan) or when this dispatch is a bounded recheck confirming
    findings rather than a full omission hunt; in either case the block
    still names the unit and worktree, just without the prose to
    cross-check against.

    `files` is the manifest's OWN `files:` list (`plan_compile.PRUnit.files`)
    -- printed explicitly and separately from `section`'s prose, because the
    manifest entry lives in the plan's YAML frontmatter, not necessarily
    repeated inside the `## PR <N>:` prose body a role reads. A role that has
    to re-derive "what is this unit even allowed to touch" from prose alone
    can miss it; a real incident did (a diff edited a file declared by a
    DIFFERENT unit's manifest entry, and internal review/scan never flagged
    it -- `compliance.md`'s poc-scope check item consumes this list).

    **The list carries a scope-note exception for a routine merge.** A
    second real incident (01-4-review-ship-hardening, 2026-08-27): a file
    with no relation to any of this plan's units (`.reasona/reasona.yml`)
    was edited on `origin/main` while several units were still in flight.
    Every unit's own sync step merges `origin/main` in, so that file
    appeared in EVERY unit's diff even though no unit's own commits ever
    touched it -- and with the list read literally ("only these are in
    scope"), `poc-scope` flagged it as a CRITICAL violation on every single
    cycle, in a unit that never declared OR edited it. The fix a dev role
    pushed to silence one cycle's flag was itself then undone by the next
    routine sync, forever. The note tells a role apart: a file that
    arrived ONLY via a merge is never a violation, declared or not: only a
    file THIS unit's own commits actually changed counts, and even that is
    advisory, never blocking -- matching `target-dev-plugins`' own fix for
    the identical failure mode (shared reviewer-prompt block, 2026-08-27).
    """
    lines = [
        "\n\n---",
        f"[Current PR unit]: PR {pr_index or '?'} -- {pr_title}",
        f"[Worktree]: {workdir}",
    ]
    if files:
        lines.append(
            "\n[Manifest files for this PR unit] (ONLY these are in scope -- a diff file "
            "outside this list belongs to a DIFFERENT unit's manifest entry, not this one):"
        )
        lines.extend(f"- {f}" for f in files)
        lines.append(
            "\nScope note: a file outside this list that shows up in the diff ONLY because "
            "of a routine merge from origin/main -- this unit's own commits never touched "
            "its content -- is NOT a scope violation, declared or not; do not flag it. Only "
            "a file this unit's OWN commits actually changed relative to origin/main "
            "qualifies, and even then it is advisory, never a blocking MUST_FIX, unless it "
            "directly conflicts with this unit's own declared work."
        )
    if section and section.strip():
        lines.append(
            "\nThe plan's own `## PR " + (pr_index or "<N>") + ":` section for THIS unit "
            "(authoritative -- cross-check every checklist item and every named file/symbol "
            "against THIS worktree's actual diff):\n"
        )
        lines.append(section.strip())
    if shared:
        # The rules this unit follows besides its own section (§3.279).
        lines.append("\n" + role_prompt.shared_block(shared))
    return "\n".join(lines)


def _build_recheck_prompt(recheck_profile_prompt: str, findings) -> str:
    """`recheck.md` + the exact findings to confirm.

    The prompt file states the BOUNDED contract (confirm + regression, no
    fresh omission hunt); this appends which findings are being confirmed,
    with the same verbatim evidence the fix dispatch received, so the
    recheck is judged against the same stated contract the fix was.
    """
    return "\n".join(
        [
            recheck_profile_prompt,
            "",
            "---",
            "Findings to CONFIRM (these are what the fix claimed to address):",
            "",
            *_render_findings(findings),
        ]
    )


def _build_settled_addendum(account: list[fix_account.AccountLine]) -> str:
    """Appended to the review prompt for exactly ONE cycle -- the one
    `cycle_gate.evaluate()`'s `recheck_settled` action earned
    (docs/ARCHITECTURE.md's project-d entries). A plain re-run of the
    same prompt reproduces the SAME reviewer's stale verdict byte-for-byte
    (measured there); this gives it something new to react to -- dev's own
    account of the last fix cycle, and an explicit instruction to check the
    CURRENT file rather than trust its own prior read of it.

    `account` may hold a `not fixed: -- <reason>` line, a `fixed:` claim
    with no new commit (`fix_account.all_settled()`'s own docstring on why
    that counts too), or both -- rendered the same way either way, since
    what matters to the reviewer is what dev SAID about each finding, not
    which of the two words it used.

    `""` when `account` is empty: never expected in practice (the caller
    only builds this after `all_settled` was True), but an addendum with
    nothing to show would read as a content-free instruction."""
    if not account:
        return ""
    lines = "\n".join(
        f"- {ln.location} -- {ln.reason}" if ln.reason else f"- {ln.location} (marked `{ln.outcome}`)"
        for ln in account
    )
    return (
        "\n\n---\n"
        "Before repeating any MUST_FIX below, re-verify it against the file as it stands RIGHT "
        "NOW. Dev's account of the last fix cycle says every one of them is already settled and "
        "made no new commit -- a plain repeat of your own prior finding would not be a "
        "re-check, it would be the same claim read twice.\n\n"
        f"Dev's own account:\n{lines}\n\n"
        "Open the cited file at the cited location and quote its current content before "
        "deciding. Report the finding again only if that content still shows the defect; "
        "otherwise drop it and say why dev's account holds.\n"
    )


def _number_reviewer_elements(
    models: list[ResolvedModel],
) -> list[tuple[str, str, ResolvedModel, bool]]:
    """(role, label, model, is_ocr) for every element of `models`, in the
    EXACT numbering `_dispatch_reviewer_set()` dispatches them under: an
    `ocr` element counts against its own `ocr_idx` counter and keeps the
    `ocr_reviewer`/`ocr_reviewer_2`/... role/label; every other element
    counts against `review_idx` and keeps `reviewer`/`reviewer_2`/....

    The ONE place both `_dispatch_reviewer_set()` (real dispatch time) and
    `warm_unit_sessions()`'s own `_warmup_targets()` (the pre-cycle-0 warmup
    batch) assign a `review_all`/`recheck_all` fan-out its IDENTITY -- the
    label, and through `_session_index_for()` the session index keyed off
    it. That is all this numbering owns: a dispatch's FILE NAME index is a
    separate positional count both call sites take by `enumerate()`ing this
    function's own output (docs/plans/03-run-log-naming.md's PR 2 item).
    Extracted after an `ocr`-mixed list (e.g. `[ocr, codex, opencode]`)
    was found to number DIFFERENTLY under the two independent copies this
    used to be: a positional `enumerate(..., start=1)` counts `ocr` too, so
    `codex` (the second element) warmed under the SESSION index 2 while
    dispatch time -- which skips `ocr` in `review_idx`'s own count --
    resolved it as index 1, handing `opencode` (dispatched as index 2) the
    session `codex`'s warmup had actually minted. One shared numbering makes
    that divergence structurally unreachable rather than a fact both call
    sites have to keep in sync by hand.
    """
    entries: list[tuple[str, str, ResolvedModel, bool]] = []
    review_idx = 0
    ocr_idx = 0
    for model in models:
        is_ocr = model.adapter == "ocr"
        if is_ocr:
            ocr_idx += 1
            role = "ocr_reviewer"
            label = "ocr_reviewer" if ocr_idx == 1 else f"ocr_reviewer_{ocr_idx}"
        else:
            review_idx += 1
            role = "reviewer"
            label = "reviewer" if review_idx == 1 else f"reviewer_{review_idx}"
        entries.append((role, label, model, is_ocr))
    return entries


def _scan_batch_text(bugbot_count: int) -> str:
    """What a scan cycle's dispatch line calls its batch."""
    if bugbot_count == 0:
        return "compliance only, docs-only"
    if bugbot_count == 1:
        return "bugbot+compliance"
    return f"{bugbot_count} bugbots+compliance"


def _number_bugbot_elements(models: list[ResolvedModel]) -> list[tuple[str, ResolvedModel]]:
    """(label, model) for every `bugbot_all` element: `bugbot`, `bugbot_2`,
    ... in the order given. The one numbering both the scan stage's
    dispatch and `_warmup_targets()` read, for the reason
    `_number_reviewer_elements()` gives. An `ocr` element is numbered like
    any other: a bugbot dispatches under the `bugbot` role whatever its
    adapter, as the single bugbot always did."""
    return [
        ("bugbot" if position == 1 else f"bugbot_{position}", model)
        for position, model in enumerate(models, start=1)
    ]


@dataclass(frozen=True)
class _BatchEntry:
    """One read-only dispatch of a `_dispatch_batch()` call: what
    `run_role_fn` is handed for it, and how its incomplete MUST_FIX
    findings are re-queried.

    `label` is the dispatch's identity (`RoleRunResult.role`, the
    `cycles.jsonl` row, the session index through `_session_index_for()`);
    `index` is its file name's index field. `phase` is the question it is
    asked -- `main` for a review, `bugbot`, `compliance` -- and entries of
    one phase stand in for each other. `corrected_as` is the role its
    evidence correction dispatches under, `None` for an element that gets
    none (`ocr` answers in JSON, not the `||` text contract).
    """

    role: str
    label: str
    model: ResolvedModel
    prompt: str
    title: str
    phase: str
    index: int
    suffix: tuple[str, ...] = ()
    corrected_as: str | None = None


def _dispatch_batch(
    *,
    entries: list[_BatchEntry],
    workdir: Path,
    pr_title: str,
    rundir: Path,
    cycle: int,
    run_role_fn,
    log_fn=None,
    skip_fn: Callable[[ModelUnavailableAbort, int, int], None] | None = None,
) -> tuple[list[tuple[RoleRunResult, ResolvedModel]], list[RoleRunResult]]:
    """Dispatch every entry CONCURRENTLY, wait for all of them, then run
    each one's evidence correction in declaration order. The barrier, the
    `ModelUnavailableAbort` rule and the return shape are
    `_dispatch_reviewer_set()`'s own -- see its docstring.

    **A role still at capacity is left out, when another of its phase
    answered.** An entry whose `ModelUnavailableAbort` is `at_capacity`
    spent its retries on a provider that had none to give. The batch goes
    on with the entries that did return, and `skip_fn(abort, answered,
    entries)` is told of each one left out -- the caller's record of it,
    which is why nothing is left out without a `skip_fn`. An entry nobody
    of its own phase answered for raises its abort as before: a second
    reviewer or bugbot was asked the same question, and compliance and a
    bugbot were not. So is any other failure raised, whoever else
    answered. A lone entry never reaches this: it raises from its own
    dispatch.
    """

    def _dispatch_one(entry: _BatchEntry) -> RoleRunResult:
        result = run_role_fn(
            workdir=workdir, role=entry.role, label=entry.label, title=entry.title,
            phase=entry.phase, index=entry.index, suffix=entry.suffix,
            prompt=entry.prompt, model=entry.model, rundir=rundir, cycle=cycle,
        )
        _hold_missing_block(result)
        return result

    answered: list[tuple[_BatchEntry, RoleRunResult]] = []
    if len(entries) <= 1:
        # No fan-out to overlap -- a thread pool of one buys nothing and
        # only adds thread-creation overhead on the common single-reviewer
        # path.
        if entries:
            answered.append((entries[0], _dispatch_one(entries[0])))
    else:
        with ThreadPoolExecutor(max_workers=len(entries)) as executor:
            futures = [executor.submit(_dispatch_one, entry) for entry in entries]
            wait_futures(futures)  # the barrier -- nobody reads a result yet
        answered = [(entry, future.result()) for entry, future in zip(entries, futures) if future.exception() is None]
        answered_phases = {entry.phase for entry, _ in answered}

        first_exc: BaseException | None = None
        left_out: list[ModelUnavailableAbort] = []
        for entry, future in zip(entries, futures):
            exc = future.exception()
            if exc is None:
                continue
            at_capacity = isinstance(exc, ModelUnavailableAbort) and exc.at_capacity
            if skip_fn is not None and at_capacity and entry.phase in answered_phases:
                left_out.append(exc)
                continue
            if first_exc is None:
                first_exc = exc
        if first_exc is not None:
            if isinstance(first_exc, ModelUnavailableAbort):
                # These siblings already ran and wrote to `rundir` -- attach
                # them so the caller's abort handler can still `_log()` them
                # instead of losing the dispatch record.
                first_exc.completed = [(r, entry.model) for entry, r in answered]
            raise first_exc
        for abort in left_out:
            skip_fn(abort, len(answered), len(entries))

    correction_results: list[RoleRunResult] = []
    for entry, r in answered:
        if entry.corrected_as is None:
            continue
        correction_results.extend(_correct_incomplete_evidence(
            workdir=workdir, pr_title=pr_title, role=entry.corrected_as,
            findings=r.review_result.must_fix, model=entry.model,
            rundir=rundir, cycle=cycle, run_role_fn=run_role_fn,
            label=entry.label, log_fn=log_fn, phase=entry.phase, index=entry.index,
            parent_suffix=entry.suffix,
        ))
    return [(r, entry.model) for entry, r in answered], correction_results


def _dispatch_reviewer_set(
    *,
    workdir: Path,
    pr_title: str,
    prompt: str,
    models: list[ResolvedModel],
    title_suffix: str,
    rundir: Path,
    cycle: int,
    run_role_fn,
    log_fn=None,
    skip_fn=None,
) -> tuple[list[tuple[RoleRunResult, ResolvedModel]], list[RoleRunResult]]:
    """Dispatch every element of `models` CONCURRENTLY against the SAME
    `prompt` -- the one loop both the FULL review fan-out (`review_all`)
    and the BOUNDED recheck fan-out (`recheck_all`) use (`multi-roles`,
    decided (ii)); a single-element list degenerates to today's one
    dispatch automatically. worker.md -> *Multi-reviewer (N >= 2)*:
    "dispatch ALL concurrently in one batch" -- the order in which they
    start does not matter and nothing downstream depends on it, only the
    order the RESULTS are recorded/merged in (declaration order, below).

    An element whose `adapter` is `"ocr"` keeps its own `ocr_reviewer`
    role/label -- `finding_adapter` branches on the role to read ocr's
    JSON output instead of the `||` text contract, and `cycles.jsonl` rows
    recorded under that name have to stay comparable with the ones the old
    hardcoded OCR co-reviewer wrote. Every other element is numbered
    `reviewer`/`reviewer_2`/... in the order it appears in `models`, same
    as before this function existed. Multiple `ocr` elements (unlikely,
    but the grammar does not forbid it) get the same treatment:
    `ocr_reviewer`/`ocr_reviewer_2`/....

    **Barrier before merge (worker.md -> *Multi-reviewer*).** Every
    element's dispatch is submitted to a thread pool up front, and
    `wait_futures()` blocks until ALL of them have returned -- no result
    (and no exception; see below) is read from any future until the whole
    batch has finished. A caller merging a subset because one dispatch
    happened to answer first is exactly the silent-weakening bug worker.md
    calls out.

    **A raised `ModelUnavailableAbort` still waits for the whole batch.**
    Concurrency means a sibling dispatch that would have completed cleanly
    is already IN FLIGHT the instant one of them hard-blocks -- unlike the
    old sequential loop, there is no "next reviewer" to skip, so this
    cannot reproduce dev-ralf's "not even the SAME cycle's remaining
    fan-out reviewer" wording literally. What still holds: nothing AFTER
    this batch (a dev fix, the next review cycle, the scan stage) ever
    dispatches once ANY element in it hard-blocks. When more than one
    element raises, the one from the EARLIEST element in `models`
    (declaration order, never completion order -- same rule the merge
    below follows) is re-raised, so which role/model the abort blames is
    deterministic across runs of the identical configuration.

    Evidence correction (`_correct_incomplete_evidence`) runs for every
    NON-ocr element that actually returned a result, same as the FULL
    review loop always did -- ocr never got that round even under the old
    special-cased path (it returns JSON, not the `||` text contract), so
    this keeps that exactly unchanged rather than extending it. It still
    runs sequentially, after the whole fan-out has returned, in
    declaration order. Passes this element's own per-reviewer `label`
    through as that call's `label`, and this fan-out's own `name_suffix`
    as its `parent_suffix`, so a recheck's correction names as a
    recheck's -- two independently-resolved
    reviewers both dispatch under the bare `role="reviewer"`, so without
    the distinct label their correction dispatches would collide on both
    the raw-output/log file path (this function's own two reviewers, same
    cycle) and -- since a FULL review cycle's first reviewer and a
    BOUNDED recheck cycle's first reviewer ALSO share this same bare label
    -- the file path could theoretically collide across the two fan-outs
    too, except a bounded cycle's number is always strictly greater than
    the full cycle it followed, so the `-c{cycle}` suffix already keeps
    those apart; only the `DispatchTracker` streak KEY needed a separate
    fix for that half, see `run_pr_cycle()`'s own `tracker_key` wiring
    below.

    Returns `(dispatched, correction_results)` -- `dispatched` pairs each
    `RoleRunResult` with the `ResolvedModel` it ran under (for `_log()`ing
    the REAL resolved model, never a literal `"default"`), in DECLARATION
    order regardless of completion order; `correction_results` are the
    evidence-correction dispatches, kept separate so the caller decides
    where they land in `role_results`.

    `log_fn`, when given, passes straight through to `_correct_incomplete_
    evidence()`'s own `log_fn(result, model)` for each correction dispatch
    -- this function has no `_log()` of its own to call (it is a plain
    module-level function, not a closure inside `run_pr_cycle()`), so the
    caller supplies one bound to its own `stage`/`cycle`.
    """
    # `recheck` is otherwise indistinguishable from a full review by name
    # alone -- both dispatch under the same bare `role="reviewer"` at
    # whatever cycle number they land on. See the plan's own cross-cutting
    # note on why this suffix exists.
    name_suffix = ("recheck",) if title_suffix == "recheck" else ()
    # `index` is the NAMING index -- this element's 1-based position in the
    # whole fan-out, replacing `reviewer`/`reviewer_2`/`ocr_reviewer` as a
    # naming input (docs/plans/03-run-log-naming.md's own PR 2 item). A
    # DIFFERENT number from the per-role-type `label`: `ocr_reviewer` counts
    # against its own counter for IDENTITY (`_number_reviewer_elements()`'s
    # own docstring), but for naming every element of one fan-out is just
    # numbered in order.
    entries = [
        _BatchEntry(
            role=role, label=label, model=model, prompt=prompt,
            title=f"{pr_title} -- {title_suffix} c{cycle}" + (f" [{label}]" if label != "reviewer" else ""),
            phase="main", index=position, suffix=name_suffix,
            corrected_as=None if is_ocr else "reviewer",
        )
        for position, (role, label, model, is_ocr) in enumerate(_number_reviewer_elements(models), start=1)
    ]
    return _dispatch_batch(
        entries=entries, workdir=workdir, pr_title=pr_title, rundir=rundir, cycle=cycle,
        run_role_fn=run_role_fn, log_fn=log_fn, skip_fn=skip_fn,
    )


def _record_reviewer_set(
    *,
    workdir: Path,
    log_workdir: Path,
    plan_name: str | None,
    stage_name: str,
    cycle: int,
    dispatched_count: int,
    resolved_count: int,
) -> None:
    """`cycles.jsonl` cannot otherwise tell a merged verdict over every
    configured `review_all` reviewer apart from one over a BOUNDED cycle's
    smaller `recheck_all` fan-out -- both look like an ordinary "review"
    dispatch row per reviewer. Only the SMALLER case is worth a dedicated
    row: it is the one a later reader could otherwise mistake for a
    complete cycle, and it is expected on every BOUNDED cycle by design
    (`recheck_all` is usually shorter than `review_all`), not an anomaly.
    """
    if dispatched_count >= resolved_count:
        return
    cycles_log.record_decision(
        workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
        stage="review", cycle=cycle,
        action="reviewer_set_smaller",
        reason=(
            f"dispatched {dispatched_count}/{resolved_count} resolved reviewers this cycle -- "
            "not the full configured review_all set"
        ),
    )


def _build_evidence_correction_prompt(finding: Finding) -> str:
    """worker.md -> *Incomplete evidence*: a MUST_FIX missing contract/
    scenario/fix is never silently downgraded to ADVISORY -- instead the
    reviewer gets ONE chance to restate it complete, or say explicitly it
    cannot supply a concrete failure scenario. Restating does not change
    the finding's disposition either way; `_correct_incomplete_evidence()`
    below enforces that regardless of what this reply says.
    """
    loc = finding.path + (f":{finding.line}" if finding.line else "") + (f" {finding.symbol}" if finding.symbol else "")
    severity = finding.severity.value if finding.severity else "HIGH"
    return "\n".join(
        [
            "Your prior review reported this MUST_FIX finding without a complete "
            "contract/scenario/fix:",
            "",
            f"- [{severity}] {loc}",
            f"  || contract: {finding.contract or '(missing)'}",
            f"  || scenario: {finding.scenario or '(missing)'}",
            f"  || fix: {finding.fix or '(missing)'}",
            "",
            "Restate this ONE finding with a complete contract/scenario/fix if you "
            "can supply one, or state explicitly that you cannot supply a concrete "
            "failure scenario. This does not change the finding's disposition -- it "
            "stays MUST_FIX either way.",
            "",
            "Reply with EXACTLY one MUST_FIX bullet in this shape, nothing else:",
            "",
            "MUST_FIX:",
            f"- [{severity}] {loc}",
            "  || contract: <the requirement or invariant this violates>",
            "  || scenario: <a concrete input/state that reproduces the failure>",
            "  || fix: <the minimal correct change>",
        ]
    )


def _correct_incomplete_evidence(
    *,
    workdir: Path,
    pr_title: str,
    role: str,
    findings: list[Finding],
    model: ResolvedModel,
    rundir: Path,
    cycle: int,
    run_role_fn,
    index: int,
    label: str | None = None,
    log_fn=None,
    phase: str = "main",
    name_scope: str | None = None,
    parent_suffix: tuple[str, ...] = (),
) -> list[RoleRunResult]:
    """worker.md -> *Incomplete evidence*: once per MUST_FIX finding missing
    contract/scenario/fix, re-query before this cycle's findings ever reach
    a dev-fix or recheck prompt. Mutates `findings` in place; NEVER changes
    a disposition -- a MUST_FIX stays MUST_FIX even when the reply says it
    cannot supply evidence, only `contract`/`scenario`/`fix`/
    `contract_incomplete` are updated. Not a re-review: does not consume a
    review/scan cycle or an INCONCLUSIVE retry -- the caller never routes
    this through `evaluate()`.

    dev-ralf re-queries the SAME reviewer SESSION (a narrow follow-up on
    the same conversation). This project's dispatch layer has no
    session-continuation concept at all -- every `run_role()` call is an
    independent one-shot dispatch (`reasona.agent.dispatch`'s own
    module docstring on why session reuse is out of scope) -- so this is a
    FRESH dispatch on the same model instead -- the closest available
    approximation, not a literal session resume.

    `label`, when given, replaces the bare `role` as the prefix for this
    call's own dispatch label (`{label}-evidence-correction-{idx}`) --
    that label is also the `agent_dispatch.DispatchTracker` key
    (`run_role()`'s `file_key = label or role`). `_dispatch_reviewer_set()`
    dispatches every `review_all`/`recheck_all` element under the SAME bare
    `role="reviewer"` but a DISTINCT per-element label
    (`"reviewer"`/`"reviewer_2"`/...) -- passing that label through here is
    what keeps two independently-resolved reviewer models' correction
    dispatches on two SEPARATE streaks (and two separate raw-output/log
    files) instead of accidentally sharing one `"reviewer-evidence-
    correction-1"` key, which let an empty dispatch from one model and an
    empty dispatch from a completely different one add up to the same
    `MODEL_UNAVAILABLE` streak. A `bugbot_all` element passes its own
    (`"bugbot"`/`"bugbot_2"`/...) for the same reason. Defaults to `role`
    for a caller that dispatches at most once per cycle and has no such
    collision to avoid.

    `log_fn`, when given, is called as `log_fn(result, model)` right after
    each correction dispatch -- this function has no `stage`/`stage_name`/
    `log_workdir`/`plan_name` of its own to build a `cycles_log.record_
    dispatch()` call directly, so the CALLER (which already knows all of
    that -- `run_pr_cycle()`'s own `_log()` closure) supplies it instead.
    Omitted (every caller before this), these dispatches are simply never
    recorded to `cycles_log` -- a real, pre-existing gap: only `role_
    results` (the in-memory list feeding the final report) ever saw them.

    `index` is the parent reviewer's own NAMING index (its 1-based
    position in the fan-out, `_dispatch_reviewer_set()`'s own numbering, or
    the scan stage's over `bugbot_all`) -- always 1 for `compliance`, which
    never fans out. `idx`, this
    loop's own per-finding counter below, is a DIFFERENT number: it feeds
    the `evidence_correction<n>` suffix, so two corrections for the SAME
    reviewer in the SAME cycle land on two distinct prompt/out/log groups
    rather than overwriting each other.

    `parent_suffix` carries whatever naming suffix the reviewer being
    corrected dispatched under, so a correction raised during a BOUNDED
    recheck reads as `main-c3-review1-recheck-evidence_correction1-...`
    beside its own `main-c3-review1-recheck-out_...` instead of dropping
    the `recheck` and looking like a full review's correction. Nothing
    collided without it -- a bounded cycle's number is always strictly
    greater than the full cycle it followed -- so this is legibility.
    `build_group()` concatenates the pair in `SUFFIX_ORDER` (`recheck`
    ahead of `evidence_correction<n>`), so no call site spells a compound
    suffix by hand. Empty for `bugbot`/`compliance`, which carry none.
    """
    label_prefix = label or role
    dispatches: list[RoleRunResult] = []
    idx = 0
    for finding in findings:
        if finding.disposition is not Disposition.MUST_FIX or not finding.contract_incomplete:
            continue
        idx += 1
        result = run_role_fn(
            workdir=workdir, role=role, label=f"{label_prefix}-evidence-correction-{idx}",
            title=f"{pr_title} -- evidence correction c{cycle} [{idx}]",
            phase=phase, name_scope=name_scope, index=index,
            suffix=(*parent_suffix, f"evidence_correction{idx}"),
            prompt=_build_evidence_correction_prompt(finding),
            model=model, rundir=rundir, cycle=cycle,
        )
        dispatches.append(result)
        if log_fn is not None:
            log_fn(result, model)
        corrected = next(
            (f for f in result.review_result.findings if f.disposition is Disposition.MUST_FIX),
            None,
        )
        if corrected is not None and corrected.contract and corrected.scenario and corrected.fix:
            finding.contract = corrected.contract
            finding.scenario = corrected.scenario
            finding.fix = corrected.fix
            finding.contract_incomplete = False
        # else: leave the original finding exactly as it was -- still
        # MUST_FIX, still contract_incomplete -- dispatched to dev as-is.
    return dispatches


def _bounded_scope_suffix(fix_files: set[str]) -> str:
    """Scope restriction for scan roles on a BOUNDED cycle.

    bugbot/compliance prompts come from an external skill contract, so
    they get a suffix rather than a separate bounded prompt file the way
    review does. The saving is the same: the role re-examines only what the
    fix touched instead of re-scanning the entire diff.
    """
    listed = "\n".join(f"- {p}" for p in sorted(fix_files))
    return (
        "\n\n---\n"
        "SCOPE RESTRICTION for this cycle: the previous fix touched only the "
        "files listed below, and every other file is unchanged since your "
        "last scan of it. Examine ONLY these files; do not re-report findings "
        "elsewhere.\n\n"
        f"{listed}\n"
    )


def _changed_files(workdir: Path, pre_fix_head: str) -> set[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(workdir), "diff", "--name-only", f"{pre_fix_head}..HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def _uncommitted_paths(workdir: Path) -> tuple[str, ...]:
    """Every path the worktree carries modified or new but uncommitted,
    ignored files and reasona's own `.reasona/` excluded, in first-seen
    order.

    NUL-separated (`-z`), so a non-ASCII path needs no unquoting.
    `plan_doc._porcelain_paths()` already decodes the quoted porcelain form,
    but it is private to plan shipping and expects the `-uall` porcelain
    namespace its own caller passes; asking git for raw names sidesteps both.
    Empty on any git failure: an unreadable tree is "cannot tell", and the
    caller then falls back to the plain no-op, which is where it stood
    before this existed.
    """
    try:
        tracked = subprocess.run(
            ["git", "-C", str(workdir), "diff", "--name-only", "-z", "HEAD", "--", ".", ci_gate._OWN_STATE_EXCLUDE],
            capture_output=True, text=True, check=True,
        ).stdout
        untracked = subprocess.run(
            [
                "git", "-C", str(workdir), "ls-files", "--others", "--exclude-standard", "-z",
                "--", ".", ci_gate._OWN_STATE_EXCLUDE,
            ],
            capture_output=True, text=True, check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return ()
    return tuple(dict.fromkeys(p for p in (tracked + untracked).split("\0") if p))


def _safe_recheck_route(workdir: Path, pre_fix_head: str | None, finding_files: set[str]) -> str:
    """`recheck_route()` with a conservative failure mode.

    Any condition that makes the routing question unanswerable -- no git
    repo, an unknown pre-fix HEAD, a failed diff -- returns FULL. Bounding a
    recheck is an optimization; doing it on an unverified premise would
    narrow the review's scope without evidence that narrowing is safe, which
    is the one direction this pipeline must never guess in.
    """
    if pre_fix_head is None or not finding_files:
        return "FULL"
    try:
        return recheck_route(str(workdir), pre_fix_head, finding_files)
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return "FULL"


def _finding_files(findings) -> set[str]:
    return {f.path for f in findings if f.path}


_DOCS_OR_CONFIG = (FileKind.MARKDOWN, FileKind.CONFIG)


def _is_docs_only(files: list[str] | None) -> bool:
    """True only when EVERY one of the unit's own declared `files:` is
    markdown or config (`file_kind`): worker.md's Bug + compliance scan
    skips bugbot when no source path is in pr_files. A file no list knows
    (`data/pii/tlds.txt`) is not docs-only: a scan reads it. No declared files at all is NOT docs-only --
    that just means the plan omitted the metadata, not that the unit is
    known to touch nothing but docs, so bugbot still runs (the safe
    default: dispatching an unnecessary scan costs a cycle, skipping a
    needed one costs a missed defect).
    """
    if not files:
        return False
    return all(file_kind.kind(f) in _DOCS_OR_CONFIG for f in files)




def _discard_notice(previous_fix) -> str:
    """The addendum this cycle's fix dispatch needs when the last one was
    reverted, or `""` when it was not.

    **The gap this closes.** `_run_dev_fix()` already recorded
    `ci_discarded`/`ci_discard_tail` on its result, and `final_phase.py` was
    the only reader -- the review and scan loops dropped both. So a dev whose
    fix the CI gate reverted was re-dispatched against the SAME findings with
    no word that its work was gone or what rejected it, and it started from
    the same place every cycle. Measured on target-repo plan 55
    §PR 7: five review cycles, one byte-identical clippy failure, five spent
    escalations, then `stop-the-world`. A human added one type alias and the
    next run converged 9 -> 1 -> 0 (issue #33).

    Built EVERY time a discard happened, not once per stage: the final-audit
    loop's own `discard_retry_used` flag bounds a retry `cycle_gate.evaluate()`
    grants, which is a different thing from telling a dispatch what it is
    looking at. A dev that keeps having fixes reverted keeps needing to know.
    """
    if previous_fix is None or not previous_fix.ci_discarded or not previous_fix.ci_discard_tail:
        return ""
    # Imported lazily, not at module level: `final_phase.py` imports THIS
    # module (`RoleRunResult`, `_run_dev_fix`, ...), so a top-level import
    # here would be circular -- the same reason and the same idiom
    # `gh_pr.run_final_stage()`'s own `final_phase` import already uses.
    # Reused rather than re-declared: a second copy of the lead is one more
    # place the same notice starts reading differently per stage -- which is
    # how this module briefly carried a duplicate `DISCARDED_CI_FIX_LEAD`.
    from reasona.final_phase import DISCARDED_CI_FIX_LEAD

    return ci_fix.build_ci_fix_prompt(
        DISCARDED_CI_FIX_LEAD, previous_fix.ci_discard_tail, previous_fix.ci_discard_log,
    )


#: What a retry dispatch is told when the previous fix edited files and never
#: committed them.
UNCOMMITTED_FIX_LEAD = (
    "Your previous fix edited files and never committed them, so the tree this review "
    "re-reads did not move and the findings below are still open. These paths are "
    "modified in the worktree right now:"
)


def _uncommitted_notice(paths: tuple[str, ...]) -> str:
    """The addendum a retry needs when the last fix did the work and skipped
    `git commit`, or `""` when it did not.

    The retry `cycle_gate.evaluate()` grants for this is worth exactly what
    this text tells it: which files, and that they may not all be its own.
    The list is what is modified NOW, which can include a leftover the role
    never meant to keep, so the role is asked to review before committing --
    the judgment stays with the role, and nothing here commits for it.
    """
    if not paths:
        return ""
    listing = "\n".join(f"- {p}" for p in paths)
    return (
        f"{UNCOMMITTED_FIX_LEAD}\n{listing}\n\n"
        "Review each one: keep and commit what belongs to your fix, restore "
        "anything that does not, then stage and commit. A fix that is not "
        "committed does not exist as far as the next review is concerned."
    )


def _report_unmoved_head(label: str, cycle: int, fix) -> None:
    """Say, the moment it happens, that a fix left HEAD where it found it --
    and whether it left work behind. Without it the only trace was a block
    reason one cycle later; on target-repo plan 56 PR 2 that came
    after the unit had stopped and ten more were skipped.

    Called by each loop at the point it has decided the fix did not land,
    because only the loop knows that: the final audit counts a
    PR-description fix as landed with HEAD unmoved, and `_run_dev_fix()`
    cannot tell.
    """
    if fix.uncommitted_paths:
        console.report(
            label,
            f"fix c{cycle} left HEAD unchanged -- {len(fix.uncommitted_paths)} file(s) "
            f"modified but never committed: {name_paths(fix.uncommitted_paths)}",
        )
        return
    console.report(label, f"fix c{cycle} left HEAD unchanged -- no new commit")


#: What a fix gate's CI-fix round tells dev it is looking at.
DEV_FIX_CI_LEAD = (
    "The fix you just committed does not pass this project's fast CI check. "
    "Fix what the output below names, on top of your fix -- keep the fix "
    "itself, do not revert or redo it -- then stage and commit. Do not "
    "re-run the CI command yourself; it runs again after you return."
)


def _run_dev_fix(
    *,
    workdir: Path,
    pr_title: str,
    findings,
    dev_model: ResolvedModel,
    escalated_model: ResolvedModel | None,
    rundir: Path,
    cycle: int,
    run_role_fn,
    pre_fix_head: str | None = None,
    ci_fast_command: str | None = None,
    ci_doc_command: str | None = None,
    ci_format_command: str | None = None,
    ci_timeout: int | None = None,
    timeout_resumes: int = 0,
    base_branch: str | None = None,
    files: list[str] | None = None,
    prior_must_fix: list[Finding] | None = None,
    recurring_keys: set[str] | None = None,
    advisory: list[Finding] | None = None,
    label_suffix: str | None = None,
    phase: str = "main",
    name_scope: str | None = None,
    pr_url: str | None = None,
    pr_current_title: str | None = None,
    pr_current_body: str | None = None,
    pr_issue_num: int | None = None,
    addendum: str = "",
    budget: FixBudget | None = None,
    limits: dict | None = None,
    on_unfinished: ci_gate.OnUnfinished = ci_gate.OnUnfinished.KEEP,
) -> RoleRunResult:
    """Dispatch one dev fix-cycle. `escalated_model` -- the resolved
    `dev_escalation`, passed when `GateDecision.escalated_model` is set --
    replaces `dev_model` whole for exactly this dispatch: its adapter, model
    and effort, as the operator configured them. The bounded, logged,
    one-time escalation `cycle_gate.evaluate()` already decided on, never a
    silent swap.

    **B-5**: right after the fix commits, `ci_gate.classify_change(workdir,
    pre_fix_head)` reads THIS fix's own live git diff -- necessarily AFTER
    the dispatch above, never before it, since the fix itself is what
    produces the diff being classified. The branch's earlier commits passed
    their own check when they landed, and `ci.full` re-checks the whole
    branch before the PR opens, so a markdown-only fix on a branch that
    already changed source still runs `ci.doc`. No `pre_fix_head` falls
    back to `base_branch`. It picks `ci_fast_command`
    (source present), `ci_doc_command` (markdown-only), or nothing
    ("neither": no source, no markdown). Whichever command that resolves
    to runs. A FAIL is first repaired on top of the fix, in rounds paid
    from `budget`'s shared total and capped per fix by `limits`'
    `ci_repair_rounds` (`ci_fix.run_rounds()`), and only a fix still
    failing after them is reverted to `pre_fix_head` (`ci_gate.discard()`)
    -- a fix that does not even compile must not survive into the next
    cycle's diff. `budget=None` spends no round: the failure reverts at
    once. A failure the host caused (`ci_gate.CiRun.host_fault`) is kept
    unverified instead, like a run that did not finish. `pre_fix_head`
    MUST be captured by the caller BEFORE this dispatch (the pattern every
    call site already follows for `_safe_recheck_route()`'s own diffing) --
    this function never computes it itself, so a caller that omits it
    simply gets no revert. A CI failure is recorded on
    `RoleRunResult.error_detail` (surfaced via the
    same `cycles_log.record_dispatch()` path any other dispatch error
    already reaches) rather than changing this function's return shape --
    the caller's own `_safe_recheck_route()` diff against the (now
    reverted) HEAD already reports "nothing changed" on its own, which is
    the correct downstream signal.
    `label` distinguishes a plain fix dispatch from an escalated one
    (`"backend"` vs `"backend-escalated"`) -- both otherwise dispatch under
    the bare `role="backend"`, and without a distinct label they would
    share one `agent_dispatch.DispatchTracker` streak key across cycles.
    An empty dispatch from the DEFAULT dev model in one cycle and an empty
    dispatch from a completely different ESCALATED model in a later cycle
    are not the same model failing twice -- collapsing them onto one key
    would let that pair alone declare `MODEL_UNAVAILABLE` and misattribute
    it to whichever model happened to run second.

    `prior_must_fix` is the PREVIOUS cycle's MUST_FIX list, from which
    `finding_adapter.prior_location_context()` derives the per-finding
    `[Prior cycle at this location]` note (§3.42). Empty or omitted on a
    first cycle, which is also what a caller with no prior list to hand
    should pass -- the note is context the dev may use, never something a
    downstream step depends on being present.

    `recurring_keys` is `cycle_gate.GateDecision.evidence["recurring_keys"]`
    -- passed straight through to `role_prompt.fix_task()`, see its own
    docstring (and `_RECURRING_KEY_LINES`) for the stronger self-verification
    instruction this attaches, and the incident it closes.

    `escalated_model is not None` also drives `broaden_sweep`: this is the
    same one-time, logged escalation `cycle_gate.evaluate()` already
    decided on, so the repo-wide sibling-occurrence sweep (see
    `role_prompt.fix_task()`'s own docstring) rides the exact same signal
    rather than a second, independent one a caller could pass out of sync.

    `label_suffix`, when given, is appended to the label
    (`"backend-<suffix>"`/`"backend-escalated-<suffix>"`) instead of the
    bare `"backend"`/`"backend-escalated"`. Every caller of this function
    restarts ITS OWN `cycle` counter at 1 (review/scan loops, and --
    `final_phase.py` -- sync's conflict-fix, `final_audit`'s own fix loop,
    and `ship_gate`'s fix loop, each independently), so without a distinct
    label two callers' `cycle=1` fixes would share one `cycles_log` role
    and one `DispatchTracker` streak key -- an empty dispatch from one
    caller's model and an empty dispatch from a completely different
    caller's model could then add up to a false `MODEL_UNAVAILABLE`,
    misattributed to whichever ran second. `phase`/`name_scope` (below)
    are the SEPARATE naming fields that keep each caller's own file names
    apart; `label_suffix` is what keeps their IDENTITY apart. Omitted (the
    review/scan loops, unchanged), this is the bare label exactly as
    before -- the escalated/non-escalated split it protects (see above)
    stays intact either way, since the suffix is appended to BOTH forms
    identically.

    `pr_url`, when given, tells dev that a finding may be about the PR's own
    title/body and how to correct one -- ending its final message with the
    `PR-DESCRIPTION-FIX` block `role_prompt.fix_task()` asks for, never with
    a `gh` command of its own -- see that function's own paragraph for the
    incident that closed. `pr_current_title`/`pr_current_body`, carried
    alongside it, are what the caller read `gh pr view` as saying this cycle
    -- this function only threads them through to the prompt; parsing dev's
    returned block back out of its raw output, checking it with
    `gh_pr.validate_pr_meta()` and applying it with `gh_pr.repair_pr()` is
    the CALLER's job, done once this dispatch returns, not this function's
    -- `gh_pr` already imports from this module (`ModelUnavailableAbort`,
    `_uncommitted_paths`), so importing it back here would
    cycle. Omitted by the review/scan loops on purpose: they run before any
    PR exists, so there is no description for a finding to be about and
    nothing for the instruction to point at.

    `pr_issue_num`, threaded through alongside `pr_url`, is the number the
    caller resolved LIVE from the branch checked out in `workdir`
    (`gh_pr.issue_num_from_branch()`) -- the same authority
    `_apply_description_fix()` re-resolves at write time to validate the
    `Closes #N` line the caller's own `gh_pr.validate_pr_meta()` requires.
    `None` when that branch was never renamed onto `issue/<N>-<slug>`, in
    which case `role_prompt.fix_task()` tells dev not to emit a block at
    all -- a prompt that instead said "keep whatever number the body
    carries now" left a block satisfiable by copying an operator's wrong
    edit, or the body's own stale number, straight into a write this
    orchestrator's own validation would then refuse.
    """
    model = dev_model if escalated_model is None else replace(escalated_model, role="dev")
    label = "backend" if escalated_model is None else "backend-escalated"
    if label_suffix:
        label = f"{label}-{label_suffix}"
    # `suffix` is the NAMING escalation marker -- the identity label above
    # already carries "escalated" for `cycles_log`/the tracker streak; this
    # is what makes it visible in the file name too (`escalate-suffix-
    # position`, decided (i): the suffix slot, same as `sync`/`conflict`).
    name_suffix = ("escalate",) if escalated_model is not None else ()
    # The prompt hint shows ci_fast_command (the common "source" case) --
    # which command actually applies depends on this dispatch's own diff,
    # not knowable until after it commits (below), so there is no better
    # hint to give the dev model in advance.
    fix_prompt = _build_fix_prompt(
        pr_title, findings, ci_command=ci_fast_command,
        prior_context=prior_location_context(list(findings), prior_must_fix or []),
        recurring_keys=recurring_keys,
        advisory=advisory, broaden_sweep=escalated_model is not None,
        pr_url=pr_url, pr_current_title=pr_current_title, pr_current_body=pr_current_body,
        pr_issue_num=pr_issue_num,
        addendum=addendum,
    )

    def _dispatch(prompt: str):
        return run_role_fn(
            workdir=workdir, role="backend",
            label=label,
            title=f"{pr_title} -- fix c{cycle}",
            phase=phase, name_scope=name_scope, suffix=name_suffix,
            prompt=prompt,
            model=model, rundir=rundir, cycle=cycle,
            files=files,
        )

    # A dev dispatch killed for wall clock is resumed HERE rather than left
    # for the loop above to follow with a review cycle. Its half-finished
    # edits stay in the worktree on purpose -- they are what a later
    # investigation reads to find out why it stalled -- but a reviewer
    # handed that tree would report findings about work nobody finished,
    # and dev would then be dispatched against its own interrupted state
    # described back to it as defects. The role that was cut off is the
    # role that resumes.
    result = _dispatch(fix_prompt)
    resumed = 0
    while result.timed_out and resumed < timeout_resumes:
        resumed += 1
        console.report(
            pr_title,
            f"dev fix c{cycle}: dispatch timed out, resuming it "
            f"({resumed}/{timeout_resumes}) on its own unfinished work",
        )
        result = _dispatch(f"{RESUME_NOTICE}\n\n{fix_prompt}")
    result.model = model
    # Dev's own account of what it just did (`fix_account`), read from the
    # dispatch's raw output and recorded next to it. Never gates -- see that
    # module's docstring. Best-effort: a missing or unreadable output file
    # is a measurement gap, never a reason to fail a fix that landed.
    try:
        result.fix_account = fix_account.summarize(
            result.raw_output_path.read_text(encoding="utf-8", errors="replace"), list(findings),
            advisory=list(advisory) if advisory else None,
        )
    except (OSError, ValueError):
        result.fix_account = None
    # Still never gates (this dispatch already committed, and the NEXT
    # review/scan cycle re-verifies the actual code regardless of what dev
    # claimed) -- but a MUST_FIX `not fixed:` line missing its `-- <why>`
    # used to be visible only in `cycles-report`'s offline analytics, long
    # after the run finished. Surfaced live here too, at zero cost, so an
    # operator watching this run sees it the moment it happens.
    if result.fix_account and result.fix_account.get("reason_missing"):
        console.report(
            pr_title,
            f"dev fix c{cycle}: {result.fix_account['reason_missing']} MUST_FIX "
            "'not fixed:' line(s) with no '-- <why>' -- account is incomplete, not acted on",
        )

    _gate_fix(
        result, workdir=workdir, pr_title=pr_title, cycle=cycle, pre_fix_head=pre_fix_head,
        base_branch=base_branch, ci_fast_command=ci_fast_command, ci_doc_command=ci_doc_command,
        ci_format_command=ci_format_command, ci_timeout=ci_timeout, budget=budget, limits=limits,
        run_role_fn=run_role_fn, label=label, phase=phase, name_scope=name_scope,
        name_suffix=name_suffix, model=model, rundir=rundir, files=files, what=f"dev fix c{cycle}",
        on_unfinished=on_unfinished,
    )
    return result


def _restore_history(workdir: Path, pre_fix_head: str | None, *, pr_title: str, what: str) -> None:
    """`ci_gate.restore_history()`, said out loud when it acted."""
    rewritten = ci_gate.restore_history(workdir, pre_fix_head)
    if rewritten:
        console.report(
            pr_title,
            f"{what}: rewrote history below its start -- its tree recommitted on top "
            f"(rewritten head kept at {ci_gate.REWRITTEN_REF_PREFIX}/{rewritten})",
        )


def _gate_fix(
    result: RoleRunResult,
    *,
    workdir: Path,
    pr_title: str,
    cycle: int,
    pre_fix_head: str | None,
    base_branch: str | None,
    ci_fast_command: str | None,
    ci_doc_command: str | None,
    ci_format_command: str | None,
    ci_timeout: int | None,
    budget: FixBudget | None,
    limits: dict | None,
    run_role_fn,
    label: str,
    phase: str,
    name_scope: str | None,
    name_suffix: tuple[str, ...],
    model: ResolvedModel,
    rundir: Path,
    files: list[str] | None,
    what: str,
    on_unfinished: ci_gate.OnUnfinished = ci_gate.OnUnfinished.KEEP,
) -> None:
    """The CI gate one fix dispatch passes through once it returns: fold what
    it left uncommitted, run the check its own diff calls for, repair a
    failure in rounds, and revert what the rounds could not save. Records
    the outcome on `result`. `what` names the fix in its reports
    (`"dev fix c3"`).

    A run that did not finish, or one the host failed, reverts nothing and
    leaves `result.ci_unfinished` for the caller. `on_unfinished` says whether the
    gate is run once more first; that second run's outcome is then the
    fix's own, a failure included."""
    _restore_history(workdir, pre_fix_head, pr_title=pr_title, what=what)
    # What the fix left uncommitted joins its commit before anything reads
    # the tree -- here and not only inside the gate, because a unit with no
    # CI gate configured still pushes only commits (`ci_gate.fold_uncommitted()`).
    if pre_fix_head is not None and cycles_log.head_sha(workdir) != pre_fix_head:
        leftover = _uncommitted_paths(workdir)
        if leftover and ci_gate.fold_uncommitted(workdir, pre_fix_head):
            console.report(
                pr_title,
                f"{what}: folded {len(leftover)} uncommitted file(s) into the fix commit "
                f"({name_paths(leftover)})",
            )

    # This fix's own diff picks the check, not the branch's: what the branch
    # carried before this fix already passed a check when it landed, and
    # `ci.full` re-checks the whole branch before the PR opens.
    change_kind = ci_gate.classify_change(workdir, pre_fix_head or base_branch)
    command = {"source": ci_fast_command, "doc": ci_doc_command, "neither": None}[change_kind]
    if command:
        console.report(pr_title, f"{what}: running {change_kind} CI check ({command!r})")

        def _gate(head: str | None) -> ci_gate.CiRun:
            return ci_gate.run_fast(
                workdir, command, pre_fix_head=head,
                timeout=ci_timeout if ci_timeout is not None else ci_gate.DEFAULT_FAST_TIMEOUT,
                # Folded into the fix commit before the gate reads it -- a
                # formatting break otherwise costs a whole fix round and hides
                # every layer behind it in a fail-fast CI chain (issue #36).
                format_command=ci_format_command,
            )

        # Reported on the first run only -- `ci_fix.run_rounds()` reports
        # its own reruns.
        ci_run = ci_fix.note_formatted(
            _gate(pre_fix_head), subject=pr_title, what=f"{what}: {change_kind} CI",
        )
        # The second run starts from what the first one built, so a budget
        # the first ran past is usually enough for it.
        if ci_run.outcome is ci_gate.CiOutcome.UNKNOWN and on_unfinished is ci_gate.OnUnfinished.RERUN:
            console.report(pr_title, f"{what}: {change_kind} CI {ci_run.summary()} -- running it once more")
            ci_run = ci_fix.note_formatted(
                _gate(pre_fix_head), subject=pr_title, what=f"{what}: {change_kind} CI",
            )
        # Repaired on top of the fix before anything is thrown away: a fix
        # that fails one assertion is nearly all of a correct one.
        # target-repo plan 56 PR-10's fix c4 was discarded whole over
        # a single assertion, the next discard ended the unit, and an operator
        # cherry-picked it back from the rescue ref by hand.
        if ci_run.outcome is ci_gate.CiOutcome.FAIL and budget is not None:
            round_head: str | None = None

            def _ci_round(round_num: int, prompt: str, fail_log: str | None) -> None:
                nonlocal round_head
                round_head = cycles_log.head_sha(workdir)
                ci_fix_result = run_role_fn(
                    workdir=workdir, role="backend", label=f"{label}-ci",
                    title=f"{pr_title} -- fix c{cycle} CI failure {round_num}",
                    phase=phase, name_scope=name_scope, suffix=(*name_suffix, f"ci{round_num}"),
                    prompt=prompt, model=model, rundir=rundir, cycle=cycle, files=files,
                )
                ci_fix_result.ci_fail_log = fail_log
                ci_fix_result.model = model
                result.ci_fix_rounds.append(ci_fix_result)
                _restore_history(workdir, round_head, pr_title=pr_title, what=f"{what} CI round {round_num}")

            ci_run = ci_fix.run_rounds(
                ci_run, rerun=lambda: _gate(round_head), dispatch=_ci_round,
                lead=DEV_FIX_CI_LEAD, budget=budget, preserve_dir=rundir,
                max_rounds=(limits or {}).get(
                    "ci_repair_rounds", config_file.RUN_PLAN_DEFAULTS["ci_repair_rounds"],
                ),
                limits=lambda: limits or {},
                subject=pr_title, what=f"{what}: {change_kind} CI",
            ).ci

        # Only what the rounds could not repair is thrown away. Its full
        # output goes beside this dispatch's own logs, where an operator
        # reading the run is already looking -- `tail` below is what a PROMPT
        # can carry, the file is what a person reads afterwards.
        #
        # A failure the host caused judged nothing about the fix, so it is
        # kept unverified like a run that did not finish (§3.345). Thrown
        # away, the retry its discard earned met the same host.
        host_fault = ci_run.host_fault
        if not host_fault:
            ci_run = ci_gate.discard(workdir, ci_run, pre_fix_head=pre_fix_head, preserve_dir=rundir)
        result.ci_discarded = ci_run.discarded
        result.ci_discard_tail = ci_run.tail if ci_run.discarded else None
        result.ci_discard_log = ci_run.discard_log
        if not ci_run.passed:
            # An UNKNOWN run reverted nothing (`ci_gate.discard()`'s own docstring),
            # so the note must not imply it did -- an operator reading
            # "reverted" would go looking for a commit that is still on HEAD.
            if host_fault:
                aftermath = "the fix commit was kept, unverified"
                result.ci_unfinished = (
                    f"{ci_run.summary()} -- failed on the host ({host_fault[:200]}), fix the host, then resume"
                )
            elif ci_run.outcome is ci_gate.CiOutcome.UNKNOWN:
                aftermath = "the fix commit was kept, unverified"
                result.ci_unfinished = ci_run.summary()
            elif ci_run.discarded_uncommitted:
                # Not "the fix commit": what the gate threw away may never
                # have been committed at all. It was snapshotted first.
                aftermath = "uncommitted work snapshotted, then reverted to pre-fix HEAD"
            else:
                aftermath = "reverted to pre-fix HEAD"
            note = f"ci-fast {ci_run.summary()} -- {aftermath}"
            result.error_detail = f"{result.error_detail}; {note}" if result.error_detail else note
            # Said out loud, not only written into `cycles.jsonl`. An
            # operator watching a run saw an ordinary cycle while five
            # consecutive fixes were reverted and the reviewers re-read one
            # unmoving tree -- the signal most wanted while watching is
            # whether this cycle's fix STAYED (issue #33). Names the
            # rescued commit, so the log alone is enough to go read it.
            kept_at = (
                f" (kept at {ci_gate.DISCARDED_REF_PREFIX}/{ci_run.discarded})"
                if ci_run.discarded else ""
            )
            console.report(
                pr_title,
                f"{what}: {change_kind} CI {ci_run.outcome.value} "
                f"-- {aftermath}{kept_at}",
            )
    # HEAD where it started: record what the fix left behind, if anything, so
    # the loop can tell "did nothing" from "did the work, skipped the
    # commit". After the gate, deliberately -- a failing gate resets an
    # uncommitted edit away (`ci_gate.discard()`'s `reset --hard`), and naming a
    # file whose edit is gone would send the retry after work that no
    # longer exists.
    if pre_fix_head is not None and cycles_log.head_sha(workdir) == pre_fix_head:
        result.uncommitted_paths = _uncommitted_paths(workdir)


def _status_for_failed_dispatch(dispatch, *, session_lost: bool = False) -> RoleStatus:
    """`INCONCLUSIVE`, `ERROR`, or `SESSION_LOST` for a dispatch that
    produced no usable result -- the difference is whether anything was
    actually established, and about what.

    `ERROR` earns `cycle_gate.evaluate()`'s immediate "role/model
    unavailable -- hard blocker, never swap" abort with zero retries.
    `INCONCLUSIVE` is the "verification did not run" condition, and gets
    the bounded `inconclusive_attempts` retry that goes with it.

    A dispatch the runner killed for wall clock belongs in the second
    group, and used to land in the first: `returncode == 0` was the whole
    test, so a timeout (exit 124) aborted the unit and reported the model
    as unavailable when nothing had been learned about it either way. That
    inverted the tolerance -- a process that ran and wrote garbage got
    three attempts, one that never ran at all got none.

    Transience is `_shell.TRANSIENT_EXIT_CODES`, the same authority the
    `gh`/`git` calls already use, so "which failures are worth another
    attempt" is decided in one place. Only its EXIT-CODE half applies here:
    `_shell.is_transient()` also matches text, but only on a separate
    failure channel, and an agent dispatch has none -- its log is one
    merged stream of the role's own words. Matching those would read a
    review that happens to discuss a timeout as this dispatch timing out.

    `session_lost`, when True, is the SAME inversion one step further out
    (docs/plans/09-session-liveness.md PR 3): a caller-supplied fact, from
    `run_role()`'s own post-failure `probe_and_drop_session()` call, never
    re-derived from `dispatch` here -- this function has no session context
    of its own. Checked FIRST and unconditionally, ahead of the exit-code
    reasoning above -- INCLUDING the `timed_out` branch just above: a
    probe-confirmed absent conversation is not the ambiguous "nothing was
    learned" case a clean exit or a timeout is, it is a positive,
    established fact about the ENVIRONMENT rather than about the model, and
    it earns its own bounded retry (`cycle_gate.evaluate()`'s
    `SESSION_LOST` branch) rather than either `INCONCLUSIVE`'s or `ERROR`'s.
    This is deliberate for a dispatch the runner killed for wall clock too:
    a hang that was actually the CLI blocking on a conversation that no
    longer exists is exactly the case this probe is FOR, and reporting it
    `SESSION_LOST` (name the session, retry fresh) is more useful than the
    generic `INCONCLUSIVE` an ordinary timeout gets. An ORDINARY timeout --
    the common case, where `session_lost` is `False` because either no
    session was resolved from the store or the probe found the
    conversation `PRESENT`/`NOT_KNOWN` -- still takes the `INCONCLUSIVE`
    path below unchanged, since `session_lost=True` never fires for it.
    Defaults False, so every caller before this parameter existed keeps
    today's exact behavior.
    """
    if session_lost:
        return RoleStatus.SESSION_LOST
    if dispatch.returncode == 0:
        return RoleStatus.INCONCLUSIVE
    if dispatch.timed_out or dispatch.returncode in _shell.TRANSIENT_EXIT_CODES:
        return RoleStatus.INCONCLUSIVE
    return RoleStatus.ERROR


def _missing_prompt_reason(role: str, profile: str, workdir: Path) -> str:
    """An abort message that says what to do about it.

    Prompts resolve through three layers -- project, global, then packaged
    -- so reaching this function at all means `profile` is neither a
    packaged name nor configured in either writable layer. The bare form of this message ("no review prompt
    for profile 'some-typo'") cannot be told apart from a typo'd profile
    name on its own; naming every searched path and what IS present
    separates those two cases at the point of failure.
    """
    found = available_profiles(workdir)
    if found:
        have = "; ".join(f"{name} ({', '.join(roles)})" for name, roles in found.items())
        detail = f"available: {have}"
    else:
        detail = "no prompt profile found in any layer"
    return (
        f"no {role} prompt for profile {profile!r} -- searched "
        f"{workdir}/.reasona/prompts/{profile}/{role}.md, "
        f"~/.reasona/prompts/{profile}/{role}.md, and the packaged default; {detail}"
    )


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "pr"


def _manifest_fingerprint(files: list[str] | None, section: str | None) -> str:
    """A cheap fingerprint of this unit's own declared scope -- its
    manifest `files:` list plus its `## PR <N>:` prose -- used to tell a
    checkpoint written under the OLD contract apart from one written under
    the current one. See `_recurrence_from_progress()`'s own docstring for
    why that distinction matters."""
    payload = json.dumps({"files": sorted(files or []), "section": section or ""}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _manifest_changed(progress: dict | None, *, files: list[str] | None, section: str | None) -> bool:
    """Whether `progress` was checkpointed under a different declared scope
    than `files`/`section` -- the contract review and scan last judged is
    not the one the plan states now. A checkpoint with no stored
    fingerprint reads as unchanged; see `_recurrence_from_progress()`."""
    if not progress:
        return False
    stored = progress.get("manifest_fingerprint")
    return stored is not None and stored != _manifest_fingerprint(files, section)


def _carry_fingerprint(progress: dict | None, *, before: str, after: str) -> bool:
    """Move a checkpoint written under `before` onto `after`, the entry a
    fix left behind; whether it moved. A checkpoint under any other contract
    stays where it is: that difference is a change the checkpoint missed,
    and a resume still has to read it."""
    if not progress or before == after or progress.get("manifest_fingerprint") != before:
        return False
    progress["manifest_fingerprint"] = after
    return True


def _recurrence_from_progress(
    progress: dict | None, *, files: list[str] | None, section: str | None,
) -> RecurrenceTracker:
    """`RecurrenceTracker.from_dict(progress["recurrence"])`, EXCEPT when
    this unit's own declared scope (`files`/`section`) changed since that
    checkpoint was written.

    Real incident (project-e 51-identity-attribute-model-plan, 2026-08-27): a
    finding recurred every cycle because dev could not actually fix it --
    the file it named was outside this unit's declared scope -- and once
    the plan's manifest was edited mid-run to legitimately widen that
    scope, the SAME accumulated `survived`/`escalation_count` state from
    BEFORE the edit kept treating dev's first REAL attempt under the new
    contract as an already-chronic, already-escalated finding, blocking
    the very retry the widened scope was supposed to unblock.

    `budget`'s own spend is deliberately NOT reset here -- real cost
    already paid stays paid, the same principle the sibling fix for
    `final_cycles` (orchestrate.py's `_persist_budget()`)
    protects from the opposite direction (losing real spend, not keeping
    stale judgment). Only `RecurrenceTracker`'s judgment state, which
    presumed the OLD contract, resets.

    A `progress` with no stored fingerprint at all (every checkpoint
    written before this fix existed) is NOT treated as a mismatch --
    an in-flight run upgraded to this fix mid-run must not lose real
    accumulated state on its very next checkpoint just because that
    checkpoint predates fingerprinting.
    """
    if progress is None or _manifest_changed(progress, files=files, section=section):
        return RecurrenceTracker()
    return RecurrenceTracker.from_dict(progress.get("recurrence") or {})


def run_pr_cycle(
    *,
    workdir: str | Path,
    repo_workdir: str | Path | None = None,
    pr_title: str,
    resolved: dict[str, ResolvedModel],
    rundir: str | Path,
    profile: str,
    stage_name: str | None = None,
    files: list[str] | None = None,
    plan_name: str | None = None,
    pr_index: str | None = None,
    pr_section: str | None = None,
    pr_shared: dict[str, str] | None = None,
    plan_path: str | None = None,
    carried_budget: FixBudget | None = None,
    run_role_fn=run_role,
    base_branch: str | None = None,
    # `resolved` above is the caller's one-time snapshot. `resolve_models_fn`,
    # when given, is called fresh at the top of every review/scan cycle
    # below (same place `dev_limits` is already re-resolved) and its
    # result used for that cycle's dispatches instead -- a `dev-models:`
    # edit in `reasona.yml` then reaches the very next cycle, not just a
    # fresh process launch. `None` (every pre-existing caller) keeps every
    # dispatch on the `resolved` snapshot, unchanged.
    resolve_models_fn=None,
    # The unit's PR when one is already open (a re-reviewed unit), else
    # `None`: a MUST_FIX filed under its URL is about the PR, which dev
    # cannot edit mid-cycle (`finding_adapter.demote_pr_meta_findings()`).
    open_pr_url: str | None = None,
    # An operator command that scans beside bugbot and compliance, run in
    # `workdir` each scan cycle. A failure is one MUST_FIX carrying its
    # output; dev's decline of it, or a fix that leaves the output as it
    # was, ends the loop with the failure in `CycleResult.accepted_failure`.
    command_scan: Callable[[Path], CommandCheck] | None = None,
) -> CycleResult:
    """develop -> review -> bug+compliance scan, worker.md-faithful.

    Assumes `dev`'s cycle-0 implementation already happened (this driver
    picks up at *Review cycles* -- `orchestrate.py`'s `_process_unit()`
    covers cycle-0 development and its own `$CI_FAST` gate before this
    driver is ever called, not the `completion_signals` mechanism worker.md
    used -- that mechanism was never ported, and was removed for good from
    `plan_compile.py` in an earlier parity pass; see `ci_gate.run_fast()`
    called from `orchestrate.py` for the real gate this docstring used to
    describe inaccurately).

    Each role dispatch is its own `reasona.agent.dispatch.run_role`
    call, so there is no server lifetime to manage here and no cleanup path
    to get wrong.

    **`workdir` vs `repo_workdir`.** `workdir` is this unit's own git
    worktree -- everything that has to run AGAINST this unit's actual code
    (role dispatch only) uses it. `repo_workdir` (aliased here as
    `log_workdir`) is the TOP-LEVEL target repo, used for `cycles_log`/
    `memory` (those are meant to accumulate across the WHOLE repo's
    history, across every PR unit that ever ran, not reset per unit, and
    `orchestrate.py` deletes a unit's worktree outright on a successful
    merge -- `worktree.remove_unit_worktree()`) AND for `resolve_prompt()`/
    `config_file.load_project()`: a unit's own worktree carries no
    `.reasona/reasona.yml`/`.reasona/prompts/` (§3.58), so reading it
    there would run on the defaults. Defaulting `repo_workdir` to
    `workdir` when not given keeps
    every caller that does not care about this distinction working
    exactly as before; production callers (`orchestrate.py`) must pass the
    real top-level repo or the exact loss this parameter exists to
    prevent happens again (see `cycles_log.record_dispatch()`'s own
    docstring for the incident).

    **`base_branch`.** The branch this unit's worktree was cut from
    (`orchestrate.py`'s own `base`, e.g. `"origin/main"`). Feeds
    `ci_gate.classify_change()` at a fix dispatch that has no
    `pre_fix_head` to diff from -- source vs markdown-only vs neither,
    computed from a live `git diff`, never cached (see `ci_gate.py`'s own
    module docstring). `None` (the default, kept for callers that do not
    care) then classifies as `"source"`, the `ci.fast`/`ci.full` behavior.

    **Resume (`plan_name` given).** `FixBudget`/
    `RecurrenceTracker`/`ConvergenceTracker` are checkpointed to
    `reasona.ledger` after every review/scan cycle -- a `git`/`gh`
    query can't re-derive them the way `final_phase.py` re-derives its own
    state, since they're pure in-memory bookkeeping with no external
    system of record. A resumed run restores them instead of starting a
    fresh `FixBudget()` at cycle 0, so a unit interrupted mid-review picks
    back up at its next cycle rather than repeating cycles it already
    spent budget on.

    `run_role_fn` is injectable purely for testing -- production callers
    never pass it.

    **`pr_index`/`pr_section`** -- the plan's `## PR <N>: <title>` prose for
    THIS unit (`plan_compile.PRUnit.section`), appended to every dispatched
    reviewer/scanner prompt via `_pr_unit_context_block()`. Every packaged
    prompt (`review.md` item 4, COMPLETENESS) instructs the role to
    "enumerate EVERY checklist item ... named in the plan's `## PR <N>:`
    section" -- without this, a reviewer running inside the unit's own
    worktree has no way to see that section at all (dev-ralf's worker reads
    it via `sed -n '<section_lines>p' "$plan_rel"` against a plan file path
    it was spawned with; this driver has no equivalent path to give a
    dispatched agent, so the section text is embedded directly instead --
    the same choice `plan_compile.py` already makes for the dev role's own
    cycle-0 step, `"description": u.section`).
    Omitting these two leaves the mandate that INCOMPLETE-MERGE (dev-ralf's
    own failure catalog, rationale.md) exists to prevent structurally
    unenforceable: the review prompt asks a question no dispatched agent
    can answer.

    **`pr_shared`** -- the shared sections the unit's manifest `shared:`
    declares (`PRUnit.shared`, §3.279), appended after the section. Read
    once, unlike `pr_section`: a unit's own edit to a shared section holds
    its merge (`plan_contract`'s other-heading row), so no fix widens it.

    **`plan_path`, when given, keeps `files`/`pr_section` LIVE across the
    whole cycle loop instead of frozen at the value this function was
    called with.** `orchestrate.run_plan()` parses the plan document
    exactly ONCE, at process start, into every unit's `UnitPlan.files`/
    `.section` -- the values this function receives as `files`/`pr_section`
    are that one-time snapshot. `compliance.md`'s own poc-scope check
    offers a fix a role can actually take when it flags an undeclared
    file: "add the file to THIS unit's manifest entry" -- but a fix commit
    that does exactly that, editing the plan document itself, could never
    reach the NEXT cycle's scope-check prompt, because the snapshot never
    refreshed. Observed live (a peer session's `target-repo`
    plan 52 PR 5): a dev fix correctly widened the plan's `files:` list on
    an escalated cycle, and the very next `compliance` dispatch flagged
    the identical three files as undeclared anyway, using a prompt
    trailer byte-identical to the one built before the fix -- burning both
    of this stage's escalations on a finding its own suggested remedy
    could never actually close. `_current_unit_manifest()` re-reads the
    plan document fresh from `workdir` (THIS unit's own worktree -- where
    a fix commit to it actually lands) at the top of every review/scan
    cycle below, falling back to `files`/`pr_section` whenever it cannot
    (no `plan_path`, the file unreadable, or the unit's own manifest entry
    no longer parses) rather than ever raising into the middle of a cycle.

    **`carried_budget`** -- used ONLY when `progress` is `None` (a fresh
    review/scan pass, not a resume). dev-ralf's own `BUDGET_STATE` file
    "is never reset mid-PR" (worker.md's *Fix budget accounting* /
    *Result block*: `sync_cycles`/`ship_cycles`/`final_phase_rounds` are
    all "cumulative, never reset") -- a unit's total fix-cycle spend is a
    hard ceiling for one whole INVOCATION, not per substantive-resync
    attempt. (Across invocations it resets -- `ledger.reset_allowances()`,
    which is a different question from this one: "per round" is what the
    invariant above is about.)
    `orchestrate.py`'s substantive-resync path forces review/scan to
    restart from scratch on a resolved conflict's new diff (a genuinely
    fresh `progress`), but passes the just-finished cycle's own `budget`
    back in here so the shared pool keeps draining across attempts instead
    of refilling to 16 on every resync -- see `docs/ARCHITECTURE.md` §3.23
    for the incident this closes (a reasona-only divergence from
    dev-ralf: clearing the whole ledger checkpoint to force a fresh review
    also reset the budget as a side effect, which dev-ralf's design never
    permits).
    """
    workdir = Path(workdir)
    log_workdir = Path(repo_workdir) if repo_workdir is not None else workdir
    rundir = Path(rundir)
    stage_name = stage_name or _slug(pr_title)

    # PR 4's `MODEL_UNAVAILABLE` classification only fires from a marker
    # match OR the SECOND CONSECUTIVE empty/unparseable dispatch on the
    # same role -- the latter needs a `DispatchTracker` that survives
    # across every dispatch this unit makes, not a fresh one per call
    # (`agent_dispatch.run_role()` builds a throwaway one when `tracker` is
    # omitted, so the streak could never advance past 1 and the "second
    # consecutive empty" trigger was unreachable on the real dispatch path).
    # Bound here, once, for the unit's whole review+scan life -- and ONLY
    # onto the real production `run_role`: a caller that already
    # substitutes its own `run_role_fn` (every test in this project) owns
    # its own dispatch behavior and never declared a `tracker` parameter.
    #
    # The streak KEY is `label or role` folded together with the dispatched
    # model's own `agent:model:effort` identity (`run_role()`'s own
    # `tracker_key` docstring), not the bare `label or role` alone --
    # `_dispatch_reviewer_set()` is the ONE loop both the FULL review
    # fan-out (`review_all`) and the BOUNDED recheck fan-out (`recheck_all`)
    # call, so a review cycle's first reviewer and a LATER recheck cycle's
    # first reviewer both dispatch under the bare label "reviewer" even
    # though they are two independently resolved models (`resolved
    # ["review"]` vs `resolved["recheck"]`). Keying purely by `label`/
    # `role` (as an earlier version of this wiring did) let an empty
    # dispatch from one and an empty dispatch from the other add up to one
    # shared streak and a false `MODEL_UNAVAILABLE`, blaming whichever
    # model happened to run second. The model identity is folded in HERE,
    # not by changing what `label` itself is -- every file name,
    # `RoleRunResult.role`, and `cycles.jsonl` row still keys off the bare
    # `label`/`role` exactly as before; only the streak identity changes.
    if run_role_fn is run_role:
        _tracker = agent_dispatch.DispatchTracker()

        def run_role_fn(
            *, workdir, role, title, prompt, model, rundir, cycle,
            phase="main", name_scope=None, index=None, suffix=(),
            scope="large", label=None, files=None,
        ):
            key = label or role
            return run_role(
                workdir=workdir, role=role, title=title, prompt=prompt, model=model,
                rundir=rundir, cycle=cycle, scope=scope, label=label, files=files,
                phase=phase, name_scope=name_scope, index=index, suffix=suffix,
                tracker=_tracker,
                tracker_key=f"{key}:{model.adapter}:{model.model}:{model.effort}",
                plan_name=plan_name, stage_name=stage_name, repo_workdir=log_workdir,
                session_index=_session_index_for(label, role),
            )

    # B-5: the COMMAND STRINGS are resolved ONCE per cycle, not per fix
    # dispatch -- a plain read of two small YAML files, cheap enough that
    # re-resolving it per dispatch would only be waste, not a correctness
    # concern either way. Read from `log_workdir` (the top-level repo), not
    # `workdir` (this unit's own worktree) -- `ci: fast:` is a repo-wide
    # operator setting, and the worktree carries no `.reasona/reasona.yml`
    # (§3.58). `ci.doc` substitutes for `ci.fast` on a markdown-only
    # unit, never falling back to `ci_fast_command` when `ci.doc` itself is
    # unconfigured -- see `ci_gate.classify_change()`'s own docstring. WHICH
    # of the two commands actually runs is decided per fix dispatch, not
    # here -- `_run_dev_fix()` itself calls `ci_gate.classify_change(workdir,
    # pre_fix_head)` fresh, AFTER its own fix dispatch commits, never cached
    # across cycles (a fix cycle can add a source file to what started as a
    # markdown-only diff, and classifying before that commit would miss it
    # entirely -- see `_run_dev_fix()`'s own docstring).
    ci_fast_command = config_file.resolve_ci_command(
        "fast", config_file.load_project(log_workdir), config_file.load_global(),
    )
    ci_doc_command = config_file.resolve_ci_command(
        "doc", config_file.load_project(log_workdir), config_file.load_global(),
    )
    # Not a gate: run before `fast` and folded into the fix commit, so the
    # one class of failure a command can clear never costs a fix round.
    ci_format_command = config_file.resolve_ci_command(
        "format", config_file.load_project(log_workdir), config_file.load_global(),
    )
    if skip := ci_gate.checks_skip(ci_gate.CiScope.BEFORE_PR, log_workdir):
        console.report(pr_title, f"review/scan fix CI skipped by {skip}")
        ci_fast_command = ci_doc_command = ci_format_command = None

    progress = ledger.load_progress(log_workdir, plan_name, stage_name) if plan_name else None

    recurrence = _recurrence_from_progress(progress, files=files, section=pr_section)
    # ONE shared pool across review, scan, final, sync and ship -- worker.md
    # -> *Fix budget*: "review, scan, /gh-pr retries, final-audit, sync, ship
    # fixes are ALL drawn from the same pool." `FixBudget` already tracks all
    # five stages' per-stage caps plus one shared `total_used`; the review
    # and scan loops below both spend against the SAME instance, not two
    # separate `FixBudget()`s, so `MAX_TOTAL_FIX_CYCLES` actually bounds the
    # whole PR the way it is documented to (previously: a `review_budget`
    # that was never merged into `scan_budget` meant the real ceiling was
    # review's 8 cycles PLUS whatever scan/final/sync/ship's own 16-cycle
    # pool spent, up to 24).
    # Every allowance below is read by KEY PRESENCE, never by `if progress`
    # alone. A checkpoint can legitimately carry the position keys and none
    # of these: `ledger.reset_allowances()` deletes exactly this set at the
    # top of a re-run, and the dict it leaves is still truthy -- phase,
    # cycle and route survive, which is the point of it. An `if progress`
    # guard reads that as "a complete checkpoint" and subscripts a key that
    # is not there, which crashed the first unit of every re-run with
    # `KeyError: 'budget'` (target-repo plan 56 PR-5). Absent and
    # zero mean the same thing here, so each falls to the SAME default its
    # no-checkpoint branch already used.
    resumed = progress or {}
    budget = (
        FixBudget.from_dict(resumed["budget"]) if "budget" in resumed
        else (carried_budget or FixBudget())
    )
    review_convergence = ConvergenceTracker.from_dict(resumed.get("review_convergence") or {})
    scan_convergence = ConvergenceTracker.from_dict(resumed.get("scan_convergence") or {})
    # Carried across cycles, reset the moment a stage produces a conclusive
    # result. Passing a literal 0 (as this did) makes `evaluate`'s
    # INCONCLUSIVE branch unable to ever reach its own cap.
    review_inconclusive = resumed.get("review_inconclusive", 0)
    scan_inconclusive = resumed.get("scan_inconclusive", 0)
    role_results: list[RoleRunResult] = []

    def _checkpoint(**kw) -> None:
        if plan_name:
            ledger.save_progress(log_workdir, plan_name, stage_name, kw)

    def _log(stage: str, cycle: int, result: RoleRunResult, model: ResolvedModel) -> None:
        cycles_log.record_dispatch(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            stage=stage, cycle=cycle,
            role=result.role, model=model,
            result=result.review_result, error_detail=result.error_detail,
            session_id=result.session_id or None,
            fix_account=result.fix_account,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            started_at=result.started_at, timed_out=result.timed_out,
            ci_discard_log=result.ci_discard_log, ci_fail_log=result.ci_fail_log,
        )

    def _skip_at_capacity(stage: str, cycle: int, abort: ModelUnavailableAbort, answered: int, of: int) -> None:
        """Record a role `_dispatch_batch()` left out: its failed dispatch
        like any other, one console line, and the unit's ledger for the
        closing report (`plan_report.skipped_roles()`)."""
        role_results.append(abort.result)
        _log(stage, cycle, abort.result, abort.model)
        spec = f"{abort.model.adapter}:{abort.model.model}:{abort.model.effort}"
        console.report(
            stage_name or pr_title,
            f"{stage} cycle {cycle}: {abort.result.role} ({spec}) still at capacity after its retries "
            f"-- going on with {answered} of {of}",
        )
        if plan_name and stage_name:
            ledger.record_skipped_role(log_workdir, plan_name, stage_name, {
                "stage": stage, "cycle": cycle, "role": abort.result.role, "model": spec, "reason": abort.reason,
            })

    def _demote_pr_meta(stage: str, cycle: int, result: ReviewResult) -> ReviewResult:
        """`result`, with a MUST_FIX filed under this unit's PR reclassified
        ADVISORY -- dev cannot edit the PR here, whether it is not yet
        created or already open; `final_phase.py`'s own final-audit gate
        checks and edits it. Reported on this stage's own console line."""
        demoted_result, demoted = demote_pr_meta_findings(result, pr_url=open_pr_url or "")
        if demoted:
            why = (
                f"{open_pr_url} is edited only in the final stage" if open_pr_url
                else "no PR exists yet to check it against"
            )
            console.report(
                stage_name or pr_title,
                f"{stage} cycle {cycle}: demoted {len(demoted)} PR-metadata MUST_FIX to ADVISORY -- {why}",
            )
        return demoted_result

    def _plan_path_relative() -> str | None:
        if not plan_path:
            return None
        try:
            return str(Path(plan_path).resolve().relative_to(Path(log_workdir).resolve()))
        except (OSError, ValueError):
            return None

    # Doc references this unit's reviewers accepted as records
    # (`_judge_record_claims()`), kept like the plan's `kept_references`.
    agent_kept: dict[str, list[str]] = (
        ledger.read_agent_kept_references(log_workdir, plan_name, stage_name) if plan_name else {}
    )
    # `(path, line)` -> `References.broken` entry, for this cycle's
    # synthetic doc-move findings (`_add_doc_move_findings()`).
    doc_move_entries: dict[tuple[str, int], str] = {}
    # Broken entries dev declined as records, with dev's reason, for the
    # next review cycle's reviewers to judge -- once each.
    record_claims: dict[str, str] = {}
    judged_claims: set[str] = set()

    def _plan_units() -> list[plan_compile.PRUnit]:
        plan_rel = _plan_path_relative()
        if not (plan_rel and base_branch):
            return []
        return _base_plan_units(workdir=Path(workdir), base_branch=base_branch, plan_rel=plan_rel)

    def _doc_move_references(units: list[plan_compile.PRUnit]) -> dict[str, doc_move_check.References]:
        """Each doc this unit's own diff (`base_branch`..HEAD) removed
        content from, deleted, or renamed away, and what the lines outside
        `files:` that name it point at (`doc_move_check.check_diff()`). Read
        once per review cycle, from the tree its reviewers see. A renamed
        doc's old path is no changed file (`ci_gate.changed_files()` reports
        the new one), so a declared doc missing from the tree is read too.
        `base_branch=None` (a caller that never gave one) has no diff to
        read."""
        if not base_branch:
            return {}
        touched = ci_gate.changed_files(Path(workdir), base_branch)
        later = doc_move_check.successors(units, pr_index) if pr_index else []
        own = next((u for u in units if u.index == pr_index), None)
        kept = doc_move_check.merge_kept(own.kept_references if own else {}, agent_kept)
        return {
            doc: doc_move_check.check_diff(
                files, workdir, base_branch, doc, plan_path=_plan_path_relative(), successors=later, kept=kept,
            )
            for doc in files
            if not (Path(workdir) / doc).exists()
            or (doc in touched and doc_move_check.diff_removes_content(workdir, base_branch, doc))
        }

    def _save_handed(refs: dict[str, doc_move_check.References]) -> None:
        """This cycle's `References.handed`, per assignee then doc, for the
        unit each was handed to (`_received_references()`)."""
        handed: dict[str, dict[str, dict[str, list[str]]]] = {}
        for doc, r in sorted(refs.items()):
            for assignee, h in r.handed.items():
                handed.setdefault(assignee, {})[doc] = {"broken": h.broken, "prose": h.prose, "gone": h.gone}
        ledger.save_handed_references(log_workdir, plan_name, stage_name, handed)

    def _received_references(units: list[plan_compile.PRUnit]) -> list[tuple[str, str, doc_move_check.Handover]]:
        """`(from index, doc, Handover)` for each doc an earlier unit of this
        plan handed lines of to this one, as that unit last recorded them."""
        if not (plan_name and pr_index):
            return []
        received = []
        for unit in units:
            handed = ledger.read_handed_references(log_workdir, plan_name, plan_compile._stage_name(unit.index))
            for doc, h in sorted(handed.get(pr_index, {}).items()):
                received.append((unit.index, doc, doc_move_check.Handover(
                    broken=h.get("broken", []), prose=h.get("prose", []), gone=h.get("gone", []),
                )))
        return received

    def _doc_move_context(
        refs: dict[str, doc_move_check.References], received: list[tuple[str, str, doc_move_check.Handover]],
    ) -> str:
        """The review prompt's note on lines that name a doc a heading left
        by path alone. No check can tell whether `the procedure
        docs/deployment.md` means the moved content (project-e plan 60 PR 6), so
        the reviewers judge it, and a MUST_FIX of theirs takes the ordinary
        gate. A line handed to a later unit is that unit's reviewers' to
        judge, so its lines are shown there; here only which unit takes
        each file is, so a reviewer finding one on their own does not raise
        it (project-e plan 64 PR 16: the reviewer never told raised 47). A line
        the plan keeps as a record is shown so a reviewer does not raise
        it."""
        assigned = sorted({
            (entry.split(":", 1)[0], assignee)
            for r in refs.values() for assignee, h in r.handed.items() for entry in h.broken + h.prose
        })
        kept = [
            f"- `{doc}`\n" + "\n".join(f"  {line}" for line in r.kept)
            for doc, r in sorted(refs.items()) if r.kept
        ]
        blocks = [
            f"- `{doc}`\n" + "\n".join(f"  {line}" for line in r.prose)
            for doc, r in sorted(refs.items()) if r.prose
        ]
        deleted = [
            f"- `{doc}`\n" + "\n".join(f"  {line}" for line in r.deleted)
            for doc, r in sorted(refs.items()) if r.deleted
        ]
        handed = [
            f"- `{doc}` (from PR {source})\n" + "\n".join(f"  {line}" for line in h.prose)
            for source, doc, h in received if h.prose
        ]
        note = ""
        if blocks:
            note += (
                "\n\n---\n"
                "This PR's diff removed headings from the docs below. The lines under each sit outside "
                "this PR's files: and name the doc by path alone. If one directs a reader to content this "
                "PR moved or removed, raise a MUST_FIX at that line's file and line. One that records an "
                "earlier state, such as a defect's evidence or a move's history, stays as written: at most "
                "an ADVISORY. No later PR that depends on this one declares these files, so a line that "
                "needs fixing is this PR's whatever the plan's prose says about another PR: the fix adds "
                "its file to this PR's own files: entry.\n\n"
                + "\n".join(blocks) + "\n"
            )
        if deleted:
            note += (
                "\n\n---\n"
                "This PR's diff deleted or renamed the docs below. The lines under each sit outside this "
                "PR's files: and still name the doc's old path. If one directs a reader to that doc or its "
                "content, raise a MUST_FIX at that line's file and line. One that records an earlier "
                "state, such as a changelog entry, a defect's evidence or a move's history, stays as "
                "written: at most an ADVISORY. No later PR that depends on this one declares these files, "
                "so a line that needs fixing is this PR's whatever the plan's prose says about another "
                "PR: the fix adds its file to this PR's own files: entry.\n\n"
                + "\n".join(deleted) + "\n"
            )
        if handed:
            note += (
                "\n\n---\n"
                "An earlier PR of this plan removed headings from the docs below and left these lines, "
                "in this PR's files:, to this PR. They name the doc by path alone, and their line numbers "
                "are as that PR read them. If one directs a reader to content that PR moved or removed, "
                "raise a MUST_FIX at that line's file and line. One that records an earlier state, such as "
                "a defect's evidence or a move's history, stays as written: at most an ADVISORY.\n\n"
                + "\n".join(handed) + "\n"
            )
        if assigned:
            note += (
                "\n\n---\n"
                "This PR's diff removed headings that lines in the files below still point at. The plan "
                "gives each file to a later PR that depends on this one, and that PR fixes the lines: do "
                "not raise them here.\n\n"
                + "\n".join(f"- `{rel}` -> PR {assignee}" for rel, assignee in assigned) + "\n"
            )
        if record_claims:
            note += (
                "\n\n---\n"
                "This PR's diff removed the headings these lines point at, and dev declined these lines as "
                "records, giving the reason after each. A line that records an earlier state, such as a "
                "defect's evidence or a move's history, is kept as written: raise nothing for it. A line "
                "that tells a reader where content is now is not a record: raise a MUST_FIX at its file "
                "and line.\n\n"
                + "\n".join(f"- {entry}\n  dev: {reason}" for entry, reason in sorted(record_claims.items()))
                + "\n"
            )
        if kept:
            note += (
                "\n\n---\n"
                "This PR's diff removed the headings these lines point at, and the plan keeps them as they "
                "are (this PR's kept_references): each cites the old heading as a record, such as a defect's "
                "evidence or a move's history, and repointing it would falsify that record. Do not raise "
                "them.\n\n"
                + "\n".join(kept) + "\n"
            )
        return note

    def _add_doc_move_findings(
        cycle: int, result: ReviewResult, refs: dict[str, doc_move_check.References],
        received: list[tuple[str, str, doc_move_check.Handover]],
    ) -> ReviewResult:
        """`result`, plus one MUST_FIX per doc whose heading, section number
        or anchor this unit's diff removed while a line outside `files:`
        still points at it (`References.broken`). A fact, not a guess: the
        target was there at the merge base and is not now, so repointing the
        line always clears it, and the gate treats it like any finding.
        A line whose target was already gone before the PR (`stale`) is not
        this unit's to fix and is not raised; the closing report lists it
        (`ledger.save_stale_references()`). A line a later unit declares is
        handed to it (`References.handed`), and raised here instead when an
        earlier unit handed it to this one and it still points at a removed
        target (`doc_move_check.still_dangling()`)."""
        # One finding per broken line, at that line, so dev's account can
        # decline a single line as a record (`_record_claims_from()`).
        doc_move_entries.clear()
        messages: list[tuple[str, int | None, str]] = []
        for doc, r in sorted(refs.items()):
            for entry in r.broken:
                rel, number, _ = doc_move_check.entry_location(entry)
                doc_move_entries[(rel, number)] = entry
                messages.append((rel, number, doc_move_check.broken_message(pr_title, doc, [entry])))
        for source, doc, h in received:
            dangling = doc_move_check.still_dangling(
                workdir, doc, h.gone, files or [], plan_path=_plan_path_relative(),
            )
            if dangling:
                messages.append(
                    (doc, None, doc_move_check.handed_message(pr_title, f"PR {source}", doc, dangling)),
                )
        new_findings = [
            Finding(
                disposition=Disposition.MUST_FIX, severity=Severity.MEDIUM, path=path, line=line,
                symbol=None, note=message, raw=message,
            )
            for path, line, message in messages
        ]
        if not new_findings:
            return result
        console.report(
            stage_name or pr_title,
            f"{cycle}: {len(new_findings)} doc-move finding(s) -- a line still points at a heading "
            "this PR's diff, or one it took lines over from, removed",
        )
        return replace(result, findings=result.findings + new_findings)

    def _record_claims_from(
        must_fix: list[Finding], account: list[fix_account.AccountLine],
    ) -> dict[str, str]:
        """The synthetic broken lines in `must_fix` dev declined with a
        reason, entry -> reason, minus those already judged. Dev may always
        repoint a broken line, so the only reason to decline one is that it
        is a record; the reviewers judge that (`_judge_record_claims()`)."""
        claims = {}
        for f in must_fix:
            entry = doc_move_entries.get((f.path, f.line)) if f.line is not None else None
            if entry is None or entry in judged_claims or not fix_account.declined_finding(f, must_fix, account):
                continue
            claims[entry] = next(
                (ln.reason for ln in fix_account.declined_lines(account) if f.path in ln.paths), "",
            )
        return claims

    def _judge_record_claims(dispatched: list[tuple[RoleRunResult, ResolvedModel]]) -> bool:
        """Keep each claimed line no reviewer raised a MUST_FIX in its file
        for, when every reviewer answered (project-e plan 64 PR 20: dev and both
        reviewers agreed two backlog lines were records, and only a human
        could exempt them). Whether any line was kept."""
        claims = dict(record_claims)
        record_claims.clear()
        judged_claims.update(claims)
        if not claims or any(r.review_result.role_status is not RoleStatus.COMPLETE for r, _ in dispatched):
            return False
        raised = {f.path for r, _ in dispatched for f in r.review_result.must_fix}
        accepted = {}
        for entry in claims:
            rel, _, gone = doc_move_check.entry_location(entry)
            if rel not in raised:
                accepted.setdefault(rel, []).extend(gone)
        if not accepted:
            return False
        agent_kept.update(doc_move_check.merge_kept(agent_kept, accepted))
        if plan_name:
            ledger.save_agent_kept_references(log_workdir, plan_name, stage_name, agent_kept)
        console.report(
            stage_name or pr_title,
            f"doc references kept as records by reviewer agreement: {doc_move_check.merge_kept(accepted)}",
        )
        return True

    def _log_decision(stage: str, cycle: int, decision) -> None:
        cycles_log.record_decision(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            stage=stage, cycle=cycle,
            action=decision.action, reason=decision.reason,
            escalated_model=decision.escalated_model,
            escalation_trigger=decision.escalation_trigger,
            evidence=decision.evidence,
        )

    # Resolved once -- the profile's own criteria text never changes
    # mid-run. `pr_context_block` (this unit's `files`/`section`) is
    # rebuilt and re-appended FRESH at the top of every cycle below instead
    # of concatenated here once -- see `_current_unit_manifest()`'s own
    # docstring for why a one-time snapshot cannot be trusted.
    review_profile_base = resolve_prompt("review", profile=profile, workdir=log_workdir)
    if review_profile_base is None:
        return CycleResult(
            verdict="ABORT", stage="review",
            reason=_missing_prompt_reason("review", profile, log_workdir),
        )
    # Absent `recheck.md` is not fatal -- it only means every cycle stays
    # FULL, which is the pre-existing behaviour. A profile opts into the
    # cheaper path by shipping the file, and never silently gets a bounded
    # review it did not define the contract for.
    recheck_profile_base = resolve_prompt("recheck", profile=profile, workdir=log_workdir)

    # A checkpoint written under a contract the plan has since rewritten
    # keeps what it spent but not where it stood: the review it would resume
    # past judged the old section, so review starts again, FULL.
    #
    # Re-read live BEFORE that comparison, not just inside the loop below:
    # the stored `manifest_fingerprint` was itself written from a live
    # `_current_unit_manifest()` read taken when the checkpoint was written
    # (`_snapshot()` below), so comparing it against the caller's one-time
    # `files`/`pr_section` snapshot instead reports a contract change that
    # never happened from the worktree's own point of view whenever a fix
    # commit widened this unit's manifest entry before this run started.
    # Observed live: docs/plans/07-contract-gate.md's own PR 1 restarted
    # review FULL on every resumed run after its first poc-scope fix
    # widened `files:`, even though nothing had changed since the
    # checkpoint that fix commit itself produced.
    files, pr_section = _current_unit_manifest(
        workdir=workdir, log_workdir=log_workdir, plan_path=plan_path, pr_index=pr_index,
        stage_name=stage_name, base_branch=base_branch,
        fallback_files=files, fallback_section=pr_section,
    )
    contract_changed = _manifest_changed(progress, files=files, section=pr_section)
    if contract_changed:
        console.report(pr_title, "plan contract changed since the last checkpoint -- review restarts FULL")
    resuming_into_scan = bool(progress) and progress.get("phase") == "scan" and not contract_changed

    # The operator's own configured review fan-out size -- constant for the
    # unit's whole life, unlike `dispatched`'s per-cycle count below.
    # `_record_reviewer_set()` compares every review-stage cycle's actual
    # dispatch count against THIS, so a BOUNDED cycle's smaller
    # `recheck_all` fan-out is distinguishable in `cycles.jsonl` from a
    # FULL cycle's complete `review_all` one.
    resolved_review_count = len(resolved.get("review_all") or [resolved["review"]])
    # Which stage a `ModelUnavailableAbort` interrupted -- the exception
    # itself carries no stage, since `run_role()` (where it is raised) has
    # no notion of review vs. scan. Flipped to "scan" once the review loop
    # below finishes cleanly; read only by the `except` clause at the end
    # of this `try`.
    stage_at_abort = "review"
    review_cycles_used = 0

    def _snapshot(*, phase: str, review_cycle: int, route: str | None, pending_confirm: list[Finding],
                  scan_cycle: int, scope_suffix: str) -> None:
        # Fingerprinted from a read taken NOW, not the one at the top of
        # this cycle: a fix in this cycle may have widened this unit's own
        # `files:`, and a resume compares against a live read. project-e plan 66
        # PR 22 and PR 14 stopped right after such a fix and resumed into a
        # contract change nobody made -- review restarted FULL, PR 14 from
        # scan back to review.
        live_files, live_section = _current_unit_manifest(
            workdir=workdir, log_workdir=log_workdir, plan_path=plan_path, pr_index=pr_index,
            stage_name=stage_name, base_branch=base_branch,
            fallback_files=files, fallback_section=pr_section,
        )
        _checkpoint(
            phase=phase, review_cycle=review_cycle, route=route,
            pending_confirm=[f.to_dict() for f in pending_confirm],
            scan_cycle=scan_cycle, scope_suffix=scope_suffix,
            budget=budget.to_dict(),
            review_convergence=review_convergence.to_dict(), scan_convergence=scan_convergence.to_dict(),
            review_inconclusive=review_inconclusive, scan_inconclusive=scan_inconclusive,
            recurrence=recurrence.to_dict(),
            manifest_fingerprint=_manifest_fingerprint(live_files, live_section),
        )

    try:
        # --- Review cycles, max 8 -- worker.md -> *Develop & review* ---
        # `while not resuming_into_scan` -- when resuming into the scan
        # phase, review already reached a "pass" decision in the
        # interrupted run (that's the only way `phase` ever advances past
        # "review", see the checkpoint right after this loop), so the body
        # never executes even once and `cycle` stays at its restored value.
        # Re-running review would just re-spend cycles it already spent.
        # `role_results` stays empty for this phase on that path: the
        # review phase's own `RoleRunResult`s live in the interrupted run's
        # (lost) return value, not reconstructed here -- `CycleResult.
        # role_results` is informational (nothing downstream gates on it),
        # so an incomplete list on a resumed run is a real but
        # non-correctness-affecting gap, not silently pretended otherwise.
        # The previous cycle's fix, kept only so `_discard_notice()` can tell
        # this cycle's dispatch that CI reverted it; its uncommitted paths are
        # carried separately below. Per RUN, not per resume:
        # a resumed run restarts from the checkpoint and the interrupted
        # run's last fix is not in it. The measured case (five cycles inside
        # one run) is covered; a discard straddling a resume is not, and
        # persisting it would mean a `progress` schema field for a hint.
        last_review_fix: RoleRunResult | None = None
        # The three facts `cycle_gate.evaluate()` needs to tell "this
        # finding survived an escalated fix" from "no fix ever reached the
        # tree this verdict re-reads". `final_phase.run_final_audit()` has
        # supplied them since it hit the problem; this loop never did, so
        # five cycles whose every fix was reverted read as five survived
        # escalations and ended the unit `stop-the-world` (issue #33).
        # `landed` starts True: cycle 1 follows no fix at all, so there is
        # nothing for it to have failed to change.
        review_fix_landed = True
        review_discarded: str | None = None
        review_discard_retry_used = False
        # What the last fix left uncommitted, and whether the one named retry
        # for it is spent -- see `cycle_gate.evaluate()`'s
        # `last_fix_uncommitted`.
        review_uncommitted: tuple[str, ...] = ()
        review_uncommitted_retry_used = False
        # Dev's own account of the last fix dispatch, against the findings
        # it was dispatched for -- `cycle_gate.evaluate()`'s
        # `all_settled_by_account`. Never gates on its own say-so
        # (`fix_account`'s own module docstring); it only decides whether a
        # bounded reviewer reconfirmation is offered before the plain no-op
        # fail. Recomputed after every fix dispatch regardless of whether
        # it landed: a stale account from a fix cycle back would otherwise
        # outlive the fix it described, but the guard below only ever
        # reads this when `review_fix_landed` is False anyway.
        review_settled_account: list[fix_account.AccountLine] = []
        review_settled_retry_used = False
        # `cycle_gate.evaluate()`'s `unseen_findings` bound.
        review_unseen_retry_used = False
        # Set the cycle a `recheck_settled` decision fires, consumed by
        # the VERY NEXT cycle's own review dispatch (below) and cleared
        # right after -- never persists across a resume, which is fine: a
        # resumed run simply re-tries the ordinary no-op fail instead of
        # replaying the one-time addendum, rather than risking a stale
        # reconfirmation prompt surviving into an unrelated cycle.
        settled_addendum = ""
        # `(session-store role, dispatched RoleRunResult.role)` pairs --
        # e.g. `("review", "reviewer")` vs `("recheck", "reviewer")` -- that
        # already spent their one session retry this STAGE -- role
        # granularity lives here, not in `evaluate()`, because `merge()`
        # collapses the whole reviewer batch into one result before
        # `evaluate()` ever sees it (`cycle_gate.evaluate()`'s own
        # `session_retry_used` docstring). The session-store role is part of
        # the key because a FULL review cycle and a LATER bounded recheck
        # cycle both dispatch their first reviewer under the same bare
        # label `"reviewer"` even though they resolve two independent
        # sessions (`resolve_unit_session()`'s own `role="review"` vs
        # `role="recheck"`) -- the bare label alone would collide the two.
        # Per stage and in-process only, exactly like
        # `review_discard_retry_used` above -- a driver resume refills the
        # allowance.
        review_session_lost_retried: set[tuple[str, str]] = set()
        cycle = progress["review_cycle"] if (progress and not resuming_into_scan) else 0
        restore_route = bool(progress) and not resuming_into_scan and not contract_changed
        # Whether `route` was read from a fix's diff. Its "FULL" default is
        # not: before cycle 1's fix, and on a resume that dropped the stored
        # route because the plan contract changed (project-e plan 66 PR 11), the
        # review is full with no fix behind it. A checkpoint written before
        # any fix stores no route (None), so a resume tells the two apart.
        stored_route = progress["route"] if restore_route else None
        route = stored_route or "FULL"
        route_from_fix = stored_route is not None
        pending_confirm: list[Finding] = (
            [Finding.from_dict(f) for f in progress["pending_confirm"]] if restore_route else []
        )
        while not resuming_into_scan:
            cycle += 1
            # Checked at the same point `dev_limits` is re-resolved, for the
            # same reason: a `reasona stop` issued mid-run must reach
            # the very next cycle, not just a fresh process launch. Only
            # meaningful with `plan_name` (the ledger's own namespace) --
            # never fires for a caller that never opted into ledger-scoped
            # resume at all. `STOPPED` is a genuinely new key/checkpoint,
            # not the "in-progress" `INCONCLUSIVE` retry cases handle -- it
            # reports the last COMPLETED cycle count (`cycle - 1`; this
            # cycle itself never dispatched anything), and `orchestrate.py`
            # maps it to a `stopped` unit outcome, not `blocked`/`failed`.
            # A `--after-pr`-scoped request (non-empty `targets`) is not
            # for this loop -- only `run_plan()`'s own unit-boundary check
            # knows whether THIS unit is inside that closure, so a scoped
            # request is left untouched here for that check to consume.
            if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
                console.report(
                    stage_name or pr_title,
                    f"stop honored -- stopping before review cycle {cycle} (after {cycle - 1} completed)",
                )
                return CycleResult(
                    verdict="STOPPED", stage="review",
                    reason="stop requested -- resume with a plain re-run",
                    review_cycles=cycle - 1, role_results=role_results,
                )
            # Re-resolved every cycle, not once before the loop (unlike
            # `ci_fast_command`/`ci_doc_command` above) -- these are the
            # values `evaluate()` weighs to decide whether THIS cycle even
            # gets to run, so an operator editing `reasona.yml`'s
            # `dev-limits:` mid-run (raising a stage cap on a PR about to
            # hit it, say) must take effect on the very next cycle, not
            # only on a fresh process launch.
            dev_limits = config_file.resolve_limits(
                config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
            )
            # Same reasoning, same place, for `dev-models:` -- `resolved`
            # stays the caller's one-time snapshot; `models` is this
            # cycle's fresh read when the caller opted in, else the same
            # snapshot (`resolve_models_fn is None`, every pre-existing
            # caller).
            models = resolve_models_fn() if resolve_models_fn is not None else resolved
            # Re-derived every cycle -- see `_current_unit_manifest()`'s
            # own docstring: a fix commit that widens THIS unit's manifest
            # entry (compliance's own suggested remedy for a poc-scope
            # MUST_FIX) must reach the very next cycle's scope-check
            # prompt, not stay pinned to the snapshot this function was
            # called with.
            files, pr_section = _current_unit_manifest(
                workdir=workdir, log_workdir=log_workdir, plan_path=plan_path, pr_index=pr_index,
                stage_name=stage_name, base_branch=base_branch,
                fallback_files=files, fallback_section=pr_section,
            )
            pr_context_block = _pr_unit_context_block(
                pr_index=pr_index, pr_title=pr_title, workdir=workdir, section=pr_section, files=files,
                shared=pr_shared,
            )
            # Priors derived from THIS repo's own recorded review history,
            # scoped to the files this unit CURRENTLY declares. Re-derived
            # alongside `files` above, not once before the loop -- a file a
            # fix newly declared should surface its own prior history too,
            # not just reach the scope-check trailer with none.
            memory_block = memory.render_for_prompt(memory.select(log_workdir, files or []))
            plan_units = _plan_units()
            doc_refs = _doc_move_references(plan_units)
            doc_received = _received_references(plan_units)
            if plan_name:
                ledger.save_stale_references(
                    log_workdir, plan_name, stage_name, {doc: r.stale for doc, r in doc_refs.items() if r.stale},
                )
                _save_handed(doc_refs)
            review_profile_prompt = (
                review_profile_base + memory_block + pr_context_block + _doc_move_context(doc_refs, doc_received)
                + settled_addendum
            )
            # A reconfirmation runs FULL: only the full review prompt carries
            # the addendum.
            reconfirming = bool(settled_addendum)
            settled_addendum = ""  # consumed for exactly this one cycle
            recheck_profile_prompt = (
                recheck_profile_base + pr_context_block if recheck_profile_base is not None else None
            )
            bounded = (
                route == "BOUNDED" and recheck_profile_prompt is not None and not reconfirming
                and not record_claims  # only the full review prompt carries the claims
            )
            # BOUNDED recheck reviewers only CONFIRM already-identified
            # findings rather than hunting for new ones, so there is no
            # cross-reviewer signal to observe on that route even though
            # `recheck_all` (>=1 reviewer) does fan out.
            convergent: set[str] = set()
            scope_exceeded = False
            _reviewer_count = len(models.get("recheck_all") or [models["recheck"]]) if bounded \
                else len(models.get("review_all") or [models["review"]])
            console.report(
                stage_name or pr_title,
                f"review: dispatching cycle {cycle} "
                f"({'BOUNDED' if bounded else 'FULL'}, {_reviewer_count} reviewer(s))",
            )
            if bounded:
                # The cheap bounded re-check exists to re-confirm a small,
                # already-identified set of findings cheaply, not to re-open
                # full independent review -- `recheck_all` (>=1, `multi-roles`
                # decided (ii)) is normally shorter than `review_all`, and a
                # single configured recheck reviewer degenerates to today's
                # one dispatch automatically.
                rechecks = models.get("recheck_all") or [models["recheck"]]
                # One snapshot/check pair for the WHOLE recheck batch --
                # every reviewer `_dispatch_reviewer_set()` dispatches plus
                # its own evidence-correction re-queries -- not one per
                # dispatch inside it (`worktree_guard`/PR 10). `enforce()`
                # runs in `finally` -- `_dispatch_reviewer_set()` can raise
                # `ModelUnavailableAbort` partway through a multi-reviewer
                # fan-out (one reviewer already dispatched and possibly
                # wrote to the worktree, the next one hard-blocked), and the
                # revert must still happen on that path, not only when the
                # batch returns normally.
                guard_before = worktree_guard.capture(workdir)
                dispatched: list[tuple[RoleRunResult, ResolvedModel]] = []
                correction_results: list[RoleRunResult] = []
                try:
                    dispatched, correction_results = _dispatch_reviewer_set(
                        workdir=workdir, pr_title=pr_title,
                        prompt=_build_recheck_prompt(recheck_profile_prompt, pending_confirm),
                        models=rechecks, title_suffix="recheck",
                        rundir=rundir, cycle=cycle, run_role_fn=run_role_fn,
                        log_fn=lambda r, m: _log("review", cycle, r, m),
                        skip_fn=lambda abort, n, of: _skip_at_capacity("review", cycle, abort, n, of),
                    )
                finally:
                    guard_result = worktree_guard.enforce(workdir=workdir, before=guard_before)
                    if guard_result.violated:
                        _mark_guard_tripped(
                            [r for r, _ in dispatched] + correction_results, guard_result.detail,
                        )
                role_results.extend(correction_results)
                for r, m in dispatched:
                    role_results.append(r)
                    _log("review", cycle, r, m)
                _record_reviewer_set(
                    workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                    cycle=cycle, dispatched_count=len(dispatched), resolved_count=resolved_review_count,
                )
                result = RoleRunResult(
                    role="review", cycle=cycle,
                    review_result=_add_doc_move_findings(
                        cycle, _demote_pr_meta("review", cycle, merge(*(r.review_result for r, _ in dispatched))),
                        doc_refs, doc_received,
                    ),
                    raw_output_path=dispatched[0][0].raw_output_path,
                )
            else:
                # FULL route: every reviewer in `resolved["review_all"]`
                # (>=1, `--review` is dev-ralf's one repeatable role flag)
                # dispatches against the SAME prompt, CONCURRENTLY (PR 9;
                # `_dispatch_reviewer_set()` fans them out through a thread
                # pool and waits for the whole batch before returning) --
                # the same "several roles, one merged verdict" shape the scan
                # cycle already uses for bugbot+compliance, just applied to
                # independent reviewers instead of distinct roles. An `ocr`
                # reviewer (an ordinary `review_all` element whose adapter is
                # `"ocr"`, from a `,ocr` marker the operator wrote) joins the
                # same fan-out as one more dispatch, per adapters/ocr.py's own
                # design ("run OCR as an ADDITIONAL reviewer beside the
                # primary one, merging both verdicts through
                # finding_adapter.merge") -- no special case needed for it.
                reviewers = models.get("review_all") or [models["review"]]
                # One snapshot/check pair for the WHOLE initial reviewer
                # batch (every `review_all` reviewer plus its own
                # evidence-correction re-queries), not one per dispatch
                # inside it (`worktree_guard`/PR 10). `enforce()` runs in
                # `finally` -- see the recheck branch above for why: a
                # `ModelUnavailableAbort` raised by a LATER reviewer in this
                # same fan-out must not skip the revert of whatever an
                # EARLIER reviewer already left in the worktree.
                guard_before = worktree_guard.capture(workdir)
                dispatched: list[tuple[RoleRunResult, ResolvedModel]] = []
                correction_results: list[RoleRunResult] = []
                try:
                    dispatched, correction_results = _dispatch_reviewer_set(
                        workdir=workdir, pr_title=pr_title, prompt=review_profile_prompt,
                        models=reviewers, title_suffix="review",
                        rundir=rundir, cycle=cycle, run_role_fn=run_role_fn,
                        log_fn=lambda r, m: _log("review", cycle, r, m),
                        skip_fn=lambda abort, n, of: _skip_at_capacity("review", cycle, abort, n, of),
                    )
                finally:
                    guard_result = worktree_guard.enforce(workdir=workdir, before=guard_before)
                    if guard_result.violated:
                        _mark_guard_tripped(
                            [r for r, _ in dispatched] + correction_results, guard_result.detail,
                        )
                role_results.extend(correction_results)
                for r, m in dispatched:
                    role_results.append(r)
                    _log("review", cycle, r, m)
                _record_reviewer_set(
                    workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                    cycle=cycle, dispatched_count=len(dispatched), resolved_count=resolved_review_count,
                )
                if _judge_record_claims(dispatched):
                    doc_refs = _doc_move_references(plan_units)
                merged_result = _add_doc_move_findings(
                    cycle, _demote_pr_meta("review", cycle, merge(*(r.review_result for r, _ in dispatched))),
                    doc_refs, doc_received,
                )
                result = RoleRunResult(
                    role="review", cycle=cycle, review_result=merged_result,
                    raw_output_path=dispatched[0][0].raw_output_path,
                )
                # worker.md's other two escalation triggers (the third,
                # `observed_recurrence`, is `recurrence`'s own `survived`
                # count below): `cross_reviewer_convergence` (>=2
                # independently dispatched reviewers named the SAME key
                # THIS cycle -- empty with a single reviewer, correctly)
                # and `scope_exceeded` (worker.md: "`recheck_route == full`
                # -- the fix diff spilled outside the files the findings
                # named"). Tested on `route` DIRECTLY, never on "we are in
                # the FULL dispatch branch": `bounded` is also False when a
                # profile ships no `recheck.md`, in which case a genuinely
                # BOUNDED route still lands here -- reading the branch
                # instead of `route` reported scope_exceeded for every such
                # profile from cycle 2 on, spending the one-per-key
                # escalation allowance on a signal that never fired (and so
                # turning the NEXT, genuine recurrence into a FAIL).
                # `FULL_TESTS_DOCS` is a full review that is not
                # `scope_exceeded`: the fix only added tests or swept
                # documents, as its prompt asks (§3.270).
                # Only a route read from a fix's diff (`route_from_fix`);
                # worker.md likewise computes the route only "before EVERY
                # review cycle after cycle 1".
                convergent = convergent_keys(*(r.review_result for r, _ in dispatched))
                scope_exceeded = route_from_fix and route == "FULL"
            # EVERY cycle, before evaluate(): a key only counts as having
            # survived a fix when the PREVIOUS cycle raised it too, so the
            # tracker needs this cycle's key set regardless of whether an
            # intersection can exist yet (see `RecurrenceTracker.record_cycle`).
            # The dev model first pairs findings restated in other words
            # with the previous cycle's (§3.275).
            restated = restated_keys(
                recurrence.previous_findings, result.review_result.must_fix, workdir=workdir, rundir=rundir, cycle=cycle,
                phase="main", stage_name=stage_name, model=models["dev"], run_role_fn=run_role_fn,
                log_fn=lambda r, m: _log("review", cycle, r, m),
            )
            recurrence.record_cycle(result.review_result.must_fix, restated=restated)
            # `merge()` collapses `dispatched` into `result.review_result`
            # before `evaluate()` ever sees it, so the individual roles that
            # actually lost their own conversation THIS cycle have to be
            # read off `dispatched` directly, here, while they are still
            # distinguishable -- `evaluate()`'s own `session_retry_used`
            # docstring is what this feeds. Keyed by `(model.role, r.role)`,
            # never bare `r.role` alone -- a FULL review cycle's first
            # reviewer and a LATER bounded recheck cycle's first reviewer
            # both dispatch under the same bare label "reviewer" even though
            # `resolve_unit_session()` resolves them under two independent
            # session-store roles (`"review"` vs `"recheck"`); the bare
            # label alone would let a recheck session loss read as that same
            # role losing its session a second time and abort a conversation
            # that never retried at all.
            this_cycle_session_lost = {
                (m.role, r.role) for r, m in dispatched if r.review_result.role_status is RoleStatus.SESSION_LOST
            }
            # `cycle_gate.evaluate()`'s `all_settled_by_account` -- only
            # meaningful when the tree truly did not move (mirrors
            # `last_fix_discarded`/`last_fix_uncommitted` above): a landed
            # fix's own account describes findings THIS cycle's fresh
            # review has already superseded.
            review_all_settled = not review_fix_landed and fix_account.all_settled(
                result.review_result.must_fix, review_settled_account,
            )
            # Findings the last fix dispatch (`pending_confirm`) was never
            # given -- see `cycle_gate.evaluate()`'s `unseen_findings`.
            dispatched_keys = {f.key() for f in pending_confirm}
            review_unseen = not review_fix_landed and any(
                f.key() not in dispatched_keys for f in result.review_result.must_fix
            )
            decision = evaluate(
                result.review_result, budget, "review", recurrence,
                inconclusive_attempts=review_inconclusive,
                escalation_model=models["dev_escalation"].model,
                convergence=review_convergence,
                convergent_keys=convergent,
                route_full=scope_exceeded,
                limits=dev_limits,
                unchanged_since_last_fix=not review_fix_landed,
                last_fix_discarded=review_discarded,
                discard_retry_used=review_discard_retry_used,
                last_fix_uncommitted=review_uncommitted,
                uncommitted_retry_used=review_uncommitted_retry_used,
                all_settled_by_account=review_all_settled,
                settled_retry_used=review_settled_retry_used,
                unseen_findings=review_unseen,
                unseen_retry_used=review_unseen_retry_used,
                scope=files,
                # Intersection, never subset -- a MIXED batch where role A
                # already spent its retry and role B loses its session for
                # the FIRST time in the SAME cycle must still abort on A's
                # second loss, even though B alone would earn a fresh one.
                # A subset check reads that mix as "not every lost role has
                # retried yet" and grants a retry to the whole batch,
                # letting A ride B's allowance to a third dispatch in this
                # stage -- the same abuse a single shared role key would be,
                # just spread across two role keys instead of one.
                session_retry_used=bool(this_cycle_session_lost & review_session_lost_retried),
            )
            # The retry `evaluate()` grants for a discard is spent the
            # moment it grants one -- read from its own decision rather
            # than re-derived, so the flag can never disagree with the
            # branch that set it.
            if review_discarded and decision.action == "spawn_fix":
                review_discard_retry_used = True
            if review_uncommitted and not review_discarded and decision.action == "spawn_fix":
                review_uncommitted_retry_used = True
            if (review_unseen and not review_discarded and not review_uncommitted
                    and decision.action == "spawn_fix"):
                review_unseen_retry_used = True
            if decision.action == "recheck_settled":
                review_settled_retry_used = True
                settled_addendum = _build_settled_addendum(review_settled_account)
                console.report(
                    stage_name or pr_title,
                    f"review cycle {cycle}: dev's account settles every surviving finding "
                    "(declined with a reason, or claimed fixed) and made no new commit -- "
                    "reconfirming with the reviewer against the current tree once before failing",
                )
                _log_decision("review", cycle, decision)
                _snapshot(phase="review", review_cycle=cycle, route=route if route_from_fix else None,
                          pending_confirm=pending_confirm,
                          scan_cycle=0, scope_suffix="")
                continue  # re-run the SAME reviewer with dev's reasons in view, no dev dispatch
            if decision.action == "session_retry":
                review_session_lost_retried |= this_cycle_session_lost
            _log_decision("review", cycle, decision)
            if decision.action in ("pass",):
                console.report(stage_name or pr_title, f"review: clean after cycle {cycle}")
                break
            if decision.action in ("fail", "abort"):
                # "fail" -- review actually evaluated the code and it does
                # not meet the bar (findings survived, or the review budget
                # ran out chasing real findings): a genuine defect. "abort"
                # -- ERROR (role/model unavailable), an exhausted
                # INCONCLUSIVE retry budget (no readable verdict: the role
                # never ran, or wrote output the parser could not read), or
                # the SAME role losing its session a second time in this
                # stage (its one `session_retry` already spent): none is a
                # verdict on the code, so ABORT stays a distinct verdict rather
                # than collapsing into FAIL -- `orchestrate.py` maps it to a
                # `blocked` unit outcome, not `failed` (§3.7.11.1).
                verdict = "ABORT" if decision.action == "abort" else "FAIL"
                reason = decision.reason
                if decision.action == "abort":
                    reason = _with_guard_detail(reason, guard_result)
                console.report(stage_name or pr_title, f"review: {verdict} at cycle {cycle} -- {reason}")
                return CycleResult(
                    verdict=verdict, stage="review", reason=reason,
                    review_cycles=cycle, role_results=role_results,
                )
            if decision.action == "inconclusive_retry":
                review_inconclusive += 1
                _snapshot(phase="review", review_cycle=cycle, route=route if route_from_fix else None,
                          pending_confirm=pending_confirm,
                          scan_cycle=0, scope_suffix="")
                continue  # re-run the SAME reviewer, no dev dispatch, no budget spend
            if decision.action == "session_retry":
                # `probe_and_drop_session()` already dropped the lost
                # role(s)' entry -- the retry resolves a fresh conversation,
                # never the one just confirmed gone. Unrelated to the
                # INCONCLUSIVE streak, so `review_inconclusive` is left
                # exactly where it was.
                _snapshot(phase="review", review_cycle=cycle, route=route if route_from_fix else None,
                          pending_confirm=pending_confirm,
                          scan_cycle=0, scope_suffix="")
                continue  # re-run the SAME reviewer(s), no dev dispatch, no budget spend
            review_inconclusive = 0  # conclusive result -- the streak is over
            # spawn_fix / spawn_fix_escalated
            # Read BEFORE the overwrite below -- `pending_confirm` still
            # holds the cycle that this cycle's findings are being compared
            # against. It also survives a resume for free: `_snapshot()`
            # checkpoints it, and the restored value is the last COMPLETED
            # cycle's MUST_FIX, which is exactly the prior list.
            prior_must_fix = pending_confirm
            pending_confirm = list(result.review_result.must_fix)
            finding_files = _finding_files(pending_confirm)
            pre_fix_head = cycles_log.head_sha(workdir)
            console.report(
                stage_name or pr_title,
                f"review cycle {cycle}: {len(pending_confirm)} MUST_FIX found, dispatching fix",
            )
            fix_result = _run_dev_fix(
                workdir=workdir, pr_title=pr_title, findings=pending_confirm,
                dev_model=models["dev"],
                escalated_model=models["dev_escalation"] if decision.escalated_model else None,
                rundir=rundir, cycle=cycle, run_role_fn=run_role_fn, pre_fix_head=pre_fix_head,
                ci_fast_command=ci_fast_command, ci_doc_command=ci_doc_command,
                ci_format_command=ci_format_command,
                ci_timeout=dev_limits["ci_fast_timeout_s"],
                timeout_resumes=dev_limits["inconclusive_attempts"], base_branch=base_branch,
                files=files, prior_must_fix=prior_must_fix,
                recurring_keys=set(decision.evidence.get("recurring_keys", []) if decision.evidence else []),
                advisory=result.review_result.advisory,
                addendum=_discard_notice(last_review_fix) or _uncommitted_notice(review_uncommitted),
                budget=budget, limits=dev_limits,
            )
            last_review_fix = fix_result
            review_discarded = fix_result.ci_discarded
            # Whether the NEXT cycle is re-reading a tree this fix moved.
            # An unreadable HEAD is "cannot tell", never "unchanged": the
            # exits above end a unit, and ending one on a failed `git
            # rev-parse` would be a verdict about the environment.
            post_fix_head = cycles_log.head_sha(workdir)
            review_fix_landed = post_fix_head is None or post_fix_head != pre_fix_head
            review_uncommitted = fix_result.uncommitted_paths
            review_settled_account = fix_account.account_lines(
                fix_result.raw_output_path, pending_confirm, result.review_result.advisory,
            )
            record_claims.update(_record_claims_from(pending_confirm, review_settled_account))
            if not review_fix_landed:
                _report_unmoved_head(stage_name or pr_title, cycle, fix_result)
            # The fix, then any CI-fix rounds its gate earned -- each its own dispatch.
            for dispatch in (fix_result, *fix_result.ci_fix_rounds):
                role_results.append(dispatch)
                _log("review", cycle, dispatch, dispatch.model)
            route = _safe_recheck_route(workdir, pre_fix_head, finding_files)
            # A fix that left HEAD where it was has no diff: its FULL route
            # is no spill, and a resume past the no-op guard must not read
            # it as one (§3.330).
            route_from_fix = review_fix_landed
            _snapshot(phase="review", review_cycle=cycle, route=route if route_from_fix else None,
                      pending_confirm=pending_confirm, scan_cycle=0, scope_suffix="")

        review_cycles_used = progress["review_cycle"] if resuming_into_scan else cycle
        stage_at_abort = "scan"
        if not resuming_into_scan:
            # Review just reached "pass" -- checkpoint the phase boundary so an
            # interruption between here and the scan loop's first dispatch
            # still resumes into scan (fresh, cycle 0) instead of re-running
            # review from scratch.
            _snapshot(phase="scan", review_cycle=review_cycles_used, route=route,
                      pending_confirm=[], scan_cycle=0, scope_suffix="")

        # --- Bug + compliance scan, parallel, max 8 -- worker.md -> *Pipeline* ---
        # "target-bugbot only when the PR changes code -- no source path in
        # pr_files (docs/config-only) -> skip it, bug_verdict = SKIPPED."
        # compliance ALWAYS runs regardless. Both profile texts resolved
        # once here (they never change mid-run); `docs_only`/the manifest
        # trailer are re-derived FRESH at the top of every cycle below --
        # same reasoning as the review loop above.
        compliance_profile_base = resolve_prompt("compliance", profile=profile, workdir=log_workdir)
        bugbot_profile_base = resolve_prompt("bugbot", profile=profile, workdir=log_workdir)
        if compliance_profile_base is None:
            return CycleResult(
                verdict="ABORT", stage="scan",
                reason=_missing_prompt_reason("compliance", profile, log_workdir),
                review_cycles=review_cycles_used, role_results=role_results,
            )

        cycle = progress["scan_cycle"] if resuming_into_scan else 0
        scope_suffix = progress["scope_suffix"] if resuming_into_scan else ""
        scan_prior_must_fix: list[Finding] = []
        # `scope_exceeded` for the scan stage -- the same signal the review
        # loop derives from its own `route`, tracked here explicitly because
        # the scan stage expresses its route as a prompt scope suffix rather
        # than a stored route string. False on cycle 1: no fix has happened
        # yet for a route to describe.
        scan_route_full = False
        # Same carrier as the review loop's, scoped to this stage: a scan
        # fix's discard is what the NEXT scan cycle needs to hear about.
        last_scan_fix: RoleRunResult | None = None
        # Same three facts as the review loop's, scoped to this stage.
        scan_fix_landed = True
        scan_discarded: str | None = None
        scan_discard_retry_used = False
        scan_uncommitted: tuple[str, ...] = ()
        scan_uncommitted_retry_used = False
        # The review loop's dev account, reconfirmation and unseen-finding
        # bounds, scoped to this stage (project-e plan 67 PR 1: a reasoned
        # decline failed the scan on the no-op at once).
        scan_settled_account: list[fix_account.AccountLine] = []
        scan_settled_retry_used = False
        scan_unseen_retry_used = False
        scan_settled_addendum = ""
        # Same per-stage, in-process bound as the review loop's own
        # `review_session_lost_retried`, scoped to `bugbot`/`compliance`.
        # Keyed by `(model.role, r.role)` too, for the same reason the
        # review loop's own comment gives -- distinct session-store roles
        # (a `resolve_models_fn` swap mid-run, e.g. `scan-a` -> `scan-b`)
        # must never collide on the bare dispatched label alone, even
        # though `bugbot`/`compliance` cannot collide with EACH OTHER.
        scan_session_lost_retried: set[tuple[str, str]] = set()
        # `command_scan`'s last failing output, masked, and whether a dev
        # fix ran since it: the same output after a fix is no progress.
        command_runs = _CommandRuns(command_scan, Path(workdir)) if command_scan is not None else None
        command_last: str | None = None
        command_fixed_since = False
        accepted_failure = ""
        while True:
            cycle += 1
            # Same stop check as the review loop above, same reasoning.
            # A `--after-pr`-scoped request (non-empty `targets`) is not
            # for this loop -- only `run_plan()`'s own unit-boundary check
            # knows whether THIS unit is inside that closure, so a scoped
            # request is left untouched here for that check to consume.
            if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
                console.report(
                    stage_name or pr_title,
                    f"stop honored -- stopping before scan cycle {cycle} (after {cycle - 1} completed)",
                )
                return CycleResult(
                    verdict="STOPPED", stage="scan",
                    reason="stop requested -- resume with a plain re-run",
                    review_cycles=review_cycles_used, scan_cycles=cycle - 1,
                    role_results=role_results,
                )
            # Re-resolved every cycle -- same reasoning as the review loop
            # above.
            dev_limits = config_file.resolve_limits(
                config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
            )
            models = resolve_models_fn() if resolve_models_fn is not None else resolved
            # Re-derived every cycle -- same reasoning as the review loop
            # above (`_current_unit_manifest()`'s own docstring). `docs_only`
            # is re-classified against the fresh list too: a manifest edit
            # can change whether this unit's diff still reads as docs-only.
            files, pr_section = _current_unit_manifest(
                workdir=workdir, log_workdir=log_workdir, plan_path=plan_path, pr_index=pr_index,
                stage_name=stage_name, base_branch=base_branch,
                fallback_files=files, fallback_section=pr_section,
            )
            pr_context_block = _pr_unit_context_block(
                pr_index=pr_index, pr_title=pr_title, workdir=workdir, section=pr_section, files=files,
                shared=pr_shared,
            )
            # Same reasoning as the review loop above -- re-derived
            # alongside `files`, not once before the loop.
            memory_block = memory.render_for_prompt(memory.select(log_workdir, files or []))
            docs_only = _is_docs_only(files)
            if not docs_only and bugbot_profile_base is None:
                return CycleResult(
                    verdict="ABORT", stage="scan",
                    reason=_missing_prompt_reason("bugbot", profile, log_workdir),
                    review_cycles=review_cycles_used, scan_cycles=cycle - 1, role_results=role_results,
                )
            bugbot_prompt = (
                None if docs_only else bugbot_profile_base + memory_block + pr_context_block + scan_settled_addendum
            )
            compliance_prompt = compliance_profile_base + memory_block + pr_context_block + scan_settled_addendum
            scan_settled_addendum = ""  # consumed for exactly this one cycle
            # Every `bugbot_all` element and compliance dispatch
            # CONCURRENTLY in one batch (`_dispatch_batch()`), each with its
            # own prompt and phase. A docs-only cycle leaves every bugbot out
            # of it: SKIPPED, not dispatched.
            bugbots = models.get("bugbot_all") or [models["bugbot"]]
            scan_entries = [] if docs_only else [
                _BatchEntry(
                    role="bugbot", label=label, model=model, prompt=bugbot_prompt + scope_suffix,
                    title=f"{pr_title} -- bugbot c{cycle}" + (f" [{label}]" if label != "bugbot" else ""),
                    phase="bugbot", index=position, corrected_as="bugbot",
                )
                for position, (label, model) in enumerate(_number_bugbot_elements(bugbots), start=1)
            ]
            # worker.md scopes the *Incomplete evidence* re-query to
            # review only -- its own bugbot/compliance are external
            # skills with a KV wire shape that never carries
            # contract/scenario/fix at all ("not a bug to work around
            # here"). This project's own `rust-dev` profile asks
            # bugbot/compliance for the SAME `||` text contract as
            # review (parse_role_output()'s own docstring: "the wire
            # shape is a property of the PROMPT, not the role"), so
            # unlike dev-ralf's scan stage, this one CAN produce an
            # incomplete MUST_FIX -- applying the same correction round
            # here (`corrected_as`) is the faithful adaptation, not an
            # extension beyond worker.md's intent.
            scan_entries.append(_BatchEntry(
                role="compliance", label="compliance", model=models["compliance"],
                prompt=compliance_prompt + scope_suffix, title=f"{pr_title} -- compliance c{cycle}",
                phase="compliance", index=1, corrected_as="compliance",
            ))
            # One snapshot/check pair for the WHOLE bugbot+compliance batch
            # -- both scanners plus their own evidence-correction
            # re-queries -- not one per dispatch inside it
            # (`worktree_guard`/PR 10). `enforce()` runs in `finally` --
            # see the review branches above: a `ModelUnavailableAbort`
            # from one scanner must not skip reverting whatever the other
            # left behind.
            console.report(
                stage_name or pr_title,
                f"scan: dispatching cycle {cycle} ({_scan_batch_text(len(scan_entries) - 1)})",
            )
            guard_before = worktree_guard.capture(workdir)
            scanned: list[tuple[RoleRunResult, ResolvedModel]] = []
            scan_corrections: list[RoleRunResult] = []
            try:
                scanned, scan_corrections = _dispatch_batch(
                    entries=scan_entries, workdir=workdir, pr_title=pr_title,
                    rundir=rundir, cycle=cycle, run_role_fn=run_role_fn,
                    log_fn=lambda r, m: _log("scan", cycle, r, m),
                    skip_fn=lambda abort, n, of: _skip_at_capacity("scan", cycle, abort, n, of),
                )
            finally:
                guard_result = worktree_guard.enforce(workdir=workdir, before=guard_before)
                if guard_result.violated:
                    _mark_guard_tripped([r for r, _ in scanned] + scan_corrections, guard_result.detail)
            if docs_only:
                # A clean pass with zero findings is the correct input to
                # `merge()` below (never blocks, never counts as
                # INCONCLUSIVE), and it is never logged: nothing dispatched.
                role_results.append(RoleRunResult(
                    role="bugbot", cycle=cycle,
                    review_result=ReviewResult(role_status=RoleStatus.COMPLETE, findings=[]),
                    raw_output_path=Path("/dev/null"),
                ))
            for r, m in scanned:
                role_results.append(r)
                _log("scan", cycle, r, m)
            role_results.extend(scan_corrections)
            command_results: list[ReviewResult] = []
            if command_runs is not None and not accepted_failure:
                check, head = command_runs.check()
                if check.passed:
                    console.report(stage_name or pr_title, f"scan: {check.name} passed ({check.detail})")
                    command_last = None
                elif not check.judged:
                    # Nothing to fix from: the run after the merge decides.
                    console.report(stage_name or pr_title, f"scan: {check.name} judged nothing ({check.detail})")
                    command_last = None
                else:
                    masked = _without_head(check.output, head)
                    declined = _declined(check.name, scan_settled_account)
                    unchanged = command_fixed_since and masked == command_last
                    if declined or unchanged:
                        accepted_failure = check.output
                        why = "dev declined it" if declined else "a fix left its output unchanged"
                        console.report(
                            stage_name or pr_title,
                            f"scan: {check.name} still fails ({check.detail}) -- {why}; left for the run's summary",
                        )
                    else:
                        command_last = masked
                        command_results.append(
                            ReviewResult(role_status=RoleStatus.COMPLETE, findings=[_command_finding(check, masked)]),
                        )
                command_fixed_since = False
            merged = _demote_pr_meta(
                "scan", cycle, merge(*(r.review_result for r, _ in scanned), *command_results),
            )
            # worker.md's *Merge scans & fix loop*: "the SAME
            # `finding_merge.py merge` call as reviewers, with
            # `bugbot`/`compliance` as the reviewer ids ... recompute
            # recheck route + escalation decision (same tools, same rules
            # as review)" -- so the two scanners agreeing on one key IS
            # `cross_reviewer_convergence` here, exactly as two reviewers
            # agreeing is in the review stage. Empty when bugbot did not
            # run (docs-only, `_is_docs_only`): a single scanner cannot
            # converge with anything.
            scan_convergent = convergent_keys(*(r.review_result for r, _ in scanned))
            restated = restated_keys(
                recurrence.previous_findings, merged.must_fix, workdir=workdir, rundir=rundir, cycle=cycle,
                phase="compliance", stage_name=stage_name, model=models["dev"], run_role_fn=run_role_fn,
                log_fn=lambda r, m: _log("scan", cycle, r, m),
            )
            recurrence.record_cycle(merged.must_fix, restated=restated)
            # Same reasoning as the review loop's: `merge()` above already
            # collapsed the scanners into `merged`, so which of them
            # actually lost its own conversation THIS cycle has to be read
            # off the individual results while they are still in hand.
            # Keyed by `(model.role, r.role)`, matching the review loop's
            # own key shape -- each result is paired with this cycle's own
            # resolved model (re-derived every cycle via
            # `resolve_models_fn`, same as the review loop's `models`), so a
            # config-driven session-store role swap between cycles is
            # captured here exactly as it is there.
            this_cycle_session_lost = {
                (m.role, r.role) for r, m in scanned
                if r.review_result.role_status is RoleStatus.SESSION_LOST
            }
            scan_all_settled = not scan_fix_landed and fix_account.all_settled(
                merged.must_fix, scan_settled_account,
            )
            dispatched_keys = {f.key() for f in scan_prior_must_fix}
            scan_unseen = not scan_fix_landed and any(f.key() not in dispatched_keys for f in merged.must_fix)
            decision = evaluate(
                merged, budget, "scan", recurrence,
                scope=files,
                inconclusive_attempts=scan_inconclusive,
                escalation_model=models["dev_escalation"].model,
                convergence=scan_convergence,
                convergent_keys=scan_convergent,
                route_full=scan_route_full,
                unchanged_since_last_fix=not scan_fix_landed,
                last_fix_discarded=scan_discarded,
                discard_retry_used=scan_discard_retry_used,
                last_fix_uncommitted=scan_uncommitted,
                uncommitted_retry_used=scan_uncommitted_retry_used,
                all_settled_by_account=scan_all_settled,
                settled_retry_used=scan_settled_retry_used,
                unseen_findings=scan_unseen,
                unseen_retry_used=scan_unseen_retry_used,
                limits=dev_limits,
                # Intersection, never subset -- see the review loop's
                # identical `session_retry_used` derivation above for why: a
                # MIXED batch where bugbot already spent its retry and
                # compliance loses its session for the first time in the
                # SAME cycle must still abort on bugbot's second loss.
                session_retry_used=bool(this_cycle_session_lost & scan_session_lost_retried),
            )
            # Same reasoning as the review loop's: read the spend from the
            # decision that granted it.
            if scan_discarded and decision.action == "spawn_fix":
                scan_discard_retry_used = True
            if scan_uncommitted and not scan_discarded and decision.action == "spawn_fix":
                scan_uncommitted_retry_used = True
            if scan_unseen and not scan_discarded and not scan_uncommitted and decision.action == "spawn_fix":
                scan_unseen_retry_used = True
            if decision.action == "recheck_settled":
                scan_settled_retry_used = True
                scan_settled_addendum = _build_settled_addendum(scan_settled_account)
                console.report(
                    stage_name or pr_title,
                    f"scan cycle {cycle}: dev's account settles every surviving finding "
                    "(declined with a reason, or claimed fixed) and made no new commit -- "
                    "reconfirming with the scanners against the current tree once before failing",
                )
                _log_decision("scan", cycle, decision)
                _snapshot(phase="scan", review_cycle=review_cycles_used, route="FULL",
                          pending_confirm=[], scan_cycle=cycle, scope_suffix=scope_suffix)
                continue  # re-run the scanners with dev's reasons in view, no dev dispatch
            if decision.action == "session_retry":
                scan_session_lost_retried |= this_cycle_session_lost
            _log_decision("scan", cycle, decision)
            if decision.action == "pass":
                console.report(stage_name or pr_title, f"scan: clean after cycle {cycle}")
                break
            if decision.action in ("fail", "abort"):
                # See the review loop's identical branch above: ABORT stays
                # distinct from FAIL so `orchestrate.py` can report a
                # `blocked` unit outcome rather than `failed`.
                verdict = "ABORT" if decision.action == "abort" else "FAIL"
                reason = decision.reason
                if decision.action == "abort":
                    reason = _with_guard_detail(reason, guard_result)
                console.report(stage_name or pr_title, f"scan: {verdict} at cycle {cycle} -- {reason}")
                return CycleResult(
                    verdict=verdict, stage="scan", reason=reason,
                    review_cycles=review_cycles_used, scan_cycles=cycle, role_results=role_results,
                )
            if decision.action == "inconclusive_retry":
                scan_inconclusive += 1
                _snapshot(phase="scan", review_cycle=review_cycles_used, route="FULL",
                          pending_confirm=[], scan_cycle=cycle, scope_suffix=scope_suffix)
                continue
            if decision.action == "session_retry":
                # Same reasoning as the review loop's: unrelated to the
                # INCONCLUSIVE streak, so `scan_inconclusive` is untouched.
                _snapshot(phase="scan", review_cycle=review_cycles_used, route="FULL",
                          pending_confirm=[], scan_cycle=cycle, scope_suffix=scope_suffix)
                continue
            scan_inconclusive = 0  # conclusive result -- the streak is over
            # spawn_fix / spawn_fix_escalated
            finding_files = _finding_files(merged.must_fix)
            pre_fix_head = cycles_log.head_sha(workdir)
            console.report(
                stage_name or pr_title,
                f"scan cycle {cycle}: {len(merged.must_fix)} MUST_FIX found, dispatching fix",
            )
            fix_result = _run_dev_fix(
                workdir=workdir, pr_title=pr_title, findings=merged.must_fix,
                dev_model=models["dev"],
                escalated_model=models["dev_escalation"] if decision.escalated_model else None,
                rundir=rundir, cycle=cycle, run_role_fn=run_role_fn, pre_fix_head=pre_fix_head,
                ci_fast_command=ci_fast_command, ci_doc_command=ci_doc_command,
                ci_format_command=ci_format_command,
                ci_timeout=dev_limits["ci_fast_timeout_s"],
                timeout_resumes=dev_limits["inconclusive_attempts"], base_branch=base_branch,
                files=files, prior_must_fix=scan_prior_must_fix,
                recurring_keys=set(decision.evidence.get("recurring_keys", []) if decision.evidence else []),
                advisory=merged.advisory,
                addendum=_discard_notice(last_scan_fix) or _uncommitted_notice(scan_uncommitted),
                budget=budget, limits=dev_limits,
                # One phase for the whole scan stage's fix, both cases. The
                # findings driving it are already merged across bugbot and
                # compliance, and the `phase` vocabulary
                # (`run_artifacts.PHASES`) has no scan-wide value to name that
                # union -- so the fix files under `bugbot` even in a docs-only
                # unit, where bugbot never dispatched and compliance alone
                # produced every finding. Names stay distinct either way
                # (`compliance-c1-review1-*` beside `bugbot-c1-dev-*`); what is
                # lost is only the hint of which scanner found what, which the
                # findings themselves carry.
                phase="bugbot",
            )
            # Scan's own prior list, never review's: the two stages run
            # independent loops over different reviewer sets, so a review
            # finding carried in here would be compared against a cycle
            # this stage never ran. Unlike review's, it is not
            # checkpointed -- `_snapshot()` writes `pending_confirm=[]` for
            # scan -- so a resumed scan starts its first cycle with no
            # prior context, the same as cycle 1.
            scan_prior_must_fix = list(merged.must_fix)
            last_scan_fix = fix_result
            scan_discarded = fix_result.ci_discarded
            post_fix_head = cycles_log.head_sha(workdir)
            scan_fix_landed = post_fix_head is None or post_fix_head != pre_fix_head
            scan_uncommitted = fix_result.uncommitted_paths
            # Only a fix that stayed counts as an attempt on the command: a
            # discarded or uncommitted one gets `evaluate()`'s own retry.
            command_fixed_since = (
                bool(command_results) and scan_fix_landed and not scan_discarded and not scan_uncommitted
            )
            scan_settled_account = fix_account.account_lines(
                fix_result.raw_output_path, merged.must_fix, merged.advisory,
            )
            if not scan_fix_landed:
                _report_unmoved_head(stage_name or pr_title, cycle, fix_result)
            # The fix, then any CI-fix rounds its gate earned -- each its own dispatch.
            for dispatch in (fix_result, *fix_result.ci_fix_rounds):
                role_results.append(dispatch)
                _log("scan", cycle, dispatch, dispatch.model)
            scan_route = _safe_recheck_route(workdir, pre_fix_head, finding_files)
            if scan_route == "BOUNDED":
                scope_suffix = _bounded_scope_suffix(_changed_files(workdir, pre_fix_head))
            else:
                scope_suffix = ""
            scan_route_full = scan_route == "FULL"
            _snapshot(phase="scan", review_cycle=review_cycles_used, route="FULL",
                      pending_confirm=[], scan_cycle=cycle, scope_suffix=scope_suffix)

        return CycleResult(
            verdict="PASS", stage="scan", reason="review + bug/compliance scan clean",
            review_cycles=review_cycles_used, scan_cycles=cycle, role_results=role_results,
            budget=budget, recurrence=recurrence, accepted_failure=accepted_failure,
        )
    except ModelUnavailableAbort as exc:
        # The hard blocker (PR 4's classification): unwound straight out of
        # whichever dispatch raised it -- the fan-out loop it interrupted,
        # `_correct_incomplete_evidence`'s own loop, or `_run_dev_fix` --
        # without ever reaching another `run_role_fn()` call. Logged here,
        # once, since every raising site skipped its own `_log()` call on
        # the way out.
        for r, m in exc.completed:
            role_results.append(r)
            _log(stage_at_abort, r.cycle, r, m)
        role_results.append(exc.result)
        _log(stage_at_abort, exc.result.cycle, exc.result, exc.model)
        return CycleResult(
            verdict="ABORT", stage=stage_at_abort, reason=exc.reason,
            review_cycles=(review_cycles_used if stage_at_abort == "scan" else exc.result.cycle),
            scan_cycles=(exc.result.cycle if stage_at_abort == "scan" else 0),
            role_results=role_results,
        )
    finally:
        # Regenerated from the records this cycle just appended, so the NEXT
        # unit's priors already include whatever recurred in this one. In the
        # `finally` because a failed cycle is exactly the one whose findings
        # are worth carrying forward.
        try:
            memory.regenerate(log_workdir)
        except Exception:  # noqa: BLE001 -- derived data, never worth failing a cycle over
            pass
