"""reasona's own two-layer config cascade:

    ~/.reasona/reasona.yml           -- global (user-wide defaults)
    <workdir>/.reasona/reasona.yml   -- project/local (overrides global)

The filename is `reasona.yml`, not a generic `config.yaml` -- `.reasona/`
is the shared namespace this whole product family lives under, and this
one FILE is shared too: `reasona refine-plan` (the former `reasona-plan`,
merged into this package -- `reasona/plan/`) reads/writes the same
`reasona.yml`, under its own top-level key (`plan-models:`) next to this
module's `dev-models:`. Namespacing by KEY, not by a separate file per
product, is deliberate -- see `model_for()`.

File format -- each value is either a bare model name or the
`tool:model:effort` composite (`reasona.model_config` parses either shape
identically to a flag or env var):

    dev-models:
      dev: claude:sonnet:high
      review: claude:opus:high
      recheck: claude:sonnet:high
      bugbot: claude:opus:high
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

Three more top-level keys -- `run_plan:`, `refine_plan:`, `ship_plan:` --
hold every stage cap, convergence window, retry ceiling and timeout the
three pipeline commands run under. One section per COMMAND, not per half:
the three are different pipelines that share code, and a key name they
share does not mean the same thing in each. See `LimitScope` and
`RUN_PLAN_DEFAULTS`/`REFINE_PLAN_DEFAULTS`/`SHIP_PLAN_DEFAULTS` for the full
key list and each one's default:

    run_plan:
      review_cycles: 8
      ci_fast_timeout_s: 300
    refine_plan:
      cycles: 8
    ship_plan:
      gh_review_max_wait_s: 1200

Any subset of keys may be present; an absent key falls through the same
five layers every model slot uses -- flag > env var > project -> global ->
default (`resolve_limit()`). The env layer is named after the command too,
so the two spellings correspond exactly: `refine_plan: cycles` is
`REASONA_REFINE_PLAN_CYCLES`.

The two file layers are what make a cap live-tunable during an in-progress
run rather than only on the next launch: every judgment point resolves
FRESH via `load_project()`/`load_global()` (already uncached) at every
cycle, never once and reused -- see `reasona.pr_cycle.run_pr_cycle()`'s
review/scan loops for the canonical example. A flag or env var is fixed the
moment the process starts and so cannot track a file edit; that is what
those two layers are for, pinning ONE run against a file the others follow.

These three replaced a single `dev-limits:` section (and the `plan-limits:`
that briefly followed it), and `refine_plan:` was `make_plan:` until the
command was renamed. A config still carrying any of those is reported, not
ignored -- `check_retired_sections()`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import yaml

from reasona import model_spec

GLOBAL_CONFIG_PATH = Path.home() / ".reasona" / "reasona.yml"


def _load_yaml(path: Path) -> dict:
    return _parse(path) or {}


def _parse(path: Path) -> dict | None:
    """`path`'s settings: `{}` when there is no file, `None` when it does
    not parse to a mapping."""
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    # Checked HERE, at the one place every layer of every setting comes
    # through, rather than at each limit read: a retired section is a whole
    # file's worth of tuning silently reverting to defaults, and the run
    # that does it reports success. Loud once, at the first read, is the
    # only outcome that reaches the operator.
    check_retired_sections(data, str(path))
    check_retired_keys(data, str(path))
    return data


def load_global() -> dict:
    return _load_yaml(GLOBAL_CONFIG_PATH)


def load_project(workdir: str | Path) -> dict:
    """`<workdir>/.reasona/reasona.yml` -- the target repository's, never
    reasona's own install location.
    """
    return _load_yaml(Path(workdir) / ".reasona" / "reasona.yml")


def load_layers(workdir: str | Path) -> tuple[dict, dict] | None:
    """The project and global layers, or `None` when either file does not
    parse. For a value re-read during a run: a file caught half-written
    keeps the value in force rather than reading as empty."""
    project = _parse(Path(workdir) / ".reasona" / "reasona.yml")
    global_ = _parse(GLOBAL_CONFIG_PATH)
    if project is None or global_ is None:
        return None
    return project, global_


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
    role that accepts more than one reviewer (`model_config.LIST_ROLES` --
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


#: Every `ci:` entry.
CI_KINDS = ("fast", "full", "doc", "format")


def ci_command(kind: str, cfg: dict) -> str | None:
    """Extract `ci.<kind>` (`kind` is `"fast"`, `"full"`, `"doc"` or
    `"format"`) from a loaded config dict -- B-5's local CI gate
    (`reasona.ci_gate`):

        ci:
          fast: "cargo check --workspace --all-targets"   # after every dev fix
          full: "make ci"                                  # once, before the PR opens
          doc: "make lint-md"                               # markdown-only units only
          format: "cargo fmt --all"                         # before `fast`, folded into the fix commit

    `format` is not a gate -- it is the one class of failure a command
    rather than judgment can clear, run before `fast` so it never costs a
    fix round. Measured: `fmt-check` caused 6 of 17 reverts across one
    plan, the largest single cause of discarded work (issue #36), and two
    of two cycle-0 fix rounds on another (ARCHITECTURE §3.112). It runs at
    every gate that follows a dev dispatch -- a review/scan fix, cycle-0's
    own skeleton, and a sync's conflict resolution.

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


#: `ci:` commands pinned by this process's command line, by kind. Written
#: once by `cli.py`; read by `resolve_ci_command()` as its top layer. Same
#: reasoning as `_FLAG_PINS` below -- a command line is a property of the
#: process, and threading a dict through `pr_cycle`/`final_phase`/`gh_pr`
#: would push a CLI concept into modules that have no business knowing one
#: exists.
_CI_PINS: dict[str, str] = {}


def pin_ci_commands(commands: dict[str, str | None]) -> None:
    """Record this process's `--ci-fast`/`--ci-full`/`--ci-doc` overrides."""
    _CI_PINS.clear()
    for kind, value in commands.items():
        if kind not in CI_KINDS:
            raise ConfigError(f"unknown ci kind {kind!r} -- expected one of {', '.join(CI_KINDS)}")
        if isinstance(value, str) and value.strip():
            _CI_PINS[kind] = value.strip()


#: `dev-profile-map` pinned by this process's `--profile-map` flags. Kept
#: here rather than in `prompt_profile` so every pin this process holds is
#: cleared from one place -- see `clear_flag_pins()`.
_PROFILE_MAP_PIN: dict[str, str] = {}


def pin_profile_map(mapping: dict[str, str] | None) -> None:
    _PROFILE_MAP_PIN.clear()
    if mapping:
        _PROFILE_MAP_PIN.update(mapping)


def profile_map_pin() -> dict[str, str]:
    return dict(_PROFILE_MAP_PIN)


#: `ci.checks` -- which local CI gates run. The PR's own GitHub CI and the
#: merge-readiness wait run under every value.
#:   all -- every local gate (the default)
#:   pr  -- only the gates from the PR on: the full check before it opens,
#:          a final-round sync, the final audit's and the ship gate's fixes
#:   gh  -- no local gate; the PR's GitHub CI is the only check
CI_CHECKS = ("all", "pr", "gh")
CI_CHECKS_DEFAULT = "all"

#: `--ci-checks`, pinned once by `cli.py` -- same reasoning as `_CI_PINS`.
_CI_CHECKS_PIN: list[str] = []


def _ci_checks_value(raw, source: str) -> str | None:
    if raw is None:
        return None
    if raw not in CI_CHECKS:
        raise ConfigError(f"{source}: ci.checks {raw!r} -- expected one of {', '.join(CI_CHECKS)}")
    return raw


def pin_ci_checks(value: str | None) -> None:
    _CI_CHECKS_PIN.clear()
    if value is not None:
        _CI_CHECKS_PIN.append(_ci_checks_value(value, "--ci-checks"))


def resolve_ci_checks(project_cfg: dict, global_cfg: dict, *, env: dict | None = None) -> str:
    """flag > `REASONA_DEV_CI_CHECKS` > project yaml > global yaml > `"all"`."""
    if _CI_CHECKS_PIN:
        return _CI_CHECKS_PIN[0]
    env = env if env is not None else dict(os.environ)
    for raw, source in (
        (env.get("REASONA_DEV_CI_CHECKS") or None, "REASONA_DEV_CI_CHECKS"),
        ((project_cfg.get("ci") or {}).get("checks") if isinstance(project_cfg.get("ci"), dict) else None,
         "project .reasona/reasona.yml"),
        ((global_cfg.get("ci") or {}).get("checks") if isinstance(global_cfg.get("ci"), dict) else None,
         "global reasona.yml"),
    ):
        value = _ci_checks_value(raw, source)
        if value is not None:
            return value
    return CI_CHECKS_DEFAULT


def ci_command_from_env(kind: str, env: dict) -> str | None:
    """`REASONA_DEV_CI_FAST`/`_FULL`/`_DOC` -- named for the tool rather
    than for one command, because a CI command is a property of the
    REPOSITORY (how to build and test it), not of which pipeline is
    running. That is also why `ci:` stays a top-level section while the
    caps are split per command."""
    raw = env.get(f"REASONA_DEV_CI_{kind.upper()}")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def resolve_ci_command(
    kind: str, project_cfg: dict, global_cfg: dict, *,
    flag: str | None = None, env: dict | None = None,
) -> str | None:
    """flag > env var > project yaml > global yaml > unset.

    Unset is a real answer here, not a missing default: the gate this feeds
    simply does not run. That is the pre-existing behaviour for a repo with
    no `ci:` key, and the reason this returns `None` rather than raising."""
    if flag is None:
        flag = _CI_PINS.get(kind)
    if isinstance(flag, str) and flag.strip():
        return flag.strip()
    env = env if env is not None else dict(os.environ)
    return (
        ci_command_from_env(kind, env)
        or ci_command(kind, project_cfg)
        or ci_command(kind, global_cfg)
    )


def resolve_pre_pr_ci(project_cfg: dict, global_cfg: dict) -> tuple[str | None, str]:
    """The command the check before the PR opens runs, and the kind it was
    configured as: `ci.full`, or `ci.fast` in its place when there is no
    `ci.full`. `(None, "full")` with neither.

    That check is the one look at the whole branch on this machine, and the
    last before the merge for whatever the final stage adds to it. A project
    with only `ci.fast` had none: a final-stage fix kept over an unfinished
    run blocks its unit (`ci_gate.OnUnfinished`), and the re-run went to the
    audit with that commit still unchecked."""
    for kind in ("full", "fast"):
        if command := resolve_ci_command(kind, project_cfg, global_cfg):
            return command, kind
    return None, "full"


def lifecycle_command(name: str, project_cfg: dict, global_cfg: dict) -> str | None:
    """`run_plan.<name>` -- one of `reasona.lifecycle.Hook`'s commands --
    from the project file, else the global one, else `None`. An empty
    project value turns a global one off. Read from the files only: a command is the repository's, like
    `ci:`'s, not one run's."""
    for cfg in (project_cfg, global_cfg):
        section = cfg.get(RUN_PLAN.section)
        if not isinstance(section, dict) or name not in section:
            continue
        value = section[name]
        if value is None:
            return None
        if not isinstance(value, str):
            raise ConfigError(f"{RUN_PLAN.section}.{name} must be a shell command, got {type(value).__name__}")
        return value.strip() or None
    return None


def shared_source_exempt(project_cfg: dict, global_cfg: dict) -> tuple[str, ...]:
    """`run_plan.shared_source_exempt`: the `files:` paths and globs units
    may share without counting toward `shared_source_job` or the plan's
    shared-file advisories. The project list replaces the global one; an
    empty one turns it off.

        run_plan:
          shared_source_exempt: ["*/tests/it/main.rs"]

    Read from the files only, like `ci:`: which file every unit appends
    to is the repository's shape, not one run's."""
    for cfg, source in ((project_cfg, "project .reasona/reasona.yml"), (global_cfg, "global reasona.yml")):
        section = cfg.get(RUN_PLAN.section)
        if not isinstance(section, dict) or "shared_source_exempt" not in section:
            continue
        entries = section["shared_source_exempt"]
        if not isinstance(entries, list) or not all(isinstance(e, str) and e.strip() for e in entries):
            raise ConfigError(f"{source}: run_plan.shared_source_exempt must be a list of paths or globs")
        return tuple(e.strip() for e in entries)
    return ()


#: A name `env:` may set: what a shell accepts in `export NAME=...`.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _env_section(cfg: dict, source: str) -> dict[str, str | None]:
    """`env:` out of one layer: name -> text, or `None` to unset."""
    section = cfg.get("env")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"{source}: env must map a variable name to a value")

    found: dict[str, str | None] = {}
    for name, value in section.items():
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ConfigError(f"{source}: env name {name!r} is not a variable name")
        # `bool` first: `isinstance(True, int)`, and `true` read as "True"
        # is a value nobody wrote.
        if isinstance(value, bool) or not isinstance(value, (str, int, float, type(None))):
            raise ConfigError(f"{source}: env {name} must be text, a number or null")
        found[name] = None if value is None else str(value)
    return found


