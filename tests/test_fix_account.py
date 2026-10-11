import pytest

from reasona import fix_account
from reasona.finding_adapter import Disposition, Finding, Severity


def _finding(path="src/a.rs", contract="c") -> Finding:
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path=path, line=10,
        symbol="foo", contract=contract, scenario="s", fix="f",
    )


def _advisory(path="src/b.rs", note="n") -> Finding:
    return Finding(
        disposition=Disposition.ADVISORY, severity=Severity.LOW, path=path, line=20,
        symbol="bar", note=note,
    )


def test_parses_both_outcomes_and_keeps_the_stated_reason():
    text = (
        "Done. Here is the account:\n"
        "fixed: src/a.rs:10\n"
        "not fixed: src/b.rs:4 -- out of this unit's declared scope\n"
    )
    a, b = fix_account.parse(text).lines
    assert (a.outcome, a.location, a.reason) == ("fixed", "src/a.rs:10", None)
    assert b.outcome == "not_fixed"
    assert b.reason == "out of this unit's declared scope"


def test_tolerates_the_bullet_and_bold_a_model_reaches_for_unprompted():
    text = "- **fixed:** src/a.rs\n*   not fixed: src/b.rs -- why\n"
    assert [ln.outcome for ln in fix_account.parse(text).lines] == ["fixed", "not_fixed"]


def test_a_reason_never_lands_in_the_location():
    """Asked for `--` inside a prose sentence, a model frequently types an em
    dash instead. Splitting on only the ASCII form puts the whole reason
    into the location and the line matches no finding at all."""
    line = fix_account.parse("not fixed: src/a.rs — a real design conflict\n").lines[0]
    assert line.location == "src/a.rs"
    assert line.reason == "a real design conflict"


def test_carries_the_prior_contract_verdict_when_the_line_states_one():
    text = (
        "fixed: src/a.rs -- also satisfies prior contract\n"
        "fixed: src/b.rs -- prior contract unrelated\n"
        "fixed: src/c.rs\n"
    )
    assert [ln.prior_verdict for ln in fix_account.parse(text).lines] == ["related", "unrelated", None]


def test_output_with_no_account_lines_parses_empty_rather_than_failing():
    """A model that ignored the instruction is a measurement, not an error --
    and `reconcile()` is what reports it as fully unaccounted."""
    assert fix_account.parse("I fixed everything. Trust me.\n").lines == []


def test_reconcile_names_a_finding_the_account_never_mentions():
    """The silent omission `fix_task()`'s wording was written against, now
    identifiable by the same key every other cycles.jsonl row joins on."""
    dropped = _finding(path="src/b.rs")
    out = fix_account.reconcile(
        fix_account.parse("fixed: src/a.rs\n"), [_finding(), dropped],
    )
    assert out["unaccounted"] == [dropped.key()]


def test_reconcile_matches_on_path_not_the_line_number_dev_wrote_back():
    """The line number dev reports is the one AFTER its own edit, which the
    fix itself usually moved -- the same reason `Finding.key()` drops it."""
    out = fix_account.reconcile(fix_account.parse("fixed: src/a.rs:97\n"), [_finding()])
    assert out["unaccounted"] == []


def test_reconcile_counts_the_rejection_rate_and_its_stated_reasons():
    """The number the whole review-rejection investigation started from, and
    that no log could report before."""
    text = (
        "fixed: src/a.rs\n"
        "not fixed: src/b.rs -- proposing a deprecated shim violates AGENTS.md\n"
        "not fixed: src/c.rs -- already satisfied at src/c.rs:12\n"
    )
    out = fix_account.summarize(text, [_finding(), _finding(path="src/b.rs")])
    assert (out["fixed"], out["not_fixed"]) == (1, 2)
    assert "deprecated shim" in out["not_fixed_reasons"][0]


def test_reconcile_counts_the_prior_note_verdicts():
    """Whether 3.42's prior-cycle notes are any good is answerable only from
    these two counts."""
    text = (
        "fixed: src/a.rs -- also satisfies prior contract\n"
        "fixed: src/b.rs -- prior contract unrelated\n"
    )
    out = fix_account.summarize(text, [_finding()])
    assert (out["prior_related"], out["prior_unrelated"]) == (1, 1)


