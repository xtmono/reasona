"""Ports `/gh-review`'s auto-fix loop (`~/repository/target-dev-plugins/
plugins/dev/skills/gh-review/SKILL.md` §3): poll `gh_review_watch`'s three
signals (CI, project-e PR Compliance Review, Claude BugBot Analysis) on the PR's
current head SHA, dispatch dev against whatever is actionable, push once,
re-poll -- bounded by both a wall-clock budget and a cycle-count budget.

**Not every target repo has all three signals wired up.** CI's own
`gh_review_watch.parse_ci()` already treats "no CI configured" as passing;
`watch.detect_configured_gates()` (a reasona-only extension, read once
per call from `workdir`'s `.github/workflows/`) does the same for
compliance/bugbot -- a gate with no workflow that could ever post an
artefact is not waited on, so a repo missing either or both integrations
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

from reasona import _shell, gh_review_watch as watch
from reasona.cycle_gate import FixBudget
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult, run_role

POLL_INTERVAL_SECONDS = 30
#: A STALL budget (see `run_gh_review()`'s docstring), so this only needs to
#: cover a genuine external wait -- CI provisioning, a slow workflow queue --
#: never a PR's own total fix-cycle count, which `FixBudget.gh_review_cap()`
#: already bounds separately.
DEFAULT_MAX_WAIT_SECONDS = 1200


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


def owner_repo_from_pr_url(pr_url: str) -> tuple[str, str] | None:
    m = re.search(r"github\.com/([^/]+)/([^/]+)/pull/\d+", pr_url)
    if not m:
        return None
    return m.group(1), m.group(2)


def _current_branch(workdir: Path) -> str | None:
    code, out, _ = _shell.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    return out.strip() if code == 0 else None


def _ci_fix_prompt(workdir: Path, failing_checks: list[str]) -> str:
    branch = _current_branch(workdir) or "HEAD"
    excerpts = []
    for name in failing_checks[:5]:  # cap -- context economy, matches the original skill's own note
        code, out, err = _shell.run(
            ["gh", "run", "list", "--branch", branch, "--json", "databaseId,name",
             "--jq", f'.[] | select(.name == "{name}") | .databaseId'],
            workdir, timeout=30,
        )
        run_id = out.strip().splitlines()[0] if code == 0 and out.strip() else None
        if run_id is None:
            excerpts.append(f"- {name}: could not resolve a run id via `gh run list`")
            continue
        _, log_out, _ = _shell.run(["gh", "run", "view", run_id, "--log-failed"], workdir, timeout=60)
        head = "\n".join(log_out.splitlines()[:300])
        excerpts.append(f"### {name}\n```\n{head}\n```")
    return "\n\n".join(
        [
            "CI is failing on the following checks. Apply the smallest "
            "targeted fix for each and reproduce locally where possible. "
            "Do not touch anything unrelated to these failures.",
            *excerpts,
        ]
    )


def _compliance_fix_prompt(body: str) -> str:
    return (
        "A GitHub Compliance Review bot found blocking issues on this PR. "
        "Apply minimal, repo-rule-compliant fixes for every blocking finding "
        "below; non-blocking items may be left as-is.\n\n" + body
    )


def _bugbot_fix_prompt(body: str) -> str:
    return (
        "A GitHub BugBot review found issues on this PR. Fix every finding "
        "below, touching only the added/modified lines it points at.\n\n" + body
    )


_FIXED_LINE_RE = re.compile(r"(?im)^\s*FIXED:\s*(.+)$")

# Appended once to the combined fix prompt (never per-signal -- one dispatch,
# one push, matches the module's own "one push per cycle" rule above) so the
# same fixing agent that already writes the commit message freely also
# writes what becomes the bot-reply bullets, instead of `_post_reply()`
# posting a bare "fixed in <sha>" line with no description of the fix.
_FIXED_BULLETS_INSTRUCTION = (
    "\n\n---\n\nAfter making the fix(es) above, end your output with one "
    "`FIXED: <what you changed and why, one line>` line per distinct fix -- "
    "these become the reply comment posted back to the bot(s) above."
)


def _parse_fixed_bullets(text: str) -> list[str]:
    """Extract `FIXED:` lines the fixing dispatch wrote per
    `_FIXED_BULLETS_INSTRUCTION`. Returns `[]` -- never raises -- when the
    output has none, `_post_reply()`'s cue to fall back to its bare
    "fixed in <sha>" line rather than posting an empty bullet list."""
    return [m.group(1).strip() for m in _FIXED_LINE_RE.finditer(text) if m.group(1).strip()]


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
    code, _, err = _shell.run(["git", "fetch", remote, "--quiet"], workdir, timeout=60)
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


def run_gh_review(
    *,
    workdir: str | Path,
    pr_url: str,
    pr_num: int,
    pr_title: str,
    resolved: dict[str, ResolvedModel],
    rundir: str | Path,
    budget: FixBudget,
    max_wait_seconds: int = DEFAULT_MAX_WAIT_SECONDS,
    poll_interval_seconds: int = POLL_INTERVAL_SECONDS,
    run_role_fn=run_role,
    configured_gates: dict | None = None,
    base: str = "origin/main",
) -> GhReviewResult:
    workdir = Path(workdir)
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
    configured = configured_gates if configured_gates is not None else watch.detect_configured_gates(workdir)

    max_cycles = budget.gh_review_cap()
    start = time.monotonic()
    last_progress = start
    last_signature = None
    watcher_calls = 0
    dispatches: list[RoleRunResult] = []
    fix_commits: list[str] = []
    cycle = 0

    while True:
        now = time.monotonic()
        elapsed = now - start
        stalled = now - last_progress
        if stalled >= max_wait_seconds:
            return GhReviewResult(
                passed=False, reason=f"timeout: no progress for {max_wait_seconds}s (pending state)",
                fix_commits=fix_commits, watcher_calls=watcher_calls, elapsed_sec=elapsed,
                dispatches=dispatches,
            )

        watcher_calls += 1
        try:
            snap = watch.take_snapshot(owner_repo[0], owner_repo[1], pr_num, workdir)
        except watch.FetchError as exc:
            msg = str(exc)
            if msg.startswith("pr not open"):
                return GhReviewResult(
                    passed=False, reason=msg, fix_commits=fix_commits,
                    watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start, dispatches=dispatches,
                )
            time.sleep(poll_interval_seconds)
            continue

        signature = _progress_signature(snap)
        if signature != last_signature:
            last_progress = time.monotonic()
            last_signature = signature

        status = watch.classify(snap, configured=configured)
        elapsed = time.monotonic() - start

        if status == "terminal":
            approved = sum(1 for s in (snap["compliance"]["state"], snap["bugbot"]["state"]) if s in ("pass", "clean"))
            skipped = [
                gate for gate, is_configured in (("compliance", configured["compliance"]), ("bugbot", configured["bugbot"]))
                if not is_configured and snap[gate]["state"] == "missing"
            ]
            reason = "ci green, compliance pass, bugbot clean"
            if skipped:
                reason += f" (skipped, not configured on this repo: {', '.join(skipped)})"
            return GhReviewResult(
                passed=True, reason=reason,
                ci_green=True, bots_approved=approved, fix_commits=fix_commits,
                watcher_calls=watcher_calls, elapsed_sec=elapsed, dispatches=dispatches,
            )

        if status == "continue":
            time.sleep(poll_interval_seconds)
            continue

        # status == "actionable"
        sync_failure = _sync_with_origin_main(workdir, base=base)
        if sync_failure is not None:
            return GhReviewResult(
                passed=False, reason=sync_failure, fix_commits=fix_commits,
                watcher_calls=watcher_calls, elapsed_sec=time.monotonic() - start, dispatches=dispatches,
            )

        if cycle >= max_cycles:
            approved = sum(1 for s in (snap["compliance"]["state"], snap["bugbot"]["state"]) if s in ("pass", "clean"))
            unfixable = sum(1 for s in (snap["compliance"]["state"], snap["bugbot"]["state"]) if s in ("fail", "found"))
            return GhReviewResult(
                passed=False, reason=f"fix budget exhausted ({max_cycles} cycles)",
                ci_green=snap["ci"]["state"] == "passing", bots_approved=approved, bots_unfixable=unfixable,
                fix_commits=fix_commits, watcher_calls=watcher_calls, elapsed_sec=elapsed, dispatches=dispatches,
            )

        cycle += 1
        prompts = []
        if snap["ci"]["state"] == "failing":
            prompts.append(_ci_fix_prompt(workdir, snap["ci"]["failing_checks"]))
        if snap["compliance"]["state"] == "fail":
            prompts.append(_compliance_fix_prompt(snap["compliance"]["body"]))
        if snap["bugbot"]["state"] == "found":
            prompts.append(_bugbot_fix_prompt(snap["bugbot"]["body"]))

        result = run_role_fn(
            workdir=workdir, role="backend", title=f"{pr_title} -- gh-review fix c{cycle}",
            prompt="\n\n---\n\n".join(prompts) + _FIXED_BULLETS_INSTRUCTION,
            model=resolved["dev"], rundir=rundir, cycle=cycle,
        )
        dispatches.append(result)
        fixed_bullets = (
            _parse_fixed_bullets(result.raw_output_path.read_text(encoding="utf-8"))
            if not result.error_detail and result.raw_output_path.is_file()
            else []
        )

        code, _, err = _shell.run(["git", "push", "origin", "HEAD"], workdir, timeout=180)
        if code != 0:
            return GhReviewResult(
                passed=False, reason=f"dev agent error: git push failed: {err.strip()[:200]}",
                fix_commits=fix_commits, watcher_calls=watcher_calls,
                elapsed_sec=time.monotonic() - start, dispatches=dispatches,
            )
        last_progress = time.monotonic()  # a fix just landed -- do not charge the dispatch+push itself as a stall
        _, sha_out, _ = _shell.run(["git", "rev-parse", "--short", "HEAD"], workdir, timeout=30)
        short_sha = sha_out.strip()
        if short_sha:
            fix_commits.append(short_sha)
            # Charged per FIX_COMMIT, to the `review` stage -- see the
            # module docstring. `can_spend` was already satisfied by
            # `gh_review_cap()` bounding `max_cycles` at entry, but the
            # review stage's OWN cap can still be full even when the pool
            # is not, so it is re-checked rather than assumed.
            if budget.can_spend("review"):
                budget.spend("review")

        if snap["compliance"]["state"] == "fail" and snap["compliance"]["comment_id"] is not None:
            _post_reply(
                workdir, owner_repo=owner_repo, pr_num=pr_num, label="Compliance Review",
                anchor=f"issuecomment-{snap['compliance']['comment_id']}", short_sha=short_sha,
                bullets=fixed_bullets,
            )
        if snap["bugbot"]["state"] == "found" and snap["bugbot"]["review_id"] is not None:
            _post_reply(
                workdir, owner_repo=owner_repo, pr_num=pr_num, label="Claude BugBot Analysis",
                anchor=f"pullrequestreview-{snap['bugbot']['review_id']}", short_sha=short_sha,
                bullets=fixed_bullets,
            )
        # Loop -- the push above produced a new head SHA, re-poll from scratch.
