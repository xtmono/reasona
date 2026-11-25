import re
from importlib import resources

import pytest

from reasona.plan import finding_key
from reasona.plan.finding_key import stamp_key
from reasona.plan.roles import (
    Finding,
    ReviewResult,
    RoleStatus,
    consolidate_prompt,
    dev_fix_prompt,
    final_review_prompt,
    parse_dev_result,
    parse_review_result,
    plan_format_block,
    reformat_prompt,
    review_prompt,
)


def test_plan_format_block_extracts_the_role_invariants_fence():
    block = plan_format_block()
    assert "SINGLE AUTHORITY" in block
    assert "BEGIN ROLE-INVARIANTS" not in block  # the fence markers themselves are stripped


def test_review_prompt_embeds_the_invariants_and_result_path(tmp_path):
    p = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=0, result_path="/x/r.txt", workdir=tmp_path)
    assert "SINGLE AUTHORITY" in p
    assert "/x/r.txt" in p
    assert "confirm+regression" not in p  # cycle 0 = from-scratch, no append


def test_review_prompt_names_its_result_file_as_the_one_output_channel(tmp_path):
    """refine-plan reads `result_path`, so the preamble keeps the file channel."""
    p = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=0, result_path="/x/r.txt", workdir=tmp_path)
    assert "names an absolute file path" in p
    assert "final answer" not in p


def test_review_prompt_on_cycle_one_appends_confirm_regression_with_prior_findings(tmp_path):
    prior = ReviewResult(verdict="FAIL", blocking=["plan.md:5 — missing rollback — add one"])
    p = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=1, result_path="/x/r.txt", workdir=tmp_path, prior=prior, dev_changes="added rollback")
    assert "confirm+regression" in p
    assert "missing rollback" in p
    assert "added rollback" in p


def test_review_prompt_reads_a_project_local_override_before_the_packaged_default(tmp_path):
    override_dir = tmp_path / ".reasona" / "prompts" / "default-plan"
    override_dir.mkdir(parents=True)
    (override_dir / "review.md").write_text("CUSTOM REVIEW $plan_file $repo_root $plan_format_block $cycle $result_path $confirm_regression_block", encoding="utf-8")
    p = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=0, result_path="/x/r.txt", workdir=tmp_path)
    # The override supplies the ASSIGNMENT, which now follows the invariant
    # preamble every role prompt opens with (`reasona.role_preamble`) --
    # so it is no longer the first thing in the string, only the first thing
    # after the separator.
    assert "CUSTOM REVIEW" in p
    assert p.split("\n---\n\n", 1)[1].startswith("CUSTOM REVIEW")


def test_dev_fix_prompt_lists_every_blocking_finding(tmp_path):
    findings = [Finding(ref="src/a.py:1", desc="missing check", fix="add it", reviewer=0)]
    p = dev_fix_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=2, blocking=findings, result_path="/x/r.txt", workdir=tmp_path)
    assert "src/a.py:1" in p
    assert "missing check" in p
    assert "[reviewer 0]" in p


def test_dev_fix_prompt_from_final_review_asks_for_a_scope_classification(tmp_path):
    p = dev_fix_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=3, blocking=[], result_path="/x/r.txt", workdir=tmp_path, from_final_review=True)
    assert "SCOPE: mechanical|substantive" in p
    assert "FINAL REVIEW" in p


def test_a_finding_with_a_key_renders_the_sig_tag_so_the_dev_can_escalate_it(tmp_path):
    findings = [Finding(ref=None, desc="a recurring nit", key="plan-level|recurring-nit", tag="ESCALATE")]
    p = dev_fix_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=2, blocking=findings, result_path="/x/r.txt", workdir=tmp_path)
    assert f"[sig: {stamp_key('plan-level|recurring-nit')}]" in p
    assert "ESCALATE:" in p


def test_dev_fix_prompt_renders_the_non_blocking_block_when_given_items(tmp_path):
    p = dev_fix_prompt(
        plan_file="/x/plan.md", repo_root="/x", cycle=2, blocking=[], result_path="/x/r.txt", workdir=tmp_path,
        non_blocking=["plan.md:5 — a nit worth fixing while here"],
    )
    assert "plan.md:5 — a nit worth fixing while here" in p
    assert "never a failure and never gates RESULT" in p


