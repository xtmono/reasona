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
from pathlib import Path

#: `<stem>.prev<N><suffix>` -- matched to find the generations a group has
#: already accumulated, and to recognise a rotated file so it is never
#: rotated a second time.
_PREV_RE = re.compile(r"\.prev(\d+)$")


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
