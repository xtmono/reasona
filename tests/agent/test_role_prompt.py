from reasona.agent import role_prompt
from reasona.config_file import IssueLink
from reasona.finding_adapter import Disposition, DispositionBasis, Finding, Severity


def _finding(**overrides):
    base = dict(
        disposition=Disposition.MUST_FIX,
        severity=Severity.CRITICAL,
        path="src/lib.rs",
        line=42,
        symbol="parse_input",
        contract="must reject empty input",
        scenario="calling parse_input('') panics",
        fix="return an Err instead of panicking",
        note=None,
    )
    base.update(overrides)
    return Finding(**base)


# ---- cycle-0 dev prompt ----------------------------------------------------


def test_dev_prompt_carries_worktree_plan_title_and_checklist():
    prompt = role_prompt.dev_task(
        pr_index="3",
        pr_title="native provider conversion",
        plan_file="/repo/docs/plans/07-sample-plan.md",
        plan_path_relative="docs/plans/07-sample-plan.md",
        worktree_path="/repo/.worktrees/pr-3",
        checklist="- [ ] do the thing\n- [ ] do another thing",
    )
    assert "/repo/.worktrees/pr-3" in prompt
    assert "/repo/docs/plans/07-sample-plan.md" in prompt
    assert "docs/plans/07-sample-plan.md" in prompt
    assert "native provider conversion" in prompt
    assert "do the thing" in prompt
    assert "do another thing" in prompt



def test_dev_prompt_never_claims_commit_bodies_are_the_squash_message():
    prompt = role_prompt.dev_task(
        pr_index="1", pr_title="t", plan_file="p", plan_path_relative="p",
        worktree_path="/w", checklist="- [ ] x",
    )
    assert "commit bodies ARE the squash message" not in prompt
    assert "are the squash message" not in prompt.lower()


def test_dev_prompt_ci_command_is_filled_from_config():
    prompt = role_prompt.dev_task(
        pr_index="1", pr_title="t", plan_file="p", plan_path_relative="p",
        worktree_path="/w", checklist="- [ ] x", ci_command="cargo check --workspace",
    )
    assert "cargo check --workspace" in prompt


def test_dev_prompt_unconfigured_ci_never_leaks_the_word_none():
    prompt = role_prompt.dev_task(
        pr_index="1", pr_title="t", plan_file="p", plan_path_relative="p",
        worktree_path="/w", checklist="- [ ] x", ci_command=None,
    )
    assert "None" not in prompt
    assert "[CI gate]:" in prompt


def test_dev_prompt_addendum_appends_when_given_and_is_absent_otherwise():
    without = role_prompt.dev_task(
        pr_index="1", pr_title="t", plan_file="p", plan_path_relative="p",
        worktree_path="/w", checklist="- [ ] x",
    )
    with_addendum = role_prompt.dev_task(
        pr_index="1", pr_title="t", plan_file="p", plan_path_relative="p",
        worktree_path="/w", checklist="- [ ] x", addendum="Profile note: use tabs.",
    )
    assert "Profile note: use tabs." not in without
    assert "Profile note: use tabs." in with_addendum
    assert with_addendum.startswith(without[:50])


# ---- fix-cycle prompt --------------------------------------------------------


def test_fix_prompt_carries_contract_scenario_and_fix_verbatim():
    findings = [_finding(contract="C1: verbatim text", scenario="S1: verbatim", fix="F1: verbatim")]
    prompt = role_prompt.fix_task(pr_title="t", findings=findings)
    assert "C1: verbatim text" in prompt
    assert "S1: verbatim" in prompt
    assert "F1: verbatim" in prompt



def test_fix_prompt_with_no_findings_builds_no_stray_bullet():
    prompt = role_prompt.fix_task(pr_title="t", findings=[])
    assert "- [" not in prompt


def test_fix_prompt_ci_command_is_filled_from_config():
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], ci_command="make ci",
    )
    assert "make ci" in prompt


