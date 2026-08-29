"""reasona's own two-layer config cascade -- mirrors the former framework's pattern
(`~/.legacy/legacy.yaml` -> `<workdir>/.legacy/legacy.yaml`) but
scoped to exactly two layers, as decided for this project:

    ~/.reasona/reasona.yaml           -- global (user-wide defaults)
    <workdir>/.reasona/reasona.yaml   -- project/local (overrides global)

The filename is `reasona.yaml`, not a generic `config.yaml` -- `.reasona/`
is the shared namespace this whole product family lives under, and this
one FILE is shared too: `reasona make-plan` (the former `reasona-plan`,
merged into this package -- `reasona/plan/`) reads/writes the same
`reasona.yaml`, under its own top-level key (`plan-models:`) next to this
module's `dev-models:`. Namespacing by KEY, not by a separate file per
product, is deliberate -- see `model_for()`.

This is a SEPARATE cascade from the former framework's own six-layer one
(docs/ARCHITECTURE.md §0.1) -- reasona's config file only ever sets
`REASONA_DEV_*`-equivalent role->model defaults; it never touches
`legacy.yaml` itself.

File format -- each value is either a bare model name or dev-ralf's own
`tool:model:effort` composite (`reasona.model_config._split_composite`
parses either shape identically to a flag or env var):

    dev-models:
      dev: claude:sonnet:high
      review: claude:opus:high
      recheck: claude:sonnet:high
      bugbot: kilo:deepseek-v4-pro:high
      compliance: claude:sonnet:high
      final_audit: claude:opus:high
      dev_escalation: claude:opus:high
    plan-models:
      dev: claude:opus:high
      review: claude:opus:high
      final_audit: claude:opus:high

Any subset of roles may be present under either top-level key; missing
keys simply fall through to the next layer in the caller's own priority
chain (`reasona.model_config.resolve()` for `dev-models`,
`reasona.plan.model_config.resolve()` for `plan-models`). `model_for()`
takes `models_key` explicitly rather than hardcoding `dev-models` -- see
its own docstring.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from reasona import model_spec

GLOBAL_CONFIG_PATH = Path.home() / ".reasona" / "reasona.yaml"


def _load_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def load_global() -> dict:
    return _load_yaml(GLOBAL_CONFIG_PATH)


def load_project(workdir: str | Path) -> dict:
    """`<workdir>/.reasona/reasona.yaml` -- same `workdir` that
    `reasona.plan_compile.compile_to_legacy_plan()` anchors the audit
    trail to (docs/ARCHITECTURE.md §0.1), never reasona's own install
    location.
    """
    return _load_yaml(Path(workdir) / ".reasona" / "reasona.yaml")


def model_for(role: str, cfg: dict, *, models_key: str = "dev-models") -> str | None:
    """Extract `<models_key>.<role>` from a loaded config dict, or None if
    absent. `models_key` defaults to `"dev-models"` -- `reasona.
    model_config`'s own callers never pass it, preserving exact prior
    behavior. `reasona.plan.model_config` passes `models_key=
    "plan-models"` explicitly -- see module docstring for why this file is
    key-namespaced per product rather than split into one file each.
    """
    models = cfg.get(models_key)
    if not isinstance(models, dict):
        return None
    val = models.get(role)
    return val.strip() if isinstance(val, str) and val.strip() else None


def model_specs_for(role: str, cfg: dict, *, models_key: str = "dev-models") -> list[str]:
    """Extract `<models_key>.<role>` as a list of raw spec strings, for a
    role that accepts more than one reviewer (`review`/`recheck` --
    `multi-roles`, decided (ii)).

    A `str` value is comma-split (`model_spec.split_specs`) -- the same
    interpretation a repeated flag or a comma-separated env var gets. A
    `list` value is taken element-wise, each entry stripped and kept as one
    spec; a list element is never itself comma-split (`config-list-form`,
    decided (i)) -- `["a", "b,c"]` is two entries, and the second is a
    malformed spec for `model_spec.parse_spec` to reject, not two specs.
    An absent role, or an empty string, returns `[]`. Any other value type
    (int, dict, a list containing a non-string element) raises
    `model_spec.ModelSpecError` naming the role and the type found -- this
    is the config-file case for the incident this module's docstring
    references: a YAML list silently read as "not configured" is a codex
    reviewer replaced by the default claude one without a word said about
    it.
    """
    models = cfg.get(models_key)
    if not isinstance(models, dict):
        return []
    val = models.get(role)
    if val is None:
        return []
    if isinstance(val, str):
        return model_spec.split_specs(val)
    if isinstance(val, list):
        specs = []
        for item in val:
            if not isinstance(item, str):
                raise model_spec.ModelSpecError(
                    f"{role}: model spec list entry must be a string, got {type(item).__name__}"
                )
            item = item.strip()
            if item:
                specs.append(item)
        return specs
    raise model_spec.ModelSpecError(
        f"{role}: model spec config value must be a string or a list, got {type(val).__name__}"
    )


def ci_command(kind: str, cfg: dict) -> str | None:
    """Extract `ci.<kind>` (`kind` is `"fast"`, `"full"`, or `"doc"`) from a
    loaded config dict -- B-5's local CI gate (`reasona.ci_gate`):

        ci:
          fast: "cargo check --workspace --all-targets"   # after every dev fix
          full: "make ci"                                  # once before /gh-pr
          doc: "make lint-md"                               # markdown-only units only

    Unconfigured (the default, no `ci:` key at all) means the gate this
    key feeds is simply not run -- the pre-existing behavior, unaffected
    unless an operator opts in. Same shell-string, two-layer resolution as
    every other setting in this file (`resolve_ci_command()` below).
    """
    ci = cfg.get("ci")
    if not isinstance(ci, dict):
        return None
    val = ci.get(kind)
    return val.strip() if isinstance(val, str) and val.strip() else None


def resolve_ci_command(kind: str, project_cfg: dict, global_cfg: dict) -> str | None:
    """Project config wins over global, same precedence as every model
    slot -- see `model_config.resolve()`."""
    return ci_command(kind, project_cfg) or ci_command(kind, global_cfg)
