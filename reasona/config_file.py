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

A third top-level key, `dev-limits:`, holds every stage cap, convergence
window, retry ceiling and default CI/acceptance timeout that used to be a
bare hardcoded module constant (`cycle_gate.MAX_REVIEW_CYCLES`, `gh_pr.
MAX_PR_REPAIR_ATTEMPTS`, `ci_gate.DEFAULT_FAST_TIMEOUT`, ...) -- see
`DEFAULT_LIMITS` for the full key list and each one's default:

    dev-limits:
      review_cycles: 8
      convergence_window: 5
      ci_fast_timeout_s: 300
      plan_cycles: 8            # make-plan's own loop cap
      gh_review_max_wait_s: 1200

It spans BOTH halves despite its name -- `make-plan` resolves its dispatch
timeouts, its loop cap (`plan_cycles`) and its FORMAT_GATE fix cap
(`plan_format_fixes`) from the same key, and `ship-plan` its watch budget
(`gh_review_max_wait_s`). See `DEFAULT_LIMITS`'s own comment for why there
is deliberately no parallel `plan-limits:`.

Any subset of keys may be present; an absent key falls through to project
-> global -> `DEFAULT_LIMITS[key]` (`resolve_dev_limit()`). Unlike
`dev-models:`/`plan-models:`, this key has NO CLI-flag or env-var layer --
see `resolve_dev_limit()`'s own docstring for why one is deliberately not
provided. The caller-side contract that makes this genuinely live-tunable
during an in-progress run (not just on the next process launch) is that
every judgment point resolves it FRESH via `load_project()`/`load_global()`
(already uncached) at every cycle, never once and reused -- see
`reasona.pr_cycle.run_pr_cycle()`'s review/scan loops for the
canonical example.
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


# Every stage cap, convergence window, retry ceiling and default timeout
# that used to be a bare module constant (`cycle_gate.MAX_REVIEW_CYCLES`,
# `gh_pr.MAX_PR_REPAIR_ATTEMPTS`, `ci_gate.DEFAULT_FAST_TIMEOUT`,
# `acceptance.DEFAULT_TIMEOUT_S`, `gh_review_watch.GH_TIMEOUT`, ...),
# unreachable by an operator without editing the installed package. This
# dict is the one place all of their defaults now live; the modules that
# used to define them import their default FROM here instead, so there is
# exactly one place to look up or change a value. Keyed identically to
# `dev-limits:` in reasona.yaml.
#
# The `dev-` prefix names the reasona CLI, not its dev half: `make-plan`
# has resolved `dev_dispatch_timeout_s`/`review_dispatch_timeout_s` from
# here since those keys existed (`plan.orchestrate.dispatch_role()`), and
# the `plan_`-prefixed keys below are its own. A parallel `plan-limits:`
# would only split one operator-facing surface -- "every cap and timeout" --
# across two spellings, and force `make-plan` to read both.
DEFAULT_LIMITS: dict[str, int] = {
    "review_cycles": 8,
    "scan_cycles": 8,
    # Was 5, matched to `final_convergence_window`(3) + `escalations`(then
    # 2) so `diverging` had room to escalate before this cap bound. Raised
    # to 6 alongside `escalations`'s own 2 -> 3 widening (`cycle_gate.py`'s
    # own comment above `MAX_ESCALATIONS`) to keep that headroom -- 3 + 3
    # stays exactly at the cap the same way 3 + 2 did against 5, rather
    # than silently swallowing the escalation this stage's own §3.53
    # design promises with the stage's own budget cap.
    "final_cycles": 6,
    "sync_cycles": 3,
    "ship_cycles": 3,
    "total_fix_cycles": 16,
    "escalations": 3,
    "convergence_window": 5,
    "final_convergence_window": 3,
    # Was 3, tight enough to fail a large PR's long-but-genuinely-converging
    # tail of distinct residual findings (target-repo: 3
    # rounds, 3+ different findings, each fixed and PASSed within its own
    # round) purely on ROUND COUNT. `final_phase.run_final_phase()`'s own
    # key-recurrence check (a MUST_FIX key resurfacing across round
    # boundaries after an earlier round already marked it fixed) is now
    # what actually detects non-convergence; this cap is a pure backstop
    # against a pathological non-terminating loop. Raised to match
    # `total_fix_cycles` -- a round that changes anything spends at least
    # one fix cycle from that SAME shared pool, so this can never bind
    # before `total_fix_cycles` does anyway.
    "final_phase_rounds": 16,
    "inconclusive_attempts": 3,
    "gh_review_max_cycle": 3,
    "pr_repair_attempts": 3,
    # `make-plan`'s own convergence-loop cap -- `plan.orchestrate.run()`'s
    # `while st.cycle < st.max_cycles`, the plan half's equivalent of
    # `review_cycles`. Was reachable only through `--max-cycles`, which is
    # fixed for the life of the process; the flag still wins when it is
    # given explicitly, and this key is what an unflagged run resolves at
    # the top of every cycle.
    "plan_cycles": 8,
    # `make-plan`'s FORMAT_GATE fix cap per cycle (SKILL.md FORMAT_GATE) --
    # `plan.orchestrate._drive_format_gate()`'s `max_attempts`. Resolved at
    # each gate entry, so an edit takes effect from the next cycle's gate.
    "plan_format_fixes": 3,
    # `gh_review.run_gh_review()`'s STALL budget -- how long the CI/bot
    # watch loop may see NO progress before giving up, reset by any
    # progress, never a cumulative total. `ship-plan`'s only operator-facing
    # timeout, and `run-plan --ship`'s too; both expose it as
    # `--gh-review-max-wait`, which still wins when given explicitly.
    # Re-read on every poll, so raising it rescues a watch already running
    # against a slow CI queue instead of only the next one.
    "gh_review_max_wait_s": 1200,
    "ci_fast_timeout_s": 300,
    "ci_full_timeout_s": 1200,
    "acceptance_timeout_s": 600,
    "gh_timeout_s": 30,
    # How long ONE agent role dispatch may run before its own process is
    # killed -- `agent.dispatch.role_dispatch_timeout()`'s two module
    # constants, ported to a `dev-limits:` key so a project whose PRs are
    # large enough to need more than the stock 60/30 minutes can raise it
    # without editing installed source (target-repo plan 52 PR 1:
    # an atomic type-migration PR -- 46 files, 3291 net lines, five crates
    # -- ran the dev role out its full 3600s with the compile clean and
    # every test green, purely for lack of time, not a stuck loop).
    # `dev_dispatch_timeout_s` covers the `dev`-shaped roles
    # (`role_preamble.DEV_ROLES`); every other role (review/recheck/bugbot/
    # compliance/final_audit) uses `review_dispatch_timeout_s`. Deliberately
    # NOT extended to `WARMUP_TIMEOUT_SECONDS`/`POLL_INTERVAL_SECONDS`/
    # `POST_PUSH_SETTLE_SECONDS` -- those bound a trivial session-mint
    # dispatch or GitHub's own infrastructure latency, neither of which
    # scales with a project's PR size the way real dev/review work does.
    "dev_dispatch_timeout_s": 3600,
    "review_dispatch_timeout_s": 1800,
}