def test_fix_prompt_demands_every_finding_be_addressed_or_accounted_for():
    # The incident this closes (docs/plans/01-4-review-ship-hardening.md
    # PR 2): given a HIGH plus two MEDIUM findings in one cycle, dev fixed
    # only the HIGH and never mentioned the other two -- for two
    # consecutive cycles, one of them already escalated. Nothing in this
    # loop parses a RESULT block, so the only lever against silent partial
    # work is the assignment itself demanding an explicit account.
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding(), _finding()])
    assert "ALL" in prompt
    assert "fixed:" in prompt and "not fixed:" in prompt


def test_fix_prompt_tells_dev_widening_files_is_a_sanctioned_scope_remedy():
    """project-d plan 01, PR 7 (2026-09-22): dev declined a genuinely
    in-scope finding because widening this unit's own `files:` reads to
    dev as editing a frozen plan document, when reasona already tracks
    that live and non-blocking (`plan_contract.py`'s `unit-files` tier is
    REPORTED, never BLOCKING). The only instruction dev's fix prompt gave
    it was to decline anything out of declared scope -- nothing told it
    widening was an option at all."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "files:" in prompt
    assert "not an edit to a frozen contract" in prompt


def test_fix_prompt_scopes_the_widening_to_the_files_entry_only():
    """project-d plan 01, PR 8 (2026-09-22): the widening sentence above
    told dev it could add a file to `files:` "as part of the same commit",
    and dev read that as license to also edit the plan unit's own Rollback
    prose in that same commit -- final_audit then reverted BOTH the
    sanctioned manifest line and the prose together, since nothing told it
    to keep them apart. The prompt must say the sanction covers the
    manifest line only."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "not its surrounding prose" in prompt


def test_fix_prompt_with_no_advisory_carries_no_advisory_section():
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "ADVISORY" not in prompt


def test_fix_prompt_folds_advisory_findings_in_as_an_optional_ask():
    advisory = [_finding(
        disposition=Disposition.ADVISORY, severity=Severity.LOW,
        path="src/util.rs", line=88, symbol="parse_ttl",
        contract=None, scenario=None, fix=None, note="boundary handling is missing",
    )]
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()], advisory=advisory)
    assert "ADVISORY" in prompt
    assert "src/util.rs" in prompt
    assert "boundary handling is missing" in prompt
    assert "never a failure" in prompt


def test_fix_prompt_advisory_section_comes_after_the_must_fix_accounting_demand():
    """The accounting demand ("write ONE line per finding ABOVE") must stay
    scoped to the MUST_FIX findings block -- the ADVISORY block has to be
    printed AFTER it, never interleaved, or "above" becomes ambiguous
    about whether it also covers the optional ADVISORY items. The front
    notice may also name ADVISORY (it says the block exists further down),
    so this checks the ADVISORY BLOCK itself, not the word's first mention."""
    advisory = [_finding(disposition=Disposition.ADVISORY, severity=Severity.MEDIUM, note="n")]
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()], advisory=advisory)
    assert prompt.index("per finding above") < prompt.index("reviewers also raised these ADVISORY")


def test_fix_prompt_with_only_advisory_and_no_must_fix_still_renders_it():
    advisory = [_finding(disposition=Disposition.ADVISORY, severity=Severity.LOW, note="n")]
    prompt = role_prompt.fix_task(pr_title="t", findings=[], advisory=advisory)
    assert "ADVISORY" in prompt


def test_fix_prompt_flags_a_severity_mapped_must_fix_with_a_scrutiny_note():
    findings = [_finding(disposition_basis=DispositionBasis.SEVERITY_MAPPED)]
    prompt = role_prompt.fix_task(pr_title="t", findings=findings)
    assert "automated severity scan" in prompt
    assert "not fixed:" in prompt  # already true of the accounting block, kept here as a sanity anchor


def test_fix_prompt_a_judged_finding_carries_no_scrutiny_note():
    findings = [_finding(disposition_basis=DispositionBasis.JUDGED)]
    prompt = role_prompt.fix_task(pr_title="t", findings=findings)
    assert "automated severity scan" not in prompt


