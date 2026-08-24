"""Detects and reverts a change a READ-ONLY role's dispatch left in its
unit worktree.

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
shows up in the porcelain output either way. `git reset --hard <captured
HEAD>` undoes both in one step and never touches an untracked file, so a
role's own output file -- always written to the top-level `workdir`'s log
directory by absolute path (`pr_cycle.run_role`'s own convention), never
inside a unit worktree at all -- is never in scope to begin with, guard or
no guard.

**What happens to the dispatch's own verdict after a revert.** `##
Open decisions (human)` -> `guard-action` names three options; this module
picks the first -- revert, then classify the dispatch `ERROR` rather than
trusting whatever the role reported -- because a role that violated the one
constraint its role kind carries (`role_preamble`'s `READ-ONLY` clause) has
already shown its output cannot be taken at face value, the same reasoning
`role_preamble`'s own docstring gives for defaulting `_build_role_description`
to the read-only block: "a role wrongly told it may write can dirty a
worktree nothing expected it to touch."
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
    """Re-capture state and compare against `before`. When the role that
    just ran was not allowed to write and the worktree changed, revert it
    (tracked-file modifications and any new commit alike, via a single
    `git reset --hard` to the captured `HEAD`) and return the violation so
    the caller can classify the dispatch accordingly.

    Callers should only invoke this for a role `role_may_write()` says may
    NOT write -- a write-allowed role's own commits are the point of
    dispatching it, not something to compare against.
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
    return GuardResult(violated=True, detail=detail)
