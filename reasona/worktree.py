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
(`target-dev-plugins/plugins/dev/skills/gh-pr/SKILL.md` §6) names
its branch `issue/<N>-<slug>` because it can be invoked as a standalone
skill against whatever the caller already has checked out, so it has to
create its OWN branch from scratch. reasona never calls its gh-pr port
standalone -- it is always the tail of a pipeline that already created this
unit's worktree -- so there is no issue number yet when the worktree is
created (the issue is a `gh-pr`-stage artifact). The worktree/branch is
named by the PR unit itself; `gh_pr.py` renames it in place
(`git branch -m`) once the issue exists, the same "on a feature/temp
branch: rename" path `/gh-pr` itself takes when it is not sitting on base.

**`.reasona/` is never synced into a unit worktree, on purpose.** Every
config/prompt read this project actually makes (`config_file.load_project()`,
`prompt_profile.resolve_prompt()`) resolves against the TOP-LEVEL repo
(`repo_workdir`/`log_workdir`), never against `workdir=<worktree>`, even
from a dispatch that runs INSIDE the worktree -- confirmed project-wide, see
A GitHub issue's audit. Earlier versions of this module physically copied
`.reasona/reasona.yml`/`.reasona/prompts/` into every unit worktree so a
call site that read `workdir=<worktree>` would still find them there; that
copy turned out to be vestigial, since no live call site ever did. Worse,
a target repository free to COMMIT `.reasona/reasona.yml` (this repository
does, as a live example) meant the copy could itself become an uncommitted
change to a git-tracked path, which blocked `final_phase.sync_main()`'s own
merge outright the moment the top-level file changed after a unit's worktree
was created -- a real incident, worked around for one release
(`worktree.discard_synced_config()`, reverted here) before this removal
closed the gap at the root instead.

**`refine-plan` and `ship-plan` each get a worktree of their own, and neither
is a unit worktree.** `ensure_run_worktree()`/`remove_run_worktree()` below
are a sibling pair over the same shared internals
(`_create_worktree_or_raise()`, `_remove_worktree()`), keyed by plan name
plus a `RunSegment` because neither command has PR units to key a stage on.
What has to hold for that segment is not that there is only one of them --
`RunSegment` has three members, `MAKE`, `SHIP` and `BASE` -- but that
whichever one is in play is FINAL: a name no unit stage can ever produce
(`plan_compile._stage_name()` always yields `pr-<index>`). See
`ensure_run_worktree()`'s own docstring for why that finality is what keeps
a run worktree a sibling of a unit worktree rather than its parent.

