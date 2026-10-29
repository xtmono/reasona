"""Ports `/gh-review`'s watcher (`target-dev-plugins/plugins/dev/
skills/gh-review/tools/watch.py`) -- near verbatim. The original is already
pure Python + `gh api graphql` subprocess calls with zero LLM involvement
(a deterministic classifier over GraphQL JSON), so it needed no redesign to
fit this project's own "no model in the judgment loop" rule -- only its
subprocess helper was swapped for `reasona._shell.run()`. `watch.py`'s
own `main()` (argparse entry point AND the polling `while True` loop with
its interval/budget bookkeeping) was NOT ported here: `reasona.gh_review`
calls `take_snapshot()`/`classify()` as a library and owns the polling loop
itself, using this project's own budget primitives
(`cycle_gate.FixBudget`'s `"gh_review"` stage) rather than a standalone
script's own `--max-wait`/`--interval` bookkeeping.

**Why this exists as a separate module from `pr_cycle`'s own bugbot/
compliance dispatch.** `pr_cycle.py`'s scan cycle runs bugbot/compliance as
LOCAL the former framework dispatches, before a PR ever exists. The signals this module
watches -- `statusCheckRollup`, a `claude[bot]`-family PR comment, a
`github-actions[bot]`-family PR review -- are produced by the TARGET repo's
own GitHub Actions, running against the pushed commit on GitHub's
infrastructure, independent of and in addition to the local scan cycle.
Confirmed with the user directly: these are two genuinely separate checks,
not a re-run of the same one.

The three signals, and the decision tree over them, are unchanged from the
original (see `classify()`'s own docstring below for the exact tree and its
reasoning).
"""

from __future__ import annotations

import json
import re
from collections.abc import Hashable
from enum import Enum
from pathlib import Path
from urllib.parse import quote

from reasona import _shell
from reasona.config_file import RUN_PLAN_DEFAULTS

#: The fallback only. `take_snapshot()` takes the resolved
#: `<command>.gh_timeout_s` instead and threads it into every `gh` call it
#: makes -- this key named a value nothing ever read out of `reasona.yml`
#: until then.
GH_TIMEOUT = RUN_PLAN_DEFAULTS["gh_timeout_s"]

# --- Compliance signal pattern (Compliance Review comment) -----------------
COMPLIANCE_BOT_LOGINS = frozenset({"claude", "claude-code", "claude-ai", "claude-review"})

#: The comment's heading, e.g. `### Reasona - Compliance Review`. Names no
#: repository: the words before it are whatever the workflow chose.
COMPLIANCE_MARKER_RE = re.compile(
    r"\bCompliance\b[^\n]{0,40}?\bReview\b",
    re.IGNORECASE,
)

#: The marker on a Markdown heading line. A comment from an account that is
#: not a known compliance bot counts only with it: reasona's own
#: `Re: [Compliance Review](...)` reply and a person's prose name the review
#: without being one.
COMPLIANCE_HEADING_RE = re.compile(
    rf"^#{{1,6}}\s[^\n]*?{COMPLIANCE_MARKER_RE.pattern}",
    re.IGNORECASE | re.MULTILINE,
)

COMPLIANCE_RESULT_BLOCK_RE = re.compile(
    r"===\s*[\w-]+\s+RESULT\s*===\s*\n"
    r"(?P<body>[\s\S]*?)\n"
    r"===\s*END\s*===",
    re.IGNORECASE,
)
COMPLIANCE_RESULT_VERDICT_RE = re.compile(
    r"(?m)^\s*VERDICT\s*[:：]\s*(PASS|FAIL)\b",
    re.IGNORECASE,
)

COMPLIANCE_VERDICT_LINE_FAIL_RE = re.compile(
    r"(?:^|\n)\s*VERDICT\s*[:：]\s*FAIL\b", re.IGNORECASE
)
COMPLIANCE_VERDICT_LINE_PASS_RE = re.compile(
    r"(?:^|\n)\s*VERDICT\s*[:：]\s*PASS\b", re.IGNORECASE
)

COMPLIANCE_VERDICT_FAIL_RES = [
    re.compile(r"(?:^|\s)Verdict\s*[:：][^\n]*?\*\*\s*FAIL\s*\*\*", re.IGNORECASE),
    re.compile(r"\*\*\s*FAIL\s*\*\*", re.IGNORECASE),
]

COMPLIANCE_VERDICT_PASS_RES = [
    re.compile(r"(?:^|\s)Verdict\s*[:：][^\n]*?\*\*\s*PASS\s*\*\*", re.IGNORECASE),
    re.compile(r"\*\*\s*No\s+rule\s+violations?\s+found[\s.!]*\*\*", re.IGNORECASE),
    re.compile(r"\bNo\s+rule\s+violations?\s+found\b", re.IGNORECASE),
    re.compile(r"(?:^|\W)LGTM(?:\W|$)"),
]

# --- BugBot signal pattern (Claude BugBot Analysis) -------------------------
BUGBOT_BOT_LOGINS = frozenset({"github-actions", "claude", "claude-code", "claude-bugbot"})
BUGBOT_MARKER_RE = re.compile(r"BugBot Analysis", re.IGNORECASE)

BUGBOT_RESULT_BLOCK_RE = re.compile(
    r"===\s*bugbot\s+RESULT\s*===\s*\n"
    r"(?P<body>[\s\S]*?)\n"
    r"===\s*END\s*===",
    re.IGNORECASE,
)
BUGBOT_RESULT_VERDICT_RE = re.compile(
    r"(?m)^\s*VERDICT\s*[:：]\s*(CLEAN|FOUND)\b",
    re.IGNORECASE,
)

BUGBOT_CLEAN_RES = [
    re.compile(r"(?:^|\n)\s*##\s*🟢", re.IGNORECASE),
    re.compile(r"\bNo\s+(?:\w+\s+)?bugs?\s+found\b", re.IGNORECASE),
    re.compile(r"\bno\s+(?:\w+\s+)?(?:issues?|defects?|vulnerabilit(?:y|ies))\s+found\b", re.IGNORECASE),
    re.compile(r"(?mi)^\s*VERDICT\s*[:：]\s*(?:PASS|CLEAN)\s*$"),
]

BUGBOT_FOUND_RES = [
    re.compile(r"(?:^|\n)\s*##\s*🔴", re.IGNORECASE),
    re.compile(r"\b\d+\s+bugs?\s+found\b", re.IGNORECASE),
    re.compile(r"\b\d+\s+findings?\b", re.IGNORECASE),
    re.compile(r"\b\d+\s+(?:issues?|defects?)\s+found\b", re.IGNORECASE),
    re.compile(r"(?m)^\s*#{1,6}\s+Detailed\s+findings\b", re.IGNORECASE),
    re.compile(r"(?mi)^\s*VERDICT\s*[:：]\s*(?:FAIL|FOUND)\s*$"),
]


class FetchError(Exception):
    pass


def run_gh(args: list[str], work_dir: str | Path, *, timeout: int = GH_TIMEOUT) -> tuple[int, str, str]:
    """Every `gh` call the watcher makes is a READ -- a GraphQL query, a
    pagination follow-up -- so a transient failure is safe to re-attempt
    here rather than costing the caller a whole re-poll. The watch loop
    still absorbs a hard failure by sleeping and fetching again; these
    retries just stop a single 502 from throwing away a full snapshot,
    including the pages already fetched."""
    return _shell.run(["gh", *args], Path(work_dir), timeout=timeout, retries=2)


