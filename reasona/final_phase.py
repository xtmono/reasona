"""The last third of a unit's pipeline: pre-ship sync -> `gh-pr` -> `gh-review` ->
final phase (`sync -> final_audit -> ship_gate`, one self-verifying loop) ->
squash-merge -- this module's own `run_final_stage()` composes them in that
order. A
merging unit defers its `gh-review` watch until the final phase has pushed,
so GitHub CI is waited on once, for the head that is merged (§3.374). The
round loop runs AFTER gh-pr/gh-review so that a gh-review fix commit is
re-verified before squash-merge, see docs/ARCHITECTURE.md §3.14.5.

**Why ship_gate moved behind sync and final_audit.** `ship_gate.evaluate()`
runs `acceptance.run_all()` against whatever is on disk at call time. Both
`sync_main()` (merging `origin/main` in) and `run_final_audit()`'s own
dev-fix loop change what is on disk. Calling ship_gate BEFORE either of them
-- the original order -- stamps a PASS on code that is not what actually
ends up in the PR: a sync-time conflict fix or an audit fix made after that
PASS is never re-verified before the squash-merge that ships it. Moving
ship_gate to run only after sync and the audit have both settled closes
that gap; see docs/ARCHITECTURE.md §3.11.2 for the fuller argument.

**Why sync got its own bounded fix loop instead of a one-shot block.** A
merge conflict is a defect exactly like a review finding -- dev can resolve
it -- not an external failure like a missing `gh` binary. Treating it as an
immediate terminal block contradicted this project's own completion
contract: reasona is supposed to run to a shipped PR unless something
truly outside its control (network, `gh`, `git` itself) stops it.
`run_sync_cycle()` now dispatches dev to resolve conflict markers and
conclude the merge, bounded by the `"sync"` stage of the same `FixBudget`
(`MAX_SYNC_CYCLES`), the same shape as every other stage in this pipeline.

**Why the tail is a round-bounded outer loop, not three linear steps.**
Either sync or final_audit can still change code in a given pass. If either
one did, that pass's ship_gate verdict already covers something the OTHER
step never saw operating on the pre-change tree, so the whole
sync -> final_audit -> ship_gate sequence runs again. `run_final_phase()`
tracks whether anything changed in a round and only accepts the round's
ship_gate verdict once a round changes nothing.

**What actually stops a stuck round is key recurrence, not round count.**
`MAX_FINAL_PHASE_ROUNDS` still bounds the loop -- base moving faster than
this pipeline can settle is not something retrying forever would fix -- but
it is a pure backstop as of target-repo: a large PR whose
`final_audit` raises a genuinely DIFFERENT, real finding every round (each
fixed and PASSed cleanly within its own round) used to fail purely on round
COUNT, with nothing actually stuck. The round loop itself now tracks every
MUST_FIX key `final_audit` has EVER reported across every round; a key
resurfacing after an earlier round already marked it fixed blocks
immediately, on that recurrence itself -- the same identity notion
`observed_recurrence` already trusts everywhere else in this pipeline,
applied at the round boundary instead of the cycle boundary. This is why
`MAX_FINAL_PHASE_ROUNDS`'s own default is raised to match
`MAX_TOTAL_FIX_CYCLES`: it can never bind before that shared budget does,
since a round that changes anything spends at least one cycle from it.

**Merging is opt-in.** `merge=False` is the default and stops after the PR
exists. A squash-merge is outward-facing and hard to undo -- it rewrites the
default branch of a real repository -- so the caller has to ask for it
explicitly rather than discover it happened. Everything up to that point
(sync, audit, message construction, PR creation) is safe to run repeatedly.

**What still fails loudly rather than being retried.** `gh` missing, `gh`
unauthenticated, a non-conflict sync failure (fetch failure, unreadable
remote), a malformed squash title: these are genuinely outside dev's
ability to fix by editing files, so each still returns a `blocked` status
immediately rather than entering a fix loop that could never converge.

**A PR that has fallen behind base at the final pre-merge check, or a
squash-merge race, is DIFFERENT -- these are the SAME race class the
final phase's own sync already handles**, so they re-enter the round
loop at round+1: `run_final_stage()` retries the WHOLE final phase (sync -> final
audit -> ship_gate) from the top, bounded by the SAME
`MAX_FINAL_PHASE_ROUNDS` -- never a bare one-off retry of just the merge
call. Any OTHER merge failure (auth/permission, PR state) still blocks
immediately, matching everything else in this list.
"""

from __future__ import annotations

import json
import posixpath
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path

from reasona import (
    _shell, ci_fix, ci_gate, config_file, console, cycles_log, fix_account, ledger, plan_compile, plan_contract,
    pr_template, run_artifacts, squash,
)
from reasona import gh_review as gh_review_mod
from reasona.agent import warmup, worktree_guard
from reasona.agent.providers import registry
from reasona.cycle_gate import (
    FINAL_CONVERGENCE_WINDOW,
    MAX_FINAL_PHASE_ROUNDS,
    MAX_INCONCLUSIVE_ATTEMPTS,
    ConvergenceTracker,
    FixBudget,
    RecurrenceTracker,
    evaluate,
)
from reasona import finding_adapter
from reasona.finding_adapter import Finding, ReviewResult, RoleStatus
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import (
    RoleRunResult,
    _gate_fix,
    _hold_missing_block,
    _missing_prompt_reason,
    _report_unmoved_head,
    _run_dev_fix,
    _current_unit_manifest,
    _carry_fingerprint,
    _manifest_fingerprint,
    _uncommitted_notice,
    repo_bound,
    restated_keys,
    run_role,
)
from reasona.prompt_profile import resolve_prompt
from reasona.ship_gate import GateOutcome, ShipDecision
from reasona.squash import SquashMessage

MERGED = "merged"
PR_OPEN = "pr_open"
BLOCKED = "blocked"
# sync resolved a SUBSTANTIVE merge conflict (`parse_conflict_kind()`) --
# gh-pr/gh-review/squash-merge never ran this call. `orchestrate.py`'s
# `_process_unit()` is what re-invokes `pr_cycle.run_pr_cycle()` on seeing
# this, then retries the final stage -- see `docs/ARCHITECTURE.md` §3.14.4.
NEEDS_REVIEW = "needs_review"
# A `reasona stop` request (`ledger.stop_requested()`) honored mid-phase
# -- distinct from BLOCKED because nothing is wrong, the operator asked to
# pause. Resumes the ordinary way on a plain re-run, same as any other
# interruption; see `FinalPhaseStopped`'s own docstring for the mechanism.
STOPPED = "stopped"


@dataclass
class TailResult:
    stage_name: str
    status: str  # MERGED | PR_OPEN | BLOCKED | NEEDS_REVIEW
    reason: str
    pr_url: str | None = None
    squash_message: SquashMessage | None = None
    final_audit: RoleRunResult | None = None
    role_results: list[RoleRunResult] = field(default_factory=list)
    ship_decision: ShipDecision | None = None
    # The files this unit ACTUALLY changed, `git diff --name-only
    # <base>...HEAD`. Captured before the squash-merge, because
    # `orchestrate.py` removes a merged unit's worktree straight afterwards
    # and it can no longer be computed then. Feeds
    # `plan_report.scope_divergence()`; empty when the capture failed or
    # the unit never reached the merge step.
    changed_files: list[str] = field(default_factory=list)
    # The unit's `files:` as its worktree's plan read at the same moment,
    # then the plan document (`_live_manifest()`): what it had widened its
    # own declaration to. Feeds `plan_report.scope_divergence()`'s
    # per-unit check; empty when there was no plan to read.
    declared_files: list[str] = field(default_factory=list)
    # The squash commit this unit put on the base branch, when the merge
    # succeeded and `gh` could name it (`merge_commit_sha()`). Feeds
    # `reasona.merge_ci`, which reads the BASE BRANCH's own CI verdict for
    # it once the run is over -- a different workflow run from the PR's own
    # checks, and the only one that grades the code as it actually landed.
    merge_sha: str | None = None

    @property
    def blocked(self) -> bool:
        return self.status == BLOCKED

    def render(self) -> str:
        line = f"  [{self.status:>8}] {self.stage_name}: {self.reason}"
        return f"{line}\n             {self.pr_url}" if self.pr_url else line


# --- shell helpers ----------------------------------------------------------

_run = _shell.run  # see reasona/_shell.py -- shared across every git/gh caller


#: Appended to every reason `gh_available()` returns -- this BLOCKED
#: outcome is an environment problem checked fresh on every unit's own
#: ship attempt (this function's own docstring), not a stall in the code
#: this pipeline reviewed, so the recovery is never "start over": the
#: ledger already recorded every earlier unit's shipped state, and a
#: plain re-run of the same `run-plan` command picks up exactly where
#: this one left off. Measured (project-d, plan 01, 2026-09-23): `gh`
#: went missing from `PATH` mid-run (a `mise` upgrade deleted the old
#: install dir the run's own inherited `PATH` still pointed at), and the
#: BLOCKED reason alone gave the operator no hint that fixing the
#: environment and re-running was the whole recovery -- they had to
#: already know this pipeline's own resume behavior to try it.
_GH_UNAVAILABLE_SUFFIX = " -- fix this and re-run the same command; the ledger resumes from here"


def gh_available(workdir: Path) -> str | None:
    """None when `gh` is usable, else the reason it is not.

    Checked before anything is attempted rather than discovered halfway
    through: a tail that syncs and audits and only then finds it cannot
    create a PR has spent an audit for nothing.
    """
    if shutil.which("gh") is None:
        return "gh CLI is not on PATH" + _GH_UNAVAILABLE_SUFFIX
    code, _, err = _run(["gh", "auth", "status"], workdir, timeout=30, retries=2)
    if code != 0:
        return (
            f"gh is not authenticated ({err.strip().splitlines()[0] if err.strip() else 'auth status failed'})"
            + _GH_UNAVAILABLE_SUFFIX
        )
    return None


# --- steps ------------------------------------------------------------------

def _conflicted_files(workdir: Path) -> list[str]:
    code, out, _ = _run(["git", "diff", "--name-only", "--diff-filter=U"], workdir)
    return [p for p in out.splitlines() if p.strip()] if code == 0 else []


def merge_title(base: str) -> str:
    """The title of a commit merging `base` in: `Merge origin/main`.

    git's default title names the current branch, and a unit branch's name
    (`reasona/<plan>/<unit>`) carries the plan's name and unit number --
    what a target repository's commit rules can forbid. A conflicted merge
    keeps this title in `MERGE_MSG`, so dev's `git commit --no-edit` lands
    it too."""
    return f"Merge {base}"


def sync_main(workdir: Path, *, base: str = "origin/main") -> tuple[bool, str]:
    """Fetch and merge `base` into the current branch.

    Merge, not rebase: the branch may already be pushed, and rebasing
    published history forces every later push to be a force-push, which the
    final pre-merge check then cannot distinguish from someone else's work
    being overwritten.

    **A conflict is left in place, not auto-aborted.** `run_sync_cycle()`
    resolves it by dispatching dev against the in-progress merge (conflict
    markers still on disk, `MERGE_HEAD` still set) -- aborting here would
    erase exactly the state dev needs to see. Any OTHER merge failure (fetch
    failed, no conflict markers to point to) is not something dev editing
    files can fix, so that case still aborts and returns a plain failure.

    Used to also discard a synced `.reasona/reasona.yml` copy here first
    (`worktree.discard_synced_config()`, a GitHub issue) -- that copy no
    longer exists at all (`worktree.py` no longer writes one into a unit
    worktree; every config/prompt read this project makes already resolves
    against the top-level repo directly), so there is nothing left to
    discard before this merge runs.
    """
    remote = base.split("/", 1)[0] if "/" in base else "origin"
    code, _, err = _run(["git", "fetch", remote], workdir, retries=2)
    if code != 0:
        return False, f"git fetch {remote} failed: {_shell.brief(err, 200)}"

    left = ci_gate.commit_left_behind(workdir)
    note = f"{left_behind_line(left)}; " if left else ""

    code, out, err = _run(["git", "merge", "--no-edit", "-m", merge_title(base), base], workdir)
    if code == 0:
        return True, f"{note}up to date with base"

    paths = _conflicted_files(workdir)
    if paths:
        return False, f"{note}merge conflict with {base} in: {', '.join(paths[:5])}"
    _run(["git", "merge", "--abort"], workdir)
    return False, f"{note}merge with {base} failed: {(err or out).strip()[:200]}"


def left_behind_line(files: tuple[str, ...]) -> str:
    """What `ci_gate.commit_left_behind()` committed, for `run.log`."""
    shown = ", ".join(files[:5]) + (", ..." if len(files) > 5 else "")
    return f"committed {len(files)} file(s) left uncommitted in the worktree: {shown}"


_CONFLICT_KIND_RE = re.compile(r"^CONFLICT_KIND:\s*(mechanical|substantive)\s*$", re.IGNORECASE | re.MULTILINE)


def parse_conflict_kind(text: str) -> str:
    """The dev role's own self-report of whether ITS conflict resolution was
    `"mechanical"` (import order, formatting, a line moved -- no semantic
    change) or `"substantive"` (overlapping logic, the same function edited
    on both sides -- a real code change review/scan never saw). Defaults to
    `"substantive"` when the marker is missing or unparseable -- the same
    "an unanswerable routing question never narrows scope" rule
    `_safe_recheck_route()` already follows: guessing MECHANICAL on missing
    evidence could let a real conflicting change skip re-review entirely,
    which is the one direction this decision must never guess in.
    """
    match = _CONFLICT_KIND_RE.search(text)
    return match.group(1).lower() if match else "substantive"


def _build_conflict_fix_prompt(base: str, conflicted_files: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in conflicted_files)
    return "\n".join(
        [
            f"Merging {base} into this branch produced conflicts in the files "
            "below. Resolve every conflict marker in each of them, keeping "
            f"both this branch's intent and {base}'s changes where they do "
            "not contradict, then stage the resolved files and run "
            "`git commit --no-edit` to conclude the merge. Do not touch any "
            "file not listed here.",
            "Before you start: when done, you will end your output with `CONFLICT_KIND: "
            "mechanical` or `CONFLICT_KIND: substantive` on its own final line -- exact rule "
            "repeated after the file list below.",
            "",
            listed,
            "",
            "When you are completely done, on its own final line write "
            "exactly one of:",
            "CONFLICT_KIND: mechanical",
            "CONFLICT_KIND: substantive",
            "",
            "Write `mechanical` ONLY if your resolution involved no semantic "
            "change at all (e.g. import order, formatting, a line moved "
            "without altering behavior). Write `substantive` if resolving "
            "the conflict required combining or reconciling actual logic "
            "changes from both sides -- when in doubt, write `substantive`.",
        ]
    )


def _run_conflict_fix(
    *, workdir: Path, base: str, conflicted_files: list[str],
    dev_model: ResolvedModel, rundir: Path, cycle: int, run_role_fn, label: str,
    phase: str, name_scope: str | None,
) -> RoleRunResult:
    return run_role_fn(
        workdir=workdir, role="backend", label=label,
        phase=phase, name_scope=name_scope, suffix=("sync", "conflict"),
        prompt=_build_conflict_fix_prompt(base, conflicted_files),
        model=dev_model, rundir=rundir, cycle=cycle,
    )


#: What the sync stage tells a CI-fix dispatch it is looking at.
SYNC_CI_FIX_LEAD = (
    "The merge conflict resolution you just committed does not pass this "
    "project's fast CI check. Fix the problem in place, on top of the commit "
    "you just made -- keep the merge and its conflict-resolution intent, do "
    "not undo or re-open the merge, then stage and commit the fix."
)


DISCARDED_CI_FIX_LEAD = (
    "Your fix on the previous cycle failed this project's fast CI check, so it was "
    "reverted away -- the findings below are still open and that work is gone from "
    "the tree (a copy is kept under a rescue ref). Read the CI output first and fix "
    "what it names, then re-apply the fix for the findings, then stage and commit. "
    "Do not re-run the CI command yourself; it runs again after you return."
)


def run_sync_cycle(
    *,
    workdir: Path,
    repo_workdir: Path | None = None,
    pr_title: str,
    resolved: dict[str, ResolvedModel],
    rundir: Path,
    budget: FixBudget,
    base: str = "origin/main",
    run_role_fn=run_role,
    resolve_models_fn=None,
    plan_name: str | None = None,
    label: str = "sync",
    stage_name: str | None = None,
    round_num: int | None = None,
    phase: str = "final-preship",
    ci_scope: ci_gate.CiScope = ci_gate.CiScope.FROM_PR,
) -> tuple[str, str, list[RoleRunResult], bool, bool]:
    """Sync with `base`, resolving a conflict via dev instead of blocking on it.

    `round_num`, when given, is this call's own round in `run_final_phase()`'s
    round loop -- its conflict-fix/CI-fix dispatches then name under
    `phase="final"`, `name_scope=f"r{round_num}"`, and `phase` is ignored.
    Omitted (`None`), they name under `phase` with no scope -- the default
    `"final-preship"` for the pre-ship sync in `run_final_stage()`, which has
    no round of its own (the plan's own field table: `final-preship` runs
    after the last round has finished). A sync outside the final phase
    entirely -- `orchestrate.py`'s resume sync, which runs before cycle-0 --
    passes its own phase, because naming its dispatches `final-preship` would
    claim a stage that unit has not reached.

    `stage_name`, when given, is threaded into `cycles_log.record_dispatch()`
    for this call's own conflict-fix/CI-fix dispatches -- omitted (`None`),
    those dispatches are simply never recorded to `cycles_log` at all
    (a real, pre-existing gap this closes: `_run_dev_fix()`'s own dispatches
    inside `run_final_audit()`/`run_ship_cycle()` already got logged, but
    this function's never did). Every production caller (`run_final_phase()`'s
    round loop, `run_final_stage()`'s pre-ship sync) already has its own
    `stage_name` in scope to pass through.

    `label`, when the caller gives a scope-specific one (e.g. `"sync-r2"`
    for `run_final_phase()`'s round 2), prefixes the conflict-fix/CI-fix
    dispatch filenames (`{label}-conflict-c{cycle}.log`/`{label}-ci-c{cycle}
    .log`) so two calls to this function -- the pre-ship sync in `run_
    final_stage()` and each round's own sync inside `run_final_phase()` --
    never overwrite each other's dispatch logs even when their own `cycle`
    counters coincide. Defaults to the bare `"sync"` -- unchanged behavior
    for a caller that never distinguishes scope.

    `repo_workdir`, when given, is the top-level target repo -- used only
    for the post-fix `ci: fast:` command lookup below, same reasoning as
    `run_pr_cycle()`'s own `workdir` vs `repo_workdir` split: `workdir`
    here is this unit's own worktree, which carries no
    `.reasona/reasona.yml` (§3.58). Defaults to `workdir` when not given.

    Returns `(status, reason, dispatches, changed, substantive)`. `status`
    is `"ok"` (in sync, whether or not a conflict needed resolving),
    `"blocked"` (a non-conflict sync failure, or the `"sync"` stage budget
    ran out while still conflicted), or `"stopped"` (`plan_name` given and
    `ledger.stop_requested()` honored right before what would have been
    this call's own conflict-fix dispatch -- see that function's own
    module comment). `changed` is True iff a
    conflict-resolution commit, or a fix for the merge's CI, was made this
    call -- the caller uses it to decide whether `final_audit` and
    `ship_gate` need to run again on top of it. A merge with no conflict
    gets the same CI check when it changed a source file this unit changed
    too (`ci_gate.merged_into_own_source()`). `substantive` is True iff ANY conflict resolution this call made
    was self-reported (`parse_conflict_kind()`) as substantive rather than
    mechanical -- `run_final_phase()` uses it to force a full
    `pr_cycle.run_pr_cycle()` re-review before the unit is allowed past
    this tail (the mechanical/substantive distinction,
    `docs/ARCHITECTURE.md` §3.14.4).
    """
    log_workdir = Path(repo_workdir) if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role_fn, repo_workdir)
    naming_phase, naming_scope = (
        ("final", f"r{round_num}") if round_num is not None else (phase, None)
    )
    dispatches: list[RoleRunResult] = []
    changed = False
    substantive = False
    cycle = 0

    def _merge_ci(pre_head: str | None, dev_limits: dict, models: dict) -> str | None:
        """Run the CI check on the merge commit just made, and dev fix rounds
        while it fails. Returns why the unit blocks, or `None` once it passes.
        `pre_head` is HEAD before the merge."""
        # The unit's whole diff against the base it just merged picks the
        # check: a unit with no source of its own brings none to meet the
        # base's code, so its merge commit gets the check its fixes get.
        change_kind = ci_gate.classify_change(workdir, base)
        project_cfg, global_cfg = config_file.load_project(log_workdir), config_file.load_global()
        sync_ci_command = {
            "source": config_file.resolve_ci_command("fast", project_cfg, global_cfg),
            "doc": config_file.resolve_ci_command("doc", project_cfg, global_cfg),
            "neither": None,
        }[change_kind]
        if skip := ci_gate.checks_skip(ci_scope, log_workdir):
            console.report(pr_title, f"{label}: CI on the merge commit skipped by {skip}")
            sync_ci_command = None
        # Folded into the resolution commit before the gate reads it. The
        # baseline is `pre_head` -- only how the formatter knows this
        # dispatch committed something of its own to amend, never a revert
        # target: nothing here calls `ci_gate.discard()`.
        ci_format_command = config_file.resolve_ci_command(
            "format", config_file.load_project(log_workdir), config_file.load_global(),
        )
        if sync_ci_command:
            console.report(
                pr_title, f"{label}: running {change_kind} CI check on the merge commit ({sync_ci_command!r})",
            )
        ci_run = ci_fix.note_formatted(
            ci_gate.run_fast(
                workdir, sync_ci_command, pre_fix_head=pre_head,
                timeout=dev_limits["ci_fast_timeout_s"],
                format_command=ci_format_command,
            ),
            subject=pr_title, what=f"{label}: sync CI",
        )
        # Fix rounds share this function's `cycle` counter with the conflict
        # fix above, so every dispatch this sync makes carries its own name.
        pre_ci_fix_head: str | None = None

        def _sync_ci_fix(round_num: int, prompt: str, fail_log: str | None) -> None:
            nonlocal cycle, pre_ci_fix_head
            cycle += 1
            pre_ci_fix_head = cycles_log.head_sha(workdir)
            ci_fix_result = run_role_fn(
                workdir=workdir, role="backend", label=f"{label}-ci",
                phase=naming_phase, name_scope=naming_scope, suffix=("sync", "ci"),
                prompt=prompt, model=models["dev"], rundir=rundir, cycle=cycle,
            )
            dispatches.append(ci_fix_result)
            if stage_name:
                cycles_log.record_dispatch(
                    workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                    stage="sync", cycle=cycle,
                    role=ci_fix_result.role, model=models["dev"],
                    result=ci_fix_result.review_result, error_detail=ci_fix_result.error_detail,
                    session_id=ci_fix_result.session_id or None,
                    returncode=ci_fix_result.returncode, duration_seconds=ci_fix_result.duration_seconds,
                    started_at=ci_fix_result.started_at, timed_out=ci_fix_result.timed_out, ci_fail_log=fail_log,
                )

        sync_fixes = ci_fix.run_rounds(
            ci_run,
            rerun=lambda: ci_gate.run_fast(
                workdir, sync_ci_command, pre_fix_head=pre_ci_fix_head,
                timeout=dev_limits["ci_fast_timeout_s"],
                format_command=ci_format_command,
            ),
            dispatch=_sync_ci_fix, lead=SYNC_CI_FIX_LEAD,
            budget=budget, stage="sync", limits=lambda: dev_limits,
            subject=pr_title, what=f"{label}: sync CI", preserve_dir=rundir,
        )
        if not sync_fixes.ci.passed:
            summary = ci_fix.block_summary(sync_fixes.ci, rundir)
            if sync_fixes.stop is ci_fix.CiStop.HOST:
                return f"sync CI {summary} -- {ci_fix.host_block(sync_fixes.ci)}"
            why = "unchanged by the last fix" if sync_fixes.stop is ci_fix.CiStop.REPEAT else "budget exhausted"
            return f"sync CI {summary} and {why}"
        return None

    while True:
        # Re-resolved every iteration -- same reasoning as `pr_cycle.py`'s
        # review/scan loops.
        dev_limits = config_file.resolve_limits(
            config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        models = resolve_models_fn() if resolve_models_fn is not None else resolved
        # Idempotent cleanup: aborts a merge left over from a prior
        # iteration where dev edited the conflict markers but did not
        # conclude the merge with a commit. A no-op when nothing is
        # in progress.
        _run(["git", "merge", "--abort"], workdir)
        # Before the pre-merge head is taken: `sync_main()` would commit them
        # too, and the commit would then read as base changing this unit's
        # own files (`ci_gate.merged_into_own_source()`).
        if left := ci_gate.commit_left_behind(workdir):
            console.report(pr_title, f"{label}: {left_behind_line(left)}")
        pre_sync_head = cycles_log.head_sha(workdir)
        ok, reason = sync_main(workdir, base=base)
        if ok and (pre_sync_head is None or not ci_gate.merged_into_own_source(workdir, pre_sync_head, base)):
            return "ok", reason, dispatches, changed, substantive

        # A merge with no conflict that brought another unit's change into
        # a source file this unit changed too: nothing else builds the
        # merged tree before it ships (`ci_gate.merged_into_own_source()`).
        if ok:
            console.report(pr_title, f"{label}: base changed this unit's source files, checking the merge")
            merge_head = cycles_log.head_sha(workdir)
            blocked = _merge_ci(pre_sync_head, dev_limits, models)
            if blocked:
                return "blocked", blocked, dispatches, changed, substantive
            if cycles_log.head_sha(workdir) != merge_head:
                changed = True
                push_backup(workdir, plan_name=plan_name, stage_name=stage_name, label=f"{label} merge CI fix")
            return "ok", reason, dispatches, changed, substantive

        conflicted = _conflicted_files(workdir)
        if not conflicted:
            return "blocked", reason, dispatches, changed, substantive
        if not budget.can_spend("sync", limits=dev_limits):
            _run(["git", "merge", "--abort"], workdir)
            return "blocked", f"sync budget exhausted: {reason}", dispatches, changed, substantive

        # Checked right before the actual fix dispatch below -- a genuine
        # conflict was just confirmed, so this is the last safe point before
        # spending a cycle on it. See `ledger.request_stop()`'s own module
        # comment; only meaningful with `plan_name` (never fires for a
        # caller outside ledger-scoped resume).
        # A `--after-pr`-scoped request (non-empty `targets`) is not for
        # this loop -- only `run_plan()`'s own unit-boundary check knows
        # whether THIS unit is inside that closure, so a scoped request is
        # left untouched here for that check to consume.
        if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
            console.report(
                pr_title,
                f"stop honored -- stopping before sync conflict-fix cycle {cycle + 1} (after {cycle} completed)",
            )
            _run(["git", "merge", "--abort"], workdir)
            return "stopped", "stop requested -- resume with a plain re-run", dispatches, changed, substantive

        budget.spend("sync")
        cycle += 1
        console.report(
            pr_title,
            f"sync: conflict in {len(conflicted)} file(s), dispatching fix cycle {cycle} "
            + budget.position("sync", dev_limits),
        )
        pre_conflict_head = cycles_log.head_sha(workdir)
        fix_result = _run_conflict_fix(
            workdir=workdir, base=base, conflicted_files=conflicted,
            dev_model=models["dev"], rundir=rundir, cycle=cycle, run_role_fn=run_role_fn,
            label=f"{label}-conflict", phase=naming_phase, name_scope=naming_scope,
        )
        dispatches.append(fix_result)
        if stage_name:
            cycles_log.record_dispatch(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                stage="sync", cycle=cycle,
                role=fix_result.role, model=models["dev"],
                result=fix_result.review_result, error_detail=fix_result.error_detail,
                session_id=fix_result.session_id or None,
                returncode=fix_result.returncode, duration_seconds=fix_result.duration_seconds,
                started_at=fix_result.started_at, timed_out=fix_result.timed_out,
            )
        changed = True
        if fix_result.raw_output_path.is_file():
            kind = parse_conflict_kind(fix_result.raw_output_path.read_text(encoding="utf-8"))
        else:
            kind = "substantive"  # no output at all -- same fail-safe default
        substantive = substantive or (kind == "substantive")

        # N-B: a mechanical conflict runs $CI_FAST, commits, then retries
        # the merge. The conflict-resolution commit just made must
        # itself pass $CI_FAST before this cycle counts as resolved. Unlike
        # the fix gate, which discards a fix its repair rounds could not save
        # (`ci_gate.discard()`), reverting here would be wrong -- there is no
        # "pre-fix" state to revert to that is not also the unresolved
        # conflict itself, so a revert would destroy the very resolution
        # just committed. The top of this loop's next iteration would call
        # `sync_main()` again and, since the merge commit already landed,
        # get an immediate "up to date" and return "ok" -- silently
        # ignoring a CI failure -- so instead the CI-fail/re-fix exchange
        # happens right here, still spending from the same `"sync"` budget,
        # before control ever reaches the top of the outer loop again.
        blocked = _merge_ci(pre_conflict_head, dev_limits, models)
        if blocked:
            return "blocked", blocked, dispatches, changed, substantive

        # Mirrored, not pushed to the PR branch: see `push_backup()`'s own
        # docstring for why the final phase batches its PR-branch push to
        # one pre-merge call (`run_final_stage()`) and mirrors in the
        # meantime. Only when HEAD actually moved -- a dispatch that never
        # concluded the merge with a commit (still mid-merge, or aborted)
        # has nothing to mirror.
        post_conflict_head = cycles_log.head_sha(workdir)
        if post_conflict_head is not None and post_conflict_head != pre_conflict_head:
            push_backup(
                workdir, plan_name=plan_name, stage_name=stage_name,
                label=f"{label} conflict fix cycle {cycle}",
            )


def backup_ref_for(plan_name: str | None, stage_name: str | None) -> str:
    """Where this unit's in-progress final-phase commits are mirrored.

    A ref OUTSIDE `refs/heads/`, so pushing to it creates no `pull_request`
    event and therefore wakes none of the PR-triggered review bots
    (`bugbot`, `compliance`) -- the whole reason the final phase stopped
    pushing its fix commits to the PR branch (see `push_backup()`).
    """
    scope = "/".join(p for p in (plan_name, stage_name) if p) or "unscoped"
    return f"refs/wip/{scope}"


def push_backup(
    workdir: Path, *, plan_name: str | None, stage_name: str | None, label: str,
) -> tuple[bool, str]:
    """Mirror this unit's local HEAD to its backup ref. Best effort.

    **Durability, not correctness.** The final phase no longer pushes its
    fix commits to the PR branch as it makes them -- one push per fix woke
    `bugbot`/`compliance` on a state nothing would read, since
    `run_gh_review()` has already finished by the time this phase runs.
    Batching them to one pre-merge push (`run_final_stage()`) fixes that
    cost, but widens the window in which a fix exists ONLY inside a
    worktree from one fix cycle to the whole final phase -- hours, across
    several rounds. `.worktrees/` is gitignored and reads as disposable, so
    a stop, a `--restart`, a `git worktree prune`, or a crash in that
    window strands those commits exactly as the target-repo
    incident stranded 269 of them (recoverable only by `git fsck`, and only
    until `git gc` runs).

    Mirroring to a ref makes them reachable from the repository itself, so
    they survive worktree removal AND `git gc`. Forced: `--restart` re-cuts
    the unit's branch from `base`, so the next run's HEAD is not a
    descendant of what this ref already holds, and a backup that refuses to
    move is not a backup.

    Never blocks the caller. A failed mirror costs the safety net for that
    window and nothing else -- correctness is enforced once, at the
    pre-merge push (`run_final_stage()`), which DOES block.
    """
    ref = backup_ref_for(plan_name, stage_name)
    code, _, err = _run(
        ["git", "push", "--force", "origin", f"HEAD:{ref}"], workdir, timeout=180, retries=2,
    )
    if code != 0:
        detail = f"backup mirror to {ref} failed after {label}: {_shell.brief(err, 160)}"
        console.report(stage_name or "final", detail)
        return False, detail
    return True, f"mirrored to {ref}"


def fast_forward_base(repo_root: Path, *, base: str = "origin/main") -> tuple[bool, str]:
    """Advance the operator's OWN local base branch to what `origin` holds.

    `run-plan` and `ship-plan` land their work through GitHub, which moves
    `origin/<base>` and leaves the checkout the operator actually reads
    behind. Nothing in the pipeline needs that checkout -- every worktree
    is cut from `origin/<base>` -- so this is for the human, and for the
    NEXT command: `refine-plan` and `ship-plan` seed their worktrees from
    `origin/<base>` too, but an operator reading `git log` in the repo
    root sees a run's own merges only if this runs.

    **Two paths, because only one of them involves a working tree.** When
    the base branch is not checked out, `git fetch origin <b>:<b>` moves
    the ref alone -- no working tree is touched, so a dirty repo is
    irrelevant and nothing can conflict. When it IS checked out, the
    working tree has to move with it, so a dirty tree is refused instead:
    a fast-forward there would leave the operator's uncommitted work
    sitting on a base it was never written against, silently. An
    untracked file at a path the incoming commits do not touch is not
    that work's base and stays where it is (`_drop_untouched_untracked()`).

    **Never merges and never forces.** `--ff-only` both times: a local
    base carrying its own unpushed commits has diverged, and that is the
    operator's state to resolve, not a caller's to overwrite.

    Best-effort. The caller reports the reason and carries on -- this
    changes nothing the run depends on.
    """
    branch = base.split("/", 1)[1] if "/" in base else base
    remote = base.split("/", 1)[0] if "/" in base else "origin"

    code, _, err = _run(["git", "fetch", remote], repo_root, timeout=180, retries=2)
    if code != 0:
        return False, f"git fetch {remote} failed: {_shell.brief(err, 160)}"

    code, current, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_root, timeout=30)
    if code != 0:
        return False, "could not resolve the repo root's current branch"

    if current.strip() != branch:
        # Ref-only update. Git refuses a non-fast-forward here on its own,
        # which is exactly the divergence check this wants.
        code, _, err = _run(
            ["git", "fetch", remote, f"{branch}:{branch}"], repo_root, timeout=120, retries=2,
        )
        if code != 0:
            return False, f"{branch} not fast-forwarded (diverged from {base}?): {err.strip()[:160]}"
        return True, f"{branch} fast-forwarded to {base} (ref only -- not checked out)"

    code, dirty, _ = _run(["git", "status", "--porcelain", "-z", "--untracked-files=all"], repo_root, timeout=30)
    if code != 0:
        return False, "could not read the repo root's working tree status"
    dirty = _drop_untouched_untracked(repo_root, base, dirty)
    if dirty.strip("\0") and not _clear_base_copies(repo_root, base, dirty):
        return False, (
            f"{branch} is checked out with uncommitted changes -- not fast-forwarding, "
            "so your working tree keeps the base it was written against"
        )

    code, _, err = _run(["git", "merge", "--ff-only", base], repo_root, timeout=60)
    if code != 0:
        return False, f"git merge --ff-only {base} failed: {err.strip()[:160]}"
    return True, f"{branch} fast-forwarded to {base}"


def remote_head(workdir: Path) -> tuple[str | None, str]:
    """`origin`'s own sha for the branch checked out here, or `None`.

    Read from `git ls-remote`, never from a remote-tracking ref: the whole
    point of the caller's check (`run_final_stage()`'s pre-merge push) is
    to catch a local commit `origin` has NOT seen, and a stale
    `refs/remotes/origin/*` is exactly what would hide one.
    """
    code, branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    branch = branch.strip()
    if code != 0 or not branch or branch == "HEAD":
        return None, "could not resolve this worktree's branch name"
    code, out, err = _run(["git", "ls-remote", "origin", branch], workdir, timeout=60, retries=2)
    if code != 0:
        return None, f"git ls-remote failed: {_shell.brief(err, 160)}"
    if not out.strip():
        return None, f"origin has no branch {branch}"
    return out.split()[0], branch


def is_up_to_date(workdir: Path, *, base: str = "origin/main") -> tuple[bool, str]:
    """True when HEAD already contains the tip of `base`.

    Re-checked immediately before merging, not only after `sync_main`: base
    can advance between the two, and merging a PR that no longer contains
    its base is how a green PR lands red.

    **Fetches `base`'s remote first.** Without this, "immediately before
    merging" was immediately before merging against a STALE local `base`
    ref -- `run_final_phase()`'s own round can spend several minutes in
    `final_audit`/`ship_gate` between the round's own `sync_main()` fetch
    and this call, and this comparison used to trust whatever `base`
    pointed to as of that earlier fetch, silently missing every commit
    landed on the real remote branch in between. Same fetch-then-compare
    shape `sync_main()` already uses, `remote` derived the same way.
    """
    remote = base.split("/", 1)[0] if "/" in base else "origin"
    code, _, err = _run(["git", "fetch", remote], workdir, retries=2)
    if code != 0:
        return False, f"git fetch {remote} failed: {_shell.brief(err, 200)}"

    code, out, err = _run(["git", "merge-base", "--is-ancestor", base, "HEAD"], workdir)
    if code == 0:
        return True, "HEAD contains base"
    if code == 1:
        return False, f"branch is behind {base} -- re-run sync"
    return False, f"could not compare against {base}: {err.strip()[:160]}"


def sync_head_to_remote(workdir: Path) -> tuple[bool, str]:
    """Fast-forward this worktree's own branch to whatever `origin` now
    holds for it.

    Used only on a squash-merge rejected by `is_head_mismatch_failure()`:
    the PR's real head moved past what the round's own push gate last
    verified, so re-entering the round loop on the STALE local HEAD would
    reverify gates against content the PR no longer carries, then hit the
    same push gate again with nothing new to push. `--ff-only`: this
    worktree's HEAD was already pushed by that same push gate, so it is
    always an ancestor of the new remote head, never diverged from it --
    a merge failure here means that assumption broke, not a real conflict
    to resolve.
    """
    code, branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    branch = branch.strip()
    if code != 0 or not branch or branch == "HEAD":
        return False, "could not resolve this worktree's branch name"
    code, _, err = _run(["git", "fetch", "origin", branch], workdir, timeout=120, retries=2)
    if code != 0:
        return False, f"git fetch origin {branch} failed: {_shell.brief(err, 160)}"
    code, _, err = _run(["git", "merge", "--ff-only", f"origin/{branch}"], workdir, timeout=60)
    if code != 0:
        return False, f"git merge --ff-only origin/{branch} failed: {err.strip()[:160]}"
    return True, f"{branch} fast-forwarded to origin/{branch}"


def build_squash_message(
    *, unit_type: str | None, title: str, body_lines: list[str] | None = None,
    fallback: tuple[str | None, str] | None = None, plan_name: str | None = None,
    style: config_file.TitleStyle = config_file.TitleStyle.CONVENTIONAL,
) -> tuple[SquashMessage | None, str]:
    """Construct and independently re-check the squash message.

    `squash.build` is the only constructor and `squash.guard` re-derives
    validity without consulting it, so a violation means the two disagree --
    never "go fix the message by hand". A `T#` (title) violation blocks the
    merge outright; a `B#` (body-only) violation merges with the title alone,
    which is `squash.classify`'s TITLE_ONLY verdict.

    `fallback`, when given, is the deterministic `(unit_type, subject)` pair to
    rebuild from if the derived one fails on a `T#`. See the branch itself for
    why a title violation is the one that must not end a unit.

    `plan_name` is the plan this message ships for: neither the title nor the
    body may name it (`squash.cites_plan()`).

    `style` is `pr.title`: a `PLAIN` message's title is `title` alone, and
    `unit_type` is unused.

    `PASS_WITH_NOTES` is the third body outcome: every violation is in
    `squash.RECORD_ONLY`, so the body merges as built and the codes are carried
    out in the returned reason instead. `B8` (a bullet ending in a declarative
    verb) is the code that needs it -- `squash.classify` has the argument for
    why a verb ending must not cost the whole body.
    """
    msg = squash.build(unit_type or "feat", title, body_lines or [], plan_name=plan_name, style=style)
    violations = squash.guard(msg, plan_name=plan_name, style=style)
    verdict = squash.classify(violations)
    if verdict == "FAIL" and fallback is not None:
        # A `T#` here is the ONE violation with nothing downstream to repair it:
        # the unit has already paid for review, both scans, ship_gate, the PR,
        # CI and gh-review by the time this runs, and a squash subject cannot be
        # amended after the merge the way a body can. Blocking outright spends
        # all of that and ships nothing.
        #
        # So a title this pipeline DERIVED (from the LLM's own `TITLE:` line)
        # falls back once to the one it CONSTRUCTED (`gh_pr.build_pr_title()`,
        # whose type is forced into `squash.CC_TYPES` and whose subject is
        # already stripped of a `#N` prefix and a trailing period). That
        # fallback is deterministic, so this retries exactly once and can never
        # loop; if it fails too, the block stands and says so.
        fb_type, fb_title = fallback
        if (fb_type, fb_title) != (unit_type, title):
            fb_msg = squash.build(fb_type or "feat", fb_title, body_lines or [], plan_name=plan_name, style=style)
            fb_violations = squash.guard(fb_msg, plan_name=plan_name, style=style)
            if squash.classify(fb_violations) != "FAIL":
                msg, violations = fb_msg, fb_violations
                verdict = squash.classify(fb_violations)
    if verdict == "FAIL":
        return None, f"squash message rejected by its own guard: {'; '.join(violations)}"
    if verdict == "TITLE_ONLY":
        return SquashMessage(title=msg.title, body=""), "body dropped (guard: body-only violation)"
    if verdict == "PASS_WITH_NOTES":
        return msg, f"ok (recorded, body kept: {'; '.join(violations)})"
    return msg, "ok"


def pr_meta(workdir: Path) -> tuple[str, str] | None:
    """This PR's current title and body as GitHub itself holds them, or
    `None`.

    Read as structured JSON and decoded by `json.loads()`, never through
    `jq`'s `@tsv`. `@tsv` escapes every LF, CR, TAB and backslash inside a
    field into a two-character sequence and joins the fields on a real tab,
    which is exactly right for a single comparable line and exactly wrong
    for the body itself: an ordinary Markdown body comes back as one line
    with its `## Changes` structure spelled `\\n`, and a dev handed that as
    "the current body" has no original to correct against. The pair this
    returns is what `run_final_audit()` puts in the audit's own prompt
    trailer AND in the fix prompt; the comparable value comes from
    `pr_meta_fingerprint()` below, derived from this same pair -- one
    pre-dispatch read per cycle serving all three. A cycle that dispatches
    a fix reads again afterwards, separately, to verify what the fix
    moved.

    `None` on any failure -- an unreadable answer is "cannot verify", never
    "definitely unchanged", and the caller treats it the way it treats a
    `cycles_log.head_sha()` of `None`.

    `retries=2` for the same reason every other read this pipeline decides
    on carries it (`gh_pr._view_meta()`, this module's own `gh auth status`
    check): `_shell.is_transient()` classifies a 5xx, a rate limit, a reset
    connection and a timeout as worth another attempt, and this read is one
    `_settle_failed_repair()` turns into `_DESC_UNSAFE` -- a stopped phase.
    A single 502 deciding that is the opposite of "no retry can improve
    this", which is the only thing that state is meant to name.
    """
    code, out, _ = _run(["gh", "pr", "view", "--json", "title,body"], workdir, timeout=60, retries=2)
    if code != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    # A zero exit can still carry valid JSON of the wrong shape (`null`,
    # `[]`, a bare string), which parses cleanly and then has no `.get()`.
    # That is an unreadable answer like any other, never an AttributeError
    # out of the final phase -- the same guard `merge_state()` already
    # applies to its own `gh pr view` read.
    if not isinstance(data, dict):
        return None
    title, body = data.get("title"), data.get("body")
    if not isinstance(title, str) or not isinstance(body, str):
        return None
    return title, body


def pr_meta_fingerprint(meta: tuple[str, str] | None) -> str | None:
    """A `pr_meta()` pair as one comparable value, or `None` for `None`.

    The surface a description-only fix changes. `run_final_audit()` decides
    whether a fix cycle landed by asking whether anything the audit
    re-reads actually moved; before this, "anything" meant HEAD alone, so a
    finding about the PR's own description (fixed by `gh_pr.repair_pr()`,
    applied outside the agent from dev's `PR-DESCRIPTION-FIX` block, which
    makes no commit) read as a fix that changed nothing and tripped
    `cycle_gate.evaluate()`'s `unchanged_since_last_fix` fast-fail -- the
    opposite of what should happen to a correct fix.

    Pure, so the caller compares two reads without making a third: the
    value is only ever tested for equality against another of its own kind,
    and `json.dumps()` gives a lossless one for any title/body pair,
    including one whose own text contains a tab.
    """
    return None if meta is None else json.dumps(list(meta), ensure_ascii=False)


def _drop_untouched_untracked(repo_root: Path, base: str, porcelain_z: str) -> str:
    """`porcelain_z` without the untracked files at paths `HEAD..base`
    does not touch -- a fast-forward leaves those exactly where they are.
    A rename or copy entry carries a second path field this parser does
    not read, so such a status is returned whole, for the caller to refuse.
    """
    entries = [e for e in porcelain_z.split("\0") if e]
    if any(e[:1] in "RC" or e[1:2] in "RC" for e in entries):
        return porcelain_z
    code, changed, _ = _run(["git", "diff", "--name-only", "-z", "HEAD", base], repo_root, timeout=30)
    if code != 0:
        return porcelain_z
    incoming = set(filter(None, changed.split("\0")))
    kept = [e for e in entries if not (e[:2] == "??" and e[3:] not in incoming)]
    return "\0".join(kept)


def _clear_base_copies(repo_root: Path, base: str, porcelain_z: str) -> bool:
    """Clear the dirty paths whose working-tree bytes are exactly `base`'s,
    so a fast-forward to `base` lands on a clean tree -- only when every
    dirty path is one, else nothing is touched.

    What `refine-plan` delivers into the operator's checkout, `ship-plan`
    merges, and `ship-plan` delivers there again itself: a dirty file the
    fast-forward would only write back byte for byte. Only a plain edit
    (` M`) or an untracked file (`??`) qualifies; a staged, deleted or
    renamed path is the operator's own state.
    """
    tracked: list[str] = []
    untracked: list[str] = []
    for entry in filter(None, porcelain_z.split("\0")):
        status, path = entry[:2], entry[3:]
        if status not in (" M", "??"):
            return False
        code, blob, _ = _run(["git", "rev-parse", "--verify", "--quiet", f"{base}:{path}"], repo_root, timeout=30)
        if code != 0:
            return False
        code, local, _ = _run(["git", "hash-object", "--", path], repo_root, timeout=30)
        if code != 0 or local.strip() != blob.strip():
            return False
        (untracked if status == "??" else tracked).append(path)

    if tracked:
        _run(["git", "checkout", "--", *tracked], repo_root, timeout=30)
    for path in untracked:
        (repo_root / path).unlink()
    return True


def existing_pr_url(workdir: Path, *, head: str | None = None) -> str | None:
    """The open PR for `head`, or for the branch checked out in `workdir`.

    `retries=2`, like `pr_meta()`: `None` here also switches off the final
    audit's whole description-fix path for a cycle, and a single 502 should
    not decide that. A conclusive "no pull requests found" is not transient
    (`_shell.is_transient()`), so the no-PR path costs one call as before.

    This is the same call `create_pr()` makes at all three of its own sites
    (the reuse check, the post-create URL read, and the post-error duplicate
    check), so the extra backoff is not final-audit-only: any caller of this
    function absorbs one more transient `gh` failure than it did before.
    """
    code, out, _ = _run(
        ["gh", "pr", "view", *([head] if head else []), "--json", "url", "--jq", ".url"],
        workdir, timeout=60, retries=2,
    )
    return out.strip() if code == 0 and out.strip() else None


#: What became of a `PR-DESCRIPTION-FIX` block this phase tried to apply.
#: Three states, not two: `repair_pr()` writes BEFORE it validates, so
#: "not applied" alone cannot say whether the PR was left as it was.
#: `_DESC_APPLIED` -- the PR now carries dev's pair, confirmed by
#: `repair_pr()`'s own post-edit read. `_DESC_REJECTED` -- the PR carries
#: what it carried before, either because nothing was ever written or
#: because a write was undone and the undo confirmed; the finding stays
#: open and the reason goes to the next fix prompt. `_DESC_UNSAFE` -- the
#: PR's state could not be established or could not be put back, which
#: is the one case no retry can improve and the phase stops on.
_DESC_APPLIED = "applied"
_DESC_REJECTED = "rejected"
_DESC_UNSAFE = "unsafe"
#: A block no finding this cycle asked for: never written, never retried,
#: reported to the operator and otherwise treated as no block at all.
_DESC_IGNORED = "ignored"


def _settle_failed_repair(
    workdir: Path, *, pr_url: str, current: tuple[str, str], owned: list[tuple[str, str]],
    reason: str,
) -> tuple[str, str]:
    """What a `repair_pr()` that returned `False` actually left on the PR.

    `repair_pr()` runs `gh pr edit` first and judges the result second, so
    its `False` covers two opposite states: a write that never happened
    (a `gh pr edit` failure or unconfirmed read AFTER an edit already
    landed, its own docstring) and a write that happened and was then
    refused -- because the confirmation read failed, or because the pair
    GitHub ended up holding still violates `validate_pr_meta()`. Reported
    as one "NOT applied" they are not the same: the second leaves the PR
    carrying a description this phase rejected, with nothing revalidating
    PR metadata between here and the merge.

    So the PR itself is asked. Unchanged, this is an ordinary rejection.
    Changed to a pair in `owned` -- this function is only ever called with
    `repair_pr()`'s `expected`-guarded `owned` (`_apply_description_fix()`
    always passes `expected=current`), so that list holds exactly the pair
    this call was asked to write, confirmed, never an unconfirmed post-edit
    read that could belong to an operator instead -- it is written back to
    `current` and verified (`gh_pr.restore_pr_meta()`); only a confirmed
    restore is a rejection. Changed to anything else, restoring is refused:
    a pair `repair_pr()` never proved was its own may be an operator's
    edit, and restoring over it would discard that edit. Either that
    unattributable state, an unreadable one, or a restore that cannot be
    confirmed is `_DESC_UNSAFE`, which the caller turns into a stopped phase
    rather than a merge over a description nobody approved.

    `current` is not optional: a write is only ever attempted against a
    baseline this cycle read and re-confirmed immediately beforehand
    (`_apply_description_fix()`), so there is always something to put back
    by the time this runs. Without that rule a missing baseline alone
    stopped the phase, over a PR nothing had written to. `owned` is the
    same ownership record `repair_pr()` itself decides its retries by, so
    the two steps never disagree about whose pair the PR is carrying.

    `_apply_description_fix()` only reaches this function when `repair_pr()`
    has INVOKED a mutation and returned `False` -- its own `expected`-baseline
    precondition, refusing before any `gh pr edit` of its own ever ran,
    returns `None` instead and is handled by the caller before this point.
    `False` covers both a write this call can confirm landed and then
    violates, and one whose own `gh pr edit` returned a nonzero exit with no
    local proof either way -- `repair_pr()` never claims that failure means
    the edit never reached GitHub, only that it cannot rule it out. So
    `after` below is read for the FIRST time here, for either case, and
    `restore_pr_meta()` is handed it as `rejected`: its own precondition
    then re-reads the PR immediately before writing and refuses instead of
    overwriting whatever an operator put there in the meantime, rather than
    trusting that `after` is still current by the time the restore actually
    runs.
    """
    from reasona import gh_pr

    after = pr_meta(workdir)
    if after == current:
        return _DESC_REJECTED, f"{reason} -- the PR still carries its previous title and body"
    if after is None:
        return _DESC_UNSAFE, f"{reason}; the PR's own state could not be read back afterwards"
    if after not in owned:
        return _DESC_UNSAFE, (
            f"{reason}; the PR now carries a title/body that is neither its previous one nor "
            "one this repair wrote, so it could not be attributed to this attempt and was left "
            "as found rather than risk overwriting an unrelated change"
        )

    restored, restore_reason = gh_pr.restore_pr_meta(
        workdir, pr_url=pr_url, title=current[0], body=current[1], rejected=after,
    )
    if restored:
        return _DESC_REJECTED, (
            f"{reason}; the PR was written before that was known and has been restored to the "
            "title and body it carried before"
        )
    return _DESC_UNSAFE, (
        f"{reason}; the PR was written before that was known and restoring it failed: "
        f"{restore_reason}"
    )


#: Where a final-audit finding about the PR's own title or body is filed:
#: `- [SEVERITY] PR description` (or `PR title`, `PR body`). There is no
#: repository file for such a finding to name, so the audit is TOLD this
#: location in its own prompt trailer (`_PR_META_LOCATION_LINE`, appended
#: by `run_final_audit()` for every profile, overridden or not) rather than
#: left to spell one -- and `_pr_meta_fix_authorized()` authorizes exactly
#: what that line documents, nothing inferred.
#:
#: Defined once, in `finding_adapter.py`, and aliased here under this
#: module's own private names -- `pr_cycle.py`'s pre-PR review/scan
#: (`finding_adapter.demote_pr_meta_findings()`) classifies the identical
#: shape, and `final_phase.py` cannot import from `pr_cycle.py` in the
#: other direction (it already imports FROM it) without a cycle.
_PR_META_PATH = finding_adapter.PR_META_PATH
_PR_META_SUBJECTS = finding_adapter.PR_META_SUBJECTS
_pr_meta_subject = finding_adapter.pr_meta_subject
_pr_meta_fix_authorized = finding_adapter.pr_meta_fix_authorized

#: Same aliasing reasoning as the PR-metadata block above --
#: `finding_adapter.demote_forbidden_ci_findings()` is the single
#: definition, used here for the final-audit MUST_FIX it demotes.
_demote_forbidden_ci_findings = finding_adapter.demote_forbidden_ci_findings


def _demote_forbidden_ci(
    stage_name: str, cycle: int, result: ReviewResult, *, forbidden_command: str | None,
) -> ReviewResult:
    """`result`, with a MUST_FIX instructing dev to run `forbidden_command`
    (this run's own `ci.full`) reclassified ADVISORY -- the final audit
    dispatches under the SAME `ci.fast`-only gate its own fix-dispatch
    prompt states, so a reviewer demanding the command that gate forbids
    is asking for something dev structurally cannot do. Reported on this
    stage's own console line, the same way `pr_cycle.py`'s PR-metadata
    demotion already is."""
    demoted_result, demoted = _demote_forbidden_ci_findings(result, forbidden_command=forbidden_command)
    if demoted:
        console.report(
            stage_name,
            f"final audit cycle {cycle}: demoted {len(demoted)} MUST_FIX to ADVISORY -- "
            f"instructed a `{forbidden_command}` run this cycle's own CI gate forbids dev to make",
        )
    return demoted_result

#: The item parser (`finding_adapter._ITEM_RE`) reads a backticked or
#: emphasized location as a different path, so the line asks for it in
#: plain text; a marker the gate cannot read would leave a real finding
#: silently `_DESC_IGNORED`.
_PR_META_LOCATION_LINE = (
    "[PR metadata findings]: a finding about this PR's own title or description -- not "
    "about repository content -- has no file to name. Report it under the location "
    "PR title, PR body or PR description, written as plain text with no backticks, "
    "emphasis or line number, for example:\n"
    "- [HIGH] PR description"
)

#: What makes the pair below fair game, not just background -- without this
#: sentence the audit has the title/body and no license to judge them:
#: `final_audit.md` scopes the audit to the worktree's diff and names no PR
#: metadata, so a finding about the pair itself needs its own sanction, in
#: the trailer beside the pair rather than in a packaged prompt file.
_PR_META_AUDITABLE_LINE = (
    "The title and body above are themselves in scope for this audit: an inaccurate summary, "
    "a reference to something that does not exist, or a change they never mention is a finding "
    "like any other -- report it under the PR title/body/description location named above."
)


class _PrMetaState(Enum):
    """Whether this cycle's audit prompt carries a current title/body pair."""

    PRESENT = "present"
    ABSENT = "absent"


#: What a follow-up cycle with no pair of its own is told instead. A
#: resumed session still holds an earlier cycle's pair and
#: `_PR_META_AUDITABLE_LINE`, which may predate a description fix, so no
#: NEW finding may rest on it. A previous description finding cannot be
#: confirmed fixed without the current text either, so this still asks
#: for it to be repeated as still open when the audit believes it is --
#: dev's own write may still be failing for a known reason, and that
#: retry needs a MUST_FIX to attach to. But repeating it is no longer
#: what SETTLES it: `run_final_audit()` decides on its own record
#: (`prev_must`, and whether the previous fix actually landed a
#: correction) whether a pending PR-metadata finding is confirmed,
#: reopened or held INCONCLUSIVE -- a re-report here is not the same as
#: the audit having verified anything, since it read no current pair.
_PR_META_STALE_LINE = (
    "[Earlier PR metadata]: this cycle has no current title or body for this PR. Any title or "
    "body shown in an earlier cycle of this conversation may be out of date: raise no new "
    "finding about the PR's title or description from it. If the previous MUST_FIX list above "
    "includes a finding filed under PR title, PR body or PR description and you believe it is "
    "still open, report it again under the same location -- but repeating it does not confirm "
    "or settle anything: the orchestrator decides from its own record whether that finding is "
    "confirmed, reopened, or held pending, regardless of what you report here."
)


def _pending_meta_findings(prev_must: list[Finding], *, pr_url: str) -> list[Finding]:
    """Every PR-metadata MUST_FIX still in `prev_must` -- used only when
    the previous cycle's fix demonstrably landed a metadata correction
    (`last_meta_landed`, checked by the caller): nothing this cycle's
    audit says can confirm OR reopen a finding about content it never
    read, so a re-report counts for no more than a dropped finding would.
    What this cycle's audit reported plays no part here at all.
    """
    return [f for f in prev_must if _pr_meta_fix_authorized([f], pr_url=pr_url)]


def _unconfirmed_meta_findings(
    prev_must: list[Finding], must_fix: list[Finding], *, pr_url: str,
) -> list[Finding]:
    """The previous cycle's PR-metadata MUST_FIX this cycle's audit did not
    report again -- each one a finding nobody could confirm fixed, because
    this cycle had no current title/body to confirm it against. Used when
    the previous cycle's fix did NOT land a metadata correction (no
    `last_meta_landed`): with no landed fix to (dis)confirm, a re-report
    still means "this finding is still open" the ordinary way, so it is
    left to the normal fix budget and recurrence rules; only a finding the
    audit silently dropped is held, since a PASS reached with no current
    pair to check it against is not a verdict anybody could have reached.

    Matched one to one: each re-reported metadata finding accounts for at
    most one previous finding, so a re-reported `PR title` never clears a
    separate `PR body`, and one of two `PR description` findings stays
    pending when only one comes back. An identical finding
    (`Finding.key()`) is paired first; the rest pair by subject, where
    `PR` and this PR's own URL are one location and `body` and
    `description` one subject -- a spelling change is not a new finding.
    """
    def _is_meta(f: Finding) -> bool:
        return _pr_meta_fix_authorized([f], pr_url=pr_url)

    def _subject(f: Finding) -> str:
        symbol = (f.symbol or "").casefold()
        return "title" if symbol == "title" else "body"

    pending = [f for f in prev_must if _is_meta(f)]
    reported = [f for f in must_fix if _is_meta(f)]

    unmatched: list[Finding] = []
    for f in pending:
        match = next((r for r in reported if r.key() == f.key()), None)
        if match is None:
            unmatched.append(f)
            continue
        reported.remove(match)

    still_open: list[Finding] = []
    for f in unmatched:
        match = next((r for r in reported if _subject(r) == _subject(f)), None)
        if match is None:
            still_open.append(f)
            continue
        reported.remove(match)
    return still_open


