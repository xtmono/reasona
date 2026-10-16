import ast
import inspect
import json
import re

import pytest

from reasona import plan_contract
from reasona.plan_contract import (
    _EXCERPT_KINDS,
    _TOMBSTONE,
    BLOCKING,
    BODY_LIMIT,
    EXCERPT_LIMIT,
    FIX_LOCATION_LIMIT,
    FIXED_TEXT_LIMIT,
    REPORTED,
    ContractChange,
    FixedPartsTooLarge,
    FixLabel,
    FixLocation,
    ListingBody,
    PlanChangeResolution,
    PlanStep,
    Reason,
    Recorded,
    RecordedKind,
    SHORT_SHA_LENGTH,
    SUBJECT_LIMIT,
    WaysOut,
    accepted_delta_matches,
    attribute_changes,
    bounded_text,
    build_hold_record,
    build_listing_record,
    change_entry,
    change_excerpt,
    compose_body,
    diff_contract,
    entry_identity,
    fix_label_entry,
    fix_label_text,
    parses_cleanly,
    provenance_text,
    render_reason,
    render_recorded,
    summarize,
    unreadable_change,
    ways_out_text,
    whole_document_change,
    with_marker,
    with_provenance,
)

BASE = """\
---
plan: sample
index_family: arabic
pr_units:
  - index: "1"
    title: "First unit"
    type: feat
    depends_on: []
    files:
      - a.py
    acceptance:
      - id: AC-1-1
        cmd: "pytest -q"
        expect: exit0
  - index: "2"
    title: "Second unit"
    type: feat
    depends_on: ["1"]
    files:
      - b.py
---

# Plan X: sample

Intro prose line one.
Intro prose line two.

## Background

Some background text.

### Sub

More background detail.

## PR 1: First unit

**Items**:

- [ ] Do the first thing.
- [ ] Do the second thing.

**Design / cross-PR notes**: some design text.

**Tests (positive + negative)**: some tests text.

**Rollback**: revert the commit.

## PR 2: Second unit

**Items**:

- [ ] Do the other unit's thing.

**Rollback**: revert the commit.

## Open decisions (human)

- [key: foo] Some question?
  - Options: (i) a · (ii) b
  - Default if unresolved: (i)
"""


def _diff(head: str, unit_index: str = "1"):
    return diff_contract(BASE, head, unit_index)


def _blocking_categories(head: str, unit_index: str = "1") -> set[str]:
    blocking, _ = _diff(head, unit_index)
    return {c.category for c in blocking}


def _reported_categories(head: str, unit_index: str = "1") -> set[str]:
    _, reported = _diff(head, unit_index)
    return {c.category for c in reported}


# --- no change ---------------------------------------------------------------

def test_identical_text_is_no_change():
    blocking, reported = _diff(BASE)
    assert blocking == []
    assert reported == []


def test_whitespace_only_reflow_is_no_change():
    head = BASE.replace("Do the first thing.\n", "Do the first thing.  \n\n")
    blocking, reported = _diff(head)
    assert blocking == []
    assert reported == []


def test_ticking_an_item_is_no_change():
    head = BASE.replace("- [ ] Do the first thing.", "- [x] Do the first thing.")
    blocking, reported = _diff(head)
    assert blocking == []
    assert reported == []


#: project-e plans 09-11 quote a PR body template, `## Changes` included, inside
#: a code fence of the unit's own section.
FENCED_BASE = BASE.replace(
    "## PR 1: First unit\n\n", "## PR 1: First unit\n\n```markdown\n## Changes\nbody template\n```\n\n",
)


def test_ticking_an_item_below_a_fenced_heading_is_no_change():
    head = FENCED_BASE.replace("- [ ] Do the first thing.", "- [x] Do the first thing.")

    assert diff_contract(FENCED_BASE, head, "1") == ([], [])


def test_an_own_body_edit_below_a_fenced_heading_is_reported():
    head = FENCED_BASE.replace("some design text.", "other design text.")

    blocking, reported = diff_contract(FENCED_BASE, head, "1")

    assert blocking == []
    assert {c.category for c in reported} == {"unit-body"}


def test_an_edit_below_a_fenced_pr_heading_belongs_to_the_owning_unit():
    """PR 2 quotes `## PR 1:` as an example; editing that example is PR 2's
    change, never PR 1's own body."""
    base = BASE.replace(
        "- [ ] Do the other unit's thing.\n",
        "- [ ] Do the other unit's thing.\n\n```markdown\n## PR 1: example\nexample text\n```\n",
    )
    head = base.replace("example text", "edited example")

    blocking, reported = diff_contract(base, head, "1")

    assert {c.location for c in blocking} == {"unit:2"}
    assert reported == []


# --- blocking ------------------------------------------------------------

def test_an_items_text_changed_is_blocking():
    head = BASE.replace("Do the first thing.", "Do the first thing, differently.")
    assert "unit-item-changed" in _blocking_categories(head)


def test_an_item_removed_is_blocking():
    head = BASE.replace("- [ ] Do the second thing.\n", "")
    assert "unit-item-changed" in _blocking_categories(head)


def test_an_acceptance_criterion_changed_and_one_removed_is_blocking():
    head = BASE.replace(
        "    acceptance:\n      - id: AC-1-1\n        cmd: \"pytest -q\"\n        expect: exit0\n",
        "    acceptance:\n      - id: AC-1-1\n        cmd: \"pytest -v\"\n        expect: exit0\n"
        "      - id: AC-1-2\n        cmd: \"echo hi\"\n        expect: exit0\n",
    )
    # AC-1-1 changed (blocking); then remove AC-1-2 again on a second head to isolate "removed"
    blocking, _ = _diff(head)
    assert any(c.location == "unit:1:acceptance:AC-1-1" and c.tier == BLOCKING for c in blocking)

    head_removed = BASE.replace(
        "    acceptance:\n      - id: AC-1-1\n        cmd: \"pytest -q\"\n        expect: exit0\n",
        "    acceptance: []\n",
    )
    blocking2, _ = _diff(head_removed)
    assert any(c.location == "unit:1:acceptance:AC-1-1" and c.tier == BLOCKING for c in blocking2)


def test_depends_on_changed_is_blocking():
    head = BASE.replace('depends_on: ["1"]', "depends_on: []")
    assert "unit-manifest" in _blocking_categories(head, unit_index="2")


def test_manifest_index_changed_is_blocking():
    head = BASE.replace('index: "1"\n    title: "First unit"', 'index: "1b"\n    title: "First unit"')
    blocking, _ = _diff(head)
    assert blocking  # the index<->heading invariant breaks -- fails closed (row 14)


def test_a_heading_title_changed_with_manifest_untouched_is_blocking():
    head = BASE.replace("## PR 1: First unit", "## PR 1: First unit (renamed)")
    assert "pr-heading" in _blocking_categories(head)


def test_the_same_index_used_by_two_headings_is_blocking():
    head = BASE.replace(
        "**Rollback**: revert the commit.\n\n## PR 2: Second unit",
        "**Rollback**: revert the commit.\n\n## PR 1: Duplicate heading\n\nstray body\n\n## PR 2: Second unit",
    )
    assert "pr-heading" in _blocking_categories(head)


def test_another_units_section_changed_is_blocking():
    head = BASE.replace("Do the other unit's thing.", "Do the other unit's thing, differently.")
    assert "other-unit" in _blocking_categories(head)


def test_another_units_files_changed_is_blocking():
    head = BASE.replace("      - b.py\n", "      - b.py\n      - c.py\n")
    assert "other-unit" in _blocking_categories(head)


def test_a_unit_added_is_blocking():
    head = BASE.replace(
        "---\n\n# Plan X",
        "  - index: \"3\"\n    title: \"Third unit\"\n---\n\n# Plan X",
    ).replace(
        "## Open decisions (human)",
        "## PR 3: Third unit\n\n**Items**:\n\n- [ ] Do a third thing.\n\n## Open decisions (human)",
    )
    assert "other-unit" in _blocking_categories(head)


def test_an_open_decisions_entry_changed_is_blocking():
    head = BASE.replace("Some question?", "Some question, rephrased?")
    assert "open-decision" in _blocking_categories(head)


def test_the_h1_changed_is_blocking():
    head = BASE.replace("# Plan X: sample", "# Plan X: sample, renamed")
    assert "h1" in _blocking_categories(head)


def test_the_intro_prose_changed_is_blocking():
    head = BASE.replace("Intro prose line two.", "Intro prose line two, edited.")
    changes = _blocking_categories(head)
    assert "h1" in changes  # h1 category covers both the H1 line and the intro (row 11)


def test_a_background_section_changed_is_blocking():
    head = BASE.replace("Some background text.", "Some background text, edited.")
    assert "other-heading" in _blocking_categories(head)


def test_a_frontmatter_key_other_than_pr_units_added_is_blocking():
    head = BASE.replace("plan: sample\n", "plan: sample\nowner: someone\n")
    assert "frontmatter-key" in _blocking_categories(head)


def test_a_mixed_type_frontmatter_key_is_unchanged_is_no_change():
    base = BASE.replace("plan: sample\n", "plan: sample\n1: x\n")
    blocking, reported = diff_contract(base, base, "1")
    assert blocking == []
    assert reported == []


def test_a_mixed_type_frontmatter_key_added_beside_a_string_key_is_blocking():
    base = BASE.replace("plan: sample\n", "plan: sample\n1: x\n")
    head = BASE.replace("plan: sample\n", "plan: sample\n1: x\ntitle: y\n")
    blocking, _ = diff_contract(base, head, "1")
    assert "frontmatter-key" in {c.category for c in blocking}


def test_a_mixed_key_unit_field_is_unchanged_is_no_change():
    base = BASE.replace(
        "  - index: \"1\"\n    title: \"First unit\"",
        "  - index: \"1\"\n    title: \"First unit\"\n    notes: {1: a, b: c}",
    )
    blocking, reported = diff_contract(base, base, "1")
    assert blocking == []
    assert reported == []


def test_a_mixed_key_unit_field_changed_is_blocking():
    base = BASE.replace(
        "  - index: \"1\"\n    title: \"First unit\"",
        "  - index: \"1\"\n    title: \"First unit\"\n    notes: {1: a, b: c}",
    )
    head = base.replace("notes: {1: a, b: c}", "notes: {1: a, b: d}")
    blocking, reported = diff_contract(base, head, "1")
    assert blocking != [] or reported != []


def test_int_and_string_spellings_of_one_key_stay_distinct_when_both_change():
    """`_canonical()`'s typed encoding must stay injective: collapsing `1`
    and `"1"` to one string key via plain `str()` would let a value change
    on ONE of them hide behind the other's unchanged value."""
    base = BASE.replace("plan: sample\n", 'plan: sample\nmeta: {1: a, "1": b}\n')
    head = BASE.replace(
        "plan: sample\n", 'plan: sample\nmeta: {1: c, "1": b}\n',
    ).replace("- [ ] Do the second thing.\n", "- [ ] Do the second thing.\n- [ ] Do a third thing.\n")
    blocking, reported = diff_contract(base, head, "1")
    assert "frontmatter-key" in {c.category for c in blocking}
    assert "unit-item-added" in {c.category for c in reported}


def test_a_frontmatter_key_changing_type_from_int_to_bool_is_blocking():
    """Native `set`/dict operations treat `1` and `True` as one key (`1 ==
    True`, same hash) -- indexing frontmatter keys that way would let this
    identity change hide behind the unrelated reported `files:` addition
    that arrives in the same head."""
    base = BASE.replace("plan: sample\n", "plan: sample\n1: foo\n")
    head = BASE.replace("plan: sample\n", "plan: sample\ntrue: foo\n").replace(
        "      - a.py\n", "      - a.py\n      - b.py\n",
    )
    blocking, reported = diff_contract(base, head, "1")
    assert "frontmatter-key" in {c.category for c in blocking}
    assert "unit-files" in {c.category for c in reported}


def test_an_unmodelled_unit_key_changing_type_from_int_to_bool_is_blocking():
    """Same collision, one level down: this unit's own manifest carries the
    mixed-type key, not the top-level frontmatter."""
    base = BASE.replace('title: "First unit"', 'title: "First unit"\n    1: foo')
    head = BASE.replace('title: "First unit"', 'title: "First unit"\n    true: foo').replace(
        "      - a.py\n", "      - a.py\n      - b.py\n",
    )
    blocking, reported = diff_contract(base, head, "1")
    assert "unattributed" in {c.category for c in blocking}
    assert "unit-files" in {c.category for c in reported}


def test_an_acceptance_value_changing_from_a_yaml_date_to_the_same_digits_quoted_is_blocking():
    """`_canonical()`'s old `default=str` fallback rendered an unquoted
    YAML date and a quoted string of the same digits identically -- both
    became the JSON string `"2026-09-17"` -- so this real type change hid
    behind the unrelated reported `files:` addition in the same head."""
    base = BASE.replace(
        "        expect: exit0\n", "        expect: exit0\n        due: 2026-09-17\n",
    )
    head = base.replace("due: 2026-09-17", 'due: "2026-09-17"').replace(
        "      - a.py\n", "      - a.py\n      - b.py\n",
    )
    blocking, reported = diff_contract(base, head, "1")
    assert "unit-acceptance-changed" in {c.category for c in blocking}
    assert "unit-files" in {c.category for c in reported}


def test_an_acceptance_value_carrying_a_changed_yaml_binary_scalar_is_blocking():
    """Regression coverage for `_canonical()`'s typed encoding on a
    constructor output type past plain str/int/float/bool/None: PyYAML's
    `!!binary` tag constructs `bytes`, which is not natively JSON
    serializable."""
    base = BASE.replace(
        "        expect: exit0\n", "        expect: exit0\n        blob: !!binary aGVsbG8=\n",
    )
    head = base.replace("aGVsbG8=", "d29ybGQ=")
    blocking, _ = diff_contract(base, head, "1")
    assert "unit-acceptance-changed" in {c.category for c in blocking}


def test_an_acceptance_value_carrying_a_changed_yaml_set_scalar_is_blocking():
    """Regression coverage for `_canonical()`'s typed encoding on PyYAML's
    `!!set` tag, which constructs a Python `set` -- unordered and, like
    `bytes`, not natively JSON serializable."""
    base = BASE.replace(
        "        expect: exit0\n", "        expect: exit0\n        tags: !!set {a: null, b: null}\n",
    )
    head = base.replace("{a: null, b: null}", "{a: null, c: null}")
    blocking, _ = diff_contract(base, head, "1")
    assert "unit-acceptance-changed" in {c.category for c in blocking}


