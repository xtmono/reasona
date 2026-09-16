import json

from reasona.plan.finding_key import (
    append_cycle,
    audit_cycles,
    codedepth,
    covered_by_escalated,
    make_key,
    recur,
    tokens,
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
    k = make_key(str(p), "src/config.py:42", "missing null check")
    assert k["scope"] == "repo"
    assert k["key"] == "src/config.py:42"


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


def test_codedepth_exempts_cycle_zero_from_the_drilling_streak(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 0, "phase": "review", "blocking": [{"key": "src/a.py:1"}, {"key": "src/b.py:1"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert rep["boundary_reached"] is False


def test_codedepth_reaches_boundary_after_two_consecutive_fresh_repo_cycles(tmp_path):
    cycles = tmp_path / "cycles.jsonl"
    with cycles.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cycle": 1, "phase": "review", "blocking": [{"key": "src/a.py:1"}]}) + "\n")
        fh.write(json.dumps({"cycle": 2, "phase": "review", "blocking": [{"key": "src/b.py:1"}]}) + "\n")
    rep = codedepth(str(cycles))
    assert rep["boundary_reached"] is True
    assert rep["boundary_first_hit_cycle"] == 2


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
