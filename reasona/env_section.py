"""`reasona.yml`'s `env:`: set at startup for every process, re-read for
each agent dispatch.

    start ── apply(workdir) ──▶ os.environ   (gates, hooks, git, gh: fixed)
    dispatch ── child(env) ───▶ that agent's environment, from `env:` now

`apply()` sets the section in reasona's own environment once, so every
process it starts inherits it. `os.environ` is never changed after that: a
run starts processes from several threads at once. `child()` instead
lays the section as it reads now over one agent's environment, so a key or
token edited mid-run reaches the next dispatch. A name the section no
longer lists goes back to the value the shell gave it.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from reasona import config_file
from reasona.live_setting import LiveSetting


def describe(env: dict[str, str | None]) -> str:
    """`set A, B; unset C` -- names only: a value may be a secret, and the
    log is kept."""
    parts = []
    set_names = [name for name, value in env.items() if value is not None]
    unset_names = [name for name, value in env.items() if value is None]
    if set_names:
        parts.append("set " + ", ".join(set_names))
    if unset_names:
        parts.append("unset " + ", ".join(unset_names))
    return "; ".join(parts)


_SECTION: LiveSetting[dict[str, str | None]] = LiveSetting(
    "env", lambda project, global_, _workdir: config_file.resolve_env(project, global_), {}, describe,
)

#: What the shell gave each name `apply()` changed, `None` for unset.
_shell: dict[str, str | None] = {}
_lock = threading.Lock()


def apply(workdir: Path | None) -> dict[str, str | None]:
    """Set `workdir`'s `env:` in `os.environ`; `None` sets nothing and
    leaves `child()` with nothing to add. Returns the section."""
    env = _SECTION.start(workdir)
    with _lock:
        _shell.clear()
        _shell.update({name: os.environ.get(name) for name in env})

    for name, value in env.items():
        if value is None:
            os.environ.pop(name, None)
            continue
        os.environ[name] = value
    return env


def child(env: dict[str, str]) -> dict[str, str]:
    """`env`, a copy of `os.environ`, with `env:` as the files hold it now."""
    now = _SECTION.get()
    with _lock:
        dropped = {name: value for name, value in _shell.items() if name not in now}

    result = dict(env)
    for name, value in {**dropped, **now}.items():
        if value is None:
            result.pop(name, None)
            continue
        result[name] = value
    return result