def test_fix_prompt_demands_a_fixed_not_fixed_line_per_advisory_item_too():
    """§3.51: ADVISORY items are accounted the same shape as MUST_FIX, so a
    whole block going silently unread is still visible in
    `fix_account.reconcile()`'s own `by_disposition.advisory.unaccounted`."""
    advisory = [_finding(disposition=Disposition.ADVISORY, severity=Severity.LOW, note="n")]
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()], advisory=advisory)
    assert "Write ONE line per ADVISORY item" in prompt
    assert "no reason needed" in prompt


def test_fix_prompt_never_names_the_internal_tool_in_the_scrutiny_note():
    """dev has no other context about this pipeline's internal tool names --
    the note has to be self-contained without leaking `ocr` or any other
    provider name it would have no way to interpret."""
    findings = [_finding(disposition_basis=DispositionBasis.SEVERITY_MAPPED)]
    prompt = role_prompt.fix_task(pr_title="t", findings=findings)
    assert "ocr" not in prompt.lower()


def test_fix_prompt_attaches_the_prior_cycle_note_to_its_own_finding():
    """The three-cycle case: dev re-fixed the same symbol each cycle without
    ever being told the location had been flagged before, or what was
    claimed then."""
    flagged, fresh = _finding(), _finding(path="src/other.rs", symbol="other")
    prior_context = {
        flagged.key(): {
            "location": flagged.location(), "match": "symbol",
            "prior_contracts": ["must not leave a half-finished git operation"],
        },
    }

    prompt = role_prompt.fix_task(
        pr_title="t", findings=[flagged, fresh], prior_context=prior_context,
    )

    assert "must not leave a half-finished git operation" in prompt
    # Attached to the finding it belongs to, not appended to the list: the
    # note sits inside the FIRST finding's `||` block, above the second
    # finding's own bullet, and appears exactly once.
    lines = prompt.splitlines()
    notes = [i for i, ln in enumerate(lines) if ln.startswith("  || [Prior cycle at this location]")]
    fresh_bullet = next(i for i, ln in enumerate(lines) if "src/other.rs" in ln)
    assert len(notes) == 1
    assert notes[0] < fresh_bullet


def test_fix_prompt_sweep_defaults_to_this_pr_s_touched_files():
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "every file this PR has already touched" in prompt
    assert "every file in this repository" not in prompt


def test_fix_prompt_broaden_sweep_widens_to_the_whole_repository():
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()], broaden_sweep=True)
    assert "every file in this repository" in prompt
    assert "every file this PR has already touched" not in prompt


def test_fix_prompt_broaden_sweep_restricts_the_edit_to_the_matching_pattern():
    """A wider search is not a license for a wider edit -- only on the
    broadened cycle does the prompt say so explicitly."""
    narrow = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    wide = role_prompt.fix_task(pr_title="t", findings=[_finding()], broaden_sweep=True)
    assert "stays untouched" not in narrow
    assert "stays untouched" in wide


def test_fix_prompt_asks_for_every_case_a_source_fix_splits():
    """A fix that changes a condition, default, or return contract broke
    the neighbouring case in 12 of 40 late review findings sampled from
    other plans (2026-10-11) -- the prompt asks for each case and caller
    the change touches, with one regression test per case."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "regression test per case" in prompt
    assert "process-global state" in prompt


def test_fix_prompt_skips_the_case_rule_when_only_documents_are_fixed():
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding(path="docs/guide.md")])
    assert "regression test per case" not in prompt


def test_fix_prompt_sweeps_the_repository_by_concept_for_a_document_finding():
    """A stale claim fixed in one document stayed stale in another in 11
    of the same 40 findings; the default touched-files sweep cannot reach
    a document the PR never touched. The edit stays bounded."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding(path="docs/guide.md")])
    assert "by concept" in prompt
    assert "stays untouched" in prompt


def test_fix_prompt_keeps_the_narrow_sweep_for_source_findings():
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "by concept" not in prompt