def test_a_not_fixed_line_with_no_reason_is_counted_not_raised():
    """A formatting miss on a report ABOUT a fix, never a reason to re-run
    the fix itself."""
    out = fix_account.summarize("not fixed: src/a.rs\n", [_finding()])
    assert out["not_fixed"] == 1
    assert out["reason_missing"] == 1
    assert out["not_fixed_reasons"] == []


def test_an_account_for_a_path_no_finding_names_is_reported_separately():
    """The mirror of `unaccounted`, and the one failure a report of one's own
    work can have that counting the reported items cannot see: dev claiming
    work on something nothing asked for. A sibling edit lands here too, so
    the paths are recorded rather than a count -- the two are told apart
    only by looking."""
    text = "fixed: src/a.rs\nfixed: src/sibling.rs -- swept the same pattern\n"
    out = fix_account.summarize(text, [_finding(path="src/a.rs")])
    assert out["extra_paths"] == ["src/sibling.rs"]
    assert out["unaccounted"] == []


def test_no_extra_paths_when_every_line_names_a_dispatched_finding():
    out = fix_account.summarize("fixed: src/a.rs:10\n", [_finding(path="src/a.rs")])
    assert out["extra_paths"] == []


_SUMMARY_BLOCK = (
    "Committed c6779ab.\n"
    "\n"
    "RESULT: PASS\n"
    "FIXED: 1\n"
    "NOT_FIXED: 0\n"
)

_SUMMARY_BLOCK_BULLETED = (
    "RESULT:\n"
    "- status: PASS\n"
    "- fixed: 1/1\n"
    "- not_fixed: 0/1\n"
)


def test_a_summary_blocks_counts_are_never_read_as_account_lines():
    """Both shapes came out of this repo's own dev dispatches, and no prompt
    here asks for either. Read as accounting they corrupt the measurement
    in both directions at once: the `fixed` count inflates the numerator
    while the `not_fixed` count -- underscored, so the old keyword pattern
    missed it -- disappeared, together reporting a 0% rejection rate."""
    for block in (_SUMMARY_BLOCK, _SUMMARY_BLOCK_BULLETED):
        parsed = fix_account.parse(block)
        assert parsed.lines == []
        assert parsed.counters == 2


def test_the_underscored_negative_keyword_is_recognized():
    """The separator between the two words is the model's choice, not the
    contract's. Requiring a space made the negative half of a summary block
    invisible while its positive half still matched -- the asymmetry that
    turned an inflated count into a silent zero."""
    parsed = fix_account.parse("not_fixed: src/a.rs -- out of scope\n")
    assert [ln.outcome for ln in parsed.lines] == ["not_fixed"]
    assert fix_account.parse("NOT-FIXED: src/b.rs -- why\n").lines[0].outcome == "not_fixed"


def test_a_summarized_dispatch_is_distinguishable_from_a_silent_one():
    """`unaccounted` alone cannot tell the two apart, and only one of them
    is a formatting habit a sharper instruction can move."""
    summarized = fix_account.summarize(_SUMMARY_BLOCK, [_finding()])
    silent = fix_account.summarize("I fixed everything.\n", [_finding()])

    assert summarized["unaccounted"] == silent["unaccounted"]  # same on this axis
    assert (summarized["counters"], silent["counters"]) == (2, 0)


def test_a_real_account_line_survives_alongside_a_summary_block():
    text = "fixed: src/a.rs:10\n" + _SUMMARY_BLOCK
    out = fix_account.summarize(text, [_finding()])
    assert (out["fixed"], out["counters"], out["unaccounted"]) == (1, 2, [])


def test_one_line_accounting_for_several_files_names_all_of_them():
    """`target-dev-plugins` measured 19 such lines in its own log. Matching on
    the first path alone reports every other file on the line as a finding
    dev never mentioned."""
    a, b = _finding(path="crates/audit/envelope.rs"), _finding(path="services/engine/inspect.rs")
    out = fix_account.summarize(
        "- fixed: crates/audit/envelope.rs, services/engine/inspect.rs:94 -- unit tests added\n",
        [a, b],
    )
    assert out["unaccounted"] == []
    assert out["extra_paths"] == []


