"""The dev<->review(s) convergence loop -- port of plan-ralf's SKILL.md
"The loop" + "Convergence & escalation policy" + "State & recovery".

Every role dispatch goes through the module-level `dispatch_role()`
function so tests can `monkeypatch.setattr(orchestrate, "dispatch_role",
fake)` and exercise the pure state-machine logic without any real agent
CLI installed or running -- the same pattern reasona's own
`pr_cycle.py`/`final_phase.py` tests use against injected `run_role_fn`s.

Escalation policy (SKILL.md table), and where each is detected here:

| Mode                          | Detected by                                          |
|--------------------------------|------------------------------------------------------|
| Repeated finding (recurrence)  | `finding_key.recur` -- `_tag_recurrence()`            |
| Reviewer conflict              | the DEV itself -- `DevResult.conflict`/`.escalated`   |
| Final<->reviewer oscillation   | `finding_key.recur` too -- it does not filter by      |
|                                 | `phase`, so a key that FAILed in review and then in   |
|                                 | final scans the same way as same-phase recurrence.    |
|                                 | Requires review_all() and final_review() to log with  |
|                                 | the SAME key derivation (both include `ref` -- see    |
|                                 | the "A-1" note on `final_review()`).                  |
| Code-detail treadmill          | `finding_key.codedepth` -- `_collapse_codedepth()`.    |
|                                 | Requires code-scope-demoted findings to still be       |
|                                 | LOGGED (see the "A-2" note on `review_all()`) -- a     |
|                                 | demoted finding is invisible to convergence, not to    |
|                                 | the treadmill detector.                                |

Escalation drop (SKILL.md policy A) reads the UNION of two sources -- the
plan file's own `## Open decisions (human)` `[sig: ...]` tags (the durable
truth per SKILL.md "State & recovery": "the plan file itself... its
`## Open decisions (human)` section also carries the escalated keys") AND
`state.escalated_keys` (this run's own record, populated from the dev's
self-reported `ESCALATED:` field). Reading the plan file directly means a
lost/corrupt `state.json` does not resurrect an already-escalated finding,
and a dev that writes the Open-decisions entry but forgets the `ESCALATED:`
field (a real, observed failure mode) does not either -- see
`_plan_escalated_keys()`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from reasona import _shell, config_file, console, cycles_log, final_phase, ledger, open_decisions, plan_doc, plan_history, run_artifacts, session_store, worktree
from reasona.agent import dispatch as agent_dispatch
from reasona.agent import warmup
from reasona.agent import worktree_guard
from reasona.agent.providers.base import SessionExistence
from reasona.pr_cycle import _provider_or_none
# Aliased: `reasona.plan.roles` has its own, unrelated `ReviewResult` (a
# plan-review verdict shape, imported bare below) -- `cycles_log.record_
# dispatch()` needs `finding_adapter`'s own, the shape it was actually built
# around. The two are never interchangeable.
from reasona.finding_adapter import ReviewResult as _DispatchReviewResult, RoleStatus as _DispatchRoleStatus
from reasona.plan import check_plan, finding_key, format_gate, model_config, parse_plan, prompt_profile, roles, state as state_mod
from reasona.plan.model_config import ResolvedModel
from reasona.plan.roles import DevResult, Finding, ReviewResult

# Every cap and timeout this module runs under is a `refine_plan:` key
# resolved through `_limit()`, never a constant here: the per-role dispatch
# budget (`dev_dispatch_timeout_s` for `dev`, `review_dispatch_timeout_s`
# for `plan_reviewer` -- plan-ralf's own `reference/dispatch.md` raised the
# first 1800s -> 3600s on `rationale.md`'s measurement of dev peaking at
# 1423s), the FORMAT_GATE fix cap (`format_fixes`), the INCONCLUSIVE
# retry budget (`inconclusive_attempts`) and `run()`'s own loop cap
# (`cycles`). Their defaults live once, in `config_file.REFINE_PLAN_DEFAULTS`.

#: `ensure_run_worktree()`'s own `base` for `refine-plan`'s run worktree --
#: the same `origin/main` every dev-half unit worktree uses, so a plan is
#: authored and reviewed against the tree its own PRs will be cut from.
#:
#: This was `HEAD` (the operator's local checkout, commits and all). Two
#: reasons were given and only one of them held. Authoring against
#: unpushed local commits is real -- but those commits are not in the base
#: `run-plan` gives the units either, so the plan was reviewed against a
#: tree its own execution would never see. The other, "this repo may have
#: no `origin` remote at all", does not survive contact: `run-plan` and
#: `ship-plan` both fetch `origin` unconditionally (a `base` with no `/`
#: still resolves the remote to `origin`) and call `gh`, so a plan
#: authored in an origin-less repo can never be shipped or run from it.
#:
#: An origin-less repo still works: `setup()` catches the `worktree add`
#: failure and runs in place, exactly as it did before.
RUN_WORKTREE_BASE = "origin/main"

#: `session_store`'s `half` for every session this module resolves
#: (`docs/plans/01-2-session-reuse.md` PR 6) -- keeps the plan half's
#: session state under its own `.reasona/log/plan/...` root, never under
#: the dev half's `.reasona/log/dev/...` one the store defaults to.
SESSION_HALF = "plan"

#: The plan half has no PR-unit sublevel (`paths_for()`'s own docstring:
#: "it stops one level shallower") -- there is no per-unit worktree to key
#: a session under, only the run. An empty `stage_name` collapses
#: `session_store`'s own path shape to land `sessions/` directly under
#: this run's `paths.workdir`-relative root instead of under a spurious
#: extra unit segment; see `session_store._unit_dir()`'s own docstring.
SESSION_STAGE = ""

#: `cycles_log.record_dispatch()`'s own `stage_name` for every refine-plan
#: dispatch -- mirrors `ship_plan.STAGE_NAME` (`"ship-plan"`): refine-plan has
#: no per-PR-unit sublevel either (see `SESSION_STAGE`'s own docstring
#: above), so there is no `"pr-1"`-shaped identity to key dispatches under,
#: only this run as a whole.
CYCLES_LOG_STAGE_NAME = "refine-plan"

#: `session_store`'s own key for the dev role's session -- one conversation
#: per run, resumed by both `consolidate()` and every `dev_fix()` cycle
#: after it (PR 6: "warm the dev ... role's session once per run ... resume
#: ... on every later cycle").
DEV_SESSION_ROLE = "dev"

#: `session_store`'s own key prefix for a reviewer's session -- indexed by
#: the reviewer's position in the resolved `reviewers` list, 1-based to
#: match `session_store`'s own tests and PR 3's key convention.
REVIEW_SESSION_ROLE = "review"

#: Session roles whose retry after an answer with no readable result starts
#: a new conversation rather than resuming (`dispatch_role()`).
_NEW_SESSION_RETRY_ROLES = frozenset({REVIEW_SESSION_ROLE})

#: Where a `dispatch_role()` warmup's log lands, keyed by `session_role` --
#: `(kind, scope)`. `phase` is NOT here: unlike `kind`/`scope`, it varies by
#: WHICH dispatch a role's session serves (`DEV_SESSION_ROLE` backs both a
#: `main`-phase and a `final`-phase fix), so `dispatch_role()`'s own caller
#: names it -- this map would only ever be wrong for one of the two if it
#: tried to fix a single phase per role. `refine-plan`'s `final` phase has no
#: round coordinate of its own (docs/plans/03-run-log-naming.md's own note:
#: "one audit per pass, and one fix after it -- so its pass number IS its
#: cycle"), so its warmup carries no `scope` either.
_WARMUP_NAMING: dict[str, tuple[str, str | None]] = {
    DEV_SESSION_ROLE: ("dev", None),
    REVIEW_SESSION_ROLE: ("review", None),
    agent_dispatch.FINAL_AUDIT_ROLE: ("review", None),
}


#: The `refine_plan:` keys `agent.exhaustion.retry()` reads, handed to every
#: dispatch and warmup.
_EXHAUSTED_KEYS = ("exhausted_retries", "exhausted_retry_wait_s")


def _limit(paths: "RunPaths", name: str) -> int:
    """One `refine_plan:` key, resolved fresh against the TARGET repo this run
    reconciles against (`paths.workdir`, the same root every other config
    read anchors to) -- never reasona's own install location, and never
    cached. Every caller reads it at the judgment it bounds, so editing
    `reasona.yml` mid-run changes the very next decision.

    `refine-plan` reads its OWN section, not `run-plan`'s: the two share key
    names (`inconclusive_attempts`, both dispatch timeouts) for rules that
    are genuinely different -- see `config_file.REFINE_PLAN_DEFAULTS`."""
    return config_file.resolve_limit(
        config_file.REFINE_PLAN, name,
        project_cfg=config_file.load_project(paths.workdir), global_cfg=config_file.load_global(),
    )


def _dispatch_attempts(paths: "RunPaths") -> int:
    """How many times ONE dispatch (or one guard-checked step) may be tried
    in total -- `refine_plan.inconclusive_attempts`, worker.md:129's
    three-attempt rule. Resolved at each loop's ENTRY, not per attempt: a
    budget the loop is already spending cannot shrink out from under the
    attempt in flight."""
    return _limit(paths, "inconclusive_attempts")


def _cycle_cap(paths: "RunPaths", pinned: int | None) -> int:
    """`run()`'s convergence-loop cap: `--max-cycles` when the operator
    pinned one, otherwise `refine_plan.cycles` as it reads right now.
    See `run()`'s own docstring for why the flag can only be the pin."""
    if pinned is not None:
        return pinned
    return _limit(paths, "cycles")


class AbortRun(Exception):
    """A hard blocker (SKILL.md "Errors" table) -- caught in `run()`."""


class AtCapacity(AbortRun):
    """The hard blocker of a role whose provider still had no capacity for
    the model when its retries ran out (`exhaustion.at_capacity()`).

    An `AbortRun` to every caller but `review_all()`, which goes on without
    such a reviewer when another one answered -- `pr_cycle._dispatch_batch()`'s
    rule for a review cycle, docs/ARCHITECTURE.md §3.301.
    """


@dataclass
class RunPaths:
    plan_file: Path  # the ACTIVE draft for this run -- redirected into `worktree` by `setup()` once a run worktree exists (`nongit-fallback`, decided (i): unchanged, still `operator_plan_file`, when the target is not a git repo)
    operator_plan_file: Path  # the operator's OWN checkout copy -- never mutated; `plan-delivery`'s copy-back target on CONVERGED only
    repo_root: Path
    workdir: Path  # the target repo `--workdir` pointed at -- config_file/prompt_profile resolution root
    plan_name: str
    rundir: Path
    logdir: Path
    draft_orig: Path
    cycles_path: Path
    state_path: Path
    nb_closed_path: Path  # `_load_nb_closed_log()`/`_save_nb_closed_log()`'s own backing file -- `RunResult.non_blocking_closed`'s persisted record, same lifetime as `state.unaddressed_non_blocking`
    run_meta_path: Path  # `_write_run_meta()`'s target -- this process's own pid/started_at, never part of resumable `state.json`
    is_git_repo: bool
    worktree: Path  # `dispatch_role()`'s own default cwd -- `repo_root` until `setup()` replaces it with the run worktree (git targets only)
    profile: str = prompt_profile.DEFAULT_PROFILE  # the prompt profile every role of this run is dispatched under -- `run()` resolves it once


@dataclass
class RunResult:
    outcome: str  # "CONVERGED" | "INCOMPLETE" | "ABORT" | "BLOCKED" | "STOPPED"
    cycles: int
    reason: str = ""
    final_verdict: str | None = None
    remaining_blocking: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # one entry per cycle whose dev RESULT reported a non-"none"
    # `NON_BLOCKING_CLOSED:` -- report.py's own answer to "was any of
    # `state.unaddressed_non_blocking` actually addressed". Populated from
    # `paths.nb_closed_path` (`_load_nb_closed_log()`), a small runtime
    # artifact under `paths.rundir` alongside `cycles.jsonl`/`draft.orig.md`
    # -- never a `state.State` field, since that dataclass lives in a file
    # this PR's own manifest does not list as touched. It still needs the
    # SAME lifetime as `state.unaddressed_non_blocking` (the list it
    # annotates): an INCOMPLETE run resumed by a LATER `run()` call must
    # still report what an EARLIER invocation's cycles closed, not just
    # whatever this call's own local dev-fix cycles added -- so every
    # `_record_non_blocking_closed()` call persists it immediately, the
    # same way `state_mod.save(st, paths.state_path)` does for `state.State`.
    non_blocking_closed: list[str] = field(default_factory=list)
    paths: RunPaths | None = None
    # the flags this run actually used -- report.py's re-run command echoes
    # them so INCOMPLETE/ABORT is actionable without the operator having to
    # remember what they originally typed.
    dev_flag: str | None = None
    review_flags: list[str] | None = None
    final_audit_flag: str | None = None
    profile_flag: str | None = None
    # `None` when the operator gave no `--max-cycles` -- the run tracked
    # `refine_plan.cycles` live instead, and `report.py` must not echo
    # a flag that would PIN the next run to whatever this one happened to
    # end on.
    max_cycles: int | None = None
    # set whenever the run worktree is KEPT (INCOMPLETE/ABORT) rather than
    # removed after a copy-back (CONVERGED) -- report.py's own answer to
    # "where is the partially revised document" for an operator to resume.
    worktree_path: Path | None = None
    # CONVERGED only: the delivered plan's decisions against the ones the
    # operator authorized (`plan_history.audit()`); `None` without a history.
    decision_audit: plan_history.Audit | None = None

    @property
    def passed(self) -> bool:
        return self.outcome == "CONVERGED"


def paths_for(plan_file: str | Path, workdir: str | Path) -> RunPaths:
    """`<workdir>/.reasona/log/plan/<plan_name>/` -- not `.tmp/plan-ralf/
    <plan_name>/` (renamed from that), and not the flatter `.reasona/plan/
    <plan_name>/` this once was either. `.reasona/log/` is reasona's
    own name (that project's `docs/ARCHITECTURE.md` §3.18) for the single
    boundary everything anchored to the top-level repo -- never copied
    into a git worktree -- lives under; a repo that runs both reasona
    and reasona-plan against the same `--workdir` (e.g.
    `target-repo`, once both tools' runtime config started
    sharing `.reasona/`) needs the two tools' runtime state to
    never collide even though they share that same root -- the tool-name
    segment under it is the disambiguator: reasona keeps its own under
    `.reasona/log/dev/<plan>/<pr>/` (that project's own `reasona/
    ledger.py`), this project's own state has no PR-unit sublevel to begin
    with (the whole plan document is one dev<->review unit, not decomposed
    per PR the way reasona's execution is), so it stops one level
    shallower.
    """
    plan_file = Path(plan_file).resolve()
    workdir = Path(workdir).resolve()
    repo_root = worktree.git_toplevel(plan_file.parent) or plan_file.parent
    is_git_repo = worktree.git_toplevel(repo_root) == repo_root
    plan_name = plan_file.stem
    base = workdir / ".reasona" / "log"
    rundir = base / "plan" / plan_name
    logdir = rundir / "logs"
    return RunPaths(
        plan_file=plan_file, operator_plan_file=plan_file, repo_root=repo_root, workdir=workdir, plan_name=plan_name,
        rundir=rundir, logdir=logdir, draft_orig=rundir / "draft.orig.md",
        cycles_path=rundir / "cycles.jsonl", state_path=rundir / "state.json",
        nb_closed_path=rundir / "non-blocking-closed.json",
        run_meta_path=rundir / "run_meta.json",
        is_git_repo=is_git_repo, worktree=repo_root,
    )


