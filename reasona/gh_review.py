"""Ports `/gh-review`'s auto-fix loop (`target-dev-plugins/
plugins/dev/skills/gh-review/SKILL.md` §3): poll `gh_review_watch`'s three
signals (CI, Compliance Review, Claude BugBot Analysis) on the PR's
current head SHA, dispatch dev against whatever is actionable, push once,
re-poll -- bounded by both a wall-clock budget and a cycle-count budget.

**Not every target repo has all three signals wired up.** CI's own
`gh_review_watch.parse_ci()` already treats "no CI configured" as passing,
conditional now on nothing being required there either --
`gh_review_watch.apply_required()` (`[key: required-wait]`) holds that
`passing` as a synthetic `pending` when a required check named nothing to
answer for it, and this loop's stall budget still bounds the wait either
way.
`watch.active_gates()` (a reasona-only extension, asked of GitHub once
per call) does the same for compliance/bugbot -- a gate whose workflow
GitHub will not run cannot post an artefact and is not waited on, so a repo
missing either or both integrations
still reaches `terminal` on CI green alone, instead of stalling on
`missing` for the full wall-clock budget every single run.

**Two different kinds of budget, tracked separately.** Waiting for CI/bot
workflows to finish is wall-clock time, not a dev-fix attempt --
`max_wait_seconds` (`time.monotonic()`) bounds that, independent of
`FixBudget`. It is a STALL clock, not a cumulative one: it resets on any
poll whose signature (`_progress_signature()`) changed since the last one,
and again the moment a fix cycle actually pushes a commit. A cumulative
clock (elapsed since this call started) once charged a PR's own genuine
convergence against itself -- a PR needing several real fix cycles, each
costing real wall time to dispatch and re-run CI on, could exhaust the
budget purely by making progress, so the better-converging PR died first.
Actually dispatching a fix IS the same kind of resource every
other stage in this pipeline spends -- and it is charged to the **`review`
stage**, not a stage of its own (worker.md -> *Fix budget accounting*:
"After `/gh-review` returns, call `spend --stage review` once per reported
`FIX_COMMITS`"; dev-ralf's `budget.py` has exactly five stages and
gh-review is not one of them). How many cycles ONE invocation may run is
`FixBudget.gh_review_cap()` -- `min(GH_REVIEW_MAX_CYCLE, remaining pool)`,
dev-ralf's `gh_review_cap()` verbatim. A watcher call that produces no fix
commit spends nothing, so the charge happens once the push has actually
landed a commit, never on merely entering an actionable cycle.

**Exhausting either budget is `blocked`, not `failed`.** By the time this
runs, review, scan, and ship_gate have already passed -- CI/compliance/
bugbot failing here is either a defect those earlier, LOCAL checks could
not see (this is exactly why the watched signals are a genuinely separate
check, not a duplicate -- see `gh_review_watch.py`'s own docstring) or an
external stall (workflow never completing, `gh` flake). Neither is treated
as a code-quality verdict this deep in the pipeline; see
`cycle_gate.MAX_SHIP_CYCLES`'s docstring for the identical reasoning
applied to ship_gate's own bounded fix loop.

**One push per cycle, after every actionable signal in that cycle is
handled** -- `/gh-review` SKILL.md §3.3's own rule: a single new head SHA
re-triggers every workflow at once, so batching avoids re-triggering CI
multiple times for findings that arrived in the same snapshot. Unlike the
original skill (which runs "in the dispatching agent" and writes its own
prose replies to compliance/bugbot comments after reading their content),
this dispatches `reasona.pr_cycle.run_role`'s `backend` role to make
the actual fix, then pushes deterministically itself -- the same split
`reasona.final_phase`'s sync-conflict/ship-gate fix loops already use.
The reply's bullets are not a second, separate dispatch: the SAME fixing
agent is asked (`_FIXED_BULLETS_INSTRUCTION`) to end its output with one
`FIXED:` line per distinct change, which `_parse_fixed_bullets()` lifts
straight out of the raw output already written for `pr_cycle`'s own
file-handoff convention. No `FIXED:` line (a flaky/truncated dispatch) --
`_post_reply()` falls back to its bare "fixed in <sha>" line, same as
before this existed.

**A standing, self-reported backlog.** The same fixing dispatch also ends
its output with one `DEFERRED:` line per non-blocking item it saw but did
not close (`_parse_deferred_bullets()`), lifted the same way `FIXED:` is.
`run_gh_review()` carries these forward in a `deferred_notes` local --
in-process scratch state, not a file -- offering them back on the next
actionable cycle's prompt, and even spending one extra cycle to close them
once every gating signal is already green AND both budgets can still cover
what that cycle costs: one push-and-verify round of wall-clock
(`_backlog_cycle_floor()`, both halves measured from THIS run rather
than guessed once it has actually paid them), and one cycle with a second still
held back for the repair its push may force (`cycle + 1 < max_cycles`) --
a cleanup that breaks the head it was cleaning and has no cycle left to
repair it returns `passed=False` on a PR every gating signal had already
passed. The repair is reserved in cycles rather than in wall-clock
precisely because reserving wall-clock for it would double the floor past
what the ordinary path into this branch ever leaves, deleting the
behaviour the guard exists to protect (`terminal` is otherwise the only
status that does not return immediately). A non-empty backlog at return is never
a failure: it rides into `GhReviewResult.deferred_notes` for the caller to
see, exactly the way an exhausted fix budget already does for MUST_FIX
findings elsewhere in this pipeline.

**The backlog-only cycle itself must never be what turns a pass into a
failure, either.** The poll that authorizes it already proved every
gating signal green -- `reached_terminal` latches that fact the instant
`status == "terminal"` is seen, before the (not cheap) dispatch runs, so
the outer timeout check can read a pass off the latch instead of the
generic pending-state timeout, and a push that fails to land is reported
in `reason` rather than turned into a `dev agent error`. A failed
OPTIONAL cleanup attempt is not a new, different way for something the
plan already calls non-blocking to block the PR.

**But the latch is only sound for the EXACT head it certified.** A
`terminal` classification is a verdict on ONE specific head; the instant
this call pushes a DIFFERENT head (the backlog-only cycle's own cleanup
commit), that verdict no longer describes the code now sitting at HEAD --
the new head could be anything, including broken, and simply has not been
examined yet. So the latch is invalidated the moment a push actually
lands (both push sites, the same instant `last_pushed_sha` itself moves
on) and again the moment a FRESH classification comes back `actionable`
(a re-triggered workflow can flip an already-certified head's own verdict
without any push from this call at all). `continue` does NOT clear it --
still-pending CI/bot workflows on the SAME, unmoved head are not evidence
the certification was wrong, only evidence GitHub has not finished
reporting yet, the identical uncertainty `_awaiting_verdict_for_push()`
already treats as "not known to be bad" rather than as a failure. Clearing
on it anyway would fail a run over nothing more than re-polling too fast
on code already proven good -- exactly the kind of "backlog is never a
reason to fail" violation this whole latch exists to prevent, just from
the classification side instead of the backlog side. Once cleared, a
genuinely NEW `terminal` classification re-earns it -- for the head that
classification actually examined, never for the one before it.

**Every verdict is pinned to the SHA it actually examined.** The whole
reason these three signals are a genuinely separate check -- rather than a
duplicate of the LOCAL review/scan/ship_gate that already passed -- is
that they run against the PR's *current head SHA* on GitHub's own
infrastructure. That guarantee is not free: for a window after a fix push,
`take_snapshot()` still describes the PREVIOUS head, because GitHub has
not yet observed the new commit or has not yet started its workflows on
it. Those stale signals are green for the pre-fix code, and taking them at
face value would return `passed=True` on a verdict that never saw the fix
at all -- exactly the check this module exists to perform, skipped. So the
short SHA of the most recent landed fix push is remembered, and a
snapshot is held as `continue` (keep polling) rather than classified --
no matter which status `watch.classify()` would have assigned it -- until
it is a verdict ON that push.

**Matching the SHA is necessary but not sufficient for that.** GitHub
publishes the new head well before any workflow has been created for it,
and a `passing` CI verdict from that window is indistinguishable, from the
snapshot alone, from a genuine SUCCESS -- both show the same empty
failing/pending lists. Since `classify()` treats CI as the prerequisite
signal precisely because the compliance and BugBot workflows are
themselves part of CI, trusting that ambiguous green drags the two stale
bot artefacts from the PREVIOUS head straight through to `terminal`:
`passed=True` on a verdict produced before the fix existed. So a `passing`
snapshot on the right head is still held for up to
`POST_PUSH_SETTLE_SECONDS` of real wall-clock time, measured by
`_settle_window_exhausted()` from the first poll that saw the pushed head
(a poll COUNT cannot express that bound at all: `n` polls span only
`n - 1` sleeps, and each poll's own `gh` round trip adds an unknown amount
on top, so a count derived from the cadence releases the ambiguous verdict
a whole interval early), giving
GitHub a bounded window to either resolve it into something unambiguous
(`failing`/`pending` IS real for the rollup's own signals; a required
check with no record yet is the one exception, held by
`gh_review_watch.apply_required()`'s own bound rather than this one --
see `_awaiting_verdict_for_push()`'s case 2 comment) or simply
exhaust the grace period, at which point it is accepted at face value --
exactly as a `passing` snapshot with real checks already visible always
has been. This is deliberately a small, EXPLICIT cap distinct from
`max_wait_seconds`: a repo whose workflow creation is merely slow (or a
repo with no CI configured at all, where this ambiguity never resolves)
must not be allowed to re-poll one uncertain state for the caller's
*entire* remaining wall-clock budget.

`max_wait_seconds` still bounds the OVERALL wait exactly as it bounds any
other pending state, so a push GitHub never observes times out rather than
hanging. A snapshot with no resolvable `head_sha` is accepted as before --
unverifiable, but never worse than the behaviour that predates this.

**Every actionable cycle syncs with `base` first** (`_sync_with_origin_
main()`, default `origin/main`, same `base` `run_final_stage()` threads
through `run_sync_cycle()`/`run_gh_pr()`), before the cycle budget check
and before `prompts` is built -- a dispatched fix should never target a
tree `base` has already moved past. A conflict there is a different PR's
changes overlapping this one's, which the plan DAG is supposed to
prevent; resolving it is out of scope for this loop, so it fails the
whole call immediately (same "dev agent error" shape as a `git push`
failure) rather than spending a fix cycle on it.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from reasona import _shell, base_ci, ci_gate, config_file, console, cycles_log, gh_review_watch as watch, ledger, plan_compile
from reasona.cycle_gate import FixBudget, name_paths
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult, _head_sha, _restore_history, _uncommitted_paths, repo_bound, run_role

POLL_INTERVAL_SECONDS = 30
#: A STALL budget (see `run_gh_review()`'s docstring), so this only needs to
#: cover a genuine external wait -- CI provisioning, a slow workflow queue --
#: never a PR's own total fix-cycle count, which `FixBudget.gh_review_cap()`
#: already bounds separately.
#:
#: The fallback only, as of `config_file.RUN_PLAN_DEFAULTS["gh_review_max_wait_s"]`
#: -- `run_gh_review()` re-resolves that key on every poll unless its caller
#: pinned `max_wait_seconds` explicitly, so raising it rescues a watch
#: already stalled against a slow CI queue rather than only the next one.
DEFAULT_MAX_WAIT_SECONDS = config_file.RUN_PLAN_DEFAULTS["gh_review_max_wait_s"]

# Wall-clock GitHub actually needs to create a workflow run for a newly
# observed head, before a `passing`-but-just-pushed CI verdict is trusted --
# see the module docstring's "Matching the SHA is necessary but not
# sufficient" section. This is a REAL-WORLD duration, and it is spent as
# one: `_settle_window_exhausted()` measures `time.monotonic()` from the
# first poll that saw the pushed head, never a count of polls standing in
# for it.
POST_PUSH_SETTLE_SECONDS = 60

# [key: required-wait], decided (ii): a plain module constant, not a
# resolved config key. Bounds how long `gh_review_watch.apply_required()`'s
# synthetic `pending` -- an otherwise-passing rollup held for a required
# check with no record at all -- may hold this watch before its own
# release rewrites the state back to `passing` and lets `classify()` and
# the merge attempt proceed. Measured from the same clock as
# `POST_PUSH_SETTLE_SECONDS` (`head_first_seen_at`, re-seeded below on
# every OBSERVED head change, not only where a push landed) -- the
# required-check evidence this bound waits for cannot exist before the
# current head itself does, so the two share one starting line even
# though they answer different questions and this one runs far longer.
# See docs/plans/06-required-checks.md's `[key: required-wait]` for why
# 300s and why no `config_file.py` key: the cost falls on a repository
# whose required check was never going to run for this PR anyway (a
# path-filtered workflow, a disabled integration) -- refused at the merge
# either way -- and a config axis would be a deliverable of its own.
REQUIRED_HOLD_SECONDS = 300

# Degenerate fallback for a caller that does not sleep between polls at all
# (`poll_interval_seconds <= 0` -- tests, which poll a fake watcher back to
# back). There is no cadence there and no real time to wait on without
# spinning, so the settle window collapses to this many consecutive
# matching polls.
POST_PUSH_SETTLE_POLLS = 2

# How long a gate that finished without a verdict (`watch.classify()`'s
# `no_verdict`) is given before the watch stops on it. The report is
# posted before its job ends, so it is normally visible by then; this
# covers GitHub showing the finished check a little before the comment.
GATE_VERDICT_GRACE_SECONDS = 60


def _settle_window_exhausted(
    *, matching_polls: int, settle_elapsed_seconds: float, poll_interval_seconds: int
) -> bool:
    """True once the post-push settle window has really elapsed.

    The bound is WALL-CLOCK: `POST_PUSH_SETTLE_SECONDS` measured against
    `settle_elapsed_seconds` -- real `time.monotonic()` seconds since the
    caller's first poll that observed the CURRENT head, which for this
    function's own caller (`_awaiting_verdict_for_push()`'s case 2) is the
    pushed head's own first sighting, the earliest moment GitHub is known
    to have published it. A poll COUNT cannot express that bound.
    `n` consecutive polls span only `n - 1` sleeps, so a count sized as
    `POST_PUSH_SETTLE_SECONDS / poll_interval_seconds` releases the
    ambiguous `passing` verdict a full interval early -- at the module's
    own default 30s cadence, after 30 real seconds of the 60 GitHub needs,
    which is exactly the vacuous-green false-pass this guard exists to
    close, reopened by the proxy meant to bound it.

    `poll_interval_seconds <= 0` is a caller that never sleeps, so there is
    no real time to wait on and waiting on it would spin. That mode alone
    falls back to `POST_PUSH_SETTLE_POLLS`.
    """
    if poll_interval_seconds <= 0:
        return matching_polls >= POST_PUSH_SETTLE_POLLS
    return settle_elapsed_seconds >= POST_PUSH_SETTLE_SECONDS


# Wall-clock the full backend fix dispatch and its push are expected to
# cost -- the dominant term (minutes) in what the backlog-only cycle pays
# before its result can even be polled. Only a BASELINE guess, used before
# this run has ever timed a real `_dispatch_fix_and_push()` call: see
# `_backlog_cycle_floor()` below for why this is not left as the guess
# once the loop has actually measured it.
_BACKLOG_DISPATCH_AND_PUSH_SECONDS = 240

# What ONE push-and-verify round through this loop costs, ASSUMING both
# halves pay exactly their default -- the dispatch and its push, then the
# post-push settle window every push in this loop pays before its own
# verdict can be trusted. Only a baseline: see `_backlog_cycle_floor()`
# below for why neither half is left as this guess once the loop has
# actually measured it.
_PUSH_AND_VERIFY_ROUND_SECONDS = _BACKLOG_DISPATCH_AND_PUSH_SECONDS + POST_PUSH_SETTLE_SECONDS


def _backlog_cycle_floor(
    settle_elapsed_seconds: float, dispatch_and_push_seconds: float = 0.0
) -> float:
    """Wall-clock the backlog-only cycle must have left before entering is
    worth it: one push-and-verify round -- its dispatch and push, then the
    settle window that push pays like any other -- what this branch
    actually spends before it can return.

    Neither half is left as a pure guess once the loop has something
    better. `_BACKLOG_DISPATCH_AND_PUSH_SECONDS` and `POST_PUSH_SETTLE_SECONDS`
    are only the BASELINE, used when nothing has run yet this call (a
    `terminal` poll on the very first cycle, before any dispatch has ever
    timed itself). By the time this is called, `status == "terminal"` has
    already been reached for the PRECEDING push (the actionable cycle's,
    ordinarily), so the loop already measured, in `dispatch_and_push_seconds`
    and `settle_elapsed_seconds`, how long THIS run's own dispatch-and-push
    and settle window actually took -- see `dispatch_and_push_elapsed` in
    `run_gh_review()`, timed around every `_dispatch_fix_and_push()` call,
    both call sites, and `pushed_head_settle_elapsed` for the settle half.
    That second name is load-bearing, not decoration: the same loop also
    carries `settle_elapsed`, measured from the first sighting of whatever
    head is observed now whether or not this run pushed it, so it can hold
    a required-check hold's entire wait. Passing THAT one here prices the
    floor off wall-clock no push of this run ever paid, and skips the
    optional cleanup cycle on a watch that merely waited a long time.
    Guessing either again when a real, possibly worse number for the SAME
    repo, SAME PR, SAME fixing model is sitting right there reopens the
    exact underestimate the guess exists to approximate,
    just moved from the constant side to the floor side: a repo (or a fix
    that touches a lot of files) that genuinely runs long already proved
    it will not be faster next round, and entering on a floor that assumes
    it will risks a real fix push timing out mid-verification --
    `elapsed >= max_wait_seconds` with `reached_terminal` already cleared
    by that push landing (see the push sites below) -- which fails the run
    over backlog the plan calls non-blocking. `max()` never LOWERS either
    half below its baseline guess: an unmeasured or fast half (0.0, e.g.
    no dispatch/push has run yet this call) is not evidence the next one
    will be fast too.

    Not two rounds. Reserving a second one for the repair the cleanup push
    might force reads as prudent and is in fact redundant: that repair is
    already reserved -- as a CYCLE, not as wall-clock -- by `cycle + 1 <
    max_cycles` at the entry check below, so a second round of wall-clock
    stacked on top of this floor would double-reserve the same
    contingency rather than cover a distinct one. It also scales the
    wrong way: `max()` above already prices this floor off whatever THIS
    run measured, which can run well above the baseline guess (a slow
    settle window, a fix that touches many files) -- doubling that
    measured floor compounds an overrun instead of merely surviving one,
    narrowing exactly the slower-than-baseline repos this branch exists
    to still reach. The ordinary path into this branch is an actionable
    cycle first, which itself costs a full round, so a `terminal` poll on
    the default `max_wait_seconds` (1200) arrives with roughly 900s left
    -- comfortably enough for the single round reserved here, without a
    second one stacked on top of it.

    One round is also one quarter of the default budget, which is the most
    an optional, non-gating cleanup should be able to demand of a caller.
    Below it the branch is genuinely unaffordable: a ~30s remainder (the
    `POLL_INTERVAL_SECONDS` floor this used to carry, covering only the
    cheapest step) would start a multi-minute role dispatch and overshoot
    the caller's deadline outright. Derived from its terms, not
    independently guessed, so a change to either cost cannot silently
    leave this floor stale.
    """
    dispatch_and_push = max(_BACKLOG_DISPATCH_AND_PUSH_SECONDS, dispatch_and_push_seconds)
    settle = max(POST_PUSH_SETTLE_SECONDS, settle_elapsed_seconds)
    return dispatch_and_push + settle


class Failure(Enum):
    """What a failed watch asks of its caller."""

    BLOCKED = "blocked"
    #: dev resolved a sync conflict with `base` substantively -- code
    #: review and scan never saw, so they run again (`final_phase.
    #: run_sync_cycle()`'s own mechanical/substantive rule).
    NEEDS_REVIEW = "needs_review"
    #: A stop request was honored before a conflict fix.
    STOPPED = "stopped"


class SyncConflict(Enum):
    """What the watch does when merging `base` conflicts."""

    #: Hand it to dev, as every other run-plan sync point does.
    RESOLVE = "resolve"
    #: Fail the watch -- ship-plan, which merges no one reads.
    FAIL = "fail"


@dataclass
class GhReviewResult:
    passed: bool
    reason: str
    ci_green: bool = False
    bots_approved: int = 0
    bots_pending: int = 0
    bots_unfixable: int = 0
    fix_commits: list[str] = field(default_factory=list)
    watcher_calls: int = 0
    elapsed_sec: float = 0.0
    dispatches: list[RoleRunResult] = field(default_factory=list)
    # Non-blocking items a fixing dispatch self-reported (`DEFERRED:`,
    # `_parse_deferred_bullets()`) but did not close, still open when this
    # call returned. Never a reason `passed` is False -- see `run_gh_review()`
    # below: budget exhaustion rides these out unresolved, exactly like any
    # other backlog this pipeline defers rather than fails on.
    deferred_notes: list[str] = field(default_factory=list)
    # How the caller routes `passed=False`; every failure but the two a
    # sync conflict resolution can end in is `BLOCKED`.
    failure: Failure = Failure.BLOCKED


def _base_branch(base: str) -> str:
    """`origin/main` -> `main`, the branch name GitHub's own APIs take."""
    return base.split("/", 1)[1] if "/" in base else base


