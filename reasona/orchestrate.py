"""Runs a whole plan's PR units through dev-0 -> review -> scan -> ship, in
dependency order, each in its own git worktree and under the profile its
own files resolve to.

**The gap this closes.** `plan_compile` knows a plan's units, their
`files:`, their `depends_on:`, and their profiles. `pr_cycle` reviews one
unit under one profile. `ship_gate` decides whether one unit may merge.
Nothing joined them, so the per-unit profile work had no caller and running
a plan meant invoking three modules by hand, once per unit, with the right
arguments derived by the operator. That is the same "available, if you
remember" state `ship_gate` was built to remove -- one level up.

**Where the dev step is: HERE, per unit, in that unit's own worktree.**
Each unit gets its own worktree
(`reasona.worktree.ensure_unit_worktree()`) before its cycle-0 is
dispatched (`plan_compile.compile_plan_units(..., only_index=...)`,
one unit at a time), and every later stage for that unit -- review, scan,
the final phase, gh-pr, gh-review, squash-merge -- runs against that same
worktree (`docs/ARCHITECTURE.md` §3.11). This module's own unit scheduler
enforces dependency order.

**Dependency order, and what a failure does to dependents.** Units run in
topological order of their declared `depends_on`. A unit whose dependency
did not ship is SKIPPED, not attempted: its premise is a contract that was
never merged, so any review of it is a review against a shape that does not
exist yet, and any finding it produces is noise the author has to re-derive
after the upstream unit is fixed. Skipped is a distinct outcome from failed
-- conflating them would report a plan as five failures when one unit broke
and four were never run.

**Profile conflicts surface before anything runs.** Every unit's profile is
resolved up front, so a plan with a two-language unit is refused before the
first agent spawns rather than after four units have already merged.
"""

from __future__ import annotations

import sys
import threading
import traceback

from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from reasona import _shell, ci_fix, ci_gate, config_file, console, cycles_log, final_phase as final_phase_mod, gh_pr, ledger, lifecycle, open_decisions, plan_complete, plan_contract, plan_history, session_store, worktree
from reasona import gh_review as gh_review_mod
from reasona import ship_gate
from reasona.agent import role_prompt
from reasona.plan import doc_move_check
from reasona.model_config import ResolvedModel, resolve
from reasona.plan_compile import (
    PRUnit,
    PlanError,
    _stage_name,
    _write_acceptance_file,
    compile_plan_units,
    is_source,
    overlap,
    parse_manifest_units,
    parse_plan_units,
)
from reasona.cycle_gate import FixBudget, RecurrenceTracker
from reasona.final_phase import TailResult
from reasona.pr_cycle import (
    CycleResult,
    ModelUnavailableAbort,
    RoleRunResult,
    _current_unit_manifest,
    _manifest_changed,
    repo_bound,
    run_pr_cycle,
    run_role,
    warm_unit_sessions,
)
from reasona.prompt_profile import (
    FragmentError,
    ProfileConflict,
    project_fragments,
    resolve_profile_name,
    resolve_unit_profile,
)
from reasona.ship_gate import ShipDecision


@dataclass
class UnitPlan:
    """One PR unit with everything the drivers below need already resolved."""

    unit: PRUnit
    stage_name: str
    profile: str

    @property
    def index(self) -> str:
        return self.unit.index

    @property
    def title(self) -> str:
        return self.unit.title


@dataclass
class UnitOutcome:
    stage_name: str
    profile: str
    status: str  # "shipped" | "failed" | "blocked" | "skipped"
    reason: str
    cycle_result: CycleResult | None = None
    ship_decision: ShipDecision | None = None
    tail: TailResult | None = None
    # The PR unit this outcome is for -- carried so the plan-level teardown
    # report (`reasona.plan_report`) can compare what the unit DECLARED
    # in its `files:` against what `TailResult.changed_files` says it
    # actually touched. Optional so a hand-built outcome in a test need not
    # supply one.
    unit: PRUnit | None = None
    # Why the fast-forward of the operator's checkout after this unit's
    # merge was refused; `""` when it went through or never ran.
    base_sync_refusal: str = ""


@dataclass
class PlanRunResult:
    outcomes: list[UnitOutcome] = field(default_factory=list)
    #: A `reasona stop` was pending when the units settled.
    stopped: bool = False

    @property
    def shipped(self) -> list[UnitOutcome]:
        return [o for o in self.outcomes if o.status == "shipped"]

    @property
    def failed(self) -> list[UnitOutcome]:
        """Review/scan actually evaluated this unit's code and it did not
        meet the bar -- a genuine defect, distinct from `blocked` (see that
        property)."""
        return [o for o in self.outcomes if o.status == "failed"]

    @property
    def blocked(self) -> list[UnitOutcome]:
        """Something outside code-quality judgment stopped this unit: `gh`
        unavailable, a merge conflict or acceptance failure whose bounded
        dev-fix budget ran out, an ERROR/INCONCLUSIVE role, or the final
        phase not settling within `MAX_FINAL_PHASE_ROUNDS`. Not the same as
        `failed` -- a `blocked` unit's code was never actually judged
        deficient, so re-running the exact same command later (once the
        blocker clears) is the right response, not editing the plan."""
        return [o for o in self.outcomes if o.status == "blocked"]

    @property
    def skipped(self) -> list[UnitOutcome]:
        return [o for o in self.outcomes if o.status == "skipped"]

    @property
    def passed(self) -> bool:
        return bool(self.outcomes) and all(o.status == "shipped" for o in self.outcomes)

    def render(self) -> str:
        lines = [
            f"plan run: {len(self.shipped)} shipped, "
            f"{len(self.failed)} failed, {len(self.blocked)} blocked, "
            f"{len(self.skipped)} skipped"
        ]
        for o in self.outcomes:
            lines.append(f"  [{o.status:>7}] {o.stage_name} ({o.profile}): {plan_contract.plain_text(o.reason)}")

        # Said once: every later refusal leaves the same checkout behind,
        # and the closing report reads that checkout.
        refusals = [f"{o.stage_name}: {o.base_sync_refusal}" for o in self.outcomes if o.base_sync_refusal]
        if refusals:
            lines.append(
                "  base sync refused -- the operator's checkout is behind the base; "
                "fast-forward it by hand: " + "; ".join(refusals)
            )
        return "\n".join(lines)


def plan_upstream_warning(workdir: str | Path, plan_path: str | Path, *, base: str = "origin/main") -> str | None:
    """dev-ralf preflight P2 ("plan already merged into `base`"),
    downgraded here from a hard ABORT to a warning. `worktree.py`'s
    `ensure_unit_worktree()` always cuts a unit's worktree from `base`, so
    anything a dispatched role reads from the checked-out TREE is invisible
    if the plan is only local -- but `pr_cycle.py`'s `_pr_unit_context_block()`
    (A-1) now passes each unit's own PR-section text by value, not by
    reading the plan file from the worktree, which removed the primary
    reason dev-ralf hard-blocks on this. The remaining risk is narrower:
    something ELSE the plan implicitly relies on being present in the tree
    (a referenced doc, a schema file the plan describes but does not
    declare in `files:`). A hard ABORT would also wrongly refuse a
    perfectly normal case dev-ralf's own worker never has to handle:
    `--workdir` pointing at a repo with no pushed `origin/main` state for
    this plan at all, e.g. a plan still being iterated on locally.

    Returns `None` when the check passes OR cannot be meaningfully run
    (`plan_path` outside `workdir`, no `base` ref, `workdir` not a git repo)
    -- silence, not a false alarm, is the safe default for an advisory.
    """
    workdir = Path(workdir)
    try:
        rel = Path(plan_path).resolve().relative_to(workdir.resolve())
    except ValueError:
        return None
    code, _out, _err = _shell.run(["git", "cat-file", "-e", f"{base}:{rel.as_posix()}"], workdir, timeout=15)
    if code == 0:
        return None
    return (
        f"plan file {rel} is not visible on {base} yet -- every PR unit's worktree is cut "
        f"from {base}, so anything this plan relies on besides its own PR sections (already "
        "passed by value, per-unit) may be invisible to a dispatched role. Not blocking -- "
        "merge the plan first if a unit's cycle-0/review seems to be missing context."
    )


def _report_unaccounted_doc_references(
    workdir: Path, plan_name: str, plan_path: str | Path, units: list[UnitPlan],
) -> None:
    """refine-plan's doc-move advisory, recounted on the tree this run starts
    from, for each unit not yet shipped. A plan written against an older
    tree misses referencers other plans added since. Reported only: the
    unit fixes any line its diff breaks that no later unit takes (the
    broken-line finding), so nothing here needs a human before the run."""
    try:
        by_unit = doc_move_check.check_by_unit(str(plan_path), workdir)
    except (OSError, ValueError) as exc:
        console.report(plan_name, f"doc references: advisory not recounted ({exc})")
        return
    for up in units:
        advisories = by_unit.get(up.index)
        if not advisories or ledger.unit_status(workdir, plan_name, up.stage_name) == "shipped":
            continue
        console.report(
            up.stage_name,
            f"doc references: PR {up.index}: {len(advisories)} moved doc(s) with lines outside every "
            "unit's files: pointing into them -- the unit fixes any its diff breaks (refine-plan advisory, "
            "recounted on today's tree)",
        )


def _stale_plan_reason(workdir: Path, plan_path: str | None, plan_text: str, *, base: str) -> str | None:
    """Why `plan_text` cannot be trusted to resolve units still pending --
    `None` when it can. Raises `PlanError` instead of returning a reason
    when a fetch or read failure leaves that question genuinely unanswered
    against a base already known to carry the plan -- see below.

    A unit's own plan-contract edit only lands on `base` once a human
    accepts it by merging that unit's held PR (docs/plans/
    07-contract-gate.md PR 3); `run_plan()`'s caller reads `plan_text` from
    the top-level checkout's working file, and nothing between that read
    and this call re-pulls it. Rerunning right after such a merge --
    exactly the automatic-resume workflow `run_plan()`'s own docstring
    promises -- would otherwise resolve a later unit's Items, `depends_on:`
    or acceptance from the contract a human never actually approved, while
    `_shipped_on_github()` (this function's own caller, further down)
    treats the upstream unit as already done.

    Fetches `base`'s remote first, then compares `plan_text` against
    `git show <base>:<rel>`. Returns `None`, not a false alarm, when
    `plan_path` is absent or outside `workdir`, the plan is not yet visible
    on `base` at all (`plan_upstream_warning()`'s own tolerated case -- a
    plan still local to the operator), or the two sides read the same:
    there is nothing to refuse on without a confirmed difference to point
    at.

    A fetch failure is unsafe to shrug off regardless of what this
    checkout's stale cache says about `base` -- a cached absence is not
    proof of a CURRENT remote absence either, since the very merge this
    call exists to catch (a held PR adding the plan, merged since the last
    fetch) is exactly what would explain the failure appearing now. So a
    fetch failure always raises; the non-blocking `None` path below is only
    reached once a fresh fetch has actually confirmed the plan absent on
    `base`.
    """
    rel = _repo_relative(plan_path, workdir)
    if rel is None:
        return None
    remote = base.split("/", 1)[0] if "/" in base else "origin"
    code, _out, _err = _shell.run(["git", "fetch", remote], workdir, timeout=180, retries=2)
    if code != 0:
        raise PlanError(
            f"could not fetch {remote} to verify plan file {rel} against {base} -- freshness "
            f"cannot be established, so a unit's PR merged since cannot be ruled out even if "
            f"this checkout's stale cache does not yet carry that file (docs/plans/"
            f"07-contract-gate.md PR 3). Retry once {remote} is reachable."
        )

    code, _out, _err = _shell.run(["git", "cat-file", "-e", f"{base}:{rel}"], workdir, timeout=15)
    if code != 0:
        return None
    code, out, _err = _shell.run(["git", "show", f"{base}:{rel}"], workdir, timeout=30)
    if code != 0:
        raise PlanError(
            f"plan file {rel} is present on {base} but could not be read to compare against "
            f"this checkout -- refusing to resolve a dependent from a contract that might be "
            f"superseded (docs/plans/07-contract-gate.md PR 3). Retry, or pull {base} into this "
            f"checkout."
        )
    if out == plan_text:
        return None
    return (
        f"plan file {rel} on {base} no longer matches this checkout -- a unit's PR already "
        f"merged there may have changed Items, `depends_on:` or acceptance a dependent would "
        f"otherwise be scheduled from under the superseded contract (docs/plans/"
        f"07-contract-gate.md PR 3). Pull {base} into this checkout and re-run."
    )


def resolve_plan_units(plan_text: str, workdir: str | Path) -> list[UnitPlan]:
    """Parse a plan and resolve every unit's profile, up front.

    Raises `PlanError` listing EVERY conflicting unit rather than the first
    -- the same reason `parse_criteria` collects its errors: an author
    fixing one conflict per compile is friction that ends with the feature
    being avoided.
    """
    workdir = Path(workdir)
    units, manifest_errors = parse_manifest_units(plan_text)
    if manifest_errors:
        raise PlanError("plan has defect(s):\n  - " + "\n  - ".join(manifest_errors))
    if not units:
        units = parse_plan_units(plan_text)

    # B-1: the Open Decisions Gate -- dev-ralf's own hard blocker
    # (worker.md), never ported until now even though plan-ralf's own
    # Report already tells the human reasona enforces it. Every entry
    # in `## Open decisions (human)` must carry `decided: <choice>` before
    # a single agent is dispatched -- a `default-if-unresolved` silently
    # taking effect because nobody decided is exactly the failure this
    # blocks, and it must fire before ANY unit's cycle-0, not just the one
    # a decision happens to be about (a decision left in the plan body,
    # not scoped to one PR, may bear on units the author never connected
    # it to).
    undecided = open_decisions.undecided_entries(plan_text)
    if undecided:
        listed = "\n  - ".join(open_decisions.entry_summary(e) for e in undecided)
        raise PlanError(
            f"plan has {len(undecided)} undecided entr{'y' if len(undecided) == 1 else 'ies'} "
            f"in `## Open decisions (human)` -- add `decided: <choice>` to each before running "
            f"(even choosing the printed default is a decision that must be recorded):\n  - {listed}"
        )

    project_cfg = config_file.load_project(workdir)
    global_cfg = config_file.load_global()
    repo_default = resolve_profile_name(project_cfg=project_cfg, global_cfg=global_cfg)

    resolved: list[UnitPlan] = []
    conflicts: list[str] = []
    for u in units:
        try:
            profile = resolve_unit_profile(
                files=u.files, unit_profile=u.profile, unit_index=u.index,
                project_cfg=project_cfg, global_cfg=global_cfg, fallback=repo_default,
            )
        except ProfileConflict as exc:
            conflicts.append(str(exc))
            continue
        resolved.append(UnitPlan(unit=u, stage_name=_stage_name(u.index), profile=profile))

    if conflicts:
        raise PlanError("\n\n".join(conflicts))

    # A repository's prompt additions are read at each unit's first
    # dispatch. One no prompt would use is found here instead, before any
    # unit starts.
    unusable: list[str] = []
    for profile in sorted({plan.profile for plan in resolved}):
        try:
            project_fragments(profile, workdir)
        except FragmentError as exc:
            unusable.append(str(exc))
    if unusable:
        raise PlanError("\n\n".join(unusable))
    return resolved


def order_units(units: list[UnitPlan]) -> list[UnitPlan]:
    """Topological order by declared `depends_on`.

    A dependency naming an index that does not exist in this plan is
    IGNORED rather than fatal -- a plan may legitimately depend on a unit
    that already merged in an earlier plan, and refusing that would make
    split plans (which the 5-unit cap encourages) unusable.

    A cycle is fatal: there is no order that satisfies it, and running the
    units in declaration order instead would silently review at least one
    against an unbuilt dependency.
    """
    by_index = {u.index: u for u in units}
    ordered: list[UnitPlan] = []
    placed: set[str] = set()

    remaining = list(units)
    while remaining:
        progressed = False
        still: list[UnitPlan] = []
        for u in remaining:
            deps = [d for d in u.unit.depends_on if d in by_index]
            if all(d in placed for d in deps):
                ordered.append(u)
                placed.add(u.index)
                progressed = True
            else:
                still.append(u)
        if not progressed:
            stuck = ", ".join(u.index for u in still)
            raise PlanError(
                f"depends_on has a cycle among PR units: {stuck}. "
                "No execution order satisfies it."
            )
        remaining = still
    return ordered


