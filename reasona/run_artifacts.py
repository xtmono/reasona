"""Move a dispatch's previous artifacts aside instead of deleting them, and
name a dispatch's artifacts under the phase-first scheme
(docs/plans/03-run-log-naming.md): `<phase>[-<scope>]-<cycle>-<kind>[<index>]
[-<suffix>]...-<artifact>_<model><ext>`.

Every dispatch writes to a name built from a `DispatchDescriptor` -- the
naming fields above, never `(role/label, cycle)` directly. That pair
stayed the separate identity key `DispatchTracker`, `cycles_log` and
`RoleRunResult.role` are recorded under (docs/plans/03-run-log-naming.md's
own PR 2 item). A run going forward never reuses one name -- `cycle += 1`
sits at the top of each loop, so even an `INCONCLUSIVE` retry gets its own
number. Two things break that:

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
`x.prev1.log`, `x-out_<model>.txt` -> `x-out_<model>.prev1.txt`) so an
editor, a `less` syntax mode and a `*.log` glob all keep working on a
rotated file.
"""

from __future__ import annotations

import glob
import re
from dataclasses import dataclass
from pathlib import Path

#: `<stem>.prev<N><suffix>` -- matched to find the generations a group has
#: already accumulated, and to recognise a rotated file so it is never
#: rotated a second time.
_PREV_RE = re.compile(r"\.prev(\d+)$")

#: The whole `phase` vocabulary the field table admits
#: (docs/plans/03-run-log-naming.md). `final-preship` is a phase value in
#: its own right, not a `final` scope -- it runs after the last round has
#: finished and has no round of its own.
PHASES = ("main", "bugbot", "compliance", "pr", "gh", "final", "final-preship", "ship")

#: The whole `kind` vocabulary. `dev` writes code; `review` evaluates it --
#: `bugbot`/`compliance`/`recheck` are all `review` kind, since each
#: evaluates rather than writes, and the phase/suffix segment is what tells
#: them apart from an ordinary review.
KINDS = ("dev", "review")

#: The fixed order the `suffix` segment's values concatenate in -- the
#: single authority docs/plans/03-run-log-naming.md's cross-cutting notes
#: name. A call site hands `build_group()` WHICH suffixes apply, in any
#: order; `DispatchDescriptor` sorts them into this order, so no call site
#: spells a compound suffix by hand even though a dispatch really can carry
#: two (a sync's CI fix carries `sync` and `ci`).
SUFFIX_ORDER = ("consolidate", "escalate", "sync", "conflict", "ci", "ship_fix", "recheck", "recurrence")

#: The `scope` shape each phase that carries one admits -- `r<round>` in
#: `final`, `w<pass>` in `ship`, absent everywhere else. Permissive, not
#: required: `plan.orchestrate.final_review()`'s own `final` legitimately
#: has no round coordinate at all (docs/plans/03-run-log-naming.md's own
#: note), so a `final` descriptor with `scope=None` is still valid -- this
#: only rejects a `scope` present on a phase that admits none, or one that
#: does not match its own phase's shape.
_SCOPE_PATTERN: dict[str, re.Pattern[str]] = {
    "final": re.compile(r"^r\d+$"),
    "ship": re.compile(r"^w\d+$"),
}

#: `evidence_correction<n>` carries an ordinal because a reviewer can
#: dispatch several corrections in one cycle
#: (`pr_cycle._correct_incomplete_evidence()` numbers them from 1 in
#: finding order) -- dropping it would put two corrections for one
#: reviewer, one cycle and one model on one prompt/out/log group.
_EVIDENCE_CORRECTION_RE = re.compile(r"^evidence_correction(\d+)$")

#: `ci<n>` is the n-th CI-fix round on ONE fix dispatch
#: (`pr_cycle._run_dev_fix()`). Those rounds share the fix's own cycle
#: number, so -- unlike cycle-0's CI fix, whose round IS the cycle and which
#: carries the bare `ci` -- they need an ordinal of their own. It sorts
#: where `ci` does.
_CI_ROUND_RE = re.compile(r"^ci(\d+)$")

#: The literal `cycle` value every warmup dispatch carries -- it stands
#: where `c<N>` does (see the plan's own field table).
WARMUP_CYCLE = "warmup"


def sanitize_model(spec: str) -> str:
    """A resolved `agent:model:effort` spec, made safe as a file-name
    segment. `/` and `:` both become `_` -- `ocr:opencode-go/muse-spark-
    1.2-contributor:high` contains a path separator, so it cannot appear in
    a file name at all; `:` is legal on POSIX but is displayed as `/` by
    macOS Finder and parsed as a host separator by `scp`/`rsync`.

    Applied inside `build_group()`/`warmup_log_path()` only -- never
    optional, since a call site that assembled its own model string could
    otherwise skip it.
    """
    return spec.replace("/", "_").replace(":", "_")


