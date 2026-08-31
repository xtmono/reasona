"""One git worktree per PR unit, created before that unit's cycle-0 and
reused through review -> scan -> final phase -> gh-pr -> gh-review ->
squash-merge.

**Why this exists.** Cycle-0 used to be dispatched for a WHOLE plan in one
`legacy run` call (`cli.py`, before this module), and the former framework's own
merge-back landed every unit's commits on the SAME branch, sequentially, in
`workdir`. By the time unit 2's review started, unit 1's (and unit 3's)
commits were already mixed into that one branch's history -- there was no
way to open a unit-scoped PR without commit surgery. `docs/ARCHITECTURE.md`
§3.11 has the full account of how this was found.

**Fix: each unit gets its own worktree, from before cycle-0 even runs.**
`orchestrate.py` calls `ensure_unit_worktree()` once per unit, dispatches
that unit's cycle-0 into it (`plan_compile.compile_plan_units(...,
only_index=...)`, then `reasona.agent.dispatch` runs it directly), then
runs review/scan/final-phase/gh-pr/gh-review against that same checkout.
Nothing else in this pipeline shares it with another unit, so there is
nothing left to interleave.

**Branch naming is unit-based, not issue-based, on purpose.** `/gh-pr`
(`~/repository/target-dev-plugins/plugins/dev/skills/gh-pr/SKILL.md` §6) names
its branch `issue/<N>-<slug>` because it can be invoked as a standalone
skill against whatever the caller already has checked out, so it has to
create its OWN branch from scratch. reasona never calls its gh-pr port
standalone -- it is always the tail of a pipeline that already created this
unit's worktree -- so there is no issue number yet when the worktree is
created (the issue is a `gh-pr`-stage artifact). The worktree/branch is
named by the PR unit itself; `gh_pr.py` renames it in place
(`git branch -m`) once the issue exists, the same "on a feature/temp
branch: rename" path `/gh-pr` itself takes when it is not sitting on base.

**`reasona.yaml` and the prompt profile need to exist in the worktree too
-- `_sync_reasona_config()` below closes this.** Cycle-0 and every dispatch
after it (review, scan, final-audit, sync-fix) all run with
`workdir=<worktree>` (`orchestrate._process_unit()`), and `config_file.
load_project()`/`prompt_profile.resolve_prompt()` both resolve their
project-local layer relative to WHATEVER `workdir` they are called with --
never the top-level repo automatically. `.reasona/` is gitignored in every
target repo (`docs/INSTALL.md` §4), so a fresh `git worktree add` -- which
only checks out git-TRACKED content -- never carries a project-local
`reasona.yaml`/`prompts/` across into the new worktree on its own.
`_sync_reasona_config()` copies these two from the top-level `workdir` into
the worktree, every call (not just on first creation -- a resumed run
against an already-existing worktree gets the CURRENT top-level config
too). Nothing is copied if the top-level `workdir` has neither -- an
operator relying purely on the global `~/.reasona/` layer needs nothing
copied, since `config_file`/`prompt_profile` both fall back to the SAME
global paths regardless of which worktree they run in. (Until PR 9,
docs/plans/01-native-agent-provider.md, a third entry --
`legacy-template.yaml`, plus a call to `legacy_config.
ensure_legacy_yaml()` at the end of this function -- kept `.legacy/
legacy.yaml` seeded in every worktree too; nothing dispatched through
`reasona.agent.dispatch` reads that file, so both are gone.)

**`make-plan` gets a worktree of its own too, and it is NOT a unit
worktree.** `ensure_run_worktree()`/`remove_run_worktree()` below are a
sibling pair over the same shared internals (`_create_worktree_or_raise()`,
`_remove_worktree()`), keyed by plan name alone because `make-plan` has no
PR units to key a stage on. See `ensure_run_worktree()`'s own docstring for
why its path and branch both carry a fixed `_run` segment rather than
stopping at the plan name.
"""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

from reasona import _shell

