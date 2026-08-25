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
"""

from __future__ import annotations

import sys
import threading

_LOCK = threading.Lock()

#: Set by `cli.py` from `--quiet`; `report()` is a no-op while this is set,
#: rather than every call site having to check a flag itself.
_enabled = True


def set_enabled(enabled: bool) -> None:
    global _enabled
    _enabled = enabled


def report(stage_name: str, message: str) -> None:
    """One progress line to stderr -- the same stream `cli.py` already
    prints every warning and its own final `PlanRunResult.render()`/
    `plan_report.render()` summary to, so a redirect that separates
    `run-plan`'s output from a role's raw logs keeps this in the same
    place as everything else the driver itself says.
    """
    if not _enabled:
        return
    with _LOCK:
        print(f"[{stage_name}] {message}", file=sys.stderr, flush=True)
