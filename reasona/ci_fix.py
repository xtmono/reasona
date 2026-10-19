"""Bounded CI-fix rounds: hand dev a failing gate's output, re-run the gate,
and repeat until it passes, the paying stage's allowance runs out, or the
failure stops changing.

Every gate that follows a dev dispatch needs this same loop -- cycle-0's
skeleton, a sync's merge resolution, the pre-PR full run. Each change to it
(a budgeted round instead of an abort, issue #21; a stop on an unchanged
failure; the budget position in the report) used to be swept into every
copy by hand, and a sweep that missed one left that stage behind. One loop
here; each caller supplies only what differs -- which gate, which dispatch,
which stage pays.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from reasona import ci_gate, console
from reasona.agent.runner import wait_unless_stopped
from reasona.cycle_gate import FixBudget

#: How long a failure the host caused (`ci_gate.CiRun.host_fault`) waits
#: before its one rerun. Measured: each one cleared within the ~20 seconds
#: a NO_CHANGE dev dispatch took before the rerun that passed.
HOST_RETRY_WAIT_SECONDS = 30

#: Said on every CI-fix prompt, because the shape is the same at every
#: stage: the output below is the FIRST gate that failed, not the only one
#: that would have.
_FAIL_FAST_NOTE = (
    "Note: this project's CI command stops at the first failing gate, so the output "
    "below shows one layer. More failures may be waiting behind it -- a round that "
    "ends with this one cleared is not necessarily a finished job."
)


def build_ci_fix_prompt(lead: str, ci_tail: str, full_log: str | None = None, first_error: str = "") -> str:
    """A dev-fix prompt carrying the CI output that provoked it.

    `lead` is the caller's own framing of what the dispatch is looking at
    -- a merge resolution, a cycle-0 skeleton -- because the instruction
    differs per stage while the shape does not: say what failed, then hand
    over the failure verbatim.

    That second half is the load-bearing one. A role re-dispatched without
    the output reproduces whatever it did the first time, which is why a
    stage that only re-runs a dispatch never converges.

    `_FAIL_FAST_NOTE` is on every one of them, whatever the stage. A CI
    command is normally a chain that stops at its first failing gate, so
    the output below shows ONE layer and a role reasonably reads it as THE
    problem -- clears it, returns, and the next round reveals the next.
    Measured: target-repo plan 55 `pr-8` cycle-0 hit three layers
    with a budget of two and blocked one round short of the only real
    defect (issue #36).

    `full_log`, when the failure was kept whole, is named beside the tail:
    a test runner can print more after a failing assertion than a prompt
    carries.

    `first_error` (`CiRun.first_error`) leads the tail: gates run side by
    side print the failing one's error first and leave the tail to the one
    that finished last (target-repo plan 65-1 pr-24: a clippy
    error ahead of a full coverage table).
    """
    where = f" -- full output: {full_log}" if full_log else ""
    error = ["First error in the output:", first_error, ""] if first_error else []
    return "\n".join([lead, "", _FAIL_FAST_NOTE, "", *error, f"CI output (tail{where}):", ci_tail[-2000:]])


def note_formatted(ci: ci_gate.CiRun, *, subject: str, what: str) -> ci_gate.CiRun:
    """Say so when the formatter amended the commit before `ci` judged it,
    and hand `ci` back.

    `CiRun.formatted` exists so an operator can see a round saved rather
    than spent. For as long as nothing printed it, a formatting failure a
    gate absorbed left no trace: across target-repo plan 56
    PR-11/12 formatting failures fell to zero over 30 dispatches, and no
    log could say which gate had taken them.
    """
    if ci.formatted:
        console.report(
            subject,
            f"{what}: formatter amended the commit before the gate judged it -- no round spent",
        )
    return ci


class CiStop(str, Enum):
    """Why a run of CI-fix rounds ended. Each failing one calls for
    different words in a blocked reason, and only the loop knows which."""

    PASSED = "passed"
    #: The last dispatch left the failure unchanged.
    REPEAT = "repeat"
    #: The paying stage's allowance ran out.
    BUDGET = "budget"
    #: The host failed the run again after its rerun (`host_block()`).
    HOST = "host"


@dataclass(frozen=True)
class CiFixOutcome:
    """Where a run of CI-fix rounds ended.

    `ci` is the last gate run. `rounds` is how many fix dispatches were
    spent.
    """

    ci: ci_gate.CiRun
    rounds: int
    stop: CiStop


def host_block(ci: ci_gate.CiRun) -> str:
    """The blocked reason's tail for a run that stopped on `CiStop.HOST`."""
    return (
        f"the host failed it again after {HOST_RETRY_WAIT_SECONDS}s ({ci.host_fault[:200]}) "
        "-- fix the host, then resume"
    )


def run_rounds(
    ci: ci_gate.CiRun,
    *,
    rerun: Callable[[], ci_gate.CiRun],
    dispatch: Callable[[int, str, str | None], None],
    lead: str,
    budget: FixBudget,
    limits: Callable[[], Mapping],
    subject: str,
    what: str,
    stage: str | None = None,
    max_rounds: int | None = None,
    preserve_dir: Path | None = None,
    wait: Callable[[float], bool] | None = None,
) -> CiFixOutcome:
    """Spend fix rounds until `ci` passes.

    A round is paid from `stage`'s allowance and the unit's shared total --
    cycle-0's, sync's, the pre-PR gate's own caps. `stage=None` pays from
    the total alone, and `max_rounds` then caps this one call instead: a fix
    gate's repair rounds, which repair a fix rather than answer a finding
    and so spend no stage's cap (`ci_repair_rounds`, §3.118). Exactly one of
    the two is given.

    `dispatch(round, prompt, fail_log)` runs one fix; `fail_log` is where
    the failure it answers was kept whole under `preserve_dir` (`None`
    without one), for the dispatch's own `cycles_log` record. `rerun()` runs
    the gate again over what it left. `limits` is called once per round, so a
    `reasona.yml` edit reaches the very next decision (§3.46). `subject`
    and `what` name the report lines -- `what` is the gate as an operator
    reads it, e.g. `"cycle-0 CI"`.

    A failure identical to the previous round's ends the loop before
    another round is spent on it -- see `ci_gate.is_repeat_failure()` for
    why byte identity, and why it under-reports on purpose.

    A failure the host caused (`ci_gate.CiRun.host_fault`) is no edit's to
    fix. It is run again once, `HOST_RETRY_WAIT_SECONDS` later and with no
    round spent; failed by the host again, the loop ends on `CiStop.HOST`
    without a dispatch. Measured on target-repo (plan 64, plan
    66-4): five such failures each drew a dev dispatch that answered
    NO_CHANGE, and the rerun after it passed. `wait(seconds)` returns True
    when a stop arrived, which ends the loop with no rerun.
    """
    if (stage is None) == (max_rounds is None):
        raise ValueError("run_rounds() takes exactly one of `stage` and `max_rounds`")

    wait = wait or wait_unless_stopped
    rounds = 0
    previous: str | None = None
    host_rerun = False
    while not ci.passed:
        fault = ci.host_fault
        if fault and host_rerun:
            console.report(subject, f"{what} failed on the host again ({fault[:200]}) -- not dispatching a fix")
            return CiFixOutcome(ci, rounds, CiStop.HOST)
        if fault:
            host_rerun = True
            console.report(
                subject,
                f"{what} failed on the host ({fault[:200]}) -- "
                f"running it again in {HOST_RETRY_WAIT_SECONDS}s, no round spent",
            )
            if wait(HOST_RETRY_WAIT_SECONDS):
                return CiFixOutcome(ci, rounds, CiStop.HOST)
            ci = note_formatted(rerun(), subject=subject, what=what)
            continue
        host_rerun = False

        if ci_gate.is_repeat_failure(previous, ci.tail):
            console.report(
                subject,
                f"{what} failed unchanged after fix {rounds} "
                "-- stopping rather than spending the rest of the budget on it",
            )
            return CiFixOutcome(ci, rounds, CiStop.REPEAT)

        stage_limits = limits()
        if stage is None:
            allowed = rounds < max_rounds and budget.can_spend_total(stage_limits)
        else:
            allowed = budget.can_spend(stage, limits=stage_limits)
        if not allowed:
            return CiFixOutcome(ci, rounds, CiStop.BUDGET)

        if stage is None:
            budget.spend_total()
        else:
            budget.spend(stage)
        rounds += 1
        position = (
            f"(ci repair {rounds}/{max_rounds}, {budget.total_position(stage_limits)})"
            if stage is None else budget.position(stage, stage_limits)
        )
        console.report(subject, f"{what} {ci.summary()} -- dispatching fix {rounds} {position}")
        # Kept before the round, whatever follows: a failure the round
        # repairs is never discarded, so nothing else would keep it
        # (target-repo plan 55's `audit_target_selection`).
        fail_log = _keep_failure(ci, preserve_dir)
        dispatch(rounds, build_ci_fix_prompt(lead, ci.tail, fail_log, ci.first_error), fail_log)

        previous = ci.tail
        ci = note_formatted(rerun(), subject=subject, what=what)

    return CiFixOutcome(ci, rounds, CiStop.PASSED)


def block_summary(ci: ci_gate.CiRun, preserve_dir: Path | None) -> str:
    """`ci.summary()` for the failure a unit blocks on, with its output kept
    whole under `preserve_dir` and named.

    cycle-0, sync and the pre-PR gate end a unit on their last failure,
    which no round answered, and nothing after them keeps it -- a fix
    gate's `discard()` does. target-repo plan 55's PR-7 and PR-8
    cycle-0 blocks left a 2KB tail of a failure no dev was shown, in the
    one place a person reads first."""
    kept = _keep_failure(ci, preserve_dir) if ci.outcome is ci_gate.CiOutcome.FAIL else None
    return ci.summary(kept)


def _keep_failure(ci: ci_gate.CiRun, preserve_dir: Path | None) -> str | None:
    """`ci`'s output whole under `preserve_dir`, named for its content, so a
    failure repeated byte for byte is one file."""
    output = ci.output or ci.tail
    digest = hashlib.sha256(output.encode("utf-8", errors="replace")).hexdigest()[:12]
    return ci_gate.keep_log(preserve_dir, f"ci-fail-{digest}.log", output)