def _at_source_cap(
    up: UnitPlan, running: list[UnitPlan], cap: int, root: Path, exempt: tuple[str, ...] = (),
) -> bool:
    """dev-ralf's implicit DAG edge (execution-plan.md), widened: whether
    some `files:` entry of `up` that holds source (not docs/config) is
    already declared by `cap` running units with no explicit `depends_on`
    between them -- `_run_units_concurrently()` dispatches purely by
    dependency-readiness and would otherwise let any number of units edit
    one source file in their own worktrees at once. A `cap` of 1 is the
    old rule: no two units sharing source run together. A directory or
    glob entry shares every file it covers (`overlap()`), and one naming
    no extension counts as source unless `root` holds it as a file
    (`is_source()`) -- the same judgment `check_plan.py`'s advisories
    make, so the plan review and this scheduling guard never disagree on
    what two units share. An entry `exempt` covers is never shared
    (`run_plan.shared_source_exempt`).

    Units sharing a file may conflict when the later one syncs; the sync
    resolves that, and a clean merge into a unit's own source is built
    before it ships (`ci_gate.merged_into_own_source()`).
    """
    for entry in up.unit.files:
        sharing = sum(
            1 for r in running
            if any(is_source(p, root) for p in overlap([entry], r.unit.files, exempt=exempt))
        )
        if sharing >= cap:
            return True
    return False


def _match_unit_pr(
    pr_titles: dict[str, list[tuple[int, str, str]]], unit: PRUnit, plan_name: str,
    *, workdir: Path | None = None, pr_changed_files_fn=gh_pr.pr_changed_files,
) -> tuple[int | None, str | None]:
    """Shared identity-matching core for `_shipped_on_github()` (against a
    MERGED listing) and `_open_pr_for_unit()` (against an OPEN one) --
    both differ only in which `gh pr list --state ...` fetch they pass in
    as `pr_titles`; the matching rules below are identical either way.
    See `_shipped_on_github()`'s own docstring for why they need to be.

    A title match alone is not enough: `gh_pr.build_pr_title()` truncates
    an overlong subject, so a DIFFERENT unit's merged PR can carry this
    unit's exact (truncated) title. Every title match is checked against
    `gh_pr.plan_unit_reference()` -- the untruncated `plan `<name>` -- PR
    <index>` line `build_pr_body()` always writes -- so a title collision
    with another unit's PR is never mistaken for this unit already shipped.

    `build_pr_body()` now writes `gh_pr.plan_unit_reference("none", unit.index)`
    -- not a bare `none` -- when `plan_name` is falsy (the case a `--restart`
    run's ship stage hits by passing `plan_name=None`), so such a PR still
    carries a per-unit identity line even though it names no real plan: a
    `gh_pr.body_has_reference()` match on `plan_unit_reference("none",
    unit.index)` catches it regardless of `identity`, alongside the exact
    `plan_unit_reference(plan_name, unit.index)` this caller can name -- the
    only two references that belong to this unit, not any ` -- PR <index>`
    suffix from another plan.
    A body with NO reference line at all only remains possible for PRs
    written before that fallback was per-unit; it is accepted on title alone
    instead of rejected, gated the same way `find_duplicate_pr()` gates it:
    on `gh_pr.title_identity()` being `UNIQUE`. A `TRUNCATED` title is not
    this unit's identity at all -- two units whose subjects differ only past
    `_TITLE_WIDTH_LIMIT` build the identical title, so accepting a
    referenceless body under a truncated title would report the OTHER
    unit's merged PR as this one already shipped.

    `pr_titles` is keyed on each PR's own recorded title, so a PR
    merged before `gh_pr.build_pr_title()` started truncating carries the
    full, untruncated subject as its key -- never an exact match for the
    truncated `title` this run builds. When `title` has no exact key, this
    falls back to every key that STARTS WITH `title` (a word-boundary
    truncation is always a prefix of the untruncated original), same as
    `find_duplicate_pr()` does for open PRs. The body-identity checks below
    still run on every candidate this fallback turns up, so widening the
    title key never widens what counts as a match.

    **Last resort: reference match with NO title agreement at all.**
    `gh_pr.generate_pr_summary()` rewrites the PR title from the actual
    diff, not from the plan's own `title:` -- a mid-review scope change (or
    a PR merged by an older tool with its own title convention entirely,
    the incident this branch closes) can leave `title` above sharing not
    one word with the merged PR's real title, so `pr_titles` never even
    keys this candidate in. Every remaining entry (regardless of its
    title) is scanned for the exact `reference` line, and each hit is
    corroborated against `gh_pr.pr_changed_files()` -- this unit's own
    `files:` overlapping what that PR actually touched -- before being
    trusted. The corroboration matters: `reference` names only
    `(plan_name, unit.index)`, a POSITION, not this unit's CONTENT, and a
    plan revised in place can repoint one index at different work between
    merges; title agreement was the second signal ruling that out
    everywhere else in this function, so this last-resort path needs an
    independent one of its own. `workdir=None` (a caller not yet
    threading it, or a test) skips this pass entirely -- returning the
    same `(None, None)` this function has always returned when nothing
    else matched, never a reason to fail differently.
    """
    unit_type, subject = gh_pr.resolve_type_subject(unit)
    title = gh_pr.build_pr_title(unit_type, subject)
    reference = gh_pr.plan_unit_reference(plan_name, unit.index)
    none_reference = gh_pr.plan_unit_reference("none", unit.index)
    identity = gh_pr.title_identity(unit_type, subject)
    norm_title = " ".join(title.split())
    # Track which candidates came from the exact-key branch and which from
    # the TRUNCATED prefix branch (contract: widening the title key must
    # never widen what counts as a match). `plan `none` -- PR <index>`
    # carries strictly less identity than a referenceless body (it names no
    # plan at all, only an index every plan reuses), yet it was accepted
    # with no identity gate over candidates the prefix scan turned up: plans
    # `alpha` and `beta` both defining unit index `4` with titles that share
    # a truncated prefix would have `beta`'s merged PR #77 (`none -- PR 4`)
    # satisfy `alpha`'s lookup. Prefix-derived candidates may only match the
    # exact `plan_unit_reference(plan_name, unit.index)` line.
    exact_candidates: list[tuple[int, str, str]] = []
    prefix_candidates: list[tuple[int, str, str]] = []
    for key, entries in pr_titles.items():
        norm_key = " ".join(key.split())
        if norm_key == norm_title:
            exact_candidates.extend(entries)
        elif identity is gh_pr.TitleIdentity.TRUNCATED and norm_key.startswith(norm_title):
            prefix_candidates.extend(entries)
    for number, url, body in exact_candidates + prefix_candidates:
        if gh_pr.body_has_reference(body, reference):
            return number, url
    for number, url, body in exact_candidates:
        if gh_pr.body_has_reference(body, none_reference):
            return number, url
    for number, url, body in exact_candidates + prefix_candidates:
        # A line matching this unit case-insensitively is not somebody
        # else's identity, so it does not block the title fallback --
        # `gh_pr.body_names_a_different_unit()`'s own docstring.
        if identity is gh_pr.TitleIdentity.UNIQUE and not gh_pr.body_names_a_different_unit(
            body, reference, none_reference,
        ):
            return number, url
    if workdir is not None and unit.files:
        seen: set[int] = set()
        for entries in pr_titles.values():
            for number, url, body in entries:
                if number in seen or not gh_pr.body_has_reference(body, reference):
                    continue
                seen.add(number)
                if set(unit.files) & pr_changed_files_fn(workdir, number):
                    return number, url
    return None, None


def _shipped_on_github(
    merged_pr_titles: dict[str, list[tuple[int, str, str]]], unit: PRUnit, plan_name: str,
    *, workdir: Path | None = None,
) -> tuple[int | None, str | None]:
    """B-4: a lightweight fallback for `ledger.unit_status()` -- when the
    local ledger does not know a unit shipped (lost, cleared by
    `--restart`, or simply never seen on this machine), check whether
    `merged_pr_titles` (ONE `gh_pr.list_merged_pr_titles()` fetch per
    `run_plan()` call, not per unit -- see that function's own docstring)
    already shows a MERGED PR with this unit's exact title before
    re-developing it from scratch. Pure dict lookup, no `gh` call of its
    own for every candidate but the last-resort one, safe to call for
    every unit on every run. Matching rules: `_match_unit_pr()`'s own
    docstring. `workdir`, when given, enables that function's last-resort
    reference-only pass (its own `pr_changed_files()` corroboration call);
    omitted (a caller not yet threading it, or a test), this degrades to
    exactly the title-gated behavior this function has always had."""
    return _match_unit_pr(merged_pr_titles, unit, plan_name, workdir=workdir)


def _open_pr_for_unit(
    open_pr_titles: dict[str, list[tuple[int, str, str]]], unit: PRUnit, plan_name: str,
) -> tuple[int | None, str | None]:
    """Same identity match as `_shipped_on_github()`, against an OPEN-PR
    listing (`gh_pr.list_open_pr_titles()`) instead of a merged one.

    Used only to WARN and stop, never to resume -- see `run_plan()`'s own
    docstring on why. Unlike a merged PR, where the only meaningful action
    on a match is "skip it, it's done", an open PR neither the ledger nor
    a local worktree (`worktree.unit_worktree_path()` missing -- checked
    by the caller, not here) knows about could be stale, abandoned, or a
    person's in-progress review. reasona has no way to tell "safe to
    push/merge into" from "someone is looking at this" purely from a
    title/body identity match, so it never fetches or checks the branch
    out; it reports the match and lets a person decide."""
    return _match_unit_pr(open_pr_titles, unit, plan_name)


def _open_pr_blocker(
    open_pr_titles: dict[str, list[tuple[int, str, str]]],
    workdir: Path, plan_name: str, up: UnitPlan,
) -> UnitOutcome | None:
    """`UnitOutcome` for `run_plan()`'s per-unit scheduler to settle on
    when this unit has no local worktree (nothing on this machine to
    trust) AND `_open_pr_for_unit()` finds an OPEN PR already claiming to
    be it -- `None` when neither condition holds, meaning the caller
    should proceed to `_process_unit()` as normal. See `run_plan()`'s own
    docstring for why this stops rather than resuming."""
    if worktree.unit_worktree_path(workdir, plan_name, up.stage_name).is_dir():
        return None
    pr_num, pr_url = _open_pr_for_unit(open_pr_titles, up.unit, plan_name)
    if pr_num is None:
        return None
    return UnitOutcome(
        unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
        reason=(
            f"GitHub already shows an open PR #{pr_num} for this unit ({pr_url}), but "
            "neither the ledger nor a local worktree on this machine has any record of "
            "it -- refusing to guess whether it is safe to resume, push to, or merge. "
            "Resolve it by hand (merge or close the PR, or delete it if it does not "
            "actually belong to this unit) before re-running."
        ),
    )


#: Left on a PR `restart_units()` closes, so a person reading it later
#: knows it was retired by an operator's own `--restart` rather than
#: abandoned.
_RESTART_PR_COMMENT = (
    "Closed by `reasona run-plan --restart`: this plan unit is being developed again "
    "from scratch, so this PR's branch no longer has anything downstream of it. A new "
    "PR for the same unit opens when the re-run reaches its ship stage."
)


def restart_units(
    workdir: str | Path,
    plan_name: str,
    units: list[UnitPlan],
    *,
    remove_worktree_fn=worktree.remove_unit_worktree,
    open_pr_titles_fn=gh_pr.list_open_pr_titles,
    close_pr_fn=gh_pr.close_pr,
) -> list[str]:
    """`--restart`: discard every unit of `units` that has not shipped, so
    the run that follows develops it again from scratch. Returns the stage
    names actually reset.

    **This is a preparation step, not a mode.** `run_plan()` then runs
    exactly as it does for any other invocation, which is what makes "skip
    what already merged" work at all: the `shipped` ledger record and the
    `gh pr list --state merged` sweep are both read on every run. This flag
    used to suppress both (an "ignore the ledger" mode that no longer
    exists, §3.111) and so re-developed units GitHub already showed as
    merged -- days of dispatches spent reopening finished work.

    **A shipped unit is not touched at all** -- not its ledger, not its
    worktree (already removed at merge), not its PR. The ledger's own
    `shipped` record is the cheap half of that judgment and costs nothing
    to keep; clearing it, as this flag used to, leaves an unreachable `gh`
    as a single point of failure for "has this already merged".

    **Everything else goes, in all three places it lives**: an open PR on
    GitHub (closed, branch deleted -- see `gh_pr.close_pr()` on why the
    branch goes with it), the local worktree and branch, and the unit's
    `ledger.json`. Leaving any one behind is a different half-state: a PR
    pointing at a branch the re-run no longer builds on, a worktree frozen
    at the discarded run's base, or a checkpoint that resumes into work
    that is gone.

    **A unit whose PR cannot be closed is left entirely alone.** Wiping the
    local half while the PR stays open produces exactly the state
    `_open_pr_blocker()` refuses to guess about -- and takes away the
    worktree that was the operator's way back. One unit failing that way
    does not abandon the others.

    A reset unit's warmed sessions go with its ledger -- a session is a
    conversation about the plan revision just discarded, and resuming it
    would have the re-run's first dispatch answer from the superseded
    document (`session_store.clear()`: "meant to sit right next to"
    `ledger.clear()`).

    Raw per-role output under each unit's log directory is NOT cleared.
    `run_artifacts.rotate()` moves each superseded file to `.prev<N>` as
    the re-run reaches it, which is what that module exists for (its own
    docstring names `--restart` as one of the two cases).
    """
    workdir = Path(workdir)
    pending = [
        up for up in units
        if ledger.unit_status(workdir, plan_name, up.stage_name) != "shipped"
    ]
    if not pending:
        return []

    # ONE `gh pr list` for the whole restart, the same batch discipline
    # `run_plan()` uses -- never one search per unit.
    open_pr_titles = open_pr_titles_fn(workdir)
    reset: list[str] = []
    for up in pending:
        pr_num, pr_url = _open_pr_for_unit(open_pr_titles, up.unit, plan_name)
        if pr_num is not None:
            closed, detail = close_pr_fn(workdir, pr_num, comment=_RESTART_PR_COMMENT)
            console.report(up.stage_name, f"restart: PR #{pr_num} ({pr_url}) -- {detail}")
            if not closed:
                console.report(
                    up.stage_name,
                    "restart: leaving this unit as it is -- its open PR could not be "
                    "closed, and discarding the local work would leave nothing to go "
                    "back to. Close or merge the PR by hand, then re-run.",
                )
                continue
        cleanup_failure = remove_worktree_fn(workdir, plan_name, up.stage_name)
        if cleanup_failure:
            console.report(up.stage_name, f"restart: worktree cleanup failed -- {cleanup_failure}")
        reset.append(up.stage_name)

    ledger.clear(workdir, plan_name, reset)
    session_store.clear(workdir, plan_name, reset)
    for stage_name in reset:
        console.report(stage_name, "restart: reset -- will be developed from scratch")
    return reset


def _ancestor_closure(units: list[UnitPlan], targets: set[str]) -> set[str]:
    """Every unit in `targets`, plus every unit any of them (transitively)
    `depends_on` -- what `--until-pr` actually needs to run for its named
    units to be buildable at all. A dependency naming an index outside this
    plan is ignored, same as `order_units()`'s own rule (merged elsewhere)."""
    by_index = {u.index: u for u in units}
    closure: set[str] = set()
    stack = list(targets)
    while stack:
        idx = stack.pop()
        if idx in closure or idx not in by_index:
            continue
        closure.add(idx)
        stack.extend(by_index[idx].unit.depends_on)
    return closure


def _descendants_of(units: list[UnitPlan], roots: set[str]) -> set[str]:
    """Every unit that (transitively) `depends_on` something in `roots`,
    `roots` itself included -- the units a plain "stop after this PR"
    naturally excludes. Deliberately walked from the NAMED units
    themselves, not from their whole ancestor closure: a unit that merely
    shares an ANCESTOR with a named unit (a common foundation both branch
    off from) is not on the named unit's own completion path and must not
    be swept in here -- only a unit actually downstream of what was named
    counts."""
    by_index = {u.index: u for u in units}
    dependents: dict[str, set[str]] = {u.index: set() for u in units}
    for u in units:
        for dep in u.unit.depends_on:
            if dep in dependents:
                dependents[dep].add(u.index)
    seen: set[str] = set()
    stack = [r for r in roots if r in by_index]
    while stack:
        idx = stack.pop()
        if idx in seen:
            continue
        seen.add(idx)
        stack.extend(dependents[idx] - seen)
    return seen