def _union_findings(*groups: list[Finding]) -> list[Finding]:
    """Every finding in `groups`, first occurrence of each `Finding.key()`."""
    seen: set[str] = set()
    merged: list[Finding] = []
    for group in groups:
        for f in group:
            if f.key() in seen:
                continue
            seen.add(f.key())
            merged.append(f)
    return merged


def _pr_meta_trailer(pr_url: str | None, meta: tuple[str, str] | None) -> str:
    """The `[PR title]`/`[PR body]` lines this cycle's audit prompt carries.

    `""` when no PR is resolvable yet (`pr_url` is `None`): there is
    nothing to print and nothing to audit, so the trailer carries neither
    the pair nor the sentence sanctioning a finding about it -- printing
    "could not be read" here would read as a transient failure worth
    retrying, which a plain absence of PR is not.

    A resolvable PR whose `pr_meta()` read still failed gets the "could
    not be read" line instead, so a genuine (likely transient) `gh`
    failure is visible in the prompt rather than silently dropped -- and
    the audit is given no pair to judge, so the auditable sentence is
    withheld there too.
    """
    if pr_url is None:
        return ""
    if meta is None:
        return "[PR title/body]: could not be read\n"
    title, body = meta
    return f"[PR title]: {title}\n[PR body]:\n{body}\n{_PR_META_AUDITABLE_LINE}\n"


def _live_manifest(
    workdir: Path, log_workdir: Path, plan_path: str | None, unit, stage_name: str, base: str,
) -> Callable[[], list[str]] | None:
    """What a gh-review fix may widen its scope to (`gh_review.FixScope.
    live`): this unit's `files:` as its worktree's plan now reads, plus the
    plan document itself, where that widening is written. `None` without
    a plan -- nothing to widen."""
    if not plan_path:
        return None
    absolute = _plan_file(log_workdir, plan_path)
    try:
        relative = str(absolute.resolve().relative_to(log_workdir.resolve()))
    except (OSError, ValueError):
        return None

    def read() -> list[str]:
        files, _ = _current_unit_manifest(
            workdir=workdir, log_workdir=log_workdir, plan_path=str(absolute), pr_index=unit.index,
            stage_name=stage_name, base_branch=base,
            fallback_files=list(unit.files), fallback_section=unit.section,
        )
        return [*(files or []), relative]

    return read


def _plan_file(log_workdir: Path, plan_path: str) -> Path:
    """The plan document's own path, `plan_path` taken from the log workdir
    when it is relative."""
    return Path(plan_path) if Path(plan_path).is_absolute() else log_workdir / plan_path


class _EntryFingerprint:
    """A unit's plan entry as a resumed run fingerprints it, kept current
    across the fixes of the final stage (§3.310).

    `run_pr_cycle()` writes the fingerprint into every review and scan
    checkpoint, and a resume compares it with a live read. A fix dispatched
    after the last of those checkpoints may widen the unit's own `files:`
    as any fix may, and the checkpoint then describes an entry the worktree
    no longer holds: project-e plan 66 PR 18 stopped before its merge and resumed
    into a contract change its own final-audit fix had made.
    """

    def __init__(self, *, entry: Callable[[], tuple[list[str] | None, str | None]],
                 log_workdir: Path, plan_name: str, stage_name: str):
        self._entry = entry
        self._log_workdir = log_workdir
        self._plan_name = plan_name
        self._stage_name = stage_name

    def read(self) -> str:
        """The entry's fingerprint as the worktree's plan reads now."""
        return _manifest_fingerprint(*self._entry())

    def follow(self, before: str) -> None:
        """Checkpoint the entry a fix left, when that fix is what moved it
        off `before`. Read `before` right ahead of the dispatch: a merge
        from the base is no fix, and what it changed stays a difference the
        resume reads (`_carry_fingerprint()`)."""
        progress = ledger.load_progress(self._log_workdir, self._plan_name, self._stage_name)
        if _carry_fingerprint(progress, before=before, after=self.read()):
            ledger.save_progress(self._log_workdir, self._plan_name, self._stage_name, progress)


def _entry_fingerprint(
    workdir: Path, log_workdir: Path, plan_path: str | None, unit, stage_name: str, base: str,
    plan_name: str | None,
) -> _EntryFingerprint | None:
    """`_EntryFingerprint` for this unit, or `None` with no plan to read the
    entry from or no `plan_name` to key a checkpoint by."""
    if not plan_path or not plan_name:
        return None
    absolute = _plan_file(log_workdir, plan_path)

    def entry() -> tuple[list[str] | None, str | None]:
        return _current_unit_manifest(
            workdir=workdir, log_workdir=log_workdir, plan_path=str(absolute), pr_index=unit.index,
            stage_name=stage_name, base_branch=base,
            fallback_files=list(unit.files), fallback_section=unit.section,
        )

    return _EntryFingerprint(entry=entry, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name)


def _widened_files_trailer(entries: list[dict]) -> str:
    """The audit's own check of every file a gh-review fix added to this
    unit's `files:` (`gh_review.FixScope.live`). The review stage never saw
    those changes, and dev alone decided the file was needed -- the plan 57
    case (a `labeler` fix rewriting the workflow file) is what this judges.

    Only a change the fix does not need is reverted. Reverting a needed one
    for lying outside the unit's purpose returned a real race to main (62-
    dev, project-e plan 62 PR 13: the flaky test PR 8 added passed PR CI after
    the revert and failed on main), so that case is reported ADVISORY.
    `""` when nothing was added."""
    if not entries:
        return ""
    lines = [
        "[Files added during gh-review]: after the review stage, dev added each file below "
        "to this unit's `files:` while fixing a failing CI check or a review bot's finding, "
        "so no reviewer has judged it. For each, read what its commit changed there and "
        "decide whether that fix needs the change. If it does not -- an unrelated rewrite "
        "riding along with the fix -- report a MUST_FIX at that file's path asking dev to "
        "revert the change and remove its `files:` entry. If it does, keep it even when it "
        "lies outside this unit's purpose (a defect this PR's own tests exposed in existing "
        "code): do not ask for it to be reverted, since that returns the defect to the base "
        "branch; report an ADVISORY at that path naming it an out-of-unit defect fix instead. "
        "A change that makes the check pass by weakening the check itself is never needed "
        "by a fix -- deleting or loosening an assertion, marking a test `#[ignore]`/skipped, "
        "relaxing a threshold, or editing CI workflow/config to drop or soften a job: report "
        "it as a MUST_FIX to revert. Judge the change itself on its merits as you would any "
        "other.",
    ]
    lines.extend(f"- {e['path']} (commit {e['commit']})" for e in entries)
    return "\n".join(lines) + "\n"


def _apply_description_fix(
    workdir: Path, raw_output: str, *, pr_url: str, current: tuple[str, str] | None,
    findings: list[Finding], issue_link: config_file.IssueLink, plan_name: str | None = None,
    template: pr_template.BodyTemplate = pr_template.DEFAULT_PR,
    title_style: config_file.TitleStyle = config_file.TitleStyle.CONVENTIONAL,
) -> tuple[str, str] | None:
    """Write the PR description correction `raw_output` carries, if it
    carries one: one of `_DESC_APPLIED`/`_DESC_REJECTED`/`_DESC_UNSAFE`/
    `_DESC_IGNORED` with the reason for it, or `None` when dev returned no
    `PR-DESCRIPTION-FIX` block at all -- the ordinary case, since most fix
    cycles correct code.

    `current` is the PR's title and body as this cycle read them before the
    dispatch, which is what a write that has to be undone is restored to.

    Dev holds no GitHub credential and runs no `gh` command
    (`role_preamble._DEV_EXTRA`), so the correction travels back as data in
    its own final message and is applied here, outside the agent. Its body
    is scrubbed first (`gh_pr.scrub_pr_body()`): dev writes it whole, so no
    `_scrub_summary()` has seen it. Eight checks stand before the write,
    each refusing while the PR is still untouched:

    - `findings` (this cycle's own MUST_FIX list) authorizing a
      description write at all -- `_pr_meta_fix_authorized()` -- since a
      block is dev's answer to a finding, not a finding of its own, and a
      structurally valid pair is not evidence anything this cycle found
      was about the description. An unauthorized block is `_DESC_IGNORED`,
      not a rejection: a rejection earns `evaluate()`'s retry allowance and
      a "build the block again" note, which is exactly what a block nobody
      asked for must not get;
    - a title naming no unit number, no plan of `plan_name`'s and no local
      path: the title becomes the squash subject, and cutting the
      reference out leaves a broken one;
    - with `issue_link` `CREATE` (`pr.issue` on), the issue number,
      resolved live from the branch checked out in `workdir` --
      `rename_branch_for_pr()` has already put it on `issue/<N>-<slug>` by
      the time this stage runs, and the number is what `Closes #N` has to
      agree with. With `NONE` the PR closes no issue and nothing is
      resolved, whatever the branch is named;
    - `validate_pr_meta()` on the pair itself, against `template` -- the
      repository's PR template, whose headings the block instruction named
      -- and `title_style` (`pr.title`), the title shape it named;
    - a baseline at all: `current` is `None` when this cycle could not read
      the PR, and a write with nothing to compare or restore to is one
      nothing can undo;
    - the baseline still being current, re-read here. Dev cannot touch the
      PR, but a person can, and `current` was read before the dispatch;
    - the block actually differing from that baseline -- a block dev built
      from the `Current title:`/`Current body:` shown to it and returned
      unchanged, or a corrected pair that happens to already match, is not
      a landed fix even though `repair_pr()` would confirm the write: the
      caller counts `_DESC_APPLIED` as evidence that `last_meta_landed`
      should be `True` for a cycle where nothing actually moved, which
      would spend the stage's fix budget on a no-op every time;
    - the SAME baseline, checked once more by `repair_pr()` itself
      (`expected=current`) immediately before its own first `gh pr edit` --
      the one check above cannot cover the gap between itself and the
      write, since no `gh` call of this function's own separates them from
      it. `repair_pr()` returning `None` here means that last check is what
      refused, so the PR was never touched and the outcome is `_DESC_
      REJECTED` directly, without `_settle_failed_repair()`'s restore dance.

    What no pre-write check can cover is the PR's state AFTER a write
    `repair_pr()` then refuses -- `_settle_failed_repair()` is that half.

    `gh_pr` imports this module, so its import stays inside this call.
    """
    from reasona import gh_pr

    desc_fix = gh_pr.parse_description_fix(raw_output)
    if desc_fix is None:
        return None

    if not _pr_meta_fix_authorized(findings, pr_url=pr_url):
        return _DESC_IGNORED, (
            "no finding this cycle was filed under `PR title`, `PR body` or `PR description`, "
            "the location a finding about the PR's own title or body is reported under"
        )

    title, body = desc_fix
    if squash.cites_plan(title, plan_name) or squash.mask_local_paths(title) != title:
        return _DESC_REJECTED, (
            "the corrected title names this unit's plan, a unit number or a local path -- "
            "the title becomes the squash commit's subject, which carries none of them"
        )
    body = gh_pr.scrub_pr_body(body, plan_name)
    issue_num = None
    if issue_link is config_file.IssueLink.CREATE:
        issue_num = _live_issue_num(workdir)
        if issue_num is None:
            return _DESC_REJECTED, "no issue number resolved from this unit's checked-out branch"

    violations = gh_pr.validate_pr_meta(
        title=title, body=body, issue_num=issue_num, template=template, title_style=title_style,
    )
    if violations:
        # Named as the conditions themselves, not as `P4, P9`: this reason
        # is read by the same role the block instruction is written for,
        # and `describe_pr_meta()` is where both get their wording.
        return _DESC_REJECTED, (
            "the corrected title/body does not satisfy the PR-format checks this orchestrator "
            f"applies before writing -- "
            f"{gh_pr.describe_pr_meta(violations, template=template, title_style=title_style)}"
        )

    # No baseline, no write. `current` is `None` when this cycle's own
    # metadata read failed, which is also the cycle whose prompt told dev
    # the description could not be read -- but a prompt is an instruction,
    # not a guarantee, and a block that comes back anyway would be written
    # over a description nobody here has seen and could not put back
    # afterwards.
    if current is None:
        return _DESC_REJECTED, (
            "the PR's own title and body could not be read this cycle, so there was no "
            "baseline to correct against or to restore"
        )

    # And no write against a baseline that has moved. Dev cannot touch the
    # PR, but a person can, and the pair dev was shown was read before the
    # dispatch: writing now would silently drop an edit made in between,
    # and a failed write would then have `_settle_failed_repair()` read that
    # edit as its own and "restore" the version it replaced.
    live = pr_meta(workdir)
    if live != current:
        return _DESC_REJECTED, (
            "the PR's title or body changed while the fix was running, so the correction was "
            "composed against a description the PR no longer carries"
            if live is not None else
            "the PR's title and body could not be re-read immediately before writing, so the "
            "correction could not be confirmed to apply to the description dev was shown"
        )

    if (title, body) == current:
        return _DESC_REJECTED, (
            "the corrected title and body match what the PR already carries, so there was "
            "nothing to change"
        )

    owned: list[tuple[str, str]] = []
    applied, reason = gh_pr.repair_pr(
        workdir, pr_url=pr_url, title=title, body=body, issue_num=issue_num, expected=current,
        owned=owned, template=template, title_style=title_style,
    )
    if applied:
        return _DESC_APPLIED, reason
    if applied is None:
        # `repair_pr()`'s own precondition check refused before ever
        # calling `gh pr edit` -- the PR was never touched by this cycle,
        # so there is nothing for `_settle_failed_repair()` to undo. Routing
        # this through it anyway would misread the operator's own edit
        # (which is WHY the precondition failed) as evidence that OUR write
        # landed, and "restore" `current` right over it.
        return _DESC_REJECTED, reason
    return _settle_failed_repair(
        workdir, pr_url=pr_url, current=current, owned=owned, reason=reason,
    )


def _live_issue_num(workdir: Path) -> int | None:
    """The issue number this PR's `Closes #N` has to carry, read live from
    the branch checked out in `workdir`, or `None` when there is no branch
    (detached HEAD, a failed `git` call) or it is not on `issue/<N>-<slug>`.

    `gh_pr.issue_num_from_branch()` takes a `str`; both the prompt's number
    and the write-time check come through here, so the no-branch case is
    handled in one place for both."""
    from reasona import gh_pr

    branch = _current_branch(workdir)
    return gh_pr.issue_num_from_branch(branch) if branch else None


def _current_branch(workdir: Path) -> str | None:
    """The branch checked out in `workdir`, read live -- a plain `git`
    call, not `gh`, so it answers even when `gh` itself is unavailable.
    `None` on any failure (detached HEAD included, where the porcelain
    prints `HEAD` and no branch actually applies)."""
    code, out, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    branch = out.strip()
    return branch if code == 0 and branch and branch != "HEAD" else None


#: How many times `create_pr()` tries `gh pr create`, and the wait between
#: tries. GitHub answers 5xx under load -- sometimes after creating the PR.
_PR_CREATE_ATTEMPTS = 3
_PR_CREATE_RETRY_SECONDS = 10


def merge_commit_sha(workdir: Path, pr_num: int | str) -> str | None:
    """The commit `squash_merge()` put on the base branch.

    Addressed by PR NUMBER rather than by the worktree's branch, unlike
    `existing_pr_url()` above: this runs after the merge, and a merged PR's
    head branch is frequently gone by then (any repo that deletes on merge)
    -- exactly the case a branch-scoped `gh pr view` stops resolving.

    `None` when `gh` cannot answer. The caller reports a merge without a
    post-merge verdict rather than failing a merge that already succeeded.
    """
    code, out, _ = _run(
        ["gh", "pr", "view", str(pr_num), "--json", "mergeCommit",
         "--jq", ".mergeCommit.oid"],
        workdir, timeout=60,
    )
    sha = out.strip()
    return sha if code == 0 and sha else None


def _push_reused(workdir: Path, head: str | None) -> tuple[bool, str]:
    """Push local HEAD to a reused PR's branch when `origin` lacks it.

    `(True, "")` when the branch already holds HEAD, `(True, "pushed local
    commits")` after a push, `(False, why)` when the push is refused. Never
    forced: a branch that moved off local HEAD's line (a `--restart` re-cut,
    another checkout's push) is a person's to reconcile, the same standing
    the pre-merge push gate takes."""
    local = cycles_log.head_sha(workdir)
    if head:
        code, out, _ = _run(["git", "ls-remote", "origin", head], workdir, timeout=60, retries=2)
        remote = out.split()[0] if code == 0 and out.strip() else None
        target = f"HEAD:{head}"
    else:
        remote, target = remote_head(workdir)[0], "HEAD"
    if local is not None and local == remote:
        return True, ""

    code, _, err = _run(["git", "push", "origin", target], workdir, timeout=180, retries=2)
    if code != 0:
        return False, f"git push failed -- its CI would grade a head without the local commits: {_shell.brief(err, 200)}"
    return True, "pushed local commits"


def create_pr(
    workdir: Path, *, title: str, body: str, head: str | None = None,
    base: str | None = None, known_pr_url: str | None = None,
) -> tuple[str | None, str]:
    """Create the PR, or return the one that already exists.

    Idempotent on purpose: the tail is safe to re-run after a blocked step,
    and a second `gh pr create` for the same branch fails rather than
    duplicating -- surfacing that failure as an error would make retry look
    broken when it is the normal path.

    `known_pr_url`, when given (`reasona.ledger`'s record of a PR this
    same unit already created in an earlier, interrupted run), is checked
    only as a FALLBACK -- `gh pr view` below is still the live source of
    truth and wins whenever it has an answer. The ledger only matters when
    `gh` itself comes up empty (e.g. this call runs before the working tree
    is on the PR's branch): using the remembered URL there avoids `gh pr
    create` producing a duplicate that a live-but-incomplete `gh` query
    missed, without ever trusting a stale ledger over a live one.

    `head`/`base`, when given, are passed to `gh pr create` explicitly
    (`gh_pr.py` always supplies both -- never rely on `gh` detecting the
    current branch from CWD, which breaks whenever the
    caller's working directory differs from the branch's own worktree,
    exactly the shape this project's per-unit worktrees have).

    A reused PR is given local HEAD before it is returned: a re-run's sync
    and fixes commit locally, and the gh-review that follows reads the CI of
    whatever head the PR holds (`_push_reused()`).
    """
    existing = existing_pr_url(workdir)
    if existing:
        url, reason = existing, "reused existing PR"
    elif known_pr_url:
        url, reason = known_pr_url, "reused PR recorded in the ledger (gh pr view did not see it)"
    else:
        url = None
    if url:
        pushed, detail = _push_reused(workdir, head)
        if not pushed:
            return None, f"{reason} {url}, but {detail}"
        return url, f"{reason}, {detail}" if detail else reason

    code, _, err = _run(["git", "push", "-u", "origin", "HEAD"], workdir, timeout=180, retries=2)
    if code != 0:
        return None, f"git push failed: {_shell.brief(err, 200)}"

    cmd = ["gh", "pr", "create", "--title", title, "--body", body or title]
    if head:
        cmd += ["--head", head]
    if base:
        cmd += ["--base", base]
    for attempt in range(_PR_CREATE_ATTEMPTS):
        code, out, err = _run(cmd, workdir, timeout=120)
        if code == 0:
            url = out.strip().splitlines()[-1] if out.strip() else existing_pr_url(workdir)
            return url, "PR created"

        # Asked before any retry: a 502 can arrive after GitHub created the
        # PR, and a second create would then fail on the duplicate
        # (target-repo plan 57).
        created = existing_pr_url(workdir, head=head)
        if created:
            return created, "PR created (gh pr create reported an error after creating it)"
        if attempt + 1 < _PR_CREATE_ATTEMPTS:
            time.sleep(_PR_CREATE_RETRY_SECONDS)
    return None, f"gh pr create failed: {err.strip()[:200]}"


def squash_merge(
    workdir: Path, msg: SquashMessage, *, pr_num: int | str, queue_wait_seconds: int,
    match_head_commit: str | None = None, sleep_fn=time.sleep,
) -> tuple[bool, str]:
    """`gh pr merge --squash` with the built title and body.

    GitHub appends ` (#<pr>)` to a squash title itself, which is why
    `squash.build` never adds one.

    `match_head_commit`, when given, is passed as `gh pr merge`'s own
    `--match-head-commit` -- the head sha every gate this round ran
    actually verified (docs/plans/07-contract-gate.md PR 3's contract
    check among them). Without it, this call merges whatever GitHub
    currently holds as the PR's head, which a push landing between that
    verification and this call would silently swap out from under it --
    the contract check would then have verified a head that was never the
    one merged. A mismatch reports `Head branch was modified. Review and
    try the merge again.` and exits non-zero; `is_head_mismatch_failure()`
    recognizes that text so the caller re-enters the round loop and
    reverifies every gate against the new head, instead of treating it as
    an ordinary merge failure.

    **The exit code answers "did the command finish", not "did the PR
    merge", and the two can disagree.** Measured on target-repo
    PR #1522: `gh pr merge --delete-branch` merged the PR, then failed its
    own local cleanup with `fatal: 'main' is already used by worktree at
    <repo>` and exited non-zero. reasona called a merged PR blocked and
    left its worktree standing while two dependent units waited. So a
    non-zero exit is a question here, not a verdict: GitHub is asked
    whether the PR merged, and only a state it does NOT report as merged
    is a failure. An unreadable answer leaves the failure standing -- a
    confirmation that cannot be read is not a confirmation.

    **The branch is retired by an explicit push, not by `--delete-branch`.**
    That flag is what broke the merge above: it deletes the remote branch
    and then checks the base branch out locally to delete the local one,
    which a per-unit worktree can never allow, since the base is checked
    out in the operator's own tree. The remote deletion is the half worth
    having -- leaning on the repository's `deleteBranchOnMerge` setting
    instead makes branch hygiene the host's behaviour rather than the
    tool's, and that setting is per repository and off by default. So it
    is asked for directly, with the same `git push origin --delete`
    `ship_plan.py` has always used, and nothing touches the local checkout.
    Deleting an already-deleted branch fails harmlessly and its exit code
    is not read.

    **A merge queue merges later, not here.** On a branch that requires
    one, `gh pr merge` only enqueues the PR (or enables auto-merge while
    required checks are pending) and exits 0. Retiring the branch then
    would close the PR. So one read after the merge asks whether GitHub
    still holds the PR for a later merge, and only then
    `_await_merge_queue()` waits for it to land. Without a queue that read
    says MERGED, and nothing else changes.
    """
    # `--body` goes out even when empty: without it GitHub uses the
    # repository's default squash body, which under `COMMIT_MESSAGES` is
    # every branch commit's message unchecked by `squash.guard()`.
    cmd = ["gh", "pr", "merge", "--squash", "--subject", msg.title, "--body", msg.body]
    if match_head_commit:
        cmd += ["--match-head-commit", match_head_commit]
    code, out, err = _run(cmd, workdir, timeout=180)
    read = _merge_queue_read(workdir, pr_num)
    if read is not None and read.held:
        landed, queue_reason = _await_merge_queue(
            workdir, pr_num, first=read, stall_seconds=queue_wait_seconds, sleep_fn=sleep_fn,
        )
        if not landed:
            return False, f"gh pr merge failed: {queue_reason}"
    elif code != 0 and not _pr_is_merged(workdir):
        return False, f"gh pr merge failed: {(err or out).strip()[:200]}"

    _code, branch, _err = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    branch = branch.strip()
    if branch and branch != "HEAD":
        _run(["git", "push", "origin", "--delete", branch], workdir, timeout=60)
    return True, "squash-merged"


def _pr_is_merged(workdir: Path) -> bool:
    """Whether GitHub reports this worktree's PR as merged.

    Read only when `gh pr merge` exited non-zero, to tell a merge that
    failed from one that succeeded and then tripped over a later step. A
    failed or unparsable read is `False`: this function can only ever
    UPGRADE a failure to a success, so its uncertain answer has to be the
    one that changes nothing.
    """
    code, out, _ = _run(["gh", "pr", "view", "--json", "state", "--jq", ".state"], workdir, timeout=60)
    return code == 0 and out.strip().upper() == _PR_MERGED


_PR_MERGED = "MERGED"
_PR_OPEN = "OPEN"

# How often `_await_merge_queue()` re-reads a queued PR. A module constant
# like `_MERGE_READINESS_POLL_SECONDS`: what an operator tunes is how long
# to wait (`gh_review_max_wait_s`), not how often to ask.
_MERGE_QUEUE_POLL_SECONDS = 30

# `gh pr view --json` has no merge-queue field, so the read goes through
# GraphQL. `{owner}`/`{repo}` are `gh api`'s own placeholders for the
# repository of the working directory.
_MERGE_QUEUE_QUERY = (
    "query($owner:String!,$repo:String!,$n:Int!){repository(owner:$owner,name:$repo)"
    "{pullRequest(number:$n){state autoMergeRequest{enabledAt} mergeQueueEntry{state position}}}}"
)


@dataclass(frozen=True)
class _MergeQueueRead:
    """One read of a PR's merge progress. `entry` is the queue entry's
    `(state, position)`, `None` when the PR is in no queue."""

    state: str
    entry: tuple[str, int] | None
    auto_merge: bool

    @property
    def held(self) -> bool:
        """GitHub holds the PR open to merge it later on its own."""
        return self.state == _PR_OPEN and (self.entry is not None or self.auto_merge)


def _merge_queue_read(workdir: Path, pr_num: int | str) -> _MergeQueueRead | None:
    """The PR's state, queue entry and auto-merge, or `None` when `gh`
    cannot answer -- which is no evidence of a queue."""
    code, out, _ = _run(
        ["gh", "api", "graphql", "-F", "owner={owner}", "-F", "repo={repo}", "-F", f"n={pr_num}",
         "-f", f"query={_MERGE_QUEUE_QUERY}"],
        workdir, timeout=60,
    )
    if code != 0:
        return None
    try:
        pr = json.loads(out)["data"]["repository"]["pullRequest"]
        entry = pr.get("mergeQueueEntry")
        return _MergeQueueRead(
            state=str(pr["state"]).upper(),
            entry=(str(entry["state"]), int(entry["position"])) if entry else None,
            auto_merge=pr.get("autoMergeRequest") is not None,
        )
    except (ValueError, KeyError, TypeError):
        return None


#: The reason `_await_merge_queue()` gives a PR GitHub dropped from the
#: queue -- matched by `MERGE_RACE_MARKERS`.
_MERGE_QUEUE_LEFT = "left the merge queue without merging"


def _await_merge_queue(
    workdir: Path, pr_num: int | str, *, first: _MergeQueueRead, stall_seconds: int, sleep_fn,
) -> tuple[bool, str]:
    """Poll a held PR until it merges, leaves the queue, or stops moving.

    A stall budget, as `gh_review_max_wait_s` is to the gh-review watch:
    any change in the read (an entry ahead merging moves this one up, the
    entry's checks start) restarts it, so a long queue that keeps moving
    is waited out. A read `gh` cannot answer changes nothing.

    Returns `(landed, reason)`. A PR left in the queue when the budget runs
    out stays there; GitHub may still merge it.
    """
    last, idle = first, 0
    while True:
        if idle >= stall_seconds:
            return False, f"still in the merge queue ({_queue_label(last)}) after {stall_seconds}s without progress"
        sleep_fn(_MERGE_QUEUE_POLL_SECONDS)
        idle += _MERGE_QUEUE_POLL_SECONDS
        read = _merge_queue_read(workdir, pr_num)
        if read is None:
            continue
        if read.state == _PR_MERGED:
            return True, ""
        if not read.held:
            return False, f"{_MERGE_QUEUE_LEFT} (state {read.state})"
        if read != last:
            last, idle = read, 0


def _queue_label(read: _MergeQueueRead) -> str:
    if read.entry is None:
        return "auto-merge"
    return f"{read.entry[0]}, position {read.entry[1]}"


def merge_state(workdir: Path, pr_num: int | str) -> str | None:
    """GitHub's own `mergeStateStatus` for this PR -- the answer to "will
    `gh pr merge` actually succeed", a different question from the one
    `run_gh_review()`'s check rollup answers (see `await_merge_readiness()`'s
    own docstring for why the two can disagree).

    `None` whenever `gh` cannot answer: a non-zero exit, output that is not
    parsable JSON, an empty body, or a well-formed JSON object carrying no
    `mergeStateStatus` key. An unreadable state is "cannot tell", never
    "ready" -- the caller treats it the same as any other non-`BLOCKED`
    reading and lets the merge attempt itself be the real answer.
    """
    code, out, _ = _run(
        ["gh", "pr", "view", str(pr_num), "--json", "mergeStateStatus"], workdir, timeout=60,
    )
    if code != 0:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    state = data.get("mergeStateStatus") if isinstance(data, dict) else None
    return state if isinstance(state, str) and state else None


# How often `await_merge_readiness()` re-asks GitHub while a merge reads
# `BLOCKED` -- a fixed module constant rather than a second configurable
# axis alongside `merge_readiness_wait_s`. What an operator tunes is how
# long to wait, not how often to ask.
_MERGE_READINESS_POLL_SECONDS = 10

#: The `mergeStateStatus` values that mean "GitHub has not settled this
#: yet", as opposed to a settled answer that happens not to be `CLEAN`.
#: `BLOCKED` is a required check that has not reported; `UNKNOWN` is
#: GitHub still recomputing mergeability, which is what the pre-merge
#: push just provoked. Every other value is settled and waiting on it
#: only spends the budget: `DIRTY` is a real conflict, `UNSTABLE` is
#: already mergeable, `BEHIND` needs a push rather than time.
_PENDING_MERGE_STATES = frozenset({"BLOCKED", "UNKNOWN"})


