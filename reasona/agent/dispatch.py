"""Single entry point for one role dispatch, replacing the old
write-a-plan.yaml-then-batch-run pair this project used against the former framework.

The one-step `plan.yaml` that pair wrote as a middle artifact is gone --
there is no batch engine here to feed a plan file to. `port` is gone too
(it existed only to keep the old batch engine's own task server from
colliding with a previous dispatch's leftover one); PR 9
(docs/plans/01-native-agent-provider.md) removed it from every caller once
none of them needed it anymore.

The role's real output is still a file, exactly as before -- this module's
own `DispatchResult` carries only the process's exit code and a diagnostic
tail, never the role's answer. What a dispatched role WRITES as its actual
output continues to be whatever the caller's prompt (built by
`reasona.agent.role_prompt`, PR 3) asked it to write; this module has
no opinion on that file's location or contents.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from reasona import role_preamble
from reasona.agent import budget as budget_mod
from reasona.agent import env as env_mod
from reasona.agent.providers import registry
from reasona.agent.runner import run as run_process
from reasona.model_config import ResolvedModel

# Comfortably under any platform's single-argument limit (POSIX ARG_MAX is
# typically hundreds of KB to a few MB) -- past this, argv itself becomes
# unwieldy in a process listing and some shells/CLIs balk well before the
# kernel would. Generous enough for a role prompt with embedded findings.
PROMPT_ARGV_THRESHOLD = 8_000

#: Same set `role_preamble` already classifies as code-writing -- one
#: authority, two consumers (that module's own module-level comment makes
#: the same point about `legacy_dispatch.DEV_SHAPED_ROLES`, which this
#: replaces).
DEV_SHAPED_ROLES = role_preamble.DEV_ROLES

# dev-ralf's own per-role dispatch timeouts (`reference/dispatch.md`): dev
# 3600s (60 min, including an escalated dev-shaped fix cycle), every other
# role (review/recheck/bugbot/compliance/final_audit) 900s (15 min). Ported
# from `legacy_dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS` /
# `DEV_ROLE_DISPATCH_TIMEOUT_SECONDS` unchanged.
ROLE_DISPATCH_TIMEOUT_SECONDS = 900
DEV_ROLE_DISPATCH_TIMEOUT_SECONDS = 3600

#: No dispatch failure is retried automatically yet -- `## Open decisions
#: (human)` -> `retry-policy` has not decided whether to, or how far. What
#: this module DOES fix regardless of that decision: retrying never changes
#: the model. `run_role_with_retry()` re-runs the identical `model` value
#: it was given every attempt -- there is no escalation branch to remove
#: later, because none was ever added.
DEFAULT_MAX_RETRIES = 0


def role_dispatch_timeout(role: str) -> int:
    """The per-role dispatch timeout `run_role()` uses when none is given."""
    return DEV_ROLE_DISPATCH_TIMEOUT_SECONDS if role in DEV_SHAPED_ROLES else ROLE_DISPATCH_TIMEOUT_SECONDS


@dataclass
class DispatchResult:
    """What the dispatch did, for diagnostics only -- mirrors
    `legacy_dispatch.DispatchResult`'s own shape and its own reason for
    being this small: the role's actual output is a file the caller already
    knows the path to, never this object.
    """

    returncode: int
    stderr_tail: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _prompt_for_argv(prompt: str, log_path: Path) -> str:
    """`prompt` unchanged when short; otherwise written to a sibling file
    and replaced by a short pointer at it, so a large fix-cycle prompt
    (a long MUST_FIX findings list) never has to fit in one argv entry.
    """
    if len(prompt) <= PROMPT_ARGV_THRESHOLD:
        return prompt
    prompt_file = log_path.with_suffix(".prompt.txt")
    prompt_file.write_text(prompt, encoding="utf-8")
    return f"Your full assignment is written to {prompt_file}. Read that file and follow it exactly."


def run_role(
    *,
    role: str,
    prompt: str,
    model: ResolvedModel,
    workdir: Path,
    log_path: Path,
    timeout: int | None = None,
    run_process_fn=None,
) -> DispatchResult:
    """Dispatch one role once, via this project's own CLI provider + runner.

    `run_process_fn`, when given, replaces `reasona.agent.runner.run` --
    tests use this the same way `pr_cycle`/`gh_pr` already accept a
    `run_role_fn` override, rather than mocking `subprocess` directly.
    """
    run = run_process_fn or run_process

    provider = registry.get(model.adapter)
    workdir = Path(workdir)
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    effective_timeout = timeout if timeout is not None else role_dispatch_timeout(role)
    argv_prompt = _prompt_for_argv(prompt, log_path)
    cmd = provider.build_command(
        prompt=argv_prompt,
        model=model.model,
        effort=model.effort,
        max_turns=budget_mod.turn_budget(model.effort),
        workdir=str(workdir),
        timeout_seconds=effective_timeout,
    )

    rc = run(
        cmd,
        cwd=str(workdir),
        timeout=effective_timeout,
        outfile=str(log_path),
        mode=provider.exec_spec.mode,
        merge_logs=provider.exec_spec.merge_logs,
        env=env_mod.filtered_env(),
    )

    if not log_path.is_file():
        # Defensive: `runner.run` always opens `outfile` for writing before
        # it does anything else, so this should be unreachable in practice.
        # Kept as an explicit check anyway -- a dispatch that produced
        # nothing must be a reported failure, never a quiet success.
        return DispatchResult(
            returncode=1,
            stderr_tail=f"no output at {log_path.name}: dispatch produced no log file",
        )

    tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-400:]
    return DispatchResult(returncode=rc, stderr_tail=tail)


def run_role_with_retry(
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    **kwargs,
) -> DispatchResult:
    """`run_role()`, retried up to `max_retries` times on a non-zero exit.

    `model` (inside `kwargs`) is passed to every attempt completely
    unchanged -- there is no attempt counter threaded into model selection
    anywhere in this function, so a caller cannot accidentally wire one in
    either. Default `max_retries=0` until `## Open decisions (human)` ->
    `retry-policy` decides whether, and how far, to retry at all.
    """
    result = run_role(**kwargs)
    attempt = 0
    while not result.ok and attempt < max_retries:
        attempt += 1
        result = run_role(**kwargs)
    return result
