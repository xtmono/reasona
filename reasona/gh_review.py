"""Ports `/gh-review`'s auto-fix loop (`~/repository/target-dev-plugins/
plugins/dev/skills/gh-review/SKILL.md` §3): poll `gh_review_watch`'s three
signals (CI, project-e PR Compliance Review, Claude BugBot Analysis) on the PR's
current head SHA, dispatch dev against whatever is actionable, push once,
re-poll -- bounded by both a wall-clock budget and a cycle-count budget.

**Not every target repo has all three signals wired up.** CI's own
`gh_review_watch.parse_ci()` already treats "no CI configured" as passing;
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
(`failing`/`pending` IS real; no rollup ever produces those) or simply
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

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from reasona import _shell, config_file, console, cycles_log, gh_review_watch as watch
from reasona.cycle_gate import FixBudget
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult, run_role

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

# Degenerate fallback for a caller that does not sleep between polls at all
# (`poll_interval_seconds <= 0` -- tests, which poll a fake watcher back to
# back). There is no cadence there and no real time to wait on without
# spinning, so the settle window collapses to this many consecutive
# matching polls.
POST_PUSH_SETTLE_POLLS = 2


def _settle_window_exhausted(
    *, matching_polls: int, settle_elapsed_seconds: float, poll_interval_seconds: int
) -> bool:
    """True once the post-push settle window has really elapsed.

    The bound is WALL-CLOCK: `POST_PUSH_SETTLE_SECONDS` measured from the
    first poll that observed the pushed head -- the earliest moment GitHub
    is known to have published it. A poll COUNT cannot express that bound.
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
    both call sites. Guessing either again when a real, possibly worse
    number for the SAME repo, SAME PR, SAME fixing model is sitting right
    there reopens the exact underestimate the guess exists to approximate,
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
    might force reads as prudent and is in fact self-defeating: the
    ordinary path into this branch is an actionable cycle first, which
    itself costs a full round, so a `terminal` poll on the default
    `max_wait_seconds` (900) arrives with roughly 600s left. A two-round
    floor sits exactly at that figure and skips the branch essentially
    every time -- the plan's fifth item ("a `terminal` poll with backlog
    and budget remaining dispatches one more cycle") would be unreachable
    in the only path that reaches it at all, and a guard that deletes the
    behaviour it guards is worse than the contingency it was hedging. That
    contingency is reserved where it costs nothing to reserve:
    `cycle + 1 < max_cycles` at the entry check keeps one CYCLE for the
    repair.

    One round is also one third of the default budget, which is the most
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


def owner_repo_from_pr_url(pr_url: str) -> tuple[str, str] | None:
    m = re.search(r"github\.com/([^/]+)/([^/]+)/pull/\d+", pr_url)
    if not m:
        return None
    return m.group(1), m.group(2)


def _current_branch(workdir: Path) -> str | None:
    code, out, _ = _shell.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    return out.strip() if code == 0 else None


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

#: A failing check's log, capped. Context economy -- matches the original
#: skill's own note.
_CI_LOG_LINES = 300

#: How many failing checks one prompt carries. Same reason.
_CI_CHECKS_IN_PROMPT = 5


@dataclass(frozen=True)
class CiResponse:
    """What this cycle should do about CI, decided per failing check.

    Three outcomes, and they are not alternatives to each other: one cycle
    can legitimately rerun a crashed job AND dispatch a fix for a genuinely
    failing one AND report a third that has crashed too often.
    """

    #: Checks whose job was re-dispatched. These cost no fix cycle.
    rerun: list[str]
    #: The dev-agent assignment for the checks that really failed, or
    #: `None` when none did -- which is what keeps a pure infra storm from
    #: reaching an agent at all.
    fix_prompt: str | None
    #: Checks that kept crashing past `MAX_GH_RERUNS`. Surfaced to a human
    #: rather than to an agent.
    unresolved: list[str]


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