def test_dev_fix_prompt_renders_no_non_blocking_block_when_the_list_is_empty(tmp_path):
    p = dev_fix_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=2, blocking=[], result_path="/x/r.txt", workdir=tmp_path)
    assert "close as many as fit" not in p
    assert "never gates RESULT" not in p
    assert "NON_BLOCKING_CLOSED:" in p  # the RESULT-block field itself is unconditional


def test_consolidate_prompt_mentions_both_goals(tmp_path):
    p = consolidate_prompt(plan_file="/x/plan.md", repo_root="/x", result_path="/x/r.txt", workdir=tmp_path)
    assert "MERGE OVERLAPPING PRs" in p
    assert "MAXIMIZE PARALLELISM" in p


def test_final_review_prompt_pass_one_has_no_confirm_regression_append(tmp_path):
    p = final_review_prompt(plan_file="/x/plan.md", repo_root="/x", pass_number=1, result_path="/x/r.txt", workdir=tmp_path)
    assert "final pass >= 2" not in p


def test_final_review_prompt_pass_two_resumes_with_prior_context(tmp_path):
    prior = ReviewResult(verdict="FAIL", blocking=["missing metric"])
    p = final_review_prompt(plan_file="/x/plan.md", repo_root="/x", pass_number=2, result_path="/x/r.txt", workdir=tmp_path, prior=prior, dev_changes="added metric")
    assert "confirm+regression" in p
    assert "missing metric" in p
    assert "added metric" in p


def test_a_resumed_reviewer_is_told_to_read_the_plan_again(tmp_path):
    """The 57-dev report: a reviewer resumed with `--resume` answered from
    the revision it remembered, and raised as BLOCKING what the current
    text had already closed."""
    prior = ReviewResult(verdict="FAIL", blocking=["x"])
    review = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=1, result_path="/x/r.txt",
                           workdir=tmp_path, prior=prior, dev_changes="y")
    final = final_review_prompt(plan_file="/x/plan.md", repo_root="/x", pass_number=2, result_path="/x/r.txt",
                                workdir=tmp_path, prior=prior, dev_changes="y")
    assert "Re-read it in full now" in review
    assert "Re-read it in full now" in final


def test_a_first_review_carries_no_re_read_note(tmp_path):
    p = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=0, result_path="/x/r.txt", workdir=tmp_path)
    assert "Re-read it in full now" not in p


def test_the_prompts_agree_on_the_post_split_key_and_signature_contract(tmp_path):
    """The 57-dev report's original defect (dev_fix told the dev to copy the
    orchestrator's key while the plan format told every reviewer `[key:
    <slug>]`) is what the pre-split guard here used to pin. 08-decision-names
    PR 1 resolves it by splitting the one tag into two: this is the
    post-split agreement the guard is actually for -- the fence is the ONE
    place both tags are defined, `dev_fix.md` carries only the action `dev`
    takes with them (never restating the fence's definition), and
    `review.md` names the `[sig: ...]` value, not the `[key: ...]` spelling,
    as the half that must never be rewritten."""
    block = plan_format_block()
    assert "[key: <key>]" in block  # the fence defines the NAME
    assert "[sig: ...]" in block  # ... and the SIGNATURE, on the same entry
    assert "OPEN their own" in block  # ... on a continuation line of its own
    assert "REPORTED, never blocking" in block  # ... and a missing one only warns
    assert "never a format defect" in block

    dev_fix = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", "dev_fix.md")
        .read_text(encoding="utf-8")
    )
    assert "[key:" in dev_fix and "[sig:" in dev_fix  # the action names both tags
    escalated_field = next(ln for ln in dev_fix.splitlines() if ln.startswith("ESCALATED:"))
    assert "[sig: <signature>]" in escalated_field  # the RESULT field's shape is pinned
    assert "kebab-case slug" not in dev_fix  # action only, no hand-copied definition

    review = review_prompt(plan_file="/x/plan.md", repo_root="/x", cycle=0, result_path="/x/r.txt", workdir=tmp_path)
    assert "may be re-spelled freely" in review
    assert "`[sig: ...]` VALUE" in review
    assert "breaks the match the orchestrator makes on it" in review