def await_merge_readiness(
    workdir: Path, pr_num: int | str, *, max_wait_seconds: int, sleep_fn=time.sleep,
) -> tuple[str | None, bool]:
    """Poll `merge_state()` until it reads a settled state
    (`_PENDING_MERGE_STATES`), or `max_wait_seconds` runs out.

    This narrows, rather than closes, the race `is_merge_race_failure()`
    already backstops: a required check whose RECORD GitHub has not
    created yet is invisible to `run_gh_review()`'s check rollup (which
    reads what it can SEE) and blocking to `gh pr merge` (which reads what
    the ruleset REQUIRES) -- `mergeStateStatus` is GitHub's own answer to
    the second question, on the PR's current head.

    **A pending state is waited on, never treated as a failure.**
    `BLOCKED` covers both a required check that has not reported yet
    (which resolves on its own) and a permanent condition such as an
    unfulfilled required review (which never will), and this function
    cannot tell the two apart from the outside. So it waits up to its
    budget either way and lets the merge attempt that follows -- with
    `is_merge_race_failure()` behind it -- settle which one it was, rather
    than becoming a second gate that could block a mergeable PR on a state
    it misread as permanent.

    That backstop is the reason the wait is safe, never a reason to skip
    it: it applies identically to both pending states, so it cannot be
    what tells them apart. What does is cost. `UNKNOWN` resolves on its
    own in seconds; waiting spends two polls, while returning immediately
    spends a whole final-phase round (sync, ship gate, another bounded
    `gh-review` poll) out of a finite `final_phase_rounds`.

    Returns the last state observed (`None` if `gh` never answered) and
    whether the wait ended on budget exhaustion rather than the state
    actually clearing, so the caller can report which of the two happened.
    """
    state = merge_state(workdir, pr_num)
    waited = 0
    while state in _PENDING_MERGE_STATES and waited < max_wait_seconds:
        sleep_fn(_MERGE_READINESS_POLL_SECONDS)
        waited += _MERGE_READINESS_POLL_SECONDS
        state = merge_state(workdir, pr_num)
    return state, state in _PENDING_MERGE_STATES


# `gh pr merge`'s own text for the two race shapes ("not
# mergeable", "Base branch was modified") plus the generic "conflict" a
# local auto-merge failure would report -- the classification of a
# non-zero `gh pr merge` distinguishes this class (re-enter the final phase) from everything else (auth/permission,
# PR state -- block immediately). Matched case-insensitively against
# `gh`'s actual stderr/stdout text, so this is inherently a best-effort
# classifier, not a guarantee -- a misclassified race still blocks
# immediately rather than silently retrying forever, which is the safe
# direction for this to be wrong in.
#
# Public (no leading underscore): `ship_plan.run_ship_plan()` meets the
# same refusals on its own merge and re-enters its own merge round on them
# the same way, so it reuses this classifier rather than duplicating the
# marker list.
#
# `722c93c`'s own commit body called this "the symptom, not the cause" --
# read on its own, that reads as a note to delete the marker once the
# cause (the watch never asking what the merge requires) was fixed.
# `docs/plans/06-required-checks.md`'s PR 4 fixes that cause, and this
# marker is not deleted: PR 4's own bounded hold has a release exit that
# attempts the merge WITHOUT proof a required check ever ran (a
# path-filtered workflow, a disabled integration), and the satisfaction
# test's own conservative fallback (unidentified producers collapsing to
# one) prices a genuine refusal as an accepted cost rather than designing
# it away -- see `[key: required-wait]`. Both reach `gh pr merge` before
# the required check settles, on purpose. A check whose record exists but
# has not settled is the race this marker retries; one with no record at
# all after the hold is not, and `unmergeable_reason()` blocks on it rather
# than re-entering. Closing the cause narrowed how often the symptom
# fires; it did not remove the reason this classifier exists.
MERGE_RACE_MARKERS = (
    "not mergeable", "base branch was modified", "not up to date", "conflict",
    # The propagation race the paragraph above names, in GitHub's own
    # words. Measured on target-repo PR #1522: the pre-merge push
    # created a commit, `gh pr merge` ran before that commit's required
    # check reported, and the refusal read `Repository rule violations
    # found / Required status check "changes" is expected` -- with the
    # check itself SUCCESS minutes later. Nothing matched, so a unit that
    # had passed every stage went terminal and two dependents stalled.
    #
    # The marker is this phrase and not `rule violations found`: a ruleset
    # refuses merges for permanent conditions too (`Changes must be made
    # through a pull request`), and treating those as races would spend
    # every round re-attempting what cannot succeed.
    "required status check",
    # GitHub dropped the PR from its merge queue: the merge group's CI
    # failed or conflicted with the entries ahead -- the base moving under
    # the PR, as the markers above. The round syncs and enqueues again.
    _MERGE_QUEUE_LEFT,
)


def capture_changed_files(workdir: Path, *, base: str = "origin/main") -> list[str]:
    """`git diff --name-only <base>...HEAD` -- the unit's real file scope.

    Three-dot on purpose: the files THIS branch changed relative to its
    merge base with `base`, not every difference between the two tips.
    Never raises -- an unreadable repo yields `[]`, since this feeds a
    report that must never block a merge.
    """
    code, out, _ = _run(["git", "diff", "--name-only", f"{base}...HEAD"], workdir, timeout=60)
    if code != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _report_undeclared_files(
    stage_name: str, unit, changed_files: list[str], live: list[str] | None = None,
) -> None:
    """Advisory only, never blocking: `console.report()` the files `unit`'s
    own diff actually touched that its `files:` declaration does not
    cover (`plan_compile.covers()` -- a directory prefix or glob counts).

    The 61-dev report: `crates/target-config/tests/deploy_config_drift.rs`
    was touched by six PR units in one plan, and fewer than two of them
    declared it in `files:` -- `check_plan.py`'s format gate only compares
    DECLARED file sets against each other (`files` overlap without a
    `depends_on` edge), so an under-declaration nothing else ever reads
    goes uncaught until it causes a real merge conflict between two units
    that never knew they shared a file. This is the one point in the
    pipeline where the unit's own REAL diff is known (right before its
    worktree is deleted) and its own declared `files:` both -- reported
    here rather than gated because a small legitimate ancillary edit is
    common and must never block a merge on its own.

    No `unit.files` at all is not an omission worth reporting -- a unit
    that declared nothing to begin with gets nothing checked here, the
    same "no files declared" reading `_is_docs_only()` (`pr_cycle.py`)
    already gives it elsewhere.

    `live` is `_live_manifest()`'s read: the unit's `files:` as its
    worktree's plan now reads, then the plan document. A unit widens its
    own `files:` there (`plan_contract` reports it as `unit-files`, never
    blocking), and judged against the startup snapshot every such file
    and the plan document itself read as
    undeclared -- project-e plan 65-1: 89 reported, 71 widened by the unit, 17
    the plan document, 1 really undeclared. What the unit widened is
    reported apart: it is how far refine-plan's `files:` fell short."""
    declared = getattr(unit, "files", None)
    if not declared:
        return
    live_files, plan_doc = (live[:-1], live[-1]) if live else (declared, None)
    touched = [f for f in changed_files if f != plan_doc]

    widened = [
        f for f in touched
        if not plan_compile.covers(f, declared) and plan_compile.covers(f, live_files)
    ]
    if widened:
        console.report(
            stage_name,
            f"widened `files:` by {len(widened)} file(s) during the run: {', '.join(widened)}",
        )

    undeclared = [f for f in touched if not plan_compile.covers(f, live_files)]
    if not undeclared:
        return
    console.report(
        stage_name,
        f"touched {len(undeclared)} file(s) this PR's `files:` does not declare: "
        f"{', '.join(undeclared)} -- widen `files:` or check for a missed depends_on edge",
    )


def is_merge_race_failure(reason: str) -> bool:
    lowered = reason.lower()
    return any(marker in lowered for marker in MERGE_RACE_MARKERS)


#: `gh pr merge --match-head-commit`'s own text -- confirmed against
#: GitHub's real merge-endpoint behavior -- when the PR's actual head does
#: not match the sha this round verified: a push landed between that
#: verification (the plan-contract check among them, docs/plans/
#: 07-contract-gate.md PR 3) and this merge attempt. Distinct from
#: `MERGE_RACE_MARKERS`: those ask whether an ordinary refusal might clear
#: on retry; this one means the head has already moved to a commit no gate
#: in this round has seen, so the round must re-verify everything from the
#: top against the new head, not just retry the same merge.
HEAD_MISMATCH_MARKER = "head branch was modified"


def is_head_mismatch_failure(reason: str) -> bool:
    return HEAD_MISMATCH_MARKER in reason.lower()


def unmergeable_reason(workdir: Path, *, pr_url: str, pr_num: int, base: str, refusal: str) -> str | None:
    """Why a refusal `is_merge_race_failure()` accepted cannot clear on a
    retry, or `None` when it still might.

    A required approving review that has not arrived is no race either:
    only a person can supply it, and `run-plan`/`ship-plan` both re-enter
    the merge on a resume, so blocking the unit costs nothing a retry
    would have earned.

    A required check with no record at all on the PR head, once the
    watch's required-check hold and the readiness wait have both run out,
    is no race: GitHub refuses every attempt until that check reports, and
    nothing a round does makes it report. Measured on the test repository
    PR #4: a status nothing ever posted cost ship-plan all 16
    `final_phase_rounds` readiness waits -- 37 minutes with no log line --
    before it failed anyway. A record still pending keeps the retry, and so
    does an answer that cannot be read.
    """
    decision = gh_review_mod.review_pending(workdir, pr_num=pr_num)
    if decision:
        return (
            f"{refusal} -- the PR's review decision is {decision}, which only a person can clear, so "
            "every retry meets the same refusal: approve the PR, then re-run the same command to merge it"
        )

    missing = gh_review_mod.required_never_reported(workdir, pr_url=pr_url, pr_num=pr_num, base=base)
    if not missing:
        return None
    return (
        f"{refusal} -- required check(s) {', '.join(missing)} never reported on the PR head after the "
        "required-check hold and the merge readiness wait, so every retry meets the same refusal"
    )


# --- final audit ------------------------------------------------------------

def _warm_audit_session(
    *, model: ResolvedModel, workdir: Path, rundir: Path, round_num: int, limits: dict | None = None,
) -> str:
    """One session id for the whole audit, or `""` to run session-less.

    The audit's independence is a per-UNIT property, not a per-CYCLE one:
    what makes it an independent last look is that it is not a
    continuation of the reviewer that already passed the unit, and a
    session of its own gives exactly that. Its LATER cycles are a
    different thing entirely -- they confirm the audit's own prior
    finding, so having the model still remember what it found is the
    whole point.

    Not stored: `session_store` is keyed by `(plan_name, stage_name,
    phase, role, index)` and `plan_name` is `None` outside `--resume`, so
    this conversation lives in a local for the length of this call and
    nowhere else. `""` on any failure -- a warmup that could not produce an
    id is a reason to fall back to today's fresh-session-per-cycle
    behaviour, never a reason to block a PR at its last gate.

    **This is a rule about the SESSION, not about whether the audit runs
    at all.** `run_final_phase()`'s own round loop separately checkpoints
    the `head_sha` a round last got a clean audit PASS at
    (`_load_final_audit_clean_sha()`/`_save_final_audit_clean_sha()`) and
    skips RE-DISPATCHING the audit on a resumed run when the current
    `head_sha` still matches it -- never reusing a session (there is none
    to reuse; every dispatch that skip prevents would have warmed a fresh
    one anyway), only skipping a second independent look at CODE THAT DID
    NOT CHANGE since the first one already looked at it and passed. Code
    that changed at all -- a fix, a sync, anything -- always gets a
    genuinely fresh audit; the checkpoint only ever matches when there was
    nothing new to look at in the first place.
    """
    try:
        outcome = warmup.warm(
            model=model, workdir=Path(workdir), limits=limits,
            log_path=run_artifacts.warmup_log_path(
                rundir, phase="final", scope=f"r{round_num}", kind="review", index=1,
                model=f"{model.adapter}:{model.model}:{model.effort}",
            ),
        )
    except (warmup.WarmupNotSupportedError, OSError):
        return ""
    return outcome.session_id if outcome.ok else ""


class _FixSession:
    """The one conversation every fix dispatch answering ONE round's audit
    shares -- the fix, its CI-fix rounds and its timeout resumes alike.

    The audit gets a fresh session per round for independence; dev gets one
    per round for memory: the fix answering cycle 2 knows what the fix of
    cycle 1 changed. A round boundary ends it, as it ends the audit's: a new
    round follows a sync or ship fix that changed the tree, so the previous
    round's memory describes a tree that is gone.

    Held here, never in `session_store`, the same way `_warm_audit_session()`
    holds the audit's: a resumed run starts a fresh round, and so a fresh
    session, with nothing stored to clear.

    A dispatch that did not complete may never have created its conversation
    (a locally minted `claude` id is only created by its first dispatch), so
    its id is dropped and the next dispatch warms a fresh one -- resuming it
    would fail on a conversation that does not exist. A warmup that yields
    no id runs the dispatch session-less, as every final fix ran before.
    """

    def __init__(self, *, workdir: Path, rundir: Path, round_num: int, limits: dict | None = None, warm_fn=None):
        self._workdir = Path(workdir)
        self._rundir = rundir
        self._round_num = round_num
        self._limits = limits
        self._warm_fn = warm_fn or warmup.warm
        self._session_id = ""
        self._new_session = False
        self._model: ResolvedModel | None = None

    def wrap(self, run_role_fn):
        """`run_role_fn`, with this round's session attached to every call."""
        def _run(**kwargs):
            self._ensure(kwargs["model"])
            if not self._session_id:
                return run_role_fn(**kwargs)

            result = run_role_fn(**kwargs, session_id=self._session_id, new_session=self._new_session)
            if result.review_result.role_status is RoleStatus.COMPLETE:
                self._new_session = False
            else:
                self._session_id = ""
            return result

        return _run

    def _ensure(self, model: ResolvedModel) -> None:
        """Keep the session for `model`, or warm one: a different tool never
        resumes another tool's id, and a different model on the same tool
        resumes only where the provider says the model can swap."""
        provider = registry.get(model.adapter)
        if self._session_id and self._model is not None and self._model.adapter == model.adapter:
            if self._model == model or provider.session_model_swappable:
                self._model = model
                return

        self._session_id, self._new_session, self._model = "", False, model
        try:
            outcome = self._warm_fn(
                model=model, workdir=self._workdir, limits=self._limits,
                log_path=run_artifacts.warmup_log_path(
                    self._rundir, phase="final", scope=f"r{self._round_num}", kind="dev",
                    model=f"{model.adapter}:{model.model}:{model.effort}",
                ),
            )
        except (warmup.WarmupNotSupportedError, OSError):
            return
        if not outcome.ok:
            return
        self._session_id = outcome.session_id
        # A locally minted id names no conversation until its first dispatch creates it.
        self._new_session = not provider.warmup_required


#: Opens the follow-up's list of previous MUST_FIX dev declined with a reason.
_DECLINED_HEADER = "Dev declined these previous MUST_FIX, each with a reason:"


def _audit_cycle_prompt(
    prompt: str, *, cycle: int, prev_must: list, resumed: bool, pr_meta_trailer: str = "",
    pr_meta_state: _PrMetaState, prev_declined: list[fix_account.AccountLine] = (),
    cycle1_checks: str = "",
) -> str:
    """The whole-PR audit on cycle 1; a confirmation pass after that.

    A fresh whole-PR audit every cycle is what exhausted the budget:
    nondeterministic audits keep surfacing something new until
    `MAX_FINAL_CYCLES` runs out, and the unit blocks having never
    converged. Cycle 2+ has one job -- confirm the previous cycle's own
    MUST_FIX are fixed, and that fixing them broke nothing.

    `resumed` is what makes the short form safe. On a resumed session the
    model already holds cycle 1's analysis, so the follow-up stands alone
    and the whole-PR prompt is not repeated. Without a session there is no
    such memory, so the audit prompt has to come along -- appended to, and
    contradicted by, the narrowing instruction. That contradiction is the
    price of having no session, not something to inflict on one that does.

    `pr_meta_trailer` (`_pr_meta_trailer()`, read this cycle) goes into
    EVERY form, the resumed one included: the session remembers the PR's
    title and body as cycle 1 read them, and a cycle confirming a
    description fix needs the corrected pair to judge it against. A
    follow-up whose `pr_meta_state` is `ABSENT` -- no PR URL, or a failed
    read -- gets `_PR_META_STALE_LINE` as well, resumed or not: no new
    finding may rest on an earlier pair, and a previous description
    finding is reported again rather than dropped unconfirmed.

    A listed location keeps the shape the audit reported it in -- no
    `:<line>` for a line-less one -- since the audit may repeat it, and
    `PR:None description` is not the `PR description` location
    `_pr_meta_fix_authorized()` accepts.

    `prev_declined` is dev's own `not fixed: <location> -- <why>` for the
    previous cycle's findings. Each cycle is otherwise a fresh look that
    never saw why dev declined, so a finding dev CANNOT satisfy -- e.g. one
    demanding a project-wide build the CI gate forbids dev to run -- came
    back unchanged, the fix no-op'd, and the unit blocked.

    `cycle1_checks` (`_widened_files_trailer()`)
    rides cycle 1 only: it asks for a check, and cycle 2+ must not hunt again -- a
    reference the full audit found broken comes back through `prev_must`
    like any other finding.
    """
    if cycle == 1:
        return f"{prompt}{pr_meta_trailer}{cycle1_checks}"

    listed = "\n".join(f"- {_listed_location(f)}" for f in prev_must) or "(none)"
    follow_up = (
        f"Follow-up audit (cycle {cycle}) of the PR you audited above. The previous cycle "
        f"reported {len(prev_must)} MUST_FIX and a fix has since been committed. Verify only:\n"
        "1) each previous MUST_FIX is now fixed,\n"
        "2) the fix introduced no regression.\n"
        "Do not hunt the rest of the PR again.\n"
        f"Previous MUST_FIX:\n{listed}\n"
    )
    if prev_declined:
        declined = "\n".join(f"- {ln.location} -- {ln.reason}" for ln in prev_declined)
        follow_up += (
            f"{_DECLINED_HEADER}\n{declined}\n"
            "Weigh each reason before reporting that finding again. If it holds -- the finding "
            "was wrong, or the change it asks for cannot be made under this run's own rules "
            "(dev may not run a project-wide build or test before committing) -- do not report "
            "it again. Report it again only if the reason does not hold, and say why.\n"
        )
    stale = f"{_PR_META_STALE_LINE}\n" if pr_meta_state is _PrMetaState.ABSENT else ""
    if resumed:
        return f"{follow_up}{pr_meta_trailer}{stale}"
    return f"{prompt}{pr_meta_trailer}\n\n---\n{follow_up}{stale}"


def _account_lines(
    fix: RoleRunResult, must_fix: list[Finding], advisory: list[Finding],
) -> list[fix_account.AccountLine]:
    return fix_account.account_lines(fix.raw_output_path, must_fix, advisory)


#: Shared with `pr_cycle.py`'s review loop (`cycle_gate.evaluate()`'s own
#: `declined_all`) -- moved to `fix_account.py` so neither module owns a
#: private copy of what "dev declined this finding" means.
_declined_lines = fix_account.declined_lines


def _listed_location(f: Finding) -> str:
    line = f":{f.line}" if f.line is not None else ""
    symbol = f" {f.symbol}" if f.symbol else ""
    return f"{f.path}{line}{symbol}"


class FinalPhaseStopped(Exception):
    """Raised internally by `run_final_audit()`/`run_ship_cycle()` when
    `ledger.stop_requested()` is honored right before what would have been
    their own next dispatch -- unwinds straight out to `run_final_phase()`,
    the one place that knows how to report a `"stopped"` status distinctly
    from `"blocked"`/`"failed"`, without changing either function's plain
    `(bool, str, list[RoleRunResult])`/`(ShipDecision, bool, list)` return
    contract that ~15 existing call sites already unpack positionally.
    Same idiom `pr_cycle.ModelUnavailableAbort` uses for a structurally
    identical problem (a deep-loop condition that has to skip every
    intermediate caller's own return shape). `dispatches` carries whatever
    this call already made before stopping -- never silently lost."""

    def __init__(self, dispatches: list[RoleRunResult]):
        self.dispatches = dispatches
        super().__init__("stop requested -- resume with a plain re-run")


#: The `progress` dict key `run_final_phase()`'s own round loop checkpoints
#: the last `head_sha` a `final_audit` round cleanly PASSed at -- see
#: `_load_final_audit_clean_sha()`/`_save_final_audit_clean_sha()`.
_FINAL_AUDIT_CLEAN_SHA_KEY = "final_audit_clean_sha"

#: The `progress` dict key counting the whole-PR `final_audit` passes this
#: unit has completed -- read against `final_audit_passes`.
_FINAL_AUDIT_PASSES_KEY = "final_audit_passes"


def _load_final_audit_clean_sha(
    log_workdir: Path, plan_name: str | None, stage_name: str,
) -> str | None:
    """The `head_sha` a PREVIOUS run of this unit's final phase last got a
    clean `final_audit` PASS at (if any) -- `None` for a caller with no
    `plan_name` (never checkpointed) or a unit with no checkpoint yet.

    Exists so a resumed run's round 1 can tell "nothing has changed since
    the last time this exact code was independently audited and passed"
    apart from "I have simply never checked" -- see `run_final_phase()`'s
    own round-loop comment for the incident this closes.
    """
    if not plan_name:
        return None
    progress = ledger.load_progress(log_workdir, plan_name, stage_name)
    if progress is None:
        return None
    return progress.get(_FINAL_AUDIT_CLEAN_SHA_KEY)


def _load_final_audit_passes(log_workdir: Path, plan_name: str | None, stage_name: str) -> int:
    """Whole-PR `final_audit` passes an earlier run of this unit completed --
    0 with no `plan_name`, no checkpoint, or one a later review or scan
    checkpoint replaced (a substantive resync starts the count over)."""
    if not plan_name:
        return 0
    passes = (ledger.load_progress(log_workdir, plan_name, stage_name) or {}).get(_FINAL_AUDIT_PASSES_KEY)
    return passes if isinstance(passes, int) else 0


def _save_final_audit_clean_sha(
    log_workdir: Path, plan_name: str | None, stage_name: str, head_sha: str | None,
    *, passes: int | None = None,
) -> None:
    """Checkpoint `head_sha` as the last `head_sha` a `final_audit` round
    cleanly PASSed at, and `passes` (when given) as the whole-PR passes the
    unit has completed. A no-op when `plan_name` is absent (nothing to key
    the checkpoint by) or `head_sha` is `None` (`cycles_log.head_sha()`'s own failure
    case -- never checkpoint a state that could not actually be read).

    Merges into whatever `progress` review/scan/the budget checkpoint
    already own, the same "load, set one key, save whole" shape
    `orchestrate._persist_budget()` already uses for the
    identical reason: `ledger.save_progress()` replaces `progress`
    wholesale, and this must not discard state those callers still own.
    """
    if not plan_name or head_sha is None:
        return
    progress = ledger.load_progress(log_workdir, plan_name, stage_name) or {}
    progress[_FINAL_AUDIT_CLEAN_SHA_KEY] = head_sha
    if passes is not None:
        progress[_FINAL_AUDIT_PASSES_KEY] = passes
    ledger.save_progress(log_workdir, plan_name, stage_name, progress)


#: The `progress` dict key `run_final_audit()`'s fix loop appends each fix
#: that moved the head to -- see `_save_final_audit_fix()`.
_FINAL_AUDIT_FIXES_KEY = "final_audit_fixes"


#: Moved to `fix_account.py` (`declined_finding()`) so `pr_cycle.py`'s
#: review loop can share it -- `cycle_gate.evaluate()`'s own `declined_all`.
_declined_finding = fix_account.declined_finding


def _save_final_audit_fix(
    log_workdir: Path, plan_name: str | None, stage_name: str, *, round_num: int, cycle: int,
    pre_fix_head: str | None, post_fix_head: str | None, must_fix: list[Finding],
    account: list[fix_account.AccountLine],
) -> None:
    """Record one final-audit fix under `_FINAL_AUDIT_FIXES_KEY`
    (docs/plans/11-plan-self-correction.md PR 4): its round and cycle, the two
    heads around its dispatch, and the `path` and `line` of every MUST_FIX it
    was dispatched for, each flagged when dev's `account` shows it declined
    that finding (`_declined_finding()`, which marks nothing on an account
    that cannot tell two findings at one path apart).

    A no-op with no `plan_name`, when either head could not be read, or when
    the head did not move: a fix that left no commit has no range to name.
    `_plan_contract_diff()` reads the record back to label a plan change made
    inside `pre_fix_head..post_fix_head`; `_fix_commits()` defines that range.

    The same "load, set one key, save whole" shape as
    `_save_final_audit_clean_sha()`, for the same reason: every other
    `progress` key stays as its owner left it. A later review or scan
    checkpoint replaces `progress` whole and the record with it, as it
    replaces `final_audit_clean_sha`."""
    if not plan_name or pre_fix_head is None or post_fix_head is None or pre_fix_head == post_fix_head:
        return
    record = {
        "round": round_num, "cycle": cycle, "pre_fix_head": pre_fix_head, "post_fix_head": post_fix_head,
        "must_fix": [{"path": f.path, "line": f.line, "declined": _declined_finding(f, must_fix, account)}
            for f in must_fix
        ],
    }
    progress = ledger.load_progress(log_workdir, plan_name, stage_name) or {}
    earlier = progress.get(_FINAL_AUDIT_FIXES_KEY)
    progress[_FINAL_AUDIT_FIXES_KEY] = [*(earlier if isinstance(earlier, list) else []), record]
    ledger.save_progress(log_workdir, plan_name, stage_name, progress)


def _load_final_audit_fixes(log_workdir: Path, plan_name: str | None, stage_name: str) -> list[dict]:
    """The fixes `_save_final_audit_fix()` recorded, oldest first -- none for
    a caller with no `plan_name`, a unit with no record, or one a later
    review or scan checkpoint replaced."""
    if not plan_name:
        return []
    fixes = (ledger.load_progress(log_workdir, plan_name, stage_name) or {}).get(_FINAL_AUDIT_FIXES_KEY)
    return [fix for fix in fixes if isinstance(fix, dict)] if isinstance(fixes, list) else []