def test_a_circular_yaml_alias_in_frontmatter_is_unparseable():
    """A valid recursive alias (`&x [*x]`) is something `yaml.safe_load()`
    happily constructs as a genuinely self-referential Python object --
    `json.dumps()` cannot serialize it (`ValueError: Circular reference
    detected`), and that must never escape `diff_contract()` as an
    exception; it must become one blocking `unparseable` change instead."""
    head = BASE.replace("plan: sample\n", "plan: sample\nrecursive: &x [*x]\n")
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_a_yaml_merge_key_in_frontmatter_is_unparseable():
    """A valid YAML merge key (`<<: *defaults`) is resolved fine by
    `yaml.safe_load()`, but this module's own per-node `_construct()` (a
    fresh `SafeConstructor` with no mapping context) cannot resolve an
    isolated merge-tagged key and raises `ConstructorError` -- also fail-
    closed, never an escaped exception."""
    head = BASE.replace(
        "plan: sample\n",
        "plan: sample\ndefaults: &defaults\n  x: 1\nmerged:\n  <<: *defaults\n  c: 2\n",
    )
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


# --- blocking, fail-closed ------------------------------------------------

def test_malformed_yaml_frontmatter_at_head_is_blocking():
    head = BASE.replace("pr_units:", "pr_units: [")
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_a_non_list_files_value_at_head_fails_closed():
    head = BASE.replace("    files:\n      - a.py\n", "    files: 5\n")
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_a_non_list_files_value_at_base_fails_closed():
    base = BASE.replace("    files:\n      - a.py\n", "    files: 5\n")
    blocking, reported = diff_contract(base, BASE, "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_a_non_list_depends_on_value_at_head_fails_closed():
    head = BASE.replace("depends_on: []\n", "depends_on: 5\n")
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_a_non_list_depends_on_value_at_base_fails_closed():
    base = BASE.replace("depends_on: []\n", "depends_on: 5\n")
    blocking, reported = diff_contract(base, BASE, "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_pr_units_missing_at_head_is_blocking():
    head = BASE.replace("pr_units:\n  - index:", "pr_units_typo:\n  - index:", 1)
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_pr_units_not_a_list_at_head_is_blocking():
    head = BASE.replace('pr_units:\n  - index: "1"', "pr_units: not-a-list\n  - index: \"1\"")
    blocking, _ = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]


def test_malformed_yaml_frontmatter_at_base_is_blocking():
    base = BASE.replace("pr_units:", "pr_units: [")
    blocking, reported = diff_contract(base, BASE, "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_pr_units_missing_at_base_is_blocking():
    base = BASE.replace("pr_units:\n  - index:", "pr_units_typo:\n  - index:", 1)
    blocking, reported = diff_contract(base, BASE, "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert reported == []


def test_a_manifest_index_changed_fails_closed_in_both_directions():
    head = BASE.replace('index: "1"\n    title: "First unit"', 'index: "1b"\n    title: "First unit"')
    for base_text, head_text in ((BASE, head), (head, BASE)):
        blocking, reported = diff_contract(base_text, head_text, "1")
        assert [c.category for c in blocking] == ["unparseable"]
        assert reported == []


def test_a_decided_value_changed_is_blocking_in_both_directions():
    base = BASE.replace("  - Default if unresolved: (i)\n", "  - Default if unresolved: (i)\n  - decided: (i)\n")
    head = base.replace("decided: (i)", "decided: (i)+(ii)")
    forward, _ = diff_contract(base, head, "2")
    reverse, _ = diff_contract(head, base, "2")
    assert [c.location for c in forward] == ["open-decision:foo"]
    assert [c.location for c in reverse] == ["open-decision:foo"]
    assert (forward[0].base_digest, forward[0].head_digest) == (reverse[0].head_digest, reverse[0].base_digest)


def test_pr_units_not_a_list_at_base_is_blocking():
    base = BASE.replace('pr_units:\n  - index: "1"', "pr_units: not-a-list\n  - index: \"1\"")
    blocking, _ = diff_contract(base, BASE, "1")
    assert [c.category for c in blocking] == ["unparseable"]


def test_a_manifest_index_whose_heading_was_deleted_is_blocking():
    head = BASE.replace("## PR 2: Second unit\n\n**Items**:\n\n- [ ] Do the other unit's thing.\n\n", "")
    blocking, _ = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]


def test_a_heading_with_no_manifest_entry_is_blocking():
    head = BASE.replace(
        "## Open decisions (human)",
        "## PR 9: Stray heading\n\n**Items**:\n\n- [ ] x\n\n## Open decisions (human)",
    )
    blocking, _ = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]


# --- reported --------------------------------------------------------------

def test_files_added_is_reported():
    head = BASE.replace("      - a.py\n", "      - a.py\n      - c.py\n")
    blocking, reported = _diff(head)
    assert blocking == []
    assert [c.category for c in reported] == ["unit-files"]


def test_files_removed_is_reported():
    head = BASE.replace("    files:\n      - a.py\n", "    files: []\n")
    assert "unit-files" in _reported_categories(head)


def test_an_own_shared_list_changed_is_blocking():
    base = BASE.replace("      - a.py\n", "      - a.py\n    shared: [docs]\n", 1).replace(
        "## PR 1: First unit", "## Docs [shared: docs]\n\nA rule.\n\n## Cross [shared: cross]\n\nAnother.\n\n## PR 1: First unit",
    )
    head = base.replace("shared: [docs]", "shared: [docs, cross]")

    blocking, _ = diff_contract(base, head, "1")

    assert [(c.category, c.location) for c in blocking] == [("unit-manifest", "unit:1:manifest:shared")]


def test_an_item_added_is_reported():
    head = BASE.replace(
        "- [ ] Do the second thing.\n",
        "- [ ] Do the second thing.\n- [ ] Do a third thing.\n",
    )
    blocking, reported = _diff(head)
    assert not any(c.category == "unit-item-changed" for c in blocking)
    assert "unit-item-added" in {c.category for c in reported}


def test_design_tests_and_rollback_prose_changed_is_reported():
    head = BASE.replace("some design text.", "some design text, revised.")
    assert "unit-body" in _reported_categories(head)


def test_a_criterion_with_a_new_id_added_is_reported():
    head = BASE.replace(
        "        expect: exit0\n  - index: \"2\"",
        "        expect: exit0\n      - id: AC-1-2\n        cmd: \"echo ok\"\n        expect: exit0\n  - index: \"2\"",
    )
    assert "unit-acceptance-added" in _reported_categories(head)


# --- identity ----------------------------------------------------------------

def test_two_different_head_values_at_one_location_yield_different_identities():
    head_a = BASE.replace("Do the first thing.", "Do the first thing A.")
    head_b = BASE.replace("Do the first thing.", "Do the first thing B.")
    blocking_a, _ = _diff(head_a)
    blocking_b, _ = _diff(head_b)
    assert blocking_a[0].category == blocking_b[0].category
    assert blocking_a[0].location == blocking_b[0].location
    assert blocking_a[0].identity != blocking_b[0].identity


def test_the_same_head_value_from_two_different_bases_yields_different_identities():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    other_base = BASE.replace("Do the first thing.", "Do the first thing, from elsewhere.")
    blocking_1, _ = _diff(head)
    blocking_2, _ = diff_contract(other_base, head, "1")
    assert blocking_1[0].location == blocking_2[0].location
    assert blocking_1[0].identity != blocking_2[0].identity


def test_the_same_location_changed_the_same_way_twice_yields_the_same_identity():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking_1, _ = _diff(head)
    blocking_2, _ = _diff(head)
    assert blocking_1[0].identity == blocking_2[0].identity


def test_an_added_and_a_removed_location_carry_tombstones_that_never_equal_a_digest():
    # Removing the first item entirely (rather than replacing its text)
    # keeps the second item aligned, so this is a clean delete+insert pair,
    # not a same-slot replace -- see `_item_changes()`'s opcode handling.
    head = BASE.replace(
        "- [ ] Do the first thing.\n- [ ] Do the second thing.\n",
        "- [ ] Do the second thing.\n- [ ] Do a brand new thing.\n",
    )
    blocking, reported = _diff(head)
    removed = next(c for c in blocking if "removed" in c.description)
    added = next(c for c in reported if c.category == "unit-item-added")
    assert removed.head_digest == added.base_digest  # both are the tombstone
    assert removed.head_digest not in {c.base_digest for c in blocking + reported if c.base_digest != removed.head_digest}


def test_two_different_locations_in_the_same_category_never_collide():
    head = BASE.replace(
        "- [ ] Do the first thing.\n- [ ] Do the second thing.\n",
        "- [ ] Do the first thing, changed.\n- [ ] Do the second thing, changed.\n",
    )
    blocking, _ = _diff(head)
    changed = [c for c in blocking if c.category == "unit-item-changed"]
    assert len(changed) == 2
    assert changed[0].location != changed[1].location
    assert changed[0].identity != changed[1].identity


# --- absence -------------------------------------------------------------

def test_absent_at_base_is_reported_as_whole_document_added():
    entry = whole_document_change(None, BASE)
    assert entry.tier == BLOCKING
    assert "added" in entry.description


def test_absent_at_head_is_reported_as_whole_document_removed():
    entry = whole_document_change(BASE, None)
    assert entry.tier == BLOCKING
    assert "removed" in entry.description


# --- rendering -------------------------------------------------------------

def test_render_reason_includes_ways_out_only_when_blocking():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, reported = _diff(head)
    text = render_reason("1", blocking, reported)
    assert "Two ways out" in text
    assert "blocking:" in text

    head2 = BASE.replace("      - a.py\n", "      - a.py\n      - c.py\n")
    blocking2, reported2 = _diff(head2)
    text2 = render_reason("1", blocking2, reported2)
    assert "Two ways out" not in text2
    assert "reported:" in text2


def test_summarize_counts_each_tier():
    assert summarize([], []) == "no change"
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, reported = _diff(head)
    assert summarize(blocking, reported) == "1 blocking"


# --- every row, in both directions -----------------------------------------

_ADD_UNIT_3 = lambda t: t.replace(  # noqa: E731
    "---\n\n# Plan X", "  - index: \"3\"\n    title: \"Third unit\"\n---\n\n# Plan X",
).replace(
    "## Open decisions (human)",
    "## PR 3: Third unit\n\n**Items**:\n\n- [ ] Do a third thing.\n\n## Open decisions (human)",
)

#: `(row, perturbation, unit, forward tier, forward category, reverse tier, reverse category)` --
#: forward is BASE -> perturbed, reverse is perturbed -> BASE.
_ROWS = [
    ("files", lambda t: t.replace("      - a.py\n", "      - a.py\n      - c.py\n"), "1",
     REPORTED, "unit-files", REPORTED, "unit-files"),
    ("item added", lambda t: t.replace("- [ ] Do the second thing.\n",
                                       "- [ ] Do the second thing.\n- [ ] Do a third thing.\n"), "1",
     REPORTED, "unit-item-added", BLOCKING, "unit-item-changed"),
    ("item text", lambda t: t.replace("Do the first thing.", "Do the first thing, changed."), "1",
     BLOCKING, "unit-item-changed", BLOCKING, "unit-item-changed"),
    ("unit body", lambda t: t.replace("some design text.", "some design text, revised."), "1",
     REPORTED, "unit-body", REPORTED, "unit-body"),
    ("unit tests body", lambda t: t.replace("some tests text.", "some tests text, revised."), "1",
     REPORTED, "unit-body", REPORTED, "unit-body"),
    ("unit rollback body", lambda t: t.replace(
        "**Rollback**: revert the commit.\n\n## PR 2", "**Rollback**: revert it.\n\n## PR 2"), "1",
     REPORTED, "unit-body", REPORTED, "unit-body"),
    ("manifest index", lambda t: t.replace('index: "1"\n    title: "First unit"', 'index: "1b"\n    title: "First unit"')
     .replace("## PR 1: First unit", "## PR 1b: First unit").replace('depends_on: ["1"]', 'depends_on: ["1b"]'),
     "2", BLOCKING, "other-unit", BLOCKING, "other-unit"),
    ("decided", lambda t: t.replace(
        "  - Default if unresolved: (i)\n", "  - Default if unresolved: (i)\n  - decided: (i)\n"), "1",
     BLOCKING, "open-decision", BLOCKING, "open-decision"),
    ("criterion id", lambda t: t.replace(
        "        expect: exit0\n  - index: \"2\"",
        "        expect: exit0\n      - id: AC-1-2\n        cmd: \"echo ok\"\n        expect: exit0\n  - index: \"2\""),
     "1", REPORTED, "unit-acceptance-added", BLOCKING, "unit-acceptance-changed"),
    ("criterion text", lambda t: t.replace('cmd: "pytest -q"', 'cmd: "pytest -v"'), "1",
     BLOCKING, "unit-acceptance-changed", BLOCKING, "unit-acceptance-changed"),
    ("manifest title", lambda t: t.replace('title: "First unit"', 'title: "First unit, renamed"'), "1",
     BLOCKING, "unit-manifest", BLOCKING, "unit-manifest"),
    ("manifest type", lambda t: t.replace("type: feat\n    depends_on: []", "type: fix\n    depends_on: []"), "1",
     BLOCKING, "unit-manifest", BLOCKING, "unit-manifest"),
    ("manifest depends_on", lambda t: t.replace('depends_on: ["1"]', "depends_on: []"), "2",
     BLOCKING, "unit-manifest", BLOCKING, "unit-manifest"),
    ("manifest profile", lambda t: t.replace("    depends_on: []\n", "    depends_on: []\n    profile: python\n"), "1",
     BLOCKING, "unit-manifest", BLOCKING, "unit-manifest"),
    ("heading title", lambda t: t.replace("## PR 1: First unit", "## PR 1: First unit (renamed)"), "1",
     BLOCKING, "pr-heading", BLOCKING, "pr-heading"),
    ("duplicate heading", lambda t: t.replace(
        "**Rollback**: revert the commit.\n\n## PR 2: Second unit",
        "**Rollback**: revert the commit.\n\n## PR 1: Duplicate heading\n\nstray body\n\n## PR 2: Second unit"),
     "2", BLOCKING, "pr-heading", BLOCKING, "pr-heading"),
    ("other unit section", lambda t: t.replace("Do the other unit's thing.", "Do the other unit's thing, again."), "1",
     BLOCKING, "other-unit", BLOCKING, "other-unit"),
    ("other unit files", lambda t: t.replace("      - b.py\n", "      - b.py\n      - c.py\n"), "1",
     BLOCKING, "other-unit", BLOCKING, "other-unit"),
    ("unit added", _ADD_UNIT_3, "1", BLOCKING, "other-unit", BLOCKING, "other-unit"),
    ("open decision", lambda t: t.replace("Some question?", "Some question, rephrased?"), "2",
     BLOCKING, "open-decision", BLOCKING, "open-decision"),
    ("h1", lambda t: t.replace("# Plan X: sample", "# Plan X: renamed"), "1",
     BLOCKING, "h1", BLOCKING, "h1"),
    ("intro", lambda t: t.replace("Intro prose line two.", "Intro prose line two, edited."), "1",
     BLOCKING, "h1", BLOCKING, "h1"),
    ("prose above the h1", lambda t: t.replace("---\n\n# Plan X", "---\n\nstray prose\n\n# Plan X"), "1",
     BLOCKING, "h1", BLOCKING, "h1"),
    ("background", lambda t: t.replace("More background detail.", "More background detail, edited."), "1",
     BLOCKING, "other-heading", BLOCKING, "other-heading"),
    ("open decisions prose", lambda t: t.replace(
        "## Open decisions (human)\n", "## Open decisions (human)\n\nOperator-only note.\n"), "2",
     BLOCKING, "other-heading", BLOCKING, "other-heading"),
    ("frontmatter key", lambda t: t.replace("plan: sample\n", "plan: sample\nowner: someone\n"), "1",
     BLOCKING, "frontmatter-key", BLOCKING, "frontmatter-key"),
]


@pytest.mark.parametrize("row", _ROWS, ids=[r[0] for r in _ROWS])
def test_each_row_lands_in_its_tier_in_both_directions(row):
    _name, perturb, unit, fwd_tier, fwd_cat, rev_tier, rev_cat = row
    head = perturb(BASE)
    assert head != BASE

    forward = diff_contract(BASE, head, unit)
    reverse = diff_contract(head, BASE, unit)

    for (blocking, reported), tier, category in ((forward, fwd_tier, fwd_cat), (reverse, rev_tier, rev_cat)):
        hit, other = (blocking, reported) if tier == BLOCKING else (reported, blocking)
        assert category in {c.category for c in hit}
        assert other == []

    fwd = next(c for c in forward[0] + forward[1] if c.category == fwd_cat)
    rev = next(c for c in reverse[0] + reverse[1] if c.category == rev_cat)
    if fwd_cat == rev_cat:
        assert (fwd.base_digest, fwd.head_digest) == (rev.head_digest, rev.base_digest)


# --- attribution: nothing differs silently ----------------------------------

def test_an_unmodelled_criterion_key_is_a_changed_criterion():
    head = BASE.replace("        expect: exit0\n  - index", "        expect: exit0\n        note: why\n  - index")
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unit-acceptance-changed"]
    assert reported == []


def test_an_unmodelled_unit_key_is_blocking():
    head = BASE.replace('    title: "First unit"\n', '    title: "First unit"\n    owner: someone\n')
    blocking, _ = _diff(head)
    assert [c.category for c in blocking] == ["unattributed"]


_KEPT = '    kept_references:\n      docs/x.md: ["「Old」"]\n'


def _with_kept(text: str, kept: str = _KEPT) -> str:
    return text.replace('    title: "First unit"\n', '    title: "First unit"\n' + kept, 1)


def test_an_own_kept_references_declared_on_the_branch_is_reported():
    """project-e plan 66-3 PR 25: the plan's shared rule had the unit removing a
    heading declare the record lines in the same PR, and the hold stopped
    it after its final audit and ship gate passed. The declaration is read
    from the base's plan, so a branch edit exempts none of this unit's lines."""
    blocking, reported = _diff(_with_kept(BASE))

    assert blocking == []
    assert [(c.category, c.location) for c in reported] == [("unit-kept-references", "unit:1:kept_references")]


def test_an_own_kept_references_changed_or_dropped_is_reported():
    base = _with_kept(BASE)
    widened = _with_kept(BASE, _KEPT.replace('["「Old」"]', '["「Old」", "§7"]'))

    for head in (widened, BASE):
        blocking, reported = diff_contract(base, head, "1")
        assert blocking == []
        assert [c.category for c in reported] == ["unit-kept-references"]


def test_an_unchanged_kept_references_reports_nothing():
    base = _with_kept(BASE)
    assert diff_contract(base, base, "1") == ([], [])


def test_another_units_kept_references_is_still_blocking():
    head = BASE.replace('    title: "Second unit"\n', '    title: "Second unit"\n' + _KEPT, 1)
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["other-unit"]
    assert reported == []


def test_a_duplicate_manifest_index_fails_closed():
    head = BASE.replace('  - index: "2"', '  - index: "1"\n    title: "Dup"\n  - index: "2"')
    blocking, _ = _diff(head)
    assert [c.category for c in blocking] == ["unparseable"]


def test_a_duplicate_decision_key_is_an_added_entry():
    head = BASE + "- [key: foo] Some question?\n"
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["open-decision:foo#2"]
    assert reported == []


def test_reordered_units_are_blocking():
    head = BASE.replace(
        "## PR 1: First unit",
        "## PR 2: Second unit\n\n**Items**:\n\n- [ ] Do the other unit's thing.\n\n"
        "**Rollback**: revert the commit.\n\n## PR 1: First unit",
    ).replace(
        "## PR 2: Second unit\n\n**Items**:\n\n- [ ] Do the other unit's thing.\n\n"
        "**Rollback**: revert the commit.\n\n## Open decisions",
        "## Open decisions",
    )
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unattributed"]
    assert reported == []


def test_a_difference_no_row_attributes_is_blocking():
    head = BASE.replace("plan: sample\n", "plan: sample  # a yaml comment\n")
    blocking, reported = _diff(head)
    assert [c.category for c in blocking] == ["unattributed"]
    assert reported == []


def test_an_unattributed_difference_still_blocks_beside_a_reported_one():
    head = BASE.replace("plan: sample\n", "plan: sample  # a yaml comment\n").replace(
        "      - a.py\n", "      - a.py\n      - c.py\n",
    )
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_a_respelled_frontmatter_value_is_blocking():
    head = BASE.replace('  - index: "2"', "  - index: '2'")
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_hash_inside_a_quoted_value_is_not_a_comment():
    base = BASE.replace('cmd: "pytest -q"', 'cmd: "grep -n \'#x\' f"')
    head = base.replace("      - a.py\n", "      - a.py\n      - c.py\n")
    blocking, reported = diff_contract(base, head, "1")
    assert blocking == []
    assert [c.category for c in reported] == ["unit-files"]


def test_a_respelling_still_blocks_beside_a_value_change_in_the_same_frontmatter():
    head = BASE.replace("plan: sample\n", 'plan: "sample"\n').replace(
        "      - a.py\n", "      - a.py\n      - c.py\n",
    )
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_a_flow_list_rewritten_as_a_block_list_is_a_respelling():
    head = BASE.replace('depends_on: ["1"]', 'depends_on:\n      - "1"')
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_hash_inside_a_block_scalar_is_a_value_not_a_comment():
    base = BASE.replace("plan: sample\n", "plan: sample\nnotes: |\n  # alpha\n  z\n")
    head = base.replace("# alpha", "# beta")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:notes"]
    assert reported == []


def test_a_new_criterion_with_a_hash_in_its_block_command_is_only_reported():
    head = BASE.replace(
        "        expect: exit0\n  - index",
        "        expect: exit0\n      - id: AC-1-2\n        cmd: |\n          pytest -q  # fast\n"
        "        expect: exit0\n  - index",
    )
    blocking, reported = _diff(head)
    assert blocking == []
    assert [c.category for c in reported] == ["unit-acceptance-added"]


def test_a_reorder_among_duplicate_files_blocks_beside_an_addition():
    base = BASE.replace("      - a.py\n", "      - a.py\n      - a.py\n      - c.py\n")
    head = BASE.replace("      - a.py\n", "      - a.py\n      - c.py\n      - a.py\n      - d.py\n")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["order:unit:1:files"]
    assert [c.category for c in reported] == ["unit-files"]


def test_two_unparseable_heads_differing_inside_a_quoted_value_have_different_identities():
    head_1 = BASE.replace("pr_units:", "pr_unitz:").replace('cmd: "pytest -q"', 'cmd: "a  b"')
    head_2 = head_1.replace('"a  b"', '"a b"')
    first, _ = _diff(head_1)
    second, _ = _diff(head_2)
    assert first[0].identity != second[0].identity


def test_a_whole_document_identity_keeps_whitespace_inside_a_value():
    plan_1 = BASE.replace('cmd: "pytest -q"', 'cmd: "a  b"')
    plan_2 = plan_1.replace('"a  b"', '"a b"')
    assert whole_document_change(None, plan_1).identity != whole_document_change(None, plan_2).identity
    ticked = BASE.replace("- [ ] Do the first thing.", "- [x] Do the first thing.")
    assert whole_document_change(None, BASE).identity == whole_document_change(None, ticked).identity


def _add_file(text: str) -> str:
    return text.replace("      - a.py\n", "      - a.py\n      - c.py\n")


def test_a_moved_comment_still_blocks_beside_a_reported_change():
    base = BASE.replace("plan: sample\n", "# note\nplan: sample\n")
    head = _add_file(BASE.replace("plan: sample\n", "plan: sample\n# note\n"))
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_an_equal_scalar_respelled_and_reordered_keys_block_beside_a_reported_change():
    base = BASE.replace("plan: sample\n", "plan: sample\nversion: 01\n")
    head = _add_file(BASE.replace(
        "plan: sample\nindex_family: arabic\n", "index_family: arabic\nplan: sample\nversion: 1\n",
    ))
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_reordered_keys_inside_a_unit_entry_are_blocking():
    head = BASE.replace('    title: "First unit"\n    type: feat\n', '    type: feat\n    title: "First unit"\n')
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_comment_beside_an_item_shifted_by_an_insert_is_not_a_change():
    base = BASE.replace("      - a.py\n", "      - a.py  # keep\n")
    head = BASE.replace("      - a.py\n", "      - z.py\n      - a.py  # keep\n")
    blocking, reported = diff_contract(base, head, "1")
    assert blocking == []
    assert [c.category for c in reported] == ["unit-files"]


def test_a_file_appended_after_an_inline_comment_is_only_reported():
    base = BASE.replace("      - a.py\n", "      - a.py  # keep\n")
    head = base.replace("      - a.py  # keep\n", "      - a.py  # keep\n      - c.py\n")
    blocking, reported = diff_contract(base, head, "1")
    assert blocking == []
    assert [c.category for c in reported] == ["unit-files"]


def test_an_inline_comment_moved_to_another_key_is_blocking():
    base = BASE.replace("plan: sample\n", "plan: sample  # c\n")
    head = BASE.replace("index_family: arabic\n", "index_family: arabic  # c\n")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_another_units_index_respelled_blocks_beside_a_reported_change():
    base = BASE.replace('index: "2"', "index: 02")
    head = _add_file(base.replace("index: 02", "index: 2"))
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_a_respelling_the_owning_row_normalizes_away_still_blocks():
    head = _add_file(BASE.replace('index: "1"', "index: 1"))
    blocking, reported = _diff(head)
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_a_depends_on_item_respelled_is_blocking():
    head = BASE.replace('depends_on: ["1"]', "depends_on: [1]")
    blocking, reported = diff_contract(BASE, head, "2")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_duplicate_unchanged_key_blocks_beside_a_reported_change():
    head = _add_file(BASE.replace(
        '    title: "First unit"\n', '    title: "First unit"\n    title: "First unit"\n',
    ))
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_a_duplicate_key_alone_is_blocking():
    head = BASE.replace('    title: "First unit"\n', '    title: "First unit"\n    title: "First unit"\n')
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_duplicate_key_with_a_different_value_is_the_owning_rows_alone():
    """The duplicate's value actually changes what row 7 reads (the last
    occurrence wins), so row 7 already reports it -- no second, redundant
    `frontmatter:text` entry for the same edit."""
    head = BASE.replace(
        '    title: "First unit"\n', '    title: "First unit"\n    title: "Renamed"\n',
    )
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.category for c in blocking] == ["unit-manifest"]
    assert reported == []