def resolve_env(project_cfg: dict, global_cfg: dict) -> dict[str, str | None]:
    """The variables `env:` sets in reasona's own environment, by name.
    A project name replaces the same global name; `None` unsets it.

        env:
          UV_CACHE_DIR: /cache/uv
          ANTHROPIC_API_KEY: null

    Values are taken as written: `${HOME}` stays `${HOME}`."""
    return {
        **_env_section(global_cfg, "global reasona.yml"),
        **_env_section(project_cfg, "project .reasona/reasona.yml"),
    }


def _overlaps(path: Path, checkout: Path) -> bool:
    """Whether one of the two holds the other, or they are the same."""
    return path == checkout or checkout in path.parents or path in checkout.parents


def _read_only_section(cfg: dict, source: str, workdir: Path) -> tuple[str, ...]:
    """`read_only_paths:` out of one layer, each entry checked."""
    section = cfg["read_only_paths"]
    if not isinstance(section, list):
        raise ConfigError(f"{source}: read_only_paths must be a list of absolute paths")

    # The checkout both as written and as resolved: either spelling of it
    # reaches the same files.
    checkouts = {Path(workdir).absolute(), Path(workdir).resolve()}
    for entry in section:
        if not isinstance(entry, str) or not Path(entry).is_absolute():
            raise ConfigError(f"{source}: read_only_paths entry {entry!r} is not an absolute path")

        # Written and resolved: `<checkout>/.data` may link outside, and an
        # outside link may lead back in. Either one is the checkout's files.
        spellings = {Path(entry), Path(entry).resolve()}
        if any(_overlaps(p, c) for p in spellings for c in checkouts):
            raise ConfigError(f"{source}: read_only_paths entry {entry} overlaps the main checkout {workdir}")
    return tuple(section)