def run_final_audit(
    *,
    workdir: Path,
    repo_workdir: Path | None = None,
    stage_name: str,
    pr_title: str,
    profile: str,
    resolved: dict[str, ResolvedModel],
    rundir: Path,
    budget: FixBudget,
    recurrence: RecurrenceTracker,
    convergence: ConvergenceTracker | None = None,
    base: str = "origin/main",
    run_role_fn=run_role,
    resolve_models_fn=None,
    plan_name: str | None = None,
    round_num: int = 1,
    entry_fingerprint: _EntryFingerprint | None = None,
) -> tuple[bool, str, list[RoleRunResult]]:
    """A fresh whole-PR audit, with its own bounded fix loop.

    `round_num`, from the caller's own `run_final_phase()` round counter,
    labels this call's dispatches `final-audit-r{round_num}` instead of the
    bare `role="compliance"`/`"backend"` -- both otherwise collide with the
    SCAN stage's own `compliance` dispatch (`pr_cycle.py`, `role=
    "compliance"`, no label) AND, since THIS function's own `cycle` resets
    to 1 on every call, with an EARLIER round's `run_final_audit()` call.
    Real incident: a peer session's forensic read of `compliance-c1.log`/
    `compliance-c2.log`/`compliance-c3.log` after an 8-hour ship stage
    turned out to be reading whichever round happened to write each
    filename LAST -- the round-1 cycle-1 audit that actually triggered the
    first fix was silently overwritten by a later round's own cycle 1, and
    was unrecoverable. See `docs/ARCHITECTURE.md` for the fuller incident.

    Dispatched as the `compliance` role rather than `final_audit`: the audit's
    prompt is what makes it an audit. The MODEL still comes from
    `resolved["final_audit"]`, so the audit runs on the model configured for
    it.

    Returns `(passed, reason, dispatches)`. A MUST_FIX here spends the
    `"final"` stage budget (cap `MAX_FINAL_CYCLES`), which no other caller
    produces -- the audit is the only thing that runs after the scan stage has
    already passed, so a finding at this point is by definition something
    every earlier role missed.

    `convergence` is the time-axis exit (§3.7.1's number-of-cycles axis),
    which this stage went without until a measurement found it missing:
    across this repo's own recorded history the final stage carried the
    MAJORITY of cross-cycle repeat findings (23 of 39 location matches, in
    47 consecutive cycle pairs) while being the one stage that never passed
    a tracker to `evaluate()`. Its only other termination rule is
    `observed_recurrence`, which requires two cycles to describe a finding
    in near-identical words and has fired zero times in 240 recorded
    decisions -- so in practice the audit ran to its cycle cap or passed,
    with nothing in between.

    An omitted tracker is built here rather than disabling the check,
    deliberately: `evaluate()`'s own `convergence=None` default is what let
    this stage lose the exit silently in the first place, and a safety rule
    that switches itself off when a caller forgets an argument is not one.
    Passing a tracker in is still what a caller wants -- `run_final_phase()`
    does -- since only a shared one spans the phase's rounds.

    `resolve_models_fn`, when given, refreshes `dev`/`dev_escalation`/
    `final_audit` all fresh at the top of every cycle in this function's
    own loop below -- but `final_audit` is never handed straight to the
    EXISTING `audit_session_id`. That id was warmed for one specific
    model; resuming it under a DIFFERENT model is exactly the failure
    `agent_dispatch.resolve_session()`'s stored-tool/model mismatch check
    exists to prevent for every `session_store`-backed role (docs/
    ARCHITECTURE.md §3.50) -- this function's own loop below runs the
    identical comparison locally, since `_warm_audit_session()` warms a
    session `session_store` never sees (see its own docstring) and so has
    no such check built in. A mismatch re-warms a brand new local session
    instead (`new_session=True` on whatever cycle that happens on, not
    only cycle 1), keeping the mid-call, THIS-CALL-ONLY scope
    `_warm_audit_session()`'s own docstring describes -- never promoted to
    `session_store`'s plan-wide persistence, which would let this audit
    resume across ROUNDS or across a resumed run, undermining the very
    independence it exists for. The dev-fix dispatches below share this
    call's `_FixSession`, which makes the same comparison itself on every
    dispatch, so refreshing `dev`/`dev_escalation` per cycle needs no care
    here either.

    **The PR's own title and body ride along in the prompt trailer, read
    fresh every cycle.** `existing_pr_url()`/`pr_meta()` -- the same `gh`
    calls the description-fix path below already made, just moved to the
    top of the loop, before the dispatch rather than after -- are what
    `_pr_meta_trailer()` renders into `[PR title]`/`[PR body]` lines
    alongside `[Current PR unit]`/`[Worktree]`, together with a sentence
    sanctioning a finding about the pair itself: `final_audit.md` scopes
    the audit to the worktree's diff and names no PR metadata, so without
    that sentence the audit would have the pair and no license to judge
    it. A failed read prints "could not be read" instead of the pair, so
    the audit has no reason to run `gh` itself; no PR resolvable yet
    prints neither the pair nor the sentence. Every cycle gets the pair
    it read, a resumed one included (`_audit_cycle_prompt()`): a cycle
    confirming a description fix has to see the corrected text. A
    follow-up cycle with no pair of its own (no PR URL, or a failed read),
    resumed or not, is also told any earlier pair and its sanction are
    stale (`_PR_META_STALE_LINE`), so no new finding ever rests on a pair
    other than the one this cycle read.

    A previous PR-metadata MUST_FIX is never dropped unconfirmed, but a
    re-report of it no longer settles anything by itself either. On a
    cycle with no current pair, `_PR_META_STALE_LINE` still asks for such
    a finding to be reported again where the audit believes it is open --
    a write that is still failing for a known reason needs that MUST_FIX
    to carry its retry -- but whether it counts as confirmed, reopened, or
    pending is this loop's own decision, not the audit's. If the previous
    cycle's fix never landed a metadata correction, a re-report is read
    the ordinary way, matched one to one against `prev_must`
    (`_unconfirmed_meta_findings()`): only a finding silently dropped (a
    PASS with no pair to have earned it) is held. But if the previous
    fix DID land one (`last_meta_landed`), nothing this cycle read could
    confirm OR reopen it, so a re-report counts for no more than a drop
    would: every pending PR-metadata finding is held regardless of what
    the audit reported this cycle (`_pending_meta_findings()`). Either
    way, a held cycle confirms nothing, so `prev_must` carries the whole
    previous list plus anything new this audit reported, and the stage
    retries within `evaluate()`'s inconclusive bound and aborts rather
    than passing a description nobody checked. The held cycle's pending
    metadata findings are kept out of `recurrence.record_cycle()` too, so
    a hold that confirmed nothing is never counted as the same finding
    surviving.

    One pre-dispatch `pr_meta()` read per cycle is reused below as
    `pre_fix_pair` and its fingerprint, and the URL as `pr_url`, rather
    than read again. A cycle that dispatches a fix still makes its own
    post-fix `pr_meta()` read to verify what moved (and
    `_apply_description_fix()` re-reads before a write). Because the
    pre-fix pair is now taken before the audit rather than after it, a
    person's edit to the description while the audit runs also counts as
    moved metadata for that cycle's fix.
    """
    convergence = convergence if convergence is not None else ConvergenceTracker()
    log_workdir = repo_workdir if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role_fn, repo_workdir)
    prompt = resolve_prompt("final_audit", profile=profile, workdir=log_workdir)
    if prompt is None:
        # B-7: this used to silently PASS a missing prompt ("the profile's
        # own decision" not to have one) -- but review/compliance treat the
        # identical condition (a role's prompt missing from every layer) as
        # an ABORT via `_missing_prompt_reason`, and every unit reaching
        # this stage means a profile that genuinely never configured
        # `final_audit.md` would skip its own last-line audit on every PR
        # without a trace. Same failure, same treatment: blocked, not a
        # quiet pass.
        return False, _missing_prompt_reason("final_audit", profile, log_workdir), []

    # R-1: minimal PR/worktree identity, the same trailer review/recheck's
    # packaged prompts already carry -- final_audit.md does not reference
    # the plan's own `## PR <N>:` section (it audits the diff, not plan
    # completeness), so unlike review/recheck this does not also need the
    # full section text `pr_cycle._pr_unit_context_block()` appends there.
    prompt += f"\n\n---\n[Current PR unit]: {pr_title}\n[Worktree]: {workdir}\n"
    # Where a finding about the PR's own title/body is filed -- the one
    # location `_pr_meta_fix_authorized()` accepts. In the trailer, not in
    # `final_audit.md`: an operator's override of that file never receives
    # an edit to the packaged copy, and this line has to reach every profile.
    # The pair itself -- and the sentence sanctioning a finding about it --
    # is appended fresh at the top of every cycle below, from the same `gh`
    # read `pre_fix_pair` reuses, rather than baked into this one-time base.
    prompt += f"{_PR_META_LOCATION_LINE}\n"

    # Tracked locally, alongside `audit_session_id` -- never `session_store`
    # (see this function's own docstring on why), so the comparison below
    # is this call's own equivalent of `agent_dispatch.resolve_session()`'s
    # stored-tool/model mismatch check, scoped to exactly this call's
    # lifetime instead of the plan-wide persistence `session_store` would
    # otherwise reopen.
    audit_model = resolved["final_audit"]
    # `exhausted_retr*` for the audit's warmup, from the repo root's config.
    warm_limits = config_file.resolve_limits(
        config_file.RUN_PLAN, project_cfg=config_file.load_project(repo_workdir or workdir),
        global_cfg=config_file.load_global(),
    )
    audit_session_id = _warm_audit_session(
        model=audit_model, workdir=workdir, rundir=rundir, round_num=round_num, limits=warm_limits,
    )
    fix_session = _FixSession(workdir=workdir, rundir=rundir, round_num=round_num, limits=warm_limits)

    dispatches: list[RoleRunResult] = []
    cycle = 0
    prev_must: list = []
    # The PR URL the latest cycle resolved, for matching a previous
    # finding filed under that URL on a cycle that resolved none.
    last_pr_url = ""
    guard_inconclusive = 0
    final_inconclusive = 0
    # Set by a cycle the audit answered with no block: the next cycle warms a
    # new session rather than resume one that refused (docs/ARCHITECTURE.md
    # §3.385).
    rewarm_audit = False
    # What the CI gate reverted away after the previous fix dispatch, when
    # it discarded a commit -- see `RoleRunResult.ci_discarded`.
    last_fix_discarded: str | None = None
    # That discarded run's own CI output, and whether the one retry
    # `evaluate()` grants for it has been spent. Without the output the
    # retry re-dispatches the same prompt that was already discarded once;
    # without the flag it would re-dispatch forever.
    last_fix_discard_tail: str | None = None
    discard_retry_used = False
    # See `cycle_gate.evaluate()`'s own `unchanged_since_last_fix` docstring.
    # No prior cycle to have failed on cycle 1, so this starts True (nothing
    # to report) and only flips to False right after a fix dispatch that
    # produced no new commit -- read by the NEXT cycle's `evaluate()` call.
    last_fix_landed = True
    # Whether the previous cycle's fix corrected the PR's own title or
    # description -- tracked apart from `last_fix_landed` (see the loop's
    # own comment next to `meta_moved` below for the incident this
    # separation closes). Starts `False`: nothing has been dispatched yet.
    last_meta_landed = False
    # What the previous fix left modified without committing, and whether the
    # one named retry `evaluate()` grants for that is spent -- see its
    # `last_fix_uncommitted`. Same shape as the discard pair above, and
    # mutually exclusive with it per cycle.
    last_fix_uncommitted: tuple[str, ...] = ()
    uncommitted_retry_used = False
    # Set right after a cycle whose `PR-DESCRIPTION-FIX` block was NOT
    # applied (it failed the pre-write validation, no issue number could be
    # resolved, or `gh_pr.repair_pr()` itself failed) and cleared by the
    # next fix dispatch that carries it: the notice is delivered to the
    # next fix prompt there is, which is not necessarily the next CYCLE --
    # an `inconclusive_retry` cycle dispatches no fix and passes it on
    # untouched.
    last_desc_fix_reason: str | None = None
    # ... and the bound on the retry that delivery needs. An unapplied
    # block leaves HEAD and the PR's metadata exactly where they were, so
    # `evaluate()`'s generic `unchanged_since_last_fix` fast-fail would end
    # the stage one cycle later with "another fix would repeat the same
    # no-op" -- before any prompt could carry the reason, and against a
    # dispatch that did NOT no-op: dev wrote a correction and this loop is
    # the half that could not land it. So it earns one informed retry --
    # granted while the reason is pending, spent on the dispatch that
    # carries it -- bounded exactly as a discard is by
    # `discard_retry_used`: told what went wrong once, and if the next
    # attempt fails the same way the generic fast-fail applies as it
    # always did.
    desc_fix_retry_used = False
    # Why the previous cycle's block was `_DESC_IGNORED`, for one line in
    # the next fix prompt. Only a notice: it asks for nothing to be rebuilt
    # and earns no retry allowance.
    last_desc_fix_ignored: str | None = None
    # Dev's reasoned `not fixed:` lines from the last fix dispatch, for the
    # next cycle's follow-up -- see `_audit_cycle_prompt()`.
    prev_declined: list[fix_account.AccountLine] = []
    cycle1_checks = _widened_files_trailer(
        ledger.read_widened_files(log_workdir, plan_name, stage_name) if plan_name else [],
    )
    while True:
        cycle += 1
        # Checked before this cycle's own audit dispatch below -- see
        # `FinalPhaseStopped`'s own docstring for why this raises rather
        # than returning, and `ledger.request_stop()`'s module comment for
        # the mechanism. Only meaningful with `plan_name` (never fires for
        # a caller outside ledger-scoped resume).
        # A `--after-pr`-scoped request (non-empty `targets`) is not for
        # this loop -- only `run_plan()`'s own unit-boundary check knows
        # whether THIS unit is inside that closure, so a scoped request is
        # left untouched here for that check to consume.
        if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
            console.report(
                stage_name,
                f"stop honored -- stopping before final_audit cycle {cycle} (after {cycle - 1} completed)",
            )
            raise FinalPhaseStopped(dispatches)
        # Re-resolved every cycle, same reasoning as `pr_cycle.py`'s
        # review/scan loops -- also covers the `ci_fast_command` resolution
        # further below, which used to be the only fresh-per-cycle read
        # here.
        dev_limits = config_file.resolve_limits(
            config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        # Read here, ahead of the fix-dispatch resolution further below
        # (`ci_fast_command` et al.) -- `_demote_forbidden_ci()` needs it
        # right after THIS cycle's audit dispatch, before `evaluate()` ever
        # sees the result.
        cycle_ci_full_command = config_file.resolve_ci_command(
            "full", config_file.load_project(log_workdir), config_file.load_global(),
        )
        models = resolve_models_fn() if resolve_models_fn is not None else resolved
        # `final_audit` DOES refresh here, unlike every other role in this
        # loop's earlier reasoning -- but a change is never handed straight
        # to the existing `audit_session_id`. That id was warmed for
        # `audit_model` specifically; a DIFFERENT model resuming it would
        # be asked to continue a conversation it never created (exactly
        # the failure `agent_dispatch.resolve_session()`'s own stored-
        # tool/model check exists to prevent for every session_store-backed
        # role -- this is that same check, local to this call). A mismatch
        # re-warms a brand NEW local session instead, and this cycle's
        # dispatch is `new_session=True` regardless of `cycle` -- it is
        # AS FRESH as cycle 1 was, whatever cycle number it happens to be.
        new_model = models["final_audit"]
        is_new_session_this_cycle = cycle == 1
        if new_model != audit_model or rewarm_audit:
            audit_model = new_model
            rewarm_audit = False
            audit_session_id = _warm_audit_session(
                model=audit_model, workdir=workdir, rundir=rundir, round_num=round_num, limits=warm_limits,
            )
            is_new_session_this_cycle = True

        # Read once per cycle, BEFORE the dispatch, so the audit itself
        # carries the pair rather than having to go read it. `pre_fix_pair`/
        # `pr_url` below reuse these values instead of reading them again;
        # the post-fix verification read is separate.
        cycle_pr_url = existing_pr_url(workdir)
        cycle_pr_meta = pr_meta(workdir) if cycle_pr_url is not None else None
        cycle_prompt = _audit_cycle_prompt(
            prompt, cycle=cycle, prev_must=prev_must,
            resumed=bool(audit_session_id) and not is_new_session_this_cycle,
            pr_meta_trailer=_pr_meta_trailer(cycle_pr_url, cycle_pr_meta),
            pr_meta_state=_PrMetaState.ABSENT if cycle_pr_meta is None else _PrMetaState.PRESENT,
            prev_declined=prev_declined,
            cycle1_checks=cycle1_checks,
        )
        console.report(stage_name, f"final audit: dispatching cycle {cycle}")
        guard_before = worktree_guard.capture(workdir)
        result = None
        try:
            result = run_role_fn(
                workdir=workdir, role="compliance", label=f"final-audit-r{round_num}",
                phase="final", name_scope=f"r{round_num}", index=1,
                prompt=cycle_prompt, model=audit_model, rundir=rundir, cycle=cycle,
                session_id=audit_session_id, new_session=is_new_session_this_cycle,
                )
        finally:
            guard_result = worktree_guard.enforce(workdir=workdir, before=guard_before)
            if guard_result.violated and result is not None:
                result.review_result = ReviewResult(role_status=RoleStatus.INCONCLUSIVE)
                result.error_detail = guard_result.detail
                result.guard_tripped = True
        result.is_final_audit = True
        if not result.guard_tripped:
            _hold_missing_block(result)
            rewarm_audit = result.review_result.missing_block
            result.review_result = _demote_forbidden_ci(
                stage_name, cycle, result.review_result, forbidden_command=cycle_ci_full_command,
            )
        # Fail closed on a description finding this cycle could not check:
        # with no current pair, a PASS that drops a previous PR-metadata
        # MUST_FIX is a verdict nobody could have reached, so the cycle is
        # INCONCLUSIVE -- `evaluate()`'s bounded retry, then abort. A held
        # cycle confirms nothing, so `prev_must` keeps the whole previous
        # list and adds this cycle's own findings, which also stay on its
        # result: a new regression reported alongside must not vanish.
        #
        # A RE-report is read two different ways depending on whether the
        # PREVIOUS cycle's fix landed a metadata correction
        # (`last_meta_landed`). If it did not, nothing has changed and a
        # re-report still means "this finding is genuinely still open" --
        # left to the ordinary fix budget and recurrence rules, the same
        # as any other MUST_FIX, so a write that keeps failing for a known
        # reason (`desc_fix_retry` below) keeps its normal retry. If it
        # DID land, though, this cycle has nothing to confirm OR reopen it
        # against, so a re-report means no more than a drop would --
        # `_pending_meta_findings()` holds the cycle on any pending
        # metadata finding regardless of what this cycle's audit reported.
        unconfirmed: list[Finding] = []
        if cycle_pr_meta is None and not result.guard_tripped:
            unconfirmed = (
                _pending_meta_findings(prev_must, pr_url=last_pr_url) if last_meta_landed else
                _unconfirmed_meta_findings(prev_must, result.review_result.must_fix, pr_url=last_pr_url)
            )
        if unconfirmed:
            result.review_result = replace(result.review_result, role_status=RoleStatus.INCONCLUSIVE)
            result.error_detail = (
                "the PR's title and body could not be read this cycle, so the previous "
                f"finding(s) about them ({', '.join(_listed_location(f) for f in unconfirmed)}) "
                "could not be confirmed fixed"
            )
            console.report(stage_name, f"final audit cycle {cycle}: INCONCLUSIVE -- {result.error_detail}")
        if cycle_pr_url is not None:
            last_pr_url = cycle_pr_url
        dispatches.append(result)
        cycles_log.record_dispatch(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            stage="final", cycle=cycle,
            role="final_audit", model=audit_model, result=result.review_result,
            error_detail=result.error_detail,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            started_at=result.started_at, timed_out=result.timed_out,
        )
        # Every cycle -- see `RecurrenceTracker.record_cycle`. The audit is a
        # single role, so it has no cross-reviewer convergence signal, and it
        # runs no recheck routing, so no `scope_exceeded` either: its only
        # available trigger is `observed_recurrence`. A held cycle's pending
        # PR-metadata findings are withheld here, whether re-reported or
        # not -- they confirmed nothing, so they must not count as a
        # finding surviving a cycle towards `observed_recurrence`.
        recorded_must_fix = result.review_result.must_fix
        if unconfirmed:
            recorded_must_fix = [
                f for f in recorded_must_fix
                if not _pr_meta_fix_authorized([f], pr_url=last_pr_url)
            ]
        # A fresh dev-model session pairs findings restated in other words
        # with the previous cycle's (§3.275) -- never the round's audit or
        # fix session.
        restated = restated_keys(
            recurrence.previous_findings, recorded_must_fix, workdir=workdir, rundir=rundir, cycle=cycle,
            phase="final", name_scope=f"r{round_num}", stage_name=stage_name,
            model=models["dev"], run_role_fn=run_role_fn,
            log_fn=_judge_logger(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name, cycle=cycle,
            ),
        )
        recurrence.record_cycle(recorded_must_fix, restated=restated)
        # A cycle with no block, like a guard trip, confirmed nothing: the next
        # one still checks the previous findings.
        if unconfirmed:
            prev_must = _union_findings(result.review_result.must_fix, prev_must)
        elif not result.guard_tripped and not result.review_result.missing_block:
            prev_must = list(result.review_result.must_fix)

        if result.guard_tripped:
            guard_inconclusive += 1
            max_inconclusive = dev_limits["inconclusive_attempts"]
            if guard_inconclusive >= max_inconclusive:
                reason = (
                    "final_audit: worktree guard tripped on every attempt "
                    f"({guard_inconclusive}/{max_inconclusive}) -- {result.error_detail}"
                )
                cycles_log.record_decision(
                    workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                    stage="final", cycle=cycle, action="abort", reason=reason,
                )
                return False, reason, dispatches
            cycles_log.record_decision(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                stage="final", cycle=cycle, action="inconclusive_retry",
                reason=f"worktree guard tripped, attempt {guard_inconclusive}/{max_inconclusive}",
            )
            continue
        guard_inconclusive = 0  # a clean cycle -- the guard-trip streak is over

        # `desc_fix_retry` is a fact the CALLER supplies, and this caller
        # holds one HEAD does not carry: the previous dispatch returned a
        # description correction this loop could not apply, so "the tree
        # did not move" is true and "another dispatch would repeat the same
        # no-op" is not. Passed to `evaluate()` as its own priority
        # allowance (see that function's own docstring) rather than folded
        # into `unchanged_since_last_fix` here -- suppressing only THAT flag
        # used to let a repeated finding still fall through to
        # `observed_recurrence`'s exhausted-escalation fail one line later,
        # which is the same wrong verdict from a different signal.
        #
        # The bound is NOT spent here -- `evaluate()` may answer
        # `inconclusive_retry`, which dispatches no fix at all, and an
        # entitlement consumed by a cycle that carried the reason nowhere is
        # an entitlement lost. It is spent where the reason is actually
        # handed to a dispatch, below.
        #
        # Nor does it depend on `last_fix_landed`. A cycle that could not
        # carry the reason (no PR URL, no metadata) may still have landed a
        # separate CODE fix, which says nothing about the description block
        # still waiting -- and with the allowance withdrawn on that account,
        # recurrence or a same-model escalation could end the stage before
        # the first prompt able to use the reason went out. `last_fix_landed`
        # stays what it is for: the ordinary no-op accounting. So this stays
        # True for as long as a reason is pending and undelivered, bounded
        # by the stage's own fix budget, which `evaluate()` still spends.
        desc_fix_retry = last_desc_fix_reason is not None and not desc_fix_retry_used

        decision = evaluate(
            result.review_result, budget, "final", recurrence,
            inconclusive_attempts=final_inconclusive, escalation_model=models["dev_escalation"].model,
            convergence=convergence,
            convergence_window=dev_limits["final_convergence_window"],
            limits=dev_limits,
            unchanged_since_last_fix=not last_fix_landed,
            meta_landed=last_meta_landed,
            desc_fix_retry=desc_fix_retry,
            last_fix_discarded=last_fix_discarded,
            round_num=round_num, cycle=cycle,
            discard_retry_used=discard_retry_used,
            last_fix_uncommitted=last_fix_uncommitted,
            uncommitted_retry_used=uncommitted_retry_used,
        )
        cycles_log.record_decision(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            stage="final", cycle=cycle,
            action=decision.action, reason=decision.reason,
            escalated_model=decision.escalated_model,
            escalation_trigger=decision.escalation_trigger,
            evidence=decision.evidence,
        )
        if decision.action == "pass":
            console.report(stage_name, f"final audit: clean after cycle {cycle}")
            return True, f"final audit clean after {cycle} cycle(s)", dispatches
        if decision.action in ("fail", "abort"):
            console.report(stage_name, f"final audit: {decision.action} at cycle {cycle} -- {decision.reason}")
            return False, f"final audit: {decision.reason}", dispatches
        if decision.action == "inconclusive_retry":
            # `evaluate()` already carries a bounded retry budget for this
            # exact case (`inconclusive_attempts`/`max_inconclusive`, same
            # shape `pr_cycle.py`'s review/scan loops use for
            # `review_inconclusive`/`scan_inconclusive`) -- it returns
            # `"abort"` once that budget is exhausted, handled by the
            # `fail`/`abort` branch above. What used to be missing here was
            # the counter itself: this loop passed a literal `0` every
            # cycle, so `evaluate()` could never see more than "attempt
            # 1/N" and this branch treated a SINGLE inconclusive dispatch
            # (e.g. a truncated write with no output file, exit=0, no
            # timeout) as a hard stop instead of a retry -- unlike
            # review/scan, which retries the same cycle on this exact
            # verdict. `final_inconclusive` below is that missing counter.
            final_inconclusive += 1
            continue
        final_inconclusive = 0  # conclusive result -- the streak is over

        # B-5: same CI-fast gate the review/scan fix loops apply. Read from
        # `log_workdir` (the top-level repo), not `workdir` (this unit's
        # own worktree) -- same reasoning as the prompt resolution above.
        ci_fast_command = config_file.resolve_ci_command(
            "fast", config_file.load_project(log_workdir), config_file.load_global(),
        )
        # §3.40 named three CI-gate dispatch points and this stage was the
        # one it missed: without `ci_doc_command`/`base`, `_run_dev_fix()`
        # classifies against a `None` base, which resolves to "source" and
        # so always picks `ci.fast`. Safe, but wrong in exactly the case
        # `ci.doc` exists for -- a markdown-only unit's LAST fix running the
        # source build command that its earlier fixes were spared.
        ci_doc_command = config_file.resolve_ci_command(
            "doc", config_file.load_project(log_workdir), config_file.load_global(),
        )
        # The fourth CI-gate dispatch point, missed by §3.112's own sweep the
        # same way §3.40 missed this stage's `ci.doc`: every other gate that
        # follows a dev fix folds the formatter in first, so a formatting
        # break costs no round and hides no layer behind it in a fail-fast
        # chain. Without it, this stage paid a `final` round -- shared with
        # the audit rounds themselves -- for something `make fmt` clears.
        ci_format_command = config_file.resolve_ci_command(
            "format", config_file.load_project(log_workdir), config_file.load_global(),
        )
        if skip := ci_gate.checks_skip(ci_gate.CiScope.FROM_PR, log_workdir):
            console.report(pr_title, f"final audit fix c{cycle}: CI skipped by {skip}")
            ci_fast_command = ci_doc_command = ci_format_command = None
        pre_fix_head = cycles_log.head_sha(workdir)
        # Both surfaces this audit re-reads, captured together: a finding
        # can be about the diff OR about the PR's own description, and a
        # fix that corrects the second leaves the first untouched. Reused
        # from the top of this cycle's own loop iteration rather than a
        # second `gh` call -- the decoded pair goes into the fix prompt
        # below, the fingerprint derived from it into the landed-fix
        # comparison, and it is the SAME pair the audit dispatch above was
        # just given in its own prompt trailer.
        pre_fix_pair = cycle_pr_meta
        pre_fix_meta = pr_meta_fingerprint(pre_fix_pair)
        console.report(
            stage_name,
            f"final audit cycle {cycle}: {len(result.review_result.must_fix)} MUST_FIX found, dispatching fix",
        )
        # This stage runs after the PR exists, so a finding here CAN be
        # about its description -- see `role_prompt.fix_task()`'s own
        # paragraph. Reused from the top of this cycle's loop iteration,
        # same reasoning as `pre_fix_pair` above -- this function is called
        # directly by its own tests and by `run_final_phase()`, neither of
        # which carries a URL, and `gh pr view` is the same source
        # `create_pr()` already trusts for "does this PR exist". The
        # current title/body are `pr_meta()`'s own decoded pair from that
        # read -- `None` for either when it failed, which
        # `role_prompt.fix_task()` turns into "do not guess" rather than a
        # stale or empty pair. Resolved before the retry addendum below,
        # which may only be spent on a prompt that prints both.
        pr_url = cycle_pr_url
        pr_current_title, pr_current_body = (
            pre_fix_pair if pr_url and pre_fix_pair is not None else (None, None)
        )
        # The number `Closes #<N>` must carry, with `pr.issue` on --
        # resolved the same live way `_apply_description_fix()` resolves it
        # again at write time (`_live_issue_num()`), rather than trusting
        # whatever number the current body happens to hold. Telling dev to
        # "keep the number currently present" left the prompt satisfiable by
        # a block `_apply_description_fix()`'s own validation then rejects,
        # e.g. after an operator edits `Closes #N` to the wrong issue: dev
        # copies exactly what the instruction asked for and still fails the
        # write. `issue_unresolved` when this branch was never renamed onto
        # `issue/<N>-<slug>` -- `role_prompt.fix_task()` then tells dev not
        # to emit a block at all rather than one this orchestrator can never
        # write. With `pr.issue` off the PR closes nothing and no number is
        # needed.
        issue_link = config_file.resolve_pr_issue(config_file.load_project(log_workdir), config_file.load_global())
        # The template, language and title style the PR was opened under, read again
        # each cycle like `issue_link`: the block instruction names the
        # headings, and the write is checked against the same ones. Without
        # a PR there is no block to ask for.
        pr_format = pr_template.for_repo(log_workdir) if pr_url else pr_template.DEFAULT_FORMAT
        issue_linked = pr_url is not None and issue_link is config_file.IssueLink.CREATE
        pr_issue_num = _live_issue_num(workdir) if issue_linked else None
        issue_unresolved = issue_linked and pr_issue_num is None

        # The two cases where a fix dispatch gets more than the findings: the
        # previous attempt was discarded, or it did the work and never
        # committed it -- and `evaluate()` granted a retry on the condition
        # that this one is told which. The discard notice reuses
        # `build_ci_fix_prompt()` -- the same rendering cycle-0 and the sync
        # conflict fix already use -- rather than a third copy of it. Both
        # can be set at once -- the gate's `reset --hard` leaves untracked
        # files behind -- and the discard wins, exactly as it does in
        # `evaluate()`: it carries the CI output that explains the failure,
        # and the uncommitted retry stays unspent because it was not granted.
        retry_addendum = ""
        if last_fix_discarded and last_fix_discard_tail and not discard_retry_used:
            retry_addendum = ci_fix.build_ci_fix_prompt(DISCARDED_CI_FIX_LEAD, last_fix_discard_tail)
            discard_retry_used = True
        if last_fix_uncommitted and not uncommitted_retry_used and not retry_addendum:
            retry_addendum = _uncommitted_notice(last_fix_uncommitted)
            uncommitted_retry_used = True
        # Only where this prompt carries the block instruction AND the live
        # pair the note tells dev to rebuild from -- the same condition
        # `role_prompt.fix_task()` prints `Current title:` under: a PR URL, a
        # resolved issue number where one is needed (without one the prompt
        # FORBIDS a block), and a readable pair. A cycle whose PR URL or
        # metadata read failed leaves both the reason and
        # `desc_fix_retry_used` untouched for the next dispatch that can use
        # them; the stage budget still bounds how many such cycles run.
        desc_prompt_usable = (
            pr_url is not None and not issue_unresolved and pr_current_title is not None
        )
        if last_desc_fix_reason and issue_unresolved:
            # A prompt that forbids the block is not a delivery point that
            # will ever come right: the issue number is read from the
            # checked-out branch, which this stage does not rename. Keeping
            # the reason pending would hold `evaluate()`'s allowance open
            # for every remaining cycle. So it is settled here -- told once,
            # in words that agree with the prompt above it, and spent.
            note = (
                "The PR-DESCRIPTION-FIX block you returned last time was NOT applied to the "
                f"PR: {last_desc_fix_reason}. This cycle cannot accept a block either (see "
                "above): do not return one, and account for a finding about the description "
                "on its own `not fixed:` line."
            )
            retry_addendum = f"{retry_addendum}\n\n{note}" if retry_addendum else note
            last_desc_fix_reason = None
            desc_fix_retry_used = True
        if last_desc_fix_ignored:
            note = (
                "The PR-DESCRIPTION-FIX block you returned last time was not used: "
                f"{last_desc_fix_ignored}. Return one only for a finding about this PR's own "
                "title or body."
            )
            retry_addendum = f"{retry_addendum}\n\n{note}" if retry_addendum else note
            last_desc_fix_ignored = None
        if last_desc_fix_reason and desc_prompt_usable:
            # Never "send the same block again": the PR may have moved since
            # it was built. One of the reasons this note carries is that a
            # person edited the description mid-dispatch, and the block dev
            # composed against the older text would overwrite that edit --
            # this time accepted, because the cycle below re-reads the live
            # pair as its own baseline and dev's stale answer now matches
            # nothing it was checked against. So the ask is to rebuild from
            # what the PR carries NOW, which this prompt prints above.
            note = (
                "The PR-DESCRIPTION-FIX block you returned last time was NOT applied to the "
                f"PR: {last_desc_fix_reason}. The finding it answered is still open -- if it "
                "still applies, build the block AGAIN from the `Current title:`/`Current "
                "body:` shown above rather than resending your last answer. That pair is what "
                "the PR carries now and may already differ from the one you were shown last "
                "time: re-apply only the correction the finding asks for and keep everything "
                "else in it exactly as it now reads, so that a change someone else made in "
                "the meantime survives your fix. If the reason above names something in the "
                "block itself -- a title or body condition -- correct that as well; the other "
                "reasons are about this orchestrator's own state and name nothing in your "
                "answer to fix."
            )
            retry_addendum = f"{retry_addendum}\n\n{note}" if retry_addendum else note
            # Both spent here and only here: the reason is cleared because a
            # prompt now carries it, and the retry that delivery needed is
            # marked used because a dispatch is what received it. A cycle
            # that never reached this point spent neither.
            last_desc_fix_reason = None
            desc_fix_retry_used = True

        entry_before = entry_fingerprint.read() if entry_fingerprint else None
        fix = _run_dev_fix(
            workdir=workdir, pr_title=pr_title,
            findings=result.review_result.must_fix, dev_model=models["dev"],
            escalated_model=models["dev_escalation"] if decision.escalated_model else None, rundir=rundir,
            cycle=cycle, run_role_fn=fix_session.wrap(run_role_fn), pre_fix_head=pre_fix_head,
            ci_fast_command=ci_fast_command, ci_doc_command=ci_doc_command, ci_format_command=ci_format_command,
            ci_timeout=dev_limits["ci_fast_timeout_s"],
            timeout_resumes=dev_limits["inconclusive_attempts"], base_branch=base,
            recurring_keys=set(decision.evidence.get("recurring_keys", []) if decision.evidence else []),
            advisory=result.review_result.advisory,
            label_suffix=f"final-r{round_num}",
            phase="final", name_scope=f"r{round_num}",
            pr_url=pr_url, pr_current_title=pr_current_title, pr_current_body=pr_current_body,
            pr_issue_num=pr_issue_num, issue_link=issue_link, pr_format=pr_format,
            addendum=retry_addendum,
            budget=budget, limits=dev_limits,
            on_unfinished=ci_gate.OnUnfinished.RERUN,
        )
        account = _account_lines(fix, result.review_result.must_fix, result.review_result.advisory)
        prev_declined = _declined_lines(account)

        # The two head reads bound the fix: `pre_fix_head` was read before
        # `_run_dev_fix()`, whose CI-fix rounds commit inside it, and
        # `post_fix_head` is read here, right after. When both were read and
        # differ, `_save_final_audit_fix()` records the range with the
        # findings the dispatch was sent for -- the one place that holds
        # both, and what lets `run_final_stage()` label a plan change made
        # inside it. Read and recorded before any description handling below,
        # so an early return there (`_DESC_UNSAFE`) cannot drop the record of
        # a fix that already committed. The head before the first CI-fix
        # round stays local to `_run_dev_fix()`, so the record cannot tell a
        # fix commit from a CI-repair commit.
        post_fix_head = cycles_log.head_sha(workdir)
        _save_final_audit_fix(
            log_workdir, plan_name, stage_name, round_num=round_num, cycle=cycle,
            pre_fix_head=pre_fix_head, post_fix_head=post_fix_head,
            must_fix=result.review_result.must_fix, account=account,
        )
        if entry_fingerprint:
            entry_fingerprint.follow(entry_before)

        # The fix, then any CI-fix rounds its gate earned -- each its own dispatch.
        for dispatch in (fix, *fix.ci_fix_rounds):
            dispatches.append(dispatch)
            cycles_log.record_dispatch(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                stage="final", cycle=cycle,
                role=dispatch.role, model=dispatch.model,
                result=dispatch.review_result, error_detail=dispatch.error_detail,
                session_id=dispatch.session_id or None, fix_account=dispatch.fix_account,
                returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
                started_at=dispatch.started_at, timed_out=dispatch.timed_out,
                ci_discard_log=dispatch.ci_discard_log, ci_fail_log=dispatch.ci_fail_log,
            )

        # Dev cannot write its own PR's description (no GitHub credential,
        # no `gh` command) -- a correction rides back as a `PR-DESCRIPTION-
        # FIX` block in this dispatch's raw output instead, applied here,
        # OUTSIDE the agent, before the post-fix fingerprint read below so a
        # landed description fix is what that read observes. `gh_pr`
        # imports this module, so the import stays local to this call --
        # see `_run_dev_fix()`'s own docstring on the `pr_url` param.
        # Independent landed evidence for a confirmed `_DESC_APPLIED`
        # outcome below: `repair_pr()` already re-read the PR itself and
        # confirmed the edit landed, which must not be undone by a SEPARATE
        # post-fix `pr_meta()` read (further down) that happens to fail --
        # an unrelated transient `gh` failure there must not turn a
        # confirmed fix into a reported no-op.
        desc_applied = False
        if pr_url:
            try:
                raw_text = fix.raw_output_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw_text = ""
            outcome = _apply_description_fix(
                workdir, raw_text, pr_url=pr_url, current=pre_fix_pair,
                findings=result.review_result.must_fix, issue_link=issue_link, plan_name=plan_name,
                template=pr_format.pr, title_style=pr_format.title,
            )
            if outcome is not None and outcome[0] == _DESC_IGNORED:
                console.report(
                    stage_name,
                    f"final audit cycle {cycle}: PR-description block ignored -- {outcome[1]}",
                )
                last_desc_fix_ignored = outcome[1]
                outcome = None
            if outcome is not None:
                state, apply_reason = outcome
                desc_applied = state == _DESC_APPLIED
                # Reported whatever the outcome: an unresolved issue number, a
                # refused pair and a failed write are one event to an operator
                # watching the run -- dev returned a correction the PR did not
                # receive -- and only the last of the three used to say so.
                console.report(
                    stage_name,
                    f"final audit cycle {cycle}: PR-description fix "
                    + ("applied" if state == _DESC_APPLIED else f"NOT applied -- {apply_reason}"),
                )
                if state == _DESC_UNSAFE:
                    # No retry improves this one: what the PR's description
                    # now says is unknown, or known and wrong, and every
                    # later step of this phase leads to a merge. Stopping
                    # here leaves the unit blocked with the reason on it,
                    # which is a person's decision to make.
                    reason = (
                        "final audit: the PR's own description could not be left in a known "
                        f"state -- {apply_reason}"
                    )
                    cycles_log.record_decision(
                        workdir=workdir, log_workdir=log_workdir, plan_name=plan_name,
                        stage_name=stage_name, stage="final", cycle=cycle,
                        action="abort", reason=reason,
                    )
                    return False, reason, dispatches
                if state == _DESC_REJECTED:
                    last_desc_fix_reason = apply_reason

        # A description-only fix (`gh pr edit` inside `repair_pr()`, applied
        # above, no commit) moves the PR's metadata and nothing else, so it
        # counts as landed on that evidence alone -- judging it by HEAD would
        # fail the very fix the finding asked for. Checked first, and only
        # when the fingerprint was actually readable both times: `None` means
        # "cannot verify", the same way `cycles_log.head_sha()`'s `None` does.
        #
        # `desc_applied` ORs in independently: `repair_pr()` already
        # confirmed the edit landed via its OWN post-edit read, so a
        # SEPARATE failure of the read directly below (this is a second,
        # distinct `pr_meta()` call, its own transient `gh` failure
        # possible independently of the first) must not erase that
        # evidence -- without this, `post_fix_meta` reads `None`,
        # `meta_moved` is falsely `False`, and a confirmed fix is reported
        # as the very no-op it corrected.
        post_fix_meta = pr_meta_fingerprint(pr_meta(workdir))
        meta_moved = desc_applied or (
            pre_fix_meta is not None and post_fix_meta is not None
            and post_fix_meta != pre_fix_meta
        )

        # `post_fix_head` (read right after the dispatch, above) is `None` when
        # `cycles_log.head_sha()` cannot even determine HEAD (own docstring) -- "cannot
        # verify," never "definitely unchanged." `last_fix_landed` is left at
        # its previous value in that case, rather than asserting a negative
        # this call did not actually observe.
        #
        # A landed fix is MIRRORED, not pushed to the PR branch -- see
        # `push_backup()`'s docstring. This audit reads `git diff
        # origin/main...HEAD` (its own prompt), so the next cycle sees this
        # fix from the worktree without any push; and `run_gh_review()` has
        # already finished by the time this phase runs, so a PR-branch push
        # here would only wake `bugbot`/`compliance` on a state nothing
        # consumes. The PR branch gets one push, right before the merge.
        #
        # `last_fix_landed` is the WORKTREE signal alone, never folded
        # with `meta_moved`: a single dispatch can land a description fix
        # AND make a code commit the CI gate then discards, and folding
        # the two made `unchanged_since_last_fix` false for the surviving
        # code finding, which skipped its own discard/uncommitted retry
        # priority in `cycle_gate.evaluate()` -- see that function's own
        # `meta_landed` docstring. `last_meta_landed` carries the metadata
        # half to the next cycle's `evaluate()` call separately.
        last_fix_discarded = fix.ci_discarded
        last_fix_discard_tail = fix.ci_discard_tail
        last_fix_uncommitted = fix.uncommitted_paths
        if post_fix_head is not None:
            last_fix_landed = post_fix_head != pre_fix_head
            if post_fix_head != pre_fix_head:
                push_backup(
                    workdir, plan_name=plan_name, stage_name=stage_name,
                    label=f"final_audit fix cycle {cycle}",
                )
        last_meta_landed = meta_moved
        if post_fix_head is not None and not last_fix_landed and not last_meta_landed:
            _report_unmoved_head(stage_name, cycle, fix)
        # The next audit reads the code and could pass it; nothing after it
        # builds or tests the branch on this machine.
        if fix.ci_unfinished:
            return False, _unverified_fix_reason(f"final audit fix c{cycle}", fix), dispatches


# --- ship_gate: bounded dev-fix loop for a failing acceptance criterion ----

def _build_ship_fix_prompt(decision: ShipDecision) -> str:
    listed = "\n".join(f"- {o.name}: {o.detail}" for o in decision.failures)
    return "\n".join(
        [
            "The ship gate found the following unmet criteria. Fix them so "
            "the plan's own executable acceptance criteria pass. Do not "
            "address anything not listed here.",
            "",
            listed,
        ]
    )


def _run_ship_fix(
    *, workdir: Path, decision: ShipDecision,
    dev_model: ResolvedModel, rundir: Path, cycle: int, run_role_fn, label: str, round_num: int,
) -> RoleRunResult:
    return run_role_fn(
        workdir=workdir, role="backend", label=label,
        phase="final", name_scope=f"r{round_num}", suffix=("ship_fix",),
        prompt=_build_ship_fix_prompt(decision), model=dev_model, rundir=rundir, cycle=cycle,
        )


def run_ship_cycle(
    *,
    workdir: Path,
    repo_workdir: Path | None = None,
    stage_name: str,
    pr_title: str,
    resolved: dict[str, ResolvedModel],
    rundir: Path,
    budget: FixBudget,
    cycle_verdict: str,
    ship_gate_fn,
    run_role_fn=run_role,
    resolve_models_fn=None,
    plan_name: str | None = None,
    round_num: int = 1,
    entry_fingerprint: _EntryFingerprint | None = None,
) -> tuple[ShipDecision, bool, list[RoleRunResult]]:
    """Runs `ship_gate_fn` and, on a failing acceptance criterion, dispatches
    dev against it and retries -- bounded by the `"ship"` stage of `budget`
    (`MAX_SHIP_CYCLES`). The review axis is already guaranteed to pass by
    the time this runs (`orchestrate.py` only calls the final phase when
    the review/scan cycle itself passed), so a failure here is always the
    acceptance axis.

    Returns `(decision, changed, dispatches)`. `changed` is True iff a ship
    fix was dispatched this call -- `run_final_phase()` uses it exactly like
    `sync_changed`/`audit_changed`: a fix here means the whole round needs
    to re-verify from sync, not just this check. `decision.passed` tells
    the caller whether this returned because it settled or because the
    `"ship"` budget ran out while still failing.

    `round_num`, from the caller's own round counter, labels this call's
    fix dispatches `ship-fix-r{round_num}` -- `_run_dev_fix()`'s own
    docstring covers why an unlabeled `role="backend"` fix collides with
    sync's and `final_audit`'s.

    `ship_gate_fn` itself -- typically the plan's own executable acceptance
    criteria (`acceptance.run_all()`, up to `acceptance_timeout_s` per
    criterion, sequential) -- produces no dispatch log of its own; it is a
    plain blocking subprocess call this loop makes directly, invisible to
    everything BUT `console.report()` below. A round stuck retrying a
    slow-or-hanging criterion many times used to look identical, from the
    outside, to no activity at all.
    """
    log_workdir = repo_workdir if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role_fn, repo_workdir)
    dispatches: list[RoleRunResult] = []
    changed = False
    cycle = 0
    while True:
        # Re-resolved every iteration -- same reasoning as the sync/audit
        # loops above.
        dev_limits = config_file.resolve_limits(
            config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        models = resolve_models_fn() if resolve_models_fn is not None else resolved
        console.report(stage_name, f"ship gate: evaluating acceptance criteria (attempt {cycle + 1})")
        decision = ship_gate_fn(
            workdir, stage_name, cycle_verdict=cycle_verdict, log_workdir=log_workdir,
            plan_name=plan_name,
        )
        if decision.passed or not budget.can_spend("ship", limits=dev_limits):
            return decision, changed, dispatches
        # Checked right before the actual fix dispatch below -- a real
        # failing criterion was just confirmed, so this is the last safe
        # point before spending a cycle on it. See `FinalPhaseStopped`'s
        # own docstring.
        # A `--after-pr`-scoped request (non-empty `targets`) is not for
        # this loop -- only `run_plan()`'s own unit-boundary check knows
        # whether THIS unit is inside that closure, so a scoped request is
        # left untouched here for that check to consume.
        if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
            console.report(
                stage_name,
                f"stop honored -- stopping before ship-gate fix cycle {cycle + 1} (after {cycle} completed)",
            )
            raise FinalPhaseStopped(dispatches)
        budget.spend("ship")
        cycle += 1
        console.report(
            stage_name,
            f"ship gate: {len(decision.failures)} criteria failing, dispatching fix cycle {cycle} "
            + budget.position("ship", dev_limits) + f" -- {decision.reason}",
        )
        pre_fix_head = cycles_log.head_sha(workdir)
        entry_before = entry_fingerprint.read() if entry_fingerprint else None
        ship_fix_result = _run_ship_fix(
            workdir=workdir, decision=decision,
            dev_model=models["dev"], rundir=rundir, cycle=cycle, run_role_fn=run_role_fn,
            label=f"ship-fix-r{round_num}", round_num=round_num,
        )
        # The acceptance re-check below skips criteria that already passed
        # at this head: a fix that made no commit re-runs only the failed
        # ones, and one that committed re-runs them all. The build itself is
        # checked here, the same gate every other dev fix passes through.
        project_cfg, global_cfg = config_file.load_project(log_workdir), config_file.load_global()
        ship_ci = {kind: config_file.resolve_ci_command(kind, project_cfg, global_cfg) for kind in ("fast", "doc", "format")}
        if skip := ci_gate.checks_skip(ci_gate.CiScope.FROM_PR, log_workdir):
            console.report(stage_name, f"ship fix c{cycle}: CI skipped by {skip}")
            ship_ci = dict.fromkeys(ship_ci)
        _gate_fix(
            ship_fix_result, workdir=workdir, pr_title=pr_title, cycle=cycle, pre_fix_head=pre_fix_head,
            base_branch=None,
            ci_fast_command=ship_ci["fast"], ci_doc_command=ship_ci["doc"], ci_format_command=ship_ci["format"],
            ci_timeout=dev_limits["ci_fast_timeout_s"], budget=budget, limits=dev_limits,
            run_role_fn=run_role_fn, label=f"ship-fix-r{round_num}", phase="final",
            name_scope=f"r{round_num}", name_suffix=("ship_fix",), model=models["dev"],
            rundir=rundir, what=f"ship fix c{cycle}",
            on_unfinished=ci_gate.OnUnfinished.RERUN,
        )
        if entry_fingerprint:
            entry_fingerprint.follow(entry_before)
        for dispatch in (ship_fix_result, *ship_fix_result.ci_fix_rounds):
            dispatches.append(dispatch)
            cycles_log.record_dispatch(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                stage="ship", cycle=cycle,
                role=dispatch.role, model=models["dev"],
                result=dispatch.review_result, error_detail=dispatch.error_detail,
                session_id=dispatch.session_id or None,
                returncode=dispatch.returncode, duration_seconds=dispatch.duration_seconds,
                started_at=dispatch.started_at, timed_out=dispatch.timed_out,
                ci_discard_log=dispatch.ci_discard_log, ci_fail_log=dispatch.ci_fail_log,
            )
        changed = True

        # Mirrored, not pushed to the PR branch -- see `push_backup()`.
        # This loop re-checks its own verdict by running the plan's
        # acceptance criteria locally, so it needs no push to see its own
        # fix; the PR branch gets one push right before the merge, where
        # `run_final_stage()` enforces it as a hard gate.
        post_fix_head = cycles_log.head_sha(workdir)
        if post_fix_head is not None and post_fix_head != pre_fix_head:
            push_backup(
                workdir, plan_name=plan_name, stage_name=stage_name,
                label=f"ship gate fix cycle {cycle}",
            )
        # The re-check above this loop may run the failed criteria alone
        # (the rest already passed at this head), and would pass a fix whose
        # build nobody finished checking.
        if ship_fix_result.ci_unfinished:
            unverified = GateOutcome("fix-ci", False, _unverified_fix_reason(f"ship fix c{cycle}", ship_fix_result))
            return ShipDecision(stage_name=stage_name, passed=False, outcomes=[unverified]), changed, dispatches


def _unverified_fix_reason(what: str, fix: RoleRunResult) -> str:
    """Why a final-stage fix the gate never finished checking ends its
    unit. The full check ran before the PR opened, so this fix's own gate
    was the last local check before the merge."""
    return (
        f"{what}: CI {fix.ci_unfinished} -- the fix commit is kept, "
        "and is not merged without a finished check"
    )


# --- final phase: sync -> final_audit -> ship_gate, re-verified as a whole -

def _round_final_audit_findings(audit_dispatches: list[RoleRunResult]) -> list[Finding]:
    """Every MUST_FIX finding `final_audit` itself reported anywhere in ONE
    round, once per key -- not the dev-fix dispatches the SAME round also
    carries. `run_final_audit()` marks its own compliance dispatch (and only
    that one, never the `_run_dev_fix()` fix dispatch it may also append to
    the same list) with `RoleRunResult.is_final_audit = True` -- see that
    field's own docstring for why this no longer matches on `.role ==
    "compliance"` directly. A round can call `final_audit` more than once
    (its own bounded cycle loop keeps dispatching it, and fixing, until it
    PASSes), so this unions every one of those cycles' findings, not just
    the last."""
    by_key: dict[str, Finding] = {}
    for dispatch in audit_dispatches:
        if not dispatch.is_final_audit:
            continue
        for finding in dispatch.review_result.must_fix:
            by_key.setdefault(finding.key(), finding)
    return list(by_key.values())


def _judge_logger(
    *, workdir: Path, log_workdir: Path | None, plan_name: str | None, stage_name: str, cycle: int,
) -> Callable[[RoleRunResult, ResolvedModel], None]:
    """`restated_keys()`'s `log_fn` in the final stage: one `final` row per
    judgment, beside the audit's own rows."""
    def _log(result: RoleRunResult, model: ResolvedModel) -> None:
        cycles_log.record_dispatch(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            stage="final", cycle=cycle, role=result.role, model=model, result=result.review_result,
            error_detail=result.error_detail,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            started_at=result.started_at, timed_out=result.timed_out,
        )
    return _log


def _record_round_restatements(
    earlier: list[Finding],
    round_findings: list[Finding],
    *,
    workdir: Path,
    log_workdir: Path,
    rundir: Path,
    round_num: int,
    plan_name: str | None,
    stage_name: str,
    model: ResolvedModel,
    run_role_fn,
) -> None:
    """Record which of this round's final-audit findings restate an earlier
    round's in other words (§3.275). Recorded only: `run_final_phase()`'s
    round check blocks on verbatim keys, and a judged restatement never
    stops a unit.

    Cycle 0 names the dispatch's files, apart from the round's own cycles.
    Nothing is recorded with no earlier round to compare against.
    """
    if not earlier or not round_findings:
        return

    earlier_keys = {f.key() for f in earlier}
    judged = sum(1 for f in round_findings if f.key() not in earlier_keys)
    restated = restated_keys(
        earlier, round_findings, workdir=workdir, rundir=rundir, cycle=0,
        phase="final", name_scope=f"r{round_num}", stage_name=stage_name,
        model=model, run_role_fn=run_role_fn,
        log_fn=_judge_logger(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name, cycle=0,
        ),
    )
    cycles_log.record_round_recurrence(
        workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
        round_num=round_num, compared=len(earlier), judged=judged, restated=restated,
    )


def run_final_phase(
    *,
    workdir: Path,
    repo_workdir: Path | None = None,
    stage_name: str,
    pr_title: str,
    profile: str,
    resolved: dict[str, ResolvedModel],
    rundir: Path,
    budget: FixBudget,
    recurrence: RecurrenceTracker,
    cycle_verdict: str,
    ship_gate_fn,
    base: str = "origin/main",
    run_role_fn=run_role,
    resolve_models_fn=None,
    plan_name: str | None = None,
    entry_fingerprint: _EntryFingerprint | None = None,
) -> tuple[ShipDecision | None, str, list[RoleRunResult], str]:
    """`sync -> final_audit (until the unit has had its whole-PR passes, then
    only on moved code) -> ship_gate (with its own bounded
    dev-fix loop, `run_ship_cycle()`)`, re-run whole as long as a round
    actually changed something. See the module docstring's "why the tail is
    a round-bounded outer loop" for the reasoning.

    Returns `(ship_decision, status, dispatches, reason)`. `status` is
    `"passed"` (a round changed nothing and its `ship_decision.passed` is
    True), `"needs_review"` (`sync` resolved a SUBSTANTIVE merge conflict --
    see `parse_conflict_kind()` -- so nothing here, and nothing gh-pr/
    gh-review/squash-merge would do next, may proceed until
    `pr_cycle.run_pr_cycle()` re-reviews the result; `run_final_stage()`
    stops immediately on this status, without dispatching `final_audit` or
    `ship_gate` for that round -- `orchestrate.py`'s `_process_unit()` is
    what actually re-invokes review/scan, see `docs/ARCHITECTURE.md`
    §3.14.4), or `"blocked"` (a sync/audit/ship step's own bounded dev-fix
    budget ran out while still failing, a `final_audit` MUST_FIX key
    recurred across round boundaries after an earlier round already marked
    it fixed, or `MAX_FINAL_PHASE_ROUNDS` was reached without settling --
    now a pure backstop against a pathological non-terminating loop, not
    the stall detector: see the round loop's own comment on why round
    COUNT alone used to fail a large PR's long, but genuinely converging,
    tail of distinct residual findings). By the time this runs, review/scan
    already passed, so nothing failing this deep is treated as an ordinary
    review-found defect (`failed`) -- see `cycle_gate.MAX_SHIP_CYCLES`'s own
    docstring. `ship_decision` is None only when the block happened before
    ship_gate ever ran. `"stopped"` is a fourth, orthogonal status: a
    `reasona stop` request (`ledger.stop_requested()`) honored right
    before what would have been the next sync-conflict-fix/final_audit/
    ship-fix dispatch -- nothing is wrong, so it is never conflated with
    `"blocked"`; resumes the ordinary way on a plain re-run, same as any
    other interruption.
    """
    log_workdir = repo_workdir if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role_fn, repo_workdir)
    dispatches: list[RoleRunResult] = []
    # Every MUST_FIX key any round's `final_audit` has EVER reported, kept
    # across round boundaries deliberately -- what actually distinguishes a
    # large PR working through a long tail of genuinely DIFFERENT residual
    # findings (one per round, target-repo: three rounds,
    # three-plus distinct docs/*.md findings, all real and all fixed) from a
    # PR that is not converging at all (the same finding resurfacing after a
    # round already marked it fixed) is not HOW MANY rounds it took, it is
    # whether any of them repeats -- see the round loop's own check below.
    seen_final_audit_keys: set[str] = set()
    # The same findings themselves, for the recurrence judge's record of a
    # restatement across rounds (§3.275).
    seen_final_audit_findings: list[Finding] = []
    passes = _load_final_audit_passes(log_workdir, plan_name, stage_name)
    round_ = 0
    final_phase_rounds = MAX_FINAL_PHASE_ROUNDS
    while round_ < final_phase_rounds:
        round_ += 1
        # Checked at the ROUND boundary, not only inside sync/final_audit/
        # ship_gate below: each of those three only fires when its own step
        # is about to spend a FIX cycle, so a round whose audit is skipped
        # (already clean at this head) and whose ship gate passes first try
        # meets none of them. See `ledger.request_stop()`'s module comment
        # for the mechanism; only meaningful with `plan_name`.
        # A `--after-pr`-scoped request (non-empty `targets`) is not for
        # this loop -- only `run_plan()`'s own unit-boundary check knows
        # whether THIS unit is inside that closure, so a scoped request is
        # left untouched here for that check to consume.
        if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
            console.report(
                stage_name,
                f"stop honored -- stopping before final phase round {round_} "
                f"(after {round_ - 1} completed)",
            )
            return None, "stopped", dispatches, "stop requested -- resume with a plain re-run"
        console.report(stage_name, f"final phase: round {round_} starting (sync)")
        # Re-resolved every round -- `final_phase_rounds` itself is read
        # fresh here too (a `for round_ in range(...)` cannot do that, the
        # range is fixed once at loop entry), so raising the round cap in
        # `reasona.yml` mid-phase takes effect on the very next round.
        final_phase_rounds = config_file.resolve_limit(
            config_file.RUN_PLAN, "final_phase_rounds", project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        # Refreshed once per ROUND (not deeper) -- `run_final_audit()`'s own
        # docstring covers why `final_audit` itself must stay pinned for
        # the length of ONE call to it; `run_sync_cycle()`/`run_final_audit()`/
        # `run_ship_cycle()` each still refresh `dev`/`dev_escalation`
        # further, per cycle, via `resolve_models_fn` passed through below.
        models = resolve_models_fn() if resolve_models_fn is not None else resolved
        sync_status, sync_reason, sync_dispatches, sync_changed, sync_substantive = run_sync_cycle(
            workdir=workdir, repo_workdir=repo_workdir, pr_title=pr_title, resolved=models, rundir=rundir,
            budget=budget, base=base, run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn,
            plan_name=plan_name, label=f"sync-r{round_}", stage_name=stage_name, round_num=round_,
        )
        dispatches.extend(sync_dispatches)
        if sync_status == "stopped":
            return None, "stopped", dispatches, sync_reason
        if sync_status != "ok":
            return None, "blocked", dispatches, sync_reason
        if sync_substantive:
            return None, "needs_review", dispatches, (
                "sync resolved a substantive merge conflict -- review/scan must re-run "
                "before this unit may proceed"
            )

        audit_changed = False
        # Every unit owes `final_audit_passes` whole-PR audits, fix or no fix,
        # each in its own round and so its own fresh session: one pass's
        # follow-up cycles only confirm its findings were fixed, so a pass
        # is one look at the PR, and a fresh look finds what the last one
        # missed (docs/ARCHITECTURE.md §3.273). Past that count an audit runs
        # only on code that moved since the last clean pass.
        required_passes = config_file.resolve_limit(
            config_file.RUN_PLAN, "final_audit_passes", project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        # Skip the dispatch entirely when the unit has had its passes and
        # THIS EXACT code (`head_sha`) already got a clean `final_audit`
        # PASS, in this run or an earlier, since-stopped one of this same
        # unit -- `_load_final_audit_clean_sha()`
        # checkpoints exactly that. This is not the "trust a stale
        # session's memory" shortcut the module docstring's own
        # independence rule forbids -- there is no session involved, and
        # nothing here skips re-auditing code that actually changed; it
        # only skips re-asking the identical question against the
        # identical bytes an earlier, genuinely independent audit already
        # answered. Real incident: a unit stopped mid-final-phase and
        # resumed always restarted `round_` at 0 and re-dispatched round
        # 1's audit from scratch, even when sync above found nothing new
        # and the last recorded audit had already passed clean -- pure
        # cost, no new information, on every single resume.
        current_head = cycles_log.head_sha(workdir)
        already_clean = (
            current_head is not None
            and current_head == _load_final_audit_clean_sha(log_workdir, plan_name, stage_name)
        )
        if already_clean and passes >= required_passes:
            console.report(
                stage_name,
                f"final phase round {round_}: final_audit skipped (already clean at {current_head[:12]})",
            )
        else:
            # A fresh tracker every round, not one shared across the whole
            # phase: a round is only re-entered after the PREVIOUS round's
            # own `run_final_audit()` already returned `passed=True` -- i.e.
            # its findings are gone -- so there is nothing legitimate for a
            # later round's window to inherit. `FixBudget.final_cycles`
            # still doesn't reset per round (a real, shared spend cap), but
            # that is a different axis from "is THIS round's problem
            # improving", which is all `diverging()` judges. Sharing the
            # tracker used to answer that question with a stale count from
            # an already-resolved, unrelated earlier round's last
            # FIX_REQUIRED cycle -- `evaluate()` returns on PASS/
            # PASS_WITH_NOTES before ever calling `convergence.record()`,
            # so a round's own clean finish never overwrote it (target-
            # repo: round 1 fixed and PASSed on finding
            # A, round 2's unrelated finding B then read as "still not
            # converging" after only 2 of its own cycles).
            round_convergence = ConvergenceTracker()
            try:
                passed, audit_reason, audit_dispatches = run_final_audit(
                    workdir=workdir, repo_workdir=repo_workdir, stage_name=stage_name, pr_title=pr_title,
                    profile=profile, resolved=models, rundir=rundir, budget=budget,
                    recurrence=recurrence, convergence=round_convergence, base=base,
                    run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn,
                    plan_name=plan_name, round_num=round_, entry_fingerprint=entry_fingerprint,
                )
            except FinalPhaseStopped as exc:
                dispatches.extend(exc.dispatches)
                return None, "stopped", dispatches, str(exc)
            dispatches.extend(audit_dispatches)
            if not passed:
                return None, "blocked", dispatches, audit_reason
            audit_changed = len(audit_dispatches) > 1  # more than the clean first read means a fix ran
            passes += 1
            _save_final_audit_clean_sha(log_workdir, plan_name, stage_name, cycles_log.head_sha(workdir), passes=passes)

            # This round only reaches here having already PASSed on its own
            # (the branch above returns on `not passed`), so `round_convergence`
            # above -- this round's OWN window -- can never be what stops a
            # large PR's long tail of distinct residual findings, one per
            # round, from reaching a clean finish (target-repo
            # a PR: three rounds, three-plus DIFFERENT docs/*.md findings,
            # each fixed and PASSed within its own round -- `final_phase_rounds`
            # used to fail this at round 3 regardless, purely on round COUNT).
            # What actually distinguishes that shape from genuine
            # non-convergence is not how many rounds ran, it is whether the
            # SAME finding comes back after an earlier round already marked
            # it fixed -- checked by identity (`Finding.key()`, the same
            # notion `observed_recurrence` already trusts everywhere else in
            # this pipeline), not by count.
            round_findings = _round_final_audit_findings(audit_dispatches)
            round_keys = {f.key() for f in round_findings}
            recurring_keys = round_keys & seen_final_audit_keys
            if recurring_keys:
                return None, "blocked", dispatches, (
                    f"final phase: MUST_FIX key(s) {sorted(recurring_keys)} recurred in round "
                    f"{round_} after an earlier round's final_audit already marked them fixed "
                    "-- not converging"
                )
            _record_round_restatements(
                seen_final_audit_findings, round_findings, workdir=workdir, log_workdir=log_workdir,
                rundir=rundir, round_num=round_, plan_name=plan_name, stage_name=stage_name,
                model=models["dev"], run_role_fn=run_role_fn,
            )
            seen_final_audit_keys |= round_keys
            seen_final_audit_findings.extend(round_findings)
            if passes < required_passes:
                console.report(
                    stage_name,
                    f"final phase round {round_}: whole-PR audit {passes}/{required_passes} passed -- "
                    "the next one runs in a fresh session",
                )
                continue

        console.report(stage_name, f"final phase round {round_}: evaluating ship gate")
        try:
            decision, ship_changed, ship_dispatches = run_ship_cycle(
                workdir=workdir, repo_workdir=repo_workdir, stage_name=stage_name, pr_title=pr_title, resolved=models,
                rundir=rundir, budget=budget, cycle_verdict=cycle_verdict, ship_gate_fn=ship_gate_fn,
                run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn,
                plan_name=plan_name, round_num=round_, entry_fingerprint=entry_fingerprint,
            )
        except FinalPhaseStopped as exc:
            dispatches.extend(exc.dispatches)
            return None, "stopped", dispatches, str(exc)
        dispatches.extend(ship_dispatches)
        if not decision.passed:
            return decision, "blocked", dispatches, f"ship gate did not pass: {decision.reason}"

        if not sync_changed and not audit_changed and not ship_changed:
            return decision, "passed", dispatches, decision.reason
        # Something changed this round -- the ship_gate verdict just above
        # covers code the OTHER step in this same round never saw. Loop.

    return None, "blocked", dispatches, f"final phase did not converge after {round_} round(s)"


# --- composition ------------------------------------------------------------

#: Closes a plan-contract reason whose head sha could not be read: no marker,
#: so no PR comment (docs/plans/07-contract-gate.md PR 3).
_NO_HEAD_NOTE = (
    "plan contract: the head sha could not be read -- no PR comment posted "
    "(docs/plans/07-contract-gate.md PR 3)"
)


#: Closes the reason of a run stopped at the open PR because `merge` was not asked for.
_NO_MERGE_NOTE = "; merge not requested (pass merge=True to squash-merge)"


class _PlanBlob(Enum):
    """What `_read_plan_blob()` found at one revision."""

    PRESENT = "present"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


def _read_plan_blob(workdir: Path, rev: str, path: str) -> tuple[_PlanBlob, str]:
    """`(state, text)` for `path` at `rev`: the document text when
    `PRESENT`, `""` when `ABSENT`, the failure when `UNREADABLE`.

    `git ls-tree` tells a path missing at `rev` (exit 0, no output) apart
    from a revision or repository it cannot read (non-zero), which `git
    cat-file -e` reports with the same exit code.
    """
    code, out, err = _run(["git", "ls-tree", "--full-tree", rev, "--", path], workdir, timeout=15)
    if code != 0:
        return _PlanBlob.UNREADABLE, f"git ls-tree {rev} {path} failed: {(err or out).strip()[:200]}"
    if not out.strip():
        return _PlanBlob.ABSENT, ""
    code, text, err = _run(["git", "show", f"{rev}:{path}"], workdir, timeout=30)
    if code != 0:
        return _PlanBlob.UNREADABLE, f"git show {rev}:{path} failed: {(err or text).strip()[:200]}"
    return _PlanBlob.PRESENT, text


#: A unit whose plan document changed in more commits than this is not
#: attributed: it is the unit a human should read in full, and the walk reads
#: the document at two revisions per commit.
PLAN_STEP_LIMIT = 20


class _AttributionSkipped(Exception):
    """The commits behind a plan-contract delta could not be walked. The
    message names the cause, for the console line."""


def _plan_steps(workdir: Path, base_rev: str, head_rev: str, path: str) -> list[plan_contract.PlanStep]:
    """The commits on this unit's own line of history that changed `path`
    between `base_rev` and `head_rev`, oldest first (docs/plans/
    11-plan-self-correction.md PR 3).

    `--first-parent` keeps a `sync_main()` merge commit as a step for the
    plan change it makes itself and drops the commits of main it brings in.
    Each step's predecessor is its own first parent, not the previous step: a
    unit commit made before a sync sits on the older branch point, and the
    merge base's text would reverse everything main changed since.

    Raises `_AttributionSkipped` when the listing fails, when there are more
    than `PLAN_STEP_LIMIT` commits, or when the document is not read as
    present at a step or its predecessor -- absent at an intermediate commit
    (a delete and re-add) or unreadable there."""
    code, out, err = _run(
        ["git", "rev-list", "--reverse", "--first-parent", f"{base_rev}..{head_rev}", "--", path],
        workdir, timeout=30,
    )
    if code != 0:
        raise _AttributionSkipped(f"git rev-list {base_rev}..{head_rev} failed: {(err or out).strip()[:200]}")
    shas = out.split()
    if len(shas) > PLAN_STEP_LIMIT:
        raise _AttributionSkipped(f"{len(shas)} commits changed {path}, more than the limit of {PLAN_STEP_LIMIT}")

    steps = []
    for sha in shas:
        code, subject, err = _run(["git", "log", "-1", "--format=%s", sha], workdir, timeout=15)
        if code != 0:
            raise _AttributionSkipped(f"git log {sha} failed: {(err or subject).strip()[:200]}")
        texts = []
        for rev in (sha, f"{sha}^1"):
            state, text = _read_plan_blob(workdir, rev, path)
            if state is not _PlanBlob.PRESENT:
                raise _AttributionSkipped(f"{path} not read as present at {_side_state(rev, state, text)}")
            texts.append(text)
        steps.append(plan_contract.PlanStep(sha=sha, subject=subject.strip(), text=texts[0], parent_text=texts[1]))
    return steps


def _repo_path(path: str) -> str:
    """`path` as a repo-relative POSIX path, a leading `./` removed
    (`posixpath.normpath`). `Finding.path` is agent-supplied and the plan path
    is the operator's, so neither is compared as written."""
    return posixpath.normpath(path)


def _fix_commits(workdir: Path, fix: dict) -> set[str]:
    """The commits inside a recorded final-audit fix: an ancestor of or equal
    to its `post_fix_head`, and not an ancestor of or equal to its
    `pre_fix_head` -- `git rev-list <pre_fix_head>..<post_fix_head>`. The one
    place that range is defined (docs/plans/11-plan-self-correction.md PR 4).
    It includes the CI-fix rounds the fix's own gate earned: they repair the
    fix's own gate failure and are part of the same fix.

    Raises `_AttributionSkipped` when either head is not a string or the
    listing fails."""
    pre, post = fix.get("pre_fix_head"), fix.get("post_fix_head")
    if not (isinstance(pre, str) and isinstance(post, str) and pre and post):
        raise _AttributionSkipped("a fix record without both heads")
    code, out, err = _run(["git", "rev-list", f"{pre}..{post}", "--"], workdir, timeout=30)
    if code != 0:
        raise _AttributionSkipped(f"git rev-list {pre}..{post} failed: {(err or out).strip()[:200]}")
    return set(out.split())


def _fix_label(fix: dict, plan_path: str) -> plan_contract.FixLabel | None:
    """A recorded fix as a label: its round and cycle, and its MUST_FIX at the
    plan document, filtered here because `run_final_audit()` has no plan path
    and records every one. Both paths are compared as `_repo_path()`. `None`
    for a record that does not read as one."""
    round_num, cycle, findings = fix.get("round"), fix.get("cycle"), fix.get("must_fix")
    if not (isinstance(round_num, int) and isinstance(cycle, int) and isinstance(findings, list)):
        return None
    target = _repo_path(plan_path)
    return plan_contract.FixLabel(round_num, cycle, tuple(
        plan_contract.FixLocation(target, f.get("line"), f.get("declined") is True)
        for f in findings
        if isinstance(f, dict) and isinstance(f.get("path"), str) and _repo_path(f["path"]) == target
    ))


def _plan_blob_sha(workdir: Path, rev: str, path: str) -> str | None:
    """The blob hash of `path` at `rev`, or `None` when absent or
    unreadable -- `git rev-parse` resolves `<rev>:<path>` straight to the
    blob object id, the identity a plan-contract hold record's fast path
    (`plan_contract.accepted_delta_matches()`) compares (docs/plans/
    07-contract-gate.md PR 4)."""
    code, out, _err = _run(["git", "rev-parse", f"{rev}:{path}"], workdir, timeout=15)
    return out.strip() if code == 0 and out.strip() else None


def _side_state(rev: str, state: _PlanBlob, text: str) -> str:
    """One side of an unreadable plan read, for its entry's identity: the
    revision, what reading it found, and the failure when there was one."""
    return f"{rev} {state.value}: {text}" if state is _PlanBlob.UNREADABLE else f"{rev} {state.value}"


def run_final_stage(
    *,
    workdir: str | Path,
    repo_workdir: str | Path | None = None,
    stage_name: str,
    pr_title: str,
    unit_type: str | None,
    unit,
    profile: str,
    resolved: dict[str, ResolvedModel],
    rundir: str | Path,
    cycle_verdict: str,
    budget: FixBudget,
    recurrence: RecurrenceTracker,
    ship_gate_fn,
    base: str = "origin/main",
    merge: bool = False,
    plan_name: str | None = None,
    plan_path: str | None = None,
    plan_change_resolution: plan_contract.PlanChangeResolution | None = None,
    gh_review_max_wait_seconds: int | None = None,
    run_role_fn=run_role,
    resolve_models_fn=None,
) -> TailResult:
    """gh -> pre-ship sync -> gh-pr -> gh-review -> final phase (sync ->
    final_audit -> ship_gate) -> squash-merge.

    With `merge`, the gh-review watch moves behind the final phase's
    pre-merge push: the watch reads only the head that is merged, so GitHub
    CI is waited on once (docs/ARCHITECTURE.md §3.374). `--no-merge` keeps
    the watch before the final phase.

    The stage syncs main TWICE: once here, before gh-pr/gh-review
    even start (sync to main FIRST -- before any CI runs), and once more
    INSIDE the final phase's round loop, positioned deliberately AFTER
    gh-review -- specifically to catch "main moving DURING this PR's
    gh-pr+gh-review CI window", and specifically so `final_audit`/
    `ship_gate` re-verify whatever fix commits `gh_review.run_gh_review()`
    just made; run before gh-pr/gh-review, a gh-review fix commit would
    never be re-verified before squash-merge. See docs/ARCHITECTURE.md
    §3.9/§3.12/§3.13/§3.14.5.

    Named separately from `run_final_phase()` because it is a superset: `gh`
    availability, the pre-ship sync, gh-pr/gh-review, and squash-merge are
    not part of the round-verified sync/audit/ship_gate loop, so they stay
    outside `run_final_phase()` and are composed here instead.

    `cycle_verdict` and `ship_gate_fn` replace the old pre-computed
    `ship_decision` parameter: the verdict can no longer be computed by the
    caller before this runs, since it has to be evaluated on whatever the
    final phase's own sync/audit fixes leave on disk -- see
    `run_final_phase()` and the module docstring.

    `unit` (a `plan_compile.PRUnit`) is what `reasona.gh_pr.run_gh_pr()`
    needs to build the issue/PR content (`unit.section`, `unit.index`) --
    imported lazily inside this function, not at module level, because
    `gh_pr.py` itself imports `final_phase` (to reuse `create_pr()`'s
    idempotency logic) and a top-level import here would be circular.

    `plan_name`, when given, is `orchestrate`'s resume flag passed through:
    `reasona.ledger`'s recorded PR url/issue number for this unit (if
    any) is offered to `gh_pr.run_gh_pr()`/`create_pr()` as a fallback --
    see their own docstrings for why that's a fallback and not a
    replacement for the live `gh` check. A newly created PR/issue is
    recorded back to the same ledger entry so the NEXT call (e.g. a plain
    re-run after a `--no-merge` run already opened the PR) has it
    available too.

    `plan_path`, when given, is the plan document's path relative to the
    repository root (`orchestrate._process_unit()` resolves it against the
    top-level repo, valid identically in this unit's own worktree since
    both are cut from the same tracked tree) -- what `_plan_contract_diff()`
    below reads via `git show <rev>:<path>` to run
    `docs/plans/07-contract-gate.md` PR 3's plan-contract check. `None`
    (every pre-existing caller, and any caller with no real plan file) skips
    that check entirely -- nothing to compare.

    `plan_change_resolution`, when given (`orchestrate.run_plan()`'s own
    per-unit resolution of `--accept-plan-change`/`--reject-plan-change`,
    docs/plans/07-contract-gate.md PR 4), changes how the plan-contract
    check at the merge treats this unit's delta: `ACCEPT` merges it when it
    still matches the ledger's recorded hold (`plan_contract.
    accepted_delta_matches()`) instead of holding on any `blocking` entry;
    `REJECT` needs no special-casing here at all, since `orchestrate.
    run_plan()` already restored the base text before this unit was
    resumed. `None` (every pre-existing caller) is the ordinary PR 3
    behaviour.
    """
    workdir = Path(workdir)
    log_workdir = Path(repo_workdir) if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role_fn, repo_workdir)
    rundir = Path(rundir)
    live_manifest = _live_manifest(workdir, log_workdir, plan_path, unit, stage_name, base)
    entry_fingerprint = _entry_fingerprint(workdir, log_workdir, plan_path, unit, stage_name, base, plan_name)

    def _marked(
        blocking: list[plan_contract.ContractChange], reported: list[plan_contract.ContractChange],
        commits: list[plan_contract.PlanStep | None],
        labels: list[plan_contract.FixLabel | None] | None = None,
    ) -> tuple[list[plan_contract.ContractChange], list[plan_contract.ContractChange]]:
        marked = plan_contract.with_provenance(blocking + reported, commits, labels)
        return marked[: len(blocking)], marked[len(blocking):]

    def _unattributed(
        blocking: list[plan_contract.ContractChange], reported: list[plan_contract.ContractChange],
    ) -> tuple[list[plan_contract.ContractChange], list[plan_contract.ContractChange]]:
        return _marked(blocking, reported, [None] * (len(blocking) + len(reported)))

    def _fix_labels(commits: list[plan_contract.PlanStep | None]) -> list[plan_contract.FixLabel | None]:
        """Per attributed commit, the recorded final-audit fix it lies inside
        (docs/plans/11-plan-self-correction.md PR 4), else `None` -- the
        first recorded fix when two hold it. A record that cannot be read or
        placed is skipped with a console line: the entry renders without the
        label, never with a wrong one. Never fails the gate."""
        shas = {step.sha for step in commits if step is not None}
        by_sha: dict[str, plan_contract.FixLabel] = {}
        for fix in _load_final_audit_fixes(log_workdir, plan_name, stage_name) if shas else []:
            try:
                label = _fix_label(fix, plan_path)
                if label is None:
                    raise _AttributionSkipped("a fix record that does not read as one")
                for sha in shas & _fix_commits(workdir, fix):
                    by_sha.setdefault(sha, label)
            except _AttributionSkipped as exc:
                console.report(stage_name, f"plan contract: fix label skipped -- {exc}")
            except Exception as exc:
                console.report(stage_name, f"plan contract: fix label skipped -- {type(exc).__name__}: {exc}")
        return [None if step is None else by_sha.get(step.sha) for step in commits]

    def _attributed(
        blocking: list[plan_contract.ContractChange], reported: list[plan_contract.ContractChange],
        base_rev: str, head_rev: str,
    ) -> tuple[list[plan_contract.ContractChange], list[plan_contract.ContractChange]]:
        """`_plan_contract_diff()`'s delta with each entry's provenance:
        never fails the gate, never changes a tier."""
        delta = blocking + reported
        if not delta:
            return blocking, reported
        try:
            steps = _plan_steps(workdir, base_rev, head_rev, plan_path)
            commits = plan_contract.attribute_changes(steps, delta, unit_index=unit.index)
        except _AttributionSkipped as exc:
            cause = str(exc)
        except Exception as exc:
            cause = f"{type(exc).__name__}: {exc}"
        else:
            return _marked(blocking, reported, commits, _fix_labels(commits))
        console.report(stage_name, f"plan contract: attribution skipped -- {cause}")
        return _unattributed(blocking, reported)

    def _plan_contract_diff(
        head_sha: str | None,
    ) -> tuple[
        list[plan_contract.ContractChange], list[plan_contract.ContractChange], str | None, str | None,
    ] | None:
        """This unit's plan-contract delta between the merge base and its
        own `HEAD`, both read from git objects in this worktree -- never
        the working tree, so an uncommitted edit neither triggers nor
        escapes the check (`docs/plans/07-contract-gate.md` PR 3's own
        Design note). `None` when there is no
        plan path to check at all. Only a confirmed absence on BOTH sides
        skips the check; a failed read is a blocking change, never a skip.
        `head_sha` is the caller's one verified head read; `None` reads the
        symbolic `HEAD` without verifying again, so the caller's record of
        that head (`None`) never disagrees with what was rendered.
        Returns `(blocking, reported, base_rev, head_rev)` -- the last two
        are the revisions actually compared, so a caller recording or
        checking a hold (`ledger.save_contract_hold()`, `plan_contract.
        accepted_delta_matches()`, docs/plans/07-contract-gate.md PR 4)
        reads the SAME two revisions this check itself used.

        A non-empty delta's entries each carry the commit that made them
        (docs/plans/11-plan-self-correction.md PR 3): the commits of this
        unit's own line of history that changed the plan between the two
        revisions (`_plan_steps()`), each judged against its own first
        parent. Attribution is information only -- no tier, hold or
        identity reads it. When it cannot be made (too many commits, the
        listing failing, the document not read as present at a step, any
        exception) a console line names the cause and every entry is
        unattributed; an empty delta lists no commits at all.

        An attributed commit that lies inside a final-audit fix recorded in
        the unit ledger (`_fix_labels()`, PR 4) also carries that fix's label.
        """
        if not plan_path:
            return None
        head_rev = head_sha or "HEAD"
        code, out, err = _run(["git", "merge-base", "HEAD", base], workdir, timeout=30)
        if code != 0:
            reason = f"git merge-base HEAD {base} failed: {(err or out).strip()[:200]}"
            console.report(stage_name, f"plan contract: {reason} -- holding")
            blocking, reported = _unattributed([plan_contract.unreadable_change(
                reason, f"{base} unreadable: {reason}", f"{head_rev} {_PlanBlob.UNREADABLE.value}",
            )], [])
            return blocking, reported, None, head_rev
        base_rev = out.strip()

        (base_state, base_text), (head_state, head_text) = (
            _read_plan_blob(workdir, base_rev, plan_path), _read_plan_blob(workdir, head_rev, plan_path),
        )
        unreadable = [text for state, text in ((base_state, base_text), (head_state, head_text))
                      if state is _PlanBlob.UNREADABLE]
        if unreadable:
            reason = "; ".join(unreadable)
            console.report(stage_name, f"plan contract: {reason} -- holding")
            blocking, reported = _unattributed([plan_contract.unreadable_change(
                reason, _side_state(base_rev, base_state, base_text), _side_state(head_rev, head_state, head_text),
            )], [])
            return blocking, reported, base_rev, head_rev
        if base_state is _PlanBlob.ABSENT and head_state is _PlanBlob.ABSENT:
            # The ordinary shape of a plan still local to the operator's
            # checkout -- `orchestrate.plan_upstream_warning()` already
            # warns about this and does not block; nothing to compare here.
            console.report(stage_name, f"plan contract: {plan_path} absent at both the merge base and HEAD -- skipping")
            return [], [], base_rev, head_rev
        if _PlanBlob.ABSENT in (base_state, head_state):
            # Present on exactly one side -- the unit added or removed the
            # plan document on its own branch, the largest contract change
            # there is. Not enumerated as its own row in
            # `docs/plans/07-contract-gate.md` PR 3's table because a
            # `diff_contract()` row assumes both sides parse.
            blocking, reported = _unattributed([plan_contract.whole_document_change(
                base_text if base_state is _PlanBlob.PRESENT else None,
                head_text if head_state is _PlanBlob.PRESENT else None,
            )], [])
            return blocking, reported, base_rev, head_rev
        blocking, reported = _attributed(
            *plan_contract.diff_contract(base_text, head_text, unit.index), base_rev, head_rev,
        )
        return blocking, reported, base_rev, head_rev

    def _save_contract_hold(
        blocking: list[plan_contract.ContractChange], reported: list[plan_contract.ContractChange],
        *, base_rev: str | None, head_rev: str | None,
    ) -> None:
        """docs/plans/07-contract-gate.md PR 4: record every hold PR 3
        causes -- both plan blobs (the fast path) and every entry's
        identity, blocking AND reported (the general path, since an
        acceptance covers the whole delta, not only what blocked). A
        no-op with no `plan_name` (this unit's ledger has nowhere to write
        to) or no readable head revision (nothing to name the hold by)."""
        if not plan_name or not head_rev:
            return
        ledger.save_contract_hold(log_workdir, plan_name, stage_name, plan_contract.build_hold_record(
            base_sha=base_rev or "", base_blob=_plan_blob_sha(workdir, base_rev, plan_path) if base_rev else None,
            head_sha=head_rev, head_blob=_plan_blob_sha(workdir, head_rev, plan_path),
            blocking=blocking, reported=reported,
        ))

    def _listing_location() -> str | None:
        return ledger.contract_listing_location(plan_name, stage_name) if plan_name else None

    def _save_contract_listing(
        body: plan_contract.ListingBody, blocking: list[plan_contract.ContractChange],
        reported: list[plan_contract.ContractChange], *, head_sha: str | None,
        withdrawn: list[dict] | None = None, recorded: list[dict] | None = None,
    ) -> None:
        """docs/plans/11-plan-self-correction.md PR 1: keep the complete
        lists of a body `plan_contract.compose_body()` may have shortened.
        Information only -- never `_save_contract_hold()`. A body carrying
        no entries writes nothing, so it cannot replace a listing that does
        (a still-held re-run over a withdrawal hold has none of its own).
        `head_sha` is the verified revision the body was composed at, or
        `None`: not `_plan_contract_diff()`'s read ref, which falls back to
        the symbolic `HEAD` and stops naming that revision once `HEAD`
        moves."""
        if not plan_name or not (blocking or reported or withdrawn or recorded):
            return
        ledger.save_contract_listing(log_workdir, plan_name, stage_name, plan_contract.build_listing_record(
            head_sha=head_sha, body=body, blocking=blocking, reported=reported,
            withdrawn=withdrawn, recorded=recorded,
        ))

    def _blocked(reason: str, **kw) -> TailResult:
        result = TailResult(stage_name=stage_name, status=BLOCKED, reason=reason, **kw)
        cycles_log.record_ship(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            passed=False, gates={"final_stage": False}, reason=reason,
        )
        return result

    def _stopped(reason: str, **kw) -> TailResult:
        result = TailResult(stage_name=stage_name, status=STOPPED, reason=reason, **kw)
        cycles_log.record_ship(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            passed=False, gates={"final_stage": False}, reason=reason,
        )
        return result

    def _needs_review(
        reason: str, dispatches: list[RoleRunResult],
        decision: ShipDecision | None = None, pr_url: str | None = None,
    ) -> TailResult:
        # A SUBSTANTIVE conflict resolution -- from either sync point below
        # -- means gh-pr/gh-review/squash-merge must not run (or must not be
        # trusted, if they already ran) against code review/scan never saw.
        # Distinct from `_blocked()`: this is not a stall, it is a signal
        # for the CALLER (`orchestrate.py`'s `_process_unit()`) to re-run
        # `pr_cycle.run_pr_cycle()` and retry this WHOLE stage from the top
        # -- which naturally redoes gh-pr (idempotent, reuses the existing
        # PR) and gh-review too: review+scan re-run on the resolved diff
        # first, then commit -> push -> gh-review -> retry the merge.
        result = TailResult(
            stage_name=stage_name, status=NEEDS_REVIEW, reason=reason,
            role_results=dispatches, ship_decision=decision, pr_url=pr_url,
        )
        cycles_log.record_ship(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            passed=False, gates={"final_stage": False}, reason=reason,
        )
        return result

    def _watch_failed(review: gh_review_mod.GhReviewResult, dispatches: list[RoleRunResult], **kw) -> TailResult:
        # The watch's own sync can resolve a conflict substantively or honor
        # a stop (`gh_review.Failure`); anything else blocks.
        if review.failure is gh_review_mod.Failure.NEEDS_REVIEW:
            return _needs_review(review.reason, dispatches, kw.get("ship_decision"), pr_url=kw.get("pr_url"))
        if review.failure is gh_review_mod.Failure.STOPPED:
            return _stopped(review.reason, role_results=dispatches, **kw)
        return _blocked(review.reason, role_results=dispatches, **kw)

    unavailable = gh_available(workdir)
    if unavailable:
        return _blocked(unavailable)

    # --- Pre-ship sync: "sync to main FIRST -- before any CI runs" -------
    console.report(stage_name, "pre-ship sync: fetching and merging base")
    pre_status, pre_reason, dispatches, pre_changed, pre_substantive = run_sync_cycle(
        workdir=workdir, repo_workdir=repo_workdir, pr_title=pr_title, resolved=resolved, rundir=rundir,
        budget=budget, base=base, run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn,
        label="sync-preship", stage_name=stage_name, ci_scope=ci_gate.CiScope.BEFORE_PR,
    )
    if pre_status != "ok":
        return _blocked(pre_reason, role_results=dispatches)
    if pre_substantive:
        return _needs_review(
            "pre-ship sync resolved a substantive merge conflict -- review/scan must re-run "
            "before this unit may proceed",
            dispatches,
        )

    # Imported lazily -- gh_pr.py imports this module (to reuse create_pr()'s
    # idempotency logic), so a module-level import here would be circular.
    from reasona import gh_pr

    gh_pr_result = gh_pr.run_gh_pr(
        workdir=workdir, repo_workdir=repo_workdir, stage_name=stage_name, unit=unit, plan_name=plan_name, base=base,
        resolved=resolved, rundir=rundir, run_role_fn=run_role_fn,
        # The SAME budget `run_gh_review()` below spends from, so the pre-PR
        # full-CI gate's own fix rounds are bounded by the unit's `ship_cycles`
        # rather than being unbudgeted (issue #21). Passing it is what turns
        # that gate's fix loop on at all -- `budget=None` keeps the old
        # block-on-first-failure behaviour for every other caller.
        budget=budget,
    )
    if not gh_pr_result.passed:
        return _blocked(gh_pr_result.reason, pr_url=gh_pr_result.pr_url, role_results=dispatches)
    url = gh_pr_result.pr_url

    # The head a passing GitHub CI watch last read. A merging unit does not
    # watch the PR's first push here: its final phase usually commits (an
    # audit fix, a sync merge), and that push re-runs GitHub CI anyway. The
    # watch runs once, after the pre-merge push gate below, on the head that
    # is merged. `--no-merge` never pushes the final phase's commits, so it
    # still watches the first push here.
    watched_head: str | None = None
    if not merge:
        review_result = gh_review_mod.run_gh_review(
            workdir=workdir, repo_workdir=log_workdir, pr_url=url, pr_num=gh_pr_result.pr_num, pr_title=pr_title,
            resolved=resolved, rundir=rundir, budget=budget, max_wait_seconds=gh_review_max_wait_seconds,
            base=base, resolve_models_fn=resolve_models_fn,
            stage_name=stage_name, plan_name=plan_name, declared_files=list(unit.files), live_manifest=live_manifest,
            # Seeded from what `origin` ACTUALLY holds, never from local HEAD --
            # `initial_head_sha`'s own contract is "the sha the caller knows it
            # just pushed". `create_pr()` pushes local HEAD on its reuse path
            # too, so the two agree after `run_gh_pr()`; a seed read from local
            # HEAD where they did not would pin the settle window to a commit
            # GitHub can never report on, and the watch would spend its whole
            # `max_wait_seconds` before blocking on a PR whose checks were green
            # (target-repo `54-1-recovered-review-fixes-plan` pr-1/pr-2,
            # 2026-09-07). `None` (ls-remote failed) restores the start-blind
            # behavior rather than guessing.
            initial_head_sha=remote_head(workdir)[0],
            )
        dispatches = dispatches + review_result.dispatches
        if not review_result.passed:
            return _watch_failed(review_result, dispatches, pr_url=url)

    # --- Final phase: sync (catches main moving DURING the gh-pr+gh-review
    # CI window) -> final_audit -> ship_gate, round-bounded --
    # then the squash-merge attempt itself, all sharing ONE outer bound
    # (`MAX_FINAL_PHASE_ROUNDS`). Squash-merge failure classification:
    # a not-up-to-date / merge-conflict race (main moved again in the tiny
    # window since the final phase's own sync last checked) is the SAME
    # class `run_final_phase()`'s sync already handles, so it re-enters
    # the WHOLE final phase at round+1 -- sync merges the new tip, audit/
    # ship_gate re-verify whatever that changed, then this merge retries --
    # rather than a one-off bare retry here. Any OTHER merge failure
    # (auth/permission, PR state) still blocks immediately, same as ever.
    decision: ShipDecision | None = None
    audit: RoleRunResult | None = None
    msg: SquashMessage | None = None
    outer_round = 0
    outer_rounds_cap = MAX_FINAL_PHASE_ROUNDS
    while outer_round < outer_rounds_cap:
        outer_round += 1
        # Re-resolved every round, same reasoning as `run_final_phase()`'s
        # own loop.
        outer_rounds_cap = config_file.resolve_limit(
            config_file.RUN_PLAN, "final_phase_rounds", project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        # Runs HERE -- after gh-pr/gh-review, not before -- so it
        # re-verifies whatever fix commits gh-review just made: a fix moves
        # the head off the last clean pass, and that earns a fresh audit.
        decision, status, phase_dispatches, reason = run_final_phase(
            workdir=workdir, repo_workdir=repo_workdir, stage_name=stage_name, pr_title=pr_title, profile=profile,
            resolved=resolved, rundir=rundir, budget=budget, recurrence=recurrence,
            cycle_verdict=cycle_verdict, ship_gate_fn=ship_gate_fn, base=base,
            run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn, plan_name=plan_name,
            entry_fingerprint=entry_fingerprint,
        )
        dispatches = dispatches + phase_dispatches
        audit = next((d for d in phase_dispatches if d.is_final_audit), audit)
        if status == "needs_review":
            return _needs_review(reason, dispatches, decision, pr_url=url)
        if status == "stopped":
            return _stopped(reason, pr_url=url, final_audit=audit, role_results=dispatches, ship_decision=decision)
        if status != "passed":
            return _blocked(reason, pr_url=url, final_audit=audit, role_results=dispatches, ship_decision=decision)

        # `gh_pr_result.title` is the SAME title the PR itself carries --
        # LLM-generated (`generate_pr_summary()`'s own `TITLE:` line) when
        # available, else `build_pr_title()`'s deterministic fallback,
        # already in `type: subject` form. `build_squash_message()`'s own
        # `title` param is actually just the SUBJECT half (`squash.build()`
        # re-prepends a type prefix itself) -- split it back apart here so
        # the squash-merge commit that lands on the default branch carries
        # the exact same type+subject the PR does, not the plan's own
        # possibly-stale `unit_type`/`pr_title` pair. A `plain` title
        # (`pr.title`) is the subject whole -- a colon in it is its own.
        title_style = gh_pr_result.title_style
        squash_type, squash_subject = unit_type, pr_title
        if title_style is config_file.TitleStyle.PLAIN:
            squash_subject = gh_pr_result.title or pr_title
        elif gh_pr_result.title and ":" in gh_pr_result.title:
            _t, _, _s = gh_pr_result.title.partition(":")
            if _s.strip():
                squash_type, squash_subject = _t.strip(), _s.strip()
        # `gh_pr_result.body_lines` is the model-written section describing
        # the change (`pr_template.Fill.CHANGES`) the PR body carries. Without it `build_squash_message()`'s
        # `body_lines` stays empty, `squash.build()` returns an empty body,
        # and the squash commit lands with its title alone.
        # The fallback must be bounded the same way the primary path is:
        # raw `pr_title` (UnitPlan.title) can be > _TITLE_WIDTH_LIMIT, so
        # ship it through `gh_pr.build_pr_title()` which truncates at a
        # word boundary before it ever reaches `squash.build()`.
        _fallback_title = gh_pr.build_pr_title(unit_type, pr_title, title_style)
        _ft, _, _fs = _fallback_title.partition(":")
        _fallback: tuple[str | None, str] = (
            (unit_type, _fallback_title) if title_style is config_file.TitleStyle.PLAIN
            else (_ft.strip(), _fs.strip()) if _fs.strip() else (unit_type, pr_title)
        )
        msg, msg_reason = build_squash_message(
            unit_type=squash_type, title=squash_subject, body_lines=gh_pr_result.body_lines,
            fallback=_fallback, plan_name=plan_name, style=title_style,
        )
        if msg is None:
            return _blocked(msg_reason, pr_url=url, final_audit=audit,
                            role_results=dispatches, ship_decision=decision)

        if not merge:
            # docs/plans/07-contract-gate.md PR 3's check still runs here -- the push gate below is a
            # precondition for the PR COMMENT, not for the check itself,
            # which reads git objects already committed in this worktree.
            # No comment is posted (the head is still local-only -- a
            # comment would name a sha the PR does not carry) and nothing
            # is held, since the run is already stopping at the open PR
            # that `no_merge` rests on; an operator inspecting before
            # merging by hand is exactly who both lists are for.
            # Read once: the listing names the same verified head the check read.
            no_merge_sha = cycles_log.head_sha(workdir)
            no_merge_blocking, no_merge_reported, _no_merge_base_rev, _no_merge_head_rev = (
                _plan_contract_diff(no_merge_sha) or ([], [], None, None)
            )
            reason = f"{gh_pr_result.reason}{_NO_MERGE_NOTE}"
            if no_merge_blocking or no_merge_reported:
                # Only the `gh` reason is clipped: the note that says why the
                # run stopped and how to merge is authored, so it stays whole.
                reason = plan_contract.compose_body(
                    [
                        f"{plan_contract.bounded_text(gh_pr_result.reason)}{_NO_MERGE_NOTE}",
                        plan_contract.Reason(unit.index, no_merge_blocking, no_merge_reported),
                    ],
                    listing_location=_listing_location(),
                )
                _save_contract_listing(
                    plan_contract.ListingBody.NO_MERGE, no_merge_blocking, no_merge_reported,
                    head_sha=no_merge_sha,
                )
            return TailResult(
                stage_name=stage_name, status=PR_OPEN,
                reason=reason,
                pr_url=url, squash_message=msg, final_audit=audit, role_results=dispatches,
                ship_decision=decision,
            )

        # Re-checked here, not only inside the final phase: gh-pr/gh-review's
        # own round trips take more time for base to move in.
        fresh, gate_reason = is_up_to_date(workdir, base=base)
        if not fresh:
            if outer_round < outer_rounds_cap:
                continue  # re-enter the final phase round loop at round+1
            return _blocked(gate_reason, pr_url=url, squash_message=msg,
                            final_audit=audit, role_results=dispatches, ship_decision=decision)

        # The final phase's ONE push to the PR branch, and the only place
        # that enforces "everything local is on the remote before the
        # merge". `squash_merge()` is `gh pr merge`, which squashes what
        # `origin` holds -- a local-only commit is not merged, it is
        # silently dropped (target-repo PR #1444: a fix
        # `final_audit` itself verified never reached main). Every earlier
        # step in this phase only MIRRORS (`push_backup()`), so this is
        # where those commits become the PR's own.
        #
        # Enforced by comparing against `origin`'s real sha rather than by
        # trusting each fix site to have pushed: a future path that commits
        # without mirroring still gets caught here, which is the point of
        # having one gate instead of N remembered obligations.
        origin_sha, branch_or_reason = remote_head(workdir)
        local_sha = cycles_log.head_sha(workdir)
        if origin_sha is None:
            return _blocked(
                f"pre-merge push gate: {branch_or_reason}", pr_url=url, squash_message=msg,
                final_audit=audit, role_results=dispatches, ship_decision=decision,
            )
        if local_sha is not None and local_sha != origin_sha:
            code, _, err = _run(["git", "push", "origin", "HEAD"], workdir, timeout=180, retries=2)
            if code != 0:
                return _blocked(
                    f"pre-merge push failed -- refusing to merge a stale remote: {_shell.brief(err, 200)}",
                    pr_url=url, squash_message=msg, final_audit=audit,
                    role_results=dispatches, ship_decision=decision,
                )
            origin_sha = local_sha
            console.report(stage_name, "pre-merge push: final-phase commits sent to the PR branch")

        # The PR head no passing watch has read yet: the PR's first push
        # (a merging unit skipped that watch above), or the push just made,
        # which is a `pull_request` synchronize event that re-runs GitHub CI
        # and wakes the review bots (`bugbot`/`compliance`). One bounded
        # watch reads it; without that re-run a pushed state could reach the
        # merge with its bot findings unread.
        #
        # A fix that watch makes is pushed by `run_gh_review()` itself and
        # is code `final_audit`/`ship_gate` have never seen, so the round
        # re-enters rather than merging it unverified -- bounded by
        # `outer_rounds_cap` like every other re-entry here.
        if origin_sha != watched_head:
            post_push_review = gh_review_mod.run_gh_review(
                workdir=workdir, repo_workdir=log_workdir, pr_url=url, pr_num=gh_pr_result.pr_num,
                pr_title=pr_title, resolved=resolved, rundir=rundir, budget=budget,
                max_wait_seconds=gh_review_max_wait_seconds, base=base,
                resolve_models_fn=resolve_models_fn, stage_name=stage_name, plan_name=plan_name,
                initial_head_sha=origin_sha, declared_files=list(unit.files), live_manifest=live_manifest,
            )
            dispatches = dispatches + post_push_review.dispatches
            if not post_push_review.passed:
                return _watch_failed(post_push_review, dispatches, pr_url=url, squash_message=msg,
                                final_audit=audit, ship_decision=decision)
            # What `origin` holds now: the watch pushes its own fixes, and
            # it ends only once it has read their checks.
            watched_head = remote_head(workdir)[0]
            if cycles_log.head_sha(workdir) != local_sha:
                # gh-review committed a fix final_audit/ship_gate have not seen.
                if outer_round < outer_rounds_cap:
                    continue  # re-verify it, then merge
                return _blocked(
                    "gh-review committed a fix on the last final-phase round -- not merging code "
                    "final_audit and ship_gate have not seen",
                    pr_url=url, squash_message=msg, final_audit=audit,
                    role_results=dispatches, ship_decision=decision,
                )

        # docs/plans/07-contract-gate.md PR 3: hold the merge when this unit rewrote the plan document's
        # own contract. Runs HERE -- after the push gate and the post-push
        # gh-review watch above, before the stop/readiness checks below --
        # deliberately: every earlier step in this phase only MIRRORS its
        # commits with `push_backup()`, so a final-audit or gh-review fix
        # that edited the plan is local-only until the push gate above sent
        # it to the PR. Held any earlier, the PR on GitHub would not yet
        # carry the change the hold's comment asks a human to read, and
        # merging that PR -- the accept path -- would drop exactly the
        # edit it was meant to accept. See docs/ARCHITECTURE.md.
        # `local_sha` is the head the push gate above verified against
        # `origin` (and, after a push, the one the post-push watch left in
        # place) -- the check reads it, and the comment's marker names it.
        contract_blocking, contract_reported, contract_base_rev, contract_head_rev = (
            _plan_contract_diff(local_sha) or ([], [], None, None)
        )
        contract_summary_parts: list[str | plan_contract.Reason | plan_contract.Recorded] = []
        if plan_change_resolution is plan_contract.PlanChangeResolution.ACCEPT and plan_path:
            # docs/plans/07-contract-gate.md PR 4: `--accept-plan-change`
            # merges only when the fresh delta still matches what the
            # operator read (the ledger's own hold record) -- the blob fast
            # path, or identity-set equality spanning both tiers -- instead
            # of holding on any `blocking` entry the way the ordinary path
            # below does. Judged on EVERY accepted merge, an empty fresh
            # delta included: a unit that reverted the whole accepted
            # change (or whose delta another unit's merge absorbed) left a
            # strict subset of the record, and the ship gate already ran
            # criteria compiled from text `HEAD` no longer holds.
            # `orchestrate.run_plan()` already restricted this run to the
            # accepted unit(s) alone, so nothing else merges under a
            # contract the operator just replaced.
            base_blob_now = _plan_blob_sha(workdir, contract_base_rev, plan_path) if contract_base_rev else None
            head_blob_now = _plan_blob_sha(workdir, contract_head_rev, plan_path) if contract_head_rev else None
            record = ledger.read_contract_hold(log_workdir, plan_name, stage_name) if plan_name else None
            matches = record is not None and plan_contract.accepted_delta_matches(
                record, base_blob=base_blob_now, head_blob=head_blob_now,
                blocking=contract_blocking, reported=contract_reported,
            )
            if matches:
                accepted_note = f"plan contract: the operator accepted this change via --accept-plan-change {unit.index}"
                console.report(stage_name, accepted_note)
                # Its own marker, so a re-run at the same head posts
                # no second acceptance comment and the hold comment's
                # marker for that head never suppresses this one.
                marker = f"<!-- reasona:plan-contract-accepted:{local_sha} -->" if local_sha is not None else ""
                accepted_parts: list[str | plan_contract.Reason | plan_contract.Recorded] = [accepted_note]
                if contract_blocking or contract_reported:
                    accepted_parts.insert(0, plan_contract.Reason(
                        unit.index, contract_blocking, contract_reported, ways_out=plan_contract.WaysOut.OMIT,
                    ))
                    _save_contract_listing(
                        plan_contract.ListingBody.ACCEPTANCE, contract_blocking, contract_reported,
                        head_sha=local_sha,
                    )
                accepted_body = plan_contract.compose_body(
                    accepted_parts, listing_location=_listing_location(), marker=marker,
                )
                if local_sha is not None:
                    owner_repo = gh_review_mod.owner_repo_from_pr_url(url)
                    if owner_repo is not None:
                        gh_review_mod.post_comment(
                            workdir, owner_repo=owner_repo, pr_num=gh_pr_result.pr_num,
                            body=plan_contract.with_marker(marker, accepted_body), marker=marker,
                        )
                else:
                    console.report(
                        stage_name, "plan contract: the head sha could not be read -- no acceptance comment posted",
                    )
                contract_summary_parts = accepted_parts
                contract_blocking, contract_reported = [], []
            else:
                # The accepted delta changed since it was read -- held
                # again with the fresh list, same shape as an ordinary
                # hold below, but the comment/reason also names the stale
                # acceptance and every recorded entry the fresh delta no
                # longer carries. The record is REPLACED by the fresh
                # delta, an empty one included: what a later acceptance
                # binds to is the delta this hold asks a human to read.
                fresh_ids = {c.identity for c in contract_blocking + contract_reported}
                withdrawn = [
                    e for e in (record or {}).get("entries", [])
                    if plan_contract.entry_identity(e) not in fresh_ids
                ]
                stale_parts: list[str | plan_contract.Reason | plan_contract.Recorded] = []
                if contract_blocking or contract_reported:
                    stale_parts.append(plan_contract.Reason(unit.index, contract_blocking, contract_reported))
                else:
                    stale_parts.append(
                        f"PR {unit.index}: HEAD no longer carries the plan-contract change accepted via "
                        f"--accept-plan-change {unit.index} (the fresh delta is empty)."
                    )
                stale_parts += [
                    plan_contract.Recorded(
                        "withdrawn since the acceptance:", withdrawn, plan_contract.RecordedKind.WITHDRAWN,
                    ),
                    (
                        f"PR {unit.index} was accepted via --accept-plan-change {unit.index} earlier, but "
                        "the plan contract changed again since that acceptance was read -- holding on the "
                        f"fresh delta instead. Re-run with --accept-plan-change {unit.index} to accept this "
                        f"new delta, or --reject-plan-change {unit.index} to restore the base text."
                    ),
                ]
                _save_contract_hold(
                    contract_blocking, contract_reported, base_rev=contract_base_rev, head_rev=contract_head_rev,
                )
                _save_contract_listing(
                    plan_contract.ListingBody.STALE_ACCEPTANCE, contract_blocking, contract_reported,
                    head_sha=local_sha, withdrawn=withdrawn,
                )
                if local_sha is None:
                    # No verified head, no marker -- the same PR 3 rule the
                    # ordinary path below keeps.
                    return _blocked(
                        plan_contract.compose_body(
                            [*stale_parts, _NO_HEAD_NOTE], listing_location=_listing_location(),
                        ),
                        pr_url=url, squash_message=msg, final_audit=audit,
                        role_results=dispatches, ship_decision=decision,
                    )
                # Its own marker, keyed by the base AND the head: the
                # original hold already carries `plan-contract:<head>`, and
                # an acceptance gone stale over a moved base alone keeps
                # that head -- a shared marker would suppress this comment.
                marker = f"<!-- reasona:plan-contract-stale-acceptance:{contract_base_rev}:{local_sha} -->"
                comment_body = plan_contract.compose_body(
                    stale_parts, listing_location=_listing_location(), marker=marker,
                )
                owner_repo = gh_review_mod.owner_repo_from_pr_url(url)
                if owner_repo is not None:
                    gh_review_mod.post_comment(
                        workdir, owner_repo=owner_repo, pr_num=gh_pr_result.pr_num,
                        body=plan_contract.with_marker(marker, comment_body), marker=marker,
                    )
                return _blocked(
                    comment_body, pr_url=url, squash_message=msg, final_audit=audit,
                    role_results=dispatches, ship_decision=decision,
                )
        elif (
            plan_path and plan_name and local_sha is not None and not contract_blocking
            and (held := ledger.read_contract_hold(log_workdir, plan_name, stage_name)) is not None
            and held.get("head_sha") == local_sha
        ):
            # docs/plans/07-contract-gate.md PR 4: a plain re-run of a unit
            # still held is held again. The recorded hold names THIS head,
            # so nothing has changed since it was placed -- even when that
            # hold's own delta is empty (an acceptance gone stale by
            # withdrawal) and the check above therefore finds nothing to
            # block on. No acceptance is read back from the ledger; a
            # later commit (a by-hand restore) moves the head and is
            # judged afresh.
            recorded = held.get("entries", [])
            reason = plan_contract.compose_body(
                [
                    (
                        f"PR {unit.index} is still held at {local_sha}: the plan-contract hold recorded for "
                        "this head was never resolved, and a plain re-run reads no acceptance back from the "
                        "ledger."
                    ),
                    plan_contract.Recorded("recorded:", recorded, plan_contract.RecordedKind.RECORDED),
                    plan_contract.ways_out_text(),
                ],
                listing_location=_listing_location(),
            )
            _save_contract_listing(
                plan_contract.ListingBody.STILL_HELD, [], [], head_sha=local_sha, recorded=recorded,
            )
            return _blocked(
                reason, pr_url=url, squash_message=msg, final_audit=audit,
                role_results=dispatches, ship_decision=decision,
            )
        elif contract_blocking or contract_reported:
            # Marked with the head sha, so a re-run at the same head finds
            # its own marker and posts no second comment.
            marker = f"<!-- reasona:plan-contract:{local_sha} -->" if local_sha is not None else ""
            held_without_head = local_sha is None and bool(contract_blocking)
            comment_body = plan_contract.compose_body(
                [
                    plan_contract.Reason(unit.index, contract_blocking, contract_reported),
                    *([_NO_HEAD_NOTE] if held_without_head else []),
                ],
                listing_location=_listing_location(), marker=marker,
            )
            _save_contract_listing(
                plan_contract.ListingBody.HOLD if contract_blocking else plan_contract.ListingBody.REPORTED,
                contract_blocking, contract_reported, head_sha=local_sha,
            )
            if held_without_head:
                # No verified head, no marker -- and an unmarked comment
                # would be posted again on every re-run at this head. With
                # only `reported` changes the merge proceeds regardless
                # (docs/plans/07-contract-gate.md PR 3), so this only holds
                # when there is something to hold.
                _save_contract_hold(
                    contract_blocking, contract_reported, base_rev=contract_base_rev, head_rev=contract_head_rev,
                )
                return _blocked(
                    comment_body, pr_url=url, squash_message=msg, final_audit=audit,
                    role_results=dispatches, ship_decision=decision,
                )
            if local_sha is not None:
                owner_repo = gh_review_mod.owner_repo_from_pr_url(url)
                if owner_repo is not None:
                    gh_review_mod.post_comment(
                        workdir, owner_repo=owner_repo, pr_num=gh_pr_result.pr_num,
                        body=plan_contract.with_marker(marker, comment_body), marker=marker,
                    )
                if contract_blocking:
                    # docs/plans/07-contract-gate.md PR 4: every hold PR 3
                    # causes is recorded, blocking AND reported (the
                    # `reported` entries never hold on their own, but an
                    # acceptance later has to cover the whole delta).
                    _save_contract_hold(
                        contract_blocking, contract_reported, base_rev=contract_base_rev, head_rev=local_sha,
                    )
            else:
                # Only a `reported` delta reaches here with no verified head
                # -- the merge proceeds regardless, but with no sha there is
                # no marker, so no comment is posted at all; say so, or an
                # operator reading the run summary would assume one exists.
                console.report(
                    stage_name,
                    "plan contract: the head sha could not be read -- no PR comment posted for the "
                    "reported-only delta",
                )
            if contract_blocking:
                return _blocked(
                    comment_body, pr_url=url, squash_message=msg, final_audit=audit,
                    role_results=dispatches, ship_decision=decision,
                )
            # Listed, not counted: the run summary prints `tail.reason`
            # under the unit's own line (`orchestrate.PlanRunResult.render()`).
            contract_summary_parts = [plan_contract.Reason(unit.index, [], contract_reported)]

        # The LAST stop point in a unit, and the only one that guards an
        # irreversible step. Every other check in this file sits on a
        # failure path -- a unit clean at every gate runs from its final
        # scan cycle straight into `gh pr merge`. Measured on plan 06: a
        # stop requested at 23:16 was honored at 00:00, two units later,
        # because both were clean throughout. Placed BEFORE the readiness
        # wait below so a unit about to stop never pays
        # `merge_readiness_wait_s` first. Stopping here leaves an open,
        # green PR -- the state `orchestrate.run_plan()` resumes cheapest
        # from, since its `known_pr_url` branch skips review/scan outright.
        # A `--after-pr`-scoped request (non-empty `targets`) is not for
        # this loop -- only `run_plan()`'s own unit-boundary check knows
        # whether THIS unit is inside that closure, so a scoped request is
        # left untouched here for that check to consume.
        if plan_name and ledger.halts_in_flight(ledger.stop_requested(log_workdir, plan_name)):
            console.report(stage_name, "stop honored -- stopping before the squash merge")
            return _stopped(
                "stop requested -- resume with a plain re-run",
                pr_url=url, final_audit=audit, role_results=dispatches, ship_decision=decision,
            )

        # Ask GitHub whether it will actually merge, immediately before
        # `gh pr merge` is called -- on EVERY path, not only after a push:
        # a required check can be pending on a head this run did not push
        # (an earlier round's push, a fix `run_gh_review()` itself just
        # committed above). See `await_merge_readiness()`'s own docstring
        # for why `BLOCKED` is waited on rather than treated as a failure.
        readiness_wait_s = config_file.resolve_limit(
            config_file.RUN_PLAN, "merge_readiness_wait_s",
            project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        readiness_state, readiness_exhausted = await_merge_readiness(
            workdir, gh_pr_result.pr_num, max_wait_seconds=readiness_wait_s,
        )
        if readiness_exhausted:
            # The wait narrows a race; it must never become a second gate
            # that can block a mergeable PR -- `is_merge_race_failure()`
            # already handles the refusal if this wait guessed wrong.
            # Naming the state the wait ended on tells the two pending
            # cases apart in the log: a required check that never reported
            # (`BLOCKED`) reads nothing like GitHub never settling the
            # merge at all (`UNKNOWN`).
            console.report(
                stage_name,
                f"merge readiness wait: still {readiness_state} after {readiness_wait_s}s "
                "-- attempting the merge anyway",
            )

        # BEFORE the merge: `orchestrate.py` removes a merged unit's
        # worktree immediately after this returns, and the branch's own
        # diff cannot be computed once it is gone.
        changed_files = capture_changed_files(workdir, base=base)
        declared_files = live_manifest() if live_manifest else []
        _report_undeclared_files(stage_name, unit, changed_files, declared_files)

        # A merge queue waits on GitHub CI for the merge group -- the same
        # wait `gh_review_max_wait_s` bounds for the PR's own CI.
        queue_wait_s = gh_review_max_wait_seconds if gh_review_max_wait_seconds is not None else (
            config_file.resolve_limit(
                config_file.RUN_PLAN, "gh_review_max_wait_s",
                project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
            )
        )
        merged, merge_reason = squash_merge(
            workdir, msg, pr_num=gh_pr_result.pr_num, queue_wait_seconds=queue_wait_s,
            match_head_commit=local_sha,
        )
        if not merged:
            if is_head_mismatch_failure(merge_reason):
                if outer_round < outer_rounds_cap:
                    synced, sync_reason = sync_head_to_remote(workdir)
                    if not synced:
                        return _blocked(
                            f"{merge_reason} -- and could not reverify against the new head: {sync_reason}",
                            pr_url=url, squash_message=msg,
                            final_audit=audit, role_results=dispatches, ship_decision=decision,
                        )
                    # The new remote head came from somewhere other than this
                    # round's own push gate above (that gate already ran this
                    # round and reported no mismatch) -- `run_gh_review()` at
                    # the top of this function saw only the OLD head, and
                    # `continue` below re-enters at `run_final_phase()`,
                    # which never calls it again. Reviewing here closes that
                    # gap the same way the post-push watch above closes it
                    # for a push this round made itself: the new head does
                    # not reach `run_final_phase()`/`squash_merge()` again
                    # with its CI/bot findings unread.
                    resync_review = gh_review_mod.run_gh_review(
                        workdir=workdir, repo_workdir=log_workdir, pr_url=url, pr_num=gh_pr_result.pr_num,
                        pr_title=pr_title, resolved=resolved, rundir=rundir, budget=budget,
                        max_wait_seconds=gh_review_max_wait_seconds, base=base,
                        resolve_models_fn=resolve_models_fn, stage_name=stage_name, plan_name=plan_name,
                        initial_head_sha=cycles_log.head_sha(workdir), declared_files=list(unit.files), live_manifest=live_manifest,
                    )
                    dispatches = dispatches + resync_review.dispatches
                    if not resync_review.passed:
                        return _watch_failed(resync_review, dispatches, pr_url=url, squash_message=msg,
                                        final_audit=audit, ship_decision=decision)
                    continue  # fast-forwarded to the new remote head, reviewed -- reverify from the top
                return _blocked(merge_reason, pr_url=url, squash_message=msg,
                                final_audit=audit, role_results=dispatches, ship_decision=decision)
            if is_merge_race_failure(merge_reason):
                stuck = unmergeable_reason(
                    workdir, pr_url=url, pr_num=gh_pr_result.pr_num, base=base, refusal=merge_reason,
                )
                if stuck is not None:
                    merge_reason = stuck
                elif outer_round < outer_rounds_cap:
                    continue  # re-enter the final phase round loop at round+1
            return _blocked(merge_reason, pr_url=url, squash_message=msg,
                            final_audit=audit, role_results=dispatches, ship_decision=decision)

        if contract_summary_parts:
            # The merge's own line is a fixed part of the reason returned,
            # so the whole `TailResult.reason` -- not only what follows it --
            # is within `BODY_LIMIT`; a merge reason past `FIXED_TEXT_LIMIT`
            # is clipped, not left to break that bound.
            merge_reason = plan_contract.compose_body(
                [plan_contract.bounded_text(merge_reason), *contract_summary_parts],
                listing_location=_listing_location(),
            )
        # docs/plans/07-contract-gate.md PR 4: "a later hold replaces the
        # record; a merge clears it" -- every write happens at hold time
        # (`_save_contract_hold()` above); this is the one place that
        # clears it, once the merge this delta was judged against has
        # actually happened.
        if plan_name:
            ledger.clear_contract_hold(log_workdir, plan_name, stage_name)
        cycles_log.record_ship(
            workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
            passed=True, gates={"final_stage": True}, reason=merge_reason,
        )
        return TailResult(
            stage_name=stage_name, status=MERGED, reason=merge_reason, pr_url=url,
            squash_message=msg, final_audit=audit, role_results=dispatches,
            ship_decision=decision, changed_files=changed_files, declared_files=declared_files,
            # Read here, while the worktree still exists and the PR number
            # is still in hand -- `orchestrate.py` removes the worktree as
            # soon as this returns, the same constraint `changed_files`
            # above is captured under.
            merge_sha=merge_commit_sha(workdir, gh_pr_result.pr_num),
        )
    # Unreachable: every iteration above either `continue`s (only when
    # `outer_round < outer_rounds_cap`, guaranteeing a next
    # iteration) or `return`s -- so the LAST iteration always returns,
    # carrying the specific `is_up_to_date`/`squash_merge` failure reason
    # rather than a generic "did not converge" message.
