"""`reasona ship-plan` -- the equivalent of `run-plan`'s ship path, for a
plan DOCUMENT rather than a code unit. Takes `plan_doc.preflight()`'s
shippability decision and `plan_doc_body.build()`'s four built strings and
performs the actual shipping: ledger resume -> preflight -> ship worktree ->
duplicate check -> branch -> commit -> issue -> PR -> gh-review watch ->
squash-merge.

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
drafts. This command reads and checks the document in the operator's own
checkout (`repo_root`), but commits, pushes and merges inside a dedicated
ship worktree (`worktree.ensure_run_worktree(..., segment=RunSegment.SHIP)`)
-- the same isolation `refine-plan`'s own run worktree gives its document, so
neither the operator's checkout nor a sibling draft mid-edit there is ever
touched by this driver's own git operations. `_baseline_fingerprints()`
snapshots every untracked path (and its content hash) in a tree before this
command does anything else to it; `_scope_violations()` re-hashes those same
paths against a fresh `git status --porcelain -uall` and hands both maps to
`plan_doc.ship_set_delta()`. A sibling draft left alone is excluded
(`current == baseline`); the same draft rewritten or deleted is not. This one
check runs three times, against two different trees: at start-up (`repo_root`,
before the worktree exists), right after the commit (the worktree, where the
commit actually landed), and inside the fix-role adapter's own post-dispatch
check (the worktree, where the dispatch actually edited).

**The working-tree copy is shipped WHOLE, so its base has to be current.**
That is what makes this driver simple -- no merge, no three-way anything,
the operator's document is the document -- and it is also the one way it
can destroy work. A PR unit whose manifest carries the plan file revises
that file as it ships, so an operator who edits without pulling is holding
a copy that predates the revision, and shipping it replaces the revision
wholesale. `git log` cannot show that afterwards: the unit's commit is
still an ancestor, and the revert lives only inside the file. Measured on
target-repo plan `56` -- of 139 lines a unit had added, 1 survived,
with no warning and a commit body that read as an ordinary revision.
`_base_divergence()` asks that at preflight, and asks it narrowly -- did
`base` change THIS file since the two diverged, not is this checkout behind
-- so an edit already committed locally still ships, and so does a checkout
behind on unrelated commits.

What happens next depends on which of two states it found, and they are not
the same question. A document `base` REVISED is one both copies descend
from, so `_absorb_base_revision()` merges that revision into what ships:
refusing it would refuse the ordinary state of a plan whose own units revise
it as they go, and the merge is exactly the one the operator would otherwise
be told to do by hand. It runs in memory against the base's copy, so the
operator's checkout stays untouched, and it is reported, because silence
would ship content they never wrote. A conflict refuses -- both copies
rewrote the same place, and this driver ships without the operator reading
the result first, which makes guessing the wrong trade. A document `base`
ADDED shares no ancestor version at all: two people authored the same plan
independently, nothing can merge them but a person reading both, so that
one always refuses.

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

import enum
import json
import re
import shutil
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path

from reasona import (
    _shell, config_file, console, gh_review, ledger, open_decisions, plan_doc, plan_doc_body, plan_history,
    role_preamble, run_artifacts, worktree,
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

#: This driver's own runtime-state root, always inside `repo_root` -- the
#: operator's own checkout, never the disposable ship worktree.
#: `ledger.run_dir()`/`ledger.unit_dir()` write `ledger.json`, the
#: `draft.orig.md`/`operator.pre-copyback.md` baselines, and every
#: `ship-w<watch_pass>-c<cycle>-dev-{out,log}_<model>.{txt,log}` under here
#: (the phase-first scheme, `run_artifacts.build_group()`, docs/ARCHITECTURE.md
#: §3.93; see `ledger.py`'s own docstring). A repo with no `.gitignore`
#: entry for it leaves these files
#: `??` in `git status`, and `_untracked_paths()`'s baseline is taken BEFORE
#: `ledger.save_progress()` ever runs -- so every one of this driver's own
#: writes would otherwise show up as a brand-new untracked path in `_delta()`,
#: tripping `scope_guard()`'s non-markdown rule (the post-commit scope check)
#: or the fix-role adapter's own post-dispatch check on every single run --
#: whichever tree that call happens to read, since `repo_root`'s own
#: `.reasona/` writes never appear inside the ship worktree's `git status`
#: (a separate checkout) and vice versa. Excluded in `_delta()`, the one
#: function every one of those reads through, rather than at
#: `_baseline_fingerprints()` -- fingerprinting it too is harmless, and this
#: is the one place the exclusion has to hold for every caller to see it.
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
    "resolve_pre_pr_ci": (
        "picks ci.full, or ci.fast without one, for the check before a code "
        "PR -- no CI command is ever resolved on this path (see "
        "resolve_ci_command above)."
    ),
    "checks_skip": "no local CI gate runs on this path (see resolve_ci_command above), so ci.checks has nothing to switch off.",
    "classify_change": "no CI command is ever resolved on this path (see resolve_ci_command above), so nothing classifies the diff to pick one.",
    "run_full": "no CI command is ever resolved on this path (see resolve_ci_command above), so there is nothing to run.",
    "_base_failure_reason": (
        "asks whether the base shares a run_full() failure -- and run_full() never "
        "runs here, per its own entry above."
    ),
    "run_rounds": (
        "the fix loop that runs when run_full() fails (issue #21) -- and "
        "run_full() never runs here, per its own entry above. A markdown lint "
        "failure on this path is answered by plan.format_gate.gate() inside "
        "plan_doc.preflight(), which has its own bounded fix rounds, its own "
        "prompt and its own repeated-failure question."
    ),
    "block_summary": (
        "words the run_full() failure that refuses a PR, keeping its output "
        "whole -- and run_full() never runs here, per its own entry above."
    ),
    "host_block": (
        "words the run_full() failure the host caused again after its rerun "
        "-- and run_full() never runs here, per its own entry above."
    ),
    "fold_uncommitted": (
        "called only after a pre-PR CI fix round (see run_rounds above), and "
        "those rounds never run on this path. gh-review's own fold is off here "
        "too (`gh_review.FixCommit.ROLE`): the fix-role adapter commits the "
        "ship-set itself and checks that commit carries nothing else."
    ),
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
    #: The ship worktree's own path, when this run kept one -- every
    #: non-merged terminal path, per `[key: ship-worktree-lifetime]`. `None`
    #: once a merge has removed it (or before one was ever created).
    worktree_path: str | None = None
    #: Set when a resume took decisions from the operator's own copy of the
    #: document into the ship branch's revision; see `run_ship_plan()`'s own
    #: draft-baseline comparison.
    baseline_note: str | None = None
    #: Merged only: the shipped document's decisions against the ones the
    #: operator authorized (`plan_history.audit()`).
    decision_audit: plan_history.Audit | None = None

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
        if self.worktree_path:
            worktree_line = self.worktree_path
        elif self.merged:
            worktree_line = "removed"
        else:
            worktree_line = "n/a"  # never created -- a rejection before ensure_run_worktree() ran
        lines.append(f"  ship worktree: {worktree_line}")
        lines.append(f"  units: {self.unit_count}, undecided decisions: {self.undecided_count}")
        if self.baseline_note:
            lines.append(f"  from your copy: {self.baseline_note}")
        if self.decision_audit:
            lines.append(textwrap.indent(self.decision_audit.render(), "  "))
        if self.cleanup_warning:
            lines.append(f"  cleanup warning: {self.cleanup_warning}")
        return "\n".join(lines)


def _record_operator(repo_root: Path, plan_name: str, event: str, text: str) -> None:
    """The operator's `text` into the plan's history (`plan_history`) --
    what the shipped document's decisions are compared against."""
    plan_history.record(repo_root, plan_name, event, plan_history.Source.OPERATOR, text)


def _audit_decisions(repo_root: Path, plan_name: str, shipped: Path) -> plan_history.Audit | None:
    try:
        text = shipped.read_text(encoding="utf-8")
    except OSError as exc:
        console.report(STAGE_NAME, f"could not read the shipped document for its decision audit: {exc}")
        return None
    return plan_history.audit(repo_root, plan_name, "ship-plan-merged", text)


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
        f"issue, branch and PR -- this also tears the ship worktree down and "
        f"deletes its local branch unconditionally, discarding any unpushed "
        f"commit sitting there. Nothing on GitHub is touched."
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


def _diff_against_base(workdir: Path, base: str, ref: str = "HEAD") -> list[str]:
    """Feeds `plan_doc.scope_guard()`'s `diff_against_base` -- the same
    fail-closed contract as `_status_porcelain()`: an empty result on a
    failed `git diff` would read as "nothing changed against base", which
    would silently pass the very scope check this list feeds.

    `ref` is a parameter for the same reason `_is_tracked()`'s and
    `_commits_touching()`'s are ([key: resume-state-basis]): the START-UP
    scope check runs against `repo_root`, whose own `HEAD` never moves and so
    never reflects a resumed ship branch's own committed history -- passing
    the same `ref` those two reads already take lets this ask the identical
    question of the branch a resume actually cares about, without checking
    it out there. Every OTHER call in this module runs against the ship
    worktree, where `HEAD` reliably IS the checked-out branch, so the
    default keeps their call sites unchanged."""
    code, out, err = _shell.run(["git", "diff", "--name-only", f"{base}...{ref}"], workdir, timeout=60)
    if code != 0:
        raise GitStatusError(f"git diff --name-only {base}...{ref} failed: {(err or out).strip()[:200]}")
    return [line for line in out.splitlines() if line.strip()]


def _baseline_copy_path(repo_root: Path, plan_name: str) -> Path:
    """The operator's own bytes as this run first saw them -- what a
    resume's check compares the current copy against, `refine-plan`'s own
    `draft.orig.md` under this stage's ledger directory."""
    return ledger.unit_dir(repo_root, plan_name, STAGE_NAME) / "draft.orig.md"


def _rebase_baseline(draft_orig: Path, operator_bytes: bytes) -> None:
    """The operator's bytes a new seed came from, as the baseline a resume
    compares against (§3.335). A run that reseeds from an edited copy has
    already shipped that edit; the first run's baseline would read it as a
    new one. Best effort, as the capture is."""
    try:
        draft_orig.parent.mkdir(parents=True, exist_ok=True)
        draft_orig.write_bytes(operator_bytes)
    except OSError as exc:
        console.report(STAGE_NAME, f"could not capture the baseline copy at {draft_orig}: {exc}")


def _drop_baseline_copy(repo_root: Path, plan_name: str) -> None:
    """Retire that baseline, on the two paths that end this run's own
    history (`--restart`, and the merged path's `ledger.clear()`) -- a
    survivor would have the NEXT run compare an untouched copy against a
    run that no longer exists and warn about an edit nobody made.

    Best effort by the same reasoning the capture is: the baseline feeds an
    advisory message, so a `.reasona/` that cannot be written costs the
    next run's warning, never this run's result -- and `run_ship_plan()`
    owes its caller a `ShipPlanResult` either way."""
    try:
        _baseline_copy_path(repo_root, plan_name).unlink(missing_ok=True)
    except OSError as exc:
        console.report(STAGE_NAME, f"could not drop the baseline copy for {plan_name}: {exc}")


def _revised_lines(workdir: Path, base: str, rel_path: str) -> set[int]:
    """1-based line numbers this branch changed in `rel_path`, read from
    `git diff --unified=0 <base>...HEAD`.

    Zero-context on purpose: every extra context line would report a
    section as revised because its neighbour moved. Never raises -- a
    failed read yields an empty set, and the caller then names no sections
    rather than naming the wrong ones.
    """
    code, out, _ = _shell.run(
        ["git", "diff", "--unified=0", f"{base}...HEAD", "--", rel_path], workdir, timeout=60,
    )
    if code != 0:
        return set()

    changed: set[int] = set()
    for line in out.splitlines():
        if not line.startswith("@@"):
            continue
        # `@@ -<old> +<start>[,<count>] @@` -- the `+` side, which indexes
        # the document as it now stands. A pure deletion has count 0 and
        # names the line it was removed BEFORE, which still identifies the
        # section it was removed from.
        match = re.search(r"\+(\d+)(?:,(\d+))?", line)
        if match is None:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        changed.update(range(start, start + max(count, 1)))
    return changed


def _commits_touching_read(
    workdir: Path, base: str, rel_path: str, ref: str = "HEAD",
) -> tuple[int, list[str]]:
    """The raw read behind `_commits_touching()`, exit code included, for
    the one caller that cannot treat an unreadable answer as an answer:
    the seed guard, where "no commit" and "could not tell" select opposite
    dispositions. Every other caller reads the state, not a disposition,
    and takes the fail-open list below."""
    code, out, _ = _shell.run(
        ["git", "log", "--format=%H", f"{base}..{ref}", "--", rel_path], workdir, timeout=60,
    )
    return code, [line.strip() for line in out.splitlines() if line.strip()]


def _commits_touching(workdir: Path, base: str, rel_path: str, ref: str = "HEAD") -> list[str]:
    """Every commit in `base..ref` that touches `rel_path`. `ref` is a
    parameter for the same reason `_is_tracked()`'s is: the caller used to
    guarantee it by standing on the branch this walks from, and is about to
    stop. A `ref` that does not exist makes the underlying `git log` fail,
    which reports nothing on stdout -- read here as an empty commit list,
    not a reason to raise, matching what a real ref with no qualifying
    commit already reports. A caller that must distinguish the two reads
    `_commits_touching_read()` instead."""
    return _commits_touching_read(workdir, base, rel_path, ref)[1]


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
        reason = f"git fetch origin {head}:{head} failed: {_shell.brief(err or out, 200)}"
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


class CommitOutcome(enum.Enum):
    """`_stage_and_commit()`'s own result -- three outcomes, not two: a real
    commit, nothing to commit, or a failure. Collapsing the first two into
    one boolean (as this used to) reads NOTHING_STAGED as a failure, which
    it is not once a resumed run can stand on a ship branch a previous run
    already committed this exact revision onto -- see `_stage_and_commit()`'s
    own docstring."""

    COMMITTED = "committed"
    NOTHING_STAGED = "nothing-staged"
    FAILED = "failed"


def _stage_and_commit(workdir: Path, rel_path: str, subject: str) -> tuple[CommitOutcome, str]:
    """`git add` then `git commit`, but checked for "nothing to commit"
    BEFORE attempting the commit -- `git diff --cached --quiet` (exit 0 =
    nothing staged) is exact and locale-independent, unlike parsing
    `git commit`'s own stdout for its "nothing to commit" text. `NOTHING_STAGED`
    is the ordinary shape of a resume onto a branch a previous run (or this
    run's own fix-role adapter) already committed this exact revision onto:
    the working tree copy of `rel_path` and the worktree's checked-out
    branch agree, so there is nothing left for THIS call to add."""
    code, out, err = _shell.run(["git", "add", "--", rel_path], workdir, timeout=30)
    if code != 0:
        return CommitOutcome.FAILED, f"git add failed: {(err or out).strip()[:200]}"
    code, _, _ = _shell.run(["git", "diff", "--cached", "--quiet"], workdir, timeout=30)
    if code == 0:
        return CommitOutcome.NOTHING_STAGED, "nothing staged -- the branch already carries this revision"
    code, out, err = _shell.run(["git", "commit", "-m", subject], workdir, timeout=30)
    if code != 0:
        return CommitOutcome.FAILED, f"git commit failed: {(err or out).strip()[:200]}"
    return CommitOutcome.COMMITTED, "committed"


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
        return False, f"git fetch {remote} failed: {_shell.brief(err or out, 200)}"
    return True, "fetched"


def _blob_at(repo_root: Path, ref: str, path: str) -> str | None:
    """The object id of `path` as of `ref`, or `None` when `ref` has no such
    path (or cannot be read). Absence is a real answer here -- a plan not on
    the base yet is the ordinary first ship."""
    code, out, _ = _shell.run(["git", "rev-parse", f"{ref}:{path}"], repo_root, timeout=30)
    return out.strip() if code == 0 and out.strip() else None


@dataclass(frozen=True)
class _BaseDivergence:
    """What `base` did to the ship-set document since this checkout left it.

    `added` splits the two cases apart, and they are not the same question.
    A REVISED document is one both copies descend from, so a three-way merge
    is defined and the base's changes can be absorbed into what ships. An
    ADDED one shares no ancestor version with the operator's copy -- two
    people authored the same plan independently -- so nothing can merge them
    but a person reading both.
    """

    merge_base: str
    at_divergence: str | None

    @property
    def added(self) -> bool:
        return self.at_divergence is None


def _base_divergence(
    repo_root: Path, *, base: str, ship_set_path: str, ref: str,
) -> _BaseDivergence | None:
    """Whether `base` has touched this document since `ref` diverged from it.

    **Why it has to be asked.** This driver copies the operator's own
    working-tree copy of the document into a worktree cut from `base`,
    whole. That is correct when the copy was written on top of what `base`
    holds and destructive when it was not: a PR unit whose manifest carries
    the plan file revises it as it ships, so an operator editing without
    pulling holds a copy that predates that revision. Measured on
    target-repo plan `56`: of 139 lines a unit had added, 1
    survived. Nothing reported it -- `git log` cannot, because the unit's
    commit is still an ancestor and the revert happened only inside the
    file.

    **Why the merge base, not the blobs.** Comparing the operator's blob
    against `base`'s flags every ship whose edit is already committed
    locally, which is a normal way to work. The question is narrower: did
    `base` change THIS FILE since the two diverged. So the comparison is
    `base`'s blob against the merge base's, and the operator's own copy --
    committed, uncommitted, or both -- never enters it.

    `None` whenever the question cannot be asked (no merge base, an
    unresolvable `base`) -- silence rather than a false alarm, the same
    default `orchestrate.plan_upstream_warning()` takes. The fetch that
    makes `base` current first is best-effort for the same reason: an
    operator offline still gets the check against the ref they have.
    """
    _fetch_base(repo_root, base)
    code, merge_base, _ = _shell.run(["git", "merge-base", ref, base], repo_root, timeout=30)
    if code != 0 or not merge_base.strip():
        return None
    merge_base = merge_base.strip()

    on_base = _blob_at(repo_root, base, ship_set_path)
    at_divergence = _blob_at(repo_root, merge_base, ship_set_path)
    if on_base == at_divergence:
        return None
    if on_base is None:
        # `base` DELETED a document this checkout still has. Nothing of the
        # base's is at risk from shipping, which is the only thing this
        # check guards.
        return None
    return _BaseDivergence(merge_base=merge_base, at_divergence=at_divergence)


def _absorb_base_revision(
    repo_root: Path, *, ours: bytes | None, divergence: _BaseDivergence, base: str, ship_set_path: str,
) -> tuple[bytes | None, str]:
    """Merge what `base` revised into `ours`, the operator's copy as the
    caller read it (`None` when unreadable), or say why not. The caller's
    read, so the seed and the resume baseline come from the same bytes.

    Returns `(merged bytes, what was absorbed)` on a clean merge, and
    `(None, why it could not be)` on a conflict.

    **Absorbed rather than refused, because refusing would be refusing a
    normal state.** A unit revising section B while the operator edits
    section A is how this pipeline runs, and both belong in what ships.
    This is exactly the merge the operator would otherwise be told to
    perform by hand, performed instead against the base's own copy -- and
    performed in memory, so neither the operator's checkout nor their
    file is touched, which is this module's own standing rule.

    **A conflict refuses.** Both copies rewrote the same place, and this
    driver ships its result without the operator reading it first -- which
    makes guessing the wrong trade to take.
    """
    theirs = plan_doc.blob_bytes(repo_root, base, ship_set_path)
    ancestor = plan_doc.blob_bytes(repo_root, divergence.merge_base, ship_set_path)
    if theirs is None or ancestor is None or ours is None:
        return None, (
            f"{ship_set_path} was revised on {base} after this checkout's base commit "
            f"({divergence.merge_base[:12]}), and the three versions needed to merge that "
            "revision in could not all be read. Stash or commit the edit, `git pull "
            "--ff-only`, re-apply it on the result, then ship."
        )

    # A COPY of the operator's file, never its path: this module's rule is
    # not to hand that path to a writer at all.
    merged, detail = plan_doc.merge_revision(
        ours, ancestor, theirs,
        labels=(f"{ship_set_path} (your copy)", f"{ship_set_path} (common ancestor)", f"{base} (revised since)"),
    )
    if merged is None:
        return None, (
            f"{ship_set_path} was revised on {base} after this checkout's base commit "
            f"({divergence.merge_base[:12]}), and that revision cannot be merged into your "
            f"copy automatically -- {detail}. Both changed the same place, so which one is "
            "meant is yours to decide: stash or commit the edit, `git pull --ff-only`, "
            "reconcile the two, then ship."
        )
    return merged, (
        f"absorbed the revision {base} made to {ship_set_path} since this checkout's base "
        f"commit ({divergence.merge_base[:12]}) -- what ships is your copy with that "
        "revision merged in"
    )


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
        return False, f"git push failed: {_shell.brief(err or out, 200)}"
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


def _merge_when_ready(
    workdir: Path, msg: SquashMessage, *, pr_num: int, repo_root: Path, queue_wait_seconds: int | None,
) -> tuple[bool, str]:
    """`final_phase.squash_merge()`, after `final_phase.await_merge_readiness()`
    -- so both merge paths ask GitHub the same "will this actually merge"
    question before calling `gh pr merge`. A refusal is the caller's to
    classify, as it is `run_final_stage()`'s.

    The budget is resolved against `repo_root` (the operator's own
    checkout), never `workdir` (the ship worktree this function's own `gh`
    calls run in) -- a worktree carries no `.reasona/reasona.yml`, so
    resolving there would silently return the default whatever the operator
    configured. A wait that exhausts still merges -- the wait narrows a race,
    it must never become a second gate -- and the exhaustion is named in the
    returned reason rather than swallowed.

    `queue_wait_seconds` is `gh_review_max_wait_s` (`None`: resolved like
    the readiness budget): a merge queue waits on GitHub CI for the merge
    group, the wait that key bounds for the PR's own CI.
    """
    if queue_wait_seconds is None:
        queue_wait_seconds = config_file.resolve_limit(
            config_file.SHIP_PLAN, "gh_review_max_wait_s",
            project_cfg=config_file.load_project(repo_root), global_cfg=config_file.load_global(),
        )
    readiness_wait_s = config_file.resolve_limit(
        config_file.SHIP_PLAN, "merge_readiness_wait_s",
        project_cfg=config_file.load_project(repo_root), global_cfg=config_file.load_global(),
    )
    _readiness_state, readiness_exhausted = final_phase_mod.await_merge_readiness(
        workdir, pr_num, max_wait_seconds=readiness_wait_s,
    )

    merged, reason = final_phase_mod.squash_merge(
        workdir, msg, pr_num=pr_num, queue_wait_seconds=queue_wait_seconds,
    )
    if readiness_exhausted:
        reason = f"{reason} (merge readiness wait exhausted after {readiness_wait_s}s)"
    return merged, reason


def _cleanup_after_merge(
    worktree_dir: Path, repo_root: Path, *, plan_name: str, ship_set_path: str, ship_branch: str, base: str,
) -> tuple[bool, bool, Path | None, str]:
    """The merged-path tail: delete the ship branch on `origin`, deliver the
    shipped document into `repo_root`'s own copy, remove the ship worktree,
    delete the local ship branch, prune, then fast-forward `repo_root`'s own
    base branch -- in that order, because the worktree has to be gone
    before its own branch can be deleted (git refuses to delete a branch a
    worktree still stands on) and the delivery has to happen before the
    worktree is removed (the shipped bytes live only in the worktree until
    then). Best-effort throughout: the merge has already landed by the time
    this runs, so nothing here is a reason to fail the run -- only to warn.

    **The delivery step, not a bare overwrite.** Backs up whatever
    `repo_root`'s own copy currently holds to `operator.pre-copyback.md`
    under `ledger.unit_dir(repo_root, ...)` before overwriting it, and notes
    in the returned reason when the two actually differed (an operator edit
    made while the watch ran, or a fix-role revision committed inside the
    worktree) -- so the superseded bytes are recoverable rather than merely
    gone, `refine-plan`'s own `_finish_converged()` contract carried over
    verbatim. A delivery failure (the operator's file made read-only, say)
    leaves the worktree and its own local branch in place rather than
    torn down, since `_finish_converged()`'s own "converged, but could not
    deliver" disposition does not apply here -- the merge has already
    shipped, so there is no reason to keep this run from reporting success.
    The base fast-forward is still attempted regardless -- it acts on
    `repo_root`'s own base branch, independent of whether delivery into
    `repo_root`'s ship-set copy succeeded.

    Returns `(base_synced, branch_deleted, worktree_kept, reason)`.
    `worktree_kept` is the worktree's own path when a delivery failure left
    it in place, `None` once delivery and removal both succeeded (whether or
    not the later, purely cosmetic steps -- branch deletion, base
    fast-forward -- also did).

    The remote branch is deleted here even though the merge already asked
    for it (`final_phase.squash_merge()`'s `--delete-branch`). Not a
    duplicate of the same fact: the merge flag is a request GitHub may
    decline (a protected head branch, a ruleset), while this is the ship
    path's own guarantee that the branch it created does not outlive the
    document it shipped. Deleting an already-deleted branch fails
    harmlessly and its exit code is not read."""
    _shell.run(["git", "push", "origin", "--delete", ship_branch], worktree_dir, timeout=60)

    wt_doc = worktree_dir / ship_set_path
    repo_doc = repo_root / ship_set_path
    backup_dir = ledger.unit_dir(repo_root, plan_name, STAGE_NAME)
    warnings: list[str] = []
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / "operator.pre-copyback.md"
        if repo_doc.is_file():
            if repo_doc.read_bytes() != wt_doc.read_bytes():
                warnings.append(
                    f"{repo_doc} differed from the shipped revision -- the "
                    f"superseded bytes are recoverable at {backup_path}"
                )
            shutil.copy(repo_doc, backup_path)
        shutil.copy(wt_doc, repo_doc)
    except OSError as exc:
        warnings.append(
            f"merged, but could not deliver the shipped document to {repo_doc} "
            f"(it is still readable in the ship worktree at {worktree_dir}): {exc}"
        )
        synced, sync_reason = final_phase_mod.fast_forward_base(repo_root, base=base)
        if not synced:
            warnings.append(sync_reason)
        return synced, False, worktree_dir, "; ".join(warnings)

    worktree.remove_run_worktree(repo_root, plan_name, segment=worktree.RunSegment.SHIP)
    remaining_worktree = worktree.run_worktree_path(repo_root, plan_name, segment=worktree.RunSegment.SHIP)
    worktree_kept = remaining_worktree if remaining_worktree.is_dir() else None
    if worktree_kept is not None:
        warnings.append(f"ship worktree at {worktree_kept} could not be removed")
    code, out, err = _shell.run(["git", "branch", "-D", ship_branch], repo_root, timeout=30)
    branch_deleted = code == 0
    if not branch_deleted:
        warnings.append(f"git branch -D {ship_branch} failed: {(err or out).strip()[:200]}")
    _shell.run(["git", "fetch", "--prune"], repo_root, timeout=60, retries=2)

    synced, sync_reason = final_phase_mod.fast_forward_base(repo_root, base=base)
    if not synced:
        warnings.append(sync_reason)

    return synced, branch_deleted, worktree_kept, "; ".join(warnings)


# --- fix-role adapter ---------------------------------------------------------

def _dispatch_doc_fix(
    *, workdir: Path, config_root: Path, prompt: str, model: ResolvedModel, group: run_artifacts.DispatchGroup,
):
    """The real dispatch this adapter uses by default -- a `"doc"`-kind
    dispatch through `reasona.agent.dispatch` directly, NOT through
    `pr_cycle.run_role()`, which re-wraps a prompt based on
    `role_preamble.role_kind(role)` and that function only ever produces
    `"dev"` or `"review"`, never `"doc"` (see `role_preamble.role_kind()`'s
    own docstring). `prompt` here is already `role_preamble.prefix(...,
    "doc")`-wrapped by the caller, matching how `reasona.plan.roles`
    builds every `"doc"`-kind prompt this project dispatches.

    `config_root` and `workdir` are deliberately two different paths: the
    dispatch itself runs with `workdir` as its cwd (the ship worktree, so
    the role edits the document there), but `dev-limits:` resolution reads
    `config_root` (`repo_root`, the operator's own checkout) -- the same
    `repo_workdir`-is-config-root / `workdir`-is-dispatch-cwd split
    `gh_review.run_gh_review()` already makes, since a worktree's own
    `.reasona/reasona.yml` (when tracked at all) is whatever that branch
    happens to carry, not a live config surface an operator edits.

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
        config_file.SHIP_PLAN, project_cfg=config_file.load_project(config_root), global_cfg=config_file.load_global(),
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
    repo_root: Path, dispatch_fn=_dispatch_doc_fix, watch_pass: int = 1,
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

    `plan_file` is the SHIP WORKTREE's own absolute path to the ship-set
    document -- never `run_ship_plan()`'s own `plan_file` (`repo_root`-
    absolute, from `reasona/cli.py::_cmd_ship_plan`). This dispatch's own
    `workdir` (below) is that worktree, so a prompt naming the `repo_root`
    path would tell the role to edit a file outside its own dispatch cwd:
    `_delta()`/`_hash_paths()` below would then see the WORKTREE's copy
    unchanged and halt every cycle with "changed nothing", while whatever
    the role actually edited landed in `repo_root` instead -- the write
    boundary this module's own docstring states.

    `repo_root` is threaded through to `dispatch_fn` as its own `config_root`
    -- see `_dispatch_doc_fix()`'s own docstring for why dev-limits
    resolution and the dispatch cwd are two different paths here.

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
            "to a file, say it as your response text -- then stop.",
            "doc",
        )
        dispatch_result = dispatch_fn(workdir=workdir, config_root=repo_root, prompt=wrapped, model=model, group=group)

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

        commit_outcome, commit_reason = _stage_and_commit(
            workdir, ship_set_path, f"docs: address review findings (cycle {cycle})",
        )
        if commit_outcome is not CommitOutcome.COMMITTED:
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


# --- --restart teardown ---------------------------------------------------------

def _teardown_ship_worktree(repo_root: Path, plan_name: str) -> tuple[bool, str]:
    """`--restart`'s own teardown: remove any ship worktree a previous run of
    this plan left behind, and delete both branches that could be standing
    in the way of the fresh one this run is about to create -- BEFORE
    anything else in this run reads either. Mutates nothing on GitHub.

    The real ship branch (the recorded one, a taken-over PR's head, or the
    working name) is virtually never the scaffold branch
    `worktree.ensure_run_worktree()` created the worktree on, and
    `worktree.remove_run_worktree()` only ever deletes THAT scaffold branch
    (`worktree.run_branch_name(..., segment=RunSegment.SHIP)`) as part of
    its own teardown -- so the real one needs its own, separate deletion
    here.

    Three candidates are swept, and the SAME three whether or not a
    directory is standing: the ledger's own `ship_branch` (read here, BEFORE
    the caller's `ledger.clear()`), the working name `run_ship_plan()` falls
    back to when the ledger names none, and -- only when there is a checkout
    left to read it from -- the branch the worktree actually stands on, the
    same read-it-now-rather-than-derive-it step
    `worktree.remove_unit_worktree()` already takes. That read is one more
    candidate rather than the only one, because it answers nothing on a
    detached `HEAD` and answers the scaffold branch on a run that failed
    right after creation, in both cases while a recorded ship branch is
    still standing. Each is deleted when it exists locally, so a branch this
    run would otherwise re-adopt or collide with cannot survive this
    teardown.

    The scaffold branch is deleted BY NAME unconditionally, whether or not a
    worktree directory was there to read at all -- a directory removed by
    hand leaves `remove_run_worktree()` unreached (it returns early when the
    path is not a directory, so it never reaches its own `git branch -D`),
    and `worktree._create_worktree_or_raise()`'s `git worktree add -b
    <branch>` fails outright on a branch that already exists -- so without
    this, every later run (including THIS one, right after this function
    returns) would fail at `ensure_run_worktree()` regardless of `--restart`.

    Fails closed: a worktree still present after the removal attempt ends
    this run with a failed result naming its path, rather than resuming into
    a tree whose `HEAD` this run did not choose -- discarding unpushed
    commits (what `--restart` asks for) is safe, resuming blind into
    whatever is left after a failed removal is not.
    """
    path = worktree.run_worktree_path(repo_root, plan_name, segment=worktree.RunSegment.SHIP)
    scaffold_branch = worktree.run_branch_name(plan_name, segment=worktree.RunSegment.SHIP)
    progress = ledger.load_progress(repo_root, plan_name, STAGE_NAME) or {}
    candidates = {progress.get("ship_branch"), f"{WORKING_BRANCH_PREFIX}{plan_name}"}
    if path.is_dir():
        # The read-back branch is one more candidate, not a replacement for
        # the derived two: a worktree on a detached `HEAD`, or one still on
        # the scaffold branch because its run failed right after creation,
        # reads back nothing deletable while a recorded ship branch stands.
        candidates.add(_current_branch(path))
        worktree.remove_run_worktree(repo_root, plan_name, segment=worktree.RunSegment.SHIP)
    for candidate in candidates:
        if candidate and candidate != scaffold_branch and _branch_exists_locally(repo_root, candidate):
            _shell.run(["git", "branch", "-D", candidate], repo_root, timeout=30)
    _shell.run(["git", "branch", "-D", scaffold_branch], repo_root, timeout=30)
    if path.is_dir():
        return False, (
            f"--restart could not remove the existing ship worktree at {path} -- "
            "refusing to resume into a tree this run did not choose"
        )
    return True, ""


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
    # `repo_root` -- never `workdir` from here on -- is the operator's own
    # checkout: everything that belongs to it (the ledger, `reasona.yml`,
    # the document itself, the START-UP scope check) is bound to it
    # explicitly throughout this function, exactly once this driver's own
    # git/gh work moves into its own ship worktree below.
    repo_root = Path(workdir).resolve()
    base_branch = base.split("/", 1)[1] if "/" in base else base
    plan_name = Path(plan_file).stem

    if resolved is None:
        from reasona.model_config import resolve_all

        resolved = resolve_all(workdir=repo_root, flags={"dev": dev_flag} if dev_flag else {})

    # Read by `_fail()` below, set once known -- `unit_count`/`undecided_count`
    # once `context` is known (right after preflight passes), `worktree_dir`
    # once the ship worktree exists. A rejection reached AFTER either point
    # still reports it instead of leaving the dataclass default, which would
    # read as "never happened" rather than "not yet known at this failure".
    unit_count = 0
    undecided_count = 0
    worktree_dir: Path | None = None
    baseline_note: str | None = None

    def _fail(reason: str, **kw) -> ShipPlanResult:
        kw.setdefault("unit_count", unit_count)
        kw.setdefault("undecided_count", undecided_count)
        kw.setdefault("worktree_path", str(worktree_dir) if worktree_dir is not None else None)
        kw.setdefault("baseline_note", baseline_note)
        return ShipPlanResult(plan_path=plan_file, passed=False, reason=reason, **kw)

    # `_baseline_fingerprints()` fails closed with a `RuntimeError` on a
    # nonzero `git status` exit (see `_status_porcelain()`'s own docstring)
    # -- correct for the scope checks that read it, but this function's own
    # contract is to always RETURN a `ShipPlanResult`, never raise. Contained
    # here, at the driver, the same way the two `_scope_violations()` calls
    # and the fix-role adapter's `gh_review.run_gh_review()` calls below are.
    try:
        baseline = _baseline_fingerprints(repo_root)
    except RuntimeError as exc:
        return _fail(f"could not read baseline git status: {exc}")

    # --- --restart: drop the ledger and tear the ship worktree down, before
    # anything below reads either -----------------------------------------
    # Nothing on GitHub is touched: the issue and PR the ledger named stay
    # exactly where they are for a human to close or reopen.
    if restart:
        teardown_ok, teardown_reason = _teardown_ship_worktree(repo_root, plan_name)
        if not teardown_ok:
            return _fail(teardown_reason)
        ledger.clear(repo_root, plan_name, [STAGE_NAME])
        # `refine-plan`'s own `clear_run()` unlinks `draft.orig.md` here too --
        # without this, a stale baseline from before this restart survives
        # it, and the very next resume compares the operator's untouched
        # copy against a baseline from a run this restart discarded, firing
        # the warning on a file the operator never touched.
        _drop_baseline_copy(repo_root, plan_name)

    progress = ledger.load_progress(repo_root, plan_name, STAGE_NAME) or {}
    ship_branch_from_ledger: str | None = progress.get("ship_branch")
    if ship_branch_from_ledger and not _branch_exists_locally(repo_root, ship_branch_from_ledger):
        console.report(STAGE_NAME, f"recorded ship branch {ship_branch_from_ledger!r} no longer exists -- starting fresh")
        ship_branch_from_ledger = None

    # The ref every state read below is taken against -- [key: resume-state-basis].
    # The recorded ship branch when the ledger names one and it still exists
    # locally, `HEAD` otherwise. Read as an explicit `ref` via git plumbing
    # (`git ls-tree`/`git log`/`git diff` against a named ref, never a
    # checkout) so none of these reads ever touch `repo_root`'s own checkout
    # -- a git worktree shares its refs with every sibling worktree, so a
    # branch standing in neither `repo_root` nor the ship worktree yet is
    # still readable this way.
    ref = ship_branch_from_ledger or "HEAD"

    # --- preflight, entirely against repo_root ---------------------------------
    ship_set_path = plan_doc._ship_set_path(plan_file, repo_root)
    try:
        tracked = _is_tracked(repo_root, ship_set_path, ref)
    except RuntimeError as exc:
        return _fail(f"could not read git tree state for {ship_set_path!r}: {exc}")
    try:
        working_tree_changed = _working_tree_changed(repo_root, ship_set_path, ref)
    except RuntimeError as exc:
        return _fail(f"could not read working tree state for {ship_set_path!r}: {exc}")
    try:
        diff_against_base = _diff_against_base(repo_root, base, ref)
    except RuntimeError as exc:
        return _fail(f"could not read git diff against {base!r}: {exc}")
    commits_ahead = _commits_touching(repo_root, base, ship_set_path, ref)

    result = plan_doc.preflight(
        plan_file=plan_file, repo_root=repo_root, tracked=tracked,
        working_tree_changed=working_tree_changed, commits_ahead=commits_ahead, branch=ref,
    )
    if not result.passed:
        return _fail(result.reason, state=result.state.value if result.state else None)

    # `PlanDocResult` types `state` and `context` optional for its REJECTION
    # shape (`_rejected()` builds several of them with neither), so a passing
    # result carries both by contract but not by type. Bound once here, right
    # after the one branch that proves the result passed, rather than
    # dereferenced unchecked at each of the many places below.
    if result.state is None or result.context is None:
        return _fail("preflight passed without a document state or a body context")
    doc_state = result.state.value
    context = result.context
    unit_count, undecided_count = len(context.units), context.open_decision_undecided
    body = plan_doc_body.build(context, issue_num=0)  # issue number unknown yet; rebuilt once known below

    # Checked once the document is known shippable, so a malformed plan is
    # reported as that rather than as a base problem, and the fetch this
    # makes is only paid for a plan that could actually ship.
    #
    # The two cases part here. A REVISED document is one both copies descend
    # from, so the revision is merged into what ships -- refusing it would
    # refuse the ordinary state of a plan whose own units revise it as they
    # go. An ADDED one shares no ancestor version with the operator's copy,
    # so nothing can reconcile them but a person reading both.
    seed_bytes: bytes | None = None
    operator_bytes: bytes | None = None
    absorb_detail = ""
    divergence = _base_divergence(repo_root, base=base, ship_set_path=ship_set_path, ref=ref)
    if divergence is not None:
        if divergence.added:
            return _fail(
                f"{ship_set_path} already exists on {base}, added since this checkout's base "
                f"commit ({divergence.merge_base[:12]}), and your copy does not descend from "
                "it -- the two were authored independently, so there is no common version to "
                "merge them against. Read both and reconcile them before shipping.",
                state=doc_state,
            )
        try:
            operator_bytes = (repo_root / ship_set_path).read_bytes()
        except OSError:
            operator_bytes = None
        seed_bytes, absorb_detail = _absorb_base_revision(
            repo_root, ours=operator_bytes, divergence=divergence, base=base, ship_set_path=ship_set_path,
        )
        if seed_bytes is None:
            return _fail(absorb_detail, state=doc_state)
        # Reported where it is actually USED, not here: seeding is skipped
        # when the ship branch already carries its own revision, and saying
        # "absorbed" for a merge nothing consumed would be a false record of
        # what shipped. The conflict above still refuses here, early, because
        # a refusal costs nothing either way.

    # --- start-up scope check, against repo_root --------------------------------
    try:
        violations = _scope_violations(
            repo_root, baseline=baseline, ship_set=result.ship_set, diff_against_base=diff_against_base,
        )
    except RuntimeError as exc:
        return _fail(f"could not read git status for the start-up scope check: {exc}", state=doc_state)
    if violations:
        return _fail(f"scope guard: {'; '.join(violations)}", state=doc_state)

    # --- baseline capture, before the ship worktree is (re)created -------------
    # `[key: resume-state-basis]`, decided (i): the operator's own copy is
    # not authoritative once a run has committed a revision -- a resume
    # after a fix-role cycle ALWAYS shows it differing from the branch, so a
    # rule that STOPPED on that difference would refuse every ordinary
    # resume. What a resume checks is the operator's copy against this
    # baseline instead: `refine-plan`'s own `setup()` rule (the same file, the
    # same comparison, `open_decisions.take_decisions()`) -- decisions are
    # carried into the branch's revision, any other edit ends the run. The
    # baseline is taken here, before the worktree exists, but the check
    # itself waits until `worktree_commits_ahead` is known below -- see that
    # comment for why. An `OSError` on the way in (a read-only source tree,
    # a full disk) is contained rather than raised: the check is worth
    # losing, this function's own always-return-a-`ShipPlanResult` contract
    # is not.
    draft_orig = _baseline_copy_path(repo_root, plan_name)
    repo_doc_path = Path(repo_root) / ship_set_path
    if not draft_orig.is_file() and repo_doc_path.is_file():
        try:
            draft_orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(repo_doc_path, draft_orig)
            _record_operator(repo_root, plan_name, "ship-plan-start", repo_doc_path.read_text(encoding="utf-8"))
        except OSError as exc:
            console.report(STAGE_NAME, f"could not capture the baseline copy at {draft_orig}: {exc}")
    elif draft_orig.is_file() and not plan_history.has_records(repo_root, plan_name):
        # A run this history did not exist for yet: its baseline is the
        # operator's text the run started from.
        _record_operator(repo_root, plan_name, "ship-plan-start", draft_orig.read_text(encoding="utf-8"))

    # --- create (or resume) the ship worktree, and rebind git/gh work to it ----
    try:
        worktree_dir, _scaffold_branch = worktree.ensure_run_worktree(
            repo_root, plan_name, base=base, segment=worktree.RunSegment.SHIP,
        )
    except RuntimeError as exc:
        # The reachable cause is a scaffold branch left standing with no
        # worktree on it (a directory removed by hand): `git worktree add
        # -b` refuses a branch that already exists, and only
        # `_teardown_ship_worktree()` deletes that name -- which is
        # `--restart`-only by design, since reconciling it silently would
        # discard whatever the branch carries without being asked. So the
        # failure names the way out rather than leaving it to be found in
        # `--help`, the same disposition `_with_recovery_hint()` takes for a
        # PR the ledger outlived.
        return _fail(
            f"could not create the ship worktree: {exc} -- re-run with --restart to "
            "tear down what is left of the previous run's ship worktree and its "
            "branches, discarding any unpushed commit sitting there. Nothing on "
            "GitHub is touched.",
            state=doc_state,
        )

    # Ordering is load-bearing: the recorded branch is checked out BEFORE
    # the ship set is ever seeded into the worktree (below), because seeding
    # leaves the document untracked there and `git checkout` refuses to
    # overwrite an untracked file with a tracked one of the same name.
    if ship_branch_from_ledger:
        code, out, err = _shell.run(["git", "checkout", ship_branch_from_ledger], worktree_dir, timeout=30)
        if code != 0:
            return _fail(
                f"could not check out recorded ship branch {ship_branch_from_ledger!r} "
                f"in the ship worktree: {(err or out).strip()[:200]}",
                state=doc_state,
            )

    # --- remaining reads, before any creation ----------------------------------
    known_issue = ledger.known_issue_number(repo_root, plan_name, STAGE_NAME)
    known_pr_url = ledger.known_pr_url(repo_root, plan_name, STAGE_NAME)

    pr_url = known_pr_url
    if pr_url is None:
        _dup_num, dup_url = gh_pr_mod.find_duplicate_pr(worktree_dir, title=body.pr_title, plan_name=plan_name)
        if dup_url:
            pr_url = dup_url

    # --- branch: take over an existing PR, or create a new one -----------------
    branch_created: bool | None
    if pr_url is not None:
        head, head_reason = _pr_head_branch(worktree_dir, pr_url)
        if head is None:
            return _fail(f"could not read PR head branch: {head_reason}", state=doc_state)
        if _current_branch(worktree_dir) != head:
            ok, reason = _take_over_branch(worktree_dir, head)
            if not ok:
                return _fail(f"could not take over PR head {head!r}: {reason}", state=doc_state)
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
        if _branch_exists_locally(worktree_dir, branch):
            code, out, err = _shell.run(["git", "checkout", branch], worktree_dir, timeout=30)
            if code != 0:
                return _fail(
                    f"could not check out existing local branch {branch!r}: {(err or out).strip()[:200]}",
                    state=doc_state,
                )
            branch_created = False
        else:
            ok, reason = _create_branch(worktree_dir, branch)
            if not ok:
                return _fail(f"could not create branch {branch!r}: {reason}", state=doc_state)
            branch_created = True

    # --- seed the ship set into the worktree ------------------------------------
    # Only when the branch now checked out there does NOT already carry a
    # revision of the document -- the same `commits_ahead` read preflight
    # took above (PR 1's `ref`-parameterised `_commits_touching()`), asked
    # again of the SAME question but now against whatever is actually
    # checked out in the worktree. On a first run that is the fresh
    # `RunSegment.SHIP` scaffold branch (or a fresh working name), which
    # trivially carries no such commit, so this always seeds. On a resume
    # onto a branch a previous run (or this run's own fix-role adapter)
    # already committed the document to, this is non-empty and seeding is
    # skipped -- an existence-only guard is not enough here: the revision
    # that must not be discarded lives on the BRANCH, not merely at a path,
    # so copying unconditionally would overwrite a fix-role revision the
    # watch already committed with the operator's older bytes and push a
    # revert onto the open PR's own head.
    commits_read_code, worktree_commits_ahead = _commits_touching_read(
        worktree_dir, base, ship_set_path, "HEAD",
    )
    # Read FAIL-CLOSED here, unlike `preflight()`'s own state classification
    # above: `_commits_touching()` reports a failed `git log` as an empty
    # commit list, which is a safe answer for classifying a state and an
    # unsafe one for the guard that decides whether to OVERWRITE the
    # worktree's copy. "Could not tell" read as "the branch carries no
    # revision" is exactly the revert this guard exists to prevent -- a
    # 60s timeout (`_shell.run()` maps it to exit 124, empty stdout) is the
    # reachable way to produce it.
    if commits_read_code != 0:
        return _fail(
            "could not read which commits the ship branch carries for "
            f"{ship_set_path} (git log exited {commits_read_code}) -- refusing to "
            "seed over a revision that may already be there",
            state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
        )

    wt_doc_path = worktree_dir / ship_set_path
    decisions_taken = False
    if not worktree_commits_ahead:
        try:
            # The seed and the baseline come from one read (§3.335): an edit
            # saved between two reads would reach the baseline and never the
            # seed, and delivery would drop it.
            if operator_bytes is None:
                operator_bytes = repo_doc_path.read_bytes()
            wt_doc_path.parent.mkdir(parents=True, exist_ok=True)
            if seed_bytes is not None:
                # The operator's copy with the base's own revision merged in
                # -- see `_absorb_base_revision()`. Copying the raw file here
                # is what reverted a merged revision on plan 56.
                wt_doc_path.write_bytes(seed_bytes)
                console.report(STAGE_NAME, absorb_detail)
            else:
                wt_doc_path.write_bytes(operator_bytes)
        except OSError as exc:
            return _fail(
                f"could not seed the ship set into the worktree at {wt_doc_path}: {exc}",
                state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
            )
        _rebase_baseline(draft_orig, operator_bytes)
    elif draft_orig.is_file():
        # Checked on the SAME fact seeding above just decided on --
        # `worktree_commits_ahead` non-empty means the branch, not the
        # operator's copy, is what ships -- rather than on mere ship-worktree
        # directory presence, which can disagree with it in both directions
        # (a kept worktree from a failed run whose branch carries no such
        # commit yet; a branch that survives by itself once the worktree and
        # its scaffold branch are both gone by hand). An unreadable baseline
        # costs the check and nothing else, for the reason its capture above
        # gives.
        try:
            current = repo_doc_path.read_bytes() if repo_doc_path.is_file() else None
            changed_since_baseline = current != draft_orig.read_bytes()
        except OSError as exc:
            console.report(STAGE_NAME, f"could not read the baseline copy at {draft_orig}: {exc}")
            changed_since_baseline = False
        if changed_since_baseline:
            # Read nowhere and overwritten on delivery otherwise: a decision
            # joins the branch's revision, anything else ends the run.
            # Decoded as `read_text()` does, line endings made LF, so it
            # compares with the other two and matches the other operator
            # records; the copy keeps its own line ending when written back.
            operator = plan_doc.as_text(current or b"", errors="replace")
            try:
                revised, keys = open_decisions.take_decisions(
                    draft_orig.read_text(encoding="utf-8"), operator, wt_doc_path.read_text(encoding="utf-8"),
                )
                plan_doc.rewrite(wt_doc_path, revised)
                # The bytes the decision came from, not a second read: an
                # edit saved after it would become the baseline unread, and
                # delivery would drop it (§3.336).
                draft_orig.write_bytes(current or b"")
                _record_operator(repo_root, plan_name, "ship-plan-decisions", operator)
            except open_decisions.DecisionEditError as exc:
                return _fail(
                    f"{repo_doc_path} was edited since this run started ({exc}) -- a resumed ship takes only "
                    f"`decided:` tags from it; undo the other edits, or make them in the ship worktree's copy "
                    f"at {wt_doc_path}",
                    state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
                )
            except OSError as exc:
                return _fail(
                    f"could not carry decisions from {repo_doc_path} into {wt_doc_path}: {exc}",
                    state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
                )
            if keys:
                decisions_taken = True
                baseline_note = f"took the decision(s) on {', '.join(keys)} from {repo_doc_path}"

    # Re-taken here, once the ship set is in place, rather than reusing
    # `baseline` (`repo_root`'s own) -- the post-commit scope check and the
    # fix-role adapter's own post-dispatch check both run against the
    # worktree from here on, and a `repo_root` baseline would compare two
    # different trees.
    try:
        worktree_baseline = _baseline_fingerprints(worktree_dir)
    except RuntimeError as exc:
        return _fail(
            f"could not read baseline git status for the ship worktree: {exc}",
            state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
        )

    def _identity_violation(step: str) -> str | None:
        """`ship_plan`'s own equivalent of `run_final_stage()`'s identity
        invariant: `final_phase.create_pr()` and `gh_review.run_gh_review()`
        both push `HEAD`, and `final_phase.squash_merge()` runs `gh pr merge`
        with no PR selector -- all three act on the CURRENT checkout (the
        ship worktree), so a mismatch here would push to, or merge, the
        wrong PR. Checked immediately before each."""
        current = _current_branch(worktree_dir)
        if current == branch:
            return None
        return f"checked-out branch {current!r} drifted from the PR's head branch {branch!r} before {step}"

    ledger.save_progress(repo_root, plan_name, STAGE_NAME, {"ship_branch": branch})

    # --- stage + commit, skipped only when the WORKTREE's branch already
    # carries the ship-set commit (`worktree_commits_ahead` above) -- unlike
    # `doc_state`, which classifies `repo_root`'s `ref` and says nothing
    # about what the ship worktree's own branch (cut from `origin/<base>`)
    # holds. `_stage_and_commit()` treats an unchanged worktree as
    # `NOTHING_STAGED`, a success, so running it unconditionally would be
    # just as safe; the guard here is kept as a cheap skip.
    if doc_state != "committed" or not worktree_commits_ahead or decisions_taken:
        commit_outcome, reason = _stage_and_commit(worktree_dir, ship_set_path, body.pr_title)
        if commit_outcome is CommitOutcome.FAILED:
            return _fail(reason, state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch)
        # `_committed_file_names()` is asked only of a commit THIS call
        # actually made -- `NOTHING_STAGED` means the branch already carries
        # this revision (a resume onto a branch a fix-role cycle already
        # committed to, the state the old in-place driver could never
        # reach), success here, nothing to verify a commit's own contents
        # against.
        if commit_outcome is CommitOutcome.COMMITTED:
            committed_paths = _committed_file_names(worktree_dir)
            if committed_paths != [ship_set_path]:
                return _fail(
                    f"commit carried more than the ship-set: {committed_paths}",
                    state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
                )

    # Re-checked regardless of whether THIS run performed the commit above --
    # taking over an EXISTING PR's head branch (the branch-resolution block
    # above) can land the worktree's checkout on a DIFFERENT branch than the
    # one seeded above, whose content the seed step never saw. Cheap when
    # nothing changed: a fresh `_diff_against_base()` against the same
    # branch just re-derives what the seed step already found clean. Reads
    # the WORKTREE and the WORKTREE baseline -- the branch this check was
    # added to inspect (a taken-over PR head) is checked out there, and the
    # commit was made there.
    try:
        post_commit_violations = _scope_violations(
            worktree_dir, baseline=worktree_baseline, ship_set=result.ship_set,
            diff_against_base=_diff_against_base(worktree_dir, base),
        )
    except RuntimeError as exc:
        return _fail(
            f"could not read git status for the post-commit scope check: {exc}",
            state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
        )
    if post_commit_violations:
        return _fail(
            f"scope guard after commit: {'; '.join(post_commit_violations)}",
            state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch,
        )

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
            worktree_dir, title=body.issue_title,
            identity=gh_pr_mod.title_identity("docs", context.subject),
        )
        if dup_issue is not None:
            issue_num, issue_reason = dup_issue, "issue already open"
        else:
            issue_num, issue_reason = gh_pr_mod.create_issue(worktree_dir, title=body.issue_title, body=body.issue_body)
        if issue_num is None:
            return _fail(issue_reason, state=doc_state, branch=branch, branch_created=branch_created, ship_branch=branch)
        ledger.mark_issue_created(repo_root, plan_name, STAGE_NAME, issue_num)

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
            worktree_dir, issue_num=issue_num, subject=context.subject,
        )
        if renamed is None:
            return _fail(
                f"could not rename {branch!r} to {desired!r}: {rename_reason}",
                state=doc_state, branch=branch, branch_created=branch_created,
                ship_branch=branch, issue_num=issue_num,
            )
        branch = renamed
        # Re-checkpointed immediately: an interrupted run must resume onto
        # the name it actually stands on, not the working one it left.
        ledger.save_progress(repo_root, plan_name, STAGE_NAME, {"ship_branch": branch})

    # --- PR ------------------------------------------------------------------------
    if (reason := _identity_violation("the PR-creating push")) is not None:
        return _fail(
            reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num,
        )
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
    sync_ok, sync_reason = final_phase_mod.sync_main(worktree_dir, base=base)
    if not sync_ok:
        return _fail(
            f"could not merge {base} in before opening the PR: {sync_reason}",
            state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num,
        )
    push_ok, push_reason = _push_branch(worktree_dir, branch)
    if not push_ok:
        return _fail(
            _orphaned_push_reason(worktree_dir, branch, push_reason), state=doc_state, branch=branch,
            branch_created=branch_created, ship_branch=branch, issue_num=issue_num,
        )
    pr_url, pr_reason = final_phase_mod.create_pr(
        # `pr_url` (not `known_pr_url`, which is `None` whenever a DUPLICATE
        # check -- not the ledger -- is what found this PR) is the value
        # this driver actually holds; passing it for both sources means
        # `create_pr()`'s own remembered-URL fallback no longer depends on
        # the takeover above having already put `gh pr view` back in reach.
        worktree_dir, title=body.pr_title, body=body.pr_body, head=branch, base=base_branch, known_pr_url=pr_url,
    )
    if pr_url is None:
        return _fail(
            pr_reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num,
        )
    if known_pr_url is None:
        ledger.mark_pr_created(repo_root, plan_name, STAGE_NAME, pr_url)
    pr_num_match = re.search(r"/pull/(\d+)\s*$", pr_url)
    if pr_num_match is None:
        # `gh_review.run_gh_review()` types `pr_num` as a plain `int` and
        # uses it to build API paths (`issues/{pr_num}/comments`) and
        # `watch.take_snapshot()` calls -- letting `None` through here would
        # not fail until one of those, far from the actual cause (an
        # unparsable `pr_url`). Failing right here names that cause instead.
        return _fail(
            f"could not parse a PR number out of {pr_url!r}", state=doc_state,
            branch=branch, branch_created=branch_created, ship_branch=branch,
            issue_num=issue_num, pr_url=pr_url,
        )
    pr_num = int(pr_num_match.group(1))

    dev_limits = config_file.resolve_limits(
        config_file.SHIP_PLAN, project_cfg=config_file.load_project(repo_root), global_cfg=config_file.load_global(),
    )
    actual_title, actual_body, view_reason = gh_pr_mod._view_meta(worktree_dir, kind="pr", ref=pr_url)
    if view_reason:
        actual_title, actual_body = body.pr_title, body.pr_body
    pr_violations = gh_pr_mod.validate_pr_meta(title=actual_title, body=actual_body, issue_num=issue_num)
    if pr_violations:
        repaired, repair_reason = gh_pr_mod.repair_pr(
            worktree_dir, pr_url=pr_url, title=body.pr_title, body=body.pr_body, issue_num=issue_num,
            max_attempts=dev_limits["pr_repair_attempts"],
        )
        if not repaired:
            return _fail(
                f"pr-meta violation: {pr_violations}; {repair_reason}", state=doc_state,
                branch=branch, branch_created=branch_created, ship_branch=branch,
                issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
            )

    # --- identity invariant: standing on the PR's own head branch ------------------
    if (reason := _identity_violation("gh-review")) is not None:
        return _fail(
            reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        )

    # --- gh-review watch, with the fix-role adapter installed -----------------------
    # Constructed fresh on every invocation of this driver, never restored
    # from the ledger: `ship_branch` alone is enough to resume. That gives a
    # re-run its allowance back -- the rule `run-plan` applies too: its
    # `ledger.reset_allowances()` drops every unit's budget at the top of a
    # run, since a budget bounds one invocation, not a unit's whole life.
    # Within one run every watch spends from this one object.
    budget = FixBudget()
    watch_pass = 0

    def _watch(head_sha: str) -> str | None:
        """One gh-review watch over the PR, `head_sha` being what the push
        before it landed -- see `run_gh_review()`'s own `initial_head_sha`
        docstring for why its settle window needs it rather than starting
        blind. Every watch goes through here, so each gets a fresh adapter
        namespaced by its own `watch_pass` (`run_gh_review()` restarts its
        cycle counter at 1 on every call -- see `_build_fix_role_adapter()`)
        and gh-review's fold stays off (`FixCommit.ROLE`): the adapter
        commits the ship-set itself. Returns why it failed, `None` if it
        passed.

        The fix-role adapter's own post-dispatch check (`_delta()`) reads
        `_status_porcelain()` directly, not through `_scope_violations()` --
        same fail-closed `GitStatusError` on a nonzero `git status` exit,
        contained here for the same reason. `_gh_review_runtime_error_reason()`
        only names that cause when the exception actually IS one -- see
        `GitStatusError`'s own docstring."""
        nonlocal watch_pass
        watch_pass += 1
        adapter = _build_fix_role_adapter(
            plan_file=str(wt_doc_path), ship_set=result.ship_set, baseline=worktree_baseline,
            repo_root=repo_root, watch_pass=watch_pass,
        )
        try:
            review = gh_review.run_gh_review(
                workdir=worktree_dir, repo_workdir=repo_root, pr_url=pr_url, pr_num=pr_num, pr_title=body.pr_title,
                resolved=resolved, rundir=ledger.unit_dir(repo_root, plan_name, STAGE_NAME),
                budget=budget, max_wait_seconds=gh_review_max_wait_seconds, base=base, run_role_fn=adapter,
                scope=config_file.SHIP_PLAN, stage_name=STAGE_NAME, plan_name=plan_name,
                fix_commit=gh_review.FixCommit.ROLE, initial_head_sha=head_sha,
                sync_conflict=gh_review.SyncConflict.FAIL,
            )
        except FixHalted as exc:
            return f"fix-role halted: {exc.reason}"
        except RuntimeError as exc:
            return _gh_review_runtime_error_reason(exc)
        if not review.passed:
            return _with_recovery_hint(review.reason)
        return None

    # The PR-creating push above landed this sha.
    if (watch_reason := _watch(_head_sha(worktree_dir))) is not None:
        return _fail(
            watch_reason, state=doc_state, branch=branch, branch_created=branch_created,
            ship_branch=branch, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        )

    base_outcome = ShipPlanResult(
        plan_path=plan_file, passed=True, reason="",
        state=doc_state, issue_num=issue_num, pr_num=pr_num, pr_url=pr_url,
        branch=branch, branch_created=branch_created, ship_branch=branch,
        unit_count=len(context.units), undecided_count=context.open_decision_undecided,
        worktree_path=str(worktree_dir), baseline_note=baseline_note,
    )

    if not merge:
        base_outcome.reason = "merge not requested (pass merge=True or omit --no-merge to squash-merge)"
        return base_outcome

    # --- up-to-date gate, retried within the attempt limit --------------------------
    def _sync_until_fresh() -> str | None:
        """Merge `base` in until the branch is up to date with it, pushing
        and re-watching every merge that moved the head. Returns why it
        could not, `None` once fresh."""
        fetch_ok, fetch_reason = _fetch_base(worktree_dir, base)
        if not fetch_ok:
            return fetch_reason
        # Re-resolved here rather than read off the `dev_limits` dict above:
        # that one was loaded before `run_gh_review()`, which can watch a slow
        # CI queue for the whole `gh_review_max_wait_s` budget. An operator who
        # edits `reasona.yml` during that watch expects the gate below to see
        # it, the same as every other live `dev-limits` read in this project.
        final_phase_rounds = config_file.resolve_limit(
            config_file.SHIP_PLAN, "final_phase_rounds", project_cfg=config_file.load_project(repo_root), global_cfg=config_file.load_global(),
        )
        gate_reason = "the gate never ran"  # `final_phase_rounds` of 0 skips the loop body entirely
        for _ in range(final_phase_rounds):
            fresh, gate_reason = final_phase_mod.is_up_to_date(worktree_dir, base=base)
            if fresh:
                return None
            head_before = _head_sha(worktree_dir)
            sync_ok, sync_reason = final_phase_mod.sync_main(worktree_dir, base=base)
            if not sync_ok:
                return f"could not merge {base} in: {sync_reason}"
            head_after = _head_sha(worktree_dir)
            # A failed read on either side (`_head_sha()` returns "" on error)
            # must not be read as "nothing changed" -- see the identical
            # fail-open risk on `pre_merge_head` in the merge round below.
            if head_before and head_after and head_after == head_before:
                continue
            if (id_reason := _identity_violation("the re-watch after syncing base in")) is not None:
                return id_reason
            # `sync_main()` just committed a merge of `base` in, locally --
            # pushed here, explicitly, rather than left for `run_gh_review()`
            # below: that call only pushes when its own fix-role adapter has
            # something actionable to dispatch (see `gh_review.py`'s "one
            # push per cycle" rule), so a CLEAN re-watch would otherwise
            # never push the synced merge commit at all, and the squash-merge
            # that follows would ship whatever the remote PR still holds --
            # stale, not the up-to-date tree this gate exists to guarantee.
            push_ok, push_reason = _push_branch(worktree_dir, branch)
            if not push_ok:
                return push_reason
            # The sync-merge push just above landed this sha.
            if (watch_reason := _watch(_head_sha(worktree_dir))) is not None:
                return watch_reason
        # Carries the gate's OWN last reason, not the round count alone --
        # `final_phase.run_final_stage()`'s equivalent exhaustion path reports
        # the specific `is_up_to_date()` failure for the same reason: "did not
        # converge" names when the driver gave up, never what it gave up on.
        return f"up-to-date gate did not converge after {final_phase_rounds} attempt(s): {gate_reason}"

    # --- gate -> squash message -> pre-merge push -> merge, one round at a time -------
    # `run_final_stage()`'s own shape: a merge refused as a race
    # (`final_phase.is_merge_race_failure()`) re-enters the round, so the gate
    # fetches and merges in whatever `base` did since it last looked and the
    # merge is attempted on that. The same `gh pr merge` retried as is meets
    # `not up to date` or `base branch was modified` again. Any other refusal
    # ends the run at once. A fix the watch after the pre-merge push leaves
    # off `origin` re-enters it too (see there). Bounded by
    # `final_phase_rounds`, read live every round.
    merge_round = 0
    while True:
        merge_round += 1
        rounds_cap = config_file.resolve_limit(
            config_file.SHIP_PLAN, "final_phase_rounds", project_cfg=config_file.load_project(repo_root), global_cfg=config_file.load_global(),
        )
        if (gate_failure := _sync_until_fresh()) is not None:
            base_outcome.passed, base_outcome.reason = False, gate_failure
            return base_outcome

        # Routed through the same neutralizer `plan_doc_body._build_changes()`
        # applies to a unit title before it reaches the PR body's own `##
        # Changes` bullets -- the plan's stated reason for sharing this list is
        # that "the squash body and the PR body cannot describe the change
        # differently", which a raw `#12`-shaped title would break twice: the
        # two bodies would read the reference differently (rendered vs. escaped)
        # and the raw form would put a closing reference into the squash body
        # `squash.guard()`'s own B1 exists to reject.
        body_lines = [plan_doc_body._neutralize_refs(u.title) for u in context.units]
        # The manifest above is identical between two revisions of one plan, so
        # on an update the body also names what THIS revision touched -- see
        # `plan_doc_body.revised_sections()` for the two indistinguishable
        # commits that motivated it. A new document needs no such line: its
        # whole content is the revision.
        if doc_state == plan_doc.DocState.UPDATE.value:
            touched = plan_doc_body.revised_sections(
                (worktree_dir / ship_set_path).read_text(encoding="utf-8"),
                _revised_lines(worktree_dir, base, ship_set_path),
            )
            if touched:
                body_lines.append(
                    "Revised: " + ", ".join(plan_doc_body._neutralize_refs(t) for t in touched)
                )
        msg, msg_reason = final_phase_mod.build_squash_message(
            unit_type="docs", title=context.subject, body_lines=body_lines, plan_name=plan_name,
        )
        if msg is None:
            base_outcome.passed, base_outcome.reason = False, msg_reason
            return base_outcome

        if (id_reason := _identity_violation("the merge")) is not None:
            base_outcome.passed, base_outcome.reason = False, id_reason
            return base_outcome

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
        pre_merge_head = _head_sha(worktree_dir)
        # Read BEFORE the push: afterwards the remote necessarily equals the
        # local head, so a comparison made then could never tell an
        # "Everything up-to-date" no-op from a push that actually moved
        # `origin` (and so raised the `pull_request` event the watch below
        # exists to read).
        remote_before_push = _remote_branch_head(worktree_dir, branch)
        push_ok, push_reason = _push_branch(worktree_dir, branch)
        if not push_ok:
            base_outcome.passed, base_outcome.reason = False, push_reason
            return base_outcome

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
        # re-confirm what the previous one already passed. A failed local-head
        # read (`_head_sha()` returns "" on error) is not that no-op case --
        # it means whether the push moved `origin` is unknown, so it watches
        # rather than silently skipping (fail-closed, matching `_status_porcelain()`
        # and `_diff_against_base()` elsewhere in this module).
        if not pre_merge_head or remote_before_push != pre_merge_head:
            if (watch_reason := _watch(pre_merge_head)) is not None:
                base_outcome.passed, base_outcome.reason = False, watch_reason
                return base_outcome
            # `run_gh_review()` normally pushes its own fix, but its
            # backlog-cleanup branch treats a failed push as non-fatal and
            # returns green anyway, leaving that fix local. Pushing it here
            # would wake the bots on a head no watch reads, so the round
            # re-enters instead -- `run_final_stage()` does the same on a head
            # its post-push watch moved -- and the next pre-merge push carries
            # the fix under a watch. Keyed on `origin` rather than on the head
            # moving: a fix gh-review pushed itself was read by that same
            # watch, and there is no audit here to re-run on it. An unreadable
            # `origin` (`None`) re-enters too.
            if _remote_branch_head(worktree_dir, branch) != _head_sha(worktree_dir):
                if merge_round < rounds_cap:
                    continue
                base_outcome.passed = False
                base_outcome.reason = (
                    "a fix the watch after the pre-merge push made is still not on origin after "
                    f"final_phase_rounds ({rounds_cap}) round(s) -- merging would drop it and "
                    "pushing it would ship a head no watch read"
                )
                return base_outcome

        merged, merge_reason = _merge_when_ready(
            worktree_dir, msg, pr_num=pr_num, repo_root=repo_root, queue_wait_seconds=gh_review_max_wait_seconds,
        )
        base_outcome.merge_reason = merge_reason
        if merged:
            break
        race = final_phase_mod.is_merge_race_failure(merge_reason)
        stuck = final_phase_mod.unmergeable_reason(
            worktree_dir, pr_url=pr_url, pr_num=pr_num, base=base, refusal=merge_reason,
        ) if race else None
        if not race or stuck is not None or merge_round >= rounds_cap:
            base_outcome.passed = False
            base_outcome.reason = stuck or merge_reason
            return base_outcome

    base_outcome.merged = True
    base_outcome.reason = merge_reason
    base_outcome.merge_sha = _merge_commit_sha(worktree_dir, pr_url)
    # Before the cleanup below removes the worktree holding what shipped.
    base_outcome.decision_audit = _audit_decisions(repo_root, plan_name, wt_doc_path)
    base_synced, branch_deleted, kept_worktree, cleanup_reason = _cleanup_after_merge(
        worktree_dir, repo_root, plan_name=plan_name, ship_set_path=ship_set_path, ship_branch=branch, base=base,
    )
    base_outcome.base_synced = base_synced
    base_outcome.branch_deleted = branch_deleted
    base_outcome.worktree_path = str(kept_worktree) if kept_worktree is not None else None
    if cleanup_reason:
        base_outcome.cleanup_warning = cleanup_reason
    # The whole ledger entry, not just `clear_progress()`'s own `progress`
    # row: `mark_issue_created()`/`mark_pr_created()` would otherwise still
    # name this now-merged PR and its now-deleted head branch, and a LATER
    # `ship-plan` run on the same document (state `update`) would read that
    # stale `pr_url` as a takeover target it can never reach.
    ledger.clear(repo_root, plan_name, [STAGE_NAME])
    # This run's own resume state is dropped for good on the merged path --
    # the resume check's own baseline goes with it, so a LATER
    # `ship-plan` run on the same document re-takes it fresh rather than
    # comparing against a merge this run has already delivered.
    _drop_baseline_copy(repo_root, plan_name)
    return base_outcome
