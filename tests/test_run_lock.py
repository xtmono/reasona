import os
import subprocess
import sys

import pytest

from reasona import run_lock

PLAN = "testplan"


def test_acquire_creates_and_releases_the_lock_file(tmp_path):
    path = tmp_path / ".reasona" / "log" / "lock" / f"{PLAN}.json"
    with run_lock.acquire(tmp_path, PLAN, "refine-plan"):
        assert path.is_file()
    assert not path.exists()


def test_a_live_holder_blocks_a_second_acquire(tmp_path):
    with run_lock.acquire(tmp_path, PLAN, "refine-plan"):
        with pytest.raises(run_lock.LockHeld):
            with run_lock.acquire(tmp_path, PLAN, "run-plan"):
                pass


def test_lock_held_error_names_the_blocking_command_and_pid(tmp_path):
    with run_lock.acquire(tmp_path, PLAN, "ship-plan"):
        with pytest.raises(run_lock.LockHeld) as exc_info:
            with run_lock.acquire(tmp_path, PLAN, "run-plan"):
                pass
    assert "ship-plan" in str(exc_info.value)
    assert str(os.getpid()) in str(exc_info.value)


def test_a_stale_lock_from_a_dead_process_is_taken_over(tmp_path):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    path = tmp_path / ".reasona" / "log" / "lock" / f"{PLAN}.json"
    path.parent.mkdir(parents=True)
    path.write_text(f'{{"pid": {dead.pid}, "command": "refine-plan", "started_at": 0}}')

    with run_lock.acquire(tmp_path, PLAN, "run-plan"):
        assert path.is_file()
    assert not path.exists()


def test_different_plans_do_not_contend(tmp_path):
    with run_lock.acquire(tmp_path, "plan-a", "refine-plan"):
        with run_lock.acquire(tmp_path, "plan-b", "refine-plan"):
            pass


def test_release_after_being_preempted_does_not_delete_the_new_owners_lock(tmp_path):
    path = tmp_path / ".reasona" / "log" / "lock" / f"{PLAN}.json"
    with run_lock.acquire(tmp_path, PLAN, "refine-plan"):
        path.write_text('{"pid": 999999999, "command": "run-plan", "started_at": 0}')
    assert path.is_file()
    assert "999999999" in path.read_text()