def test_fix_prompt_with_both_kinds_carries_both_rules():
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding(), _finding(path="docs/guide.md")],
    )
    assert "regression test per case" in prompt
    assert "by concept" in prompt


def test_fix_prompt_carries_no_description_block_without_a_pr_url():
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "gh pr edit" not in prompt
    assert "PR-DESCRIPTION-FIX" not in prompt


def test_fix_prompt_with_a_pr_url_carries_the_current_title_and_body():
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
        pr_issue_num=9, issue_link=IssueLink.CREATE,
    )
    assert "gh pr edit" not in prompt
    assert "PR-DESCRIPTION-FIX" in prompt
    assert "feat: old title" in prompt
    assert "old body text" in prompt
    # The accounting demand still covers a description finding, unchanged.
    assert "fixed: <path>" in prompt
    assert "not fixed: <path> -- <why>" in prompt


def test_fix_prompt_states_what_the_orchestrator_checks_before_writing():
    """The block is validated against this repository's PR-format rules
    BEFORE it reaches the PR, so a prompt that asks only for "a corrected
    title and body" sets dev up to return one that is refused every cycle
    until the escalation budget is gone -- the exact ending the block exists
    to prevent."""
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
        pr_issue_num=9, issue_link=IssueLink.CREATE,
    )
    assert "## Changes" in prompt
    assert "## Why we need this" in prompt
    assert "## Test" in prompt
    assert "## Plan reference" in prompt
    # Named CONCRETELY, not as a placeholder dev has to fill in from
    # whatever the current body happens to show -- see
    # `test_fix_prompt_with_a_pr_url_but_unresolved_issue_num_...` below for
    # the case where no concrete number is available at all.
    assert "Closes #9" in prompt
    assert "does not end in a period" in prompt
    # Described as the conditions themselves; the `P<n>` codes are the
    # validator's own vocabulary and mean nothing to the role reading this.
    assert "P4" not in prompt and "P9" not in prompt


def test_fix_prompt_without_an_issue_asks_for_a_block_that_closes_nothing():
    """`pr.issue` off (the default): there is no issue number to resolve, and
    none is needed -- the block is still asked for, with every condition but
    the closing line."""
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
    )
    assert "=== PR-DESCRIPTION-FIX ===" in prompt
    assert "## Plan reference" in prompt
    assert "Closes" not in prompt
    assert "could not resolve the issue number" not in prompt


def test_fix_prompt_names_the_repository_template_headings_and_language():
    from reasona import pr_template

    template = pr_template.with_reference(pr_template.parse("## Summary\n\n## Risk\n"))
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
        pr_format=pr_template.PrFormat(template, "Korean"),
    )
    assert "in this order: `## Summary`, `## Risk`, `## Plan reference`" in prompt
    assert "written in this language: Korean" in prompt
    assert "## Changes" not in prompt


def test_fix_prompt_without_a_template_names_the_default_headings_in_english():
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
    )
    assert "in this order: `## Changes`, `## Why we need this`, `## Test`, `## Plan reference`" in prompt
    assert "written in this language: en" in prompt


def test_a_description_findings_own_account_line_reconciles():
    """The plan asks for a description finding accounted on its own line to
    leave `fix_account`'s `unaccounted` empty. Its location is not a
    repository path (`PR description`), and an account location carrying
    neither `.` nor `/` is dropped -- so the line the prompt below asks for
    reconciled to nothing until `fix_account` learned to accept a location
    this dispatch itself handed out."""
    from reasona import fix_account

    description = _finding(path="PR", symbol="description", line=None)
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[description], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
        pr_issue_num=9, issue_link=IssueLink.CREATE,
    )
    assert "- [CRITICAL] PR description" in prompt

    accounted = fix_account.summarize("- fixed: PR description\n", [description])
    assert accounted["unaccounted"] == []
    assert accounted["fixed"] == 1

    # And prose that names no dispatched finding is still not an account.
    prose = fix_account.summarize("- fixed: everything looks good\n", [description])
    assert prose["unaccounted"] == [description.key()]
    assert prose["fixed"] == 0


