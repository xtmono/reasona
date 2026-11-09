"""Post-merge CI verdicts for a finished `run-plan`.

A unit's PR checks and the base branch's checks are two runs of the same
workflow -- `pull_request` against the PR's head, `push` against the squash
commit the merge creates -- and only the second one grades the code as it
actually landed. A test that fails intermittently can pass the first and
fail the second. Nothing else in this pipeline reads the second, so that
failure stays unobserved until someone goes looking at the base branch;
the incident this module exists for ran four merges over two and a half
hours onto a base branch that was red three of those four times, with a
human watching every PR's own checks the whole while.

This REPORTS, it never gates. Every merge has already happened by the time
anything here runs, so there is nothing left to block -- the same standing
`plan_report.py` has, and for the same reason. What a reader needs at the
end of an unattended run is one line per merged unit saying whether the
base branch stayed green.

Only the LAST merge is waited for. Every earlier unit's `push` run started
while the units after it were still being developed and has long since
finished, so reading its verdict costs one `gh` call and no waiting. The
last unit has no successor to hide behind, which is the one place a wait
buys anything.

That wait is budgeted by `gh_review_max_wait_s` rather than a key of its
own: `gh_review.run_gh_review()` already spends that number waiting on
this same project's same GitHub CI, and a project whose CI got slow enough
to need one raised needs the other raised with it.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from reasona import _shell
from reasona.gh_review_watch import WORKFLOW_ACTIVE

#: `gh run list` conclusions that mean this commit has no green run.
#: `cancelled`/`startup_failure` are GitHub's own infrastructure giving up
#: rather than a verdict about the code -- kept here anyway because the
#: question this answers is "did the base branch stay green", and it did
#: not -- unless a later run on the base branch passed, which `_successor()`
#: reports as `SUPERSEDED`. `gh_review_watch.classify_ci_failure()` splits
#: those two apart for a different question (is this worth re-dispatching),
#: which is why that vocabulary is not reused here.
_FAILING = frozenset(
    {"failure", "timed_out", "cancelled", "startup_failure", "action_required"}
)

SUCCESS = "success"
FAILURE = "failure"
#: A run exists but has not finished. Terminal only once the wait expires.
PENDING = "pending"
#: Every failing run was cancelled -- `cancel-in-progress` dropping it when
#: the next push arrived -- and the base branch's next concluded run of the
#: same workflow was green. That later run tested a tree containing this
#: commit, so the base branch stayed green; this one run just never ended.
SUPERSEDED = "superseded"
#: No run is attached to the commit yet, `gh` could not answer, or the
#: repository runs no workflow on pushes to the base branch. Indistinguishable
#: from here, and reported as the absence it is rather than as a green.
UNKNOWN = "unknown"

_GH_TIMEOUT = 60
_POLL_SECONDS = 15

#: The event of a run GitHub starts on its own -- Dependabot updates, CodeQL
#: default setup -- and attaches to the base branch's newest commit, whatever
#: that commit merged. It grades no unit's code.
_DYNAMIC_EVENT = "dynamic"


@dataclass(frozen=True)
class MergeCiVerdict:
    stage_name: str
    merge_sha: str
    state: str
    #: Names of the runs that failed. Empty unless `state` is `FAILURE`.
    failed: tuple[str, ...] = ()
    url: str | None = None
    #: The green commit whose run superseded this one. Set only on `SUPERSEDED`.
    superseded_by: str | None = None
    #: The commit whose run, the first to conclude after this commit's
    #: cancelled one, was red. Set only on such a `FAILURE`, whose `url` is
    #: then that red run's: the cancelled run's own page shows a cancel,
    #: not the failure that decided the verdict.
    next_red: str | None = None

    @property
    def green(self) -> bool:
        return self.state == SUCCESS


#: `_shell._once()`'s own `FileNotFoundError` handling, verbatim: exit 127,
#: stderr `"{argv[0]}: not found on PATH"`. Distinguishing it from every
#: other non-zero `gh` failure is the whole point of `_rows()`'s second
#: return value -- this one fact cannot change between polls within the
#: same process (the run's inherited `PATH` is fixed for its lifetime), so
#: it is the one `UNKNOWN` cause the wait loop must never retry.
_GH_NOT_FOUND_CODE = 127


def _gh_missing(code: int, err: str) -> bool:
    return code == _GH_NOT_FOUND_CODE and "not found on PATH" in err


def _rows(workdir: Path, sha: str, *, run_fn, timeout: int) -> tuple[list[dict] | None, bool]:
    """This commit's workflow runs, or `None` when `gh` could not answer --
    paired with whether `gh` itself is missing from `PATH` (see
    `_gh_missing()`).

    `None` and `[]` are different answers -- "we do not know" versus "there
    are none" -- but both render as `UNKNOWN`, so the distinction only
    matters to the wait loop, which keeps polling through either UNLESS
    `gh` is missing outright.

    A `_DYNAMIC_EVENT` run is left out: it is not the commit's CI.
    """
    code, out, err = run_fn(
        [
            "gh", "run", "list", "--commit", sha, "--limit", "20",
            "--json", "name,status,conclusion,url,workflowName,createdAt,headBranch,event",
        ],
        workdir,
        timeout=timeout,
    )
    if _gh_missing(code, err):
        return None, True
    if code != 0 or not out.strip():
        return None, False
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        return None, False
    if not isinstance(parsed, list):
        return None, False
    return [row for row in parsed if row.get("event") != _DYNAMIC_EVENT], False


def _state(rows: list[dict] | None) -> tuple[str, tuple[str, ...], str | None]:
    if not rows:
        return UNKNOWN, (), None

    url = rows[0].get("url")
    failed = tuple(
        row.get("name") or "?"
        for row in rows
        if (row.get("conclusion") or "").lower() in _FAILING
    )
    if failed:
        return FAILURE, failed, url

    # A failure already seen wins over a sibling still running: the commit
    # is red whatever the stragglers conclude, and waiting for them would
    # only delay a verdict that cannot change.
    if any((row.get("status") or "").lower() != "completed" for row in rows):
        return PENDING, (), url

    return SUCCESS, (), url


_CANCELLED = "cancelled"
_BRANCH_RUNS_LIMIT = 50


def _successor(
    workdir: Path, rows: list[dict], *, run_fn, timeout: int,
) -> tuple[str, str | None, str | None] | None:
    """`(state, sha, url)` of the base branch's first concluded run of the
    same workflow after this commit's cancelled one: `SUPERSEDED` when it is
    green, `FAILURE` when it is red, and `(PENDING, None, None)` while that
    run is still going. `None` -- the commit stays `FAILURE` as it is --
    for anything else: a failure other than a cancellation, no successor,
    or a lookup `gh` could not answer.

    e.g. merge A's run is cancelled by merge B's push, B's by C's, and C's
    run passes: A and B both read `(SUPERSEDED, C, <C's run>)`. Later
    cancellations are skipped the same way, since they say nothing either.
    """
    failing = [row for row in rows if (row.get("conclusion") or "").lower() in _FAILING]
    if any((row.get("conclusion") or "").lower() != _CANCELLED for row in failing):
        return None

    cancelled = failing[0]
    workflow, branch = cancelled.get("workflowName"), cancelled.get("headBranch")
    created = cancelled.get("createdAt") or ""
    if not (workflow and branch and created):
        return None

    code, out, _ = run_fn(
        [
            "gh", "run", "list", "--workflow", workflow, "--branch", branch,
            "--event", "push", "--limit", str(_BRANCH_RUNS_LIMIT),
            "--json", "headSha,status,conclusion,createdAt,url",
        ],
        workdir,
        timeout=timeout,
    )
    if code != 0:
        return None
    try:
        runs = json.loads(out)
    except json.JSONDecodeError:
        return None

    # `gh` lists newest first; walk oldest first from just after this run.
    later = sorted(
        (run for run in runs if (run.get("createdAt") or "") > created),
        key=lambda run: run.get("createdAt") or "",
    )
    for run in later:
        if (run.get("status") or "").lower() != "completed":
            return PENDING, None, None
        conclusion = (run.get("conclusion") or "").lower()
        if conclusion == _CANCELLED:
            continue
        state = SUPERSEDED if conclusion == SUCCESS else FAILURE
        return state, run.get("headSha"), run.get("url")
    return None


def verdict(
    workdir: Path,
    stage_name: str,
    merge_sha: str,
    *,
    wait_s: float = 0.0,
    poll_s: float = _POLL_SECONDS,
    gh_timeout: int = _GH_TIMEOUT,
    run_fn=None,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> MergeCiVerdict:
    """One commit's post-merge verdict, waiting up to `wait_s` for one.

    `wait_s=0` reads once and reports whatever is there -- including
    `PENDING`, which is an honest answer for a run still going rather than
    something to be resolved.

    Ends immediately, without spending any of `wait_s`, the moment `gh`
    itself turns out to be missing from `PATH` (`_rows()`'s own
    `_gh_missing` flag) -- real incident (project-d, plan 01,
    2026-09-23): `gh` went missing mid-run, and this loop polled the full
    `wait_s` (1200s, `gh_review_max_wait_s`) before returning the exact
    same `UNKNOWN` it could have returned on the first attempt, holding
    this process (and the plan's own run lock) silent and unresponsive
    the whole time.
    """
    run_fn = run_fn or _shell.run
    deadline = monotonic_fn() + max(0.0, wait_s)
    while True:
        rows, gh_missing = _rows(workdir, merge_sha, run_fn=run_fn, timeout=gh_timeout)
        state, failed, url = _state(rows)
        superseded_by = next_red = None
        if state == FAILURE:
            successor = _successor(workdir, rows, run_fn=run_fn, timeout=gh_timeout)
            if successor and successor[0] == FAILURE:
                _, next_red, red_url = successor
                url = red_url or url
            elif successor:
                state, superseded_by, _ = successor
                failed = ()
        if state in (SUCCESS, FAILURE, SUPERSEDED) or gh_missing or monotonic_fn() >= deadline:
            return MergeCiVerdict(stage_name, merge_sha, state, failed, url, superseded_by, next_red)
        sleep_fn(min(poll_s, max(0.0, deadline - monotonic_fn())))


def _no_active_workflow(workdir: Path, *, run_fn, timeout: int) -> bool:
    """True only when `gh` answered and no workflow is active -- every one
    turned off, or none at all -- so no run will ever come to wait for.
    project-d (2026-10-06) turned its workflows off at the Actions
    quota, and a finished run then sat out the whole wait to report
    `no run found`. A `gh` that cannot answer says nothing either way."""
    code, out, _err = run_fn(
        ["gh", "workflow", "list", "--all", "--json", "name,state"], workdir, timeout=timeout,
    )
    if code != 0:
        return False
    try:
        workflows = json.loads(out)
    except json.JSONDecodeError:
        return False
    if not isinstance(workflows, list):
        return False
    return not any(
        isinstance(w, dict) and str(w.get("state", "")).upper() == WORKFLOW_ACTIVE for w in workflows
    )


def collect(workdir: Path, outcomes, *, wait_s: float, **kwargs) -> list[MergeCiVerdict]:
    """One verdict per merged unit, in the order the units merged.

    `wait_s` is spent on the LAST merge only -- see this module's own
    docstring for why the earlier ones need none -- and not even there
    when the repository has no active workflow (`_no_active_workflow()`).
    """
    merged = [
        outcome
        for outcome in outcomes
        if getattr(outcome, "tail", None) is not None
        and getattr(outcome.tail, "merge_sha", None)
    ]
    if merged and wait_s > 0 and _no_active_workflow(
        workdir, run_fn=kwargs.get("run_fn") or _shell.run,
        timeout=kwargs.get("gh_timeout", _GH_TIMEOUT),
    ):
        wait_s = 0.0
    return [
        verdict(
            workdir,
            outcome.tail.stage_name,
            outcome.tail.merge_sha,
            wait_s=wait_s if index == len(merged) - 1 else 0.0,
            **kwargs,
        )
        for index, outcome in enumerate(merged)
    ]


def render(verdicts: list[MergeCiVerdict]) -> str:
    """One compact block for the end of a run. Never raises."""
    if not verdicts:
        return "post-merge CI: no unit recorded a merge commit -- nothing to read"

    lines = [
        "post-merge CI (base branch, reporting only -- the merges already happened):"
    ]
    for item in verdicts:
        short = item.merge_sha[:8]
        if item.green:
            lines.append(f"  {item.stage_name}: green  {short}")
        elif item.state == FAILURE:
            names = ", ".join(item.failed) if item.failed else "unnamed run"
            if item.next_red:
                names += f"; cancelled, next run red {item.next_red[:8]}"
            tail = f"  {item.url}" if item.url else ""
            lines.append(f"  {item.stage_name}: FAILED ({names})  {short}{tail}")
        elif item.state == SUPERSEDED:
            by = (item.superseded_by or "?")[:8]
            lines.append(f"  {item.stage_name}: cancelled, superseded by green {by}  {short}")
        elif item.state == PENDING:
            tail = f"  {item.url}" if item.url else ""
            lines.append(f"  {item.stage_name}: still running  {short}{tail}")
        else:
            lines.append(f"  {item.stage_name}: no run found  {short}")
    return "\n".join(lines)


def build(workdir: str | Path, outcomes, *, wait_s: float, **kwargs) -> str:
    """`collect` + `render`. Never raises -- a teardown report that dies
    takes the run's exit code with it, and every fact here is advisory."""
    try:
        return render(collect(Path(workdir), outcomes, wait_s=wait_s, **kwargs))
    except Exception as exc:  # noqa: BLE001 -- advisory report, never fatal
        return f"post-merge CI: could not be read ({exc})"