# `orchestrate._run_units_concurrently()` dispatches same-wave PR units onto
# threads of ONE process (a `ThreadPoolExecutor`), not separate processes --
# so a single `threading.Lock` is enough to serialize `git worktree add`
# across them. Needed because `git worktree add` writes a lock file over
# `.git/config` itself to register the new worktree; two calls landing at
# the same instant collide on THAT lock and fail outright (`could not lock
# config file .git/config: File exists`) rather than one waiting for the
# other, observed with `--job 4` on a 4-wide wave: 3 of 4 units failed this
# way and their branches (`git worktree add -b` creates the branch before
# the config-lock step) were left behind with no worktree to match.
_WORKTREE_ADD_LOCK = threading.Lock()

# The project-local config `config_file.load_project()`/
# `prompt_profile.resolve_prompt()` each look for relative to whatever
# `workdir` they are called with -- copied into every unit worktree so
# those lookups succeed there too, not just at the top level.
_REASONA_CONFIG_ENTRIES: tuple[str, ...] = (
    "reasona.yaml",
    "prompts",
)


def unit_worktree_path(workdir: str | Path, plan_name: str, stage_name: str) -> Path:
    return Path(workdir) / ".worktrees" / plan_name / stage_name


def unit_branch_name(plan_name: str, stage_name: str) -> str:
    return f"reasona/{plan_name}/{stage_name}"


def _sync_reasona_config(workdir: Path, path: Path) -> None:
    """Copy the project-local `.reasona/` config trio from `workdir` (the
    top-level repo) into `path` (a unit's own worktree), overwriting
    whatever is already there -- see this module's own docstring for why.
    Silently skips any entry missing at the source (an operator relying on
    the global `~/.reasona/` layer alone has nothing local to copy, and
    that is a supported, not a broken, configuration).
    """
    src_root = workdir / ".reasona"
    dst_root = path / ".reasona"
    for entry in _REASONA_CONFIG_ENTRIES:
        src = src_root / entry
        if not src.exists():
            continue
        dst = dst_root / entry
        if src.is_dir():
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)


def discard_synced_config(path: Path) -> None:
    """Undo whatever `_sync_reasona_config()` last wrote into `path` (a
    unit's own worktree) that git still sees as an uncommitted change to a
    TRACKED path -- called by `final_phase.sync_main()` right before its
    own `git merge origin/main`, which git refuses outright the moment a
    tracked file the merge would touch carries a local, uncommitted edit
    ("Your local changes ... would be overwritten by merge").

    A target repository is free to commit its own `.reasona/reasona.yaml`
    (this repository does, as a live example) rather than leaving it
    gitignored the way this module's own docstring otherwise assumes --
    and the sync above writes the top-level's CURRENT copy into every unit
    worktree on every dispatch, as a plain file write, never a commit. The
    moment that top-level file changes between when a unit's worktree was
    created and when its own `sync_main()` next runs, the synced copy
    becomes exactly the kind of uncommitted change to a tracked path that
    blocks the merge outright -- observed live merging `escalations: 2 ->
    3` into a plan already mid-flight (docs/plans/02-plan-document-ship.md
    PR 2).

    `git checkout -- <entry>` restores each entry to what THIS worktree's
    own branch has committed, discarding the synced copy -- never a
    problem for the entry ITSELF, since `_sync_reasona_config()` rewrites
    it again before the unit's very next dispatch regardless of what this
    function just restored it to; the merge that follows is the only
    caller that needs the tracked path clean for one moment. An entry
    that is untracked here (this repository's own `.reasona/prompts/` is
    gitignored even though `.reasona/reasona.yaml` is not) makes `git
    checkout` fail with nothing to discard -- exactly the case that never
    blocked the merge in the first place, so that failure is swallowed
    rather than surfaced.
    """
    for entry in _REASONA_CONFIG_ENTRIES:
        _shell.run(["git", "checkout", "--", f".reasona/{entry}"], path, timeout=30)


def _create_worktree_or_raise(workdir: Path, path: Path, branch: str, base: str, label: str) -> None:
    """Shared `git worktree add` + config sync used by both
    `ensure_unit_worktree()` and `ensure_run_worktree()`. `label` is only
    for the error message; it identifies which caller's request failed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # A fetch failure here is not fatal -- `base` may already be resolvable
    # locally (a plain branch name, not a remote-tracking ref), and the
    # worktree-add call below is the real, authoritative check. Skipped
    # entirely when `base` names no remote ref at all (no "/", e.g. `HEAD`
    # -- `ensure_run_worktree()`'s own default): nothing about a purely
    # local ref needs a remote's objects, and on a repo with an
    # authenticated remote this fetch alone can cost up to its own 180s
    # timeout, every `setup()` call, for a ref it was never going to use.
    if "/" in base:
        _shell.run(["git", "fetch", base.split("/", 1)[0]], workdir, timeout=180)
    with _WORKTREE_ADD_LOCK:
        code, out, err = _shell.run(
            ["git", "worktree", "add", "-b", branch, str(path), base], workdir, timeout=180,
        )
    if code != 0:
        # `path.parent.mkdir()` above may have just created directories that
        # a failed `worktree add` never populated -- clean those back up so
        # a rejected non-git/non-empty target is left exactly as it was.
        _cleanup_empty_ancestors(path.parent, workdir)
        raise RuntimeError(f"git worktree add failed for {label}: {(err or out).strip()[:300]}")
    _sync_reasona_config(workdir, path)


def _cleanup_empty_ancestors(start: Path, stop: Path) -> None:
    """Best-effort: remove directories `path.parent.mkdir(parents=True, ...)`
    may have just created, walking up from `start` while each is still
    empty, and never past `stop` (the target `workdir` itself). Stops the
    moment a directory is non-empty -- one that pre-existed (e.g. holds a
    sibling unit's worktree) is left alone.
    """
    current = start
    stop = stop.resolve()
    while current.resolve() != stop:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _remove_worktree(workdir: Path, path: Path, branch: str) -> None:
    """Shared teardown used by both `remove_unit_worktree()` and
    `remove_run_worktree()`."""
    _reap_worktree_processes(path)
    _shell.run(["git", "worktree", "remove", "--force", str(path)], workdir, timeout=60)
    _shell.run(["git", "branch", "-D", branch], workdir, timeout=30)


def ensure_unit_worktree(
    workdir: str | Path, plan_name: str, stage_name: str, *, base: str = "origin/main",
) -> tuple[Path, str]:
    """Create (or, on resume, reuse) this unit's dedicated worktree+branch.

    Returns `(worktree_path, branch_name)`. If the worktree directory
    already exists, it is assumed to be a valid worktree left by an earlier,
    interrupted run of this same unit and is reused as-is -- `git worktree
    add` would fail on an existing path anyway, and recreating it would
    throw away whatever cycle-0/review/fix work already landed there. The
    project-local `.reasona/` config is (re)synced into it either way, so a
    resumed run against an already-existing worktree picks up whatever the
    top-level repo's config currently is, not whatever it was when the
    worktree was first created.
    """
    workdir = Path(workdir)
    path = unit_worktree_path(workdir, plan_name, stage_name)
    branch = unit_branch_name(plan_name, stage_name)
    if path.is_dir():
        _sync_reasona_config(workdir, path)
        return path, branch

    _create_worktree_or_raise(workdir, path, branch, base, f"{stage_name!r}")
    return path, branch


def remove_unit_worktree(workdir: str | Path, plan_name: str, stage_name: str) -> None:
    """Best-effort cleanup after a unit has actually shipped (squash-merged).

    Never called for a failed/blocked unit -- that worktree is left in
    place as the evidence of what happened, for the operator to inspect.
    Failure here is logged by the caller if it wants to, not raised: a
    leftover worktree after a successful ship is a cleanup nit, not a
    correctness problem, and must never turn a real success into a
    reported failure.
    """
    workdir = Path(workdir)
    path = unit_worktree_path(workdir, plan_name, stage_name)
    if not path.is_dir():
        return
    # The branch may have been renamed since creation (`gh_pr.py` renames it
    # to `issue/<N>-<slug>` once the issue exists) -- read whatever it is
    # NOW from the worktree itself rather than assuming `unit_branch_name()`
    # still applies.
    _, branch_out, _ = _shell.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], path, timeout=30)
    branch = branch_out.strip() or unit_branch_name(plan_name, stage_name)
    _remove_worktree(workdir, path, branch)


def run_worktree_path(workdir: str | Path, plan_name: str) -> Path:
    return Path(workdir) / ".worktrees" / plan_name / "_run"


def run_branch_name(plan_name: str) -> str:
    return f"reasona/{plan_name}/_run"


def _is_own_worktree(path: Path) -> bool:
    """True only if `path` is itself the top level of a git worktree --
    each worktree's own `--show-toplevel` is its own directory, never the
    main repo's. Guards `ensure_run_worktree()`'s reuse branch against a
    plain directory left behind by something else at the same path -- e.g.
    `ensure_unit_worktree()`'s own `path.parent.mkdir(parents=True,
    exist_ok=True)` creating `.worktrees/<plan>` as an ordinary directory
    before this run's worktree ever existed under it. `path.is_dir()` alone
    cannot tell the two apart, and reusing the wrong one would hand back a
    path `git worktree list` never registered.
    """
    code, out, _ = _shell.run(["git", "rev-parse", "--show-toplevel"], path, timeout=30)
    if code != 0:
        return False
    try:
        return Path(out.strip()).resolve() == path.resolve()
    except OSError:
        return False


def ensure_run_worktree(
    workdir: str | Path, plan_name: str, *, base: str = "origin/main",
) -> tuple[Path, str]:
    """Create (or, on resume, reuse) a `make-plan` run's own worktree+branch.

    Sibling to `ensure_unit_worktree()` over shared internals
    (`_create_worktree_or_raise()`), not a call-through to it: `make-plan`
    has no PR units, so this is keyed by plan name alone. Its path and
    branch both carry a fixed, final `_run` segment that no unit's stage
    name can ever produce (`_stage_name()` always yields `pr-<index>`), so
    `.worktrees/<plan>/_run` is a SIBLING of `.worktrees/<plan>/pr-1`
    rather than that unit worktree's own parent directory, and
    `refs/heads/reasona/<plan>/_run` is a sibling ref path of
    `refs/heads/reasona/<plan>/pr-1` rather than a file sitting where a
    unit branch needs a directory. Git cannot represent a ref as both a
    file and a directory at once, so without that fixed segment a run and
    a unit sharing one plan name would deadlock each other's `git worktree
    add` with a ref-lock conflict, in whichever order they ran.

    An existing directory at the target path is reused only if it is
    itself a git worktree (`_is_own_worktree()`) -- otherwise it is
    something else's plain directory and reuse would silently hand back an
    unregistered path, so this raises instead. When it IS this run's own
    worktree, it is assumed to be an earlier, interrupted run of this same
    plan and reused as-is, with `.reasona/` resynced either way.
    """
    workdir = Path(workdir)
    path = run_worktree_path(workdir, plan_name)
    branch = run_branch_name(plan_name)
    if path.is_dir():
        if not _is_own_worktree(path):
            raise RuntimeError(
                f"{path} exists but is not a git worktree for plan {plan_name!r} -- "
                "refusing to reuse a directory this run did not create"
            )
        _sync_reasona_config(workdir, path)
        return path, branch

    _create_worktree_or_raise(workdir, path, branch, base, f"plan {plan_name!r}")
    return path, branch


def remove_run_worktree(workdir: str | Path, plan_name: str) -> None:
    """Best-effort cleanup after a `make-plan` run has finished, mirroring
    `remove_unit_worktree()` -- including reaping any process still running
    inside the worktree before it is removed out from under it. Unlike a
    unit branch, a run branch is never renamed by anything downstream, so
    this uses `run_branch_name()` directly rather than re-querying it from
    the worktree.
    """
    workdir = Path(workdir)
    path = run_worktree_path(workdir, plan_name)
    if not path.is_dir():
        return
    _remove_worktree(workdir, path, run_branch_name(plan_name))


def _reap_worktree_processes(path: Path) -> None:
    """Best-effort: kill anything still running inside this worktree before
    it is removed out from under it -- worker.md's post-merge cleanup
    (`pkill -9 -f "$worktree_path/"`), needed once a local CI command
    (`ci_gate.py`) can leave a build/test child process behind. Never
    raises; `git worktree remove --force` right after this is the real
    guarantee, this step only avoids handing a process a yanked cwd.

    The trailing `/` in the pattern is deliberate, not cosmetic: a bare
    path also matches a SIBLING worktree that shares it as a path prefix
    (`.worktrees/pr-1` vs `.worktrees/pr-10`) -- a real risk under `--job>1`
    concurrent unit dispatch, not a hypothetical one. Never pass a bare
    binary name either; that would match unrelated processes system-wide.
    """
    _shell.run(["pkill", "-9", "-f", f"{path}/"], path.parent, timeout=10)
