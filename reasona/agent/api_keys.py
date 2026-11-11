"""Which API key a dispatch runs on, when the operator set any.

A provider names the environment variables that may hold its API keys, in
order (`Provider.api_key_vars`), and the variable its CLI reads a key from
(`Provider.api_key_env`). A dispatch runs on the first named key that is set
and the API has not refused in this process. With none left it runs on the
environment as it is -- for `claude`, the subscription login.

    ANTHROPIC_API_KEY1 --refused--> ANTHROPIC_API_KEY2 --refused--> subscription

The API refuses a key that is out of credit or that it rejects. A refused
key stays out for the rest of the process: neither clears by waiting, so a
dispatch sent to it again fails the same way. A new process tries every key
again, one refused dispatch each.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping

from reasona.agent.providers.base import Provider

_refused: set[str] = set()
_lock = threading.Lock()


def pick(provider: Provider, env: Mapping[str, str]) -> str | None:
    """The first of `provider.api_key_vars` set in `env` and not refused,
    or `None` for none."""
    with _lock:
        refused = set(_refused)

    for var in provider.api_key_vars:
        if env.get(var) and var not in refused:
            return var
    return None


def env_for(provider: Provider, env: dict[str, str], var: str | None) -> dict[str, str]:
    """`env` with `var`'s key passed under `provider.api_key_env`; `env`
    itself when `var` is `None`."""
    if var is None:
        return env
    return {**env, provider.api_key_env: env[var]}


def refuse(var: str) -> None:
    """Leave `var`'s key out for the rest of this process."""
    with _lock:
        _refused.add(var)
