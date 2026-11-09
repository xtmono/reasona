"""Whether a CI failure is the base's own rather than the unit's.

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

A failure that only GitHub's runner shows has no local command to run on
the base. Plan 66-3 (2026-10-15) met one: the runner's `stable` toolchain
moved, its cache key changed, and one test turned red on six PRs within six
minutes -- each unit's gh-review fix then changed the same test on its own.
`gh_review.plan_ci_response()` records each failed check here instead, and
a second unit of the plan failing the same check the same way
(`record_gh_failure()`) is evidence enough that the failure is not its own.
The first unit to fail has no witness yet and gets its fix, and keeps
getting it when it fails again: a later unit held on its account is no
second witness. Every later one is held. Kept for the process too, for the
same reason.
"""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path

from reasona import _shell, ci_gate, worktree

_LOCK = threading.Lock()
_RUNS: dict[tuple[str, str], ci_gate.CiRun] = {}

#: How many of a failed log's last lines `record_gh_failure()` compares --
#: where a runner prints what failed. Above them, units differ in what they
#: compiled and downloaded, and in what order.
SIGNATURE_LINES = 30

#: A line that says something failed, wherever in the log it is. `go test`
#: names the failing test far above its end, which is one summary line per
#: package -- the same in every unit of a plan.
_FAILURE_RE = re.compile(r"\b(?:fail|failed|failure|error|panic|panicked)\b", re.I)

#: What differs between two runs of one failure: the runner's line
#: timestamp, colour codes, and every number (a duration, a thread id, a
#: line shifted by an unrelated edit).
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d\d-\d\dT\S+Z ?")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_NUMBER_RE = re.compile(r"\d+")

_FAILURES_LOCK = threading.Lock()
#: Each key's units in the order they first recorded it.
_FAILURES: dict[tuple[str, str, str], list[str]] = {}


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


def record_gh_failure(plan_name: str, unit: str, check: str, log: str) -> list[str]:
    """Record that `unit` failed GitHub's `check` with `log`, and return the
    other units of `plan_name` that failed it the same way, sorted.

    The same way: the last `SIGNATURE_LINES` lines and every line that
    says something failed, compared as a set once `_signature_line()` drops
    what varies between runs. A set, because a job interleaves stdout and
    stderr in no fixed order.

    The unit that recorded the key first shares with nobody: the others
    were held on its account, so they witness nothing about it."""
    key = (plan_name, check, _signature(log))
    with _FAILURES_LOCK:
        units = _FAILURES.setdefault(key, [])
        if unit not in units:
            units.append(unit)
        if unit == units[0]:
            return []
        return sorted(set(units) - {unit})


def _signature(log: str) -> str:
    lines = [line for line in map(_signature_line, log.splitlines()) if line]
    failed = {line for line in lines if _FAILURE_RE.search(line)}
    compared = sorted(failed | set(lines[-SIGNATURE_LINES:]))
    return hashlib.sha256("\n".join(compared).encode("utf-8")).hexdigest()


def _signature_line(line: str) -> str:
    line = _ANSI_RE.sub("", _TIMESTAMP_RE.sub("", line))
    return " ".join(_NUMBER_RE.sub("#", line).split())