def test_an_explicit_null_field_added_is_blocking():
    head = _add_file(BASE.replace('    depends_on: []\n', '    depends_on: []\n    profile: null\n'))
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_an_explicit_null_acceptance_added_is_blocking():
    head = BASE.replace('    depends_on: []\n', '    depends_on: []\n    acceptance: null\n')
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_duplicate_unchanged_key_in_another_unit_is_blocking():
    head = BASE.replace('    title: "Second unit"\n', '    title: "Second unit"\n    title: "Second unit"\n')
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_an_unmodelled_key_added_is_not_duplicated_by_the_frontmatter_residual():
    head = BASE.replace('    depends_on: []\n', '    depends_on: []\n    owner: someone\n')
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.category for c in blocking] == ["unattributed"]
    assert [c.location for c in blocking] == ["unit:1:manifest-key:owner"]
    assert reported == []


def test_an_empty_files_item_blocks_beside_a_reported_addition():
    head = BASE.replace("      - a.py\n", "      - a.py\n      - \"\"\n      - c.py\n")
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-files"]


def test_an_empty_files_item_alone_is_blocking():
    head = BASE.replace("      - a.py\n", "      - a.py\n      - \"\"\n")
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_whitespace_only_files_item_alone_is_blocking():
    head = BASE.replace("      - a.py\n", "      - a.py\n      - \"   \"\n")
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_an_empty_depends_on_item_alone_is_blocking():
    head = BASE.replace('depends_on: ["1"]', 'depends_on: ["1", ""]')
    blocking, reported = diff_contract(BASE, head, "2")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_a_dropped_files_item_respelled_is_blocking():
    base = BASE.replace("      - a.py\n", "      - a.py\n      - \"\"\n")
    head = base.replace('- ""', '- "   "')
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_another_units_empty_files_item_is_the_owning_rows_alone():
    """Row 9 serializes another unit's whole raw entry, unfiltered by
    `_strs()` -- it already sees this, so no second, redundant
    `frontmatter:text` entry for the same edit."""
    head = BASE.replace("      - b.py\n", "      - b.py\n      - \"\"\n")
    blocking, reported = diff_contract(BASE, head, "1")
    assert [c.category for c in blocking] == ["other-unit"]
    assert reported == []