def _suffix_key(value: str) -> tuple[int, int]:
    """Where one `suffix` value sorts -- `SUFFIX_ORDER`'s own index for a
    fixed value, `ci`'s index plus its ordinal for `ci<n>`, or
    `(len(SUFFIX_ORDER), n)` for `evidence_correction<n>` so it always
    sorts last and multiple corrections keep their own ordinal order.
    Raises on anything else, which is how an unknown suffix is caught
    before it reaches a path.
    """
    if value in SUFFIX_ORDER:
        return (SUFFIX_ORDER.index(value), 0)
    match = _CI_ROUND_RE.match(value)
    if match:
        return (SUFFIX_ORDER.index("ci"), int(match.group(1)))
    match = _EVIDENCE_CORRECTION_RE.match(value)
    if match:
        return (len(SUFFIX_ORDER), int(match.group(1)))
    raise ValueError(f"unknown suffix {value!r}")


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
    """What identifies one dispatch's artifacts, under the phase-first
    scheme: `<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-
    <artifact>_<model><ext>`. One field per column of
    docs/plans/03-run-log-naming.md's field table, and `build_group()` is
    the only place that turns a descriptor into the three real paths.

    `cycle` is already formatted -- `"c0"`, `"c1"`, ... or the literal
    `WARMUP_CYCLE` -- since the two shapes are otherwise indistinguishable
    to a caller that only has an `int`. `scope` is likewise pre-formatted
    (`"r1"`, `"w1"`) and absent (`None`) in every phase but `final` (a
    round) and `ship` (a watch pass).

    `index` is required exactly when `kind == "review"` and forbidden when
    `kind == "dev"` -- the field table's own rule ("present on `review`,
    absent on `dev`"), enforced here so a caller cannot produce a name with
    an index in the wrong kind, or a `review` name silently missing one.

    `model` is the resolved `agent:model:effort` spec, UNSANITIZED --
    `build_group()` calls `sanitize_model()` on it, so a caller never has
    to remember to.
    """

    rundir: Path
    phase: str
    cycle: str
    kind: str
    model: str
    scope: str | None = None
    index: int | None = None
    suffix: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.phase not in PHASES:
            raise ValueError(f"unknown phase {self.phase!r}")
        if self.kind not in KINDS:
            raise ValueError(f"unknown kind {self.kind!r}")
        if not self.cycle:
            raise ValueError("DispatchDescriptor.cycle must not be empty")
        if not self.model:
            raise ValueError("DispatchDescriptor.model must not be empty")
        if self.kind == "review" and self.index is None:
            raise ValueError("index is required when kind='review'")
        if self.kind == "dev" and self.index is not None:
            raise ValueError("index is not allowed when kind='dev'")
        if self.scope is not None:
            pattern = _SCOPE_PATTERN.get(self.phase)
            if pattern is None:
                raise ValueError(f"scope is not allowed for phase {self.phase!r}")
            if not pattern.match(self.scope):
                raise ValueError(
                    f"scope {self.scope!r} does not match {pattern.pattern!r} for phase {self.phase!r}"
                )
        for value in self.suffix:
            _suffix_key(value)  # raises ValueError on an unknown suffix

    def _prefix(self) -> str:
        parts = [self.phase]
        if self.scope:
            parts.append(self.scope)
        parts.append(self.cycle)
        parts.append(self.kind if self.index is None else f"{self.kind}{self.index}")
        parts.extend(sorted(self.suffix, key=_suffix_key))
        return "-".join(parts)


def build_group(descriptor: DispatchDescriptor) -> DispatchGroup:
    """The one place that turns a `DispatchDescriptor` into the three real
    paths a dispatch writes -- `rundir` and the naming fields never spelled
    a second time at a call site. Every artifact carries the model in its
    own name (the plan's own cross-cutting note: two models never overwrite
    each other's output), and extensions are fixed: `.log` for the log,
    `.txt` for the prompt and the answer.
    """
    prefix = descriptor._prefix()
    model = sanitize_model(descriptor.model)
    rundir = Path(descriptor.rundir)

    return DispatchGroup(
        prompt=rundir / f"{prefix}-prompt_{model}.txt",
        out=rundir / f"{prefix}-out_{model}.txt",
        log=rundir / f"{prefix}-log_{model}.log",
    )


def warmup_log_path(
    rundir: Path,
    *,
    phase: str,
    kind: str,
    model: str,
    scope: str | None = None,
    index: int | None = None,
    suffix: tuple[str, ...] = (),
) -> Path:
    """Where one warmup dispatch's log goes -- the only artifact
    `reasona.agent.warmup.warm()` ever writes. A warmup is a dispatch
    like any other, so it goes through the same descriptor/builder as a
    role dispatch's own `(prompt, out, log)` group, using only `.log` from
    what comes back -- `.prompt`/`.out` are never read for one. `cycle` is
    always `WARMUP_CYCLE`, the one value a warmup carries in that slot.
    """
    return build_group(
        DispatchDescriptor(
            rundir=Path(rundir), phase=phase, scope=scope, cycle=WARMUP_CYCLE,
            kind=kind, index=index, suffix=suffix, model=model,
        ),
    ).log


def _parts(path: Path) -> tuple[str, str]:
    """`(stem, suffix)` split on the LAST suffix only, so
    `x-out_<model>.prev1.txt` gives `("x-out_<model>.prev1", ".txt")` and
    `a.log` gives `("a", ".log")`."""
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
    incomplete (a dispatch that times out, or whose log holds nothing
    `provider.extract_result()` can read, leaves a prompt and a log but no
    answer), and `.prev2` of one would stop belonging to the same dispatch
    as `.prev2` of another.
    """
    highest = 0
    for path in paths:
        stem, suffix = _parts(path)
        for sibling in path.parent.glob(f"{glob.escape(stem)}.prev*{suffix}"):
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