def normalize_bot(login: str) -> str:
    # REST returns "claude[bot]"; GraphQL Bot.login returns bare "claude".
    return re.sub(r"\[bot\]$", "", login or "")


def is_bot(author: dict | None) -> bool:
    """Detect bot via Actor union __typename. REST never reaches here."""
    return bool(author and author.get("__typename") == "Bot")


def split_repo(repo_str: str) -> tuple[str, str]:
    parts = (repo_str or "").split("/", 1)
    if len(parts) != 2 or not all(parts):
        raise ValueError(f"repo must be owner/name, got: {repo_str!r}")
    return parts[0], parts[1]


# --- GraphQL queries ---------------------------------------------------

SNAPSHOT_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state
      comments(first: 100) {
        nodes {
          databaseId
          createdAt
          lastEditedAt
          body
          author { __typename, login }
        }
        pageInfo { hasNextPage, endCursor }
      }
      reviews(first: 100) {
        nodes {
          databaseId
          state
          submittedAt
          lastEditedAt
          body
          author { __typename, login }
        }
        pageInfo { hasNextPage, endCursor }
      }
      commits(last: 1) {
        nodes {
          commit {
            oid
            statusCheckRollup {
              state
              contexts(first: 100) {
                nodes {
                  __typename
                  ... on CheckRun {
                    name
                    status
                    conclusion
                    databaseId
                    isRequired(pullRequestNumber: $number)
                    startedAt
                    checkSuite { app { databaseId } workflowRun { databaseId workflow { name state } } }
                  }
                  ... on StatusContext {
                    context
                    state
                    isRequired(pullRequestNumber: $number)
                  }
                }
                pageInfo { hasNextPage, endCursor }
              }
            }
          }
        }
      }
    }
  }
}
"""


MORE_COMMENTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      comments(first: 100, after: $after) {
        nodes {
          databaseId
          createdAt
          lastEditedAt
          body
          author { __typename, login }
        }
        pageInfo { hasNextPage, endCursor }
      }
    }
  }
}
"""