def resolve_read_only_paths(project_cfg: dict, global_cfg: dict, workdir: Path) -> tuple[str, ...]:
    """The paths outside its worktree every role may read, never write.
    The project list replaces the global one; an empty one turns it off.

        read_only_paths: [/Volumes/store/data]

    The main checkout stays off limits: an entry that is it, holds it or
    lies under it is an error."""
    for cfg, source in ((project_cfg, "project .reasona/reasona.yml"), (global_cfg, "global reasona.yml")):
        if "read_only_paths" in cfg:
            return _read_only_section(cfg, source, workdir)
    return ()


class IssueLink(Enum):
    """`pr.issue` -- whether a PR this pipeline opens gets a GitHub issue of
    its own. One value per run step that asks, so a caller branches on the
    mode rather than on a flag.

        pr:
          issue: true
    """

    #: The default. The PR is opened from the branch it was built on and its
    #: body closes nothing.
    NONE = "none"
    #: An issue per PR, the branch renamed `issue/<N>-<slug>` before the
    #: first push, and `Closes #N` as the body's last line -- for a
    #: repository whose CI requires an issue-linked branch.
    CREATE = "create"


def _pr_value(project_cfg: dict, global_cfg: dict, key: str) -> tuple[object, str] | None:
    """`pr.<key>` and the file it came from: the project file's, else the
    global one's, else `None`. Every `pr:` key is the repository's rule,
    not one run's, so all of them are read from the files only, like
    `ci:`."""
    for cfg, source in ((project_cfg, "project .reasona/reasona.yml"), (global_cfg, "global reasona.yml")):
        section = cfg.get("pr")
        if section is None:
            continue
        if not isinstance(section, dict):
            raise ConfigError(f"{source}: pr must be a mapping, e.g. `pr: {{issue: true}}`")
        if key in section:
            return section[key], source
    return None


def resolve_pr_issue(project_cfg: dict, global_cfg: dict) -> IssueLink:
    """`pr.issue` from the project file, else the global one, else off.

    A value that is not `true` or `false` is an error rather than off -- a
    quoted `"true"` silently read as off is a setting the operator believes
    is in force and is not."""
    found = _pr_value(project_cfg, global_cfg, "issue")
    if found is None:
        return IssueLink.NONE

    value, source = found
    if not isinstance(value, bool):
        raise ConfigError(f"{source}: pr.issue must be true or false, got {value!r}")
    return IssueLink.CREATE if value else IssueLink.NONE


#: The language PR and issue prose is written in without `pr.language`.
PR_LANGUAGE_DEFAULT = "en"


def resolve_pr_language(project_cfg: dict, global_cfg: dict) -> str:
    """`pr.language`: the language the model writes a PR's title subject,
    its body, its issue's body and the squash commit body in. Free text
    (`ko`, `Korean`, `ja`), handed to the model as written; English when
    unset. An empty or non-text value is an error."""
    found = _pr_value(project_cfg, global_cfg, "language")
    if found is None:
        return PR_LANGUAGE_DEFAULT

    value, source = found
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{source}: pr.language must be a language name such as `en` or `ko`, got {value!r}")
    return value.strip()


class TitleStyle(Enum):
    """`pr.title`: how a PR title -- and so the squash commit subject --
    is shaped.

        pr:
          title: plain
    """

    #: The default. `<type>: <subject>`, the type from the plan unit's
    #: `type:` (`feat: add rayon workspace dependency`).
    CONVENTIONAL = "conventional"
    #: The subject alone, its first letter upper-cased, no type prefix
    #: (`Add rayon workspace dependency`) -- for a repository whose commit
    #: subjects follow the classic seven rules instead.
    PLAIN = "plain"


def resolve_pr_title(project_cfg: dict, global_cfg: dict) -> TitleStyle:
    """`pr.title` from the project file, else the global one, else
    `conventional`. Any other value is an error naming its file."""
    found = _pr_value(project_cfg, global_cfg, "title")
    if found is None:
        return TitleStyle.CONVENTIONAL

    value, source = found
    styles = {s.value: s for s in TitleStyle}
    if not isinstance(value, str) or value not in styles:
        raise ConfigError(f"{source}: pr.title must be one of {', '.join(styles)}, got {value!r}")
    return styles[value]


@dataclass(frozen=True)
class PrTemplateSetting:
    """`pr.template` as written, and the file that set it -- the file a
    missing template is reported against."""

    path: str
    source: str


def resolve_pr_template(project_cfg: dict, global_cfg: dict) -> PrTemplateSetting | None:
    """`pr.template`: a repository-relative path to the PR template to use
    instead of the one GitHub's standard locations hold, or `None` when
    unset. Whether the file exists is checked where the repository is known
    (`pr_template.load_pr()`)."""
    found = _pr_value(project_cfg, global_cfg, "template")
    if found is None:
        return None

    value, source = found
    if not isinstance(value, str) or not value.strip() or Path(value).is_absolute():
        raise ConfigError(f"{source}: pr.template must be a path relative to the repository, got {value!r}")
    return PrTemplateSetting(value.strip(), source)


