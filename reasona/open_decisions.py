"""B-1: the Open Decisions Gate -- `run-plan`'s hard blocker on an
undecided plan.

`run-plan` refuses to start a PR unit while its plan's `## Open decisions
(human)` section carries any entry lacking an explicit `decided: <choice>`
tag, even when the choice would equal the printed default -- deciding is
the human's step, after convergence. `make-plan`, which PRODUCES that
section, holds the identical rule from the other side: it never adds the
tag itself. `check_plan._open_decisions()` already implements this parsing
(column-0 `-` bullets own their indented continuation lines; a column-0
line that is not a bullet ends the entry; a markdown table row is not a
bullet, so it is simply invisible to this parser -- not flagged, not
rejected, just never counted as an entry, so a decision written as a table
row would go silently unchecked). This module is the consumer side of the
contract `make-plan`'s own report already describes to the human
("reasona refuses to start while this entry lacks an explicit
decided: <choice> tag") -- until this landed, nothing here actually
refused.

(The rule and its parsing were ported from the retired `dev-ralf` and
`plan-ralf` skills; see `docs/ARCHITECTURE.md` on why those names still
appear in provenance notes and nowhere else.)

Absent entirely: a plan with no `## Open decisions (human)` section at all
has nothing to check here (a well-authored plan may legitimately need no
open decisions; `plan_report.py`'s own completeness sweep, not this gate,
is where a suspiciously-empty section for a judgment-heavy plan would be
worth flagging -- this gate only enforces the entries that DO exist).
"""

from __future__ import annotations

import re

_OD_HEADING = re.compile(r"^##\s+Open decisions\s*\(human\)\s*$", re.I)
_OD_ENTRY = re.compile(r"^-\s+\S")
_DECIDED = re.compile(r"\bdecided:\s*\S", re.I)
_KEY_TAG = re.compile(r"\[key:\s*[^\]]+\]")


def _section_span(lines: list[str]) -> tuple[int, int] | None:
    """The section's body as `lines[start:end]` -- the heading is
    `lines[start - 1]`; `None` without one."""
    start = None
    for i, ln in enumerate(lines):
        if _OD_HEADING.match(ln.strip()):
            start = i + 1
            break
    if start is None:
        return None

    end = len(lines)
    for j in range(start, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break
    return start, end


def _entries(plan_text: str) -> list[str]:
    lines = plan_text.splitlines()
    span = _section_span(lines)
    if span is None:
        return []
    start, end = span

    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for ln in lines[start:end]:
        if _OD_ENTRY.match(ln):
            if cur is not None:
                blocks.append(cur)
            cur = [ln]
        elif cur is not None and (not ln.strip() or ln.startswith(("  ", "\t"))):
            cur.append(ln)
        elif cur is not None:
            blocks.append(cur)
            cur = None
    if cur is not None:
        blocks.append(cur)

    return ["\n".join(blk) for blk in blocks]


def undecided_entries(plan_text: str) -> list[str]:
    """Every Open-decisions entry lacking `decided: <choice>`, as its full
    (multi-line) text. Empty when the section is absent, empty, or every
    entry is already decided."""
    return [e for e in _entries(plan_text) if not _DECIDED.search(e)]


def entry_summary(entry: str) -> str:
    """A one-line label for an undecided entry in an error message -- the
    entry's own first bullet line, `[key: ...]` stripped (redundant noise
    in a "you must decide this" message), truncated so one bad entry does
    not dominate a multi-entry error."""
    first_line = entry.splitlines()[0].strip().lstrip("- ").strip()
    first_line = _KEY_TAG.sub("", first_line).strip()
    return first_line[:120]
