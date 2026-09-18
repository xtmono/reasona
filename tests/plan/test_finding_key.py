import json

import pytest

from reasona.plan.finding_key import (
    KEY_SCHEMA,
    append_cycle,
    audit_cycles,
    codedepth,
    covered_by_escalated,
    make_key,
    recur,
    signature,
    stamp_key,
    tokens,
    unstamp_key,
)

PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
---

## PR 1: Add a feature

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""


def _write_plan(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text(PLAN, encoding="utf-8")
    return p


def test_a_repo_path_finding_gets_a_stable_repo_scoped_key(tmp_path):
    p = _write_plan(tmp_path)
    k = make_key(str(p), "src/config.py:validate_config", "missing null check")
    assert k["scope"] == "repo"
    assert k["key"] == "src/config.py:validate_config"
    assert not k.get("fallback")


def test_a_repo_ref_with_a_symbol_survives_a_line_move(tmp_path):
    """The whole point of anchoring on the symbol: two cycles citing the
    same symbol at different line numbers are the SAME finding."""
    p = _write_plan(tmp_path)
    a = make_key(str(p), "src/config.py:validate_config", "missing null check")
    b = make_key(str(p), "src/config.py:validate_config", "the check on line 88 is missing")
    assert a["key"] == b["key"] == "src/config.py:validate_config"


def test_two_symbols_in_one_file_do_not_recur_as_each_other(tmp_path):
    p = _write_plan(tmp_path)
    a = make_key(str(p), "src/config.py:validate_config", "missing null check")
    b = make_key(str(p), "src/config.py:load_config", "missing null check")
    assert a["key"] != b["key"]


#: Every spelling of a LINE a reviewer's ref field actually carries. The
#: range is `_LINEREF`'s own shape, and the two punctuated forms are what a
#: citation keeps when it sat next to prose -- all three are line
#: coordinates, so all three must take the fallback rather than mint a repo
#: key out of line numbers the next re-cite can never equal.
_LINE_REF_SPELLINGS = ["src/config.py:42", "src/config.py:42-58", "src/config.py:42,", "src/config.py:42)"]


@pytest.mark.parametrize("ref", _LINE_REF_SPELLINGS)
def test_a_repo_ref_carrying_a_line_falls_back_to_path_and_signature(tmp_path, ref):
    """No symbol given -- the ref falls back to option (ii)
    (`[key: repo-key-anchor]`'s own rejected-but-fallback option), and the
    substitution is reported through `append_cycle()`'s `warnings` channel."""
    p = _write_plan(tmp_path)
    k = make_key(str(p), ref, "missing null check")
    assert k["scope"] == "repo"
    assert k["key"] == "src/config.py|" + signature(tokens("missing null check"))
    assert k["fallback"] is True


def test_a_symbol_that_merely_opens_with_a_letter_before_digits_stays_a_symbol(tmp_path):
    """The first character after the colon decides, and only it: `L142` is
    a symbol however numeric its tail, so widening the line branch to cover
    a range did not swallow the symbols beside it."""
    p = _write_plan(tmp_path)
    k = make_key(str(p), "src/config.py:L142", "missing null check")
    assert k["key"] == "src/config.py:L142"
    assert not k.get("fallback")


def test_a_bare_repo_path_with_no_colon_behaves_as_it_does_today(tmp_path):
    p = _write_plan(tmp_path)
    k = make_key(str(p), "src/config.py", "missing null check")
    assert k["scope"] == "repo"
    assert k["key"] == "src/config.py"
    assert not k.get("fallback")


def test_a_symbol_on_a_ref_naming_the_plan_file_does_not_become_a_repo_key(tmp_path):
    p = _write_plan(tmp_path)
    k = make_key(str(p), f"{p}:some_symbol", "a plan-level finding")
    assert k["scope"] != "repo"


def test_a_plan_line_inside_a_pr_section_gets_a_pr_scoped_key(tmp_path):
    p = _write_plan(tmp_path)
    k = make_key(str(p), f"{p}:9", "missing rollback detail")
    assert k["scope"] == "pr"
    assert k["key"].startswith("PR-1|")


def test_a_finding_with_no_ref_at_all_gets_a_plan_level_key(tmp_path):
    p = _write_plan(tmp_path)
    k = make_key(str(p), None, "no open decisions section present")
    assert k["scope"] == "plan-level"
    assert k["key"].startswith("plan-level|")


def test_the_same_description_always_produces_the_same_key(tmp_path):
    p = _write_plan(tmp_path)
    a = make_key(str(p), None, "no open decisions section present")
    b = make_key(str(p), None, "no open decisions section present")
    assert a["key"] == b["key"]


def test_korean_josa_variants_of_one_finding_tokenize_to_the_same_stem():
    a = tokens("섹션이 누락되었습니다")
    b = tokens("섹션은 누락되었습니다")
    assert a == b


def test_a_particle_on_an_ascii_identifier_is_stripped():
    # `_ko_stem()` used to stem all-Hangul tokens only, so an identifier
    # carrying a particle stayed one token and never matched the same
    # identifier under a different particle.
    a = tokens("schema_id에 계약을 기록한다")
    b = tokens("schema_id의 계약을 기록한다")
    assert a == b
    assert "schema_id" in a


def test_every_particle_shape_seen_on_an_identifier_is_stripped():
    for word in ("payload와", "warn으로", "causal_part도", "payload별", "schema_id를"):
        stem = word.rstrip("와으로도별를")
        assert tokens(word) == [stem], word


def test_boilerplate_is_dropped_even_under_a_particle():
    # Stemming runs before the stop check, so `items와` is dropped as
    # `items`; the other order would let every inflected form through.
    assert tokens("items와 tests를 PR 에") == []


def test_an_identifier_without_a_particle_is_left_alone():
    assert tokens("causal_part payload schema_id") == [
        "causal_part", "payload", "schema_id",
    ]


def test_a_short_hangul_word_ending_like_a_particle_is_not_stemmed():
    # Stripping needs at least two characters left, so a two-character word
    # whose tail happens to match a suffix survives whole.
    assert tokens("구별 원인") == ["구별", "원인"]


def test_plan_section_boilerplate_does_not_reach_the_signature():
    # `pr`, `items` and `tests` head almost every plan finding, so they
    # inflate Jaccard between findings that share nothing else.
    assert tokens("PR 의 Items 와 Tests") == []


def test_a_word_that_merely_contains_boilerplate_is_kept():
    assert tokens("prompt itemize testsuite") == [
        "itemize", "prompt", "testsuite",
    ]


def test_append_cycle_always_records_tokens(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    res = append_cycle(
        str(p), str(cycles), cycle=0, phase="review", verdict="FAIL",
        findings=[{"desc": "no open decisions section present", "reviewer": 0}],
    )
    assert res["appended"] == 1
    line = json.loads(cycles.read_text(encoding="utf-8").splitlines()[0])
    assert line["blocking"][0]["tokens"]


def test_append_cycle_stamps_every_line_with_the_current_schema(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "some finding"}])
    line = json.loads(cycles.read_text(encoding="utf-8").splitlines()[0])
    assert line["key_schema"] == KEY_SCHEMA


