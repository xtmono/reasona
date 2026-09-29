"""An agent account that ran out -- credits, a usage limit, a rate limit --
is waited out rather than failed at once.

Time clears an exhausted account and never a rejected credential, so this
module names only the first: `PATTERNS`, the text markers. `retry()` re-runs one dispatch while it keeps
coming back exhausted, `limits["exhausted_retry_wait_s"]` apart, up to
`limits["exhausted_retries"]` times -- 15 x 20 min by default, the five
hours a subscription's usage limit resets on (docs/ARCHITECTURE.md §3.214).
"""

from __future__ import annotations

import re
from typing import Callable, TypeVar

from reasona import console
from reasona.agent.runner import wait_unless_stopped

T = TypeVar("T")

RETRY_WAIT_SECONDS = 1200
RETRIES = 15

PATTERNS = [
    re.compile(re.escape(marker), re.IGNORECASE)
    for marker in (
        "out_of_credits",
        "usage limit",
        "rate limit",
    )
] + [
    # Word-bounded so it never matches inside an ordinary word like
    # "quotation" -- the other markers above are either multi-word
    # phrases or distinctive enough not to need this.
    re.compile(r"\bquota\b", re.IGNORECASE),
]


def is_exhaustion(text: str) -> bool:
    return any(p.search(text) for p in PATTERNS)


def retry(
    once: Callable[[], tuple[T, str | None]],
    *,
    label: str,
    spec: str,
    limits: dict | None = None,
    wait_fn: Callable[[float], bool] | None = None,
) -> T:
    """Run `once()` -- which returns its result and the exhaustion marker it
    hit, or `None` -- again after each wait while it keeps hitting one.

    Each wait is one console line under `label`. `wait_fn(seconds)` returns
    True when a stop arrived during the wait, which ends the retries; it
    defaults to `runner.wait_unless_stopped`. When the retries run out, or a
    stop arrives, the last result stands."""
    limits = limits or {}
    wait = wait_fn or wait_unless_stopped
    retries = limits.get("exhausted_retries", RETRIES)
    wait_seconds = limits.get("exhausted_retry_wait_s", RETRY_WAIT_SECONDS)

    attempt = 0
    while True:
        result, found = once()
        if found is None or attempt >= retries:
            return result

        attempt += 1
        console.report(
            label,
            f"{spec}: account exhausted ({found}) -- retry {attempt}/{retries} in {wait_seconds // 60} min",
        )
        if wait(wait_seconds):
            return result