def test_files_null_to_empty_list_blocks_beside_a_reported_item():
    base = BASE.replace("    files:\n      - a.py\n", "    files: null\n")
    head = base.replace("    files: null\n", "    files: []\n").replace(
        "- [ ] Do the second thing.\n", "- [ ] Do the second thing.\n- [ ] Do a third thing.\n",
    )
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert [c.category for c in reported] == ["unit-item-added"]


def test_files_null_to_empty_list_alone_is_blocking():
    base = BASE.replace("    files:\n      - a.py\n", "    files: null\n")
    head = base.replace("    files: null\n", "    files: []\n")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_depends_on_null_to_empty_list_alone_is_blocking():
    base = BASE.replace("depends_on: []\n", "depends_on: null\n")
    head = base.replace("depends_on: null\n", "depends_on: []\n")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_acceptance_null_to_empty_list_alone_is_blocking():
    base = BASE.replace(
        '    acceptance:\n      - id: AC-1-1\n        cmd: "pytest -q"\n        expect: exit0\n',
        "    acceptance: null\n",
    )
    head = base.replace("    acceptance: null\n", "    acceptance: []\n")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["frontmatter:text"]
    assert reported == []


def test_files_null_to_a_real_list_is_the_owning_rows_alone():
    """A genuine value change (not merely a shape change) is what row 1
    already reports -- no second, redundant `frontmatter:text` entry."""
    base = BASE.replace("    files:\n      - a.py\n", "    files: null\n")
    blocking, reported = diff_contract(base, BASE, "1")
    assert blocking == []
    assert [c.category for c in reported] == ["unit-files"]


def test_reordered_files_are_blocking():
    base = BASE.replace("      - a.py\n", "      - a.py\n      - c.py\n")
    head = BASE.replace("      - a.py\n", "      - c.py\n      - a.py\n")
    blocking, reported = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["order:unit:1:files"]
    assert reported == []


@pytest.mark.parametrize("region,old,new", [
    ("background", "Some background text.", "- [ ] a background task"),
    ("intro", "Intro prose line one.", "- [ ] an intro task"),
    ("other unit body", "**Rollback**: revert the commit.\n\n## Open", "**Rollback**: revert the commit.\n\n- [ ] a rollback step\n\n## Open"),
])
def test_a_checkbox_ticked_outside_items_is_a_change(region, old, new):
    base = BASE.replace(old, new)
    head = base.replace("- [ ] a", "- [x] a")
    blocking, reported = diff_contract(base, head, "1")
    assert blocking, region
    assert reported == []


def test_an_h1_inside_a_later_code_block_is_not_the_h1():
    base = BASE.replace("# Plan X: sample\n", "").replace(
        "Some background text.", "Some background text.\n\n```\n# not a heading\n```",
    )
    head = base.replace("Intro prose line one.", "Intro prose line one, edited.")
    blocking, _ = diff_contract(base, head, "1")
    assert [c.location for c in blocking] == ["intro"]


# --- fail-closed identity ----------------------------------------------------

def test_two_different_unparseable_heads_have_different_identities():
    head_1 = BASE.replace("pr_units:", "pr_unitz:")
    head_2 = head_1 + "\nmore text\n"
    first, _ = _diff(head_1)
    second, _ = _diff(head_2)
    assert first[0].identity != second[0].identity
    assert _TOMBSTONE not in (first[0].base_digest, first[0].head_digest)


def test_an_unreadable_document_is_blocking():
    entry = unreadable_change("git show failed", "abc present", "def unreadable: git show failed")
    assert entry.tier == BLOCKING
    assert "could not be read" in entry.description


def test_the_same_read_failure_at_two_heads_has_two_identities():
    first = unreadable_change("git show failed", "abc present", "def unreadable: git show failed")
    second = unreadable_change("git show failed", "abc present", "fed unreadable: git show failed")
    assert first.base_digest != first.head_digest
    assert first.identity != second.identity


def test_whitespace_inside_a_structured_value_is_part_of_its_identity():
    base = BASE.replace('cmd: "pytest -q"', 'cmd: "a  b"')
    head = BASE.replace('cmd: "pytest -q"', 'cmd: "a b"')
    forward, _ = diff_contract(base, head, "1")
    reverse, _ = diff_contract(head, base, "1")
    assert [c.category for c in forward] == ["unit-acceptance-changed"]
    assert forward[0].base_digest != forward[0].head_digest
    assert forward[0].identity != reverse[0].identity


# --- the measured blocking shapes (Background) -------------------------------

def test_rewriting_a_later_units_spec_and_a_decided_decision_is_blocking():
    base = BASE.replace("  - Default if unresolved: (i)\n", "  - Default if unresolved: (i)\n  - decided: (i)\n")
    head = base.replace("Do the other unit's thing.", "Do the other unit's thing.\n- [ ] Enforce a new condition.").replace(
        "decided: (i)", "decided: (i)+(ii)",
    )
    blocking, _ = diff_contract(base, head, "1")
    assert {"other-unit", "open-decision"} <= {c.category for c in blocking}


def test_replacing_an_own_item_removing_a_file_and_adding_a_criterion_is_blocking():
    head = BASE.replace("Do the first thing.", "Reuse the existing thing.").replace(
        "    files:\n      - a.py\n", "    files: []\n",
    ).replace(
        "        expect: exit0\n  - index: \"2\"",
        "        expect: exit0\n      - id: AC-1-2\n        cmd: \"echo ok\"\n        expect: exit0\n  - index: \"2\"",
    )
    blocking, reported = _diff(head)
    assert "unit-item-changed" in {c.category for c in blocking}
    assert {"unit-files", "unit-acceptance-added"} <= {c.category for c in reported}


def test_moving_an_item_between_units_is_blocking():
    head = BASE.replace("- [ ] Do the second thing.\n", "").replace(
        "- [ ] Do the other unit's thing.\n", "- [ ] Do the other unit's thing.\n- [ ] Do the second thing.\n",
    )
    for unit in ("1", "2"):
        blocking, _ = diff_contract(BASE, head, unit)
        assert blocking, unit


# --- post-condition: the table partitions the whole document -----------------

_REGION_PERTURBATIONS = {
    "frontmatter": lambda t: t.replace("plan: sample\n", "plan: sample-renamed\n"),
    "prose above the h1": lambda t: t.replace("---\n\n# Plan X", "---\n\nstray prose\n\n# Plan X"),
    "h1": lambda t: t.replace("# Plan X: sample", "# Plan X: sample!"),
    "intro": lambda t: t.replace("Intro prose line one.", "Intro prose line, one!"),
    "background-heading": lambda t: t.replace("## Background", "## Background!"),
    "background-body": lambda t: t.replace("Some background text.", "Some background text!"),
    "pr1-heading": lambda t: t.replace("## PR 1: First unit", "## PR 1: First unit!"),
    "pr1-items": lambda t: t.replace("Do the first thing.", "Do the first thing!"),
    "pr1-body": lambda t: t.replace("some tests text.", "some tests text!"),
    "pr2-heading": lambda t: t.replace("## PR 2: Second unit", "## PR 2: Second unit!"),
    "pr2-items": lambda t: t.replace("Do the other unit's thing.", "Do the other unit's thing!"),
    "pr2-body": lambda t: t.replace("**Rollback**: revert the commit.\n\n## Open", "**Rollback**: revert it.\n\n## Open"),
    "open-decisions-heading": lambda t: t.replace("## Open decisions (human)", "## Open decisions (humans)"),
    "open-decisions-entry": lambda t: t.replace("Some question?", "Some question?!"),
    "open-decisions-prose": lambda t: t.replace(
        "## Open decisions (human)\n", "## Open decisions (human)\n\nOperator-only note.\n"),
}


@pytest.mark.parametrize("unit", ["1", "2"])
@pytest.mark.parametrize("region", sorted(_REGION_PERTURBATIONS))
def test_every_perturbed_region_lands_in_exactly_one_list(region, unit):
    head = _REGION_PERTURBATIONS[region](BASE)
    assert head != BASE
    blocking, reported = diff_contract(BASE, head, unit)
    assert bool(blocking) != bool(reported), (region, unit, blocking, reported)
    identities = [c.identity for c in blocking + reported]
    assert len(identities) == len(set(identities))


# --- PR 4: hold records (docs/plans/07-contract-gate.md) -------------------

def test_plan_change_resolution_has_accept_and_reject():
    assert PlanChangeResolution.ACCEPT.value == "accept"
    assert PlanChangeResolution.REJECT.value == "reject"


def test_change_entry_and_entry_identity_roundtrip():
    blocking, _reported = _diff(BASE.replace("Do the first thing.", "Do the first thing, changed."))
    entry = change_entry(blocking[0])
    assert entry_identity(entry) == blocking[0].identity


def test_build_hold_record_carries_both_blobs_and_every_entry():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.").replace(
        "      - a.py\n", "      - a.py\n      - c.py\n",
    )
    blocking, reported = _diff(head)
    assert blocking and reported  # both tiers present in this fixture

    record = build_hold_record(
        base_sha="base-sha", base_blob="base-blob", head_sha="head-sha", head_blob="head-blob",
        blocking=blocking, reported=reported,
    )
    assert record["base_sha"] == "base-sha"
    assert record["base_blob"] == "base-blob"
    assert record["head_sha"] == "head-sha"
    assert record["head_blob"] == "head-blob"
    assert len(record["entries"]) == len(blocking) + len(reported)
    identities = {entry_identity(e) for e in record["entries"]}
    assert identities == {c.identity for c in blocking + reported}


def test_accepted_delta_matches_on_the_blob_fast_path():
    """Both recorded blobs still matching the current document is enough,
    even with no entries recorded at all (a moved-base-unmoved-delta
    case)."""
    record = {"base_blob": "b1", "head_blob": "h1", "entries": []}
    assert accepted_delta_matches(record, base_blob="b1", head_blob="h1", blocking=[], reported=[]) is True


def test_accepted_delta_matches_requires_both_blobs_for_the_fast_path():
    """A moved base with an unmoved head is a DIFFERENT delta -- both
    halves of the blob pair must hold, and with a genuinely different
    fresh delta (so the identity path fails too), only the blob pair
    could have passed this."""
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, reported = _diff(head)
    record = build_hold_record(
        base_sha="b", base_blob="b1", head_sha="h", head_blob="h1", blocking=blocking, reported=reported,
    )
    other_head = BASE.replace("Do the first thing.", "Do the first thing, differently.")
    other_blocking, other_reported = _diff(other_head)
    assert accepted_delta_matches(
        record, base_blob="b2", head_blob="h1", blocking=other_blocking, reported=other_reported,
    ) is False


def test_accepted_delta_matches_on_identity_equality_when_blobs_moved():
    """The unit branch synced with the trunk -- the merge base (and so the
    base blob) moved, but the delta itself is unchanged, so the identity
    set still matches."""
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, reported = _diff(head)
    record = build_hold_record(
        base_sha="old-base", base_blob="old-blob", head_sha="h", head_blob="head-blob",
        blocking=blocking, reported=reported,
    )
    assert accepted_delta_matches(
        record, base_blob="new-blob", head_blob="head-blob", blocking=blocking, reported=reported,
    ) is True


def test_accepted_delta_matches_fails_when_a_new_entry_was_never_read():
    """An identity in the fresh delta the record does not carry is
    contract the operator never read -- an added Item on top of an
    already-accepted text change."""
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, reported = _diff(head)
    record = build_hold_record(
        base_sha="b", base_blob="bb", head_sha="h", head_blob="hh", blocking=blocking, reported=reported,
    )
    head2 = head.replace(
        "- [ ] Do the second thing.\n", "- [ ] Do the second thing.\n- [ ] A brand new item.\n",
    )
    blocking2, reported2 = _diff(head2)
    assert accepted_delta_matches(
        record, base_blob="different", head_blob="different", blocking=blocking2, reported=reported2,
    ) is False


_NEW_ITEM = ("- [ ] Do the second thing.\n", "- [ ] Do the second thing.\n- [ ] A brand new item.\n")
_NEW_CRITERION = (
    '        expect: exit0\n  - index: "2"',
    '        expect: exit0\n      - id: AC-1-2\n        cmd: "ruff check"\n        expect: exit0\n'
    '  - index: "2"',
)
_CHANGED_ITEM = ("Do the first thing.", "Do the first thing, changed.")


def _record_for(head: str) -> dict:
    blocking, reported = _diff(head)
    return build_hold_record(
        base_sha="b", base_blob="bb", head_sha="h", head_blob="hh", blocking=blocking, reported=reported,
    )


def _matches(record: dict, head: str) -> bool:
    blocking, reported = _diff(head)
    return accepted_delta_matches(
        record, base_blob="different", head_blob="different", blocking=blocking, reported=reported,
    )


def test_accepted_delta_matches_fails_on_a_withdrawn_item_with_the_rest_kept():
    """An identity in the record the fresh delta no longer carries is
    contract the operator read and the unit then withdrew -- a NON-EMPTY
    strict subset of the record (the changed Item kept, the added Item
    reverted) must not pass a containment-shaped check."""
    accepted = BASE.replace(*_CHANGED_ITEM).replace(*_NEW_ITEM)
    reverted = BASE.replace(*_CHANGED_ITEM)
    record = _record_for(accepted)
    fresh_blocking, fresh_reported = _diff(reverted)
    fresh_ids = {c.identity for c in fresh_blocking + fresh_reported}
    recorded_ids = {entry_identity(e) for e in record["entries"]}
    assert fresh_ids and fresh_ids < recorded_ids
    assert _matches(record, reverted) is False


def test_accepted_delta_matches_fails_on_a_withdrawn_criterion_with_the_rest_kept():
    accepted = BASE.replace(*_CHANGED_ITEM).replace(*_NEW_CRITERION)
    reverted = BASE.replace(*_CHANGED_ITEM)
    assert accepted != BASE.replace(*_CHANGED_ITEM)
    record = _record_for(accepted)
    fresh_blocking, fresh_reported = _diff(reverted)
    fresh_ids = {c.identity for c in fresh_blocking + fresh_reported}
    assert fresh_ids and fresh_ids < {entry_identity(e) for e in record["entries"]}
    assert _matches(record, reverted) is False


def test_accepted_delta_matches_fails_on_a_criterion_added_after_the_acceptance():
    accepted = BASE.replace(*_CHANGED_ITEM)
    record = _record_for(accepted)
    assert _matches(record, accepted.replace(*_NEW_CRITERION)) is False


def test_accepted_delta_matches_fails_on_a_complete_withdrawal():
    """An empty fresh delta against a non-empty record is a strict subset
    too."""
    record = _record_for(BASE.replace(*_NEW_ITEM))
    assert _matches(record, BASE) is False