def test_append_cycle_reports_a_repo_key_fallback_in_the_same_warnings_channel(tmp_path):
    """One channel, both callers: the fallback warning lands in the same
    `warnings` list `unkeyable` already uses, never a second field."""
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    res = append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"ref": "src/a.py:42", "desc": "missing null check"}])
    assert res["warnings"]
    assert any("falls back" in w for w in res["warnings"])


#: Every SYMBOL form a reviewer writes in prose, beside the line form they
#: all have to tokenize like. A suffix pattern narrower than the one `_REF`
#: accepts splits the citation mid-symbol and leaves the tail behind as a
#: token -- `Config.load` left `load`, `foo::<Config>` left `config` -- so
#: rewording one valid form into another moved a persisted signature.
_SYMBOL_CITATIONS = [
    "src/a.rs:parse_header",
    "src/a.rs:Config.load",
    "src/a.rs:foo::<Config>",
    "src/a.rs:Type::method",
    "src/a.rs:142-150",
]


@pytest.mark.parametrize("citation", _SYMBOL_CITATIONS)
def test_a_description_mentioning_a_symbol_ref_tokenizes_like_a_line_ref(citation):
    a = tokens(f"the file {citation} handles this incorrectly")
    b = tokens("the file src/a.rs:142 handles this incorrectly")
    assert a == b