# --- caps and timeouts, per command -------------------------------------------
#
# Every stage cap, convergence window, retry ceiling and timeout the three
# pipeline commands run under. Each was a bare module constant once
# (`cycle_gate.MAX_REVIEW_CYCLES`, `gh_pr.MAX_PR_REPAIR_ATTEMPTS`,
# `ci_gate.DEFAULT_FAST_TIMEOUT`, ...), unreachable without editing the
# installed package; the modules that defined them import their default
# FROM here now, so each value has exactly one home.
#
# The namespace is the COMMAND, not the half. `run-plan`, `refine-plan` and
# `ship-plan` are three different pipelines that happen to share code, and a
# name they share does not mean the same thing in each: `run-plan`'s
# `dev_dispatch_timeout_s` bounds a code dev on a 46-file type migration,
# `refine-plan`'s bounds a dev editing one markdown document, and
# `inconclusive_attempts` is a 4-dispatched-cycle budget in `cycle_gate` but
# a 3-attempt retry loop in `plan.orchestrate`. One number for two of those
# is a number that fits neither.
#
# So each command gets its own `reasona.yml` section, its own env-var
# prefix and its own default set, and the three line up exactly:
#
#     run_plan:  { review_cycles: 8 }   REASONA_RUN_PLAN_REVIEW_CYCLES=8
#     refine_plan: { cycles: 8 }          REASONA_REFINE_PLAN_CYCLES=8
#     ship_plan: { gh_review_max_wait_s: 1200 }
#                                       REASONA_SHIP_PLAN_GH_REVIEW_MAX_WAIT_S=1200

