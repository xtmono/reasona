import argparse
from pathlib import Path

import pytest

from reasona.plan import orchestrate, report

#: The plan whose own `[key: legacy-signature-keys]` entry quotes `escalated:`
#: in prose -- the case that exposed the unanchored match.
_DECISION_NAMES_PLAN = Path(__file__).resolve().parents[2] / "docs" / "plans" / "08-decision-names.md"

VALID_PLAN = """---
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
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""

REVIEW_PASS = """=== reasona-plan-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
=== END ==="""

DEV_PASS = """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed it
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""


def review_fail(desc: str) -> str:
    return f"""=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- {desc}
NON_BLOCKING:
=== END ==="""


def _no_lint(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)


def test_a_converged_run_reports_outcome_pr_count_and_per_reviewer_verdict(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS)
    result = orchestrate.run(str(plan), workdir=tmp_path)
    text = report.render(result)
    assert "outcome: CONVERGED" in text
    assert "PR count: 1" in text
    assert "per-reviewer final verdicts: reviewer 0: PASS" in text


def test_a_wave_line_names_its_prs_without_a_concurrency_figure(tmp_path, monkeypatch):
    # run-plan starts a unit once its dependencies ship, never waiting on a
    # wave, so no "up to N at once" figure describes what it does.
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS)
    result = orchestrate.run(str(plan), workdir=tmp_path)
    text = report.render(result)
    assert '  Wave 0: PR 1 "Add a feature"' in text
    assert "at once" not in text


def test_the_report_judges_shared_files_against_the_repo_root(tmp_path, monkeypatch):
    """A `Makefile` the repository holds is reported as non-source, so the
    two units it is shared by read as concurrent."""
    second = VALID_PLAN.split("---\n", 2)[2].replace("PR 1: Add a feature", "PR 2: Add another")
    units = (
        VALID_PLAN.split("---\n", 2)[1].replace("[src/x.py]", "[Makefile]")
        + '  - index: 2\n    title: "Add another"\n    type: feat\n    depends_on: []\n    files: [Makefile]\n'
    )
    plan = tmp_path / "plan.md"
    plan.write_text(f"---\n{units}---\n{VALID_PLAN.split('---\n', 2)[2]}\n{second}", encoding="utf-8")
    (tmp_path / "Makefile").write_text("all:\n")
    _no_lint(monkeypatch)
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS)
    text = report.render(orchestrate.run(str(plan), workdir=tmp_path))
    assert "share non-source ['Makefile']" in text


def test_a_converged_run_reports_the_consolidation_summary(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if label == "consolidate":
            return """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: PR count 2 -> 1; merged PR 2 into PR 1
CONFLICT: none
ESCALATED: none
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path)
    text = report.render(result)
    assert "consolidation: PR count 2 -> 1" in text


def test_a_reported_non_blocking_closure_is_named_under_the_unaddressed_section(tmp_path, monkeypatch):
    """PR 1 item 6: `report.py`'s "Unaddressed NON_BLOCKING" section keeps
    listing everything ever raised (`unaddressed_non_blocking` is never
    pruned), but a cycle whose dev RESULT reported a real
    `NON_BLOCKING_CLOSED` must be named separately, under the same section
    -- guarding on `result.non_blocking_closed`, never dropped silently."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "dev" and label == "dev":
            return """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed the blocking item
CONFLICT: none
ESCALATED: none
SCOPE: n/a
NON_BLOCKING_CLOSED: folded the nit into PR 1
=== END ==="""
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- a nit worth fixing while here
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    text = report.render(result)
    assert "Unaddressed NON_BLOCKING (never folded in, accumulated across the whole run):" in text
    assert "  - a nit worth fixing while here" in text
    assert "Some of the above were, in fact, closed during the run: cycle 0: folded the nit into PR 1" in text


def test_no_closure_line_when_every_cycle_reported_none(tmp_path, monkeypatch):
    """Negative path: `NON_BLOCKING_CLOSED` defaults to "none" on every dev
    RESULT here, so the closure line must not render at all -- the section
    stays exactly as it read before PR 1."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label.startswith("review-") and cycle == 0:
            return """=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- something to fix
NON_BLOCKING:
- a nit worth fixing while here
=== END ==="""
        return REVIEW_PASS if role == "plan_reviewer" else DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(str(plan), workdir=tmp_path, max_cycles=8)
    text = report.render(result)
    assert "  - a nit worth fixing while here" in text
    assert "were, in fact, closed" not in text


def test_an_incomplete_run_reports_remaining_blocking_and_a_rerun_command_with_flags(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    _no_lint(monkeypatch)

    def fake(*, role, label, prompt, model, group, paths, cycle, phase=None, cwd=None, session_role=None, session_index=1):
        if role == "plan_reviewer" and label == "final":
            return review_fail("still missing something")
        if role == "plan_reviewer":
            return REVIEW_PASS
        return DEV_PASS

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    result = orchestrate.run(
        str(plan), workdir=tmp_path, max_cycles=1,
        review_flags=["claude:opus:high"], final_audit_flag="codex:gpt-5.6-sol",
    )
    text = report.render(result)
    assert "outcome: INCOMPLETE: max cycles" in text
    assert "still missing something" in text  # remaining BLOCKING is populated (final phase's own findings)
    assert "re-run: reasona refine-plan" in text
    assert "--review claude:opus:high" in text
    assert "--final-audit codex:gpt-5.6-sol" in text
    assert "--max-cycles 1" in text


def test_the_rerun_hint_names_a_subcommand_the_cli_actually_has(tmp_path):
    """The hint printed the dead `reasona-plan run` for the whole life of the
    merge commit that removed that CLI (docs/ARCHITECTURE.md Appendix A),
    because the assertion above pinned the literal string instead of
    comparing it to the parser. This compares it: prog name, subcommand, and
    every flag the hint can emit are all read back out of
    `cli.build_parser()`, so renaming any of them fails here rather than
    shipping an uncopyable command to the operator.
    """
    from reasona import cli

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(plan, tmp_path)
    # Every optional flag populated, so the loop below sees each one the
    # hint is capable of emitting -- not just the unconditional --max-cycles.
    result = orchestrate.RunResult(
        outcome="INCOMPLETE", cycles=1, paths=paths,
        dev_flag="claude:opus:high", review_flags=["claude:opus:high", "codex:gpt-5.6-sol"],
        final_audit_flag="claude:opus:high", max_cycles=8, profile_flag="default-plan",
    )
    hint = report._rerun_command(result, paths)

    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    prog, subcommand, *rest = hint.split()

    assert prog == parser.prog
    assert subcommand in sub.choices, f"{subcommand!r} is not a reasona subcommand"
    known_flags = {opt for a in sub.choices[subcommand]._actions for opt in a.option_strings}
    assert known_flags, "refine-plan's own parser exposes no options -- this test is looking at the wrong one"
    for token in rest:
        if token.startswith("--"):
            assert token in known_flags, f"the re-run hint emits {token!r}, which `{subcommand}` does not accept"


def test_an_abort_reports_the_reason(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("\n\n", encoding="utf-8")
    result = orchestrate.run(str(plan), workdir=tmp_path)
    text = report.render(result)
    assert "outcome: ABORT" in text
    assert "too empty" in text


def test_open_decisions_are_ranked_escalated_first():
    plan_text = VALID_PLAN + """
## Open decisions (human)

- [key: plan-level|reach-question] Should PR 1 also cover the config migration?
- [key: plan-level|stuck-question] What should the retry policy be?
  - escalated: recurred 3 cycles
"""

    entries = report._open_decision_entries(plan_text)
    assert len(entries) == 2
    ranked_escalated_first = sorted(entries, key=lambda e: not e["escalated"])
    assert ranked_escalated_first[0]["escalated"] is True


@pytest.mark.parametrize("prefix", ["  ", "  - "])
def test_a_signature_on_a_continuation_line_never_reaches_the_entrys_label(prefix):
    """The placement (`[sig: ...]` on an INDENTED continuation line, never
    the entry's first bullet line) is what keeps the converged-run report's
    own entry label readable -- asserted, not merely assumed. Both anchored
    forms, bare indent and indent plus `- `, classify and keep the reason."""
    plan_text = VALID_PLAN + f"""
## Open decisions (human)

- [key: stuck-finding] A stuck finding.
{prefix}escalated: recurred 2 cycles
{prefix}[sig: plan-level|foo-bar]
"""
    entries = report._open_decision_entries(plan_text)
    assert len(entries) == 1
    assert entries[0]["escalated"] is True
    assert entries[0]["escalation_reason"] == "recurred 2 cycles"
    assert entries[0]["text"] == "A stuck finding."
    assert "[sig:" not in entries[0]["text"]
    assert "plan-level|foo-bar" not in entries[0]["text"]


def test_reach_only_counts_actual_pr_numbers_not_trailing_korean_particles():
    """61-dev's report: a Korean sentence naming several PRs by number also
    has "PR" immediately followed by a particle or closing punctuation
    elsewhere in the same entry (`PR 로`, `PR 을`, `PR 28)은`) -- none of
    those are PR references, and counting them inflates `reach`, which
    ranking (`non_escalated.sort(key=lambda e: -len(e["reach"]))`) and the
    rendered "gates this many PRs" both depend on."""
    plan_text = VALID_PLAN + """
## Open decisions (human)

- [key: plan-level|reach-count] 이 결정은 PR 23, PR 27)과, PR 28, PR 28)은 PR 로 PR 을 결정한다.
"""
    entries = report._open_decision_entries(plan_text)
    assert entries[0]["reach"] == ["23", "27", "28"]


def test_an_entry_that_only_quotes_escalated_in_prose_is_not_an_escalation():
    """The SECOND reader of the `escalated:` tag agrees with `check_plan`'s:
    this plan's own `[key: legacy-signature-keys]` entry names the tag
    twice while deciding what happens to a legacy name, and must not be
    classified as an escalation on that account."""
    plan_text = _DECISION_NAMES_PLAN.read_text(encoding="utf-8")
    entries = report._open_decision_entries(plan_text)
    legacy = next(e for e in entries if e["key"] == "legacy-signature-keys")
    assert "`escalated:` entry" in legacy["body"]  # the entry still quotes the tag
    assert legacy["escalated"] is False


def test_decided_keeps_matching_wherever_it_appears():
    """`decided:` stays UNANCHORED in this reader too: an inline decision on
    the first bullet line and one inside continuation prose both count."""
    plan_text = VALID_PLAN + """