def dev_limit(name: str, cfg: dict) -> int | None:
    """Extract `dev-limits.<name>` from a loaded config dict, or None if
    absent/invalid -- same shape as `ci_command()`. `bool` is excluded
    explicitly because `isinstance(True, int)` is `True` in Python; a
    `enabled: true` typo under `dev-limits:` must not silently resolve to
    `1`."""
    limits = cfg.get("dev-limits")
    if not isinstance(limits, dict):
        return None
    val = limits.get(name)
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        return None
    return val


def resolve_dev_limit(name: str, project_cfg: dict, global_cfg: dict) -> int:
    """Project yaml > global yaml > `DEFAULT_LIMITS[name]`. Deliberately no
    CLI-flag or env-var layer, unlike `model_config.resolve()` -- these
    values never had one, and the entire point of this function is that a
    caller re-loads `project_cfg`/`global_cfg` fresh (`load_project()`/
    `load_global()` are already uncached) at every judgment, so editing
    `reasona.yaml` changes the very next decision, not just the next
    process launch. A CLI flag or env var is fixed for the life of the
    process and cannot participate in that -- adding one here would only
    add a layer that live-editing can never reach.
    """
    return dev_limit(name, project_cfg) or dev_limit(name, global_cfg) or DEFAULT_LIMITS[name]


def resolve_dev_limits(project_cfg: dict, global_cfg: dict) -> dict[str, int]:
    """Every known `dev-limits` key, resolved at once -- the shape
    `cycle_gate.evaluate()` and friends take as their `limits=` argument.
    Callers are expected to call this (and the two config loads that feed
    it) fresh at every decision point, not once and reused -- see
    `resolve_dev_limit()`."""
    return {name: resolve_dev_limit(name, project_cfg, global_cfg) for name in DEFAULT_LIMITS}