#: **How a key is named.** A prefix names the STAGE a knob belongs to, never
#: the kind of work it does. `ci_` is this repository's own CI commands;
#: `gh_` is the gh-review stage and the watch inside it (`gh_review.py`,
#: `gh_review_watch.py`). A knob that talks to GitHub from OUTSIDE that stage
#: takes no prefix, which is why `pr_repair_attempts` (PR creation, `gh_pr.py`)
#: and `merge_readiness_wait_s` (the pre-merge check, `final_phase.py` and
#: `ship_plan.py`) are both remote and both unprefixed.
#:
#: Written here because `reasona.yml.example` used to state the rule as
#: "`gh_` is GitHub", which reads every unprefixed remote key as an oversight
#: and invites a rename that would break every existing `reasona.yml`.
#:
#: `run-plan`: plan compile -> per-unit dev/review/recheck cycles -> final
#: phase -> gh-pr -> gh-review -> squash-merge.
RUN_PLAN_DEFAULTS: dict[str, int] = {
    # Was 8. Two of 68 target-repo
    # units reached it (docs/ARCHITECTURE.md §3.118), and `escalations` 5 with
    # `convergence_window` 5 now needs exactly 10 at the outside.
    "review_cycles": 10,
    "scan_cycles": 8,
    # Was 5, matched to `final_convergence_window`(3) + `escalations`(then
    # 2) so `diverging` had room to escalate before this cap bound. Raised
    # to 6 alongside `escalations`'s own 2 -> 3 widening (`cycle_gate.py`'s
    # own comment above `MAX_ESCALATIONS`) to keep that headroom -- 3 + 3
    # stays exactly at the cap the same way 3 + 2 did against 5, rather
    # than silently swallowing the escalation this stage's own §3.53
    # design promises with the stage's own budget cap. Raised to 10 with
    # `escalations` 3 -> 5: 3 + 5 leaves two cycles of headroom, and 6 had
    # already been reached by two of 68 target-repo units, which
    # ran with 10 set by hand (docs/ARCHITECTURE.md §3.118).
    "final_cycles": 10,
    # Both were 3, and both pay for TWO things out of one number: a
    # conflict resolution and the CI-fix loop over it (`sync`), a ship-gate
    # acceptance fix and the pre-PR full-CI fix loop (`ship`). The CI half
    # is where 3 was short, for the same reason `cycle0_cycles` was (see
    # below): a fail-fast chain reveals one failing layer per round, so one
    # conflict resolution left two rounds for a chain measured at four
    # layers. The pre-PR gate's chain is the deepest of the three -- it
    # runs `ci: full:`, the whole suite. Raised together with `cycle0_
    # cycles` so the widening leaves room for the CI half rather than
    # making the two consumers compete for it.
    "sync_cycles": 6,
    "ship_cycles": 6,
    # cycle-0's own CI gate, which runs before review exists to catch
    # anything. Was `orchestrate.CYCLE0_CI_FIX_ROUNDS`, a module constant no
    # `reasona.yml` could reach and no `FixBudget` counted -- so a unit
    # blocked here left every other cap on this list at 0% used, and an
    # operator who had deliberately widened all of them could not widen the
    # one that actually bound (project-e plan 55 §PR 7, issue #21).
    #
    # Was 2, that constant's own value, on the reasoning that a skeleton
    # which cannot be brought green in a couple of rounds is an environment
    # or plan problem. Measurably short, and its own comment already said
    # so: a fail-fast CI chain reveals ONE failing layer per round, so the
    # rounds a unit needs is the number of LAYERS, which no allowance can
    # know in advance. project-e plan 56 PR-10 spent both rounds on rustfmt and
    # was blocked holding a clippy failure and a test fixture error dev had
    # never been shown -- each a one-line fix. Raised to the deepest chain
    # measured there (fmt -> clippy -> check-test-groups -> test), with the
    # formatter now absorbing the first (`ci.format`) and the
    # remainder leaving headroom for a fix that reveals a second problem
    # inside one layer.
    #
    # NOT raised to `total_fix_cycles` the way `final_phase_rounds` was.
    # That one runs when the shared pool is nearly spent, so it can never
    # bind first; cycle-0 runs when the pool is untouched, and a cap equal
    # to it would let one unbuildable skeleton consume every fix round
    # review and scan were going to need. `ci_gate.is_repeat_failure()` is
    # what actually ends an unproductive loop here -- this is the backstop
    # for the case it cannot see (a failure whose output changes every
    # round).
    "cycle0_cycles": 6,
    # Dev repair rounds ONE fix may spend when its own CI gate fails
    # (`pr_cycle._run_dev_fix()`, docs/ARCHITECTURE.md §3.118): the fix stays
    # and dev gets the failing output on top of it. Paid from
    # `total_fix_cycles` alone, never from the review/scan/final cap -- a
    # round repairs a fix rather than answering a finding, and charged to
    # the stage it let CI trouble eat the allowance the next finding needed.
    # 4: once `ci.format` has absorbed the mechanical layers, a round faces
    # the rest of a fail-fast chain -- a lint the formatter cannot fix, then
    # a test -- plus headroom for a round that exposes a second problem
    # inside one layer.
    "ci_repair_rounds": 4,
    # Was 16. Raised with `ci_repair_rounds`, which spends from nothing
    # else: across 68 target-repo units the heaviest spent 14 with
    # seven CI discards, each of which now becomes repair rounds.
    "total_fix_cycles": 20,
    # Was 3 (`cycle_gate.py`'s comment above `MAX_ESCALATIONS` has the
    # history). 5 is what target-repo ran with by hand across plans
    # 53-56 (docs/ARCHITECTURE.md §3.118).
    "escalations": 5,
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
    "final_phase_rounds": 20,
    # Whole-PR `final_audit` passes every unit gets, each in its own round
    # and fresh session (`final_phase.run_final_phase()`). A pass's own
    # follow-up cycles only confirm its findings were fixed, so one pass was
    # one look at the PR. On project-e plans 60-66 a second fresh look raised
    # MUST_FIX on 45% of units whose first had passed (3 HIGH), and a third
    # on 42% -- the count is a cost choice, never "until clean", which is
    # what once kept the phase from converging.
    "final_audit_passes": 2,
    "inconclusive_attempts": 3,
    "gh_review_max_cycle": 3,
    "pr_repair_attempts": 3,
    # How many times ONE external check may be re-dispatched after crashing
    # on GitHub's own infrastructure before it stops being treated as a
    # passing storm (`gh_review.plan_ci_response()`). A cap, so raising it
    # reaches a watch already stalled on a flaky action rather than only
    # the next run. What happens once it is spent is `gh_unresolved`.
    "gh_rerun_attempts": 2,
    # Seconds before the SAME check may be re-dispatched again. A rerun
    # needs time to actually run; without this the whole rerun budget is
    # spent inside one minute, each attempt re-reading the same crash.
    "gh_rerun_interval_s": 300,
    # `gh_review.run_gh_review()`'s STALL budget -- how long the CI/bot
    # watch loop may see NO progress before giving up, reset by any
    # progress, never a cumulative total. Re-read on every poll, so raising
    # it rescues a watch already running against a slow CI queue instead of
    # only the next one.
    #
    # `reasona.merge_ci` spends this same number waiting for the base
    # branch's verdict on the run's LAST merge, and `final_phase.squash_
    # merge()` as the stall budget of a merge-queue wait. Deliberately not
    # a second key: each is "how long may we wait on THIS project's GitHub
    # CI to answer", and a project that raises one because its CI got
    # slower means the others too.
    "gh_review_max_wait_s": 1200,
    "ci_fast_timeout_s": 300,
    "ci_full_timeout_s": 1200,
    "acceptance_timeout_s": 600,
    "gh_timeout_s": 30,
    # `final_phase.await_merge_readiness()`'s own budget: how long
    # `run_final_stage()` waits for `gh pr view --json mergeStateStatus` to
    # read anything other than `BLOCKED` before attempting the merge
    # anyway. Its own limit rather than a reuse of `gh_review_max_wait_s`
    # -- that one is a stall budget that BLOCKS when it expires, this one
    # expires into a merge attempt, and the two answer different
    # questions. Sized to what the wait is for: outlasting GitHub creating
    # a required check's RECORD for a just-pushed head, not the check
    # running (the post-push watch already covers that) -- see
    # docs/plans/05-scheduler-and-merge-readiness.md's `[key:
    # readiness-budget]` for the full reasoning behind 120.
    "merge_readiness_wait_s": 120,
    # How long ONE agent role dispatch may run before its own process is
    # killed, so a project whose PRs are large enough to need more than the
    # stock 60/30 minutes does not have to edit installed source
    # (target-repo plan 52 PR 1: an atomic type-migration PR -- 46
    # files, 3291 net lines, five crates -- ran the dev role out its full
    # 3600s with the compile clean and every test green, purely for lack of
    # time, not a stuck loop). `dev_dispatch_timeout_s` covers the
    # `dev`-shaped roles (`role_preamble.DEV_ROLES`); every other role
    # (review/recheck/bugbot/compliance/final_audit) uses
    # `review_dispatch_timeout_s`. Deliberately NOT extended to
    # `WARMUP_TIMEOUT_SECONDS`/`POLL_INTERVAL_SECONDS`/
    # `POST_PUSH_SETTLE_SECONDS` -- those bound a trivial session-mint
    # dispatch or GitHub's own infrastructure latency, neither of which
    # scales with a project's PR size the way real dev/review work does.
    "dev_dispatch_timeout_s": 3600,
    "review_dispatch_timeout_s": 1800,
    # `agent.dispatch.run_role()` waits out an exhausted agent account
    # (out of credits, a usage or rate limit): this long between re-runs,
    # this many times. 15 x 20 min spans a subscription's five-hour reset.
    "exhausted_retry_wait_s": 1200,
    "exhausted_retries": 15,
    # The operator's lifecycle commands (`reasona.lifecycle`), each killed
    # with its process group past this long. A guess, not a measurement:
    # long enough for a build cache to be copied or refreshed.
    "setup_timeout_s": 600,
    "teardown_timeout_s": 600,
    "worktree_setup_timeout_s": 600,
    "worktree_teardown_timeout_s": 600,
    "plan_complete_timeout_s": 600,
}

#: `refine-plan`: the dev <-> reviewer(s) <-> final-audit convergence loop
#: over one plan DOCUMENT. No `plan_` prefix on any key -- the section name
#: already says which command these belong to.
REFINE_PLAN_DEFAULTS: dict[str, int] = {
    # The convergence loop itself (`plan.orchestrate.run()`), re-resolved at
    # the top of every cycle. `run-plan`'s nearest equivalent is
    # `review_cycles`, and the two are deliberately separate numbers: one
    # bounds review rounds on a code unit, the other on a document.
    "cycles": 8,
    # FORMAT_GATE fixes per cycle --
    # `plan.orchestrate._drive_format_gate()`'s `max_attempts`.
    "format_fixes": 3,
    # Up to 3 attempts total for ONE dispatch, and the
    # same budget a tripped step-level worktree guard retries within.
    # `run-plan` spells its own version of this rule differently (an
    # Inconclusive budget checked before it increments, so up to 4
    # dispatched cycles) -- different shapes, therefore different keys.
    "inconclusive_attempts": 3,
    "dev_dispatch_timeout_s": 3600,
    "review_dispatch_timeout_s": 1800,
    "exhausted_retry_wait_s": 1200,
    "exhausted_retries": 15,
}

