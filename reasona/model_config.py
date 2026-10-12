"""Per-role model/adapter/effort resolution with priority chains and recorded provenance.

Matches dev-ralf's CURRENT `SKILL.md` model-resolution table exactly, not
an earlier `dev-ralf-renewal-*.md` design that has since been superseded
(SKILL.md line 133: "**Each row is self-contained: no row's resolution
ever consults another row's flag or env var** ... there is no cross-role
fallback anywhere in this table"; `rationale.md` -> *Role resolution*
records the two earlier drafts that DID chain across roles -- a `bugbot`/
`dev-escalation`/`final-audit` fallback to `compliance`'s slot, and a
`recheck` fallback to `review`'s resolved outcome -- and why both were
abandoned: "it coupled unrelated roles' configuration, and made the
effective model of any one role a function of three variables instead of
one"). This module used to implement exactly those two abandoned designs;
it no longer does. Every role, including `recheck`, `bugbot` and
`final_audit`, resolves through the SAME flat chain:

    flag > own env var > project config file > global config file > own hardcoded default

    dev:            --dev            -> REASONA_DEV_DEV_MODEL            -> project cfg -> global cfg -> claude:sonnet:high
    review:         --review         -> REASONA_DEV_REVIEW_MODEL         -> project cfg -> global cfg -> claude:opus:high
    recheck:        --recheck        -> REASONA_DEV_RECHECK_MODEL        -> project cfg -> global cfg -> claude:sonnet:high
    bugbot:         --bugbot         -> REASONA_DEV_BUGBOT_MODEL         -> project cfg -> global cfg -> claude:opus:high
    compliance:     --compliance     -> REASONA_DEV_COMPLIANCE_MODEL     -> project cfg -> global cfg -> claude:sonnet:high
    final_audit:    --final-audit    -> REASONA_DEV_FINAL_AUDIT_MODEL    -> project cfg -> global cfg -> claude:opus:high
    dev_escalation:                     REASONA_DEV_DEV_ESCALATION_MODEL -> project cfg -> global cfg -> claude:opus:high

`dev_escalation` has no flag: `run-plan` registers one only for the roles
in `cli._ROLE_FLAGS`, so this row starts at its env var.

Every layer accepts `reasona.model_spec`'s shared `agent[:model[:effort]]`
grammar (`parse_spec`) -- not a local copy of it (see that module's own
docstring for the incident two divergent copies of this parser caused).
`review`, `recheck` and `bugbot` (`LIST_ROLES`) are the only roles a layer
may resolve to MORE than one spec for (`resolve_spec_list`/
`resolve_review_list`, `"review_all"`/`"recheck_all"`/`"bugbot_all"` below)
-- every other role's raw string is rejected outright if it contains a
comma, named by role (see `resolve()`).

This module never applies LEGACY_ROUTING (bandit) logic -- it is the
single source of truth for the `model:`/adapter/`effort:` values written
onto every generated plan.yaml step and review.yaml agent, and BanditRouter
treats an explicit `model:` as authoritative regardless of routing mode
(docs/ARCHITECTURE.md §3.1). Resolving everything here IS what keeps the
run "dev-ralf-faithful": whatever this module picks is exactly what
executes, nothing adaptive, nothing hardcoded downstream.

CONDUCTOR-COLLAPSE guard: every resolution records not just the value but
WHERE it came from (flag/env/config/default) so a wrong model is
diagnosable after the fact -- never re-derive silently at a later point in
the pipeline. A rejected spec carries that same layer in its error message,
since the layer is the half of the message that tells an operator which
file to open.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from reasona import config_file, model_spec

# role: (model, adapter, effort) -- the ONLY place a model/adapter/effort
# default may be written as a literal in this project. Every consumer
# (plan_compile.py, pr_cycle.py, plugin.py) reads a ResolvedModel
# instead of naming an adapter or effort itself. `recheck` has its OWN
# entry here (SKILL.md's own default: claude:sonnet:high) -- it does not
# borrow review's.
_DEFAULTS: dict[str, tuple[str, str, str]] = {
    "dev": ("sonnet", "claude", "high"),
    "review": ("opus", "claude", "high"),
    "recheck": ("sonnet", "claude", "high"),
    # Was ("deepseek-v4-pro", "kilo", "high") -- docs/ARCHITECTURE.md §3.5.0
    # already found this diverged from SKILL.md's own measured default
    # (`claude:opus:high`) and corrected `legacy.yaml`'s static copy to
    # match, but never this dict -- the actual drift outlived the former framework.
    "bugbot": ("opus", "claude", "high"),
    "compliance": ("sonnet", "claude", "high"),
    "final_audit": ("opus", "claude", "high"),
    "dev_escalation": ("opus", "claude", "high"),
}

_ENV_VARS: dict[str, str] = {
    "dev": "REASONA_DEV_DEV_MODEL",
    "review": "REASONA_DEV_REVIEW_MODEL",
    "recheck": "REASONA_DEV_RECHECK_MODEL",
    "bugbot": "REASONA_DEV_BUGBOT_MODEL",
    "compliance": "REASONA_DEV_COMPLIANCE_MODEL",
    "final_audit": "REASONA_DEV_FINAL_AUDIT_MODEL",
    "dev_escalation": "REASONA_DEV_DEV_ESCALATION_MODEL",
}

#: The roles one layer may give more than one spec. Each fans out to one
#: dispatch per spec; every other role, `compliance` included, takes one.
LIST_ROLES = ("review", "recheck", "bugbot")
_LIST_ROLES_TEXT = "/".join(repr(role) for role in LIST_ROLES)


@dataclass(frozen=True)
class ResolvedModel:
    role: str
    model: str
    adapter: str
    effort: str
    source: str  # "flag" | "env:<VAR>" | "config:project:<role>" | "config:global:<role>" | "default"


def _role_defaults(role: str) -> tuple[str, str, str]:
    return _DEFAULTS[role]


def _env(var: str, env: dict[str, str]) -> str | None:
    val = env.get(var)
    return val.strip() if val and val.strip() else None


def _config(role: str, project_cfg: dict, global_cfg: dict) -> tuple[str, str] | None:
    """Check project config, then global config, for `models.<role>`."""
    val = config_file.model_for(role, project_cfg)
    if val:
        return val, f"config:project:{role}"
    val = config_file.model_for(role, global_cfg)
    if val:
        return val, f"config:global:{role}"
    return None


def _to_resolved(role: str, raw: str, source: str) -> ResolvedModel:
    """Parse one already-comma-free `raw` spec via `model_spec.parse_spec`
    and fill this role's own fallback agent/effort into whichever field
    parsing left empty. `model` is never backfilled -- an empty model is
    the operator asking for the tool's own default, not "unset, use ours".

    A `ModelSpecError` from `parse_spec` (unknown agent, a fourth segment,
    an effort segment on an agent with none) is re-raised with `source`
    appended, so the message names the role, the raw string, AND the layer
    it came from.
    """
    try:
        spec = model_spec.parse_spec(raw, role)
    except model_spec.ModelSpecError as exc:
        raise model_spec.ModelSpecError(f"{exc} (from {source})") from exc
    _, fb_agent, fb_effort = _role_defaults(role)
    return ResolvedModel(
        role=role,
        model=spec.model,
        adapter=spec.agent or fb_agent,
        effort=spec.effort or fb_effort,
        source=source,
    )


def resolve(
    role: str,
    *,
    flag: str | None = None,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> ResolvedModel:
    """Resolve one single-value role: flag -> its OWN env var -> project
    cfg -> global cfg -> its OWN hardcoded default. Every role takes this
    exact same path -- no role's resolution ever reads another role's flag,
    env var, or resolved value (SKILL.md: "no cross-role fallback anywhere
    in this table"; see the module docstring for the two designs that used
    to do this and were abandoned).

    `env` defaults to `os.environ`; `project_cfg`/`global_cfg` default to
    loading nothing (`{}`) rather than touching the filesystem, so tests
    and any caller that has already loaded these once (`resolve_all` does)
    stay explicit and side-effect-free. Use `config_file.load_global()` /
    `config_file.load_project(workdir)` to actually load them.

    A raw string carrying a comma is rejected here regardless of which
    layer it came from -- only `LIST_ROLES` interpret a comma as a list
    (`resolve_spec_list`); every other role's comma is an operator writing
    a list where none is read.
    """
    env = env if env is not None else dict(os.environ)
    project_cfg = project_cfg if project_cfg is not None else {}
    global_cfg = global_cfg if global_cfg is not None else {}
    fb_model, fb_agent, fb_effort = _role_defaults(role)

    def _single(raw: str, source: str) -> ResolvedModel:
        if "," in raw:
            raise model_spec.ModelSpecError(
                f"{role}: model spec {raw!r} (from {source}) contains a comma -- "
                f"{role!r} takes a single value; only {_LIST_ROLES_TEXT} accept a list"
            )
        return _to_resolved(role, raw, source)

    if flag:
        return _single(flag, "flag")

    env_val = _env(_ENV_VARS[role], env)
    if env_val:
        return _single(env_val, f"env:{_ENV_VARS[role]}")

    cfg_hit = _config(role, project_cfg, global_cfg)
    if cfg_hit:
        return _single(cfg_hit[0], cfg_hit[1])

    return ResolvedModel(role=role, model=fb_model, adapter=fb_agent, effort=fb_effort, source="default")


def resolve_spec_list(
    role: str,
    flags: list[str] | None,
    *,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> list[ResolvedModel]:
    """Resolve a list-capable role (`LIST_ROLES`, `multi-roles`,
    decided (ii)) to one `ResolvedModel` per spec, from whichever layer
    wins -- flag(s) -> env var -> project config -> global config -> the
    role's own single-element default. A comma anywhere in this chain
    (a repeated flag's own value, the env var, or a config-file string) is
    split into independent specs via `model_spec.split_specs`; a config
    value given as a YAML list is taken element-wise
    (`config_file.model_specs_for`) with no further comma-splitting.

    `flags` mirrors dev-ralf's own repeatable `--review` convention: each
    element may itself carry a comma (`"codex:o1:max,ocr"` is two specs),
    so every element is split before parsing. Falls through to the next
    layer only when a layer resolves to zero specs, not merely when
    `flags` itself is falsy -- e.g. an empty list behaves like `None`.
    """
    env = env if env is not None else dict(os.environ)
    project_cfg = project_cfg if project_cfg is not None else {}
    global_cfg = global_cfg if global_cfg is not None else {}

    if flags:
        raw_specs = [s for f in flags for s in model_spec.split_specs(f)]
        if raw_specs:
            return [_to_resolved(role, s, "flag") for s in raw_specs]

    env_var = _ENV_VARS[role]
    env_val = _env(env_var, env)
    if env_val:
        raw_specs = model_spec.split_specs(env_val)
        if raw_specs:
            return [_to_resolved(role, s, f"env:{env_var}") for s in raw_specs]

    project_specs = config_file.model_specs_for(role, project_cfg)
    if project_specs:
        return [_to_resolved(role, s, f"config:project:{role}") for s in project_specs]

    global_specs = config_file.model_specs_for(role, global_cfg)
    if global_specs:
        return [_to_resolved(role, s, f"config:global:{role}") for s in global_specs]

    fb_model, fb_agent, fb_effort = _role_defaults(role)
    return [ResolvedModel(role=role, model=fb_model, adapter=fb_agent, effort=fb_effort, source="default")]


def resolve_review_list(
    flags: list[str] | None,
    *,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> list[ResolvedModel]:
    """One `ResolvedModel` per `--review` flag given (repeatable, dev-ralf's
    own multi-reviewer convention -- `--review` is the only role flag
    dev-ralf itself allows more than once). Thin wrapper over
    `resolve_spec_list("review", ...)`, kept as its own name since it
    predates `recheck` gaining the same list resolution.
    """
    return resolve_spec_list("review", flags, env=env, project_cfg=project_cfg, global_cfg=global_cfg)


def resolve_all(
    *,
    flags: dict[str, str] | None = None,
    review_flags: list[str] | None = None,
    env: dict[str, str] | None = None,
    workdir: str | Path | None = None,
    load_config_files: bool = True,
) -> dict:
    """Resolve every role. No role depends on another's resolved value
    (see `resolve()`'s own docstring), so there is no ordering constraint
    here beyond needing `reviewers`/`rechecks`/`bugbots` computed before
    they are read into the returned dict below.

    When `load_config_files` is True (default), actually reads
    `~/.reasona/reasona.yaml` and `<workdir>/.reasona/reasona.yaml` from disk
    (`workdir` defaults to `Path.cwd()`, matching
    `plan_compile.compile_to_legacy_plan()`'s own convention -- see
    docs/ARCHITECTURE.md §0.1). Pass `load_config_files=False` (or explicit
    empty dicts via `resolve()` directly) to keep resolution
    filesystem-free, e.g. in tests.

    `review_flags` is the full repeatable `--review` list (see
    `resolve_spec_list`); `flags["review"]` (if present) is still used as a
    single-value fallback when `review_flags` is empty, so a caller that
    only has the single-value `flags` dict (e.g. `compile-plan`, which never
    dispatches multiple reviewers) keeps working unchanged. `flags["recheck"]`
    and `flags["bugbot"]` get the same treatment for their own lists. The
    result's `"review"`/`"recheck"`/`"bugbot"` keys are always the FIRST
    resolved spec -- the one every other call site in this project already
    reads (`pr_cycle.py`'s non-review roles, `legacy_config.py`'s
    role_model_policy sync) -- and `"review_all"`/`"recheck_all"`/
    `"bugbot_all"` are the full ordered lists (always >= 1 element each).
    """
    flags = flags or {}
    env = env if env is not None else dict(os.environ)

    if load_config_files:
        project_cfg = config_file.load_project(workdir if workdir is not None else Path.cwd())
        global_cfg = config_file.load_global()
    else:
        project_cfg, global_cfg = {}, {}

    review_flag_list = review_flags if review_flags else ([flags["review"]] if flags.get("review") else None)
    reviewers = resolve_spec_list("review", review_flag_list, env=env, project_cfg=project_cfg, global_cfg=global_cfg)
    review = reviewers[0]

    recheck_flag_list = [flags["recheck"]] if flags.get("recheck") else None
    rechecks = resolve_spec_list("recheck", recheck_flag_list, env=env, project_cfg=project_cfg, global_cfg=global_cfg)
    recheck = rechecks[0]

    bugbot_flag_list = [flags["bugbot"]] if flags.get("bugbot") else None
    bugbots = resolve_spec_list("bugbot", bugbot_flag_list, env=env, project_cfg=project_cfg, global_cfg=global_cfg)

    return {
        "dev": resolve("dev", flag=flags.get("dev"), env=env, project_cfg=project_cfg, global_cfg=global_cfg),
        "review": review,
        "review_all": reviewers,
        "recheck": recheck,
        "recheck_all": rechecks,
        "compliance": resolve("compliance", flag=flags.get("compliance"), env=env, project_cfg=project_cfg, global_cfg=global_cfg),
        "bugbot": bugbots[0],
        "bugbot_all": bugbots,
        "final_audit": resolve(
            "final_audit", flag=flags.get("final_audit"), env=env,
            project_cfg=project_cfg, global_cfg=global_cfg,
        ),
        "dev_escalation": resolve("dev_escalation", env=env, project_cfg=project_cfg, global_cfg=global_cfg),
    }