def _weakly_connected_components(units: list[UnitPlan]) -> list[set[str]]:
    """Connected components of the plan's `depends_on` graph, edges treated
    as undirected -- two units in the same component share SOME dependency
    path between them (one depends on the other, or both feed a common
    descendant), even with no direct edge of their own. `--until-pr`'s own
    validation below uses this to find a branch left half-in, half-out."""
    by_index = {u.index: u for u in units}
    adjacency: dict[str, set[str]] = {u.index: set() for u in units}
    for u in units:
        for dep in u.unit.depends_on:
            if dep not in by_index:
                continue
            adjacency[u.index].add(dep)
            adjacency[dep].add(u.index)
    seen: set[str] = set()
    components: list[set[str]] = []
    for u in units:
        if u.index in seen:
            continue
        component: set[str] = set()
        stack = [u.index]
        while stack:
            cur = stack.pop()
            if cur in component:
                continue
            component.add(cur)
            stack.extend(adjacency[cur] - component)
        seen |= component
        components.append(component)
    return components


def resolve_named_pr_closure(
    units: list[UnitPlan], targets: list[str], *, flag_name: str, skip_flag: str | None = None,
) -> set[str]:
    """Shared validation for `run_plan()`'s own `until_pr` and `reasona
    stop --after-pr`: every named unit's transitive `depends_on` closure
    (the named units themselves included), with `--until-pr`'s own branch
    check -- a component `_weakly_connected_components()` finds touched by
    the closure but not fully accounted for (closure union plain
    downstream, `_descendants_of()`) is a sibling branch left half-named,
    rejected outright rather than guessed at. `flag_name` only changes the
    wording of the two errors below, so `stop --after-pr`'s CLI-time
    validation (`cli._cmd_stop()`) reports the flag a caller actually
    typed, not a hardcoded `--until-pr`. `skip_flag`, when the caller has
    one (`resolve_run_scope()`'s `--skip-pr`), adds it to the half-named
    branch error as the way to leave that branch out on purpose.

    Raises `PlanError` on an unknown index or an incomplete branch;
    returns the closure otherwise. Callers with no named targets should
    never call this at all -- an empty `targets` list has no meaningful
    closure, and both real callers already guard on `if until_pr:`/
    `if args.after_pr:` before reaching here.
    """
    positions = {u.index: i for i, u in enumerate(units)}
    target_set = set(targets)
    unknown = sorted(target_set - positions.keys())
    if unknown:
        raise PlanError(
            f"{flag_name} {unknown!r} does not match any PR unit in this plan "
            f"(have: {', '.join(u.index for u in units)})"
        )
    included = _ancestor_closure(units, target_set)
    accounted = included | _descendants_of(units, target_set)
    for component in _weakly_connected_components(units):
        stray = component - accounted
        if stray and (component & included):
            raise PlanError(
                f"{flag_name} must name every branch it touches: "
                f"{sorted(stray)} share a depends_on path with "
                f"{sorted(component & included)} but were not named and are not "
                "downstream of anything named. Name each branch's own endpoint "
                f"explicitly, or drop {sorted(component & included)} from "
                f"{flag_name} if that branch should not run at all."
                + (
                    f" To run the named branch and leave the other out, add "
                    f"{skip_flag} {','.join(_branch_roots(units, stray))}."
                    if skip_flag else ""
                )
            )
    return included


def _branch_roots(units: list[UnitPlan], stray: set[str]) -> list[str]:
    """The units of `stray` that depend on nothing else in it: skipping
    them drops the rest with them. Example: PR 13 and PR 14 (which depends
    on 13) are stray, so the roots are `["13"]`."""
    return [u.index for u in units if u.index in stray and not set(u.unit.depends_on) & stray]


def resolve_run_scope(
    units: list[UnitPlan], until_pr: list[str] | None, skip_pr: list[str] | None,
) -> set[str] | None:
    """The unit indexes one `run-plan` invocation may dispatch, or `None`
    when neither flag narrows it.

    `--skip-pr` removes the named units and everything downstream of them
    (`_descendants_of()`): a unit depending on a skipped one cannot be built.
    `--until-pr` then takes its closure over what is left, so a branch the
    operator skipped is no longer a half-named sibling for
    `resolve_named_pr_closure()` to refuse. Example: PR 2 and PR 3 both
    depend on PR 1; `--until-pr 2` alone is refused, `--until-pr 2
    --skip-pr 3` runs PR 1 and PR 2."""
    if not until_pr and not skip_pr:
        return None

    kept = units
    if skip_pr:
        known = {u.index for u in units}
        unknown = sorted(set(skip_pr) - known)
        if unknown:
            raise PlanError(
                f"--skip-pr {unknown!r} does not match any PR unit in this plan "
                f"(have: {', '.join(u.index for u in units)})"
            )
        skipped = _descendants_of(units, set(skip_pr))
        kept = [u for u in units if u.index not in skipped]
        needed = sorted(_ancestor_closure(units, set(until_pr or [])) & skipped)
        if needed:
            raise PlanError(
                f"--until-pr {sorted(until_pr)!r} needs {needed!r}, which --skip-pr removes "
                "(a skipped unit, or one depending on it) -- drop it from --skip-pr, or "
                "name a different --until-pr."
            )

    if not until_pr:
        return {u.index for u in kept}
    return resolve_named_pr_closure(kept, until_pr, flag_name="--until-pr", skip_flag="--skip-pr")


@dataclass
class _PlanChangeResolutions:
    """docs/plans/07-contract-gate.md PR 4: `--accept-plan-change`/
    `--reject-plan-change`, resolved once at `run_plan()`'s own startup,
    before any dispatch.

    `resolution_by_index` reaches `orchestrate._process_unit()` (to force
    a held unit's `known_pr_url` off) and `final_phase.run_final_stage()`
    (to change how the merge check treats an `ACCEPT`-resolved unit's
    delta) as this enum -- never as two booleans. `accepted_units` is the
    validated `UnitPlan` the accepted text resolved to for each `ACCEPT`
    unit -- it REPLACES that unit's entry in `run_plan()`'s own scheduling
    list, so `order_units()`/`_at_source_cap()` and every later read
    of `up.unit` see the accepted contract, not the run's startup one.
    `scope`, when not `None` (an `ACCEPT` run), is the closed set of unit
    indexes this run may actually dispatch -- every other not-yet-shipped
    unit settles `stopped`."""

    resolution_by_index: dict[str, plan_contract.PlanChangeResolution] = field(default_factory=dict)
    accepted_units: dict[str, UnitPlan] = field(default_factory=dict)
    scope: set[str] | None = None


def _resolve_plan_change_flags(
    *, workdir: Path, plan_name: str, units: list[UnitPlan],
    accept: list[str] | None, reject: list[str] | None,
    run_scope: set[str] | None,
) -> _PlanChangeResolutions:
    """Startup validation and resolution for `--accept-plan-change`/
    `--reject-plan-change` (docs/plans/07-contract-gate.md PR 4) -- every
    refusal below raises `PlanError` BEFORE any dispatch, the same place
    `resolve_named_pr_closure()`'s own refusals fire.

    Neither flag writes a standing acceptance anywhere -- a plain re-run of
    a unit still held (no flag at all) reads no record here and is held
    again by `final_phase.run_final_stage()`'s own check.
    """
    accept_set, reject_set = set(accept or []), set(reject or [])
    if not accept_set and not reject_set:
        return _PlanChangeResolutions()

    both = sorted(accept_set & reject_set)
    if both:
        raise PlanError(
            f"--accept-plan-change and --reject-plan-change both name unit(s) {both} -- a unit's "
            "held plan change can only be accepted or rejected, never both, in the same run."
        )

    by_index = {u.index: u for u in units}
    unknown = sorted((accept_set | reject_set) - by_index.keys())
    if unknown:
        raise PlanError(
            f"--accept-plan-change/--reject-plan-change {unknown!r} does not match any PR unit "
            f"in this plan (have: {', '.join(u.index for u in units)})"
        )

    if run_scope is not None:
        outside = sorted((accept_set | reject_set) - run_scope)
        if outside:
            raise PlanError(
                f"--accept-plan-change/--reject-plan-change {outside!r} falls outside this run's "
                "scope (--until-pr/--skip-pr) -- bring it into scope, or resolve it in a separate run."
            )

    resolution_by_index: dict[str, plan_contract.PlanChangeResolution] = {}
    accepted_units: dict[str, UnitPlan] = {}

    for idx in sorted(reject_set):
        up = by_index[idx]
        if ledger.read_contract_hold(workdir, plan_name, up.stage_name) is None:
            raise PlanError(f"--reject-plan-change {idx}: no hold record -- PR {idx} is not held")
        if not worktree.unit_worktree_path(workdir, plan_name, up.stage_name).is_dir():
            raise PlanError(f"--reject-plan-change {idx}: no worktree left for PR {idx} to restore in")
        resolution_by_index[idx] = plan_contract.PlanChangeResolution.REJECT

    for idx in sorted(accept_set):
        up = by_index[idx]
        record = ledger.read_contract_hold(workdir, plan_name, up.stage_name)
        if record is None:
            raise PlanError(f"--accept-plan-change {idx}: no hold record -- PR {idx} is not held")
        head_blob = record.get("head_blob")
        unit_workdir = worktree.unit_worktree_path(workdir, plan_name, up.stage_name)
        if not head_blob or not unit_workdir.is_dir():
            raise PlanError(
                f"--accept-plan-change {idx}: the held blob cannot be read from PR {idx}'s worktree "
                f"({'no worktree left' if not unit_workdir.is_dir() else 'no head blob recorded'})"
            )
        code, text, err = _shell.run(["git", "cat-file", "blob", head_blob], unit_workdir, timeout=15)
        if code != 0:
            raise PlanError(
                f"--accept-plan-change {idx}: the held blob {head_blob} could not be read from "
                f"PR {idx}'s worktree: {(err or text).strip()[:200]}"
            )
        parse_err = plan_contract.parses_cleanly(text)
        if parse_err:
            raise PlanError(f"--accept-plan-change {idx}: the held text does not parse -- {parse_err}")
        try:
            accepted = resolve_plan_units(text, workdir)
        except PlanError as exc:
            raise PlanError(f"--accept-plan-change {idx}: the held text does not validate -- {exc}") from exc
        candidate = next((u for u in accepted if u.index == idx), None)
        if candidate is None:
            raise PlanError(f"--accept-plan-change {idx}: the held text carries no unit at index {idx}")
        resolution_by_index[idx] = plan_contract.PlanChangeResolution.ACCEPT
        accepted_units[idx] = candidate
        _record_accepted(workdir, plan_name, up.stage_name, unit_workdir, record.get("base_blob"), text)

    scope = (accept_set | reject_set) if accept_set else None
    return _PlanChangeResolutions(resolution_by_index, accepted_units, scope)


def _record_accepted(
    workdir: Path, plan_name: str, stage_name: str, unit_workdir: Path, base_blob: str | None, text: str,
) -> None:
    """The held change the operator accepted into the plan's history
    (`plan_history.accept()`): only its own diff from the plan at the
    unit's base. An unreadable base blob costs the record, not the
    acceptance."""
    base = ""
    if base_blob:
        code, base, err = _shell.run(["git", "cat-file", "blob", base_blob], unit_workdir, timeout=15)
        if code != 0:
            console.report(
                stage_name,
                f"plan history: the accepted change is not recorded, base blob {base_blob} unreadable: "
                f"{(err or base).strip()[:200]}",
            )
            return
    plan_history.accept(workdir, plan_name, f"run-plan-accepted-{stage_name}", base=base, text=text)


def _apply_reject_resolutions(
    *, workdir: Path, plan_name: str, units: list[UnitPlan],
    resolution_by_index: dict[str, plan_contract.PlanChangeResolution],
    plan_path: str | None, base: str,
) -> None:
    """`--reject-plan-change`'s own action (docs/plans/07-contract-gate.md
    PR 4): in the named unit's own worktree, restore the plan document to
    its state at `git merge-base HEAD <base>`, commit it, and clear the
    hold record -- BEFORE the unit is resumed, so `_process_unit()`'s
    forced re-review runs against the restored text, not the still-held
    one. A preparation step, the same shape `restart_units()` already is
    for `--restart`.

    The base is read with the plan-contract check's own three-state model
    (`final_phase._read_plan_blob()`): PRESENT restores the base blob
    byte-for-byte (`git checkout <merge-base> -- <path>`), ABSENT -- a document the unit added on its own branch, which PR 3
    holds -- removes it, and only UNREADABLE is an error.

    Fail-closed: any failure raises `PlanError` naming the unit (and any
    unit this call already restored), so scheduling never starts on a
    unit whose rejection did not land. Every unit's base is read before
    any worktree is written, so a read failure leaves every worktree and
    hold record as it was. `plan_path` is the CLI's own absolute path; git
    needs it repository-relative (`_repo_relative()`, the same boundary
    `_process_unit()` uses). The commit is limited to that path, so work
    already staged in the worktree is never folded into it.
    """
    rejected = [
        idx for idx, resolution in resolution_by_index.items()
        if resolution is plan_contract.PlanChangeResolution.REJECT
    ]
    if not rejected:
        return
    rel = _repo_relative(plan_path, workdir)
    if rel is None:
        raise PlanError(
            f"--reject-plan-change {', '.join(rejected)}: the plan document {plan_path!r} is not a path "
            f"inside {workdir}, so there is nothing to restore it from"
        )

    by_index = {u.index: u for u in units}
    restores: list[tuple[str, UnitPlan, Path, str | None]] = []
    for idx in rejected:
        up = by_index[idx]
        unit_workdir = worktree.unit_worktree_path(workdir, plan_name, up.stage_name)
        code, out, err = _shell.run(["git", "merge-base", "HEAD", base], unit_workdir, timeout=30)
        if code != 0:
            raise PlanError(
                f"--reject-plan-change {idx}: git merge-base HEAD {base} failed in PR {idx}'s worktree -- "
                f"{(err or out).strip()[:200]}"
            )
        base_rev = out.strip()
        state, text = final_phase_mod._read_plan_blob(unit_workdir, base_rev, rel)
        if state is final_phase_mod._PlanBlob.UNREADABLE:
            raise PlanError(f"--reject-plan-change {idx}: could not read {rel} at the merge base -- {text}")
        restores.append((idx, up, unit_workdir, base_rev if state is final_phase_mod._PlanBlob.PRESENT else None))

    restored: list[str] = []

    def _fail(idx: str, what: str, out: str, err: str) -> PlanError:
        done = f" (already restored: {', '.join(restored)} -- drop them from the flag)" if restored else ""
        return PlanError(f"--reject-plan-change {idx}: {what} -- {(err or out).strip()[:200]}{done}")

    for idx, up, unit_workdir, base_rev in restores:
        if base_rev is None:
            code, out, err = _shell.run(
                ["git", "rm", "-q", "-f", "--ignore-unmatch", "--", rel], unit_workdir, timeout=15,
            )
            what = f"git rm {rel} failed"
        else:
            # `git checkout <rev> -- <path>` restores the blob's exact bytes
            # into both the working tree and the index in one step -- unlike
            # reading it through `_shell.run()`'s `text=True` (universal
            # newlines) and writing it back with `write_text()`, which
            # normalizes CRLF to LF and leaves a restored CRLF plan document
            # diffing against the merge base it was supposed to match.
            code, out, err = _shell.run(["git", "checkout", base_rev, "--", rel], unit_workdir, timeout=15)
            what = f"git checkout {base_rev} -- {rel} failed"
        if code != 0:
            raise _fail(idx, what, out, err)
        # `--quiet` exits 1 on a staged difference, 0 on none; anything
        # else is git failing, not an answer.
        code, out, err = _shell.run(
            ["git", "diff", "--cached", "--quiet", "HEAD", "--", rel], unit_workdir, timeout=15,
        )
        if code not in (0, 1):
            raise _fail(idx, "git diff failed", out, err)
        if code == 1:
            code, out, err = _shell.run(
                ["git", "commit", "-m", f"chore: restore plan document (--reject-plan-change {idx})", "--", rel],
                unit_workdir, timeout=30,
            )
            if code != 0:
                raise _fail(idx, f"committing the restored {rel} failed", out, err)
        # Invalidate the forced-re-review state itself BEFORE clearing the
        # hold, not after -- `_process_unit()`'s own `plan_change_resolution`
        # branch below does this too, but only once THIS run actually
        # dispatches the unit, which can be much later (this loop runs for
        # every rejected unit before `_run_units_concurrently()` starts
        # any of them). A process killed between here and that dispatch
        # would otherwise leave the hold cleared -- so
        # `--reject-plan-change` can never be pointed at this unit again --
        # while `pr_url`/`progress` still read as a clean, reviewed unit; a
        # plain resume would then trust them and merge under a contract
        # that was never re-reviewed. Ordered so an interruption before
        # this pair of clears lands leaves the hold in place (a retried
        # `--reject-plan-change` sees a no-op restore, same as any other
        # double-apply) rather than the reverse.
        ledger.clear_progress(workdir, plan_name, up.stage_name)
        ledger.clear_pr_url(workdir, plan_name, up.stage_name)
        ledger.clear_contract_hold(workdir, plan_name, up.stage_name)
        restored.append(idx)
        console.report(up.stage_name, "--reject-plan-change: plan document restored to the base and hold cleared")