#: The `reviewDecision` values no retry can clear -- both need a person.
_REVIEW_BLOCKING = ("REVIEW_REQUIRED", "CHANGES_REQUESTED")


def review_pending(workdir: str | Path, *, pr_num: int) -> str | None:
    """The PR's `reviewDecision` when only a human review can clear the
    merge, else `None`.

    GitHub refuses a merge awaiting a required approving review with `not
    mergeable: the base branch policy prohibits the merge` -- the same text
    §3.144 recorded for a required check that never reported. That text is
    in `final_phase.MERGE_RACE_MARKERS`, so the refusal is classified a
    race and both merge loops retry it until their round cap runs out. A
    review cannot arrive through a retry, so the decision is read here
    rather than the refusal text, for the reason §3.144 gave: the text is
    identical for two different causes.

    `None` on any unreadable answer -- "cannot verify" keeps today's
    retry, exactly as `required_never_reported()` treats a snapshot it
    could not take."""
    code, out, _ = _shell.run(
        ["gh", "pr", "view", str(pr_num), "--json", "reviewDecision"], workdir, timeout=60,
    )
    if code != 0:
        return None
    try:
        decision = json.loads(out).get("reviewDecision")
    except (ValueError, AttributeError):
        return None
    return decision if decision in _REVIEW_BLOCKING else None


def required_never_reported(workdir: str | Path, *, pr_url: str, pr_num: int, base: str) -> list[str] | None:
    """Required checks with no record at all on the PR's current head, read
    fresh from GitHub -- see `watch.unreported_required()`. `None` when the
    PR url, the required list or the snapshot cannot be read."""
    owner_repo = owner_repo_from_pr_url(pr_url)
    if owner_repo is None:
        return None
    required = watch.fetch_required_checks(owner_repo[0], owner_repo[1], _base_branch(base), workdir)
    if not required:
        return None if required is None else []
    try:
        snap = watch.take_snapshot(owner_repo[0], owner_repo[1], pr_num, workdir)
    except watch.FetchError:
        return None
    return watch.unreported_required(snap.get("ci") or {}, required)


def owner_repo_from_pr_url(pr_url: str) -> tuple[str, str] | None:
    m = re.search(r"github\.com/([^/]+)/([^/]+)/pull/\d+", pr_url)
    if not m:
        return None
    return m.group(1), m.group(2)


# Appended to each per-signal fix prompt below. A reviewer/bot names ONE
# `file:line`, but the underlying fact, pattern, or defect it corrects is
# very often stated or repeated elsewhere in the SAME PR's own changed
# files -- this asks the fixing dispatch to treat the flagged line as a
# starting point, not the whole scope, and sweep for those siblings in one
# pass rather than leaving them for a later cycle to rediscover one at a
# time. Bounded to `git diff --name-only <base>...HEAD` -- this PR's own
# changed files, never a license to touch files the PR did not already
# touch. `base` is threaded in from the caller (`run_gh_review()`'s own
# `base` parameter, ultimately the unit's `--base`), never hardcoded here
# -- a worktree run against a non-default base (e.g. `--base
# origin/release-2026.09`) must sweep against the branch it actually
# diverged from, or the sweep's own diff range silently includes every
# file `origin/main` differs on top of the real base, far beyond this PR.
def _sweep_instruction(base: str) -> str:
    return (
        " Treat the file:line(s) above as a starting point, not the full scope: "
        "identify the underlying fact, pattern, or defect each one corrects, "
        f"then run `git diff --name-only {base}...HEAD` and sweep this "
        "PR's own changed files for the same thing stated or repeated "
        "elsewhere. Fix every occurrence found in this one pass, not only the "
        "flagged line."
    )


#: The FALLBACK only. Every caller passes `gh_rerun_attempts` from its own
#: resolved limits, so an operator raising it mid-run reaches the very next
#: poll rather than only the next process. Past the cap a check is reported
#: unresolved -- and still never becomes a fix prompt, because a crashed job
#: is still not a code defect however many times it crashes.
MAX_GH_RERUNS = config_file.RUN_PLAN_DEFAULTS["gh_rerun_attempts"]

#: The FALLBACK only, like `MAX_GH_RERUNS`. Callers pass the resolved
#: `gh_rerun_interval_s`.
GH_RERUN_INTERVAL_S = config_file.RUN_PLAN_DEFAULTS["gh_rerun_interval_s"]

#: How much of a failing check's log a prompt carries -- its END, where a
#: test runner prints which tests failed. Context economy -- matches the
#: original skill's own note. The whole log is kept beside the run.
_CI_LOG_LINES = 300

#: How many failing checks one prompt carries. Same reason.
_CI_CHECKS_IN_PROMPT = 5


@dataclass(frozen=True)
class CiResponse:
    """What this cycle should do about CI, decided per failing check.

    The outcomes are not alternatives to each other: one cycle can
    legitimately rerun a crashed job AND dispatch a fix for a genuinely
    failing one AND retry a log GitHub would not serve AND report a fourth
    that has crashed too often.
    """

    #: Checks whose job was re-dispatched. These cost no fix cycle.
    rerun: list[str]
    #: The dev-agent assignment for the checks that really failed, or
    #: `None` when none did -- which is what keeps a pure infra storm from
    #: reaching an agent at all.
    fix_prompt: str | None
    #: Checks past `MAX_GH_RERUNS`, still crashing or still unread. Surfaced
    #: to a human rather than to an agent.
    unresolved: list[str]
    #: Checks whose failed log GitHub would not serve this poll. Retried
    #: within the same cap as a rerun: no dev edit brings GitHub back.
    unread: list[str]
    #: Checks that other units of the plan failed the same way, each with
    #: those units (`base_ci.record_gh_failure()`). Not a fix: the failure
    #: is the base's or the runner's, and is fixed there once.
    shared: dict[str, list[str]]
    #: Checks the fix prompt carries.
    fixing: list[str] = field(default_factory=list)


def apply_skips(snap: dict, skipped: list[str]) -> dict:
    """A CI state with every visible failing check already skipped reads as
    passing, so `classify()` can reach a terminal verdict.

    Without this, `gh_unresolved: skip` does not terminate: the same check
    fails on every poll, gets skipped again, and resets the stall clock --
    a loop with no exit. Skipping has to REMOVE the check from the gate,
    not merely forgive it once.

    **This overrides `rollup.state`, which `parse_ci()` documents as
    authoritative because GitHub aggregates ALL contexts.** The snapshot
    itself now walks that whole connection (`fetch_snapshot_raw()`'s
    `_paginate()` call), so a failing check is masked here only when it
    sits past that walk's page cap -- the residue `ci["contexts_truncated"]`
    marks. That is the price of the escape hatch and it is bounded on
    purpose: the override applies only when every failing check the
    snapshot DOES see was explicitly named and skipped, never on a bare
    rollup failure with no visible context. A run using this is already
    one where a human would otherwise merge past every gate by hand, which
    masks strictly more.
    """
    ci = snap.get("ci") or {}
    if not skipped or ci.get("state") != "failing":
        return snap
    visible = ci.get("failing_checks") or []
    if not visible or any(name not in skipped for name in visible):
        # Something is still failing that nobody agreed to skip. The gate
        # holds, and the skipped names simply stop being re-dispatched.
        return snap
    forced = dict(snap)
    forced["ci"] = {**ci, "state": "passing", "skipped": list(visible)}
    return forced


