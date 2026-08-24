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

Every raw spec (flag, env var, or config-file entry) is parsed by the shared
`reasona.model_spec.parse_spec` grammar rather than a local copy -- see
that module's docstring for the incident (a fourth, comma-joined segment
silently kept as part of the effort) a local copy here used to produce.
`dev` and `final_audit` reject a raw spec containing a comma outright, since
neither takes a list; `review` is the only plan-side role that does, and its
list form (repeated flag, comma-split env var, or a config-file string/YAML
list under `plan-models: review:`) is handled by `resolve_review_list`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from reasona import config_file, model_spec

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


def _resolve_from_raw(role: str, raw: str, source: str, fb_adapter: str, fb_effort: str) -> ResolvedModel:
    """Turn one raw `agent[:model[:effort]]` spec into a `ResolvedModel`.

    Delegates the grammar to `model_spec.parse_spec`, the single authority
    both halves (`reasona.model_config` and this module) now share --
    see `reasona/model_spec.py`'s module docstring for the incident two
    divergent local copies caused. `dev` and `final_audit` take a single
    spec, not a list (`review` is the only plan-side role that does), so a
    comma in `raw` for either is rejected here before it can reach
    `parse_spec` and end up silently folded into a segment (the exact shape
    of the original incident: a fourth, comma-joined segment kept as part
    of the effort). The empty-field fallback rule matches PR 2's: `agent`
    and `effort` fall back to this role's own default when omitted, `model`
    stays `""` -- `parse_spec` already returns `""` rather than `None` for
    an omitted field, so no fallback is applied to it here.
    """
    if role in ("dev", "final_audit") and "," in raw:
        raise model_spec.ModelSpecError(
            f"{role}: model spec {raw!r} contains a comma -- "
            f"role {role!r} takes a single spec, not a list (from {source})"
        )
    try:
        spec = model_spec.parse_spec(raw, role)
    except model_spec.ModelSpecError as exc:
        raise model_spec.ModelSpecError(f"{exc} (from {source})") from exc
    return ResolvedModel(
        role=role,
        model=spec.model,
        adapter=spec.agent or fb_adapter,
        effort=spec.effort or fb_effort,
        source=source,
    )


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

    if flag:
        return _resolve_from_raw(role, flag, "flag", fb_adapter, fb_effort)

    env_val = _env(_ENV_VARS[role], env)
    if env_val:
        return _resolve_from_raw(role, env_val, f"env:{_ENV_VARS[role]}", fb_adapter, fb_effort)

    cfg_hit = _config(role, project_cfg, global_cfg)
    if cfg_hit:
        return _resolve_from_raw(role, cfg_hit[0], cfg_hit[1], fb_adapter, fb_effort)

    return ResolvedModel(role=role, model=fb_model, adapter=fb_adapter, effort=fb_effort, source="default")


def resolve_review_list(
    flags: list[str] | None,
    *,
    env: dict[str, str] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
) -> list[ResolvedModel]:
    """One `ResolvedModel` per `--review` entry given.

    `flags` empty/None falls through to the env var (comma-split via
    `model_spec.split_specs`), then to the config-file layer read through
    `config_file.model_specs_for` (project cfg wins over global cfg, same
    precedence `_config()` uses for the single-value roles) -- a
    comma-separated string or a YAML list under `plan-models: review:`
    each produce one reviewer per entry there, exactly like a repeated
    `--review` flag or a comma-split env var already do. Only once none of
    those layers produced anything does this fall to the single bare
    default, returned as a one-element list.
    """
    env = env if env is not None else dict(os.environ)
    project_cfg = project_cfg if project_cfg is not None else {}
    global_cfg = global_cfg if global_cfg is not None else {}
    fb_model, fb_adapter, fb_effort = _DEFAULTS["review"]

    if flags:
        flag_specs = [f for raw_flag in flags for f in model_spec.split_specs(raw_flag)]
        if flag_specs:
            return [_resolve_from_raw("review", f, "flag", fb_adapter, fb_effort) for f in flag_specs]

    env_val = _env(_ENV_VARS["review"], env)
    if env_val:
        env_specs = model_spec.split_specs(env_val)
        if env_specs:
            source = f"env:{_ENV_VARS['review']}"
            return [_resolve_from_raw("review", f, source, fb_adapter, fb_effort) for f in env_specs]

    source = "config:project:review"
    try:
        specs = config_file.model_specs_for("review", project_cfg, models_key="plan-models")
    except model_spec.ModelSpecError as exc:
        raise model_spec.ModelSpecError(f"{exc} (from {source})") from exc
    if not specs:
        source = "config:global:review"
        try:
            specs = config_file.model_specs_for("review", global_cfg, models_key="plan-models")
        except model_spec.ModelSpecError as exc:
            raise model_spec.ModelSpecError(f"{exc} (from {source})") from exc
    if specs:
        return [_resolve_from_raw("review", f, source, fb_adapter, fb_effort) for f in specs]

    return [ResolvedModel(role="review", model=fb_model, adapter=fb_adapter, effort=fb_effort, source="default")]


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