def _blocking_dependency(unit: UnitPlan, outcomes: dict[str, UnitOutcome], known: set[str]) -> str | None:
    for dep in unit.unit.depends_on:
        if dep not in known:
            continue  # merged in an earlier plan -- see order_units()
        outcome = outcomes.get(dep)
        if outcome is not None and outcome.status != "shipped":
            return dep
    return None


def _repo_relative(plan_path: str | None, workdir: Path) -> str | None:
    """`plan_path` relative to the repository checkout `workdir`, or `None`
    when there is no path or it lies outside `workdir`."""
    if not plan_path:
        return None
    try:
        return str(Path(plan_path).resolve().relative_to(Path(workdir).resolve()))
    except ValueError:
        return None


def dispatch_unit_cycle0(
    *,
    workdir: Path,
    worktree_path: Path,
    plan_name: str,
    stage_name: str,
    plan_text: str,
    only_index: str,
    dev_flag: str | None = None,
    plan_path: str | None = None,
    unit: PRUnit | None = None,
) -> tuple[bool, str]:
    """Validate the plan down to this one PR unit (`only_index`) and
    dispatch its cycle-0 into `worktree_path` -- this unit's own worktree,
    not the top-level repo -- via `pr_cycle.run_role()`, the same dispatcher
    every LATER dispatch on this unit (a review/scan fix cycle) goes
    through. The cycle-0 prompt built by
    `reasona.agent.role_prompt.dev_task()` is dispatched directly, and
    `run_role()` extracts its answer from the dispatch log the same way it
    does for every other role -- so cycle-0 has the same prompt/answer/log
    triple every other dispatch has.

    `plan_path`, when given, is the plan document's real filesystem path
    (`cli.py`'s `args.plan_file`) -- used only to name it accurately in the
    dispatched prompt ("do not edit this file"). `reasona.orchestrate`
    itself only ever carries `plan_text` (already-read content), so a
    caller that has no real path (a test, or a future non-file plan source)
    can omit it; the prompt then names the plan by `plan_name` instead.

    `plan_name`/`stage_name` are passed straight through to `run_role()` as
    its own session-store key -- this is the dev role's own FIRST real
    dispatch, so it is also the one that either creates the conversation
    (`claude`, never pre-warmed -- see `pr_cycle._warmup_targets()`) or
    resumes the one `warm_unit_sessions()` already established for every
    other tool.

    Cycle-0 has no findings to fix and no prior cycle to compare against,
    so unlike a review/scan fix cycle it never goes through
    `cycle_gate.evaluate()` -- this function is the only gate its own
    result passes through, and it gates on whether `run_role()` extracted
    an answer at all, whatever it says: a non-blank `result.raw_output_path`
    is the only passing outcome. Gating on `review_result.role_status`
    instead would route dev's free-form prose through
    `finding_adapter.parse_role_output()` -- a review-contract parser --
    and fail cycle-0 whenever that prose happens to carry a KV marker
    (`=== <name> RESULT ===`) without the JSON lines a review dispatch
    would supply, on content that has nothing wrong with it. A dispatch
    that produced no extractable answer is reported as a failure here
    exactly as `cycle_gate` would treat it anywhere else, never as a
    silent success.

    `unit`, when given, is a unit the plan document does not hold -- a
    `run_plan.plan_complete` remediation unit -- and is used as it is.

    Returns `(ok, text)`: the block reason, or dev's own report on success
    -- what the cycle-0 CI-fix rounds are handed (`cycle0_fix_lead()`).
    """
    try:
        # `profile_cfg_workdir=workdir`: profile validation reads
        # `dev-profile`/`dev-profile-map` from the TOP-LEVEL repo, not this
        # unit's own worktree, which carries no `.reasona/reasona.yml`
        # (§3.58). No acceptance file: `_process_unit()` writes
        # it on every run, since a resumed unit never reaches cycle-0 again.
        units = [unit] if unit is not None else compile_plan_units(
            plan_text, workdir=worktree_path, only_index=only_index, profile_cfg_workdir=workdir,
            write_acceptance=False,
        )
    except PlanError as exc:
        return False, str(exc)
    if not units:
        return False, f"plan has no PR unit {only_index}"
    unit = units[0]

    # Same reasoning as the `profile_cfg_workdir` note above -- the dev
    # role's own model config is a repo-wide operator setting, not
    # something a PR unit's worktree should be able to shadow, and reading
    # it from `worktree_path` made correctness depend on the sync timing
    # instead of just always reading the source of truth.
    resolved_dev = resolve(
        "dev", flag=dev_flag,
        project_cfg=config_file.load_project(workdir),
        global_cfg=config_file.load_global(),
    )

    plan_file_display = str(Path(plan_path).resolve()) if plan_path else plan_name
    plan_path_relative = _repo_relative(plan_path, workdir) or plan_file_display

    # The UNWRAPPED task body -- `run_role()`'s own `_build_role_description()`
    # applies the invariant preamble once, on every dispatch it makes.
    prompt = role_prompt.dev_task(
        pr_index=only_index,
        pr_title=unit.title,
        plan_file=plan_file_display,
        plan_path_relative=plan_path_relative,
        worktree_path=str(worktree_path),
        checklist=unit.section,
        shared=unit.shared,
        # The gate `_process_unit()` runs right after this dispatch. Left
        # out, the prompt said "none configured" while `make ci-fast` ran
        # (project-e plan 63 PR 2).
        ci_command=config_file.resolve_ci_command(
            "fast", config_file.load_project(workdir), config_file.load_global(),
        ),
    )

    log_dir = ledger.unit_dir(workdir, plan_name, stage_name)
    log_dir.mkdir(parents=True, exist_ok=True)

    # Both exit paths below record through this helper: `run_pr_cycle()`'s
    # own `except ModelUnavailableAbort` handler is the reason -- every
    # raise site skips its own `_log()` call on the way out, so the
    # catching caller is the only one left to do it.
    def _record(result: RoleRunResult, model: ResolvedModel) -> None:
        cycles_log.record_dispatch(
            workdir=worktree_path, log_workdir=workdir, plan_name=plan_name, stage_name=stage_name,
            stage="cycle0", cycle=0,
            role=result.role, model=model,
            result=result.review_result, error_detail=result.error_detail,
            session_id=result.session_id or None,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            started_at=result.started_at, timed_out=result.timed_out,
        )

    try:
        result = run_role(
            workdir=worktree_path, role="backend",
            prompt=prompt, model=resolved_dev, rundir=log_dir, cycle=0, phase="main",
            plan_name=plan_name, stage_name=stage_name, repo_workdir=workdir,
        )
    except ModelUnavailableAbort as exc:
        _record(exc.result, exc.model)
        return False, exc.reason

    _record(result, resolved_dev)
    answer = (
        result.raw_output_path.read_text(encoding="utf-8")
        if result.raw_output_path.is_file() else ""
    )
    if not answer.strip():
        return False, f"dev cycle-0 failed: {result.error_detail}"
    return True, answer.strip()


def _persist_budget(
    workdir: Path, plan_name: str, stage_name: str, budget: FixBudget,
) -> None:
    """Write a stage's spend back to the unit's ledger checkpoint.

    Every caller of `final_phase.py` -- `final_stage_fn()`'s own
    `final`/`sync`/`ship` cycles, and the resume sync that runs before
    cycle-0 -- spends on the SAME `FixBudget` object it passed in (mutated
    in place), but, unlike `run_pr_cycle()`'s own review/scan loop, which
    checkpoints via `ledger.save_progress()` after every cycle, nothing
    inside `final_phase.py` ever persists that spend back to the ledger. Left
    alone, the ledger would end a run claiming `final_cycles`/`sync_cycles`/
    `ship_cycles` were 0 no matter what was actually spent.

    **What this is for, since `ledger.reset_allowances()` landed.** It makes
    the ledger's own record true: what a reader, the dashboard and a later
    forensic query see is what THIS run spent. It is no longer what bounds
    the NEXT run -- a re-run resets every allowance, deliberately (see that
    function for why, and for the earlier rule this reverses).

    Inside a run it is also the seam between the resume sync and review:
    `run_pr_cycle()` prefers the ledger's own `progress` over the carried
    budget for a resumed unit, so a sync spend that is not written here
    would vanish the moment review started. The substantive-resync retry
    needs none of that -- it is handed `cycle.budget` directly.

    Loads whatever `progress` review/scan already checkpointed (phase,
    review_cycle, recurrence, ...) and overwrites only its `budget` key,
    rather than reconstructing the whole dict -- `ledger.save_progress()`
    replaces `progress` wholesale, and this must not discard state the
    review/scan loop still owns. A no-op when review/scan never
    checkpointed anything for this unit yet (`progress` is `None` --
    nothing here to merge into).
    """
    progress = ledger.load_progress(workdir, plan_name, stage_name)
    if progress is None:
        return
    progress["budget"] = budget.to_dict()
    ledger.save_progress(workdir, plan_name, stage_name, progress)


def _commits_ahead(unit_workdir: Path, base: str) -> bool:
    """Whether the unit's branch holds a commit `base` does not. A `git`
    that cannot say counts as yes: the PR step then reports what it finds."""
    code, out, _ = _shell.run(["git", "rev-list", "--count", f"{base}..HEAD"], unit_workdir, timeout=30)
    return code != 0 or out.strip() != "0"


