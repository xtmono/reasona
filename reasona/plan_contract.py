"""PR 3 (docs/plans/07-contract-gate.md): the plan-contract check that holds
a unit's merge when its own branch rewrote what a human already decided.

`diff_contract()` compares a plan document's text at two revisions -- the
merge base and the unit's own `HEAD` -- and splits every difference into
`blocking` (holds the merge) and `reported` (merges, but is told to the
operator), per the tier table in PR 3's own plan Item. The table is the
single authority for which list a change goes to; this module's structure
mirrors it row for row.

Every change carries a one-line `description` for a human and a canonical
`identity` for a machine: `(category, location, base_digest, head_digest)`.
Both digests belong to the identity -- the head side alone cannot tell an
A->B edit from a later C->B edit, nor a removal the operator already read
from a removal of something else written since. An absent side (a location
added, or removed) is recorded as `_TOMBSTONE`, a sentinel no real digest
(a sha256 hex string) can ever equal. PR 4 uses this identity to bind an
operator's acceptance to the exact delta they read, not to a description
any later edit of the same location would reproduce.

A change also keeps the two normalized values its digests are computed
from, outside the identity, so `change_excerpt()` can show a human the text
that changed rather than only where, the `provenance` line naming the
commit that made it (`attribute_changes()`) and, when a final-audit fix made
that commit, the `fix_label` saying so.

This module reads no git object itself -- `base_text`/`head_text` are
supplied by the caller (`final_phase.run_final_stage()`), which is what
reads them from `git show <rev>:<path>` in the unit's own worktree. Kept
that way so `diff_contract()` stays a pure function of two strings, testable
without a repository at all.
"""

from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum

import yaml

from reasona import open_decisions, plan_compile

BLOCKING = "blocking"
REPORTED = "reported"


class PlanChangeResolution(Enum):
    """PR 4 (docs/plans/07-contract-gate.md): an operator's per-unit
    instruction for a held unit, resolved by `orchestrate.run_plan()` at
    startup and reached by `final_phase.run_final_stage()` as this enum --
    never as two booleans (PR 4's own Items on why).

    `ACCEPT` (`--accept-plan-change`) makes the held text this unit's
    authoritative contract for the run; `REJECT` (`--reject-plan-change`)
    restores the base text in the unit's own worktree before it resumes."""

    ACCEPT = "accept"
    REJECT = "reject"

#: No sha256 hexdigest (64 lowercase hex chars) can ever equal this --
#: `_digest(None)`'s value for a location absent on one side of a diff.
_TOMBSTONE = "∅"  # EMPTY SET -- unambiguously not a hex digest


@dataclass(frozen=True)
class ContractChange:
    """One entry in `diff_contract()`'s `blocking`/`reported` lists.

    `category` names the tier table's row; `location` names where, inside
    the document, the change landed (a unit's field, a heading, a decision
    key). `identity` is what PR 4 compares an operator's acceptance
    against -- see the module docstring.

    `base_value`/`head_value` are the two normalized values the digests are
    computed from, `None` for an absent side. They are what
    `change_excerpt()` shows a human, and stay outside `identity` and
    equality: a change is the same change whatever text it is shown with.

    `provenance` is the line naming the commit that made the change, or
    saying none is known (`provenance_text()`); `None` for a change nobody
    attributed. Outside `identity` and equality for the same reason.

    `fix_label` is the final-audit fix the attributed commit lies inside
    (`FixLabel`), or `None`. `provenance` carries its capped rendering; this
    is the uncapped label, for the records. Outside `identity` and equality
    for the same reason.

    `shift` is set on an Item entry only: how many Items the entries before
    it net added (`j1 - i1` of its block), so `attribute_changes()` can tell
    a position moved by an Item main inserted from one moved by the unit's
    own earlier commit. Outside `identity` and equality for the same reason.
    """

    category: str
    tier: str
    location: str
    description: str
    base_digest: str
    head_digest: str
    base_value: str | None = field(default=None, compare=False, repr=False)
    head_value: str | None = field(default=None, compare=False, repr=False)
    provenance: str | None = field(default=None, compare=False, repr=False)
    fix_label: FixLabel | None = field(default=None, compare=False, repr=False)
    shift: int | None = field(default=None, compare=False, repr=False)

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (self.category, self.location, self.base_digest, self.head_digest)


def _normalize_ws(text: str) -> str:
    """Whitespace-collapsed `text` -- a pure reflow (rewrapped lines, an
    added blank line) normalizes to the same value, so it compares equal
    and produces no entry."""
    return " ".join(text.split())


def _ws_or_none(text: str | None) -> str | None:
    return None if text is None else _normalize_ws(text)


def _digest(value: str | None) -> str:
    """`value`'s exact content digest -- `_TOMBSTONE` for an absent side (a
    location added, or removed). Each row normalizes its own value before
    it gets here: prose is whitespace-collapsed, a structured value is its
    canonical JSON, and nothing inside that JSON is collapsed again."""
    if value is None:
        return _TOMBSTONE
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _change(
    category: str, tier: str, location: str, description: str,
    base_value: str | None, head_value: str | None, shift: int | None = None,
) -> ContractChange:
    return ContractChange(
        category=category, tier=tier, location=location, description=description,
        base_digest=_digest(base_value), head_digest=_digest(head_value),
        base_value=base_value, head_value=head_value, shift=shift,
    )


def unreadable_change(reason: str, base_state: str, head_state: str) -> ContractChange:
    """The check could not read the plan document at the merge base or at
    `HEAD` -- a git failure, not a confirmed absence. Blocking: a merge gate
    that a failed read turns off is no gate.

    `base_state`/`head_state` name each side's revision and what reading it
    found (`<sha> present`, `<sha> unreadable: <error>`), so a failure at a
    different merge base or `HEAD` is a different identity."""
    return _change(
        "unreadable", BLOCKING, "document", f"the plan document could not be read ({reason})",
        base_state, head_state,
    )


def whole_document_change(base_text: str | None, head_text: str | None) -> ContractChange:
    """The whole document as one entry -- used when the plan is absent on
    exactly one side of the diff (added, or removed, on this unit's own
    branch). The largest contract change there is, so it carries the whole
    text rather than trying to attribute it to a row below."""
    if base_text is None:
        description = (
            "the plan document was added on this unit's own branch -- the whole document is new contract"
        )
    else:
        description = "the plan document was removed on this unit's own branch"
    return _change(
        "document", BLOCKING, "document", description, _document_value(base_text), _document_value(head_text),
    )


# --- parsing ---------------------------------------------------------------

_H1_RE = re.compile(r"^# (?!#).*$", re.MULTILINE)
_H2_RE = re.compile(r"^## (?P<title>.+)$", re.MULTILINE)
_LABEL_RE = re.compile(r"^\*\*[^*\n]+\*\*:", re.MULTILINE)
_ITEM_BULLET_RE = re.compile(r"^-\s+\[[ xX]\]\s+\S")
_CHECKBOX_RE = re.compile(r"^(\s*)-\s+\[[ xX]\]", re.MULTILINE)

#: This unit's manifest keys a row above names; any other key is unattributed.
_MANIFEST_FIELDS = ("index", "title", "type", "depends_on", "profile", "shared")
_KEPT_REFERENCES = "kept_references"
_KNOWN_UNIT_KEYS = frozenset(_MANIFEST_FIELDS) | {"files", "acceptance", _KEPT_REFERENCES}


@dataclass
class _ParsedPlan:
    manifest: dict
    #: Text before the first `## ` heading -- row 11's whole region.
    preamble: str
    #: Ordered `(index, title)` of every `## PR` heading, duplicates kept.
    heading_pairs: list[tuple[str, str]]
    #: A unit's own section, bounded at the next `## ` heading of ANY kind.
    sections: dict[str, str]
    #: Every other `## ` heading as `(title, content)`; see `_split_body()`.
    other_headings: list[tuple[str, str]]
    #: Raw `pr_units` entries by index, in manifest order.
    units: dict[str, dict]
    #: The `---` frontmatter block exactly as written.
    frontmatter: str
    #: The YAML between the frontmatter's `---` lines.
    frontmatter_yaml: str
    #: The body with only Item checkbox state dropped.
    rendered_body: str


def _uncheck(text: str) -> str:
    """`text` with every checkbox reduced to `- [ ]`. Applied only to Item
    text: ticking an Item is no change, a checkbox anywhere else is."""
    return _CHECKBOX_RE.sub(r"\1- [ ]", text)


def _uncheck_items(section: str) -> str:
    """`section` with only the Items under its `**Items**:` label unchecked."""
    span = _items_region(section)
    if span is None:
        return section
    region, out, pos = section[span[0]:span[1]], [], 0
    for block in _item_blocks(section):
        at = region.find(block, pos)
        if at < 0:
            continue
        out += [region[pos:at], _uncheck(block)]
        pos = at + len(block)
    return section[:span[0]] + "".join(out) + region[pos:] + section[span[1]:]


def _remove_in_order(text: str, parts: list[str]) -> str:
    """`text` with each of `parts` cut out once, searched left to right."""
    out, pos = [], 0
    for part in parts:
        at = text.find(part, pos)
        if at < 0:
            continue
        out.append(text[pos:at])
        pos = at + len(part)
    out.append(text[pos:])
    return "".join(out)


def _split_body(
    text: str, body: str,
) -> tuple[str, list[tuple[str, str]], dict[str, str], list[tuple[str, str]], str]:
    """Partition `body` at every top-level `## ` heading -- one inside a code
    fence is example text (project-e plans 09-11 quote a PR body template), so it
    stays in the section that quotes it.

    A `## PR <index>:` block ends at the next `## ` heading of any kind,
    as `plan_compile._sections_by_index()` does -- the next PR heading
    would hand the last unit the whole `## Open decisions (human)` section
    too. Both read the top-level headings from
    `plan_compile._top_headings()`. A repeated index keeps every block, joined, so
    no block goes uncompared (row 8 blocks on the repeat itself). The
    first Open decisions block contributes only what
    `open_decisions._entries()` does NOT collect -- the entries are row 10's.
    The last value is `body` with only Item checkbox state dropped.
    """
    top = set(plan_compile._top_headings(body))
    matches = [m for m in _H2_RE.finditer(body) if m.start() in top]
    preamble = body[: matches[0].start()] if matches else body
    heading_pairs: list[tuple[str, str]] = []
    blocks: dict[str, list[str]] = {}
    others: list[tuple[str, str]] = []
    rendered = [preamble]
    entries_taken = False
    for i, m in enumerate(matches):
        content = body[m.end(): matches[i + 1].start() if i + 1 < len(matches) else len(body)]
        pr = plan_compile._PR_HEADING_RE.match(m.group(0))
        rendered += [m.group(0), _uncheck_items(content) if pr else content]
        if pr:
            heading_pairs.append((pr.group("index"), pr.group("title").strip()))
            blocks.setdefault(pr.group("index"), []).append(content)
            continue
        title = m.group("title").strip()
        if open_decisions._OD_TITLE.match(title) and not entries_taken:
            content = _remove_in_order(content, open_decisions._entries(text))
            entries_taken = True
        others.append((title, content))
    sections = {idx: "\n".join(parts) for idx, parts in blocks.items()}
    return preamble, heading_pairs, sections, others, "".join(rendered)


_MERGE_TAG = "tag:yaml.org,2002:merge"