def test_the_same_file_twice_shorthand_resolves_to_the_one_file_it_means():
    """`a.rs / :524` is one file and a second location in it. Splitting on
    `/` would invent a file named `:524`; the bare-line fragment is not
    path-shaped, so it drops and the leading path stands."""
    line = fix_account.parse(
        "not fixed: `services/engine/metrics.rs:24` / `:933` -- alias violates the rule\n"
    ).lines[0]
    assert line.paths == ["services/engine/metrics.rs"]


def test_a_slash_inside_a_path_is_never_a_separator():
    line = fix_account.parse("fixed: reasona/agent/role_prompt.py:12\n").lines[0]
    assert line.paths == ["reasona/agent/role_prompt.py"]


def test_a_keyword_over_prose_is_not_an_account_line():
    """The failure opposite to the summary counters, and one this parser
    had: a value that is not path-shaped is a sentence about the work, and
    counted as an account it inflates the numerator the same way."""
    for prose in ("fixed: everything looks good", "not fixed: none remaining",
                  "fixed: all findings resolved"):
        assert fix_account.parse(prose + "\n").lines == []


def test_a_bullet_character_no_log_has_shown_yet_is_still_accepted():
    """`•` appears in neither project's logs. Accepted on `target-dev-plugins`'
    request and on the principle that put this project's bold marker into
    that project's reader at zero occurrences there: a reader tuned to the
    shapes its own corpus happens to contain is tuned to an accident."""
    parsed = fix_account.parse("• fixed: src/a.rs\n• not fixed: src/b.rs -- out of scope\n")
    assert [ln.outcome for ln in parsed.lines] == ["fixed", "not_fixed"]


def test_the_row_names_which_findings_its_rate_is_over():
    """Two `rejection_rate` values built the same way from different
    populations are not comparable, and nothing in either row said so.
    `fix_task()` dispatches MUST_FIX only; `target-dev-plugins` asks its dev to
    account for advisory items too."""
    assert fix_account.summarize("fixed: src/a.rs\n", [_finding()])["population"] == "must_fix"


# --- §3.51: ADVISORY accounted, no reason required ------------------------

def test_population_is_mixed_once_any_advisory_finding_is_passed():
    acct = fix_account.summarize("fixed: src/a.rs\n", [_finding()], advisory=[_advisory()])
    assert acct["population"] == "mixed"


def test_advisory_not_fixed_needs_no_reason_to_avoid_reason_missing():
    """The negotiated §3.51 shape: ADVISORY's `not fixed:` is never held to
    the `-- <why>` demand MUST_FIX's is -- an unexplained decline here is
    not a formatting miss, it is exactly what "closing none of them is
    never a failure" already promised."""
    text = "fixed: src/a.rs\nnot fixed: src/b.rs\n"
    acct = fix_account.summarize(text, [_finding()], advisory=[_advisory()])
    assert acct["reason_missing"] == 0  # top-level stays MUST_FIX-scoped, and MUST_FIX was fixed
    assert acct["by_disposition"]["advisory"]["not_fixed"] == 1
    assert "reason_missing" not in acct["by_disposition"]["advisory"]


def test_must_fix_not_fixed_without_reason_still_counts_as_reason_missing():
    text = "not fixed: src/a.rs\nnot fixed: src/b.rs\n"
    acct = fix_account.summarize(text, [_finding()], advisory=[_advisory()])
    assert acct["reason_missing"] == 1
    assert acct["by_disposition"]["must_fix"]["reason_missing"] == 1


def test_by_disposition_buckets_are_separate_populations():
    text = "fixed: src/a.rs\nfixed: src/b.rs\n"
    acct = fix_account.summarize(text, [_finding()], advisory=[_advisory()])
    assert acct["by_disposition"]["must_fix"] == {"fixed": 1, "not_fixed": 0, "unaccounted": [], "reason_missing": 0}
    assert acct["by_disposition"]["advisory"] == {"fixed": 1, "not_fixed": 0, "unaccounted": []}


def test_an_unmentioned_advisory_item_shows_up_in_its_own_bucket_unaccounted():
    acct = fix_account.summarize("fixed: src/a.rs\n", [_finding()], advisory=[_advisory()])
    assert acct["by_disposition"]["advisory"]["unaccounted"] == [_advisory().key()]