def test_fix_prompt_with_a_pr_url_but_unreadable_meta_tells_dev_not_to_guess():
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9", pr_issue_num=9,
        issue_link=IssueLink.CREATE,
    )
    assert "PR-DESCRIPTION-FIX" in prompt
    assert "could not be read" in prompt
    assert "do not" in prompt.lower() or "rather than guessing" in prompt


def test_fix_prompt_with_a_pr_url_but_unresolved_issue_num_tells_dev_not_to_emit_a_block():
    """`_apply_description_fix()` validates a `Closes #N` line against the
    issue number resolved live from the checked-out branch. A cycle that
    could not resolve one has nothing to check a block against, so asking
    for "the number the body currently carries" would let dev copy a wrong
    or stale number straight into a write this orchestrator can never
    validate -- telling it not to emit a block at all is the honest
    instruction."""
    prompt = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], pr_url="https://gh/pr/9",
        pr_current_title="feat: old title", pr_current_body="old body text",
        issue_link=IssueLink.CREATE,
    )
    # The instruction NAMES the block (to tell dev not to emit one), but the
    # block TEMPLATE itself -- what a cycle with a resolved number prints --
    # is absent.
    assert "=== PR-DESCRIPTION-FIX ===" not in prompt
    assert "Do not end your final message" in prompt
    assert "could not resolve the issue number" in prompt
    # The accounting demand for every OTHER finding must still be intact.
    assert "fixed: <path>" in prompt
    assert "not fixed: <path> -- <why>" in prompt


def test_fix_prompt_never_asserts_the_prior_finding_is_the_same_problem():
    """About half of these matches are a new defect at an already-busy
    location. Asserted as a repeat, the note makes the dev re-fix something
    already correct or wave the current finding through as handled."""
    f = _finding()
    prompt = role_prompt.fix_task(pr_title="t", findings=[f], prior_context={
        f.key(): {"location": f.location(), "match": "symbol", "prior_contracts": ["x"]},
    })
    assert "may or may not be the same problem" in prompt


def test_fix_prompt_marks_a_file_level_match_as_the_weaker_form():
    f = _finding()
    file_level = role_prompt.fix_task(pr_title="t", findings=[f], prior_context={
        f.key(): {"location": f.location(), "match": "file", "prior_contracts": ["x"]},
    })
    symbol_level = role_prompt.fix_task(pr_title="t", findings=[f], prior_context={
        f.key(): {"location": f.location(), "match": "symbol", "prior_contracts": ["x"]},
    })
    assert "weakest form" in file_level
    assert "weakest form" not in symbol_level


def test_fix_prompt_asks_for_a_verdict_on_the_note_only_via_the_accounting_line():
    """The note is a guess this pipeline makes; the accounting line is the
    only record of whether the guess was any good. Without it the change
    cannot be measured at all -- which is the same gap `GateDecision.evidence`
    exists to close one level down."""
    f = _finding()
    with_note = role_prompt.fix_task(pr_title="t", findings=[f], prior_context={
        f.key(): {"location": f.location(), "match": "symbol", "prior_contracts": ["x"]},
    })
    assert "also satisfies prior contract" in with_note
    assert "prior contract unrelated" in with_note
    # Asking for a verdict on a note this prompt never printed reads as a
    # marker the dev failed to find.
    assert "prior contract" not in role_prompt.fix_task(pr_title="t", findings=[f])


def test_fix_prompt_is_unchanged_without_prior_context():
    f = _finding()
    assert role_prompt.fix_task(pr_title="t", findings=[f], prior_context={}) == (
        role_prompt.fix_task(pr_title="t", findings=[f])
    )
    assert "[Prior cycle at this location]" not in role_prompt.fix_task(pr_title="t", findings=[f])


def test_fix_prompt_addendum_appends_when_given():
    without = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    with_addendum = role_prompt.fix_task(
        pr_title="t", findings=[_finding()], addendum="Extra rule.",
    )
    assert "Extra rule." not in without
    assert "Extra rule." in with_addendum