def _unsupported_construct(node: yaml.Node, ancestors: frozenset[int]) -> str | None:
    """The first construct in `node`'s own subgraph this module's node-level
    walkers (`_value_key()`'s per-node `_construct()`, later fed to
    `_canonical()`'s `json.dumps()`) cannot safely compare -- `None` when
    there is none.

    A merge key (`<<:`) is valid YAML `yaml.safe_load()` resolves fine as a
    whole document, but this module also walks the graph node by node (for
    comment anchoring and respelling), and a lone merge-tagged key handed
    to a fresh `SafeConstructor` outside its owning mapping has no merge
    context to resolve against -- `ConstructorError`. A circular alias
    (`&x [*x]`) is valid YAML too, and `yaml.safe_load()` builds a
    genuinely self-referential Python object from it without complaint --
    but `json.dumps()` cannot serialize that object. `id()`-based identity
    is exactly what PyYAML uses to represent an alias in a composed graph,
    so a node already on the CURRENT path is a real cycle, not merely a
    shared anchor used twice (a common, harmless pattern this must not
    flag)."""
    if id(node) in ancestors:
        return "a circular YAML alias"
    ancestors = ancestors | {id(node)}
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if key.tag == _MERGE_TAG:
                return "a YAML merge key (`<<:`)"
            found = _unsupported_construct(key, ancestors) or _unsupported_construct(value, ancestors)
            if found:
                return found
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            found = _unsupported_construct(child, ancestors)
            if found:
                return found
    return None