def test_omitting_advisory_entirely_keeps_the_pre_351_shape():
    """No caller needs to change -- `advisory=None` (the default) reproduces
    byte-identical output to before §3.51, `population` included."""
    acct = fix_account.summarize("fixed: src/a.rs\n", [_finding()])
    assert acct["population"] == "must_fix"
    assert acct["by_disposition"]["advisory"] == {"fixed": 0, "not_fixed": 0, "unaccounted": []}


# --- a shared path resolves to MUST_FIX, never both -----------------------

def test_a_path_shared_by_must_fix_and_advisory_counts_only_in_must_fix():
    """One line at a shared path goes to one bucket, never both: splitting
    it would let an ADVISORY item's "fixed" claim also credit a MUST_FIX
    finding at the same path. With no heading, the first line at the path
    is the MUST_FIX account, the order `fix_task()` asks for."""
    same_path = "src/shared.rs"
    mf = _finding(path=same_path)
    adv = _advisory(path=same_path)
    acct = fix_account.summarize(f"fixed: {same_path}\n", [mf], advisory=[adv])
    assert acct["by_disposition"]["must_fix"]["fixed"] == 1
    assert acct["by_disposition"]["advisory"]["fixed"] == 0
    # The MUST_FIX finding is accounted for; the ADVISORY one at the same
    # path is NOT -- the line was given wholly to must_fix, not split.
    assert acct["by_disposition"]["advisory"]["unaccounted"] == [adv.key()]


def _pr_meta(symbol, disposition):
    return Finding(
        disposition=disposition, severity=Severity.LOW, path="PR", line=None, symbol=symbol,
        contract="c", scenario="s", fix="f",
    )


def test_a_shared_path_splits_by_the_prompts_order_without_headings():
    """project-d pr-22 final c1: `PR title` (MUST_FIX) and `PR body`
    (ADVISORY) both cut to path `PR`, so dev's reason-less ADVISORY line
    was counted a MUST_FIX `reason_missing` and the ADVISORY item left
    unaccounted. The prompt asks for the MUST_FIX account first."""
    text = (
        "- fixed: crates/project-d/tests/boundary.rs\n"
        "- fixed: PR title\n\n"
        "- not fixed: PR body\n"
    )
    mf = [_finding(path="crates/project-d/tests/boundary.rs"), _pr_meta("title", Disposition.MUST_FIX)]
    adv = [_pr_meta("body", Disposition.ADVISORY)]

    acct = fix_account.summarize(text, mf, advisory=adv)

    assert acct["by_disposition"]["must_fix"] == {"fixed": 2, "not_fixed": 0, "unaccounted": [], "reason_missing": 0}
    assert acct["by_disposition"]["advisory"] == {"fixed": 0, "not_fixed": 1, "unaccounted": []}


def test_a_shared_path_follows_dev_s_own_section_headings():
    """project-d pr-6 bugbot c1: one file carried a MUST_FIX and many
    ADVISORY items; dev split its account under `## MUST_FIX` and
    `## ADVISORY`, and every reason-less ADVISORY line was counted a
    MUST_FIX `reason_missing`."""
    path = "crates/project-d/src/labels/frn_kr.rs"
    text = (
        "## MUST_FIX\n\n"
        f"- fixed: {path}\n\n"
        "## ADVISORY\n\n"
        f"- fixed: {path}\n"
        f"- not fixed: {path}\n"
        f"- not fixed: {path}\n"
    )
    adv = [_advisory(path=path, note=f"n{i}") for i in range(3)]

    acct = fix_account.summarize(text, [_finding(path=path)], advisory=adv)

    assert acct["by_disposition"]["must_fix"]["fixed"] == 1
    assert acct["by_disposition"]["must_fix"]["reason_missing"] == 0
    assert acct["by_disposition"]["advisory"]["not_fixed"] == 2


