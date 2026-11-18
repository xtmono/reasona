"""reasona CLI -- the actual place a flag like `--dev opus` is typed.

Before this module existed, `resolve()`/`resolve_all()`'s `flag`/`flags`
parameters had no real caller: nothing in the codebase threaded an actual
command-line argument into them. The priority chain documented everywhere
(`flag > env var > project cfg > global cfg > fallback > default`) was
correct in design but the top of it was unreachable from an actual shell
invocation.

Subcommands:

    reasona compile-plan <plan.md> [-o units.yaml] [--workdir DIR]
        [--dev MODEL] [--review MODEL] [--recheck MODEL] [--bugbot MODEL]
        [--compliance MODEL] [--final-audit MODEL]

(`render-review`, which rendered a `legacy review --pipeline` YAML, was
removed with `review_pipeline.py` -- see docs/ARCHITECTURE.md §3.5.4.
review/bugbot/compliance dispatch now goes through `reasona.pr_cycle`.)

Every role flag mirrors dev-ralf's own flag names one-to-one
(dev-ralf-renewal-claude.md §3.7: `--dev`, `--review`, `--recheck`,
`--bugbot`, `--compliance`, `--final-audit`) -- this CLI does not invent
new flag names.

`compile-plan`'s role flags are accepted for a stable CLI surface but do
nothing as of PR 6 (docs/plans/01-native-agent-provider.md):
`plan_compile.compile_plan_units()` no longer builds a plan step or syncs
any `role_model_policy`, so there is nothing left for them to control here.
The real model resolution happens per-dispatch (`reasona.orchestrate`,
`reasona.pr_cycle`) via `--dev` on `run-plan` instead.

`run-plan` drives every PR unit through its own dedicated git worktree,
dev-0 -> review -> scan -> ship_gate, in dependency order
(`reasona.orchestrate`; see its own module docstring on why cycle-0 is
dispatched per unit, into that unit's worktree, rather than for the whole
plan up front), then the final stage (gh-pr, gh-review, squash-message
guard) and a squash-merge, both on by default -- shipping a passing plan
the whole way to a merged PR is run-plan's own point. `--no-ship` opts OUT
of the final stage entirely (stops at the review/scan verdict, no PR);
`--no-merge` opts OUT of just the merge (stops at an open PR). `--skip-dev`
opts out of cycle-0 dispatch for every unit, for the rare case a unit's
worktree/cycle-0 was already set up by hand.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_ROLE_FLAGS = ("dev", "review", "recheck", "bugbot", "compliance", "final_audit")


#: Limit keys a subcommand already exposes under an older, established
#: flag name, mapped to that flag's `dest`. Those flags keep their spelling
#: -- they were the operator-facing name for the cap before it had a config
#: key -- and `_add_limit_flags()` skips generating a second one, so no cap
#: ever has two flags.
_LIMIT_FLAG_ALIASES: dict[str, dict[str, str]] = {
    "refine_plan": {"cycles": "max_cycles"},
    "run_plan": {"gh_review_max_wait_s": "gh_review_max_wait"},
    "ship_plan": {"gh_review_max_wait_s": "gh_review_max_wait"},
}


def _add_limit_flags(parser: argparse.ArgumentParser, scope) -> None:
    """One `--<key>` per cap this command has, generated FROM the scope
    rather than hand-listed: a key added to `RUN_PLAN_DEFAULTS` and friends
    gets its flag with no CLI edit, and no flag can name a cap the command
    does not read."""
    aliases = _LIMIT_FLAG_ALIASES.get(scope.section, {})
    for name, default in scope.defaults.items():
        if name in aliases:
            continue
        parser.add_argument(
            f"--{name.replace('_', '-')}", dest=f"limit_{name}", type=int, default=None, metavar="N",
            help=(
                f"Pin {scope.section}.{name} for this run (default {default}). "
                f"Omitted, it tracks {scope.env_var(name)} then .reasona/reasona.yml, "
                f"re-read at every decision."
            ),
        )


#: What each run option is for, in the words its hand-written flag used
#: before `_add_option_flags()` generated them. Keyed by name alone: a name
#: means the same thing in every command that has it (`base` is the branch
#: to work against, whichever pipeline is asking).
_OPTION_HELP: dict[str, str] = {
    "job": "Max PR units to run at once. --job 1 runs them one at a time, in dependency order.",
    "base": "Branch this run works against.",
    "head": "Ref this run starts from.",
    "rundir": "Where role outputs and the ledger land. Empty derives <workdir>/.reasona/log/dev/<plan>.",
    "dashboard_host": "Interface the auto-started dashboard binds -- 0.0.0.0 is reachable from the LAN, "
                      "not just this machine.",
    "dashboard_port": "Starting port for the auto-started dashboard -- already in use increments to the "
                      "next port rather than failing the run.",
    "quiet": "Suppress the per-unit progress lines this prints to stderr as each unit's state changes. "
             "Off by default -- a plan can otherwise run for a long time with nothing on the console.",
    "no_ship": "Skip the final stage (sync-main, conditional final audit, ship_gate, gh-pr, gh-review) "
               "and stop at the review/scan verdict's own preview instead. Shipping runs by default -- "
               "opening a real PR is run-plan's own point; use this to preview a plan without touching "
               "GitHub. Implies no_merge.",
    "no_merge": "Stop at an open PR instead of squash-merging it once it passes the up-to-date gate. "
                "Merging runs by default whenever the run ships; use this to review the PR by hand.",
    "gh_unresolved": "What to do with a GitHub check that never produced a verdict about this PR, once "
                     "--gh-rerun-attempts re-dispatches are spent: 'stop' reports it and blocks, 'skip' "
                     "proceeds without that check and names it in the result. Use 'skip' only for a check "
                     "broken outside this repository, where no rerun and no fix can change the outcome. "
                     "'skip' cannot proceed past a check the merge requires; naming a required check "
                     "still blocks the unit, reported rather than silently forced green.",
}


def _add_option_flags(parser: argparse.ArgumentParser, scope) -> None:
    """One `--<name>` per run option this command has, generated FROM the
    scope for the same reason `_add_limit_flags()` is: the flag set and the
    key set cannot drift, and an option added later gets its flag with no
    CLI edit.

    Each defaults to `None` rather than to its value, so an unpassed flag is
    distinguishable from one passed at the default -- without that, the
    env-var and file layers below it could never be reached.
    """
    for name, default in scope.options.items():
        flag = f"--{name.replace('_', '-')}"
        common = dict(
            dest=f"opt_{name}", default=None,
            help=(
                f"{_OPTION_HELP.get(name, '')} "
                f"Default {default!r}; omitted, it reads {scope.env_var(name)} then "
                f"`{scope.section}: {name}:` in .reasona/reasona.yml."
            ).strip(),
        )
        if isinstance(default, bool):
            parser.add_argument(flag, action="store_true", **{**common, "default": None})
        elif isinstance(default, int):
            parser.add_argument(flag, type=int, metavar="N", **common)
        else:
            parser.add_argument(flag, metavar="VALUE", **common)


def _pin_option_flags(args: argparse.Namespace, scope) -> None:
    """Record this command's `--<option>` overrides process-wide.

    Most options are consumed right here by `_resolved_options()` and never
    need a pin. `gh_unresolved` and `job` do: both are `config_file.
    LIVE_OPTIONS` (docs/ARCHITECTURE.md §3.100), re-resolved deep inside
    `gh_review`/`orchestrate` rather than threaded from `cli.py` as a
    parameter, so their flag has to reach that resolution some other way --
    the same reason the caps have `pin_flags()`."""
    from reasona import config_file

    config_file.pin_options(
        scope, {name: getattr(args, f"opt_{name}", None) for name in scope.options},
    )


def _resolved_options(args: argparse.Namespace, scope, workdir) -> dict:
    """This command's run options, through all five layers. Resolved once,
    here -- unlike a cap, an option read again mid-run would not be a tuning
    change but a different run (`config_file.RUN_PLAN_OPTIONS`). The
    exceptions are `config_file.LIVE_OPTIONS`, which their own consumers
    re-resolve rather than reading the value this function returns; see
    `_pin_option_flags()` for how a flag still wins over a live read."""
    from reasona import config_file

    return config_file.resolve_options(
        scope,
        flags={name: getattr(args, f"opt_{name}", None) for name in scope.options},
        project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
    )


def _add_ci_flags(parser: argparse.ArgumentParser) -> None:
    """`--ci-fast`/`--ci-full`/`--ci-doc`. Not per-command: a CI command is
    a property of the repository, which is why `ci:` stays one top-level
    section while the caps are split."""
    from reasona.config_file import CI_CHECKS, CI_KINDS

    for kind in CI_KINDS:
        parser.add_argument(
            f"--ci-{kind}", dest=f"ci_{kind}", default=None, metavar="COMMAND",
            help=(
                f"Shell command for the `{kind}` CI gate, for this run. Omitted, it reads "
                f"REASONA_DEV_CI_{kind.upper()} then `ci: {kind}:` in .reasona/reasona.yml; "
                "unset anywhere, the gate does not run."
            ),
        )
    parser.add_argument(
        "--ci-checks", dest="ci_checks", default=None, choices=CI_CHECKS,
        help=(
            "Which local CI gates run, for this run: `all` every one; `pr` only those "
            "from the PR on (the full check, a final-round sync, final-audit and ship "
            "fixes); `gh` none, leaving the PR's GitHub CI as the only check. GitHub CI "
            "and the merge wait run under every value. Omitted, it reads "
            "REASONA_DEV_CI_CHECKS then `ci: checks:` in .reasona/reasona.yml; "
            "unset anywhere, `all`."
        ),
    )


def _add_profile_map_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile-map", dest="profile_map", action="append", default=None, metavar="GLOB=PROFILE",
        help=(
            "Map a path glob to a prompt profile, for this run. Repeatable. "
            "Omitted, it reads REASONA_DEV_PROFILE_MAP (comma-separated) then "
            "`dev-profile-map:` in .reasona/reasona.yml. Whole-block: the first "
            "layer that has any entry supplies all of them."
        ),
    )


def _pin_profile_map(args: argparse.Namespace) -> None:
    from reasona import config_file
    from reasona.prompt_profile import parse_profile_map

    entries = getattr(args, "profile_map", None)
    config_file.pin_profile_map(parse_profile_map(entries) if entries else None)


def _pin_ci_flags(args: argparse.Namespace) -> None:
    from reasona import config_file

    config_file.pin_ci_commands(
        {kind: getattr(args, f"ci_{kind}", None) for kind in config_file.CI_KINDS}
    )
    config_file.pin_ci_checks(getattr(args, "ci_checks", None))


def _warn_ci_checks(workdir: Path) -> None:
    """Resolve `ci.checks` once, so a bad value fails at startup rather than
    mid-run, and say so when `pr` leaves no local check before the PR's
    GitHub CI."""
    from reasona import config_file

    project, global_ = config_file.load_project(workdir), config_file.load_global()
    if config_file.resolve_ci_checks(project, global_) != "pr":
        return
    if config_file.resolve_pre_pr_ci(project, global_)[0]:
        return
    print(
        "reasona: ci.checks=pr with no ci.full or ci.fast configured -- "
        "no local check runs before the PR's GitHub CI",
        file=sys.stderr,
    )


def _pin_limit_flags(args: argparse.Namespace, scope) -> None:
    """Hand this process's `--<key>` values to `config_file`, once, right
    after parsing -- every later judgment reads them from there. Values that
    were not given are `None` and drop out; an unusable one raises here,
    at startup, rather than mid-run."""
    from reasona import config_file

    aliases = _LIMIT_FLAG_ALIASES.get(scope.section, {})
    config_file.pin_flags(scope, {
        name: getattr(args, aliases.get(name, f"limit_{name}"), None)
        for name in scope.defaults
    })


def _add_role_flags(parser: argparse.ArgumentParser, roles: tuple[str, ...]) -> None:
    from reasona.model_config import LIST_ROLES

    for role in roles:
        flag_name = "--final-audit" if role == "final_audit" else f"--{role}"
        env_var = f"REASONA_DEV_{role.upper()}_MODEL"
        if role == "review":
            # Repeatable -- dev-ralf's own convention: `--review` is the
            # only role flag it allows more than once, to run independent
            # reviewers in parallel and merge their findings (worker.md's
            # "parallel reviewers"; see reasona.finding_adapter.merge).
            parser.add_argument(
                flag_name,
                dest=role,
                action="append",
                default=None,
                metavar="MODEL",
                help=f"Force the review role's model (repeatable for multiple independent "
                     f"reviewers; highest priority -- overrides {env_var} and config file).",
            )
            continue
        several = "comma-separate for several; " if role in LIST_ROLES else ""
        parser.add_argument(
            flag_name,
            dest=role,
            default=None,
            metavar="MODEL",
            help=f"Force the {role} role's model ({several}highest priority -- overrides {env_var} and config file).",
        )


def _add_plan_profile_flag(parser: argparse.ArgumentParser) -> None:
    """Shared by `refine-plan` and `make-prd`: both dispatch prompts of the
    one plan profile."""
    parser.add_argument(
        "--profile", default=None, metavar="NAME",
        help=(
            "Prompt profile the roles are dispatched under: a directory "
            "under .reasona/prompts/ or ~/.reasona/prompts/. Highest "
            "priority -- overrides REASONA_PLAN_PROFILE and `plan-profile:` "
            "in .reasona/reasona.yml (default: default-plan)."
        ),
    )


def _add_dashboard_flags(parser: argparse.ArgumentParser) -> None:
    """Shared by `run-plan` and `refine-plan`: both auto-start a live
    dashboard (`dashboard_server.start_background()`) alongside their own
    console output by default, so an operator gets the GUI without a
    second `reasona dashboard` invocation in another terminal --
    `--no-dashboard` opts back out.
    """
    parser.add_argument(
        "--no-dashboard", action="store_true",
        help=(
            "Do not auto-start the live dashboard for this run. On by "
            "default: console.py's own stderr progress lines and the "
            "dashboard's browser GUI show the same state, just two views "
            "of it -- this opts out of the second one."
        ),
    )


def _maybe_start_dashboard(
    args: argparse.Namespace, workdir: Path, plan_name: str, plan_text: str, mode: str,
    *, host: str, port: int,
) -> None:
    if args.no_dashboard:
        return
    from reasona.dashboard_server import start_background

    try:
        _, url = start_background(
            workdir, plan_name, plan_text,
            host=host, port=port, mode=mode,
        )
    except OSError as exc:
        # A convenience view failing to bind must never abort the actual
        # PR/plan work -- warn and keep going with console-only output.
        print(f"reasona: WARNING: could not start the live dashboard -- {exc}", file=sys.stderr)
        return
    print(f"reasona: dashboard live at {url}", file=sys.stderr)


def _collect_flags(args: argparse.Namespace, roles: tuple[str, ...]) -> dict[str, str]:
    """Single value per role -- `review`'s repeatable flag collapses to its
    FIRST value here, for callers (`compile-plan`'s role_model_policy sync)
    that only need one representative reviewer. `run-plan` reads the full
    list separately via `_collect_review_flags`.
    """
    out: dict[str, str] = {}
    for role in roles:
        val = getattr(args, role, None)
        if not val:
            continue
        out[role] = val[0] if role == "review" else val
    return out


def _collect_review_flags(args: argparse.Namespace) -> list[str]:
    return list(getattr(args, "review", None) or [])


def _workdir(args: argparse.Namespace) -> Path:
    """The target repo, ALWAYS absolute.

    Resolved once here rather than in each subcommand, because the two used
    to disagree: `compile-plan` passed `None` through to `plan_compile`,
    which defaulted to `Path.cwd()` (absolute), while every other subcommand
    substituted the literal `"."` (relative). A relative workdir is not
    merely untidy -- it propagates into the path handed to an agent, and an
    agent runs inside a per-task git worktree where a relative path resolves
    against THAT tree, not the project root the driver reads from. Observed
    live: the agent wrote its report into its own worktree, spent its
    remaining turns hunting for the file the driver was asking about, and
    died on `error_max_turns` while the driver recorded the role as ERROR.

    `run_role` also resolves its own rundir, so that specific path is
    defended twice on purpose. Absorbing it at the entry point is what keeps
    a NEW caller from having to rediscover the rule.
    """
    return Path(args.workdir or ".").resolve()


class PlanFileNotFoundError(Exception):
    """Raised by `_read_plan_file()` instead of letting a missing path
    reach `Path.read_text()` and surface as a raw `FileNotFoundError`
    traceback. Real incident (project-e 51-identity-attribute-model-plan,
    2026-08-27): `plan_file` is resolved against the CWD, not `--workdir`
    (unlike every other path this CLI takes -- see `_workdir()`'s own
    docstring on why that split exists), so a relative `plan_file` handed
    alongside a `--workdir` pointing elsewhere silently misses and the
    operator sees a Python stack trace instead of a message naming the
    path it looked for."""


def _read_plan_file(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise PlanFileNotFoundError(f"plan file not found: {path}")
    return p.read_text(encoding="utf-8")


def _cmd_compile_plan(args: argparse.Namespace) -> int:
    """Parse and validate the plan, writing acceptance-criteria files as a
    side effect (`plan_compile.compile_plan_units()`'s own docstring). No
    longer touches `<workdir>/legacy.yaml` and no longer compiles a
    `plan.yaml` -- neither has a consumer once cycle-0 dispatches directly
    through `reasona.agent.dispatch` (PR 6). `-o`/`--out`, when given,
    dumps the parsed units for manual inspection; it is a diagnostic, not a
    pipeline input.
    """
    from reasona.plan import format_gate
    from reasona.plan_compile import PlanError, compile_plan_units

    _pin_profile_map(args)
    try:
        plan_text = _read_plan_file(args.plan_file)
    except PlanFileNotFoundError as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    try:
        units = compile_plan_units(
            plan_text, plan_name=Path(args.plan_file).stem, workdir=_workdir(args),
        )
    except PlanError as exc:
        # A plan defect is the author's to fix, so it exits as a clean
        # diagnostic rather than a traceback.
        print(f"reasona: {exc}", file=sys.stderr)
        return 1

    if args.out:
        import yaml

        dump = [
            {
                "index": u.index, "title": u.title, "depends_on": u.depends_on,
                "files": u.files, "profile": u.profile, "type": u.unit_type,
            }
            for u in units
        ]
        Path(args.out).write_text(
            yaml.safe_dump(dump, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        print(f"plan valid: {len(units)} unit(s)", file=sys.stderr)

    # Shown for the author to act on before refine-plan; never a failure.
    for a in format_gate.advisories(args.plan_file, _workdir(args)):
        print(f"ADVISORY: {a}", file=sys.stderr)
    return 0


def _cmd_acceptance(args: argparse.Namespace) -> int:
    from reasona import acceptance

    return acceptance.main([args.criteria_file, str(_workdir(args))])


def _show_prompt(role: str, profile_flag: str | None, workdir: Path) -> int:
    """Print the prompt `role` would be given, exactly: the text to start an
    override from, now that the packaged layer holds a template and its
    fragments rather than a file to copy."""
    from reasona import config_file
    from reasona.prompt_profile import FragmentError, resolve_profile_name, resolve_prompt

    profile = resolve_profile_name(
        flag=profile_flag, project_cfg=config_file.load_project(workdir), global_cfg=config_file.load_global(),
    )
    try:
        text = resolve_prompt(role, profile=profile, workdir=workdir)
    except FragmentError as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    if text is None:
        print(
            f"no {role} prompt for profile {profile!r}. `reasona prompts` lists what resolves here.",
            file=sys.stderr,
        )
        return 1

    sys.stdout.write(text)
    return 0


def _cmd_prompts(args: argparse.Namespace) -> int:
    from reasona.prompt_profile import available_profiles

    workdir = _workdir(args)
    if args.show:
        return _show_prompt(args.show, args.profile, workdir)

    found = available_profiles(workdir)
    if not found:
        # Unreachable in practice -- the packaged profiles are always
        # present -- but not impossible: a future
        # packaged-layer read failure should still report something
        # actionable rather than an empty list with no explanation.
        print(
            f"no prompt profiles found.\nsearched: {workdir}/.reasona/prompts/, "
            "~/.reasona/prompts/, and the packaged default.",
            file=sys.stderr,
        )
        return 1
    for name, roles in found.items():
        print(f"{name}: {', '.join(roles)}")
    return 0


def _unit_indexes(value: str | None) -> list[str] | None:
    """An `INDEX[,INDEX...]` flag value as a list -- `None` when the flag
    was not given, `[]` when it was given with no index at all."""
    if value is None:
        return None
    return [p.strip() for p in value.split(",") if p.strip()]


def _cmd_run_plan(args: argparse.Namespace) -> int:
    from reasona import (
        config_file, console, cycles_query, ledger, lifecycle, merge_ci, orchestrate, plan_history, plan_report,
        run_lock,
    )
    from reasona.model_config import resolve_all
    from reasona.plan import check_plan
    from reasona.plan_compile import PlanError

    _pin_limit_flags(args, config_file.RUN_PLAN)
    _pin_option_flags(args, config_file.RUN_PLAN)
    _pin_ci_flags(args)
    _pin_profile_map(args)
    _warn_ci_checks(_workdir(args))
    opts = _resolved_options(args, config_file.RUN_PLAN, _workdir(args))
    console.set_enabled(not opts["quiet"])
    workdir = _workdir(args)
    # `_workdir()` always returns an absolute path; `args.plan_file` does
    # not get the same treatment by default. Fixed here once, the same way
    # `_cmd_ship_plan()` already does it: every downstream reader of this
    # value below (`dispatch_unit_cycle0`'s display string,
    # `plan_upstream_warning()`) otherwise calls `Path(...).resolve()` on a
    # relative path, which falls back to `os.getcwd()` -- and this
    # long-running multi-hour, multi-worktree process's OWN cwd is whatever
    # directory the invoking shell happened to be in, not necessarily
    # `workdir`. A shell that launched `run-plan` from inside a PR unit's
    # own worktree, then had that exact worktree removed mid-run by that
    # unit's own ship cleanup, crashed every other unit's thread the moment
    # it next resolved a relative path -- the process cwd inode was gone,
    # not the value passed here. Resolving against `workdir` (already
    # absolute, so this never touches cwd -- see `_cmd_ship_plan()`'s own
    # comment) closes that off regardless of the invoking shell's cwd.
    plan_file = args.plan_file
    if not Path(plan_file).is_absolute():
        plan_file = str((workdir / plan_file).resolve())
    try:
        plan_text = _read_plan_file(plan_file)
    except PlanFileNotFoundError as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    flags = _collect_flags(args, _ROLE_FLAGS)
    review_flags = _collect_review_flags(args)
    resolved = resolve_all(workdir=workdir, flags=flags, review_flags=review_flags)

    def _resolve_models_fn():
        # Re-runs the identical resolution `resolved` above was built from
        # -- `flags`/`review_flags` are this PROCESS's own fixed CLI
        # arguments (can never change mid-run, so re-checking them costs
        # nothing and changes nothing), `workdir`'s two-layer yaml IS what
        # a `dev-models:` edit lands in. Called fresh at every review/scan/
        # final-audit/ship/gh-review cycle (`orchestrate.run_plan(...,
        # resolve_models_fn=_resolve_models_fn)`), the same live-tuning
        # property the per-command limit sections already have
        # (ARCHITECTURE.md §3.46/§3.47).
        return resolve_all(workdir=workdir, flags=flags, review_flags=review_flags)

    plan_name = Path(plan_file).stem
    # Held for the rest of this function -- released in the matching
    # `finally` at the bottom, right before the two `return`s. Entered via
    # `__enter__`/`__exit__` directly, rather than a `with` block, so the
    # large pre-existing body below (several of its own early returns)
    # does not need re-indenting under it.
    lock = run_lock.acquire(workdir, plan_name, "run-plan")
    try:
        lock.__enter__()
    except run_lock.LockHeld as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1

    # Beside the units' own logs: `--rundir` moves both, `run_plan()`'s
    # `log_base` rule.
    rundir = Path(opts["rundir"]).resolve() if opts["rundir"] else None
    log_base = rundir or ledger.run_dir(workdir, plan_name)
    console.set_log_file(log_base / console.RUN_LOG)
    _report_applied(args)
    try:
        _maybe_start_dashboard(args, workdir, plan_name, plan_text, mode="run-plan", host=opts["dashboard_host"], port=opts["dashboard_port"])

        upstream_warning = orchestrate.plan_upstream_warning(workdir, plan_file, base=opts["base"])
        if upstream_warning:
            print(f"reasona: WARNING: {upstream_warning}", file=sys.stderr)
        for stale in check_plan.stale_plan_citations(plan_file):
            print(f"reasona: WARNING: {stale}", file=sys.stderr)

        until_pr = [p.strip() for p in args.until_pr.split(",") if p.strip()] if args.until_pr else None
        accept_plan_change = _unit_indexes(args.accept_plan_change)
        reject_plan_change = _unit_indexes(args.reject_plan_change)
        for flag, value in (("--accept-plan-change", accept_plan_change), ("--reject-plan-change", reject_plan_change)):
            if value == []:
                print(f"reasona: {flag} needs at least one unit index (INDEX[,INDEX...])", file=sys.stderr)
                return 1

        # docs/plans/07-contract-gate.md PR 4: refused HERE, before
        # `orchestrate.restart_units()` runs -- restart is an irreversible
        # preparation step that discards the unfinished units' worktrees and
        # ledger state, the very evidence a resolution reads. The same refusal
        # raised inside `run_plan()`'s own startup would arrive after that
        # evidence was already gone. Keyed on the flag being GIVEN, not on
        # what it parsed to.
        if args.restart and (accept_plan_change is not None or reject_plan_change is not None):
            print(
                "reasona: --restart cannot be combined with --accept-plan-change/--reject-plan-change -- "
                "restart discards the worktree and ledger state a resolution reads. Resolve the hold "
                "first (a plain re-run with one of those flags), then --restart if still needed.",
                file=sys.stderr,
            )
            return 1

        # Restart is a PREPARATION step, not a run mode -- it discards the
        # unfinished units and the run below then resumes normally, which is
        # what lets it skip what already merged (`orchestrate.restart_units()`
        # on why `resume` must stay on). Scoped to the units this run will
        # actually execute: `--until-pr` names a closure, and discarding a
        # worktree or closing a PR outside it is not what was asked for.
        if args.restart:
            try:
                units = orchestrate.resolve_plan_units(plan_text, workdir)
                if until_pr:
                    included = orchestrate.resolve_named_pr_closure(units, until_pr, flag_name="--until-pr")
                    units = [u for u in units if u.index in included]
            except PlanError as exc:
                print(f"reasona: {exc}", file=sys.stderr)
                return 1
            orchestrate.restart_units(workdir, plan_name, units)

        # What the operator handed this run: the baseline its own audit
        # below, and every later stage's, compares decisions against.
        plan_history.record(workdir, plan_name, "run-plan-start", plan_history.Source.OPERATOR, plan_text)
        hook_args = dict(workdir=workdir, plan_name=plan_name, log_base=log_base)
        try:
            lifecycle.run(lifecycle.Hook.SETUP, **hook_args)
            result = orchestrate.run_plan(
                workdir=workdir,
                plan_name=plan_name,
                plan_text=plan_text,
                resolved=resolved,
                rundir=rundir,
                # `None`, not `opts["job"]` -- `job` is `config_file.LIVE_OPTIONS`,
                # so the CLI takes `run_plan()`'s live-resolver branch and lets
                # `_run_units_concurrently()` re-read it every round; `opts["job"]`
                # above already validated `--job`/the env var/the config file at
                # startup (a bad value is rejected here, not thirty minutes into
                # the run), and `_pin_option_flags()` already pinned it so that
                # live read still sees `--job` win.
                job=None,
                base=opts["base"],
                head=opts["head"],
                ship=not opts["no_ship"],
                merge=not opts["no_ship"] and not opts["no_merge"],
                until_pr=until_pr,
                accept_plan_change=accept_plan_change,
                reject_plan_change=reject_plan_change,
                skip_dev=args.skip_dev,
                dev_flag=flags.get("dev"),
                policy_flags=flags,
                gh_review_max_wait_seconds=args.gh_review_max_wait,
                plan_path=plan_file,
                resolve_models_fn=_resolve_models_fn,
            )
            # Before the teardown, which may clean what the check reads.
            completion = _plan_complete(workdir, plan_name, plan_file, until_pr, opts["base"], log_base)
        except PlanError as exc:
            print(f"reasona: {exc}", file=sys.stderr)
            return 1
        finally:
            # Also on an exception or a stop signal, which
            # `runner._on_stop()` raises here, in the main thread.
            lifecycle.run(lifecycle.Hook.TEARDOWN, **hook_args)
        console.summary(result.render())
        reports = []
        if completion:
            reports.append(completion.line)
            console.summary(completion.line)
        # Plan-level teardown, after every unit has already reached a terminal
        # outcome: what the plan promised that the repo never got, and what its
        # units touched beyond their declared `files:`. Reports only -- it can
        # neither block a merge (they already happened) nor change the exit
        # code, matching dev-ralf's own *Teardown & final report* (§3.14.7).
        # Re-read `plan_file` from disk rather than reusing the `plan_text` read
        # at the top of this call: a unit can amend its own manifest entry
        # mid-run (e.g. to declare a file it turned out to need), and that
        # amendment lands in the SAME plan file on `main` once the unit ships --
        # scoring scope/completeness against the stale in-memory copy would flag
        # a self-correction the run itself already recorded as a violation.
        try:
            units = orchestrate.resolve_plan_units(_read_plan_file(plan_file), workdir)
        except (PlanError, PlanFileNotFoundError):
            units = []
        reports.append(plan_report.build(
            workdir, [u.unit for u in units], result.outcomes, plan_path=plan_file,
        ))
        console.summary(reports[-1])
        decisions = _audit_decisions(workdir, plan_name, plan_file)
        if decisions:
            reports.append(decisions.render())
            console.summary(reports[-1])
        # Silent on an ordinary run -- printed only when some check reached
        # green without taking part in it, which is the one case a reader of
        # this report has to know about before trusting the greens above.
        ci_events_line = cycles_query.ci_events_line(workdir)
        if ci_events_line:
            reports.append(ci_events_line)
            console.summary(ci_events_line)
        # Last, because it is the only part of the teardown that can WAIT: the
        # base branch's own CI on the final merge is still running when the run
        # ends. Everything above is already on screen by the time this blocks.
        reports.append(merge_ci.build(
            workdir, result.outcomes,
            wait_s=config_file.resolve_limit(
                config_file.RUN_PLAN, "gh_review_max_wait_s",
                project_cfg=config_file.load_project(workdir),
                global_cfg=config_file.load_global(),
            ),
        ))
        console.summary(reports[-1])
        console.summary_record({
            "command": "run-plan", "plan": plan_name,
            "shipped": len(result.shipped), "failed": len(result.failed),
            "blocked": len(result.blocked), "skipped": len(result.skipped),
            "outcomes": [
                {"stage": o.stage_name, "profile": o.profile, "status": o.status, "reason": o.reason}
                for o in result.outcomes
            ],
            "reports": reports,
            "decisions": decisions.as_record() if decisions else None,
            "plan_complete": completion.record if completion else None,
        })
        # A failed plan-level check fails the run; the merges stand.
        return 0 if result.passed and (completion is None or completion.passed) else 1
    finally:
        console.set_log_file(None)
        lock.__exit__(None, None, None)


def _plan_complete(
    workdir: Path, plan_name: str, plan_file: str, until_pr: list[str] | None, base: str, log_base: Path,
):
    """`plan_complete.run()` over the plan on disk after the run, as the
    teardown report below reads it: a unit can amend its own manifest
    entry, and that lands in the plan file once the unit ships."""
    from reasona import orchestrate, plan_complete
    from reasona.plan_compile import PlanError

    try:
        units = orchestrate.resolve_plan_units(_read_plan_file(plan_file), workdir)
        included = orchestrate.resolve_named_pr_closure(units, until_pr, flag_name="--until-pr") if until_pr else None
    except (PlanError, PlanFileNotFoundError):
        units, included = [], None
    scope = [u.stage_name for u in units if included is None or u.index in included]
    return plan_complete.run(workdir, plan_name, units=units, scope=scope, base=base, log_base=log_base)


def _audit_decisions(workdir: Path, plan_name: str, plan_file: str) -> plan_history.Audit | None:
    """The plan on disk after the run -- `main`'s, once the base is
    fast-forwarded -- audited against the decisions the operator
    authorized (`plan_history.audit()`)."""
    from reasona import plan_history

    try:
        final = _read_plan_file(plan_file)
    except PlanFileNotFoundError:
        return None
    return plan_history.audit(workdir, plan_name, "run-plan-end", final)


def _cmd_stop(args: argparse.Namespace) -> int:
    """Requests (or cancels) a graceful stop of a `run-plan` that may
    currently be running against this same plan -- see `ledger.
    request_stop()`'s own module comment for the mechanism. Does not touch
    any process directly; it only leaves a marker every one of `run_plan()`'s
    own cycle-boundary checks reads fresh, so this exits immediately whether
    or not anything is actually running right now.

    `--after-pr`, when given, is validated HERE -- against the plan document
    itself, the same `resolve_plan_units()`/`order_units()`/`orchestrate.
    resolve_named_pr_closure()` pipeline `--until-pr` uses -- before any
    marker is written, so an unknown index or an incomplete branch is
    rejected at this command's own exit code rather than reaching a running
    process as a marker it cannot make sense of. `--until-pr` stays the
    right choice for bounding a run from before it starts (no race: decided
    inside `run_plan()`'s own process, before the first unit is even
    dispatched); this is `--until-pr`'s live counterpart, for a run already
    going (or not yet told) that a caller now wants to bound after the
    fact.
    """
    from reasona import ledger, orchestrate
    from reasona.plan_compile import PlanError

    if not Path(args.plan_file).is_file():
        print(f"reasona: plan file not found: {args.plan_file}", file=sys.stderr)
        return 1
    workdir = _workdir(args)
    plan_name = Path(args.plan_file).stem
    if args.clear:
        ledger.clear_stop(workdir, plan_name)
        print(f"reasona: cleared any pending stop request for {plan_name!r}")
        return 0

    targets: list[str] | None = None
    if args.after_pr:
        targets = [p.strip() for p in args.after_pr.split(",") if p.strip()]
        plan_text = Path(args.plan_file).read_text(encoding="utf-8")
        units = orchestrate.order_units(orchestrate.resolve_plan_units(plan_text, workdir))
        try:
            orchestrate.resolve_named_pr_closure(units, targets, flag_name="--after-pr")
        except PlanError as exc:
            print(f"reasona: {exc}", file=sys.stderr)
            return 1

    mode = ledger.StopMode.DRAIN if args.drain else ledger.StopMode.NOW
    ledger.request_stop(workdir, plan_name, reason=args.reason, targets=targets, mode=mode)
    if args.drain:
        print(
            f"reasona: stop --drain requested for {plan_name!r} -- units already started "
            "finish, no other unit starts; honored at the next unit boundary a running "
            "(or future) run-plan checks"
        )
    elif targets:
        print(
            f"reasona: stop --after-pr {targets} requested for {plan_name!r} -- units "
            "outside that closure will not start; honored at the next unit boundary a "
            "running (or future) run-plan checks, not immediately"
        )
    else:
        print(
            f"reasona: stop requested for {plan_name!r} -- honored at the next "
            "cycle/unit boundary a running (or future) run-plan checks, not immediately"
        )
    return 0


def _detect_dashboard_mode(plan_text: str, workdir: Path) -> str:
    """`--mode auto`'s own detector: `run-plan`'s own `p_run` help text
    calls its `plan_file` "manifest form" -- i.e. it declares its PR units
    in `pr_units:` YAML frontmatter (`parse_manifest_units()`). A
    `refine-plan` DRAFT document -- authored before any of that exists yet
    -- has none, since producing that frontmatter (via `compile-plan`,
    downstream of a converged `refine-plan` run) is the whole point of the
    loop. `workdir` is unused here (both parsers are pure text parses) but
    kept for symmetry with `resolve_plan_units()`'s own signature and in
    case a future signal needs it.
    """
    from reasona.plan_compile import parse_manifest_units

    units, errors = parse_manifest_units(plan_text)
    return "run-plan" if units and not errors else "refine-plan"


def _cmd_dashboard(args: argparse.Namespace) -> int:
    from reasona.dashboard_server import run_dashboard

    workdir = _workdir(args)
    try:
        plan_text = _read_plan_file(args.plan_file)
    except PlanFileNotFoundError as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    plan_name = Path(args.plan_file).stem
    mode = args.mode
    if mode == "auto":
        mode = _detect_dashboard_mode(plan_text, workdir)
    run_dashboard(
        workdir, plan_name, plan_text,
        host=args.host, port=args.port, open_browser=not args.no_open, mode=mode,
    )
    return 0


def _cmd_ship_gate(args: argparse.Namespace) -> int:
    from reasona import ship_gate

    decision = ship_gate.evaluate(
        _workdir(args), args.stage, plan_name=args.plan,
        cycle_verdict=args.cycle_verdict, record=not args.no_record,
        reuse=ship_gate.AcceptanceReuse.NONE,
    )
    print(decision.render(), file=sys.stderr)
    return 0 if decision.passed else 1


def _cmd_cycles_report(args: argparse.Namespace) -> int:
    from reasona import cycles_query

    print(cycles_query.render(_workdir(args), include_effective=args.effective))
    return 0


def _cmd_calibrate_report(args: argparse.Namespace) -> int:
    """`calibrate-report` -- how noisy run-plan's teardown reports are on
    this repository's finished plans. See `reasona.report_calibration`."""
    from reasona import report_calibration

    print(report_calibration.render(report_calibration.calibrate(_workdir(args), plans_dir=args.plans)))
    return 0


def _cmd_refine_plan(args: argparse.Namespace) -> int:
    """`refine-plan` -- the former standalone `reasona-plan run`, merged into
    this CLI. See `reasona.plan.orchestrate.run()`'s own docstring for
    the dev<->review(s)<->final-audit convergence loop this drives."""
    from reasona import config_file, console, run_lock
    from reasona.plan import orchestrate as plan_orchestrate, report as plan_report

    _pin_limit_flags(args, config_file.REFINE_PLAN)
    _pin_option_flags(args, config_file.REFINE_PLAN)
    workdir = _workdir(args)
    opts = _resolved_options(args, config_file.REFINE_PLAN, workdir)
    console.set_enabled(not opts["quiet"])
    plan_path = Path(args.plan_file)
    try:
        with run_lock.acquire(workdir, plan_path.stem, "refine-plan"):
            console.set_log_file(plan_orchestrate.paths_for(plan_path, workdir).rundir / console.RUN_LOG)
            _report_applied(args)
            if plan_path.is_file():
                # A missing plan_file is a graceful ABORT inside
                # `plan_orchestrate.run()` itself (`plan_path_check.
                # is_file()`) -- read it here only when it exists, so this
                # dashboard convenience never turns that into an unhandled
                # FileNotFoundError instead.
                _maybe_start_dashboard(args, workdir, plan_path.stem, plan_path.read_text(encoding="utf-8"), mode="refine-plan", host=opts["dashboard_host"], port=opts["dashboard_port"])
            result = plan_orchestrate.run(
                args.plan_file, workdir=workdir,
                dev_flag=args.dev, review_flags=args.review, final_audit_flag=args.final_audit,
                max_cycles=args.max_cycles, restart=args.restart, profile_flag=args.profile,
            )
            console.summary(plan_report.render(result))
            console.summary_record({
                "command": "refine-plan", "plan": plan_path.stem,
                "outcome": result.outcome, "cycles": result.cycles, "reason": result.reason,
                "decisions": result.decision_audit.as_record() if result.decision_audit else None,
            })
    except run_lock.LockHeld as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    finally:
        console.set_log_file(None)
    return 0 if result.passed else 1


def _cmd_make_prd(args: argparse.Namespace) -> int:
    """`make-prd` -- an existing free-form PRD rewritten into the strict
    plan format. See `reasona.plan.make_prd`'s own docstring."""
    from reasona.plan import make_prd

    result = make_prd.run(
        args.source, workdir=_workdir(args), out_dir=args.out, scope=args.scope, dev_flag=args.dev,
        profile_flag=args.profile,
    )
    print(result.render(), file=sys.stderr)
    return 0 if result.passed else 1


def _cmd_ship_plan(args: argparse.Namespace) -> int:
    """`ship-plan` -- the equivalent of `run-plan`'s ship path, for a plan
    DOCUMENT rather than a code unit: preflight -> issue -> PR -> gh-review
    -> squash-merge. See `reasona.ship_plan.run_ship_plan()`'s own
    docstring for why this is a new driver rather than `gh_pr.run_gh_pr()`
    called with a different unit."""
    from reasona import config_file, console, ledger, run_lock, ship_plan
    from reasona.model_config import resolve_all

    _pin_limit_flags(args, config_file.SHIP_PLAN)
    _pin_option_flags(args, config_file.SHIP_PLAN)
    workdir = _workdir(args)
    opts = _resolved_options(args, config_file.SHIP_PLAN, workdir)
    # `_workdir()` always returns an absolute path; `args.plan_file` does
    # not get the same treatment by default. `ship_plan.run_ship_plan()`
    # requires its `plan_file` to name the same file `preflight()` reads and
    # `_ship_set_path()` normalizes (see both of their own docstrings) --
    # a relative `plan_file` only does that while the process CWD is
    # `workdir`. Resolved against `workdir` here, absolutely, so a
    # `--workdir` pointing elsewhere than CWD cannot silently read (or fail
    # to find) the wrong file -- the same incident class `_read_plan_file()`'s
    # own docstring names for `compile-plan`.
    plan_file = args.plan_file
    if not Path(plan_file).is_absolute():
        plan_file = str((workdir / plan_file).resolve())
    resolved = resolve_all(workdir=workdir, flags={"dev": args.dev} if args.dev else {})
    plan_name = Path(plan_file).stem
    try:
        with run_lock.acquire(workdir, plan_name, "ship-plan"):
            # In ship-plan's own stage directory, beside its ledger, so a
            # run-plan of the same plan never writes the same `run.log`.
            console.set_log_file(ledger.unit_dir(workdir, plan_name, ship_plan.STAGE_NAME) / console.RUN_LOG)
            _report_applied(args)
            result = ship_plan.run_ship_plan(
                plan_file=plan_file, workdir=workdir, base=opts["base"],
                merge=not opts["no_merge"], gh_review_max_wait_seconds=args.gh_review_max_wait,
                resolved=resolved, restart=args.restart,
            )
            console.summary(result.render())
            console.summary_record({
                "command": "ship-plan", "plan": plan_name, "passed": result.passed, "reason": result.reason,
                "pr_url": result.pr_url, "merged": result.merged, "merge_sha": result.merge_sha,
            })
    except run_lock.LockHeld as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    finally:
        console.set_log_file(None)
    return 0 if result.passed else 1


#: Shown verbatim on `reasona --help` -- every role-model env var this
#: project reads, in one place, since each subcommand's own `--help` only
#: names the ones relevant to it. Priority for all of them is the same
#: chain: flag > env var > project `.reasona/reasona.yml` > global
#: `~/.reasona/reasona.yml` > hardcoded default (`README.md`'s own
#: "Model spec grammar" section explains the `agent[:model[:effort]]`
#: shape every one of these values, the flags, and the config file entries
#: share).
_ENV_VAR_EPILOG = """\
Environment variables (model override, by command):

  run-plan / ship-plan (REASONA_DEV_*_MODEL -- ship-plan reads `dev` only):
    REASONA_DEV_DEV_MODEL             REASONA_DEV_COMPLIANCE_MODEL
    REASONA_DEV_REVIEW_MODEL          REASONA_DEV_FINAL_AUDIT_MODEL
    REASONA_DEV_RECHECK_MODEL         REASONA_DEV_DEV_ESCALATION_MODEL
    REASONA_DEV_BUGBOT_MODEL

  refine-plan (REASONA_PLAN_*_MODEL):
    REASONA_PLAN_DEV_MODEL
    REASONA_PLAN_REVIEW_MODEL         (comma-separated -- one entry per reviewer)
    REASONA_PLAN_FINAL_AUDIT_MODEL

Each value is `agent[:model[:effort]]` (see README.md's "Model spec
grammar").

Environment variables (prompt profile, by command):

  REASONA_DEV_PROFILE               run-plan   (`dev-profile:`)
  REASONA_PLAN_PROFILE              refine-plan / make-prd   (`plan-profile:`)

Environment variables (caps and timeouts, by command):

  REASONA_RUN_PLAN_<KEY>            e.g. REASONA_RUN_PLAN_REVIEW_CYCLES
  REASONA_REFINE_PLAN_<KEY>         e.g. REASONA_REFINE_PLAN_CYCLES
  REASONA_SHIP_PLAN_<KEY>           e.g. REASONA_SHIP_PLAN_GH_REVIEW_MAX_WAIT_S

<KEY> is one of that command's own reasona.yml keys, uppercased -- the two
spellings always correspond. `run_plan:`/`refine_plan:`/`ship_plan:` in
reasona.yml hold the same keys; see README.md's "Caps and timeouts" for
the full list.

Every one of those keys also has a flag on its own subcommand, spelled
like the key -- `--review-cycles`, `--ci-full-timeout-s`,
`--inconclusive-attempts`. Two keep an older name rather than gaining a
second spelling: refine_plan.cycles is `--max-cycles`, and
gh_review_max_wait_s is `--gh-review-max-wait`.

Priority, for every setting above: --flag > env var >
project .reasona/reasona.yml > global ~/.reasona/reasona.yml > default.
The two file layers are re-read live, at every cycle/poll/dispatch; a flag
or env var is fixed for the life of the process and so pins that one run.
"""


def build_parser() -> argparse.ArgumentParser:
    from reasona.config_file import (
        REFINE_PLAN, REFINE_PLAN_DEFAULTS, RUN_PLAN, RUN_PLAN_DEFAULTS, SHIP_PLAN,
    )

    parser = argparse.ArgumentParser(
        prog="reasona", epilog=_ENV_VAR_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action=_VersionAction)
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("compile-plan", help="Parse and validate a plan document, writing its acceptance criteria")
    p_plan.add_argument("plan_file", help="Path to the plan document")
    p_plan.add_argument(
        "-o", "--out", default=None,
        help="Optional path to dump the parsed PR units (index/title/depends_on/files/profile) as YAML",
    )
    p_plan.add_argument("--plan-name", default=None)
    p_plan.add_argument("--description", default=None)
    p_plan.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    _add_role_flags(p_plan, _ROLE_FLAGS)
    _add_profile_map_flag(p_plan)
    p_plan.set_defaults(func=_cmd_compile_plan)

    p_accept = sub.add_parser(
        "acceptance",
        help="Run a PR unit's acceptance criteria (pre-merge gate)",
    )
    p_accept.add_argument(
        "criteria_file",
        help="Path to .reasona/acceptance-<stage>.json, written by compile-plan",
    )
    p_accept.add_argument("--workdir", default=None, help="Directory to run criteria in, resolved to an absolute path (default: cwd)")
    p_accept.set_defaults(func=_cmd_acceptance, applies_env=True)

    p_prompts = sub.add_parser(
        "prompts",
        help="List prompt profiles visible from here (project layer then global layer)",
    )
    p_prompts.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_prompts.add_argument(
        "--show", default=None, metavar="ROLE",
        help=(
            "Print the prompt ROLE would be given instead of listing profiles -- "
            "redirect it to .reasona/prompts/<profile>/<ROLE>.md to start an override."
        ),
    )
    p_prompts.add_argument(
        "--profile", default=None, metavar="NAME",
        help="With --show: the profile to read (default: REASONA_DEV_PROFILE, then `dev-profile:`, then python-dev).",
    )
    p_prompts.set_defaults(func=_cmd_prompts)

    p_run = sub.add_parser(
        "run-plan",
        help="Run every PR unit through review -> scan -> ship, in dependency order",
    )
    p_run.add_argument("plan_file", help="Path to the plan document (manifest form)")
    p_run.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_run.add_argument(
        "--gh-review-max-wait", type=int, default=None, dest="gh_review_max_wait",
        metavar="SECONDS",
        help=(
            "Stall budget for gh-review's CI/bot-watch loop per unit "
            "(not under --no-ship) -- resets on any progress (a changed signal, a "
            "pushed fix), never a cumulative total. This is wait "
            "time for GitHub's own workflows to finish, not a dev-fix "
            "attempt count -- see cycle_gate.GH_REVIEW_MAX_CYCLE for that "
            "bound. Omitted, every poll reads run_plan.gh_review_max_wait_s "
            f"from .reasona/reasona.yml ({RUN_PLAN_DEFAULTS['gh_review_max_wait_s']}s by "
            "default), so raising it rescues a watch already stalled; given, "
            "this value is pinned for the whole run."
        ),
    )
    p_run.add_argument(
        "--skip-dev", action="store_true",
        help=(
            "Force-skip compiling and dispatching cycle-0, regardless of the ledger. "
            "Rarely needed -- a plan whose cycle-0 already ran skips it automatically "
            "on the next run-plan call (see the ledger note below); this is for the "
            "case the ledger doesn't know about, e.g. cycle-0 was run by hand."
        ),
    )
    p_run.add_argument(
        "--restart", action="store_true",
        help=(
            "Develop every unit that has NOT already shipped again from scratch. For each "
            "of them this DISCARDS, irreversibly: its open PR on GitHub (closed, branch "
            "deleted), its local worktree and branch, and its ledger "
            "(.reasona/log/dev/<plan>/<stage>/ledger.json) -- including a worktree left "
            "behind as the evidence of a failure. A unit whose PR cannot be closed is left "
            "untouched instead. A shipped unit is not touched at all, and the run that "
            "follows still skips anything GitHub shows as merged. Per-dispatch logs are "
            "rotated to .prev<N>, never deleted. Scoped by --until-pr when given. Use when "
            "the plan itself changed since the last run, not for a plain retry after an "
            "interruption -- a plain re-run of the same command already resumes "
            "automatically."
        ),
    )
    p_run.add_argument(
        "--until-pr", default=None, metavar="INDEX[,INDEX...]",
        help=(
            "Stop after these PR unit(s) ship (each is included, along with "
            "everything it depends on); anything else is dropped from this run "
            "entirely -- not attempted, not reported. A plan whose units fork into "
            "independent branches needs one index per branch you want built -- "
            "naming only one and leaving a branch it shares a depends_on path with "
            "un-named is an error, not a guess. Where to resume needs no flag of "
            "its own: a plain re-run always picks up at the first not-yet-shipped "
            "unit, checking both the ledger and GitHub's actual merged PRs."
        ),
    )
    p_run.add_argument(
        "--accept-plan-change", default=None, metavar="INDEX[,INDEX...]",
        help=(
            "Resolve a hold from docs/plans/07-contract-gate.md PR 3 by accepting the plan-contract "
            "change PR <INDEX>'s own branch made: the held text becomes that unit's authoritative "
            "contract for THIS run (Items, files:, depends_on and acceptance all read from the "
            "accepted text, not the startup plan), the unit is reviewed again, and this run executes "
            "ONLY the named unit(s) -- every other not-yet-shipped unit settles stopped, picked up by "
            "a fresh re-run once the accepted unit(s) merge. Not a standing acceptance -- a plain "
            "re-run of a unit still held is held again. Refused at startup (before any dispatch) "
            "unless the unit is actually held, or when the held blob cannot be read, its text "
            "fails to parse or validate, or carries no unit at that index; a unit's hold may be "
            "accepted or rejected, never both, in the same run."
        ),
    )
    p_run.add_argument(
        "--reject-plan-change", default=None, metavar="INDEX[,INDEX...]",
        help=(
            "Resolve a hold from docs/plans/07-contract-gate.md PR 3 by rejecting the plan-contract "
            "change: the plan document in PR <INDEX>'s own worktree is restored to the merge base, "
            "committed, and the hold cleared -- then the unit is reviewed again before it resumes. "
            "Unlike accepting, this does not restrict the rest of the run. Refused at startup unless "
            "the unit is actually held, or when its worktree is gone (nothing left to restore in)."
        ),
    )
    _add_role_flags(p_run, _ROLE_FLAGS)
    _add_dashboard_flags(p_run)
    _add_option_flags(p_run, RUN_PLAN)
    _add_ci_flags(p_run)
    _add_profile_map_flag(p_run)
    _add_limit_flags(p_run, RUN_PLAN)
    p_run.set_defaults(func=_cmd_run_plan, announce_build=True, applies_env=True)

    p_stop = sub.add_parser(
        "stop",
        help="Request a running run-plan to stop gracefully at its next cycle/unit boundary",
    )
    p_stop.add_argument("plan_file", help="Path to the same plan document run-plan was given")
    p_stop.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_stop.add_argument(
        "--reason", default=None,
        help="Recorded alongside the request (visible in the run's own logs); purely informational",
    )
    stop_scope = p_stop.add_mutually_exclusive_group()
    stop_scope.add_argument(
        "--after-pr", default=None, metavar="INDEX[,INDEX...]",
        help=(
            "Let these PR unit(s) (and everything they depend on) finish normally; only "
            "units OUTSIDE that closure are stopped from starting. Validated against the "
            "plan document now, the same way --until-pr is -- an unknown index or a "
            "branch left half-named is rejected here, before anything is written. Omit "
            "for an unconditional stop: every loop's own next cycle, not just the unit "
            "boundary this scopes to."
        ),
    )
    stop_scope.add_argument(
        "--drain", action="store_true",
        help=(
            "Let every unit already started run to the end, ship stage included, and "
            "start no other. Unlike --after-pr it names no unit, so no branch of a fork "
            "has to be listed."
        ),
    )
    p_stop.add_argument(
        "--clear", action="store_true",
        help="Cancel a pending stop request instead of making one",
    )
    p_stop.set_defaults(func=_cmd_stop)

    p_dashboard = sub.add_parser(
        "dashboard",
        help="Serve a live graph of a plan run's PR units in a browser",
    )
    p_dashboard.add_argument("plan_file", help="Path to the plan document -- either a run-plan manifest or a refine-plan DRAFT")
    p_dashboard.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_dashboard.add_argument("--host", default="127.0.0.1")
    p_dashboard.add_argument("--port", type=int, default=8765)
    p_dashboard.add_argument(
        "--mode", choices=["auto", "run-plan", "refine-plan"], default="auto",
        help=(
            "Which run this plan_file belongs to: run-plan's PR-unit graph "
            "(.reasona/log/dev/<plan>/) or refine-plan's single dev<->review "
            "convergence loop (.reasona/log/plan/<plan>/). 'auto' (default) "
            "detects by whether plan_file itself resolves any PR units."
        ),
    )
    p_dashboard.add_argument(
        "--no-open", action="store_true",
        help="Do not auto-open the browser -- just print the URL and serve.",
    )
    p_dashboard.set_defaults(func=_cmd_dashboard)

    p_ship = sub.add_parser(
        "ship-gate",
        help="The composed pre-merge verdict: review AND acceptance AND structure",
    )
    p_ship.add_argument("stage", help="Stage name, e.g. pr-1")
    p_ship.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_ship.add_argument(
        "--plan", default=None,
        help="Plan name (the plan document's stem) -- names the run directory the unit's "
             "acceptance criteria were written to. Omitted = no criteria are read.",
    )
    p_ship.add_argument(
        "--cycle-verdict", default=None,
        help="The review/scan verdict from pr_cycle (PASS/PASS_WITH_NOTES/FAIL). Omitted = not asserted.",
    )
    p_ship.add_argument(
        "--no-record", action="store_true",
        help="Do not append to cycles.jsonl (dry run / re-evaluation)",
    )
    p_ship.set_defaults(func=_cmd_ship_gate, applies_env=True)

    p_report = sub.add_parser(
        "cycles-report",
        help="Attribution, budget, and acceptance-coverage queries over cycles.jsonl",
    )
    p_report.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_report.add_argument(
        "--effective", action="store_true",
        help="Also report the APPROXIMATE 'file touched again within 7d' proxy (base-rate caveat applies)",
    )
    p_report.set_defaults(func=_cmd_cycles_report)

    p_calibrate = sub.add_parser(
        "calibrate-report",
        help="Measure how noisy run-plan's completeness and scope reports are on this repo's finished plans",
    )
    p_calibrate.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_calibrate.add_argument("--plans", default="docs/plans", metavar="DIR", help="Plans directory, relative to --workdir (default: docs/plans)")
    p_calibrate.set_defaults(func=_cmd_calibrate_report)

    p_refine_plan = sub.add_parser(
        "refine-plan",
        help="Author/converge a plan document (dev<->review(s)<->final-audit loop) -- the former `reasona-plan run`",
    )
    p_refine_plan.add_argument("plan_file", help="Path to the DRAFT plan document (.md)")
    p_refine_plan.add_argument("--workdir", default=None, help="Target repo the plan reconciles against (default: cwd)")
    p_refine_plan.add_argument(
        "--dev", default=None, metavar="MODEL",
        help="Highest priority -- overrides REASONA_PLAN_DEV_MODEL and config file.",
    )
    p_refine_plan.add_argument(
        "--review", action="append", default=None, metavar="MODEL",
        help="Repeatable -- each adds one independent reviewer. Highest priority -- "
             "overrides REASONA_PLAN_REVIEW_MODEL (comma-separated list) and config file.",
    )
    p_refine_plan.add_argument(
        "--final-audit", dest="final_audit", default=None, metavar="MODEL",
        help="Highest priority -- overrides REASONA_PLAN_FINAL_AUDIT_MODEL and config file.",
    )
    _add_plan_profile_flag(p_refine_plan)
    p_refine_plan.add_argument(
        "--max-cycles", dest="max_cycles", type=int, default=None, metavar="N",
        help=(
            "Cap on the dev<->review convergence loop. Omitted, every cycle "
            "reads refine_plan.cycles from .reasona/reasona.yml "
            f"({REFINE_PLAN_DEFAULTS['cycles']} by default), so "
            "raising it keeps a converging run going instead of only the "
            "next one; given, this value is pinned for the whole run."
        ),
    )
    p_refine_plan.add_argument(
        "--restart", action="store_true",
        help="Clear state.json/cycles.jsonl/draft.orig.md and start over.",
    )
    _add_dashboard_flags(p_refine_plan)
    _add_option_flags(p_refine_plan, REFINE_PLAN)
    _add_limit_flags(p_refine_plan, REFINE_PLAN)
    p_refine_plan.set_defaults(func=_cmd_refine_plan, announce_build=True, applies_env=True)

    p_make_prd = sub.add_parser(
        "make-prd",
        help="Rewrite an existing free-form PRD, already split into PRs, into the strict plan format",
    )
    p_make_prd.add_argument("source", help="The free-form PRD to reformat (never edited)")
    p_make_prd.add_argument("--out", default=None, metavar="DIR", help="Directory the reformatted plan lands in (default: cwd)")
    p_make_prd.add_argument("--scope", default=None, metavar="FOCUS", help="Reformat only this slice of the source")
    p_make_prd.add_argument("--workdir", default=None, help="Target repo whose conventions the plan follows (default: cwd)")
    p_make_prd.add_argument(
        "--dev", default=None, metavar="MODEL",
        help="Highest priority -- overrides REASONA_PLAN_DEV_MODEL and config file.",
    )
    _add_plan_profile_flag(p_make_prd)
    p_make_prd.set_defaults(func=_cmd_make_prd, announce_build=True, applies_env=True)

    p_ship_plan = sub.add_parser(
        "ship-plan",
        help="Ship a converged plan document to a merged PR -- the step after refine-plan",
    )
    p_ship_plan.add_argument("plan_file", help="Path to the plan document under docs/plans/")
    p_ship_plan.add_argument("--workdir", default=None, help="Target repository root, resolved to an absolute path (default: cwd)")
    p_ship_plan.add_argument(
        "--gh-review-max-wait", type=int, default=None, dest="gh_review_max_wait", metavar="SECONDS",
        help="Stall budget for gh-review's CI/bot-watch loop, same meaning as run-plan's own flag -- "
             "omitted, it tracks ship_plan.gh_review_max_wait_s live.",
    )
    p_ship_plan.add_argument(
        "--dev", default=None, metavar="MODEL",
        help="Model for the fix-role dispatch gh-review's watch loop uses when it finds something to fix "
             "([key: fix-role]: dispatched as the `doc` kind). Highest priority -- overrides "
             "REASONA_DEV_DEV_MODEL and config file.",
    )
    p_ship_plan.add_argument(
        "--restart", action="store_true",
        help=(
            "Drop this document's ship ledger and start over -- a fresh issue, "
            "branch and PR. Use it when the recorded PR no longer exists or was "
            "closed. Also tears the ship worktree down and deletes its local "
            "branch unconditionally, discarding any unpushed commit sitting "
            "there. Nothing on GitHub is touched: whatever the ledger pointed at "
            "stays where it is."
        ),
    )
    _add_option_flags(p_ship_plan, SHIP_PLAN)
    _add_limit_flags(p_ship_plan, SHIP_PLAN)
    p_ship_plan.set_defaults(func=_cmd_ship_plan, announce_build=True, applies_env=True)

    return parser


def _apply_env(args: argparse.Namespace) -> str:
    """Set `env:` in this process's environment, before the command reads
    any of it, so every agent, gate, hook and `git`/`gh` call inherits it.
    Returns the `run.log` line naming what changed, or `""`.

    Names only: a value may be a secret, and the log is kept.

    Only for a command that starts processes (`applies_env`): one that
    starts none needs no variable, and `stop` must work while `env:` is
    being edited."""
    from reasona import config_file

    if not getattr(args, "applies_env", False):
        return ""
    workdir = _workdir(args)
    env = config_file.resolve_env(config_file.load_project(workdir), config_file.load_global())

    for name, value in env.items():
        if value is None:
            os.environ.pop(name, None)
            continue
        os.environ[name] = value

    parts = []
    set_names = [name for name, value in env.items() if value is not None]
    unset_names = [name for name, value in env.items() if value is None]
    if set_names:
        parts.append("set " + ", ".join(set_names))
    if unset_names:
        parts.append("unset " + ", ".join(unset_names))
    return f"env: {'; '.join(parts)}" if parts else ""


def _apply_read_only_paths(args: argparse.Namespace) -> str:
    """Let every role read `read_only_paths:` outside its worktree. Returns
    the `run.log` line naming them, or `""`.

    Set on every call, empty when none apply, so an earlier `main()` in the
    same process leaves nothing behind. Only for a command that starts
    processes (`applies_env`), for `_apply_env()`'s reason."""
    from reasona import config_file, role_preamble

    paths: tuple[str, ...] = ()
    if getattr(args, "applies_env", False):
        workdir = _workdir(args)
        paths = config_file.resolve_read_only_paths(
            config_file.load_project(workdir), config_file.load_global(), workdir,
        )
    role_preamble.allow_reads(paths)
    return f"read_only_paths: {', '.join(paths)}" if paths else ""


def _report_applied(args: argparse.Namespace) -> None:
    """What `main()` applied from `reasona.yml`, as the first lines of the
    run's own log."""
    from reasona import console

    for line in getattr(args, "applied_lines", ()):
        console.report("reasona", line)


class _VersionAction(argparse.Action):
    """`--version`: the version and the commit this build came from."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, help="Print reasona's version and the commit it was built from")

    def __call__(self, parser, namespace, values, option_string=None):
        from reasona import build_info

        print(build_info.describe())
        parser.exit()


def main(argv: list[str] | None = None) -> int:
    import threading

    from reasona import build_info, config_file, console
    from reasona.agent import runner

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        lines = (_apply_env(args), _apply_read_only_paths(args))
    except config_file.ConfigError as exc:
        print(f"reasona: {exc}", file=sys.stderr)
        return 1
    args.applied_lines = [line for line in lines if line]

    # Agents run in sessions of their own, beyond any signal to this one.
    if threading.current_thread() is threading.main_thread():
        runner.reap_on_stop()
    if getattr(args, "announce_build", False):
        console.report("reasona", build_info.describe())
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