def _write_run_meta(paths: RunPaths, max_cycles: int) -> None:
    """This process's own pid/started_at/paths -- read back by
    `dashboard_state.collect_refine_plan_state()` for the dashboard's "Run
    info" panel. Deliberately NOT part of `state.py`'s `State`: that is
    resumable run progress, while a pid/start-time is this ONE process
    invocation's own identity and must be overwritten every time `run()`
    starts, resumed or not -- a stale pid from an earlier (possibly now-
    dead) process would otherwise linger and mislead an operator watching
    the dashboard. Best-effort: a write failure here (e.g. an unwritable
    rundir) must never abort the run over a convenience file.
    """
    meta = {
        "pid": os.getpid(),
        "started_at": time.time(),
        "plan_name": paths.plan_name,
        "operator_plan_file": str(paths.operator_plan_file),
        "plan_file": str(paths.plan_file),
        "repo_root": str(paths.repo_root),
        "worktree": str(paths.worktree),
        "max_cycles": max_cycles,
    }
    try:
        paths.rundir.mkdir(parents=True, exist_ok=True)
        tmp = paths.run_meta_path.with_suffix(paths.run_meta_path.suffix + ".tmp")
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        tmp.replace(paths.run_meta_path)
    except OSError:
        pass


#: Under `rundir`: one directory per `--restart`, named for when it ran,
#: holding the record that restart set aside.
RESTARTED_DIR = "restarted"


def clear_run(paths: RunPaths) -> list[str]:
    """`--restart`: set `state.json`/`cycles.jsonl`/`draft.orig.md`/
    `non-blocking-closed.json` aside under `RESTARTED_DIR` -- a restart is
    also how a finished run is checked again, and deleting them lost the
    only record of the run it replaced (the 57-dev report). Never the plan
    file itself, which is the durable artifact. Drops, per
    `docs/plans/01-2-session-reuse.md` PR 6, this run's session ids too, so
    a restart does not resume conversations that remember a plan revision
    the restart exists to discard. Also drops any run worktree left over
    from a prior invocation of this same plan -- `setup()` creates a fresh
    one right after this returns, and a stale one would otherwise carry a
    partial revision the restart exists to discard, the same way a stale
    `state.json` would. `remove_run_worktree()` is a no-op when nothing was
    ever created (a non-git target, or a plan never run before), so this is
    safe to call unconditionally.

    Returns a warning (this module's usual `list[str]` channel, same as
    `setup()`) when the worktree is still there afterwards -- `worktree.
    remove_run_worktree()` never raises on a failed removal (`_shell.run()`'s
    own contract: exit code is never checked), so a locked/busy worktree
    would otherwise be silently REUSED by the very next `setup()` call
    (`existed` reads true), defeating what `--restart` was asked to do."""
    records = [p for p in (paths.state_path, paths.cycles_path, paths.draft_orig, paths.nb_closed_path) if p.exists()]
    if records:
        kept = paths.rundir / RESTARTED_DIR / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        kept.mkdir(parents=True, exist_ok=True)
        for record in records:
            shutil.move(str(record), kept / record.name)
    session_store.clear(paths.workdir, paths.plan_name, [SESSION_STAGE], half=SESSION_HALF)
    worktree.remove_run_worktree(paths.workdir, paths.plan_name, segment=worktree.RunSegment.REFINE)
    leftover = worktree.run_worktree_path(paths.workdir, paths.plan_name, segment=worktree.RunSegment.REFINE)
    if leftover.is_dir():
        return [f"--restart could not remove the existing run worktree at {leftover} -- this run will reuse it instead of starting fresh"]
    return []


def _spec(model: ResolvedModel) -> str:
    """The resolved `agent:model:effort` triple, for every abort/blocker
    message below to name -- PR 6's own diagnostics requirement, so an
    operator reading a hard-blocker or INCONCLUSIVE reason never has to
    cross-reference which model a role actually ran with."""
    return f"{model.adapter}:{model.model}:{model.effort}"


@dataclass(frozen=True)
class _PlanHashState:
    """`_guard_capture()`'s content-hash snapshot of the plan document
    alone, used whenever a `git status`-based comparison cannot be trusted
    to see a violation:

    - a non-git target (`nongit-fallback`, decided (i)) --
      `reasona.agent.worktree_guard.capture()`/`enforce()` are git-only
      (`_git()` swallows a failed command into `None`, so `before`/`after`
      both come back as the same `WorktreeState(head=None, porcelain="")`
      on EVERY call and `enforce()` can never see a violation);
    - `setup()`'s own creation-failure fallback, where `paths.worktree`
      aliases the operator's own checkout (`_has_run_worktree()` is
      `False`, not `paths.is_git_repo` alone, which stays `True` through
      it) and there is no disposable worktree left to `reset --hard`;
    - a git run worktree that is ALREADY dirty at capture time -- i.e. the
      dev's latest edit is sitting UNCOMMITTED (`_commit_worktree()` is
      best-effort AND SILENT: a failing pre-commit hook, `commit.
      gpgsign=true` with nothing to sign with, a missing `user.email`/
      `user.name`). `git status --porcelain` reports a modified TRACKED
      file with the same one-line status ("M plan.md") no matter how much
      further its content changes, so a reviewer's stray edit on top of
      the dev's uncommitted one would leave `before.porcelain ==
      after.porcelain` and `worktree_guard.enforce()` would report no
      violation at all -- let alone attempt to revert it. Falling back to
      a content hash catches that edit regardless, and restoring from
      `snapshot` on a mismatch never touches git (`reset --hard` would
      wind the file back to its last COMMIT, destroying the dev's
      uncommitted revision along with the reviewer's stray edit).
    """
    digest: str | None
    snapshot: bytes | None
    #: `_guard_enforce()`'s violation `detail` differs by why this state
    #: was used -- named here so `_guard_enforce()` need not re-derive it.
    reason: str


def _guard_capture(paths: RunPaths) -> worktree_guard.WorktreeState | _PlanHashState:
    """Snapshot this step's read-only surface before dispatching -- the run
    worktree's `HEAD`/`git status` on a git target whose worktree is clean
    at capture time (`worktree_guard.capture()`, unmodified: everything the
    dev wrote so far is safely committed, so `git reset --hard` cannot lose
    anything), or the plan document's own content hash otherwise (see
    `_PlanHashState`'s docstring for the three cases that route here).
    Never the operator's OWN checkout: `paths.worktree` is `setup()`'s
    disposable run worktree, and `paths.plan_file` is already the run's
    redirected copy of it, not `operator_plan_file` -- UNLESS no run
    worktree was ever created, in which case both alias the operator's own
    checkout and only the plan-hash path is ever safe to revert.
    """
    if _has_run_worktree(paths):
        state = worktree_guard.capture(paths.worktree)
        if not state.porcelain:
            return state
        return _plan_hash_state(
            paths, reason="the run worktree was already dirty before this step (likely an uncommitted dev edit)"
        )
    return _plan_hash_state(paths, reason="outside a git repo")


def _plan_hash_state(paths: RunPaths, *, reason: str) -> _PlanHashState:
    try:
        content = paths.plan_file.read_bytes()
    except OSError:
        content = None
    digest = hashlib.sha256(content).hexdigest() if content is not None else None
    return _PlanHashState(digest=digest, snapshot=content, reason=reason)


def _guard_enforce(paths: RunPaths, before: worktree_guard.WorktreeState | _PlanHashState) -> worktree_guard.GuardResult:
    """Re-capture and compare against `before`, reverting a violation the
    same way `worktree_guard.enforce()` does on its own git path -- a
    mismatched hash on the `_PlanHashState` path is restored from the
    snapshot `_guard_capture()` captured at dispatch time (decided (i):
    "restore it from a copy captured at dispatch time on a mismatch"), and
    nothing else is ever touched -- there is no `git reset --hard`/`clean
    -fd` on that path at all, so it can never revert anything beyond the
    plan document itself, unlike the clean-git path.
    """
    if isinstance(before, worktree_guard.WorktreeState):
        return worktree_guard.enforce(workdir=paths.worktree, before=before)

    try:
        content = paths.plan_file.read_bytes()
    except OSError:
        content = None
    digest = hashlib.sha256(content).hexdigest() if content is not None else None
    if digest == before.digest:
        return worktree_guard.GuardResult(violated=False)
    detail = f"read-only role modified the plan document ({before.reason}: {paths.plan_file})"
    if before.snapshot is not None:
        paths.plan_file.write_bytes(before.snapshot)
    else:
        detail += " -- no restore possible, the document was unreadable at capture time"
    return worktree_guard.GuardResult(violated=True, detail=detail)


def _parsed_ok(role: str, text: str) -> bool:
    """Whether `text` holds a role's readable RESULT block -- the ONLY two
    roles `dispatch_role()` is ever called with are `"dev"`
    (`roles.parse_dev_result`) and `"plan_reviewer"`
    (`roles.parse_review_result`); anything else falls back to the review
    shape since that is the only other one this package has.

    This is `dispatch_role()`'s own retry-continuation test -- an attempt
    that produced an answer is not the same as an attempt that produced a
    PARSEABLE one (a present-but-garbled VERDICT line is still no answer),
    so an answer's existence alone must never end the retry loop early.
    """
    if role == "dev":
        return roles.parse_dev_result(text).parsed
    return roles.parse_review_result(text).parsed