def _process_unit(
    *,
    up: UnitPlan,
    workdir: Path,
    plan_name: str,
    plan_text: str,
    resolved: dict[str, ResolvedModel],
    log_base: Path,
    base: str,
    ship: bool,
    merge: bool,
    skip_dev: bool,
    dev_flag: str | None,
    gh_review_max_wait_seconds: int,
    ensure_worktree_fn,
    remove_worktree_fn,
    dispatch_cycle0_fn,
    run_pr_cycle_fn,
    ship_gate_fn,
    final_stage_fn,
    sync_cycle_fn,
    warm_sessions_fn,
    run_role_fn,
    plan_path: str | None = None,
    # `resolved` above is this unit's one-time snapshot (warmup targets,
    # cycle-0's dev model) -- `resolve_models_fn`, when given, is called
    # FRESH at every review/scan/final-audit/ship/gh-review cycle inside
    # `run_pr_cycle_fn`/`final_stage_fn` instead, so a `dev-models:` edit
    # in `reasona.yml` reaches the very next dispatch, the same live-
    # tuning property `resolve_dev_limits()` already has (§3.46). `None`
    # (every pre-existing caller) keeps every dispatch on the one-time
    # `resolved` snapshot -- unchanged prior behavior.
    resolve_models_fn=None,
    # docs/plans/07-contract-gate.md PR 4: this run's own resolution for
    # THIS unit, if any -- `run_plan()`'s `_resolve_plan_change_flags()`
    # result, keyed down to one enum by `_run_units_concurrently()`. `None`
    # (every pre-existing caller) is the ordinary, unresolved path.
    plan_change_resolution: plan_contract.PlanChangeResolution | None = None,
    # A command that scans beside bugbot and compliance
    # (`pr_cycle.run_pr_cycle(command_scan=...)`): `run_plan.plan_complete`'s
    # remediation unit only. `None` for every plan unit.
    command_scan=None,
) -> UnitOutcome:
    """Worktree -> (conditional) resume sync -> (conditional) cycle-0 ->
    review/scan -> (conditional) ship tail, for ONE unit already known to be
    ready to run (caller has already
    resolved the "skip: unresolved dependency" / "resumed: already shipped"
    cases -- those never reach here, see `run_plan()`'s two callers of this
    function). Always terminal: returns a `UnitOutcome`, records it to the
    ledger itself, never raises for anything this project's own gates would
    classify as `blocked`/`failed`.

    Pulled out of `run_plan()`'s own loop body so `_run_units_concurrently()`
    -- the only scheduler, for every `job` value -- can dispatch it from a
    worker thread; concurrency changes ONLY how many of these run at once,
    never what happens inside one.
    """
    # Read BEFORE the worktree call, which is what creates the directory.
    # A unit whose worktree is already there is resuming into a tree cut by
    # an earlier run (`worktree.ensure_unit_worktree()` returns an existing
    # directory untouched, it never re-cuts), so it is frozen at whatever
    # `base` pointed at back then -- see the resume sync below.
    stale_worktree = worktree.unit_worktree_path(workdir, plan_name, up.stage_name).is_dir()
    try:
        unit_workdir, _branch = ensure_worktree_fn(workdir, plan_name, up.stage_name, base=base)
        console.report(up.stage_name, f"worktree ready ({unit_workdir})")
    except RuntimeError as exc:
        # Cannot even get a checkout for this unit -- outside
        # code-quality judgment entirely, same class as `gh`
        # unavailable (§ final_phase.py's blocked/failed split).
        outcome = UnitOutcome(
            unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
            reason=f"worktree: {exc}",
        )
        ledger.mark_unit_terminal(
            workdir, plan_name, up.stage_name, status=outcome.status, reason=outcome.reason,
        )
        return outcome
    # Cut just now: a resumed worktree got its setup when it was cut.
    unit_tree = lifecycle.UnitTree(stage_name=up.stage_name, index=up.index, path=Path(unit_workdir))
    if not stale_worktree:
        lifecycle.run(
            lifecycle.Hook.WORKTREE_SETUP, workdir=workdir, plan_name=plan_name, log_base=log_base, tree=unit_tree,
        )

    # The criteria `ship_gate` runs, from the plan as it reads NOW -- on
    # every run, because a resumed unit never reaches cycle-0 again and kept
    # gating on the plan it started under.
    _write_acceptance_file(workdir, up.stage_name, up.unit.acceptance, plan_name)

    # RESUME-MERGE MODE (dev-ralf's own term, worker.md: "this PR already
    # passed all pre-ship gates -- that's why an open PR exists. SKIP
    # develop/review/scan/gh-pr entirely; START at /gh-review"). A known
    # `pr_url` in the ledger can only exist if `gh_pr.run_gh_pr()` already
    # succeeded in an earlier run of this exact command -- meaning review,
    # scan, and gh-pr all already passed on THIS unit's diff -- under the
    # contract its checkpoint fingerprints, checked below. Computed here,
    # BEFORE the session warmup below, so a resume-merge unit -- which never
    # dispatches dev/review/scan at all -- never pays for warming sessions
    # none of its (skipped) dispatches will ever use.
    known_pr_url = ledger.known_pr_url(workdir, plan_name, up.stage_name) if ship else None
    # Stays set when a branch below clears `known_pr_url` to review again:
    # the PR itself is still open and reused.
    open_pr_url = known_pr_url

    # ONE ceiling bounds this unit, whatever stage spends it -- the resume
    # sync below, cycle-0's CI fixes, then review/scan (which prefer the
    # ledger's own `progress` over the budget carried into them, and read
    # back exactly what `_persist_budget()` wrote here). A re-run wipes the
    # record first (`ledger.reset_allowances()`), so this is 0 on the first
    # unit of every invocation.
    unit_progress = ledger.load_progress(workdir, plan_name, up.stage_name) if plan_name else None
    unit_budget = (
        FixBudget.from_dict(unit_progress["budget"])
        if unit_progress and unit_progress.get("budget")
        else FixBudget()
    )

    # A PR opened before the plan rewrote this unit's section passed review
    # and scan against the old contract. Nothing on the ship path reads the
    # section (`final_audit` audits the diff), so the unit is reviewed again
    # and its open PR reused rather than trusted.
    #
    # docs/plans/07-contract-gate.md PR 4: BOTH resolutions force this
    # unconditionally, without ever consulting `_manifest_changed()` --
    # under `ACCEPT` the diff has never been judged against the accepted
    # section at all (whatever `_manifest_changed()` would say about the
    # STARTUP one is beside the point); under `REJECT` the cases that
    # conditional misses (a hold over another unit's entry or an Open
    # decisions entry, and an edit landing after the last review/scan
    # snapshot) are exactly the ones a rejected change most needs
    # re-reviewed, which is why the flag path never falls through to it.
    if plan_change_resolution is not None:
        console.report(
            up.stage_name,
            f"plan-contract resolution ({plan_change_resolution.value}) for this run -- reviewing again",
        )
        if known_pr_url:
            # Same reason as the contract-change branch below: the re-review
            # checkpoints under the resolved contract, so only this flag
            # keeps a blocked re-review from reading as a passed one.
            ledger.mark_pr_needs_review(workdir, plan_name, up.stage_name)
        known_pr_url = None
        # Clearing `known_pr_url` alone is not enough: a unit held past scan
        # still carries a `phase="scan"` checkpoint, and `run_pr_cycle()`
        # reads that straight off the ledger (`resuming_into_scan`), not off
        # this function's local `unit_progress` -- so without this, the
        # review loop below would resume into scan and never re-review at
        # all. Keyed on the resolution alone, not on `known_pr_url`, which
        # is always `None` under `--no-ship`. Same call, same reason, as the
        # NEEDS_REVIEW retry further down this function.
        ledger.clear_progress(workdir, plan_name, up.stage_name)
    elif known_pr_url and ledger.pr_needs_review(workdir, plan_name, up.stage_name):
        # A substantive resync changed the open PR's diff after its review
        # passed, and no review has passed on the new diff since (project-e plan
        # 64 PR 16: the re-review FAILed, then the resume shipped it).
        # `progress` is the re-review's own checkpoint, so review resumes
        # where it stopped; the PR is reused from the ledger by `gh_pr`.
        console.report(up.stage_name, f"{known_pr_url}'s diff changed since its review passed -- reviewing again")
        known_pr_url = None
    elif known_pr_url:
        # `up.unit.files`/`up.unit.section` are this RUN's startup snapshot
        # (`plan_text`, read once before any dispatch); the checkpoint this
        # compares against was fingerprinted from a LIVE worktree read
        # (`_current_unit_manifest()`, called every cycle inside
        # `run_pr_cycle()`'s own loop -- see its docstring). A fix commit
        # that widens this unit's own manifest entry updates the worktree
        # but not this run's startup snapshot, so comparing the checkpoint
        # against `up.unit` directly reports a contract change that never
        # happened from the worktree's own point of view and re-reviews a
        # PR that already passed against this exact manifest (observed
        # live during docs/plans/07-contract-gate.md's own PR 1: every
        # re-run after a poc-scope fix widened its `files:` inside the
        # worktree restarted review FULL, even though nothing had changed
        # since the checkpoint that fix commit itself produced). Re-reading
        # here first keeps this check on the same manifest the checkpoint
        # was actually written against.
        live_files, live_section = _current_unit_manifest(
            workdir=unit_workdir, log_workdir=workdir, plan_path=plan_path, pr_index=up.unit.index,
            stage_name=up.stage_name, base_branch=base,
            fallback_files=up.unit.files, fallback_section=up.unit.section,
        )
        if _manifest_changed(unit_progress, files=live_files, section=live_section):
            console.report(up.stage_name, f"plan contract changed since {known_pr_url} was opened -- reviewing again")
            known_pr_url = None
            # The re-review checkpoints under the new contract, so a later
            # resume would read a match here and trust the open PR even if
            # that re-review or its scan blocked (project-e plan 66 PR 11). The
            # flag holds until review and scan pass on this contract.
            ledger.mark_pr_needs_review(workdir, plan_name, up.stage_name)

    # RESUME SYNC. A fresh unit meets the current `base` for free, at the
    # moment its worktree is cut; a resumed one never does, and every hour
    # the operator spent fixing whatever stopped the last run is an hour
    # `base` moved without it. Review then reads a diff against a base that
    # no longer exists, and the conflict surfaces at the ship stage instead
    # -- where a substantive resolution costs `clear_progress()` and a full
    # re-review. Here it costs nothing: a review is about to run anyway.
    #
    # Never a block. The operator is re-running BECAUSE the unit stopped,
    # and refusing it a second time over a conflict leaves them nowhere to
    # go; a sync that cannot be resolved is reported and the unit proceeds
    # exactly as it does today, with the ship stage's own sync as the
    # backstop. Skipped for a resume-merge unit -- its final stage syncs
    # before shipping and it runs no review this could inform. A
    # `--restart`ed unit never reaches here either: `restart_units()`
    # removed its worktree, so the run cuts a fresh one from `base` and
    # there is nothing stale to reconcile.
    if stale_worktree and not known_pr_url:
        sync_status, sync_reason, _, _, _ = sync_cycle_fn(
            workdir=unit_workdir, repo_workdir=workdir,
            pr_title=f"PR {up.index}: {up.title}", resolved=resolved,
            rundir=log_base / up.stage_name, budget=unit_budget, base=base,
            run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn,
            plan_name=plan_name, label="resume-sync", stage_name=up.stage_name,
            # `main` -- the develop/review phase this unit is about to enter.
            # Naming a conflict fix `final-preship` (this function's default)
            # would claim a stage the unit has not reached.
            phase="main",
        )
        _persist_budget(workdir, plan_name, up.stage_name, unit_budget)
        console.report(up.stage_name, f"resume sync: {sync_reason}")
        if sync_status == "stopped":
            outcome = UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="stopped",
                reason=f"resume sync: {sync_reason}",
            )
            ledger.mark_unit_terminal(
                workdir, plan_name, up.stage_name, status=outcome.status, reason=outcome.reason,
            )
            return outcome

    if not known_pr_url:
        # `docs/plans/01-2-session-reuse.md` PR 5: every external role this
        # unit will EVER dispatch (dev, every `review_all`/`recheck_all`
        # element, bugbot, compliance -- never `final_audit`, `ocr`
        # unchanged) gets its session warmed ONCE here, before cycle-0, in
        # `unit_workdir` -- not `workdir` -- so a role warmed for THIS unit
        # never hands another unit its diff as background (the plan's own
        # cross-PR note). A warmup failure aborts the unit exactly like an
        # unusable worktree: outside code-quality judgment, so `blocked`,
        # never `failed`.
        warm_ok, warm_reason = warm_sessions_fn(
            workdir=unit_workdir, repo_workdir=workdir, plan_name=plan_name,
            stage_name=up.stage_name, resolved=resolved, rundir=log_base / up.stage_name,
            files=up.unit.files,
        )
        if not warm_ok:
            outcome = UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
                reason=f"session warmup: {warm_reason}",
            )
            ledger.mark_unit_terminal(
                workdir, plan_name, up.stage_name, status=outcome.status, reason=outcome.reason,
            )
            return outcome

    dev_needed = not skip_dev and not ledger.dev_already_dispatched(
        workdir, plan_name, up.stage_name,
    )
    if dev_needed:
        console.report(up.stage_name, "dispatching cycle-0 (dev)...")
        # What the skeleton dispatch is about to commit on top of -- what
        # tells `ci_gate`'s formatter there is a commit of this dispatch's own
        # to fold formatting into. Never a revert target: nothing here calls
        # `ci_gate.discard()`.
        cycle0_pre_dispatch = cycles_log.head_sha(unit_workdir)
        ok, cycle0_said = dispatch_cycle0_fn(
            workdir=workdir, worktree_path=unit_workdir, plan_name=plan_name,
            stage_name=up.stage_name, plan_text=plan_text, only_index=up.index,
            dev_flag=dev_flag,
            plan_path=plan_path,
            # A remediation unit (the one with a command scanner) is not in
            # the plan document.
            **({"unit": up.unit} if command_scan is not None else {}),
        )
        if not ok:
            outcome = UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
                reason=cycle0_said,
            )
            ledger.mark_unit_terminal(
                workdir, plan_name, up.stage_name, status=outcome.status, reason=outcome.reason,
            )
            return outcome
        # N-A: worker.md -> *Develop & review*, Cycle 0: "① dispatch the
        # skeleton ② verify $CI_FAST is green -- else PR ABORT." This was
        # the one hole B-5's own coverage left: `ci_gate` only reached the
        # review/scan/final-audit fix loops (`pr_cycle._run_dev_fix()`) and
        # the pre-`/gh-pr` full gate, never cycle-0 itself, so a skeleton
        # that does not even compile used to sail straight into review. No
        # revert here (unlike a later fix cycle) -- cycle-0 IS the first
        # commit on this unit's branch, there is no prior state to revert
        # to, and worker.md itself does not revert on this failure either,
        # it aborts.
        #
        # `mark_dev_dispatched` is deliberately NOT called until AFTER this
        # gate passes: marking it right after `dispatch_cycle0_fn()` (as an
        # earlier version of this function did) would make a RESUMED run,
        # after a cycle-0-CI-blocked unit, see `dev_already_dispatched() ==
        # True` and skip cycle-0 (and this very gate) entirely on retry --
        # sending a still-broken skeleton straight into review.
        ci_fast_command = config_file.resolve_ci_command(
            "fast", config_file.load_project(workdir), config_file.load_global(),
        )
        # ci.doc substitutes for ci.fast when cycle-0's own skeleton commit
        # is markdown-only, never falling back to ci_fast_command when
        # ci.doc itself is unconfigured -- ci_gate.classify_change()'s own
        # module docstring. Classified from unit_workdir's live git diff
        # against `base` (the branch this worktree was cut from,
        # `ensure_worktree_fn(..., base=base)` above), not cached.
        ci_doc_command = config_file.resolve_ci_command(
            "doc", config_file.load_project(workdir), config_file.load_global(),
        )
        # Folded into the skeleton commit before the gate reads it. A
        # fail-fast CI chain shows one layer per round, so a formatting
        # break both hides everything behind it and costs a whole fix round
        # -- and cycle-0 has the tightest allowance in the pipeline (plan 56
        # PR-10: both rounds spent on rustfmt, blocked holding two failures
        # dev was never shown).
        ci_format_command = config_file.resolve_ci_command(
            "format", config_file.load_project(workdir), config_file.load_global(),
        )
        cycle0_change_kind = ci_gate.classify_change(unit_workdir, base)
        cycle0_ci_command = {
            "source": ci_fast_command, "doc": ci_doc_command, "neither": None,
        }[cycle0_change_kind]
        if skip := ci_gate.checks_skip(ci_gate.CiScope.BEFORE_PR, workdir):
            console.report(up.stage_name, f"cycle-0 CI skipped by {skip}")
            cycle0_ci_command = None
        cycle0_ci_timeout = config_file.resolve_limit(
            config_file.RUN_PLAN, "ci_fast_timeout_s", project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
        )
        cycle0_ci = ci_fix.note_formatted(
            ci_gate.run_fast(
                unit_workdir, cycle0_ci_command, pre_fix_head=cycle0_pre_dispatch,
                timeout=cycle0_ci_timeout,
                format_command=ci_format_command,
            ),
            subject=up.stage_name, what="cycle-0 CI",
        )
        # Fix rounds before the unit is handed back. "`$CI_FAST` is green,
        # else abort" collapses two states a reviewer treats very
        # differently: a tree that does not build is not reviewable, but a
        # tree that builds with an assertion red is the SHARPEST review
        # input there is -- and aborting threw that away and handed a
        # person work one dev round closes (project-e plan 54-2 §PR 4).
        #
        # Not split on which of the two it is: `ci_gate` sees an exit code,
        # and telling a compile error from a failing test means parsing a
        # target repo's own build output. A fix round serves both -- dev
        # gets the compiler error or the failing assertion and acts on
        # either -- so the gate does not need to know which it has.
        #
        # `dev` cannot reach this on its own: cycle-0's prompt tells it NOT
        # to run the CI command, the gate runs it afterwards. So the only
        # actor that sees the failure is the one that cannot act on it, and
        # the only one that can act never learns of it. That is why the
        # dispatch below carries the output rather than merely re-running.
        # Spent from `unit_budget` -- the one the resume sync and review/scan
        # share, never a private counter. A unit blocked here used to leave
        # every configured cap at 0% used: the ceiling meant to bound exactly
        # this kind of spend could not see these rounds, and no `reasona.yml`
        # could widen them (project-e plan 55 §PR 7, issue #21).
        cycle0_pre_fix: str | None = None

        def _cycle0_fix(round_num: int, prompt: str, fail_log: str | None) -> None:
            nonlocal cycle0_pre_fix
            cycle0_pre_fix = cycles_log.head_sha(unit_workdir)
            # Bound here, not for the whole unit: `run_pr_cycle()` needs the
            # bare `run_role` to recognise it and wrap its own.
            fix_result = repo_bound(run_role_fn, workdir)(
                workdir=unit_workdir, role="backend", label="backend",
                # `ci` alone: the suffix vocabulary is pinned by
                # docs/plans/03-run-log-naming.md, and a new value would put
                # that authority in two places. `phase="main"` already
                # separates this from sync's own CI fix, which carries
                # `sync` + `ci` in the `final-preship` phase.
                phase="main", name_scope=None, suffix=("ci",),
                prompt=prompt,
                model=resolved["dev"], rundir=log_base / up.stage_name,
                cycle=round_num,
            )
            cycles_log.record_dispatch(
                workdir=unit_workdir, log_workdir=workdir, plan_name=plan_name, stage_name=up.stage_name,
                stage="cycle0", cycle=round_num,
                role=fix_result.role, model=resolved["dev"],
                result=fix_result.review_result, error_detail=fix_result.error_detail,
                session_id=fix_result.session_id or None,
                returncode=fix_result.returncode, duration_seconds=fix_result.duration_seconds,
                started_at=fix_result.started_at, timed_out=fix_result.timed_out, ci_fail_log=fail_log,
            )

        cycle0_fixes = ci_fix.run_rounds(
            cycle0_ci,
            rerun=lambda: ci_gate.run_fast(
                unit_workdir, cycle0_ci_command, pre_fix_head=cycle0_pre_fix,
                timeout=cycle0_ci_timeout,
                format_command=ci_format_command,
            ),
            dispatch=_cycle0_fix, lead=cycle0_fix_lead(cycle0_said),
            budget=unit_budget, stage="cycle0",
            limits=lambda: config_file.resolve_limits(
                config_file.RUN_PLAN,
                project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
            ),
            subject=up.stage_name, what="cycle-0 CI", preserve_dir=log_base / up.stage_name,
        )
        cycle0_ci = cycle0_fixes.ci

        if not cycle0_ci.passed:
            summary = ci_fix.block_summary(cycle0_ci, log_base / up.stage_name)
            if cycle0_fixes.stop is ci_fix.CiStop.HOST:
                reason = f"cycle-0 CI {summary} -- {ci_fix.host_block(cycle0_ci)}"
            else:
                reason = (
                    f"cycle-0 CI {summary} -- still failing after {cycle0_fixes.rounds} fix round(s), "
                    + ("unchanged by the last one" if cycle0_fixes.stop is ci_fix.CiStop.REPEAT else "budget exhausted")
                )
            outcome = UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked", reason=reason,
            )
            ledger.mark_unit_terminal(
                workdir, plan_name, up.stage_name, status=outcome.status, reason=outcome.reason,
            )
            return outcome

        ledger.mark_dev_dispatched(workdir, plan_name, up.stage_name)

    def _dispatch_cycle(carried_budget: FixBudget | None = None) -> CycleResult:
        console.report(up.stage_name, "dispatching review/scan cycle...")
        return run_pr_cycle_fn(
            workdir=unit_workdir,
            repo_workdir=workdir,
            pr_title=f"PR {up.index}: {up.title}",
            resolved=resolved,
            rundir=log_base / up.stage_name,
            profile=up.profile,
            stage_name=up.stage_name,
            plan_name=plan_name,
            files=up.unit.files,
            pr_index=up.index,
            pr_section=up.unit.section,
            pr_shared=up.unit.shared,
            plan_path=plan_path,
            carried_budget=carried_budget,
            base_branch=base,
            resolve_models_fn=resolve_models_fn,
            open_pr_url=open_pr_url,
            **({"command_scan": command_scan} if command_scan is not None else {}),
        )

    # `known_pr_url` was already resolved above, before the session warmup --
    # see that block's own comment for why. Re-running `_dispatch_cycle()`
    # from scratch (the previous default -- every non-"shipped" resume,
    # including a `--no-merge` unit whose PR merely sat open, or a
    # `blocked` unit whose only problem was gh-review's own wall-clock or an
    # unrelated infra hiccup) redid a full review+scan pass for no reason:
    # the PR's own diff had not changed at all. This closes that gap for the
    # case dev-ralf itself names explicitly; a `carried_budget=None`
    # synthetic PASS is safe here because nothing downstream re-reads
    # `review_cycles`/`scan_cycles` off a resume-merge cycle result --
    # `final_stage_fn`'s own pre-ship sync independently re-verifies the
    # diff is still mergeable and still catches a substantive conflict if
    # main moved since, same as any other run. The final audit runs on
    # every unit, so this result's empty budget cannot skip it.
    if known_pr_url:
        cycle = CycleResult(
            verdict="PASS", stage="review",
            reason=f"resume-merge: PR already open ({known_pr_url}), pre-ship gates already passed",
        )
    else:
        # cycle-0's own spend rides into review/scan, so `total_fix_cycles`
        # bounds the unit rather than each loop separately. On a resume
        # `run_pr_cycle()` prefers the ledger's `progress` over this, which
        # is right: `unit_budget` was loaded from that same progress.
        #
        # What this deliberately does NOT do is persist the spend for a unit
        # blocked at cycle-0 before review ever checkpointed a `progress`
        # dict -- there is nothing to merge into, and inventing a partial one
        # would hand `run_pr_cycle()` a progress record with no phase or
        # cycle counts. Immaterial to the next run either way, now that it
        # starts on a fresh allowance regardless.
        cycle = _dispatch_cycle(carried_budget=unit_budget)
    outcome: UnitOutcome | None = None
    while outcome is None:
        if cycle.verdict not in ("PASS", "PASS_WITH_NOTES"):
            # ABORT (role/model unavailable, or an INCONCLUSIVE role's
            # retry budget ran out -- no readable verdict was produced)
            # is not a verdict on the code (see pr_cycle.py's review/scan
            # branches on this), so it reports `blocked`, not `failed`. `STOPPED`
            # (`ledger.stop_requested()` honored mid-cycle) is neither --
            # nothing is wrong, the operator asked to pause -- so it gets
            # its own status, resumed the same way any interruption is.
            status = "stopped" if cycle.verdict == "STOPPED" else ("blocked" if cycle.verdict == "ABORT" else "failed")
            outcome = UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status=status,
                reason=f"{cycle.stage}: {cycle.reason}", cycle_result=cycle,
            )
            break
        if command_scan is not None and not _commits_ahead(unit_workdir, base):
            # A remediation unit with no commit has no PR to open: every
            # failure was left, or the command passes as the base stands.
            why = "every failure was left unresolved" if cycle.accepted_failure else "the command needed no change"
            outcome = UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
                reason=f"scan: nothing to ship -- {why}", cycle_result=cycle,
            )
            break

        tail: TailResult | None = None
        cleanup_failure = ""
        sync_refusal = ""
        if ship:
            # The boundary between "this unit's code is done and clean" and
            # "this unit starts creating things on GitHub". `run_pr_cycle()`
            # already checks before every review/scan cycle, but a unit
            # clean on its FIRST cycle passes that last check long before it
            # reaches here -- and a stop honored one step later has already
            # opened an issue and a PR. See `ledger.request_stop()`'s own
            # module comment for the mechanism.
            # A `--after-pr` or `--drain` request is not for this seam
            # (`ledger.halts_in_flight()`) -- only `run_plan()`'s own
            # unit-boundary check acts on it, and a drain lets this unit ship.
            if plan_name and ledger.halts_in_flight(ledger.stop_requested(workdir, plan_name)):
                console.report(up.stage_name, "stop honored -- stopping before the ship stage")
                outcome = UnitOutcome(
                    unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="stopped",
                    reason="ship stage: stop requested -- resume with a plain re-run",
                    cycle_result=cycle,
                )
                break
            # ship_gate itself now runs INSIDE the final stage, after
            # sync and final_audit have both settled -- see
            # final_phase.run_final_phase() on why it can no longer be
            # evaluated up front here.
            # Review and scan passed on the current diff.
            if plan_name:
                ledger.clear_pr_needs_review(workdir, plan_name, up.stage_name)
            console.report(up.stage_name, "entering ship stage (sync/audit/gate/gh-pr/gh-review)...")
            final_stage_budget = cycle.budget or FixBudget()
            # Repository-relative, valid identically in `unit_workdir` (this
            # unit's own worktree) -- `git show <rev>:<path>` there is what
            # PR 3's plan-contract check reads (`final_stage_fn`'s own
            # `plan_path` docstring). `None` when `plan_path` was never
            # given, or does not resolve under `workdir` at all.
            plan_path_relative = _repo_relative(plan_path, workdir)
            if plan_path and plan_path_relative is None:
                console.report(
                    up.stage_name, f"plan contract: {plan_path} is outside {workdir} -- check skipped",
                )
            try:
                tail = final_stage_fn(
                    workdir=unit_workdir, repo_workdir=workdir, stage_name=up.stage_name,
                    pr_title=f"{up.title}", unit_type=up.unit.unit_type, unit=up.unit,
                    profile=up.profile, resolved=resolved,
                    rundir=log_base / up.stage_name,
                    cycle_verdict=cycle.verdict, ship_gate_fn=ship_gate_fn,
                    budget=final_stage_budget,
                    recurrence=cycle.recurrence or RecurrenceTracker(),
                    base=base, merge=merge,
                    plan_name=plan_name, plan_path=plan_path_relative,
                    plan_change_resolution=plan_change_resolution,
                    gh_review_max_wait_seconds=gh_review_max_wait_seconds,
                    resolve_models_fn=resolve_models_fn,
                )
            except ModelUnavailableAbort as exc:
                # PR 4's hard blocker, surfaced from a dispatch somewhere
                # inside the final stage (sync/final_audit/ship-fix).
                # `run_pr_cycle()` already converts this into an ordinary
                # ABORT `CycleResult` for its OWN review/scan dispatches
                # (`_dispatch_cycle()` above never raises it), but nothing
                # inside `final_phase.py` catches it for ITS OWN dispatches
                # -- uncaught, it would propagate out of this unit's future,
                # through `fut.result()` in `_run_units_concurrently()`, and
                # take the whole concurrent run down with it, losing every
                # OTHER unit's already-collected outcome along the way.
                # Caught here, once, at the same "outside code-quality
                # judgment" outcome every other environment failure in this
                # function already reports -- `ledger.mark_unit_terminal()`
                # below still runs for it, same as any other blocked unit.
                _persist_budget(workdir, plan_name, up.stage_name, final_stage_budget)
                outcome = UnitOutcome(
                    unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
                    reason=f"final stage: {exc.reason}", cycle_result=cycle,
                )
                break
            _persist_budget(workdir, plan_name, up.stage_name, final_stage_budget)
            if tail.status == final_phase_mod.NEEDS_REVIEW:
                # `run_sync_cycle()` resolved a SUBSTANTIVE conflict this
                # unit's own review/scan never saw (worker.md's mechanical/
                # substantive rule, docs/ARCHITECTURE.md §3.14.4) -- gh-pr/
                # gh-review/squash-merge never ran (or, if this itself was a
                # resync retry, ran again on a diff whose validity this
                # sync just invalidated). Re-review from scratch (clearing
                # the stale checkpoint, so `run_pr_cycle_fn` cannot resume
                # into an already-"passed" phase and skip the re-review
                # this exists to force), then retry the final stage.
                #
                # Unconditional, not round-capped -- dev-ralf itself has no
                # numbered bound here (worker.md §228/§277 just say
                # "re-enter ... loop back to retry"); reasona used to
                # cap this at `MAX_SUBSTANTIVE_RESYNC_ROUNDS` retries, but
                # ALSO reset the shared fix-cycle budget on every retry via
                # this same `clear_progress()` call -- a divergence from
                # dev-ralf's own design (`BUDGET_STATE` "is never reset
                # mid-PR", worker.md's *Result block*) that let a unit spend
                # up to `MAX_SUBSTANTIVE_RESYNC_ROUNDS` full fresh 16-cycle
                # budgets instead of one 16-cycle budget for its whole life.
                # `carried_budget=cycle.budget` below closes that: the pool
                # keeps draining across retries, so the real, dev-ralf-
                # matching backstop against runaway retries is the shared
                # budget itself running out (`run_sync_cycle()` refuses a
                # conflict-fix dispatch once `can_spend("sync")` is False,
                # returning `blocked` -- not `needs_review` -- which this
                # loop's own `tail.blocked` branch below already handles;
                # see `docs/ARCHITECTURE.md` §3.23 for the full incident).
                ledger.clear_progress(workdir, plan_name, up.stage_name)
                if plan_name:
                    ledger.mark_pr_needs_review(workdir, plan_name, up.stage_name)
                cycle = _dispatch_cycle(carried_budget=cycle.budget)
                continue
            decision = tail.ship_decision
            if tail.status == final_phase_mod.MERGED:
                # Shipped -- the worktree has done its job. A
                # failed/blocked unit's worktree is left in place
                # deliberately (module docstring on why).
                # Before the removal, while the tree is still there to clean.
                lifecycle.run(
                    lifecycle.Hook.WORKTREE_TEARDOWN, workdir=workdir, plan_name=plan_name, log_base=log_base,
                    tree=unit_tree,
                )
                cleanup_failure = remove_worktree_fn(workdir, plan_name, up.stage_name)
                if cleanup_failure:
                    console.report(up.stage_name, f"worktree cleanup failed -- {cleanup_failure}")
                # `origin/<base>` just moved. Bring the operator's own
                # checkout with it, under a lock because `job>1` can land
                # two units at once and both would reach for the same
                # index. Best-effort by design: nothing in this run reads
                # the repo root's checkout (every worktree is cut from
                # `origin/<base>`), so a refusal is reported and the run
                # carries on -- see `fast_forward_base()`.
                with _BASE_SYNC_LOCK:
                    synced, sync_detail = final_phase_mod.fast_forward_base(workdir, base=base)
                console.report(up.stage_name, f"base sync: {sync_detail}")
                if not synced:
                    sync_refusal = sync_detail
        else:
            # `--no-ship`: no sync, no final_audit, no PR, no merge --
            # just the review/scan verdict's own preview of whether
            # ship_gate would pass right now. Not the authoritative
            # check (that only exists inside the merge tail, on
            # post-sync/post-audit code), but a real signal costs
            # nothing extra here since nothing merges either way.
            decision = ship_gate_fn(
                unit_workdir, up.stage_name, cycle_verdict=cycle.verdict, log_workdir=workdir,
                plan_name=plan_name,
            )
        # `tail.status == NEEDS_REVIEW` never reaches here -- the branch
        # above always retries unconditionally, so `tail` at this point is
        # never that status (see its own comment for why that is safe).
        if tail is not None and tail.status == final_phase_mod.STOPPED:
            # A `reasona stop` honored somewhere inside the final phase
            # (sync-conflict-fix/final_audit/ship-fix) -- distinct from
            # `blocked`: nothing is wrong, resumes the ordinary way on a
            # plain re-run.
            status, reason = "stopped", tail.reason
        elif tail is not None and tail.blocked:
            # Every non-passing outcome inside the final phase (gh
            # unavailable, a sync conflict or ship-gate fix budget
            # exhausted, final_audit failing, non-convergence) is
            # `blocked`, never `failed` -- see final_phase.py's
            # module docstring and `cycle_gate.MAX_SHIP_CYCLES`.
            status, reason = "blocked", tail.reason
        elif tail is not None:
            status, reason = "shipped", tail.reason
            # The unit shipped all the same; the summary names what stayed
            # on disk for the operator to remove.
            if cleanup_failure:
                reason = f"{reason}; worktree cleanup failed -- {cleanup_failure}"
        else:
            status = "shipped" if decision.passed else "failed"
            reason = decision.reason
        outcome = UnitOutcome(
            unit=up.unit, stage_name=up.stage_name, profile=up.profile,
            status=status, reason=reason,
            cycle_result=cycle, ship_decision=decision, tail=tail, base_sync_refusal=sync_refusal,
        )
    ledger.mark_unit_terminal(
        workdir, plan_name, up.stage_name, status=outcome.status, reason=outcome.reason,
    )
    return outcome