def test_a_path_followed_by_sentence_punctuation_keeps_the_sentence_after_it():
    """Whitespace is what ends the symbol token, so an ordinary `path:` at
    the end of a clause consumes the path alone -- widening the suffix to
    the whole symbol never reaches into the prose behind it."""
    assert tokens("the fix touches src/a.rs: the guard is missing") == ["guard", "is", "missing", "touches"]


def test_stamp_key_and_unstamp_key_round_trip():
    assert unstamp_key(stamp_key("plan-level|foo-bar")) == "plan-level|foo-bar"


def test_unstamp_key_rejects_a_bare_value_with_no_space():
    assert unstamp_key("plan-level|foo-bar") is None


def test_unstamp_key_rejects_a_foreign_schema():
    assert unstamp_key("k0 plan-level|foo-bar") is None


def test_unstamp_key_rejects_a_payload_with_an_embedded_space():
    """`k1 plan-level|foo bar` splits cleanly on the FIRST space into a
    current schema id and a non-empty second field, so a naive reader
    accepts it -- but `stamp_key()` can never build a payload containing
    its own whitespace (a signature is `-`-joined, a ref path is
    whitespace-free), so the accepted value can never match a key
    `make_key()` produces, and the escalation it named is silently lost."""
    assert unstamp_key(f"{KEY_SCHEMA} plan-level|foo bar") is None


def test_unstamp_key_rejects_an_empty_payload():
    assert unstamp_key(f"{KEY_SCHEMA} ") is None


def test_stamp_key_frame_is_disjoint_from_a_pipe_separated_repo_fallback_key():
    """A repo path spelled exactly like the current schema id still
    round-trips through the frame, while the SAME string presented
    unframed (as a legacy value would be) is rejected rather than read as
    a stamped key whose payload is the signature alone."""
    key = f"{KEY_SCHEMA}|some-signature"
    assert unstamp_key(stamp_key(key)) == key
    assert unstamp_key(key) is None


def test_append_cycle_records_the_reviewer_set_that_actually_answered(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(
        str(p), str(cycles), cycle=0, phase="review", verdict="PASS", findings=[],
        reviewers_answered=1, reviewers_configured=2,
    )
    line = json.loads(cycles.read_text(encoding="utf-8").splitlines()[0])
    assert line["reviewers_answered"] == 1
    assert line["reviewers_configured"] == 2


def test_append_cycle_omits_the_reviewer_set_when_not_given(tmp_path):
    """Callers with no reviewer-set concept (bare fixtures, hand-assembled
    records) don't get a meaningless 1/1 forced onto their record."""
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "PASS", [])
    line = json.loads(cycles.read_text(encoding="utf-8").splitlines()[0])
    assert "reviewers_answered" not in line
    assert "reviewers_configured" not in line


def test_append_cycle_is_append_not_overwrite(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "finding one about scope"}])
    append_cycle(str(p), str(cycles), 1, "review", "PASS", [{"desc": "finding two about rollback"}])
    lines = cycles.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


def test_a_desc_that_tokenizes_to_nothing_is_reported_unkeyable(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    res = append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "a a a"}])
    assert res.get("unkeyable")