def dispatch_role(
    *, role: str, label: str, prompt: str, model: ResolvedModel, group: run_artifacts.DispatchGroup,
    paths: RunPaths, cycle: int, phase: str,
    cwd: Path | None = None, session_role: str = "", session_index: int = 1,
    stage_name: str = CYCLES_LOG_STAGE_NAME,
) -> str:
    """Real dispatch via `reasona.agent.dispatch`, then read the role's
    report from its final answer (`_final_answer()`), the channel run-plan's
    roles use too (docs/ARCHITECTURE.md §3.66, §3.386).

    `cwd` overrides the dispatch's working directory (a per-reviewer git
    worktree under concurrent `review_all()` dispatch -- see
    `_make_reviewer_worktree()`); defaults to `paths.worktree` for every
    other (non-concurrent) role -- the run's own worktree once `setup()`
    has created one, or `paths.repo_root` itself on a non-git target
    (`nongit-fallback`, decided (i)).

    `phase` is this dispatch's own -- the caller's, never derived here (the
    same rule `agent_dispatch.resolve_session()`'s own docstring states: "the
    caller names its own phase; this function never derives one"). It names
    this call's warmup log (with `_WARMUP_NAMING[session_role]`'s `kind`/
    `scope`) and, when `session_role` is given, the session-store key too --
    the SAME value both times, so the two can never name two different
    phases for one dispatch. Required unconditionally, not only when
    `session_role` is given: `DEV_SESSION_ROLE` backs both a `main`-phase
    fix and a `final`-phase one (`dev_fix(from_final_review=True)`), so a
    default here would silently misfile one of the two the moment a caller
    forgot to override it -- the exact defect this parameter exists to rule
    out (docs/ARCHITECTURE.md §3.96).

    `session_role`/`session_index` (`docs/plans/01-2-session-reuse.md`
    PR 6) resolve this dispatch's session through `agent_dispatch.
    resolve_session()` before the retry loop below -- warming once per
    `(phase, session_role, session_index)` for the life of this run (PR 3's
    store; docs/plans/03-run-log-naming.md PR 5 adds `phase`), under
    `SESSION_HALF`/`SESSION_STAGE`, and reusing the stored id on every later
    call, including across a driver restart. The warmup dispatch itself
    runs in THIS call's own `dispatch_cwd` (a reviewer's own worktree under
    concurrent review), while the session's on-disk record stays anchored
    under `paths.workdir`, the run's persistent root. Empty `session_role`
    (the default) skips session resolution entirely --
    no store read, no warmup, no session id in the dispatch's argv --
    matching every dispatch before this parameter existed; the low-level
    retry tests below exercise exactly that path. `role == agent_dispatch.
    FINAL_AUDIT_ROLE` and a session-unsupported provider (`ocr`) both
    resolve to no session either, via `resolve_session()`'s own exemptions,
    even when `session_role` is given.

    A warmup failure raises `AbortRun` naming the role, the reviewer index,
    and the resolved `agent:model:effort` spec, before any of the retry
    attempts below are spent -- matching PR 5's disposition for the dev
    half. It is never retried itself (`docs/plans/01-2-session-reuse.md`
    PR 2: "a warmup that cannot produce an id is a setup failure").

    `new_session`, once `True` (only ever for `claude`'s first dispatch of
    a role in this run), is downgraded to `False` inside the retry loop the
    moment an attempt leaves POSITIVE evidence its conversation was actually
    established -- see the loop's own comment for why a log merely existing
    is not that evidence. `resolve_session()` only decides `new_session`
    ONCE per `dispatch_role()` call; a `claude` retry after an
    unparseable-but-real attempt 1 must `--resume` the conversation
    attempt 1 already created, never `--session-id` it again -- and a retry
    after an attempt that never got far enough to create one must still be
    allowed to create it.

    `resolve_session()` withholds the store entry for a locally minted id
    (`claude`/`muse`) until something confirms the id was actually used --
    see that function's own docstring. This call is the one that confirms
    it, via `agent_dispatch.confirm_session()`, the moment a retry attempt
    returns a readable answer (`_parsed_ok()`). It is gated on
    `created_locally`, a copy of `resolution.new_session` taken ONCE before
    the retry loop and never written to again -- never on `new_session`
    itself, which the loop above demotes mid-flight on evidence (the id
    echoed in `claude`'s own log) that `muse` never promises to leave; keying
    the confirm on that evidence would leave every successful `muse` call
    confirming nothing, reintroducing the same stale-entry failure for the
    other locally-minted provider. A call that never created a conversation
    (`created_locally` is `False`) or that created one and then exhausted
    every retry unparsed confirms nothing either way, so the next
    `dispatch_role()` call for this role resolves a fresh id and tries
    again rather than resuming a conversation that may never have existed.

    `timeout` is passed explicitly (`dev_dispatch_timeout_s` resolved fresh
    for `role == "dev"`, `review_dispatch_timeout_s` otherwise, both via
    `config_file.resolve_limit()` against `paths.workdir`) rather than
    left to `reasona.agent.dispatch`'s own dev-vs-review default: that
    default keys off `reasona.role_preamble.DEV_ROLES` (`{"backend"}`),
    a vocabulary this module's own roles (`"dev"`, `"plan_reviewer"`) were
    never part of.

    **A failed attempt that resolved a session here is checked once more
    before its `cycles_log` row settles on `ERROR`.** When `session_role`
    is non-empty and an attempt exits nonzero, `agent_dispatch.
    probe_and_drop_session()` -- the SAME operation PR 2 owns and PR 3
    calls on the dev half -- is asked whether the resumed conversation is
    still there. An `ABSENT` answer records `SESSION_LOST` on that row
    instead and drops the stale entry; this call's own retry loop is
    unaffected either way (docs/plans/09-session-liveness.md PR 3) -- the
    NEXT `dispatch_role()` call for this role is what actually recovers,
    resolving a fresh session because the entry is already gone.

    Retry is THIS call site's own policy (worker.md:129, PR 6), and the
    only one in the project. A retry is only correct once the failure has
    been classified, and the classification (`agent_dispatch.DispatchKind`,
    PR 4) only exists after one dispatch has actually run -- so the loop
    belongs at a call site that can read that classification and break out
    on a hard blocker, not inside the dispatcher, which sees only an exit
    code.

    Each attempt goes through the SAME `DispatchTracker`, keyed by
    `label`, so the per-role consecutive-empty streak
    `agent_dispatch.classify_dispatch()` tracks actually accumulates
    across this role's own retries -- worker.md's "2nd consecutive empty"
    trigger needs to see two attempts of the SAME dispatch, not two
    independently-reset ones.

    A `MODEL_UNAVAILABLE` classification -- an exhaustion/auth marker, or a
    2nd consecutive empty/garbled dispatch on this role -- is worker.md's
    HARD BLOCKER: it stops the loop at once (never spending the remaining
    attempts against a dead credential) and raises `AbortRun` naming the
    role, the resolved spec, and the marker's own verbatim text. The model
    is never swapped on any attempt -- `model` is the same object passed to
    every call.

    Exhausting `_dispatch_attempts()` returns whatever the LAST attempt
    actually produced -- its exit code and stderr tail if it gave no answer
    at all, or the answer's own unparseable text if it gave one that just
    never became a readable RESULT block -- so
    `parse_review_result`/`parse_dev_result`'s unparseable fallback (and
    each role wrapper's own `role_status` check) at least carries WHY. The
    caller is the one that turns that into an INCONCLUSIVE abort, never
    this function. Retry continuation is judged on THAT readability, not on
    an answer merely existing: a role that wrote a present-but-garbled
    RESULT block (e.g. a `VERDICT:` line the parser can't read) has not
    answered any more than one that wrote nothing, and must get its
    remaining attempts the same way.

    Each attempt starts by rotating any artifact left at `result_path`
    (and its log and prompt) aside -- a STALE file from a PRIOR attempt (or
    a prior `dispatch_role()` call reusing the same path, e.g.
    `consolidate()`'s RESULT-FAIL retry) must never be misread as this
    attempt's own answer just because the role crashed before writing
    anything new. Moved rather than deleted (`run_artifacts.rotate()`): a
    retry means the previous attempt went wrong, which is exactly when its
    prompt and log are worth reading.

    `group` is the caller's own `run_artifacts.build_group()` result -- each
    caller builds it and hands the WHOLE group here, so this
    function never rebuilds `log_path`/`prompt_path` from `label`/`cycle` a
    second time. A second, independent rebuild is exactly the drift this
    project's naming scheme (`reasona.run_artifacts.build_group()`)
    exists to remove -- see `docs/ARCHITECTURE.md` §3.92.

    `stage_name` is the run `cycles_log` files this dispatch under --
    `refine-plan`'s own by default; `make-prd` passes its own.
    """
    dispatch_cwd = cwd or paths.worktree
    result_path = group.out
    log_path = group.log

    session_id, new_session = _resolve_role_session(
        paths, model=model, phase=phase, session_role=session_role, session_index=session_index,
        warm_cwd=dispatch_cwd,
    )

    # Captured at each resolution, never by the demotion: `new_session`
    # itself is the loop's own argv state and gets demoted to `False`
    # mid-loop the moment an attempt leaves positive evidence its
    # conversation was established (see the loop's own comment), so by loop
    # exit it no longer says how the current session started.
    # `created_locally` is that fact -- whether THIS call resolved a locally
    # minted id (`claude`/`muse`) -- and is what the confirm call below is
    # gated on instead. A reviewer's retry in a new conversation resolves
    # again and sets it again.
    created_locally = new_session

    tracker = agent_dispatch.DispatchTracker()
    dr = None
    text = ""
    attempts = _dispatch_attempts(paths)
    for attempt in range(attempts):
        if attempt > 0:
            time.sleep(agent_dispatch.RETRY_BACKOFF_SECONDS)
        run_artifacts.rotate(*group.paths())
        # Re-resolved every attempt, same reasoning as every other live
        # `refine_plan` read in this module -- a `reasona.yml` edit
        # changes the very next attempt, not just the next process launch.
        limit_key = "dev_dispatch_timeout_s" if role == "dev" else "review_dispatch_timeout_s"
        timeout = _limit(paths, limit_key)
        dr = agent_dispatch.run_role(
            role=role, prompt=prompt, model=model, workdir=dispatch_cwd,
            log_path=log_path, prompt_path=group.prompt, timeout=timeout,
            limits={k: _limit(paths, k) for k in _EXHAUSTED_KEYS},
            tracker=tracker, tracker_key=label,
            session_id=session_id, new_session=new_session,
        )
        # Was never recorded to `cycles_log` at all before this -- the
        # entire refine-plan pipeline used its own, unrelated `cycles.jsonl`
        # (`finding_key.append_cycle()`, PARSED review findings for
        # convergence tracking) and nothing recorded the raw dispatch's own
        # outcome anywhere. No parsed verdict is available yet at this
        # point (that happens below, from `result_path`), so `result`
        # carries only the dispatch's own COMPLETE/ERROR outcome -- the
        # same filler shape `gh_pr.generate_pr_summary()`'s own
        # `cycles_log` row uses for the identical reason.
        role_status = _DispatchRoleStatus.COMPLETE if dr.returncode == 0 else _DispatchRoleStatus.ERROR
        # Asked only on a failed dispatch that actually resolved a session
        # here (`session_role` non-empty) -- through the SAME operation PR 2
        # owns (`agent_dispatch.probe_and_drop_session()`), with the exact
        # key `resolve_session()` above resolved under. This makes a lost
        # conversation legible in this row instead of recording it as
        # ERROR; it buys this call no retry of its own -- `dispatch_role()`'s
        # own retry loop above reacts to a failed dispatch on its own terms,
        # and the NEXT `dispatch_role()` call for this role is what actually
        # recovers, resolving a fresh session because this probe already
        # dropped the stale entry (docs/plans/09-session-liveness.md PR 3).
        # `expected_session_id=session_id` -- this attempt's own resolved id,
        # set once before the retry loop and never reassigned inside it --
        # so a provider switch that left the OLD tool's entry stored under
        # this key answers NOT_KNOWN instead of asking the NEW tool's
        # provider about the OLD tool's id and misreading a still-live old
        # conversation as gone.
        if dr.returncode != 0 and session_role:
            answer = agent_dispatch.probe_and_drop_session(
                model=model, role=session_role, phase=phase, workdir=paths.workdir,
                plan_name=paths.plan_name, stage_name=SESSION_STAGE, index=session_index,
                half=SESSION_HALF, expected_session_id=session_id,
            )
            if answer is SessionExistence.ABSENT:
                role_status = _DispatchRoleStatus.SESSION_LOST
        cycles_log.record_dispatch(
            workdir=dispatch_cwd, log_workdir=paths.workdir, plan_name=paths.plan_name,
            stage_name=stage_name,
            stage=role, cycle=cycle,
            role=label, model=model,
            result=_DispatchReviewResult(role_status=role_status),
            error_detail=None if dr.returncode == 0 else f"dispatch exit={dr.returncode}: {dr.stderr_tail[:200]!r}",
            session_id=session_id or None,
            returncode=dr.returncode, duration_seconds=dr.duration_seconds,
            started_at=dr.started_at, timed_out=dr.timed_out,
        )
        if new_session and agent_dispatch.conversation_started(log_path, session_id):
            # `claude`'s own contract (docs/plans/01-2-session-reuse.md:119,
            # providers/claude.py): `--session-id` CREATES a conversation and
            # `--resume` CONTINUES one -- the two are never mixed, and
            # `--session-id` a SECOND time for the same id fails outright
            # ("Session ID ... is already in use"). `new_session=True` is
            # only ever produced by `resolve_session()` for `claude`'s first
            # dispatch of this role in this run.
            #
            # `log_path.is_file()` ALONE is not evidence of anything --
            # `agent.runner._run_pipe()`/`_run_pipe_merged()`/`_run_pty()`
            # all `open(outfile, "w")` before the child is even spawned, and
            # the binary-not-found path still appends a done marker via
            # `open(outfile, "a")`, so a log exists even when the CLI never
            # started at all (a bad binary path, a spawn failure, an
            # in-flight auth refresh that kills it before it can create
            # anything). Demoting on that alone would send attempt 2's
            # `--resume session_id` at a conversation nothing ever
            # established, which fails just as deterministically as a
            # colliding `--session-id` would -- the same collapsed-retries
            # failure this guard exists to prevent, from the other
            # direction.
            #
            # The session id ITSELF appearing in the log is real evidence:
            # `claude --output-format stream-json`'s leading
            # `{"type":"system","subtype":"init",...}` event echoes the
            # session id verbatim. The log at `log_path` is the CLI's own
            # output, and `diagnostic_text()` filters only the classifier's
            # view of it, never the file, so nothing strips the id, and no
            # other source could have written this exact locally-generated
            # uuid into the log. Every retry left in this call must RESUME
            # that conversation, never re-create it -- an unparseable-but-real
            # attempt 1 must not turn attempt 2 into a second, colliding
            # `--session-id`.
            new_session = False
        if dr.classification is not None and dr.classification.kind is agent_dispatch.DispatchKind.MODEL_UNAVAILABLE:
            detail = dr.classification.marker or f"{dr.classification.consecutive_empty} consecutive empty/garbled dispatches"
            blocker = AtCapacity if dr.classification.at_capacity else AbortRun
            raise blocker(f"{role} MODEL_UNAVAILABLE at {_spec(model)}: {detail}")
        text = _final_answer(model, log_path, result_path)
        if _parsed_ok(role, text):
            if created_locally:
                # This attempt is the one that actually used a locally
                # minted id (`resolve_session()` above never saved an
                # entry for it) and produced a readable answer --
                # `session_id` names a real, now-confirmed conversation.
                # Gated on `created_locally`, never on `new_session`'s
                # own demotion above: the demotion is evidence the id
                # APPEARED in `claude`'s own log, which `muse` gives no
                # such promise of, and keying the confirm on it would
                # leave every successful `muse` call confirming nothing.
                # `dispatch_cwd` is the same directory this call's own
                # dispatches ran in -- the reviewer's own worktree under
                # concurrent review, `warm_cwd` above already passes it.
                agent_dispatch.confirm_session(
                    model=model, role=session_role, phase=phase, workdir=paths.workdir,
                    plan_name=paths.plan_name, stage_name=SESSION_STAGE, index=session_index,
                    session_id=session_id, created_in=dispatch_cwd, half=SESSION_HALF,
                )
            return text

        # A reviewer that exited without a readable result is retried in a new
        # conversation: resumed, one that refused kept refusing until the
        # attempts ran out (docs/ARCHITECTURE.md §3.385). dev's conversation
        # holds the edits it made, so dev resumes. Dropped even after the last
        # attempt, so a resumed run does not reopen it either.
        if dr.returncode != 0 or session_role not in _NEW_SESSION_RETRY_ROLES:
            continue

        session_store.drop(
            paths.workdir, paths.plan_name, SESSION_STAGE, phase, session_role, session_index, half=SESSION_HALF,
        )
        if attempt + 1 < attempts:
            session_id, new_session = _resolve_role_session(
                paths, model=model, phase=phase, session_role=session_role, session_index=session_index,
                warm_cwd=dispatch_cwd,
            )
            created_locally = new_session
    return text or f"[dispatch failed] exit={dr.returncode} stderr_tail={dr.stderr_tail}"


def _final_answer(model: ResolvedModel, log_path: Path, result_path: Path) -> str:
    """The role's final answer, kept at `result_path` as the step's artifact.

    A role reports in its response text (docs/ARCHITECTURE.md §3.386), so a
    file it wrote there itself is not its answer and is removed. An adapter
    nobody registered (a test double) has no log to extract from; whatever
    it left at `result_path` stands in for the answer.
    """
    provider = _provider_or_none(model.adapter)
    if provider is None:
        return result_path.read_text(encoding="utf-8") if result_path.is_file() else ""

    raw = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    text = provider.extract_result(raw).strip()
    if text:
        result_path.write_text(text, encoding="utf-8")
    else:
        result_path.unlink(missing_ok=True)
    return text


def _resolve_role_session(
    paths: RunPaths, *, model: ResolvedModel, phase: str, session_role: str, session_index: int, warm_cwd: Path,
) -> tuple[str, bool]:
    """`(session_id, new_session)` for `session_role`, warmed if the store has
    none; `("", False)` for a dispatch with no session role."""
    if not session_role:
        return "", False

    kind, name_scope = _WARMUP_NAMING[session_role]
    warmup_log = run_artifacts.warmup_log_path(
        paths.logdir, phase=phase, scope=name_scope, kind=kind,
        index=(session_index if kind == "review" else None),
        model=f"{model.adapter}:{model.model}:{model.effort}",
    )
    resolution = agent_dispatch.resolve_session(
        model=model, role=session_role, phase=phase, workdir=paths.workdir, plan_name=paths.plan_name,
        stage_name=SESSION_STAGE, log_path=warmup_log, index=session_index,
        half=SESSION_HALF, warm_cwd=warm_cwd,
        limits={k: _limit(paths, k) for k in _EXHAUSTED_KEYS},
    )
    if isinstance(resolution, warmup.WarmupOutcome):
        detail = resolution.reason or "warmup failed"
        blocker = AtCapacity if resolution.at_capacity else AbortRun
        raise blocker(
            f"{session_role}[{session_index}] warmup failed at {resolution.spec}: "
            f"{detail} -- {resolution.raw_tail}"
        )
    return resolution.session_id, resolution.new_session


def setup(paths: RunPaths) -> list[str]:
    """Also creates (or, on resume, reuses) this run's own worktree and
    redirects `paths.plan_file` into it -- `nongit-fallback` (decided (i)):
    skipped entirely on a non-git target, which keeps editing
    `paths.operator_plan_file` in place exactly as before this PR. Returns
    any warnings worth surfacing on the eventual `RunResult` (currently just
    the worktree-creation-failed fallback below); empty on the ordinary path.

    `draft.orig.md` is captured from `paths.operator_plan_file` BEFORE the
    redirect below, and lands under `paths.rundir` -- outside the worktree
    on purpose (`worktree.py`'s own docstring, "`refine-plan` and `ship-plan`
    each get a worktree of their own"): it is the baseline a revert compares
    against and the operator's own text, and a later PR resets this
    worktree wholesale on ship, which would make an in-worktree baseline
    resettable too.

    The worktree copy is seeded from `operator_plan_file` only when THIS
    call is the one that actually creates the worktree (`existed` false,
    captured BEFORE `ensure_run_worktree()` runs) -- never merely when
    nothing sits at the seed path yet. `git worktree add` checks out
    whatever this repo already has COMMITTED at `base`, so a plan file this
    repo already tracks would land there pre-seeded with its committed
    version even on the very first call, and checking `wt_plan_file.exists()`
    instead would then skip the real seed and silently run the WHOLE
    revision against that stale committed text -- discarding the operator's
    own uncommitted edits, the ones the draft actually needs reconciled,
    right up through the copy-back on `CONVERGED`. On every resume after the
    first call, the worktree already holds whatever progress this run's own
    dev cycles left there, and re-seeding from the (now stale, relative to
    the worktree) operator copy would throw that away -- `existed` is true
    by then, so this still skips it exactly as before.

    A worktree-creation failure (`RuntimeError` -- no commit for `HEAD` to
    resolve, a leftover branch from a manually-deleted worktree directory,
    etc.) is reported as a warning and this run falls back to editing
    `paths.operator_plan_file` in place, same as the non-git path -- not
    left to propagate out of `run()` uncaught. `run()`'s own `setup(paths)`
    call sits OUTSIDE its `try`/`except AbortRun` block, so an uncaught
    exception here would exit `run()` itself, past any `RunResult` it could
    otherwise return.

    On a RESUME (`existed` true), `operator_plan_file`'s CURRENT content is
    compared against `draft_orig` -- the operator's text the worktree last
    took in: the seed when this worktree was created, or the file whose
    decisions a resume took. Since nothing in this run ever writes to
    `operator_plan_file` before `CONVERGED`, the two can only differ because
    the operator hand-edited their own file after that. A rerun after
    convergence seeds from the converged text, and that text is its
    baseline: the first start's text would read the whole revision as an
    edit. Which decisions the operator authorized is `plan_history`'s, not
    this file's. This resume reseeds nothing (`existed` skips it, by design, to
    protect the worktree's own in-progress revision), so the edit would be
    read nowhere and then overwritten once `_finish_converged()` copies the
    revision back over it. `_take_operator_decisions()` carries its
    `decided:` tags into the revision instead, and raises `AbortRun` on any
    other edit.
    """
    warnings: list[str] = []
    paths.rundir.mkdir(parents=True, exist_ok=True)
    paths.logdir.mkdir(parents=True, exist_ok=True)
    if not paths.draft_orig.exists():
        shutil.copy(paths.operator_plan_file, paths.draft_orig)
        _record_operator(paths, "refine-plan-start", paths.operator_plan_file.read_text(encoding="utf-8"))
    elif not plan_history.has_records(paths.workdir, paths.plan_name):
        # A run this history did not exist for yet: its baseline is the
        # operator's text the run started from.
        _record_operator(paths, "refine-plan-start", paths.draft_orig.read_text(encoding="utf-8"))
    if not paths.is_git_repo:
        return warnings
    existed = worktree.run_worktree_path(paths.workdir, paths.plan_name, segment=worktree.RunSegment.REFINE).is_dir()
    try:
        wt_path, _branch = worktree.ensure_run_worktree(
            paths.workdir, paths.plan_name, base=RUN_WORKTREE_BASE, segment=worktree.RunSegment.REFINE,
        )
    except RuntimeError as exc:
        warnings.append(f"could not create the run worktree, running in place instead: {exc}")
        return warnings
    paths.worktree = wt_path
    wt_plan_file = wt_path / paths.operator_plan_file.relative_to(paths.repo_root)
    if not existed:
        # A new worktree starts from the operator's file as it is now, so
        # that text is what a resume compares against (§3.334). One read
        # for both: an edit saved between two reads would reach the
        # baseline and never the worktree, and convergence would drop it.
        seed = paths.operator_plan_file.read_bytes()
        wt_plan_file.parent.mkdir(parents=True, exist_ok=True)
        wt_plan_file.write_bytes(seed)
        paths.draft_orig.write_bytes(seed)
    else:
        _refuse_run_copy_decisions(paths, wt_plan_file)
    if existed and paths.operator_plan_file.read_text(encoding="utf-8") != paths.draft_orig.read_text(encoding="utf-8"):
        warnings += _take_operator_decisions(paths, wt_plan_file)
    paths.plan_file = wt_plan_file
    return warnings


