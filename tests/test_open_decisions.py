import pytest

from reasona.open_decisions import (
    DecisionEditError,
    decision_keys_cited,
    entry_summary,
    take_decisions,
    undecided_entries,
)

PLAN_NO_SECTION = """\
---
pr_units:
  - index: 1
    title: x
---

## PR 1: x
"""

PLAN_ALL_DECIDED = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: rejection-delta] Does the category axis inherit the join axis's rejection contract?
  - Options: (i) accept the tightening (ii) WARN instead of a hard error
  - Default if unresolved: (i)
  - decided: (i) -- nothing breaks today
"""

PLAN_ONE_UNDECIDED = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: rejection-delta] Does the category axis inherit the join axis's rejection contract?
  - Options: (i) accept the tightening (ii) WARN instead of a hard error
  - Default if unresolved: (i)
"""

PLAN_MIXED = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: a] First question, already decided.
  - decided: yes
- [key: b] Second question, still open.
  - Default if unresolved: no
"""

PLAN_TABLE_FORM = PLAN_NO_SECTION + """
## Open decisions (human)

| decision | options |
| --- | --- |
| Does X inherit Y | accept / warn / drop |
"""


def test_no_section_at_all_has_nothing_undecided():
    assert undecided_entries(PLAN_NO_SECTION) == []


def test_a_fully_decided_section_has_nothing_undecided():
    assert undecided_entries(PLAN_ALL_DECIDED) == []


def test_an_entry_missing_decided_is_reported():
    undecided = undecided_entries(PLAN_ONE_UNDECIDED)
    assert len(undecided) == 1
    assert "rejection-delta" in undecided[0]


def test_only_the_undecided_entry_is_reported_not_the_decided_one():
    undecided = undecided_entries(PLAN_MIXED)
    assert len(undecided) == 1
    assert "Second question" in undecided[0]
    assert "First question" not in undecided[0]


def test_a_markdown_table_is_invisible_to_this_parser_same_as_reasona_plans():
    """Column-0 table rows are not entries -- reasona-plan's own
    check_plan._open_decisions() rejects this shape for the identical
    reason: a decision written as a table row is invisible to the parser
    and goes uncounted by both sides of the contract. This gate only sees
    genuine bullet entries, so a table-form section reports NOTHING
    undecided here (plan-ralf's own format gate is what rejects the table
    shape outright, before this gate ever runs)."""
    assert undecided_entries(PLAN_TABLE_FORM) == []


def test_decided_keeps_matching_wherever_it_appears():
    """`decided:` stays UNANCHORED: 08-decision-names PR 1 anchored only
    `escalated:`/`[sig: ...]`. An inline decision on the first bullet line
    and one inside continuation prose both still pass the gate."""
    plan = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: inline-decided] Which cap? decided: 10
- [key: prose-decided] Which retry policy?
  - Context: the operator decided: exponential, in prose
"""
    assert undecided_entries(plan) == []


def test_entry_summary_strips_the_key_tag_and_bullet_marker():
    undecided = undecided_entries(PLAN_ONE_UNDECIDED)
    summary = entry_summary(undecided[0])
    assert summary.startswith("Does the category axis")
    assert "[key:" not in summary


def test_entry_summary_never_includes_a_continuation_line_signature():
    """08-decision-names PR 1: `[sig: ...]` sits on an indented continuation
    line specifically so it never reaches this label -- asserted here
    rather than merely assumed from the placement rule."""
    entry = (
        "- [key: stuck-finding] A stuck finding.\n"
        "  - escalated: recurred 2 cycles\n"
        "  - [sig: plan-level|foo-bar]\n"
    )
    summary = entry_summary(entry)
    assert summary == "A stuck finding."
    assert "[sig:" not in summary
    assert "plan-level|foo-bar" not in summary


# --- a resumed make-plan takes the operator's decisions, and only those ------

_BASELINE = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: retry] What should the retry policy be?
  - Default if unresolved: none
"""

#: The run's own revision: the dev reworded `retry` and escalated `PR-1|cap`.
_REVISION = PLAN_NO_SECTION.replace("## PR 1: x", "## PR 1: x (revised)") + """
## Open decisions (human)

- [key: retry] What should the retry policy be, per PR?
  - Default if unresolved: none