def required_among(ci: dict, names: list[str]) -> list[str]:
    """Which of `names` the snapshot's `ci["required"]` mapping names as
    required, in the order given -- what `run_gh_review()`'s skip branch
    consults before it can add a name to `skipped_checks`.

    Multiplicity does not enter here: one required producer is enough to
    make the check unskippable, so this is a plain membership test on the
    mapping's keys. An absent key, `None` (the answer was unreadable), and
    an empty mapping all return `[]` -- none of the three is positive
    evidence that a check is required, and only positive evidence may
    block a run (docs/ARCHITECTURE.md §3.109).
    """
    required = ci.get("required")
    if not required:
        return []
    return [name for name in names if name in required]


def _failing_details(ci: dict) -> list[dict]:
    """`failing_details` when the snapshot carries it, otherwise the bare
    `failing_checks` names with no conclusion.

    A snapshot that predates `parse_ci()` growing the field -- a stored
    one, a hand-built double -- must not lose its fix cycle: an unknown
    conclusion classifies as CODE, which is exactly the behaviour that
    existed before any of this. Reading only `failing_details` would turn
    a failing CI into a silent skip, which is worse than the misdiagnosis
    this whole change is about.
    """
    details = ci.get("failing_details")
    if details:
        return list(details)
    return [{"name": n, "conclusion": ""} for n in (ci.get("failing_checks") or [])]