def _record_operator(paths: RunPaths, event: str, text: str) -> None:
    """The operator's `text` into the plan's history (`plan_history`) --
    what the converged plan's decisions are compared against."""
    plan_history.record(paths.workdir, paths.plan_name, event, plan_history.Source.OPERATOR, text)


def _take_operator_decisions(paths: RunPaths, wt_plan_file: Path) -> list[str]:
    """Carry the `decided:` tags the operator added to their own file into
    the run's revision (`open_decisions.take_decisions()`), and make that
    file the new baseline. Any other edit raises `AbortRun`: a resume would
    read it nowhere, and convergence would overwrite it.

    The 57-dev report: a decision made mid-run had no way in -- only kill,
    edit the run's own copy, resume."""
    # One read of the operator's file for the decision, the baseline and
    # the record: an edit saved after it would otherwise become the
    # baseline unread, and convergence would drop it (§3.336).
    operator_bytes = paths.operator_plan_file.read_bytes()
    operator = plan_doc.as_text(operator_bytes)
    try:
        revised, keys = open_decisions.take_decisions(
            paths.draft_orig.read_text(encoding="utf-8"), operator, wt_plan_file.read_text(encoding="utf-8"),
        )
    except open_decisions.DecisionEditError as exc:
        raise AbortRun(
            f"{paths.operator_plan_file} was edited since this run started ({exc}) -- a resumed run takes "
            "only `decided:` tags from it; undo the other edits, or --restart to begin again from your file"
        ) from exc
    plan_doc.rewrite(wt_plan_file, revised)
    paths.draft_orig.write_bytes(operator_bytes)
    _record_operator(paths, "refine-plan-decisions", operator)
    if not keys:
        return []

    # A commit of its own: left uncommitted, the next reviewer's `git diff`
    # and then dev's own commit showed the decision as dev's (62-1-dev).
    _commit_worktree(paths, f"refine-plan: operator decisions [key: {'], [key: '.join(keys)}]", only=wt_plan_file)
    return [f"took the decision(s) on {', '.join(keys)} from {paths.operator_plan_file}"]


def _refuse_run_copy_decisions(paths: RunPaths, wt_plan_file: Path) -> None:
    """Raise `AbortRun` when the run's copy decides a key with a choice
    neither the operator's file nor the run's last commit records -- one
    typed into the copy itself. Nothing protects a decision there: 62-1-dev
    (project-e plan 62-1) wrote `decided: (i)` into it, the final reviewer called
    it unexplained, dev removed it, and the delivered plan had none."""
    rel = wt_plan_file.relative_to(paths.worktree)
    committed = subprocess.run(
        ["git", "show", f"HEAD:{rel.as_posix()}"], cwd=str(paths.worktree),
        capture_output=True, text=True, timeout=30, check=False,
    ).stdout
    keys = open_decisions.unbacked_decisions(
        wt_plan_file.read_text(encoding="utf-8"), paths.operator_plan_file.read_text(encoding="utf-8"), committed,
    )
    if keys:
        raise AbortRun(
            f"the run's copy {wt_plan_file} decides [key: {'], [key: '.join(keys)}] and {paths.operator_plan_file} "
            f"does not -- a decision there is not protected; write it into {paths.operator_plan_file} and resume"
        )


# ---------------------------------------------------------------------------
# Per-reviewer worktree isolation (B-4) -- concurrent `review_all()` only.
# ---------------------------------------------------------------------------


def _make_reviewer_worktree(paths: RunPaths, index: int) -> Path | None:
    """One throwaway git worktree per concurrently-dispatched reviewer,
    branched off `paths.worktree` (the RUN worktree -- `setup()`'s own, or
    `paths.repo_root` on a non-git target where this is never reached) via
    a plain `git worktree add --detach`, i.e. at whatever `paths.worktree`'s
    OWN HEAD currently is -- not off the operator's checkout. `dev_fix()`/
    `consolidate()` commit every dev-authored write inside `paths.worktree`
    for exactly this reason: a detached worktree only ever sees COMMITTED
    content, so a reviewer dispatched here without that commit would review
    whatever was there before the latest fix, not what it is now.

    Reviewers here are read-only, so a worktree is not needed for content
    safety -- only to give each concurrent dispatch its own directory to
    run in (`reasona.agent.runner` spawns the CLI with `cwd=wt`), since
    concurrent reviewers ought not share a working directory.

    Returns `None` on any failure (not a git repo, `git worktree` refuses,
    etc.) -- the caller falls back to running reviewers sequentially rather
    than trusting an un-isolated concurrent dispatch.

    Nothing is copied into the worktree: `dispatch_role()` runs the agent
    CLI directly with `cwd=wt`, and `review_prompt()`'s own `prompt_profile.resolve()` call always resolves
    against `paths.workdir`, never `wt`, so prompt/model config resolution
    was already unaffected by which directory the dispatch itself runs in.
    """
    wt = paths.rundir / "review-worktrees" / f"review-{index}"
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    wt.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(paths.worktree), "worktree", "add", "--detach", "--force", str(wt)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if proc.returncode != 0:
        return None
    return wt


def _remove_reviewer_worktree(paths: RunPaths, wt: Path) -> None:
    # `-C paths.worktree`, matching `_make_reviewer_worktree()`'s own
    # creation call -- both resolve to the same repository either way
    # (worktree metadata is shared across all of a repo's worktrees), but
    # reading two different anchors for one throwaway worktree's own
    # create/remove pair is needless to reconcile.
    subprocess.run(
        ["git", "-C", str(paths.worktree), "worktree", "remove", "--force", str(wt)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    shutil.rmtree(wt, ignore_errors=True)


# ---------------------------------------------------------------------------
# Role wrappers -- each builds its prompt (roles.py), dispatches, and parses.
# ---------------------------------------------------------------------------


def _require_conclusive_dev(
    dr: DevResult, *, dev_model: ResolvedModel, what: str, text: str, attempts: int,
) -> None:
    """worker.md:129: exhausting `dispatch_role()`'s own retries without a
    readable RESULT block aborts as INCONCLUSIVE, never as a plain RESULT
    FAIL -- the dev never actually answered, so there is no CHANGES text to
    read and no fix cycle worth spending on it (worker.md:113: "do NOT
    dispatch dev; retry the inconclusive role(s)"). Raised BEFORE the
    RESULT-FAIL retry-once branch below, since `dispatch_role()` already
    spent all of them -- retrying again here would silently double that
    bound. `attempts` names how many that was, so the message reports the
    budget the dispatch ACTUALLY ran under (`_dispatch_attempts()`, resolved
    from `reasona.yml`).
    """
    if dr.role_status is roles.RoleStatus.INCONCLUSIVE:
        raise AbortRun(f"dev INCONCLUSIVE after {attempts} attempts at {_spec(dev_model)}: {what} -- {text}")


def _commit_worktree(paths: RunPaths, message: str, *, only: Path | None = None) -> None:
    """Commit whatever the dev role just wrote inside `paths.worktree`, so
    a per-reviewer worktree branched off it (`_make_reviewer_worktree()`)
    -- created via a plain `git worktree add --detach`, which only ever
    sees COMMITTED content -- picks up this edit rather than reviewing
    whatever was there before it. Called after EVERY dev-authored write,
    RESULT FAIL included: even a failed attempt may have left a partial
    edit worth preserving in the worktree's own history.

    Best-effort and silent whenever no run worktree exists -- a non-git
    target, or `setup()`'s own creation-failure fallback (`_has_run_worktree()`;
    NOT `paths.is_git_repo` alone, which stays true under that fallback
    too) -- and on a no-op write (`git commit` on an empty diff exits
    non-zero; that is not an error worth surfacing here). The fallback
    guard matters here specifically: under it, `paths.worktree` IS
    `paths.repo_root`, the operator's own checkout, and committing into it
    would land dev-authored writes directly on the operator's real branch.

    `only` limits the commit to one file (`_take_operator_decisions()`: an
    operator decision, never a dev leftover beside it)."""
    if not _has_run_worktree(paths):
        return
    pathspec = ["--", str(only)] if only else []
    subprocess.run(["git", "add", "-A", *pathspec], cwd=str(paths.worktree), capture_output=True, text=True, timeout=30, check=False)
    subprocess.run(
        ["git", "commit", "-q", "-m", message, *pathspec], cwd=str(paths.worktree),
        capture_output=True, text=True, timeout=30, check=False,
    )


def _guard_decided_entries(paths: RunPaths, before_text: str) -> None:
    """Keep every entry `before_text` shows decided as it stood
    (`open_decisions.freeze_decided_entries()`), and report what dev did
    around a decision as it happens: a new `revisits:` entry, and a
    change to body text citing a decided key -- reported only, because the
    same paragraph also takes a renumbered PR or a corrected path.

    65-plan, project-e plans 60-64-1: against 69 operator decisions, dev
    reworded six decided entries or the body implementing them without
    asking, and three shipped."""
    current = paths.plan_file.read_text(encoding="utf-8")
    text, frozen = open_decisions.freeze_decided_entries(before_text, current)
    if text != current:
        plan_doc.rewrite(paths.plan_file, text)
    if frozen:
        console.report(
            paths.plan_name,
            f"dev changed the decided entry [key: {'], [key: '.join(frozen)}] -- restored; "
            "a decision the body cannot follow goes to a new entry with revisits:",
        )

    already = {key for key, _ in open_decisions.revisit_entries(before_text)}
    for key, revisited in open_decisions.revisit_entries(text):
        if key in already:
            continue
        console.report(
            paths.plan_name,
            f"dev asks the operator to revisit [key: {'], [key: '.join(revisited)}] in [key: {key}] "
            "-- run-plan waits for that decision",
        )

    changes = open_decisions.cited_text_diffs(before_text, text)
    if changes:
        detail = _record_cited_changes(paths, changes)
        console.report(
            paths.plan_name,
            f"dev changed body text citing the decided [key: {'], [key: '.join(c.key for c in changes)}] "
            f"-- check it still follows the decision (changed text: {detail})",
        )


#: Appended once per dev turn that changed body text citing a decision.
CITED_CHANGES_FILE = "decided-body-changes.md"


def _record_cited_changes(paths: RunPaths, changes: list[open_decisions.CitedChange]) -> Path:
    """Append where and how each decision's citing text changed to the run's
    `CITED_CHANGES_FILE`, and return its path: the diff is too long for
    one `run.log` line."""
    lines = [f"## {time.strftime('%Y-%m-%dT%H:%M:%S%z')}", ""]
    for c in changes:
        lines.append(f"### [key: {c.key}] under {', '.join(c.sections) or '(no section heading)'}")
        lines += ["", "```diff", *c.diff, "```", ""]
    path = paths.logdir / CITED_CHANGES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _revert_self_decided(paths: RunPaths, before_text: str, operator_text: str) -> tuple[str, ...]:
    """Undo any `decided:` `refine-plan`'s own dev role just added to
    `paths.plan_file` relative to `before_text` (the plan as it stood right
    before dispatching dev this turn) -- the 57-dev/plan-10 report:
    deciding is the operator's step, and nothing upstream of this point
    stops dev from taking it unattended. Reported immediately via
    `console.report()` (this run's own real-time channel) so an operator
    watching the run sees it as it happens, not only in the eventual
    summary.

    `operator_text` is the operator's own plan as it stood before the
    dispatch. A decision it records is neither something dev can make
    (writing it back is allowed) nor something dev can take away (a
    dropped or changed one is put back) -- `open_decisions.
    restore_operator_decisions()`."""
    current = paths.plan_file.read_text(encoding="utf-8")
    cleaned, stripped = open_decisions.strip_self_decided(before_text, current, operator=operator_text)
    cleaned, restored = open_decisions.restore_operator_decisions(operator_text, cleaned)
    if cleaned != current:
        plan_doc.rewrite(paths.plan_file, cleaned)
    if restored:
        console.report(
            paths.plan_name,
            f"dev dropped or changed the operator's decision for [key: {'], [key: '.join(restored)}] "
            "-- restored, only the operator decides",
        )
    if not stripped:
        return ()
    console.report(
        paths.plan_name,
        f"dev wrote decided: on its own for [key: {'], [key: '.join(stripped)}] -- reverted, only the operator decides",
    )
    return tuple(stripped)


def consolidate(*, paths: RunPaths, dev_model: ResolvedModel) -> DevResult:
    # `consolidate()` always dispatches at cycle 0, and its own RESULT-FAIL
    # retry below deliberately reuses this ONE group across both attempts.
    before_text = paths.plan_file.read_text(encoding="utf-8")
    operator_text = paths.operator_plan_file.read_text(encoding="utf-8")
    group = run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=paths.logdir, phase="main", cycle="c0", kind="dev", suffix=("consolidate",),
            model=f"{dev_model.adapter}:{dev_model.model}:{dev_model.effort}",
        ),
    )
    prompt = roles.consolidate_prompt(
        plan_file=str(paths.plan_file), repo_root=str(paths.worktree), workdir=paths.workdir,
        profile=paths.profile, advisories=[f.desc for f in _advisory_findings(paths)],
    )
    text = dispatch_role(role="dev", label="consolidate", prompt=prompt, model=dev_model, group=group, paths=paths, cycle=0, phase="main", session_role=DEV_SESSION_ROLE)
    dr = roles.parse_dev_result(text)
    _require_conclusive_dev(dr, dev_model=dev_model, what="consolidation produced no readable RESULT block", text=text, attempts=_dispatch_attempts(paths))
    if dr.result != "PASS":
        # SKILL.md "Errors": consolidation RESULT FAIL -- re-dispatch once, same as any dev-fix failure.
        text = dispatch_role(role="dev", label="consolidate", prompt=prompt, model=dev_model, group=group, paths=paths, cycle=0, phase="main", session_role=DEV_SESSION_ROLE)
        dr = roles.parse_dev_result(text)
        _require_conclusive_dev(dr, dev_model=dev_model, what="consolidation produced no readable RESULT block", text=text, attempts=_dispatch_attempts(paths))
    _guard_decided_entries(paths, before_text)
    dr.self_decided_reverted = _revert_self_decided(paths, before_text, operator_text)
    _commit_worktree(paths, "refine-plan: consolidation pass")
    return dr


