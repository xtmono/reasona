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

A command that ran and exited non-zero gets one remediation unit per run,
`complete-<n>` (`orchestrate.complete_plan()`). It goes the way a plan
unit goes, with the command scanning beside bugbot and compliance
(`Scanner`), and the command runs once more after it merges:

    run ── exit≠0 ──▶ complete-1: dev ─ review ─ scan(+command) ─ PR ─ merge ──▶ run again
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from reasona import _shell, config_file, console, final_phase, ledger, lifecycle
from reasona.plan_compile import PRUnit, _stage_name
from reasona.pr_cycle import CommandCheck

_KEY = f"{config_file.RUN_PLAN.section}.{lifecycle.Hook.PLAN_COMPLETE.value}"

#: `console.report()`'s stage, as the run-wide lifecycle commands use.
_RUN_STAGE = "reasona"

#: How many characters of a commit a summary line names.
_SHORT_SHA = 12

#: What dev names the command by in its account (`not fixed: plan_complete`).
NAME = lifecycle.Hook.PLAN_COMPLETE.value

#: A remediation unit's index is this, a dash, and its number.
REMEDIATION = "complete"

#: How much of the command's output, from its end, a unit is handed.
_OUTPUT_TAIL = 8000


class _Unit(Protocol):
    stage_name: str
    index: str


@dataclass(frozen=True)
class Completion:
    """One summary line, and the same facts for `summary.jsonl`."""

    passed: bool
    line: str
    record: dict
    output: str = ""  # the command's own output, its end only when long
    #: The plan's variables the command ran with, for a remediation unit's
    #: own runs (`Scanner`).
    env: dict = field(default_factory=dict)

    @property
    def remediable(self) -> bool:
        """The command ran and exited non-zero: its output says what to fix."""
        return self.record.get("exit") not in (None, 0)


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
    return Completion(passed, line, record, _tail(ran.output), env)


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


def _tail(output: str) -> str:
    return output if len(output) <= _OUTPUT_TAIL else "...\n" + output[-_OUTPUT_TAIL:]


@dataclass(frozen=True)
class Remediation:
    """A remediation unit this plan already shipped, as `run()` reads one."""

    index: str

    @property
    def stage_name(self) -> str:
        return _stage_name(self.index)


def remediations(workdir: Path, plan_name: str) -> list[Remediation]:
    """The remediation units this plan shipped, oldest first: their merges
    are the plan's too."""
    found = []
    while ledger.unit_status(workdir, plan_name, (unit := Remediation(f"{REMEDIATION}-{len(found) + 1}")).stage_name) == "shipped":
        found.append(unit)
    return found


def next_remediation(workdir: Path, plan_name: str) -> str:
    """The index this run's remediation unit takes: the first not shipped,
    so a unit an earlier run left unfinished is resumed, not replaced."""
    return f"{REMEDIATION}-{len(remediations(workdir, plan_name)) + 1}"


def remediation_unit(index: str, completion: Completion) -> PRUnit:
    """The unit that resolves `completion`'s failure. It declares no
    `files:`: what the fix touches is not known in advance."""
    section = f"""## PR {index}: Resolve the `{_KEY}` failure

Every unit of the plan has merged. `{_KEY}` then ran over the whole tree and failed
({completion.record.get("detail")}). Its output, the end only when long:

```text
{completion.output.rstrip()}
```

Resolve what it reports:

- Fix the cause of each finding: upgrade the dependency an advisory names, change the code a rule
  flags.
- Reshaping a value or its spelling only so that a rule no longer matches it, a suppression comment,
  and an ignore entry do not resolve a finding. Do not make such a change.
- A finding no code change can resolve -- an advisory with no fixed version, a false positive --
  stays. Account for it as `not fixed: {NAME} -- <the finding and why>`.
- `{_KEY}` runs again in this worktree at every scan cycle; its output is the evidence.
"""
    return PRUnit(index=index, title=f"Resolve the {NAME} failure", section=section)


class Scanner:
    """`run_plan.plan_complete` as a scanner in a remediation unit's worktree
    (`pr_cycle.run_pr_cycle(command_scan=...)`). The base stays the
    plan's; the head is the worktree's own commit, so each run scans the
    fix so far."""

    def __init__(self, *, workdir: Path, plan_name: str, log_base: Path, env: dict[str, str], unit: Remediation):
        self._workdir = workdir
        self._plan_name = plan_name
        self._log_base = log_base
        self._env = env
        self._unit = unit

    def __call__(self, tree: Path) -> CommandCheck:
        code, head, err = _shell.run(["git", "rev-parse", "HEAD"], tree, timeout=30)
        if code != 0:
            return CommandCheck(
                passed=False, output="", detail=f"worktree head not read: {_shell.brief(err, 160)}", name=NAME,
                judged=False,
            )
        ran = lifecycle.run(
            lifecycle.Hook.PLAN_COMPLETE, workdir=self._workdir, plan_name=self._plan_name, log_base=self._log_base,
            tree=lifecycle.UnitTree(stage_name=self._unit.stage_name, index=self._unit.index, path=Path(tree)),
            extra_env={**self._env, "REASONA_PLAN_HEAD_SHA": head.strip()},
        )
        if ran is None:
            # Removed from the config file while the run went on.
            return CommandCheck(passed=True, output="", detail="no command configured", name=NAME)
        return CommandCheck(
            passed=ran.rc == 0, output=_tail(ran.output), detail=ran.detail, name=NAME, judged=ran.rc is not None,
        )


def remediated(completion: Completion, stage_name: str, status: str, reason: str, left: str) -> Completion:
    """`completion` with what its remediation unit did: the run after it
    when it shipped, the first run's failure when it did not."""
    note = f"{stage_name} {status}"
    if status != "shipped":
        note += f": {reason}"
    if left:
        note += "; findings left unresolved"
    record = {**completion.record, "remediation": {"stage": stage_name, "status": status, "reason": reason, "left": left}}
    return Completion(
        completion.passed, f"{completion.line}; remediation {note}", record, completion.output, completion.env,
    )
