"""The single pre-merge verdict: the review outcome AND the plan's own
acceptance criteria, composed deterministically.

**Why a composition module exists at all.** Both checks were built
independently and each has its own entry point, which left the pipeline in
the state the analysis this work came from criticized: the checks were
*available*, and running them was an operator's discipline. "A reviewer
asserts completeness" and "an operator remembers to run the completeness
check" are the same failure with a different actor. A gate that has to be
remembered is not a gate.

So this module is the one place that decides whether a PR unit may merge,
and it decides by conjunction:

    review/scan verdict == PASS     the cycle converged (reasona.pr_cycle)
    acceptance          == PASS     the plan's own claims executed (acceptance.py)

**Conjunction, with no weighting and no override.** A composed gate invites
exactly one bad idea -- letting a strong result on one axis excuse a weak
one ("the review was thorough, the missing test can follow"). The two axes
measure different things and neither substitutes for the other: a review
cannot execute a test, and a test cannot judge whether a contract holds.
Either failing is a different kind of not-ready.

**Both report independently, even after one fails.** Running the second
after the first fails costs nothing here and it is the difference between an
author fixing one thing per round and fixing everything in one. Same
reasoning as `acceptance.run_all()` not stopping at the first failing
criterion.

**Every verdict is recorded.** `cycles_log.record_ship()` writes which
sub-gate decided the outcome, so which gate actually stops units in practice
is measurable rather than assumed.

**What this does NOT do: it does not merge.** It returns a verdict;
`reasona.final_phase` acts on it. Keeping the decision separate from the
action is what lets this run as a CI step, a pre-merge hook, or a driver
call without change.

**A structural gate used to be a third axis and was removed.** It checked
file size, single-PR growth, cross-file duplication, dependency direction
and public-API growth -- judgments a diff-reading reviewer genuinely cannot
make. It was removed because its checks are not equally suited to being a
hard gate: a refactor that splits a file improves the size check and trips
the growth check, and the waiver mechanism was repo-scoped and permanent
while a refactor's exemption is unit-scoped and temporary. Re-adding it
would need per-unit, plan-recorded waivers and an understanding of
`type: refactor`, neither of which existed.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from reasona import acceptance, config_file, console, cycles_log, ledger
from reasona.plan_compile import acceptance_path


class AcceptanceReuse(Enum):
    """Whether a criterion that already passed at this head runs again."""

    #: Skip it: the same command already passed against the same commit. A
    #: run's final phase re-verifies every round, and a round that changed
    #: nothing would otherwise repeat a gate that can take an hour.
    PASSED_AT_HEAD = "passed_at_head"
    #: Run every criterion (`reasona ship-gate`).
    NONE = "none"


#: The unit `progress` key holding `{head_sha, criteria}`: the criteria (by
#: `_criterion_key()`) that passed at that head.
_ACCEPTANCE_PASSED_KEY = "acceptance_passed"


@dataclass
class GateOutcome:
    name: str
    passed: bool
    detail: str
    # Non-fatal notes -- currently the one case where a gate passes while
    # reporting something a reader should still see (a unit with no declared
    # acceptance criteria).
    warning: str | None = None


@dataclass
class ShipDecision:
    stage_name: str
    passed: bool
    outcomes: list[GateOutcome] = field(default_factory=list)

    @property
    def failures(self) -> list[GateOutcome]:
        return [o for o in self.outcomes if not o.passed]

    @property
    def reason(self) -> str:
        if self.passed:
            return "review + acceptance clean"
        return "; ".join(f"{o.name}: {o.detail}" for o in self.failures)

    def render(self) -> str:
        lines = [f"reasona ship gate [{self.stage_name}]: {'PASS' if self.passed else 'FAIL'}"]
        for o in self.outcomes:
            mark = "PASS" if o.passed else "FAIL"
            lines.append(f"  [{mark}] {o.name}: {o.detail}")
            if o.warning:
                lines.append(f"         warning: {o.warning}")
        return "\n".join(lines)


def _review_outcome(cycle_verdict: str | None) -> GateOutcome:
    """The review/scan cycle's own verdict, passed in by the caller.

    Taken as a parameter rather than re-derived here because the cycle is a
    long-running process this module does not own; re-reading its result
    from disk would add a second source of truth for something the caller
    already holds. `None` means the caller is running the gate outside a
    cycle (a CI invocation, say) and is not asserting anything about it --
    reported explicitly as skipped rather than silently treated as a pass.
    """
    if cycle_verdict is None:
        return GateOutcome("review", True, "skipped (no cycle verdict supplied)")
    ok = cycle_verdict in ("PASS", "PASS_WITH_NOTES")
    return GateOutcome("review", ok, cycle_verdict)


def _acceptance_outcome(
    workdir: Path, stage_name: str, record: bool, log_workdir: Path, plan_name: str | None,
    reuse: AcceptanceReuse,
) -> GateOutcome:
    # No plan name, no run directory to read: a gate invoked outside a run
    # (a CI call) has nothing to find, which reads the same as a plan that
    # declared nothing.
    if plan_name:
        criteria, declared = acceptance.load_criteria_file(
            acceptance_path(log_workdir, stage_name, plan_name=plan_name),
            default_timeout_s=config_file.resolve_limit(
                config_file.RUN_PLAN, "acceptance_timeout_s",
                project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
            ),
        )
    else:
        criteria, declared = [], False
    if not declared or not criteria:
        if record:
            cycles_log.record_acceptance(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                results=[], declared=False,
            )
        # Passing-with-warning, not failing: promoting this to a refusal is
        # the intended end state, but flipping it before any plan declares
        # criteria would block every unit. The recorded rows are what make
        # the coverage rate measurable, and therefore the promotion
        # decidable.
        return GateOutcome(
            "acceptance", True, "no criteria declared",
            warning="this unit's plan declares no executable acceptance criteria",
        )

    # A criterion keeps its pass only at the head it passed at: any commit,
    # a fix or a base merge, runs every criterion again.
    head = cycles_log.head_sha(workdir) if reuse is AcceptanceReuse.PASSED_AT_HEAD and plan_name else None
    passed_keys = _passed_at(log_workdir, plan_name, stage_name, head) if head else set()
    reused = [c for c in criteria if _criterion_key(c) in passed_keys]
    to_run = [c for c in criteria if _criterion_key(c) not in passed_keys]
    if reused:
        console.report(
            stage_name,
            f"acceptance: {len(reused)} criteria already passed at {head[:12]} -- not run again "
            f"({', '.join(c.id for c in reused)})",
        )

    report = acceptance.run_all(to_run, workdir, stage_name=stage_name)
    if head:
        passed_keys |= {_criterion_key(c) for c, r in zip(to_run, report.results) if r.passed}
        _save_passed_at(log_workdir, plan_name, stage_name, head, passed_keys)
    if record:
        cycles_log.record_acceptance(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            results=[
                {"id": c.id, "expect": c.expect, "passed": True, "exit_code": None, "error": None, "reused": True}
                for c in reused
            ] + [
                {"id": r.id, "expect": r.expect, "passed": r.passed,
                 "exit_code": r.exit_code, "error": r.error}
                for r in report.results
            ],
            declared=True,
        )
    total = len(criteria)
    if report.passed:
        detail = f"{total}/{total} criteria met"
        if reused:
            detail += f" ({len(reused)} already passed at this head)"
        return GateOutcome("acceptance", True, detail)
    # The cause a run recorded (a timeout, a command that could not start)
    # goes with the id: the fix role reads this reason.
    failed = ", ".join(f"{r.id} ({r.error})" if r.error else r.id for r in report.failures)
    return GateOutcome(
        "acceptance", False,
        f"{len(report.failures)}/{total} criteria failed: {failed}",
    )


def _criterion_key(criterion: acceptance.AcceptanceCriterion) -> str:
    """What makes two criteria the same check: id, command and expectation.
    The timeout is left out -- it bounds a run, it does not change what a
    pass means."""
    fields = [criterion.id, criterion.cmd, criterion.expect, criterion.pattern]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _passed_at(log_workdir: Path, plan_name: str, stage_name: str, head: str) -> set[str]:
    saved = (ledger.load_progress(log_workdir, plan_name, stage_name) or {}).get(_ACCEPTANCE_PASSED_KEY) or {}
    if saved.get("head_sha") != head:
        return set()
    return set(saved.get("criteria") or [])


def _save_passed_at(log_workdir: Path, plan_name: str, stage_name: str, head: str, keys: set[str]) -> None:
    """Load, set one key, save whole: `ledger.save_progress()` replaces
    `progress`, and review/scan and the final audit own other keys in it."""
    progress = ledger.load_progress(log_workdir, plan_name, stage_name) or {}
    progress[_ACCEPTANCE_PASSED_KEY] = {"head_sha": head, "criteria": sorted(keys)}
    ledger.save_progress(log_workdir, plan_name, stage_name, progress)


def evaluate(
    workdir: str | Path,
    stage_name: str,
    *,
    cycle_verdict: str | None = None,
    record: bool = True,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    reuse: AcceptanceReuse = AcceptanceReuse.PASSED_AT_HEAD,
) -> ShipDecision:
    """Run all three gates and compose their verdicts.

    `reuse` (default `PASSED_AT_HEAD`): a criterion whose command already
    passed at this head is not run again; the record marks it `reused`.

    `record=False` is for callers that want the verdict without appending to
    `cycles.jsonl` -- a dry run, or a second evaluation of the same unit
    that would otherwise double-count in every later query.

    `log_workdir` (defaults to `workdir`): see `cycles_log.record_dispatch()`'s
    own docstring -- `workdir` here is a PR unit's own worktree (acceptance
    criteria have to run against its actual code), but `cycles.jsonl` needs
    the TOP-LEVEL repo or the record is lost the moment `orchestrate.py`
    deletes this worktree on a successful merge -- which is exactly the
    call this function's own `record_ship()` makes right before that
    happens. `plan_name`, when given, is threaded straight through to every
    `cycles_log.record_*()` call below.
    """
    workdir = Path(workdir)
    log_workdir = Path(log_workdir) if log_workdir is not None else workdir
    outcomes = [
        _review_outcome(cycle_verdict),
        _acceptance_outcome(workdir, stage_name, record, log_workdir, plan_name, reuse),
    ]
    decision = ShipDecision(
        stage_name=stage_name,
        passed=all(o.passed for o in outcomes),
        outcomes=outcomes,
    )
    if record:
        cycles_log.record_ship(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            passed=decision.passed,
            gates={o.name: o.passed for o in outcomes}, reason=decision.reason,
        )
    return decision


def main(argv: list[str]) -> int:
    """CLI, same exit convention as the gates it composes.

        python3 -m reasona.ship_gate <stage_name> [workdir] [plan_name]

    Without `plan_name` there is no run directory to read the criteria
    from, and the acceptance gate reports "no criteria declared" --
    `evaluate()`'s own rule.
    """
    import sys

    if not argv:
        print("usage: python3 -m reasona.ship_gate <stage_name> [workdir] [plan_name]", file=sys.stderr)
        return 2
    decision = evaluate(
        argv[1] if len(argv) > 1 else ".", argv[0],
        plan_name=argv[2] if len(argv) > 2 else None, reuse=AcceptanceReuse.NONE,
    )
    print(decision.render(), file=sys.stderr)
    return 0 if decision.passed else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