def dev_fix(
    *, paths: RunPaths, dev_model: ResolvedModel, cycle: int, blocking: list[Finding],
    from_final_review: bool = False, non_blocking: list[str] | None = None,
    pass_number: int | None = None,
) -> DevResult:
    # A fix `from_final_review` carries its OWN pass's number, not the
    # run-wide `cycle` this function is called with -- docs/plans/
    # 03-run-log-naming.md's own cross-cutting note: "the fix a pass
    # dispatches carries that pass number ... so an audit and the fix it
    # drove sit adjacent in a listing." `final_review()` writes
    # `final-c{pass_number}-review1-...`; this makes its own fix
    # `final-c{pass_number}-dev-...` right beside it.
    if from_final_review and pass_number is None:
        # Without this, a caller that forgets `pass_number` would silently
        # reach `DispatchDescriptor(cycle="cNone", ...)` -- a syntactically
        # valid, non-empty `cycle` the descriptor's own empty-cycle guard
        # cannot see, since it never inspects `cycle`'s CONTENT.
        raise ValueError("dev_fix(from_final_review=True) requires pass_number")
    phase, naming_cycle = ("final", pass_number) if from_final_review else ("main", cycle)
    before_text = paths.plan_file.read_text(encoding="utf-8")
    operator_text = paths.operator_plan_file.read_text(encoding="utf-8")
    group = run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=paths.logdir, phase=phase, cycle=f"c{naming_cycle}", kind="dev",
            model=f"{dev_model.adapter}:{dev_model.model}:{dev_model.effort}",
        ),
    )
    prompt = roles.dev_fix_prompt(
        plan_file=str(paths.plan_file), repo_root=str(paths.worktree), cycle=cycle,
        blocking=blocking, workdir=paths.workdir, from_final_review=from_final_review,
        non_blocking=non_blocking, profile=paths.profile,
    )
    text = dispatch_role(role="dev", label="dev", prompt=prompt, model=dev_model, group=group, paths=paths, cycle=cycle, phase=phase, session_role=DEV_SESSION_ROLE)
    dr = roles.parse_dev_result(text)
    _require_conclusive_dev(dr, dev_model=dev_model, what="dev fix produced no readable RESULT block", text=text, attempts=_dispatch_attempts(paths))
    _guard_decided_entries(paths, before_text)
    dr.self_decided_reverted = _revert_self_decided(paths, before_text, operator_text)
    dr.plan_unchanged = paths.plan_file.read_text(encoding="utf-8") == before_text
    _commit_worktree(paths, f"refine-plan: dev fix (cycle {cycle})")
    return dr


#: The separator needs whitespace on BOTH sides. With `\s*` the `\S+` can
#: backtrack onto a hyphen INSIDE the ref, so a line the reviewer wrote as
#: `crates/target-audit/src/lib.rs ReasonVolumeAxis — X` parses to the
#: fabricated ref `crates/project-e` instead of failing -- and every finding under
#: `crates/target-*` then shares one recurrence key, which escalates unrelated
#: findings as if they had recurred. A ref this cannot read must fall
#: through to `ref=None` (plan-level), never to a truncated path.
#:
#: All three separators are accepted. The RESULT templates show an em dash,
#: but the dev-side prompts demand a plain ASCII `--`, and a model that does
#: not emit em dashes writes that instead -- matching only `[—-]` drops
#: those lines to plan-level silently.
_LINE_REF = re.compile(r"^(?P<ref>\S+(?::\d+)?)\s+(?:—|--?)\s+(?P<rest>.+)$")


#: `confirm_regression.md`'s tag. A reviewer writes it before the ref or,
#: since the RESULT line opens with the ref, right after it -- both count.
_REGRESSION_TAG = re.compile(r"^REGRESSION:\s*", re.IGNORECASE)


def _strip_regression(text: str) -> tuple[str, bool]:
    stripped = _REGRESSION_TAG.sub("", text, count=1)
    return stripped, stripped != text


def _parse_finding(line: str, reviewer_idx: int | None) -> Finding:
    line, tagged = _strip_regression(line)
    m = _LINE_REF.match(line)
    if m and any(c in m.group("ref") for c in ("/", ".", ":")):
        desc, tagged_desc = _strip_regression(m.group("rest"))
        tag = "REGRESSION" if tagged or tagged_desc else None
        return Finding(ref=m.group("ref"), desc=desc, reviewer=reviewer_idx, tag=tag)
    return Finding(ref=None, desc=line, reviewer=reviewer_idx, tag="REGRESSION" if tagged else None)


def _advisory_findings(paths: RunPaths) -> list[Finding]:
    """SKILL.md FORMAT_GATE: advisories are "candidates for the next
    DEV_FIX", never a violation -- appended to the dev's blocking list
    tagged ADVISORY (never counted toward the verdict, never logged to
    `cycles.jsonl`) so the dev has the chance to fold in a free re-scope
    without a human having to read the Report first."""
    return [
        Finding(ref=None, desc=a, tag="ADVISORY")
        for a in format_gate.advisories(paths.plan_file, paths.workdir)
    ]


@dataclass
class ReviewAllResult:
    verdict: str
    blocking: list[Finding]
    demoted: list[Finding]
    reviewer_results: list[ReviewResult]
    codedepth: dict
    warnings: list[str] = field(default_factory=list)
    #: index into `reviewers` of every reviewer whose dispatch actually
    #: produced a readable RESULT block this cycle -- everything else in
    #: `reviewers` was INCONCLUSIVE. Lets a caller (`run()`, `report.py`)
    #: tell a verdict reached on the full configured set apart from one
    #: reached on a reduced one, which `reviewer_results` alone cannot: an
    #: INCONCLUSIVE entry there carries the same "FAIL, no blocking" shape
    #: as a reviewer that legitimately found nothing.
    answered_indices: list[int] = field(default_factory=list)
    #: index into `reviewers` of every reviewer this cycle went on without
    #: because it was still at capacity (`AtCapacity`). Never in
    #: `answered_indices`.
    left_out_indices: list[int] = field(default_factory=list)


def review_all(
    *, paths: RunPaths, reviewers: list[ResolvedModel], cycle: int,
    prior: list[dict | None] | None, escalated_keys: set[str], dev_changes: str | None,
) -> ReviewAllResult:
    prior = prior or [None] * len(reviewers)
    use_worktrees = len(reviewers) > 1 and paths.is_git_repo
    operator_decided = open_decisions.decided_keys(paths.operator_plan_file.read_text(encoding="utf-8"))
    advisories = [f.desc for f in _advisory_findings(paths)]

    def _one(i: int, model: ResolvedModel) -> ReviewResult | AtCapacity:
        p = prior[i] if i < len(prior) else None
        prior_result = ReviewResult(verdict=p["verdict"], blocking=p["blocking"]) if p else None
        group = run_artifacts.build_group(
            run_artifacts.DispatchDescriptor(
                rundir=paths.logdir, phase="main", cycle=f"c{cycle}", kind="review", index=i + 1,
                model=f"{model.adapter}:{model.model}:{model.effort}",
            ),
        )
        prompt = roles.review_prompt(
            plan_file=str(paths.plan_file), repo_root=str(paths.worktree), cycle=cycle,
            workdir=paths.workdir, prior=prior_result, dev_changes=dev_changes,
            operator_decided=operator_decided, advisories=advisories, profile=paths.profile,
        )
        wt = _make_reviewer_worktree(paths, i) if use_worktrees else None
        try:
            text = dispatch_role(
                role="plan_reviewer", label=f"review-{i}", prompt=prompt, model=model, group=group,
                paths=paths, cycle=cycle, phase="main", cwd=wt,
                session_role=REVIEW_SESSION_ROLE, session_index=i + 1,
            )
        except AtCapacity as blocker:
            # Returned, not raised: whether the cycle can go on without this
            # reviewer depends on the others, and they are still running.
            return blocker
        finally:
            if wt is not None:
                _remove_reviewer_worktree(paths, wt)
        return roles.parse_review_result(text)

    warnings: list[str] = []
    max_workers = len(reviewers) if use_worktrees else 1
    # STEP-scoped guard (PR 3, `worktree_guard`/PR 10 on the dev half): one
    # snapshot before the WHOLE reviewer batch and one check after every
    # reviewer has returned, never one pair per reviewer -- with N
    # reviewers concurrently in the SAME run worktree (or a per-reviewer
    # worktree creation that fell back to it) there is no way to attribute
    # a mid-batch write to one of them, so a trip untrusts every reviewer
    # this attempt dispatched, not just one. `enforce()` runs whether the
    # batch raised or returned normally -- a `ModelUnavailableAbort` raised
    # by one reviewer mid-fan-out must not skip reverting whatever an
    # earlier one already left behind.
    # Asymmetry, noted rather than changed here: a guard-trip retry below
    # calls `_one()` again with the SAME `(REVIEW_SESSION_ROLE, i + 1)`
    # session key, resuming each reviewer's prior session rather than
    # starting fresh -- unlike `final_review()`, whose `FINAL_AUDIT_ROLE`
    # session-role is exempt from resolution entirely (see that function's
    # own comment) and so always dispatches clean. A reviewer that writes
    # to its worktree as a standing habit (not a one-off) will likely trip
    # the guard again on a resumed retry, turning a recoverable trip into a
    # guard-budget-exhaustion abort faster than a fresh session
    # would. Left as-is because a resumed session is otherwise load-bearing
    # here -- it is what lets a reviewer's retry see its own prior-cycle
    # context (`docs/plans/01-2-session-reuse.md`) -- and a habitual
    # write is exactly the kind of reviewer misbehavior the abort should
    # surface rather than paper over with a fresh session on every retry.
    guard_result = worktree_guard.GuardResult(violated=False)
    attempts = _dispatch_attempts(paths)
    for guard_attempt in range(attempts):
        guard_before = _guard_capture(paths)
        try:
            with ThreadPoolExecutor(max_workers=max(1, max_workers)) as ex:
                results = list(ex.map(lambda iv: _one(iv[0], iv[1]), enumerate(reviewers)))
        finally:
            guard_result = _guard_enforce(paths, guard_before)
        if not guard_result.violated:
            break
        specs = ", ".join(_spec(m) for m in reviewers)
        warnings.append(
            f"plan_reviewer step (cycle {cycle}, {specs}) worktree guard tripped, "
            f"attempt {guard_attempt + 1}/{attempts}: {guard_result.detail}"
        )
    else:
        raise AbortRun(
            f"plan_reviewer step worktree guard tripped {attempts}x at {specs}: "
            f"{guard_result.detail}"
        )

    # worker.md:113 escalates rather than relaxes here: "gate=INCONCLUSIVE
    # -> do NOT dispatch dev; retry the inconclusive role(s)." dev-ralf's own
    # Design-note history for this PR records that "retry once, then proceed
    # on whichever reviewers answered" was the FIRST answer and was
    # explicitly rejected once worker.md:113 was read; the confirmed rule is
    # halt, not relax. `dispatch_role()` already spent every retry attempt
    # on each reviewer before returning, so there is nothing left to retry
    # here -- but proceeding on a partial answer set is exactly as wrong as
    # proceeding on none: a still-INCONCLUSIVE reviewer's RESULT block can
    # be present-but-unparseable (e.g. a malformed `VERDICT:` line) while
    # its BLOCKING content is real, and computing the verdict from only the
    # reviewers who happened to answer would silently drop that finding
    # rather than report it. ANY reviewer left INCONCLUSIVE aborts the
    # whole cycle -- `if not answered` is the special case of this where
    # `answered` is empty, and is absorbed into it rather than kept as a
    # separate branch.
    #
    # A reviewer still at capacity is the one exception, and not a
    # relaxation of that rule: it wrote nothing, so no finding of its is
    # dropped. The cycle goes on without it when another reviewer returned;
    # with none returning there is nothing to judge the cycle on.
    left_out = {i: r for i, r in enumerate(results) if isinstance(r, AtCapacity)}
    if left_out and len(left_out) == len(reviewers):
        raise next(iter(left_out.values()))
    for i in left_out:
        results[i] = roles.parse_review_result("")
        console.report(
            paths.plan_name,
            f"review cycle {cycle}: reviewer {i} ({_spec(reviewers[i])}) still at capacity after its retries "
            f"-- going on with {len(reviewers) - len(left_out)} of {len(reviewers)}",
        )

    answered = [
        (i, r) for i, r in enumerate(results)
        if i not in left_out and r.role_status is roles.RoleStatus.COMPLETE
    ]
    if len(answered) < len(reviewers) - len(left_out):
        answered_idx = {i for i, _ in answered}
        missing = [
            f"reviewer {i} ({_spec(reviewers[i])})" for i in range(len(reviewers))
            if i not in answered_idx and i not in left_out
        ]
        raise AbortRun(
            f"plan_reviewer INCONCLUSIVE after {attempts} attempts: "
            f"{', '.join(missing)} produced no readable RESULT block"
        )

    raw: list[Finding] = []
    for i, r in answered:
        if r.verdict != "PASS":
            raw.extend(_parse_finding(line, i) for line in r.blocking)

    # Escalation drop (A) -- matched against the plan file's own
    # `[sig: ...]` tags UNIONED with this run's self-reported keys
    # (`finding_key.covered_by_escalated()`, which also covers a decision
    # finding re-raised for a subset of an escalated entry's keys); a
    # re-raised escalated key is dropped BEFORE it ever reaches the
    # verdict, the log, or code-scope demotion.
    after_drop: list[Finding] = []
    seen_keys: set[str] = set()
    for f in raw:
        k = finding_key.make_key(str(paths.plan_file), f.ref, f.desc)
        f.key = k["key"]
        f.scope = k["scope"]
        if finding_key.covered_by_escalated(f.key, escalated_keys) or f.key in seen_keys:
            continue
        seen_keys.add(f.key)
        after_drop.append(f)

    # Code-scope demotion (P): computed for the VERDICT/dev-fix set only.
    # `after_drop` (not `kept`) is what gets LOGGED below -- a demoted
    # repo-scoped finding must still be visible to `finding_key.codedepth`,
    # which reads `cycles.jsonl` to detect the code-detail treadmill; a
    # detector that only ever sees post-demotion (i.e. never repo-scoped at
    # cycle>=1) logs can never observe the pattern it exists to catch.
    kept: list[Finding] = []
    demoted: list[Finding] = []
    for f in after_drop:
        if cycle >= 1 and f.key and f.scope == "repo" and f.tag != "REGRESSION":
            demoted.append(f)
        else:
            kept.append(f)

    verdict = "PASS" if not kept else "FAIL"
    log_res = finding_key.append_cycle(
        str(paths.plan_file), str(paths.cycles_path), cycle, "review", verdict,
        [{"ref": f.ref, "desc": f.desc, "reviewer": f.reviewer} for f in after_drop],
        reviewers_answered=len(answered), reviewers_configured=len(reviewers),
    )
    warnings.extend(log_res.get("warnings", []))
    cd = finding_key.codedepth(str(paths.cycles_path))
    return ReviewAllResult(
        verdict=verdict, blocking=kept, demoted=demoted, reviewer_results=results, codedepth=cd,
        warnings=warnings, answered_indices=[i for i, _ in answered], left_out_indices=sorted(left_out),
    )