#: `ship-plan`: a converged plan document -> issue -> PR -> gh-review ->
#: squash-merge. Executed by `run-plan`'s own shipping modules
#: (`gh_review`, `final_phase`, `gh_pr`), which is exactly why it needs its
#: own numbers: a document PR's CI is not a code PR's CI.
SHIP_PLAN_DEFAULTS: dict[str, int] = {
    "total_fix_cycles": 16,
    "gh_review_max_cycle": 3,
    "gh_review_max_wait_s": 1200,
    "final_phase_rounds": 16,
    "pr_repair_attempts": 3,
    "gh_rerun_attempts": 2,
    "gh_rerun_interval_s": 300,
    "gh_timeout_s": 30,
    # `ship_plan._merge_when_ready()`'s own readiness wait,
    # resolved against `repo_root` rather than the ship worktree -- see
    # `RUN_PLAN_DEFAULTS`'s own `merge_readiness_wait_s` comment for the
    # reasoning shared by both scopes.
    "merge_readiness_wait_s": 120,
    # The fix-role dispatch `gh-review`'s watch loop makes -- dispatched as
    # the `doc` kind, edit-shaped, so it takes the dev-side budget.
    "dev_dispatch_timeout_s": 3600,
    "review_dispatch_timeout_s": 1800,
    "exhausted_retry_wait_s": 1200,
    "exhausted_retries": 15,
}


#: Run OPTIONS -- the per-command values that are not caps: where to run,
#: what to run against, how much to run at once. Same `reasona.yml`
#: sections and env prefixes as the caps above, so an operator sets
#: everything about one command in one place.
#:
#: Unlike a cap, an option is resolved a single time, at startup, rather
#: than at every judgment: `base` naming a different branch halfway
#: through a run would not be a tuning change, it would be a different
#: run. The five layers are the same either way. `LIVE_OPTIONS` below
#: names the exceptions -- `gh_unresolved` and `job`, whose right value is
#: not knowable until the run is under way (docs/ARCHITECTURE.md §3.100).
#:
#: A flag that selects what THIS invocation does rather than what value it
#: uses is deliberately absent -- `--restart`, `--skip-dev`, `--until-pr`.
#: Those are instructions, not settings, and a standing `restart: true` in a
#: config file is a footgun with no use case. `no_ship` and `no_merge` are
#: settings by the same test: how far a repository's runs go is a standing
#: property of the repository (a maintainer who merges by hand always merges
#: by hand), not a choice about this invocation.
RUN_PLAN_OPTIONS: dict[str, object] = {
    "gh_unresolved": "stop",
    "job": 12,
    "shared_source_job": 3,
    "no_ship": False,
    "no_merge": False,
    "base": "origin/main",
    "head": "HEAD",
    "rundir": "",  # empty = derive from workdir, the flag's own default
    "dashboard_host": "0.0.0.0",
    "dashboard_port": 8765,
    "quiet": False,
}

REFINE_PLAN_OPTIONS: dict[str, object] = {
    "dashboard_host": "0.0.0.0",
    "dashboard_port": 8765,
    "quiet": False,
}

SHIP_PLAN_OPTIONS: dict[str, object] = {
    "base": "origin/main",
    "gh_unresolved": "stop",
    # No `no_ship`: shipping the document IS this command.
    "no_merge": False,
}


class ConfigError(ValueError):
    """A setting an operator gave a value this code cannot use. Raised
    rather than ignored, for the same reason `model_spec.ModelSpecError`
    is: a value silently read as "not configured" is a setting the operator
    believes is in force and is not."""


class LimitError(ConfigError):
    """A cap specifically. Kept as its own type because callers that catch
    limit problems predate the wider `ConfigError`."""


#: The options a caller re-resolves DURING a run rather than reading once.
#: Every other option is startup-only, and the comment on `RUN_PLAN_OPTIONS`
#: says why that is right for almost all of them.
#:
#: `gh_unresolved` answers the judgment `GH_UNRESOLVED_ACTIONS`
#: defines, which is exactly what an operator wants to change on a run
#: that is ALREADY stuck. `job` is the same shape, on `run_plan(job=
#: None)`'s live-resolver branch only (docs/ARCHITECTURE.md §3.108) -- a
#: caller-given int is a cap the scheduler never re-reads.
#:
#: Named here rather than described in prose because the prose was wrong for
#: a day. `job` became live in `ad7fa0e` and five separate passages -- this
#: module, `cli._resolved_options()`, the README and two architecture
#: sections -- went on declaring `gh_unresolved` the only exception. A set a
#: test asserts against cannot drift from the code the way a sentence can.
LIVE_OPTIONS: frozenset[str] = frozenset({"gh_unresolved", "job"})


@dataclass(frozen=True)
class LimitScope:
    """One command's caps: which `reasona.yml` section holds them, which
    env-var prefix overrides them, and what each defaults to. The three
    constants below are the only instances -- a `LimitScope` is an identity,
    not a configuration."""

    command: str  # the subcommand's own name, for error messages
    section: str  # the `reasona.yml` top-level key
    env_prefix: str
    defaults: dict[str, int]  # caps: re-read at every judgment
    options: dict[str, object]  # run options: resolved a single time at startup, except `LIVE_OPTIONS`

    def env_var(self, name: str) -> str:
        return f"{self.env_prefix}{name.upper()}"


RUN_PLAN = LimitScope("run-plan", "run_plan", "REASONA_RUN_PLAN_", RUN_PLAN_DEFAULTS, RUN_PLAN_OPTIONS)
REFINE_PLAN = LimitScope("refine-plan", "refine_plan", "REASONA_REFINE_PLAN_", REFINE_PLAN_DEFAULTS, REFINE_PLAN_OPTIONS)
SHIP_PLAN = LimitScope("ship-plan", "ship_plan", "REASONA_SHIP_PLAN_", SHIP_PLAN_DEFAULTS, SHIP_PLAN_OPTIONS)

#: The sections these three replaced, and the one renamed with its command.
#: Present in a loaded config, they are reported rather than ignored -- see
#: `RETIRED_SECTIONS`'s use in `check_retired_sections()`.
RETIRED_SECTIONS: dict[str, tuple[str, ...]] = {
    "dev-limits": ("run_plan", "refine_plan", "ship_plan"),
    "plan-limits": ("refine_plan", "ship_plan"),
    "make_plan": ("refine_plan",),
}


def _coerce(value, *, where: str, key: str) -> int:
    """One yaml value or env string as a positive int, or raise naming the
    layer it came from. `bool` is excluded explicitly because
    `isinstance(True, int)` is `True` in Python: an `enabled: true` typo
    under a limits section must not resolve to `1`."""
    if isinstance(value, bool):
        raise LimitError(f"{where}: {key} must be a positive integer, got a boolean")
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            raise LimitError(f"{where}: {key} must be a positive integer, got {value!r}") from None
    if not isinstance(value, int):
        raise LimitError(f"{where}: {key} must be a positive integer, got {type(value).__name__}")
    if value <= 0:
        raise LimitError(f"{where}: {key} must be a positive integer, got {value}")
    return value


