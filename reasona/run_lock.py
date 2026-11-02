"""Cross-process guard against two `refine-plan`/`ship-plan`/`run-plan`
invocations racing on the SAME plan document -- see docs/ARCHITECTURE.md's
"a second process racing the same plan corrupts it" section for the
measured incident: two concurrent `refine-plan` processes editing the same
operator plan file left `draft_orig` corrupted, aborting the run with "was
edited since this run started" against a file neither process itself had
touched.

One lock file per plan name (the document's own stem), shared across all
three commands -- `ship-plan` and `run-plan` both mutate the same merged
plan document's worktree/branch, so the identical race is possible there,
not just in `refine-plan`.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Iterator


class LockHeld(Exception):
    """Another live reasona process already holds this plan's lock."""

    def __init__(self, plan_name: str, holder: dict):
        self.plan_name = plan_name
        self.holder = holder
        command = holder.get("command", "?")
        pid = holder.get("pid", "?")
        started_at = holder.get("started_at")
        when = time.strftime("%H:%M:%S", time.localtime(started_at)) if started_at else "?"
        super().__init__(
            f"another reasona process (pid {pid}, `{command}`, started {when}) is already "
            f"running against plan {plan_name!r} -- wait for it to finish, or confirm it is "
            "dead and remove its lock file by hand; never run a second one on the same plan."
        )


def _lock_path(workdir: str | Path, plan_name: str) -> Path:
    return Path(workdir) / ".reasona" / "log" / "lock" / f"{plan_name}.json"


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists, owned by someone else -- still alive.
        return True
    return True


@contextlib.contextmanager
def acquire(workdir: str | Path, plan_name: str, command: str) -> Iterator[None]:
    """Hold `plan_name`'s lock for the life of the `with` block.

    Raises `LockHeld` immediately, before any of the caller's own work
    starts, when another live process already holds it. A lock left behind
    by a process that is no longer running is stale and taken over
    automatically -- it is evidence of a crash, not an active claim."""
    path = _lock_path(workdir, plan_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    mine = {"pid": os.getpid(), "command": command, "started_at": time.time()}

    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = _read(path)
            if _alive(holder.get("pid", -1)):
                raise LockHeld(plan_name, holder)
            path.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w") as f:
            json.dump(mine, f)
        break

    try:
        yield
    finally:
        # Only ours to remove if nothing took it over in the meantime (a
        # stale-lock takeover racing this same release) -- deleting a newer
        # owner's lock would reopen the exact race this module exists to
        # close.
        if _read(path).get("pid") == mine["pid"]:
            path.unlink(missing_ok=True)