def final_review(*, paths: RunPaths, final_model: ResolvedModel, pass_number: int, prior: ReviewResult | None, dev_changes: str | None) -> tuple[ReviewResult, list[str]]:
    # refine-plan's `final` phase has no round coordinate of its own -- one
    # audit per pass, and one fix after it -- so the pass number IS this
    # dispatch's cycle (docs/plans/03-run-log-naming.md's own note). No
    # more `out_stem` divergence: the answer, the log and the prompt all
    # share this ONE cycle number now. `dispatch_role()` below receives the
    # finished group and names nothing itself.
    group = run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=paths.logdir, phase="final", cycle=f"c{pass_number}", kind="review", index=1,
            model=f"{final_model.adapter}:{final_model.model}:{final_model.effort}",
        ),
    )
    prompt = roles.final_review_prompt(
        plan_file=str(paths.plan_file), repo_root=str(paths.worktree), pass_number=pass_number,
        workdir=paths.workdir, prior=prior, dev_changes=dev_changes,
        operator_decided=open_decisions.decided_keys(paths.operator_plan_file.read_text(encoding="utf-8")),
        advisories=[f.desc for f in _advisory_findings(paths)], profile=paths.profile,
    )
    warnings: list[str] = []
    # STEP-scoped guard, same shape as `review_all()`'s -- a single-role
    # step still gets its own snapshot/check pair rather than being skipped
    # (PR 3's own item list: "`final_audit` is a single-role step and gets
    # its own pair"). `final_review()` always resolves to a fresh session
    # (`agent_dispatch.FINAL_AUDIT_ROLE`'s own no-session exemption in
    # `dispatch_role()`), so a retry here dispatches a genuinely fresh
    # attempt, never a resumed one.
    guard_result = worktree_guard.GuardResult(violated=False)
    text = ""
    attempts = _dispatch_attempts(paths)
    for guard_attempt in range(attempts):
        guard_before = _guard_capture(paths)
        try:
            text = dispatch_role(
                role="plan_reviewer", label="final", prompt=prompt, model=final_model, group=group,
                paths=paths, cycle=pass_number, phase="final", session_role=agent_dispatch.FINAL_AUDIT_ROLE,
            )
        finally:
            guard_result = _guard_enforce(paths, guard_before)
        if not guard_result.violated:
            break
        warnings.append(
            f"final_audit step (pass {pass_number}, {_spec(final_model)}) worktree guard tripped, "
            f"attempt {guard_attempt + 1}/{attempts}: {guard_result.detail}"
        )
    else:
        raise AbortRun(
            f"final_audit step worktree guard tripped {attempts}x at {_spec(final_model)}: "
            f"{guard_result.detail}"
        )

    r = roles.parse_review_result(text)
    if r.role_status is roles.RoleStatus.INCONCLUSIVE:
        # No reviewer set to fall back to here (final review is single-
        # dispatch) -- worker.md:129's exhausted-retries case aborts outright.
        raise AbortRun(
            f"plan_reviewer INCONCLUSIVE after {attempts} attempts at "
            f"{_spec(final_model)}: final review produced no readable RESULT block -- {text}"
        )
    # A-1: log with `ref` extracted, the SAME key derivation `_tag_recurrence()`
    # uses when it looks these findings up next -- logging `{"desc": b}` alone
    # (no `ref`) makes `make_key()` resolve a `repo`-scoped finding as
    # `plan-level` at log time, so `recur()`'s scope check never matches it
    # again and final<->reviewer oscillation can never be detected.
    findings = [_parse_finding(b, None) for b in r.blocking]
    log_res = finding_key.append_cycle(
        str(paths.plan_file), str(paths.cycles_path), pass_number, "final", r.verdict,
        [{"ref": f.ref, "desc": f.desc} for f in findings],
        reviewers_answered=1, reviewers_configured=1,  # single-dispatch -- always the full set when it succeeds
    )
    warnings.extend(log_res.get("warnings", []))
    return r, warnings


# ---------------------------------------------------------------------------
# Convergence & escalation policy helpers
# ---------------------------------------------------------------------------


_SIG_TAG = re.compile(r"\[sig:\s*([^\]]+)\]")


def _plan_escalated_keys(paths: RunPaths) -> set[str]:
    """The plan file's OWN `## Open decisions (human)` `[sig: ...]` tags --
    the durable half of escalation drop (SKILL.md "State & recovery" ①).
    Read fresh every cycle rather than trusted from `state.json` alone, so
    a lost/corrupt state file does not resurrect an already-escalated
    finding, and a dev that writes the Open-decisions entry but forgets the
    `ESCALATED:` RESULT field (state.escalated_keys's only other source)
    does not either.

    `[sig: ...]` is the orchestrator's own matcher, never `[key: ...]` (the
    entry's human-readable name) -- `check_plan._open_decisions()` already
    does the extraction, scoped to `escalated: ... [sig: ...]` entries only,
    and to values usable under the CURRENT key schema (a foreign or absent
    one is reported as an advisory there, never returned here). This
    function is the SOLE unstamper of this store: it puts every value
    through `finding_key.unstamp_key()` and contributes only what comes
    back, so `_effective_escalated_keys()` and every caller past it compare
    bare keys, never a still-framed one."""
    rep = check_plan.check(str(paths.plan_file))
    raw = (rep.get("open_decisions") or {}).get("escalated_keys", [])
    return {k for v in raw if (k := finding_key.unstamp_key(v)) is not None}


def _effective_escalated_keys(paths: RunPaths, st: state_mod.State) -> set[str]:
    """`state.escalated_keys` contributes only when it was recorded under
    the CURRENT key schema -- `st.key_schema` defaults to `""` for a
    `state.json` written before that field existed, which can never equal
    `finding_key.KEY_SCHEMA`, so a legacy snapshot's escalated keys (a shape
    this release can no longer build) are excluded here rather than
    silently mis-compared. `run()` reports the exclusion once, at load
    time -- see its own comment beside `state_mod.load()`."""
    escalated = set(st.escalated_keys) if st.key_schema == finding_key.KEY_SCHEMA else set()
    return escalated | _plan_escalated_keys(paths)


def _tag_recurrence(
    paths: RunPaths, findings: list[Finding], escalated_keys: set[str], *, cycle: int, phase: str,
) -> list[Finding]:
    """Compute (or recompute -- idempotent, deterministic) each finding's
    key, then tag ESCALATE candidates. Recomputing here rather than trusting
    a caller-set `f.key` keeps this function correct regardless of which
    phase produced `findings` (`review_all` already sets `.key`; the final
    phase's raw strings do not).

    `cycle`/`phase` name the `cycles.jsonl` record `findings` were logged
    under, which `finding_key.recur()` skips: that record is this cycle,
    not an earlier one."""
    for f in findings:
        k = finding_key.make_key(str(paths.plan_file), f.ref, f.desc)
        f.key = k["key"]
        f.scope = k["scope"]
        if finding_key.covered_by_escalated(f.key, escalated_keys) or f.tag:
            continue
        rec = finding_key.recur(
            str(paths.plan_file), str(paths.cycles_path), f.ref, f.desc, current=(cycle, phase),
        )
        if rec["escalate_candidate"]:
            f.tag = "ESCALATE"
    return findings


def _collapse_codedepth(findings: list[Finding]) -> list[Finding]:
    """SKILL.md: at `boundary_reached`, collapse ALL remaining repo-scoped
    BLOCKING into ONE deferral entry instead of fixing each individually.
    A `REGRESSION` finding is not code detail: it stays blocking (§3.286)
    and reaches dev as itself."""
    repo_findings = [f for f in findings if f.key and f.scope == "repo" and f.tag != "REGRESSION"]
    if not repo_findings:
        return findings
    other = [f for f in findings if f not in repo_findings]
    other.append(Finding(
        ref=None,
        desc="plan<->code reconciliation depth boundary reached -- residual code-level findings deferred to reasona's per-PR review",
        tag="ESCALATE",
    ))
    return other


def _self_decided_warnings(reverted: tuple[str, ...] | list[str]) -> list[str]:
    """One `RunResult.warnings` line per key `_revert_self_decided()`
    already stripped from the plan file -- the eventual report's own
    record that this run's dev role tried to decide on the operator's
    behalf, past `console.report()`'s real-time-only notice."""
    return [
        f"dev wrote decided: on its own for [key: {key}] -- reverted, only the operator decides"
        for key in reverted
    ]


def _record_escalations(st: state_mod.State, escalated_field: str) -> list[str]:
    """The run-state half of `_effective_escalated_keys()`: parses the
    signature out of the dev's `ESCALATED:` RESULT field. `[sig: ...]`, not
    `[key: ...]` -- the dev copies the orchestrator's rendered signature
    (`roles.Finding.line()`) verbatim under its own tag, so a value still
    reported as `[key: ...]` is a stale habit this must not silently accept
    as a signature.

    The SOLE unstamper of this store: every value goes through
    `finding_key.unstamp_key()` on the way IN, so `st.escalated_keys` always
    holds bare keys. A list this state inherited under a foreign or absent
    schema is CLEARED first, before anything new is recorded -- the gate
    (`_effective_escalated_keys()`) already runs before this recorder within
    a cycle, so without the clear, the first post-upgrade escalation would
    re-stamp a state whose list still held pre-upgrade (line-keyed) repo
    keys, and every cycle after would pass the whole list, stale part
    included. Nothing correct is lost: a stale repo key is a shape this
    release can no longer build, and a stale `plan-level`/`PR-<n>` key
    survives in the plan document's own `[sig: ...]` half regardless, which
    `_plan_escalated_keys()` reads fresh every cycle. Returns one warning
    per dev-reported value that fails to unstamp -- `dev` cannot repair run
    state, so this is the operator `WARNING:` channel, never a `check_plan`
    advisory."""
    warnings: list[str] = []
    if st.key_schema != finding_key.KEY_SCHEMA:
        st.escalated_keys = []
    for m in _SIG_TAG.finditer(escalated_field or ""):
        raw = m.group(1).strip()
        key = finding_key.unstamp_key(raw)
        if key is None:
            warnings.append(
                f"dev reported an ESCALATED signature under a foreign or missing key schema ({raw!r}) "
                "-- dropped from run state; the finding behind it will simply re-raise and re-escalate"
            )
            continue
        if key not in st.escalated_keys:
            st.escalated_keys.append(key)
    st.key_schema = finding_key.KEY_SCHEMA
    return warnings


def _restamp_pending_findings(paths: RunPaths, st: state_mod.State) -> list[str]:
    """Recompute every CHECKPOINTED finding's `key` from the `ref`/`desc` it
    still carries -- the other half of loading a snapshot recorded under a
    foreign or absent key schema.

    `st.pending_dev_findings` is a resumed cycle's dev-fix input, and each
    entry carries the key the release that checkpointed it built. Dropping
    `st.escalated_keys` alone leaves that key untouched, and either resumed
    branch below hands it straight to `roles.Finding.line()`, which STAMPS
    it as current -- certifying a string this release can no longer produce,
    which `dev` then copies verbatim into an entry's `[sig: ...]` tag and
    `check_plan` later reads back as a good signature. Recomputing is the
    repair that leaves the rest of the checkpoint intact -- the phase, the
    reviewer context, the `ESCALATE` tag, the fix text, every field the
    `key_schema: str = ""` default exists to preserve -- rather than
    discarding the snapshot to be rid of one stale field.

    A finding checkpointed with NO key keeps none: `_collapse_codedepth()`'s
    own deferral entry is keyless by construction, and minting one for it
    here would render a `[sig: ...]` tag the original cycle never showed.

    A recompute that lands on the repo-scope FALLBACK (`<path>|<signature>`,
    for a checkpointed ref carrying a line rather than a symbol) is named in
    this same warning. `append_cycle()` is the channel that normally reports
    that substitution, and on a `dev_pending` resume it gets no second
    chance to: the review that raised the finding already ran and was
    logged last run. Reporting it here keeps the ONE channel the substitution
    is owed rather than opening a second -- and a generic "N recomputed"
    line would otherwise be the operator's only notice that one of them gave
    up edit-invariance.
    """
    stale = [f for f in st.pending_dev_findings if f.get("key")]
    if not stale:
        return []
    fallbacks = []
    for f in stale:
        k = finding_key.make_key(str(paths.plan_file), f.get("ref"), f.get("desc", ""))
        f["key"] = k["key"]
        f["scope"] = k["scope"]
        if k.get("fallback"):
            fallbacks.append(f.get("desc", "")[:60])
    warning = (
        f"{len(stale)} checkpointed dev-fix finding(s) carried a key from an earlier key schema -- "
        "recomputed against the current one; every other resumed field is unchanged"
    )
    if fallbacks:
        warning += (
            f" -- {len(fallbacks)} of them cite a line instead of a symbol, so their key falls back to "
            "`<path>|<signature>` and loses edit-invariance: " + "; ".join(fallbacks)
        )
    return [warning]


