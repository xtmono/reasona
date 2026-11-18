import signal
import time
from pathlib import Path

import pytest

from reasona import config_file, console, lifecycle
from reasona.agent import runner
from tests.procs import gone_within


@pytest.fixture
def run_log(tmp_path):
    """The run's `run.log`, set for the test and released after it."""
    path = tmp_path / "log" / console.RUN_LOG
    console.set_enabled(False)
    console.set_log_file(path)
    yield path
    console.set_log_file(None)
    console.set_enabled(True)


def _configure(workdir: Path, **run_plan) -> None:
    (workdir / ".reasona").mkdir(parents=True, exist_ok=True)
    lines = ["run_plan:"]
    for key, value in run_plan.items():
        if isinstance(value, str):
            lines.append(f"  {key}: |")
            lines += [f"    {line}" for line in value.splitlines()]
        else:
            lines.append(f"  {key}: {value}")
    (workdir / ".reasona" / "reasona.yml").write_text("\n".join(lines) + "\n")


def _workdir(tmp_path) -> Path:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    return workdir


def _tree(tmp_path) -> lifecycle.UnitTree:
    path = tmp_path / "repo" / ".worktrees" / "plan" / "pr-2"
    path.mkdir(parents=True)
    return lifecycle.UnitTree(stage_name="pr-2", index="2", path=path)


def _run(hook, workdir, tmp_path, tree=None):
    lifecycle.run(hook, workdir=workdir, plan_name="007-pii-labels", log_base=tmp_path / "log", tree=tree)


def test_setup_runs_in_the_workdir_with_the_plans_context(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, setup='pwd -P > ran\necho "$REASONA_PLAN|$REASONA_WORKDIR|${REASONA_UNIT-none}"')

    _run(lifecycle.Hook.SETUP, workdir, tmp_path)

    assert (workdir / "ran").read_text().strip() == str(workdir.resolve())
    output = (tmp_path / "log" / "lifecycle" / "setup.log").read_text()
    assert f"007-pii-labels|{workdir}|none" in output
    lines = run_log.read_text().splitlines()
    assert lines[0].endswith(" [reasona] run_plan.setup: started")
    assert " [reasona] run_plan.setup: exit 0 in " in lines[1]


