"""Append-only per-cycle finding log -- the measurement substrate every
later budget decision rests on.

**Why this exists.** dev-ralf's 3.5-month production record showed a 30%
follow-up-plan rate despite a 16-fix-cycle budget spread over five review
roles, which means the marginal return of the last reviewer was already
near zero -- but there was no way to tell WHICH role was carrying its
weight, because nothing recorded which gate first caught a finding that
turned out to matter. Cutting a reviewer without that record would be the
same guess that produced the current allocation. reasona has zero
production history, so instrumenting BEFORE the first real run costs
nothing and is the only moment it is free.

**What a record is.** One line per role dispatch (not per cycle) -- a scan
cycle runs bugbot and compliance, so it emits two lines sharing a
`(stage, cycle)`. Every MUST_FIX/ADVISORY finding is flattened into the
line with its `Finding.key()`, the same stable identity
`RecurrenceTracker` uses, so a finding can be followed across cycles and
across roles without re-deriving anything.

**What it is NOT.** Not a debug log and not a transcript -- the agent's raw
output already lives at `RoleRunResult.raw_output_path`. This carries only
the fields an attribution query needs, so it stays small enough to keep
forever and machine-readable enough that no parsing heuristics are needed
to query it later.

**The query it is built for.** Define an *effective* finding as one whose
path+symbol is touched again by a fix commit within N days. Then group by
`role` to get, per gate, how many effective findings it caught FIRST. That
distribution -- not an opinion about how many reviewers feel necessary --
is what makes it possible to decide which of review/bugbot/compliance/
final_audit to drop. Once `reasona.acceptance` lands, its AC ids join
here on the same `(stage_name, cycle)` key, splitting findings four ways:
caught by a gate only, by an AC only, by both, or by neither (a post-merge
defect, i.e. a hole in the AC design itself).

`.reasona/log/memory/*.md` is generated FROM this file, never hand-written --
see `reasona.memory`. That is what keeps the memory surface from
drifting into the prose bloat it exists to replace.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from reasona.finding_adapter import ReviewResult
from reasona.model_config import ResolvedModel

SCHEMA_VERSION = 1


#: How long `head_sha()` waits on `git rev-parse` before reading the head
#: as unknown.
_HEAD_READ_TIMEOUT_S = 30


def head_sha(workdir: Path) -> str | None:
    """Current HEAD, so a record can be correlated with the commits that
    followed it. Returns None outside a git repo, or when git does not
    answer within `_HEAD_READ_TIMEOUT_S`, rather than raising -- losing a
    measurement is never worth failing a PR cycle over.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=_HEAD_READ_TIMEOUT_S,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    return out.stdout.strip() or None


def cycles_path(workdir: str | Path) -> Path:
    """`<workdir>/.reasona/log/cycles.jsonl` -- `workdir` here MUST be the
    TOP-LEVEL target repo, never a per-PR-unit worktree (see the
    `log_workdir` parameter on every `record_*()` function below for why).
    Nothing under `.reasona/` is copied into a worktree (§3.58), so a
    unit worktree's own `.reasona/log/` would be a second, unread log.
    """
    return Path(workdir) / ".reasona" / "log" / "cycles.jsonl"


# Contract text is stored truncated. It has to be stored at all because
# `reasona.memory` groups recurrences by it -- the finding key alone
# cannot, since it hashes path+symbol+contract together and so never matches
# across two different files. It has to be truncated because this file is
# meant to be kept indefinitely, and an untruncated model-written paragraph
# per finding is what would eventually make that impractical.
_MAX_CONTRACT_CHARS = 300


def _finding_rows(result: ReviewResult) -> list[dict]:
    return [
        {
            "key": f.key(),
            "disposition": f.disposition.value,
            "severity": f.severity.value if f.severity else None,
            "path": f.path,
            "line": f.line,
            "symbol": f.symbol,
            "contract": (f.contract or "")[:_MAX_CONTRACT_CHARS] or None,
            # Carried because a MUST_FIX with incomplete evidence is a
            # different quality signal than one with full contract/scenario/
            # fix -- attribution should be able to tell them apart rather
            # than counting both as "the role found something".
            "contract_incomplete": f.contract_incomplete,
            # `JUDGED` (a reviewer decided this) vs `SEVERITY_MAPPED` (read
            # straight off a fixed severity table, `ocr`'s only path today)
            # -- the currently-default `MUST_FIX` threshold for
            # `SEVERITY_MAPPED` findings (critical/high -> MUST_FIX,
            # medium/low -> ADVISORY) is a reasoned default, not a measured
            # one; this field is what makes it measurable later against
            # `fix_account`'s own `not_fixed`/`reason_missing` outcomes and
            # `RecurrenceTracker`'s survival counts, per finding, without
            # re-deriving it from `role_prompt.py`'s prompt text
            # (docs/ARCHITECTURE.md §3.49).
            "disposition_basis": f.disposition_basis.value,
        }
        for f in result.findings
    ]


def record_dispatch(
    *,
    workdir: str | Path,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    stage_name: str,
    stage: str,
    cycle: int,
    role: str,
    model: ResolvedModel,
    result: ReviewResult,
    error_detail: str | None = None,
    session_id: str | None = None,
    fix_account: dict | None = None,
    returncode: int | None = None,
    duration_seconds: float | None = None,
    started_at: float | None = None,
    timed_out: bool = False,
    ci_discard_log: str | None = None,
    ci_fail_log: str | None = None,
) -> None:
    """Append one role dispatch's outcome. Never raises.

    `returncode`/`duration_seconds`/`timed_out` are the underlying
    `agent_dispatch.DispatchResult`'s own return, carried here as queryable
    fields rather than left buried inside `error_detail`'s free text
    (`"dispatch exit=124 ..."`, which requires knowing 124 is this
    project's own timeout convention, by hand, to mean anything). All
    three default to `None`/`False` for a caller with no `RoleRunResult` to
    read them from at all -- every pre-existing test call site that builds
    `record_dispatch()`'s arguments directly rather than through
    `pr_cycle.run_role()`'s own dispatch-collecting paths.

    `model` is the resolved model the dispatch actually ran on; its adapter,
    model and effort are recorded, so an escalation at a higher effort on
    the same model reads apart from the dispatch it escalated.

    `session_id` (`docs/plans/01-2-session-reuse.md` PR 5), when the
    dispatch resumed or created a session, is recorded next to `model` --
    two dispatches of one role that shared a conversation and two that did
    not are different evidence, and a reader of this file otherwise has no
    way to tell them apart. `None` for a dispatch that never touched a
    session at all (a provider with no session support, `final_audit`, or
    any caller predating PR 5) -- never an empty string standing in for
    "no session", so a reader can tell "not applicable" apart from
    "resolution somehow returned nothing".

    Called from `pr_cycle.run_pr_cycle()` after every `run_role_fn()`
    return, including dev fix dispatches (whose `ReviewResult` is normally
    empty -- the line still matters, because it is what marks the boundary
    between "findings before this fix" and "findings after it").

    **`workdir` and `log_workdir` are deliberately different parameters.**
    `workdir` is git-scoped -- `head_sha()` needs THIS unit's own worktree
    to record the commit the finding was evaluated against, which differs
    per unit and changes after every fix commit. `log_workdir` is where the
    record actually gets WRITTEN, and defaults to `workdir` only for
    callers that have not been updated to pass the real one -- production
    callers must pass the TOP-LEVEL repo explicitly, or the record is
    written inside a per-unit worktree that `worktree.remove_unit_worktree()`
    deletes outright on a successful merge, permanently losing it (a real
    incident: every successfully-shipped unit's cycle history and the
    `.reasona/log/memory/` notes generated from it vanished the moment its
    worktree was removed -- caught by an operator reading the file and
    finding it had no plan/PR/cycle tag at all, then finding it simply
    was not there for anything that had actually shipped).

    Instrumentation must never be able to fail a PR cycle, so every error
    is swallowed. A missing measurement is a cost; a cycle aborted by its
    own logger is a defect.

    `plan_name`, when given, is recorded alongside `stage_name` -- GitHub
    a GitHub issue: this file is repository-wide and kept forever, so every plan
    that ever used the same generic per-unit stage name (`pr-1`, `pr-2`,
    ... `plan-format.md`'s own default) writes into the same `stage_name`
    bucket. A reader keying purely on `stage_name` (`dashboard_state.
    _last_event_ts_by_stage()`) cannot tell one plan's `pr-1` from
    another's without this field to filter on.
    """
    try:
        path = cycles_path(log_workdir if log_workdir is not None else workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": time.time(),
            "head_sha": head_sha(Path(workdir)),
            "plan_name": plan_name,
            "stage_name": stage_name,
            "stage": stage,
            "cycle": cycle,
            "role": role,
            "model": model.model,
            "adapter": model.adapter,
            "effort": model.effort,
            "session_id": session_id,
            "role_status": result.role_status.value,
            "gate": result.gate(),
            "must_fix_count": len(result.must_fix),
            "advisory_count": len(result.advisory),
            # The DIRECTION, not just the fact: a role claiming FAIL over
            # empty sections and one claiming PASS over real findings are
            # different events with different responses, and the boolean
            # this replaced could not tell a later reader which happened.
            "verdict_mismatch": result.mismatch.value,
            # Why an ERROR happened, when the caller knows. `gate` alone
            # cannot distinguish an agent that ran out of turns from one
            # whose model was unavailable, and a measurement substrate that
            # records only the former loses the case worth acting on.
            "error_detail": error_detail,
            # `fix_account.summarize()` for a dev fix dispatch, `None` for
            # every other role (a reviewer writes no such lines). Recorded,
            # never acted on -- see that module's docstring on why a
            # builder's own report of its work is worth logging and not
            # worth trusting.
            "fix_account": fix_account,
            "findings": _finding_rows(result),
            "returncode": returncode,
            "duration_seconds": duration_seconds,
            # When the dispatch began (epoch). `ts` is when this row was
            # written -- after the whole batch, for parallel reviewers --
            # so `ts - duration_seconds` misplaces all but the slowest.
            "started_at": started_at,
            "timed_out": timed_out,
            # Where this dispatch's DISCARDED CI output was preserved in
            # full (`ci_gate.discard(preserve_dir=...)`), or `None` when
            # it discarded nothing. `error_detail` above carries only the
            # tail, bounded so it can sit in a prompt; a forensic read
            # starts from a query over this file and needs the path to the
            # unbounded copy, not an `ls` of a directory holding dozens of
            # files per unit. Measured: a truncated `error_detail` was the
            # only trace of a scan cycle reverted by a 13-test binary, and
            # which test failed was concluded to be gone.
            "ci_discard_log": ci_discard_log,
            # Where the failing gate output a CI-fix round was sent to
            # repair was kept in full (`ci_fix.run_rounds(preserve_dir=...)`),
            # or `None` for any other dispatch. A failure a round repairs is
            # never discarded, so `ci_discard_log` never names it:
            # target-repo plan 55's `audit_target_selection` failed
            # once, passed on the rerun, and left only a prompt's tail.
            "ci_fail_log": ci_fail_log,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 -- see docstring: never fail a cycle
        pass


def record_decision(
    *,
    workdir: str | Path,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    stage_name: str,
    stage: str,
    cycle: int,
    action: str,
    reason: str,
    escalated_model: str | None = None,
    escalation_trigger: str | None = None,
    evidence: dict | None = None,
) -> None:
    """Append the deterministic gate decision that followed a cycle's
    dispatches.

    Separate from `record_dispatch` because the decision is a property of
    the CYCLE, not of any one role -- and because "which rule ended this
    PR" (budget exhaustion vs. recurrence vs. non-convergence) is exactly
    what a later budget-shape review needs, and it is not recoverable from
    the finding rows alone.

    `workdir` vs `log_workdir`, `plan_name`: see `record_dispatch()`'s own
    docstring -- identical split, identical reason.
    """
    try:
        path = cycles_path(log_workdir if log_workdir is not None else workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": time.time(),
            "plan_name": plan_name,
            "stage_name": stage_name,
            "stage": stage,
            "cycle": cycle,
            "kind": "decision",
            "action": action,
            "reason": reason,
            "escalated_model": escalated_model,
            # WHICH deterministic trigger escalated -- worker.md's three
            # (`cross_reviewer_convergence` | `observed_recurrence` |
            # `scope_exceeded`) plus this project's own fourth, `diverging`
            # (`cycle_gate.RecurrenceTracker.escalation_decision()`), None
            # when nothing did. `escalated_model` alone says only THAT a
            # swap happened -- attribution needs the signal, which is
            # exactly what a later budget-shape review is trying to weigh.
            "escalation_trigger": escalation_trigger,
            # The keys the escalation decision actually compared
            # (`cycle_gate.GateDecision.evidence`), `None` outside a
            # FIX_REQUIRED cycle. `escalation_trigger` records WHICH rule
            # fired; this records what it had to fire ON, which is the only
            # way a later reader can tell a trigger that correctly stayed
            # quiet from one that never had matching input at all.
            "evidence": evidence,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def record_acceptance(
    *,
    workdir: str | Path,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    stage_name: str,
    results: list[dict],
    declared: bool,
) -> None:
    """Append a PR unit's acceptance-criteria outcome.

    This is the row that makes the four-way attribution split computable at
    all. Findings alone answer "which gate caught something"; joining them
    against AC outcomes on `stage_name` answers the question that actually
    decides the review budget -- whether a gate caught anything an executable
    criterion would not have caught by itself.

    `declared=False` (a unit whose plan named no criteria) is recorded
    rather than skipped: AC coverage is the measurement that decides when
    an undeclared unit should stop being a warning and start being a
    refusal, and a row that is never written cannot be counted.

    `workdir` vs `log_workdir`, `plan_name`: see `record_dispatch()`'s own
    docstring -- identical split, identical reason.
    """
    try:
        path = cycles_path(log_workdir if log_workdir is not None else workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": time.time(),
            "head_sha": head_sha(Path(workdir)),
            "plan_name": plan_name,
            "stage_name": stage_name,
            "kind": "acceptance",
            "declared": declared,
            "passed": all(r.get("passed") for r in results) if results else declared is False,
            "criteria": [
                {
                    "id": r.get("id"),
                    "expect": r.get("expect"),
                    "passed": r.get("passed"),
                    "exit_code": r.get("exit_code"),
                    "error": r.get("error"),
                    # A pass the gate kept from an earlier run at this head.
                    **({"reused": True} if r.get("reused") else {}),
                }
                for r in results
            ],
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def record_ci_event(
    *,
    workdir: str | Path,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    stage_name: str | None,
    event: str,
    check: str,
    attempts: int,
) -> None:
    """Append one time the watch reached green without a check failing
    honestly on this code.

    Two events, both from `gh_review.run_gh_review()`:

    * `rerun` -- the check crashed on GitHub's own infrastructure and was
      re-dispatched. A rerun that then passes is indistinguishable from a
      check that passed the first time, on GitHub and in this pipeline's
      own result, which is precisely why the attempt is recorded here.
    * `skipped` -- the check never produced a verdict, exhausted its rerun
      budget, and `gh_unresolved: skip` proceeded past it. `apply_skips()`
      then rewrites the snapshot's CI state from failing to passing, so
      nothing downstream can tell this apart from a green either.

    Neither is a defect. Both are the pipeline deciding a check does not
    have to grade this code, and a decision like that has to leave a
    record. It has to be a DURABLE one: the question these answer -- was
    this PR's green a real green -- is asked long after the watch that
    made the decision returned, so a field on its result cannot carry it.

    `workdir` vs `log_workdir`, `plan_name`: see `record_dispatch()`'s own
    docstring -- identical split, identical reason.
    """
    try:
        path = cycles_path(log_workdir if log_workdir is not None else workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": time.time(),
            "head_sha": head_sha(Path(workdir)),
            "plan_name": plan_name,
            "stage_name": stage_name,
            "kind": "ci_event",
            "event": event,
            "check": check,
            "attempts": attempts,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def record_round_recurrence(
    *,
    workdir: str | Path,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    stage_name: str,
    round_num: int,
    compared: int,
    judged: int,
    restated: Mapping[str, Sequence[str]] | None,
) -> None:
    """Append the recurrence judge's pairing of one final round's audit
    findings with every earlier round's (§3.275) -- recorded, never acted
    on: blocking across rounds stays on verbatim keys.

    `compared` counts the earlier rounds' findings, `judged` this round's
    findings the judge was asked about. `restated` is None when the
    judge's answer was unusable, apart from `{}` (judged, nothing paired).
    No `stage`/`cycle` field: `cycles_query.budget_report()` reads those
    as per-stage cycle counts, and a round number is not one.
    """
    try:
        path = cycles_path(log_workdir if log_workdir is not None else workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": time.time(),
            "plan_name": plan_name,
            "stage_name": stage_name,
            "kind": "round_recurrence",
            "round": round_num,
            "compared": compared,
            "judged": judged,
            "restated_keys": None if restated is None else {k: list(v) for k, v in sorted(restated.items())},
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def record_ship(
    *,
    workdir: str | Path,
    log_workdir: str | Path | None = None,
    plan_name: str | None = None,
    stage_name: str,
    passed: bool,
    gates: dict[str, bool],
    reason: str,
) -> None:
    """Append the composed pre-merge verdict and which sub-gate decided it.

    Recorded separately from the individual gates because "what stopped this
    unit from shipping" is a question about the composition, and a reader
    reconstructing it from three independent rows would have to re-implement
    the composition rule to do so.

    `workdir` vs `log_workdir`, `plan_name`: see `record_dispatch()`'s own
    docstring -- identical split, identical reason. This one matters most
    of all: a unit's ship verdict is recorded right before `orchestrate.py`
    deletes its worktree on a successful merge (§3.11.1) -- the ONE record
    most likely to be lost if `log_workdir` is left to default.
    """
    try:
        path = cycles_path(log_workdir if log_workdir is not None else workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": time.time(),
            "head_sha": head_sha(Path(workdir)),
            "plan_name": plan_name,
            "stage_name": stage_name,
            "kind": "ship",
            "passed": passed,
            "gates": gates,
            "reason": reason,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def read_records(workdir: str | Path) -> list[dict]:
    """Every record, in append order. Malformed lines are skipped rather
    than raising -- a partially-written final line (killed mid-run) must
    not make the whole history unreadable.
    """
    path = cycles_path(workdir)
    if not path.is_file():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows
