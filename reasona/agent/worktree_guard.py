"""Detects and reverts a change a READ-ONLY role left in its unit
worktree, for one STEP -- one dispatch, or one batch of dispatches sharing
the same worktree -- rather than for one dispatch alone.

**Why this is needed now, and was not before.** A review/scan/audit agent
used to run inside a nested worktree the former framework created for that one task,
with merge-back wired only for the dev role's work -- so a reviewer that
touched a file had no path back to the unit branch even if it tried.
Nested worktrees are gone (docs/plans/01-native-agent-provider.md's background
section, *Defect classes that disappear with the removal* -- §3.20/§3.21 trace
the merge-back failure that nested layer itself caused), and this project's own
dispatcher now runs every role directly in the unit's own worktree. That
removes a layer of accidental isolation along with the defects it caused;
this module is the deliberate replacement for the one property worth
keeping -- a role with no business writing code cannot leave code behind.

**What "changed" means, and what reverting does.** State is `HEAD` plus
`git status --porcelain` -- a new commit moves `HEAD`; a dirty tracked file
shows up in the porcelain output either way. Reverting is `git reset
--hard <captured HEAD>` followed by `git clean -fd`: the reset undoes a
tracked-file change or a rogue commit, and the clean removes an untracked
file or directory a role should not have been able to create either --
plain `-fd`, never `-x`/`-X`, so a `.gitignore`d path (a per-worktree build
or cache directory) is never touched. A role's own output file -- always
written to the top-level `workdir`'s log directory by absolute path
(`pr_cycle.run_role`'s own convention), never inside a unit worktree at
all -- is never in scope to begin with, guard or no guard.

**Why step scope, not dispatch scope.** A per-dispatch guard (this
module's own shape before dev-ralf 0.25.0) is correct only while a step's
dispatches run strictly sequentially. The moment two read-only roles share
one worktree concurrently, one role's "after" snapshot contains the
other's still-running activity, and the first to return would `reset
--hard` the worktree out from under the second -- deleting the working
state of a role that did nothing wrong. `capture()`/`enforce()` are
themselves dispatch-count-agnostic (they only compare `workdir` state
before/after); it is the CALLER (`reasona.pr_cycle.run_pr_cycle()`'s
review/recheck/scan batches, `reasona.final_phase.run_final_audit()`'s
single-role step) that now calls this pair once per step instead of once
per dispatch, and treats every role the step ran as untrusted on a trip --
"there is no way to attribute a mid-batch write to one of N concurrently-
running processes sharing the same worktree."

**What happens to the step's own verdict after a revert.** `##
Open decisions (human)` -> `guard-action` named three options and this
module originally picked "revert, then classify `ERROR`"; 0.25.0 revises
that once concurrency is in scope: a tripped step is now classified
`INCONCLUSIVE`, not `ERROR` -- `ERROR` is `cycle_gate.evaluate()`'s hard
`abort`, but a guard trip is the same "verification did not run" condition
`INCONCLUSIVE` already covers, and reuses its bounded retry (dev-ralf's own
`MAX_INCONCLUSIVE_ATTEMPTS`) instead of a fresh, undocumented one.
Exhausting that budget aborts the unit with the step named and the guard's
own `detail` as the reason.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from reasona import role_preamble

#: Same set `role_preamble`/`reasona.agent.dispatch` already use to
#: classify a role as code-writing -- one authority, one more consumer.
WRITE_ALLOWED_ROLES = role_preamble.DEV_ROLES


def role_may_write(role: str) -> bool:
    return role in WRITE_ALLOWED_ROLES


@dataclass(frozen=True)
class WorktreeState:
    head: str | None
    porcelain: str


@dataclass(frozen=True)
class GuardResult:
    violated: bool
    detail: str | None = None


def _git(workdir: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), *args],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def capture(workdir: Path) -> WorktreeState:
    """Snapshot `HEAD` and the working tree, before a role dispatches."""
    head = _git(workdir, "rev-parse", "HEAD")
    status = _git(workdir, "status", "--porcelain")
    return WorktreeState(head=head.strip() if head else None, porcelain=status or "")


def enforce(*, workdir: Path, before: WorktreeState) -> GuardResult:
    """Re-capture state and compare against `before`. When the worktree
    changed, revert it -- a tracked-file modification, a rogue commit, and
    a newly created untracked file all alike, via `git reset --hard` to
    the captured `HEAD` followed by `git clean -fd` -- and return the
    violation so the caller can classify the STEP accordingly.

    Callers should only bracket a step whose every dispatched role
    `role_may_write()` says may NOT write -- a write-allowed role's own
    commits are the point of dispatching it, not something to compare
    against. `before`/`after` cover the whole step's worktree state, not
    any one dispatch's, so `capture()` must be called once before the
    step's first dispatch and this function once after its last.
    """
    after = capture(workdir)
    if before.head == after.head and before.porcelain == after.porcelain:
        return GuardResult(violated=False)

    detail = (
        "read-only role modified the worktree "
        f"(HEAD {before.head!r} -> {after.head!r}); reverted"
    )
    if before.head:
        _git(workdir, "reset", "--hard", before.head)
    # `reset --hard` alone undoes a tracked-file change or a rogue commit,
    # but leaves a NEW untracked file exactly where the role created it --
    # a read-only role is not supposed to create files any more than it is
    # supposed to edit them. Plain `-fd` (never `-x`/`-X`) removes an
    # untracked file and directory but never touches a `.gitignore`d path,
    # so a per-worktree build/cache directory the role never wrote to
    # survives the revert.
    _git(workdir, "clean", "-fd")
    return GuardResult(violated=True, detail=detail)