#: Keys renamed in place, and what replaced them. A key silently unread is
#: a setting the operator believes is in force and is not -- the same
#: reason `RETIRED_SECTIONS` exists one level up.
#:
#: `ci_` was doing two unrelated jobs: `ci_fast_timeout_s` bounds a LOCAL
#: `ci.fast` run, while these three were about GitHub Actions checks.
#: `gh_` was already the prefix for the remote, so they joined it.
RETIRED_KEYS: dict[str, str] = {
    "ci_rerun_attempts": "gh_rerun_attempts",
    "ci_rerun_interval_s": "gh_rerun_interval_s",
    "ci_unresolved": "gh_unresolved",
}


def check_retired_keys(cfg: dict, source: str) -> None:
    found = []
    for section in ("run_plan", "refine_plan", "ship_plan"):
        entries = cfg.get(section)
        if not isinstance(entries, dict):
            continue
        for old in entries:
            if old in RETIRED_KEYS:
                found.append(f"{section}: {old} -> {RETIRED_KEYS[old]}")
    if not found:
        return
    raise LimitError(
        f"{source}: these keys were renamed and are no longer read -- "
        + "; ".join(found)
        + ". `ci_` now means only this repository's own `ci:` commands; a "
        "GitHub Actions setting is `gh_`."
    )


def check_retired_sections(cfg: dict, source: str) -> None:
    """Raise if a loaded config still carries a section the per-command
    split retired. Silence here would be the worst outcome available: every
    cap in the file reverts to its default with nothing said, and the
    operator's tuning is gone from a run that reports success."""
    for old, sections in RETIRED_SECTIONS.items():
        if old not in cfg:
            continue
        named = ", ".join(f"{s}:" for s in sections)
        if len(sections) == 1:
            raise LimitError(f"{source}: `{old}:` is `{named}` now -- rename the section; its keys are unchanged.")
        raise LimitError(
            f"{source}: `{old}:` no longer exists. run-plan, refine-plan and ship-plan "
            f"each keep their own caps now, so move every key under it to whichever "
            f"of {named} the command it was tuning reads. "
            f"README.md's \"Caps and timeouts\" lists which keys each one has."
        )


def limit_from_cfg(scope: LimitScope, name: str, cfg: dict, *, source: str) -> int | None:
    """One key out of one loaded config dict, or None when that layer does
    not set it."""
    section = cfg.get(scope.section)
    if not isinstance(section, dict) or name not in section:
        return None
    return _coerce(section[name], where=f"{source}: {scope.section}", key=name)


def limit_from_env(scope: LimitScope, name: str, env: dict) -> int | None:
    """One key out of the environment. An empty or whitespace value reads
    as unset -- `FOO=` in a shell profile is how an operator turns an
    override off, not a request for zero."""
    raw = env.get(scope.env_var(name))
    if raw is None or not str(raw).strip():
        return None
    return _coerce(raw, where=f"${scope.env_var(name)}", key=name)


#: Caps pinned by THIS process's command line, keyed by scope section.
#: Written once, by `cli.py`, immediately after argument parsing; read by
#: `resolve_limit()` as the top layer.
#:
#: Process-global on purpose, and the same shape `console.set_enabled()`
#: already uses: a command-line flag IS a property of the process, not of
#: any one call, and the alternative is threading a flags dict through
#: every judgment site in `pr_cycle`, `final_phase`, `gh_review` and
#: `cycle_gate` -- modules that have no business knowing a CLI exists. A
#: library caller that wants a one-off override passes `resolve_limit(...,
#: flag=N)` instead and touches nothing global.
_FLAG_PINS: dict[str, dict[str, int]] = {}


def pin_flags(scope: LimitScope, flags: dict[str, int]) -> None:
    """Record this process's `--<key>` overrides for `scope`. Values are
    validated here rather than at first use, so a bad one fails at startup
    naming the flag, not thirty minutes into a run."""
    pinned = {}
    for name, value in flags.items():
        if value is None:
            continue
        if name not in scope.defaults:
            raise LimitError(f"{scope.command}: unknown limit {name!r}")
        pinned[name] = _coerce(value, where=f"{scope.command} --{name.replace('_', '-')}", key=name)
    _FLAG_PINS[scope.section] = pinned


#: This process's `--<option>` overrides, by section. Mirrors `_FLAG_PINS`
#: and exists for the same reason: an option resolved LIVE (re-read at every
#: judgment, so an operator can change it on a stalled run) cannot receive
#: its flag as a parameter threaded down from `cli.py` -- the flag is a
#: property of the process, and the modules doing the resolving have no
#: business knowing a CLI exists.
_OPTION_PINS: dict[str, dict[str, object]] = {}


def pin_options(scope: LimitScope, options: dict) -> None:
    """Record this process's `--<option>` overrides for `scope`. Validated
    here rather than at first use, so a bad value fails at startup naming
    the flag, not thirty minutes into a run."""
    pinned: dict[str, object] = {}
    for name, value in options.items():
        if value is None:
            continue
        if name not in scope.options:
            raise ConfigError(f"{scope.command}: unknown option {name!r}")
        pinned[name] = _coerce_option(
            value, where=f"{scope.command} --{name.replace('_', '-')}",
            key=name, default=scope.options[name],
        )
    _OPTION_PINS[scope.section] = pinned


def option_pin(scope: LimitScope, name: str):
    return _OPTION_PINS.get(scope.section, {}).get(name)


def flag_pin(scope: LimitScope, name: str) -> int | None:
    return _FLAG_PINS.get(scope.section, {}).get(name)


def clear_flag_pins() -> None:
    """Drop every pin, caps and ci alike. For tests -- one test's command
    line must not be the next one's."""
    _FLAG_PINS.clear()
    _OPTION_PINS.clear()
    _CI_PINS.clear()
    _CI_CHECKS_PIN.clear()
    _PROFILE_MAP_PIN.clear()