def test_accepted_delta_matches_takes_no_fast_path_on_unread_blobs():
    """A record whose blob reads failed (`None`) must not match a check
    whose reads failed the same way -- a failed read is never a pass."""
    head = BASE.replace(*_CHANGED_ITEM)
    blocking, reported = _diff(head)
    record = build_hold_record(
        base_sha="b", base_blob=None, head_sha="h", head_blob=None, blocking=blocking, reported=reported,
    )
    other_blocking, other_reported = _diff(BASE.replace("Do the first thing.", "Do it differently."))
    assert accepted_delta_matches(
        record, base_blob=None, head_blob=None, blocking=other_blocking, reported=other_reported,
    ) is False


def test_accepted_delta_matches_fails_on_a_re_edit_of_the_same_location():
    """Same category and location, different value digests -- re-editing
    an already-accepted location must hold again, not pass through."""
    head1 = BASE.replace("Do the first thing.", "Do the first thing, v1.")
    blocking1, reported1 = _diff(head1)
    record = build_hold_record(
        base_sha="b", base_blob="bb", head_sha="h", head_blob="hh", blocking=blocking1, reported=reported1,
    )
    head2 = BASE.replace("Do the first thing.", "Do the first thing, v2.")
    blocking2, reported2 = _diff(head2)
    assert accepted_delta_matches(
        record, base_blob="different", head_blob="different", blocking=blocking2, reported=reported2,
    ) is False


def test_parses_cleanly_on_a_valid_document():
    assert parses_cleanly(BASE) is None


def test_parses_cleanly_names_the_reason_for_a_broken_document():
    assert parses_cleanly("not a plan at all") is not None


# --- PR 1: the bound on a composed body (docs/plans/11-plan-self-correction.md) --

_LOCATION = "the `contract_listing` record of .reasona/log/dev/plan/pr-1/ledger.json"
_MARKER = "<!-- reasona:plan-contract:0123456789abcdef -->"


def _many(count: int, tier: str, *, prefix: str = "entry", width: int = 90) -> list[ContractChange]:
    """`count` distinct entries whose description lines are `width` wide."""
    return [
        ContractChange(
            category="unit-item-changed", tier=tier, location=f"unit:1:{tier}#{i}",
            description=f"{prefix} {i:05d} " + "x" * width, base_digest=f"b{i}", head_digest=f"h{i}",
        )
        for i in range(count)
    ]


def _entries(changes: list[ContractChange]) -> list[dict]:
    return [change_entry(c) for c in changes]


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _listed(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.startswith("  - "))


def test_a_small_hold_lists_every_entry_and_no_count_line():
    blocking, reported = _many(3, BLOCKING), _many(2, REPORTED)
    body = compose_body([Reason("1", blocking, reported)], listing_location=_LOCATION, marker=_MARKER)
    assert body == render_reason("1", blocking, reported)
    assert _listed(body) == 5
    assert "not listed" not in body


def test_a_small_stale_acceptance_lists_every_entry_and_no_count_line():
    fresh, withdrawn = _many(2, BLOCKING), _entries(_many(2, BLOCKING, prefix="gone"))
    body = compose_body(
        [Reason("1", fresh, []), Recorded("withdrawn since the acceptance:", withdrawn, RecordedKind.WITHDRAWN), "explained."],
        listing_location=_LOCATION, marker=_MARKER,
    )
    assert _listed(body) == 4
    assert "withdrawn since the acceptance:" in body
    assert body.endswith("explained.")
    assert "not listed" not in body


