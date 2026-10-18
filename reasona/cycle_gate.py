"""Deterministic cycle control: recheck routing, escalation, budget, fingerprints.

Zero-LLM logic. `reasona.pr_cycle` calls `evaluate()` before deciding
whether to dispatch a fix or recheck. It ran inside a `on_pre_task_create`
pluggy hook in an earlier design, where fix cycles were separate `legacy
run` invocations the driver could not see coming; the driver now owns the
loop, so the decision happens where the budget and trackers already live
(see `reasona.plugin` on why the hook half was removed rather than kept
alongside). Ports dev-ralf's `cycle_gate.py` + the renewal contract
(dev-ralf-renewal-claude.md §3.5, §3.8, §3.9) onto the former framework's task model.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from reasona import ci_gate
from reasona.config_file import RUN_PLAN_DEFAULTS
from reasona.finding_adapter import MISSING_BLOCK_CAUSE, PR_META_PATH, Finding, ReviewResult, VerdictMismatch
from reasona.plan_compile import covers, is_source

# dev-ralf-renewal-claude.md §3.9 -- stage caps + one binding total.
# Every value matched against `target-dev-plugins/plugins/dev/
# skills/dev-ralf/tools/budget.py`'s `STAGE_CAPS` (the single authority
# there since it absorbed the arithmetic worker.md used to restate) and
# worker.md's own section headings: review 8, scan 8, final 3, sync 3,
# ship 3, total 16.
#
# `final` moved 3 -> 2 -> 3 across two parity passes and is worth reading
# as one story rather than three: reasona ran 3, a source-level check
# found worker.md at 2 and aligned this to 2 (docs/ARCHITECTURE.md
# §3.14.6), and both projects were then raised back to 3 by the same
# operator decision -- dev-ralf in `5ff9641`, reasona here (§3.14.8).
# The two are consistent at 3; nothing here is a deliberate divergence.
#
# 3 -> 5: 01-4-review-ship-hardening (2026-08-27) hit this cap while
# `final_audit` was still finding genuinely different real findings each
# cycle (not repeating the same one) -- 3 attempts was not always enough
# room to converge before "budget exhausted" gave up. This ledger's own
# progress never persists `final_cycles` across a resumed run (unlike
# review/scan), so the cap is the only thing bounding how many real
# attempts one invocation gets; raised to match `target-dev-plugins`'
# `budget.py STAGE_CAPS["final"]`, itself raised for the identical reason
# on the identical plan the same day.
# These five, and every other `MAX_*`/`*_WINDOW`/`*_TIMEOUT` constant below,
# are now just this module's DEFAULT reading of `config_file.DEFAULT_LIMITS`
# -- an operator overrides any of them per-project or globally via
# `dev-limits:` in `reasona.yml` (`config_file.resolve_dev_limit()`), and a
# caller that resolves fresh at every judgment (rather than once, cached)
# can have that edit take effect mid-run. The module-level names below stay
# as the hardcoded fallback and as every function's own default argument,
# so nothing that already calls this module with no `limits=` argument
# changes behavior.
MAX_REVIEW_CYCLES = RUN_PLAN_DEFAULTS["review_cycles"]
MAX_SCAN_CYCLES = RUN_PLAN_DEFAULTS["scan_cycles"]
MAX_FINAL_CYCLES = RUN_PLAN_DEFAULTS["final_cycles"]
MAX_SYNC_CYCLES = RUN_PLAN_DEFAULTS["sync_cycles"]
MAX_CYCLE0_CYCLES = RUN_PLAN_DEFAULTS["cycle0_cycles"]
MAX_TOTAL_FIX_CYCLES = RUN_PLAN_DEFAULTS["total_fix_cycles"]

# Widened from worker.md's original "ONE escalation per PR" and
# `ConvergenceTracker`'s original 3-cycle window after a real run
# (docs/plans/01-4-review-ship-hardening.md PR 2) failed on its FIRST
# escalation attempt: the escalated (opus) fix addressed only the single
# most severe finding of three and silently left two MEDIUM ones
# untouched, so the PR never got a genuine second attempt at those before
# `ConvergenceTracker.diverging()` (then window=3) declared it stalled.
# `MAX_ESCALATIONS` gives a stalled PR a second, independent escalated fix
# rather than stopping the world on the first one's incomplete result;
# `CONVERGENCE_WINDOW` gives ordinary (non-recurring-key) non-convergence
# two more cycles to actually show a trend before giving up on it.
#
# Widened again, 2 -> 3, after docs/plans/02-plan-document-ship.md PR 1
# (2026-08-31): the escalation budget is spent per-PR, not per-key, and
# this PR's two escalations had already gone to two EARLIER, unrelated
# findings (a `build`/`_porcelain_path` pair, then a `scope_guard` one)
# before a THIRD, genuinely distinct finding (`_neutralize_refs`) ever
# needed one -- so a dev misread that finding once, self-reported it
# fixed, and the very next cycle's recurrence hit stop-the-world with
# zero escalated attempts ever spent on it. A PR whose units each raise
# several distinct findings across their lifetime can exhaust this pool
# on early, unrelated ones before a later one gets a fair shot -- one
# spare escalation is not enough headroom for that ordinary case, the
# same reasoning that raised this from 1 to 2 the first time. Three
# escalations plus a 5-cycle convergence window was 8 cycles at the
# outside -- exactly at `MAX_SCAN_CYCLES`/`MAX_REVIEW_CYCLES` (8).
#
# Raised again, 3 -> 5, to the value target-repo ran with by hand
# (docs/ARCHITECTURE.md §3.118), with `MAX_REVIEW_CYCLES` raised to 10 so
# review keeps that same "exactly at it" worst case. Scan stayed at 8, so
# there the stage cap binds two cycles before the last escalations could --
# the pool is per PR, not per stage, so a scan that runs short spends only
# what it reaches.
MAX_ESCALATIONS = RUN_PLAN_DEFAULTS["escalations"]
CONVERGENCE_WINDOW = RUN_PLAN_DEFAULTS["convergence_window"]

# The final audit's own window, narrower because its stage cap is narrower.
# `CONVERGENCE_WINDOW` (5) was sized against a stage cap of 8; against
# `MAX_FINAL_CYCLES` (originally 5, then 6, now 10 -- see that constant's own
# comment) a window that size can only ever be evaluated on the very cycle
# the budget check already terminates, so wiring the default there would
# be indistinguishable from not wiring it at all. 3 is the value
# `CONVERGENCE_WINDOW` itself carried before it was widened, and the
# widening's reason -- leaving an escalated fix room to show a trend -- has
# little force in a stage whose only cross-cycle escalation trigger is
# `observed_recurrence` (the audit is a single role, so no
# cross_reviewer_convergence, and it routes no recheck, so no
# scope_exceeded) -- `diverging` (the fourth trigger,
# `RecurrenceTracker.escalation_decision()`'s own docstring) is available
# here too, but only fires once this same window has already run out, so
# it cannot shorten the window's own case for staying narrow. Seven of ten
# cycles remain after `observed_recurrence` can first fire -- three of six
# before `MAX_FINAL_CYCLES` went to 10, and "two of five" before that.
FINAL_CONVERGENCE_WINDOW = RUN_PLAN_DEFAULTS["final_convergence_window"]

# `ship_gate`'s acceptance axis used to have no fix loop at all -- the first
# failure terminated the unit immediately, unlike every other check in this
# pipeline (review/scan/final_audit/sync all dispatch a bounded dev-fix
# before giving up). That made a genuinely fixable acceptance failure
# terminate the unit with zero attempts at a real fix. `MAX_SHIP_CYCLES`
# bounds dev's chance to fix a failing acceptance criterion the same way
# every other stage is bounded. This budget being exhausted is still a
# `blocked` outcome, not a `failed` one -- see final_phase.py's module
# docstring: everything past review/scan (sync, final_audit, ship_gate,
# final-phase non-convergence) reports `blocked` when its own bounded
# dev-fix attempts run out, since by that point three independent roles
# have already vetted the code and a stall this late is an anomaly to
# investigate, not an ordinary review-found defect.
MAX_SHIP_CYCLES = RUN_PLAN_DEFAULTS["ship_cycles"]

#: Each stage's own hardcoded cap, by the `spend()`/`can_spend()` stage
#: name -- the fallback when a `limits` dict carries no key for it.
_STAGE_DEFAULTS = {
    "review": MAX_REVIEW_CYCLES,
    "scan": MAX_SCAN_CYCLES,
    "final": MAX_FINAL_CYCLES,
    "sync": MAX_SYNC_CYCLES,
    "ship": MAX_SHIP_CYCLES,
    "cycle0": MAX_CYCLE0_CYCLES,
}

# How many times the sync -> final_audit -> ship_gate tail re-verifies
# itself. A conflict resolved by `sync_cycle` or a fix made by
# `final_audit` both change the code AFTER the step before it already
# looked -- so either one, in the same round, means that round's verdict
# is stale and the whole tail runs again from sync. Bounded rather than
# unconditional: base moving again during our own tail processing is rare,
# and a plan whose target keeps moving faster than this pipeline can settle
# is not something retrying indefinitely would fix.
MAX_FINAL_PHASE_ROUNDS = RUN_PLAN_DEFAULTS["final_phase_rounds"]

# `/gh-review`'s own default `--max-cycle`. NOT a budget stage of its own --
# a ceiling on how many fix cycles ONE `/gh-review` invocation may run, the
# same shape as dev-ralf's `budget.py` `GH_REVIEW_MAX_CYCLE`, which likewise
# sits beside `STAGE_CAPS` rather than inside it. The effective value is
# `gh_review_cap()` below; the cycles themselves are charged to the `review`
# stage (worker.md -> *Fix budget accounting*: "After `/gh-review` returns,
# call `spend --stage review` once per reported `FIX_COMMITS`"). This used
# to be a sixth `gh_review` stage in `FixBudget` with its own cap, which
# handed gh-review 3 cycles ON TOP of review's 8 instead of out of them.
# Exhausting it is `blocked`, not `failed` -- same reasoning as
# `MAX_SHIP_CYCLES` above.
GH_REVIEW_MAX_CYCLE = RUN_PLAN_DEFAULTS["gh_review_max_cycle"]

# A sync conflict `run_sync_cycle()` classifies as SUBSTANTIVE (the dev
# role's own self-report -- see `final_phase.parse_conflict_kind()`) means
# the resolution changed code review/scan never saw, so `orchestrate.py`
# re-enters `pr_cycle.run_pr_cycle()` from scratch before the final stage
# is allowed to proceed to gh-pr/gh-review/squash-merge (worker.md's own
# mechanical/substantive distinction for conflict resolution -- a
# MECHANICAL resolution, e.g. import order or formatting, does not earn
# this; see `final_phase.NEEDS_REVIEW`).
#
# Unconditional, not round-capped -- matches dev-ralf exactly (worker.md
# §228/§277 have no numbered bound here, just "re-enter ... loop back to
# retry"). reasona used to bound this at a `MAX_SUBSTANTIVE_RESYNC_ROUNDS`
# retry count (removed) AND reset the whole shared fix-cycle budget on every
# retry (also fixed -- `pr_cycle.run_pr_cycle()`'s `carried_budget` param) --
# a double divergence from dev-ralf's design that let a unit spend multiple
# fresh 16-cycle budgets instead of one 16-cycle budget per invocation
# (`BUDGET_STATE` "is never reset mid-PR", worker.md's *Result block*; a
# human re-running the command is not mid-PR -- `ledger.reset_allowances()`). The
# real backstop against runaway retries is the same one dev-ralf relies on:
# the shared budget itself running out (`run_sync_cycle()` refuses a
# conflict-fix dispatch once `can_spend("sync")` is False, returning
# `blocked`, never another `needs_review`) -- see `docs/ARCHITECTURE.md`
# §3.23 for the full incident.

# The rule this section states: a MUST_FIX key surviving one completed fix
# earns exactly one bounded escalation of the dev role to a stronger model
# before the PR is declared FAIL. This is NOT the same mechanism as
# the former framework's `model_fallback` (exhaustion/429/503/529) or `cascade_router`
# (confidence-based auto-escalation) -- those stay constrained per
# CREDIT-BURN; this is our own hook logic, gated on non-convergence, bounded
# to one attempt, and always logged.
#
# There is no constant for the bound. An `ESCALATION_ATTEMPTS_ALLOWED = 1`
# sat here, referenced by nothing -- a leftover of an earlier count-the-
# attempts design. What actually enforces "once per PR" is
# `RecurrenceTracker.escalated`, the plain bool below (see its own comment
# for why a bool replaced the `set[str]` that came before it). A constant
# that reads like the knob but changes nothing when edited is worse than no
# constant, so the bound lives where it is enforced.

# How many times a role may come back INCONCLUSIVE before the PR is given up
# on. An INCONCLUSIVE role is one whose VERIFICATION did not run (dev-ralf-
# renewal §6) -- re-running it is the right first response, but only a bounded
# number of times: the condition is usually environmental (a tool missing, a
# service down) and does not improve by asking again.
MAX_INCONCLUSIVE_ATTEMPTS = RUN_PLAN_DEFAULTS["inconclusive_attempts"]


# NOTE: review-reuse fingerprinting (`three_dot_diff_hash` / `base_scope_hash`
# / a `Fingerprint` comparing plan-unit + patch + base-scope hashes) lived
# here and was removed. It was never called and never tested: the design it
# belonged to -- skip a re-review when the diff and its base are provably
# unchanged -- was carried over from dev-ralf §3.6 but no caller in this
# project ever reached it. Uncalled, untested code is a claim the codebase
# cannot back; the design is recorded in docs/ARCHITECTURE.md and can be
# rebuilt from there when there is a caller for it.


@dataclass
class FixBudget:
    review_cycles: int = 0
    scan_cycles: int = 0
    final_cycles: int = 0
    sync_cycles: int = 0
    ship_cycles: int = 0
    cycle0_cycles: int = 0
    total_used: int = 0

    def can_spend(self, stage: str, limits: dict | None = None) -> bool:
        """`limits`, when given, overrides this module's own hardcoded
        defaults for exactly the keys it carries -- resolve it fresh
        (`config_file.resolve_dev_limits()`) at every call for a `reasona.
        yaml` edit to change the very next decision. `None` (every existing
        caller) keeps today's behavior exactly."""
        limits = limits or {}
        cap = limits.get(f"{stage}_cycles", _STAGE_DEFAULTS[stage])
        used = {
            "review": self.review_cycles, "scan": self.scan_cycles,
            "final": self.final_cycles, "sync": self.sync_cycles,
            "ship": self.ship_cycles, "cycle0": self.cycle0_cycles,
        }[stage]
        return used < cap and self.can_spend_total(limits)

    def can_spend_total(self, limits: dict | None = None) -> bool:
        """Whether the unit's shared `total_fix_cycles` pool has a cycle left
        -- all a fix gate's CI repair round answers to beside its own
        per-fix cap (`ci_repair_rounds`)."""
        limits = limits or {}
        return self.total_used < limits.get("total_fix_cycles", MAX_TOTAL_FIX_CYCLES)

    def spend_total(self) -> None:
        self.total_used += 1

    def spend(self, stage: str) -> None:
        if stage == "review":
            self.review_cycles += 1
        elif stage == "scan":
            self.scan_cycles += 1
        elif stage == "final":
            self.final_cycles += 1
        elif stage == "sync":
            self.sync_cycles += 1
        elif stage == "ship":
            self.ship_cycles += 1
        elif stage == "cycle0":
            self.cycle0_cycles += 1
        else:
            raise KeyError(f"unknown fix-budget stage {stage!r}")
        self.spend_total()

    def position(self, stage: str, limits: dict | None = None) -> str:
        """`(sync 1/6, total 1/16)` -- where one stage's spend stands, in
        the one spelling every budgeted fix loop reports it in.

        Every loop that spends a stage allowance prints this at each
        dispatch, so an operator reading a run can see a cap being
        approached before it binds. Two loops built the string inline and
        three printed a bare cycle number instead, which left three of the
        five caps invisible -- and `sync_cycles`/`ship_cycles` were widened
        on the mechanism alone, with the measurement deferred to exactly
        this output (docs/ARCHITECTURE.md 3.112). A cap nobody can see
        reached is a cap nobody can judge.

        `limits` resolves the same way `can_spend()`'s does, so the number
        shown is the one the next decision will actually use.
        """
        limits = limits or {}
        used = {
            "review": self.review_cycles, "scan": self.scan_cycles,
            "final": self.final_cycles, "sync": self.sync_cycles,
            "ship": self.ship_cycles, "cycle0": self.cycle0_cycles,
        }[stage]
        cap = limits.get(f"{stage}_cycles", _STAGE_DEFAULTS[stage])
        return f"({stage} {used}/{cap}, {self.total_position(limits)})"

    def total_position(self, limits: dict | None = None) -> str:
        """`total 5/20` -- the shared pool's half of `position()`, alone for
        a spend that answers to no stage."""
        limits = limits or {}
        return f"total {self.total_used}/{limits.get('total_fix_cycles', MAX_TOTAL_FIX_CYCLES)}"

    def gh_review_cap(self, limits: dict | None = None) -> int:
        """How many fix cycles ONE `/gh-review` invocation may run --
        dev-ralf `budget.py`'s `gh_review_cap()` verbatim:
        `max(0, min(GH_REVIEW_MAX_CYCLE, total - total_used))`. Floored at
        zero so an already-exhausted pool yields 0 rather than a negative
        cap the caller would have to special-case. `limits` overrides the
        two hardcoded defaults the same way `can_spend()`'s does.
        """
        limits = limits or {}
        gh_cap = limits.get("gh_review_max_cycle", GH_REVIEW_MAX_CYCLE)
        total_cap = limits.get("total_fix_cycles", MAX_TOTAL_FIX_CYCLES)
        return max(0, min(gh_cap, total_cap - self.total_used))

    # JSON roundtrip -- the ledger (reasona.ledger) checkpoints this
    # every cycle so a resumed run does not re-litigate a budget an
    # interrupted run had already spent. Every field is a plain int, so
    # this is asdict()/the constructor, named for symmetry with the other
    # two trackers below (RecurrenceTracker.escalated needs real conversion).
    def to_dict(self) -> dict:
        return {
            "review_cycles": self.review_cycles, "scan_cycles": self.scan_cycles,
            "final_cycles": self.final_cycles, "sync_cycles": self.sync_cycles,
            "ship_cycles": self.ship_cycles, "cycle0_cycles": self.cycle0_cycles,
            "total_used": self.total_used,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "FixBudget":
        return cls(
            review_cycles=d.get("review_cycles", 0), scan_cycles=d.get("scan_cycles", 0),
            final_cycles=d.get("final_cycles", 0), sync_cycles=d.get("sync_cycles", 0),
            ship_cycles=d.get("ship_cycles", 0),
            # Absent from any ledger written before cycle-0 joined the
            # shared budget; those rounds were never counted anywhere, so
            # 0 is the honest reading, not a loss.
            cycle0_cycles=d.get("cycle0_cycles", 0),
            # A ledger written while gh-review had its own sixth stage
            # carries `gh_review_cycles`; those cycles are already inside
            # `total_used`, so dropping the field loses no accounting.
            total_used=d.get("total_used", 0),
        )


@dataclass
class RecurrenceTracker:
    """Tracks how many completed fixes a MUST_FIX key has survived."""

    survived: dict[str, int] = field(default_factory=dict)
    # `MAX_ESCALATIONS` escalations per PR, not per key -- widened from
    # worker.md's original "ONE escalation per PR, and it is capped ... not
    # an uncapped ladder" after a real run's first (and only, at the time)
    # escalated fix addressed just one of three findings and left the PR
    # with no further attempt (see `MAX_ESCALATIONS`'s own comment for the
    # incident). Still capped, still per-PR rather than per-key: a set of
    # escalated keys here would let a PR escalate once per DISTINCT key,
    # the uncapped ladder the original wording forbade and this widening
    # does not reopen.
    escalation_count: int = 0
    # Last cycle's MUST_FIX keys. `observed_recurrence` is the INTERSECTION
    # of this cycle's keys with the previous cycle's
    # (`finding_merge.escalation_decision`: `set(current) & set(prior)`) --
    # `record_cycle()` used to increment `survived` for every MUST_FIX
    # present from cycle 2 on, counting a brand-new finding as one that had
    # "survived" a fix it was never subject to.
    previous_keys: set[str] = field(default_factory=set)
    # Last cycle's MUST_FIX findings themselves, which
    # `pr_cycle.restated_keys()` compares this cycle's against: a
    # reviewer rarely repeats its own wording, so `key()` alone missed every
    # restated finding in project-e plan 66 (0 of 28, §3.275).
    previous_findings: list[Finding] = field(default_factory=list)
    # The judge's mapping that `record_cycle()` applied THIS cycle, current
    # key -> the previous-cycle keys it restates. Evidence only: rebuilt
    # every cycle, so it is not persisted.
    restated: dict[str, list[str]] = field(default_factory=dict)

    def record_cycle(
        self, must_fix: list[Finding], restated: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        """Call once per cycle, BEFORE `evaluate()`, on EVERY cycle.

        A key only counts as having survived a fix when it was present in
        the immediately-preceding cycle too. Calling this every cycle (not
        only from cycle 2 on) is what keeps `previous_keys` accurate across
        a stage boundary: review exits with an empty MUST_FIX list, so the
        scan stage's first cycle intersects against an empty set and cannot
        inherit a review finding as a spurious recurrence.

        `restated` maps a current key to the previous-cycle keys the
        recurrence judge read as the same defect in other words. Such a
        finding survived the last fix like an identical key, and continues
        the highest count among the keys it restates. A mapped key the
        previous cycle did not raise is ignored: it says nothing about the
        last fix.
        """
        restated = restated or {}
        current = {f.key() for f in must_fix}
        self.restated = {}
        for key in current:
            if key in self.previous_keys:
                self.survived[key] = self.survived.get(key, 0) + 1
                continue

            priors = [p for p in restated.get(key, ()) if p in self.previous_keys]
            if not priors:
                continue
            carried = max(self.survived.get(p, 0) for p in priors)
            self.survived[key] = max(self.survived.get(key, 0), carried) + 1
            self.restated[key] = sorted(priors)
        self.previous_keys = current
        self.previous_findings = list(must_fix)

    def clear(self, key: str) -> None:
        self.survived.pop(key, None)
        self.previous_keys.discard(key)

    def escalation_decision(
        self, must_fix: list[Finding], *,
        convergent_keys: set[str] | None = None,
        route_full: bool = False,
        diverging: bool = False,
        max_escalations: int = MAX_ESCALATIONS,
    ) -> tuple[str, str | None]:
        """`("proceed"|"escalate"|"fail", trigger)` -- a whole-cycle decision,
        mirroring `finding_merge.escalation_decision`'s priority order. Its
        cap of ONE escalation is a deliberate divergence as of
        `MAX_ESCALATIONS` (see that constant's own comment) -- this project
        now allows up to `MAX_ESCALATIONS`, the source still allows one.

        The four triggers, highest priority first (worker.md ->
        *Deterministic dev escalation*, plus this project's own fourth),
        all OBSERVED signals, never a reviewer's own severity label:

        1. `cross_reviewer_convergence` -- >=2 independently dispatched
           reviewers flagged the same key THIS cycle
           (`finding_adapter.convergent_keys()`).
        2. `observed_recurrence` -- a key present now was ALSO present at
           the end of the prior cycle, i.e. it survived that cycle's fix
           (`record_cycle()` above).
        3. `scope_exceeded` -- the recheck route came back FULL, so the
           last fix's diff spilled outside the files its findings named,
           into more than tests and documents (`FULL_TESTS_DOCS`).
        4. `diverging` -- `ConvergenceTracker.diverging()` fired: no net
           reduction in MUST_FIX count over the window, EVEN THOUGH the
           first three triggers all stayed quiet the whole time. Lowest
           priority because it is the weakest, least specific of the four
           -- a real incident (target-repo) is exactly the
           gap this closes: three `final_audit` rounds each raised a
           DIFFERENT MUST_FIX key (so `observed_recurrence` never fired --
           no key ever survived to a second cycle), the stage runs one
           reviewer (so `cross_reviewer_convergence` never applies), and it
           runs no recheck routing (so `scope_exceeded` never applies
           either) -- `evaluate()` used to route `diverging` straight to
           `"fail"`, BYPASSING escalation entirely, so a PR failing in
           exactly this pattern never got the stronger model OR the
           widened `role_prompt.fix_task(broaden_sweep=True)` sweep any
           other trigger's escalation already earns.

        Once the PR's `MAX_ESCALATIONS` escalations are all spent, a key
        that survives the last escalated fix verbatim, or a `diverging`
        window with no other exhausted trigger to explain it, is
        stop-the-world (`"fail"`), never a further escalation; anything
        else -- a restatement the recurrence judge paired included --
        simply proceeds with an ordinary fix. `recurring` is checked first
        in that exhausted-budget fail, matching `evaluate()`'s own stated
        priority: its reason is the more specific of the two when both
        apply.
        """
        current = {f.key() for f in must_fix}
        recurring = {k for k in current if self.survived.get(k, 0) >= 1}

        if self.escalation_count >= max_escalations:
            # Only a key repeated verbatim stops the unit. A restatement the
            # judge paired (§3.275) proceeds with an ordinary fix: in project-e
            # plan 66 that fail would have stopped two units the next
            # ordinary fix carried to a pass.
            if recurring - self.restated.keys():
                return "fail", "observed_recurrence"
            if diverging:
                return "fail", "diverging"
            return "proceed", None
        if convergent_keys and (convergent_keys & current):
            self.escalation_count += 1
            return "escalate", "cross_reviewer_convergence"
        if recurring:
            self.escalation_count += 1
            return "escalate", "observed_recurrence"
        if route_full:
            self.escalation_count += 1
            return "escalate", "scope_exceeded"
        if diverging:
            self.escalation_count += 1
            return "escalate", "diverging"
        return "proceed", None

    def to_dict(self) -> dict:
        # Sets have no JSON literal, so `previous_keys` round-trips as a
        # sorted list (sorted only for a stable ledger diff -- membership is
        # what `record_cycle()` actually uses). `escalated` keeps its
        # original key name for ledger continuity even though the value is
        # now a count, not a bool -- `from_dict()` reads every shape this
        # key has ever carried.
        return {
            "survived": dict(self.survived),
            "escalated": self.escalation_count,
            "previous_keys": sorted(self.previous_keys),
            "previous_findings": [f.to_dict() for f in self.previous_findings],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RecurrenceTracker":
        # Three shapes this key has carried, oldest first: a `set[str]` of
        # escalated keys serialized as a LIST (non-empty meant "spent");
        # a per-PR `bool` (the ONE-escalation design); and now an `int`
        # count (this widening). A ledger written by any earlier build
        # still deserializes -- each older shape reads as "as many
        # escalations as it could ever have meant" under its own design,
        # never silently granting extra escalations to an in-flight PR
        # a resume picks back up.
        raw = d.get("escalated", False)
        if isinstance(raw, bool):
            escalation_count = 1 if raw else 0
        elif isinstance(raw, int):
            escalation_count = raw
        else:
            escalation_count = 1 if len(raw) > 0 else 0
        return cls(
            survived=dict(d.get("survived", {})),
            escalation_count=min(escalation_count, MAX_ESCALATIONS),
            previous_keys=set(d.get("previous_keys", [])),
            previous_findings=[Finding.from_dict(f) for f in d.get("previous_findings", [])],
        )


@dataclass
class ConvergenceTracker:
    """Tracks whether MUST_FIX COUNT is actually falling across cycles.

    **The hole this closes.** `RecurrenceTracker` only fires when the SAME
    finding key survives a fix. A PR whose every cycle produces a fresh set
    of MUST_FIX keys therefore gets `PROCEED` forever and burns the entire
    stage cap (8 cycles) before failing -- the most expensive failure mode
    in the budget, and the one `recheck_route()` cannot help with, since
    that only lowers the cost of each cycle, never the number of them.

    dev-ralf's escalation trigger was `cross_reviewer_convergence` (two
    reviewers naming the same location). This is its missing temporal dual:
    agreement across CYCLES rather than across reviewers. Both exist for
    the same reason -- a single observation is weak evidence, so the gate
    waits for a second one before acting.

    Deliberately counts findings rather than judging them. "Is this PR
    getting better" is a question a model would answer with a narrative;
    `len(must_fix)` over a window answers it arithmetically, which is the
    only kind of answer this pipeline acts on.
    """

    counts: list[int] = field(default_factory=list)

    def record(self, must_fix_count: int) -> None:
        self.counts.append(must_fix_count)

    def diverging(self, window: int = CONVERGENCE_WINDOW) -> bool:
        """True once `window` cycles have passed with no net reduction.

        Compares the window's last count to its first: strictly fewer
        findings than `window` cycles ago is progress, anything else is
        not. Oscillation (3 -> 5 -> 3) reads as no progress, which is the
        intended reading -- it is a PR trading one defect for another, not
        one converging.

        Returns False until `window` cycles exist, so a PR is never failed
        before it has had a real chance to improve.
        """
        if len(self.counts) < window:
            return False
        recent = self.counts[-window:]
        return recent[-1] >= recent[0]

    def to_dict(self) -> dict:
        return {"counts": list(self.counts)}

    @classmethod
    def from_dict(cls, d: dict) -> "ConvergenceTracker":
        return cls(counts=list(d.get("counts", [])))


def recheck_route(repo: str, pre_fix_head: str, finding_files: set[str]) -> str:
    """BOUNDED | FULL -- dev-ralf-renewal-claude.md §3.8 / §8.4.

    fix_files subset of finding_files -> bounded (confirm + regression only).
    Any path outside finding_files -> full (the fix touched new ground, so
    the initial reviewer set re-runs a fresh omission hunt on it). When every
    such path is a test or a document/config file (`_supports_a_fix()`), the
    route is `FULL_TESTS_DOCS`: the same full review, but not `scope_exceeded`
    -- the fix prompt itself asks for those files (§3.270). This is a
    pure function of `git diff --name-only`, unrelated to any model's
    self-reported severity -- deliberately not routed by severity
    self-classification (dev-ralf-renewal-claude.md §3.3).

    **An EMPTY `fix_files` is never BOUNDED, even though the empty set is
    trivially a subset of `finding_files`.** A real incident (project-e plan 49
    PR2, 2026-08-22) hit exactly this: the dev-fix dispatch's own agent
    committed inside its OWN the former framework-managed sub-worktree, but that
    commit never landed on the unit branch `pre_fix_head..HEAD` is
    diffed against (the former framework's own "spawn, execute, merge" sequence --
    `legacy_dispatch.run_plan_file()`'s docstring -- did not merge it
    back; the commit was later found dangling via `git fsck
    --unreachable`, unreachable from any ref). `fix_files <= finding_files`
    is `True` for `fix_files = set()` regardless of WHY the diff is empty,
    so this silently routed a completely unfixed PR to `"BOUNDED"` --
    "confirm the narrow fix landed" on code that never changed at all,
    which would have had the SAME reviewer re-confirm a finding that was
    never addressed, misread as recurrence rather than as an infra failure
    with nothing to route on either narrowly OR broadly. `finding_files`
    itself being empty already returns `"FULL"` via `_safe_recheck_route()`
    before this function is even called; this closes the analogous gap for
    an empty `fix_files`.
    """
    out = subprocess.run(
        ["git", "-C", repo, "diff", "--name-only", f"{pre_fix_head}..HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout
    fix_files = {line.strip() for line in out.splitlines() if line.strip()}
    if fix_files and fix_files <= finding_files:
        return "BOUNDED"

    spill = fix_files - finding_files
    if spill and all(_supports_a_fix(p) for p in spill):
        return "FULL_TESTS_DOCS"
    return "FULL"


#: A path segment or file stem that marks a test, across the target
#: languages: `tests/x.rs`, `src/x/tests.rs`, `test_x.py`, `x_test.go`.
_TEST_DIRS = frozenset({"tests", "test", "__tests__"})
_TEST_STEMS = frozenset({"tests", "test"})
_TEST_PREFIX = "test_"
_TEST_SUFFIXES = ("_test", "_tests", ".test", ".spec")


def _supports_a_fix(path: str) -> bool:
    """Whether a file a fix touched beyond its findings is a test or a
    document/config file -- what `role_prompt.fix_task()` asks a fix to
    add (one regression test per case) or sweep (a stale claim)."""
    if not is_source(path, None):
        return True

    *dirs, name = path.split("/")
    stem = name.rsplit(".", 1)[0]
    if _TEST_DIRS.intersection(dirs) or stem in _TEST_STEMS:
        return True
    return stem.startswith(_TEST_PREFIX) or stem.endswith(_TEST_SUFFIXES)


@dataclass
class GateDecision:
    action: str  # "spawn_fix" | "spawn_fix_escalated" | "pass" | "fail" | "inconclusive_retry" | "session_retry" | "recheck_settled" | "abort"
    reason: str
    escalated_model: str | None = None
    # Which trigger produced an escalation -- worker.md's three
    # (`cross_reviewer_convergence` | `observed_recurrence` |
    # `scope_exceeded`) plus this project's own fourth, `diverging`
    # (`RecurrenceTracker.escalation_decision()`'s own docstring), None
    # when nothing escalated. dev-ralf's result block requires the first
    # three (`cycle_gate.ESCALATION_TRIGGERS`, validated by its `check_v2`)
    # -- `diverging` has no dev-ralf counterpart, since worker.md's own
    # `ConvergenceTracker` equivalent routes straight to a stop-the-world
    # fail with no escalation step. reasona records whichever trigger
    # fired through `cycles_log.record_decision` so an escalation is
    # attributable after the fact rather than only visible as a model swap.
    escalation_trigger: str | None = None
    # The inputs `escalation_decision()` weighed, for a FIX_REQUIRED cycle
    # only (`None` on every other gate -- there is no recurrence input to
    # record). See `evaluate()`'s own `evidence` block for why the verdict
    # alone is not enough to audit later.
    evidence: dict | None = None


#: How many paths a gate reason names before counting the rest -- a reason
#: is read as one console line and one cycles.jsonl row.
NAMED_PATHS_LIMIT = 5


def name_paths(paths: Sequence[str], limit: int = NAMED_PATHS_LIMIT, sep: str = ", ") -> str:
    """`a, b, c` -- or `a, b, c and N more` past `limit`. For a person reading
    a block reason or a console line, where forty paths would bury the
    sentence they belong to."""
    shown = sep.join(paths[:limit])
    rest = len(paths) - limit
    return f"{shown} and {rest} more" if rest > 0 else shown


#: How much of a finding's contract a block reason quotes.
_GIST_CHARS = 120


def _finding_gist(f: Finding) -> str:
    """`path:line symbol: contract` -- one finding, as a block reason names it."""
    line = f":{f.line}" if f.line is not None else ""
    symbol = f" {f.symbol}" if f.symbol else ""
    gist = " ".join((f.contract or f.note or "").split())
    if len(gist) > _GIST_CHARS:
        gist = gist[:_GIST_CHARS].rstrip() + "..."
    return f"{f.path}{line}{symbol}: {gist}" if gist else f"{f.path}{line}{symbol}"


def _outside_scope_note(must_fix: Sequence[Finding], scope: Sequence[str] | None) -> str:
    """What to do when every open finding sits outside the unit's `files:`
    (`scope`): dev may not edit there, so only the plan can give each one to
    a unit (project-e plan 64 PR 16, 47 such findings). `""` otherwise, or with
    no `scope` to judge by."""
    if scope is None or not must_fix:
        return ""
    if any(f.path.strip().lower() == PR_META_PATH or covers(f.path, list(scope)) for f in must_fix):
        return ""
    return (
        ". Every one sits outside this PR's files: -- give each line a unit in the plan on the base "
        "branch (this PR's files:, a later PR that depends_on this one, or kept_references for a "
        "line kept as a record) and resume"
    )


def _block_prefix(gate: str, must_fix_count: int, round_num: int | None, cycle: int | None) -> str:
    """Where a block fired, and what the cycle itself still holds -- the
    two facts a block message needs to be read correctly on its own.

    A peer session read the discard message, saw only the discard, and
    reported a defect that did not exist. It was looking at round 1's
    `cycle 3` (which passed) while the block came from round 2's `cycle 3`
    (which still required a fix): the final phase runs several rounds and
    each owns its own `c1`/`c2`/`c3`, so a cycle number identifies a cycle
    only once a round is named. `cycles.jsonl` does not carry the round
    either, so the message is the only place it can appear.

    The verdict half matters for the same reason. A block is the AND of
    two conditions -- findings are still open, and the fix that would have
    closed them never reached the surface -- and a message stating only
    the second reads as though the discard alone stopped the run.

    `review`/`scan` have no round axis and pass neither value, so the
    location clause degrades to nothing rather than inventing a `round 1`
    those stages never had.
    """
    where = ""
    if round_num is not None:
        where = f" at round {round_num}"
        if cycle is not None:
            where += f" cycle {cycle}"
    elif cycle is not None:
        where = f" at cycle {cycle}"

    return f"blocked{where}: this verdict still requires {must_fix_count} fix(es) (gate={gate})"


def _inconclusive_cause(result: ReviewResult) -> str:
    """Why an INCONCLUSIVE result carried no verdict, for the abort reason.

    An unsubstantiated FAIL is output the parser could not read, not a role
    that never ran: project-e plan 66 PR 11 bolded its section headings, and the
    abort sent the operator looking at the environment. A missing block is
    a role that ran and answered with something other than a review.
    """
    if result.mismatch is VerdictMismatch.UNSUBSTANTIATED_FAIL:
        return (
            "the role wrote VERDICT: FAIL but no MUST_FIX item could be read from its output; "
            "check the role's output for a section heading or item shape the parser does not read"
        )
    if result.missing_block:
        return MISSING_BLOCK_CAUSE
    return "verification never ran, which is an environment problem, not a code one"


def evaluate(
    result: ReviewResult,
    budget: FixBudget,
    stage: str,
    recurrence: RecurrenceTracker,
    inconclusive_attempts: int,
    escalation_model: str = "opus",
    convergence: ConvergenceTracker | None = None,
    convergence_window: int | None = None,
    convergent_keys: set[str] | None = None,
    route_full: bool = False,
    limits: dict | None = None,
    unchanged_since_last_fix: bool = False,
    last_fix_discarded: str | None = None,
    round_num: int | None = None,
    cycle: int | None = None,
    discard_retry_used: bool = False,
    last_fix_uncommitted: Sequence[str] | None = None,
    uncommitted_retry_used: bool = False,
    desc_fix_retry: bool = False,
    meta_landed: bool = False,
    session_retry_used: bool = False,
    all_settled_by_account: bool = False,
    settled_retry_used: bool = False,
    unseen_findings: bool = False,
    unseen_retry_used: bool = False,
    scope: Sequence[str] | None = None,
) -> GateDecision:
    """The single entry point `pr_cycle` calls before spawning a fix task.

    `convergence` is optional so existing callers keep their exact
    behaviour; when supplied, it adds the non-convergence exit described in
    `ConvergenceTracker` -- a PR that stops improving no longer fails
    outright at `convergence_window` cycles, it ESCALATES there instead
    (this module's own fourth trigger, `diverging`), falling through to a
    stage-cap fail only once escalations are exhausted too. See
    `RecurrenceTracker.escalation_decision()`'s own docstring for why.

    `convergent_keys` and `route_full` are two of worker.md's original
    three escalation triggers, passed separately rather than pre-unioned so
    `RecurrenceTracker.escalation_decision()` can apply dev-ralf's own
    PRIORITY ORDER and name which one fired: `convergent_keys` is
    `cross_reviewer_convergence` (`finding_adapter.convergent_keys()` --
    >=2 independently dispatched reviewers flagged the same key THIS
    cycle), `route_full` is `scope_exceeded` (this cycle's
    `recheck_route()` came back FULL after an actual prior fix). The third,
    `observed_recurrence`, comes from the tracker's own `survived` counts.
    The fourth, `diverging`, is derived from `convergence` right inside
    this function rather than taken as a caller-supplied parameter -- a
    caller that already passes `convergence` gets the trigger for free,
    with no second argument to keep in sync with it.

    `limits`, when given, overrides this module's own hardcoded defaults
    for any keys it carries (`config_file.DEFAULT_LIMITS`'s keys) --
    resolve it fresh (`config_file.resolve_dev_limits()`) at every call so
    a `reasona.yml` edit changes the very next decision rather than only
    the next process launch. `convergence_window` stays `evaluate()`'s own
    explicit parameter (unaffected -- a caller that passes a concrete int,
    e.g. `final_phase.py`'s `FINAL_CONVERGENCE_WINDOW`, keeps meaning
    exactly that); leaving it `None` falls through to
    `limits["convergence_window"]`, then this module's own default.

    `unchanged_since_last_fix`, when True, is a caller-supplied fact --
    THIS cycle's own `FIX_REQUIRED` verdict follows a PREVIOUS cycle's fix
    dispatch that produced no new commit `HEAD` the caller could observe
    (`pre_fix_head == post_fix_head` after `_run_dev_fix()` returned -- local
    HEAD, which is what every caller's next verdict re-reads). This is the
    WORKTREE signal alone -- see `meta_landed` for why it is kept apart
    from whether the PR's own metadata moved.
    Real incident (target-repo PR #1454): three escalated fix
    cycles ran to completion, each reporting the identical MUST_FIX, because
    the fix that supposedly addressed cycle 1's finding never reached the
    remote the audit re-reads every cycle -- `observed_recurrence` (the
    tracker's own repeat-finding signal, from wording similarity) never
    fired, since dispatching a FRESH escalated fix cycle that changes
    nothing is not the same shape as one MODEL repeating itself. This is a
    strictly higher-priority signal than any of `escalation_decision()`'s
    triggers below: those all reason about whether the FIX itself was
    effective, which presupposes the fix reached the surface being
    re-checked. Defaults False. The final audit has passed it since that
    incident; the review and scan loops since issue #33.

    `last_fix_uncommitted`, inside that same unchanged branch, names what
    the previous fix left MODIFIED in the worktree without committing.
    "Nothing committed" covers two opposite states: a role that did
    nothing, and a role that did the work and skipped `git commit`. The
    second is not a no-op -- the work is right there -- and one dispatch
    told which files it left can finish it. Measured on
    target-repo plan 56 PR 2: final-audit cycle 5 edited
    `docs/deployment.md`, never committed, and cycle 6 blocked the unit as
    a no-op with ten units skipped behind it; one commit recovered it. So
    this earns one retry, bounded by `uncommitted_retry_used` exactly as a
    discard is by `discard_retry_used` -- without the bound, a role that
    keeps editing and never committing would burn the stage's budget. The
    files may include leftovers the role did not mean to keep; the retry's
    prompt says so, and the role decides what to commit. This gate never
    commits anything itself.

    `desc_fix_retry`, when True, is the caller's own gate allowance
    for a `PR-DESCRIPTION-FIX` block the previous cycle wrote but this
    orchestrator could not apply (`final_phase._apply_description_fix()`
    returned a refusal or `_settle_failed_repair()` a rejection) --
    `docs/ARCHITECTURE.md` §3.147's own "An unapplied block earns one
    bounded retry." Checked BEFORE `unchanged_since_last_fix` and before
    `recurrence.escalation_decision()` below, taking priority over both:
    the previous dispatch DID produce a fix (the block), this orchestrator
    is the half that could not land it, so `unchanged_since_last_fix`'s
    no-op reading is wrong for this cycle, and `observed_recurrence`'s own
    exhausted-escalation fail would otherwise end the stage one cycle before any
    prompt could carry the reason -- exactly the same finding surviving to
    a SECOND cycle looks like from either signal's own evidence, with no
    way to tell the two apart from `result` alone. Bypassing them here,
    rather than only suppressing `unchanged_since_last_fix` at the call
    site, is what actually grants the retry regardless of which of the two
    would otherwise have fired. Still spends the shared `budget` like any
    other `spawn_fix` -- this is a priority ordering among FIX_REQUIRED
    exits, not a free cycle. How many cycles it is passed on is the
    CALLER'S bookkeeping (`final_phase.py`'s `last_desc_fix_reason` and
    `desc_fix_retry_used`), not anything tracked in here: this function is
    called once per cycle and has no memory of the last one. The caller
    passes it until the reason reaches a prompt that can use it, so on
    every such cycle the convergence record and the escalation evidence
    below are skipped along with the fail paths.

    `meta_landed`, when True, is the caller's own fact that the previous
    cycle's fix corrected the PR's own title or description (`final_phase.
    _apply_description_fix()` returned `_DESC_APPLIED`) -- kept OUT of
    `unchanged_since_last_fix` rather than folded into it, unlike an
    earlier version of this contract. A single dispatch can write a
    metadata correction AND a code commit the CI gate then discards (or
    leaves uncommitted): folding the two into one "landed" signal made
    `unchanged_since_last_fix` False whenever the metadata half landed,
    which skipped this whole branch -- discard/uncommitted priority
    included -- for a REPOSITORY finding that survived for a reason this
    branch exists to name. Checked only where `unchanged_since_last_fix`
    is already True and neither `last_fix_discarded` nor
    `last_fix_uncommitted` explains it: the previous cycle's code truly
    left `HEAD` where it was, but "no new commit" is the wrong reading of
    a cycle that fixed the description instead -- that one case, and only
    that one, is what `meta_landed` excuses from the generic no-op fail.

    `session_retry_used`, when True, bounds the retry `SESSION_LOST` grants
    the same way `discard_retry_used` bounds a discard's -- this function is
    stateless, so the caller (`pr_cycle.py`'s review/scan loops) carries a
    per-stage set of the role keys that already spent one and passes in
    "ANY role lost THIS cycle has already retried" (docs/plans/
    09-session-liveness.md PR 3, `[key: session-retry-budget]`) -- an
    intersection of this cycle's lost roles against the already-retried set,
    never a subset check: a MIXED batch where one role already spent its
    retry and a DIFFERENT role loses its own session for the first time in
    the same cycle must still abort on the first role's second loss, even
    though the second role alone would earn a fresh retry -- a subset check
    reads that mix as "not every lost role has retried yet" and grants the
    whole batch a retry, letting the first role ride the second's allowance
    to a third dispatch in the stage. A role key is the session-store role
    (`model.role`, e.g. `"review"`/`"recheck"`) paired with the dispatched
    `RoleRunResult.role`/label, never the label alone -- a FULL review
    cycle's first reviewer and a later bounded recheck cycle's first
    reviewer both dispatch under the same bare label but resolve two
    independent sessions, so the label alone would read the second's loss as
    the first role losing its session twice. Role granularity has to live in
    the caller because `finding_adapter.merge()` hands this function one
    result for the whole stage with the reviewers' identities already
    collapsed -- this flag alone cannot distinguish "the SAME role lost its
    conversation twice" from "a SECOND role lost its own, independent
    conversation," and only the first of those is out of retries. Defaults
    False, so a caller that never lost a session never
    has to think about it.

    `all_settled_by_account`, inside the same unchanged branch and checked AFTER
    discard/uncommitted (both explain a real change attempt that
    `all_settled_by_account` does not), is the caller's own fact that dev's account
    SETTLES every finding `result.must_fix` still holds -- declined with a
    stated reason, or claimed `fixed:` -- and still made no new commit
    (`fix_account.all_settled()`). Dev's own account never gates on its
    say-so (`fix_account`'s own module docstring: "trusting it enough to
    ACT on it would hand the builder a way to declare its own work done")
    -- what this earns is not a pass, only ONE bounded re-look by the
    REVIEWER itself against the CURRENT tree, with dev's stated account in
    view. Real incident (project-d plan 01, PR 7, 2026-09-22): a
    reviewer's MUST_FIX cited a line and a helper that a prior cycle had
    already deduplicated away. dev's first several cycles declined it with
    a reason (`declined_finding()` alone would have caught this), but a
    later cycle instead wrote `fixed: ... -- also satisfies prior
    contract` -- true, but no new commit followed, since the consolidation
    had already landed -- and that phrasing alone made this branch miss
    what was, to the gate, the identical unmoved-tree fact
    (`fix_account.all_settled()`'s own docstring). A plain re-run
    reproduced the reviewer's byte-identical stale output either way --
    there was no way to reach a genuine re-verification without a prompt
    that gives the reviewer something new to react to. `settled_retry_used`
    bounds it exactly as `discard_retry_used`/`uncommitted_retry_used`
    bound theirs: the SAME dev account is never spent twice, so a reviewer
    that reconfirms its own finding against the addendum still ends the
    stage on the ordinary no-op fail below, not on a second reconfirmation
    loop.

    `unseen_findings`, inside the same unchanged branch, is the caller's
    fact that `result.must_fix` holds a finding the previous fix dispatch
    never received. "Another dispatch would repeat the same no-op" is only
    true of findings that dispatch was given. Real incident (62-dev, project-e
    plan 62 PR 8, 2026-09-23): a restart's FULL re-review raised two new
    MUST_FIX on the unmoved tree, and the unit failed on them before dev
    ever saw them. `unseen_retry_used` bounds it like the retries above --
    a reviewer rewording the same finding every cycle still ends here.
    """
    limits = limits or {}
    if convergence_window is None:
        convergence_window = limits.get("convergence_window", CONVERGENCE_WINDOW)
    max_inconclusive = limits.get("inconclusive_attempts", MAX_INCONCLUSIVE_ATTEMPTS)
    max_escalations = limits.get("escalations", MAX_ESCALATIONS)

    gate = result.gate()

    if gate == "INCONCLUSIVE":
        # The caller MUST carry this count across cycles. It used to be passed
        # as a literal 0 by `pr_cycle`, which made this branch return
        # `inconclusive_retry` forever -- and because it returns before the
        # budget check below, no budget was ever spent and no cap was ever
        # reached. A role stuck on INCONCLUSIVE re-dispatched a real agent on
        # an unbounded loop.
        if inconclusive_attempts >= max_inconclusive:
            return GateDecision("abort", f"inconclusive retry budget exhausted ({max_inconclusive} attempts) -- {_inconclusive_cause(result)}")
        return GateDecision(
            "inconclusive_retry",
            f"attempt {inconclusive_attempts + 1}/{max_inconclusive}",
        )

    if gate == "ERROR":
        return GateDecision("abort", "role/model unavailable -- hard blocker, never swap")

    if gate == "SESSION_LOST":
        # The same inversion `_status_for_failed_dispatch()`'s own docstring
        # already made one step in (a timeout is not evidence the model is
        # down): a dispatch whose stored conversation a post-failure probe
        # confirmed gone is not evidence the role/model is unavailable
        # either -- "role/model unavailable" would be actively wrong here,
        # since the SAME model answered fine in the same cycle under a
        # different role (the observed run: `bugbot` passed while
        # `compliance` lost its session). A fresh session recovers this
        # cheaply, bounded by `session_retry_used` exactly as a discard is
        # by `discard_retry_used` -- see this function's own docstring.
        if session_retry_used:
            return GateDecision(
                "abort",
                "session lost for this role a second time in one stage -- hard blocker, never swap",
            )
        return GateDecision(
            "session_retry",
            "conversation for this role's session was confirmed gone -- retrying with a fresh session",
        )

    if gate in ("PASS", "PASS_WITH_NOTES"):
        return GateDecision("pass", gate)

    # FIX_REQUIRED
    if not budget.can_spend(stage, limits=limits):
        # Both caps, since either can be the one spent: the stage's own or
        # the unit's shared pool.
        return GateDecision("fail", f"fix budget exhausted {budget.position(stage, limits)}")

    # The inputs the escalation decision below is about to weigh, recorded
    # next to its verdict. Without them, a row saying "no trigger fired" is
    # indistinguishable from one where a trigger had no matching input to
    # fire on -- and the two call for opposite responses. That distinction
    # is not academic here: `observed_recurrence` has never fired once in
    # this repo's 240 recorded decisions, and the only way to tell a
    # correctly-quiet trigger from a dead one is to see the keys it
    # compared. target-dev-plugins hit the same wall from the other side
    # (2026-08-29) and could not settle, after the fact, whether its own
    # trigger was broken or simply had nothing to report.
    # Built before the retries and the unmoved-tree exits below, which
    # return before that weighing: their rows record the pairing too
    # (§3.275), and their fix reads `recurring_keys` (§3.331). `diverging`
    # stays None on those rows -- the convergence window is recorded only
    # past them.
    current_keys = {f.key() for f in result.must_fix}
    evidence = {
        "must_fix_keys": len(current_keys),
        "recurring_keys": sorted(k for k in current_keys if recurrence.survived.get(k, 0) >= 1),
        "restated_keys": {k: v for k, v in sorted(recurrence.restated.items()) if k in current_keys},
        "convergent_keys": sorted((convergent_keys or set()) & current_keys),
        "route_full": route_full,
        "diverging": None,
        "escalations_spent": recurrence.escalation_count,
    }

    # See this function's own docstring for `desc_fix_retry`. Checked before
    # BOTH the no-op fast-fail immediately below and `observed_recurrence`'s
    # own fail paths further down -- a repeated finding whose previous fix
    # WAS written (just not landed by this orchestrator) must not be read
    # as either kind of dead end.
    if desc_fix_retry:
        budget.spend(stage)
        return GateDecision(
            "spawn_fix",
            f"{_block_prefix(gate, len(result.must_fix), round_num, cycle)}, and the previous "
            "cycle's PR-DESCRIPTION-FIX block was not applied -- retrying with the pending reason "
            "before recurrence/no-op accounting could end the stage on it",
            evidence=evidence,
        )

    # See this function's own docstring for `unchanged_since_last_fix`.
    # Checked before spending another cycle on it: the previous fix already
    # ran and already failed to change what this verdict is re-checking, so
    # dispatching an identical retry would only repeat that failure at the
    # cost of the stage's remaining escalation budget.
    if unchanged_since_last_fix:
        # "dev produced nothing" and "dev produced a fix the CI gate threw
        # away" are indistinguishable from `HEAD`, and they call for
        # opposite responses -- the first means another dispatch repeats a
        # no-op, the second means there is work to read. 54-2 pr-1 was the
        # second, reported as the first, and the commit was found only by
        # hand.
        # Both branches below name WHERE they fired and WHAT this cycle
        # still holds against the code, not just what the last fix did --
        # see `_block_prefix()` for the misreading that omitting either
        # one produced.
        prefix = _block_prefix(gate, len(result.must_fix), round_num, cycle)
        if last_fix_discarded:
            # A discard is not the same dead end as a no-op. Dev DID write
            # something, and the CI gate threw it away once the repair rounds
            # its stage could pay for were spent or stopped changing the
            # failure (`ci_fix.run_rounds()`). The first discard earns one
            # retry from the pre-fix tree, carrying the CI output that ended
            # it, which the caller renders into the prompt -- a fresh attempt
            # at the findings, not another repair of a patch that would not
            # take one. `discard_retry_used` is the bound:
            # once that informed attempt has itself been discarded, a third
            # dispatch repeats a failure dev has already read.
            if not discard_retry_used:
                budget.spend(stage)
                return GateDecision(
                    "spawn_fix",
                    f"{prefix}, and the previous fix cycle's work was discarded by the CI "
                    f"gate ({last_fix_discarded[:12]}) -- retrying once from the pre-fix tree "
                    "with that CI output in the prompt",
                    evidence=evidence,
                )
            return GateDecision(
                "fail",
                f"{prefix}, and the previous fix cycle's work failed the CI gate, which "
                f"discarded it ({last_fix_discarded[:12]}, kept at "
                f"{ci_gate.DISCARDED_REF_PREFIX}/{last_fix_discarded}) -- "
                "the surface this verdict re-checks never saw it, so "
                "dispatching another fix would repeat the same discard",
                evidence=evidence,
            )
        if last_fix_uncommitted:
            # Did the work, skipped the commit -- see this function's
            # docstring. Checked AFTER the discard branch, deliberately: an
            # uncommitted edit that failed the CI gate is snapshotted and
            # reported as a discard, and that branch carries the CI output
            # explaining the failure. Both can be set at once -- the gate's
            # `reset --hard` leaves untracked files behind -- and the discard
            # wins.
            named = name_paths(last_fix_uncommitted)
            count = len(last_fix_uncommitted)
            if not uncommitted_retry_used:
                budget.spend(stage)
                return GateDecision(
                    "spawn_fix",
                    f"{prefix}, and the previous fix cycle made no commit but left {count} "
                    f"file(s) modified and never committed in the worktree ({named}) -- "
                    "retrying once with those files named, so the role can review them "
                    "and commit what belongs to its fix",
                    evidence=evidence,
                )
            return GateDecision(
                "fail",
                f"{prefix}, and the previous fix cycle again left {count} file(s) modified "
                f"but never committed ({named}), after a retry that named them -- the "
                "work is still in the worktree, uncommitted; another dispatch would "
                "repeat the omission",
                evidence=evidence,
            )
        if unseen_findings and not unseen_retry_used:
            budget.spend(stage)
            return GateDecision(
                "spawn_fix",
                f"{prefix}, and the previous fix cycle made no new commit, but this verdict "
                "holds finding(s) that fix never received -- dispatching once so dev sees them "
                "before failing",
                evidence=evidence,
            )
        if all_settled_by_account and not settled_retry_used:
            budget.spend(stage)
            return GateDecision(
                "recheck_settled",
                f"{prefix}, and dev's account settles every surviving finding (declined with a "
                "reason, or claimed fixed) and made no new commit -- reconfirming with the "
                "reviewer against the current tree once, with dev's stated account in view, "
                "before failing",
                evidence=evidence,
            )
        if not meta_landed:
            return GateDecision(
                "fail",
                f"{prefix}, and the previous fix cycle made no new commit, so the tree this "
                "verdict re-checks did not move -- dispatching another fix would repeat the "
                "same no-op. Still open: "
                + name_paths([_finding_gist(f) for f in result.must_fix], sep="; ")
                + _outside_scope_note(result.must_fix, scope),
                evidence=evidence,
            )
        # See this function's own docstring for `meta_landed`. Neither
        # discard nor uncommitted explains the unmoved tree above, so
        # without this the surviving repository finding(s) would be read
        # as a repeat of a no-op the previous cycle did not actually
        # commit -- it corrected the PR's own description instead, on a
        # cycle this verdict is not re-checking. That excuses only the
        # plain no-op fail above: it falls through to the same
        # recurrence/convergence accounting below rather than returning
        # `spawn_fix` unconditionally, so a finding that keeps surviving
        # while only the description changes still escalates or fails by
        # the same policy as any other cycle.

    # Recorded here so the window always reflects THIS cycle's count, but
    # CHECKED below, after recurrence -- the two rules are independent
    # exits that overlap on the same-key case, and recurrence's reason
    # ("this exact finding survived an escalated fix") is the more specific
    # of the two, so it should be the one reported when both apply.
    if convergence is not None:
        convergence.record(len(result.must_fix))

    # The exit recurrence structurally cannot reach on its own: findings
    # that keep changing identity every cycle never accumulate a survival
    # count. Computed here, fed into `escalation_decision()` below as its
    # fourth (lowest-priority) trigger rather than checked as a separate
    # unconditional fail -- see that method's own docstring on the
    # incident this closes.
    diverging = convergence is not None and convergence.diverging(convergence_window)
    evidence["diverging"] = diverging

    action, trigger = recurrence.escalation_decision(
        result.must_fix, convergent_keys=convergent_keys, route_full=route_full,
        diverging=diverging, max_escalations=max_escalations,
    )
    if action == "fail":
        if trigger == "diverging":
            return GateDecision(
                "fail",
                f"no net reduction in MUST_FIX over {convergence_window} cycles "
                f"(counts: {convergence.counts[-convergence_window:]}) -- not converging, "
                f"and {max_escalations} escalated fix(es) already spent",
                escalation_trigger=trigger,
                evidence=evidence,
            )
        return GateDecision(
            "fail",
            f"MUST_FIX key survived {max_escalations} escalated fix(es) -- stop-the-world",
            evidence=evidence,
        )

    if action == "escalate":
        budget.spend(stage)
        return GateDecision(
            "spawn_fix_escalated",
            f"{trigger} -- escalation {recurrence.escalation_count}/{max_escalations} before FAIL",
            escalated_model=escalation_model,
            escalation_trigger=trigger,
            evidence=evidence,
        )

    budget.spend(stage)
    return GateDecision(
        "spawn_fix", f"{len(result.must_fix)} MUST_FIX finding(s)", evidence=evidence,
    )