def resolve_limit(
    scope: LimitScope, name: str, *,
    flag: int | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
    env: dict | None = None,
) -> int:
    """One cap, through the whole chain:

        flag > env var > project reasona.yml > global reasona.yml > default

    the same five layers `model_config.resolve()` applies to every role
    model. Each layer is skipped when it does not set the key; an
    unusable value is an error rather than a skip (`_coerce`).

    The two file layers are re-read by every caller at the judgment the cap
    bounds -- `load_project()`/`load_global()` are uncached -- so editing
    `reasona.yml` changes the very next decision of a run already in
    flight, not just the next launch. `flag` and `env` cannot participate in
    that: both are fixed the moment the process starts. That is what they
    are FOR here -- pinning one run against a file other runs are tracking.

    `flag`, when given, is this call's own override. Omitted, the flag layer
    is whatever this process was launched with (`pin_flags()`), which is
    where `--review-cycles` and its siblings land.
    """
    if name not in scope.defaults:
        raise LimitError(f"{scope.command}: unknown limit {name!r}")
    if flag is None:
        flag = flag_pin(scope, name)
    if flag is not None:
        return _coerce(flag, where=f"{scope.command} flag", key=name)

    env = env if env is not None else dict(os.environ)
    from_env = limit_from_env(scope, name, env)
    if from_env is not None:
        return from_env

    for cfg, source in ((project_cfg or {}, "project reasona.yml"), (global_cfg or {}, "global reasona.yml")):
        found = limit_from_cfg(scope, name, cfg, source=source)
        if found is not None:
            return found

    return scope.defaults[name]


def _coerce_option(value, *, where: str, key: str, default):
    """One yaml value, env string or flag as the type its default declares.
    `bool` before `int`, since `isinstance(True, int)` is `True`."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"{where}: {key} must be true or false, got {value!r}")
    if isinstance(default, int):
        if isinstance(value, bool):
            raise ConfigError(f"{where}: {key} must be a number, got a boolean")
        try:
            return int(str(value).strip())
        except ValueError:
            raise ConfigError(f"{where}: {key} must be a number, got {value!r}") from None
    text = str(value).strip()
    # Checked HERE rather than after the layers have been walked, so a flag,
    # an env var and either config file are all held to the same rule. Each
    # is equally capable of carrying a typo, and a value read as the default
    # looks like it worked while the operator believes theirs is in force --
    # which for `gh_unresolved` means either blocking a run that should
    # proceed or proceeding past a gate that should have blocked it.
    choices = OPTION_CHOICES.get(key)
    if choices is not None and text not in choices:
        raise ConfigError(
            f"{where}: {key} must be one of {' or '.join(choices)}, got {value!r}"
        )
    return text


def resolve_option(
    scope: LimitScope, name: str, *,
    flag=None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
    env: dict | None = None,
):
    """One run OPTION, through the same five layers a cap uses:

        flag > env var > project reasona.yml > global reasona.yml > default

    Options share their command's `reasona.yml` section and env prefix, so
    `run_plan: base` is `REASONA_RUN_PLAN_BASE`, next to `run_plan:
    review_cycles` and `REASONA_RUN_PLAN_REVIEW_CYCLES`.

    **Most options are resolved a single time, at startup** -- `base`
    naming a different branch halfway through a run would not be a tuning
    change, it would be a different run. `LIVE_OPTIONS` names the ones
    that are not -- `gh_unresolved`, and `job` on its live-resolver branch
    -- and why (docs/ARCHITECTURE.md §3.100). That is why `flag` falls
    back to `option_pin()`: those live resolutions happen deep in
    `gh_review` and `orchestrate`, where a flag threaded down from
    `cli.py` cannot reach, exactly as `flag_pin()` serves the caps.
    """
    defaults = scope.options
    if name not in defaults:
        raise ConfigError(f"{scope.command}: unknown option {name!r}")
    default = defaults[name]
    if flag is None:
        flag = option_pin(scope, name)
    if flag is not None:
        return _coerce_option(flag, where=f"{scope.command} flag", key=name, default=default)

    env = env if env is not None else dict(os.environ)
    raw = env.get(scope.env_var(name))
    if isinstance(raw, str) and raw.strip():
        return _coerce_option(raw, where=f"${scope.env_var(name)}", key=name, default=default)

    for cfg, source in ((project_cfg or {}, "project reasona.yml"), (global_cfg or {}, "global reasona.yml")):
        section = cfg.get(scope.section)
        if isinstance(section, dict) and name in section:
            return _coerce_option(
                section[name], where=f"{source}: {scope.section}", key=name, default=default,
            )
    return default


#: What `gh_unresolved` may say, and what each choice means once
#: `gh_rerun_attempts` is spent on an external check that never produced a
#: verdict about this PR:
#:
#: - `stop` -- end the watch and report which checks were unresolved. The
#:   default, because a check silently not counting is how a gate stops
#:   being a gate.
#: - `skip` -- proceed without that check, naming it in the result. For a
#:   check broken by something outside this repository (a hung upstream
#:   action, a GitHub issue) where no number of reruns and no fix can change the
#:   outcome, and the alternative is a human merging past every gate by
#:   hand -- which skips far more than one check. Only for a check the
#:   merge does NOT require: GitHub still refuses to merge a PR whose
#:   required check is red, so naming one of those blocks the unit instead
#:   of proceeding past it (docs/ARCHITECTURE.md §3.109).
GH_UNRESOLVED_ACTIONS = ("stop", "skip")


#: Options whose value is one of a fixed set. Checked inside
#: `resolve_option()` so the SAME rule applies to all five layers -- a flag,
#: an env var and either config file are equally capable of carrying a typo,
#: and validating at only one of them leaves the others silently defaulting.
OPTION_CHOICES: dict[str, tuple[str, ...]] = {
    "gh_unresolved": GH_UNRESOLVED_ACTIONS,
}


def resolve_options(
    scope: LimitScope, *,
    flags: dict | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
    env: dict | None = None,
) -> dict:
    """Every option in `scope`, resolved at once -- what `cli.py` calls
    right after parsing."""
    flags = flags or {}
    env = env if env is not None else dict(os.environ)
    return {
        name: resolve_option(
            scope, name, flag=flags.get(name), project_cfg=project_cfg, global_cfg=global_cfg, env=env,
        )
        for name in scope.options
    }


def resolve_limits(
    scope: LimitScope, *,
    flags: dict[str, int] | None = None,
    project_cfg: dict | None = None,
    global_cfg: dict | None = None,
    env: dict | None = None,
) -> dict[str, int]:
    """Every key in `scope`, resolved at once -- the shape
    `cycle_gate.evaluate()` and friends take as their `limits=` argument.
    Callers resolve this (and the two config loads that feed it) fresh at
    every decision point, never once and reused; see `resolve_limit()`."""
    flags = flags or {}
    env = env if env is not None else dict(os.environ)
    return {
        name: resolve_limit(
            scope, name, flag=flags.get(name), project_cfg=project_cfg, global_cfg=global_cfg, env=env,
        )
        for name in scope.defaults
    }
