"""A `reasona.yml` value read when a command starts and again at each use.

    cli.main() ── start(workdir) ──▶ value (a bad value stops the command)
                                       │
    each use ───── get() ── re-read ───┴─▶ the file's value now, or the
                                           last good one if it is unreadable

`start()` pins the checkout the command runs in. `get()` reads that
checkout's file and the global one again. A file that does not parse, or a
value its check refuses, keeps the last good value: a file caught
half-written mid-edit must not read as "nothing set". Each such refusal is
reported once, and so is each change of value.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from reasona import config_file, console

#: The `console.report()` stage every line from here goes under.
_STAGE = "reasona"


class LiveSetting[T]:
    """One setting, re-read from `reasona.yml` at each `get()`."""

    def __init__(
        self,
        name: str,
        read: Callable[[dict, dict, Path], T],
        empty: T,
        describe: Callable[[T], str],
    ):
        self._name = name
        self._read = read
        self._empty = empty
        self._describe = describe
        self._lock = threading.Lock()
        self._workdir: Path | None = None
        self._value = empty
        self._refused: str | None = None

    def start(self, workdir: Path | None) -> T:
        """Pin `workdir` and read the value. `None` unpins: `get()` then
        answers `empty`. A value its check refuses raises `ConfigError`."""
        value = self._empty
        if workdir is not None:
            value = self._read(config_file.load_project(workdir), config_file.load_global(), Path(workdir))

        with self._lock:
            self._workdir = None if workdir is None else Path(workdir)
            self._value = value
            self._refused = None
        return value

    def get(self) -> T:
        """The value as the files hold it now, or the last good one."""
        with self._lock:
            if self._workdir is None:
                return self._empty

            value, refused = self._reread(self._workdir)
            if refused is not None:
                if refused != self._refused:
                    console.report(_STAGE, f"{self._name}: {refused}; keeping the values in force")
                self._refused = refused
                return self._value

            self._refused = None
            if value != self._value:
                console.report(_STAGE, f"{self._name} changed: {self._describe(value) or 'none'}")
                self._value = value
            return self._value

    def _reread(self, workdir: Path) -> tuple[T | None, str | None]:
        layers = config_file.load_layers(workdir)
        if layers is None:
            return None, "reasona.yml does not parse"
        try:
            return self._read(*layers, workdir), None
        except config_file.ConfigError as exc:
            return None, str(exc)