MORE_REVIEWS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviews(first: 100, after: $after) {
        nodes {
          databaseId
          state
          submittedAt
          lastEditedAt
          body
          author { __typename, login }
        }
        pageInfo { hasNextPage, endCursor }
      }
    }
  }
}
"""


MORE_CONTEXTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      commits(last: 1) {
        nodes {
          commit {
            statusCheckRollup {
              contexts(first: 100, after: $after) {
                nodes {
                  __typename
                  ... on CheckRun {
                    name
                    status
                    conclusion
                    databaseId
                    isRequired(pullRequestNumber: $number)
                    startedAt
                    checkSuite { app { databaseId } workflowRun { databaseId workflow { name state } } }
                  }
                  ... on StatusContext {
                    context
                    state
                    isRequired(pullRequestNumber: $number)
                  }
                }
                pageInfo { hasNextPage, endCursor }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _contexts_connection(pull_request: dict) -> dict:
    """Locate the rollup's `contexts` connection inside a `pullRequest`
    body -- it sits under `commits.nodes[].commit.statusCheckRollup`
    rather than directly on `pullRequest`, unlike `comments`/`reviews`."""
    commits = (pull_request.get("commits") or {}).get("nodes") or []
    if not commits:
        return {}
    commit = commits[0].get("commit") or {}
    rollup = commit.get("statusCheckRollup") or {}
    return rollup.get("contexts") or {}


def _paginate(owner, name, pr, work_dir, query, initial_page, kind, *,
              timeout: int = GH_TIMEOUT, extract=None):
    """Walk a connection's pageInfo until exhausted (capped at 50 pages).

    `extract(pull_request)` locates the connection inside each page's
    response body. It defaults to `pull_request[kind]`, the shape
    `comments`/`reviews` sit in; a connection nested deeper -- `contexts`,
    under `commits.nodes[].commit.statusCheckRollup` -- passes its own.
    """
    if extract is None:
        extract = lambda pull_request: pull_request.get(kind) or {}
    nodes = list(initial_page.get("nodes") or [])
    page = initial_page.get("pageInfo") or {}
    fetched = 0
    while page.get("hasNextPage") and fetched < 50:
        cursor = page.get("endCursor")
        if not cursor:
            break
        rc, out, err = run_gh([
            "api", "graphql",
            "-f", f"query={query}",
            "-F", f"owner={owner}",
            "-f", f"name={name}",
            "-F", f"number={pr}",
            "-f", f"after={cursor}",
        ], work_dir, timeout=timeout)
        if rc != 0:
            raise FetchError(
                f"gh api graphql ({kind} page) failed: rc={rc} err={err.strip()[:200]}"
            )
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise FetchError(f"{kind}-page parse: {e}")
        if data.get("errors"):
            first = data["errors"][0] if data["errors"] else {}
            raise FetchError(
                f"graphql errors ({kind} page): {first.get('message', '?')[:200]}"
            )
        pull_request = (
            ((data.get("data") or {}).get("repository") or {})
            .get("pullRequest") or {}
        )
        conn = extract(pull_request) or {}
        nodes.extend(conn.get("nodes") or [])
        page = conn.get("pageInfo") or {}
        fetched += 1
    return nodes, page


def fetch_snapshot_raw(owner: str, name: str, pr: int, work_dir: str | Path, *, timeout: int = GH_TIMEOUT) -> dict:
    """Single snapshot fetch + comments/reviews/contexts pagination.
    Returns the pullRequest dict with `comments.nodes`, `reviews.nodes`
    containing all pages concatenated, and the rollup's
    `contexts.nodes`/`contexts.pageInfo` holding the walk's nodes and its
    final page -- `parse_ci()` reads that `pageInfo` for
    `contexts_truncated`."""
    rc, out, err = run_gh([
        "api", "graphql",
        "-f", f"query={SNAPSHOT_QUERY}",
        "-F", f"owner={owner}",
        "-f", f"name={name}",
        "-F", f"number={pr}",
    ], work_dir, timeout=timeout)
    if rc != 0:
        raise FetchError(f"gh api graphql failed: rc={rc} err={err.strip()[:200]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        raise FetchError(f"snapshot parse: {e}")
    if data.get("errors"):
        first = data["errors"][0] if data["errors"] else {}
        raise FetchError(f"graphql errors: {first.get('message', '?')[:200]}")
    pr_data = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if pr_data is None:
        raise FetchError("pull request not found in graphql response")

    comments_nodes, _ = _paginate(
        owner, name, pr, work_dir,
        MORE_COMMENTS_QUERY, pr_data.get("comments") or {}, "comments", timeout=timeout,
    )
    pr_data["comments"] = {"nodes": comments_nodes}

    reviews_nodes, _ = _paginate(
        owner, name, pr, work_dir,
        MORE_REVIEWS_QUERY, pr_data.get("reviews") or {}, "reviews", timeout=timeout,
    )
    pr_data["reviews"] = {"nodes": reviews_nodes}

    commit_nodes = (pr_data.get("commits") or {}).get("nodes") or []
    if commit_nodes:
        commit = commit_nodes[0].get("commit") or {}
        rollup = commit.get("statusCheckRollup")
        if rollup is not None:
            context_nodes, context_page = _paginate(
                owner, name, pr, work_dir,
                MORE_CONTEXTS_QUERY, rollup.get("contexts") or {}, "contexts",
                timeout=timeout, extract=_contexts_connection,
            )
            rollup["contexts"] = {"nodes": context_nodes, "pageInfo": context_page}

    return pr_data


# --- Signal parsers ----------------------------------------------------

CI_FAIL_CONCLUSIONS = {
    "FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE",
}

#: Conclusions a COMPLETED `CheckRun` satisfies the merge with. `NEUTRAL` and
#: `SKIPPED` sit here because GitHub treats a required check run ending
#: either way as discharging the requirement -- reading them as unsatisfied
#: would hold a watch against a requirement GitHub has already cleared.
CI_OK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})

#: The one `Workflow.state` whose checks still judge this PR. Any other --
#: `DISABLED_MANUALLY`, `DISABLED_INACTIVITY`, `DELETED` -- means no new run
#: will ever replace the record on this head, so its last result is stale.
WORKFLOW_ACTIVE = "ACTIVE"


class CiFailure(str, Enum):
    """Why a check failed, which decides who is asked to do something.

    `CODE` reaches a dev agent as something to fix. `INFRA` never does:
    the job crashed before it judged anything, so its log holds no verdict
    about this PR and handing it over asks an agent to fix a stack trace
    from someone else's runner (a GitHub issue -- three cycles and an exhausted
    fix budget on a `bugbot` action that took a 502 while posting its
    first comment).
    """

    CODE = "code"
    INFRA = "infra"


#: Conclusions where the job never reached the code at all. The log is not
#: even consulted for these -- whatever it happens to contain, nothing in
#: it is a judgment about this PR.
#:
#: `TIMED_OUT` is deliberately NOT here. A suite that outgrew its limit is
#: a real finding and belongs in a fix cycle. `ACTION_REQUIRED` is not
#: here either: it means a human must approve something, which no rerun
#: resolves, so it goes to the fix path where it becomes visible.
_INFRA_CONCLUSIONS = frozenset({"STARTUP_FAILURE", "CANCELLED"})

#: Matched against a failed job's log when the conclusion alone does not
#: settle it. Narrow on purpose: it must not fire on a suite that merely
#: PRINTS one of these while testing its own HTTP handling, so each
#: alternative pins the shape of a runner-side crash rather than the words
#: "502" or "error" appearing anywhere.
#:
#: A bare `##[error]HttpError` ending its line is an action's own GitHub API
#: call failing with no response text -- what a 5xx looks like there
#: (a target repository's `actions/labeler`). One that names its
#: status (`HttpError: Not Found`) is an answer about the repository, and
#: stays CODE.
#:
#: The `curl`/`wget`/DNS alternatives (61-dev's plan-61 report, §PR 4) pin
#: the shape of a BUILD TOOL failing to fetch something -- `curl:`/`wget`'s
#: own error line, or its exit-code line -- rather than the bare digits
#: `5\d\d`, so a suite whose own assertion happens to print "504" (a test
#: named for that status, or its failure message) still reads as CODE.
_INFRA_LOG_RE = re.compile(
    r"""(
        HttpError:\s*(Server\ Error|Bad\ Gateway|Service\ Unavailable)
      | \#\#\[error\]HttpError[ \t\r]*$
      | \bstatus:\s*5\d\d\b.*\n.*\bat\s.*/_actions/          # octokit throw inside an action bundle
      | \#\#\[error\](Server\ Error|Bad\ Gateway|The\ operation\ was\ canceled)
      | \bThe\ self-hosted\ runner.*lost\ communication\b
      | \bThe\ runner\ has\ received\ a\ shutdown\ signal\b
      | \bunable\ to\ (resolve|connect\ to)\ .*api\.github\.com\b
      | \bcurl:\s*\(\d+\)\s*.*\b(returned\ error:\s*5\d\d|Failed\ to\ connect|Connection\ timed\ out|Could\ not\ resolve\ host|Connection\ reset\ by\ peer)\b
      | \bERROR\s+5\d\d:                                       # wget's own status line
      | \bTemporary\ failure\ in\ name\ resolution\b
    )""",
    re.IGNORECASE | re.VERBOSE | re.MULTILINE,
)


def classify_ci_failure(conclusion: str, log: str) -> CiFailure:
    """Whether this failing check is a defect in the PR or a crashed job.

    The conclusion is consulted first and can settle it alone -- a job
    that never started reported nothing about the code, so reading its
    log would only invite a false `CODE` from whatever the runner printed
    on its way down.

    An unreadable, empty or unrecognised log resolves to `CODE`. That is
    the deliberately expensive default: a wrong `INFRA` reruns forever and
    tells nobody, while a wrong `CODE` costs one fix cycle and surfaces
    immediately.
    """
    if (conclusion or "").upper() in _INFRA_CONCLUSIONS:
        return CiFailure.INFRA
    return CiFailure.INFRA if _INFRA_LOG_RE.search(log or "") else CiFailure.CODE


#: A step's first line in a job log, and the runner's line ending a failed
#: step. Searched, not matched: every line opens with a timestamp.
_STEP_START_RE = re.compile(r"##\[group\]Run ")
_STEP_ERROR_RE = re.compile(r"##\[error\]")


def failed_steps(log: str) -> str:
    """The failed steps of a whole job log: each from its `##[group]Run`
    line to the `##[error]` line that ends it -- what `gh run view
    --log-failed` printed.

    The jobs endpoint serves every step and the runner's cleanup after
    them. `classify_ci_failure()` must not read a setup step's recovered
    `curl:` error as a crashed job, and a fix prompt's tail must not be the
    cleanup. A log with no `##[error]` line is returned whole."""
    lines = log.splitlines()
    kept: list[str] = []
    start = 0
    taken = 0
    for i, line in enumerate(lines):
        if _STEP_START_RE.search(line):
            start = i
            continue
        if not _STEP_ERROR_RE.search(line):
            continue
        kept.extend(lines[max(start, taken):i + 1])
        taken = i + 1
    return "\n".join(kept) if kept else log


def parse_ci(pr_data: dict) -> dict:
    """Return {state, failing_checks, failing_details, pending_checks, head_sha, contexts, contexts_truncated}.

    `failing_details` carries each failing check's CONCLUSION beside its
    name. `failing_checks` alone -- bare strings -- made the
    infra-vs-code call impossible downstream: by the time anything could
    act on a failure, the one field saying whether the job had even run
    was already thrown away.

    `rollup.state` is authoritative -- GitHub aggregates ALL contexts
    regardless of what this record could walk. Per-context iteration now
    walks that same connection to exhaustion (`fetch_snapshot_raw()`'s
    `_paginate()` call), so it sees everything but the residue past that
    walk's page cap; it still only enriches the failing/pending name
    lists rather than substitute for the rollup. But the rollup can only
    aggregate a context that EXISTS -- a required check GitHub has not yet
    created a record for is invisible to `rollup.state` too, which
    `apply_required()` checks for, against the mapping
    `fetch_required_checks()` returns.

    The one exception: a `CheckRun` whose workflow is not `ACTIVE` is
    dropped from every list, and when any was dropped from an exhausted
    walk the remaining contexts decide `state` -- the rollup still counts
    the stale record of a workflow that will never run again.

    `contexts` carries one entry per context node: `name`, `ok` (whether
    that record satisfies the merge, per the satisfaction table), and
    `producer` (the check suite's app id, or `None` when the record names
    no app -- always present, since counting DISTINCT producers needs a
    value to key on). `required` carries the record's own `isRequired`
    answer and is present only when the node actually carried that field --
    its absence is not a negative answer.

    `contexts_truncated` is true when and only when the walked
    connection's FINAL `pageInfo.hasNextPage` is still true -- the page
    cap was reached and contexts remain unread. A full page whose
    `hasNextPage` is false is exhausted, not truncated, and a snapshot
    carrying no `pageInfo` at all -- a hand-built double, one stored
    before this walk existed -- reads as not truncated.
    """
    commits = (pr_data.get("commits") or {}).get("nodes") or []
    if not commits:
        return {
            "state": "unknown", "failing_checks": [], "pending_checks": [], "head_sha": None,
            "contexts": [], "contexts_truncated": False,
        }
    commit = commits[0].get("commit") or {}
    head_sha = commit.get("oid")
    rollup = commit.get("statusCheckRollup") or {}
    rollup_state = rollup.get("state")
    contexts_conn = rollup.get("contexts") or {}
    contexts = contexts_conn.get("nodes") or []
    contexts_page_info = contexts_conn.get("pageInfo")
    contexts_truncated = bool(contexts_page_info and contexts_page_info.get("hasNextPage"))

    failing = []
    dropped = False
    failing_details = []
    pending = []
    context_entries = []
    for c in contexts:
        tn = c.get("__typename")
        if tn == "CheckRun":
            # A check from a turned-off workflow. Its run -- e.g. an Actions
            # quota run whose jobs never started -- stays FAILURE on this
            # head forever, so it is no verdict on this PR's code.
            workflow = ((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}
            if workflow.get("state") not in (None, WORKFLOW_ACTIVE):
                dropped = True
                continue

            name = c.get("name") or "<unnamed>"
            status = c.get("status") or ""
            conclusion = c.get("conclusion") or ""
            if status != "COMPLETED":
                pending.append(name)
            elif conclusion in CI_FAIL_CONCLUSIONS:
                failing.append(name)
                detail = {"name": name, "conclusion": conclusion}
                # The Actions run behind the check -- what gh-review reads and
                # reruns. A check is a job, and a job is not named after its
                # workflow, so nothing else leads back to the run.
                run_id = ((c.get("checkSuite") or {}).get("workflowRun") or {}).get("databaseId")
                if run_id:
                    detail["run_id"] = str(run_id)
                    # A check run of an Actions workflow is its job, under
                    # the same id: the one log GitHub serves before the
                    # whole run has finished.
                    if c.get("databaseId"):
                        detail["job_id"] = str(c["databaseId"])
                failing_details.append(detail)
            ok = status == "COMPLETED" and conclusion in CI_OK_CONCLUSIONS
            producer = ((c.get("checkSuite") or {}).get("app") or {}).get("databaseId")
        elif tn == "StatusContext":
            name = c.get("context") or "<unnamed>"
            ctx_state = c.get("state") or ""
            if ctx_state in ("FAILURE", "ERROR"):
                failing.append(name)
                # A `StatusContext` has no `conclusion`; its `state` is the
                # nearest equivalent, and neither value is one
                # `_INFRA_CONCLUSIONS` recognises, so it resolves by log.
                failing_details.append({"name": name, "conclusion": ctx_state})
            elif ctx_state in ("PENDING", "EXPECTED"):
                pending.append(name)
            ok = ctx_state == "SUCCESS"
            producer = None
        else:
            continue

        entry = {"name": name}
        if "isRequired" in c:
            entry["required"] = bool(c["isRequired"])
        entry["ok"] = ok
        entry["producer"] = producer
        context_entries.append(entry)

    if dropped and not contexts_truncated:
        # The rollup still counts the dropped checks, so the walked rest
        # decides instead -- the walk was exhausted, so nothing is unseen.
        state = "failing" if failing else "pending" if pending else "passing"
    elif rollup_state == "SUCCESS":
        state = "passing"
    elif rollup_state in ("FAILURE", "ERROR"):
        state = "failing"
        if not failing:
            failing = [f"<rollup={rollup_state}>"]
            failing_details = [{"name": failing[0], "conclusion": rollup_state}]
    elif rollup_state in ("PENDING", "EXPECTED"):
        state = "pending"
    elif rollup_state is None and not contexts:
        # No CI configured on this repo/branch -> treat as passing so we
        # move on to evaluate the review-bot artefacts.
        state = "passing"
    else:
        state = "unknown"

    return {
        "state": state, "failing_checks": failing, "failing_details": failing_details,
        "pending_checks": pending, "head_sha": head_sha, "contexts": context_entries,
        "contexts_truncated": contexts_truncated,
    }


def _compliance_verdict(body: str) -> str | None:
    """Return 'PASS' / 'FAIL' / None for a compliance comment body -- see
    module docstring for the 4-tier resolution order (RESULT block -> bare
    VERDICT line -> FAIL heuristics -> PASS heuristics)."""
    text = body or ""

    block = COMPLIANCE_RESULT_BLOCK_RE.search(text)
    if block:
        inner = block.group("body")
        m = COMPLIANCE_RESULT_VERDICT_RE.search(inner)
        if m:
            return m.group(1).upper()

    if COMPLIANCE_VERDICT_LINE_FAIL_RE.search(text):
        return "FAIL"
    if COMPLIANCE_VERDICT_LINE_PASS_RE.search(text):
        return "PASS"

    for pat in COMPLIANCE_VERDICT_FAIL_RES:
        if pat.search(text):
            return "FAIL"
    for pat in COMPLIANCE_VERDICT_PASS_RES:
        if pat.search(text):
            return "PASS"
    return None


def parse_compliance_review(issue_comments: list[dict]) -> dict:
    """Find the latest Compliance Review comment that actually
    carries a parseable verdict. Matching order: bot-authored from the
    known login set -> login-only -> any other account's heading -- same bucketing
    as before; what changed is that "latest" now means the latest
    VERDICT-bearing match, not merely the latest marker-matching one.

    **Why this changed.** A target repository's re-review workflow posts a
    `## ... Compliance Review -- round N in progress` placeholder comment
    -- which still matches `COMPLIANCE_MARKER_RE` -- BEFORE that round's
    own result exists.
    Picking the literal latest match meant: the instant a new round starts,
    the last REAL verdict (e.g. a still-unaddressed `FAIL`) was replaced by
    `state: "missing"`, discarding a live signal for as long as the new
    round takes to finish -- or forever, if it stalls (rate limit, the
    workflow's own 8-round cap, an infra failure). A real incident hit
    exactly this: a PR (2026-08-22) posted `VERDICT: FAIL` at round 1;
    round 2's placeholder posted afterward with no verdict of its own, and
    the FAIL verdict silently vanished from this function's output.

    Returns `{state, comment_id, body, created_at, round_in_progress}` --
    `round_in_progress` is True when a marker-matching comment newer than
    the resolved verdict exists but has not posted its own verdict yet, so
    a caller can tell "no compliance signal has ever posted" (`state:
    "missing"`, `round_in_progress: False`) apart from "a re-review is
    already running; the verdict below is the last one known" (`state:
    "pass"/"fail"`, `round_in_progress: True`).
    """
    bot_authored = []
    login_only = []
    body_only = []
    for c in issue_comments:
        author = c.get("author") or {}
        login = normalize_bot(author.get("login", "")).lower()
        body = c.get("body") or ""
        if not COMPLIANCE_MARKER_RE.search(body):
            continue
        if login in COMPLIANCE_BOT_LOGINS and is_bot(author):
            bot_authored.append(c)
        elif login in COMPLIANCE_BOT_LOGINS:
            login_only.append(c)
        elif COMPLIANCE_HEADING_RE.search(body):
            body_only.append(c)

    matched = bot_authored or login_only or body_only
    if not matched:
        return {"state": "missing", "comment_id": None, "body": "", "created_at": None, "round_in_progress": False}

    matched.sort(key=lambda c: c.get("createdAt") or "")

    verdict_comment = None
    verdict = None
    for c in reversed(matched):
        v = _compliance_verdict(c.get("body") or "")
        if v is not None:
            verdict_comment, verdict = c, v
            break

    if verdict_comment is None:
        return {"state": "missing", "comment_id": None, "body": "", "created_at": None, "round_in_progress": False}

    state = "pass" if verdict == "PASS" else "fail"
    body = verdict_comment.get("body") or ""
    return {
        "state": state,
        "comment_id": verdict_comment.get("databaseId"),
        "body": body if state == "fail" else "",
        "created_at": verdict_comment.get("createdAt"),
        "round_in_progress": matched[-1] is not verdict_comment,
    }


def _bugbot_classification(body: str) -> str | None:
    """Return 'clean' / 'found' / None -- see module docstring for the
    3-tier resolution order (RESULT block -> CLEAN heuristics -> FOUND
    heuristics)."""
    text = body or ""

    block = BUGBOT_RESULT_BLOCK_RE.search(text)
    if block:
        inner = block.group("body")
        m = BUGBOT_RESULT_VERDICT_RE.search(inner)
        if m:
            return m.group(1).lower()

    for pat in BUGBOT_CLEAN_RES:
        if pat.search(text):
            return "clean"
    for pat in BUGBOT_FOUND_RES:
        if pat.search(text):
            return "found"
    return None


def parse_bugbot_analysis(reviews: list[dict], issue_comments: list[dict]) -> dict:
    """Find the latest Claude BugBot Analysis artefact across both PR-level
    reviews and issue comments (publishing surface varies by installation).
    Returns {state: clean|found|missing, review_id, body, submitted_at}."""
    bot_authored = []
    login_only = []
    body_only = []

    def _bucket(item, body, login, author, timestamp):
        cand = {"databaseId": item.get("databaseId"), "body": body, "submittedAt": timestamp}
        if login in BUGBOT_BOT_LOGINS and is_bot(author):
            bot_authored.append(cand)
        elif login in BUGBOT_BOT_LOGINS:
            login_only.append(cand)
        else:
            body_only.append(cand)

    for r in reviews:
        if (r.get("state") or "") == "DISMISSED":
            continue
        author = r.get("author") or {}
        login = normalize_bot(author.get("login", "")).lower()
        body = r.get("body") or ""
        if not BUGBOT_MARKER_RE.search(body):
            continue
        _bucket(r, body, login, author, r.get("submittedAt"))

    for c in issue_comments:
        author = c.get("author") or {}
        login = normalize_bot(author.get("login", "")).lower()
        body = c.get("body") or ""
        if not BUGBOT_MARKER_RE.search(body):
            continue
        _bucket(c, body, login, author, c.get("createdAt"))

    matched = bot_authored or login_only or body_only
    if not matched:
        return {"state": "missing", "review_id": None, "body": "", "submitted_at": None}

    matched.sort(key=lambda x: x.get("submittedAt") or "")
    latest = matched[-1]
    body = latest["body"]
    kind = _bugbot_classification(body)
    state = kind if kind is not None else "missing"
    return {
        "state": state,
        "review_id": latest.get("databaseId"),
        "body": body if state == "found" else "",
        "submitted_at": latest.get("submittedAt"),
    }


# --- decision + snapshot wiring -----------------------------------------

def take_snapshot(owner: str, name: str, pr: int, work_dir: str | Path, *, gh_timeout: int = GH_TIMEOUT) -> dict:
    """`gh_timeout` bounds every `gh` subprocess this makes -- the caller's
    resolved `<command>.gh_timeout_s`, so a repo behind a slow proxy can
    raise it in `reasona.yml` instead of editing installed source.

    A gate whose run on the head has finished (`finished_gate_runs()`) is
    read only from the artefacts written or edited since that run started;
    finding none, its state is `no_verdict` and it carries the `run_id`.
    A gate with no finished run is read from every artefact, as before."""
    pr_data = fetch_snapshot_raw(owner, name, pr, work_dir, timeout=gh_timeout)
    if pr_data.get("state") != "OPEN":
        raise FetchError(f"pr not open: {pr_data.get('state')}")
    ci = parse_ci(pr_data)
    issue_comments = (pr_data.get("comments") or {}).get("nodes") or []
    reviews = (pr_data.get("reviews") or {}).get("nodes") or []
    runs = finished_gate_runs(pr_data)

    comp_run = runs.get("compliance")
    comp_comments = _since(issue_comments, comp_run)
    compliance = _no_verdict_if_missing(parse_compliance_review(comp_comments), comp_run)

    bug_run = runs.get("bugbot")
    bugbot = _no_verdict_if_missing(
        parse_bugbot_analysis(_since(reviews, bug_run), _since(issue_comments, bug_run)), bug_run,
    )
    return {"head_sha": ci.get("head_sha"), "ci": ci, "compliance": compliance, "bugbot": bugbot}


def finished_gate_runs(pr_data: dict) -> dict:
    """Each gate whose workflow run on the head has finished:
    `{gate: {"run_id", "started_at"}}`.

    A gate's run is found by its workflow's `name:` (`gate_for_workflow()`,
    the `Reasona -` contract), never by job name. It counts as finished
    only when every one of its check runs is `COMPLETED` and each carries
    `startedAt`; a run still going, or one the snapshot cannot date, is
    left out, and the gate is read exactly as before."""
    commits = (pr_data.get("commits") or {}).get("nodes") or []
    if not commits:
        return {}
    rollup = (commits[0].get("commit") or {}).get("statusCheckRollup") or {}
    contexts = (rollup.get("contexts") or {}).get("nodes") or []

    runs: dict[str, dict] = {}
    unfinished: set[str] = set()
    for c in contexts:
        if c.get("__typename") != "CheckRun":
            continue
        run = (c.get("checkSuite") or {}).get("workflowRun") or {}
        workflow = run.get("workflow") or {}
        gate = gate_for_workflow(workflow.get("name") or "")
        if gate is None or workflow.get("state") not in (None, WORKFLOW_ACTIVE):
            continue

        started = c.get("startedAt")
        if c.get("status") != "COMPLETED" or not started:
            unfinished.add(gate)
            continue
        seen = runs.get(gate)
        if seen is None or started < seen["started_at"]:
            runs[gate] = {"run_id": str(run.get("databaseId") or ""), "started_at": started}

    return {gate: run for gate, run in runs.items() if gate not in unfinished}


def _since(items: list[dict], run: dict | None) -> list[dict]:
    """The artefacts written or last edited since `run` started -- the
    only ones that can be its report. A report from an earlier run is a
    verdict on an earlier head. All of `items` when there is no finished
    run to date them against. GitHub's ISO-8601 UTC stamps compare as
    strings."""
    if run is None:
        return items
    start = run["started_at"]
    return [
        i for i in items
        if max(i.get("createdAt") or i.get("submittedAt") or "", i.get("lastEditedAt") or "") >= start
    ]


def _no_verdict_if_missing(result: dict, run: dict | None) -> dict:
    """`missing` after the gate's run finished is `no_verdict`: nothing
    is still coming."""
    if run is None or result["state"] != "missing":
        return result
    return {**result, "state": "no_verdict", "run_id": run["run_id"]}


#: `classify()`'s default when a caller does not pass `configured` -- both
#: gates assumed configured, matching the original watcher's own
#: unconditional wait on `missing` (this project's own extension below,
#: never a re-derivation from the source, which has no such fallback).
_BOTH_GATES_CONFIGURED = {"compliance": True, "bugbot": True}


def classify(snap: dict, *, configured: dict | None = None) -> str:
    """Decision tree over the three signals (verbatim from the original
    watcher, `configured` aside -- see below):

      - ci.state == failing             -> actionable
      - ci.state != passing             -> continue   (still waiting on CI)
      - compliance.state == fail        -> actionable
      - bugbot.state    == found        -> actionable
      - compliance.state == no_verdict OR
        bugbot.state    == no_verdict   -> no_verdict (the gate's run on
                                                        this head finished
                                                        without posting one)
      - compliance.state == missing  OR
        bugbot.state    == missing      -> continue   (CI green but bot
                                                        artefact not yet
                                                        visible; rare race)
      - else                            -> terminal

    CI is the prerequisite signal because the workflows that produce the
    compliance comment and the BugBot review are themselves part of CI --
    once CI is SUCCESS, both workflows ran to completion on the current
    head SHA. `take_snapshot()` reads a gate only from the artefacts its
    finished run wrote, so a run that posted nothing reads `no_verdict`,
    not an older run's verdict on an earlier head.

    **`configured` -- a reasona-only extension, not ported from the
    source.** `parse_ci()` already has a "no CI configured on this repo ->
    treat as passing" fallback (`rollup_state is None and not contexts`),
    because a repo with no CI workflow can never produce a `SUCCESS`
    rollup and would otherwise wait on it forever. That fallback is no
    longer the whole rule: `apply_required()` (`gh_review.run_gh_review()`,
    called on every poll) still holds the `passing` it produces as a
    synthetic `pending` -- bounded by `[key: required-wait]` -- when a
    required check named nothing here to answer for. The compliance/bugbot
    artefacts have the exact same failure mode with no equivalent
    fallback: a target repo with no compliance-review or BugBot workflow
    that GitHub will run (`active_gates()` asks GitHub, by the `Reasona -`
    naming contract) can never post one, so its state stays `missing` across every
    poll, and the original tree's `missing -> continue` waits on it
    forever -- confirmed directly against a real repo with neither
    workflow, where `gh_review.run_gh_review()`'s stall clock (itself
    already a reasona extension) correctly reported a genuine, never-
    ending stall rather than a false timeout. `configured[gate] is False`
    makes that gate's own `missing` state fall through to `terminal`
    instead of `continue`, the same way "no CI" already falls through to
    `"passing"` -- a REAL `fail`/`found` verdict from a gate that DID post
    one is unaffected either way, since those branches are checked first.
    Omitted (or `None`), both gates default to configured, so every call
    site written before this parameter existed is unaffected.
    """
    if configured is None:
        configured = _BOTH_GATES_CONFIGURED
    ci_state = snap["ci"]["state"]
    comp_state = snap["compliance"]["state"]
    bug_state = snap["bugbot"]["state"]

    if ci_state == "failing":
        return "actionable"
    if ci_state != "passing":
        return "continue"

    if comp_state == "fail":
        return "actionable"
    if bug_state == "found":
        return "actionable"
    if (comp_state == "no_verdict" and configured["compliance"]) or (
        bug_state == "no_verdict" and configured["bugbot"]
    ):
        return "no_verdict"
    comp_waiting = comp_state == "missing" and configured["compliance"]
    bug_waiting = bug_state == "missing" and configured["bugbot"]
    if comp_waiting or bug_waiting:
        return "continue"
    return "terminal"


#: Filename/content markers naming which gate a `.github/workflows/*.y*ml`
#: file belongs to -- loose on purpose (a real filename varies by
#: installation: `claude-review.yaml`, `review.yaml`, `compliance.yml`,
#: ...; `COMPLIANCE_RESULT_BLOCK_RE`'s own docstring already notes the
#: label varies the same way), so this reads as "does ANY workflow in this
#: repo look like it produces this artefact" rather than pinning one exact
#: name a real installation might not use.
#: The naming contract. A workflow this project gates on declares itself by
#: STARTING its `name:` with `Reasona -`; the rest of the name says which
#: gate it serves. Tolerant about case and the spacing around the dash,
#: because those are typing accidents rather than intent -- and strict about
#: everything else, because the prefix is a declaration.
#:
#: Replaces a scan of `.github/workflows/` for `(?i)bugbot`/`(?i)compliance`
#: in a file's name or body. That could not answer the question it was
#: asked -- a file on disk never meant GitHub would run it, since
#: `gh workflow disable` leaves the file untouched -- and it guessed at the
#: gate's identity: one repository's compliance workflow was `Claude Code
#: Review`, which the old pattern matched only when the word happened to
#: appear somewhere in the body.
_REASONA_WORKFLOW_RE = re.compile(r"^\s*reasona\s*-\s*(?P<rest>.+)$", re.IGNORECASE)

#: Which gate a `Reasona -` workflow serves, by a keyword in what follows
#: the prefix. Order is irrelevant -- no name matches two.
_GATE_KEYWORDS = (("bugbot", "bugbot"), ("compliance", "compliance"))

#: A workflow GitHub will actually run. `gh workflow disable` moves one to
#: `disabled_manually`, and 60 days of inactivity on a scheduled workflow
#: moves it to `disabled_inactivity`.
_WORKFLOW_ACTIVE = "active"

#: Every gate this project knows how to wait on.
GATES = ("compliance", "bugbot")


def gate_for_workflow(name: str) -> str | None:
    """Which gate this workflow's `name:` declares, or `None`.

    `None` for every name without the prefix, including ones that mention
    a gate's own word: a workflow merely called `Compliance Review` is
    somebody else's, and the old scan's willingness to claim those is what
    made gate detection guesswork.
    """
    match = _REASONA_WORKFLOW_RE.match(name or "")
    if not match:
        return None
    rest = match.group("rest").lower()
    for keyword, gate in _GATE_KEYWORDS:
        if keyword in rest:
            return gate
    return None


def active_gates(owner: str, name: str, work_dir: str | Path, *, timeout: int = GH_TIMEOUT) -> dict:
    """Which gates GitHub will actually run for this repository.

    One `gh api repos/{owner}/{name}/actions/workflows` call. The target
    repo's own `.github/workflows/` is never read: "will GitHub produce
    this artefact" is a question about the REMOTE, and only the remote can
    answer it.

    A gate absent from the list, or present but not `active`, reads as
    deliberately excluded -- an operator who disabled a workflow, or never
    installed it, is telling this run not to wait for it.

    **A query that cannot be answered raises.** `run_gh` already retries a
    transient failure (`_shell.is_transient`), so one that survives that
    means GitHub is unreachable -- and every poll of this watch goes
    through the same `gh api`, so there is no version of this run that
    works. Reading the failure as "no gates configured" would pass a PR by
    claiming that checks nobody could ask about do not apply, which is the
    one outcome worse than stopping.
    """
    rc, out, err = run_gh(
        ["api", f"repos/{owner}/{name}/actions/workflows", "--paginate",
         "--jq", "{workflows: [.workflows[] | {name, state}]}"],
        work_dir, timeout=timeout,
    )
    if rc != 0:
        raise FetchError(
            f"could not list workflows for {owner}/{name}: rc={rc} {err.strip()[:200]}"
        )
    try:
        data = json.loads(out or "{}")
    except json.JSONDecodeError as exc:
        raise FetchError(f"could not parse the workflow list for {owner}/{name}: {exc}") from None
    entries = data.get("workflows") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise FetchError(f"unexpected workflow list shape for {owner}/{name}")

    gates = dict.fromkeys(GATES, False)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        gate = gate_for_workflow(str(entry.get("name") or ""))
        if gate and str(entry.get("state") or "") == _WORKFLOW_ACTIVE:
            gates[gate] = True
    return gates


# --- Required checks -----------------------------------------------------
#
# Answers a different question than `active_gates()` above: not which
# workflows GitHub will run, but which of their checks the MERGE actually
# requires. See docs/plans/06-required-checks.md's "Measured inputs" and
# "Classification and aggregation" sections, which the functions below are
# the executable form of and do not restate.

#: GitHub's own message text -- checked together with its matching status
#: code below, never alone, since a differently-worded OR differently-
#: statused failure (a permissions problem, a renamed branch, this same
#: copy fronting a `500`) must fall through to the unreadable case instead
#: of silently reading as "nothing required" or "nothing can be required".
_FEATURE_UNAVAILABLE = "Upgrade to GitHub Pro or make this repository public to enable this feature"

#: `gh api`'s own failure shape is `"gh: <message> (HTTP <code>)"`.
_HTTP_STATUS_RE = re.compile(r"\(HTTP (\d+)\)\s*$")


def _http_status(err: str) -> int | None:
    match = _HTTP_STATUS_RE.search(err)
    return int(match.group(1)) if match else None

#: A requirement's identity is `(context, producer)`; this stands in for
#: `producer` where the source pins none. Absorbed at aggregation time --
#: see `fetch_required_checks()`.
_ANY = object()

#: Sentinel the rulesets reader below returns for the settling `403`:
#: this repository's plan cannot enforce checks at all, which wins over a
#: `None` from the classic source rather than losing to it.
_UNAVAILABLE = object()


def _identity(check: object, producer_key: str):
    """One `(context, producer)` identity out of a source's own check
    entry, or `None` when the entry's shape matches no normative row.

    The two sources spell the producer differently -- `integration_id` in
    a ruleset entry, `app_id` in a classic one -- and mean the same thing
    by it, so what a valid entry looks like is decided here once rather
    than at each source. An identity is a SET member, so a context that
    is not a non-empty string, and a producer JSON gave as an array or an
    object, are not values to normalize around: they are a body matching
    no row, which the table's last row makes `None`.
    """
    if not isinstance(check, dict):
        return None
    context = check.get("context")
    if not isinstance(context, str) or not context:
        return None
    producer = check.get(producer_key)
    if producer is None:
        return context, _ANY
    if not isinstance(producer, Hashable):
        return None
    return context, producer


def _ruleset_identities(owner: str, name: str, branch: str, work_dir: str | Path, *, timeout: int):
    """The rulesets source, read to exhaustion. Returns a set of
    `(context, producer)` identities, `_UNAVAILABLE` for the settling
    `403`, or `None` for anything else this fetch could not read.

    **`--slurp` makes the answer one DOCUMENT; the flattening is this
    function's own.** Under `--paginate --slurp`, `gh` wraps every page
    of this paginated source in an OUTER array -- `[[rule, ...], [rule,
    ...]]` -- so one `json.loads()` reads the whole answer and the pages
    are concatenated into ONE rule list here, before a single row of the
    normative table is applied. `active_gates()`'s own `--jq` shape must
    not be copied for exactly that reason: a `--jq` filter runs per PAGE
    and emits one document per page, which a single parse cannot read.
    A page that is not an array is a source read only in part, and the
    table's last row makes that `None` rather than the partial answer the
    pages before it carried.
    """
    rc, out, err = run_gh(
        ["api", f"repos/{owner}/{name}/rules/branches/{quote(branch, safe='')}", "--paginate", "--slurp"],
        work_dir, timeout=timeout,
    )
    if rc != 0:
        if _FEATURE_UNAVAILABLE in err and _http_status(err) == 403:
            return _UNAVAILABLE
        return None
    try:
        pages = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(pages, list):
        return None

    rules: list = []
    for page in pages:
        if not isinstance(page, list):
            return None
        rules.extend(page)

    identities = set()
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
            continue
        parameters = rule.get("parameters")
        if not isinstance(parameters, dict):
            return None
        checks = parameters.get("required_status_checks")
        if not isinstance(checks, list):
            return None
        for check in checks:
            identity = _identity(check, "integration_id")
            if identity is None:
                return None
            identities.add(identity)
    return identities


def _classic_identities(owner: str, name: str, branch: str, work_dir: str | Path, *, timeout: int):
    """The classic source: the branch document's own
    `protection.required_status_checks` -- one document, not a connection,
    so nothing here paginates. Returns a set of `(context, producer)`
    identities, or `None` for anything this fetch could not read.

    **The branch document, not the `protection/required_status_checks`
    sub-resource.** Both carry the same body, but the sub-resource is
    admin-gated: a pull- or push-only token gets `Not Found (HTTP 404)`,
    which made every non-admin answer `None` and switched the required-check
    hold off (measured 2026-09-14 on organization repositories). The branch
    document answers any reader, with empty lists for a branch carrying no
    classic protection -- a private free-plan repository included, where
    only the rulesets source gives the settling `403`.
    """
    rc, out, _ = run_gh(
        ["api", f"repos/{owner}/{name}/branches/{quote(branch, safe='')}"],
        work_dir, timeout=timeout,
    )
    if rc != 0:
        return None
    try:
        document = json.loads(out)
    except json.JSONDecodeError:
        return None
    protection = document.get("protection") if isinstance(document, dict) else None
    data = protection.get("required_status_checks") if isinstance(protection, dict) else None
    if not isinstance(data, dict):
        return None

    # `checks` is the current shape and, when present, is read INSTEAD of
    # `contexts` -- the latter is `checks`'s deprecated mirror in the same
    # body, not a second source of identities.
    if "checks" in data:
        checks = data["checks"]
        if not isinstance(checks, list):
            return None
        identities = set()
        for check in checks:
            identity = _identity(check, "app_id")
            if identity is None:
                return None
            identities.add(identity)
        return identities

    if "contexts" in data:
        contexts = data["contexts"]
        if not isinstance(contexts, list) or not all(isinstance(c, str) and c for c in contexts):
            return None
        return {(context, _ANY) for context in contexts}

    return None


def fetch_required_checks(
    owner: str, name: str, branch: str, work_dir: str | Path, *, timeout: int = GH_TIMEOUT,
) -> dict[str, int] | None:
    """Which checks GitHub's merge actually requires on `branch`, and how
    many distinct producers each one needs -- a mapping of context NAME to
    MULTIPLICITY, or `None` when the answer could not be read.

    Two remote reads about the branch's own configuration, combined by
    docs/plans/06-required-checks.md's "Classification and aggregation":
    the union of both sources' identities, grouped by name, with a
    producer-less identity absorbed into a pinned one under the same name
    rather than counted beside it. `None` wins over any contribution
    except the settling `403`, which means neither source can require
    anything and wins over a `None` beside it.

    **Returning `None` is not this function failing.** A genuine outage
    reads this way, and so does a body matching no known shape -- both
    fall back to today's behaviour in the caller,
    which reports the fact once rather than treating it as fatal. This is
    why `fetch_required_checks()` does not raise where `active_gates()`
    does: that sibling raises because a gate it cannot ask about must
    never read as "not configured", while an unreadable required-check
    answer is `[key: unreadable-required]`'s decided fallback, a value
    rather than a failure.
    """
    ruleset = _ruleset_identities(owner, name, branch, work_dir, timeout=timeout)
    classic = _classic_identities(owner, name, branch, work_dir, timeout=timeout)

    if ruleset is _UNAVAILABLE:
        return {}
    if ruleset is None or classic is None:
        return None

    by_name: dict[str, set] = {}
    for context, producer in ruleset | classic:
        by_name.setdefault(context, set()).add(producer)

    required: dict[str, int] = {}
    for context, producers in by_name.items():
        pinned = {p for p in producers if p is not _ANY}
        required[context] = len(pinned) if pinned else 1
    return required


def required_evidence_count(contexts: list[dict], name: str) -> int:
    """Distinct qualifying producer count for `name`, by §The satisfaction
    test: entries whose `required` and `ok` both read `True`, counted by
    distinct concrete `producer` identity. A `None` producer (every entry
    with no identified producer, collapsed to one) contributes ONLY when no
    concrete identity exists for `name` at all -- see `apply_required()`,
    the sole caller this test is normative for.
    """
    producers = {
        c.get("producer")
        for c in contexts
        if c.get("name") == name and c.get("required") is True and c.get("ok") is True
    }
    concrete = producers - {None}
    return len(concrete) if concrete else (1 if producers else 0)


def required_context_producers(contexts: list[dict], name: str) -> frozenset:
    """Every distinct `producer` identity `name` has a `required=True`
    context entry for, `ok` or not -- what `run_gh_review()`'s mid-hold
    appearance check compares against the set it captured when the hold
    opened. Deliberately broader than `required_evidence_count()`: a real
    but still-unfinished record (`ok=False`) is a record that has
    APPEARED, the concept this answers, even though it does not yet count
    toward §The satisfaction test's `ok=True` requirement. An entry whose
    `required` reads `False` -- the impostor that test also excludes --
    contributes nothing here either.
    """
    return frozenset(
        c.get("producer")
        for c in contexts
        if c.get("name") == name and c.get("required") is True
    )


def _evaluable(ci: dict) -> bool:
    """Whether `ci["contexts"]` can show a required check is ABSENT: a walk
    that was exhausted, and entries that all carry `required`. The three
    cases `apply_required()` leaves untouched are the three this rejects."""
    if ci.get("contexts_truncated") or "contexts" not in ci:
        return False
    return all("required" in c for c in (ci.get("contexts") or []))


def unreported_required(ci: dict, required: dict[str, int] | None) -> list[str] | None:
    """The required names with no record at all in `ci["contexts"]` -- what
    a merge GitHub refused is still waiting on once the hold has run out.

    A record still pending is left out: it can settle, as
    one target repository's PR did minutes after the refusal. `None`
    when absence cannot be told -- an unreadable `required`, or a snapshot
    `_evaluable()` rejects.
    """
    if required is None or not _evaluable(ci):
        return None
    contexts = ci.get("contexts") or []
    return [name for name in required if not required_context_producers(contexts, name)]


def apply_required(snap: dict, required: dict[str, int] | None) -> dict:
    """Rewrite an otherwise-passing `ci` into a synthetic `pending` for a
    required check with no record at all -- `parse_ci()`'s rollup can only
    say what checks are PRESENT, and a required check GitHub has not yet
    created a record for is invisible to it, but not to the merge. See
    `docs/plans/06-required-checks.md`'s PR 4 for why this exists and
    `[key: required-wait]` for the bound the caller enforces on it; this
    function itself takes no clock and stays a pure snapshot transform, in
    the post-processor shape `gh_review.apply_skips()` already uses.

    Records `ci["required"]` on every snapshot, including the `None`
    (unreadable) and empty-mapping cases -- the contract PR 5 consumes.

    Decides satisfaction by §The satisfaction test and by nothing beside
    it, which is normative and is not restated here: a required NAME at
    multiplicity `k` is met when the snapshot's `ci["contexts"]` carries
    at least `k` entries of that name whose `required` is `True` and
    whose `ok` is `True`, counted by DISTINCT concrete `producer`
    identities. A `None` producer (every entry with no identified
    producer, collapsed to one) contributes ONLY when no concrete
    identity exists for that name at all -- an unidentified record beside
    an identified one may be a second report from that SAME producer, so
    it can never be counted as evidence of a second one. The conservative
    fallback that section names can only under-count, never manufacture
    an additional producer-pinned requirement out of a mix of identified
    and unidentified records.

    Returns a NEW snapshot -- like `apply_skips()`, never mutates the one
    it was given, so a caller can evaluate the same snapshot against more
    than one answer.

    **Only an otherwise-`passing` rollup is ever rewritten, and only when
    every required name is evaluable.** Three cases leave `rollup.state`
    authoritative exactly as it is today, `ci["required"]` recorded and
    nothing else touched:

    - `ci["contexts_truncated"]` is true -- absence from a walk that could
      not be exhausted is not evidence of absence (PR 3's page-cap
      residue, not every full page).
    - `ci` carries no `contexts` key at all -- a hand-built double or a
      snapshot stored before that walk existed, where presence cannot be
      evaluated.
    - any context entry carries no `required` key at all -- a snapshot
      taken before PR 2, which cannot be put through the satisfaction
      test.

    A rollup that already reads `pending` or `failing` is left alone the
    same way: `ci["required_hold"]` is the marker for a SYNTHETIC
    `pending` -- one this function created out of an otherwise-passing
    rollup -- set together with `ci["required_missing"]` only on that
    rewrite. A genuine `pending`/`failing` never carries it, which is
    what keeps `run_gh_review()`'s bounded release from reading a real
    unfinished or red required check as this function's own synthetic
    hold and turning it into `passing`.
    """
    ci = snap.get("ci") or {}
    forced = dict(snap)
    forced["ci"] = new_ci = {**ci, "required": required}

    if not required or new_ci.get("state") != "passing" or not _evaluable(ci):
        return forced
    contexts = ci.get("contexts") or []

    missing = []
    for name, need in required.items():
        if required_evidence_count(contexts, name) < need:
            missing.append(name)
    if not missing:
        return forced

    new_ci["state"] = "pending"
    new_ci["required_missing"] = missing
    new_ci["required_hold"] = True
    return forced