def _load_nb_closed_log(paths: RunPaths) -> list[str]:
    """`RunResult.non_blocking_closed`'s persisted backing store -- a
    missing or corrupt file is "nothing closed yet", the same "no state
    yet" convention `state_mod.load()` itself uses, never raised as an
    error (a resumed run must still be able to proceed)."""
    try:
        data = json.loads(paths.nb_closed_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _save_nb_closed_log(paths: RunPaths, log: list[str]) -> None:
    paths.nb_closed_path.parent.mkdir(parents=True, exist_ok=True)
    paths.nb_closed_path.write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")


def _record_non_blocking_closed(paths: RunPaths, sink: list[str], non_blocking_closed: str, cycle: int) -> None:
    """report.py's own answer to "was any of `state.unaddressed_non_blocking`
    actually addressed" -- that accumulation is untouched by this cycle's
    closure (PR 1 does not touch it), so this is the only place the fact of
    a closure survives to the Report. `sink` is `run()`'s own local
    `nb_closed_log`, threaded into the eventual `RunResult`; persisted to
    `paths.nb_closed_path` on every real append so an INCOMPLETE/ABORT run
    resumed by a LATER `run()` call still reports what an EARLIER
    invocation's cycles closed -- the same lifetime `state.State`'s own
    `state_mod.save()` calls give `state.unaddressed_non_blocking`."""
    if non_blocking_closed == "none":
        return
    sink.append(f"cycle {cycle}: {non_blocking_closed}")
    _save_nb_closed_log(paths, sink)


def _drive_format_gate(
    paths: RunPaths, dev_model: ResolvedModel, cycle: int, *, max_attempts: int,
    from_final_review: bool = False, pass_number: int | None = None,
) -> tuple[dict, tuple[str, ...]]:
    """Bound format-only fixes to `max_attempts` (SKILL.md FORMAT_GATE,
    `refine_plan.format_fixes`) -- and, within EACH attempt, retry a
    dev RESULT FAIL once
    before giving up (SKILL.md "Errors": "Dev returns RESULT FAIL ->
    re-dispatch once; still FAIL -> ABORT" applies to every dev dispatch,
    format-only fixes included). Raises `AbortRun` directly rather than
    returning a boolean -- both failure modes (dev can't apply a fix; the
    gate still fails after `max_attempts`) are hard blockers with no
    further recovery inside this function.

    `from_final_review`/`pass_number` pass straight through to `dev_fix()`
    so a format fix dispatched from the final pass names under that pass's
    own `final-c{pass_number}-dev-...`, right beside the audit that drove
    it -- the same rule `_dev_fix_and_gate()`'s own primary fix already
    follows, rather than falling back to `dev_fix()`'s `"main"` default.

    The second return value is every key `dev_fix()` reverted a
    self-authored `decided:` from across every attempt here -- `dev_fix()`
    already reverted it in the plan file itself; this is only so a caller
    can fold it into the DevResult it eventually hands back."""
    report = format_gate.gate(str(paths.plan_file), str(paths.worktree))
    reverted: list[str] = []
    attempts = 0
    while report["verdict"] != "PASS" and attempts < max_attempts:
        blocking = [Finding(ref=None, desc=v) for v in report.get("violations", [])]
        dr = dev_fix(
            paths=paths, dev_model=dev_model, cycle=cycle, blocking=blocking,
            from_final_review=from_final_review, pass_number=pass_number,
        )
        reverted.extend(dr.self_decided_reverted)
        if dr.result != "PASS":
            dr = dev_fix(
                paths=paths, dev_model=dev_model, cycle=cycle, blocking=blocking,
                from_final_review=from_final_review, pass_number=pass_number,
            )
            reverted.extend(dr.self_decided_reverted)
            if dr.result != "PASS":
                raise AbortRun(f"dev could not apply the format-only fix (CHANGES: {dr.changes})")
        report = format_gate.gate(str(paths.plan_file), str(paths.worktree))
        attempts += 1
    if report["verdict"] != "PASS":
        raise AbortRun(
            f"format gate still failing after {max_attempts} format-only fixes: "
            + "; ".join(report.get("violations", []))
        )
    return report, tuple(reverted)


def _dev_fix_and_gate(
    paths: RunPaths, dev_model: ResolvedModel, cycle: int, blocking: list[Finding], *,
    from_final_review: bool = False, non_blocking: list[str] | None = None,
    pass_number: int | None = None,
) -> DevResult:
    reverted: list[str] = []
    dr = dev_fix(paths=paths, dev_model=dev_model, cycle=cycle, blocking=blocking, from_final_review=from_final_review, non_blocking=non_blocking, pass_number=pass_number)
    reverted.extend(dr.self_decided_reverted)
    if dr.result != "PASS":
        dr = dev_fix(paths=paths, dev_model=dev_model, cycle=cycle, blocking=blocking, from_final_review=from_final_review, non_blocking=non_blocking, pass_number=pass_number)
        reverted.extend(dr.self_decided_reverted)
        if dr.result != "PASS":
            raise AbortRun(f"dev could not apply the fix (CHANGES: {dr.changes})")
    _, format_gate_reverted = _drive_format_gate(
        paths, dev_model, cycle, max_attempts=_limit(paths, "format_fixes"),
        from_final_review=from_final_review, pass_number=pass_number,
    )
    reverted.extend(format_gate_reverted)
    dr.self_decided_reverted = tuple(reverted)
    return dr


def _is_draft_too_empty(plan_file: Path) -> bool:
    text = plan_file.read_text(encoding="utf-8")
    return not text.strip() or ("## PR" not in text and "pr_units" not in text)


def _maybe_consolidate(paths: RunPaths, st: state_mod.State, dev_model: ResolvedModel) -> tuple[str, ...]:
    """SKILL.md "Consolidation on resume": `cycle` outranks a disagreeing
    `consolidated` flag -- a non-zero cycle is positive evidence the pass
    already completed and only the flag write was lost.

    Returns every key `consolidate()`/its format-gate fixes reverted a
    self-authored `decided:` from -- empty when consolidation was skipped
    or added none."""
    if st.consolidated:
        return ()
    if st.cycle > 0:
        st.consolidated = True
        return ()
    dr = consolidate(paths=paths, dev_model=dev_model)
    if dr.result != "PASS":
        raise AbortRun(f"consolidation pass could not be applied (CHANGES: {dr.changes})")
    _, format_gate_reverted = _drive_format_gate(paths, dev_model, 0, max_attempts=_limit(paths, "format_fixes"))
    st.consolidated = True
    st.consolidate_changes = dr.changes
    parsed = parse_plan.parse(str(paths.plan_file))
    if parsed.get("has_manifest"):
        console.report(paths.plan_name, f"consolidation done -- {len(parsed['pr_units'])} PR unit(s) declared")
    return tuple(dr.self_decided_reverted) + format_gate_reverted


def _findings_to_desc_lines(findings: list[Finding]) -> list[str]:
    return [f"{f.ref} — {f.desc}" if f.ref else f.desc for f in findings]


def _has_run_worktree(paths: RunPaths) -> bool:
    """Whether `setup()` actually established a run worktree this run --
    NOT simply `paths.is_git_repo`, which stays true even when `setup()`'s
    `ensure_run_worktree()` call failed and fell back to running in place
    (its own docstring). That fallback never mutates `paths.worktree` away
    from its `paths_for()` default of `paths.repo_root`, so comparing the
    two tells the two cases apart where `is_git_repo` alone cannot."""
    return paths.worktree != paths.repo_root


def _kept_worktree_path(paths: RunPaths) -> Path | None:
    """`RunResult.worktree_path` for every non-CONVERGED outcome -- `None`
    when no run worktree exists (a non-git target, or `setup()`'s own
    creation-failure fallback), else `paths.worktree`, which by this point
    in `run()` is always the run worktree itself: only the CONVERGED path
    ever removes it and resets `paths.worktree` back."""
    return paths.worktree if _has_run_worktree(paths) else None


def _finish_converged(paths: RunPaths) -> list[str]:
    """`plan-delivery` (decided (i)): copy the finished document back over
    `paths.operator_plan_file` and remove the run worktree -- the
    observable result is then what it is today, and `reasona pr-plan`
    needs no change (`docs/plans/02-plan-document-ship.md` defines every
    one of its steps against the target repository's own checkout).
    `paths.plan_file` is reset to `operator_plan_file` afterwards so
    `report.py`'s rendering of THIS `RunResult` reads the finished file,
    not a path inside a worktree this call just removed.

    A no-op whenever no run worktree exists (a non-git target, or a
    creation-failure fallback -- `_has_run_worktree()`) -- `paths.plan_file`
    already IS `paths.operator_plan_file` there (`setup()` never redirected
    it), so the dev's edits already landed directly on the operator's own
    file, same as before this PR. Guarding on that rather than
    `paths.is_git_repo` alone matters: with the fallback, the two paths are
    the SAME file, and `shutil.copy()` raises `SameFileError` on a copy
    whose source and destination are identical.

    Backs up whatever is CURRENTLY at `operator_plan_file` to
    `operator.pre-copyback.md` under `paths.rundir`, immediately before
    overwriting it: `setup()` checks the operator's file once, when a run
    starts, so an edit made while the run goes is still overwritten here --
    and stays recoverable from this file, not just from `draft.orig.md`'s
    before-the-FIRST-run baseline. Called from inside `run()`'s own
    `try`/`except AbortRun` block, so an `OSError` here (the worktree's
    plan file vanished, the operator's file went read-only, disk full)
    raises `AbortRun` rather than propagating out of `run()` uncaught --
    the same disposition `setup()`'s own worktree-creation failure gets."""
    if not _has_run_worktree(paths):
        return []

    # BEFORE the copy, and that order is the whole reason this call sits
    # here rather than after it: `fast_forward_base()` refuses a checked-out
    # base with a dirty tree, and the copy below is what makes it dirty.
    #
    # The document was authored and reviewed against `origin/<base>`
    # (`RUN_WORKTREE_BASE`), and is about to be delivered into a checkout
    # that may be behind it -- leaving the operator reading a plan written
    # against code their working tree does not have. `run-plan` and
    # `ship-plan` close that gap after they merge; this is the same close
    # for the command that delivers by copying instead. Best-effort, and
    # never a reason to withhold the deliverable: a refusal is reported so
    # the operator knows which tree they are reading the plan against.
    warnings: list[str] = []
    synced, sync_detail = final_phase.fast_forward_base(paths.repo_root)
    if not synced:
        warnings.append(
            f"the finished plan is written against origin/main, and this checkout was not "
            f"advanced to it: {sync_detail}"
        )

    try:
        revision = paths.plan_file.read_text(encoding="utf-8")
        revision, absorbed = _absorb_main_revision(paths, revision)
        if absorbed:
            warnings.append(absorbed)
        if paths.operator_plan_file.is_file():
            shutil.copy(paths.operator_plan_file, paths.rundir / "operator.pre-copyback.md")
            _record_operator(paths, "refine-plan-pre-copyback", paths.operator_plan_file.read_text(encoding="utf-8"))
            # The revision replaces the operator's file whole. A decision
            # the operator wrote there while the run went, with no dev
            # dispatch after it to carry it over, would go with it (62-1-dev,
            # project-e plan 62-1) -- put every one back first.
            revision, restored = open_decisions.restore_operator_decisions(
                paths.operator_plan_file.read_text(encoding="utf-8"), revision,
            )
            if restored:
                warnings.append(
                    f"kept the operator's decision for [key: {'], [key: '.join(restored)}] "
                    "that the run's revision did not carry"
                )
        plan_doc.rewrite(paths.operator_plan_file, revision)
        worktree.remove_run_worktree(paths.workdir, paths.plan_name, segment=worktree.RunSegment.REFINE)
    except OSError as exc:
        raise AbortRun(
            f"converged, but could not deliver the result to {paths.operator_plan_file} "
            f"(the finished document is still safe in the run worktree at {paths.worktree}): {exc}"
        ) from exc
    paths.plan_file = paths.operator_plan_file
    return warnings


def _absorb_main_revision(paths: RunPaths, revision: str) -> tuple[str, str]:
    """`revision` with what `origin/main` changed in the plan since the run
    worktree was cut, and a line saying so; `(revision, "")` when main left
    the plan alone.

    The copy-back above has just advanced the checkout to `origin/main`, and
    the revision was written against the older base. Written over a plan a
    PR unit revised meanwhile, it reverts that revision against a HEAD that
    already matches main, so ship-plan's own base check sees nothing to
    absorb and ships the revert (66-plan; plan 56 #1572's loss).

    Raises `AbortRun` when the two changed the same place, or main added the
    plan during the run: which one is meant is the operator's to decide, and
    the finished document stays in the run worktree."""
    rel = paths.operator_plan_file.resolve().relative_to(paths.repo_root.resolve()).as_posix()
    code, head, _ = _shell.run(["git", "rev-parse", "HEAD"], paths.worktree, timeout=30)
    if code != 0:
        return revision, ""
    code, start, _ = _shell.run(["git", "merge-base", head.strip(), RUN_WORKTREE_BASE], paths.repo_root, timeout=30)
    if code != 0:
        return revision, ""

    at_start = plan_doc.blob_bytes(paths.repo_root, start.strip(), rel)
    on_main = plan_doc.blob_bytes(paths.repo_root, RUN_WORKTREE_BASE, rel)
    if on_main is None or on_main == at_start:
        return revision, ""
    keep = f"the finished document is still in the run worktree at {paths.worktree}"
    if at_start is None:
        raise AbortRun(f"converged, but {RUN_WORKTREE_BASE} added {rel} while the run went -- {keep}; reconcile the two by hand")

    merged, why = plan_doc.merge_revision(
        revision.encode("utf-8"), at_start, on_main,
        labels=(f"{rel} (this run)", f"{rel} (run start)", f"{RUN_WORKTREE_BASE} (revised since)"),
    )
    if merged is None:
        raise AbortRun(
            f"converged, but {RUN_WORKTREE_BASE} revised {rel} while the run went and the two do not merge "
            f"({why}) -- {keep}; merge {RUN_WORKTREE_BASE}'s revision into it by hand"
        )
    return merged.decode("utf-8"), f"merged the revision {RUN_WORKTREE_BASE} made to {rel} during the run into the finished plan"


def _profile_gap(paths: RunPaths) -> str | None:
    """Why this run's profile cannot drive it, or None. A profile is never
    completed from another one's files (`prompt_profile.resolve()`), so a
    role it lacks is found here rather than at the stage that needs it,
    cycles into a run."""
    try:
        for role in prompt_profile.ROLES:
            prompt_profile.resolve(role, workdir=paths.workdir, profile=paths.profile)
    except RuntimeError as exc:
        return str(exc)
    return None


def run(
    plan_file: str | Path, *, workdir: str | Path,
    dev_flag: str | None = None, review_flags: list[str] | None = None, final_audit_flag: str | None = None,
    max_cycles: int | None = None, restart: bool = False, profile_flag: str | None = None,
) -> RunResult:
    """`max_cycles` PINS the convergence-loop cap for this whole run --
    `--max-cycles`, given explicitly. Left `None` (the flag omitted, the
    ordinary case), the cap is `refine_plan.cycles` re-resolved at the
    top of EVERY cycle, so an operator watching a run that is converging
    but about to run out raises it in `reasona.yml` and the run keeps
    going, instead of the raise reaching only the next launch. That is the
    same liveness every other `refine_plan` key has. A flag is fixed for the
    life of the process, so it can only ever be the pin, never the live
    value -- see `config_file.resolve_limit()`."""
    result_kwargs = dict(
        dev_flag=dev_flag, review_flags=review_flags, final_audit_flag=final_audit_flag, max_cycles=max_cycles,
        profile_flag=profile_flag,
    )

    plan_path_check = Path(plan_file)
    if not plan_path_check.is_file():
        return RunResult(outcome="ABORT", cycles=0, reason=f"plan file not found: {plan_path_check}", **result_kwargs)

    resolved = model_config.resolve_all(dev_flag=dev_flag, review_flags=review_flags, final_audit_flag=final_audit_flag, workdir=workdir)
    dev_model, reviewers, final_model = resolved["dev"], resolved["review_all"], resolved["final_audit"]

    paths = paths_for(plan_file, workdir)
    paths.profile = prompt_profile.resolve_profile_name(
        flag=profile_flag, project_cfg=config_file.load_project(paths.workdir), global_cfg=config_file.load_global(),
    )
    if (gap := _profile_gap(paths)) is not None:
        return RunResult(outcome="ABORT", cycles=0, reason=gap, warnings=resolved["warnings"], paths=paths, **result_kwargs)

    clear_warnings: list[str] = []
    if restart:
        clear_warnings = clear_run(paths)

    # Checked against `operator_plan_file`, and BEFORE `setup()` ever runs:
    # an empty draft never gets a run worktree created for it in the first
    # place, since there is no partial revision worth keeping behind an
    # ABORT this early. Checking `paths.plan_file` AFTER `setup()` instead
    # would create the worktree first regardless, and once the operator
    # fixes their own draft and re-runs, `setup()`'s own `existed` branch
    # never reseeds it -- the SAME abort would repeat forever against that
    # first (empty) worktree copy no matter what the operator's file now says.
    if _is_draft_too_empty(paths.operator_plan_file):
        return RunResult(
            outcome="ABORT", cycles=0, reason="draft too empty to review (no PRs and no discernible intent)",
            warnings=resolved["warnings"] + clear_warnings, paths=paths, **result_kwargs,
        )

    try:
        setup_warnings = setup(paths)
    except AbortRun as e:
        console.report(paths.plan_name, f"ABORT -- {str(e)[:160]}")
        prior = state_mod.load(paths.state_path)
        return RunResult(
            outcome="ABORT", cycles=prior.cycle if prior else 0, reason=str(e),
            warnings=resolved["warnings"] + clear_warnings, paths=paths,
            worktree_path=_kept_worktree_path(paths), **result_kwargs,
        )
    cap = _cycle_cap(paths, max_cycles)
    _write_run_meta(paths, cap)
    plan_size = paths.operator_plan_file.stat().st_size if paths.operator_plan_file.is_file() else 0
    console.report(
        paths.plan_name,
        f"{'run worktree ready' if _has_run_worktree(paths) else 'setup complete'} -- "
        f"plan={paths.operator_plan_file} ({plan_size}B), repo_root={paths.repo_root}, "
        f"worktree={paths.worktree}, pid={os.getpid()}, max_cycles={cap}",
    )

    # `key_schema` passed explicitly on a genuinely NEW `State` -- this run
    # never wrote `escalated_keys` under any other schema, so "new run under
    # this release" must never be spelled the same way `state_mod.load()`
    # spells "snapshot from before this field" (the `""` default).
    st = state_mod.load(paths.state_path) or state_mod.State(
        plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=cap,
        key_schema=finding_key.KEY_SCHEMA,
    )
    # Whatever a prior invocation persisted is never authoritative: this
    # call's own `--max-cycles`, or `refine_plan.cycles` as it reads RIGHT NOW,
    # is. Re-assigned at the top of every cycle below for the same reason.
    st.max_cycles = cap
    if not st.reviewer_prior:
        st.reviewer_prior = [None] * len(reviewers)
    run_warnings = list(resolved["warnings"]) + clear_warnings + setup_warnings
    if st.key_schema != finding_key.KEY_SCHEMA:
        # Both consequences of a resumed snapshot from another schema, read
        # ONCE here rather than per cycle: `_record_escalations()` clears and
        # re-stamps `st.key_schema` on the very first dev fix this run makes,
        # so the mismatch can only ever be true before that -- and the
        # recompute below has to land before EITHER resumed dev-fix branch
        # renders a checkpointed finding.
        if st.escalated_keys:
            run_warnings.append(
                f"state.json's escalated_keys were recorded under key schema {st.key_schema or '(none)'!r}, "
                f"not the current {finding_key.KEY_SCHEMA!r} -- dropped; the finding(s) behind them will "
                "simply re-raise and re-escalate"
            )
        run_warnings += _restamp_pending_findings(paths, st)
    nb_closed_log = _load_nb_closed_log(paths)

    try:
        # Setup: one format-only fix before the first REVIEW_ALL, only when
        # the draft itself starts non-compliant (SKILL.md "Setup (once)").
        if st.cycle == 0 and not st.consolidated:
            report = format_gate.gate(str(paths.plan_file), str(paths.worktree))
            if report["verdict"] != "PASS":
                dev_fix(paths=paths, dev_model=dev_model, cycle=0, blocking=[Finding(ref=None, desc=v) for v in report.get("violations", [])])

        run_warnings.extend(_self_decided_warnings(_maybe_consolidate(paths, st, dev_model)))
        state_mod.save(st, paths.state_path)

        while True:
            # A plain `reasona stop` (§3.387) ends the run here, between two
            # cycles: the previous one already checkpointed, so a plain re-run
            # resumes from it. The marker is removed with it -- left behind,
            # it would stop the plan's next run-plan at its first boundary.
            # `--drain`/`--after-pr` act at run-plan's unit boundary alone.
            if ledger.halts_in_flight(ledger.stop_requested(paths.workdir, paths.plan_name)):
                ledger.clear_stop(paths.workdir, paths.plan_name)
                state_mod.save(st, paths.state_path)
                console.report(paths.plan_name, f"STOPPED -- `reasona stop` honored before cycle {st.cycle}; a plain re-run resumes here")
                return RunResult(
                    outcome="STOPPED", cycles=st.cycle, final_verdict=st.verdict or None,
                    reason=f"`reasona stop` honored before cycle {st.cycle}",
                    remaining_blocking=st.last_blocking, warnings=run_warnings,
                    non_blocking_closed=nb_closed_log, paths=paths,
                    worktree_path=_kept_worktree_path(paths), **result_kwargs,
                )
            # Re-resolved per cycle, not once at entry -- see `run()`'s own
            # docstring. `st.max_cycles` is re-assigned rather than merely
            # compared so the dashboard and the INCOMPLETE reason below
            # both report the cap this run is ACTUALLY bounded by.
            st.max_cycles = _cycle_cap(paths, max_cycles)
            if st.cycle >= st.max_cycles:
                break
            # `plan-models:` too, so a role moved to another model mid-run
            # takes it from this cycle on. A reviewer added or removed
            # starts or drops its own prior verdict.
            resolved = model_config.resolve_all(dev_flag=dev_flag, review_flags=review_flags, final_audit_flag=final_audit_flag, workdir=workdir)
            dev_model, reviewers, final_model = resolved["dev"], resolved["review_all"], resolved["final_audit"]
            st.reviewer_prior = (st.reviewer_prior + [None] * len(reviewers))[:len(reviewers)]
            if st.phase == "review":
                # `reviewer_non_blocking` is kept SEPARATE from the demoted
                # union below -- PR 1 item 1 names the list threaded into
                # `dev_fix()` exactly as `{item for r in
                # review.reviewer_results for item in r.non_blocking}`, never
                # including code-scope-demoted findings: those are repo-scope
                # BLOCKING items the codedepth boundary demoted for policy
                # reasons of its own (and, once `boundary_reached` fires, are
                # fed back into `blocking` itself below), not free-standing
                # suggestions a dev can take-or-leave in the same pass the
                # way a reviewer's own NON_BLOCKING is. Stays empty on a
                # `dev_pending` resume -- there is no `review` object to draw
                # it from, the same as any other resume-vs-fresh-dispatch gap.
                reviewer_non_blocking: set[str] = set()
                if st.dev_pending:
                    # Resumed after a kill mid dev_fix -- the review that
                    # produced this cycle's blocking set already ran (and is
                    # already in `cycles.jsonl`); re-dispatching it would
                    # just burn reviewer tokens for the same verdict. Jump
                    # straight to dev_fix with the findings checkpointed
                    # just before it was first dispatched.
                    blocking = [Finding(**f) for f in st.pending_dev_findings]
                    console.report(paths.plan_name, f"resuming cycle {st.cycle}: dev fix pending from an earlier run (review already recorded)")
                else:
                    console.report(paths.plan_name, f"dispatching review cycle {st.cycle} ({len(reviewers)} reviewer(s))...")
                    escalated_keys = _effective_escalated_keys(paths, st)
                    review = review_all(
                        paths=paths, reviewers=reviewers, cycle=st.cycle,
                        prior=st.reviewer_prior, escalated_keys=escalated_keys, dev_changes=st.dev_last_changes or None,
                    )
                    run_warnings.extend(review.warnings)
                    non_blocking_count = sum(len(r.non_blocking) for r in review.reviewer_results)
                    console.report(
                        paths.plan_name,
                        f"review cycle {st.cycle} verdict: {review.verdict} "
                        f"(BLOCKING {len(review.blocking) + len(review.demoted)}, NON_BLOCKING {non_blocking_count})",
                    )
                    # PR 6: persisted (not just carried on `ReviewAllResult`) so
                    # a resumed run does not lose it -- report.py's outcome line
                    # reads this straight from `state.json`.
                    st.reviewers_answered = len(review.answered_indices)
                    st.reviewers_configured = len(reviewers)
                    st.reviewers_left_out += [
                        f"cycle {st.cycle}: reviewer {i} ({_spec(reviewers[i])})" for i in review.left_out_indices
                    ]
                    # An INCONCLUSIVE reviewer this cycle keeps its LAST real
                    # prior rather than being overwritten with
                    # `parse_review_result()`'s "FAIL, no blocking" fallback --
                    # that reviewer will simply be re-dispatched next cycle, and
                    # a stale-but-real prior is more useful to its confirm+
                    # regression prompt than a synthetic empty one.
                    answered_idx = set(review.answered_indices)
                    st.reviewer_prior = [
                        {"verdict": r.verdict, "blocking": r.blocking} if i in answered_idx
                        else (st.reviewer_prior[i] if i < len(st.reviewer_prior) else None)
                        for i, r in enumerate(review.reviewer_results)
                    ]
                    st.total_blocking_raised += len(review.blocking) + len(review.demoted)
                    # B-6/F: accumulate, never overwrite -- reviewer NON_BLOCKING
                    # suggestions AND code-scope-demoted findings both belong in
                    # the Report's "Unaddressed NON_BLOCKING" section.
                    reviewer_non_blocking = {item for r in review.reviewer_results for item in r.non_blocking}
                    new_non_blocking = reviewer_non_blocking | {f"{f.ref} — {f.desc} (code-scope demoted)" if f.ref else f"{f.desc} (code-scope demoted)" for f in review.demoted}
                    st.unaddressed_non_blocking = sorted(set(st.unaddressed_non_blocking) | new_non_blocking)
                    st.verdict = review.verdict
                    if review.verdict == "PASS":
                        st.phase = "final"
                        state_mod.save(st, paths.state_path)
                        console.report(paths.plan_name, "review PASS -- entering final-audit phase")
                        continue

                    blocking = _tag_recurrence(paths, review.blocking, escalated_keys, cycle=st.cycle, phase="review")
                    if review.codedepth.get("boundary_reached") and not st.codedepth_deferred:
                        # demoted repo-scope findings were dropped from `blocking`
                        # already (`kept` excludes them) -- feed them back in so
                        # the collapse below actually has repo-scope findings to
                        # fold into the single deferral entry (A-2).
                        blocking = _collapse_codedepth(blocking + review.demoted)
                        st.codedepth_deferred = True
                    st.last_blocking = _findings_to_desc_lines(blocking)
                    current_keys = {f.key for f in blocking if f.key}
                    if (
                        st.last_fix_plan_unchanged
                        and current_keys
                        and current_keys <= set(st.last_fix_keys)
                        and all(
                            f.scope == "decision" or (f.key is not None and finding_key.covered_by_escalated(f.key, escalated_keys))
                            for f in blocking
                        )
                    ):
                        # project-e plan 61 (2026-09-18, 61-dev's report): cycles
                        # 4-8 re-dispatched dev on the SAME two BLOCKING
                        # entries five times running -- both were `decision`
                        # scope (an Open decision only `decided:` resolves),
                        # and the reviewer said outright, cycle after cycle,
                        # "plan 편집으로 더 수렴하지 않습니다." `run-plan` already
                        # refuses to repeat a fix cycle that left its own
                        # tree unmoved (`cycle_gate.py`'s "no new commit"
                        # branch); this is that same refusal for `refine-plan`,
                        # where the tree is the plan file itself. `current_keys
                        # <= last_fix_keys` is what tells a genuinely stuck
                        # recurrence apart from a brand-new decision-scope
                        # finding dev has not even had one cycle to escalate
                        # yet (a NEW key is never a SUBSET of the prior set).
                        state_mod.save(st, paths.state_path)
                        console.report(
                            paths.plan_name,
                            f"BLOCKED -- review cycle {st.cycle}'s BLOCKING is entirely a human "
                            "decision, and the previous fix cycle made no plan edit -- dispatching "
                            "another fix would repeat the same no-op",
                        )
                        return RunResult(
                            outcome="BLOCKED", cycles=st.cycle, final_verdict=st.verdict,
                            reason="every remaining BLOCKING finding needs a human decision, and "
                            "the previous fix made no plan edit",
                            remaining_blocking=st.last_blocking, warnings=run_warnings,
                            non_blocking_closed=nb_closed_log, paths=paths,
                            worktree_path=_kept_worktree_path(paths), **result_kwargs,
                        )
                    # Checkpoint the verdict BEFORE dev_fix starts -- see
                    # `State.dev_pending`'s own docstring.
                    st.dev_pending = True
                    st.pending_dev_findings = [asdict(f) for f in blocking]
                    st.last_fix_keys = sorted(current_keys)
                    state_mod.save(st, paths.state_path)

                blocking_with_advisories = blocking + _advisory_findings(paths)
                console.report(paths.plan_name, f"dispatching dev fix for {len(blocking_with_advisories)} finding(s) (cycle {st.cycle})...")
                dr = _dev_fix_and_gate(paths, dev_model, st.cycle, blocking_with_advisories, non_blocking=sorted(reviewer_non_blocking))
                run_warnings.extend(_record_escalations(st, dr.escalated))
                run_warnings.extend(_self_decided_warnings(dr.self_decided_reverted))
                _record_non_blocking_closed(paths, nb_closed_log, dr.non_blocking_closed, st.cycle)
                st.dev_last_changes = dr.changes
                st.last_fix_plan_unchanged = dr.plan_unchanged
                st.cycle += 1
                st.dev_pending = False
                st.pending_dev_findings = []
                state_mod.save(st, paths.state_path)
                console.report(paths.plan_name, f"review cycle {st.cycle} checkpointed" + (" (escalated)" if dr.escalated else ""))
            else:  # phase == "final"
                if st.dev_pending:
                    blocking = [Finding(**f) for f in st.pending_dev_findings]
                    console.report(paths.plan_name, f"resuming final-audit pass {st.final_pass}: dev fix pending from an earlier run (audit already recorded)")
                else:
                    st.final_pass += 1
                    console.report(paths.plan_name, f"dispatching final-audit pass {st.final_pass}...")
                    prior = ReviewResult(verdict=st.final_last_verdict, blocking=st.final_last_blocking) if st.final_last_verdict else None
                    fr, final_warnings = final_review(paths=paths, final_model=final_model, pass_number=st.final_pass, prior=prior, dev_changes=st.dev_last_changes or None)
                    run_warnings.extend(final_warnings)
                    st.final_last_verdict = fr.verdict
                    st.final_last_blocking = fr.blocking
                    st.verdict = fr.verdict
                    console.report(
                        paths.plan_name,
                        f"final-audit pass {st.final_pass} verdict: {fr.verdict} (BLOCKING {len(fr.blocking)})",
                    )
                    if fr.verdict == "PASS":
                        state_mod.save(st, paths.state_path)
                        run_warnings.extend(_finish_converged(paths))
                        console.report(paths.plan_name, "converged -- plan copied back to the operator's file")
                        return RunResult(
                            outcome="CONVERGED", cycles=st.cycle, final_verdict="PASS", warnings=run_warnings,
                            non_blocking_closed=nb_closed_log, paths=paths,
                            decision_audit=plan_history.audit(
                                paths.workdir, paths.plan_name, plan_history.REFINE_PLAN_CONVERGED,
                                paths.operator_plan_file.read_text(encoding="utf-8"),
                            ),
                            **result_kwargs,
                        )

                    escalated_keys = _effective_escalated_keys(paths, st)
                    parsed = [_parse_finding(b, None) for b in fr.blocking]
                    st.total_blocking_raised += len(parsed)
                    blocking = _tag_recurrence(paths, parsed, escalated_keys, cycle=st.final_pass, phase="final")
                    st.last_blocking = _findings_to_desc_lines(blocking)
                    # Checkpoint the verdict BEFORE dev_fix starts -- same
                    # rationale as the review-phase branch above.
                    st.dev_pending = True
                    st.pending_dev_findings = [asdict(f) for f in blocking]
                    state_mod.save(st, paths.state_path)

                blocking_with_advisories = blocking + _advisory_findings(paths)
                console.report(paths.plan_name, f"dispatching dev fix for {len(blocking_with_advisories)} finding(s) (final-audit pass {st.final_pass})...")
                dr = _dev_fix_and_gate(
                    paths, dev_model, st.cycle, blocking_with_advisories,
                    from_final_review=True, pass_number=st.final_pass,
                )
                run_warnings.extend(_record_escalations(st, dr.escalated))
                run_warnings.extend(_self_decided_warnings(dr.self_decided_reverted))
                _record_non_blocking_closed(paths, nb_closed_log, dr.non_blocking_closed, st.cycle)
                st.dev_last_changes = dr.changes
                st.last_fix_plan_unchanged = dr.plan_unchanged
                st.cycle += 1
                st.dev_pending = False
                st.pending_dev_findings = []
                if dr.scope == "substantive":
                    st.phase = "review"
                    console.report(paths.plan_name, "substantive fix during final-audit -- back to review phase")
                # mechanical (or n/a) -> stays "final": re-invoke on the
                # SAME pass counter's own confirm+regression mode, skipping
                # the review phase entirely (SKILL.md FINAL_REVIEW).
                state_mod.save(st, paths.state_path)

        console.report(paths.plan_name, f"INCOMPLETE -- max_cycles ({st.max_cycles}) exhausted while still {st.verdict or 'FAIL'}")
        return RunResult(
            outcome="INCOMPLETE", cycles=st.cycle, final_verdict=st.verdict or None,
            remaining_blocking=st.last_blocking, reason=f"max_cycles ({st.max_cycles}) exhausted while still {st.verdict or 'FAIL'}",
            warnings=run_warnings, non_blocking_closed=nb_closed_log, paths=paths,
            worktree_path=_kept_worktree_path(paths), **result_kwargs,
        )
    except AbortRun as e:
        state_mod.save(st, paths.state_path)
        console.report(paths.plan_name, f"ABORT -- {str(e)[:160]}")
        return RunResult(
            outcome="ABORT", cycles=st.cycle, reason=str(e), remaining_blocking=st.last_blocking,
            warnings=run_warnings, non_blocking_closed=nb_closed_log, paths=paths,
            worktree_path=_kept_worktree_path(paths), **result_kwargs,
        )