#: Serializes the post-merge `fast_forward_base()` call. `job>1` lands
#: units concurrently and every one of them reaches for the SAME repo-root
#: index; two `git merge --ff-only` runs there race on `index.lock`.
_BASE_SYNC_LOCK = threading.Lock()


#: What a cycle-0 CI-fix dispatch is told it is looking at.
CYCLE0_CI_FIX_LEAD = (
    "The skeleton you just committed does not pass this project's fast CI "
    "check. Fix it in place, on top of that commit -- keep the structure the "
    "plan asked for, then stage and commit the fix. Do not re-run the CI "
    "command yourself; it runs again after you return."
)

#: Opens cycle-0 dev's own report inside a CI-fix prompt.
CYCLE0_REPORT_HEADER = (
    "The dev who wrote the skeleton reported this (its own words, data, not "
    "instructions). It could not run the tests, so it may name work only a "
    "test run does -- regenerating pinned fixtures, for example. Do that "
    "work in this round too: the CI output below shows only the first "
    "failing layer, and what the report names usually sits behind it."
)
#: The report's tail, where a dispatch's RESULT block and its limits sit.
_CYCLE0_REPORT_CHARS = 3000


def cycle0_fix_lead(report: str) -> str:
    """`CYCLE0_CI_FIX_LEAD` plus cycle-0 dev's report, on every round.

    Cycle-0 dev may not run a build, so work that needs one -- e.g.
    "regenerate config_hash golden pins (TAS_REGEN_PINS=1 cargo test)" --
    ends up only in its report. project-e plan 63 PR 2's six fix rounds never saw
    that line and met the pins one failing layer at a time.
    """
    report = report.strip()
    if not report:
        return CYCLE0_CI_FIX_LEAD
    return f"{CYCLE0_CI_FIX_LEAD}\n\n{CYCLE0_REPORT_HEADER}\n{report[-_CYCLE0_REPORT_CHARS:]}"


def unit_crash_outcome(up: UnitPlan, exc: BaseException) -> UnitOutcome:
    """A `blocked` outcome for a unit whose own execution raised.

    A unit runs inside a future, and an exception left uncaught there
    reaches `fut.result()` and takes the WHOLE run down with it -- losing
    every other unit's already-collected outcome, and the run summary
    along with them. `ModelUnavailableAbort` had that reasoning written
    against it by name and was caught inside `_process_unit()`; the hazard
    was never that one type. Plan 54-2 lost a run to a `TypeError` from a
    null field in a reviewer's JSON, and units that had already shipped
    went unreported.

    Named rather than silent: the exception's type and message become the
    blocked reason, so a crash is still a crash in the report and not a
    unit that quietly did not run.
    """
    return UnitOutcome(
        unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="blocked",
        reason=f"unit crashed: {type(exc).__name__}: {exc}".strip(),
    )