@pytest.mark.parametrize("must_fix,advisory", [
    ("**MUST_FIX:**", "**ADVISORY:**"),
    ("__MUST_FIX__", "__ADVISORY:__"),
])
def test_an_emphasized_heading_splits_the_account(must_fix, advisory):
    """The reviewer's finding parser and this account parser read one
    heading grammar: a heading that splits a reviewer's findings splits
    dev's account the same way."""
    path = "src/shared.rs"
    text = f"{must_fix}\n\n{advisory}\n- not fixed: {path}\n"
    mf = _finding(path=path)

    acct = fix_account.summarize(text, [mf], advisory=[_advisory(path=path)])

    assert acct["by_disposition"]["must_fix"]["unaccounted"] == [mf.key()]
    assert acct["by_disposition"]["advisory"]["not_fixed"] == 1


def test_an_advisory_section_never_accounts_for_a_must_fix_at_the_same_path():
    path = "src/shared.rs"
    text = f"MUST_FIX:\n\nADVISORY:\n- not fixed: {path}\n"
    mf = _finding(path=path)

    acct = fix_account.summarize(text, [mf], advisory=[_advisory(path=path)])

    assert acct["by_disposition"]["must_fix"]["unaccounted"] == [mf.key()]


def test_an_advisory_decline_never_settles_a_must_fix_at_the_same_path(tmp_path):
    """The gate-side reader: an ADVISORY `not fixed: X -- why` made an
    unaccounted MUST_FIX at X read as declined."""
    path = "src/shared.rs"
    out = tmp_path / "out.txt"
    out.write_text(f"## ADVISORY\n- not fixed: {path} -- style only\n")
    mf = _finding(path=path)

    account = fix_account.account_lines(out, [mf], [_advisory(path=path)])

    assert account == []
    assert not fix_account.all_settled([mf], account)


def test_a_must_fix_decline_still_reaches_the_gate_beside_advisory_lines(tmp_path):
    path = "src/shared.rs"
    out = tmp_path / "out.txt"
    out.write_text(f"- not fixed: {path} -- out of scope\n- not fixed: {path}\n")
    mf = _finding(path=path)

    account = fix_account.account_lines(out, [mf], [_advisory(path=path)])

    assert [ln.reason for ln in account] == ["out of scope"]
    assert fix_account.all_declined([mf], account)


def test_a_line_naming_neither_populations_bucket_is_unclassified():
    acct = fix_account.summarize(
        "fixed: src/a.rs\nfixed: src/sibling_edit.rs\n", [_finding()], advisory=[_advisory()],
    )
    assert acct["by_disposition"]["unclassified"] == {"fixed": 1, "not_fixed": 0}
    assert acct["extra_paths"] == ["src/sibling_edit.rs"]  # the same set, as path names


def test_unclassified_bucket_is_all_zero_when_nothing_is_unclassified():
    acct = fix_account.summarize("fixed: src/a.rs\n", [_finding()])
    assert acct["by_disposition"]["unclassified"] == {"fixed": 0, "not_fixed": 0}


# --- a finding whose location is not a repository path ------------------------
#
# The fix loop dispatches findings about the PR's own title and body
# (`role_prompt.fix_task()`'s `PR-DESCRIPTION-FIX` block). Their location
# carries neither `.` nor `/`, so the line the prompt asks dev for was
# dropped by the path-shape test above and the finding stayed
# `unaccounted` for good -- the pipeline's own silent-omission signal,
# raised against a dev that did exactly what it was told.


def _description_finding(contract="the summary cites a section that does not exist") -> Finding:
    """A description finding the way `finding_adapter` parses one: `- [HIGH]
    PR description` leaves `path` `PR` and `symbol` `description`, and the
    prompt renders the pair back as `PR description`."""
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path="PR", line=None,
        symbol="description", contract=contract, scenario="s", fix="f",
    )


def test_a_dispatched_non_file_location_is_accounted_for():
    described = _description_finding()
    acct = fix_account.summarize("- fixed: PR description\n", [described])
    assert acct["unaccounted"] == []
    assert acct["fixed"] == 1
    assert acct["extra_paths"] == []


def test_a_non_file_location_is_matched_on_its_first_token():
    """`PR description` cuts to `PR`, which is the `path` the dispatch
    handed out; the symbol plays no part, exactly as it does not for a file
    path. Stated as a test so an edit that widens the match knows what it
    is widening."""
    parsed = fix_account.parse("- fixed: PR description\n", {"PR"})
    assert parsed.lines[0].paths == ["PR"]
    assert parsed.lines[0].location == "PR description"