#: A signature EXAMPLE as a role is shown one -- a key whose left half is a
#: scope prefix the orchestrator actually builds. Matched by shape rather
#: than by the example's own wording, so it keeps finding them after the
#: example is reworded, and it never catches the alternation spans the same
#: files are full of (`feat|fix|docs`, `PASS|FAIL`, `exit0|exit_nonzero`).
_SIGNATURE_EXAMPLE = re.compile(r"(?:PR-[\w.-]+|plan-level|decision)\|[^\s`\]]+")

#: The two texts a ROLE is shown a stamped value in and copies from. Both
#: hard-code the schema id, and `finding_key.KEY_SCHEMA`'s own docstring
#: tells the next author to bump that constant -- so a bump has to fail
#: here rather than leave a stale example behind, since a stale example is
#: what a dev copies.
_STAMPED_EXAMPLE_SOURCES = [
    ("reasona.plan.reference.prompts", ("default-plan", "dev_fix.md")),
    ("reasona.plan.reference", ("plan-format.md",)),
]


@pytest.mark.parametrize("package,parts", _STAMPED_EXAMPLE_SOURCES)
def test_every_signature_example_a_role_is_shown_carries_the_current_schema(package, parts):
    text = resources.files(package).joinpath(*parts).read_text(encoding="utf-8")
    examples = list(_SIGNATURE_EXAMPLE.finditer(text))
    assert examples, f"{parts[-1]} shows no signature example to check"
    for m in examples:
        assert text[: m.start()].endswith(f"{finding_key.KEY_SCHEMA} "), (
            f"{parts[-1]} shows an unstamped or stale-schema signature: {text[max(0, m.start() - 40):m.end()]!r}"
        )


def test_final_review_prompt_does_not_re_raise_codedepth_escalated_entries():
    p = final_review_prompt(plan_file="/x/plan.md", repo_root="/x", pass_number=1, result_path="/x/r.txt", workdir="/x")
    assert "plan<->code reconciliation depth boundary" in p


def test_parse_review_result_extracts_verdict_and_blocking():
    text = """some agent chatter

=== reasona-plan-review RESULT ===
VERDICT: FAIL
BLOCKING:
- plan.md:10 — missing rollback — add one
NON_BLOCKING:
- plan.md:20 — nit
=== END ===
"""
    r = parse_review_result(text)
    assert r.verdict == "FAIL"
    assert r.blocking == ["plan.md:10 — missing rollback — add one"]
    assert r.non_blocking == ["plan.md:20 — nit"]
    assert r.parsed is True
    assert r.role_status is RoleStatus.COMPLETE  # a real answer, well-formed FAIL and all


def test_parse_review_result_with_empty_blocking_passes():
    text = """=== reasona-plan-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
- plan.md:1 — a suggestion
=== END ===
"""
    r = parse_review_result(text)
    assert r.verdict == "PASS"
    assert r.blocking == []


def test_parse_review_result_missing_block_is_inconclusive_not_a_finding():
    """worker.md:105: a missing/unparseable RESULT block is the absence of a
    verdict, not a FAIL verdict with a synthesized blocking line -- PR 6
    closes the path that turned a dispatch failure into a `Finding` (and
    from there, into a plan-file `## Open decisions (human)` entry)."""
    r = parse_review_result("the agent said something unparseable")
    assert r.parsed is False
    assert r.role_status is RoleStatus.INCONCLUSIVE
    assert r.blocking == []  # never a synthetic "result block missing" finding


def test_parse_review_result_a_block_with_no_verdict_line_is_also_inconclusive():
    """A present RESULT block with an unreadable VERDICT line is the SAME
    "no answer" shape as a missing block entirely -- both must stay a
    non-finding."""
    text = """=== reasona-plan-review RESULT ===
BLOCKING:
NON_BLOCKING:
=== END ==="""
    r = parse_review_result(text)
    assert r.parsed is False
    assert r.role_status is RoleStatus.INCONCLUSIVE
    assert r.blocking == []


def test_parse_dev_result_extracts_all_fields():
    text = """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: added rollback note to PR 1
CONFLICT: none
ESCALATED: none
SCOPE: mechanical
=== END ===
"""
    r = parse_dev_result(text)
    assert r.result == "PASS"
    assert r.changes == "added rollback note to PR 1"
    assert r.scope == "mechanical"


def test_parse_dev_result_reads_non_blocking_closed_when_present():
    text = """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: added rollback note to PR 1
CONFLICT: none
ESCALATED: none
SCOPE: mechanical
NON_BLOCKING_CLOSED: folded the plan.md:5 nit into PR 1
=== END ===
"""
    r = parse_dev_result(text)
    assert r.non_blocking_closed == "folded the plan.md:5 nit into PR 1"
    assert r.parsed is True  # a present NON_BLOCKING_CLOSED never affects readability


def test_parse_dev_result_defaults_non_blocking_closed_to_none_when_absent():
    """An older prompt profile, or a dev that simply never writes the line
    -- report-only, so its absence must never demote a real RESULT/CHANGES
    answer to INCONCLUSIVE, matching CONFLICT/ESCALATED's own default."""
    r = parse_dev_result(
        """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: added rollback note to PR 1
CONFLICT: none
ESCALATED: none
SCOPE: mechanical
=== END ==="""
    )
    assert r.non_blocking_closed == "none"
    assert r.parsed is True
    assert r.role_status is RoleStatus.COMPLETE


def test_parse_dev_result_missing_block_is_inconclusive_not_a_finding():
    r = parse_dev_result("nothing here")
    assert r.result == "FAIL"
    assert r.parsed is False
    assert r.role_status is RoleStatus.INCONCLUSIVE


def test_role_status_names_the_inconclusive_state_the_same_way_the_dev_half_does():
    """docs/plans/01-1-model-spec-parser.md PR 6: the two halves should name
    this state the same way -- `reasona.finding_adapter.RoleStatus` is
    the dev half's own spelling."""
    from reasona.finding_adapter import RoleStatus as DevRoleStatus

    assert RoleStatus.INCONCLUSIVE.value == DevRoleStatus.INCONCLUSIVE.value == "INCONCLUSIVE"


def test_parse_dev_result_present_block_with_an_unreadable_result_line_is_inconclusive():
    """The dev half's mirror of
    `test_parse_review_result_a_block_with_no_verdict_line_is_also_inconclusive`:
    the block is there and every other field reads fine, but `RESULT:` is
    bolded, so no verdict was actually delivered. `parsed` must say so --
    otherwise `_parsed_ok()` ends the retry loop after 1 attempt and the
    caller reads the fallback `FAIL` as the dev's real answer."""
    text = """=== reasona-plan-dev RESULT ===
**RESULT: PASS**
CHANGES: added rollback note to PR 1
CONFLICT: none
ESCALATED: none
SCOPE: substantive
=== END ==="""
    r = parse_dev_result(text)
    assert r.parsed is False
    assert r.role_status is RoleStatus.INCONCLUSIVE
    assert r.result == "FAIL"


def test_parse_dev_result_present_block_with_no_result_line_at_all_is_inconclusive():
    text = """=== reasona-plan-dev RESULT ===
CHANGES: rewrote PR 3's Tests section
CONFLICT: none
=== END ==="""
    r = parse_dev_result(text)
    assert r.parsed is False
    assert r.role_status is RoleStatus.INCONCLUSIVE


#: A rule every plan-side role must obey has exactly one home: the
#: `<!-- BEGIN/END ROLE-INVARIANTS -->` fence, because `plan_format_block()`
#: is the only path from `plan-format.md` into a dispatched prompt. Written
#: anywhere else in that file it reaches a human editing `docs/plans/` and
#: nobody else -- so the roles end up carrying it by hand-copy, and one fact
#: acquires five definitions. `tests/test_role_preamble.py` records the first
#: instance of this shape ("read the source FULLY" sat outside the fence);
#: these two pin the rules that hit it since.
#: Each entry is (headline, definition, copy_marker). `copy_marker` is the
#: string the hand-copies ACTUALLY shared -- never the fence's own current
#: phrasing, which the copies had already drifted away from ("not baselines"
#: vs "never baselines"). Asserting on the phrasing just written is the
#: false-negative the invariants block names: verify by concept, not by the
#: sentence you edited.
_FENCED_RULES = [
    ("PR SIZE = DELIVERABLE COUNT", "a contract revertible on", "revertible on"),
    ("DRIFT DISCIPLINE", "POST-CONDITIONS, never baselines", "249 lines"),
    # Born inside the fence, so no hand-copy exists yet: the marker is the
    # phrase a copy would have to carry to restate the footprint duty.
    ("CROSS-PR PREMISES", "what the deletion leaves unused", "leaves unused"),
    # dev_fix.md once restated the name's shape beside the action it asks for.
    ("Open decisions (human)", "a short kebab-case slug naming the question", "kebab-case slug"),
    # Born inside the fence: the marker is what a copy would carry to restate
    # why an implementation detail leaves Items.
    ("ITEMS ARE THE MERGE CONTRACT", "Design keeps HOW", "held for a human"),
]

_ROLE_PROMPTS = ["review.md", "consolidate.md", "dev_fix.md", "final_review.md", "reformat.md"]


@pytest.mark.parametrize("headline,definition,copy_marker", _FENCED_RULES)
def test_role_rules_are_defined_inside_the_injected_fence(headline, definition, copy_marker):
    block = plan_format_block()
    assert headline in block
    assert definition in block


@pytest.mark.parametrize("template", _ROLE_PROMPTS)
@pytest.mark.parametrize("headline,definition,copy_marker", _FENCED_RULES)
def test_no_role_prompt_restates_a_fenced_rule(template, headline, definition, copy_marker):
    text = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", template)
        .read_text(encoding="utf-8")
    )
    assert copy_marker not in text, f"{template} restates {headline}, which the fence already defines"


#: The fence delivers CROSS-PR PREMISES to every role, but a reviewer's
#: reconcile scope is a closed list ("Exactly N checks are IN SCOPE") and
#: reads everything else as out of scope. Unlisted, the rule reaches the
#: reviewer and is never checked -- target-repo plan 56 PR 5 relied
#: on a `target-iam -> target-common` edge its own ancestor PR 1 removed.
@pytest.mark.parametrize("template", ["review.md", "final_review.md"])
def test_reviewers_list_cross_pr_premises_as_in_scope(template):
    text = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", template)
        .read_text(encoding="utf-8")
    )
    assert "CROSS-PR PREMISES" in text


@pytest.mark.parametrize("headline,definition,copy_marker", _FENCED_RULES)
def test_every_role_prompt_receives_the_fenced_rule(tmp_path, headline, definition, copy_marker):
    common = {"plan_file": "/x/plan.md", "repo_root": "/x", "result_path": "/x/r.txt", "workdir": tmp_path}
    rendered = [
        review_prompt(cycle=0, **common),
        consolidate_prompt(**common),
        dev_fix_prompt(blocking=[Finding(ref="PR 1", desc="split it")], cycle=1, **common),
        final_review_prompt(pass_number=1, **common),
        reformat_prompt(
            source_file="/x/prd.md", repo_root="/x", staging_dir="/x/s", out_dir="/x/o",
            result_path="/x/r.txt", workdir=tmp_path,
        ),
    ]
    for p in rendered:
        assert definition in p


#: The RESULT templates and `orchestrate._parse_finding` are one contract:
#: the template tells the reviewer what shape to write, the parser turns it
#: into the recurrence/escalation key. Nothing bound the two, so 0.1.45
#: changed the templates to `path + symbol (line optional)` and the suite
#: stayed green while `_LINE_REF`'s `\S+` backtracked onto a hyphen INSIDE
#: the path -- yielding a truncated, fabricated ref rather than no ref at
#: all. `crates/target-audit/src/lib.rs ReasonVolumeAxis` became `crates/project-e`,
#: collapsing every finding under `crates/target-*` onto one key.
_RESULT_TEMPLATE_PROMPTS = ["review.md", "final_review.md"]


@pytest.mark.parametrize("template", _RESULT_TEMPLATE_PROMPTS)
def test_result_template_asks_for_the_ref_shape_the_parser_reads(template):
    """The RESULT template's BLOCKING prefix: a plan finding is identified
    by LINE, a repo finding by the SYMBOL the reviewer read -- `_parse_
    finding()` reads this same prefix verbatim (`orchestrate._LINE_REF`).
    NON_BLOCKING is not part of this contract (`finding_key.append_cycle()`
    never logs it), so its `<file:line>` shape is untouched."""
    text = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", template)
        .read_text(encoding="utf-8")
    )
    assert "<plan file:line | repo file:symbol>" in text
    assert "<file:line>" in text


def test_reconcile_rules_still_demand_a_line_plus_symbol_citation():
    """Only the RESULT ref prefix moved to the symbol -- the evidence rules
    that make a reviewer actually OPEN the file and read it still demand
    both a line (as evidence, inside the finding's own text) and a symbol
    (`[key: repo-key-anchor]`'s own "the ref prefix and the evidence
    citation are two different things" item)."""
    review = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", "review.md")
        .read_text(encoding="utf-8")
    )
    assert review.count("file:line` + symbol") >= 2  # RECONCILE preamble and CROSS-PR PREMISES

    final_confirm = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", "final_confirm_regression.md")
        .read_text(encoding="utf-8")
    )
    assert "file:line` + symbol" in final_confirm


def test_a_ref_with_an_internal_space_yields_no_ref_not_a_truncated_one():
    from reasona.plan.orchestrate import _parse_finding

    good = _parse_finding("crates/target-audit/src/lib.rs:142 — X — fix", 0)
    assert good.ref == "crates/target-audit/src/lib.rs:142"

    spaced = _parse_finding("crates/target-audit/src/lib.rs ReasonVolumeAxis — X — fix", 0)
    assert spaced.ref is None, "a ref the parser cannot read must be dropped, never truncated"


#: Every separator a reviewer plausibly writes. The em dash is what the
#: RESULT templates show, but ASCII `--` is what the dev-side prompts
#: demand ("separate ... with a plain ASCII `--`") and what a model that
#: does not emit em dashes produces, so dropping it loses the ref silently
#: -- the same plan-level collapse this pair of tests exists to prevent.
@pytest.mark.parametrize("sep", ["—", "--", "-"])
def test_every_plausible_separator_still_yields_the_ref(sep):
    from reasona.plan.orchestrate import _parse_finding

    f = _parse_finding(f"crates/target-audit/src/lib.rs:142 {sep} X {sep} fix", 0)
    assert f.ref == "crates/target-audit/src/lib.rs:142"
    assert f.desc == f"X {sep} fix"


def test_a_symbol_ref_parses_whole_while_a_line_cited_in_prose_stays_in_the_description():
    """The ref prefix names IDENTITY (the symbol); the finding's own text
    still carries the EVIDENCE (the line) -- `[key: repo-key-anchor]`'s own
    "two different things" item. Neither is dropped by the split."""
    from reasona.plan.orchestrate import _parse_finding

    f = _parse_finding("crates/target-audit/src/lib.rs:ReasonVolumeAxis — line 142 contradicts this — fix", 0)
    assert f.ref == "crates/target-audit/src/lib.rs:ReasonVolumeAxis"
    assert f.desc == "line 142 contradicts this — fix"


def test_consolidate_prompt_lists_the_format_gate_advisories(tmp_path):
    common = dict(plan_file="/x/plan.md", repo_root="/x", result_path="/x/r.txt", workdir=tmp_path)
    p = consolidate_prompt(**common, advisories=["PR 2 depends_on 1 shares only ['docs/release.md']"])
    assert "- PR 2 depends_on 1 shares only ['docs/release.md']" in p
    assert "shares only" not in consolidate_prompt(**common)


def test_consolidate_merge_trigger_cannot_undo_the_split_goal(tmp_path):
    """Goal 1 (MERGE) and goal 2 (SPLIT) run in ONE pass with no stated
    order, so an unconditioned merge trigger can re-bundle what the split
    just separated. `both editing the same files for the same purpose`
    was exactly that: two deliverables sharing two files is the measured
    worst case (plan 52 PR6), and it reads as a merge candidate unless
    deliverables are counted first. A shared file is goal 3's re-scoping
    question instead.
    """
    p = consolidate_prompt(plan_file="/x/plan.md", repo_root="/x", result_path="/x/r.txt", workdir=tmp_path)
    merge_trigger = " ".join(p.split())
    assert "same files for the same purpose AND landing one deliverable between them" in merge_trigger
    assert "GOAL 2 WINS OVER GOAL 1" in p



@pytest.mark.parametrize("template", ["consolidate.md", "dev_fix.md", "review.md", "final_review.md"])
def test_plan_prompts_route_a_moot_decision_to_the_operator(template):
    """62-1-dev, project-e plan 62-1: consolidation dropped an operator decision.
    dev never removes one; a decision it thinks no longer applies gets a
    `moot:` note, and reviewers leave that call to the operator."""
    text = (
        resources.files("reasona.plan.reference.prompts")
        .joinpath("default-plan", template)
        .read_text(encoding="utf-8")
    )
    assert "moot:" in text


@pytest.mark.parametrize("build", ["review", "final"])
def test_plan_review_prompts_name_the_operators_decided_keys(tmp_path, build):
    """62-1-dev, project-e plan 62-1: the final reviewer saw an operator decision
    as new in the diff, beside an `escalated:` line still reading as
    pending, and asked for it removed. Nothing told it who decided."""
    common = dict(plan_file="/x/plan.md", repo_root="/x", result_path="/x/r.txt", workdir=tmp_path)
    if build == "review":
        named = review_prompt(cycle=0, operator_decided=["citation-scope", "plan34-alert-routes"], **common)
        bare = review_prompt(cycle=0, **common)
    else:
        named = final_review_prompt(pass_number=1, operator_decided=["citation-scope", "plan34-alert-routes"], **common)
        bare = final_review_prompt(pass_number=1, **common)

    assert "`citation-scope`, `plan34-alert-routes`" in named
    assert "escalated:" in named
    assert "plan34-alert-routes" not in bare


@pytest.mark.parametrize("build", ["review", "final"])
def test_plan_review_prompts_block_on_an_edge_either_way(tmp_path, build):
    """A missing real dep breaks the build; an edge that fails the
    depends_on test serializes two PRs for nothing. Both are BLOCKING, so
    neither is left to the reviewer's sense of severity."""
    common = dict(plan_file="/x/plan.md", repo_root="/x", result_path="/x/r.txt", workdir=tmp_path)
    p = review_prompt(cycle=0, **common) if build == "review" else final_review_prompt(pass_number=1, **common)
    flat = " ".join(p.split())
    assert "A missing real dep is BLOCKING" in flat
    assert "an edge that fails the PLAN-FORMAT block's depends_on test is BLOCKING too" in flat


@pytest.mark.parametrize("build", ["review", "final"])
def test_plan_review_prompts_judge_every_edge_and_list_the_advisories(tmp_path, build):
    """Edges found a few per cycle cost a dev fix each; one pass over all
    of them, with the format gate's candidates in hand, costs one."""
    common = dict(plan_file="/x/plan.md", repo_root="/x", result_path="/x/r.txt", workdir=tmp_path)
    advisories = ["PR 2 depends_on 1 shares only non-source ['docs/release.md']"]
    if build == "review":
        listed, bare = review_prompt(cycle=0, advisories=advisories, **common), review_prompt(cycle=0, **common)
    else:
        listed = final_review_prompt(pass_number=1, advisories=advisories, **common)
        bare = final_review_prompt(pass_number=1, **common)

    assert "Judge EVERY depends_on edge in this pass" in " ".join(listed.split())
    assert "- PR 2 depends_on 1 shares only non-source ['docs/release.md']" in listed
    assert "shares only" not in bare