def plan_ci_response(
    workdir: Path,
    failing_details: list[dict],
    *,
    base: str = "origin/main",
    rerun_counts: dict[str, int] | None = None,
    rerun_at: dict[str, float] | None = None,
    max_reruns: int = MAX_GH_RERUNS,
    rerun_interval_s: int = GH_RERUN_INTERVAL_S,
    now_fn=time.monotonic,
    log_dir: Path | None = None,
    plan_name: str | None = None,
    stage_name: str | None = None,
) -> CiResponse:
    """Decide, per failing check, between re-dispatching the job and asking
    a dev agent to fix the code.

    Issue #79 is what this exists for. Every failing check used to become
    a fix prompt carrying `gh run view --log-failed` verbatim, so a
    `bugbot` action that took a 502 from `api.github.com` while posting
    its first comment reached the dev agent as "CI is failing, apply the
    smallest targeted fix". There was no code to fix, so three cycles
    changed nothing and the run stopped on `fix budget exhausted` -- while
    a plain `gh run rerun --failed` made the same job pass immediately.

    `rerun_counts` is the caller's own per-check tally, mutated in place so
    the cap survives across the watch loop's cycles. Omitted, each call
    starts from zero, which is right for a one-shot caller and wrong for a
    loop -- so `run_gh_review()` owns one dict for the whole watch.

    `plan_name` and `stage_name` name the unit for `base_ci`'s record of
    failures; omitted, nothing is recorded and nothing is shared.
    """
    counts = rerun_counts if rerun_counts is not None else {}
    last_rerun = rerun_at if rerun_at is not None else {}
    now = now_fn()
    rerun: list[str] = []
    unresolved: list[str] = []
    unread: list[str] = []
    shared: dict[str, list[str]] = {}
    fixing: list[str] = []
    excerpts: list[str] = []

    for detail in failing_details[:_CI_CHECKS_IN_PROMPT]:
        name = detail.get("name") or "<unnamed>"
        conclusion = detail.get("conclusion") or ""

        # Carried by the snapshot (`parse_ci()`), never looked up by name: a
        # check is a job, `gh run list` names workflows, and the two differ
        # for most jobs -- target-repo's `labeler` runs in `Label PRs`.
        run_id = detail.get("run_id")
        job_id = detail.get("job_id")

        if run_id is None or job_id is None:
            # No Actions run behind this check (a `StatusContext`, another
            # app's check run): nothing to rerun and no log to classify. The
            # unknown case is CODE, so it surfaces in one cycle instead of never.
            excerpts.append(f"- {name}: no GitHub Actions run behind this check -- no log to read")
            fixing.append(name)
            continue

        # A job that never started has no log: its conclusion settles it
        # (`classify_ci_failure()` reads that first), and a read would only
        # count the endpoint's 404 as GitHub failing to answer.
        settled = watch.classify_ci_failure(conclusion, "") is watch.CiFailure.INFRA
        if not settled:
            # Read from the job, not the run: `gh run view` refuses the log of
            # any run still in progress, `--job` or not, so a job that failed
            # early waited on the slowest one and the refusals spent the rerun
            # cap as unread logs (§3.312). The escape-sequence flag: `gh api`
            # will not print a coloured build log without it.
            code, log_out, _ = _shell.run(
                ["gh", "api", "--allow-escape-sequences", f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs"],
                workdir, timeout=60, retries=2,
            )
            if code != 0:
                # GitHub did not serve the log: nothing is known about the code,
                # and no dev edit brings GitHub back. Retried on later polls under
                # the rerun cap and interval, then handed over as unresolved --
                # never read as the empty log `classify_ci_failure()` calls CODE.
                if counts.get(name, 0) >= max_reruns:
                    unresolved.append(name)
                elif now - last_rerun.get(name, float("-inf")) >= rerun_interval_s:
                    counts[name] = counts.get(name, 0) + 1
                    last_rerun[name] = now
                    unread.append(name)
                continue

            log_out = watch.failed_steps(log_out)
            if watch.classify_ci_failure(conclusion, log_out) is watch.CiFailure.CODE:
                kept = ci_gate.keep_log(log_dir, f"gh-ci-{job_id}.log", log_out)
                others = base_ci.record_gh_failure(plan_name, stage_name, name, log_out) if plan_name and stage_name else []
                if others:
                    shared[name] = others
                    continue

                tail = "\n".join(log_out.splitlines()[-_CI_LOG_LINES:])
                where = f" (full log: {kept})" if kept else ""
                excerpts.append(f"### {name}{where}\n```\n{tail}\n```")
                fixing.append(name)
                continue

        if counts.get(name, 0) >= max_reruns:
            unresolved.append(name)
            continue

        since = now - last_rerun.get(name, float("-inf"))
        if since < rerun_interval_s:
            # Still running, most likely. Neither rerun nor unresolved --
            # waiting is not a verdict, and it costs no budget.
            continue

        _shell.run(["gh", "run", "rerun", run_id, "--failed"], workdir, timeout=60, retries=2)
        counts[name] = counts.get(name, 0) + 1
        last_rerun[name] = now
        rerun.append(name)

    prompt = None
    if excerpts:
        prompt = "\n\n".join(
            [
                "CI is failing on the following checks. Apply the smallest "
                "targeted fix for each and reproduce locally where possible. "
                "Do not touch anything unrelated to these failures." + _sweep_instruction(base),
                *excerpts,
            ]
        )
    return CiResponse(
        rerun=rerun, fix_prompt=prompt, unresolved=unresolved, unread=unread, shared=shared, fixing=fixing,
    )


def _shared_failure_reason(shared: dict[str, list[str]]) -> str:
    """The block reason for checks other units of the plan failed the same way.

    The first of those units got its fix in its own PR (§3.313), so a base
    fix as well would repeat it. Which one applies is a human's call."""
    met = "; ".join(f"{check} as {', '.join(units)} did" for check, units in shared.items())
    owners = " or ".join(f"{u}'s" for u in dict.fromkeys(u for units in shared.values() for u in units))
    return (
        f"CI fails {met} -- the base or the CI runner carries it, so no fix is dispatched "
        f"here: if {owners} PR fixes it, resume once that PR merges; otherwise fix the base, "
        "then resume"
    )


def _declined_fix_reason(checks: list[str], deferred: list[str]) -> str:
    """The block reason for a CI failure the last fix deferred without a commit."""
    return (
        f"CI still fails {', '.join(checks)}, which the last fix deferred without a commit "
        f"(DEFERRED: {'; '.join(deferred)}) -- asking again would reverse that scope judgement, so "
        "no fix is dispatched: fix it outside this unit and resume, or resume as is to ask once more"
    )


def _compliance_fix_prompt(body: str, *, base: str = "origin/main") -> str:
    return (
        "A GitHub Compliance Review bot found blocking issues on this PR. "
        "Apply minimal, repo-rule-compliant fixes for every blocking finding "
        "below; non-blocking items may be left as-is." + _sweep_instruction(base) + "\n\n" + body
    )


def _bugbot_fix_prompt(body: str, *, base: str = "origin/main") -> str:
    return (
        "A GitHub BugBot review found issues on this PR. Fix every finding "
        "below." + _sweep_instruction(base) + "\n\n" + body
    )


_FIXED_LINE_RE = re.compile(r"(?im)^\s*FIXED:\s*(.+)$")
_DEFERRED_LINE_RE = re.compile(r"(?im)^\s*DEFERRED:\s*(.+)$")

# Appended once to the combined fix prompt (never per-signal -- one dispatch,
# one push, matches the module's own "one push per cycle" rule above) so the
# same fixing agent that already writes the commit message freely also
# writes what becomes the bot-reply bullets, instead of `_post_reply()`
# posting a bare "fixed in <sha>" line with no description of the fix. Also
# asks for one `DEFERRED:` line per non-blocking item the dispatch saw in
# the bot bodies above but did not close this cycle -- `run_gh_review()`
# carries those forward as `deferred_notes`, self-reported the same way
# `FIXED:` already is (this module has no independent verifier for either
# claim).
_FIXED_BULLETS_INSTRUCTION = (
    "\n\n---\n\nAfter making the fix(es) above, end your output with one "
    "`FIXED: <what you changed and why, one line>` line per distinct fix -- "
    "these become the reply comment posted back to the bot(s) above. Also "
    "end with one `DEFERRED: <item, one line>` line per non-blocking item "
    "you saw above but did not close this cycle -- these carry forward as "
    "backlog for a later cycle to pick up."
)

# Prepended ahead of the same combined prompt `_FIXED_BULLETS_INSTRUCTION`
# closes -- stating the FIXED:/DEFERRED: shape again before the findings, not
# only after, on the same evidence `role_prompt.fix_task()`'s own front
# notice acts on (§3.76: six consecutive `not fixed:` lines on a real
# dispatch, all missing their required shape, on a prompt that stated the
# shape only once, at the very end).
_FIXED_BULLETS_FRONT_NOTICE = (
    "Before anything else: after making the fix(es) below, you will end your output with one "
    "`FIXED: <what you changed and why, one line>` line per distinct fix, and one `DEFERRED: "
    "<item, one line>` line per non-blocking item you saw but did not close this cycle -- exact "
    "wording repeated at the end."
)


# A fix for a check may genuinely need a file the plan did not list (the
# PR's own test exposing a defect elsewhere). Allowed through this unit's
# own manifest, and judged afterwards -- `FixScope.live`.
_WIDEN_NOTICE = (
    "\n\nScope: touch only files this PR already changes or this unit's `files:` "
    "declares. If the fix cannot be made without another file, add that file to THIS "
    "unit's own `files:` entry in the plan document, in the same commit -- that one "
    "manifest line only. A file you edit without declaring it is discarded, not pushed, "
    "and every file you add this way is judged by a later audit, which asks for it to be "
    "reverted unless the fix needs it. Weakening the check itself (an assertion, an ignore/"
    "skip, a threshold, a CI job) is never what a fix needs."
)


def _parse_fixed_bullets(text: str) -> list[str]:
    """Extract `FIXED:` lines the fixing dispatch wrote per
    `_FIXED_BULLETS_INSTRUCTION`. Returns `[]` -- never raises -- when the
    output has none, `_post_reply()`'s cue to fall back to its bare
    "fixed in <sha>" line rather than posting an empty bullet list."""
    return [m.group(1).strip() for m in _FIXED_LINE_RE.finditer(text) if m.group(1).strip()]


def _parse_deferred_bullets(text: str) -> list[str]:
    """Extract `DEFERRED:` lines the fixing dispatch wrote per
    `_FIXED_BULLETS_INSTRUCTION`. Returns `[]` -- never raises -- when the
    output has none, the same as `_parse_fixed_bullets()` for the symmetric
    case; `run_gh_review()` treats that as "no backlog reported this
    cycle", replacing whatever `deferred_notes` held before."""
    return [m.group(1).strip() for m in _DEFERRED_LINE_RE.finditer(text) if m.group(1).strip()]


def post_comment(
    workdir: Path, *, owner_repo: tuple[str, str], pr_num: int, body: str, marker: str | None = None,
) -> None:
    """Post `body` as an issue comment on the PR -- the `gh api .../comments`
    call every comment-posting caller in this pipeline goes through.

    The marker-and-dedupe behaviour is a PARAMETER, not part of this
    function's own contract: given `marker`, the PR's existing comments are
    listed first and nothing is posted when `marker` already appears in one
    of them (a caller embeds the marker in `body` itself, so a later
    listing finds it) OR when that listing itself fails -- a transient `gh
    api` failure must not fall through to posting blind, which would add a
    second once-per-head comment on the very next re-run once the listing
    succeeds. Given `None` (`_post_reply()`'s own calls), this posts blind
    and best-effort exactly as it always has -- a fix reply is keyed by
    review anchor and short sha and is meant to post once per fix, not once
    per head, so it carries no marker and is never suppressed.

    Best-effort either way -- a failed post does not undo whatever the
    caller already did (a fix already pushed, a hold already recorded), and
    is not worth blocking the unit over.
    """
    owner, repo = owner_repo
    if marker is not None:
        code, out, _ = _shell.run(
            ["gh", "api", f"repos/{owner}/{repo}/issues/{pr_num}/comments", "--paginate", "-q", ".[].body"],
            workdir, timeout=30,
        )
        if code != 0 or marker in out:
            return
    _shell.run(
        ["gh", "api", "-X", "POST", f"repos/{owner}/{repo}/issues/{pr_num}/comments", "-f", f"body={body}"],
        workdir, timeout=30,
    )


def _post_reply(
    workdir: Path, *, owner_repo: tuple[str, str], pr_num: int, label: str,
    anchor: str, short_sha: str, bullets: list[str] | None = None,
) -> None:
    owner, repo = owner_repo
    body = f"Re: [{label}](https://github.com/{owner}/{repo}/pull/{pr_num}#{anchor}) -- fixed in {short_sha}"
    if bullets:
        body += ":\n\n" + "\n".join(f"- {b}" for b in bullets)
    post_comment(workdir, owner_repo=owner_repo, pr_num=pr_num, body=body)


def _awaiting_verdict_for_push(
    snap: dict, last_pushed_sha: str, *, matching_polls: int,
    settle_elapsed_seconds: float = 0.0, poll_interval_seconds: int = 0,
) -> bool:
    """True when `snap` is not yet a verdict ON our last fix push.

    Two distinct ways that happens, both of which must hold the loop:

    1. `snap` describes an OLDER head -- GitHub has not observed the push
       yet, so every signal in it is a verdict on code the push replaced.
       `last_pushed_sha` is the SHORT sha `git rev-parse --short HEAD`
       returned and `snap["head_sha"]` is GitHub's full 40-char `oid`, so
       this is a prefix test, not equality.
    2. `snap` is on the RIGHT head, its CI reads `passing`, and the
       post-push settle window has not yet elapsed on that head --
       GitHub publishes a new head before creating
       its workflow run, and a `passing` verdict from that window is
       indistinguishable, from this snapshot alone, from a genuine SUCCESS
       (both carry empty failing/pending lists). `failing`/`pending` are
       NOT held here for that reason -- unambiguous evidence CI already
       ran for this head, whatever produced them. One shape now DOES
       produce `pending` from the no-workflow-yet rollup:
       `gh_review_watch.apply_required()`'s synthetic hold for a required
       check with no record, which this function does not need to know
       about -- it is held by that function's own bound (`[key:
       required-wait]`), not by this settle window, so it reaches
       `classify()` as an ordinary `pending` the same as any other.
       Merely matching the SHA is what made this
       reachable, so matching the SHA is not on its own enough to accept a
       `passing` snapshot.

    `settle_elapsed_seconds` -- real `time.monotonic()` seconds since the
    caller's first poll that observed the CURRENT head, re-seeded on every
    observed `head_sha` change, so for this function's own case 2 it is
    still the pushed head's first sighting -- is what keeps
    case 2 BOUNDED (see `POST_PUSH_SETTLE_SECONDS`): once
    `_settle_window_exhausted()` says the window is spent, a
    still-ambiguous `passing` verdict is accepted anyway rather than held
    for the caller's entire remaining `max_wait_seconds`. This is what also
    keeps a repo with no CI configured at all from hanging -- its `passing`
    verdict never becomes anything else, so without a cap this case would
    never resolve on its own. `matching_polls` and `poll_interval_seconds`
    serve only the no-cadence caller that never sleeps, for which no real
    time can accumulate at all -- see `_settle_window_exhausted()`.

    Two cases deliberately answer False -- "not known to be premature" --
    rather than blocking on something unverifiable: no push has landed yet
    (`last_pushed_sha` empty), and a snapshot whose `head_sha` did not
    parse (`parse_ci()` yields None when the commit node is absent). Both
    leave the classification exactly as it was before this guard existed.
    """
    if not last_pushed_sha:
        return False
    head_sha = snap.get("head_sha")
    if not head_sha:
        return False
    if not head_sha.startswith(last_pushed_sha):
        return True
    if (snap.get("ci") or {}).get("state") != "passing":
        return False
    return not _settle_window_exhausted(
        matching_polls=matching_polls,
        settle_elapsed_seconds=settle_elapsed_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )


class FixCommit(Enum):
    """Who puts a gh-review fix's work into a commit before the push."""

    #: The dispatch commits; what it leaves uncommitted is folded in.
    FOLD = "fold"
    #: The fix role commits exactly what it owns and checks that commit --
    #: ship-plan's doc adapter. A fold after that check would amend a commit
    #: the check already passed.
    ROLE = "role"


@dataclass(frozen=True)
class FixScope:
    """What a gh-review fix may touch: the files the PR already changes and
    the ones its unit declared (`plan_compile.covers()`).

    A fix answers a check on this PR. A file outside both is a change no
    review saw and no plan asked for -- target-repo plan 57, where
    a fix for a failing `labeler` check rewrote the repository's labeler
    workflow and reached the PR as the unit's own work."""

    changed: frozenset[str]
    declared: tuple[str, ...]
    #: This unit's CURRENT `files:` (plus the plan document), re-read from
    #: the worktree after each fix. `None` -- no widening. A path only this
    #: covers is a widening: pushed, and recorded for `final_audit` to
    #: judge, since no reviewer saw it (62-dev, project-e plan 62 PR 13: the
    #: PR's own test exposed a race in an undeclared file, and every fix
    #: for it was discarded against the startup manifest).
    live: Callable[[], Sequence[str]] | None = None

    def outside(self, paths: list[str]) -> list[str]:
        return sorted(
            p for p in paths if p not in self.changed and not plan_compile.covers(p, list(self.declared))
        )

    def split(self, paths: list[str]) -> tuple[list[str], list[str]]:
        """`(outside, widened)`: what the fix may not push, and what it
        pushes only because it declared it."""
        outside = self.outside(paths)
        if not outside or self.live is None:
            return outside, []
        live = list(self.live())
        widened = [p for p in outside if plan_compile.covers(p, live)]
        return [p for p in outside if p not in widened], widened


class FixOutOfScope(Exception):
    """Raised by `_dispatch_fix_and_push()` in place of the push when the
    fix touched files outside its `FixScope`. The fix is already pinned
    under `ci_gate.DISCARDED_REF_PREFIX` and reset away; `result` is the
    dispatch that made it."""

    def __init__(self, paths: list[str], kept: str | None, result: RoleRunResult):
        self.paths = paths
        self.kept = kept
        self.result = result
        where = f"; kept at {ci_gate.DISCARDED_REF_PREFIX}/{kept}" if kept else ""
        super().__init__(f"gh-review fix touched files outside this PR ({name_paths(paths)}) -- not pushed{where}")


def _committed_since(workdir: Path, base_sha: str) -> list[str]:
    """The paths the commits after `base_sha` touch."""
    code, out, _ = _shell.run(["git", "diff", "--name-only", base_sha, "HEAD"], workdir, timeout=30)
    return out.splitlines() if code == 0 else []


def _fold_before_push(workdir: Path, pre_fix_head: str | None, *, pr_title: str, cycle: int) -> None:
    """Fold what the fix left uncommitted into its commit, since the push
    carries only commits (`ci_gate.fold_uncommitted()`). A fix that
    committed nothing gets no commit made for it; what it left is reported
    rather than staying behind without a word."""
    leftover = _uncommitted_paths(workdir)
    if not leftover:
        return
    if ci_gate.fold_uncommitted(workdir, pre_fix_head):
        console.report(
            pr_title,
            f"gh-review fix c{cycle}: folded {len(leftover)} uncommitted file(s) into the fix commit "
            f"({name_paths(leftover)})",
        )
        return
    console.report(
        pr_title,
        f"gh-review fix c{cycle}: {len(leftover)} uncommitted file(s) left out of the push "
        f"({name_paths(leftover)})",
    )


def _dispatch_fix_and_push(
    *, workdir: Path, pr_title: str, cycle: int, prompt: str,
    resolved: dict[str, ResolvedModel], rundir: Path, budget: FixBudget, run_role_fn,
    limits: dict | None = None,
    stage_name: str | None = None, plan_name: str | None = None, log_workdir: Path | None = None,
    fix_commit: FixCommit = FixCommit.FOLD,
    scope: FixScope | None = None,
) -> tuple[RoleRunResult, list[str], list[str] | None, str, bool, str | None]:
    """One backend fix dispatch + one push, charging the `review`-stage
    budget when (and only when) the push actually landed a NEW commit --
    shared by an ordinary actionable cycle and the backlog-only cycle
    `run_gh_review()` spends on a standing `deferred_notes` once every
    gating signal is already green. Same stage, same `can_spend`/`spend`
    gating either way -- a push landing a commit is what the budget rule
    keys on, not what kind of finding produced it, so the backlog-closing
    cycle earns no separate, unbounded allowance.

    **"Landed a commit" is verified against the SHA captured before the
    dispatch ran, never inferred from `git push` alone.** A dispatch that
    made no change (plausible for the backlog-only cycle in particular --
    its findings are non-blocking by definition, so "nothing fit at this
    low risk" is a legitimate outcome) still pushes the CURRENT head with
    exit 0 ("Everything up-to-date"), and `git rev-parse --short HEAD`
    afterward still resolves to a real SHA -- the same SHA as before the
    dispatch. Trusting that non-empty output alone, as this used to, reads
    a no-op cycle as a landed fix: it both over-charges the `review`-stage
    budget for zero actual work and would record a phantom entry in
    `fix_commits` for a commit that was never new. `pre_fix_head` closes
    that gap the same way `cycle_gate.recheck_route()`'s own `pre_fix_head`
    parameter does for its diff -- compare before/after, never assume.

    Returns `(result, fixed_bullets, deferred_bullets, post_sha,
    landed_new_commit, push_error)`.

    **`post_sha` and `landed_new_commit` answer two DIFFERENT questions
    and must never be collapsed back into one value.** A prior shape
    returned a single `short_sha`, `""` whenever `landed_new_commit` was
    `False` -- which silently broke `run_gh_review()`'s
    `last_pushed_sha`, what `_awaiting_verdict_for_push()` pins every
    later verdict against: an ACTIONABLE cycle syncs `base` in first
    (`_sync_with_origin_main()`), which can leave a genuinely new,
    still-UNPUSHED merge commit sitting at HEAD before this function's own
    `pre_fix_head` is even captured; if THIS cycle's dispatch then makes
    no further change of its own, `pre_fix_head == post_sha` and
    `landed_new_commit` reads `False` even though the push a few lines
    below still genuinely moves origin's head forward by that merge
    commit. Collapsing the two meant `last_pushed_sha` was never re-pinned
    to it, so every subsequent -- correct, fresh -- snapshot read as
    "predates the push" (`_awaiting_verdict_for_push()`'s case 1) and was
    held, spinning the loop until `max_wait_seconds` timed out a PR that
    was actually done. `post_sha` is the sha now genuinely at origin HEAD
    after ANY successful push, whether or not this cycle's OWN dispatch
    added a commit on top of it -- `run_gh_review()` must always re-pin
    `last_pushed_sha` to it. `landed_new_commit` answers the separate
    question of whether THIS cycle's dispatch is why, which is what
    gates the budget charge, `fix_commits`, and the bot-reply's "fixed in
    <sha>" claim.

    `post_sha` is `""` only when the push itself failed -- `push_error` is
    then set, and nothing reached origin to pin against.

    `deferred_bullets` is `None`, not `[]`, when the dispatch produced no
    account at all -- `result.error_detail` set, or its raw output file
    missing. `run_gh_review()`'s `deferred_notes` is documented as always
    the fixing dispatch's own MOST RECENT `DEFERRED:` account; an errored
    dispatch that never ran or never wrote output gave no account, so it
    must not be read as one that reported zero backlog -- doing so would
    silently wipe still-open items nothing examined this cycle. `[]` is
    reserved for the genuine case: the dispatch ran, wrote output, and
    that output had no `DEFERRED:` lines in it -- a real report that
    everything is closed, which does replace `deferred_notes`.
    """
    _, pre_sha_out, _ = _shell.run(["git", "rev-parse", "--short", "HEAD"], workdir, timeout=30)
    pre_fix_head = pre_sha_out.strip()
    # Full SHA -- what `ci_gate.fold_uncommitted()` compares HEAD against.
    fold_base = _head_sha(workdir)

    if scope is not None and scope.live is not None:
        prompt += _WIDEN_NOTICE
    result = run_role_fn(
        workdir=workdir, role="backend", title=f"{pr_title} -- gh-review fix c{cycle}",
        phase="gh",
        prompt=prompt, model=resolved["dev"], rundir=rundir, cycle=cycle,
    )
    # Was never recorded to `cycles_log` at all before this -- a real,
    # pre-existing gap, covering both the ordinary actionable cycle and
    # the backlog-only cycle (both call sites below pass `stage_name`
    # through identically). Omitted when `stage_name` is not given (a
    # caller with no `cycles_log`-scoped identity to record under, e.g. a
    # test).
    if stage_name:
        from reasona import cycles_log

        cycles_log.record_dispatch(
            workdir=workdir, log_workdir=log_workdir or workdir, plan_name=plan_name, stage_name=stage_name,
            stage="review", cycle=cycle,
            role=result.role, model=resolved["dev"],
            result=result.review_result, error_detail=result.error_detail,
            session_id=result.session_id or None,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            started_at=result.started_at, timed_out=result.timed_out,
        )
    has_account = not result.error_detail and result.raw_output_path.is_file()
    text = result.raw_output_path.read_text(encoding="utf-8") if has_account else ""
    fixed_bullets = _parse_fixed_bullets(text)
    deferred_bullets = _parse_deferred_bullets(text) if has_account else None

    _restore_history(workdir, fold_base, pr_title=pr_title, what=f"gh-review fix c{cycle}")
    if fix_commit is FixCommit.FOLD:
        _fold_before_push(workdir, fold_base, pr_title=pr_title, cycle=cycle)

    # Checked on the commits the push would carry, after the fold: a file
    # left uncommitted never leaves this worktree.
    widened: list[str] = []
    if scope is not None and fold_base:
        outside, widened = scope.split(_committed_since(workdir, fold_base))
        if outside:
            kept, _ = ci_gate.pin_and_reset(workdir, fold_base)
            raise FixOutOfScope(outside, kept, result)

    code, _, err = _shell.run(["git", "push", "origin", "HEAD"], workdir, timeout=180, retries=2)
    if code != 0:
        return result, fixed_bullets, deferred_bullets, "", False, _shell.brief(err, 200)

    _, sha_out, _ = _shell.run(["git", "rev-parse", "--short", "HEAD"], workdir, timeout=30)
    post_sha = sha_out.strip()
    landed_new_commit = bool(post_sha) and post_sha != pre_fix_head
    if widened:
        console.report(pr_title, f"gh-review fix c{cycle}: widened files: with {name_paths(widened)}")
        if plan_name and stage_name:
            ledger.record_widened_files(
                log_workdir or workdir, plan_name, stage_name, widened, commit=post_sha, cycle=cycle,
            )
    if landed_new_commit:
        # Charged per FIX_COMMIT, to the `review` stage -- see the module
        # docstring. `can_spend` was already satisfied by `gh_review_cap()`
        # bounding `max_cycles` at entry, but the review stage's OWN cap
        # can still be full even when the pool is not, so it is re-checked
        # rather than assumed.
        if budget.can_spend("review", limits=limits):
            budget.spend("review")
    return result, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, None


def _sync_with_origin_main(workdir: Path, *, base: str = "origin/main") -> str | None:
    """Fetch `base` and merge it in when it has moved ahead of `HEAD` --
    called at the top of every actionable cycle so a dispatched fix always
    lands on an already-current tree, instead of a bot re-flagging content
    this PR never touched (because `base` moved while this PR waited)
    costing a whole extra cycle to discover.

    `base` defaults to `origin/main` but is caller-supplied, matching
    every other base-branch operation in this codebase (`final_phase.
    sync_main()`, `is_up_to_date()`, `capture_changed_files()` all take the
    same `base: str = "origin/main"`) -- `reasona run-plan <plan>
    --base origin/develop` must sync THIS loop against develop too,
    not silently check main regardless of what the rest of the run does.

    A merge conflict is aborted and returned as `_sync_conflict_reason()`;
    `run_gh_review()` decides whether dev resolves it
    (`_resolve_sync_conflict()`). Any other failure returns its own
    reason, the same "dev agent error" shape the `git push` failure below
    uses. Returns `None` on a clean sync -- nothing to merge, or a merge
    that concluded without conflict.
    """
    remote = base.split("/", 1)[0] if "/" in base else "origin"
    code, _, err = _shell.run(["git", "fetch", remote, "--quiet"], workdir, timeout=60, retries=2)
    if code != 0:
        return f"dev agent error: git fetch {remote} failed: {_shell.brief(err, 200)}"

    code, out, err = _shell.run(["git", "rev-list", "--count", f"HEAD..{base}"], workdir, timeout=30)
    if code != 0:
        return f"dev agent error: git rev-list failed: {(err or out).strip()[:200]}"
    if out.strip() in ("", "0"):
        return None

    # Imported here: `final_phase` imports this module.
    from reasona import final_phase

    code, out, err = _shell.run(
        ["git", "merge", "--no-edit", "-m", final_phase.merge_title(base), base], workdir, timeout=180,
    )
    if code == 0:
        return None
    _shell.run(["git", "merge", "--abort"], workdir, timeout=30)
    return _sync_conflict_reason(base)


def _no_verdict_reason(snap: dict, configured: dict) -> str:
    """`compliance finished without a verdict (run 77) -- rerun it, then
    resume`, one clause per gate in that state."""
    gates = [
        f"{gate} finished without a verdict (run {snap[gate].get('run_id') or '?'})"
        for gate in watch.GATES
        if snap[gate]["state"] == "no_verdict" and configured[gate]
    ]
    return "; ".join(gates) + " -- rerun it, then resume"


def _sync_conflict_reason(base: str) -> str:
    return f"dev agent error: sync conflict with {base}"


def _resolve_sync_conflict(
    *, workdir: Path, repo_workdir: str | Path | None, pr_title: str, resolved: dict[str, ResolvedModel],
    rundir: Path, budget: FixBudget, base: str, run_role_fn, resolve_models_fn,
    plan_name: str | None, stage_name: str | None,
) -> tuple[str | None, Failure, list[RoleRunResult]]:
    """Merge `base` again and have dev resolve the conflict --
    `final_phase.run_sync_cycle()`, the resume, pre-ship and final-round
    syncs' own step. A PR whose files are also another PR's (a shared doc
    two units edit in parallel) conflicts here once the other merges.

    Returns `(reason, failure, dispatches)`; `reason` is `None` when the
    merge concluded and the watch goes on.
    """
    # Imported here: `final_phase` imports this module.
    from reasona import final_phase

    status, reason, dispatches, _, substantive = final_phase.run_sync_cycle(
        workdir=workdir, repo_workdir=repo_workdir, pr_title=pr_title, resolved=resolved, rundir=rundir,
        budget=budget, base=base, run_role_fn=run_role_fn, resolve_models_fn=resolve_models_fn,
        plan_name=plan_name, label="sync-gh", stage_name=stage_name, phase="gh",
        ci_scope=ci_gate.CiScope.FROM_PR,
    )
    if status == "stopped":
        return reason, Failure.STOPPED, dispatches
    if status != "ok":
        return reason, Failure.BLOCKED, dispatches
    if substantive:
        return (
            f"gh-review sync resolved a substantive merge conflict with {base} -- review/scan must re-run",
            Failure.NEEDS_REVIEW, dispatches,
        )
    return None, Failure.BLOCKED, dispatches


def _progress_signature(snap: dict) -> tuple:
    """A cheap fingerprint of what one watcher poll actually observed --
    each signal's state plus whatever identifies THIS instance of it (CI's
    head SHA, the compliance comment id, the bugbot review id). Two polls
    with the same signature learned nothing new; a changed signature is a
    genuinely new head SHA landing, a check finishing, or a bot artefact
    appearing -- see `run_gh_review()`'s own docstring for why that
    distinction, not raw elapsed time, drives `max_wait_seconds`.

    `ci.get("required_hold")` and the identity of `ci["required_missing"]`
    are in here too, beside `ci["state"]`/`head_sha` rather than instead of
    them: a synthetic required-missing `pending`
    (`gh_review_watch.apply_required()`) becoming a REAL check record that
    is also `pending`, on an unchanged head, would otherwise fingerprint
    identically across the two polls and never reset `last_progress` -- a
    check that appears late would then be timed against a stall interval
    that started before it existed."""
    return (
        snap["ci"]["state"], snap["ci"].get("head_sha"),
        snap["ci"].get("required_hold"), tuple(snap["ci"].get("required_missing") or ()),
        snap["compliance"]["state"], snap["compliance"].get("comment_id"),
        snap["bugbot"]["state"], snap["bugbot"].get("review_id"),
    )


def _wait_budget(pinned: int | None, log_workdir: Path, scope: config_file.LimitScope) -> int:
    """The stall budget one poll is bounded by: `--gh-review-max-wait` when
    the caller pinned it, otherwise `<scope>.gh_review_max_wait_s` resolved
    fresh. Only the announcement line above the poll loop calls this -- the
    loop itself reads the key out of the `limits` dict it already
    re-resolves every iteration, rather than loading the two config files a
    second time per poll."""
    if pinned is not None:
        return pinned
    return config_file.resolve_limit(
        scope, "gh_review_max_wait_s",
        project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
    )


def run_gh_review(
    *,
    workdir: str | Path,
    repo_workdir: str | Path | None = None,
    pr_url: str,
    pr_num: int,
    pr_title: str,
    resolved: dict[str, ResolvedModel],
    rundir: str | Path,
    budget: FixBudget,
    max_wait_seconds: int | None = None,
    #: Which command's caps this watch runs under. `run-plan` drives this
    #: loop for a CODE PR and `ship-plan` for a plan DOCUMENT's PR -- same
    #: code, different CI, therefore different numbers. Defaults to
    #: `RUN_PLAN` because that is the caller this loop was written for; the
    #: document driver passes `SHIP_PLAN` explicitly.
    scope: config_file.LimitScope = config_file.RUN_PLAN,
    poll_interval_seconds: int = POLL_INTERVAL_SECONDS,
    base: str = "origin/main",
    run_role_fn=run_role,
    configured_gates: dict | None = None,
    resolve_models_fn=None,
    stage_name: str | None = None,
    plan_name: str | None = None,
    #: The short sha this call's OWN caller already knows it just pushed --
    #: `create_pr()`'s/`gh_pr.run_gh_pr()`'s callers, and `ship_plan.py`'s
    #: own `_push_branch()`, all read it back from their own push already,
    #: so this asks for that value rather than re-deriving it with a fresh
    #: `git rev-parse` here (workdir could have moved on by the time this
    #: runs, and a caller-supplied value is what was ACTUALLY pushed
    #: regardless). Seeds `last_pushed_sha` below so the settle window
    #: (see the module docstring's "Matching the SHA is necessary but not
    #: sufficient" section) also covers the push that CREATED this PR --
    #: the one made before `run_gh_review()` was ever called, which every
    #: pre-existing caller left uncovered. `None` (every pre-existing
    #: caller) keeps `last_pushed_sha` starting empty, unchanged prior
    #: behavior: a run whose first poll is already `terminal` classifies
    #: exactly as it did before this parameter existed.
    initial_head_sha: str | None = None,
    #: Who commits a fix's work before the push -- see `FixCommit`.
    #: `ship-plan` passes `ROLE`; every other caller folds.
    fix_commit: FixCommit = FixCommit.FOLD,
    #: The unit's declared `files`. Given, a fix may touch only these and
    #: what the PR already changes (`FixScope`). `None` -- ship-plan, whose
    #: fix role checks its own commit -- checks nothing.
    declared_files: list[str] | None = None,
    #: This unit's live manifest -- `FixScope.live`. `None` keeps the scope
    #: at `declared_files`.
    live_manifest: Callable[[], Sequence[str]] | None = None,
    sync_conflict: SyncConflict = SyncConflict.RESOLVE,
) -> GhReviewResult:
    workdir = Path(workdir)
    # `repo_workdir`, when given, is the top-level target repo -- same
    # `workdir`-is-this-unit's-own-worktree / `repo_workdir`-is-the-
    # source-of-truth split `pr_cycle.run_pr_cycle()`/`final_phase.
    # run_sync_cycle()` already make for `dev-limits:` resolution.
    # `workdir` carries no `.reasona/reasona.yml` (§3.58) -- reading it
    # instead of `repo_workdir` would run this function's own poll loop
    # below on the stock defaults. Omitted (every pre-existing caller/
    # test), falls back to `workdir` -- unchanged prior behavior.
    log_workdir = Path(repo_workdir) if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role_fn, repo_workdir)
    rundir = Path(rundir)
    # Taken before any fix: what the PR changes now is what its review saw.
    fix_scope = (
        FixScope(frozenset(ci_gate.changed_files(workdir, base)), tuple(declared_files), live_manifest)
        if declared_files is not None else None
    )
    owner_repo = owner_repo_from_pr_url(pr_url)
    if owner_repo is None:
        return GhReviewResult(passed=False, reason=f"could not parse owner/repo from PR url: {pr_url}")

    # Which of compliance/bugbot this TARGET repo can even produce -- see
    # `watch.classify()`'s own docstring on why `missing` from a gate with
    # no workflow installed must not be waited on forever. Detected once
    # per call rather than per poll: which workflows exist does not change
    # mid-run. `configured_gates`, when given, overrides detection --
    # tests inject it directly rather than writing `.github/workflows/`
    # fixtures for every scenario.
    # Asked ONCE, here, not per poll: enabling or disabling a workflow is an
    # operator action taken between runs, not a signal that moves while a
    # watch is in flight -- and it is a whole extra `gh` round trip per poll
    # for an answer that does not change. A query that cannot be answered
    # raises out of here rather than reading as "no gates", which would pass
    # the PR by claiming checks nobody could ask about do not apply.
    if configured_gates is not None:
        configured = configured_gates
    else:
        try:
            configured = watch.active_gates(owner_repo[0], owner_repo[1], workdir, timeout=watch.GH_TIMEOUT)
        except watch.FetchError as exc:
            return GhReviewResult(passed=False, reason=f"gh-review: {exc}")

    # Named so an operator can see which gates this run is holding itself
    # to -- a gate silently absent (a workflow never renamed to the
    # `Reasona -` contract, or disabled) is otherwise invisible until the
    # PR merges without it.
    live = [g for g in watch.GATES if configured.get(g)]
    console.report(
        pr_title,
        "gh-review: GitHub gates active -- " + (", ".join(live) if live else "none"),
    )

    # Asked once too, for the same reason as `active_gates()` above -- a
    # ruleset or branch-protection change is an operator action between
    # runs, not a signal that moves mid-watch. Limits are resolved fresh
    # here (rather than reusing `watch.GH_TIMEOUT`, `active_gates()`'s own
    # fallback) so the operator's configured `gh_timeout_s` actually
    # reaches this call; the poll loop below re-resolves the same scope
    # for the same reason. Unlike `active_gates()`, an unreadable answer
    # does not stop the run -- see `watch.fetch_required_checks()`'s own
    # docstring for why the two differ on purpose.
    required_limits = config_file.resolve_limits(
        scope, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
    )
    required_checks = watch.fetch_required_checks(
        owner_repo[0], owner_repo[1], _base_branch(base),
        workdir, timeout=required_limits["gh_timeout_s"],
    )
    if required_checks is None:
        console.report(pr_title, "gh-review: required checks -- could not be read from GitHub")
    else:
        names = ", ".join(
            f"{name} x{required_checks[name]}" if required_checks[name] > 1 else name
            for name in sorted(required_checks)
        )
        console.report(pr_title, "gh-review: required checks -- " + (names or "none"))

    # No attempt is made to match a FAILING CI check to a disabled workflow.
    # A check run's name is its JOB's name, which the workflow list does not
    # give, so any mapping here would be a guess. It costs little: a disabled
    # workflow produces no new check at all, so the only case is a stale
    # failure from before it was disabled -- and that already resolves
    # correctly, just `gh_rerun_attempts` polls later, through the same
    # unresolved path everything else takes.

    # `limits`/`max_cycles`/`wait_budget` are resolved fresh on every
    # poll iteration below, not here, from `log_workdir` -- see its own
    # definition above.
    start = time.monotonic()
    last_progress = start
    last_signature = None
    watcher_calls = 0
    # Consecutive polls whose snapshot could not be fetched, and the last
    # error -- reported, so a watch that cannot read the PR is not taken
    # for one whose head GitHub reports pending.
    fetch_failures = 0
    last_fetch_error = ""
    # When the current run of `no_verdict` polls began.
    no_verdict_since: float | None = None
    # One tally for the whole watch, not per cycle: the cap on re-dispatching
    # a crashed CI job only means anything if it survives the loop.
    gh_rerun_counts: dict[str, int] = {}
    #: When each check was last re-dispatched, so `gh_rerun_interval_s` is
    #: measured across polls rather than within one.
    gh_rerun_at: dict[str, float] = {}
    # Load-bearing, not bookkeeping: `apply_skips()` below reads it to take
    # these checks OUT of the CI state, which is the only way a `skip` run
    # terminates. What each name means to a later reader is recorded by
    # `cycles_log.record_ci_event()` at the moment it is appended.
    skipped_checks: list[str] = []
    dispatches: list[RoleRunResult] = []
    fix_commits: list[str] = []
    cycle = 0
    # In-process scratch state, not a file -- the review-cycle loop's own
    # `cycles.jsonl` equivalent, scoped to this one call. Always the fixing
    # dispatch's own most recent `DEFERRED:` account, never independently
    # re-derived from bot-comment markdown.
    deferred_notes: list[str] = []
    # The CI checks the last fix deferred without a commit, with its
    # `DEFERRED:` lines: a scope judgement, not asked again (§3.317).
    declined_ci: tuple[list[str], list[str]] | None = None
    # Short sha of the most recent push that actually landed a commit --
    # what `_snapshot_predates_push()` pins every later verdict against.
    # Updated from BOTH push sites (ordinary actionable cycle and
    # backlog-only cycle) -- the staleness window is a property of pushing,
    # not of what kind of finding prompted the push. Seeded from
    # `initial_head_sha` (see its own parameter docstring) rather than left
    # empty, when the caller has one to give.
    last_pushed_sha = initial_head_sha or ""
    # How many CONSECUTIVE polls have seen `head_sha == last_pushed_sha`.
    # Only the no-cadence caller (`poll_interval_seconds <= 0`, which never
    # sleeps and so accrues no real time) settles on this -- see
    # `_settle_window_exhausted()`.
    matching_polls = 0
    # `time.monotonic()` at the first poll that saw `head_sha` match
    # `last_pushed_sha`, kept separate from `head_first_seen_at` below --
    # the ONLY clock `_backlog_cycle_floor()` may read for its
    # `settle_elapsed_seconds` argument. `head_first_seen_at` was widened
    # by this PR to seed on ANY observed head change, so on a watch that
    # spends a required-check hold or a long genuine CI-pending wait on a
    # head THIS run never pushed, it no longer means "how long this run's
    # own last push took to settle" -- exactly the quantity the backlog
    # floor prices. Reset alongside `matching_polls` and `last_pushed_sha`
    # at both push sites, same lifecycle as before this PR's widening.
    pushed_head_settle_started_at = 0.0
    # `time.monotonic()` at the first poll that observed the CURRENT head --
    # widened past the settle window's own use (which only ever needed the
    # PUSHED head): `REQUIRED_HOLD_SECONDS` below measures its bound from
    # this same timestamp, and that bound can be paid on a head no push of
    # this run produced. 0.0 means "no head observed yet". Re-seeded, below
    # the snapshot fetch, on EITHER of two conditions -- the observed
    # `head_sha` changed, or this is still 0.0 -- because seeding it once
    # and never again would start both clocks on whatever head the first
    # poll happened to see, including an OLDER head
    # `_awaiting_verdict_for_push()` case 1 is holding for, which reads
    # `settle_elapsed` as already spent the moment the real pushed head
    # appears and releases case 2's ambiguous `passing` immediately -- the
    # vacuous-green false pass `_settle_window_exhausted()` exists to
    # close.
    #
    # The second condition is what keeps the push sites' own reset below
    # working, and it is NOT redundant with the first: a push zeroes this
    # (with `matching_polls`, for the settle window's own no-cadence
    # fallback) without touching `last_observed_head_sha`, and a push that
    # landed no new commit -- or one GitHub has not published yet -- leaves
    # the OBSERVED head exactly where it was. On a head-change test alone
    # the clock would then never restart, and the read below is UNGUARDED:
    # `settle_elapsed` would be measured from 0.0 -- the monotonic clock's
    # own origin, tens of thousands of seconds back -- so every poll would
    # read the window as already spent, and case 2 would accept an
    # ambiguous `passing` the instant it appears instead of holding it.
    # That is the vacuous-green false pass `_settle_window_exhausted()`
    # exists to close, arriving through the very reset meant to keep this
    # clock honest.
    head_first_seen_at = 0.0
    # `head_sha` last seen, so the re-seed above can tell "still this head"
    # from "a new one just appeared" -- a sentinel, not `None` or `""`,
    # because `None` is ambiguous between two different starting
    # conditions: "no head has been observed yet" and "this poll could not
    # read one" (`parse_ci()` yields `None` for an unparseable commit
    # node). Neither is evidence of a head CHANGE, so the comparison needs
    # a value that cannot equal either -- `last_observed_head_sha` is
    # itself never assigned `None` below, precisely so this sentinel is
    # the only thing an unparseable first poll ever compares equal to.
    last_observed_head_sha = object()
    # Whether a synthetic required-check hold (`gh_review_watch.
    # apply_required()`'s `ci["required_hold"]`) is in force -- across
    # polls, so the start/end report lines below fire exactly once per
    # hold however many polls it spans, and the release step knows there
    # is a hold to release. `required_hold_missing` is the most recent
    # `ci["required_missing"]` seen while it was, for the end line's own
    # wording once the hold clears.
    required_hold_active = False
    required_hold_missing: list[str] = []
    # `watch.required_context_producers()` per still-missing name, captured
    # the instant the hold OPENS (never re-captured on a later poll of the
    # SAME hold) -- the baseline record appearance is measured against.
    # required=True evidence that already sat on the snapshot before the
    # hold began is not a NEW record; only a producer identity beyond this
    # baseline is. Overwritten wholesale, never merged, on every fresh hold
    # -- see the open site below.
    required_hold_evidence: dict[str, frozenset] = {}
    # Whether the hold's own bound has already been spent on the head
    # currently observed. `apply_required()` is a pure transform, so it
    # re-synthesises the SAME hold out of the SAME snapshot on every poll
    # after the release; without this the release step would rewrite the
    # state (which it must keep doing) and report a fresh start/end pair
    # each time, and an operator reading the log could not tell how many
    # holds a watch actually paid. Cleared on an observed HEAD CHANGE and
    # nowhere else -- a new head is new evidence and buys its own bound,
    # while the clock beside it re-seeds on more occasions than that.
    required_hold_spent = False
    # True from the instant a poll classifies `terminal` -- but ONLY until
    # either a fresh classification comes back non-`terminal`, or a NEW
    # push actually lands (both mean the head this was certified for is no
    # longer HEAD, or no longer known-good). Never assume: cleared at every
    # site that can invalidate it, re-earned only by a classification that
    # examined the CURRENT head. Consulted by the timeout check right below
    # and the backlog-only push-failure return further down -- see the
    # module docstring's matching section.
    reached_terminal = False
    # Real `time.monotonic()` cost of the most recent `_dispatch_fix_and_push()`
    # call -- dispatch plus its push -- from EITHER call site (ordinary
    # actionable cycle or backlog-only cycle): the same real-world cost
    # `_BACKLOG_DISPATCH_AND_PUSH_SECONDS` guesses at, now measured instead
    # of guessed once this run has actually paid it once. 0.0 means "no
    # dispatch has run yet this call" -- `_backlog_cycle_floor()` falls
    # back to the guess in that case, same as it does for an unmeasured
    # settle window.
    dispatch_and_push_elapsed = 0.0

    console.report(
        pr_title,
        f"gh-review: polling CI/bot checks (max_wait "
        f"{_wait_budget(max_wait_seconds, log_workdir, scope)}s)",
    )
    while True:
        # Re-resolved every poll -- the top-of-function read above only
        # covers `max_cycles` as it stood when this call started.
        limits = config_file.resolve_limits(
            scope, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
        )
        max_cycles = budget.gh_review_cap(limits=limits)
        # Same freshness, for the same reason: a watch stalled against a
        # slow CI queue is exactly when an operator raises this, and a
        # budget read once at entry could only ever help the NEXT run.
        wait_budget = max_wait_seconds if max_wait_seconds is not None else limits["gh_review_max_wait_s"]
        # Re-resolved every poll, like the caps beside it: an operator
        # watching a run stall on a check that will never answer can flip
        # this in `reasona.yml` and have the very next poll see it. The
        # `--gh-unresolved` flag still wins, through `config_file`'s option
        # pin -- a flag is fixed for the process, which is what pins it.
        gh_unresolved = config_file.resolve_option(
            scope, "gh_unresolved",
            project_cfg=config_file.load_project(log_workdir),
            global_cfg=config_file.load_global(),
        )
        models = resolve_models_fn() if resolve_models_fn is not None else resolved
        now = time.monotonic()
        elapsed = now - start
        stalled = now - last_progress
        if stalled >= wait_budget:
            if reached_terminal:
                return GhReviewResult(
                    passed=True,
                    reason="ci green, compliance pass, bugbot clean "
                    "(backlog cleanup still in flight when max_wait_seconds elapsed)",
                    ci_green=True, bots_approved=2, fix_commits=fix_commits,
                    watcher_calls=watcher_calls, elapsed_sec=elapsed, dispatches=dispatches,
                    deferred_notes=deferred_notes,
                )
            state = "pending state"
            if fetch_failures:
                state = (
                    f"snapshot fetch failing for the last {fetch_failures} "
                    f"poll(s): {last_fetch_error}"
                )
            return GhReviewResult(
                passed=False, reason=f"timeout: no progress for {wait_budget}s ({state})",
                fix_commits=fix_commits, watcher_calls=watcher_calls, elapsed_sec=elapsed,
                dispatches=dispatches, deferred_notes=deferred_notes,
            )

        watcher_calls += 1
        try:
            snap = watch.take_snapshot(
                owner_repo[0], owner_repo[1], pr_num, workdir, gh_timeout=limits["gh_timeout_s"],
            )
        except watch.FetchError as exc:
            msg = str(exc)
            if msg.startswith("pr not open"):
                return GhReviewResult(
                    passed=False, reason=msg, fix_commits=fix_commits,
                    watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                    deferred_notes=deferred_notes,
                )
            # One line per failing streak, not one per poll.
            if not fetch_failures:
                console.report(pr_title, f"gh-review: snapshot fetch failing -- {msg}")
            fetch_failures += 1
            last_fetch_error = msg
            time.sleep(poll_interval_seconds)
            continue

        if fetch_failures:
            console.report(
                pr_title,
                f"gh-review: snapshot fetch recovered after {fetch_failures} failed poll(s)",
            )
            fetch_failures = 0

        snap = apply_skips(snap, skipped_checks)
        snap = watch.apply_required(snap, required_checks)

        head_sha = snap.get("head_sha")
        # `head_sha is not None` guards this: `parse_ci()` yields `None`
        # for a snapshot whose response carries no commit node, and that
        # is not evidence the head moved -- only that this one poll could
        # not name it. Without the guard, one such poll mid-hold reads as
        # a head change, clears `required_hold_spent`, and opens a SECOND
        # hold (with its own start/end pair and its own full bound) on the
        # very same head the next poll returns -- exactly the double-pay
        # `required_hold_spent` exists to prevent.
        head_changed = head_sha is not None and head_sha != last_observed_head_sha
        # An unexpected replacement: the expected head (`last_pushed_sha`)
        # was already confirmed on a prior poll (`matching_polls > 0`,
        # reset to 0 only when THIS loop's own push re-pins
        # `last_pushed_sha`), and the head just observed is a DIFFERENT
        # one this loop never pushed -- an external push landed on the PR
        # branch. Blocked here, before `apply_required()`'s hold can open
        # (or release) on the replacement head: `_awaiting_verdict_for_push()`
        # pins every verdict against `last_pushed_sha`, which nothing here
        # re-pins to an external push, so a required-check hold on this
        # head would eventually spend its bound, log a merge attempt, and
        # then loop on the SHA mismatch forever instead of actually
        # reaching `classify()`. Returned as a clear outcome instead, so
        # the caller revalidates the replacement head rather than reading
        # a merge attempt that can never proceed.
        if head_changed and matching_polls > 0 and head_sha is not None and not head_sha.startswith(last_pushed_sha):
            # Close whatever hold was open on the head being replaced --
            # the same "head changed" end line the ordinary mid-hold
            # replacement reports below -- so this exit still closes every
            # start line it opened, per `docs/ARCHITECTURE.md`'s "closed by
            # its own end line" invariant, even though the run stops here.
            if required_hold_active:
                required_hold_active = False
                console.report(
                    pr_title,
                    "gh-review: required check hold ended -- head changed"
                    + f" to {head_sha[:12]}",
                )
            return GhReviewResult(
                passed=False,
                reason=(
                    f"blocked: PR head replaced by an external push after "
                    f"{last_pushed_sha} was observed -- revalidate {head_sha[:12]}"
                ),
                fix_commits=fix_commits, watcher_calls=watcher_calls,
                elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                deferred_notes=deferred_notes,
            )
        if head_changed or not head_first_seen_at:
            # Guarded the SAME way and separately from the clock below --
            # this arm also fires on an unparseable poll whenever a push
            # site (below) already zeroed `head_first_seen_at` under an
            # UNCHANGED head, and an unguarded assignment here would still
            # store `None`, even though `head_changed` itself came out
            # `False`. The clock re-seed that arm exists for still has to
            # run every time, unparseable poll or not -- only the identity
            # this compares against must never become a value no real head
            # can equal. With the guard, `last_observed_head_sha` is never
            # overwritten with `None`, so a real head returning after one
            # or more unparseable polls compares against whatever real
            # head it actually replaces -- a genuine change reads as one,
            # and the SAME head returning does not.
            if head_sha is not None:
                last_observed_head_sha = head_sha
            head_first_seen_at = time.monotonic()
        if head_changed:
            # Only a genuinely NEW head buys a new bound. The re-seed above
            # also fires on a clock a push site zeroed under an UNCHANGED
            # head (a push that landed no commit, or one GitHub has not
            # published), and clearing the latch there would let one head
            # pay `REQUIRED_HOLD_SECONDS` twice -- a second start/end pair
            # in the log and a second full wait in the watch, both on
            # evidence nothing about the required check had changed.
            required_hold_spent = False
            # Cleared beside it, not left standing: a head that arrives
            # while a hold on the OLD head is still active (an external
            # push to the PR branch, since this loop cannot itself push
            # during a hold) must not inherit that hold's start line. Left
            # `True`, the very next `if ci.get("required_hold")` block
            # below would see `required_hold_active` already set and skip
            # printing a start line for the NEW head's own bound, while
            # still charging it the full wait -- one start line and one end
            # line spanning two separate holds.
            #
            # Reported here rather than silently dropped, because the
            # `elif` below can no longer see this hold once the flag is
            # down: a start line with no end line is the one shape
            # `[key: external-validation]`'s runbook cannot read, and the
            # plan reserves "no end line of its own" for the stall-budget
            # exit alone, where the watch's own stall report says what
            # happened. Here the watch runs on to an ordinary verdict, so
            # nothing else would record that the hold ended
            # (`docs/ARCHITECTURE.md` §3.109's head-change exit).
            if required_hold_active:
                required_hold_active = False
                # `[:12]`, matching this project's other operator-facing
                # SHA truncations (`final_phase.py`'s `final_audit skipped
                # (already clean at {current_head[:12]})`, `cycle_gate.py`'s
                # commit sha) -- one length across the log an operator
                # reads, not a third one this line would otherwise add.
                console.report(
                    pr_title,
                    "gh-review: required check hold ended -- head changed"
                    + (f" to {head_sha[:12]}" if head_sha else ""),
                )
        if last_pushed_sha and head_sha and head_sha.startswith(last_pushed_sha):
            matching_polls += 1
            if not pushed_head_settle_started_at:
                pushed_head_settle_started_at = time.monotonic()

        # Unguarded on purpose, and NOT because the seed above cannot
        # leave a falsy value: `time.monotonic()` reading exactly 0.0
        # seeds one, which is what the fake clocks in
        # `tests/test_gh_review.py` start at 1000.0 to avoid. It is safe
        # because that same falsiness re-seeds the timestamp on the very
        # next poll (`head_changed or not head_first_seen_at` runs on
        # every one), so the subtraction is always against a timestamp
        # taken for the head standing now -- 0.0 minus 0.0 on the poll
        # that seeded it, never a stale origin. Real elapsed time since
        # the CURRENT head was first observed, then, not only since a
        # pushed one settled.
        settle_elapsed = time.monotonic() - head_first_seen_at
        pushed_head_settle_elapsed = (
            time.monotonic() - pushed_head_settle_started_at if pushed_head_settle_started_at else 0.0
        )

        # A synthetic required-check hold (`ci["required_hold"]`, set only
        # where `apply_required()` turned an otherwise-passing rollup into
        # a synthetic `pending` -- never on a genuine `pending`/`failing`,
        # which carries no such key) reports its own start/end lines here
        # and, on `REQUIRED_HOLD_SECONDS` of the SAME clock the settle
        # window above measures, releases itself back to `passing` before
        # `classify()` ever sees this snapshot -- one of the exits
        # `docs/ARCHITECTURE.md` §3.109 enumerates, and the only one that
        # is a RELEASE (`docs/plans/06-required-checks.md` PR 4 named the
        # hold's own three; the snapshot moving under the hold forces the
        # other two). Read `ci["required_hold"]` alone, per `[key:
        # required-wait]`: never `ci["required_missing"]` alone and never
        # a bare `ci["state"] == "pending"`, both of which a genuine
        # unfinished check also produces. The record-appearance exit
        # needs no release step of its own -- once a record exists
        # `apply_required()` sets no `required_hold` on this snapshot, and
        # the `elif` below only reports that the hold ended, as it does
        # for the rollup that stopped being otherwise-passing. The
        # stall-budget exit is not handled here either: it is the loop's
        # own stall branch above, unchanged by this PR, and the
        # head-change exit reports from the re-seed block above.
        #
        # **The state rewrite runs on every poll; the two report lines run
        # once per head.** A released hold does not stop `apply_required()`
        # synthesising the same `pending` from the same snapshot on the
        # next poll -- it is a pure transform with no memory -- so the
        # rewrite has to be re-applied for as long as the rollup stays
        # otherwise-passing and the record stays absent, or the very next
        # poll would put the watch back behind a hold its bound already
        # paid for. What must NOT repeat is the reporting:
        # `required_hold_spent` latches the bound for the current head, so
        # a watch whose other gate is still pending after the release
        # emits one start line and one end line rather than a pair per
        # poll.
        #
        # That latch, not `settle_elapsed`, is what keeps the release
        # applied. The clock underneath it is the settle window's as well,
        # and a push landing between two polls re-seeds it -- reading the
        # bound off the clock alone would put a head that already paid it
        # back behind the full wait the moment any push zeroed the
        # timestamp, on a head whose required check is exactly as absent as
        # it was a poll ago.
        #
        # `head_pin_unresolved`, checked before any of the above is
        # allowed to open or release a hold: `matching_polls == 0` means
        # the pushed head H has never once been confirmed, so a
        # non-matching `head_sha` here is not yet distinguishable from
        # ordinary propagation lag (`_awaiting_verdict_for_push()` case 1)
        # -- the `matching_polls > 0` guard above only catches a
        # replacement AFTER H was confirmed. Opening a hold on such a
        # snapshot anyway would spend `REQUIRED_HOLD_SECONDS` and report a
        # merge attempt `_awaiting_verdict_for_push()` can never accept for
        # a head that is not H, then repeat on the next non-matching head
        # -- the SHA pin has to be resolved before the hold machinery ever
        # runs, not after. Skipped here, the snapshot's `required_hold`
        # state is left exactly as `apply_required()` produced it and the
        # stale-head path below (`_awaiting_verdict_for_push()`) holds the
        # loop instead, bounded by the ordinary stall budget like any other
        # unresolved poll.
        head_pin_unresolved = (
            bool(last_pushed_sha)
            and head_sha is not None
            and not head_sha.startswith(last_pushed_sha)
            and matching_polls == 0
        )
        ci = snap["ci"]
        if head_pin_unresolved:
            pass
        elif ci.get("required_hold"):
            required_hold_missing = list(ci.get("required_missing") or [])
            if not required_hold_active and not required_hold_spent:
                required_hold_active = True
                required_hold_evidence = {
                    name: watch.required_context_producers(ci.get("contexts") or [], name)
                    for name in required_hold_missing
                }
                console.report(
                    pr_title,
                    "gh-review: required check hold -- waiting on " + ", ".join(required_hold_missing),
                )
            if required_hold_spent or settle_elapsed >= REQUIRED_HOLD_SECONDS:
                released = dict(ci)
                released["state"] = "passing"
                released.pop("required_hold", None)
                released.pop("required_missing", None)
                snap = {**snap, "ci": released}
                if not required_hold_spent:
                    required_hold_spent = True
                    required_hold_active = False
                    console.report(
                        pr_title,
                        f"gh-review: required check hold ended -- {REQUIRED_HOLD_SECONDS}s bound "
                        "spent, merge attempt proceeding",
                    )
        elif required_hold_active:
            required_hold_active = False
            # `ci.get("required_hold")` can go absent for more than the
            # record actually appearing: `apply_required()` also backs off
            # the instant the underlying rollup stops being
            # otherwise-passing (an unrelated check turning `failing`) or
            # `contexts_truncated` flips true mid-hold. Read the snapshot
            # itself rather than assuming the happy exit -- and against the
            # baseline captured when the hold opened, not against bare
            # presence: a same-named context with `required` false is the
            # impostor §The satisfaction test names, and a required=True
            # producer that was ALREADY there when the hold began is not a
            # new record either -- both can sit on the snapshot unchanged
            # while an UNRELATED check is what actually moved the rollup
            # off `passing`. Only a producer identity beyond that baseline
            # is a record that just appeared.
            still_missing = [
                n for n in required_hold_missing
                if not (
                    watch.required_context_producers(ci.get("contexts") or [], n)
                    - required_hold_evidence.get(n, frozenset())
                )
            ]
            if required_hold_missing and not still_missing:
                console.report(
                    pr_title,
                    "gh-review: required check hold ended -- record appearance for "
                    + ", ".join(required_hold_missing),
                )
            else:
                end_reason = f"ci={ci.get('state')}"
                if ci.get("contexts_truncated"):
                    end_reason += " (contexts truncated)"
                if still_missing:
                    end_reason += ", no record for " + ", ".join(still_missing)
                console.report(pr_title, f"gh-review: required check hold ended -- {end_reason}")

        signature = _progress_signature(snap)
        if signature != last_signature:
            last_progress = time.monotonic()
            last_signature = signature
            console.report(
                pr_title,
                f"gh-review: state changed -- ci={snap['ci']['state']} "
                f"compliance={snap['compliance']['state']} bugbot={snap['bugbot']['state']}",
            )

        status = watch.classify(snap, configured=configured)
        elapsed = time.monotonic() - start

        # A snapshot that is not yet a verdict ON our last fix push -- an
        # older head, or the right head with an ambiguous `passing` CI
        # verdict still within its settle window -- describes code that
        # push replaced or cannot yet be trusted. Held as `continue`
        # regardless of what `classify()` said, so `max_wait_seconds`
        # bounds the wait the same way it bounds any other pending state.
        if _awaiting_verdict_for_push(
            snap, last_pushed_sha, matching_polls=matching_polls,
            settle_elapsed_seconds=settle_elapsed, poll_interval_seconds=poll_interval_seconds,
        ):
            time.sleep(poll_interval_seconds)
            continue

        # An `actionable` classification of the CURRENT head is actual
        # evidence `reached_terminal` was certified for a head that is no
        # longer known-good (a re-triggered workflow can flip an already-
        # certified head's own verdict with no push from this call at all)
        # -- see the module docstring's "only sound for the EXACT head"
        # section. `continue` is deliberately NOT included: still-pending
        # CI/bot workflows on the SAME, unmoved head are not evidence of
        # anything wrong, only of GitHub not having finished reporting yet
        # -- clearing on that too would fail a run over nothing more than
        # re-polling too fast on code already proven good, itself a
        # violation of "the backlog is never a reason to fail."
        if status == "actionable":
            reached_terminal = False

        # A gate's run on this head is over and posted nothing to read:
        # past the grace, waiting on it is waiting on nothing.
        if status != "no_verdict":
            no_verdict_since = None
        else:
            now = time.monotonic()
            if no_verdict_since is None:
                no_verdict_since = now
            if now - no_verdict_since < GATE_VERDICT_GRACE_SECONDS:
                time.sleep(poll_interval_seconds)
                continue
            return GhReviewResult(
                passed=False, reason=_no_verdict_reason(snap, configured),
                fix_commits=fix_commits, watcher_calls=watcher_calls, elapsed_sec=now - start,
                dispatches=dispatches, deferred_notes=deferred_notes,
            )

        if status == "terminal":
            reached_terminal = True
            approved = sum(1 for s in (snap["compliance"]["state"], snap["bugbot"]["state"]) if s in ("pass", "clean"))
            skipped = [
                gate for gate, is_configured in (("compliance", configured["compliance"]), ("bugbot", configured["bugbot"]))
                if not is_configured and snap[gate]["state"] == "missing"
            ]
            reason = "ci green, compliance pass, bugbot clean"
            if skipped:
                reason += f" (skipped, not configured on this repo: {', '.join(skipped)})"

            # Every gating signal has passed. A non-empty backlog is still
            # not a reason to fail -- but while cycle budget remains AND a
            # meaningful amount of the wall-clock budget remains, it is
            # worth one more cycle to close before returning: this is the
            # one case `terminal` does not return immediately. The wall-
            # clock gate matters on its own, separate from the cycle gate:
            # a role dispatch is not cheap, and entering one with barely
            # any of `max_wait_seconds` left would blow well past the
            # caller's timeout for a purely non-blocking cleanup that
            # gates nothing. The floor is `_backlog_cycle_floor()` -- one
            # push-and-verify round, what this branch spends before it can
            # return, with both halves read from what THIS run already
            # measured rather than re-guessed -- never merely one poll
            # interval, which covers only its cheapest step, and never a
            # second round on top, which would price the branch out of the
            # very path that reaches it. `max()` keeps it coherent for a
            # caller polling more slowly than that floor.
            #
            # The repair the cleanup push may force is reserved in CYCLES
            # instead, where reserving costs nothing: `cycle + 1 <
            # max_cycles`, not `cycle < max_cycles`. This push can break a
            # head every gating signal had already passed, and spending the
            # LAST cycle on it leaves the `actionable` classification of
            # that broken head with no cycle to repair it -- `fix budget
            # exhausted`, `passed=False`, caused entirely by optional
            # cleanup the plan calls non-blocking.
            #
            # `remaining` is computed against `stalled`, the SAME stall
            # clock the timeout check at the top of this loop uses -- never
            # `elapsed`, cumulative time since this call started. A PR
            # needing several ordinary fix cycles to converge legitimately
            # spends real wall-clock on each one, but `last_progress`
            # resets on every one of them (`_progress_signature()` change,
            # or a landed push); `elapsed` does not know that and keeps
            # growing regardless, so a PR that took three genuine, fully
            # progressing cycles to reach `terminal` could see `elapsed`
            # already near `max_wait_seconds` while `stalled` -- the
            # budget the loop is ACTUALLY bounded by -- is still near
            # zero. Gating entry on `elapsed` would starve exactly the
            # well-converging PRs this stall clock exists to stop
            # penalizing, for a purely optional cleanup cycle.
            remaining = wait_budget - stalled
            floor = max(
                _backlog_cycle_floor(pushed_head_settle_elapsed, dispatch_and_push_elapsed),
                poll_interval_seconds,
            )
            if deferred_notes and cycle + 1 < max_cycles and remaining > floor:
                cycle += 1
                prompt = (
                    # Leading sentence kept byte-exact -- `ship_plan.py`'s
                    # `_BACKLOG_ONLY_PROMPT_PREFIX` string-matches this
                    # exact prefix (`prompt.startswith(...)`) to tell a
                    # backlog-only cycle apart from an actionable one; the
                    # front notice below has to come AFTER it, never before.
                    "Every gating signal on this PR (CI, compliance, "
                    "bugbot) has already passed. "
                    + (
                        _FIXED_BULLETS_FRONT_NOTICE + "\n\n"
                        "The following non-blocking items are also still open "
                        "from an earlier cycle -- close what fits at the same "
                        "low risk:\n\n"
                        + "\n".join(f"- {n}" for n in deferred_notes)
                    )
                )
                console.report(pr_title, f"gh-review cycle {cycle}: dispatching backlog cleanup fix")
                dispatch_started_at = time.monotonic()
                try:
                    result, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, push_err = _dispatch_fix_and_push(
                        workdir=workdir, pr_title=pr_title, cycle=cycle, prompt=prompt + _FIXED_BULLETS_INSTRUCTION,
                        resolved=models, rundir=rundir, budget=budget, run_role_fn=run_role_fn,
                        limits=limits,
                        stage_name=stage_name, plan_name=plan_name, log_workdir=log_workdir,
                        fix_commit=fix_commit, scope=fix_scope,
                    )
                except FixOutOfScope as exc:
                    # Dropped, for the same reason a failed push below is
                    # not fatal: every gating signal is already green.
                    dispatches.append(exc.result)
                    return GhReviewResult(
                        passed=True, reason=f"{reason} (backlog cleanup dropped: {exc})",
                        ci_green=True, bots_approved=approved, fix_commits=fix_commits,
                        watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start,
                        dispatches=dispatches, deferred_notes=deferred_notes,
                    )
                dispatch_and_push_elapsed = time.monotonic() - dispatch_started_at
                dispatches.append(result)
                # Every gate was green: a CI failure after this is a new one.
                declined_ci = None
                if deferred_bullets is not None:
                    deferred_notes = deferred_bullets
                if push_err is not None:
                    # Non-fatal HERE ONLY -- the poll that authorized this
                    # cycle already proved CI/compliance/bugbot green, so a
                    # push failure on the OPTIONAL backlog cleanup is not
                    # the same event as a push failure on a real content
                    # fix (which still fails the run, below and in the
                    # actionable branch). The backlog item(s) simply ride
                    # out unresolved, exactly like an unattempted backlog
                    # already does elsewhere in this branch.
                    return GhReviewResult(
                        passed=True,
                        reason=f"{reason} (backlog cleanup push failed: {push_err})",
                        ci_green=True, bots_approved=approved, fix_commits=fix_commits,
                        watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start,
                        dispatches=dispatches, deferred_notes=deferred_notes,
                    )
                if landed_new_commit:
                    fix_commits.append(post_sha)
                if post_sha and post_sha != last_pushed_sha:
                    # Re-pinned whenever origin's head actually MOVED, not
                    # only when this cycle's OWN dispatch is why -- see
                    # `_dispatch_fix_and_push()`'s own docstring: a
                    # `landed_new_commit=False` push can still carry an
                    # earlier, still-unpushed commit to origin, and
                    # `last_pushed_sha` must track wherever origin's head
                    # actually is. Guarded on `!= last_pushed_sha` (not
                    # `post_sha` alone) so a GENUINE no-op -- this exact sha
                    # already pinned, HEAD provably unmoved across the
                    # whole call -- does not needlessly invalidate a
                    # certification that is still perfectly sound.
                    last_pushed_sha = post_sha
                    matching_polls = 0
                    head_first_seen_at = 0.0
                    pushed_head_settle_started_at = 0.0
                    last_progress = time.monotonic()  # a push just landed -- do not charge it as a stall
                    # This push supersedes the head `reached_terminal` was
                    # certified for -- the certification does not carry
                    # over to code nobody has examined yet.
                    reached_terminal = False
                # Loop -- the push above produced a new head SHA, re-poll
                # from the top exactly as an ordinary actionable cycle
                # does, and do not accept a verdict predating it.
                continue

            return GhReviewResult(
                passed=True, reason=reason,
                ci_green=True, bots_approved=approved, fix_commits=fix_commits,
                watcher_calls=watcher_calls, elapsed_sec=elapsed, dispatches=dispatches,
                deferred_notes=deferred_notes,
            )

        if status == "continue":
            time.sleep(poll_interval_seconds)
            continue

        # status == "actionable"
        # CI first, and BEFORE the fix budget is consulted: a check that
        # crashed on GitHub's own infrastructure is re-dispatched rather
        # than handed to a dev agent, and costs no cycle.
        ci_response = None
        if snap["ci"]["state"] == "failing":
            ci_response = plan_ci_response(
                workdir, _failing_details(snap["ci"]),
                base=base, rerun_counts=gh_rerun_counts, rerun_at=gh_rerun_at,
                max_reruns=limits["gh_rerun_attempts"],
                rerun_interval_s=limits["gh_rerun_interval_s"],
                log_dir=rundir, plan_name=plan_name, stage_name=stage_name,
            )
            if ci_response.rerun:
                console.report(
                    pr_title,
                    "gh-review: re-dispatching CI job(s) that crashed rather than failed -- "
                    + ", ".join(ci_response.rerun),
                )
                # Recorded as well as reported: the console line scrolls
                # past in a multi-hour unattended run, and once the rerun
                # passes nothing else distinguishes it from a check that
                # was green the first time.
                for name in ci_response.rerun:
                    cycles_log.record_ci_event(
                        workdir=workdir, log_workdir=log_workdir, plan_name=plan_name,
                        stage_name=stage_name, event="rerun", check=name,
                        attempts=gh_rerun_counts.get(name, 0),
                    )
            if ci_response.unread:
                console.report(
                    pr_title,
                    "gh-review: GitHub did not serve the failed log of "
                    + ", ".join(ci_response.unread) + " -- retrying, not dispatching a fix",
                )
            if ci_response.shared:
                # Before any fix of this unit's own: a base fixed once,
                # then a resume, clears every unit that met it (§3.313).
                return GhReviewResult(
                    passed=False, reason=_shared_failure_reason(ci_response.shared),
                    fix_commits=fix_commits, watcher_calls=watcher_calls,
                    elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                    deferred_notes=deferred_notes,
                )
            repeated = [n for n in ci_response.fixing if declined_ci and n in declined_ci[0]]
            if repeated:
                return GhReviewResult(
                    passed=False, reason=_declined_fix_reason(repeated, declined_ci[1]),
                    fix_commits=fix_commits, watcher_calls=watcher_calls,
                    elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                    deferred_notes=deferred_notes,
                )
            other_work = (
                snap["compliance"]["state"] == "fail" or snap["bugbot"]["state"] == "found"
            )
            if ci_response.fix_prompt is None and not other_work:
                if ci_response.unresolved:
                    # Rerunning stopped helping. There is nothing for an
                    # agent to do -- the job is still not failing on this
                    # PR's code -- so this never becomes a fix cycle and
                    # never rides out a silently expiring stall budget.
                    # What it becomes instead is the operator's choice.
                    names = ", ".join(ci_response.unresolved)
                    attempts = limits["gh_rerun_attempts"]
                    if gh_unresolved == "skip":
                        blocking = required_among(snap["ci"], ci_response.unresolved)
                        if blocking:
                            # A required name aimed at `skip` on the FIRST
                            # observation, not after `final_phase_rounds`
                            # refusals misread as a merge race: GitHub will
                            # not merge past a red required check, whatever
                            # `skipped_checks` says, so nothing is appended
                            # to it here.
                            return GhReviewResult(
                                passed=False,
                                reason=(
                                    # The names trail a count-neutral phrase
                                    # rather than leading a verb: `blocking`
                                    # can carry more than one, and "a, b is
                                    # required" is what naming them first
                                    # forces.
                                    f"required and still red: {', '.join(dict.fromkeys(blocking))} -- no "
                                    "merge is possible while a required check is red, and "
                                    "`gh_unresolved: skip` cannot force one green."
                                ),
                                fix_commits=fix_commits, watcher_calls=watcher_calls,
                                elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                                deferred_notes=deferred_notes,
                            )
                        for name in ci_response.unresolved:
                            if name not in skipped_checks:
                                skipped_checks.append(name)
                                # `apply_skips()` rewrites the snapshot's CI
                                # state from failing to passing on the next
                                # poll, so this row is the ONLY place the
                                # decision survives.
                                cycles_log.record_ci_event(
                                    workdir=workdir, log_workdir=log_workdir,
                                    plan_name=plan_name, stage_name=stage_name,
                                    event="skipped", check=name,
                                    attempts=gh_rerun_counts.get(name, 0),
                                )
                        console.report(
                            pr_title,
                            f"gh-review: proceeding without {names} -- unresolved after "
                            f"{attempts} re-dispatches (gh_unresolved: skip)",
                        )
                        # No `last_progress` reset: `apply_skips()` takes
                        # these out of the CI state on the NEXT poll, so the
                        # loop reaches a terminal verdict instead of
                        # forgiving the same check forever.
                        time.sleep(poll_interval_seconds)
                        continue
                    return GhReviewResult(
                        passed=False,
                        reason=(
                            f"CI on {names} stayed unjudged after {attempts} re-dispatches or "
                            "unanswered log reads -- the job kept crashing, or GitHub kept failing "
                            "to answer, and no code defect was reported. "
                            "Re-run once GitHub is healthy, or set `gh_unresolved: skip` "
                            "to proceed without these checks -- unless one of them is "
                            "required by the merge, which `skip` blocks the unit on "
                            "instead of proceeding past."
                        ),
                        fix_commits=fix_commits, watcher_calls=watcher_calls,
                        elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                        deferred_notes=deferred_notes,
                    )
                # A rerun IS progress, so the stall budget restarts rather
                # than counting the wait for the re-dispatched job.
                last_progress = time.monotonic()
                time.sleep(poll_interval_seconds)
                continue

        sync_failure = _sync_with_origin_main(workdir, base=base)
        failure = Failure.BLOCKED
        if sync_failure == _sync_conflict_reason(base) and sync_conflict is SyncConflict.RESOLVE:
            sync_failure, failure, sync_dispatches = _resolve_sync_conflict(
                workdir=workdir, repo_workdir=repo_workdir, pr_title=pr_title, resolved=resolved,
                rundir=rundir, budget=budget, base=base, run_role_fn=run_role_fn,
                resolve_models_fn=resolve_models_fn, plan_name=plan_name, stage_name=stage_name,
            )
            dispatches.extend(sync_dispatches)
        if sync_failure is not None:
            return GhReviewResult(
                passed=False, reason=sync_failure, fix_commits=fix_commits,
                watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                deferred_notes=deferred_notes, failure=failure,
            )

        if cycle >= max_cycles:
            approved = sum(1 for s in (snap["compliance"]["state"], snap["bugbot"]["state"]) if s in ("pass", "clean"))
            unfixable = sum(1 for s in (snap["compliance"]["state"], snap["bugbot"]["state"]) if s in ("fail", "found"))
            return GhReviewResult(
                passed=False, reason=f"fix budget exhausted ({max_cycles} cycles)",
                ci_green=snap["ci"]["state"] == "passing", bots_approved=approved, bots_unfixable=unfixable,
                fix_commits=fix_commits, watcher_calls=watcher_calls, elapsed_sec=elapsed, dispatches=dispatches,
                deferred_notes=deferred_notes,
            )

        cycle += 1
        prompts = [_FIXED_BULLETS_FRONT_NOTICE]
        if deferred_notes:
            prompts.append(
                "The following non-blocking items are also still open from "
                "an earlier cycle -- close what fits at the same low "
                "risk:\n\n" + "\n".join(f"- {n}" for n in deferred_notes)
            )
        if ci_response is not None and ci_response.fix_prompt is not None:
            prompts.append(ci_response.fix_prompt)
        if snap["compliance"]["state"] == "fail":
            prompts.append(_compliance_fix_prompt(snap["compliance"]["body"], base=base))
        if snap["bugbot"]["state"] == "found":
            prompts.append(_bugbot_fix_prompt(snap["bugbot"]["body"], base=base))

        console.report(
            pr_title,
            f"gh-review cycle {cycle}: dispatching fix "
            f"(ci={snap['ci']['state']} compliance={snap['compliance']['state']} bugbot={snap['bugbot']['state']})",
        )
        dispatch_started_at = time.monotonic()
        try:
            result, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, push_err = _dispatch_fix_and_push(
                workdir=workdir, pr_title=pr_title, cycle=cycle,
                prompt="\n\n---\n\n".join(prompts) + _FIXED_BULLETS_INSTRUCTION,
                resolved=models, rundir=rundir, budget=budget, run_role_fn=run_role_fn,
                limits=limits,
                stage_name=stage_name, plan_name=plan_name, log_workdir=log_workdir,
                fix_commit=fix_commit, scope=fix_scope,
            )
        except FixOutOfScope as exc:
            dispatches.append(exc.result)
            return GhReviewResult(
                passed=False, reason=str(exc),
                fix_commits=fix_commits, watcher_calls=watcher_calls,
                elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                deferred_notes=deferred_notes,
            )
        dispatch_and_push_elapsed = time.monotonic() - dispatch_started_at
        dispatches.append(result)
        if deferred_bullets is not None:
            deferred_notes = deferred_bullets
        if push_err is not None:
            return GhReviewResult(
                passed=False, reason=f"dev agent error: git push failed: {push_err}",
                fix_commits=fix_commits, watcher_calls=watcher_calls,
                elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                deferred_notes=deferred_notes,
            )
        if landed_new_commit:
            fix_commits.append(post_sha)
        # No `DEFERRED:` line is no judgement -- a dispatch that timed out or
        # wrote nothing -- and is asked again.
        declined_ci = None
        if ci_response is not None and ci_response.fixing and not landed_new_commit and deferred_bullets:
            declined_ci = (ci_response.fixing, deferred_bullets)
        if post_sha and post_sha != last_pushed_sha:
            # Re-pinned whenever origin's head actually MOVED, not only
            # when this cycle's OWN dispatch is why -- see
            # `_dispatch_fix_and_push()`'s own docstring: this cycle synced
            # `base` in first (`_sync_with_origin_main()`), which can leave
            # a genuinely new, still-unpushed merge commit at HEAD before
            # the dispatch even ran; a dispatch that then adds nothing of
            # its own still pushes that merge commit to origin, and
            # `last_pushed_sha` must track wherever origin's head actually
            # is. Guarded on `!= last_pushed_sha` (not `post_sha` alone) so
            # a GENUINE no-op -- this exact sha already pinned, HEAD
            # provably unmoved across the whole call -- does not needlessly
            # invalidate a certification that is still perfectly sound.
            last_pushed_sha = post_sha
            matching_polls = 0
            head_first_seen_at = 0.0
            pushed_head_settle_started_at = 0.0
            last_progress = time.monotonic()  # a push just landed -- do not charge it as a stall
            # Same invalidation as the backlog-only push site above --
            # `reached_terminal` is already False here in every reachable
            # case (only a `terminal` classification sets it, and this
            # branch only runs for `actionable`), but cleared explicitly
            # so the invariant ("any landed push supersedes the latch")
            # holds by construction rather than by relying on this
            # branch's own status check never changing.
            reached_terminal = False

        # Both replies are "fixed in <sha>" claims, so both are gated on
        # `landed_new_commit`, never on `post_sha` alone -- a push that
        # only carried an EARLIER, unrelated merge commit forward (this
        # cycle's own dispatch changed nothing) is not this cycle's fix,
        # and posting "fixed in <sha>" for it would tell the bot a fix
        # landed when none did, permanently, in a comment nothing later
        # retracts.
        if landed_new_commit and snap["compliance"]["state"] == "fail" and snap["compliance"]["comment_id"] is not None:
            _post_reply(
                workdir, owner_repo=owner_repo, pr_num=pr_num, label="Compliance Review",
                anchor=f"issuecomment-{snap['compliance']['comment_id']}", short_sha=post_sha,
                bullets=fixed_bullets,
            )
        if landed_new_commit and snap["bugbot"]["state"] == "found" and snap["bugbot"]["review_id"] is not None:
            _post_reply(
                workdir, owner_repo=owner_repo, pr_num=pr_num, label="Claude BugBot Analysis",
                anchor=f"pullrequestreview-{snap['bugbot']['review_id']}", short_sha=post_sha,
                bullets=fixed_bullets,
            )
        # Loop -- the push above produced a new head SHA, re-poll from scratch.