def _parse_side(text: str) -> tuple[_ParsedPlan | None, str | None]:
    """`(parsed, None)` on success, `(None, reason)` on any defect the
    fail-closed row covers -- a malformed frontmatter, `pr_units` missing
    or not a list, a manifest defect `parse_manifest_units()` reports
    (including a manifest index with no heading), a repeated manifest
    index, a heading with no manifest entry, or a `files:`/`depends_on:`
    value `parse_manifest_units()` cannot iterate (e.g. `files: 5`) --
    agent-editable text, so a type `plan_compile` does not itself guard
    against is a parse failure here, not an uncaught exception out of the
    final stage."""
    manifest, body = plan_compile._parse_manifest(text)
    if manifest is None:
        return None, "frontmatter is malformed, or `pr_units` is missing or not a list"

    preamble, heading_pairs, sections, others, rendered_body = _split_body(text, body)
    frontmatter = text[: len(text) - len(body)]
    frontmatter_yaml = plan_compile._FRONTMATTER_RE.match(text).group("body")

    try:
        frontmatter_root = yaml.compose(frontmatter_yaml, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        return None, f"frontmatter does not compose: {exc}"
    unsupported = _unsupported_construct(frontmatter_root, frozenset()) if frontmatter_root is not None else None
    if unsupported:
        return None, f"frontmatter contains {unsupported}, which this module cannot safely compare"

    try:
        _units, errors = plan_compile.parse_manifest_units(text)
    except (TypeError, AttributeError, ValueError) as exc:
        return None, f"manifest does not parse: {exc}"
    errors = list(errors)
    units: dict[str, dict] = {}
    for raw in manifest["pr_units"]:
        if not isinstance(raw, dict):
            continue
        index = str(raw.get("index", "")).strip()
        if index in units:
            errors.append(f"manifest index {index!r} appears more than once")
        units[index] = raw
    errors += [
        f"heading '## PR {idx}:' has no matching manifest entry"
        for idx in sorted({idx for idx, _ in heading_pairs if idx not in units})
    ]
    if errors:
        return None, "; ".join(errors)

    return _ParsedPlan(
        manifest=manifest, preamble=preamble, heading_pairs=heading_pairs,
        sections=sections, other_headings=others, units=units,
        frontmatter=frontmatter, frontmatter_yaml=frontmatter_yaml, rendered_body=rendered_body,
    ), None


def _items_region(section: str) -> tuple[int, int] | None:
    """The span under the section's `**Items**:` label, up to the next bold
    `**Label**:` line or the end of the section."""
    labels = list(_LABEL_RE.finditer(section))
    for i, m in enumerate(labels):
        if m.group(0).strip().lower().startswith("**items**"):
            return m.end(), labels[i + 1].start() if i + 1 < len(labels) else len(section)
    return None


def _item_blocks(section: str) -> list[str]:
    """The section's own Items as raw text, each a `- [ ]`/`- [x]` bullet
    together with its indented continuation lines -- the column-0 block
    rule `open_decisions._entries()` uses for its own entries."""
    span = _items_region(section)
    if span is None:
        return []
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for ln in section[span[0]:span[1]].split("\n"):
        if _ITEM_BULLET_RE.match(ln):
            if cur is not None:
                blocks.append(cur)
            cur = [ln]
        elif cur is not None and (not ln.strip() or ln.startswith((" ", "\t"))):
            cur.append(ln)
        elif cur is not None:
            blocks.append(cur)
            cur = None
    if cur is not None:
        blocks.append(cur)
    return ["\n".join(b) for b in blocks]


def _normalize_item(raw: str) -> str:
    """An Item's text, whitespace-normalized with its checkbox state
    dropped -- ticking an Item is no change."""
    return _normalize_ws(_uncheck(raw))


def _body_outside_items(section: str) -> str:
    """`section` with every recognized Item cut out -- labels and any
    non-Item line under `**Items**:` stay, so row 4 still compares them."""
    span = _items_region(section)
    if span is None:
        return section
    region = section[span[0]:span[1]]
    return section[:span[0]] + _remove_in_order(region, _item_blocks(section)) + section[span[1]:]


def _typed(value):
    """`value` recursively tagged by each node's own runtime type, so two
    values that render identically as text but differ in type -- a YAML
    date beside a quoted string of the same digits, an `int` key beside a
    `bool` one -- canonicalize to different values. `dict`/`set` members
    are indexed and ordered by this same encoding, not by native Python
    `==`/hash, which treats `1`, `1.0` and `True` as one key or one member
    (so a mapping key change from `1` to `True` beside an unrelated value
    change would otherwise merge two entries into one and lose the key
    change)."""
    if isinstance(value, dict):
        return ["dict", sorted((_typed(k), _typed(v)) for k, v in value.items())]
    if isinstance(value, (list, tuple)):
        return ["list", [_typed(v) for v in value]]
    if isinstance(value, (set, frozenset)):
        return ["set", sorted(_typed(v) for v in value)]
    if isinstance(value, bytes):
        return ["bytes", value.hex()]
    if isinstance(value, (datetime.date, datetime.time)):
        return [type(value).__name__, value.isoformat()]
    return [type(value).__name__, value]


def _canonical(value) -> str:
    """`value` as deterministic, type-injective JSON -- total over any
    YAML-constructed value, including a mapping with mixed-type keys
    (native sorting cannot compare `int` to `str`) and a scalar whose type
    a plain string comparison would lose. A fail-closed row must be able
    to hash any of these without raising out of the final stage."""
    return json.dumps(_typed(value), sort_keys=True, default=str)


def _strs(value) -> list[str]:
    """A manifest list as `plan_compile.parse_manifest_units()` reads it."""
    return [str(v).strip() for v in (value or []) if str(v).strip()]


def _field_value(entry: dict | None, field: str):
    """A row-7 field as `plan_compile.parse_manifest_units()` reads it."""
    if entry is None:
        return None
    if field in ("depends_on", "shared"):
        return _strs(entry.get(field))
    raw = entry.get(field)
    return str(raw).strip() if raw else None


def _criteria(entry: dict | None) -> dict[str, dict]:
    """Raw acceptance criteria by `id` -- every key a criterion carries is
    compared, not only the ones `AcceptanceCriterion` models."""
    if entry is None:
        return {}
    return {
        str(c.get("id", "")).strip(): c
        for c in (entry.get("acceptance") or [])
        if isinstance(c, dict)
    }


# --- row-by-row comparisons -------------------------------------------------

def _typed_key(key) -> str:
    """`key` identified by its own value AND its runtime type -- Python's
    native `set`/dict membership treats `1`, `1.0` and `True` as one key
    (`1 == True` and `hash(1) == hash(True)`), so indexing or unioning a
    manifest's raw keys directly would silently merge two distinct keys
    into one and lose whichever one a `dict[key]` lookup does not resolve
    to."""
    return f"{type(key).__name__}:{key!r}"


def _colliding_typed_keys(items: dict[str, tuple]) -> set[str]:
    """The plain `str(key)` spellings that more than one distinct
    `_typed_key()` maps to in `items` -- e.g. `1` and `True` both render as
    a different string, but `1` and `True` share `str() == "1"`/`"True"`
    only when a real mixed-type collision is present; an ordinary key never
    lands here."""
    by_plain: dict[str, set[str]] = {}
    for typed_key, (key, _v) in items.items():
        by_plain.setdefault(str(key), set()).add(typed_key)
    return {plain for plain, typed in by_plain.items() if len(typed) > 1}


def _key_label(key, typed_key: str, collisions: set[str]) -> str:
    """`key`'s plain, legacy spelling (`str(key)`) -- unqualified, as every
    ordinary string key has always been reported -- unless it collides
    with a different type at the same plain spelling, in which case the
    type-qualified `_typed_key()` disambiguates it."""
    plain = str(key)
    return typed_key if plain in collisions else plain


def _frontmatter_changes(base_manifest: dict, head_manifest: dict) -> list[ContractChange]:
    """Row 13: a frontmatter key other than `pr_units`, added, removed or
    changed. Keys are matched by `_typed_key()`, not native `dict`/`set`
    membership -- see its own docstring -- but reported by their plain
    spelling unless that spelling collides across types (`_key_label()`),
    so an ordinary string key keeps its legacy `frontmatter:<key>` location."""
    base_items = {_typed_key(k): (k, v) for k, v in base_manifest.items() if k != "pr_units"}
    head_items = {_typed_key(k): (k, v) for k, v in head_manifest.items() if k != "pr_units"}
    collisions = _colliding_typed_keys({**base_items, **head_items})
    changes = []
    for typed_key in sorted(set(base_items) | set(head_items)):
        b_entry, h_entry = base_items.get(typed_key), head_items.get(typed_key)
        bv = _canonical(b_entry[1]) if b_entry else None
        hv = _canonical(h_entry[1]) if h_entry else None
        if bv == hv:
            continue
        key = (h_entry or b_entry)[0]
        label = _key_label(key, typed_key, collisions)
        changes.append(_change(
            "frontmatter-key", BLOCKING, f"frontmatter:{label}", f"frontmatter key `{label}` changed", bv, hv,
        ))
    return changes


def _index_title_map(pairs: list[tuple[str, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for idx, title in pairs:
        out.setdefault(idx, []).append(title)
    return out


def _heading_change_description(idx: str, base_titles: list[str] | None, head_titles: list[str] | None) -> str:
    if (base_titles and len(base_titles) > 1) or (head_titles and len(head_titles) > 1):
        return f"index `{idx}` is used by more than one `## PR` heading"
    if not base_titles:
        return f"`## PR {idx}:` heading added"
    if not head_titles:
        return f"`## PR {idx}:` heading removed"
    return f"`## PR {idx}:` heading title changed"


def _heading_line_changes(
    base_pairs: list[tuple[str, str]], head_pairs: list[tuple[str, str]],
) -> list[ContractChange]:
    """Row 8: a `## PR <index>: <title>` heading line's index, its title,
    or an index appearing twice."""
    changes = []
    base_titles = _index_title_map(base_pairs)
    head_titles = _index_title_map(head_pairs)
    for idx in sorted(set(base_titles) | set(head_titles)):
        bt, ht = base_titles.get(idx), head_titles.get(idx)
        if bt == ht:
            continue
        changes.append(_change(
            "pr-heading", BLOCKING, f"heading:{idx}", _heading_change_description(idx, bt, ht),
            json.dumps(bt) if bt else None, json.dumps(ht) if ht else None,
        ))
    return changes


def _files_change(unit_index: str, bu: dict | None, hu: dict | None) -> list[ContractChange]:
    """Row 1: this unit's `files:` entries added or removed."""
    bf = _strs(bu.get("files")) if bu else []
    hf = _strs(hu.get("files")) if hu else []
    changes = _order_changes(f"PR {unit_index} `files:`", f"order:unit:{unit_index}:files", bf, hf)
    if sorted(bf) != sorted(hf):
        changes.append(_change(
            "unit-files", REPORTED, f"unit:{unit_index}:files", f"PR {unit_index}: `files:` entries added or removed",
            json.dumps(sorted(bf)), json.dumps(sorted(hf)),
        ))
    return changes


def _kept_references_change(unit_index: str, bu: dict | None, hu: dict | None) -> list[ContractChange]:
    """This unit's `kept_references:` declared, changed or dropped. Reported,
    as row 1 is: the declaration is read from the base's plan, so a branch
    edit exempts none of this unit's lines -- it is a record a human reads.
    Read raw, as the unmodelled-key row read it: an absent key and `null`
    differ."""
    bv = _canonical(bu[_KEPT_REFERENCES]) if bu and _KEPT_REFERENCES in bu else None
    hv = _canonical(hu[_KEPT_REFERENCES]) if hu and _KEPT_REFERENCES in hu else None
    if bv == hv:
        return []
    return [_change(
        "unit-kept-references", REPORTED, f"unit:{unit_index}:{_KEPT_REFERENCES}",
        f"PR {unit_index}: `kept_references:` changed", bv, hv,
    )]


def _acceptance_changes(unit_index: str, bu: dict | None, hu: dict | None) -> list[ContractChange]:
    """Rows 5/6: an acceptance criterion with a new `id` (reported) versus
    one removed or changed (blocking)."""
    changes = []
    bmap, hmap = _criteria(bu), _criteria(hu)
    for cid in sorted(set(bmap) | set(hmap)):
        bstr = _canonical(bmap[cid]) if cid in bmap else None
        hstr = _canonical(hmap[cid]) if cid in hmap else None
        if bstr == hstr:
            continue
        loc = f"unit:{unit_index}:acceptance:{cid}"
        if bstr is None:
            changes.append(_change(
                "unit-acceptance-added", REPORTED, loc, f"PR {unit_index} acceptance: `{cid}` added",
                None, hstr,
            ))
            continue
        verb = "removed" if hstr is None else "changed"
        changes.append(_change(
            "unit-acceptance-changed", BLOCKING, loc, f"PR {unit_index} acceptance: `{cid}` {verb}",
            bstr, hstr,
        ))
    return changes


def _manifest_field_changes(unit_index: str, bu: dict | None, hu: dict | None) -> list[ContractChange]:
    """Row 7: this unit's manifest `index`, `title`, `type`, `depends_on`,
    `profile` or `shared`."""
    changes = []
    for field in _MANIFEST_FIELDS:
        bv, hv = _field_value(bu, field), _field_value(hu, field)
        if bv == hv:
            continue
        changes.append(_change(
            "unit-manifest", BLOCKING, f"unit:{unit_index}:manifest:{field}",
            f"PR {unit_index} manifest: `{field}` changed",
            None if bv is None else _canonical(bv), None if hv is None else _canonical(hv),
        ))
    return changes


def _unmodelled_key_changes(unit_index: str, bu: dict | None, hu: dict | None) -> list[ContractChange]:
    """Row 15 for this unit's manifest entry: a key no row above names.
    Keys are matched by `_typed_key()`, not native `dict`/`set` membership,
    but reported by their plain spelling unless that spelling collides
    across types (`_key_label()`) -- same reason as `_frontmatter_changes()`."""
    base_items = {_typed_key(k): (k, v) for k, v in (bu or {}).items() if k not in _KNOWN_UNIT_KEYS}
    head_items = {_typed_key(k): (k, v) for k, v in (hu or {}).items() if k not in _KNOWN_UNIT_KEYS}
    collisions = _colliding_typed_keys({**base_items, **head_items})
    changes = []
    for typed_key in sorted(set(base_items) | set(head_items)):
        b_entry, h_entry = base_items.get(typed_key), head_items.get(typed_key)
        bv = _canonical(b_entry[1]) if b_entry else None
        hv = _canonical(h_entry[1]) if h_entry else None
        if bv == hv:
            continue
        key = (h_entry or b_entry)[0]
        label = _key_label(key, typed_key, collisions)
        changes.append(_change(
            "unattributed", BLOCKING, f"unit:{unit_index}:manifest-key:{label}",
            f"PR {unit_index} manifest: unmodelled key `{label}` changed", bv, hv,
        ))
    return changes


def _item_changes(unit_index: str, base_items: list[str], head_items: list[str]) -> list[ContractChange]:
    """Rows 2/3: an Item added (reported) versus one removed or its text
    changed (blocking) -- indistinguishable from pure text, so folded into
    one row, per the plan's own table."""
    changes = []
    sm = difflib.SequenceMatcher(None, base_items, head_items, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        b_block, h_block = base_items[i1:i2], head_items[j1:j2]
        paired = min(len(b_block), len(h_block))
        shift = j1 - i1
        for k in range(paired):
            changes.append(_change(
                "unit-item-changed", BLOCKING, f"unit:{unit_index}:items#{i1 + k}",
                f"PR {unit_index} Items: entry changed", b_block[k], h_block[k], shift,
            ))
        for k in range(paired, len(b_block)):
            changes.append(_change(
                "unit-item-changed", BLOCKING, f"unit:{unit_index}:items#{i1 + k}",
                f"PR {unit_index} Items: entry removed", b_block[k], None, shift,
            ))
        for k in range(paired, len(h_block)):
            changes.append(_change(
                "unit-item-added", REPORTED, f"unit:{unit_index}:items#new@{j1 + k}",
                f"PR {unit_index} Items: entry added", None, h_block[k], shift,
            ))
    return changes


def _unit_body_changes(unit_index: str, b_section: str, h_section: str) -> list[ContractChange]:
    """Row 4: this unit's section body outside Items (Design, Tests,
    Rollback)."""
    b_rest = _normalize_ws(_body_outside_items(b_section))
    h_rest = _normalize_ws(_body_outside_items(h_section))
    if b_rest == h_rest:
        return []
    return [_change(
        "unit-body", REPORTED, f"unit:{unit_index}:body",
        f"PR {unit_index}: section body outside Items changed", b_rest, h_rest,
    )]


def _unit_blob(entry: dict | None, section: str | None) -> str | None:
    if entry is None and section is None:
        return None
    return _canonical({"manifest": entry, "section": _normalize_ws(_uncheck_items(section or ""))})


def _other_unit_changes(unit_index: str, base: _ParsedPlan, head: _ParsedPlan) -> list[ContractChange]:
    """Row 9: another unit's manifest entry or section body; a unit added
    or removed."""
    changes = []
    indices = (set(base.units) | set(head.units)) - {unit_index}
    for idx in sorted(indices):
        b_blob = _unit_blob(base.units.get(idx), base.sections.get(idx))
        h_blob = _unit_blob(head.units.get(idx), head.sections.get(idx))
        if b_blob == h_blob:
            continue
        if b_blob is None:
            description = f"PR {idx}: a new unit was added"
        elif h_blob is None:
            description = f"PR {idx}: the unit was removed"
        else:
            description = f"PR {idx}: manifest entry or section body changed"
        changes.append(_change("other-unit", BLOCKING, f"unit:{idx}", description, b_blob, h_blob))
    return changes


def _keyed_entries(entries: list[str]) -> dict[str, str]:
    """Open decisions entries by key. A repeated key keeps every occurrence,
    the later ones as `<key>#2`, `<key>#3` -- so an added duplicate is an
    added entry, never a silent overwrite of the first."""
    out: dict[str, str] = {}
    for i, entry in enumerate(entries):
        m = open_decisions._KEY_TAG.search(entry)
        key = m.group(1) if m and m.group(1) else f"#{i}"
        slot, n = key, 1
        while slot in out:
            n += 1
            slot = f"{key}#{n}"
        out[slot] = _normalize_ws(entry)
    return out


def _open_decision_changes(base_text: str, head_text: str) -> list[ContractChange]:
    """Row 10: an Open decisions entry added, removed or changed."""
    bmap = _keyed_entries(open_decisions._entries(base_text))
    hmap = _keyed_entries(open_decisions._entries(head_text))
    changes = []
    for key in sorted(set(bmap) | set(hmap)):
        b, h = bmap.get(key), hmap.get(key)
        if b == h:
            continue
        verb = "added" if b is None else "removed" if h is None else "changed"
        changes.append(_change(
            "open-decision", BLOCKING, f"open-decision:{key}", f"Open decisions: `{key}` {verb}", b, h,
        ))
    return changes


def _split_preamble(preamble: str) -> tuple[str | None, str]:
    """`(H1 line, the rest)` of the text before the first `##` -- the H1 is
    searched only there, so a `# ` line inside a later code block is never
    taken for it, and prose above the H1 stays in the compared rest."""
    m = _H1_RE.search(preamble)
    if m is None:
        return None, preamble
    return m.group(0), preamble[: m.start()] + preamble[m.end():]


def _h1_and_intro_changes(base: _ParsedPlan, head: _ParsedPlan) -> list[ContractChange]:
    """Row 11: the H1 line, or the prose around it before the first `##`."""
    changes = []
    b_h1, b_intro = _split_preamble(base.preamble)
    h_h1, h_intro = _split_preamble(head.preamble)
    b_h1, h_h1 = _ws_or_none(b_h1), _ws_or_none(h_h1)
    b_intro, h_intro = _normalize_ws(b_intro), _normalize_ws(h_intro)
    if b_h1 != h_h1:
        changes.append(_change("h1", BLOCKING, "h1", "the H1 line changed", b_h1, h_h1))
    if b_intro != h_intro:
        changes.append(_change(
            "h1", BLOCKING, "intro", "the prose before the first `##` changed", b_intro, h_intro,
        ))
    return changes


def _generic_headings(base: _ParsedPlan, head: _ParsedPlan) -> list[ContractChange]:
    """Row 12: any other `##` heading line or its body -- `## Background`
    with its `###` subsections, the `## Open decisions (human)` heading and
    whatever under it is not an entry."""
    b_list = [(t, _normalize_ws(c)) for t, c in base.other_headings]
    h_list = [(t, _normalize_ws(c)) for t, c in head.other_headings]
    changes = []
    sm = difflib.SequenceMatcher(None, [t for t, _ in b_list], [t for t, _ in h_list], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                bt, bb = b_list[i1 + k]
                _ht, hb = h_list[j1 + k]
                if bb != hb:
                    changes.append(_change(
                        "other-heading", BLOCKING, f"heading:{bt}#{i1 + k}", f"`## {bt}` section changed",
                        bb, hb,
                    ))
            continue
        b_block, h_block = b_list[i1:i2], h_list[j1:j2]
        paired = min(len(b_block), len(h_block))
        for k in range(paired):
            (bt, bb), (ht, hb) = b_block[k], h_block[k]
            changes.append(_change(
                "other-heading", BLOCKING, f"heading#{i1 + k}", f"`## {bt}` heading or body changed",
                f"{bt} {bb}", f"{ht} {hb}",
            ))
        for k in range(paired, len(b_block)):
            bt, bb = b_block[k]
            changes.append(_change(
                "other-heading", BLOCKING, f"heading#{i1 + k}", f"`## {bt}` heading removed",
                f"{bt} {bb}", None,
            ))
        for k in range(paired, len(h_block)):
            ht, hb = h_block[k]
            changes.append(_change(
                "other-heading", BLOCKING, f"heading:new#{j1 + k}", f"`## {ht}` heading added",
                None, f"{ht} {hb}",
            ))
    return changes


def _occurrences(seq: list[str]) -> list[tuple[str, int]]:
    """`seq` with each element tagged by its occurrence number, so a
    repeated entry keeps its own position."""
    seen: Counter[str] = Counter()
    out = []
    for x in seq:
        seen[x] += 1
        out.append((x, seen[x]))
    return out


def _order_changes(label: str, location: str, base_seq: list[str], head_seq: list[str]) -> list[ContractChange]:
    """Row 15 for a reordering no row above compares: the occurrences both
    sides share, in a different order."""
    b_tagged, h_tagged = _occurrences(base_seq), _occurrences(head_seq)
    shared = set(b_tagged) & set(h_tagged)
    b_order = [x for x in b_tagged if x in shared]
    h_order = [x for x in h_tagged if x in shared]
    if b_order == h_order:
        return []
    return [_change(
        "unattributed", BLOCKING, location, f"{label} reordered", json.dumps(b_order), json.dumps(h_order),
    )]


#: A sequence item carrying one of these scalar keys is named by it, so an
#: item keeps its path when another item before it is added or removed.
_ITEM_KEYS = ("index", "id")


def _construct(node: yaml.Node):
    return yaml.constructor.SafeConstructor().construct_object(node, deep=True)


def _value_key(node: yaml.Node) -> str:
    """A node's constructed value, typed -- `01` and `1` are one key,
    `"1"` and `1` are two."""
    value = _construct(node)
    try:
        return _canonical([type(value).__name__, value])
    except TypeError:
        return repr(value)


def _item_label(node: yaml.Node) -> str:
    """An `index`/`id` label is the key as its owning row reads it
    (`str(value).strip()`), so `02` and `2`, or `"1"` and `1`, name one item."""
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value in _ITEM_KEYS and isinstance(value, yaml.ScalarNode):
                return f"{key.value}={str(_construct(value)).strip()}"
    return _value_key(node)


def _children(node: yaml.Node, as_strings: bool = False) -> list[tuple[str, yaml.Node | None, yaml.Node]]:
    """`(label, key node, child)` per child: a mapping value is labelled by
    its key's value, a sequence item by `_item_label()` and its occurrence
    -- or, with `as_strings`, by the stripped string rows 1 and 7 read."""
    if isinstance(node, yaml.MappingNode):
        return [(_value_key(k), k, v) for k, v in node.value]
    if not isinstance(node, yaml.SequenceNode):
        return []
    seen: Counter[str] = Counter()
    out = []
    for child in node.value:
        if as_strings and isinstance(child, yaml.ScalarNode):
            label = repr(str(_construct(child)).strip())
        else:
            label = _item_label(child)
        seen[label] += 1
        out.append((f"{label}#{seen[label]}", None, child))
    return out


def _node_spans(node: yaml.Node, path: tuple, out: list[tuple[int, int, tuple]]) -> None:
    out.append((node.start_mark.index, node.end_mark.index, path))
    for label, key, child in _children(node):
        if key is not None:
            out.append((key.start_mark.index, key.end_mark.index, path + (label, "key")))
        _node_spans(child, path + (label,), out)


def _comments(source: str, root: yaml.Node) -> list[list]:
    """Every YAML comment, anchored where it sits. A comment trailing a
    token on that token's own line belongs to the node it follows -- the
    last one to end before it, the innermost on a tie -- so inserting an
    item after `- a.py  # keep` leaves it where it was. A comment on a line
    of its own belongs to the first node after it. A comment is the
    non-blank text between two scanner tokens, so a `#` inside a quoted or
    block scalar is a value, never a comment."""
    spans: list[tuple[int, int, tuple]] = []
    _node_spans(root, (), spans)

    found: list[tuple[int, bool, str]] = []

    def _gap(lo: int, hi: int) -> None:
        pos = lo
        for line in source[lo:hi].split("\n"):
            text = line.strip()
            if text:
                at = source.index(text, pos)
                found.append((at, lo > 0 and "\n" not in source[lo:at], text))
            pos += len(line) + 1

    end = 0
    for token in yaml.scan(source):
        _gap(end, max(end, token.start_mark.index))
        end = max(end, token.end_mark.index)
    _gap(end, len(source))

    anchored = []
    for at, trailing, text in found:
        if trailing:
            before = [(e, s, p) for s, e, p in spans if e <= at]
            path = max(before, key=lambda x: (x[0], x[1]))[2] if before else ("<start>",)
        else:
            path = min(((s, -e, p) for s, e, p in spans if s >= at), default=(0, 0, ("<end>",)))[2]
        anchored.append([list(path), trailing, text])
    return sorted(anchored, key=_canonical)


def _spelling(source: str, node: yaml.Node) -> str:
    return _normalize_ws(source[node.start_mark.index:node.end_mark.index])


#: Where a paired node sits relative to the rows that read it, so its
#: sameness is judged the way its owning row judges it.
_ROOT, _UNITS, _THIS_UNIT, _FIELD, _LIST, _LIST_ITEM, _ACCEPTANCE, _OTHER = (
    "root", "units", "this-unit", "field", "list", "list-item", "acceptance", "other",
)
_STR_FIELDS = frozenset({"index", "title", "type", "profile"})
_LIST_FIELDS = frozenset({"depends_on", "files"})


def _child_scope(scope: str, key: yaml.Node | None, child: yaml.Node, unit_index: str) -> str:
    """The scope a child of a node in `scope` sits in."""
    name = _construct(key) if key is not None else None
    if scope == _ROOT:
        return _UNITS if name == "pr_units" else _OTHER
    if scope == _UNITS:
        return _THIS_UNIT if _item_label(child) == f"index={unit_index}" else _OTHER
    if scope == _THIS_UNIT:
        if name in _STR_FIELDS:
            return _FIELD
        if name in _LIST_FIELDS:
            return _LIST
        return _ACCEPTANCE if name == "acceptance" else _OTHER
    if scope == _LIST:
        return _LIST_ITEM
    return _OTHER


def _semantic_key(node: yaml.Node, scope: str) -> str:
    """A node's value as its owning row reads it: row 7 reads a scalar
    field as `str(value).strip()` (empty as absent), rows 1/7 read a list
    as its stripped, non-empty strings, row 5/6 reads `acceptance` as
    `entry.get("acceptance") or []` (`null` is empty, same as absent);
    everything else is compared typed.

    Computed from `_construct()` regardless of `node`'s own YAML shape --
    `files: null` and `files: []` are one ScalarNode and one SequenceNode,
    but `_strs()` reads both as `[]`, so this must too, before
    `_respellings()`'s node-type check ever gets a chance to tell them
    apart."""
    if scope == _FIELD:
        value = _construct(node)
        return repr(str(value).strip() if value else None)
    if scope == _LIST:
        return repr(_strs(_construct(node)))
    if scope == _LIST_ITEM:
        return repr(str(_construct(node)).strip())
    if scope == _ACCEPTANCE:
        return repr(_construct(node) or [])
    return _value_key(node)


#: `_semantic_key()`'s reading of `scope`'s key when it has no occurrence at
#: all -- the same value a present-but-falsy one collapses to, so the two
#: are indistinguishable to the row that owns `scope`. `_OTHER` has no
#: normalized default (an unmodelled/other-unit/top-level key's owning row
#: reads the raw dict verbatim), so no real value can ever match its
#: sentinel -- a residual there always finds the owner already reporting it.
def _absent_semantic(scope: str) -> str:
    if scope == _FIELD:
        return repr(None)
    if scope in (_LIST, _ACCEPTANCE):
        return repr([])
    return "<absent>"


def _mapping_key_groups(node: yaml.MappingNode) -> dict[str, list[tuple[yaml.Node, yaml.Node]]]:
    """A mapping's `(key, value)` pairs grouped by the key's own value, in
    source order -- every occurrence of a repeated key kept, not collapsed
    to the last the way `_construct()` (and any row reading the parsed
    dict) would."""
    groups: dict[str, list[tuple[yaml.Node, yaml.Node]]] = {}
    for k, v in node.value:
        groups.setdefault(_value_key(k), []).append((k, v))
    return groups


def _dropped_item_residuals(
    b: yaml.SequenceNode, h: yaml.SequenceNode, b_src: str, h_src: str, path: tuple,
) -> list:
    """Row 15 for a `files:`/`depends_on:` item `_strs()` drops -- empty or
    whitespace-only, by the exact test that function uses
    (`str(value).strip()`). Such an item never changes what row 1/7 reads:
    `_strs()`'s own output is unaffected by its presence, count or
    spelling, so its own addition, removal or respelling needs its own
    check here, the sequence counterpart to
    `_duplicate_or_absent_residuals()`'s mapping-key one."""
    def _dropped(src: str, seq: yaml.SequenceNode) -> list[str]:
        return sorted(
            _spelling(src, c) for c in seq.value
            if isinstance(c, yaml.ScalarNode) and not str(_construct(c)).strip()
        )

    b_dropped, h_dropped = _dropped(b_src, b), _dropped(h_src, h)
    if b_dropped == h_dropped:
        return []
    return [[list(path), _canonical(b_dropped), _canonical(h_dropped)]]


def _duplicate_or_absent_residuals(
    b: yaml.MappingNode, h: yaml.MappingNode, b_src: str, h_src: str,
    path: tuple, scope: str, unit_index: str,
) -> list:
    """Row 15 for a mapping key whose OCCURRENCE COUNT differs between base
    and head -- a key entirely added or removed, or one duplicated -- when
    the owning row cannot see it: it reads a single value (the last
    occurrence wins, same as `_construct()`), so a duplicate whose visible
    value is unchanged, or an addition/removal that collapses to the
    row's own missing-key default, produces no entry there. A key present
    exactly once on each side is the ordinary case, already covered by the
    caller's shared-label recursion."""
    b_groups, h_groups = _mapping_key_groups(b), _mapping_key_groups(h)
    residuals = []
    for label in sorted(set(b_groups) | set(h_groups)):
        b_occs, h_occs = b_groups.get(label, []), h_groups.get(label, [])
        if len(b_occs) == 1 and len(h_occs) == 1:
            continue
        b_raw = [(_spelling(b_src, k), _spelling(b_src, v)) for k, v in b_occs]
        h_raw = [(_spelling(h_src, k), _spelling(h_src, v)) for k, v in h_occs]
        if b_raw == h_raw:
            continue
        ref_key, ref_val = (b_occs or h_occs)[-1]
        child_scope = _child_scope(scope, ref_key, ref_val, unit_index)
        b_owner = _semantic_key(b_occs[-1][1], child_scope) if b_occs else _absent_semantic(child_scope)
        h_owner = _semantic_key(h_occs[-1][1], child_scope) if h_occs else _absent_semantic(child_scope)
        if b_owner == h_owner:
            key_label = ref_key.value if isinstance(ref_key, yaml.ScalarNode) else label
            residuals.append([list(path + (key_label,)), _canonical(b_raw), _canonical(h_raw)])
    return residuals


def _respellings(
    b_src: str, b: yaml.Node, h_src: str, h: yaml.Node, path: tuple, out: list,
    unit_index: str, scope: str = _ROOT,
) -> None:
    """Where an unchanged YAML value is written differently or moved.

    Nodes pair by path -- mapping keys by value, sequence items by
    `_item_label()` -- so a value change elsewhere never shifts a pairing.
    A paired node whose value is the same on both sides but whose spelling
    (quote style, `01` for `1`) or flow/block style differs is recorded, and
    so is a mapping whose shared keys changed order. A value that changed is
    a row above's, and only its unchanged descendants are looked at here.
    Sequence order is not recorded: every sequence's order is already a
    row's (`frontmatter-key`, row 7, row 9 or an `order:` entry).

    "The same" is the owning row's reading (`_semantic_key()`): this unit's
    `index: "1"` and `index: 1` are one value to row 7, so their spelling
    difference is recorded here rather than lost between the two -- and so
    are `files: null` and `files: []`, one a ScalarNode and the other a
    SequenceNode: `same` is computed BEFORE the node-type check below, so a
    shape change the owning row reads as no change is still recorded
    rather than silently returned out of."""
    same = _semantic_key(b, scope) == _semantic_key(h, scope)
    if type(b) is not type(h):
        if same:
            out.append([list(path), _spelling(b_src, b), _spelling(h_src, h)])
        return
    if isinstance(b, yaml.ScalarNode):
        if same and _spelling(b_src, b) != _spelling(h_src, h):
            out.append([list(path), _spelling(b_src, b), _spelling(h_src, h)])
        return
    if same and b.flow_style != h.flow_style:
        out.append([list(path), f"flow_style={b.flow_style}", f"flow_style={h.flow_style}"])
    as_strings = scope == _LIST
    b_children = {label: (k, c) for label, k, c in _children(b, as_strings)}
    h_children = {label: (k, c) for label, k, c in _children(h, as_strings)}
    shared = [label for label in b_children if label in h_children]
    if isinstance(b, yaml.MappingNode):
        h_order = [label for label in h_children if label in b_children]
        if shared != h_order:
            out.append([list(path), f"order={_canonical(shared)}", f"order={_canonical(h_order)}"])
    for label in shared:
        (bk, bv), (hk, hv) = b_children[label], h_children[label]
        if bk is not None:
            _respellings(b_src, bk, h_src, hk, path + (label, "key"), out, unit_index, _OTHER)
        child_scope = _child_scope(scope, bk, bv, unit_index)
        _respellings(b_src, bv, h_src, hv, path + (label,), out, unit_index, child_scope)
    if isinstance(b, yaml.MappingNode):
        out += _duplicate_or_absent_residuals(b, h, b_src, h_src, path, scope, unit_index)
    elif isinstance(b, yaml.SequenceNode) and scope == _LIST:
        out += _dropped_item_residuals(b, h, b_src, h_src, path)


def _frontmatter_text_changes(base: _ParsedPlan, head: _ParsedPlan, unit_index: str) -> list[ContractChange]:
    """Row 15 for the one region the rows compare as parsed values rather
    than as text: the frontmatter. A comment added, removed, changed or
    moved, and an unchanged value written differently or moved within its
    mapping, is attributed to no row -- blocking, whatever else the delta
    holds, value changes in the same frontmatter included."""
    b_src, h_src = base.frontmatter_yaml, head.frontmatter_yaml
    b_root = yaml.compose(b_src, Loader=yaml.SafeLoader)
    h_root = yaml.compose(h_src, Loader=yaml.SafeLoader)
    b_comments, h_comments = _comments(b_src, b_root), _comments(h_src, h_root)
    respelled: list = []
    _respellings(b_src, b_root, h_src, h_root, (), respelled, unit_index)
    if b_comments == h_comments and not respelled:
        return []
    return [_change(
        "unattributed", BLOCKING, "frontmatter:text", "frontmatter text changed outside any parsed value",
        _canonical([b_comments, [[p, b] for p, b, _ in respelled]]),
        _canonical([h_comments, [[p, h] for p, _, h in respelled]]),
    )]


def _document_value(text: str | None) -> str | None:
    """A whole document's identity value: its frontmatter exactly as written
    (whitespace inside a scalar kept) and its body whitespace-collapsed with
    Item checkbox state dropped. A document that does not parse is its exact
    text -- no normalization can then be trusted to leave a scalar alone."""
    if text is None:
        return None
    parsed, _err = _parse_side(text)
    if parsed is None:
        return text
    return _canonical([parsed.frontmatter, _normalize_ws(parsed.rendered_body)])


def diff_contract(
    base_text: str, head_text: str, unit_index: str,
) -> tuple[list[ContractChange], list[ContractChange]]:
    """Every change to the plan document between `base_text` and
    `head_text`, split into `(blocking, reported)` per PR 3's tier table.

    `unit_index` names the PR unit this diff is FOR -- its own `files:`,
    Items, section body, acceptance and manifest fields get the fine-
    grained rows (1-7); every other unit's manifest entry or section is
    one coarse row (9). A unit's section ends at the next `## ` heading of
    any kind, so the Open decisions section after the last unit is row
    10/12's alone.

    Fails closed: when either side does not parse, the whole diff is one
    blocking entry naming the parse failure, digesting each side's own
    text (row 14). Row 15 is emitted, not assumed, and whatever other
    entries the delta holds: a manifest key, a reordering, or frontmatter
    text (a comment, a respelling) no row attributes is its own blocking
    `unattributed` entry. As a last guard, a document that still differs
    with only Item checkbox state dropped while no row produced anything is
    one more.
    """
    base, base_err = _parse_side(base_text)
    head, head_err = _parse_side(head_text)
    if base_err or head_err:
        reasons = [f"{side}: {err}" for side, err in (("base", base_err), ("head", head_err)) if err]
        entry = _change(
            "unparseable", BLOCKING, "document",
            f"the plan document does not parse ({'; '.join(reasons)})",
            _document_value(base_text), _document_value(head_text),
        )
        return [entry], []

    bu, hu = base.units.get(unit_index), head.units.get(unit_index)
    b_section = base.sections.get(unit_index, "")
    h_section = head.sections.get(unit_index, "")

    changes: list[ContractChange] = []
    changes += _frontmatter_changes(base.manifest, head.manifest)
    changes += _heading_line_changes(base.heading_pairs, head.heading_pairs)
    changes += _files_change(unit_index, bu, hu)
    changes += _kept_references_change(unit_index, bu, hu)
    changes += _acceptance_changes(unit_index, bu, hu)
    changes += _manifest_field_changes(unit_index, bu, hu)
    changes += _unmodelled_key_changes(unit_index, bu, hu)
    changes += _item_changes(
        unit_index,
        [_normalize_item(x) for x in _item_blocks(b_section)],
        [_normalize_item(x) for x in _item_blocks(h_section)],
    )
    changes += _unit_body_changes(unit_index, b_section, h_section)
    changes += _other_unit_changes(unit_index, base, head)
    changes += _open_decision_changes(base_text, head_text)
    changes += _h1_and_intro_changes(base, head)
    changes += _generic_headings(base, head)
    changes += _order_changes("`pr_units` entries", "order:pr_units", list(base.units), list(head.units))
    changes += _order_changes(
        "`## PR` headings", "order:headings",
        [i for i, _ in base.heading_pairs], [i for i, _ in head.heading_pairs],
    )
    changes += _order_changes(
        f"PR {unit_index} acceptance criteria", f"order:unit:{unit_index}:acceptance",
        list(_criteria(bu)), list(_criteria(hu)),
    )
    changes += _frontmatter_text_changes(base, head, unit_index)

    b_doc = _normalize_ws(base.frontmatter + base.rendered_body)
    h_doc = _normalize_ws(head.frontmatter + head.rendered_body)
    if not changes and b_doc != h_doc:
        changes.append(_change(
            "unattributed", BLOCKING, "document",
            "the plan document changed in a way no contract row attributes",
            _document_value(base_text), _document_value(head_text),
        ))

    blocking = [c for c in changes if c.tier == BLOCKING]
    reported = [c for c in changes if c.tier == REPORTED]
    return blocking, reported


# --- PR 2: the changed text (docs/plans/11-plan-self-correction.md) ---------
#
# A description names where an entry landed, never what changed. `change_excerpt()`
# shows the two values of one entry around the words or characters that differ,
# from the values `_change()` kept on the `ContractChange`, so this module still
# reads no git object.


class _ExcerptKind(Enum):
    PROSE = "prose"
    STRUCTURED = "structured"
    SET = "set"
    NONE = "none"


#: The excerpt kind of every category `diff_contract()`, `unreadable_change()`
#: and `whole_document_change()` emit -- the code mirror of the table in PR 2's
#: `change_excerpt` Item. `unattributed` is split by location in
#: `_excerpt_kind()`. A post-condition test pins its keys to the categories the
#: `_change()` calls in this file name.
_EXCERPT_KINDS = {
    "unit-item-changed": _ExcerptKind.PROSE,
    "unit-item-added": _ExcerptKind.PROSE,
    "unit-body": _ExcerptKind.PROSE,
    "open-decision": _ExcerptKind.PROSE,
    "h1": _ExcerptKind.PROSE,
    "other-heading": _ExcerptKind.PROSE,
    "pr-heading": _ExcerptKind.PROSE,
    "other-unit": _ExcerptKind.STRUCTURED,
    "unit-files": _ExcerptKind.SET,
    "unit-kept-references": _ExcerptKind.STRUCTURED,
    "unit-acceptance-added": _ExcerptKind.STRUCTURED,
    "unit-acceptance-changed": _ExcerptKind.STRUCTURED,
    "unit-manifest": _ExcerptKind.STRUCTURED,
    "frontmatter-key": _ExcerptKind.STRUCTURED,
    "unattributed": _ExcerptKind.STRUCTURED,
    "unparseable": _ExcerptKind.NONE,
    "unreadable": _ExcerptKind.NONE,
    "document": _ExcerptKind.NONE,
}

#: `unattributed` at this location is the last guard: the whole document
#: differs and no row says where, so there is no span to show.
_WHOLE_DOCUMENT_LOCATION = "document"

#: One side of an excerpt -- its label included -- is at most this many characters, counted
#: before `_inert()` escapes it: a rendered line can be longer, and `compose_body()` bounds
#: the rendered lines.
EXCERPT_LIMIT = 400

_BASE_LABEL = "base: "
_HEAD_LABEL = "head: "
_ADDED_LABEL = "added: "
_REMOVED_LABEL = "removed: "
_EMPTY_SIDE = "(empty)"
_SHARED_CUT = "…"


@dataclass(frozen=True)
class _Tokens:
    """How one excerpt kind reads a value: what it is split into, how the
    pieces are joined back, the words or characters of shared context kept
    on each side of the differing span, and what an elision marker counts."""

    split: Callable[[str], Sequence[str]]
    join: Callable[[Sequence[str]], str]
    gap: str
    context: int
    unit: str


_PROSE = _Tokens(split=str.split, join=" ".join, gap=" ", context=4, unit="word")
_STRUCTURED = _Tokens(split=lambda value: value, join="".join, gap="", context=40, unit="character")
_EXCERPT_TOKENS = {_ExcerptKind.PROSE: _PROSE, _ExcerptKind.STRUCTURED: _STRUCTURED}


def _excerpt_kind(change: ContractChange) -> _ExcerptKind:
    if change.category == "unattributed" and change.location == _WHOLE_DOCUMENT_LOCATION:
        return _ExcerptKind.NONE
    return _EXCERPT_KINDS.get(change.category, _ExcerptKind.NONE)


def _shared_ends(base: Sequence[str], head: Sequence[str]) -> tuple[int, int]:
    """How many leading and how many trailing tokens `base` and `head` share,
    never counting a token twice."""
    limit = min(len(base), len(head))
    prefix = 0
    while prefix < limit and base[prefix] == head[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and base[-1 - suffix] == head[-1 - suffix]:
        suffix += 1
    return prefix, suffix


def _elision(count: int, unit: str) -> str:
    return f"[{_SHARED_CUT} {count} {unit}{'' if count == 1 else 's'} not shown {_SHARED_CUT}]"


def _snap_head(span: str, cut: int) -> int:
    """`cut` moved back to a word boundary of `span` when it falls inside a
    word, so a prose elision does not leave half a word. A single word too
    long to fit keeps its character cut."""
    if cut <= 0 or cut >= len(span) or span[cut - 1] == " " or span[cut] == " ":
        return cut
    at = span.rfind(" ", 0, cut)
    return at if at > 0 else cut


def _snap_tail(span: str, start: int) -> int:
    """`start` moved forward to a word boundary of `span`, like `_snap_head()`."""
    if start <= 0 or start >= len(span) or span[start - 1] == " " or span[start] == " ":
        return start
    at = span.find(" ", start)
    return at + 1 if 0 <= at < len(span) - 1 else start


def _whole_words(span: str, head: int, tail: int) -> int:
    """How many words lie wholly inside `span[head:tail]` -- a fragment of a
    word cut at either end is still partly shown, so it is not counted."""
    words = span[head:tail].split()
    if words and 0 < head < len(span) and span[head - 1] != " " and span[head] != " ":
        words = words[1:]
    if words and 0 < tail < len(span) and span[tail - 1] != " " and span[tail] != " ":
        words = words[:-1]
    return len(words)


def _elide(span: str, room: int, tokens: _Tokens) -> str:
    """`span` in at most `room` characters: its beginning and its end, with
    a marker between them counting what was left out -- words for prose,
    characters for a structured value or for prose with no whole word left
    out. The two ends are where the change starts and stops, which is what
    a reader matches against the plan."""
    widest_count = 10 ** len(str(len(span))) - 1
    widest = max(len(_elision(widest_count, tokens.unit)), len(_elision(widest_count, _STRUCTURED.unit)))
    keep = max(room - widest - 2 * len(tokens.gap), 0)
    head, tail = keep - keep // 2, len(span) - keep // 2
    if tokens.gap:
        head, tail = _snap_head(span, head), _snap_tail(span, tail)
    count, unit = len(span[head:tail]), _STRUCTURED.unit
    words = _whole_words(span, head, tail) if tokens.gap else 0
    if words:
        count, unit = words, tokens.unit
    marker = _elision(count, unit)
    before, after = span[:head], span[tail:]
    if tokens.gap:
        before, after = before.rstrip(), after.lstrip()
    return f"{before}{tokens.gap}{marker}{tokens.gap}{after}"


def _side_excerpt(tokens: _Tokens, values: Sequence[str], start: int, end: int, room: int) -> str:
    """`values[start:end]` -- one side's differing span -- with shared context
    on both sides, in at most `room` characters. Shared context is given up
    first, a token at a time, and any cut shared text is marked. A span that
    alone exceeds `room` keeps its beginning and its end."""
    count = len(values)
    for context in range(tokens.context, -1, -1):
        first, last = max(0, start - context), min(count, end + context)
        lead = f"{_SHARED_CUT}{tokens.gap}" if first > 0 else ""
        trail = f"{tokens.gap}{_SHARED_CUT}" if last < count else ""
        text = f"{lead}{tokens.join(values[first:last])}{trail}"
        if len(text) <= room:
            return text
    lead = f"{_SHARED_CUT}{tokens.gap}" if start > 0 else ""
    trail = f"{tokens.gap}{_SHARED_CUT}" if end < count else ""
    span = _elide(tokens.join(values[start:end]), room - len(lead) - len(trail), tokens)
    return f"{lead}{span}{trail}"


def _listing(label: str, entries: list[str]) -> str:
    """`entries` after `label`, as many as fit in `EXCERPT_LIMIT` characters,
    then how many more there are."""
    shown: list[str] = []
    for entry in entries:
        rest = len(entries) - len(shown) - 1
        line = label + ", ".join([*shown, entry]) + (f" (+{rest} more)" if rest else "")
        if len(line) > EXCERPT_LIMIT:
            break
        shown.append(entry)
    rest = len(entries) - len(shown)
    return label + ", ".join(shown) + (f" (+{rest} more)" if rest else "")


def _set_excerpt(change: ContractChange) -> list[str]:
    """A list entry's lines: what `head` added and what it removed, never
    the entries both sides keep (project-e plan 65-3: two whole `files:` lists,
    cut in the middle, did not show which paths changed)."""
    base = set(json.loads(change.base_value or "[]"))
    head = set(json.loads(change.head_value or "[]"))
    sides = ((_ADDED_LABEL, sorted(head - base)), (_REMOVED_LABEL, sorted(base - head)))
    return [_listing(label, entries) for label, entries in sides if entries]


def change_excerpt(change: ContractChange) -> list[str]:
    """The lines a human reads for one entry: its `base:` and its `head:`
    side, or the one side present when the other is absent (an Item removed
    or added). Empty for an entry whose kind is none -- its description
    already names the failure, and a whole document does not fit in a
    comment.

    A prose value is read as words, a structured value as characters. Each
    side shows its first and last differing token with `_Tokens.context`
    tokens of shared text around them, within `EXCERPT_LIMIT` characters
    label included: see `_side_excerpt()` for what is given up first."""
    if _excerpt_kind(change) is _ExcerptKind.SET:
        return _set_excerpt(change)
    tokens = _EXCERPT_TOKENS.get(_excerpt_kind(change))
    base, head = change.base_value, change.head_value
    if tokens is None or (base is None and head is None):
        return []
    if base is None or head is None:
        value = tokens.split(head if base is None else base)
        sides = [(_HEAD_LABEL if base is None else _BASE_LABEL, value, 0, len(value))]
    else:
        base_values, head_values = tokens.split(base), tokens.split(head)
        prefix, suffix = _shared_ends(base_values, head_values)
        sides = [
            (_BASE_LABEL, base_values, prefix, len(base_values) - suffix),
            (_HEAD_LABEL, head_values, prefix, len(head_values) - suffix),
        ]
    return [
        f"{label}{_side_excerpt(tokens, values, start, end, EXCERPT_LIMIT - len(label)) or _EMPTY_SIDE}"
        for label, values, start, end in sides
    ]


#: Under an entry's line, every excerpt line, so it reads as belonging to it.
_EXCERPT_INDENT = " " * 6

#: What a markdown renderer would act on, replaced in order by text that
#: renders as itself: an excerpt is plan text, and a fence, an HTML comment,
#: a tag, or an emphasis, link or math delimiter opened inside it must not
#: change how the rest of the body reads. The base and head lines of one
#: entry are one paragraph, so an unescaped delimiter could pair across them.
_INERT = (
    ("\\", "\\\\"), ("`", "\\`"), ("~", "\\~"), ("*", "\\*"), ("_", "\\_"),
    ("[", "\\["), ("]", "\\]"), ("$", "\\$"), ("&", "&amp;"), ("<", "&lt;"),
)


def _inert(text: str) -> str:
    """`text` on one line, with every markdown construct that could open in it
    escaped. Applies to any agent-written text rendered inside an entry."""
    text = " ".join(text.splitlines())
    for raw, escaped in _INERT:
        text = text.replace(raw, escaped)
    return text


#: `_INERT`'s backslash escapes, matched in one pass so an escaped backslash
#: is never read as the start of another escape.
_UNESCAPE_RE = re.compile(
    "\\\\([" + re.escape("".join(raw for raw, escaped in _INERT if escaped == "\\" + raw)) + "])"
)


def plain_text(text: str) -> str:
    """`text` with `_inert()`'s escapes undone -- for a terminal, where a
    body rendered for markdown would show every backslash."""
    text = _UNESCAPE_RE.sub(r"\1", text)
    for raw, escaped in reversed(_INERT):
        if escaped.startswith("&"):
            text = text.replace(escaped, raw)
    return text


def _excerpt_lines(excerpt: Sequence[str]) -> list[str]:
    return [f"{_EXCERPT_INDENT}{_inert(line)}" for line in excerpt]


def _recorded_excerpt(entry: dict) -> list[str]:
    """A recorded entry's excerpt lines -- none for a record written before
    excerpts existed."""
    raw = entry.get("excerpt")
    return [line for line in raw if isinstance(line, str)] if isinstance(raw, list) else []


# --- PR 3: the commit behind a change (docs/plans/11-plan-self-correction.md) ---
#
# An excerpt shows what changed; the provenance line says which commit of the
# unit's own history made it. `attribute_changes()` is a pure function of the
# plan text at each commit, so this module still reads no git object.

#: A commit's sha is shown this many characters long.
SHORT_SHA_LENGTH = 7

#: A commit subject is shown at most this many characters long, counted before
#: `_inert()` escapes it.
SUBJECT_LIMIT = 80

_UNATTRIBUTED = "commit: unattributed"
_SUBJECT_CUT = "…"


@dataclass(frozen=True)
class PlanStep:
    """One commit that changed the plan document: its `sha` and `subject`,
    the plan text it left (`text`) and the plan text of its own first parent
    (`parent_text`), so that `diff_contract()` over the two isolates the edit
    the commit itself made."""

    sha: str
    subject: str
    text: str
    parent_text: str


def _match_keys(change: ContractChange) -> list[tuple]:
    """What ties a change to the step that made it: category, location and
    head digest. An Item also has a key that leaves its position out, for
    a position main's insertion moved: category, head digest (the base
    digest for a removal, whose head is empty) and `shift`. Two commits of
    the unit that moved the position between them differ in `shift`. That
    key is shared by every Item changed to the same text, which
    `attribute_changes()` resolves."""
    keys: list[tuple] = [(change.category, change.location, change.head_digest)]
    if change.shift is not None:
        removed = change.base_digest if change.head_value is None else None
        keys.append((change.category, change.head_digest, removed, change.shift))
    return keys


def attribute_changes(
    steps: Sequence[PlanStep], changes: Sequence[ContractChange], *, unit_index: str,
) -> list[PlanStep | None]:
    """For each of `changes`, the last of `steps` (oldest first) whose own
    `diff_contract()` carries an entry with the same category, location and
    head digest, or `None` when no step does.

    The head digest is what says a step produced the value the delta ends
    with, so a location changed twice goes to the commit that made its final
    value. An Item whose position differs between the step and the delta
    still matches when the Items before it netted the same shift in both --
    an Item main inserted before it moves it in the delta, which is read
    against main's tip, but not in the unit commit's own diff. An Item moved
    by the unit's own earlier commit matches nothing, and a step that does
    not parse diffs as the single `unparseable` entry and produces nothing
    else: the changes they would have made stay unattributed.

    Two Items changed to the same text match one another's entries through
    the position-free key, and main's shift cannot be told apart from the
    unit's own. So when the matching entries of more than one step sit at
    more than one location, the change is unattributed rather than named
    for a commit that may have changed the other Item. Matching entries at
    one location are one Item changed again, and go to the last step."""
    produced = []
    for step in steps:
        blocking, reported = diff_contract(step.parent_text, step.text, unit_index)
        locations: dict[tuple, set[str]] = {}
        for c in blocking + reported:
            for key in _match_keys(c):
                locations.setdefault(key, set()).add(c.location)
        produced.append(locations)

    def commit_of(change: ContractChange) -> PlanStep | None:
        matched: list[PlanStep] = []
        where: set[str] = set()
        for step, locations in zip(steps, produced):
            found = set().union(*(locations.get(key, ()) for key in _match_keys(change)))
            if not found:
                continue

            matched.append(step)
            where |= found

        if len(where) > 1 and len(matched) > 1:
            return None

        return matched[-1] if matched else None

    return [commit_of(c) for c in changes]


def provenance_text(step: PlanStep | None, label: FixLabel | None = None) -> str:
    """The provenance line for the commit `attribute_changes()` found, or
    for none: its short sha and its subject, capped at `SUBJECT_LIMIT`. A
    `label` -- the final-audit fix that commit lies inside -- adds a second
    line, `fix_label_text()`; a change nobody attributed carries none."""
    if step is None:
        return _UNATTRIBUTED
    subject = _normalize_ws(step.subject)
    if len(subject) > SUBJECT_LIMIT:
        subject = subject[: SUBJECT_LIMIT - len(_SUBJECT_CUT)] + _SUBJECT_CUT
    line = f"commit: {step.sha[:SHORT_SHA_LENGTH]} {subject}"
    return line if label is None else f"{line}\n{fix_label_text(label)}"


def with_provenance(
    changes: Sequence[ContractChange], commits: Sequence[PlanStep | None],
    labels: Sequence[FixLabel | None] | None = None,
) -> list[ContractChange]:
    """`changes`, each carrying the provenance line of the commit at the same
    position of `commits`, and the `labels` entry at that position when the
    commit is attributed. No `labels` labels nothing."""
    labels = labels if labels is not None else [None] * len(commits)
    return [
        replace(c, provenance=provenance_text(step, label), fix_label=label if step is not None else None)
        for c, step, label in zip(changes, commits, labels)
    ]


def _recorded_provenance(entry: dict) -> str | None:
    """A recorded entry's provenance line -- none for a record written before
    provenance existed."""
    raw = entry.get("provenance")
    return raw if isinstance(raw, str) else None


# --- PR 4: the final-audit fix behind a commit (docs/plans/11-plan-self-correction.md) ---
#
# `final_phase` records each final-audit fix and, for an attributed commit
# that lies inside one, hands this module the fix as a `FixLabel`. The label
# says what the record establishes and no more: the commit was made during the
# fix, and the fix was dispatched for these findings. One dispatch receives
# the whole MUST_FIX list and may fix several in one commit or decline some,
# and its CI-fix rounds commit inside the same range, so the record cannot
# tell which finding a commit addressed.

#: A label lists at most this many plan-document locations; the number of
#: further ones follows.
FIX_LOCATION_LIMIT = 3


@dataclass(frozen=True)
class FixLocation:
    """One plan-document MUST_FIX a final-audit fix was dispatched for, and
    whether the fix declined it."""

    path: str
    line: int | None
    declined: bool


@dataclass(frozen=True)
class FixLabel:
    """A final-audit fix (`round_num`, `cycle`) and every plan-document
    MUST_FIX it was dispatched for, uncapped -- `fix_label_text()` caps what
    a body shows, `fix_label_entry()` keeps the whole list."""

    round_num: int
    cycle: int
    locations: tuple[FixLocation, ...]


def _location_text(location: FixLocation) -> str:
    text = location.path if location.line is None else f"{location.path}:{location.line}"
    return f"{text} (declined)" if location.declined else text


def fix_label_text(label: FixLabel) -> str:
    """The label as one line: the fix's round and cycle, that the commit was
    made during it, and up to `FIX_LOCATION_LIMIT` plan-document locations it
    was dispatched for -- each one it declined marked -- with the count of the
    rest. Never says a commit answered a finding."""
    text = (
        f"made during the final-audit fix of round {label.round_num}, cycle {label.cycle}, "
        "by its dispatch or one of its CI-fix rounds"
    )
    if not label.locations:
        return text
    shown = label.locations[:FIX_LOCATION_LIMIT]
    listed = ", ".join(_location_text(location) for location in shown)
    rest = len(label.locations) - len(shown)
    return f"{text}; dispatched for plan-document MUST_FIX at {listed}" + (f", and {rest} more" if rest else "")


def fix_label_entry(label: FixLabel | None) -> dict | None:
    """`label` as a JSON-safe dict for a record's entry, every location
    included."""
    if label is None:
        return None
    return {
        "round": label.round_num, "cycle": label.cycle,
        "locations": [{"path": loc.path, "line": loc.line, "declined": loc.declined} for loc in label.locations],
    }


# --- rendering --------------------------------------------------------------

_WAYS_OUT = (
    "Two ways out, resolved by re-running `run-plan`: `--accept-plan-change <INDEX>` makes the "
    "held text this unit's authoritative contract for this run and reviews it again -- the run "
    "then executes ONLY the named unit(s), and a later edit to the accepted delta holds the unit "
    "again with the fresh list. Or `--reject-plan-change <INDEX>` restores the plan document "
    "from the base in the unit's own worktree, commits it, clears the hold, and reviews the "
    "unit again before it resumes. Neither writes a standing acceptance -- a plain re-run of a "
    "still-held unit is held again. Manual equivalents: merge this PR on GitHub directly (the "
    "held head is the PR's own head, so the merge carries the change that was read, and a "
    "re-run finds it merged and continues with its dependents -- pull the base branch into the "
    "top-level checkout first, since a re-run that never does raises a plan error rather than "
    "resolving a dependent from the contract this merge just superseded); or, in the unit's "
    "worktree, restore the plan document from the base, commit, and re-run by hand (whether "
    "that also orders a new review depends on where the edit was, so read the PR before letting "
    "it merge)."
)


def ways_out_text() -> str:
    """The two ways out of a hold, in prose -- what `render_reason()`
    appends to a fresh contract-rewrite reason below, and what
    `final_phase.run_final_stage()`'s own "still held" reason (a plain
    re-run of an unresolved hold, no fresh delta to render) needs
    appended too, without that caller reaching past this module's
    boundary for `_WAYS_OUT` directly."""
    return _WAYS_OUT


def summarize(blocking: list[ContractChange], reported: list[ContractChange]) -> str:
    parts = []
    if blocking:
        parts.append(f"{len(blocking)} blocking")
    if reported:
        parts.append(f"{len(reported)} reported")
    return ", ".join(parts) if parts else "no change"


# --- PR 4: hold records (docs/plans/07-contract-gate.md) -------------------
#
# `final_phase.run_final_stage()` persists every hold this module causes to
# `reasona.ledger` (`build_hold_record()` below, written through
# `ledger.save_contract_hold()`), and `orchestrate.run_plan()` reads the
# record back to resolve `--accept-plan-change`/`--reject-plan-change` at
# startup. The record's shape is owned here, not by `ledger.py` -- that
# module only persists whatever dict it is handed, the same split
# `save_progress()` already keeps for review/scan checkpoints.


def change_entry(c: ContractChange) -> dict:
    """One `ContractChange` as a JSON-safe dict -- what a hold record's
    `entries` list carries, one per entry `diff_contract()` returned, BOTH
    tiers (this module's own Design note: an acceptance covers the whole
    delta, not only what blocked).

    `excerpt` is `change_excerpt()`'s lines, so a still-held re-run and a
    stale acceptance can show the changed text without the two plan
    versions. `provenance` is the line naming the commit that made the
    change, and the final-audit fix it lies inside when there is one, or
    none (`ContractChange.provenance`). `fix_label` is that fix's uncapped
    label (`fix_label_entry()`), the whole location list the provenance
    line caps. All three sit outside the identity: `entry_identity()` never
    reads them, and a record written without any still compares and renders
    its description alone."""
    return {
        "category": c.category, "tier": c.tier, "location": c.location,
        "description": c.description, "base_digest": c.base_digest, "head_digest": c.head_digest,
        "excerpt": change_excerpt(c), "provenance": c.provenance, "fix_label": fix_label_entry(c.fix_label),
    }


def entry_identity(entry: dict) -> tuple[str, str, str, str]:
    """An `entries` dict's identity, read back through
    `ContractChange.identity` itself -- the single definition of what an
    acceptance is bound to (this module's own docstring), rather than a
    second tuple that would drift from it silently if either changed
    alone."""
    return ContractChange(
        category=entry["category"], tier=entry["tier"], location=entry["location"],
        description=entry["description"], base_digest=entry["base_digest"], head_digest=entry["head_digest"],
    ).identity


def build_hold_record(
    *, base_sha: str, base_blob: str | None, head_sha: str, head_blob: str | None,
    blocking: list[ContractChange], reported: list[ContractChange],
) -> dict:
    """A hold's ledger record: both plan blobs (the fast path) and every
    entry's identity, blocking AND reported (the general path) -- both
    recorded because a blob names one side of a delta, and what is held --
    and later accepted -- is the delta."""
    return {
        "base_sha": base_sha, "base_blob": base_blob,
        "head_sha": head_sha, "head_blob": head_blob,
        "entries": [change_entry(c) for c in blocking + reported],
    }


def accepted_delta_matches(
    record: dict, *, base_blob: str | None, head_blob: str | None,
    blocking: list[ContractChange], reported: list[ContractChange],
) -> bool:
    """Whether an `ACCEPT`-resolved unit's fresh plan-contract delta still
    matches what the operator accepted -- either the blob fast path (both
    recorded blobs still match the document at the merge base and at
    `HEAD`) or the identity-set equality general path (spanning both
    tiers, in both directions -- equality, not containment: an identity the
    record does not carry is contract the operator never read, and one the
    fresh delta no longer carries is contract the operator read and the
    unit then withdrew)."""
    recorded_blobs = (record.get("base_blob"), record.get("head_blob"))
    if None not in recorded_blobs and recorded_blobs == (base_blob, head_blob):
        return True
    fresh_ids = {c.identity for c in blocking + reported}
    recorded_ids = {entry_identity(e) for e in record.get("entries", [])}
    return fresh_ids == recorded_ids


def parses_cleanly(text: str) -> str | None:
    """`None` when `text` parses under this module's own fail-closed rules
    (`_parse_side()`); the reason otherwise. `orchestrate.run_plan()` uses
    this to validate an `--accept-plan-change` text before anything else."""
    _parsed, err = _parse_side(text)
    return err


class WaysOut(Enum):
    """Whether `render_reason()` appends the ways out of a hold."""

    INCLUDE = "include"
    OMIT = "omit"


def _entry_line(description: str, provenance: str | None = None) -> str:
    """One entry's description line, its provenance lines beneath when it has
    any (the commit, then the final-audit fix it lies inside), each rendered
    inertly. A body keeps them together: the provenance is what an operator
    finds the change in `git log` by."""
    if provenance is None:
        return f"  - {description}"
    beneath = "\n".join(f"{_EXCERPT_INDENT}{_inert(line)}" for line in provenance.split("\n"))
    return f"  - {description}\n{beneath}"


def _change_lines(changes: list[ContractChange], excerpted: int) -> list[str]:
    """Each change's line, the first `excerpted` of them with their excerpt
    beneath."""
    lines: list[str] = []
    for i, c in enumerate(changes):
        lines.append(_entry_line(c.description, c.provenance))
        if i < excerpted:
            lines += _excerpt_lines(change_excerpt(c))
    return lines


def render_reason(
    unit_index: str, blocking: list[ContractChange], reported: list[ContractChange],
    *, ways_out: WaysOut = WaysOut.INCLUDE, kept: tuple[int, int] | None = None,
    excerpted: int | None = None,
) -> str:
    """A human-readable rendering of both tiers, for the merge-blocked
    reason and the PR comment alike -- the two ways out are appended only
    when `blocking` is non-empty, so the same text works for a hold
    (`_blocked()`'s reason) and for a report-only PR comment.

    Each entry's line is followed by its provenance lines, when it has any,
    and by its `change_excerpt()`, indented and rendered inertly
    (`_inert()`): no text of the plan or of a commit subject changes how the
    entries or the ways out after it render.

    One part of `compose_body()`, and unbounded on its own: it lists every
    entry unless `kept` -- how many `blocking` and `reported` entries to
    list -- says fewer, and shows every listed entry's excerpt unless
    `excerpted` -- how many of the listed entries, `blocking` first, keep
    theirs -- says fewer. The header's counts and the ways out always
    describe the whole delta, so a shortened listing never reads as a
    smaller change.
    """
    kept_blocking, kept_reported = (len(blocking), len(reported)) if kept is None else kept
    with_excerpt = kept_blocking + kept_reported if excerpted is None else excerpted
    lines = [f"PR {unit_index} rewrote the plan contract ({summarize(blocking, reported)}):"]
    if kept_blocking:
        lines.append("blocking:")
        lines += _change_lines(blocking[:kept_blocking], with_excerpt)
    if kept_reported:
        lines.append("reported:")
        lines += _change_lines(reported[:kept_reported], max(with_excerpt - kept_blocking, 0))
    if blocking and ways_out is WaysOut.INCLUDE:
        lines.append(_WAYS_OUT)
    return "\n".join(lines)


def _recorded_lines(entries: list[dict], excerpted: int) -> list[str]:
    lines: list[str] = []
    for i, e in enumerate(entries):
        lines.append(_entry_line(e.get("description", ""), _recorded_provenance(e)))
        if i < excerpted:
            lines += _excerpt_lines(_recorded_excerpt(e))
    return lines


def render_recorded(
    label: str, entries: list[dict], kept: int | None = None, excerpted: int | None = None,
) -> str:
    """Recorded entries -- `change_entry()` dicts read back from the ledger
    rather than a fresh diff -- under `label`, for both ledger listings
    (a still-held reason's `recorded:` and a stale acceptance's `withdrawn
    since the acceptance:`). Empty when nothing is listed. Each entry shows
    the provenance line and the excerpt its record carries, as
    `render_reason()` does; one written before either existed shows without
    it. Unbounded on its
    own, like `render_reason()`: `kept` is how many to list and `excerpted`
    how many of those keep their excerpt."""
    shown = entries if kept is None else entries[:kept]
    if not shown:
        return ""
    return "\n".join([label, *_recorded_lines(shown, len(shown) if excerpted is None else excerpted)])


# --- PR 1: the bound on a composed body (docs/plans/11-plan-self-correction.md) ---
#
# Every body that carries plan-contract entries -- a PR comment or a reason
# `final_phase.run_final_stage()` returns -- is composed here, once, from
# fixed parts (a header, explanatory text, the ways out, the marker) and
# entry lists, and is bounded as a whole. `diff_contract()` returns one
# entry per changed location with no upper size, and a stale acceptance
# joins two lists and fixed text into one comment, so a bound per rendering
# would still let the composed body exceed GitHub's limit -- and a comment
# GitHub refuses is a hold nobody sees.

#: GitHub refuses an issue comment past 65536 characters. Measured in UTF-8
#: bytes: a byte count is never below the character count, so the bound holds
#: under either, and one `gh api -f body=` argument stays below the operating
#: system's per-argument limit whatever the script of the entries.
BODY_LIMIT = 60_000

#: What a caller may pass as one fixed part that it does not author -- a
#: `gh` or merge reason. `bounded_text()` clips to it, so the fixed parts of
#: a body cannot alone reach `BODY_LIMIT`.
FIXED_TEXT_LIMIT = 8_000

_CLIPPED = " ... [clipped]"


class FixedPartsTooLarge(ValueError):
    """The fixed parts of a body (marker, header, explanatory text, ways
    out, count line) alone exceed `BODY_LIMIT`. A body is never cut inside
    its fixed parts, so `compose_body()` returns none rather than one past
    the limit."""


class RecordedKind(Enum):
    """What a `Recorded` list's entries are counted as when left out:
    `WITHDRAWN` ones as withdrawn, `RECORDED` ones under the tier they carry."""

    WITHDRAWN = "withdrawn"
    RECORDED = "recorded"


_COUNT_ORDER = (BLOCKING, REPORTED, RecordedKind.WITHDRAWN.value)

_MARKER_SEP = "\n\n"
_LINE_SEP = "\n"


def with_marker(marker: str, body: str) -> str:
    """The PR comment for `body`: `marker` above it. The shape
    `compose_body()` reserves room for when it is given a `marker`."""
    return f"{marker}{_MARKER_SEP}{body}"


@dataclass(frozen=True)
class _Slot:
    """One entry list a body may shorten: its label line, one line per entry
    (its description and provenance lines), the kind each entry is counted
    under when it is left out, and the excerpt lines a body may give up
    before any of those lines."""

    label: str
    lines: list[str]
    kinds: list[str]
    excerpts: list[list[str]]


@dataclass(frozen=True)
class Reason:
    """A part of a body: `render_reason()`'s header, both tiers and ways out."""

    unit_index: str
    blocking: list[ContractChange]
    reported: list[ContractChange]
    ways_out: WaysOut = WaysOut.INCLUDE

    def slots(self) -> list[_Slot]:
        return [
            _Slot(
                label, [_entry_line(c.description, c.provenance) for c in changes], [tier] * len(changes),
                [_excerpt_lines(change_excerpt(c)) for c in changes],
            )
            for label, tier, changes in (
                ("blocking:", BLOCKING, self.blocking), ("reported:", REPORTED, self.reported),
            )
        ]

    def render(self, kept: list[int], excerpted: int) -> str:
        return render_reason(
            self.unit_index, self.blocking, self.reported, ways_out=self.ways_out, kept=(kept[0], kept[1]),
            excerpted=excerpted,
        )


@dataclass(frozen=True)
class Recorded:
    """A part of a body: `render_recorded()`'s list of ledger entries."""

    label: str
    entries: list[dict]
    kind: RecordedKind

    def slots(self) -> list[_Slot]:
        kinds = [
            RecordedKind.WITHDRAWN.value if self.kind is RecordedKind.WITHDRAWN
            else (REPORTED if e.get("tier") == REPORTED else BLOCKING)
            for e in self.entries
        ]
        return [_Slot(
            self.label, [_entry_line(e.get("description", ""), _recorded_provenance(e)) for e in self.entries],
            kinds,
            [_excerpt_lines(_recorded_excerpt(e)) for e in self.entries],
        )]

    def render(self, kept: list[int], excerpted: int) -> str:
        return render_recorded(self.label, self.entries, kept[0], excerpted)


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def bounded_text(text: str, limit: int = FIXED_TEXT_LIMIT) -> str:
    """`text` clipped to `limit` UTF-8 bytes, for a fixed part the caller does
    not author (a `gh` or merge reason). Whole characters only; a clipped
    text ends in `_CLIPPED`. Raises `ValueError` when `limit` cannot hold
    `_CLIPPED`: the result would exceed it."""
    if limit < _size(_CLIPPED):
        raise ValueError(f"limit {limit} is below the {_size(_CLIPPED)}-byte clipping suffix")
    if _size(text) <= limit:
        return text
    head = text.encode("utf-8")[: limit - _size(_CLIPPED)]
    return head.decode("utf-8", errors="ignore") + _CLIPPED


def _count_line(unlisted: Counter, listing_location: str | None) -> str:
    counts = ", ".join(f"{unlisted[kind]} {kind}" for kind in _COUNT_ORDER if unlisted[kind])
    line = f"entries not listed: {counts}"
    if listing_location:
        line += f"; the full lists are in {listing_location}"
    return line


def _fit(slots: list[list[_Slot]], room: int) -> list[list[int]]:
    """How many entries of each list fit in `room` bytes. The lists take
    turns, one entry each, so a long first list cannot starve the others; a
    list stops at the first entry that no longer fits, so what it shows is
    always a prefix. A list's label costs its first entry extra."""
    kept = [[0] * len(part) for part in slots]
    slot_ids = [(i, j) for i, part in enumerate(slots) for j in range(len(part))]
    grew = True
    while grew:
        grew = False
        for i, j in slot_ids:
            slot, n = slots[i][j], kept[i][j]
            if n == len(slot.lines):
                continue
            cost = _size(slot.lines[n]) + len(_LINE_SEP)
            if n == 0:
                cost += _size(slot.label) + len(_LINE_SEP)
            if cost > room:
                continue
            room -= cost
            kept[i][j] += 1
            grew = True
    return kept


def _excerpt_counts(slots: list[list[_Slot]], room: int) -> list[int]:
    """How many leading entries of each part keep their excerpt within `room`
    bytes. Entries are taken in body order until one no longer fits, so the
    excerpts given up are the last entries' first: a withdrawn list's before
    the fresh delta's."""
    counts = [0] * len(slots)
    for i, part in enumerate(slots):
        for slot in part:
            for excerpt in slot.excerpts:
                cost = sum(_size(line) + len(_LINE_SEP) for line in excerpt)
                if cost > room:
                    return counts
                room -= cost
                counts[i] += 1
    return counts


def compose_body(
    parts: Sequence[str | Reason | Recorded], *, listing_location: str | None, marker: str = "",
) -> str:
    """The one body a hold, a stale acceptance, an acceptance, a reported-only
    comment or a still-held reason is -- `parts` in order, one per line,
    within `BODY_LIMIT` as a whole. A `str` part is fixed text and is always
    kept whole; `Reason` and `Recorded` parts hold the entry lists, which
    share what the fixed text leaves.

    `marker`, for a PR comment, is counted against the bound (`with_marker()`
    puts it in front); a reason returned without one passes none.

    When every entry fits, the body is exactly the parts. When they do not,
    excerpts go first: they are dropped from the last entry of the body
    backwards until the body fits, so no description line or provenance line
    is lost and no count line is added while those alone fit. Only once every
    excerpt is gone, the entries past what fits, each with its provenance
    line, are replaced by one closing line: how many `blocking`, `reported`
    and `withdrawn` entries were not listed, and `listing_location` -- where
    `build_listing_record()`'s dict, the complete lists, is kept. A body
    always has fixed text: entries are added to it.

    Raises `FixedPartsTooLarge` when the fixed parts, the marker and the
    count line alone exceed `BODY_LIMIT`: no body within the bound can hold
    them whole, and a comment past the bound is one GitHub refuses. Callers
    clip the fixed text they do not author with `bounded_text()`.
    """
    slots = [[] if isinstance(part, str) else part.slots() for part in parts]

    def render(kept: list[list[int]], excerpted: list[int]) -> str:
        texts = [
            part if isinstance(part, str) else part.render(k, e)
            for part, k, e in zip(parts, kept, excerpted)
        ]
        return _LINE_SEP.join(text for text in texts if text)

    reserve = _size(with_marker(marker, "")) if marker else 0
    listed = [[len(slot.lines) for slot in part] for part in slots]
    everything = render(listed, [sum(counts) for counts in listed])
    if _size(everything) + reserve <= BODY_LIMIT:
        return everything

    no_excerpts = [0] * len(parts)
    excerpt_room = BODY_LIMIT - reserve - _size(render(listed, no_excerpts))
    if excerpt_room >= 0:
        return render(listed, _excerpt_counts(slots, excerpt_room))

    nothing = [[0] * len(part) for part in slots]
    total = Counter(kind for part in slots for slot in part for kind in slot.kinds)
    room = (
        BODY_LIMIT - reserve - _size(render(nothing, no_excerpts))
        - len(_LINE_SEP) - _size(_count_line(total, listing_location))
    )
    if room < 0:
        raise FixedPartsTooLarge(f"fixed parts need {BODY_LIMIT - room} bytes; the limit is {BODY_LIMIT}")
    kept = _fit(slots, room)
    unlisted = Counter(
        kind for part, counts in zip(slots, kept)
        for slot, n in zip(part, counts) for kind in slot.kinds[n:]
    )
    return f"{render(kept, no_excerpts)}{_LINE_SEP}{_count_line(unlisted, listing_location)}"


class ListingBody(Enum):
    """Which body a `build_listing_record()` dict belongs to."""

    HOLD = "hold"
    STALE_ACCEPTANCE = "stale_acceptance"
    ACCEPTANCE = "acceptance"
    REPORTED = "reported"
    NO_MERGE = "no_merge"
    STILL_HELD = "still_held"


def build_listing_record(
    *, head_sha: str | None, body: ListingBody,
    blocking: list[ContractChange], reported: list[ContractChange],
    withdrawn: list[dict] | None = None, recorded: list[dict] | None = None,
) -> dict:
    """The complete entry lists of one composed body, for the ledger's
    `contract_listing` record: the head it was composed at, which body it
    belongs to, and every list that body composes, unshortened. `withdrawn`
    and `recorded` are `change_entry()` dicts already read from the ledger.
    Information only -- not `contract_hold`, and nothing that decides whether
    a unit is held, accepted or rejected reads it."""
    return {
        "head_sha": head_sha, "body": body.value,
        "blocking": [change_entry(c) for c in blocking],
        "reported": [change_entry(c) for c in reported],
        "withdrawn": list(withdrawn or []),
        "recorded": list(recorded or []),
    }
