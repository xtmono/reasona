"""Per-role model/adapter/effort resolution -- reasona-plan's own version of
`reasona.model_config`, narrowed to plan-ralf's three roles (SKILL.md
"Parse input"):

    flag > env var > project config > global config > default

    dev:          --dev          -> REASONA_PLAN_DEV_MODEL          -> claude:opus:high
    review:       --review (list)-> REASONA_PLAN_REVIEW_MODEL (,-split) -> [claude:opus:high]
    final_audit:  --final-audit  -> REASONA_PLAN_FINAL_AUDIT_MODEL  -> claude:opus:high

`final_audit` does NOT inherit `--dev` -- SKILL.md line 68: "a cheaper `dev`
default cannot silently weaken the last-line full-plan audit." `internal`
lands here ONLY if the user typed it; a defaulted role is always external,
because an omitted flag becoming `internal` would run the role on the
orchestrator's own model and defeat reviewer independence (same rule).

`--review` is repeatable (plan-ralf's own convention -- SKILL.md: "each adds
one independent reviewer"; reasona's own `--review` repeatability was
ported FROM here). A `--review` flag present even once overrides
`REASONA_PLAN_REVIEW_MODEL` entirely (no merging flag + env lists).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from reasona import config_file

_DEFAULTS: dict[str, tuple[str, str, str]] = {
    "dev": ("opus", "claude", "high"),
    "review": ("opus", "claude", "high"),
    "final_audit": ("opus", "claude", "high"),
}

_ENV_VARS: dict[str, str] = {
    "dev": "REASONA_PLAN_DEV_MODEL",
    "review": "REASONA_PLAN_REVIEW_MODEL",
    "final_audit": "REASONA_PLAN_FINAL_AUDIT_MODEL",
}


@dataclass(frozen=True)
class ResolvedModel:
    role: str
    model: str
    adapter: str
    effort: str
    source: str  # "flag" | "env:<VAR>" | "config:project:<role>" | "config:global:<role>" | "default"


def _split_composite(raw: str) -> tuple[str | None, str, str | None]:
    """Parse plan-ralf's own `tool[:model[:effort]]` shape (SKILL.md).

    `"opus"`               -> (None, "opus", None)
    `"claude:opus"`        -> ("claude", "opus", None)
    `"claude:opus:high"`   -> ("claude", "opus", "high")
    """
    parts = [p.strip() for p in raw.split(":")]
    if len(parts) == 1:
        return None, parts[0], None
    if len(parts) == 2:
        return parts[0], parts[1], None
    return parts[0], parts[1], parts[2]


def _env(var: str, env: dict[str, str]) -> str | None:
    val = env.get(var)
    return val.strip() if val and val.strip() else None


def _config(role: str, project_cfg: dict, global_cfg: dict) -> tuple[str, str] | None:
    val = config_file.model_for(role, project_cfg, models_key="plan-models")
    if val:
        return val, f"config:project:{role}"
    val = config_file.model_for(role, global_cfg, models_key="plan-models")
    if val:
        return val, f"config:global:{role}"
    return None


def resolve(
    role: str,
    *,
    flag: str | None = None,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> ResolvedModel:
    env = env if env is not None else dict(os.environ)
    project_cfg = project_cfg if project_cfg is not None else {}
    global_cfg = global_cfg if global_cfg is not None else {}
    fb_model, fb_adapter, fb_effort = _DEFAULTS[role]

    def _spec_from(raw: str, source: str) -> ResolvedModel:
        adapter, model, effort = _split_composite(raw)
        return ResolvedModel(role=role, model=model, adapter=adapter or fb_adapter, effort=effort or fb_effort, source=source)

    if flag:
        return _spec_from(flag, "flag")

    env_val = _env(_ENV_VARS[role], env)
    if env_val:
        return _spec_from(env_val, f"env:{_ENV_VARS[role]}")

    cfg_hit = _config(role, project_cfg, global_cfg)
    if cfg_hit:
        return _spec_from(cfg_hit[0], cfg_hit[1])

    return ResolvedModel(role=role, model=fb_model, adapter=fb_adapter, effort=fb_effort, source="default")


def resolve_review_list(
    flags: list[str] | None,
    *,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> list[ResolvedModel]:
    """One `ResolvedModel` per `--review` flag given.

    `flags` empty/None falls through to the normal single-reviewer chain
    (env var, comma-split, else project cfg / global cfg / default),
    returned as a one-or-more-element list.
    """
    env = env if env is not None else dict(os.environ)
    project_cfg = project_cfg if project_cfg is not None else {}
    global_cfg = global_cfg if global_cfg is not None else {}
    if flags:
        return [resolve("review", flag=f, env=env, project_cfg=project_cfg, global_cfg=global_cfg) for f in flags]

    env_val = _env(_ENV_VARS["review"], env)
    if env_val:
        return [resolve("review", flag=f, env=env, project_cfg=project_cfg, global_cfg=global_cfg) for f in env_val.split(",") if f.strip()]

    return [resolve("review", env=env, project_cfg=project_cfg, global_cfg=global_cfg)]


def independence_warning(dev: ResolvedModel, reviewers: list[ResolvedModel], final_audit: ResolvedModel) -> str | None:
    """SKILL.md "Cross-vendor warning (E)": if every reviewer and
    `final_audit` share `dev`'s adapter (vendor), this is a WARNING, never a
    hard failure -- a single-vendor run is a legitimate, explicit choice.
    """
    vendors = {r.adapter for r in reviewers} | {final_audit.adapter}
    if vendors == {dev.adapter}:
        return (
            f"independence weak: every role shares vendor {dev.adapter!r}; "
            "add a cross-vendor --review (e.g. codex:gpt-5.6-sol)"
        )
    return None


def resolve_all(
    *,
    dev_flag: str | None = None,
    review_flags: list[str] | None = None,
    final_audit_flag: str | None = None,
    env: dict[str, str] | None = None,
    workdir: str | Path | None = None,
    load_config_files: bool = True,
) -> dict:
    """Resolve every role in the correct order (review before the warning
    check, which needs all three).
    """
    env = env if env is not None else dict(os.environ)

    if load_config_files:
        project_cfg = config_file.load_project(workdir if workdir is not None else Path.cwd())
        global_cfg = config_file.load_global()
    else:
        project_cfg, global_cfg = {}, {}

    dev = resolve("dev", flag=dev_flag, env=env, project_cfg=project_cfg, global_cfg=global_cfg)
    reviewers = resolve_review_list(review_flags, env=env, project_cfg=project_cfg, global_cfg=global_cfg)
    final_audit = resolve("final_audit", flag=final_audit_flag, env=env, project_cfg=project_cfg, global_cfg=global_cfg)

    warning = independence_warning(dev, reviewers, final_audit)

    return {
        "dev": dev,
        "review_all": reviewers,
        "final_audit": final_audit,
        "warnings": [warning] if warning else [],
    }