def test_prose_is_still_not_an_account_when_a_non_file_finding_was_dispatched():
    """The allowance is exactly the dispatched set, never the absence of a
    path shape: with a non-file finding in play, a sentence about the work
    still names no finding and is still dropped."""
    described = _description_finding()
    for prose in ("fixed: everything looks good", "not fixed: none remaining"):
        acct = fix_account.summarize(prose + "\n", [described])
        assert acct["fixed"] == 0 and acct["not_fixed"] == 0
        assert acct["unaccounted"] == [described.key()]


def test_a_non_file_location_no_finding_dispatched_is_still_dropped():
    """Without the finding, the same line is prose again -- the set is what
    admits it, not the spelling."""
    assert fix_account.parse("- fixed: PR description\n").lines == []
    acct = fix_account.summarize("- fixed: PR description\n", [_finding()])
    assert acct["fixed"] == 0
    assert acct["unaccounted"] == [_finding().key()]


def test_a_declined_description_finding_carries_its_reason():
    """The `not fixed:` half of the same shape: a description finding dev
    declines is accounted for with its reason, not silently absent."""
    described = _description_finding()
    acct = fix_account.summarize(
        "- not fixed: PR description -- the PR-DESCRIPTION-FIX block was refused\n", [described],
    )
    assert acct["unaccounted"] == []
    assert acct["not_fixed"] == 1
    assert acct["not_fixed_reasons"] == ["the PR-DESCRIPTION-FIX block was refused"]
    assert acct["reason_missing"] == 0


# --- a PR-metadata finding filed under the PR's own URL ------------------------
#
# `final_phase._pr_meta_fix_authorized()` also accepts a finding filed
# under the PR's own URL rather than the literal `PR` marker. Rendered
# back it reads `<url> description`, and cutting at the first `:` before
# checking `dispatched` lands on the URL's own scheme colon (`https`) --
# a fragment naming no dispatched finding, dropped like any other prose.

_PR_URL = "https://github.com/xtmono/reasona/pull/41"


def _url_description_finding() -> Finding:
    """The URL-filed sibling of `_description_finding()`: `path` is this
    PR's own URL, not the literal `PR` marker."""
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path=_PR_URL, line=None,
        symbol="description", contract="the summary cites a section that does not exist",
        scenario="s", fix="f",
    )


def test_a_url_filed_description_finding_is_accounted_for():
    described = _url_description_finding()
    acct = fix_account.summarize(f"- fixed: {_PR_URL} description\n", [described])
    assert acct["unaccounted"] == []
    assert acct["fixed"] == 1
    assert acct["extra_paths"] == []


def test_a_url_filed_location_is_matched_on_the_dispatched_url_not_its_scheme_colon():
    """Without matching the dispatched URL as a prefix first, this cuts at
    the URL's own `:` in `https:` and lands on `https` -- pathless and not
    in `dispatched`, so it drops out and the finding stays unaccounted."""
    parsed = fix_account.parse(f"- fixed: {_PR_URL} description\n", {_PR_URL})
    assert parsed.lines[0].paths == [_PR_URL]
    assert parsed.lines[0].location == f"{_PR_URL} description"


def test_a_url_location_no_matching_finding_dispatched_is_still_dropped():
    """The allowance is exactly the dispatched URL, never any URL-shaped
    fragment: without a finding dispatched under `_PR_URL`, the line is
    prose again and drops out, same as a bare `PR description` would
    without `{"PR"}` in `dispatched`."""
    assert fix_account.parse(f"- fixed: {_PR_URL} description\n").lines == []
    acct = fix_account.summarize(f"- fixed: {_PR_URL} description\n", [_finding()])
    assert acct["fixed"] == 0
    assert acct["unaccounted"] == [_finding().key()]


def test_a_declined_url_filed_description_finding_carries_its_reason():
    described = _url_description_finding()
    acct = fix_account.summarize(
        f"- not fixed: {_PR_URL} description -- the PR-DESCRIPTION-FIX block was refused\n",
        [described],
    )
    assert acct["unaccounted"] == []
    assert acct["not_fixed"] == 1
    assert acct["not_fixed_reasons"] == ["the PR-DESCRIPTION-FIX block was refused"]
    assert acct["reason_missing"] == 0


def _line(outcome, location, paths, reason=None):
    return fix_account.AccountLine(outcome=outcome, location=location, paths=paths, reason=reason)


def test_declined_finding_is_true_for_a_reasoned_decline_and_no_fixed_line():
    f = _finding()
    account = [_line("not_fixed", "src/a.rs:10", ["src/a.rs"], "out of scope")]
    assert fix_account.declined_finding(f, [f], account) is True


def test_declined_finding_is_false_when_a_fixed_line_also_names_it():
    f = _finding()
    account = [
        _line("not_fixed", "src/a.rs:10", ["src/a.rs"], "out of scope"),
        _line("fixed", "src/a.rs:10", ["src/a.rs"]),
    ]
    assert fix_account.declined_finding(f, [f], account) is False


def test_declined_finding_is_false_for_a_reasonless_decline():
    f = _finding()
    account = [_line("not_fixed", "src/a.rs:10", ["src/a.rs"])]
    assert fix_account.declined_finding(f, [f], account) is False


def test_settled_finding_is_true_for_a_fixed_claim_with_no_reason():
    """project-d plan 01 PR 7 shape: dev marks the blocking finding
    `fixed: ... -- already satisfies prior contract` rather than declining
    it -- broader than `declined_finding()`, which reads this as
    unaccounted."""
    f = _finding()
    account = [_line("fixed", "src/a.rs:10", ["src/a.rs"], "already satisfies prior contract")]
    assert fix_account.declined_finding(f, [f], account) is False
    assert fix_account.settled_finding(f, [f], account) is True


def test_settled_finding_is_true_for_a_reasoned_decline_too():
    f = _finding()
    account = [_line("not_fixed", "src/a.rs:10", ["src/a.rs"], "out of scope")]
    assert fix_account.settled_finding(f, [f], account) is True


def test_settled_finding_is_false_when_unaccounted():
    f = _finding()
    assert fix_account.settled_finding(f, [f], []) is False


def test_settled_finding_is_false_for_a_reasonless_decline():
    """A bare `not fixed: <path>` with no reason settles nothing -- same
    bar `declined_finding()` already holds MUST_FIX to."""
    f = _finding()
    account = [_line("not_fixed", "src/a.rs:10", ["src/a.rs"])]
    assert fix_account.settled_finding(f, [f], account) is False


def test_all_declined_requires_every_finding_reasoned_and_declined():
    a, b = _finding("src/a.rs"), _finding("src/b.rs")
    account = [
        _line("not_fixed", "src/a.rs:10", ["src/a.rs"], "r1"),
        _line("not_fixed", "src/b.rs:10", ["src/b.rs"], "r2"),
    ]
    assert fix_account.all_declined([a, b], account) is True


def test_all_declined_is_false_when_one_finding_was_claimed_fixed():
    a, b = _finding("src/a.rs"), _finding("src/b.rs")
    account = [
        _line("fixed", "src/a.rs:10", ["src/a.rs"], "already satisfies prior contract"),
        _line("not_fixed", "src/b.rs:10", ["src/b.rs"], "r2"),
    ]
    assert fix_account.all_declined([a, b], account) is False


def test_all_settled_is_true_with_a_mix_of_fixed_and_declined():
    a, b = _finding("src/a.rs"), _finding("src/b.rs")
    account = [
        _line("fixed", "src/a.rs:10", ["src/a.rs"], "already satisfies prior contract"),
        _line("not_fixed", "src/b.rs:10", ["src/b.rs"], "r2"),
    ]
    assert fix_account.all_settled([a, b], account) is True


def test_all_settled_is_false_when_one_finding_is_unaccounted():
    a, b = _finding("src/a.rs"), _finding("src/b.rs")
    account = [_line("fixed", "src/a.rs:10", ["src/a.rs"])]
    assert fix_account.all_settled([a, b], account) is False


def test_all_settled_is_false_on_an_empty_must_fix_list():
    assert fix_account.all_settled([], []) is False