def test_a_many_entry_hold_renders_within_the_limit_and_counts_the_rest():
    blocking, reported = _many(1200, BLOCKING), _many(1200, REPORTED)
    body = compose_body([Reason("1", blocking, reported)], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert "(1200 blocking, 1200 reported)" in body  # the header still describes the whole delta
    assert ways_out_text() in body
    last = body.splitlines()[-1]
    listed_blocking = body.split("reported:")[0].count("  - ")
    listed_reported = _listed(body) - listed_blocking
    assert last == (
        f"entries not listed: {1200 - listed_blocking} blocking, {1200 - listed_reported} reported; "
        f"the full lists are in {_LOCATION}"
    )
    assert 0 < listed_blocking < 1200 and 0 < listed_reported < 1200


def test_the_lists_share_the_room_and_each_shows_a_prefix():
    blocking, reported = _many(1200, BLOCKING), _many(1200, REPORTED)
    body = compose_body([Reason("1", blocking, reported)], listing_location=_LOCATION)
    blocking_lines = [ln for ln in body.split("reported:")[0].splitlines() if ln.startswith("  - ")]
    reported_lines = [ln for ln in body.split("reported:")[1].splitlines() if ln.startswith("  - ")]
    assert abs(len(blocking_lines) - len(reported_lines)) <= 1
    assert blocking_lines == [f"  - {c.description}" for c in blocking[:len(blocking_lines)]]
    assert reported_lines == [f"  - {c.description}" for c in reported[:len(reported_lines)]]


def test_a_stale_acceptance_of_two_near_limit_lists_composes_within_the_limit():
    """Each rendering alone is near `BODY_LIMIT`; only the composed body is
    bounded, with its explanatory text and the ways out whole."""
    fresh = _many(700, BLOCKING)
    withdrawn = _entries(_many(700, BLOCKING, prefix="gone"))
    assert _size(render_reason("1", fresh, [])) > BODY_LIMIT - 4_000
    assert _size(render_recorded("withdrawn since the acceptance:", withdrawn)) > BODY_LIMIT - 4_000
    explained = "PR 1 was accepted earlier, but the plan contract changed again since."

    body = compose_body(
        [Reason("1", fresh, []), Recorded("withdrawn since the acceptance:", withdrawn, RecordedKind.WITHDRAWN), explained],
        listing_location=_LOCATION, marker=_MARKER,
    )

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert explained in body
    assert ways_out_text() in body
    assert "withdrawn since the acceptance:" in body
    counts = body.splitlines()[-1]
    assert "withdrawn" in counts and "blocking" in counts and _LOCATION in counts


def test_an_acceptance_body_is_bounded_and_carries_its_note():
    accepted = _many(1500, BLOCKING) + _many(1500, REPORTED)
    note = "plan contract: the operator accepted this change via --accept-plan-change 1"
    body = compose_body(
        [Reason("1", accepted[:1500], accepted[1500:], ways_out=WaysOut.OMIT), note],
        listing_location=_LOCATION, marker=_MARKER,
    )
    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert note in body
    assert ways_out_text() not in body


def test_a_still_held_reason_bounds_its_recorded_list():
    recorded = _entries(_many(1500, BLOCKING)) + _entries(_many(1500, REPORTED))
    head = "PR 1 is still held at abc."
    body = compose_body(
        [head, Recorded("recorded:", recorded, RecordedKind.RECORDED), ways_out_text()], listing_location=_LOCATION,
    )
    assert _size(body) <= BODY_LIMIT
    assert body.startswith(head + "\nrecorded:\n")
    assert ways_out_text() in body
    # Recorded entries count under the tier they carry.
    assert "blocking" in body.splitlines()[-1] and "reported" in body.splitlines()[-1]
    assert "withdrawn" not in body.splitlines()[-1]


def test_the_marker_is_counted_against_the_bound():
    entries = _many(1200, REPORTED)
    with_reserve = compose_body([Reason("1", [], entries)], listing_location=_LOCATION, marker="<!-- m -->" * 400)
    without = compose_body([Reason("1", [], entries)], listing_location=_LOCATION)
    assert _listed(with_reserve) < _listed(without)
    assert _size(with_marker("<!-- m -->" * 400, with_reserve)) <= BODY_LIMIT


def test_a_body_is_never_cut_inside_its_fixed_parts():
    fixed = "fixed text " * 2_000  # fits alone; the entries do not fit beside it
    body = compose_body(
        [fixed, Reason("1", _many(5, BLOCKING, width=20_000), []), "closing text."],
        listing_location=_LOCATION, marker=_MARKER,
    )
    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert fixed in body
    assert ways_out_text() in body
    assert "closing text." in body
    assert body.splitlines()[-1].startswith("entries not listed: ")


def test_fixed_parts_past_the_limit_are_rejected_not_returned():
    huge = "fixed text " * 8_000  # alone past the bound
    with pytest.raises(FixedPartsTooLarge):
        compose_body(
            [huge, Reason("1", _many(5, BLOCKING), []), "closing text."], listing_location=_LOCATION, marker=_MARKER,
        )


def test_fixed_parts_and_marker_together_past_the_limit_are_rejected():
    fixed = "x" * (BODY_LIMIT - 100)
    with pytest.raises(FixedPartsTooLarge):
        compose_body([fixed, Reason("1", _many(3, BLOCKING), [])], listing_location=_LOCATION, marker=_MARKER)


def test_bounded_text_keeps_small_text_and_clips_large_text_to_the_limit():
    assert bounded_text("short") == "short"
    clipped = bounded_text("한글" * 10_000)
    assert _size(clipped) <= FIXED_TEXT_LIMIT
    assert clipped.endswith(" ... [clipped]")
    body = compose_body([clipped, Reason("1", _many(5, BLOCKING), [])], listing_location=_LOCATION, marker=_MARKER)
    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT


def test_bounded_text_never_exceeds_a_limit_it_accepts():
    suffix_size = _size(" ... [clipped]")
    text = "x" * 100
    for limit in (suffix_size, suffix_size + 1, 50, 99):
        clipped = bounded_text(text, limit)
        assert _size(clipped) <= limit
        assert clipped.endswith(" ... [clipped]")
    assert bounded_text(text, suffix_size) == " ... [clipped]"
    assert bounded_text(text, 100) == text  # fits whole: not clipped


def test_bounded_text_rejects_a_limit_below_the_clipping_suffix():
    suffix_size = _size(" ... [clipped]")
    for limit in (-1, 0, 1, suffix_size - 1):
        with pytest.raises(ValueError):
            bounded_text("x" * 100, limit)
    # The limit is judged on its own, not on whether this text needs clipping.
    with pytest.raises(ValueError):
        bounded_text("short", suffix_size - 1)


def test_the_bound_is_measured_in_bytes():
    korean = [
        ContractChange(
            category="c", tier=REPORTED, location=f"l{i}", description=f"항목 {i} " + "변경" * 40,
            base_digest="b", head_digest="h",
        )
        for i in range(2000)
    ]
    body = compose_body([Reason("1", [], korean)], listing_location=_LOCATION, marker=_MARKER)
    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert 0 < _listed(body) < 2000


def test_without_a_ledger_the_count_line_names_no_location():
    body = compose_body([Reason("1", [], _many(1200, REPORTED))], listing_location=None)
    assert body.splitlines()[-1].startswith("entries not listed: ")
    assert "contract_listing" not in body


def test_an_entrys_identity_survives_the_composer_and_the_record():
    blocking = _many(1200, BLOCKING)
    before = [c.identity for c in blocking]
    compose_body([Reason("1", blocking, [])], listing_location=_LOCATION)
    assert [c.identity for c in blocking] == before

    record = build_listing_record(head_sha="h", body=ListingBody.HOLD, blocking=blocking, reported=[])
    assert [entry_identity(e) for e in record["blocking"]] == before


def test_render_reason_kept_shortens_the_listing_not_the_header():
    blocking, reported = _many(4, BLOCKING), _many(3, REPORTED)
    text = render_reason("1", blocking, reported, kept=(1, 0))
    assert "(4 blocking, 3 reported)" in text
    assert _listed(text) == 1
    assert "reported:" not in text
    assert ways_out_text() in text


def test_render_recorded_lists_entries_under_its_label():
    entries = _entries(_many(3, BLOCKING))
    assert render_recorded("recorded:", entries).splitlines()[0] == "recorded:"
    assert _listed(render_recorded("recorded:", entries)) == 3
    assert _listed(render_recorded("recorded:", entries, 2)) == 2
    assert render_recorded("recorded:", []) == ""
    assert render_recorded("recorded:", entries, 0) == ""


def test_build_listing_record_carries_every_list_whole():
    blocking, reported = _many(3, BLOCKING), _many(2, REPORTED)
    gone = _entries(_many(2, BLOCKING, prefix="gone"))
    record = build_listing_record(
        head_sha="head", body=ListingBody.STALE_ACCEPTANCE, blocking=blocking, reported=reported, withdrawn=gone,
    )
    assert record["head_sha"] == "head"
    assert record["body"] == "stale_acceptance"
    assert record["blocking"] == _entries(blocking)
    assert record["reported"] == _entries(reported)
    assert record["withdrawn"] == gone
    assert record["recorded"] == []


def test_a_listing_record_is_not_a_hold_record():
    record = build_listing_record(head_sha="h", body=ListingBody.REPORTED, blocking=[], reported=_many(1, REPORTED))
    assert "entries" not in record and "base_blob" not in record


def test_accepted_delta_matches_is_the_same_with_and_without_a_listing_record():
    head = BASE.replace(*_CHANGED_ITEM)
    blocking, reported = _diff(head)
    hold = build_hold_record(
        base_sha="b", base_blob="bb", head_sha="h", head_blob="hh", blocking=blocking, reported=reported,
    )
    listing = build_listing_record(head_sha="h", body=ListingBody.HOLD, blocking=blocking, reported=reported)
    other_blocking, other_reported = _diff(BASE.replace("Do the first thing.", "Do it differently."))

    for kwargs in (
        {"base_blob": "different", "head_blob": "different", "blocking": blocking, "reported": reported},
        {"base_blob": "bb", "head_blob": "hh", "blocking": other_blocking, "reported": other_reported},
        {"base_blob": "x", "head_blob": "y", "blocking": other_blocking, "reported": other_reported},
    ):
        assert accepted_delta_matches({**hold, "contract_listing": listing}, **kwargs) == (
            accepted_delta_matches(hold, **kwargs)
        )


# --- PR 2: the changed text (docs/plans/11-plan-self-correction.md) -----------

_EXCERPT_INDENT = " " * 6
_GRAMMAR = "The grammar is optional indent, an optional - bullet marker, then the tag, as the parser reads it."
_ELISION_RE = re.compile(r"\[… (\d+) (characters?|words?) not shown …\]")


def _direct(
    category: str, base: str | None, head: str | None, *, location: str = "loc", tier: str = BLOCKING,
    description: str = "d",
) -> ContractChange:
    return ContractChange(
        category=category, tier=tier, location=location, description=description, base_digest="b",
        head_digest="h", base_value=base, head_value=head,
    )


def _excerpted(
    count: int, tier: str, *, prefix: str = "entry", width: int = 0, span: int = 700,
) -> list[ContractChange]:
    """`count` entries whose two sides each exceed `EXCERPT_LIMIT`, so every
    excerpt is two full-size lines."""
    return [
        ContractChange(
            category="unit-manifest", tier=tier, location=f"unit:1:{prefix}#{i}",
            description=f"{prefix} {i:05d} " + "x" * width, base_digest=f"b{i}", head_digest=f"h{i}",
            base_value="a" * span, head_value="b" * span,
        )
        for i in range(count)
    ]


def _has_excerpt(body: str, prefix: str) -> list[bool]:
    """For each entry line of `body` beginning `prefix`, whether an excerpt follows it."""
    lines = body.splitlines()
    return [
        i + 1 < len(lines) and lines[i + 1].startswith(f"{_EXCERPT_INDENT}base: ")
        for i, line in enumerate(lines) if line.startswith(f"  - {prefix}")
    ]


def test_an_items_text_change_shows_both_sides_of_the_changed_words():
    base = BASE.replace("Do the first thing.", _GRAMMAR)
    head = base.replace("optional indent", "indentation required")
    blocking, _reported = diff_contract(base, head, "1")
    (change,) = [c for c in blocking if c.category == "unit-item-changed"]

    base_line, head_line = change_excerpt(change)

    assert base_line.startswith("base: … ") and head_line.startswith("head: … ")
    assert "is optional indent, an optional - bullet …" in base_line
    assert "is indentation required, an optional - bullet …" in head_line


def test_a_removed_item_shows_its_base_side_only():
    blocking, _reported = _diff(BASE.replace("- [ ] Do the second thing.\n", ""))
    (change,) = [c for c in blocking if c.category == "unit-item-changed"]
    assert change.head_value is None
    assert change_excerpt(change) == ["base: - [ ] Do the second thing."]


def test_an_added_item_shows_its_head_side_only():
    _blocking, reported = _diff(BASE.replace("- [ ] Do the second thing.\n", "- [ ] Do the second thing.\n- [ ] Do a third.\n"))
    (change,) = [c for c in reported if c.category == "unit-item-added"]
    assert change_excerpt(change) == ["head: - [ ] Do a third."]


def test_a_changed_acceptance_criterion_shows_its_two_canonical_values():
    blocking, _reported = _diff(BASE.replace('cmd: "pytest -q"', 'cmd: "pytest -x"'))
    (change,) = [c for c in blocking if c.category == "unit-acceptance-changed"]
    base_line, head_line = change_excerpt(change)
    assert base_line.startswith("base: ") and "pytest -q" in base_line and "pytest -x" not in base_line
    assert head_line.startswith("head: ") and "pytest -x" in head_line and "pytest -q" not in head_line


def test_a_structured_difference_between_a_long_prefix_and_suffix_shows_on_both_sides():
    shared_head, shared_tail = "P" * 900, "S" * 900
    change = _direct(
        "unit-acceptance-changed", f"{shared_head}old-cmd{shared_tail}", f"{shared_head}new-cmd{shared_tail}",
    )

    base_line, head_line = change_excerpt(change)

    assert "old-cmd" in base_line and "new-cmd" in head_line
    for line in (base_line, head_line):
        assert len(line) <= EXCERPT_LIMIT
        assert line.split(": ", 1)[1].startswith("…") and line.endswith("…")  # the cut shared text is marked
        assert "P" * 100 not in line and "S" * 100 not in line
    assert base_line[len("base: "):] != head_line[len("head: "):]


def test_a_structured_span_over_the_cap_keeps_its_ends_and_counts_what_it_left_out():
    span = "".join(f"{i:04d}" for i in range(400))
    change = _direct("unit-manifest", span, "short")

    base_line, head_line = change_excerpt(change)

    assert head_line == "head: short"
    assert len(base_line) <= EXCERPT_LIMIT
    assert base_line.startswith(f"base: {span[:20]}") and base_line.endswith(span[-20:])
    marker = _ELISION_RE.search(base_line)
    assert marker is not None and marker.group(2) == "characters"
    shown = len(base_line) - len("base: ") - len(marker.group(0))
    assert int(marker.group(1)) == len(span) - shown


def test_a_prose_span_over_the_cap_counts_the_words_it_left_out():
    span = " ".join(f"w{i}" for i in range(300))
    change = _direct("unit-body", f"lead {span} tail", "lead tail")

    base_line, _head_line = change_excerpt(change)

    assert len(base_line) <= EXCERPT_LIMIT
    marker = _ELISION_RE.search(base_line)
    assert marker is not None and marker.group(2) == "words"
    body = base_line[len("base: … "):-len(" …")]
    head_words, tail_words = body.split(marker.group(0))[0].split(), body.split(marker.group(0))[1].split()
    assert head_words[0] == "w0" and tail_words[-1] == "w299"
    assert int(marker.group(1)) == 300 - len(head_words) - len(tail_words)


def test_an_entry_longer_than_the_cap_is_cut_on_both_sides_and_says_so():
    change = _direct("unit-manifest", "a" * 900, "b" * 900)
    lines = change_excerpt(change)
    assert len(lines) == 2
    for line in lines:
        assert len(line) <= EXCERPT_LIMIT
        assert _ELISION_RE.search(line)


def test_a_span_under_the_cap_renders_whole_with_no_elision_marker():
    change = _direct("unit-manifest", "x" * 50 + "OLD" + "y" * 50, "x" * 50 + "NEW" + "y" * 50)
    for line in change_excerpt(change):
        assert "not shown" not in line
    assert change_excerpt(_direct("unit-body", "a b c", "a b d")) == ["base: a b c", "head: a b d"]


def test_a_files_change_lists_the_paths_added_and_removed():
    """project-e plan 65-3: the two whole lists, cut in the middle, did not show
    which paths had changed."""
    change = _direct("unit-files", json.dumps(["a.py", "src/kept_file.rs"]), json.dumps(["docs/new_guide.md", "src/kept_file.rs"]))

    assert change_excerpt(change) == ["added: docs/new_guide.md", "removed: a.py"]


def test_a_files_change_that_only_adds_has_no_removed_line():
    change = _direct("unit-files", json.dumps(["a.py"]), json.dumps(["a.py", "b.py"]))

    assert change_excerpt(change) == ["added: b.py"]


def test_a_long_files_change_lists_what_fits_and_counts_the_rest():
    added = [f"crates/target-flow/src/module_{i:03d}.rs" for i in range(200)]
    change = _direct("unit-files", json.dumps([]), json.dumps(added))

    (line,) = change_excerpt(change)

    assert len(line) <= EXCERPT_LIMIT
    shown = line[len("added: "):].rsplit(" (+", 1)[0].split(", ")
    assert shown == added[: len(shown)]
    assert line.endswith(f" (+{len(added) - len(shown)} more)")


def test_plain_text_undoes_what_inert_escaped():
    text = "crates/tas_flow/[x]*`y`~ $5 & <a> back\\slash \\_ end"

    assert plan_contract.plain_text(plan_contract._inert(text)) == text
    assert plan_contract.plain_text("no markup here") == "no markup here"


def test_an_unattributed_entry_at_an_order_location_shows_a_structured_excerpt():
    base = BASE.replace("      - a.py\n", "      - a.py\n      - c.py\n")
    head = BASE.replace("      - a.py\n", "      - c.py\n      - a.py\n")
    blocking, _reported = diff_contract(base, head, "1")
    (change,) = [c for c in blocking if c.category == "unattributed"]
    assert change.location.startswith("order:")

    base_line, head_line = change_excerpt(change)

    assert json.dumps([["a.py", 1], ["c.py", 1]]) in base_line
    assert json.dumps([["c.py", 1], ["a.py", 1]]) in head_line


@pytest.mark.parametrize("change", [
    _direct("unparseable", "x", "y"),
    _direct("unattributed", "x", "y", location="document"),
    _direct("document", "x", "y", location="document"),
    unreadable_change("git failed", "abc present", "def unreadable: boom"),
    whole_document_change(None, BASE),
    whole_document_change(BASE, None),
])
def test_a_none_kind_entry_renders_no_excerpt(change):
    assert change_excerpt(change) == []


def test_an_unparseable_plan_renders_no_excerpt():
    blocking, _reported = diff_contract(BASE, "no frontmatter at all", "1")
    assert [c.category for c in blocking] == ["unparseable"]
    assert change_excerpt(blocking[0]) == []


def test_a_whitespace_only_reflow_produces_no_entry_and_no_excerpt():
    blocking, reported = _diff(BASE.replace("Do the first thing.\n", "Do   the  first thing.  \n\n"))
    assert blocking == [] and reported == []


def test_an_entry_without_values_has_no_excerpt():
    assert change_excerpt(_direct("unit-body", None, None)) == []


def test_an_excerpt_is_capped_whatever_its_kind_and_shape():
    for category, kind in _EXCERPT_KINDS.items():
        if kind is plan_contract._ExcerptKind.SET:
            continue  # its values are lists: test_a_long_files_change_lists_what_fits_and_counts_the_rest
        for base, head in (("a" * 2000, "b" * 2000), ("a " * 1000, "b " * 1000), (None, "c" * 2000), ("d" * 2000, None)):
            for line in change_excerpt(_direct(category, base, head, location="loc")):
                assert len(line) <= EXCERPT_LIMIT


def test_change_entry_carries_the_excerpt_outside_the_identity():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, _reported = _diff(head)
    entry = change_entry(blocking[0])
    assert entry["excerpt"] == change_excerpt(blocking[0]) != []
    assert entry_identity(entry) == blocking[0].identity
    assert json.loads(json.dumps(entry)) == entry


def test_the_kept_values_do_not_change_a_changes_identity_or_equality():
    plain = ContractChange("unit-body", BLOCKING, "l", "d", "b", "h")
    valued = _direct("unit-body", "old", "new", location="l", description="d")
    assert plain.identity == valued.identity
    assert plain == valued


def test_a_hold_recorded_before_and_after_this_change_compares_equal():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, reported = _diff(head)
    record = build_hold_record(
        base_sha="b", base_blob="bb", head_sha="h", head_blob="hh", blocking=blocking, reported=reported,
    )
    legacy = {**record, "entries": [{k: v for k, v in e.items() if k != "excerpt"} for e in record["entries"]]}

    assert [entry_identity(e) for e in legacy["entries"]] == [entry_identity(e) for e in record["entries"]]
    for kwargs in (
        {"base_blob": "x", "head_blob": "y", "blocking": blocking, "reported": reported},
        {"base_blob": "x", "head_blob": "y", "blocking": [], "reported": []},
    ):
        assert accepted_delta_matches(legacy, **kwargs) == accepted_delta_matches(record, **kwargs)


def test_a_record_written_without_excerpts_renders_its_descriptions():
    head = BASE.replace("Do the first thing.", "Do the first thing, changed.")
    blocking, _reported = _diff(head)
    legacy = {k: v for k, v in change_entry(blocking[0]).items() if k != "excerpt"}
    assert render_recorded("recorded:", [legacy]) == f"recorded:\n  - {blocking[0].description}"
    body = compose_body([Recorded("recorded:", [legacy], RecordedKind.RECORDED)], listing_location=_LOCATION)
    assert body == f"recorded:\n  - {blocking[0].description}"


def test_a_recorded_entry_with_a_malformed_excerpt_renders_its_description_alone():
    entry = {**change_entry(_direct("unit-body", "a", "b")), "excerpt": "not a list"}
    assert render_recorded("recorded:", [entry]) == "recorded:\n  - d"
    assert render_recorded("recorded:", [{**entry, "excerpt": [3, None]}]) == "recorded:\n  - d"


def test_render_reason_shows_the_excerpt_under_each_entry_in_both_tiers():
    blocking = [_direct("unit-body", "old text", "new text", description="first", tier=BLOCKING)]
    reported = [_direct("unit-body", "older", "newer", description="second", tier=REPORTED)]

    text = render_reason("1", blocking, reported)

    assert text.split("\n")[1:8] == [
        "blocking:", "  - first", f"{_EXCERPT_INDENT}base: old text", f"{_EXCERPT_INDENT}head: new text",
        "reported:", "  - second", f"{_EXCERPT_INDENT}base: older",
    ]
    assert f"{_EXCERPT_INDENT}head: newer" in text


def test_render_reason_excerpted_keeps_the_excerpt_of_the_leading_entries_only():
    blocking = [_direct("unit-body", "a", "b", description=f"b{i}", tier=BLOCKING) for i in range(2)]
    reported = [_direct("unit-body", "a", "b", description=f"r{i}", tier=REPORTED) for i in range(2)]
    text = render_reason("1", blocking, reported, excerpted=3)
    assert _has_excerpt(text, "b") == [True, True]
    assert _has_excerpt(text, "r") == [True, False]


def test_a_small_stale_acceptance_renders_every_entry_with_its_excerpt():
    fresh = [_direct("unit-body", "x1", "y1", description=f"fresh {i}") for i in range(2)]
    withdrawn = _entries([_direct("unit-body", "x2", "y2", description=f"gone {i}") for i in range(2)])
    body = compose_body(
        [Reason("1", fresh, []), Recorded("withdrawn since the acceptance:", withdrawn, RecordedKind.WITHDRAWN), "explained."],
        listing_location=_LOCATION, marker=_MARKER,
    )
    assert _has_excerpt(body, "fresh") == [True, True]
    assert _has_excerpt(body, "gone") == [True, True]
    assert "not listed" not in body and body.endswith("explained.")


def test_an_excerpt_with_an_unclosed_fence_and_comment_leaves_what_follows_readable():
    hostile = _direct(
        "unit-body", "keep ``` open <!-- never closed ~~~ ", "keep open", description="hostile entry",
    )
    after = _direct("unit-body", "p", "q", description="entry after the hostile one")

    body = compose_body([Reason("1", [hostile, after], [])], listing_location=_LOCATION)

    assert "```" not in body and "<!--" not in body and "~~~" not in body
    assert "&lt;!--" in body and "\\`\\`\\`" in body
    assert body.index("hostile entry") < body.index("entry after the hostile one") < body.index(ways_out_text())
    for line in body.splitlines():
        if "keep" in line:
            assert line.startswith(_EXCERPT_INDENT)


_UNESCAPED_DELIMITER_RE = re.compile(r"(?<!\\)(?:\\\\)*[`~*_\[\]$<]")


@pytest.mark.parametrize("raw", [
    "a\\`b", "<!-- x", "```\nfence", "&lt;", "~~~ t", "x\\", "*open", "closes*", "_open", "[open", "closes](/target)",
    "$open", "closes$", "\\*already escaped\\*",
])
def test_inert_text_carries_no_construct_that_opens(raw):
    inert = plan_contract._inert(raw)
    assert "\n" not in inert
    assert _UNESCAPED_DELIMITER_RE.search(inert) is None
    assert "<" not in inert


@pytest.mark.parametrize(("base_tail", "head_tail"), [
    ("*open", "closes*"), ("_open", "closes_"), ("[open", "closes](/target)"), ("$open", "closes$"),
])
def test_a_delimiter_opened_on_the_base_line_cannot_close_on_the_head_line(base_tail, head_tail):
    """The base and head lines of one entry are one paragraph, so an
    unescaped delimiter at the end of one and the start of the other would
    pair across them and render the text between as emphasis, a link or
    math."""
    change = _direct("unit-body", f"keep {base_tail} end", f"keep {head_tail} end", description="entry")

    body = compose_body([Reason("1", [change], [])], listing_location=_LOCATION)

    lines = [line for line in body.splitlines() if line.startswith(_EXCERPT_INDENT)]
    assert len(lines) == 2
    for line in lines:
        assert _UNESCAPED_DELIMITER_RE.search(line) is None
    assert ways_out_text() in body


def test_a_body_over_the_limit_drops_excerpts_before_any_description_line():
    entries = _excerpted(80, BLOCKING)
    full = render_reason("1", entries, [])
    assert _size(full) > BODY_LIMIT

    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert "not listed" not in body
    assert _listed(body) == 80  # every description line is still there
    has = _has_excerpt(body, "entry")
    assert 0 < sum(has) < 80
    assert has == [True] * sum(has) + [False] * (80 - sum(has))  # the last entries gave theirs up first
    assert ways_out_text() in body


def test_a_body_that_only_just_fits_with_excerpts_keeps_them_all():
    entries = _excerpted(40, BLOCKING)
    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)
    assert _has_excerpt(body, "entry") == [True] * 40
    assert body == render_reason("1", entries, [])


