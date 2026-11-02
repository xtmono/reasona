"""B-1: the Open Decisions Gate -- `run-plan`'s hard blocker on an
undecided plan.

`run-plan` refuses to start a PR unit while its plan's `## Open decisions
(human)` section carries any entry lacking an explicit `decided: <choice>`
tag, even when the choice would equal the printed default -- deciding is
the human's step, after convergence. `refine-plan`, which PRODUCES that
section, holds the identical rule from the other side: it never adds the
tag itself. `check_plan._open_decisions()` already implements this parsing
(column-0 `-` bullets own their indented continuation lines; a column-0
line that is not a bullet ends the entry; a markdown table row is not a
bullet, so it is simply invisible to this parser -- not flagged, not
rejected, just never counted as an entry, so a decision written as a table
row would go silently unchecked). This module is the consumer side of the
contract `refine-plan`'s own report already describes to the human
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

import difflib
import re
from dataclasses import dataclass

from reasona import plan_compile

#: The section's title, as its `## ` heading carries it.
_OD_TITLE = re.compile(r"^Open decisions\s*\(human\)\s*$", re.I)
_OD_ENTRY = re.compile(r"^-\s+\S")
#: A decision made, `decided: (i) -- reason`; group 1 is the choice. The
#: one spelling of it, for this module, `check_plan` and the plan report.
_DECIDED = re.compile(r"\bdecided:\s*(.*\S)", re.I)
#: An entry's name, `[key: rejection-delta]`; group 1 is the value, trimmed,
#: empty for a bare `[key:]`.
_KEY_TAG = re.compile(r"\[key:\s*([^\]]*?)\s*\]")
#: An escalation, on a line of its own (indented, an optional `-` bullet
#: marker, then the tag) so an entry that merely QUOTES `escalated:` in its
#: prose is not one; group 1 is the reason.
_ESCALATED = re.compile(r"^\s+(?:-\s+)?escalated:\s*(.*)$", re.I | re.M)


def _section_span(lines: list[str]) -> tuple[int, int] | None:
    """The section's body as `lines[start:end]` -- the heading is
    `lines[start - 1]`; `None` without one. The one reading of the section's
    bounds, for this module, `check_plan` and the plan report alike. Its
    heading and the one ending it are top-level headings as `run-plan`
    reads them (`plan_compile._top_headings()`): a fenced one is example
    text and neither opens nor ends the section."""
    text = "\n".join(lines)
    top = [text.count("\n", 0, at) for at in plan_compile._top_headings(text)]
    start = next((i + 1 for i in top if _OD_TITLE.match(lines[i][3:].strip())), None)
    if start is None:
        return None
    return start, next((i for i in top if i >= start), len(lines))


def _entry_blocks(body: list[str]) -> list[list[str]]:
    """The section body's entries: a column-0 `- ` bullet owns the blank or
    indented lines after it, and any other column-0 line ends it and
    belongs to no entry."""
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for ln in body:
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
    return blocks


def _entries(plan_text: str) -> list[str]:
    lines = plan_text.splitlines()
    span = _section_span(lines)
    if span is None:
        return []
    start, end = span
    blocks = _entry_blocks(lines[start:end])

    # A blank line separates entries rather than belonging to one: kept, the
    # blank before an entry appended at the end would change the entry above.
    return ["\n".join(blk).rstrip("\n") for blk in blocks]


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


#: A key as a finding names one: `[key: cargo-home]` or the bare `[cargo-home]`
#: a reviewer writes when it is quoting the entry rather than the tag.
_CITED_KEY = re.compile(r"\[(?:key:\s*)?([a-z][a-z0-9-]{2,})\]")


def decision_keys_cited(plan_text: str, line: int, desc: str) -> tuple[str, ...]:
    """The Open-decisions keys a finding at `line` is about, sorted.

    Empty unless the finding's own line falls INSIDE the section: a PR
    section that names a key is discussing its own Items, not the decision
    (`finding_key` keeps such a finding PR-scoped). Empty too when the text
    names no key, which leaves the finding on its token signature.

    The keys are what makes two such findings the same one. Their wording
    is not: measured on plan 07 (2026-09-16), one reviewer asked for the
    same operator choice in six cycles and no two rewordings scored above
    the recurrence threshold, so escalation drop missed every re-raise."""
    span = _section_span(plan_text.splitlines())
    if span is None or not (span[0] < line <= span[1]):
        return ()
    return tuple(sorted(set(_CITED_KEY.findall(desc))))


#: A continuation line holding only a decision: `  decided: x`, `  - decided: x`.
_DECIDED_LINE = re.compile(r"^\s+(?:-\s+)?decided:", re.I)
_INLINE_DECIDED = re.compile(r"\s*\bdecided:.*$", re.I)


class DecisionEditError(ValueError):
    """An edit `take_decisions()` will not carry: anything but a decision."""


def take_decisions(baseline: str, edited: str, revision: str) -> tuple[str, list[str]]:
    """`revision` with every decision `edited` adds to `baseline`, and the
    keys it decided.

    `refine-plan` revises a copy of the plan; the operator's file stays the
    `baseline` the run started from, and `edited` is that file now. A
    decision is a `decided:` added to an entry `baseline` has, or a new
    entry carrying `[key: ...]` and `decided:` -- how an entry only the
    `revision` has (one the run escalated) is decided.

    Raises `DecisionEditError` on any other edit: text outside the section,
    an entry reworded or removed, a changed entry lacking a key or a
    decision, or a key `revision` does not carry.
    """
    if _outside_section(edited) != _outside_section(baseline):
        raise DecisionEditError("the plan was edited outside `## Open decisions (human)`")

    untouched = set(_entries(baseline))
    owed = {_undecided(e) for e in untouched}
    decisions: dict[str, str] = {}
    for entry in _entries(edited):
        owed.discard(_undecided(entry))
        if entry in untouched:
            continue
        key, decided = _KEY_TAG.search(entry), _decision(entry)
        if not key or not decided:
            raise DecisionEditError(
                f"entry {entry_summary(entry)!r} was edited but carries no `[key: ...]` and `decided:`"
            )
        decisions[key.group(1)] = decided
    if owed:
        raise DecisionEditError(f"entry {entry_summary(next(iter(owed)))!r} was reworded or removed")

    for key, decided in decisions.items():
        target = next((e for e in _entries(revision) if (m := _KEY_TAG.search(e)) and m.group(1) == key), None)
        if target is None:
            raise DecisionEditError(f"no entry in the run's revision carries `[key: {key}]`")
        revision = revision.replace(target, _decide(target, decided), 1)
    return revision, sorted(decisions)


def _outside_section(plan_text: str) -> str:
    """`plan_text` without its `## Open decisions (human)` section."""
    lines = plan_text.splitlines()
    span = _section_span(lines)
    if span is None:
        return plan_text
    start, end = span
    return "\n".join(lines[: start - 1] + lines[end:])


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _block_end(lines: list[str], start: int) -> int:
    """Where the line `lines[start]` and its own continuation end: past every
    non-blank line indented deeper than it, the rest of a decision or note
    written over several lines (65-plan, project-e plan 65)."""
    end = start + 1
    while end < len(lines) and lines[end].strip() and _indent(lines[end]) > _indent(lines[start]):
        end += 1
    return end


def _undecided(entry: str) -> str:
    """`entry` with its decision taken out, every line of it."""
    lines = entry.split("\n")
    kept: list[str] = []
    i = 0
    while i < len(lines):
        if _DECIDED_LINE.match(lines[i]):
            i = _block_end(lines, i)
            continue
        kept.append(_INLINE_DECIDED.sub("", lines[i]))
        i += 1
    return "\n".join(kept)


def _decision(entry: str) -> list[str] | None:
    """The lines holding `entry`'s decision, as written: its `decided:` line
    and the lines continuing it. An inline one (`- [key: x] decided: 3`)
    becomes a line of its own. `None` when `entry` is undecided."""
    lines = entry.split("\n")
    for i, ln in enumerate(lines):
        if _DECIDED_LINE.match(ln):
            return lines[i:_block_end(lines, i)]
    value = _DECIDED.search(entry)
    return [f"  decided: {value.group(1)}"] if value else None


def _wording(lines: list[str]) -> str:
    """`lines` with their line breaks and indentation dropped -- what two
    decisions, or two entries, must share to be the same one."""
    return " ".join(" ".join(lines).split())


def _decide(entry: str, decision: list[str]) -> str:
    """`entry` carrying `decision` as its last lines, in place of any it had."""
    return _append_lines(_undecided(entry), decision)


def _append_lines(entry: str, added: list[str]) -> str:
    """`entry` with `added` after its last non-blank line."""
    lines = entry.split("\n")
    last = max(i for i, ln in enumerate(lines) if ln.strip())
    lines[last + 1:last + 1] = added
    return "\n".join(lines)


def strip_self_decided(before: str, after: str, *, operator: str = "") -> tuple[str, list[str]]:
    """`after`, with `decided:` removed from every entry `refine-plan`'s own
    dev role added it to THIS turn -- one `before` (the plan text as it
    stood right before dev's dispatch) shows with no `decided:` of its own,
    whether that entry already existed undecided or dev escalated it this
    same turn. Deciding is the human's step (this module's own docstring);
    `dev_fix()`/`consolidate()` call this around every dispatch that can
    touch the plan file so a decision dev slips in never survives past its
    own turn, however else it edited the entry.

    An entry `before` ALREADY shows decided is left alone even if its
    prose changed -- that is a reword, a different contract
    (`take_decisions()`'s), not a fresh decision to catch here.

    `operator` is the operator's own plan. Writing back the choice it
    already records for a key is restoring the operator's decision, not
    making one: 62-1-dev (project-e plan 62-1) saw consolidation drop
    `decided: (ii)` from the run's copy, dev restore it, and this function
    revert that restore -- `before` no longer had it -- two cycles running.

    Returns `after` unchanged and an empty list when dev decided nothing."""
    already_decided = {
        m.group(1) for e in _entries(before) if (m := _KEY_TAG.search(e)) and _DECIDED.search(e)
    }
    operator_choices = {key: _choice(value) for key, value in _decided_values(operator).items()}
    stripped: list[str] = []
    cleaned = after
    for entry in _entries(after):
        key, decided = _KEY_TAG.search(entry), _DECIDED.search(entry)
        if not key or not decided or key.group(1) in already_decided:
            continue
        value = _DECIDED.search(entry)
        if value and operator_choices.get(key.group(1)) == _choice(value.group(1)):
            continue
        stripped.append(key.group(1))
        cleaned = cleaned.replace(entry, _undecided(entry), 1)
    return cleaned, sorted(stripped)


_MOOT_VALUE = re.compile(r"^\s+(?:-\s+)?moot:\s*(.*\S)", re.I | re.MULTILINE)


def _choice(decided_value: str) -> str:
    """The choice a `decided:` value names, without its justification:
    `(ii) -- the operator's own choice` -> `(ii)`."""
    return decided_value.split()[0] if decided_value.split() else ""


def _decided_by_key(plan_text: str) -> dict[str, tuple[str, list[str]]]:
    """`{key: (entry, decision lines)}` for every decided entry."""
    out: dict[str, tuple[str, list[str]]] = {}
    for entry in _entries(plan_text):
        key, decision = _KEY_TAG.search(entry), _decision(entry)
        if key and decision:
            out[key.group(1)] = (entry, decision)
    return out


def _decided_values(plan_text: str) -> dict[str, str]:
    """`{key: decided value}` for every decided entry."""
    return {
        key: m.group(1)
        for key, (entry, _) in _decided_by_key(plan_text).items()
        if (m := _DECIDED.search(entry))
    }


def decided_keys(plan_text: str) -> list[str]:
    """Every key `plan_text` carries a `decided:` for."""
    return sorted(_decided_by_key(plan_text))


def unbacked_decisions(text: str, *backers: str) -> list[str]:
    """Keys `text` decides with a choice no `backer` records for them --
    a decision that came from none of them (62-1-dev, project-e plan 62-1: one
    typed into the run's copy rather than the operator's file)."""
    backed = [{key: _choice(value) for key, value in _decided_values(backer).items()} for backer in backers]
    return sorted(
        key for key, value in _decided_values(text).items()
        if not any(b.get(key) == _choice(value) for b in backed)
    )


def restore_operator_decisions(operator: str, after: str) -> tuple[str, list[str]]:
    """`after` with every decision `operator` records put back, and the keys
    that needed it: a `decided:` dropped or changed -- any line of its
    wording, not only the choice (65-plan, project-e plan 65) -- or the whole entry
    removed. The mirror of `strip_self_decided()` -- dev neither adds a
    decision nor takes one away (62-1-dev, project-e plan 62-1: consolidation
    dropped `decided: (ii)` while splitting a PR). A decision dev thinks
    no longer applies stays, with dev's `moot:` note beside it
    (`moot_entries()`) for the operator to act on."""
    restored: list[str] = []
    text = after
    current = _entries_by_key(after)
    for key, (operator_entry, decision) in _decided_by_key(operator).items():
        entry = current.get(key)
        if entry is None:
            text = _append_entry(text, operator_entry)
            restored.append(key)
            continue
        now = _decision(entry)
        if now and _wording(now) == _wording(decision):
            continue
        text = text.replace(entry, _decide(entry, decision), 1)
        restored.append(key)
    return text, sorted(restored)


def _entries_by_key(plan_text: str) -> dict[str, str]:
    return {m.group(1): entry for entry in _entries(plan_text) if (m := _KEY_TAG.search(entry))}


#: A line dev may add to a decided entry: `  - note: PR 3 is now PR 4`,
#: `  - moot: <why>`. Every other line of the entry is the operator's.
_DEV_LINE = re.compile(r"^\s+(?:-\s+)?(?:note|moot):", re.I)


def _split_dev_lines(entry: str) -> tuple[list[str], list[str]]:
    """`entry`'s lines as `(the operator's, dev's notes)`."""
    lines = entry.split("\n")
    own: list[str] = []
    notes: list[str] = []
    i = 0
    while i < len(lines):
        if _DEV_LINE.match(lines[i]):
            end = _block_end(lines, i)
            notes += lines[i:end]
            i = end
            continue
        own.append(lines[i])
        i += 1
    return own, notes


def freeze_decided_entries(before: str, after: str) -> tuple[str, list[str]]:
    """`after` with every entry `before` shows decided put back as `before`
    has it, and the keys that needed it. dev's own `note:` and `moot:`
    lines stay.

    The whole entry is the operator's once decided, not only its
    `decided:`: against 69 decisions in project-e plans 60-64-1, dev reworded a
    decided entry's question and Options, so the archive showed the
    operator choosing an option they never saw (65-plan). A decision
    the body can no longer follow goes to a new entry carrying
    `revisits: [key: ...]` (`revisit_entries()`)."""
    text = after
    frozen: list[str] = []
    current = _entries_by_key(after)
    for key, (entry, _) in _decided_by_key(before).items():
        now = current.get(key)
        if now is None:
            text = _append_entry(text, entry)
            frozen.append(key)
            continue
        own, notes = _split_dev_lines(now)
        if _wording(own) == _wording(_split_dev_lines(entry)[0]):
            continue
        kept = entry.split("\n")
        text = text.replace(now, _append_lines(entry, [ln for ln in notes if ln not in kept]), 1)
        frozen.append(key)
    return text, sorted(frozen)


_REVISITS = re.compile(r"^\s+(?:-\s+)?revisits:\s*(.*\S)", re.I | re.MULTILINE)


def revisit_entries(plan_text: str) -> list[tuple[str, tuple[str, ...]]]:
    """`(key, the decided keys it revisits)` for every entry dev opened
    with `revisits: [key: ...]` -- a finding the body could not satisfy
    without changing what the operator decided."""
    out = []
    for entry in _entries(plan_text):
        key, revisits = _KEY_TAG.search(entry), _REVISITS.search(entry)
        if key and revisits:
            out.append((key.group(1), tuple(_KEY_TAG.findall(revisits.group(1)))))
    return out


_TABLE_ROW = re.compile(r"^\s*\|")
_LIST_ITEM = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s")


def cited_text_changed(before: str, after: str) -> list[str]:
    """Decided keys whose citing body text differs between `before` and
    `after`, sorted. A report, never a revert: the same paragraph also
    takes a renumbered PR or a corrected path.

    Citing text is a paragraph or top-level list item naming
    `[key: <key>]`, with the table right after it (project-e plan 63: "the table
    below is the over-limit disposition (`[key: ...]`)"). Moved text is not
    a change. Body text that implements a decision without naming its key
    goes unseen."""
    return [key for key in decided_keys(before) if _cited_units(before, key) != _cited_units(after, key)]


@dataclass(frozen=True)
class CitedChange:
    """Where body text citing one decided key changed: the `## ` headings
    it sits under, and what changed (`_change_lines()`)."""

    key: str
    sections: list[str]
    diff: list[str]


#: How alike a removed and an added unit must be to read as one unit
#: edited, moved or not (`difflib.SequenceMatcher.ratio()` over words).
_PAIRED_RATIO = 0.6

#: Unchanged words kept on each side of a changed run.
_WORD_CONTEXT = 4


def cited_text_diffs(before: str, after: str) -> list[CitedChange]:
    """`cited_text_changed()`'s keys, each with where its citing text
    changed and how -- what an operator checks against the decision.

    66-plan (project-e plan 66): eight warnings named the key alone, and each
    meant finding the change in the diff by hand."""
    out: list[CitedChange] = []
    for key in cited_text_changed(before, after):
        was, now = _citing(before, key), _citing(after, key)
        kept = {_flat(u) for _, u in was} & {_flat(u) for _, u in now}
        removed = [(h, u) for h, u in was if _flat(u) not in kept]
        added = [(h, u) for h, u in now if _flat(u) not in kept]
        sections = sorted({h for h, _ in removed + added if h})
        out.append(CitedChange(key=key, sections=sections, diff=_change_lines(removed, added)))
    return out


def _change_lines(removed: list[tuple[str, str]], added: list[tuple[str, str]]) -> list[str]:
    """Each removed unit paired with the added one most like it, as the
    words that changed, under where it was and where it is; a unit with no
    pair, whole.

    project-e plan 66-4: one diff of every removed against every added unit
    paired unrelated paragraphs, and a moved paragraph read as removed and
    added whole, rewrapped, around the few words that changed."""
    pairs = _pairs(removed, added)
    paired_old = {i for i, _, _ in pairs}
    paired_new = {j for _, j, _ in pairs}

    lines: list[str] = []
    for i, j, ratio in sorted(pairs):
        (was_at, old), (now_at, new) = removed[i], added[j]
        where = was_at or _NO_HEADING
        if now_at != was_at:
            where = f"moved from {where} to {now_at or _NO_HEADING}"
        lines.append(f"@@ {where} ({round(ratio * 100)}% alike)")
        lines += [f"~ {hunk}" for hunk in _word_hunks(old.split(), new.split())]
    for i, (at, unit) in enumerate(removed):
        if i not in paired_old:
            lines += [f"@@ removed under {at or _NO_HEADING}", *(f"-{ln}" for ln in unit.splitlines())]
    for j, (at, unit) in enumerate(added):
        if j not in paired_new:
            lines += [f"@@ added under {at or _NO_HEADING}", *(f"+{ln}" for ln in unit.splitlines())]
    return lines


_NO_HEADING = "(no section heading)"


def _pairs(removed: list[tuple[str, str]], added: list[tuple[str, str]]) -> list[tuple[int, int, float]]:
    """`(removed index, added index, ratio)`, most alike first, each unit
    in one pair at most, none under `_PAIRED_RATIO`."""
    scored = []
    for i, (_, old) in enumerate(removed):
        for j, (_, new) in enumerate(added):
            ratio = difflib.SequenceMatcher(None, old.split(), new.split(), autojunk=False).ratio()
            if ratio >= _PAIRED_RATIO:
                scored.append((ratio, i, j))

    pairs, used_old, used_new = [], set(), set()
    for ratio, i, j in sorted(scored, key=lambda s: (-s[0], s[1], s[2])):
        if i in used_old or j in used_new:
            continue
        used_old.add(i)
        used_new.add(j)
        pairs.append((i, j, ratio))
    return pairs


def _word_hunks(old: list[str], new: list[str]) -> list[str]:
    """Each run of changed words with `_WORD_CONTEXT` unchanged ones on
    each side, `[-removed-]{+added+}`; `…` marks words left out:
    `…for its [-budget.-]{+budget, five retries.+}`."""
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    hunks = []
    for group in matcher.get_grouped_opcodes(_WORD_CONTEXT):
        parts = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                parts.append(" ".join(old[i1:i2]))
                continue
            changed = ""
            if i2 > i1:
                changed += f"[-{' '.join(old[i1:i2])}-]"
            if j2 > j1:
                changed += f"{{+{' '.join(new[j1:j2])}+}}"
            parts.append(changed)
        first, last = group[0], group[-1]
        lead = "…" if first[1] > 0 else ""
        tail = "…" if last[2] < len(old) else ""
        hunks.append(lead + " ".join(parts) + tail)
    return hunks


def _flat(unit: str) -> str:
    return " ".join(unit.split())


def _citing(plan_text: str, key: str) -> list[tuple[str, str]]:
    """Every paragraph or top-level list item naming `[key: <key>]`, with
    the table right after it, as written, each with the `## ` heading it
    sits under."""
    tag = re.compile(rf"\[key:\s*{re.escape(key)}\s*\]")
    text = _outside_section(plan_text)
    blocks = [b for b in re.split(r"\n\s*\n", text) if b.strip()]
    # Top-level headings as `run-plan` reads them: a fenced one is example text.
    top = plan_compile._top_headings(text)
    out: list[tuple[str, str]] = []
    heading = ""
    at = 0
    for i, block in enumerate(blocks):
        at = text.find(block, at)
        inside = [o for o in top if at <= o < at + len(block)]
        if inside:
            heading = text[inside[-1]:].split("\n", 1)[0].strip()
        at += len(block)
        units = _list_items(block)
        for j, unit in enumerate(units):
            if not tag.search(unit):
                continue
            if j == len(units) - 1 and i + 1 < len(blocks) and _TABLE_ROW.match(blocks[i + 1]):
                unit += "\n" + blocks[i + 1]
            out.append((heading, unit))
    return out


def _cited_units(plan_text: str, key: str) -> list[str]:
    """The distinct citing units: one paragraph held twice and once is no
    change, as `drift()` lists what is gone and added by presence."""
    return sorted({_flat(unit) for _, unit in _citing(plan_text, key)})


def _list_items(block: str) -> list[str]:
    """`block` split at its top-level list items; a block that is not a
    list stays whole."""
    lines = block.split("\n")
    first = _LIST_ITEM.match(lines[0])
    if not first:
        return [block]
    items: list[list[str]] = []
    for ln in lines:
        item = _LIST_ITEM.match(ln)
        if not items or (item and item.group(1) == first.group(1)):
            items.append([])
        items[-1].append(ln)
    return ["\n".join(item) for item in items]


def _append_entry(plan_text: str, entry: str) -> str:
    """`plan_text` with `entry` as the last entry of its Open-decisions
    section, the section added at the end when it has none."""
    lines = plan_text.splitlines()
    span = _section_span(lines)
    if span is None:
        return plan_text.rstrip("\n") + "\n\n## Open decisions (human)\n\n" + entry + "\n"
    _, end = span
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    lines[end:end] = entry.split("\n")
    return "\n".join(lines) + ("\n" if plan_text.endswith("\n") else "")


def moot_entries(plan_text: str) -> list[tuple[str, str]]:
    """`(key, reason)` for every entry dev marked `moot: <reason>` -- a
    decision it judged no longer applies, left for the operator to remove
    or keep."""
    out = []
    for entry in _entries(plan_text):
        key, moot = _KEY_TAG.search(entry), _MOOT_VALUE.search(entry)
        if key and moot:
            out.append((key.group(1), moot.group(1)))
    return out


@dataclass(frozen=True)
class DecisionDrift:
    """`drift()`'s answer: what a finished plan did to the decisions the
    authorized one records. `decided` counts the authorized decisions;
    every other field empty means none of them moved."""

    decided: int
    removed: list[str]
    #: `{key: (authorized wording, final wording)}`, dev's notes left out.
    reworded: dict[str, tuple[str, str]]
    #: `{key: decided value}` for a decision `authorized` never records.
    self_decided: dict[str, str]
    #: `{key: (citing text only authorized has, citing text only final has)}`.
    body: dict[str, tuple[list[str], list[str]]]

    @property
    def clean(self) -> bool:
        return not (self.removed or self.reworded or self.self_decided or self.body)


def drift(authorized: str, final: str) -> DecisionDrift:
    """`final`'s decisions against `authorized`, the plan the operator
    authorized: a decided entry removed or reworded (dev's `note:` and
    `moot:` lines aside), a decision `authorized` never records, and body
    text citing a decided key changed (`cited_text_changed()`'s units).

    The check after a whole stage, where the guards above act inside its
    dev turns: a rewording still reached the archive past them (65-plan,
    project-e plan 65)."""
    decided = _decided_by_key(authorized)
    current = _entries_by_key(final)
    removed: list[str] = []
    reworded: dict[str, tuple[str, str]] = {}
    for key, (entry, _) in decided.items():
        now = current.get(key)
        if now is None:
            removed.append(key)
            continue
        before, after = (_wording(_split_dev_lines(e)[0]) for e in (entry, now))
        if before != after:
            reworded[key] = (before, after)

    values = _decided_values(final)
    self_decided = {key: values[key] for key in unbacked_decisions(final, authorized) if key not in decided}

    body: dict[str, tuple[list[str], list[str]]] = {}
    for key in sorted(decided):
        was, now = _cited_units(authorized, key), _cited_units(final, key)
        if was != now:
            body[key] = ([u for u in was if u not in now], [u for u in now if u not in was])
    return DecisionDrift(len(decided), sorted(removed), reworded, self_decided, body)
