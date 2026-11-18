"""`run_plan.plan_complete`: the operator's command once a plan has landed.

A check that judges what a whole plan merged -- a security scan of the
plan's own diff, for example -- needs the commit the plan started from
and the commit it ended on. Neither is a unit's: a run may resume a plan
whose first units merged days ago. Both come from the plan's own squash
merges, read back from each shipped unit's PR:

    base (stored)       pr-1 squash     pr-2 squash     later commits
    ─────●──────────────────●───────────────●───────────────●──── main
         └ REASONA_PLAN_BASE_SHA           └ REASONA_PLAN_HEAD_SHA

The command runs only when every unit the run was asked for (`--until-pr`
included) has shipped, in `--workdir`, once that checkout holds the
plan's last merge. It may hold later commits too, so a command scans
`$REASONA_PLAN_BASE_SHA..$REASONA_PLAN_HEAD_SHA`, not `..HEAD`.

Unlike the other lifecycle commands this one is about correctness: a
failure, or a plan whose commits cannot be read, is a summary line that
fails the run. Merged units stay merged.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from reasona import _shell, config_file, console, final_phase, ledger, lifecycle

_KEY = f"{config_file.RUN_PLAN.section}.{lifecycle.Hook.PLAN_COMPLETE.value}"

#: `console.report()`'s stage, as the run-wide lifecycle commands use.
_RUN_STAGE = "reasona"

#: How many characters of a commit a summary line names.
_SHORT_SHA = 12


class _Unit(Protocol):
    stage_name: str
    index: str


@dataclass(frozen=True)
class Completion:
    """One summary line, and the same facts for `summary.jsonl`."""

    passed: bool
    line: str
    record: dict


class _NotRun(Exception):
    """A complete plan whose command could not be given what it needs."""


def run(
    workdir: Path, plan_name: str, *, units: Sequence[_Unit], scope: Sequence[str], base: str, log_base: Path,
) -> Completion | None:
    """`None` when no command is configured. `units` are every unit of
    the plan, `scope` the stage names this run was asked to run."""
    if not _configured(workdir):
        return None

    missing = [s for s in scope if ledger.unit_status(workdir, plan_name, s) != "shipped"]
    if missing:
        return Completion(True, f"plan_complete: not run -- {', '.join(missing)} not shipped", {"status": "not_run"})

    shipped = [u for u in units if ledger.unit_status(workdir, plan_name, u.stage_name) == "shipped"]
    try:
        env = _plan_env(workdir, plan_name, shipped, base)
    except _NotRun as exc:
        console.report(_RUN_STAGE, f"{_KEY}: not run -- {exc}")
        return Completion(False, f"plan_complete: FAILED -- not run: {exc}", {"status": "failed", "detail": str(exc)})

    ran = lifecycle.run(
        lifecycle.Hook.PLAN_COMPLETE, workdir=workdir, plan_name=plan_name, log_base=log_base, extra_env=env,
    )
    if ran is None:
        # Removed from the config file while the run went on.
        return None
    passed = ran.rc == 0
    record = {
        "status": "passed" if passed else "failed", "exit": ran.rc, "elapsed_s": ran.elapsed_s,
        "log": str(ran.log) if ran.log else None, "detail": ran.detail,
        "base_sha": env["REASONA_PLAN_BASE_SHA"], "head_sha": env["REASONA_PLAN_HEAD_SHA"],
    }
    where = f"; output in {ran.log}" if ran.log else ""
    line = f"plan_complete: {ran.detail}{where}" if passed else f"plan_complete: FAILED -- {ran.detail}{where}"
    return Completion(passed, line, record)


def _configured(workdir: Path) -> bool:
    """Whether a command is set. An unreadable config file counts as
    set: `lifecycle.run()` then reports why it cannot run it."""
    try:
        name = lifecycle.Hook.PLAN_COMPLETE.value
        return config_file.lifecycle_command(name, config_file.load_project(workdir), config_file.load_global()) is not None
    except config_file.ConfigError:
        return True


def _plan_env(workdir: Path, plan_name: str, shipped: Sequence[_Unit], base: str) -> dict[str, str]:
    """The plan's base and head, after bringing `--workdir` up to the
    head. Raises `_NotRun` naming what is missing."""
    # First, so the merges read below are commits the checkout has.
    _, sync_detail = final_phase.fast_forward_base(workdir, base=base)

    if not shipped:
        raise _NotRun("no shipped unit to read the plan's commits from")
    merges = []
    for unit in shipped:
        pr_url = ledger.known_pr_url(workdir, plan_name, unit.stage_name)
        sha = final_phase.merge_commit_sha(workdir, pr_url) if pr_url else None
        if not sha:
            raise _NotRun(f"no merge commit read for {unit.stage_name}")
        merges.append(sha)

    # Squash merges sit on one line of `main`: the one no other merge
    # descends from is the last.
    heads = _git(workdir, "merge-base", "--independent", *merges).split()
    if len(heads) != 1:
        raise _NotRun("the plan's merge commits are not on one line of history")
    head = heads[0]
    if _git_rc(workdir, "merge-base", "--is-ancestor", head, "HEAD") != 0:
        raise _NotRun(f"--workdir does not hold {head[:_SHORT_SHA]} ({sync_detail})")

    plan_base = ledger.read_plan_base(workdir, plan_name)
    if plan_base is None:
        first = _git(workdir, "merge-base", "--octopus", *merges)
        plan_base = _git(workdir, "rev-parse", f"{first}^")
        ledger.save_plan_base(workdir, plan_name, plan_base)

    return {
        "REASONA_PLAN_BASE_SHA": plan_base,
        "REASONA_PLAN_HEAD_SHA": head,
        "REASONA_SHIPPED_UNITS": ",".join(u.index for u in shipped),
    }


def _git(workdir: Path, *args: str) -> str:
    code, out, err = _shell.run(["git", *args], workdir, timeout=30)
    if code != 0:
        raise _NotRun(f"git {args[0]} failed: {_shell.brief(err, 160)}")
    return out.strip()


def _git_rc(workdir: Path, *args: str) -> int:
    return _shell.run(["git", *args], workdir, timeout=30)[0]