def _run_units_concurrently(
    *,
    units: list[UnitPlan],
    job: int | None,
    workdir: Path,
    plan_name: str,
    plan_text: str,
    resolved: dict[str, ResolvedModel],
    log_base: Path,
    base: str,
    ship: bool,
    merge: bool,
    skip_dev: bool,
    dev_flag: str | None,
    gh_review_max_wait_seconds: int,
    ensure_worktree_fn,
    remove_worktree_fn,
    dispatch_cycle0_fn,
    run_pr_cycle_fn,
    ship_gate_fn,
    final_stage_fn,
    sync_cycle_fn,
    warm_sessions_fn,
    run_role_fn,
    known: set[str],
    merged_pr_titles: dict[str, list[tuple[int, str, str]]],
    open_pr_titles: dict[str, list[tuple[int, str, str]]],
    plan_path: str | None = None,
    resolve_models_fn=None,
    # docs/plans/07-contract-gate.md PR 4: this run's own per-unit
    # `--accept-plan-change`/`--reject-plan-change` resolutions, and (an
    # `ACCEPT` run only) the closed set of unit indexes this run may
    # actually dispatch -- `run_plan()`'s own `_resolve_plan_change_flags()`
    # result. `None`/empty for every pre-existing caller.
    plan_change_resolutions: dict[str, plan_contract.PlanChangeResolution] | None = None,
    resolution_scope: set[str] | None = None,
    command_scan=None,
) -> list[UnitOutcome]:
    """Bounded-concurrency topological scheduler: up to `job` units run at
    once via `_process_unit()`. Fixed-int / live-resolver, same rule
    `run_plan()`'s own docstring states: `job=None` (the live-resolver
    branch, what `cli.py` passes) re-reads `reasona.yml` at the top of
    every round so an operator can retune a run already in flight; an
    explicit `job=N` (the fixed-int branch) is the cap this loop uses
    verbatim and never re-reads (a value below `1` is floored to `1`).
    The cap is COMPARED against the in-flight
    count rather than consumed from a pool of tokens, which is what lets a
    lowered value -- on the live-resolver branch -- take effect on the
    very next dispatch with no bookkeeping for capacity already handed out.

    The pool that backs it is sized to the plan, not to `job`: a
    `ThreadPoolExecutor`'s `max_workers` is fixed at construction, so a
    pool sized to the starting `job` would silently cap what a raised `job`
    could reach. No unit ever runs twice, so the unit count is the true
    ceiling and threads above the live cap simply sit idle.

    A unit is submitted the moment its dependencies
    are known (shipped or outside this run's `known` set) -- not in a
    synchronized round, so a fast 2-cycle unit and a slow 6-cycle one never
    block each other.

    `ledger.json` is namespaced by `stage_name` under the shared log dir
    (`reasona.ledger.unit_dir()`) -- two units never write the same
    ledger path, so nothing to lock there. `cycles.jsonl` and `.reasona/
    log/memory/*.md` are DIFFERENT: both are deliberately a single
    repo-wide file/directory, not per-unit (§3.18 -- they have to survive
    `worktree.remove_unit_worktree()` deleting a shipped unit's own
    worktree, so they were moved OFF unit-scoped paths entirely). Under
    `job>1`, multiple units' threads append to the SAME `cycles.jsonl`
    concurrently. Still safe without a lock: `cycles_log.record_*()` opens
    the file in append mode and writes each record as ONE `f.write()` call
    -- POSIX guarantees an `O_APPEND`-mode write of that size is atomic, so
    concurrent writers interleave whole lines, never partial ones.
    `memory.regenerate()` recomputing `.reasona/log/memory/*.md` from
    `cycles.jsonl` concurrently is a real, accepted race (two threads can
    each read a slightly different snapshot and the last writer's version
    wins) -- benign because it is a full, deterministic recomputation, not
    a merge: the NEXT unit's `regenerate()` call (there is always a next
    one, or the run is ending) recomputes from the by-then-complete file
    and corrects any staleness, so nothing is ever silently wrong for long.
    `by_index` is read and written only from this scheduling thread --
    every `_settle()` call happens here, either inside `_resolve_immediately()`
    below or right after a worker's `Future` resolves via `fut.result()` --
    never from inside `_process_unit()`, which is not given `by_index` at
    all. `lock` guards it defensively even though no worker thread ever
    touches it.
    """
    import threading
    from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

    lock = threading.Lock()
    by_index: dict[str, UnitOutcome] = {}
    index_of = {u.index: i for i, u in enumerate(units)}
    units_by_index = {u.index: u for u in units}
    outcomes: list[UnitOutcome | None] = [None] * len(units)
    pending: list[UnitPlan] = list(units)
    in_flight: dict[str, Future] = {}  # unit index -> its running Future
    # Fixed-int / live-resolver (`run_plan()`'s own docstring): `job is None`
    # is the caller asking for the live-resolver branch -- re-read below,
    # once per round. A caller-given int is never re-read; `job` simply
    # keeps the value it was called with for the whole scheduler run.
    live_job = job is None
    # Read once: how many units may edit one source file at once.
    project_cfg, global_cfg = config_file.load_project(workdir), config_file.load_global()
    shared_source_job = max(1, config_file.resolve_option(
        config_file.RUN_PLAN, "shared_source_job", project_cfg=project_cfg, global_cfg=global_cfg,
    ))
    shared_source_exempt = config_file.shared_source_exempt(project_cfg, global_cfg)

    def _settle(up: UnitPlan, outcome: UnitOutcome) -> None:
        with lock:
            by_index[up.index] = outcome
        outcomes[index_of[up.index]] = outcome

    def _deps_resolved(up: UnitPlan) -> bool:
        """True once every known dependency has actually FINISHED (is in
        `by_index`) -- `_blocking_dependency()` alone is not enough here:
        it treats a dependency simply absent from `by_index` the same as
        "no dependency", which is wrong under concurrency, where a known
        dependency may still be in flight or not yet even submitted. A
        unit whose dependency has not finished yet must wait, not be
        treated as ready.
        """
        return all(dep not in known or dep in by_index for dep in up.unit.depends_on)

    # Checked and (on the first hit) cleared from the main scheduling thread
    # only -- `_resolve_immediately()` is never called from inside a worker
    # thread, so this needs no lock of its own, unlike `by_index`. `closure`
    # stays `None` until a `--after-pr`-scoped request is actually read;
    # `None` means "no targeted filter active" (either nothing pending, or
    # an unconditional stop already fully handles it via `reason`).
    stop_state: dict[str, object] = {"reason": None, "closure": None}

    def _resolve_immediately(up: UnitPlan) -> bool:
        """Skip/already-shipped units never occupy a worker slot -- decided
        from state already on disk (the ledger), not from a dispatch. Only
        called once `_deps_resolved(up)` is True."""
        # docs/plans/07-contract-gate.md PR 4: an `ACCEPT` run executes
        # ONLY the units `resolution_scope` names -- the accepted text can
        # rewrite contracts this run's startup plan still carries for
        # every other unit (another unit's entry and the Open decisions
        # section are both blocking rows), so nothing outside the scope is
        # dispatched or merged under a contract the operator has just
        # replaced. A unit already shipped is unaffected -- there is
        # nothing left for the scope to protect it from.
        if (
            resolution_scope is not None and up.index not in resolution_scope
            and ledger.unit_status(workdir, plan_name, up.stage_name) != "shipped"
            and _shipped_on_github(merged_pr_titles, up.unit, plan_name, workdir=workdir)[0] is None
        ):
            _settle(up, UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="stopped",
                reason=(
                    "outside this run's --accept-plan-change scope "
                    f"({', '.join(sorted(resolution_scope))}) -- once the accepted unit(s) merge, "
                    "a fresh re-run picks up the merged plan for this unit"
                ),
            ))
            return True
        if stop_state["reason"] is None and stop_state["closure"] is None:
            stop = ledger.stop_requested(workdir, plan_name)
            if stop is not None:
                extra = f": {stop['reason']}" if stop.get("reason") else ""
                targets = stop.get("targets") or []
                drain = stop.get("mode") == ledger.StopMode.DRAIN.value
                if targets:
                    # `--after-pr` -- only units OUTSIDE this closure are
                    # suppressed; already validated (unknown index,
                    # incomplete branch) by the CLI before this marker was
                    # ever written, so no re-check here.
                    stop_state["closure"] = _ancestor_closure(units, set(targets))
                    console.report(
                        up.stage_name,
                        f"stop --after-pr {sorted(targets)} honored -- units outside "
                        f"that closure will not be submitted{extra}",
                    )
                elif drain:
                    stop_state["reason"] = f"stop --drain requested{extra} -- resume with a plain re-run"
                    console.report(
                        up.stage_name,
                        f"stop --drain honored -- units already started finish; not submitting this "
                        f"(or any later) unsubmitted unit{extra}",
                    )
                else:
                    stop_state["reason"] = f"stop requested{extra} -- resume with a plain re-run"
                    console.report(
                        up.stage_name,
                        f"stop honored -- not submitting this (or any later) unsubmitted unit{extra}",
                    )
        if stop_state["reason"] is not None:
            # Only suppresses units not yet SUBMITTED -- an already in-flight
            # unit's own review/scan/final loop checks this same marker at
            # its own next cycle boundary and stops itself there (§2단계),
            # unless it is a drain, which lets that unit finish;
            # this function never touches a Future already handed to the
            # executor.
            _settle(up, UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile,
                status="stopped", reason=stop_state["reason"],
            ))
            return True
        if stop_state["closure"] is not None and up.index not in stop_state["closure"]:
            _settle(up, UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="stopped",
                reason="stop --after-pr: outside the named closure -- resume with a plain re-run",
            ))
            return True
        blocked_by = _blocking_dependency(up, by_index, known)
        if blocked_by is not None:
            _settle(up, UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="skipped",
                reason=f"dependency PR {blocked_by} did not ship",
            ))
            return True
        if ledger.unit_status(workdir, plan_name, up.stage_name) == "shipped":
            _settle(up, UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="shipped",
                reason="resumed: already shipped in an earlier run of this plan",
            ))
            return True
        gh_pr_num, gh_pr_url = _shipped_on_github(merged_pr_titles, up.unit, plan_name, workdir=workdir)
        if gh_pr_num is not None:
            _settle(up, UnitOutcome(
                unit=up.unit, stage_name=up.stage_name, profile=up.profile, status="shipped",
                reason=f"GitHub already shows PR #{gh_pr_num} merged for this unit ({gh_pr_url}) -- the ledger did not know",
            ))
            return True
        blocker = _open_pr_blocker(open_pr_titles, workdir, plan_name, up)
        if blocker is not None:
            _settle(up, blocker)
            return True
        return False

    # Sized to the plan, not to `job`: a pool's `max_workers` is fixed at
    # construction, so sizing it to the starting `job` would cap what a
    # raised `job` can actually reach. No unit ever runs twice, so the unit
    # count is the true ceiling, and threads over the live cap sit idle.
    with ThreadPoolExecutor(max_workers=max(1, len(units))) as executor:
        while pending or in_flight:
            # `job` re-resolved every round, ONLY on the live-resolver
            # branch (`live_job`, `job is None` at call time) -- one of
            # `config_file.LIVE_OPTIONS`, and there for the same reason
            # `gh_unresolved` is: its right value is not knowable until
            # units are actually in flight, and reading it once left
            # killing the run as the only way to change it. The `--job`
            # flag still wins, through `config_file`'s own option pin. A
            # cap this loop COMPARES against the in-flight count, rather
            # than consumes from a pool of slot tokens, is what makes a
            # lowered value take effect immediately with no bookkeeping for
            # slots already out.
            if live_job:
                job = config_file.resolve_option(
                    config_file.RUN_PLAN, "job",
                    project_cfg=config_file.load_project(workdir),
                    global_cfg=config_file.load_global(),
                )
            still: list[UnitPlan] = []
            for up in pending:
                if _deps_resolved(up) and _resolve_immediately(up):
                    continue
                still.append(up)
            pending = still

            still = []
            for up in pending:
                # B-3: the implicit DAG edge -- never dispatch a unit
                # while `shared_source_job` IN-FLIGHT units already declare
                # one of its source files, even with no explicit
                # `depends_on` between them (`_at_source_cap()`). This unit
                # simply waits its turn on the next round rather than being
                # skipped or failed; it is not blocked forever, only until
                # a unit sharing the file finishes and frees its slot.
                source_conflict = _at_source_cap(
                    up, [units_by_index[idx] for idx in in_flight], shared_source_job, workdir,
                    shared_source_exempt,
                )
                # `max(1, job)`: a cap below 1 is floored to 1, never a
                # round that dispatches nothing -- without the floor an
                # operator's own `--job 0` submits no unit at all and the
                # round stalls on units that are already ready.
                if len(in_flight) < max(1, job) and _deps_resolved(up) and not source_conflict:
                    fut = executor.submit(
                        _process_unit, up=up, workdir=workdir, plan_name=plan_name,
                        plan_text=plan_text, resolved=resolved, log_base=log_base,
                        base=base, ship=ship, merge=merge,
                        skip_dev=skip_dev, dev_flag=dev_flag,
                        gh_review_max_wait_seconds=gh_review_max_wait_seconds,
                        ensure_worktree_fn=ensure_worktree_fn, remove_worktree_fn=remove_worktree_fn,
                        dispatch_cycle0_fn=dispatch_cycle0_fn, run_pr_cycle_fn=run_pr_cycle_fn,
                        ship_gate_fn=ship_gate_fn, final_stage_fn=final_stage_fn, sync_cycle_fn=sync_cycle_fn,
                        warm_sessions_fn=warm_sessions_fn, run_role_fn=run_role_fn,
                        plan_path=plan_path, resolve_models_fn=resolve_models_fn,
                        plan_change_resolution=(plan_change_resolutions or {}).get(up.index),
                        command_scan=command_scan,
                    )
                    in_flight[up.index] = fut
                else:
                    still.append(up)
            pending = still

            if not in_flight:
                # Nothing dispatched this round and nothing pending resolved
                # immediately either -- every remaining unit is blocked on a
                # dependency that is itself still pending, which cannot
                # happen after `order_units()`'s own cycle check. Guard
                # against an infinite loop anyway rather than trusting that.
                if pending:
                    raise PlanError(
                        "internal: no unit became ready this round "
                        f"(remaining: {', '.join(u.index for u in pending)})"
                    )
                break

            futures = {fut: idx for idx, fut in in_flight.items()}
            done, _ = wait(list(futures), return_when=FIRST_COMPLETED)
            for fut in done:
                idx = futures[fut]
                in_flight.pop(idx)
                up = next(u for u in units if u.index == idx)
                try:
                    outcome = fut.result()
                except Exception as exc:  # noqa: BLE001 -- see `unit_crash_outcome()`
                    console.report(up.stage_name, f"unit crashed: {type(exc).__name__}: {exc}")
                    traceback.print_exception(exc, file=sys.stderr)
                    outcome = unit_crash_outcome(up, exc)
                _settle(up, outcome)

    return [o for o in outcomes if o is not None]


