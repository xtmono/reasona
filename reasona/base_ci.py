"""Whether a pre-PR CI failure is the base's own rather than the unit's.

A check can turn red on the base with no commit at all: a dependency audit
reads an advisory database that changes under it. target-repo plan
66-2 (2026-10-15) met one -- RustSec advisories against `rustls` turned
`make audit` red on main while six units were in their final stage. Each
unit's pre-PR fix bumped the lockfile on its own, a final audit then had it
reverted as a dependency change outside the unit, and GitHub CI failed on
the revert. A failure the base carries has one fix, made once, on the base.

`gh_pr.run_gh_pr()` asks here before it spends a fix round on a red full
CI: the same command runs on a detached checkout of the commit the unit
merged from the base, and a base red on the same target ends the unit with
that reason instead of a fix.

One run per base commit and command, for the life of the process. The
units of one wave share a base and fail on it together; the first runs it
and the rest read its result, waiting on the lock while it runs. Nothing is
kept across processes: a resumed run asks again, so a base fixed in the
meantime, or a base run that failed for a reason of its own, is not read
back.
"""

from __future__ import annotations

import threading
from pathlib import Path

from reasona import _shell, ci_gate, worktree

_LOCK = threading.Lock()
_RUNS: dict[tuple[str, str], ci_gate.CiRun] = {}


def run_on_base(
    workdir: str | Path, *, repo_workdir: str | Path, plan_name: str, base: str, command: str, timeout: int,
) -> tuple[str, ci_gate.CiRun] | None:
    """`command` run on the commit `workdir` last merged from `base`, with
    that commit's sha. `None` when no such commit resolves -- nothing ran.

    The merge base, not `base` itself: the ref may have moved since the
    unit synced, and a base fixed after that would clear a failure the
    unit still carries."""
    code, out, _ = _shell.run(["git", "merge-base", "HEAD", base], Path(workdir), timeout=30)
    sha = out.strip()
    if code != 0 or not sha:
        return None

    key = (sha, command)
    with _LOCK:
        if key not in _RUNS:
            try:
                with worktree.base_checkout(repo_workdir, plan_name, sha) as path:
                    _RUNS[key] = ci_gate.run_full(path, command, timeout=timeout)
            except RuntimeError:
                return None
        return sha, _RUNS[key]


def shares_failure(unit: ci_gate.CiRun, base: ci_gate.CiRun) -> bool:
    """Whether the base fails where the unit does.

    Compared by make target when both name one: `make -j` stops on
    whichever gate fails first, so a base red on `audit` says nothing about
    a unit red on `test`. A command that is not make names none, and the
    base failing at all is then the only comparison there is. A base run
    that did not finish shares nothing."""
    if unit.outcome is not ci_gate.CiOutcome.FAIL or base.outcome is not ci_gate.CiOutcome.FAIL:
        return False
    if unit.target and base.target:
        return unit.target == base.target
    return True