def test_worktree_setup_runs_in_the_worktree_with_the_units_context(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    tree = _tree(tmp_path)
    _configure(workdir, worktree_setup='pwd -P\necho "$REASONA_UNIT|$REASONA_WORKTREE"')

    _run(lifecycle.Hook.WORKTREE_SETUP, workdir, tmp_path, tree)

    output = (tmp_path / "log" / "lifecycle" / "worktree_setup-pr-2.log").read_text()
    assert str(tree.path.resolve()) in output
    assert f"2|{tree.path}" in output
    lines = run_log.read_text().splitlines()
    assert lines[0].endswith(" [pr-2] run_plan.worktree_setup: started")
    assert " [pr-2] run_plan.worktree_setup: exit 0 in " in lines[1]


def test_each_hook_reads_its_own_key(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    tree = _tree(tmp_path)
    _configure(
        workdir,
        setup="echo setup >> order", teardown="echo teardown >> order",
        plan_complete="echo plan_complete >> order",
        worktree_setup=f"echo worktree_setup >> {workdir}/order",
        worktree_teardown=f"echo worktree_teardown >> {workdir}/order",
    )

    for hook in lifecycle.Hook:
        _run(hook, workdir, tmp_path, tree if hook.value.startswith("worktree") else None)

    assert (workdir / "order").read_text().split() == [hook.value for hook in lifecycle.Hook]


def test_a_run_returns_what_the_command_did(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, plan_complete='echo "$REASONA_PLAN_BASE_SHA"\nexit 2')

    ran = lifecycle.run(
        lifecycle.Hook.PLAN_COMPLETE, workdir=workdir, plan_name="007-pii-labels", log_base=tmp_path / "log",
        extra_env={"REASONA_PLAN_BASE_SHA": "3f9a1c2"},
    )

    log = tmp_path / "log" / "lifecycle" / "plan_complete.log"
    assert (ran.rc, ran.log) == (2, log)
    assert ran.detail.startswith("exit 2 in ")
    assert ran.elapsed_s >= 0
    assert log.read_text() == "3f9a1c2\n"


def test_a_run_returns_this_runs_output_not_the_whole_log(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, plan_complete='echo "run $REASONA_PLAN_BASE_SHA"')

    for sha in ("first", "second"):
        ran = lifecycle.run(
            lifecycle.Hook.PLAN_COMPLETE, workdir=workdir, plan_name="007-pii-labels", log_base=tmp_path / "log",
            extra_env={"REASONA_PLAN_BASE_SHA": sha},
        )

    assert ran.output == "run second\n"
    assert ran.log.read_text() == "run first\nrun second\n"


def test_a_run_with_no_command_returns_none(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, setup="")

    assert _run(lifecycle.Hook.SETUP, workdir, tmp_path) is None


def test_no_command_runs_nothing_and_logs_nothing(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, setup="", review_cycles=3)

    for hook in lifecycle.Hook:
        _run(hook, workdir, tmp_path, _tree(tmp_path) if hook is lifecycle.Hook.WORKTREE_SETUP else None)

    assert not run_log.exists()
    assert not (tmp_path / "log" / "lifecycle").exists()


def test_the_project_command_replaces_the_global_one(tmp_path, run_log, monkeypatch):
    workdir = _workdir(tmp_path)
    global_cfg = tmp_path / "global.yml"
    global_cfg.write_text("run_plan:\n  setup: echo global > ran\n  teardown: echo global > teardown-ran\n")
    monkeypatch.setattr(config_file, "GLOBAL_CONFIG_PATH", global_cfg)
    _configure(workdir, setup="echo project > ran")

    _run(lifecycle.Hook.SETUP, workdir, tmp_path)
    _run(lifecycle.Hook.TEARDOWN, workdir, tmp_path)

    assert (workdir / "ran").read_text() == "project\n"
    assert (workdir / "teardown-ran").read_text() == "global\n"


def test_a_failing_command_is_logged_and_returns(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, setup="echo cannot clone the seed >&2\nexit 3")

    _run(lifecycle.Hook.SETUP, workdir, tmp_path)

    end = run_log.read_text().splitlines()[1]
    assert " run_plan.setup: exit 3 in " in end
    assert end.endswith(f"-- continuing; output in {tmp_path / 'log' / 'lifecycle' / 'setup.log'}")
    assert "cannot clone the seed" in (tmp_path / "log" / "lifecycle" / "setup.log").read_text()


def test_a_command_over_its_time_limit_is_killed_and_returns(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    pidfile = tmp_path / "sleep.pid"
    _configure(workdir, worktree_setup=f"sleep 30 & echo $! > {pidfile}; wait", worktree_setup_timeout_s=1)
    start = time.monotonic()

    _run(lifecycle.Hook.WORKTREE_SETUP, workdir, tmp_path, _tree(tmp_path))

    assert time.monotonic() - start < 10
    assert gone_within(int(pidfile.read_text()), 3), "the command's child outlived its time limit"
    assert " run_plan.worktree_setup: timed out after 1s -- continuing; output in " in run_log.read_text()


def test_a_missing_worktree_is_logged_and_returns(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, worktree_teardown="make clean")
    gone = lifecycle.UnitTree(stage_name="pr-2", index="2", path=tmp_path / "gone")

    _run(lifecycle.Hook.WORKTREE_TEARDOWN, workdir, tmp_path, gone)

    assert " run_plan.worktree_teardown: could not start -- continuing: " in run_log.read_text()


def test_an_unusable_time_limit_is_logged_and_returns(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, setup="echo ran > ran", setup_timeout_s="soon")

    _run(lifecycle.Hook.SETUP, workdir, tmp_path)

    assert not (workdir / "ran").exists()
    assert " run_plan.setup: not run -- " in run_log.read_text()



def test_a_config_file_it_cannot_read_is_logged_and_returns(tmp_path, run_log):
    """A teardown runs in a `finally`: raising there would replace the
    run's own result."""
    workdir = _workdir(tmp_path)
    (workdir / ".reasona").mkdir()
    (workdir / ".reasona" / "reasona.yml").write_text("dev-limits:\n  review_cycles: 3\n")

    _run(lifecycle.Hook.TEARDOWN, workdir, tmp_path)

    assert " [reasona] run_plan.teardown: not run -- " in run_log.read_text()


@pytest.mark.parametrize("value", ["[cp -R seed target]", "1", "true"])
def test_a_command_that_is_not_text_is_logged_not_ignored(tmp_path, run_log, value):
    workdir = _workdir(tmp_path)
    (workdir / ".reasona").mkdir()
    (workdir / ".reasona" / "reasona.yml").write_text(f"run_plan:\n  setup: {value}\n")

    _run(lifecycle.Hook.SETUP, workdir, tmp_path)

    assert " [reasona] run_plan.setup: not run -- " in run_log.read_text()


def test_each_run_appends_to_the_hooks_output(tmp_path, run_log):
    workdir = _workdir(tmp_path)
    _configure(workdir, setup="echo once")

    _run(lifecycle.Hook.SETUP, workdir, tmp_path)
    _run(lifecycle.Hook.SETUP, workdir, tmp_path)

    assert (tmp_path / "log" / "lifecycle" / "setup.log").read_text().count("once\n") == 2


def test_teardown_runs_after_a_stop_signal(tmp_path, run_log, fresh_stop):
    workdir = _workdir(tmp_path)
    _configure(workdir, teardown="sleep 0.5; echo ran > ran")
    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    _run(lifecycle.Hook.TEARDOWN, workdir, tmp_path)

    assert (workdir / "ran").read_text() == "ran\n"


def test_worktree_setup_does_not_run_after_a_stop_signal(tmp_path, run_log, fresh_stop):
    workdir = _workdir(tmp_path)
    tree = _tree(tmp_path)
    _configure(workdir, worktree_setup=f"sleep 0.5; echo ran > {workdir}/ran")
    with pytest.raises(SystemExit):
        runner._on_stop(signal.SIGTERM, None)

    _run(lifecycle.Hook.WORKTREE_SETUP, workdir, tmp_path, tree)

    time.sleep(1)
    assert not (workdir / "ran").exists()
