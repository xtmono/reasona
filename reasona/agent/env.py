"""Environment variable filtering for a spawned agent CLI process.

**Denylist, not allowlist** -- unlike the former framework's own `build_filtered_env()`
(`legacy/adapters/env_isolation.py`), which starts from an empty dict and
adds back a ~40-variable allowlist including a Windows-specific half this
project has never needed. The actual failure mode this module guards
against is narrower: reasona's own driver commonly runs AS A CHILD of an
already-running `claude` (or another agent CLI's) session -- this very
development session is one -- and a handful of session-identity variables
from that PARENT would otherwise pass straight through `os.environ` into
the CHILD `claude`/`agy`/etc. process this project spawns, making that
child think it is continuing, or is a child of, the wrong session rather
than a fresh single-shot one (see the plan's background section, *What this
plan does not adopt* -- every dispatch here is meant to be independent).
Stripping a small, named set of variables is enough to fix that; discarding
everything and re-deriving PATH/HOME/locale/SSH-agent/etc. from scratch is
not needed to fix it and risks dropping something a target CLI legitimately
needs that the former framework's list never anticipated.

Surveyed against a live reasona development session (2026-08-24):

    CLAUDE_CODE_SESSION_ID, CLAUDE_CODE_BRIDGE_SESSION_ID,
    CLAUDE_CODE_CHILD_SESSION, CLAUDE_CODE_MESSAGING_SOCKET,
    CLAUDE_CODE_MESSAGING_TOKEN, CLAUDE_PID
        Process/session identity of the PARENT session. A spawned `claude -p`
        that inherits these can attach to the parent's IPC socket or session
        instead of starting the fresh, isolated one this project's dispatch
        model assumes.
    CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS
        Opts a spawned Claude Code session into launching its OWN teammate
        sessions -- exactly the delegation `role_preamble`'s `DO IT
        YOURSELF` clause exists to forbid (the 2026-08-23 plan-49 PR-2
        incident it documents). the former framework's own `env_isolation.py` denies
        this unconditionally for the identical reason -- confirmed here,
        not assumed, since the variable is independently well-known.
    CLAUDE_CODE_ENTRYPOINT, CLAUDE_CODE_EXECPATH, CLAUDECODE
        Identify the PARENT invocation's entry point and binary path; a
        nested child reading these can misdetect its own launch context.
    DEV_RALF_*_MODEL, PLAN_RALF_*_MODEL
        Per-role model overrides for a DIFFERENT dispatcher (dev-ralf /
        plan-ralf), present in this project's own development environment.
        Harmless to most CLIs, but a target tool that happens to read a
        same-named variable for its own config would silently pick up a
        setting this project's `.reasona/reasona.yaml` never made.

Everything else in the parent's environment passes through unchanged --
`PATH`, `HOME`, locale, the SSH agent socket, and any provider API key the
CLI itself needs all continue to reach the child exactly as they do today.
"""
from __future__ import annotations

import os

_DENY_EXACT: frozenset[str] = frozenset(
    {
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_BRIDGE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_PID",
        "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDECODE",
    }
)

_DENY_PREFIXES: tuple[str, ...] = ("DEV_RALF_", "PLAN_RALF_")


def _is_denied(key: str) -> bool:
    return key in _DENY_EXACT or key.startswith(_DENY_PREFIXES)


def filtered_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """A copy of `base` (default: `os.environ`) with nested-execution-hazard
    variables removed. Never mutates its input.
    """
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if not _is_denied(k)}
