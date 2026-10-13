"""A dispatch that failed on something time clears is waited out rather than
failed at once.

Two things are: an agent account that ran out -- credits, a usage limit, a
rate limit -- and a provider with no capacity for the model. A rejected
credential is never one. `PATTERNS` and `marker()` name the first (the
provider's own typed field first, then the text markers over the
tool-level part of its log), `Provider.capacity_marker()` the second, and
`outage()` reads a log for either.

The two get different waits (`Outage`). An exhausted account resets on its
subscription's schedule: `limits["exhausted_retry_wait_s"]` apart, up to
`limits["exhausted_retries"]` times -- 15 x 20 min by default, the five
hours a usage limit resets on (docs/ARCHITECTURE.md §3.214). A provider
short of capacity answers again within minutes: `CAPACITY_RETRIES` waits
of `CAPACITY_WAIT_SECONDS`, half an hour in all (§3.301). `retry()` re-runs
one dispatch while it keeps coming back with either.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable, TypeVar

from reasona import console
from reasona.agent.providers.base import Provider
from reasona.agent.runner import wait_unless_stopped

T = TypeVar("T")

RETRY_WAIT_SECONDS = 1200
RETRIES = 15

CAPACITY_WAIT_SECONDS = 300
CAPACITY_RETRIES = 6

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


class OutageKind(str, Enum):
    EXHAUSTED = "exhausted"
    CAPACITY = "capacity"


@dataclass(frozen=True)
class Outage:
    """What stands in a dispatch's way for now, and how long it is given."""

    kind: OutageKind
    marker: str
    wait_seconds: int
    retries: int


def exhausted(marker: str, limits: dict | None = None) -> Outage:
    limits = limits or {}
    return Outage(
        OutageKind.EXHAUSTED, marker,
        wait_seconds=limits.get("exhausted_retry_wait_s", RETRY_WAIT_SECONDS),
        retries=limits.get("exhausted_retries", RETRIES),
    )


def at_capacity(marker: str) -> Outage:
    return Outage(OutageKind.CAPACITY, marker, wait_seconds=CAPACITY_WAIT_SECONDS, retries=CAPACITY_RETRIES)


def is_exhaustion(text: str) -> bool:
    return any(p.search(text) for p in PATTERNS)


def marker(log_text: str, provider: Provider) -> str | None:
    """The evidence in `log_text` that the account is exhausted, or `None`.

    Every `Provider.structured_marker()` answer is exhaustion; failing that,
    the first text marker in the provider's tool-level view of the log, so
    a role quoting "rate limit" in its own findings is never one."""
    found = provider.structured_marker(log_text)
    if found is not None:
        return found
    for pattern in PATTERNS:
        match = pattern.search(provider.diagnostic_text(log_text))
        if match:
            return match.group(0)
    return None


def outage(log_text: str, provider: Provider, limits: dict | None = None) -> Outage | None:
    """The outage `log_text` reports, or `None`. An exhausted account is
    read first: it is the longer wait, and a log holding both is one."""
    found = marker(log_text, provider)
    if found is not None:
        return exhausted(found, limits)

    found = provider.capacity_marker(log_text)
    if found is not None:
        return at_capacity(found)
    return None


def retry(
    once: Callable[[], tuple[T, Outage | None]],
    *,
    label: str,
    spec: str,
    wait_fn: Callable[[float], bool] | None = None,
) -> T:
    """Run `once()` -- which returns its result and the outage it hit, or
    `None` -- again after each wait while it keeps hitting one.

    Each wait is one console line under `label`. `wait_fn(seconds)` returns
    True when a stop arrived during the wait, which ends the retries; it
    defaults to `runner.wait_unless_stopped`. When the outage's retries run
    out, or a stop arrives, the last result stands."""
    wait = wait_fn or wait_unless_stopped

    attempt = 0
    while True:
        result, found = once()
        if found is None or attempt >= found.retries:
            return result

        attempt += 1
        console.report(
            label,
            f"{spec}: unavailable for now ({found.marker}) -- "
            f"retry {attempt}/{found.retries} in {found.wait_seconds // 60} min",
        )
        if wait(found.wait_seconds):
            return result
