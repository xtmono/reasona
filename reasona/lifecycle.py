"""The operator's own commands at five points of a `run-plan`.

    run_plan.setup              once, before the first unit       cwd: --workdir
    run_plan.worktree_setup     after a unit's worktree is cut    cwd: the worktree
    run_plan.worktree_teardown  before a merged unit's worktree   cwd: the worktree
                                is removed
    run_plan.plan_complete      once, when every unit the run     cwd: --workdir
                                was asked for has shipped
    run_plan.teardown           once, as run-plan ends, also on   cwd: --workdir
                                an exception or a stop signal

Four of them exist for efficiency -- a build cache copied into a new
worktree, a seed refreshed before the first unit -- never for
correctness. So no outcome of one changes a unit's or a run's: a failure,
a time limit or a command that cannot start is one `run.log` line, and
the run goes on. `plan_complete` is the exception: it checks the plan's
merged result, so `reasona.plan_complete` reports its outcome in the run's
summary and fails the run on a failure.

A resumed unit reuses its worktree and gets no `worktree_setup`. A blocked
or failed unit's worktree is kept as evidence and gets no
`worktree_teardown`. Reviewer and run worktrees get neither.

Each command runs under `sh -c`, as a `ci:` command does, with
`REASONA_PLAN` and `REASONA_WORKDIR` set, plus `REASONA_UNIT` (the unit's
index) and `REASONA_WORKTREE` for the two worktree hooks, plus whatever
the caller adds (`run(extra_env=...)`). Its output is appended to
`<log dir>/lifecycle/<hook>[-<stage>].log`.
"""
from __future__ import annotations

import enum
import os
import time
from dataclasses import dataclass
from pathlib import Path

from reasona import config_file, console
from reasona.agent import runner

#: Beside `run.log`, the directory each command's output is appended in.
LOG_DIR = "lifecycle"

#: `console.report()`'s stage for the two run-wide hooks.
_RUN_STAGE = "reasona"


class Hook(enum.Enum):
    """One `run_plan:` key. Its time limit is `<value>_timeout_s`."""

    SETUP = "setup"
    WORKTREE_SETUP = "worktree_setup"
    WORKTREE_TEARDOWN = "worktree_teardown"
    PLAN_COMPLETE = "plan_complete"
    TEARDOWN = "teardown"


@dataclass(frozen=True)
class UnitTree:
    """The unit a worktree hook runs for."""

    stage_name: str
    index: str
    path: Path


@dataclass(frozen=True)
class Ran:
    """What a configured command did. `rc` is `None` when it did not
    finish on its own: not run, not started, or killed at its time
    limit."""

    rc: int | None
    detail: str  # "exit 3 in 2.0s", "timed out after 600s", "not run -- ..."
    elapsed_s: float | None = None
    log: Path | None = None
    output: str = ""  # what the command printed, this run only


def run(
    hook: Hook, *, workdir: Path, plan_name: str, log_base: Path, tree: UnitTree | None = None,
    extra_env: dict[str, str] | None = None,
) -> Ran | None:
    """Run `hook`'s command if one is configured; `None` when none is.
    Never raises for what the command does: every outcome is reported
    and returned."""
    stage = tree.stage_name if tree else _RUN_STAGE
    key = f"{config_file.RUN_PLAN.section}.{hook.value}"
    # A teardown runs in a `finally`: an error raised here would replace
    # the run's own result.
    try:
        project, global_ = config_file.load_project(workdir), config_file.load_global()
        command = config_file.lifecycle_command(hook.value, project, global_)
        if command is None:
            return
        timeout = config_file.resolve_limit(
            config_file.RUN_PLAN, f"{hook.value}_timeout_s", project_cfg=project, global_cfg=global_,
        )
    except config_file.ConfigError as exc:
        console.report(stage, f"{key}: not run -- {exc}")
        return Ran(None, f"not run -- {exc}")

    out = log_base / LOG_DIR / (f"{hook.value}-{tree.stage_name}.log" if tree else f"{hook.value}.log")
    cwd = tree.path if tree else workdir
    # The run's teardown is the one command meant to run after a stop.
    after_stop = runner.AfterStop.RUN if hook is Hook.TEARDOWN else runner.AfterStop.KILL

    console.report(stage, f"{key}: started")
    start = time.monotonic()
    try:
        result = runner.capture(
            command, cwd=str(cwd), timeout=timeout, env=_env(workdir, plan_name, tree, extra_env),
            after_stop=after_stop,
        )
    except OSError as exc:
        console.report(stage, f"{key}: could not start -- continuing: {exc}")
        return Ran(None, f"could not start: {exc}")
    elapsed = time.monotonic() - start

    _append(out, result.output)
    if result.timed_out:
        console.report(stage, f"{key}: timed out after {timeout}s -- continuing; output in {out}")
        return Ran(None, f"timed out after {timeout}s", elapsed, out, result.output)
    ran = Ran(result.rc, f"exit {result.rc} in {elapsed:.1f}s", elapsed, out, result.output)
    if result.rc != 0:
        console.report(stage, f"{key}: {ran.detail} -- continuing; output in {out}")
        return ran
    console.report(stage, f"{key}: {ran.detail}")
    return ran


def _env(
    workdir: Path, plan_name: str, tree: UnitTree | None, extra: dict[str, str] | None,
) -> dict[str, str]:
    """This process's environment, plus where the command is running."""
    env = {**os.environ, "REASONA_PLAN": plan_name, "REASONA_WORKDIR": str(workdir), **(extra or {})}
    if tree:
        env["REASONA_UNIT"] = tree.index
        env["REASONA_WORKTREE"] = str(tree.path)
    return env


def _append(path: Path, text: str) -> None:
    """`text` at the end of `path`. A failed write is swallowed, as
    `console`'s is: the record is a cost to lose, never a reason to stop."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass
