from reasona import fix_account
from reasona.finding_adapter import Disposition, Finding, Severity


def _finding(path="src/a.rs", contract="c") -> Finding:
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path=path, line=10,
        symbol="foo", contract=contract, scenario="s", fix="f",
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