def test_the_count_line_applies_only_once_every_excerpt_is_gone():
    entries = _excerpted(1200, BLOCKING, width=90)
    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert f"{_EXCERPT_INDENT}base: " not in body
    assert body.splitlines()[-1].startswith("entries not listed: ")
    assert 0 < _listed(body) < 1200


def test_a_worst_case_stale_acceptance_gives_up_the_withdrawn_excerpts_first():
    """Both lists carry full excerpts and only their descriptions fit: the
    withdrawn list, last in the body, loses its excerpts while the fresh
    delta keeps every one of its own."""
    fresh = _excerpted(30, BLOCKING, prefix="fresh")
    withdrawn = _entries(_excerpted(60, BLOCKING, prefix="gone"))
    parts = [Reason("1", fresh, []), Recorded("withdrawn since the acceptance:", withdrawn, RecordedKind.WITHDRAWN), "explained."]

    body = compose_body(parts, listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert _has_excerpt(body, "fresh") == [True] * 30
    gone = _has_excerpt(body, "gone")
    assert len(gone) == 60 and 0 < sum(gone) < 60
    assert not any(gone[sum(gone):])
    assert "not listed" not in body and body.endswith("explained.")


def test_a_stale_acceptance_gives_up_every_withdrawn_excerpt_before_any_fresh_one():
    fresh = _excerpted(80, BLOCKING, prefix="fresh")
    withdrawn = _entries(_excerpted(20, BLOCKING, prefix="gone"))
    parts = [Reason("1", fresh, []), Recorded("withdrawn since the acceptance:", withdrawn, RecordedKind.WITHDRAWN)]

    body = compose_body(parts, listing_location=_LOCATION, marker=_MARKER)

    assert _has_excerpt(body, "gone") == [False] * 20
    kept = _has_excerpt(body, "fresh")
    assert kept[0] and not kept[-1] and len(kept) == 80
    assert "not listed" not in body


def test_every_change_call_names_its_category_as_a_literal_and_the_table_lists_it():
    """Read from the source: a category added without an excerpt kind fails
    here, and so does a call that passes its category through a variable."""
    tree = ast.parse(inspect.getsource(plan_contract))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_change"
    ]
    assert calls
    for call in calls:
        assert call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
        assert all(keyword.arg != "category" for keyword in call.keywords)
    assert {call.args[0].value for call in calls} == set(_EXCERPT_KINDS)


def test_a_prose_marker_counts_only_words_wholly_inside_the_omitted_middle():
    span = "y" * 300 + " " + " ".join(f"w{i}" for i in range(300))
    change = _direct("unit-body", f"lead {span} tail", "lead tail")

    base_line, _head_line = change_excerpt(change)

    marker = _ELISION_RE.search(base_line)
    assert marker is not None and marker.group(2) == "words"
    shown_tail = base_line[marker.end():].split()
    assert all(word.startswith("w") or word == "…" for word in shown_tail)
    shown_words = [w for w in shown_tail if w.startswith("w")]
    assert int(marker.group(1)) == 300 - len(shown_words)  # the cut "y" word is not counted


def test_a_prose_marker_counts_characters_when_only_a_fragment_of_a_word_is_left_out():
    change = _direct("unit-body", "lead " + "x" * 1000 + " tail", "lead tail")

    base_line, _head_line = change_excerpt(change)

    assert len(base_line) <= EXCERPT_LIMIT
    marker = _ELISION_RE.search(base_line)
    assert marker is not None and marker.group(2) == "characters"
    shown = base_line.count("x")
    assert int(marker.group(1)) == 1000 - shown


# --- PR 3: the commit behind a change (docs/plans/11-plan-self-correction.md) ---

_FIRST_ITEM = "Do the first thing."
_SECOND_ITEM = "Do the second thing."
_BROKEN = BASE.replace("plan: sample", "plan: [unclosed")


def _step(index: int, parent: str, text: str, subject: str | None = None) -> PlanStep:
    return PlanStep(
        sha=f"{index:x}".ljust(40, "0"), subject=subject or f"commit {index}", text=text, parent_text=parent,
    )


def _chain(*texts: str) -> list[PlanStep]:
    """One step per consecutive pair of `texts`, oldest first."""
    return [_step(i + 1, parent, text) for i, (parent, text) in enumerate(zip(texts, texts[1:]))]


def _attributed(base: str, head: str, steps: list[PlanStep]) -> dict[str, str | None]:
    """Each entry of the delta `base` -> `head`, by location, with the sha it is attributed to."""
    blocking, reported = diff_contract(base, head, "1")
    delta = blocking + reported
    return {
        c.location: None if step is None else step.sha
        for c, step in zip(delta, attribute_changes(steps, delta, unit_index="1"))
    }


def test_a_change_made_in_the_second_of_three_commits_is_attributed_to_it():
    t1 = BASE.replace("Some background text.", "Some background text, revised.")
    t2 = t1.replace(_FIRST_ITEM, "Do the first thing, revised.")
    t3 = t2.replace("some design text", "some design text, revised")
    steps = _chain(BASE, t1, t2, t3)

    attributed = _attributed(BASE, t3, steps)

    assert attributed["unit:1:items#0"] == steps[1].sha
    assert set(attributed.values()) == {step.sha for step in steps}  # each commit owns its own change


def test_a_location_changed_twice_is_attributed_to_the_commit_that_produced_its_head_value():
    t1 = BASE.replace(_FIRST_ITEM, "Do the first thing, once.")
    t2 = t1.replace("once", "twice")
    steps = _chain(BASE, t1, t2)

    assert _attributed(BASE, t2, steps) == {"unit:1:items#0": steps[1].sha}


def test_a_location_changed_and_changed_back_is_attributed_to_the_last_commit_to_make_the_value():
    t1 = BASE.replace(_FIRST_ITEM, "Do the first thing, once.")
    t2 = t1.replace(", once", "")
    t3 = t2.replace(_SECOND_ITEM, "Do the second thing, revised.")
    steps = _chain(BASE, t1, t2, t3)

    assert _attributed(BASE, t3, steps) == {"unit:1:items#1": steps[2].sha}


def _main_appends_an_item(text: str) -> str:
    return text.replace(f"- [ ] {_SECOND_ITEM}\n", f"- [ ] {_SECOND_ITEM}\n- [ ] Main appended this.\n")


def _main_prepends_an_item(text: str) -> str:
    return text.replace("**Items**:\n\n", "**Items**:\n\n- [ ] Main prepended this.\n", 1)