`BASE` is no command's: `base_checkout()` puts the base a unit synced with
there, detached, for as long as one CI run on it takes (`base_ci.py`).
"""

from __future__ import annotations

import contextlib
import enum
import subprocess
import threading
from collections.abc import Iterator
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


def unit_worktree_path(workdir: str | Path, plan_name: str, stage_name: str) -> Path:
    return Path(workdir) / ".worktrees" / plan_name / stage_name


def unit_branch_name(plan_name: str, stage_name: str) -> str:
    return f"reasona/{plan_name}/{stage_name}"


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
        _shell.run(["git", "fetch", base.split("/", 1)[0]], workdir, timeout=180, retries=2)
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


#: How long `git worktree remove` may take. A Rust unit's build tree reached
#: 28G (project-a plan 081 pr-3), and 60s removed only part of it: the
#: worktree stayed registered, half its files gone, and its branch stayed
#: checked out there.
_REMOVE_TIMEOUT = 600


def _remove_worktree(workdir: Path, path: Path, branch: str) -> str:
    """Shared teardown used by both `remove_unit_worktree()` and
    `remove_run_worktree()`. `""`, or why the worktree or its branch stayed."""
    _reap_worktree_processes(path)
    code, out, err = _shell.run(
        ["git", "worktree", "remove", "--force", str(path)], workdir, timeout=_REMOVE_TIMEOUT,
    )
    if code != 0:
        return (err or out).strip()[:300]

    code, out, err = _shell.run(["git", "branch", "-D", branch], workdir, timeout=30)
    if code != 0:
        return (err or out).strip()[:300]
    return ""


def ensure_unit_worktree(
    workdir: str | Path, plan_name: str, stage_name: str, *, base: str = "origin/main",
) -> tuple[Path, str]:
    """Create (or, on resume, reuse) this unit's dedicated worktree+branch.

    Returns `(worktree_path, branch_name)`. If the worktree directory
    already exists, it is assumed to be a valid worktree left by an earlier,
    interrupted run of this same unit and is reused as-is -- `git worktree
    add` would fail on an existing path anyway, and recreating it would
    throw away whatever cycle-0/review/fix work already landed there.
    """
    workdir = Path(workdir)
    path = unit_worktree_path(workdir, plan_name, stage_name)
    branch = unit_branch_name(plan_name, stage_name)
    if path.is_dir():
        return path, branch

    _create_worktree_or_raise(workdir, path, branch, base, f"{stage_name!r}")
    return path, branch


def remove_unit_worktree(workdir: str | Path, plan_name: str, stage_name: str) -> str:
    """Best-effort cleanup after a unit has actually shipped (squash-merged).

    Never called for a failed/blocked unit -- that worktree is left in
    place as the evidence of what happened, for the operator to inspect.
    Returns `""`, or why the worktree or its branch stayed. Never raises: a
    leftover worktree after a successful ship is a cleanup nit, not a
    correctness problem, and must never turn a real success into a
    reported failure. The caller reports the reason.
    """
    workdir = Path(workdir)
    path = unit_worktree_path(workdir, plan_name, stage_name)
    if not path.is_dir():
        return ""
    # The branch may have been renamed since creation (`gh_pr.py` renames it
    # to `issue/<N>-<slug>` once the issue exists) -- read whatever it is
    # NOW from the worktree itself rather than assuming `unit_branch_name()`
    # still applies.
    _, branch_out, _ = _shell.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], path, timeout=30)
    branch = branch_out.strip() or unit_branch_name(plan_name, stage_name)
    return _remove_worktree(workdir, path, branch)


class RunSegment(enum.Enum):
    """The non-unit axis `run_worktree_path()`/`run_branch_name()` key a
    command's own worktree+branch on, sibling to a unit's `pr-<index>`
    stage segment (`plan_compile._stage_name()`) rather than nested under
    it. Each member's value is the literal path/ref segment those two
    functions interpolate -- picking a member, not a string, is what keeps
    the segment FINAL: no unit stage can ever produce it, no `/` can split
    it into a nested ref level, and no `..` can climb out of
    `.worktrees/<plan>/`. See `ensure_run_worktree()` for why that
    finality is load-bearing.
    """

    REFINE = "_run"
    #: `ship-plan`'s own segment.
    SHIP = "_ship"
    #: A detached checkout of the base a unit synced with -- `base_checkout()`.
    BASE = "_base"


def _segment_value(segment: RunSegment) -> str:
    """The one place `run_worktree_path()`/`run_branch_name()` turn a
    `RunSegment` into the text either interpolates into a path or a ref.
    Python enforces no annotation at runtime, so this rejects anything
    that is not a `RunSegment` member here -- a raw string reaching either
    interpolation site is exactly what would let `"pr-1"`, `"a/b"`, `".."`,
    or `""` escape the layout `RunSegment` exists to close off.
    """
    if not isinstance(segment, RunSegment):
        raise TypeError(f"segment must be a RunSegment, got {segment!r}")
    return segment.value


def run_worktree_path(
    workdir: str | Path, plan_name: str, *, segment: RunSegment = RunSegment.REFINE,
) -> Path:
    return Path(workdir) / ".worktrees" / plan_name / _segment_value(segment)


def run_branch_name(plan_name: str, *, segment: RunSegment = RunSegment.REFINE) -> str:
    return f"reasona/{plan_name}/{_segment_value(segment)}"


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
    segment: RunSegment = RunSegment.REFINE,
) -> tuple[Path, str]:
    """Create (or, on resume, reuse) a command's own worktree+branch for a
    non-unit stage -- `refine-plan` under `RunSegment.REFINE`, `ship-plan`
    under `RunSegment.SHIP`.

    Sibling to `ensure_unit_worktree()` over shared internals
    (`_create_worktree_or_raise()`), not a call-through to it: neither
    command has PR units, so this is keyed by plan name plus `segment`.
    Whichever member is passed, its path and branch text is FINAL -- a name
    no unit's stage name can ever produce (`_stage_name()` always yields
    `pr-<index>`) -- so e.g. `.worktrees/<plan>/_run` is a SIBLING of
    `.worktrees/<plan>/pr-1` rather than that unit worktree's own parent
    directory, and `refs/heads/reasona/<plan>/_run` is a sibling ref path
    of `refs/heads/reasona/<plan>/pr-1` rather than a file sitting where a
    unit branch needs a directory. Git cannot represent a ref as both a
    file and a directory at once, so without a final segment a run and a
    unit sharing one plan name would deadlock each other's `git worktree
    add` with a ref-lock conflict, in whichever order they ran.

    An existing directory at the target path is reused only if it is
    itself a git worktree (`_is_own_worktree()`) -- otherwise it is
    something else's plain directory and reuse would silently hand back an
    unregistered path, so this raises instead. When it IS this run's own
    worktree, it is assumed to be an earlier, interrupted run of this same
    plan and reused as-is.
    """
    workdir = Path(workdir)
    path = run_worktree_path(workdir, plan_name, segment=segment)
    branch = run_branch_name(plan_name, segment=segment)
    if path.is_dir():
        if not _is_own_worktree(path):
            raise RuntimeError(
                f"{path} exists but is not a git worktree for plan {plan_name!r} -- "
                "refusing to reuse a directory this run did not create"
            )
        return path, branch

    _create_worktree_or_raise(workdir, path, branch, base, f"plan {plan_name!r}")
    return path, branch


def remove_run_worktree(
    workdir: str | Path, plan_name: str, *, segment: RunSegment = RunSegment.REFINE,
) -> None:
    """Best-effort cleanup after a run for the given `segment` has
    finished, mirroring `remove_unit_worktree()` -- including reaping any
    process still running inside the worktree before it is removed out
    from under it. Unlike a unit branch, a run branch is never renamed by
    anything downstream, so this uses `run_branch_name()` directly rather
    than re-querying it from the worktree.
    """
    workdir = Path(workdir)
    path = run_worktree_path(workdir, plan_name, segment=segment)
    if not path.is_dir():
        return
    _remove_worktree(workdir, path, run_branch_name(plan_name, segment=segment))


@contextlib.contextmanager
def base_checkout(workdir: str | Path, plan_name: str, sha: str) -> Iterator[Path]:
    """A detached checkout of `sha` at `.worktrees/<plan>/_base` for the
    length of the `with` block, removed after it.

    Detached, so nothing is left in `refs/heads` to collide with the next
    one. A checkout still at the path is what an interrupted run left: it is
    removed first rather than reused, since it may hold another commit.
    """
    workdir = Path(workdir)
    path = run_worktree_path(workdir, plan_name, segment=RunSegment.BASE)
    if path.exists():
        _reap_worktree_processes(path)
        _shell.run(["git", "worktree", "remove", "--force", str(path)], workdir, timeout=60)

    path.parent.mkdir(parents=True, exist_ok=True)
    with _WORKTREE_ADD_LOCK:
        code, out, err = _shell.run(["git", "worktree", "add", "--detach", str(path), sha], workdir, timeout=180)
    if code != 0:
        _cleanup_empty_ancestors(path.parent, workdir)
        raise RuntimeError(f"git worktree add failed for base {sha[:12]}: {(err or out).strip()[:300]}")

    try:
        yield path
    finally:
        _reap_worktree_processes(path)
        _shell.run(["git", "worktree", "remove", "--force", str(path)], workdir, timeout=60)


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


def git_toplevel(start: Path) -> Path | None:
    """The top of the git checkout `start` is in, or `None` outside one.
    A worktree's top is the worktree itself."""
    proc = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    out = proc.stdout.strip()
    return Path(out) if proc.returncode == 0 and out else None
