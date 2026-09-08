"""`reasona ship-plan` -- the equivalent of `run-plan`'s ship path, for a
plan DOCUMENT rather than a code unit. Takes `plan_doc.preflight()`'s
shippability decision and `plan_doc_body.build()`'s four built strings and
performs the actual shipping: ledger resume -> preflight -> duplicate check
-> branch -> commit -> issue -> PR -> gh-review watch -> squash-merge.

**Why this is not `gh_pr.run_gh_pr()` called with a different unit.** That
function takes a single `PRUnit` and runs every step -- including the branch
rename and the PR body -- against it in one call. A plan document has no
`PRUnit`, and even if it did that would be the unit the document *describes*,
not the document itself. See `docs/plans/02-plan-document-ship.md`'s own
"What can and cannot be reused from run-plan's ship path" for the full
per-step accounting; `NOT_ON_DOCUMENT_PATH` below is that accounting made
executable.

**The ship-set delta is the one idea this whole module turns on.** A
repository in the middle of planning normally carries several untracked plan
drafts, and this command commits directly in the target repository's own
checkout -- there is no per-unit worktree to isolate it the way `run-plan`
has. `_baseline_fingerprints()` snapshots every untracked path (and its
content hash) before this command does anything at all; `_scope_violations()`
re-hashes those same paths against a fresh `git status --porcelain -uall` and
hands both maps to `plan_doc.ship_set_delta()`. A sibling draft left alone is
excluded (`current == baseline`); the same draft rewritten or deleted is not.
This one check runs three times: at start-up, right after the commit, and
inside the fix-role adapter's own post-dispatch check.

**A failed `git status`/`git diff` is never read as "nothing changed".**
`_status_porcelain()` and `_diff_against_base()` both raise `RuntimeError` on
a nonzero exit instead of returning an empty list -- an empty list there
would silently pass the very scope check it feeds. `run_ship_plan()`'s own
contract is to always return a `ShipPlanResult`, never raise, so every call
site that can reach one of those two functions -- directly or through
`_baseline_fingerprints()`/`_scope_violations()`/the fix-role adapter's own
`_delta()` call -- catches the `RuntimeError` and turns it into a failed
result instead of letting it escape.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from reasona import (
    _shell, config_file, console, gh_review, ledger, plan_doc, plan_doc_body, role_preamble, run_artifacts,
)
from reasona import final_phase as final_phase_mod
from reasona import gh_pr as gh_pr_mod
from reasona.cycle_gate import FixBudget
from reasona.finding_adapter import ReviewResult, RoleStatus
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult
from reasona.squash import SquashMessage

#: The `(plan_name, stage_name)` pair `ledger.py` keys every resume marker
#: by. Unlike `run-plan`, which has one stage per PR unit (`f"pr-{index}"`),
#: shipping a document has exactly one stage -- the whole document is the
#: unit -- so this is a fixed constant, not derived per call. Any name works
#: as long as `ledger.py` never collides it with a real unit's own
#: `pr-<index>` stage; `plan_compile._stage_name()` never produces this
#: spelling, so it cannot.
STAGE_NAME = "ship-plan"

#: The branch a fresh run commits onto before its issue exists. Replaced by
#: `gh_pr.branch_name()` in the rename step, always before the first push,
#: so this name never reaches the remote and never faces a target repo's
#: branch-name CI. It survives only on a run interrupted between the commit
#: and the issue.
WORKING_BRANCH_PREFIX = "ship-plan/"

#: This driver's own runtime-state root inside the TARGET repo's checkout --
#: `ledger.run_dir()`/`ledger.unit_dir()` write `ledger.json` and every
#: `ship-w<watch_pass>-c<cycle>-dev-{out,log}_<model>.{txt,log}` under here
#: (the phase-first scheme, `run_artifacts.build_group()`, docs/ARCHITECTURE.md
#: §3.93; see `ledger.py`'s own docstring). A repo with no `.gitignore`
#: entry for it leaves these files
#: `??` in `git status`, and `_untracked_paths()`'s baseline is taken BEFORE
#: `ledger.save_progress()` ever runs -- so every one of this driver's own
#: writes would otherwise show up as a brand-new untracked path in `_delta()`,
#: tripping `scope_guard()`'s non-markdown rule (the post-commit scope check)
#: or the fix-role adapter's own post-dispatch check on every single run.
#: Excluded in `_delta()`, the one function both of those read through,
#: rather than at `_baseline_fingerprints()` -- fingerprinting it too is
#: harmless, and this is the one place the exclusion has to hold for either
#: caller to see it.
_STATE_ROOT = ".reasona/"

#: Every primitive `gh_pr.run_gh_pr()` calls (its own top-level functions,
#: plus `ledger`/`final_phase`/`config_file`/`ci_gate` calls it makes) that
#: this driver deliberately does not call, with the reason -- see
#: `test_ship_plan.py::test_not_on_document_path_mapping_is_exhaustive`,
#: which walks `run_gh_pr`'s own source and asserts every primitive it finds
#: is either called somewhere in THIS module or named here. A step added to
#: `run_gh_pr()` later fails that test until someone decides where it
#: belongs -- this dict is the decision, not a comment nobody re-reads.
NOT_ON_DOCUMENT_PATH: dict[str, str] = {
    "resolve_type_subject": (
        "a plan document has no PRUnit to derive a type/subject from -- "
        "plan_doc.preflight() already derives the subject, and the type is "
        "pinned to `docs` everywhere it appears."
    ),
    "build_pr_title": (
        "called transitively, not by this module: plan_doc_body.build() "
        "already calls gh_pr.build_pr_title('docs', context.subject) once "
        "to build the PR/issue title this driver ships verbatim."
    ),
    "title_identity": (
        "this driver calls find_duplicate_pr() with a title and a plan "
        "name but no unit_index, which falls to that function's title-only "
        "branch with the default identity=UNIQUE -- correct here because "
        "plan_doc.preflight() already bounds the subject to the same width "
        "budget build_pr_title() enforces, so build_pr_title() never "
        "truncates it a second time and TitleIdentity.TRUNCATED cannot "
        "occur on this path."
    ),
    "generate_pr_summary": (
        "[key: body-source]: the PR/issue body text this driver ships is "
        "plan_doc_body.build()'s four deterministic strings -- built from "
        "PR 1's shippability decision, not a live-diff LLM summary of a "
        "unit's own worktree, which a plan document does not have."
    ),
    "_title_from_summary": "no generate_pr_summary() call means no summary to derive a title from.",
    "build_issue_body": (
        "plan_doc_body.build()'s issue_body is what this driver files the "
        "issue under -- the document path has no PRUnit for build_issue_body() "
        "to build a fallback from."
    ),
    "validate_issue_meta": (
        "the document path validates and repairs the PR's own meta "
        "(P1-P10, via validate_pr_meta()/repair_pr()) but does not "
        "re-validate the issue's -- it is filed under the exact same "
        "title/skeleton the PR carries, which that check already covers."
    ),
    "repair_issue": "no validate_issue_meta() call means nothing to repair.",
    "rename_branch_for_pr": (
        "renames whichever branch is CURRENTLY CHECKED OUT -- calling it "
        "from ship-plan's own starting checkout (usually main) would rename "
        "main. This driver creates a new branch or takes over an existing "
        "PR's head instead; see docs/ARCHITECTURE.md's ship-plan section."
    ),
    "build_pr_body": (
        "a plan document has no PRUnit for build_pr_body() to build a "
        "fallback from -- plan_doc_body.build()'s pr_body is what this "
        "driver ships instead."
    ),
    "resolve_ci_command": (
        "[key: ci-gate], decided (i): only the markdown lint gate runs on "
        "this path (plan.format_gate.gate(), already run inside "
        "plan_doc.preflight()) -- ci.full/ci.doc are never resolved."
    ),
    "classify_change": "no CI command is ever resolved on this path (see resolve_ci_command above), so nothing classifies the diff to pick one.",
    "run_full": "no CI command is ever resolved on this path (see resolve_ci_command above), so there is nothing to run.",
}


class FixHalted(Exception):
    """Raised by the fix-role adapter (`_build_fix_role_adapter()`) to stop
    `gh_review.run_gh_review()` BEFORE its unconditional post-dispatch push.

    `run_gh_review()`'s own `_dispatch_fix_and_push()` pushes `HEAD`
    regardless of what the dispatch returned -- the return value is read
    only to parse `FIXED:`/`DEFERRED:` lines, so no return value can stop
    that push. Raising is the only seam that reaches before it without
    editing `gh_review.py`: this exception unwinds out of `run_gh_review()`
    entirely, and `run_ship_plan()` catches it around that one call and
    turns it into a terminal result naming `reason`, with the `review`
    stage never charged for the halted cycle.
    """

    def __init__(self, reason: str, result: RoleRunResult | None = None):
        super().__init__(reason)
        self.reason = reason
        self.result = result


@dataclass
class ShipPlanResult:
    plan_path: str
    passed: bool
    reason: str
    state: str | None = None
    issue_num: int | None = None
    pr_num: int | None = None
    pr_url: str | None = None
    branch: str | None = None
    branch_created: bool | None = None  # True=created, False=taken over, None=n/a (rejected before either)
    ship_branch: str | None = None  # the ledger-recorded resume surface
    merged: bool = False
    merge_reason: str = ""
    merge_sha: str | None = None  # the squash commit `gh pr merge` produced, read back from the PR
    base_synced: bool = False
    branch_deleted: bool = False
    cleanup_warning: str | None = None
    unit_count: int = 0
    undecided_count: int = 0
    restored_branch: str | None = None
    restore_rule: str = ""

    def render(self) -> str:
        lines = [
            f"ship-plan: {'PASSED' if self.passed else 'FAILED'} -- {self.reason}",
            f"  plan: {self.plan_path} ({self.state or 'n/a'})",
        ]
        if self.pr_url:
            lines.append(f"  PR: {self.pr_url}")
        if self.issue_num:
            lines.append(f"  issue: #{self.issue_num}")
        lines.append(f"  branch: {self.branch or 'n/a'} ({'created' if self.branch_created else 'taken over' if self.branch_created is False else 'n/a'})")
        merged_line = f"  merged: {self.merged} -- {self.merge_reason}"
        lines.append(f"{merged_line} ({self.merge_sha})" if self.merge_sha else merged_line)
        lines.append(f"  restored to: {self.restored_branch or 'n/a'} ({self.restore_rule})")
        lines.append(f"  units: {self.unit_count}, undecided decisions: {self.undecided_count}")
        if self.cleanup_warning:
            lines.append(f"  cleanup warning: {self.cleanup_warning}")
        return "\n".join(lines)


# --- git plumbing ------------------------------------------------------------

class GitStatusError(RuntimeError):
    """Raised by `_status_porcelain()`/`_diff_against_base()` on a failed
    `git status`/`git diff`, by `_is_tracked()` on a failed `git ls-tree`,
    and by `_working_tree_changed()` on a failed `git ls-tree` or `git
    hash-object` -- four fail-closed git reads sharing one type, a
    `RuntimeError` subclass so every existing bare `except RuntimeError:`
    in this module still catches it, but distinguishable from a
    RuntimeError of some other origin. The two `except RuntimeError` blocks
    around `gh_review.run_gh_review()` in `run_ship_plan()` use `isinstance`
    against this type to report "could not read git status" only when that
    is actually what happened, instead of relabelling a RuntimeError from
    anywhere else inside that call -- while still catching broadly,
    matching this module's own "always return a ShipPlanResult, never
    raise" contract. `_is_tracked()`'s and `_working_tree_changed()`'s own
    raises never reach that call: both run during preflight, before
    `gh_review.run_gh_review()` is ever called."""


#: `gh_review_watch.take_snapshot()`'s own wording for a PR that is no
#: longer open, as `run_gh_review()` passes it straight through.
_PR_NOT_OPEN_PREFIX = "pr not open"


def _with_recovery_hint(reason: str) -> str:
    """A watch that ends because the PR is gone has no next step inside this
    driver: the ledger still names that PR, so re-running lands on it again
    and fails identically. Name the way out in the failure itself rather
    than leaving a human to find `--restart` in `--help`."""
    if not reason.startswith(_PR_NOT_OPEN_PREFIX):
        return reason
    return (
        f"{reason} -- the ledger still names this PR, so a plain re-run will "
        f"find it again. Re-run with --restart to start over from a fresh "
        f"issue, branch and PR (nothing on GitHub is touched)."
    )


def _gh_review_runtime_error_reason(exc: RuntimeError) -> str:
    """The failure reason for a `RuntimeError` caught around
    `gh_review.run_gh_review()` -- names "could not read git status" only
    for a `GitStatusError` (the fix-role adapter's own post-dispatch
    `_delta()` check, the one documented source on this path today), and
    reports any other `RuntimeError` for what it is rather than relabelling
    it with a cause it does not have."""
    if isinstance(exc, GitStatusError):
        return f"could not read git status during gh-review: {exc}"
    return f"gh-review raised an unexpected error: {exc}"


def _current_branch(workdir: Path) -> str | None:
    code, out, _ = _shell.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], workdir, timeout=30)
    return out.strip() if code == 0 and out.strip() else None


def _branch_exists_locally(workdir: Path, branch: str) -> bool:
    code, _, _ = _shell.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], workdir, timeout=30)
    return code == 0


def _is_tracked(workdir: Path, rel_path: str, ref: str = "HEAD") -> bool:
    """Whether `rel_path` is a file in `ref`'s own tree -- `git ls-tree`,
    never `git ls-files`: the latter reads the INDEX of whatever is
    currently checked out, so it can only ever answer for `HEAD`. `ref` is
    a parameter because the caller used to guarantee `ref == HEAD` by
    standing on that branch, and is about to stop. A nonzero exit is a
    real failure (a bad ref, a broken repository), never "not tracked" --
    raises rather than folding the two into the same `False`.

    Reading the ref's tree instead of the index does shift one
    classification: a plan document `git add`ed but not committed was
    tracked under the old `git ls-files --error-unmatch` check and is
    untracked under this one, which changes `DocState.NEW` vs.
    `DocState.UPDATE` for that one case."""
    code, out, err = _shell.run(["git", "ls-tree", "--name-only", ref, "--", rel_path], workdir, timeout=30)
    if code != 0:
        raise GitStatusError(f"git ls-tree {ref} -- {rel_path} failed: {(err or out).strip()[:200]}")
    return bool(out.strip())


def _status_porcelain(workdir: Path) -> list[str]:
    """Every scope check in this module (`_untracked_paths()`, `_delta()`)
    reads this as the ground truth for what changed. A failed `git status`
    must not be read as "clean tree" -- an empty `out` on a nonzero exit
    would silently pass the very check this list feeds, so this raises
    instead of returning it."""
    code, out, err = _shell.run(["git", "status", "--porcelain", "-uall"], workdir, timeout=60)
    if code != 0:
        raise GitStatusError(f"git status --porcelain -uall failed: {(err or out).strip()[:200]}")
    return out.splitlines()


def _untracked_paths(workdir: Path) -> list[str]:
    return [
        plan_doc._unquote_porcelain(line[3:])
        for line in _status_porcelain(workdir)
        if line[:2] == "??"
    ]


def _hash_paths(workdir: Path, paths) -> dict[str, str | None]:
    fingerprints: dict[str, str | None] = {}
    for rel_path in paths:
        full = Path(workdir) / rel_path
        if not full.is_file():
            fingerprints[rel_path] = None
            continue
        code, out, _ = _shell.run(["git", "hash-object", rel_path], workdir, timeout=30)
        fingerprints[rel_path] = out.strip() if code == 0 else None
    return fingerprints


def _baseline_fingerprints(workdir: Path) -> dict[str, str | None]:
    """Every path already untracked in `workdir`, mapped to its content hash
    -- the fingerprint map `plan_doc.ship_set_delta()` expects. Taken before
    anything else this command does, on whichever branch it started on."""
    return _hash_paths(workdir, _untracked_paths(workdir))


def _delta(workdir: Path, *, baseline: dict[str, str | None], ship_set: frozenset[str]) -> frozenset[str]:
    """Re-hash `baseline`'s own paths against the CURRENT checkout and hand
    the baseline map, the fresh map, the live `git status --porcelain -uall`
    output and `ship_set` to `plan_doc.ship_set_delta()`. Shared by
    `_scope_violations()` (start-up, post-commit) and the fix-role adapter's
    own post-dispatch check, which reads this delta DIRECTLY rather than
    through `scope_guard()` -- see that function's own docstring: its
    ship-set-delta half rejects a NON-MARKDOWN path only, deliberately
    leaving a rewritten or deleted markdown sibling (still markdown, so
    still outside `scope_guard()`'s reach on that half) for the adapter to
    catch, which is the one place that behaviour lives.

    Filters out `_STATE_ROOT` (`.reasona/`) before returning -- see that
    constant's own docstring for why this driver's own ledger/raw-output
    writes must never reach a scope check as if they were the dispatched
    role's."""
    status_lines = _status_porcelain(workdir)
    current = _hash_paths(workdir, baseline.keys())
    delta = plan_doc.ship_set_delta(status_lines, baseline, current, ship_set)
    return frozenset(path for path in delta if not path.startswith(_STATE_ROOT))


def _scope_violations(
    workdir: Path, *, baseline: dict[str, str | None], ship_set: frozenset[str],
    diff_against_base: list[str] | None = None,
) -> list[str]:
    """The start-up/post-commit scope check: `_delta()` through
    `plan_doc.scope_guard()`. NOT what the fix-role adapter uses for its own
    post-dispatch check -- see `_delta()`'s own docstring."""
    delta = _delta(workdir, baseline=baseline, ship_set=ship_set)
    return plan_doc.scope_guard(diff_against_base=diff_against_base or [], delta=delta)


def _diff_against_base(workdir: Path, base: str) -> list[str]:
    """Feeds `plan_doc.scope_guard()`'s `diff_against_base` -- the same
    fail-closed contract as `_status_porcelain()`: an empty result on a
    failed `git diff` would read as "nothing changed against base", which
    would silently pass the very scope check this list feeds."""
    code, out, err = _shell.run(["git", "diff", "--name-only", f"{base}...HEAD"], workdir, timeout=60)
    if code != 0:
        raise GitStatusError(f"git diff --name-only {base}...HEAD failed: {(err or out).strip()[:200]}")
    return [line for line in out.splitlines() if line.strip()]


def _commits_touching(workdir: Path, base: str, rel_path: str, ref: str = "HEAD") -> list[str]:
    """Every commit in `base..ref` that touches `rel_path`. `ref` is a
    parameter for the same reason `_is_tracked()`'s is: the caller used to
    guarantee it by standing on the branch this walks from, and is about to
    stop. A `ref` that does not exist makes the underlying `git log` fail,
    which reports nothing on stdout -- read here as an empty commit list,
    not a reason to raise, matching what a real ref with no qualifying
    commit already reports."""
    _, out, _ = _shell.run(
        ["git", "log", "--format=%H", f"{base}..{ref}", "--", rel_path], workdir, timeout=60,
    )
    return [line.strip() for line in out.splitlines() if line.strip()]


def _working_tree_changed(workdir: Path, rel_path: str, ref: str = "HEAD") -> bool:
    """Whether the operator's on-disk copy of `rel_path` differs from
    `ref`'s own content for it -- [key: resume-state-basis], decided (i):
    the ship branch is where a previous run left the document, so a resume
    judges "changed since" against THAT ref, not against `git status
    --porcelain` for whatever the caller happens to have checked out (what
    this replaces). `ref` is a parameter for the same reason
    `_is_tracked()`'s and `_commits_touching()`'s are: the caller used to
    guarantee it by standing on the branch, and is about to stop.

    `ref` lacking the path at all is the ordinary "not shipped there yet"
    case `_is_tracked()` already names, not a failure -- reported as a
    difference (`True`) rather than raised. A `git hash-object` failure on
    a file that IS on disk is a real failure, and keeps this module's "a
    failed git read is never `False`" rule: it raises rather than silently
    reporting a clean tree. The presence probe keeps that same rule by
    reading `git ls-tree` (exit code distinguishes "not in that tree" from
    a genuine failure) rather than `git rev-parse --verify --quiet
    {ref}:{rel_path}` (whose nonzero exit means both), and raises on the
    probe's nonzero exit rather than folding it into "absent". `rev-parse`
    itself has its exit code discarded, so a failure there after `ls-tree`
    reported the path present leaves `ref_hash` empty and this returns
    `True` -- a failed read is still never read as `False`, but that one
    particular failure is absorbed into "changed" rather than raised.
    """
    full = Path(workdir) / rel_path
    disk_present = full.is_file()
    ls_code, ls_out, ls_err = _shell.run(
        ["git", "ls-tree", "--name-only", ref, "--", rel_path], workdir, timeout=30,
    )
    if ls_code != 0:
        raise GitStatusError(f"git ls-tree {ref} -- {rel_path} failed: {(ls_err or ls_out).strip()[:200]}")
    ref_present = bool(ls_out.strip())
    ref_hash = ""
    if ref_present:
        _, ref_hash, _ = _shell.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}:{rel_path}"], workdir, timeout=30,
        )
    if disk_present != ref_present:
        return True
    if not disk_present:
        return False
    code, disk_hash, err = _shell.run(["git", "hash-object", rel_path], workdir, timeout=30)
    if code != 0:
        raise GitStatusError(f"git hash-object {rel_path} failed: {(err or disk_hash).strip()[:200]}")
    return disk_hash.strip() != ref_hash.strip()


def _committed_file_names(workdir: Path) -> list[str]:
    """The paths `HEAD`'s own commit introduced -- `git show --name-only`,
    stripped of its commit-message header. What the assignment's own
    post-commit check verifies against: exactly the ship-set, nothing else.

    Decoded through `plan_doc._unquote_porcelain()` like every other git
    listing this module reads: `git show --name-only` C-quotes a non-ASCII
    path the same way `git status --porcelain`/`git diff --name-only` do
    (`core.quotePath`), so a plan file with, say, a Korean name would
    otherwise never compare equal to `ship_set_path` and trip the "commit
    carried more than the ship-set" refusal on a commit that is, in fact,
    exactly the ship-set."""
    _, out, _ = _shell.run(["git", "show", "--name-only", "--pretty=format:", "HEAD"], workdir, timeout=30)
    return [plan_doc._unquote_porcelain(line.strip()) for line in out.splitlines() if line.strip()]


def _head_sha(workdir: Path) -> str:
    _, out, _ = _shell.run(["git", "rev-parse", "HEAD"], workdir, timeout=30)
    return out.strip()


def _pr_head_branch(workdir: Path, pr_url: str) -> tuple[str | None, str]:
    code, out, err = _shell.run(["gh", "pr", "view", pr_url, "--json", "headRefName"], workdir, timeout=30, retries=2)
    if code != 0:
        return None, f"gh pr view failed: {err.strip()[:200]}"
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None, f"gh pr view returned unparsable output: {out.strip()[:200]!r}"
    head = data.get("headRefName")
    return (head, "") if head else (None, "gh pr view returned no headRefName")


def _merge_commit_sha(workdir: Path, pr_url: str) -> str | None:
    """The squash commit `gh pr merge` produced, read back from the PR
    itself rather than from the local checkout. The base tip after
    `_cleanup_after_merge()` would be the same commit only while nothing
    else has landed since, and that cleanup is allowed to fail outright --
    its failure is a warning, not a failure -- so the checkout is not a
    source this can be derived from at all.

    `None` when the read fails: the merge has already happened by the time
    this runs, so an unreadable SHA leaves the field empty and never turns
    a merged run into a failed one."""
    code, out, _ = _shell.run(["gh", "pr", "view", pr_url, "--json", "mergeCommit"], workdir, timeout=30, retries=2)
    if code != 0:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    return (data.get("mergeCommit") or {}).get("oid") or None


def _take_over_branch(workdir: Path, head: str) -> tuple[bool, str]:
    """Move the checkout onto `head`, never by pushing at it -- see the
    plan's own "Take over an existing PR" item. A fetch that lands the
    branch locally under its own name, then a plain checkout.

    `git fetch origin <head>:<head>` refuses a non-fast-forward update when
    a LOCAL branch named `head` already exists and has diverged (an earlier
    run that committed locally under a different ledger identity, or a
    manual checkout) -- a diverged local branch can carry real, unpushed
    work, and force-resetting it to match the remote would silently discard
    that work. This module's own "never read a failure as nothing changed"
    contract (see the module docstring) applies just as much to a diverged
    branch: it must never be read as safely disposable. Refusing outright
    here -- rather than the force-reset an earlier fix attempted -- is
    correct even though it leaves nothing to resume from automatically; the
    divergence needs a human decision, not a silent overwrite.
    """
    code, out, err = _shell.run(["git", "fetch", "origin", f"{head}:{head}"], workdir, timeout=120, retries=2)
    if code != 0:
        reason = f"git fetch origin {head}:{head} failed: {(err or out).strip()[:200]}"
        if _branch_exists_locally(workdir, head):
            return False, f"local branch {head!r} has diverged from the PR's remote head -- refusing to force-move it ({reason})"
        return False, reason
    code, out, err = _shell.run(["git", "checkout", head], workdir, timeout=30)
    if code != 0:
        return False, f"git checkout {head} failed: {(err or out).strip()[:200]}"
    return True, "checked out PR head"


def _create_branch(workdir: Path, branch: str) -> tuple[bool, str]:
    code, out, err = _shell.run(["git", "checkout", "-b", branch], workdir, timeout=30)
    if code != 0:
        return False, f"git checkout -b {branch} failed: {(err or out).strip()[:200]}"
    return True, "branch created"


def _stage_and_commit(workdir: Path, rel_path: str, subject: str) -> tuple[bool, str]:
    code, out, err = _shell.run(["git", "add", "--", rel_path], workdir, timeout=30)
    if code != 0:
        return False, f"git add failed: {(err or out).strip()[:200]}"
    code, out, err = _shell.run(["git", "commit", "-m", subject], workdir, timeout=30)
    if code != 0:
        return False, f"git commit failed: {(err or out).strip()[:200]}"
    return True, "committed"


def _fetch_base(workdir: Path, base: str) -> tuple[bool, str]:
    """Fetch `base`'s remote before the up-to-date gate's first read.

    `final_phase.is_up_to_date()` runs `git merge-base --is-ancestor base
    HEAD` against whatever the local `base` ref (e.g. `origin/main`) last
    fetched -- it does not fetch itself. `run_final_stage()`'s own first
    gate read is always preceded by a `run_sync_cycle()` -> `sync_main()`
    call earlier in that function, which fetches as a side effect; this
    driver's up-to-date loop has no such earlier call, so without this its
    very first `fresh` read could compare against a local ref that is
    stale relative to the real remote -- reporting fresh (and merging) on a
    branch that is not actually caught up. Later rounds of the loop stay
    correct on their own: a not-fresh read runs `sync_main()`, which fetches
    again before merging.
    """
    remote = base.split("/", 1)[0] if "/" in base else "origin"
    code, out, err = _shell.run(["git", "fetch", remote], workdir, timeout=120, retries=2)
    if code != 0:
        return False, f"git fetch {remote} failed: {(err or out).strip()[:200]}"
    return True, "fetched"


def _push_branch(workdir: Path, branch: str) -> tuple[bool, str]:
    """Push `HEAD` to `branch` on origin, explicitly -- never left for
    `final_phase.create_pr()` to do on this driver's behalf.

    `create_pr()` only pushes on its own "no existing PR, no known ledger
    URL" path -- it returns straight from `existing_pr_url()`/`known_pr_url`
    without pushing anything whenever either is truthy. That is exactly the
    taken-over-branch path (an existing PR found via `find_duplicate_pr()`
    or the ledger): the commit `_stage_and_commit()` just made on top of
    that branch would otherwise never reach the remote at all, leaving the
    PR's actual head stale while this driver believes it shipped. Pushing
    here, right after the commit and before `create_pr()` is ever called,
    closes that gap regardless of which path `create_pr()` takes.
    """
    code, out, err = _shell.run(["git", "push", "-u", "origin", f"HEAD:{branch}"], workdir, timeout=180, retries=2)
    if code != 0:
        return False, f"git push failed: {(err or out).strip()[:200]}"
    return True, "pushed"


def _remote_branch_head(workdir: Path, branch: str) -> str | None:
    """`origin`'s own sha for `branch`, or `None` when it cannot be read.

    Read live from `git ls-remote`, never from a remote-tracking ref: the
    pre-merge gate asks this to tell an "Everything up-to-date" push apart
    from one that actually moved the remote (and so raised a `pull_request`
    event), while `_orphaned_push_reason()` asks a different question of
    the same read -- does `branch` exist on `origin` at all -- and a stale
    `refs/remotes/origin/*` would answer either question wrong.
    """
    code, out, _ = _shell.run(["git", "ls-remote", "origin", branch], workdir, timeout=60, retries=2)
    if code != 0 or not out.strip():
        return None
    return out.split()[0]


def _open_pr_for_head(workdir: Path, branch: str) -> tuple[str | None, str]:
    """Does an open PR already own `branch` on `origin` -- `gh pr list
    --head`, scoped to the exact branch rather than a title.

    `gh_pr.find_duplicate_pr()` cannot answer this: it matches on TITLE, and
    on a failed `gh pr list` it returns `(None, None)` -- a negative answer
    indistinguishable from "no duplicate exists". `final_phase.existing_pr_url()`
    asks the same branch-scoped question but of the CHECKED-OUT branch only,
    not one this can pass in, and it too collapses a failed `gh pr view` into
    `None` -- the same "query failed reads as no PR" mode this gate exists to
    refuse. `_orphaned_push_reason()` below needs the opposite guarantee, so
    this returns `(value, reason)` like `_pr_head_branch()` does for its own
    `gh` read: a non-empty `reason` means the query itself failed and must
    never be read as "no PR owns this branch". `(None, "")` is that negative
    answer, positively confirmed; `(url, "")` is an owning PR found.

    Every item is inspected, not just the first: two open PRs can share one
    head branch (different bases), and a first entry with no `url` must not
    suppress a later entry that answers the question.
    """
    code, out, err = _shell.run(
        ["gh", "pr", "list", "--state", "open", "--head", branch, "--json", "url"],
        workdir, timeout=60, retries=2,
    )
    if code != 0:
        return None, f"gh pr list failed: {(err or out).strip()[:200]}"
    try:
        items = json.loads(out)
    except json.JSONDecodeError:
        return None, f"gh pr list returned unparsable output: {out.strip()[:200]!r}"
    if not items:
        return None, ""
    try:
        urls = [item.get("url") for item in items]
    except (AttributeError, TypeError):
        return None, f"gh pr list returned unparsable output: {out.strip()[:200]!r}"
    for url in urls:
        if url:
            return url, ""
    return None, "gh pr list returned a PR with no url"


# git's own text for a push refused because `branch` already points to a
# commit on `origin` this checkout's `HEAD` is not a descendant of -- the
# one shape `_orphaned_push_reason()` may read as "orphaned branch" rather
# than a bare push failure. Both markers cover the same refusal: "(non-fast-
# forward)" is what the same checkout that pushed the branch prints, while
# "(fetch first)" is what a checkout whose remote-tracking ref predates the
# push prints instead -- a fresh clone, or a second machine re-running the
# same interrupted plan. Matched case-insensitively against `_push_branch()`'s
# own stderr, the same best-effort tradeoff `final_phase.MERGE_RACE_MARKERS`
# documents: a push refused for this exact reason but not carrying either
# text still reports its own raw reason unchanged, which is the safe
# direction for this classifier to be wrong in.
_NON_FAST_FORWARD_PUSH_MARKERS = ("non-fast-forward", "fetch first")


def _is_non_fast_forward_push_failure(reason: str) -> bool:
    lowered = reason.lower()
    return any(marker in lowered for marker in _NON_FAST_FORWARD_PUSH_MARKERS)


def _orphaned_push_reason(workdir: Path, branch: str, push_reason: str) -> str:
    """Widen a failed PR-creating push into the orphaned-branch diagnosis --
    delete `branch` on `origin` -- only once all three of that diagnosis's
    premises are POSITIVELY confirmed. See the plan item this implements:
    an authentication or network failure collapses into the same bare
    `False` `_push_branch()` reports for a real non-fast-forward, and
    `find_duplicate_pr()`-style "query failed, so no duplicate" would call
    a branch an open PR already owns orphaned. Any premise that answers
    "could not tell" rather than "no" -- or an owning PR actually found --
    leaves `push_reason` untouched.

    The remedy names deletion only, never "open a PR on it": the local
    branch that lost this push still diverges from whatever `origin` holds,
    so a PR opened on the remote branch is not reliably adopted by a later
    run's takeover path -- and `find_duplicate_pr()` would only find it
    under this run's own PR title regardless. Deletion has no such caveat.
    """
    if not _is_non_fast_forward_push_failure(push_reason):
        return push_reason
    if _remote_branch_head(workdir, branch) is None:
        return push_reason
    owning_pr_url, open_pr_reason = _open_pr_for_head(workdir, branch)
    if open_pr_reason:
        return push_reason
    if owning_pr_url is not None:
        return (
            f"push refused, but {branch!r} is not orphaned -- open PR {owning_pr_url} "
            f"already owns it ({push_reason})"
        )
    return (
        f"push refused: {branch!r} already exists on origin with no PR owning it -- "
        f"delete it on origin (`git push origin --delete {branch}`) ({push_reason})"
    )


# Bounded retry for a `gh pr merge` rejection `final_phase.
# is_merge_race_failure()` recognizes as a GitHub-side propagation race --
# a required check still finishing when the merge was attempted, even
# though `run_gh_review()`'s own poll already reported CI green -- rather
# than a real block. `final_phase.py`'s own PR-unit driver retries the
# identical text by re-entering its round loop (re-sync, re-audit,
# re-merge); `run_ship_plan()` has no round loop of its own to re-enter
# (a single-shot tail, not `final_phase.run_final_stage()`'s multi-round
# one), so it retries the merge call itself instead.
_MERGE_RACE_RETRY_ATTEMPTS = 3
_MERGE_RACE_RETRY_DELAY_SECONDS = 20


def _squash_merge_with_race_retry(
    workdir: Path, msg: SquashMessage, *, sleep_fn=time.sleep,
) -> tuple[bool, str]:
    """`final_phase.squash_merge()`, retried while the failure classifies
    as a merge race -- see `_MERGE_RACE_RETRY_ATTEMPTS`'s own comment for
    why a retry loop, not a round re-entry.

    Bounded at `_MERGE_RACE_RETRY_ATTEMPTS`: the classifier is best-effort
    (`final_phase.is_merge_race_failure()`'s own docstring), so a
    misclassified permanent rejection must still fail within a few tries
    rather than retry forever.
    """
    merged, reason = final_phase_mod.squash_merge(workdir, msg)
    attempt = 1
    while (
        not merged and final_phase_mod.is_merge_race_failure(reason)
        and attempt < _MERGE_RACE_RETRY_ATTEMPTS
    ):
        sleep_fn(_MERGE_RACE_RETRY_DELAY_SECONDS)
        merged, reason = final_phase_mod.squash_merge(workdir, msg)
        attempt += 1
    return merged, reason


def _cleanup_after_merge(workdir: Path, *, base_branch: str, ship_branch: str) -> tuple[bool, bool, str]:
    """Return to `base_branch`, fast-forward it, then delete the ship
    branch remotely and locally, pruning a SECOND time afterwards -- the
    first pull's own prune ran before the remote ref was deleted, so a
    stale tracking ref survives it. Best-effort: a failure here is a
    warning, never a failure -- the document is already on the base branch.

    Returns `(base_synced, branch_deleted, reason)` -- two independent
    facts, not one collapsed flag: a run whose `git pull --ff-only`
    succeeded but whose later `git branch -D` failed DID sync base, and
    `ShipPlanResult.base_synced` must say so even though the cleanup as a
    whole is not fully clean."""
    code, out, err = _shell.run(["git", "checkout", base_branch], workdir, timeout=30)
    if code != 0:
        return False, False, f"git checkout {base_branch} failed: {(err or out).strip()[:200]}"
    code, out, err = _shell.run(["git", "pull", "-p", "--ff-only"], workdir, timeout=120, retries=2)
    if code != 0:
        return False, False, f"git pull --ff-only failed: {(err or out).strip()[:200]}"
    _shell.run(["git", "push", "origin", "--delete", ship_branch], workdir, timeout=60)
    code, out, err = _shell.run(["git", "branch", "-D", ship_branch], workdir, timeout=30)
    branch_deleted = code == 0
    _shell.run(["git", "fetch", "--prune"], workdir, timeout=60, retries=2)
    if not branch_deleted:
        return True, False, f"git branch -D {ship_branch} failed: {(err or out).strip()[:200]}"
    return True, True, "cleaned up"


# --- fix-role adapter ---------------------------------------------------------

def _dispatch_doc_fix(
    *, workdir: Path, prompt: str, model: ResolvedModel, group: run_artifacts.DispatchGroup,
):
    """The real dispatch this adapter uses by default -- a `"doc"`-kind
    dispatch through `reasona.agent.dispatch` directly, NOT through
    `pr_cycle.run_role()`, which re-wraps a prompt based on
    `role_preamble.role_kind(role)` and that function only ever produces
    `"dev"` or `"review"`, never `"doc"` (see `role_preamble.role_kind()`'s
    own docstring). `prompt` here is already `role_preamble.prefix(...,
    "doc")`-wrapped by the caller, matching how `reasona.plan.roles`
    builds every `"doc"`-kind prompt this project dispatches.

    `group` is the caller's own `run_artifacts.build_group()` result
    (`_build_fix_role_adapter()`'s own adapter closure), taken as ONE
    object rather than three separate paths -- deriving `log_path` from
    `group.out`'s own name used to risk silently collapsing the two onto
    one path the moment a caller passed a name that did not end in
    `.raw.txt`; taking the whole group removes that risk instead of
    guarding against it here. It is also the only thing that names a
    directory now: `build_group()` always places the three artifacts in
    one `rundir`, so `group.log.parent` is that directory by convention,
    with no separate `rundir` to disagree with it, and no `cycle` either --
    the number is already spelled in the stem the caller built the group
    from.

    **`group.out` is populated here, from the dispatch's own log -- not
    written by the role itself.** Same reasoning as `pr_cycle.
    run_role()`'s own switch away from a role-written file-handoff (see
    `pr_cycle._build_role_description()`'s own docstring): `gh_review.py`
    reads this file's content to parse `DEFERRED:` bullets
    (`_parse_deferred_bullets()`), and a role revising its own account
    across several `Write` calls to one file can have a LATER write
    silently drop content only an EARLIER write had. `provider.
    extract_result()` -- the same mechanism `pr_cycle.run_role()` now uses
    for every role -- pulls the CLI's own terminal answer instead, so
    there is no separate, re-writable artifact for that to happen to.
    """
    from reasona.agent import dispatch as agent_dispatch
    from reasona.pr_cycle import _provider_or_none

    raw_output_path, log_path, prompt_path = group.out, group.log, group.prompt
    log_path.parent.mkdir(parents=True, exist_ok=True)
    run_artifacts.rotate(*group.paths())
    dev_limits = config_file.resolve_limits(
        config_file.SHIP_PLAN, project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
    )
    # `agent_dispatch.role_dispatch_timeout()` only grants the longer
    # `dev_dispatch_timeout_s` budget to `role_preamble.DEV_ROLES` (just
    # `{"backend"}`) -- `"doc"` falls through to the shorter
    # `review_dispatch_timeout_s` bucket by default even though this is a
    # dev-shaped edit dispatch, not a review. Passed explicitly here so a
    # doc fix gets the same budget `"backend"` would.
    result = agent_dispatch.run_role(
        role="doc", prompt=prompt, model=model, workdir=workdir, log_path=log_path,
        prompt_path=prompt_path, limits=dev_limits,
        timeout=dev_limits["dev_dispatch_timeout_s"],
    )
    # `provider is None`: an adapter nobody registered (a test double) --
    # nothing here to extract from, so `raw_output_path` is left exactly
    # as `agent_dispatch.run_role()`/a test's own `run_process_fn` left
    # it, the same fallback `pr_cycle.run_role()` applies for the identical
    # reason. An empty extraction also leaves it unwritten -- the caller's
    # own `raw_output_path.is_file()` check is what decides "produced no
    # output", and writing an empty file there would make that check pass
    # on nothing, the same "no output" case read as if it were not one.
    provider = _provider_or_none(model.adapter)
    if provider is not None and log_path.is_file():
        text = provider.extract_result(log_path.read_text(encoding="utf-8", errors="replace")).strip()
        if text:
            raw_output_path.write_text(text, encoding="utf-8")
    return result


def _dispatch_failed(dispatch_result) -> bool:
    """Whether `dispatch_result` (whatever `dispatch_fn` returned -- a real
    `agent_dispatch.DispatchResult` by default, a test double otherwise)
    reports its OWN failure, independent of whether it left a raw-output
    file behind. Prefers the real `.ok` property (`returncode == 0`) when
    present; falls back to a bare `.returncode` for a double that supplies
    one without `.ok`, and treats an object with NEITHER as successful --
    the same "assume the defaults" reasoning `pr_cycle._provider_or_none()`
    already applies to an unregistered adapter."""
    ok = getattr(dispatch_result, "ok", None)
    if ok is not None:
        return not ok
    return getattr(dispatch_result, "returncode", 0) != 0


#: The literal opening sentence `gh_review.run_gh_review()`'s own
#: BACKLOG-ONLY cycle prompt begins with (its `status == "terminal"` branch,
#: dispatched only once every gating signal -- CI, compliance, bugbot -- has
#: already passed, to try closing a standing `deferred_notes` backlog). The
#: ACTIONABLE-cycle branch never produces this exact sentence: it always
#: concatenates at least one CI/compliance/bugbot fix prompt alongside its
#: own, differently-worded backlog notice, since `status == "actionable"`
#: requires one of those three to be failing. `run_gh_review()` calls
#: `run_role_fn` with `prompt` as a plain string and no separate flag naming
#: which kind of cycle this is -- matching this exact wording is the only
#: signal available to this adapter without widening `run_role_fn`'s shared
#: signature (used by `pr_cycle.run_role()` too) past what this PR's own
#: document-ship path needs.
_BACKLOG_ONLY_PROMPT_PREFIX = "Every gating signal on this PR (CI, compliance, bugbot) has already passed."


def _build_fix_role_adapter(
    *, plan_file: str, ship_set: frozenset[str], baseline: dict[str, str | None],
    dispatch_fn=_dispatch_doc_fix, watch_pass: int = 1,
):
    """Builds the callable `run_ship_plan()` passes to
    `gh_review.run_gh_review(run_role_fn=...)`. `run_gh_review()`'s own
    `_dispatch_fix_and_push()` calls this with a fixed `role="backend"` and
    pushes `HEAD` unconditionally right after -- the adapter ignores that
    role name ([key: fix-role], decided: `"doc"`), builds a `"doc"`-kind
    prompt, scopes the dispatch to `ship_set`, commits the edit itself (the
    `"doc"` kind is forbidden to run `git` at all), and either returns a
    productive `pr_cycle.RoleRunResult` or raises `FixHalted` -- see that
    exception's own docstring for why raising, not the return value, is
    what has to stop the push.

    `watch_pass` distinguishes ONE call to this function from another --
    `run_gh_review()` restarts its own cycle counter at 1 on every call, and
    `run_ship_plan()` calls it more than once (the initial watch, and again
    after every up-to-date-gate round that syncs `base` in and pushes a new
    commit): without this, a re-watch's cycle-1 dispatch would silently
    overwrite the FIRST watch's own cycle-1 raw output/log, the only record
    of what that earlier dispatch actually did. The caller builds a fresh
    adapter (this function is cheap -- a closure, no I/O) for each watch
    pass rather than mutating shared state inside one long-lived adapter.
    """
    ship_set_path = next(iter(ship_set))

    def _adapter(*, workdir, role, title, prompt, model, rundir, cycle, **_ignored):
        del role, title  # gh_review always passes "backend" -- the fix-role kind is fixed to "doc"
        workdir = Path(workdir)
        rundir = Path(rundir).resolve()
        group = run_artifacts.build_group(
            run_artifacts.DispatchDescriptor(
                rundir=rundir, phase="ship", scope=f"w{watch_pass}", cycle=f"c{cycle}", kind="dev",
                model=f"{model.adapter}:{model.model}:{model.effort}",
            ),
        )
        raw_output_path = group.out
        pre_plan_hash = _hash_paths(workdir, [ship_set_path])[ship_set_path]
        is_backlog_only_cycle = prompt.startswith(_BACKLOG_ONLY_PROMPT_PREFIX)

        wrapped = role_preamble.prefix(
            f"{prompt}\n\nEdit only `{plan_file}` -- no other file. When you are "
            "completely done, give your ENTIRE output above (the markdown "
            "report, plus one `FIXED:`/`DEFERRED:` line per item as "
            "instructed) directly as your final answer -- do not write it "
            "to a file, say it as your response text -- then stop.\n\n"
            "Note on the STAY IN THE WORKTREE rule above: this dispatch has "
            "no per-unit worktree to isolate it -- the path you were given "
            "IS the target repository's own checkout (see this project's "
            "own docs/ARCHITECTURE.md, ship-plan section), so editing "
            f"`{plan_file}` inside it is the assignment, not a violation of "
            "that rule.",
            "doc",
        )
        dispatch_result = dispatch_fn(workdir=workdir, prompt=wrapped, model=model, group=group)

        if not raw_output_path.is_file():
            failed = RoleRunResult(
                role="doc", cycle=cycle,
                review_result=ReviewResult(role_status=RoleStatus.ERROR),
                raw_output_path=raw_output_path,
                error_detail=f"doc fix role produced no output (exit={getattr(dispatch_result, 'returncode', None)})",
            )
            raise FixHalted("fix-role dispatch produced no output", failed)

        # A dispatch can leave a raw-output file behind -- a stale one from
        # an earlier cycle this call never got to unlink, or a partial write
        # before it crashed -- and still report its own failure. Trusting
        # the file's mere presence would read that as a productive cycle;
        # this is the "role failed" halt the plan's own item names alongside
        # "changed nothing" and "wrote outside the ship-set".
        if _dispatch_failed(dispatch_result):
            failed = RoleRunResult(
                role="doc", cycle=cycle,
                review_result=ReviewResult(role_status=RoleStatus.ERROR),
                raw_output_path=raw_output_path,
                error_detail=f"doc fix role dispatch failed despite producing output (exit={getattr(dispatch_result, 'returncode', None)})",
            )
            raise FixHalted("fix-role dispatch failed", failed)

        # Any delta member at all -- regardless of extension -- is out of
        # bounds here. Unlike `scope_guard()`'s own ship-set-delta half
        # (non-markdown only), a markdown SIBLING rewritten or deleted by
        # this dispatch is exactly the case this check exists for; see
        # `_delta()`'s own docstring.
        outside = _delta(workdir, baseline=baseline, ship_set=ship_set)
        result = RoleRunResult(
            role="doc", cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=raw_output_path,
        )
        if outside:
            raise FixHalted(
                f"fix-role dispatch wrote outside the ship-set: {sorted(outside)}", result,
            )

        post_plan_hash = _hash_paths(workdir, [ship_set_path])[ship_set_path]
        # A fix-role dispatch that DELETES the ship-set file (rather than
        # editing it) is inside the ship-set, so `outside` above never flags
        # it -- and `None != pre_plan_hash` would otherwise read as a
        # productive edit, reaching `_stage_and_commit()` below and
        # committing the deletion of the very document this driver ships.
        if post_plan_hash is None:
            raise FixHalted("fix-role dispatch deleted the ship-set file", result)
        if post_plan_hash == pre_plan_hash:
            if is_backlog_only_cycle:
                # A BACKLOG-ONLY cycle's own items are non-blocking by
                # definition (see `gh_review._dispatch_fix_and_push()`'s own
                # docstring) -- "nothing fit at this low risk" is a
                # legitimate outcome here, not a failure. `_stage_and_commit()`
                # below would itself fail on an unchanged file ("nothing to
                # commit"), so this returns straight away rather than
                # reaching it.
                return result
            raise FixHalted(
                "fix-role dispatch changed nothing -- this role may only edit "
                f"`{plan_file}`, so a failing check about anything else (a branch-name "
                "or PR-metadata rule, a workflow unrelated to the document) cannot be "
                "repaired from here; read the PR's own failing checks",
                result,
            )

        commit_ok, commit_reason = _stage_and_commit(
            workdir, ship_set_path, f"docs: address review findings (cycle {cycle})",
        )
        if not commit_ok:
            raise FixHalted(f"fix-role dispatch could not be committed: {commit_reason}", result)
        # Same post-commit check `run_ship_plan()`'s own `_stage_and_commit()`
        # call runs right after the commit -- "confirm ... that only that one
        # file went in, and if more did, fail out". This is the fix-role
        # adapter's OWN commit, on a different code path with no shared
        # caller, so it needs the same check made here rather than assumed
        # from the other call site.
        committed_paths = _committed_file_names(workdir)
        if committed_paths != [ship_set_path]:
            raise FixHalted(f"fix-role commit carried more than the ship-set: {committed_paths}", result)
        return result

    return _adapter


# --- terminal branch rule ------------------------------------------------------

def _restore_terminal_branch(workdir: Path, *, starting_branch: str | None, base_branch: str) -> tuple[str | None, str]:
    """On every path OTHER than a successful merge, end on the branch this
    command started on when it still exists, else on `base_branch` -- and
    say which happened. Never called on the merged path: `_cleanup_after_merge()`
    already left the checkout on `base_branch` by the time this would run.

    Reports the branch actually reached, re-read from the checkout AFTER
    each attempted `git checkout` -- never the branch this function merely
    intended to reach. A checkout blocked by a dirty tree (or any other
    failure) would otherwise report success on a name the checkout never
    landed on, which is the one thing the terminal branch rule exists to
    make knowable."""
    current = _current_branch(workdir)
    if current == starting_branch:
        return starting_branch, "already there"
    if starting_branch and _branch_exists_locally(workdir, starting_branch):
        _shell.run(["git", "checkout", starting_branch], workdir, timeout=30)
        return _current_branch(workdir), "starting branch"
    _shell.run(["git", "checkout", base_branch], workdir, timeout=30)
    return _current_branch(workdir), "starting branch no longer exists -- base"


# --- main entry point ----------------------------------------------------------

def run_ship_plan(
    *,
    plan_file: str,
    workdir: str | Path,
    base: str = "origin/main",
    merge: bool = True,
    gh_review_max_wait_seconds: int | None = None,
    resolved: dict[str, ResolvedModel] | None = None,
    dev_flag: str | None = None,
    restart: bool = False,
) -> ShipPlanResult:
    workdir = Path(workdir).resolve()
    base_branch = base.split("/", 1)[1] if "/" in base else base
    plan_name = Path(plan_file).stem

    if resolved is None:
        from reasona.model_config import resolve_all

        resolved = resolve_all(workdir=workdir, flags={"dev": dev_flag} if dev_flag else {})

    # Read by `_fail()` below, set once `context` is known (right after
    # preflight passes) -- so a rejection reached AFTER that point (a
    # scope-guard or PR/issue failure, say) still reports the plan's own
    # unit count and open-decision count instead of leaving both at the
    # dataclass default of `0`, which reads as "the document had no units"
    # rather than "this failure happened before units were ever known".
    unit_count = 0
    undecided_count = 0

    def _fail(reason: str, **kw) -> ShipPlanResult:
        kw.setdefault("unit_count", unit_count)
        kw.setdefault("undecided_count", undecided_count)
        return ShipPlanResult(plan_path=plan_file, passed=False, reason=reason, **kw)

    starting_branch = _current_branch(workdir)

    def _terminal(outcome: ShipPlanResult) -> ShipPlanResult:
        restored, rule = _restore_terminal_branch(workdir, starting_branch=starting_branch, base_branch=base_branch)
        outcome.restored_branch, outcome.restore_rule = restored, rule
        return outcome

    # `_baseline_fingerprints()` fails closed with a `RuntimeError` on a
    # nonzero `git status` exit (see `_status_porcelain()`'s own docstring)
    # -- correct for the scope checks that read it, but this function's own
    # contract is to always RETURN a `ShipPlanResult`, never raise. Contained
    # here, at the driver, the same way the two `_scope_violations()` calls
    # and the fix-role adapter's `gh_review.run_gh_review()` calls below are.
    try:
        baseline = _baseline_fingerprints(workdir)
    except RuntimeError as exc:
        return _terminal(_fail(f"could not read baseline git status: {exc}"))

    # --- ledger read + branch restore, before the plan file is read at all -
    # `--restart` drops the ledger HERE, above the first read of it. It used
    # to run seventy lines further down, next to the issue/PR reads, which
    # meant a restart still checked out the branch the ledger recorded --
    # and failed outright when that checkout could not proceed. The whole
    # point of the flag is that this run resolves its branch, issue and PR
    # from scratch, so nothing it drops may have been consumed already.
    #
    # Nothing on GitHub is touched: the issue and PR the ledger named stay
    # exactly where they are for a human to close or reopen.
    if restart:
        ledger.clear(workdir, plan_name, [STAGE_NAME])
    progress = ledger.load_progress(workdir, plan_name, STAGE_NAME) or {}
    ship_branch_from_ledger: str | None = progress.get("ship_branch")
    if ship_branch_from_ledger:
        if _branch_exists_locally(workdir, ship_branch_from_ledger):
            code, out, err = _shell.run(["git", "checkout", ship_branch_from_ledger], workdir, timeout=30)
            if code != 0:
                return _terminal(_fail(
                    f"could not check out recorded ship branch {ship_branch_from_ledger!r}: "
                    f"{(err or out).strip()[:200]}"
                ))
        else:
            console.report(STAGE_NAME, f"recorded ship branch {ship_branch_from_ledger!r} no longer exists -- starting fresh")
            ship_branch_from_ledger = None

    # The ref every state read below is taken against -- [key: resume-state-basis].
    # The recorded ship branch when the ledger names one and it still exists
    # locally (verified just above, which is also what checked the worktree
    # out onto it), `HEAD` otherwise. `HEAD` and this branch name the same
    # commit right now because of that checkout, but the three reads below
    # take it as an explicit ref rather than relying on that coincidence.
    ref = ship_branch_from_ledger or "HEAD"

    # --- preflight ------------------------------------------------------------
    ship_set_path = plan_doc._ship_set_path(plan_file, workdir)
    try:
        tracked = _is_tracked(workdir, ship_set_path, ref)
    except RuntimeError as exc:
        return _terminal(_fail(f"could not read git tree state for {ship_set_path!r}: {exc}"))
    try:
        working_tree_changed = _working_tree_changed(workdir, ship_set_path, ref)
    except RuntimeError as exc:
        return _terminal(_fail(f"could not read working tree state for {ship_set_path!r}: {exc}"))
    try:
        diff_against_base = _diff_against_base(workdir, base)
    except RuntimeError as exc:
        return _terminal(_fail(f"could not read git diff against {base!r}: {exc}"))
    commits_ahead = _commits_touching(workdir, base, ship_set_path, ref)
    branch_now = _current_branch(workdir)

    result = plan_doc.preflight(
        plan_file=plan_file, repo_root=workdir, tracked=tracked,
        working_tree_changed=working_tree_changed, commits_ahead=commits_ahead, branch=branch_now,
    )
    if not result.passed:
        return _terminal(_fail(result.reason, state=result.state.value if result.state else None))

    # `PlanDocResult` types `state` and `context` optional for its REJECTION
    # shape (`_rejected()` builds several of them with neither), so a passing
    # result carries both by contract but not by type. Bound once here, right
    # after the one branch that proves the result passed, rather than
    # dereferenced unchecked at each of the eighteen places below.
    if result.state is None or result.context is None:
        return _terminal(_fail("preflight passed without a document state or a body context"))
    doc_state = result.state.value
    context = result.context
    unit_count, undecided_count = len(context.units), context.open_decision_undecided
    body = plan_doc_body.build(context, issue_num=0)  # issue number unknown yet; rebuilt once known below

    # --- start-up scope check --------------------------------------------------
    try:
        violations = _scope_violations(
            workdir, baseline=baseline, ship_set=result.ship_set, diff_against_base=diff_against_base,
        )
    except RuntimeError as exc:
        return _terminal(_fail(f"could not read git status for the start-up scope check: {exc}", state=doc_state))
    if violations:
        return _terminal(_fail(f"scope guard: {'; '.join(violations)}", state=doc_state))

    # --- remaining reads, before any creation ----------------------------------
    known_issue = ledger.known_issue_number(workdir, plan_name, STAGE_NAME)
    known_pr_url = ledger.known_pr_url(workdir, plan_name, STAGE_NAME)

    pr_url = known_pr_url
    if pr_url is None:
        _dup_num, dup_url = gh_pr_mod.find_duplicate_pr(workdir, title=body.pr_title, plan_name=plan_name)
        if dup_url:
            pr_url = dup_url


    # --- branch: take over an existing PR, or create a new one -----------------
    branch_created: bool | None
    if pr_url is not None:
        head, head_reason = _pr_head_branch(workdir, pr_url)
        if head is None:
            return _terminal(_fail(f"could not read PR head branch: {head_reason}", state=doc_state))
        if _current_branch(workdir) != head:
            ok, reason = _take_over_branch(workdir, head)
            if not ok:
                return _terminal(_fail(f"could not take over PR head {head!r}: {reason}", state=doc_state))
        branch = head
        branch_created = False
    elif ship_branch_from_ledger:
        branch = ship_branch_from_ledger
        branch_created = False
    else:
        # A WORKING name only. The issue that supplies the real one does not
        # exist yet (it is created after the commit's scope guard passes, so
        # a run that aborts locally leaves nothing on GitHub), and the rename
        # right after that block replaces this before anything is pushed.
        # Named for the driver rather than the document so an operator who
        # finds one left behind by an interrupted run knows what made it.
        branch = f"{WORKING_BRANCH_PREFIX}{plan_name}"
        # Branch creation is not the only possibility here: a same-named
        # local branch can outlive its own ledger entry (a prior run that
        # got as far as `_create_branch()` but never reached
        # `ledger.save_progress()`, or a manual checkout) -- `git checkout
        # -b` on a name that already exists fails outright rather than
        # picking the branch back up.
        if _branch_exists_locally(workdir, branch):
            code, out, err = _shell.run(["git", "checkout", branch], workdir, timeout=30)
            if code != 0:
                return _terminal(_fail(
                    f"could not check out existing local branch {branch!r}: {(err or out).strip()[:200]}",
                    state=doc_state,
                ))
            branch_created = False
        else:
            ok, reason = _create_branch(workdir, branch)
            if not ok:
                return _terminal(_fail(f"could not create branch {branch!r}: {reason}", state=doc_state))
            branch_created = True

    def _identity_violation(step: str) -> str | None:
        """`ship_plan`'s own equivalent of `run_final_stage()`'s identity
        invariant: `final_phase.create_pr()` and `gh_review.run_gh_review()`
        both push `HEAD`, and `final_phase.squash_merge()` runs `gh pr merge`
        with no PR selector -- all three act on the CURRENT checkout, so a
        mismatch here would push to, or merge, the wrong PR. Checked
        immediately before each."""
        current = _current_branch(workdir)
        if current == branch:
            return None
        return f"checked-out branch {current!r} drifted from the PR's head branch {branch!r} before {step}"

    ledger.save_progress(workdir, plan_name, STAGE_NAME, {"ship_branch": branch})

    # --- stage + commit, skipped when resuming from `committed` ----------------
    if doc_state != "committed":
        ok, reason = _stage_and_commit(workdir, ship_set_path, body.pr_title)
        if not ok:
            return _terminal(_fail(reason, state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch))
        committed_paths = _committed_file_names(workdir)
        if committed_paths != [ship_set_path]:
            return _terminal(_fail(
                f"commit carried more than the ship-set: {committed_paths}",
                state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
            ))

    # Re-checked regardless of whether THIS run performed the commit above --
    # taking over an EXISTING PR's head branch (the branch-resolution block
    # above) can land the checkout on a DIFFERENT branch than the one the
    # start-up scope check ran against, whose content that earlier check
    # never saw. Cheap when nothing changed: a fresh `_diff_against_base()`
    # against the same branch just re-derives what the start-up check
    # already found clean.
    try:
        post_commit_violations = _scope_violations(
            workdir, baseline=baseline, ship_set=result.ship_set, diff_against_base=_diff_against_base(workdir, base),
        )
    except RuntimeError as exc:
        return _terminal(_fail(
            f"could not read git status for the post-commit scope check: {exc}",
            state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
        ))
    if post_commit_violations:
        return _terminal(_fail(
            f"scope guard after commit: {'; '.join(post_commit_violations)}",
            state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
        ))

    # --- issue -------------------------------------------------------------------
    # Deliberately AFTER the commit and its scope guard: this driver creates
    # nothing on GitHub until the local work is verified clean
    # (`test_a_commit_carrying_a_second_path_fails_before_the_issue_and_the_pr`
    # pins that). The branch below therefore cannot be named from the issue
    # number at creation time, which is what the rename right after this
    # block is for -- `/gh-pr` SKILL.md §6's own second arm.
    if known_issue is not None:
        issue_num = known_issue
    else:
        # `--restart` drops the ledger, which is the only record that an
        # issue exists -- so without this check restarting a run whose PR
        # guard correctly re-adopts its own PR still opens a SECOND issue,
        # and the re-adopted PR's body is rewritten to close that new one.
        dup_issue, _dup_url = gh_pr_mod.find_duplicate_issue(
            workdir, title=body.issue_title,
            identity=gh_pr_mod.title_identity("docs", context.subject),
        )
        if dup_issue is not None:
            issue_num, issue_reason = dup_issue, "issue already open"
        else:
            issue_num, issue_reason = gh_pr_mod.create_issue(workdir, title=body.issue_title, body=body.issue_body)
        if issue_num is None:
            return _terminal(_fail(issue_reason, state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch))
        ledger.mark_issue_created(workdir, plan_name, STAGE_NAME, issue_num)

    body = plan_doc_body.build(context, issue_num=issue_num)  # `Closes #N` needs the real issue number

    # --- branch rename: the legal name, now that the number exists ---------------
    # Target repositories enforce the `issue/<N>-<slug>` shape in CI (a
    # `check-branch-name` workflow), and a PR opened on any other name cannot
    # be repaired: the fix role `gh-review` dispatches may only edit the plan
    # document, never the branch it sits on. Nothing has been pushed yet --
    # the first push is the PR creation below -- so the working name never
    # reaches the remote and this rename cannot close anything.
    #
    # Skipped outright when a PR already exists. Renaming a PR's head branch
    # CLOSES that PR on GitHub, which is the one way this could destroy work.
    # Judged on the PREFIX, not on the whole name: `context.subject` carries
    # a document-state suffix (`PRD author` on a new document, `PRD update`
    # once one exists), so a run resumed after its issue would otherwise
    # rename an already-legal branch onto a differently-suffixed legal one
    # every time. A name that already belongs to THIS issue is left alone.
    if pr_url is None and not branch.startswith(f"issue/{issue_num}-"):
        desired = gh_pr_mod.branch_name(issue_num, context.subject)
        renamed, rename_reason = gh_pr_mod.rename_branch_for_pr(
            workdir, issue_num=issue_num, subject=context.subject,
        )
        if renamed is None:
            return _terminal(_fail(
                f"could not rename {branch!r} to {desired!r}: {rename_reason}",
                state=doc_state, branch=branch, branch_created=branch_created,
                ship_branch=branch, issue_num=issue_num,
            ))
        branch = renamed
        # Re-checkpointed immediately: an interrupted run must resume onto
        # the name it actually stands on, not the working one it left.
        ledger.save_progress(workdir, plan_name, STAGE_NAME, {"ship_branch": branch})

    # --- PR ------------------------------------------------------------------------
    if (reason := _identity_violation("the PR-creating push")) is not None:
        return _terminal(_fail(
            reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num,
        ))
    # Base merged in BEFORE the PR-creating push, the same order
    # `run_final_stage()` uses (its pre-ship `run_sync_cycle()` runs ahead of
    # `run_gh_pr()`). Every push to this branch is a `pull_request` event that
    # wakes the review bots, so a PR opened on a stale base costs a whole
    # extra round of them: the pre-merge gate below would find base moved,
    # sync, push again, and re-watch. Syncing first folds that merge commit
    # into the one push this branch was going to make anyway. Base can still
    # move during the watch that follows -- that is what the pre-merge gate
    # stays for -- but it no longer moves for free before the PR even exists.
    #
    # A conflict here surfaces before the PR is created rather than after,
    # which is also the better place to fail: no PR is left open on a state
    # this driver could not resolve.
    sync_ok, sync_reason = final_phase_mod.sync_main(workdir, base=base)
    if not sync_ok:
        return _terminal(_fail(
            f"could not merge {base} in before opening the PR: {sync_reason}",
            state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num,
        ))
    push_ok, push_reason = _push_branch(workdir, branch)
    if not push_ok:
        return _terminal(_fail(
            _orphaned_push_reason(workdir, branch, push_reason), state=doc_state, branch=branch,
            branch_created=branch_created, ship_branch=branch, issue_num=issue_num,
        ))
    pr_url, pr_reason = final_phase_mod.create_pr(
        # `pr_url` (not `known_pr_url`, which is `None` whenever a DUPLICATE
        # check -- not the ledger -- is what found this PR) is the value
        # this driver actually holds; passing it for both sources means
        # `create_pr()`'s own remembered-URL fallback no longer depends on
        # the takeover above having already put `gh pr view` back in reach.
        workdir, title=body.pr_title, body=body.pr_body, head=branch, base=base_branch, known_pr_url=pr_url,
    )
    if pr_url is None:
        return _terminal(_fail(
            pr_reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num,
        ))
    if known_pr_url is None:
        ledger.mark_pr_created(workdir, plan_name, STAGE_NAME, pr_url)
    pr_num_match = re.search(r"/pull/(\d+)\s*$", pr_url)
    if pr_num_match is None:
        # `gh_review.run_gh_review()` types `pr_num` as a plain `int` and
        # uses it to build API paths (`issues/{pr_num}/comments`) and
        # `watch.take_snapshot()` calls -- letting `None` through here would
        # not fail until one of those, far from the actual cause (an
        # unparsable `pr_url`). Failing right here names that cause instead.
        return _terminal(_fail(
            f"could not parse a PR number out of {pr_url!r}", state=doc_state,
            branch=branch, branch_created=branch_created, ship_branch=branch,
            issue_num=issue_num, pr_url=pr_url,
        ))
    pr_num = int(pr_num_match.group(1))

    dev_limits = config_file.resolve_limits(
        config_file.SHIP_PLAN, project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
    )
    actual_title, actual_body, view_reason = gh_pr_mod._view_meta(workdir, kind="pr", ref=pr_url)
    if view_reason:
        actual_title, actual_body = body.pr_title, body.pr_body
    pr_violations = gh_pr_mod.validate_pr_meta(title=actual_title, body=actual_body, issue_num=issue_num)
    if pr_violations:
        repaired, repair_reason = gh_pr_mod.repair_pr(
            workdir, pr_url=pr_url, title=body.pr_title, body=body.pr_body, issue_num=issue_num,
            max_attempts=dev_limits["pr_repair_attempts"],
        )
        if not repaired:
            return _terminal(_fail(
                f"pr-meta violation: {pr_violations}; {repair_reason}", state=doc_state,
                branch=branch, branch_created=branch_created, ship_branch=branch,
                issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
            ))

    # --- identity invariant: standing on the PR's own head branch ------------------
    if (reason := _identity_violation("gh-review")) is not None:
        return _terminal(_fail(
            reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        ))

    # --- gh-review watch, with the fix-role adapter installed -----------------------
    watch_pass = 1
    adapter = _build_fix_role_adapter(
        plan_file=plan_file, ship_set=result.ship_set, baseline=baseline, watch_pass=watch_pass,
    )
    # Constructed fresh on every invocation of this driver, never restored
    # from the ledger: `ship_branch` alone is enough to resume (a fresh
    # `FixBudget()` is never more permissive than the caps `can_spend()`
    # itself enforces, only more permissive across an INTERRUPTED run's own
    # resumes of ONE document). `run-plan`'s equivalent budget rides along
    # in `pr_cycle.run_pr_cycle()`'s own per-cycle ledger checkpoint because
    # that loop already checkpoints after every cycle; `run_gh_review()` has
    # no such per-cycle checkpoint hook for a caller outside that loop, and
    # adding one is a `gh_review.py` change this PR's own manifest does not
    # carry (see `NOT_ON_DOCUMENT_PATH`'s own reasoning for why this driver
    # does not reach into that module's internals). Deliberate, not an
    # oversight: a resumed ship-plan run gets a full allowance again rather
    # than none.
    budget = FixBudget()
    try:
        review_result = gh_review.run_gh_review(
            workdir=workdir, pr_url=pr_url, pr_num=pr_num, pr_title=body.pr_title,
            resolved=resolved, rundir=ledger.unit_dir(workdir, plan_name, STAGE_NAME),
            budget=budget, max_wait_seconds=gh_review_max_wait_seconds, base=base, run_role_fn=adapter,
            scope=config_file.SHIP_PLAN, stage_name=STAGE_NAME, plan_name=plan_name,
            # The PR-creating push above landed this sha -- see
            # `run_gh_review()`'s own `initial_head_sha` docstring for why
            # its settle window needs it rather than starting blind.
            initial_head_sha=_head_sha(workdir),
        )
    except FixHalted as exc:
        return _terminal(_fail(
            f"fix-role halted: {exc.reason}", state=doc_state, branch=branch,
            branch_created=branch_created, ship_branch=branch, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        ))
    except RuntimeError as exc:
        # The fix-role adapter's own post-dispatch check (`_delta()`, inside
        # `_build_fix_role_adapter()`) reads `_status_porcelain()` directly,
        # not through `_scope_violations()` -- same fail-closed `GitStatusError`
        # on a nonzero `git status` exit, contained here for the same reason.
        # `_gh_review_runtime_error_reason()` only names that cause when the
        # exception actually IS one -- see `GitStatusError`'s own docstring.
        return _terminal(_fail(
            _gh_review_runtime_error_reason(exc), state=doc_state, branch=branch,
            branch_created=branch_created, ship_branch=branch, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        ))
    if not review_result.passed:
        return _terminal(_fail(
            _with_recovery_hint(review_result.reason), state=doc_state, branch=branch,
            branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        ))

    base_outcome = ShipPlanResult(
        plan_path=plan_file, passed=True, reason="",
        state=doc_state, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        branch=branch, branch_created=branch_created, ship_branch=branch,
        unit_count=len(context.units), undecided_count=context.open_decision_undecided,
    )

    if not merge:
        base_outcome.reason = "merge not requested (pass merge=True or omit --no-merge to squash-merge)"
        return _terminal(base_outcome)

    # --- up-to-date gate, retried within the attempt limit --------------------------
    fetch_ok, fetch_reason = _fetch_base(workdir, base)
    if not fetch_ok:
        base_outcome.passed, base_outcome.reason = False, fetch_reason
        return _terminal(base_outcome)
    # Re-resolved here rather than read off the `dev_limits` dict above:
    # that one was loaded before `run_gh_review()`, which can watch a slow
    # CI queue for the whole `gh_review_max_wait_s` budget. An operator who
    # edits `reasona.yaml` during that watch expects the gate below to see
    # it, the same as every other live `dev-limits` read in this project.
    final_phase_rounds = config_file.resolve_limit(
        config_file.SHIP_PLAN, "final_phase_rounds", project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
    )
    gate_reason = "the gate never ran"  # `final_phase_rounds` of 0 skips the loop body entirely
    for _ in range(final_phase_rounds):
        fresh, gate_reason = final_phase_mod.is_up_to_date(workdir, base=base)
        if fresh:
            break
        head_before = _head_sha(workdir)
        sync_ok, sync_reason = final_phase_mod.sync_main(workdir, base=base)
        if not sync_ok:
            base_outcome.passed, base_outcome.reason = False, f"could not merge {base} in: {sync_reason}"
            return _terminal(base_outcome)
        head_after = _head_sha(workdir)
        if head_after != head_before:
            if (id_reason := _identity_violation("the re-watch after syncing base in")) is not None:
                base_outcome.passed, base_outcome.reason = False, id_reason
                return _terminal(base_outcome)
            # `sync_main()` just committed a merge of `base` in, locally --
            # pushed here, explicitly, rather than left for `run_gh_review()`
            # below: that call only pushes when its own fix-role adapter has
            # something actionable to dispatch (see `gh_review.py`'s "one
            # push per cycle" rule), so a CLEAN re-watch would otherwise
            # never push the synced merge commit at all, and the squash-merge
            # that follows would ship whatever the remote PR still holds --
            # stale, not the up-to-date tree this gate exists to guarantee.
            push_ok, push_reason = _push_branch(workdir, branch)
            if not push_ok:
                base_outcome.passed, base_outcome.reason = False, push_reason
                return _terminal(base_outcome)
            # A fresh adapter, namespaced by the NEW `watch_pass` -- see
            # `_build_fix_role_adapter()`'s own docstring: `run_gh_review()`
            # restarts its cycle counter at 1 on every call, so reusing the
            # first watch's adapter here would let this re-watch's cycle-1
            # dispatch silently overwrite the first watch's cycle-1 raw
            # output/log.
            watch_pass += 1
            adapter = _build_fix_role_adapter(
                plan_file=plan_file, ship_set=result.ship_set, baseline=baseline, watch_pass=watch_pass,
            )
            try:
                review_result = gh_review.run_gh_review(
                    workdir=workdir, pr_url=pr_url, pr_num=pr_num, pr_title=body.pr_title,
                    resolved=resolved, rundir=ledger.unit_dir(workdir, plan_name, STAGE_NAME),
                    budget=budget, max_wait_seconds=gh_review_max_wait_seconds, base=base, run_role_fn=adapter,
                    scope=config_file.SHIP_PLAN, stage_name=STAGE_NAME, plan_name=plan_name,
                    # The sync-merge push just above landed this sha -- same
                    # reasoning as the first `run_gh_review()` call above.
                    initial_head_sha=_head_sha(workdir),
                )
            except FixHalted as exc:
                base_outcome.passed, base_outcome.reason = False, f"fix-role halted: {exc.reason}"
                return _terminal(base_outcome)
            except RuntimeError as exc:
                base_outcome.passed, base_outcome.reason = False, _gh_review_runtime_error_reason(exc)
                return _terminal(base_outcome)
            if not review_result.passed:
                base_outcome.passed = False
                base_outcome.reason = _with_recovery_hint(review_result.reason)
                return _terminal(base_outcome)
    else:
        # Carries the gate's OWN last reason, not the round count alone --
        # `final_phase.run_final_stage()`'s equivalent exhaustion path reports
        # the specific `is_up_to_date()` failure for the same reason: "did not
        # converge" names when the driver gave up, never what it gave up on.
        base_outcome.passed, base_outcome.reason = False, (
            f"up-to-date gate did not converge after {final_phase_rounds} attempt(s): {gate_reason}"
        )
        return _terminal(base_outcome)

    # --- squash-merge -----------------------------------------------------------------
    # Routed through the same neutralizer `plan_doc_body._build_changes()`
    # applies to a unit title before it reaches the PR body's own `##
    # Changes` bullets -- the plan's stated reason for sharing this list is
    # that "the squash body and the PR body cannot describe the change
    # differently", which a raw `#12`-shaped title would break twice: the
    # two bodies would read the reference differently (rendered vs. escaped)
    # and the raw form would put a closing reference into the squash body
    # `squash.guard()`'s own B1 exists to reject.
    body_lines = [f"PR {u.index}: {plan_doc_body._neutralize_refs(u.title)}" for u in context.units]
    msg, msg_reason = final_phase_mod.build_squash_message(
        unit_type="docs", title=context.subject, body_lines=body_lines,
    )
    if msg is None:
        base_outcome.passed, base_outcome.reason = False, msg_reason
        return _terminal(base_outcome)

    if (id_reason := _identity_violation("the merge")) is not None:
        base_outcome.passed, base_outcome.reason = False, id_reason
        return _terminal(base_outcome)

    # The last thing before the merge, unconditionally -- `squash_merge()`
    # runs `gh pr merge`, which squashes whatever ORIGIN's PR head holds, not
    # the local checkout. Every earlier push in this driver is conditional on
    # the path that reached it: `run_gh_review()` pushes only when its own
    # fix-role adapter had something actionable to dispatch, and its
    # backlog-cleanup branch treats a failed push as non-fatal and returns
    # green regardless -- leaving a commit THIS driver's own adapter made
    # (it commits the edit itself, see `_build_fix_role_adapter()`) sitting
    # local while the up-to-date gate is perfectly fresh on it. Merging then
    # ships the remote's stale head and silently drops that fix. A push here
    # is an "Everything up-to-date" no-op whenever the earlier ones already
    # landed, and the only thing that closes the gap when they did not.
    pre_merge_head = _head_sha(workdir)
    # Read BEFORE the push: afterwards the remote necessarily equals the
    # local head, so a comparison made then could never tell an
    # "Everything up-to-date" no-op from a push that actually moved
    # `origin` (and so raised the `pull_request` event the watch below
    # exists to read).
    remote_before_push = _remote_branch_head(workdir, branch)
    push_ok, push_reason = _push_branch(workdir, branch)
    if not push_ok:
        base_outcome.passed, base_outcome.reason = False, push_reason
        return _terminal(base_outcome)

    # That push is a `pull_request` synchronize event whenever it actually
    # moved the remote head, so it wakes the review bots on a state no watch
    # has read -- the last `run_gh_review()` above ran before it. Reading
    # their verdict is the only thing that makes the wakeup worth its cost,
    # so one more bounded watch runs over it, the same pairing
    # `run_final_stage()` uses for its own pre-merge push and the same one
    # dev-ralf states ("Push the fix… Re-run /gh-review").
    #
    # Skipped when the push was an "Everything up-to-date" no-op: no event
    # was raised, so there is no new verdict to read and a watch would only
    # re-confirm what the previous one already passed.
    if pre_merge_head is not None and remote_before_push != pre_merge_head:
        watch_pass += 1
        adapter = _build_fix_role_adapter(
            plan_file=plan_file, ship_set=result.ship_set, baseline=baseline, watch_pass=watch_pass,
        )
        try:
            post_push_review = gh_review.run_gh_review(
                workdir=workdir, pr_url=pr_url, pr_num=pr_num, pr_title=body.pr_title,
                resolved=resolved, rundir=ledger.unit_dir(workdir, plan_name, STAGE_NAME),
                budget=budget, max_wait_seconds=gh_review_max_wait_seconds, base=base, run_role_fn=adapter,
                scope=config_file.SHIP_PLAN, stage_name=STAGE_NAME, plan_name=plan_name,
                initial_head_sha=pre_merge_head,
            )
        except FixHalted as exc:
            base_outcome.passed, base_outcome.reason = False, f"fix-role halted: {exc.reason}"
            return _terminal(base_outcome)
        except RuntimeError as exc:
            base_outcome.passed, base_outcome.reason = False, _gh_review_runtime_error_reason(exc)
            return _terminal(base_outcome)
        if not post_push_review.passed:
            base_outcome.passed = False
            base_outcome.reason = _with_recovery_hint(post_push_review.reason)
            return _terminal(base_outcome)
        # `run_gh_review()` normally pushes its own fix, but its
        # backlog-cleanup branch treats a failed push as non-fatal and
        # returns green anyway (the same hole the push above exists to
        # close). Re-asserted here so the invariant this whole block sits
        # under -- `origin` holds what the merge is about to squash -- is
        # true AFTER the watch too, not just before it. An
        # "Everything up-to-date" no-op whenever the watch changed nothing,
        # which is the ordinary case.
        push_ok, push_reason = _push_branch(workdir, branch)
        if not push_ok:
            base_outcome.passed, base_outcome.reason = False, push_reason
            return _terminal(base_outcome)

    merged, merge_reason = _squash_merge_with_race_retry(workdir, msg)
    base_outcome.merge_reason = merge_reason
    if not merged:
        base_outcome.passed = False
        base_outcome.reason = merge_reason
        return _terminal(base_outcome)

    base_outcome.merged = True
    base_outcome.reason = merge_reason
    base_outcome.merge_sha = _merge_commit_sha(workdir, pr_url)
    base_synced, branch_deleted, cleanup_reason = _cleanup_after_merge(
        workdir, base_branch=base_branch, ship_branch=branch,
    )
    base_outcome.base_synced = base_synced
    base_outcome.branch_deleted = branch_deleted
    if not (base_synced and branch_deleted):
        base_outcome.cleanup_warning = cleanup_reason
    # The whole ledger entry, not just `clear_progress()`'s own `progress`
    # row: `mark_issue_created()`/`mark_pr_created()` would otherwise still
    # name this now-merged PR and its now-deleted head branch, and a LATER
    # `ship-plan` run on the same document (state `update`) would read that
    # stale `pr_url` as a takeover target it can never reach.
    ledger.clear(workdir, plan_name, [STAGE_NAME])
    # The branch actually reached, re-read from the checkout -- the same way
    # `_restore_terminal_branch()` reports every other terminal path. The
    # merged path reaches base through `_cleanup_after_merge()`, whose own
    # `git checkout` is allowed to fail (a cleanup failure is a warning),
    # and naming `base_branch` regardless would claim a checkout this
    # command never landed on -- the one thing the terminal branch rule
    # exists to make knowable.
    base_outcome.restored_branch, base_outcome.restore_rule = _current_branch(workdir), "merged"
    return base_outcome