def test_a_change_made_before_a_sync_merge_is_attributed_to_its_own_commit_not_to_the_merge():
    """The delta is read against main's new tip, so it holds only what the
    unit did; the merge's own diff against the unit's previous state holds
    what main brought in, and matches nothing of the delta."""
    unit = BASE.replace(_FIRST_ITEM, "Do the first thing, revised.")
    main_tip = _main_appends_an_item(BASE)
    merged = _main_appends_an_item(unit)
    steps = [_step(1, BASE, unit), _step(2, unit, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {"unit:1:items#0": steps[0].sha}


def test_a_change_the_merge_makes_itself_is_attributed_to_the_merge():
    """A conflict resolution: main and the unit both rewrote the Item, and
    the merge commit wrote a third text."""
    unit = BASE.replace(_FIRST_ITEM, "Do the first thing, the unit's way.")
    main_tip = BASE.replace(_FIRST_ITEM, "Do the first thing, main's way.")
    resolved = BASE.replace(_FIRST_ITEM, "Do the first thing, resolved.")
    steps = [_step(1, BASE, unit), _step(2, unit, resolved, subject="Merge origin/main")]

    assert _attributed(main_tip, resolved, steps) == {"unit:1:items#0": steps[1].sha}


def test_an_item_main_inserted_before_the_change_is_attributed_to_its_own_commit_never_the_merges():
    """Main's insertion moves the unit's edit from position 1 to position 2
    in the delta, which is read against main's tip, but not in the unit
    commit's own diff. The merge, whose diff shows only the insertion, is
    not named for it."""
    unit = BASE.replace(_SECOND_ITEM, "Do the second thing, revised.")
    main_tip = _main_prepends_an_item(BASE)
    merged = _main_prepends_an_item(unit)
    steps = [_step(1, BASE, unit), _step(2, unit, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {"unit:1:items#2": steps[0].sha}


def test_an_item_the_unit_added_after_main_inserted_one_before_is_attributed_to_its_own_commit():
    unit = BASE.replace(f"- [ ] {_SECOND_ITEM}\n", f"- [ ] {_SECOND_ITEM}\n- [ ] The unit added this.\n")
    main_tip = _main_prepends_an_item(BASE)
    merged = _main_prepends_an_item(unit)
    steps = [_step(1, BASE, unit), _step(2, unit, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {"unit:1:items#new@3": steps[0].sha}


def test_an_item_the_unit_removed_after_main_inserted_one_before_is_attributed_to_its_own_commit():
    unit = BASE.replace(f"- [ ] {_SECOND_ITEM}\n", "")
    main_tip = _main_prepends_an_item(BASE)
    merged = _main_prepends_an_item(unit)
    steps = [_step(1, BASE, unit), _step(2, unit, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {"unit:1:items#2": steps[0].sha}


def test_two_items_the_unit_removed_in_different_commits_keep_their_own_commits_after_main_inserted_one():
    first = BASE.replace(f"- [ ] {_FIRST_ITEM}\n", "")
    both = first.replace(f"- [ ] {_SECOND_ITEM}\n", "")
    main_tip = _main_prepends_an_item(BASE)
    merged = both.replace("**Items**:\n\n", "**Items**:\n\n- [ ] Main prepended this.\n", 1)
    steps = [_step(1, BASE, first), _step(2, first, both), _step(3, both, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {
        "unit:1:items#1": steps[0].sha, "unit:1:items#2": steps[1].sha,
    }


def test_two_items_changed_to_the_same_text_in_two_commits_after_main_inserted_one_are_unattributed():
    """The position-free key of each Item's entry matches both commits, and
    the shifted position of the first equals the second commit's own
    position: naming the second commit for both would be wrong for one."""
    same = "Do the same thing."
    first = BASE.replace(_FIRST_ITEM, same)
    both = first.replace(_SECOND_ITEM, same)
    main_tip = _main_prepends_an_item(BASE)
    merged = _main_prepends_an_item(both)
    steps = [_step(1, BASE, first), _step(2, first, both), _step(3, both, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {"unit:1:items#1": None, "unit:1:items#2": None}


def test_two_items_changed_to_the_same_text_in_one_commit_after_main_inserted_one_keep_that_commit():
    same = "Do the same thing."
    both = BASE.replace(_FIRST_ITEM, same).replace(_SECOND_ITEM, same)
    main_tip = _main_prepends_an_item(BASE)
    merged = _main_prepends_an_item(both)
    steps = [_step(1, BASE, both), _step(2, both, merged, subject="Merge origin/main")]

    assert _attributed(main_tip, merged, steps) == {
        "unit:1:items#1": steps[0].sha, "unit:1:items#2": steps[0].sha,
    }


def test_an_item_whose_position_shifted_within_a_step_is_unattributed():
    inserted = BASE.replace(f"- [ ] {_FIRST_ITEM}\n", f"- [ ] Added at the front.\n- [ ] {_FIRST_ITEM}\n")
    edited = inserted.replace(_SECOND_ITEM, "Do the second thing, revised.")
    steps = _chain(BASE, inserted, edited)

    attributed = _attributed(BASE, edited, steps)

    assert attributed["unit:1:items#1"] is None  # the edit is at #2 in its own step
    assert attributed["unit:1:items#new@0"] == steps[0].sha


def test_a_step_that_does_not_parse_leaves_the_changes_it_would_have_produced_unattributed():
    broken = _BROKEN.replace(_FIRST_ITEM, "Do the first thing, revised.")
    repaired = BASE.replace(_FIRST_ITEM, "Do the first thing, revised.")
    steps = _chain(BASE, broken, repaired)

    assert _attributed(BASE, repaired, steps) == {"unit:1:items#0": None}


def test_an_unparseable_head_is_attributed_to_the_commit_that_broke_the_document():
    steps = _chain(BASE, BASE.replace(_FIRST_ITEM, "Do the first thing, revised."), _BROKEN)

    assert _attributed(BASE, _BROKEN, steps) == {"document": steps[1].sha}


def test_no_steps_leave_every_change_unattributed():
    blocking, reported = _diff(BASE.replace(_FIRST_ITEM, "Do the first thing, revised."))

    assert attribute_changes([], blocking + reported, unit_index="1") == [None]


def test_a_change_no_step_produced_is_unattributed_beside_one_that_was():
    t1 = BASE.replace(_FIRST_ITEM, "Do the first thing, revised.")
    steps = _chain(BASE, t1)
    head = t1.replace(_SECOND_ITEM, "Do the second thing, but not in a commit.")

    assert _attributed(BASE, head, steps) == {"unit:1:items#0": steps[0].sha, "unit:1:items#1": None}


def test_the_provenance_line_names_the_short_sha_and_the_subject():
    step = _step(0xABCDEF, BASE, BASE, subject="fix:  the   grammar")

    assert step.sha.startswith("abcdef0") and SHORT_SHA_LENGTH == 7
    assert provenance_text(step) == "commit: abcdef0 fix: the grammar"


def test_an_unattributed_change_is_rendered_as_unattributed():
    assert provenance_text(None) == "commit: unattributed"


def test_a_long_subject_is_capped_with_a_mark():
    line = provenance_text(_step(1, BASE, BASE, subject="x" * (SUBJECT_LIMIT * 3)))

    subject = line.split(" ", 2)[2]
    assert len(subject) == SUBJECT_LIMIT and subject.endswith("…")
    exact = "y" * SUBJECT_LIMIT
    assert provenance_text(_step(1, BASE, BASE, subject=exact)).endswith(f" {exact}")


def test_provenance_sits_outside_a_changes_identity_and_equality():
    plain = _direct("unit-body", "old", "new", location="l", description="d")
    (named,) = with_provenance([plain], [_step(1, BASE, BASE)])

    assert named.provenance == provenance_text(_step(1, BASE, BASE))
    assert named == plain and named.identity == plain.identity
    assert plain.provenance is None


def test_render_reason_shows_the_provenance_under_each_entry_above_its_excerpt():
    blocking = with_provenance(
        [_direct("unit-body", "old", "new", description="entry one")], [_step(0xA, BASE, BASE, subject="Fix it")],
    )
    reported = with_provenance(
        [_direct("unit-item-added", None, "added", tier=REPORTED, description="entry two")], [None],
    )

    text = render_reason("1", blocking, reported)

    assert (
        f"  - entry one\n{_EXCERPT_INDENT}commit: a000000 Fix it\n{_EXCERPT_INDENT}base: old\n{_EXCERPT_INDENT}head: new"
    ) in text
    assert f"  - entry two\n{_EXCERPT_INDENT}commit: unattributed\n{_EXCERPT_INDENT}head: added" in text


def test_a_change_nobody_attributed_renders_no_provenance_line():
    change = _direct("unit-body", "old", "new", description="entry")

    assert render_reason("1", [change], []).splitlines()[2:4] == ["  - entry", f"{_EXCERPT_INDENT}base: old"]


def test_a_subject_holding_a_fence_and_a_comment_renders_inertly():
    hostile = "```\n<!-- never closed"
    (change,) = with_provenance([_direct("unit-body", "a", "b", description="entry")], [_step(1, BASE, BASE, subject=hostile)])

    body = compose_body([Reason("1", [change], []), "closing text"], listing_location=_LOCATION)

    assert "```" not in body and "<!--" not in body
    assert body.endswith("closing text") and ways_out_text() in body


def test_change_entry_carries_the_provenance_outside_the_identity():
    (change,) = with_provenance([_direct("unit-body", "old", "new")], [_step(1, BASE, BASE, subject="Fix it")])

    entry = change_entry(change)

    assert entry["provenance"] == "commit: 1000000 Fix it"
    assert entry_identity(entry) == change.identity
    assert change_entry(_direct("unit-body", "old", "new"))["provenance"] is None


def test_a_record_written_without_provenance_still_loads_compares_and_renders():
    blocking, reported = _diff(BASE.replace(_FIRST_ITEM, "Do the first thing, revised."))
    named = with_provenance(blocking + reported, [_step(1, BASE, BASE)])
    record = build_hold_record(
        base_sha="b", base_blob="bb", head_sha="h", head_blob="hh", blocking=named, reported=[],
    )
    legacy = {**record, "entries": [{k: v for k, v in e.items() if k != "provenance"} for e in record["entries"]]}

    assert [entry_identity(e) for e in legacy["entries"]] == [entry_identity(e) for e in record["entries"]]
    for kwargs in (
        {"base_blob": "x", "head_blob": "y", "blocking": blocking, "reported": reported},
        {"base_blob": "x", "head_blob": "y", "blocking": [], "reported": []},
    ):
        assert accepted_delta_matches(legacy, **kwargs) == accepted_delta_matches(record, **kwargs)
    assert "commit: 1000000 commit 1" in render_recorded("recorded:", record["entries"])
    assert "commit:" not in render_recorded("recorded:", legacy["entries"])


def test_a_recorded_entry_with_a_malformed_provenance_renders_its_description_alone():
    entry = {**change_entry(_direct("unit-body", "a", "b")), "excerpt": [], "provenance": ["not", "a", "string"]}

    assert render_recorded("recorded:", [entry]) == "recorded:\n  - d"


def _named(changes: list[ContractChange]) -> list[ContractChange]:
    return with_provenance(changes, [_step(i, BASE, BASE, subject=f"subject {i}") for i in range(len(changes))])


def _provenance_lines(body: str) -> int:
    return sum(1 for line in body.splitlines() if line.startswith(f"{_EXCERPT_INDENT}commit: "))


def test_a_body_over_the_limit_drops_excerpts_before_any_provenance_line():
    entries = _named(_excerpted(80, BLOCKING))
    assert _size(render_reason("1", entries, [])) > BODY_LIMIT

    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert "not listed" not in body
    assert _listed(body) == _provenance_lines(body) == 80  # every entry keeps its provenance line
    assert f"{_EXCERPT_INDENT}base: " in body
    assert body.count(f"{_EXCERPT_INDENT}base: ") < 80  # and some excerpts are gone


def test_a_provenance_line_goes_only_with_the_entry_the_count_line_replaces():
    entries = _named(_excerpted(1200, BLOCKING, width=90))

    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert body.splitlines()[-1].startswith("entries not listed: ")
    assert 0 < _listed(body) < 1200
    assert _provenance_lines(body) == _listed(body)
    assert f"{_EXCERPT_INDENT}base: " not in body


def test_a_recorded_list_keeps_its_provenance_lines_when_it_gives_up_its_excerpts():
    withdrawn = _entries(_named(_excerpted(80, BLOCKING, prefix="gone")))
    parts = [Recorded("withdrawn since the acceptance:", withdrawn, RecordedKind.WITHDRAWN)]

    body = compose_body(parts, listing_location=_LOCATION, marker=_MARKER)

    assert "not listed" not in body
    assert _listed(body) == _provenance_lines(body) == 80
    assert body.count(f"{_EXCERPT_INDENT}base: ") < 80


# --- docs/plans/11-plan-self-correction.md PR 4: the final-audit fix behind a commit --

_PLAN_MD = "docs/plans/sample.md"
_ANSWERED = re.compile(r"answer|resolv|address|fixes (?:the )?finding|in response", re.IGNORECASE)


def _label(*locations: FixLocation, round_num: int = 1, cycle: int = 2) -> FixLabel:
    return FixLabel(round_num, cycle, tuple(locations))


def _at(line: int | None, *, declined: bool = False) -> FixLocation:
    return FixLocation(_PLAN_MD, line, declined)


def test_a_labelled_provenance_names_the_fix_the_commit_was_made_during():
    line = provenance_text(_step(0xA, BASE, BASE, subject="Fix it"), _label(_at(12)))

    commit, label = line.split("\n")
    assert commit == "commit: a000000 Fix it"
    assert label == (
        "made during the final-audit fix of round 1, cycle 2, by its dispatch or one of its CI-fix rounds; "
        f"dispatched for plan-document MUST_FIX at {_PLAN_MD}:12"
    )


def test_a_location_the_fix_declined_is_marked_and_one_it_did_not_is_not():
    text = fix_label_text(_label(_at(12, declined=True), _at(30), _at(None, declined=True)))

    assert f"{_PLAN_MD}:12 (declined), {_PLAN_MD}:30, {_PLAN_MD} (declined)" in text
    assert f"{_PLAN_MD}:30 (declined)" not in text


def test_a_fix_with_no_plan_document_location_is_labelled_without_one():
    text = fix_label_text(_label())

    assert text.startswith("made during the final-audit fix of round 1, cycle 2")
    assert "dispatched for" not in text and "MUST_FIX" not in text


def test_no_label_says_a_commit_answered_a_finding():
    for label in (_label(), _label(_at(1)), _label(_at(1, declined=True), _at(2), _at(3), _at(4), _at(5))):
        assert not _ANSWERED.search(fix_label_text(label)), fix_label_text(label)


def test_the_label_lists_a_named_count_of_locations_and_counts_the_rest():
    locations = [_at(n) for n in range(1, FIX_LOCATION_LIMIT + 3)]

    text = fix_label_text(_label(*locations))

    for shown in locations[:FIX_LOCATION_LIMIT]:
        assert f"{_PLAN_MD}:{shown.line}" in text
    for hidden in locations[FIX_LOCATION_LIMIT:]:
        assert f"{_PLAN_MD}:{hidden.line}" not in text
    assert text.endswith(", and 2 more")
    assert ", and " not in fix_label_text(_label(*locations[:FIX_LOCATION_LIMIT]))


def test_the_entry_carries_the_uncapped_label_beside_the_capped_provenance():
    locations = [_at(n, declined=n == 4) for n in range(1, FIX_LOCATION_LIMIT + 3)]
    (change,) = with_provenance(
        [_direct("unit-body", "old", "new")], [_step(1, BASE, BASE, subject="Fix it")], [_label(*locations)],
    )

    entry = change_entry(change)

    assert entry["provenance"] == provenance_text(_step(1, BASE, BASE, subject="Fix it"), _label(*locations))
    assert entry["provenance"].endswith(", and 2 more")
    assert entry["fix_label"] == {
        "round": 1, "cycle": 2,
        "locations": [{"path": _PLAN_MD, "line": n, "declined": n == 4} for n in range(1, FIX_LOCATION_LIMIT + 3)],
    }
    assert change_entry(_direct("unit-body", "old", "new"))["fix_label"] is None
    assert fix_label_entry(None) is None


def test_an_unattributed_change_gets_no_label_and_no_labels_labels_nothing():
    plain = _direct("unit-body", "old", "new")

    (unattributed,) = with_provenance([plain], [None], [_label(_at(1))])
    (unlabelled,) = with_provenance([plain], [_step(1, BASE, BASE)])

    assert unattributed.provenance == "commit: unattributed" and unattributed.fix_label is None
    assert unlabelled.provenance == "commit: 1000000 commit 1" and unlabelled.fix_label is None


def test_a_label_sits_outside_a_changes_identity_and_equality():
    plain = _direct("unit-body", "old", "new", location="l", description="d")
    (labelled,) = with_provenance([plain], [_step(1, BASE, BASE)], [_label(_at(1))])

    assert labelled == plain and labelled.identity == plain.identity
    assert entry_identity(change_entry(labelled)) == plain.identity


def test_render_reason_shows_the_label_under_the_commit_and_above_the_excerpt():
    (change,) = with_provenance(
        [_direct("unit-body", "old", "new", description="entry")], [_step(0xA, BASE, BASE, subject="Fix it")],
        [_label(_at(7))],
    )

    text = render_reason("1", [change], [])

    assert (
        f"  - entry\n{_EXCERPT_INDENT}commit: a000000 Fix it\n"
        f"{_EXCERPT_INDENT}{fix_label_text(_label(_at(7))).replace('_', chr(92) + '_')}\n"
        f"{_EXCERPT_INDENT}base: old"
    ) in text


def test_a_recorded_label_renders_from_the_record_and_a_record_without_one_still_renders():
    (change,) = with_provenance(
        [_direct("unit-body", "old", "new")], [_step(1, BASE, BASE, subject="Fix it")], [_label(_at(7))],
    )
    entry = change_entry(change)
    legacy = {k: v for k, v in entry.items() if k != "fix_label"}
    bare = {**legacy, "provenance": "commit: 1000000 Fix it"}

    assert "made during the final-audit fix of round 1, cycle 2" in render_recorded("recorded:", [entry])
    assert "made during" in render_recorded("recorded:", [legacy])  # the capped line is in the provenance
    assert "made during" not in render_recorded("recorded:", [bare])
    assert entry_identity(bare) == entry_identity(entry)


def test_a_label_holding_a_fence_and_a_comment_renders_inertly():
    hostile = FixLocation("```\n<!-- never closed", 3, False)
    (change,) = with_provenance(
        [_direct("unit-body", "a", "b", description="entry")], [_step(1, BASE, BASE)], [_label(hostile)],
    )

    body = compose_body([Reason("1", [change], []), "closing text"], listing_location=_LOCATION)

    assert "```" not in body and "<!--" not in body
    assert body.endswith("closing text") and ways_out_text() in body


def _labelled(changes: list[ContractChange]) -> list[ContractChange]:
    return with_provenance(
        changes, [_step(i, BASE, BASE, subject=f"subject {i}") for i in range(len(changes))],
        [_label(*(_at(n) for n in range(1, FIX_LOCATION_LIMIT + 4))) for _ in changes],
    )


def test_a_body_over_the_limit_keeps_every_label_with_its_entry_and_drops_excerpts_first():
    entries = _labelled(_excerpted(80, BLOCKING))
    assert _size(render_reason("1", entries, [])) > BODY_LIMIT

    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert "not listed" not in body
    assert _listed(body) == _provenance_lines(body) == 80
    assert body.count("made during the final-audit fix") == 80
    assert body.count(", and 3 more") == 80
    assert 0 < body.count(f"{_EXCERPT_INDENT}base: ") < 80


def test_a_label_goes_only_with_the_entry_the_count_line_replaces():
    entries = _labelled(_excerpted(1200, BLOCKING, width=90))

    body = compose_body([Reason("1", entries, [])], listing_location=_LOCATION, marker=_MARKER)

    assert _size(with_marker(_MARKER, body)) <= BODY_LIMIT
    assert body.splitlines()[-1].startswith("entries not listed: ")
    assert 0 < _listed(body) < 1200
    assert body.count("made during the final-audit fix") == _listed(body)


def test_the_listing_record_carries_every_location_the_body_caps():
    entries = _labelled(_many(2, BLOCKING))

    record = build_listing_record(head_sha="h", body=ListingBody.HOLD, blocking=entries, reported=[])

    for entry in record["blocking"]:
        assert len(entry["fix_label"]["locations"]) == FIX_LOCATION_LIMIT + 3
        assert entry["provenance"].endswith(", and 3 more")