def test_fix_prompt_states_the_account_shape_before_the_findings_too():
    """The format instruction used to sit only after the findings list --
    measured to correlate with dev dropping it on long finding lists
    (target-repo plan 52 PR-9: 6/6 `not fixed:` lines missing
    `-- <why>`). Stating it again up front, before the list, is the fix."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    front_idx = prompt.index("Before you start")
    findings_idx = prompt.index(_finding().path)
    back_idx = prompt.index("Before you finish")
    assert front_idx < findings_idx < back_idx


def test_fix_prompt_front_notice_mentions_advisory_only_when_present():
    without = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    front_without = without[: without.index("Before you finish")]
    assert "ADVISORY" not in front_without

    advisory = [_finding(disposition=Disposition.ADVISORY, severity=Severity.LOW, note="n")]
    with_advisory = role_prompt.fix_task(pr_title="t", findings=[_finding()], advisory=advisory)
    front_with = with_advisory[: with_advisory.index("Before you finish")]
    assert "ADVISORY" in front_with


def test_the_account_is_asked_for_as_a_block_not_a_sentence():
    """Measured cause of a lopsided account: across 31 recorded dispatches
    dev wrote 51 `fixed:` lines and no `not fixed:` line, while the declines
    were plainly there as closing prose sections. The findings above this
    instruction are a rendered block and dev mirrors that shape back; the
    instruction that was a sentence got answered in sentences."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "- fixed: <path>" in prompt.splitlines()
    assert "- not fixed: <path> -- <why>" in prompt.splitlines()


def test_the_account_instruction_names_the_substitution_it_refuses():
    """A closing section about what was left alone is not an account,
    because nothing downstream can read one."""
    prompt = role_prompt.fix_task(pr_title="t", findings=[_finding()])
    assert "prose" in prompt
    assert "closing section" in prompt


def test_the_printed_shapes_parse_as_the_account_they_claim_to_be():
    """The writer/reader mismatch this whole contract kept producing, closed
    on itself: the shapes this prompt prints are read back by the parser
    that consumes them."""
    from reasona import fix_account

    shapes = [
        ln.replace("<path>", "src/lib.rs").replace("<why>", "out of scope")
        for ln in role_prompt.fix_task(pr_title="t", findings=[_finding()]).splitlines()
        if ln.startswith(("- fixed:", "- not fixed:"))
    ]
    parsed = fix_account.parse("\n".join(shapes))

    assert [ln.outcome for ln in parsed.lines] == ["fixed", "not_fixed"]
    assert {ln.location for ln in parsed.lines} == {"src/lib.rs"}
    assert parsed.lines[1].reason == "out of scope"


def test_the_printed_prior_verdict_shapes_parse_as_the_verdicts_they_claim():
    from reasona import fix_account

    f = _finding()
    prompt = role_prompt.fix_task(pr_title="t", findings=[f], prior_context={
        f.key(): {"location": f.location(), "match": "symbol", "prior_contracts": ["x"]},
    })
    shapes = [
        ln.replace("<path>", "src/lib.rs")
        for ln in prompt.splitlines()
        if ln.startswith("- fixed: <path> -- ")
    ]
    parsed = fix_account.parse("\n".join(shapes))

    assert [ln.prior_verdict for ln in parsed.lines] == ["related", "unrelated"]


def test_dev_prompt_carries_the_shared_sections_after_the_items():
    shared = {"docs-move": "## Doc move rules [shared: docs-move]\n\nLeave an index at the old path."}
    common = dict(
        pr_index="3", pr_title="t", plan_file="/p.md", plan_path_relative="p.md",
        worktree_path="/w", checklist="- [ ] move the doc",
    )

    prompt = role_prompt.dev_task(**common, shared=shared)

    assert prompt.index("move the doc") < prompt.index("Leave an index at the old path.")
    assert "Shared plan sections" in prompt
    assert "Shared plan sections" not in role_prompt.dev_task(**common)