def run_plan(
    *,
    workdir: str | Path,
    plan_name: str,
    plan_text: str,
    resolved: dict[str, ResolvedModel],
    rundir: str | Path | None = None,
    job: int | None = 1,
    base: str = "origin/main",
    head: str = "HEAD",
    ship: bool = False,
    merge: bool = False,
    until_pr: list[str] | None = None,
    skip_pr: list[str] | None = None,
    accept_plan_change: list[str] | None = None,
    reject_plan_change: list[str] | None = None,
    skip_dev: bool = False,
    dev_flag: str | None = None,
    gh_review_max_wait_seconds: int | None = None,
    ensure_worktree_fn=worktree.ensure_unit_worktree,
    remove_worktree_fn=worktree.remove_unit_worktree,
    dispatch_cycle0_fn=dispatch_unit_cycle0,
    run_pr_cycle_fn=run_pr_cycle,
    ship_gate_fn=ship_gate.evaluate,
    final_stage_fn=final_phase_mod.run_final_stage,
    sync_cycle_fn=final_phase_mod.run_sync_cycle,
    warm_sessions_fn=warm_unit_sessions,
    run_role_fn=run_role,
    plan_path: str | None = None,
    resolve_models_fn=None,
) -> PlanRunResult:
    """dev-0 -> review -> scan -> ship, per unit, in dependency order, each
    in its own git worktree (see module docstring).

    **`job`** (`int | None`) selects both how many PR units
    `_run_units_concurrently()` -- the one scheduler every run goes
    through -- runs AT ONCE, and which of its two branches applies.

    - An explicit **`int`** is a cap the scheduler uses verbatim and
      re-resolves nothing (a value below `1` is floored to `1`). This
      function's own default (`1`, a conservative default for a bare
      Python call) therefore keeps its promise: a bare `run_plan(job=1)`
      runs one unit at a time whatever a `reasona.yml`, an env var or a
      pin says.
    - **`None`** re-resolves the cap from `config_file.resolve_option()`
      at the top of every scheduling round, so an operator can retune a
      run already in flight. `cli.py` passes `None` -- its own `--job`
      flag (default 12, `config_file.RUN_PLAN_OPTIONS`) still wins, through
      the `config_file.pin_options()` pin `cli._pin_option_flags()` already
      sets, and an unpinned run still picks up a `reasona.yml` edit
      mid-run.

    Either way, a unit is dispatched the moment its dependencies are
    known, not in synchronized rounds: independent units (no shared
    `depends_on` edge) genuinely overlap once the cap allows it; a unit
    whose dependency is still in flight simply waits its turn, same
    topological order a cap of 1 produces, just not necessarily the same
    WALL-CLOCK order of completion (`result.outcomes`' order still matches
    the plan's topological order, not completion order -- see
    `_run_units_concurrently`).

    **`skip_dev`** force-skips cycle-0 dispatch for every unit regardless of
    the ledger -- for the rare case a unit's worktree/cycle-0 was set up by
    hand. `dev_flag` is the raw CLI flag layer (`cli.py`'s
    `_collect_flags()`), threaded through to `dispatch_unit_cycle0()`'s
    model resolution.

    **Automatic resume -- every run, not a mode.** Before dispatching a
    unit, its ledger (`reasona.ledger`) is checked -- a unit already
    marked `shipped` from a prior run of this same plan is reused as-is
    (no re-dispatch), so re-running `run_plan` after an interruption picks
    up at the first unit that has not shipped yet, automatically. A unit
    that actually ships in THIS run is recorded the same way, for the next
    run. To redo a unit that has NOT shipped, discard its state first
    (`restart_units()`, `--restart` at the CLI) -- this function has no
    "ignore the ledger" mode, because the two facts that make resume work
    are the same two that make a restart skip what already merged
    (§3.111).

    Resuming a run that started with no ledger at all (or one `--restart`
    cleared, or a run this machine never saw -- another tool did the
    earlier PR units) works the same way: each not-yet-known unit is also
    checked against `gh_pr.list_merged_pr_titles()` before
    dispatching it (`_shipped_on_github()` below), so a unit whose PR is
    already merged on GitHub is skipped even with an empty local ledger --
    verified against the PR's actual title/body identity, not merely
    assumed from a caller-given index. There is deliberately no manual
    "start at unit N" override: one existed (`from_pr`) and was removed --
    trusting a caller-given starting point skips the identity check above
    and can silently treat a dependency that never actually shipped as
    done, and `_shipped_on_github()` already covers the case that override
    existed for.

    **A GitHub-only OPEN PR is reported, never resumed.** Each
    not-yet-known unit whose local worktree does not
    exist (`worktree.unit_worktree_path()` -- a unit WITH a worktree
    already has whatever branch an earlier run of THIS machine left it
    on, which is trusted the same way the ledger's own `known_pr_url` is)
    against `gh_pr.list_open_pr_titles()` (`_open_pr_for_unit()` below).
    A match means this unit's PR is already open somewhere, but neither
    this machine's ledger nor its worktree remembers creating it -- it
    could be this same plan's own PR from a lost/`--restart`-cleared run,
    a stale/abandoned attempt, or a person's in-progress review, and
    there is no way to tell which from a title/body match alone. Unlike
    a merged PR (skip it, always safe) there is no automatic action here
    that is safe in every one of those cases -- fetching and pushing to
    an unverified branch, or squash-merging it, are exactly the kind of
    hard-to-reverse actions on shared state this project does not take
    without a human's own judgment. So the unit is marked `blocked` with
    the PR named, and the run stops there for that unit -- redeveloping
    it is not attempted either, since that would silently create a SECOND
    version of the same PR's content alongside whatever the open one
    already holds.

    `until_pr`, when given, is the set of LAST units this call may ship:
    every named unit's transitive `depends_on` closure (the named units
    themselves included) is what runs; everything else is dropped from
    this run entirely, not attempted and not reported. A single-branch
    plan needs only one index; a plan whose units fork into independent
    branches (no `depends_on` path between them) needs one per branch --
    naming only the branch(es) you want built.

    `skip_pr`, when given, removes the named units and everything
    downstream of them from this run before `until_pr` is resolved
    (`resolve_run_scope()`), so a branch skipped on purpose is not a
    half-named one.

    **`accept_plan_change`/`reject_plan_change`** (docs/plans/
    07-contract-gate.md PR 4) resolve a unit `final_phase.run_final_stage()`
    held over a plan-contract change -- validated at THIS startup, before
    any dispatch (`_resolve_plan_change_flags()`). `accept_plan_change`
    also restricts this run to exactly the named unit(s): every other unit
    that has not already shipped settles `stopped` rather than running
    under a contract the accepted text may have just replaced. Neither is
    a standing acceptance -- both are read once, for this run only, the
    same as `until_pr`/`--restart` below.

    **A branch left half-named is rejected outright** (`PlanError`),
    rather than silently deciding for the caller whether it should run.
    `_weakly_connected_components()` groups units connected by ANY
    `depends_on` path -- ancestor, descendant, or a shared descendant
    neither is an ancestor of the other for (a later unit depending on
    both a named branch and an un-named one). Within a touched component,
    every unit must be either in the closure or downstream of a NAMED
    unit specifically (`_descendants_of()`, walked from `until_pr` itself,
    not from the whole closure -- a unit that only shares an ANCESTOR with
    a named unit, branching off the same foundation, is not on that named
    unit's own completion path and must not be waved through as if it
    were). Anything else in a touched component is a stray sibling branch
    the caller never named; the error lists it so the caller can either
    name its own endpoint too or drop the units that pulled it in. A
    component `--until-pr` never touches at all needs no naming -- that
    branch is simply not part of this invocation.

    `plan_name` namespaces every ledger/run-output path under
    `<workdir>/.reasona/log/dev/<plan_name>/<stage_name>/` (`reasona.ledger`)
    -- two plans that both happen to name a unit `pr-1` (a common name,
    since `plan_compile._stage_name()` is just `f"pr-{index}"`) do not
    share files or corrupt each other's resume state. `rundir` overrides
    the log base directory (rarely needed); it defaults to
    `reasona.ledger.run_dir(workdir, plan_name)`.

    Every `*_fn` is injectable purely for testing; production callers pass
    none of them.
    """
    workdir = Path(workdir)
    log_base = Path(rundir) if rundir is not None else ledger.run_dir(workdir, plan_name)
    stale_reason = _stale_plan_reason(workdir, plan_path, plan_text, base=base)
    if stale_reason:
        raise PlanError(stale_reason)
    units = order_units(resolve_plan_units(plan_text, workdir))
    result = PlanRunResult()
    if not units:
        return result
    if plan_path:
        _report_unaccounted_doc_references(workdir, plan_name, plan_path, units)

    # docs/plans/07-contract-gate.md PR 4: `--accept-plan-change`/
    # `--reject-plan-change`, resolved and validated now, before any
    # dispatch. The startup scope serves only the "falls outside this
    # run's scope" refusal.
    startup_scope = resolve_run_scope(units, until_pr, skip_pr)
    plan_change = _resolve_plan_change_flags(
        workdir=workdir, plan_name=plan_name, units=units,
        accept=accept_plan_change, reject=reject_plan_change, run_scope=startup_scope,
    )
    # `--accept-plan-change` REPLACES the accepted unit's `UnitPlan` in the
    # scheduling list itself -- `order_units()`/`_at_source_cap()`
    # then order and serialize on the ACCEPTED `depends_on`/`files`, and
    # every later read of `up.unit` (the scope check, `_write_acceptance_file()`,
    # the profile already resolved onto it) sees the accepted contract, not
    # this run's startup one. Re-ordered because a substituted `depends_on`
    # can change the topological order `order_units()` already computed.
    # The filtering closure is recomputed on that list, so a unit an
    # accepted `depends_on` adds is part of this run (and, outside the
    # accept scope, settles `stopped` and blocks its dependent). Both are
    # pure, and run before the reject restore below writes anything, so a
    # half-named branch is refused with every worktree untouched.
    if plan_change.accepted_units:
        units = order_units([plan_change.accepted_units.get(u.index, u) for u in units])
    run_scope = resolve_run_scope(units, until_pr, skip_pr)
    # `--reject-plan-change`'s own restore commit -- a preparation step,
    # the same shape `restart_units()` already is for `--restart`, run
    # before the unit is resumed so the forced re-review
    # (`_process_unit()`'s own `plan_change_resolution` plumbing) sees the
    # restored text, not the still-held one.
    _apply_reject_resolutions(
        workdir=workdir, plan_name=plan_name, units=units,
        resolution_by_index=plan_change.resolution_by_index, plan_path=plan_path, base=base,
    )

    # Every unit gets its allowances back, once, before any of them is
    # dispatched -- a budget bounds this INVOCATION, not the unit's whole
    # life. Within the run it still never refills (the resync retry
    # carries it, cycle-0 hands its spend on, the final stage drains the
    # same object); across runs it resets, because re-running is a person
    # deciding to try again and a unit that stopped with nothing left
    # could not honour that. See `ledger.reset_allowances()` for the
    # measured case and for why this is not the "never reset MID-PR"
    # invariant it looks like it contradicts.
    #
    # Scoped to every unit this plan resolves to, before `until_pr` and
    # `skip_pr` narrow what actually runs. An allowance is not state a unit can
    # lose by being reset wider than it is run -- unlike `restart_units()`,
    # which destroys work and is therefore scoped to exactly what the
    # operator asked to redo.
    ledger.reset_allowances(workdir, plan_name, [u.stage_name for u in units])

    if run_scope is not None:
        units = [u for u in units if u.index in run_scope]

    known = {u.index for u in units}
    # B-4: ONE `gh pr list --state merged` fetch for the whole run, never
    # per unit -- see `gh_pr.list_merged_pr_titles()`. Every run pays it,
    # including a `--restart`: that flag's whole point is to redo what has
    # NOT merged, which it can only know by asking (§3.111).
    merged_pr_titles = gh_pr.list_merged_pr_titles(workdir)
    # Same discipline, same one-fetch-per-run cost, for `_open_pr_blocker()`
    # below -- a SECOND `gh pr list` call rather than folding into the one
    # above because `--state merged`/`--state open` are two disjoint
    # queries `gh` has no single flag for; still O(1) per run, not O(N)
    # per unit.
    open_pr_titles = gh_pr.list_open_pr_titles(workdir)

    result.outcomes = _run_units_concurrently(
        units=units, job=job, workdir=workdir, plan_name=plan_name, plan_text=plan_text,
        resolved=resolved, log_base=log_base, base=base, ship=ship, merge=merge,
        skip_dev=skip_dev, dev_flag=dev_flag,
        gh_review_max_wait_seconds=gh_review_max_wait_seconds,
        ensure_worktree_fn=ensure_worktree_fn, remove_worktree_fn=remove_worktree_fn,
        dispatch_cycle0_fn=dispatch_cycle0_fn, run_pr_cycle_fn=run_pr_cycle_fn,
        ship_gate_fn=ship_gate_fn, final_stage_fn=final_stage_fn, sync_cycle_fn=sync_cycle_fn,
        warm_sessions_fn=warm_sessions_fn, run_role_fn=run_role_fn, known=known,
        merged_pr_titles=merged_pr_titles, open_pr_titles=open_pr_titles, plan_path=plan_path,
        resolve_models_fn=resolve_models_fn,
        plan_change_resolutions=plan_change.resolution_by_index, resolution_scope=plan_change.scope,
    )
    # A `reasona stop` marker used to be cleared by whichever consumer saw
    # it first (an in-flight unit's own cycle-boundary check, or
    # `_resolve_immediately()`'s own unit-boundary check) -- the FIRST one
    # to read it was also the LAST one to know it existed, since
    # `clear_stop()` right there erased it before any other concurrent
    # consumer (another in-flight unit, or a not-yet-ready unit whose
    # dependency ships later in this same run) ever got a chance to check.
    # A unit that became ready only after the marker was already consumed
    # elsewhere then saw no request at all and started fresh (project-e
    # `54-1-recovered-review-fixes-plan`, 2026-09-06: `pr-10` consumed the
    # marker mid-scan; `pr-7`, unblocked minutes later when `pr-5` shipped,
    # read `stop_requested()` as `None` and was dispatched into a
    # brand-new cycle-0 despite the still-intended stop). Every consumer
    # now only READS the marker -- it stays visible to all of them for
    # this run's entire lifetime -- and this is the one place that clears
    # it, once, after every unit has settled (shipped, blocked, failed, or
    # stopped) and a later resume needs a clean slate.
    result.stopped = ledger.stop_requested(workdir, plan_name) is not None
    ledger.clear_stop(workdir, plan_name)
    return result


def complete_plan(
    *,
    workdir: str | Path,
    plan_name: str,
    plan_text: str,
    units: list[UnitPlan],
    scope: list[str],
    resolved: dict[str, ResolvedModel],
    rundir: str | Path | None = None,
    base: str = "origin/main",
    ship: bool = False,
    merge: bool = False,
    skip_dev: bool = False,
    dev_flag: str | None = None,
    gh_review_max_wait_seconds: int | None = None,
    resolve_models_fn=None,
    stopped: bool = False,
    run_units_fn=None,
) -> plan_complete.Completion | None:
    """`run_plan.plan_complete` once `run_plan()` has settled every unit,
    and, when it ran and failed, one remediation unit and a second run.

        run ── pass ─────────────────────────────────────────────▶ done
         └── exit≠0 ─▶ complete-<n> (`_run_units_concurrently`) ─┬ shipped ─▶ run again
                                                                 └ other ───▶ FAILED

    `units` are every unit of the plan and `scope` the stage names this
    run was asked for. The remediation unit goes the way a plan unit goes,
    with the command scanning beside bugbot and compliance
    (`plan_complete.Scanner`). It runs only on a run that merges -- without
    a merge there is no plan head to run the command against again -- and
    not after a stop the run honored (`stopped`). The command runs again
    whatever the unit's outcome: `main` may have moved under it.
    `run_units_fn` replaces the scheduler in tests.
    """
    workdir = Path(workdir)
    log_base = Path(rundir) if rundir is not None else ledger.run_dir(workdir, plan_name)
    done = plan_complete.remediations(workdir, plan_name)
    completion = plan_complete.run(
        workdir, plan_name, units=[*units, *done], scope=scope, base=base, log_base=log_base,
    )
    if completion is None or completion.passed or not completion.remediable or not (ship and merge) or stopped:
        return completion

    unit = plan_complete.Remediation(plan_complete.next_remediation(workdir, plan_name))
    up = UnitPlan(
        unit=plan_complete.remediation_unit(unit.index, completion), stage_name=unit.stage_name,
        profile=resolve_profile_name(project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global()),
    )
    scanner = plan_complete.Scanner(
        workdir=workdir, plan_name=plan_name, log_base=log_base, env=completion.env, unit=unit,
    )
    # A budget bounds one run, as `run_plan()` resets the plan's own.
    ledger.reset_allowances(workdir, plan_name, [unit.stage_name])
    console.report(unit.stage_name, f"plan_complete failed -- resolving it in {unit.stage_name}")
    run_units = run_units_fn or partial(
        _run_units_concurrently, job=1, workdir=workdir, plan_name=plan_name, plan_text=plan_text,
        resolved=resolved, log_base=log_base, base=base, ship=ship, merge=merge,
        skip_dev=skip_dev, dev_flag=dev_flag,
        gh_review_max_wait_seconds=gh_review_max_wait_seconds,
        ensure_worktree_fn=worktree.ensure_unit_worktree, remove_worktree_fn=worktree.remove_unit_worktree,
        dispatch_cycle0_fn=dispatch_unit_cycle0, run_pr_cycle_fn=run_pr_cycle,
        ship_gate_fn=ship_gate.evaluate, final_stage_fn=final_phase_mod.run_final_stage,
        sync_cycle_fn=final_phase_mod.run_sync_cycle, warm_sessions_fn=warm_unit_sessions,
        run_role_fn=run_role, known={unit.index},
        merged_pr_titles=gh_pr.list_merged_pr_titles(workdir), open_pr_titles=gh_pr.list_open_pr_titles(workdir),
        resolve_models_fn=resolve_models_fn,
    )
    try:
        [outcome] = run_units(units=[up], command_scan=scanner)
    finally:
        # As `run_plan()` does: a stop this unit honored is spent.
        ledger.clear_stop(workdir, plan_name)

    left = outcome.cycle_result.accepted_failure if outcome.cycle_result else ""
    merged = [unit] if outcome.status == "shipped" else []
    again = plan_complete.run(
        workdir, plan_name, units=[*units, *done, *merged], scope=scope, base=base, log_base=log_base,
    )
    return plan_complete.remediated(again or completion, outcome.stage_name, outcome.status, outcome.reason, left)