def _resolve_run_id(workdir: Path, branch: str, name: str) -> str | None:
    code, out, _ = _shell.run(
        ["gh", "run", "list", "--branch", branch, "--json", "databaseId,name",
         "--jq", f'.[] | select(.name == "{name}") | .databaseId'],
        workdir, timeout=30, retries=2,
    )
    return out.strip().splitlines()[0] if code == 0 and out.strip() else None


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
    """
    counts = rerun_counts if rerun_counts is not None else {}
    last_rerun = rerun_at if rerun_at is not None else {}
    now = now_fn()
    branch = _current_branch(workdir) or "HEAD"
    rerun: list[str] = []
    unresolved: list[str] = []
    excerpts: list[str] = []

    for detail in failing_details[:_CI_CHECKS_IN_PROMPT]:
        name = detail.get("name") or "<unnamed>"
        conclusion = detail.get("conclusion") or ""

        run_id = _resolve_run_id(workdir, branch, name)

        if run_id is None:
            # Nothing to rerun and no log to classify. The unknown case is
            # CODE, so it surfaces in one cycle instead of never.
            excerpts.append(f"- {name}: could not resolve a run id via `gh run list`")
            continue

        _, log_out, _ = _shell.run(
            ["gh", "run", "view", run_id, "--log-failed"], workdir, timeout=60, retries=2,
        )
        if watch.classify_ci_failure(conclusion, log_out) is watch.CiFailure.CODE:
            head = "\n".join(log_out.splitlines()[:_CI_LOG_LINES])
            excerpts.append(f"### {name}\n```\n{head}\n```")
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
    return CiResponse(rerun=rerun, fix_prompt=prompt, unresolved=unresolved)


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


def _post_reply(
    workdir: Path, *, owner_repo: tuple[str, str], pr_num: int, label: str,
    anchor: str, short_sha: str, bullets: list[str] | None = None,
) -> None:
    owner, repo = owner_repo
    body = f"Re: [{label}](https://github.com/{owner}/{repo}/pull/{pr_num}#{anchor}) -- fixed in {short_sha}"
    if bullets:
        body += ":\n\n" + "\n".join(f"- {b}" for b in bullets)
    # Best-effort -- a failed reply does not undo the fix that was already
    # pushed, and is not worth blocking the unit over.
    _shell.run(
        ["gh", "api", "-X", "POST", f"repos/{owner}/{repo}/issues/{pr_num}/comments", "-f", f"body={body}"],
        workdir, timeout=30,
    )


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
       NOT held here -- no rollup ever produces either from the
       no-workflow-yet shape, so they are unambiguous evidence CI already
       ran for this head. Merely matching the SHA is what made this
       reachable, so matching the SHA is not on its own enough to accept a
       `passing` snapshot.

    `settle_elapsed_seconds` -- real `time.monotonic()` seconds since the
    caller's first poll that saw `last_pushed_sha` at HEAD -- is what keeps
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


def _dispatch_fix_and_push(
    *, workdir: Path, pr_title: str, cycle: int, prompt: str,
    resolved: dict[str, ResolvedModel], rundir: Path, budget: FixBudget, run_role_fn,
    limits: dict | None = None,
    stage_name: str | None = None, plan_name: str | None = None, log_workdir: Path | None = None,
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
            role=result.role, model=resolved["dev"].model, adapter=resolved["dev"].adapter,
            result=result.review_result, error_detail=result.error_detail,
            session_id=result.session_id or None,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            timed_out=result.timed_out,
        )
    has_account = not result.error_detail and result.raw_output_path.is_file()
    text = result.raw_output_path.read_text(encoding="utf-8") if has_account else ""
    fixed_bullets = _parse_fixed_bullets(text)
    deferred_bullets = _parse_deferred_bullets(text) if has_account else None

    code, _, err = _shell.run(["git", "push", "origin", "HEAD"], workdir, timeout=180, retries=2)
    if code != 0:
        return result, fixed_bullets, deferred_bullets, "", False, err.strip()[:200]

    _, sha_out, _ = _shell.run(["git", "rev-parse", "--short", "HEAD"], workdir, timeout=30)
    post_sha = sha_out.strip()
    landed_new_commit = bool(post_sha) and post_sha != pre_fix_head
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
    --base origin/develop --ship` must sync THIS loop against develop too,
    not silently check main regardless of what the rest of the run does.

    A merge conflict here means a DIFFERENT PR's changes overlap this
    one's -- the plan DAG is supposed to prevent that, so resolving it (the
    way `final_phase.run_sync_cycle()` dispatches dev against a genuine
    same-PR conflict) is out of scope for this loop. Returns a reason
    string for the caller to fail on immediately, the same "dev agent
    error" shape the `git push` failure a few lines below already uses.
    Returns `None` on a clean sync -- nothing to merge, or a merge that
    concluded without conflict.
    """
    remote = base.split("/", 1)[0] if "/" in base else "origin"
    code, _, err = _shell.run(["git", "fetch", remote, "--quiet"], workdir, timeout=60, retries=2)
    if code != 0:
        return f"dev agent error: git fetch {remote} failed: {err.strip()[:200]}"

    code, out, err = _shell.run(["git", "rev-list", "--count", f"HEAD..{base}"], workdir, timeout=30)
    if code != 0:
        return f"dev agent error: git rev-list failed: {(err or out).strip()[:200]}"
    if out.strip() in ("", "0"):
        return None

    code, out, err = _shell.run(["git", "merge", "--no-edit", base], workdir, timeout=180)
    if code == 0:
        return None
    _shell.run(["git", "merge", "--abort"], workdir, timeout=30)
    return f"dev agent error: sync conflict with {base}"