def test_a_symbol_anchored_repo_key_round_trips_through_append_cycle_and_recur(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    ref = "src/config.py:validate_config"
    desc = "missing null check"
    res = append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"ref": ref, "desc": desc}])
    # The fallback WARNING's own negative half: a symbol leaves the channel
    # silent, not merely the `fallback` flag unset.
    assert "repo_key_fallback" not in res
    assert not res.get("warnings")
    r = recur(str(p), str(cycles), ref, desc)
    assert r["scope"] == "repo"
    assert r["key"] == ref
    assert r["recurrence"] >= 1
    assert r["escalate_candidate"] is True


def test_a_finding_re_raised_on_a_later_cycle_is_a_recurrence(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "no open decisions section present"}])
    r = recur(str(p), str(cycles), None, "no open decisions section present")
    assert r["recurrence"] >= 1
    assert r["escalate_candidate"] is True


def test_a_finding_is_not_a_recurrence_of_its_own_cycle_record(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "no open decisions section present"}])
    r = recur(str(p), str(cycles), None, "no open decisions section present", current=(0, "review"))
    assert r["recurrence"] == 0
    assert r["escalate_candidate"] is False


def test_skipping_the_current_record_keeps_earlier_ones_and_the_other_phase(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "no open decisions section present"}])
    append_cycle(str(p), str(cycles), 1, "review", "FAIL", [{"desc": "no open decisions section present"}])
    append_cycle(str(p), str(cycles), 1, "final", "FAIL", [{"desc": "no open decisions section present"}])
    r = recur(str(p), str(cycles), None, "no open decisions section present", current=(1, "final"))
    assert r["matched_cycles"] == [0, 1]
    assert {m["phase"] for m in r["matches"]} == {"review"}
    assert r["escalate_candidate"] is True


def test_a_brand_new_finding_is_not_a_recurrence(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "no open decisions section present"}])
    r = recur(str(p), str(cycles), None, "the rollback plan is unrealistic given the risk")
    assert r["recurrence"] == 0
    assert r["escalate_candidate"] is False


def test_audit_is_clean_on_appended_records(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "no open decisions section present"}])
    rep = audit_cycles(str(cycles))
    assert rep["verdict"] == "CLEAN"


def test_audit_flags_a_hand_written_record_missing_tokens(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    cycles.write_text(json.dumps({"cycle": 0, "phase": "review", "blocking": [{"key": "plan-level|x", "desc": "x"}]}) + "\n", encoding="utf-8")
    rep = audit_cycles(str(cycles))
    assert rep["verdict"] == "DEGRADED"
    assert rep["missing_tokens"]


def test_audit_skips_a_missing_file_rather_than_raising(tmp_path):
    rep = audit_cycles(str(tmp_path / "nope.jsonl"))
    assert rep["verdict"] == "SKIP"


def test_audit_counts_records_under_a_foreign_or_absent_schema(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 0, "phase": "review", "key_schema": "k0", "blocking": []}) + "\n")
        fh.write(json.dumps({"cycle": 1, "phase": "review", "blocking": []}) + "\n")  # no key_schema at all
    rep = audit_cycles(str(cycles))
    assert rep["stale_schema"] == 2


def test_audit_never_counts_a_record_written_by_this_release_as_stale(tmp_path):
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    append_cycle(str(p), str(cycles), 0, "review", "FAIL", [{"desc": "no open decisions section present"}])
    rep = audit_cycles(str(cycles))
    assert rep["stale_schema"] == 0


#: The two stale shapes a `cycles.jsonl` record comes in, which are NOT the
#: same test: a foreign id is a schema this reader knows it cannot read,
#: while an ABSENT field is every record written before the stamp existed.
#: A reader that compared ids without also rejecting the missing one would
#: pass the first case and read the second as current.
_STALE_SCHEMA_RECORDS = [{"key_schema": "k0"}, {}]