- [key: PR-1|cap] Which cap?
  - escalated: recurred 3 cycles
"""


def test_a_decision_on_the_operators_own_entry_lands_in_the_revision():
    edited = _BASELINE + "  - decided: exponential\n"

    revised, keys = take_decisions(_BASELINE, edited, _REVISION)

    assert keys == ["retry"]
    assert "per PR?\n  - Default if unresolved: none\n  decided: exponential\n" in revised
    assert undecided_entries(revised) == [e for e in undecided_entries(_REVISION) if "PR-1|cap" in e]


def test_a_new_entry_decides_one_only_the_revision_has():
    """An escalated entry exists only in the run's copy, so the operator
    names it by its key in an entry of their own."""
    edited = _BASELINE + "- [key: PR-1|cap] decided: 3\n"

    revised, keys = take_decisions(_BASELINE, edited, _REVISION)

    assert keys == ["PR-1|cap"]
    assert "  - escalated: recurred 3 cycles\n  decided: 3\n" in revised
    assert "## PR 1: x (revised)" in revised  # the run's revision, not the operator's text


def test_an_edit_outside_the_section_is_refused():
    edited = _BASELINE.replace("## PR 1: x", "## PR 1: y") + "  - decided: exponential\n"
    with pytest.raises(DecisionEditError, match="outside"):
        take_decisions(_BASELINE, edited, _REVISION)


def test_an_entry_reworded_alongside_its_decision_is_refused():
    edited = _BASELINE.replace("retry policy", "backoff policy") + "  - decided: exponential\n"
    with pytest.raises(DecisionEditError):
        take_decisions(_BASELINE, edited, _REVISION)


def test_an_entry_edited_without_a_decision_is_refused():
    edited = _BASELINE + "  - note: maybe later\n"
    with pytest.raises(DecisionEditError, match="decided"):
        take_decisions(_BASELINE, edited, _REVISION)


def test_a_decision_for_a_key_the_revision_lacks_is_refused():
    edited = _BASELINE + "- [key: PR-9|typo] decided: 3\n"
    with pytest.raises(DecisionEditError, match="PR-9"):
        take_decisions(_BASELINE, edited, _REVISION)


# --- decision_keys_cited ----------------------------------------------------

PLAN_TWO_UNDECIDED = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: sandbox-cli-gate] How is a CLI release kept from failing open?
  - Default if unresolved: (i)
- [key: main-checkout-writes] What may a main-checkout dispatch write?
  - Default if unresolved: (i)
"""


def _line_of(text: str, needle: str) -> int:
    """The 1-based line a finding's `ref` would name."""
    return next(i for i, ln in enumerate(text.splitlines(), 1) if needle in ln)


def test_a_finding_in_the_section_cites_the_decision_keys_it_names():
    line = _line_of(PLAN_TWO_UNDECIDED, "[key: main-checkout-writes]")
    desc = "`[sandbox-cli-gate]` and `[main-checkout-writes]` still lack `decided:`"
    assert decision_keys_cited(PLAN_TWO_UNDECIDED, line, desc) == ("main-checkout-writes", "sandbox-cli-gate")


def test_the_key_tag_spelling_is_cited_the_same_as_the_bare_one():
    line = _line_of(PLAN_TWO_UNDECIDED, "[key: main-checkout-writes]")
    desc = "[key: sandbox-cli-gate] carries no decision"
    assert decision_keys_cited(PLAN_TWO_UNDECIDED, line, desc) == ("sandbox-cli-gate",)


def test_a_finding_outside_the_section_cites_nothing():
    line = _line_of(PLAN_TWO_UNDECIDED, "## PR 1: x")
    desc = "`[sandbox-cli-gate]` is named here, but this finding is about the PR"
    assert decision_keys_cited(PLAN_TWO_UNDECIDED, line, desc) == ()


def test_a_finding_in_the_section_naming_no_key_cites_nothing():
    line = _line_of(PLAN_TWO_UNDECIDED, "[key: main-checkout-writes]")
    assert decision_keys_cited(PLAN_TWO_UNDECIDED, line, "this section has no heading above it") == ()


def test_a_plan_without_the_section_cites_nothing():
    assert decision_keys_cited(PLAN_NO_SECTION, 1, "`[sandbox-cli-gate]` is undecided") == ()
