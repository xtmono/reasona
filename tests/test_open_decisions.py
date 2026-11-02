import pytest

from reasona.open_decisions import (
    DecisionEditError,
    decided_keys,
    cited_text_changed,
    cited_text_diffs,
    decision_keys_cited,
    drift,
    entry_summary,
    freeze_decided_entries,
    moot_entries,
    restore_operator_decisions,
    revisit_entries,
    strip_self_decided,
    take_decisions,
    unbacked_decisions,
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


# --- a resumed refine-plan takes the operator's decisions, and only those ------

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
    assert "per PR?\n  - Default if unresolved: none\n  - decided: exponential\n" in revised
    assert undecided_entries(revised) == [e for e in undecided_entries(_REVISION) if "PR-1|cap" in e]


def test_a_new_entry_decides_one_only_the_revision_has():
    """An escalated entry exists only in the run's copy, so the operator
    names it by its key in an entry of their own."""
    edited = _BASELINE + "- [key: PR-1|cap] decided: 3\n"

    revised, keys = take_decisions(_BASELINE, edited, _REVISION)

    assert keys == ["PR-1|cap"]
    assert "  - escalated: recurred 3 cycles\n  decided: 3\n" in revised
    assert "## PR 1: x (revised)" in revised  # the run's revision, not the operator's text


def test_a_new_entry_after_a_blank_line_leaves_the_last_entry_untouched():
    """66-plan (project-e plan 66, 2026-10-10): the blank line before an entry
    appended at the section's end joined the entry above it, which then read
    as reworded and aborted the resume."""
    edited = _BASELINE + "\n- [key: PR-1|cap] decided: 3\n"

    revised, keys = take_decisions(_BASELINE, edited, _REVISION)

    assert keys == ["PR-1|cap"]
    assert "  - escalated: recurred 3 cycles\n  decided: 3\n" in revised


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


# --- strip_self_decided ------------------------------------------------------
#
# The 57-dev/plan-10 report: `refine-plan`'s own dev role, not the operator,
# wrote `decided:` onto an entry it had just escalated -- a decision only a
# human is supposed to make, made unattended and then shipped as the run's
# revision. `dev_fix()`/`consolidate()` call `strip_self_decided()` around
# every dispatch that can touch the plan file, so a `decided:` dev adds this
# turn never survives it, whatever else it wrote in the same edit.

_UNDECIDED_ENTRY = PLAN_NO_SECTION + """
## Open decisions (human)

- [key: retry-cap] What is the per-PR retry budget?
  - Options: (i) 3 (ii) 5
  - Default if unresolved: (i)
"""


def test_dev_deciding_its_own_freshly_escalated_entry_is_stripped():
    """No entry for this key existed before dev's turn -- dev escalated AND
    decided it in the same edit."""
    before = PLAN_NO_SECTION + "\n## Open decisions (human)\n"
    after = _UNDECIDED_ENTRY + "  - decided: (i) -- obviously right\n"

    cleaned, stripped = strip_self_decided(before, after)

    assert stripped == ["retry-cap"]
    assert "decided:" not in cleaned
    assert "[key: retry-cap]" in cleaned  # the escalation itself survives


def test_dev_deciding_an_entry_the_operator_left_undecided_is_stripped():
    after = _UNDECIDED_ENTRY + "  - decided: (i) -- obviously right\n"

    cleaned, stripped = strip_self_decided(_UNDECIDED_ENTRY, after)

    assert stripped == ["retry-cap"]
    assert "decided:" not in cleaned


def test_a_decision_already_present_before_this_turn_is_left_alone():
    """Not dev's doing this cycle -- a prior operator resume, or an earlier
    cycle's own legitimate `_take_operator_decisions()` carry-over."""
    already_decided = _UNDECIDED_ENTRY + "  - decided: (i) -- the operator's own choice\n"

    cleaned, stripped = strip_self_decided(already_decided, already_decided)

    assert stripped == []
    assert cleaned == already_decided


def test_rewording_an_already_decided_entrys_prose_is_left_alone():
    """Only a NEW `decided:` is dev's business here -- a cosmetic reword of
    an entry the operator already decided is a different contract
    (`take_decisions()`'s), not this function's."""
    before = _UNDECIDED_ENTRY + "  - decided: (i) -- the operator's own choice\n"
    after = _UNDECIDED_ENTRY + "  - decided: (i) -- reworded justification\n"

    cleaned, stripped = strip_self_decided(before, after)

    assert stripped == []
    assert cleaned == after


def test_no_decided_anywhere_strips_nothing():
    cleaned, stripped = strip_self_decided(_UNDECIDED_ENTRY, _UNDECIDED_ENTRY)

    assert stripped == []
    assert cleaned == _UNDECIDED_ENTRY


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



# --- the operator's decisions survive dev (62-1-dev, project-e plan 62-1) -----------
#
# Consolidation split a PR and dropped the operator's `decided: (ii)` from the
# run's copy. dev noticed and wrote it back; `strip_self_decided()`, judging
# only against the copy it had just lost it from, reverted that as a fresh
# decision two cycles running, and the run BLOCKED.

_OPERATOR_DECIDED = _UNDECIDED_ENTRY + "  - decided: (ii) -- the operator's own choice\n"


def test_restoring_the_operators_own_choice_is_not_self_deciding():
    after = _UNDECIDED_ENTRY + "  - decided: (ii) -- restored\n"

    cleaned, stripped = strip_self_decided(_UNDECIDED_ENTRY, after, operator=_OPERATOR_DECIDED)

    assert stripped == []
    assert cleaned == after


def test_a_choice_other_than_the_operators_is_still_stripped():
    after = _UNDECIDED_ENTRY + "  - decided: (i) -- dev's own idea\n"

    _, stripped = strip_self_decided(_UNDECIDED_ENTRY, after, operator=_OPERATOR_DECIDED)

    assert stripped == ["retry-cap"]


def test_a_dropped_operator_decision_is_restored():
    restored_text, restored = restore_operator_decisions(_OPERATOR_DECIDED, _UNDECIDED_ENTRY)

    assert restored == ["retry-cap"]
    assert "decided: (ii) -- the operator's own choice" in restored_text


def test_a_changed_operator_decision_is_put_back():
    changed = _UNDECIDED_ENTRY + "  - decided: (i) -- dev changed it\n"

    restored_text, restored = restore_operator_decisions(_OPERATOR_DECIDED, changed)

    assert restored == ["retry-cap"]
    assert "decided: (ii)" in restored_text and "decided: (i)" not in restored_text


def test_a_removed_operator_entry_is_put_back_whole():
    empty_section = PLAN_NO_SECTION + "\n## Open decisions (human)\n"

    restored_text, restored = restore_operator_decisions(_OPERATOR_DECIDED, empty_section)

    assert restored == ["retry-cap"]
    assert "[key: retry-cap]" in restored_text and "decided: (ii)" in restored_text


def test_an_intact_or_undecided_operator_entry_restores_nothing():
    assert restore_operator_decisions(_OPERATOR_DECIDED, _OPERATOR_DECIDED) == (_OPERATOR_DECIDED, [])
    assert restore_operator_decisions(_UNDECIDED_ENTRY, _UNDECIDED_ENTRY) == (_UNDECIDED_ENTRY, [])


def test_a_moot_note_keeps_the_decision_and_is_listed():
    """dev may think a decision no longer applies; deleting it is the
    operator's call. dev's `moot:` note is what the operator reads."""
    noted = _OPERATOR_DECIDED + "  - moot: PR 3 was split into PR 4/5 and neither cites the doc\n"

    assert restore_operator_decisions(_OPERATOR_DECIDED, noted) == (noted, [])
    assert moot_entries(noted) == [("retry-cap", "PR 3 was split into PR 4/5 and neither cites the doc")]
    assert moot_entries(_OPERATOR_DECIDED) == []


# --- a decision written into the run's copy (62-1-dev, project-e plan 62-1) --------
#
# The operator wrote `decided: (i)` into the run worktree's copy, not their own
# file. The final reviewer read it as dev's unexplained decision, dev removed
# it, and nothing put it back: only the operator's file is restored from.


def test_a_decision_no_backer_records_is_unbacked():
    run_copy = _UNDECIDED_ENTRY + "  - decided: (i) -- typed into the run's copy\n"

    assert unbacked_decisions(run_copy, _UNDECIDED_ENTRY, _OPERATOR_DECIDED) == ["retry-cap"]


def test_a_decision_one_backer_records_is_backed():
    run_copy = _UNDECIDED_ENTRY + "  - decided: (ii) -- restored\n"

    assert unbacked_decisions(run_copy, _UNDECIDED_ENTRY, _OPERATOR_DECIDED) == []
    assert unbacked_decisions(_UNDECIDED_ENTRY, _UNDECIDED_ENTRY) == []


def test_decided_keys_names_every_decided_entry():
    assert decided_keys(_OPERATOR_DECIDED) == ["retry-cap"]
    assert decided_keys(_UNDECIDED_ENTRY) == []


# --- a decision written over several lines (65-plan, project-e plan 65) ------------
#
# The operator's `decided:` ran three lines, the last two indented under it.
# dev dropped it, and the restore put back only the first line, cut
# mid-sentence and without its `- ` marker; the choice token `(i)+(ii)` then
# matched, so nothing ever repaired it.

_MULTILINE_DECISION = (
    "  - decided: (i)+(ii) -- 2026-10-02. With no option, write to the\n"
    "    `default_band` label; with a profile option, write to that profile's\n"
    "    `threshold_overrides`. PR 7 names the option.\n"
)
_OPERATOR_MULTILINE = _UNDECIDED_ENTRY + _MULTILINE_DECISION


def test_a_dropped_multiline_decision_is_restored_whole():
    restored_text, restored = restore_operator_decisions(_OPERATOR_MULTILINE, _UNDECIDED_ENTRY)

    assert restored == ["retry-cap"]
    assert restored_text == _OPERATOR_MULTILINE


def test_a_reworded_detail_under_the_same_choice_is_put_back():
    reworded = _UNDECIDED_ENTRY + "  - decided: (i)+(ii) -- dev's shorter summary\n"

    restored_text, restored = restore_operator_decisions(_OPERATOR_MULTILINE, reworded)

    assert restored == ["retry-cap"]
    assert restored_text == _OPERATOR_MULTILINE


def test_an_intact_multiline_decision_restores_nothing():
    assert restore_operator_decisions(_OPERATOR_MULTILINE, _OPERATOR_MULTILINE) == (_OPERATOR_MULTILINE, [])


def test_a_multiline_decision_lands_in_the_revision_whole():
    edited = _BASELINE + _MULTILINE_DECISION

    revised, keys = take_decisions(_BASELINE, edited, _REVISION)

    assert keys == ["retry"]
    assert "per PR?\n  - Default if unresolved: none\n" + _MULTILINE_DECISION in revised


def test_dev_deciding_over_several_lines_is_stripped_whole():
    after = _UNDECIDED_ENTRY + _MULTILINE_DECISION

    cleaned, stripped = strip_self_decided(_UNDECIDED_ENTRY, after)

    assert stripped == ["retry-cap"]
    assert cleaned == _UNDECIDED_ENTRY


# --- a decided entry is the operator's, every line of it (65-plan, project-e 60-64-1) --
#
# Against 69 operator decisions, dev rewrote six without asking: the question
# and Options of a decided entry reworded (plan 61, 62), and the body that
# implements a decision changed (plan 60, 62, 63). The `decided:` line alone
# was guarded.

_DECIDED_BEFORE = _UNDECIDED_ENTRY + "  - decided: (i) -- the operator's own choice\n"


def test_a_reworded_question_or_option_of_a_decided_entry_is_put_back():
    reworded = _DECIDED_BEFORE.replace("(i) 3 (ii) 5", "(i) 3 (ii) 5 (iii) a config key")

    frozen, keys = freeze_decided_entries(_DECIDED_BEFORE, reworded)

    assert keys == ["retry-cap"]
    assert frozen == _DECIDED_BEFORE


def test_a_removed_decided_entry_is_put_back_whole():
    empty_section = PLAN_NO_SECTION + "\n## Open decisions (human)\n"

    frozen, keys = freeze_decided_entries(_DECIDED_BEFORE, empty_section)

    assert keys == ["retry-cap"]
    assert "[key: retry-cap]" in frozen and "Options: (i) 3 (ii) 5" in frozen


def test_dev_notes_beside_a_decided_entry_are_kept():
    noted = _DECIDED_BEFORE + "  - note: PR 3 is now PR 4 and PR 5\n  - moot: PR 5 no longer reads it\n"

    assert freeze_decided_entries(_DECIDED_BEFORE, noted) == (noted, [])


def test_a_note_survives_the_rewording_it_came_with():
    reworded = _DECIDED_BEFORE.replace("retry budget", "retry cap") + "  - note: PR 3 is now PR 4\n"

    frozen, keys = freeze_decided_entries(_DECIDED_BEFORE, reworded)

    assert keys == ["retry-cap"]
    assert frozen == _DECIDED_BEFORE + "  - note: PR 3 is now PR 4\n"


def test_an_undecided_entry_is_not_frozen():
    """Rewording an open question is dev's job; `strip_self_decided()`
    guards its `decided:`."""
    reworded = _UNDECIDED_ENTRY.replace("retry budget", "retry cap")

    assert freeze_decided_entries(_UNDECIDED_ENTRY, reworded) == (reworded, [])
    assert freeze_decided_entries(_DECIDED_BEFORE, _DECIDED_BEFORE) == (_DECIDED_BEFORE, [])


_REVISIT = (
    "- [key: retry-cap-revisit] The review wants 5 retries, the decision says 3.\n"
    "  - escalated: the body cannot follow both\n"
    "  - revisits: [key: retry-cap]\n"
)


def test_an_entry_revisiting_a_decision_is_listed():
    assert revisit_entries(_DECIDED_BEFORE + _REVISIT) == [("retry-cap-revisit", ("retry-cap",))]


def test_an_entry_only_mentioning_a_key_revisits_nothing():
    mentioning = _DECIDED_BEFORE + "- [key: other] Unlike [key: retry-cap], this one is open.\n"

    assert revisit_entries(mentioning) == []


_BODY = PLAN_NO_SECTION + """
The table below is the over-limit disposition (`[key: retry-cap]`).

| case | default |
| --- | --- |
| request | fail_open |

- Item one cites [key: retry-cap] for its budget.
- Item two cites nothing.

An unrelated paragraph.
"""
_BODY_DECIDED = _BODY + _DECIDED_BEFORE[len(PLAN_NO_SECTION):]


def test_a_changed_table_after_a_citing_paragraph_is_reported():
    changed = _BODY_DECIDED.replace("| request | fail_open |", "| request | fail_closed |")

    assert cited_text_changed(_BODY_DECIDED, changed) == ["retry-cap"]


def test_a_changed_citing_list_item_is_reported():
    changed = _BODY_DECIDED.replace("for its budget.", "for its budget, five retries.")

    assert cited_text_changed(_BODY_DECIDED, changed) == ["retry-cap"]


def test_a_changed_citing_item_names_its_section_and_the_changed_lines():
    """66-plan (project-e plan 66): eight such warnings named only the key, and
    each one meant finding the change in the diff by hand."""
    changed = _BODY_DECIDED.replace("for its budget.", "for its budget, five retries.")

    (change,) = cited_text_diffs(_BODY_DECIDED, changed)

    assert change.key == "retry-cap"
    assert change.sections == ["## PR 1: x"]
    assert change.diff[0].startswith("@@ ## PR 1: x (")
    assert change.diff[1:] == ["~ …[key: retry-cap] for its [-budget.-]{+budget, five retries.+}"]


def test_a_fenced_heading_does_not_name_the_citing_section():
    """A PR body template quoted in a fence (`## Changes`, project-e plans 09-11)
    is example text, not the section the citing item sits under."""
    fenced = _BODY_DECIDED.replace(
        "- Item one cites", "```markdown\n## Changes\n```\n\n- Item one cites",
    )
    changed = fenced.replace("for its budget.", "for its budget, five retries.")

    (change,) = cited_text_diffs(fenced, changed)

    assert change.sections == ["## PR 1: x"]


def _two_sections(one: str, two: str) -> str:
    head = "---\npr_units:\n  - index: 1\n    title: x\n  - index: 2\n    title: y\n---\n"
    return f"{head}\n## PR 1: x\n\n{one}\n\n## PR 2: y\n\n{two}\n" + _DECIDED_BEFORE[len(PLAN_NO_SECTION):]


_RENAME = "- [ ] Move `/admin/status` to `/status` (`[key: retry-cap]` (i)). Keep the response shape."


def test_text_moved_to_another_section_with_an_edit_shows_only_the_changed_words():
    """project-e plan 66-4: 19 warnings each showed whole paragraphs removed from
    PR 3 and added under PR 28, rewrapped, to find the few words that
    changed."""
    moved = (
        "- [ ] Move `/admin/status` to `/status` (`[key: retry-cap]` (i)). Change the path constant\n"
        "  and URL helper with it, and keep the response shape."
    )

    (change,) = cited_text_diffs(_two_sections(_RENAME, "Nothing."), _two_sections("Nothing.", moved))

    assert change.diff[0].startswith("@@ moved from ## PR 1: x to ## PR 2: y (")
    assert change.diff[1:] == [
        "~ …`/status` (`[key: retry-cap]` (i)). [-Keep-]{+Change the path constant and URL helper with it, and keep+} "
        "the response shape."
    ]


def test_dissimilar_citing_text_is_shown_whole_not_paired():
    replaced = "| path | answer |\n| --- | --- |\n| `/config/admin` | admin identity (`[key: retry-cap]`) |"

    (change,) = cited_text_diffs(_two_sections(_RENAME, "Nothing."), _two_sections("Nothing.", replaced))

    assert change.diff == [
        "@@ removed under ## PR 1: x",
        "-" + _RENAME,
        "@@ added under ## PR 2: y",
        "+| path | answer |",
        "+| --- | --- |",
        "+| `/config/admin` | admin identity (`[key: retry-cap]`) |",
    ]


def test_each_changed_paragraph_is_paired_with_its_own_successor():
    first = "- Cap retries at three (`[key: retry-cap]`), counted per request."
    second = "- Log each retry with its attempt number and the cap (`[key: retry-cap]`)."
    before = _two_sections(first + "\n" + second, "Nothing.")
    after = _two_sections("Nothing.", second.replace("number", "count") + "\n" + first.replace("three", "five"))

    (change,) = cited_text_diffs(before, after)

    words = [line for line in change.diff if line.startswith("~")]
    assert words == [
        "~ - Cap retries at [-three-]{+five+} (`[key: retry-cap]`), counted per…",
        "~ …retry with its attempt [-number-]{+count+} and the cap (`[key:…",
    ]


def test_unchanged_citing_text_has_no_diff():
    moved = _BODY_DECIDED.replace("An unrelated paragraph.", "A rewritten paragraph.")

    assert cited_text_diffs(_BODY_DECIDED, moved) == []


def test_text_not_citing_a_decided_key_is_not_reported():
    changed = _BODY_DECIDED.replace("Item two cites nothing.", "Item two now says more.").replace(
        "An unrelated paragraph.", "A rewritten paragraph."
    )

    assert cited_text_changed(_BODY_DECIDED, changed) == []


def test_a_moved_citing_paragraph_is_not_reported():
    paragraph = "- Item one cites [key: retry-cap] for its budget.\n"
    moved = _BODY_DECIDED.replace(paragraph, "").replace("An unrelated paragraph.\n", "An unrelated paragraph.\n\n" + paragraph)

    assert cited_text_changed(_BODY_DECIDED, moved) == []


def test_text_citing_an_undecided_key_is_not_reported():
    undecided = _BODY_DECIDED.replace("  - decided: (i) -- the operator's own choice\n", "")
    changed = undecided.replace("| request | fail_open |", "| request | fail_closed |")

    assert cited_text_changed(undecided, changed) == []


# --- drift: the finished plan against the one the operator authorized -------
#
# The guards above run inside refine-plan's dev turns. `drift()` is the check
# after the fact, over any stage: what a finished plan's decisions look like
# against the text the operator authorized.


def test_an_untouched_plan_has_no_drift():
    d = drift(_BODY_DECIDED, _BODY_DECIDED)

    assert d.clean
    assert d.decided == 1


def test_a_removed_decided_entry_is_drift():
    d = drift(_DECIDED_BEFORE, PLAN_NO_SECTION + "\n## Open decisions (human)\n")

    assert d.removed == ["retry-cap"]
    assert not d.clean


def test_a_reworded_decided_entry_is_drift_with_both_wordings():
    reworded = _DECIDED_BEFORE.replace("(i) 3 (ii) 5", "(i) 3 (ii) 5 (iii) a config key")

    d = drift(_DECIDED_BEFORE, reworded)

    assert list(d.reworded) == ["retry-cap"]
    before, after = d.reworded["retry-cap"]
    assert "(iii) a config key" not in before and "(iii) a config key" in after


def test_a_changed_choice_is_a_rewording_not_a_fresh_decision():
    changed = _DECIDED_BEFORE.replace("decided: (i)", "decided: (ii)")

    d = drift(_DECIDED_BEFORE, changed)

    assert list(d.reworded) == ["retry-cap"]
    assert d.self_decided == {}


def test_notes_beside_a_decided_entry_are_not_drift():
    noted = _DECIDED_BEFORE + "  - note: PR 3 is now PR 4\n  - moot: PR 4 no longer reads it\n"

    assert drift(_DECIDED_BEFORE, noted).clean


def test_a_decision_the_operator_never_made_is_drift():
    decided = _UNDECIDED_ENTRY + "  - decided: (ii) -- dev's pick\n"

    d = drift(_UNDECIDED_ENTRY, decided)

    assert d.self_decided == {"retry-cap": "(ii) -- dev's pick"}
    assert d.decided == 0


def test_rewording_an_open_question_is_not_drift():
    assert drift(_UNDECIDED_ENTRY, _UNDECIDED_ENTRY.replace("retry budget", "retry cap")).clean


def test_changed_citing_body_text_is_drift_with_both_sides():
    changed = _BODY_DECIDED.replace("for its budget.", "for its budget, five retries.")

    d = drift(_BODY_DECIDED, changed)

    assert list(d.body) == ["retry-cap"]
    gone, added = d.body["retry-cap"]
    assert gone == ["- Item one cites [key: retry-cap] for its budget."]
    assert added == ["- Item one cites [key: retry-cap] for its budget, five retries."]


def test_moved_citing_body_text_is_not_drift():
    paragraph = "- Item one cites [key: retry-cap] for its budget.\n"
    moved = _BODY_DECIDED.replace(paragraph, "").replace(
        "An unrelated paragraph.\n", "An unrelated paragraph.\n\n" + paragraph
    )

    assert drift(_BODY_DECIDED, moved).clean


def test_a_citing_paragraph_left_once_of_two_is_not_drift():
    """project-e plan 66-4: an authorized text holding one citing paragraph twice
    against a final text holding it once listed the key as changed, with
    nothing gone and nothing added to show."""
    paragraph = "- Item one cites [key: retry-cap] for its budget.\n"
    doubled = _BODY_DECIDED.replace("An unrelated paragraph.\n", "An unrelated paragraph.\n\n" + paragraph)

    assert drift(doubled, _BODY_DECIDED).clean
    assert cited_text_changed(doubled, _BODY_DECIDED) == []


#: A PR section quoting the Open decisions format as an example, in a fence.
_FENCED_EXAMPLE = PLAN_NO_SECTION + """
```markdown
## Open decisions (human)

- [key: example] An example question.
```
"""


def test_a_fenced_open_decisions_example_is_not_the_section():
    assert undecided_entries(_FENCED_EXAMPLE) == []


def test_a_fenced_heading_inside_the_section_does_not_end_it():
    plan = PLAN_MIXED.replace(
        "- [key: b] Second question, still open.\n",
        "- [key: b] Second question, still open.\n  ```markdown\n## Changes\n  ```\n",
    ) + "- [key: c] Third question, still open.\n"

    assert [e.split("]")[0] for e in undecided_entries(plan)] == ["- [key: b", "- [key: c"]