@pytest.mark.parametrize("schema_field", _STALE_SCHEMA_RECORDS)
def test_recur_skips_a_record_under_a_foreign_or_absent_schema(tmp_path, schema_field):
    """A repo key cannot collide across schemas -- but this closes it at
    the other end: a record this release cannot have written must never
    contribute a recurrence either."""
    p = _write_plan(tmp_path)
    cycles = tmp_path / "cycles.jsonl"
    desc = "no open decisions section present"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 0, "phase": "review", **schema_field, "blocking": [
            {"key": "plan-level|" + "-".join(tokens(desc)), "tokens": tokens(desc), "desc": desc},
        ]}) + "\n")
    r = recur(str(p), str(cycles), None, desc)
    assert r["recurrence"] == 0
    assert r["escalate_candidate"] is False


def test_codedepth_exempts_cycle_zero_from_the_drilling_streak(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 0, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/a.py:one"}, {"key": "src/b.py:two"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert rep["boundary_reached"] is False


def test_codedepth_reaches_boundary_after_two_consecutive_fresh_repo_cycles(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 1, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/a.py:one"}]}) + "\n")
        fh.write(json.dumps({"cycle": 2, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/b.py:two"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert rep["boundary_reached"] is True
    assert rep["boundary_first_hit_cycle"] == 2


def test_codedepth_re_citing_the_same_symbols_is_not_drilling(tmp_path):
    """A reviewer re-raising the same code findings cannot drive the
    boundary on stability alone -- cycle 2 re-cites cycle 1's own symbols,
    so `mostly_new` never holds and the streak resets."""
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 1, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/a.py:one"}]}) + "\n")
        fh.write(json.dumps({"cycle": 2, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/a.py:one"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert rep["per_cycle"][1]["drilling"] is False
    assert rep["boundary_reached"] is False


def test_codedepth_treats_a_foreign_or_absent_schema_record_as_a_barrier(tmp_path):
    """A record written by an earlier release carries keys this release can
    no longer build -- it must not count toward the drilling streak, either
    as seen or as new. It is still read (not dropped from the sequence),
    marked `stale_schema`, and forced non-drilling, so it breaks any streak
    straddling it instead of vanishing and letting the cycles on either
    side of it look adjacent."""
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 1, "phase": "review", "key_schema": "k0", "blocking": [{"key": "src/a.py:1"}]}) + "\n")
        fh.write(json.dumps({"cycle": 2, "phase": "review", "blocking": [{"key": "src/b.py:1"}]}) + "\n")  # no key_schema at all
    rep = codedepth(str(cycles))
    assert [c["stale_schema"] for c in rep["per_cycle"]] == [True, True]
    assert [c["drilling"] for c in rep["per_cycle"]] == [False, False]
    assert rep["boundary_reached"] is False


def test_codedepth_a_stale_schema_cycle_resets_the_streak_between_two_fresh_ones(tmp_path):
    """The bug this regression pins: cycles 1 and 3 drill under the current
    schema, separated by a cycle-2 record under a foreign schema. Filtering
    the foreign record out entirely (rather than treating it as a barrier)
    would remove it from the sequence and let cycles 1 and 3 look like a
    two-cycle CONSECUTIVE streak, when a real reviewer's cycle 2 sits
    between them unseen."""
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 1, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/a.py:one"}]}) + "\n")
        fh.write(json.dumps({"cycle": 2, "phase": "review", "key_schema": "k0", "blocking": [{"key": "src/z.py:9"}]}) + "\n")
        fh.write(json.dumps({"cycle": 3, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/b.py:two"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert rep["boundary_reached"] is False
    assert rep["consecutive_drilling"] == 1


def test_a_record_written_by_this_release_is_never_skipped_by_codedepth(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 1, "phase": "review", "key_schema": KEY_SCHEMA, "blocking": [{"key": "src/a.py:one"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert len(rep["per_cycle"]) == 1


# --- decision-scoped findings ------------------------------------------------

DECISION_PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
    type: feat
    depends_on: []
    files: [src/x.py]
---

## PR 1: Add a feature

**Items**:
- [ ] do the thing, and leave `[key: cargo-home]` to its own entry

## Open decisions (human)

- [key: sandbox-cli-gate] How is a CLI release kept from failing open?
  - Default if unresolved: (i)
- [key: main-checkout-writes] What may a main-checkout dispatch write?
  - Default if unresolved: (i)
"""


def _plan_with_decisions(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(DECISION_PLAN, encoding="utf-8")
    return plan


def _line_of(needle: str) -> int:
    return next(i for i, ln in enumerate(DECISION_PLAN.splitlines(), 1) if needle in ln)


def test_two_rewordings_of_one_decision_finding_share_a_key(tmp_path):
    """The failure this closes (plan 07, 2026-09-16): a reviewer asked for
    the same operator choice in six cycles, worded differently each time.
    The token signatures scored 0.14-0.52 Jaccard and the decision keys
    themselves were stripped with the inline code, so escalation drop --
    exact key equality -- missed every re-raise and the run spent six of
    its eight cycles on one unresolvable item."""
    plan = _plan_with_decisions(tmp_path)
    ref = f"{plan}:{_line_of('[key: main-checkout-writes]')}"
    first = make_key(
        str(plan), ref,
        "`[sandbox-cli-gate]` and `[main-checkout-writes]` apply defaults in PR 8 but carry no `decided:`",
    )
    second = make_key(
        str(plan), ref,
        "the five escalation entries cannot substitute for the operator's choice on "
        "`[main-checkout-writes]` and `[sandbox-cli-gate]` -- record `decided:` in both",
    )
    assert first["scope"] == "decision"
    assert first["key"] == second["key"] == "decision|main-checkout-writes+sandbox-cli-gate"


def test_findings_about_different_decisions_keep_different_keys(tmp_path):
    plan = _plan_with_decisions(tmp_path)
    ref = f"{plan}:{_line_of('[key: sandbox-cli-gate]')}"
    one = make_key(str(plan), ref, "`[sandbox-cli-gate]` carries no `decided:`")
    other = make_key(str(plan), ref, "`[main-checkout-writes]` carries no `decided:`")
    assert one["key"] != other["key"]


def test_a_decision_key_named_inside_a_pr_section_stays_pr_scoped(tmp_path):
    plan = _plan_with_decisions(tmp_path)
    ref = f"{plan}:{_line_of('leave `[key: cargo-home]`')}"
    k = make_key(str(plan), ref, "this Item leaves `[cargo-home]` unstated")
    assert k["scope"] == "pr"
    assert k["key"].startswith("PR-1|")


def test_a_decision_finding_naming_no_key_stays_plan_level(tmp_path):
    plan = _plan_with_decisions(tmp_path)
    ref = f"{plan}:{_line_of('[key: sandbox-cli-gate]')}"
    k = make_key(str(plan), ref, "this section lists its entries in no stable order")
    assert k["scope"] == "plan-level"


def test_a_subset_of_an_escalated_decision_is_already_escalated():
    escalated = {"decision|main-checkout-writes+sandbox-cli-gate"}
    assert covered_by_escalated("decision|sandbox-cli-gate", escalated)
    assert covered_by_escalated("decision|main-checkout-writes+sandbox-cli-gate", escalated)


def test_a_decision_finding_naming_a_new_key_is_not_covered():
    escalated = {"decision|main-checkout-writes+sandbox-cli-gate"}
    assert not covered_by_escalated("decision|sandbox-cli-gate+tmp-writes", escalated)


def test_covered_by_escalated_still_matches_every_other_scope_exactly():
    escalated = {"plan-level|one-two-three", "reasona/gh_pr.py:12"}
    assert covered_by_escalated("plan-level|one-two-three", escalated)
    assert covered_by_escalated("reasona/gh_pr.py:12", escalated)
    assert not covered_by_escalated("plan-level|one-two-four", escalated)
