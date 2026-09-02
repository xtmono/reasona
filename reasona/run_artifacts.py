"""Move a dispatch's previous artifacts aside instead of deleting them.

Every dispatch writes to a name built from `(role/label, cycle)`. A run
going forward never reuses one -- `cycle += 1` sits at the top of each
loop, so even an `INCONCLUSIVE` retry gets its own number. Two things
break that:

- `--restart` clears `ledger.json` and the session store but NOT the run
  directory, so cycle numbering begins at 1 again on top of the previous
  run's `c1`, `c2`, `c3`.
- A run interrupted mid-cycle resumes from the last CHECKPOINTED cycle,
  which is the one before the interrupted one (`_snapshot()` runs after
  the dispatch), so that cycle is dispatched a second time.

Both used to `unlink()` the previous occupant. The reason was sound --
`pr_cycle.run_role()`'s fallback path reads `raw_output_path` if it is
there and would otherwise report a PRIOR dispatch's answer as this one's
-- but the cost landed in exactly the wrong place: those two cases are a
restart and a crash, the two moments where the evidence is worth most.

So the name is freed by renaming, not by deleting. The invariant the
unlink provided is unchanged: after `rotate()`, nothing occupies the
name the dispatch is about to write.

**Generations ascend.** `.prev1` is the first superseded run, and the
HIGHEST number is the most recent one. That costs one rename per
rotation; numbering the newest `.prev1` instead would mean renaming every
older generation on every rotation, to no benefit -- nothing here reads a
generation by number, a human does, and "newest at the bottom" is how the
rest of the directory already reads.

**The number goes in front of the last suffix** (`x.log` ->
`x.prev1.log`, `x.raw.txt` -> `x.raw.prev1.txt`) so an editor, a `less`
syntax mode and a `*.log` glob all keep working on a rotated file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

#: `<stem>.prev<N><suffix>` -- matched to find the generations a group has
#: already accumulated, and to recognise a rotated file so it is never
#: rotated a second time.
_PREV_RE = re.compile(r"\.prev(\d+)$")


@dataclass(frozen=True)
class DispatchGroup:
    """The `(prompt, out, log)` triple one dispatch writes -- what
    `rotate()` frees before a dispatch runs. `.paths()` is the tuple
    `rotate()` takes. `plan.orchestrate.dispatch_role()` and
    `ship_plan._dispatch_doc_fix()` take the whole group as one parameter;
    `reasona.agent.dispatch.run_role()` itself still takes `.log`/
    `.prompt` as two separate keyword arguments (`log_path`/`prompt_path`),
    since its own callers include tests with no group of their own to
    build. Nothing here reads or writes any of the three itself."""

    prompt: Path
    out: Path
    log: Path

    def __post_init__(self) -> None:
        paths = self.paths()
        if len(set(paths)) != len(paths):
            raise ValueError(f"dispatch group has colliding paths: {paths}")

    def paths(self) -> tuple[Path, Path, Path]:
        return (self.prompt, self.out, self.log)


@dataclass(frozen=True)
class DispatchDescriptor:
    """What identifies one dispatch's artifacts -- the directory it writes
    under, and the stem its `prompt`/`log` share -- ahead of what those
    files are actually called. `build_group()` is the one place that turns
    this into the three real paths. PR 2 (docs/plans/03-run-log-naming.md)
    replaces `stem` with the phase-first fields (`phase`/`scope`/`cycle`/
    `kind`/`index`/`suffix`) without changing anything else about this
    shape.

    `out_suffix` is where this project's call sites genuinely disagree
    today: `pr_cycle.run_role()` and `ship_plan`'s doc-fix adapter name
    their answer `.raw.txt` (extracted from the dispatch log);
    `plan.orchestrate`'s four dispatch sites name theirs `.result.txt`,
    since that half's own role writes the file itself rather than having
    an answer extracted from the log for it (see the plan's own cross-PR
    notes).

    `out_stem`, when given, overrides `stem` for the `out` artifact alone.
    Two callers need it, both in `plan.orchestrate`: `consolidate()`,
    whose own result path has never carried the cycle number its log and
    prompt do (`consolidate()` always dispatches at cycle 0, and its own
    RESULT-FAIL retry deliberately reuses ONE result path across both
    attempts); and `final_review()`, whose own result path counts by
    PASS number (`final-p<n>`) while its log/prompt carry the bare cycle
    number in the same stem (`final-c<n>`). Both build the whole group
    from one descriptor themselves and hand `dispatch_role()` the
    finished result; it names nothing of its own.
    """

    rundir: Path
    stem: str
    out_suffix: str = ".raw.txt"
    out_stem: str | None = None


def build_group(descriptor: DispatchDescriptor) -> DispatchGroup:
    """The one place that turns a `DispatchDescriptor` into the three real
    paths a dispatch writes -- `rundir` and `stem` never spelled a second
    time at a call site, and never re-derived from one of the other two
    artifacts' own names (the drift `ship_plan._dispatch_doc_fix()` used to
    risk by deriving its log path from `raw_output_path`'s name).

    Raises `ValueError` on an empty `stem` -- checked here, ahead of
    construction, since this is the only place a `stem` is assembled. Two
    artifacts sharing one path (an `out_suffix` colliding with `.log`/
    `.prompt.txt`) is instead `DispatchGroup.__post_init__()`'s own
    invariant -- the same one `_dispatch_doc_fix()`'s retired guard used to
    check by hand, now enforced on the type itself so a `DispatchGroup`
    built any other way cannot skip it either.
    """
    if not descriptor.stem:
        raise ValueError("DispatchDescriptor.stem must not be empty")

    rundir = Path(descriptor.rundir)
    out_stem = descriptor.out_stem or descriptor.stem

    return DispatchGroup(
        prompt=rundir / f"{descriptor.stem}.prompt.txt",
        out=rundir / f"{out_stem}{descriptor.out_suffix}",
        log=rundir / f"{descriptor.stem}.log",
    )


def warmup_log_path(rundir: Path, *, role: str, index: int | None = None) -> Path:
    """Where one warmup dispatch's log goes -- the only artifact
    `reasona.agent.warmup.warm()` ever writes. A warmup is a dispatch
    like any other, so it goes through the same descriptor/builder as a
    role dispatch's own `(prompt, out, log)` group, using only `.log` from
    what comes back -- `.prompt`/`.out` are never read for one.

    `index` is omitted for `final_phase`'s own final-audit warmup, which
    has no reviewer-style index at all; every other warmup (a dev/review/
    recheck/bugbot/compliance target) carries one.

    Raises `ValueError` on an empty `role` -- interpolated into `stem`
    before `build_group()` ever sees it, so its own empty-segment guard
    (which checks the ASSEMBLED stem, never one of its ingredients) cannot
    catch an empty `role` on its own: `warmup_log_path(rundir, role="")`
    would otherwise silently produce `warmup-.log` (or `warmup--1.log`
    with an index), both names with an empty segment.
    """
    if not role:
        raise ValueError("warmup_log_path role must not be empty")
    stem = f"warmup-{role}" if index is None else f"warmup-{role}-{index}"
    return build_group(DispatchDescriptor(rundir=Path(rundir), stem=stem)).log


def _parts(path: Path) -> tuple[str, str]:
    """`(stem, suffix)` split on the LAST suffix only, so `a.raw.txt`
    gives `("a.raw", ".txt")` and `a.log` gives `("a", ".log")`."""
    return path.stem, path.suffix


def _generation(path: Path) -> int | None:
    """Which generation `path` already is, or `None` when it is a live
    artifact rather than a rotated one."""
    match = _PREV_RE.search(path.stem)
    return int(match.group(1)) if match else None


def _next_generation(paths: tuple[Path, ...]) -> int:
    """One number for the whole group, so its members stay in step.

    The three files of a dispatch -- the prompt, the log it produced, the
    answer extracted from it -- are read together. Numbering each
    independently would let them drift apart the first time the group is
    incomplete (an `ocr` role writes no prompt file), and `.prev2` of one
    would stop belonging to the same dispatch as `.prev2` of another.
    """
    highest = 0
    for path in paths:
        stem, suffix = _parts(path)
        for sibling in path.parent.glob(f"{stem}.prev*{suffix}"):
            generation = _generation(sibling)
            if generation is not None:
                highest = max(highest, generation)
    return highest + 1


def rotate(*paths: Path) -> None:
    """Free every name in `paths`, keeping whatever occupies it.

    A path that does not exist is skipped -- the overwhelmingly common
    case, since a run going forward never reuses a name. An already
    rotated file is skipped too: re-rotating the history on every restart
    would make the numbers meaningless.
    """
    live = tuple(p for p in paths if p.is_file() and _generation(p) is None)
    if not live:
        return

    generation = _next_generation(live)
    for path in live:
        stem, suffix = _parts(path)
        path.rename(path.parent / f"{stem}.prev{generation}{suffix}")