def _progress_signature(snap: dict) -> tuple:
    """A cheap fingerprint of what one watcher poll actually observed --
    each signal's state plus whatever identifies THIS instance of it (CI's
    head SHA, the compliance comment id, the bugbot review id). Two polls
    with the same signature learned nothing new; a changed signature is a
    genuinely new head SHA landing, a check finishing, or a bot artefact
    appearing -- see `run_gh_review()`'s own docstring for why that
    distinction, not raw elapsed time, drives `max_wait_seconds`."""
    return (
        snap["ci"]["state"], snap["ci"].get("head_sha"),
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
) -> GhReviewResult:
    workdir = Path(workdir)
    # `repo_workdir`, when given, is the top-level target repo -- same
    # `workdir`-is-this-unit's-own-worktree / `repo_workdir`-is-the-
    # source-of-truth split `pr_cycle.run_pr_cycle()`/`final_phase.
    # run_sync_cycle()` already make for `dev-limits:` resolution.
    # `.reasona/reasona.yaml` inside `workdir` is only a synced COPY
    # (`worktree._sync_reasona_config()`, made once at worktree creation),
    # not the source of truth -- reading it instead of `repo_workdir`
    # would mean a `reasona.yaml` edit made mid-run never reaches this
    # function's own poll loop below. Omitted (every pre-existing caller/
    # test), falls back to `workdir` -- unchanged prior behavior.
    log_workdir = Path(repo_workdir) if repo_workdir is not None else workdir
    rundir = Path(rundir)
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
        owner_repo[0], owner_repo[1],
        base.split("/", 1)[1] if "/" in base else base,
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
    # `time.monotonic()` at the FIRST of those polls -- the earliest moment
    # GitHub is known to have published the push, and what
    # `POST_PUSH_SETTLE_SECONDS` of real wall-clock is measured from. 0.0
    # means "the pushed head has not been observed yet". Both this and
    # `matching_polls` reset alongside `last_pushed_sha` every time a NEW
    # push actually lands, so a later cycle's push does not inherit an
    # earlier push's settle progress.
    head_first_seen_at = 0.0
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
        # this in `reasona.yaml` and have the very next poll see it. The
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
            return GhReviewResult(
                passed=False, reason=f"timeout: no progress for {wait_budget}s (pending state)",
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
            time.sleep(poll_interval_seconds)
            continue

        snap = apply_skips(snap, skipped_checks)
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

        head_sha = snap.get("head_sha")
        if last_pushed_sha and head_sha and head_sha.startswith(last_pushed_sha):
            matching_polls += 1
            if not head_first_seen_at:
                head_first_seen_at = time.monotonic()

        # Guarded so a run that never observes its pushed head reads the
        # clock exactly as often as it did before the settle window
        # existed.
        settle_elapsed = time.monotonic() - head_first_seen_at if head_first_seen_at else 0.0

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
                _backlog_cycle_floor(settle_elapsed, dispatch_and_push_elapsed), poll_interval_seconds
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
                result, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, push_err = _dispatch_fix_and_push(
                    workdir=workdir, pr_title=pr_title, cycle=cycle, prompt=prompt + _FIXED_BULLETS_INSTRUCTION,
                    resolved=models, rundir=rundir, budget=budget, run_role_fn=run_role_fn,
                    limits=limits,
                    stage_name=stage_name, plan_name=plan_name, log_workdir=log_workdir,
                )
                dispatch_and_push_elapsed = time.monotonic() - dispatch_started_at
                dispatches.append(result)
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
                            f"CI infrastructure keeps crashing on {names} after "
                            f"{attempts} re-dispatches -- no code defect was reported. "
                            "Re-run once GitHub is healthy, or set `gh_unresolved: skip` "
                            "to proceed without these checks."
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
        if sync_failure is not None:
            return GhReviewResult(
                passed=False, reason=sync_failure, fix_commits=fix_commits,
                watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                deferred_notes=deferred_notes,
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
        result, fixed_bullets, deferred_bullets, post_sha, landed_new_commit, push_err = _dispatch_fix_and_push(
            workdir=workdir, pr_title=pr_title, cycle=cycle,
            prompt="\n\n---\n\n".join(prompts) + _FIXED_BULLETS_INSTRUCTION,
            resolved=models, rundir=rundir, budget=budget, run_role_fn=run_role_fn,
            limits=limits,
            stage_name=stage_name, plan_name=plan_name, log_workdir=log_workdir,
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
