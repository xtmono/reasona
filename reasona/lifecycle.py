"""The operator's own commands at four points of a `run-plan`.

    run_plan.setup              once, before the first unit       cwd: --workdir
    run_plan.worktree_setup     after a unit's worktree is cut    cwd: the worktree
    run_plan.worktree_teardown  before a merged unit's worktree   cwd: the worktree
                                is removed
    run_plan.teardown           once, as run-plan ends, also on   cwd: --workdir
                                an exception or a stop signal

They exist for efficiency -- a build cache copied into a new worktree, a
seed refreshed before the first unit -- never for correctness. So no
outcome of one changes a unit's or a run's: a failure, a time limit or a
command that cannot start is one `run.log` line, and the run goes on.

A resumed unit reuses its worktree and gets no `worktree_setup`. A blocked
or failed unit's worktree is kept as evidence and gets no
`worktree_teardown`. Reviewer and run worktrees get neither.

Each command runs under `sh -c`, as a `ci:` command does, with
`REASONA_PLAN` and `REASONA_WORKDIR` set, plus `REASONA_UNIT` (the unit's
index) and `REASONA_WORKTREE` for the two worktree hooks. Its output is
appended to `<log dir>/lifecycle/<hook>[-<stage>].log`.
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
    TEARDOWN = "teardown"


@dataclass(frozen=True)
class UnitTree:
    """The unit a worktree hook runs for."""

    stage_name: str
    index: str
    path: Path


def run(hook: Hook, *, workdir: Path, plan_name: str, log_base: Path, tree: UnitTree | None = None) -> None:
    """Run `hook`'s command if one is configured. Never raises for what
    the command does: every outcome is reported and the caller goes on."""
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
        return

    out = log_base / LOG_DIR / (f"{hook.value}-{tree.stage_name}.log" if tree else f"{hook.value}.log")
    cwd = tree.path if tree else workdir
    # The run's teardown is the one command meant to run after a stop.
    after_stop = runner.AfterStop.RUN if hook is Hook.TEARDOWN else runner.AfterStop.KILL

    console.report(stage, f"{key}: started")
    start = time.monotonic()
    try:
        result = runner.capture(
            command, cwd=str(cwd), timeout=timeout, env=_env(workdir, plan_name, tree), after_stop=after_stop,
        )
    except OSError as exc:
        console.report(stage, f"{key}: could not start -- continuing: {exc}")
        return
    elapsed = time.monotonic() - start

    _append(out, result.output)
    if result.timed_out:
        console.report(stage, f"{key}: timed out after {timeout}s -- continuing; output in {out}")
        return
    if result.rc != 0:
        console.report(stage, f"{key}: exit {result.rc} in {elapsed:.1f}s -- continuing; output in {out}")
        return
    console.report(stage, f"{key}: exit 0 in {elapsed:.1f}s")


def _env(workdir: Path, plan_name: str, tree: UnitTree | None) -> dict[str, str]:
    """This process's environment, plus where the command is running."""
    env = {**os.environ, "REASONA_PLAN": plan_name, "REASONA_WORKDIR": str(workdir)}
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
