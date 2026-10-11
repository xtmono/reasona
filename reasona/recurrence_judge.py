"""Which of this cycle's MUST_FIX findings restate the previous cycle's in other words.

`Finding.key()` hashes the description, and a reviewer rarely repeats its own
wording: in project-e plan 66 the key matched none of the 28 findings that re-raised
an earlier one (§3.275). This module builds the prompt that asks a model to pair
them and reads its answer back. The dispatch itself is
`pr_cycle.restated_keys()`; `cycle_gate.RecurrenceTracker.record_cycle()`
applies the result.

    previous cycle MUST_FIX ──┐
                              ├─ judge_prompt() ─ dev model, fresh session ─ parse_restated()
    this cycle's candidates ──┘                                                   │
                                     {current key: (previous key, ...)} ◄─────────┘
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from reasona.finding_adapter import Finding

#: The role name the dispatch runs under. Not a dev role, so it gets the
#: read-only preamble and the review timeout.
ROLE = "recurrence"

#: Characters kept per finding field. The measured prompt used this cap; a
#: longer field adds tokens, not identity.
FIELD_CAP = 450

_PREVIOUS = "P"
_CURRENT = "C"

_INSTRUCTIONS = """\
You compare code-review findings across two consecutive review cycles of one pull request.

A CURRENT finding RE-RAISES a PRIOR finding when it reports the same defect as that prior finding: the same broken contract at the same place. Wording may differ, the line may have shifted, and it counts even when it is raised again because the previous fix was incomplete or was declined.

It is NOT a re-raise when it reports a different defect, even in the same file or symbol. Examples: a new bug that the fix for the prior finding introduced; a second, separate bug in the same function.

Decide from the finding text below alone. Do not open, read, or search any file.

For each CURRENT finding, list the PRIOR findings it re-raises (usually none or one). Your final answer is JSON only, no prose, in exactly this shape:
[{"id": "C1", "same_as": ["P4"]}, {"id": "C2", "same_as": []}]
"""

_ID_RE = re.compile(r"([PC])(\d+)")


def candidates(previous_keys: set[str], must_fix: Sequence[Finding]) -> list[Finding]:
    """The findings worth judging: an identical key is already a recurrence."""
    return [f for f in must_fix if f.key() not in previous_keys]


def judge_prompt(previous: Sequence[Finding], current: Sequence[Finding]) -> str:
    prior = "\n\n".join(_entry(f"{_PREVIOUS}{i}", f) for i, f in enumerate(previous, 1))
    now = "\n\n".join(_entry(f"{_CURRENT}{i}", f) for i, f in enumerate(current, 1))
    return f"{_INSTRUCTIONS}\nPRIOR findings:\n\n{prior}\n\nCURRENT findings:\n\n{now}\n"


def parse_restated(
    text: str, previous: Sequence[Finding], current: Sequence[Finding],
) -> dict[str, tuple[str, ...]] | None:
    """`{current key: (previous key, ...)}` from the model's answer, or None
    when the answer is not the JSON array the prompt asked for.

    An id naming no finding is dropped rather than trusted: a model can
    invent `C9` or `P0`, and that must never pair two real findings.
    """
    rows = _rows(text)
    if rows is None:
        return None

    out: dict[str, tuple[str, ...]] = {}
    for row in rows:
        finding = _lookup(row["id"], _CURRENT, current)
        if finding is None:
            continue

        priors = [_lookup(ref, _PREVIOUS, previous) for ref in row["same_as"]]
        keys = tuple(sorted({p.key() for p in priors if p is not None}))
        if keys:
            out[finding.key()] = keys
    return out


def _rows(text: str) -> list[dict] | None:
    # The array may follow a sentence, sit in a code fence, or come after
    # prose quoting `[P1]`; the last `[` that opens a well-formed answer is
    # the one the model ended on.
    decoder = json.JSONDecoder()
    for start in reversed([i for i, ch in enumerate(text) if ch == "["]):
        try:
            rows, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if _well_formed(rows):
            return rows
    return None


def _well_formed(rows: object) -> bool:
    if not isinstance(rows, list) or not rows:
        return False
    return all(
        isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("same_as"), list)
        for row in rows
    )


def _lookup(ref: object, prefix: str, findings: Sequence[Finding]) -> Finding | None:
    match = _ID_RE.fullmatch(ref) if isinstance(ref, str) else None
    if match is None or match.group(1) != prefix:
        return None

    index = int(match.group(2))
    if not 1 <= index <= len(findings):
        return None
    return findings[index - 1]


def _entry(tag: str, f: Finding) -> str:
    where = f.path + (f"::{f.symbol}" if f.symbol else "") + (f" line {f.line}" if f.line else "")
    severity = f" {f.severity.value}" if f.severity else ""
    lines = [f"[{tag}] {where}{severity}", f"  contract: {_cap(f.contract or f.note)}"]
    if f.scenario:
        lines.append(f"  scenario: {_cap(f.scenario)}")
    if f.fix:
        lines.append(f"  fix: {_cap(f.fix)}")
    return "\n".join(lines)


def _cap(text: str | None) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= FIELD_CAP else flat[:FIELD_CAP] + "…"
