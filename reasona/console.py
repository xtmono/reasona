"""Console progress reporting -- `run-plan` prints nothing to the terminal
by design (its ONLY channel for a role's own output is the ledger/raw-log
files under `.reasona/log/dev/<plan>/`, never stdout), which means an
operator watching a live run sees nothing at all between the process
starting and the final summary, however long that takes. This module is
the exception: it is the DRIVER's own voice, not a dispatched role's, so
nothing about the "one output channel" rule for `claude -p` sessions
(`reasona.agent.dispatch`) applies to it.

Every unit's own line is prefixed with its `stage_name` (`pr-1`, `pr-2`,
...) so a `--job`-concurrent run's interleaved output stays attributable --
`orchestrate._run_units_concurrently()` runs units on separate threads of
one process, and `print()` from two threads at once can interleave a
single line's bytes without a lock around the write.

Every line starts with a local timestamp carrying its UTC offset, and is
also appended to a log file once `cli.py` sets one -- a post-run audit
reads when each step happened from that file, without the operator having
redirected stderr:

    2026-10-02T14:03:11+09:00 [pr-3] worktree ready
"""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

#: The log file's name inside a run's own log directory.
RUN_LOG = "run.log"

#: Beside `RUN_LOG`: one JSON line per finished run -- the summary in a form
#: a script reads, appended so a rerun never overwrites the earlier one.
SUMMARY_LOG = "summary.jsonl"

_LOCK = threading.Lock()

#: Set by `cli.py` from `--quiet`; `report()` prints nothing to the terminal
#: while this is False, rather than every call site checking a flag itself.
#: The log file is written regardless -- `--quiet` is a terminal choice.
_enabled = True

_log_file: Path | None = None

_clock = time.time


def set_enabled(enabled: bool) -> None:
    global _enabled
    _enabled = enabled


def set_log_file(path: Path | None) -> None:
    global _log_file
    _log_file = path


def _stamp() -> str:
    return datetime.fromtimestamp(_clock()).astimezone().isoformat(timespec="seconds")


def _append(line: str, name: str = RUN_LOG) -> None:
    """`line` to the file `name` beside the log file. A failed write is
    swallowed: the audit record is a cost to lose, never a reason to fail
    the run reporting it."""
    if _log_file is None:
        return
    try:
        _log_file.parent.mkdir(parents=True, exist_ok=True)
        with _log_file.with_name(name).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def report(stage_name: str, message: str) -> None:
    """One progress line to stderr -- the same stream `cli.py` already
    prints every warning and its own final `PlanRunResult.render()`/
    `plan_report.render()` summary to, so a redirect that separates
    `run-plan`'s output from a role's raw logs keeps this in the same
    place as everything else the driver itself says.
    """
    line = f"{_stamp()} [{stage_name}] {message}"
    with _LOCK:
        _append(line)
        if _enabled:
            print(line, file=sys.stderr, flush=True)


def summary(text: str) -> None:
    """One block of a run's end-of-run summary. Printed whatever `--quiet`
    says -- it is the run's answer, not progress -- and appended to the log
    under its own stamped header, so a rerun's summary lands below the
    first one instead of living only in a console a reboot discards:

        2026-10-02T14:03:11+09:00 [summary]
        plan run: 1 shipped, 0 failed, 0 blocked, 0 skipped
    """
    with _LOCK:
        _append(f"{_stamp()} [summary]\n{text}")
        print(text, file=sys.stderr, flush=True)


def summary_record(record: dict) -> None:
    """`record`, stamped with `at`, as one line of `SUMMARY_LOG` -- the
    same summary as `summary()`'s blocks, for a reader that parses."""
    with _LOCK:
        _append(json.dumps({"at": _stamp(), **record}, ensure_ascii=False), SUMMARY_LOG)