## Open decisions (human)

- [key: inline-decided] Which cap? decided: 10
- [key: prose-decided] Which retry policy?
  - Context: the operator decided: exponential, in prose
"""
    entries = report._open_decision_entries(plan_text)
    assert [e["decided"] for e in entries] == ["10", "exponential, in prose"]


def test_open_decision_entries_capture_options_default_and_decided():
    plan_text = VALID_PLAN + """
## Open decisions (human)

- [key: plan-level|rejection-delta] Does the category axis inherit the join axis's rejection contract?
  - Options: (i) accept the tightening (ii) WARN instead of a hard error (iii) drop the contract
  - Default if unresolved: (i)
  - decided: (i) -- nothing breaks today
"""
    entries = report._open_decision_entries(plan_text)
    assert len(entries) == 1
    e = entries[0]
    assert "accept the tightening" in e["options"]
    assert e["default"] == "(i)"
    assert e["decided"].startswith("(i)")


def test_an_undecided_entry_is_rendered_with_a_warning_note(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(
        VALID_PLAN + """
## Open decisions (human)

- [key: plan-level|undecided-thing] Something still open.
  - Default if unresolved: X
""",
        encoding="utf-8",
    )
    _no_lint(monkeypatch)
    monkeypatch.setattr(orchestrate, "dispatch_role", lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS)
    result = orchestrate.run(str(plan), workdir=tmp_path)
    text = report.render(result)
    assert "NOT decided" in text
    assert "refuses to start" in text


def test_a_reduced_reviewer_set_marks_the_outcome_line_and_survives_a_resumed_run(tmp_path):
    """docs/plans/01-1-model-spec-parser.md PR 6: "Mark the cycle's own
    record with the reviewer set that actually answered, so a CONVERGED
    outcome reached on a reduced set is never indistinguishable from one
    reached on the full set. The report's outcome line carries the same
    mark." Persisted on `state.json` (not just `ReviewAllResult`), so a
    resumed run -- a fresh `state_mod.load()`, not the same Python object --
    does not lose it.
    """
    from reasona.plan import state as state_mod

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    st = state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    st.reviewers_answered = 1
    st.reviewers_configured = 2
    state_mod.save(st, paths.state_path)

    # Simulate resume: reload from disk, not the same in-memory object.
    resumed = state_mod.load(paths.state_path)
    assert resumed.reviewers_answered == 1 and resumed.reviewers_configured == 2

    result = orchestrate.RunResult(outcome="CONVERGED", cycles=1, final_verdict="PASS", paths=paths)
    text = report.render(result)
    assert "outcome: CONVERGED (reduced reviewer set: 1/2)" in text


def test_a_full_reviewer_set_carries_no_reduced_set_mark(tmp_path):
    from reasona.plan import state as state_mod

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    st = state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    st.reviewers_answered = 2
    st.reviewers_configured = 2
    state_mod.save(st, paths.state_path)

    result = orchestrate.RunResult(outcome="CONVERGED", cycles=1, final_verdict="PASS", paths=paths)
    text = report.render(result)
    assert "outcome: CONVERGED" in text
    assert "reduced reviewer set" not in text


def test_escalation_overflow_is_measured_against_total_blocking_raised_not_open_decision_count(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(
        VALID_PLAN + """
## Open decisions (human)

- [key: plan-level|a] one
  - escalated: recurred
- [key: plan-level|b] two
  - escalated: recurred
- [key: plan-level|c] three
  - escalated: recurred
""",
        encoding="utf-8",
    )
    _no_lint(monkeypatch)

    from reasona.plan import state as state_mod

    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    st = state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    # exactly 3 escalations -- below the flat ">3" threshold, so only the
    # ratio-to-total-raised clause is exercised here: with a large enough
    # BLOCKING volume, 3 escalations should NOT read as overflow.
    st.total_blocking_raised = 1000
    state_mod.save(st, paths.state_path)

    result = orchestrate.RunResult(outcome="CONVERGED", cycles=3, final_verdict="PASS", paths=paths)
    text = report.render(result)
    assert "needs human RE-WORK" not in text
    assert "3 escalated of" in text


def test_a_decided_escalation_is_neither_ranked_nor_counted_as_rework(tmp_path, monkeypatch):
    """The 57-dev report: "13 items ESCALATED ... needs RE-WORK" and the
    ranked "Human decisions" both counted entries a human had already
    decided."""
    decided = "".join(
        f"- [key: plan-level|d{i}] decided question {i}\n  - escalated: recurred\n  - decided: yes\n" for i in range(4)
    )
    plan = tmp_path / "plan.md"
    plan.write_text(
        VALID_PLAN + "\n## Open decisions (human)\n\n" + decided
        + "- [key: plan-level|open] still open\n  - Default if unresolved: X\n",
        encoding="utf-8",
    )
    from reasona.plan import state as state_mod

    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)
    st = state_mod.State(plan_file=str(paths.plan_file), repo_root=str(paths.repo_root), plan_name=paths.plan_name, max_cycles=8)
    st.total_blocking_raised = 5  # 4 escalations of 5 raised would read as overflow
    state_mod.save(st, paths.state_path)

    text = report.render(orchestrate.RunResult(outcome="CONVERGED", cycles=3, final_verdict="PASS", paths=paths))

    assert "RE-WORK" not in text
    assert "ESCALATED" not in text
    assert "[1] still open" in text
    assert "[2]" not in text
    assert "decided question 0 -- decided: yes" in text
    assert "0 escalated of 1 open decision" in text


def test_a_moot_note_is_listed_for_the_operator(tmp_path):
    """62-1-dev, project-e plan 62-1: dev may not remove an operator decision; one
    it thinks no longer applies is marked `moot:` and listed here, where
    the operator decides whether to delete the entry."""
    plan = tmp_path / "plan.md"
    plan.write_text(
        VALID_PLAN + "\n## Open decisions (human)\n\n"
        "- [key: citation-scope] Which docs may cite the audit spec?\n"
        "  - decided: (ii)\n"
        "  - moot: PR 3 was split into PR 4/5 and neither cites the spec\n",
        encoding="utf-8",
    )
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    text = report.render(orchestrate.RunResult(outcome="CONVERGED", cycles=1, final_verdict="PASS", paths=paths))

    assert "citation-scope" in text and "PR 3 was split into PR 4/5" in text
    assert "operator" in text


def test_an_entry_revisiting_a_decision_is_listed_for_the_operator(tmp_path):
    """65-plan, project-e plans 60-64-1: a finding the body could not satisfy
    without changing a decision goes to a `revisits:` entry, never into
    the body. The report names the decision it reopens."""
    plan = tmp_path / "plan.md"
    plan.write_text(
        VALID_PLAN + "\n## Open decisions (human)\n\n"
        "- [key: overlimit-default] Which default on an over-limit body?\n"
        "  - decided: (i) fail_open\n"
        "- [key: overlimit-default-revisit] Review wants fail_closed.\n"
        "  - escalated: the body cannot follow both\n"
        "  - revisits: [key: overlimit-default]\n",
        encoding="utf-8",
    )
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    text = report.render(orchestrate.RunResult(outcome="CONVERGED", cycles=1, final_verdict="PASS", paths=paths))

    assert "[key: overlimit-default-revisit] reopens [key: overlimit-default]" in text


def test_no_revisit_section_without_a_revisits_entry(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        VALID_PLAN + "\n## Open decisions (human)\n\n- [key: a] Question?\n  - decided: yes\n",
        encoding="utf-8",
    )
    paths = orchestrate.paths_for(str(plan), tmp_path)
    orchestrate.setup(paths)

    text = report.render(orchestrate.RunResult(outcome="CONVERGED", cycles=1, final_verdict="PASS", paths=paths))

    assert "reopens" not in text


def test_a_fenced_open_decisions_example_has_no_entries():
    plan_text = "## PR 1: x\n\n```markdown\n## Open decisions (human)\n\n- [key: example] A question.\n```\n"

    assert report._open_decision_entries(plan_text) == []


def test_the_rerun_hint_repeats_the_profile_flag_only_when_one_was_given(tmp_path):
    """A resume without it would read the next layer down, and so could
    continue the run under a different profile's prompts."""
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    paths = orchestrate.paths_for(plan, tmp_path)

    given = orchestrate.RunResult(outcome="INCOMPLETE", cycles=1, paths=paths, profile_flag="house-plan")
    omitted = orchestrate.RunResult(outcome="INCOMPLETE", cycles=1, paths=paths)

    assert "--profile house-plan" in report._rerun_command(given, paths)
    assert "--profile" not in report._rerun_command(omitted, paths)
