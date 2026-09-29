from reasona import cycles_log, cycles_query
from reasona.finding_adapter import Disposition, Finding, ReviewResult, RoleStatus, Severity
from reasona.model_config import ResolvedModel


def _f(path, symbol, contract):
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path=path,
        line=1, symbol=symbol, contract=contract, scenario="s", fix="x",
    )


def _log(workdir, unit, role, *findings, stage="review", cycle=1):
    cycles_log.record_dispatch(
        workdir=workdir, stage_name=unit, stage=stage, cycle=cycle,
        role=role, model=ResolvedModel("r", "m", "a", "high", "flag"),
        result=ReviewResult(role_status=RoleStatus.COMPLETE, findings=list(findings)),
    )


def test_empty_log_renders_without_crashing(tmp_path):
    assert "no records yet" in cycles_query.render(tmp_path)


def test_unique_findings_are_credited_to_the_only_role_that_found_them(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log(tmp_path, "pr-1", "bugbot", _f("b.rs", "y", "c2"), stage="scan")

    by_role = {a.role: a for a in cycles_query.attribution(tmp_path)}
    assert by_role["reviewer"].unique == 1
    assert by_role["bugbot"].unique == 1
    assert by_role["reviewer"].duplicate == 0


def test_a_finding_two_roles_report_counts_as_duplicate_for_both(tmp_path):
    shared = _f("a.rs", "x", "same contract")
    _log(tmp_path, "pr-1", "reviewer", shared)
    _log(tmp_path, "pr-1", "bugbot", _f("a.rs", "x", "same contract"), stage="scan")

    by_role = {a.role: a for a in cycles_query.attribution(tmp_path)}
    assert by_role["reviewer"].duplicate == 1
    assert by_role["bugbot"].duplicate == 1
    assert by_role["reviewer"].unique == 0
    assert by_role["bugbot"].unique == 0
    # first-catch goes to whoever was dispatched first
    assert by_role["reviewer"].first_catch == 1
    assert by_role["bugbot"].first_catch == 0


def test_a_role_with_only_duplicates_is_the_drop_candidate(tmp_path):
    """The table has to support this conclusion directly, without
    interpretation -- that is its whole purpose."""
    for i in range(3):
        f = _f(f"f{i}.rs", "x", f"c{i}")
        _log(tmp_path, f"pr-{i}", "reviewer", f)
        _log(tmp_path, f"pr-{i}", "compliance", _f(f"f{i}.rs", "x", f"c{i}"), stage="scan")
    _log(tmp_path, "pr-9", "bugbot", _f("z.rs", "z", "only bugbot"), stage="scan")

    by_role = {a.role: a for a in cycles_query.attribution(tmp_path)}
    assert by_role["compliance"].unique == 0 and by_role["compliance"].duplicate == 3
    assert by_role["bugbot"].unique == 1


def test_budget_reports_cycles_used_and_terminal_reason(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"), cycle=1)
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"), cycle=2)
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"), cycle=3)
    cycles_log.record_decision(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=3,
        action="fail", reason="not converging",
    )
    cycles_log.record_decision(
        workdir=tmp_path, stage_name="pr-1", stage="review", cycle=2,
        action="spawn_fix_escalated", reason="recurring", escalated_model="opus",
    )

    b = cycles_query.budget(tmp_path)
    assert b.units == 1
    assert b.review_cycles["pr-1"] == 3
    assert b.escalations == 1
    assert b.terminal_reasons["not converging"] == 1


def test_acceptance_coverage_counts_declaring_units(tmp_path):
    _log(tmp_path, "pr-1", "reviewer")
    _log(tmp_path, "pr-2", "reviewer")
    cycles_log.record_acceptance(
        workdir=tmp_path, stage_name="pr-1", declared=True,
        results=[{"id": "AC-1", "passed": True}],
    )
    cycles_log.record_acceptance(workdir=tmp_path, stage_name="pr-2", declared=False, results=[])

    cov = cycles_query.acceptance_coverage(tmp_path)
    assert cov.units_total == 2
    assert cov.units_declaring == 1
    assert cov.units_passing == 1
    assert cov.coverage_pct == 50.0


def test_gate_vs_acceptance_four_way_split(tmp_path):
    # pr-1: review found something, acceptance passed -> gate_only
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"))
    cycles_log.record_acceptance(
        workdir=tmp_path, stage_name="pr-1", declared=True, results=[{"id": "A", "passed": True}]
    )
    # pr-2: review clean, acceptance failed -> acceptance_only
    _log(tmp_path, "pr-2", "reviewer")
    cycles_log.record_acceptance(
        workdir=tmp_path, stage_name="pr-2", declared=True, results=[{"id": "A", "passed": False}]
    )
    # pr-3: both clean -> neither
    _log(tmp_path, "pr-3", "reviewer")
    cycles_log.record_acceptance(
        workdir=tmp_path, stage_name="pr-3", declared=True, results=[{"id": "A", "passed": True}]
    )

    split = cycles_query.gate_vs_acceptance(tmp_path)
    assert split == {"gate_only": 1, "acceptance_only": 1, "both": 0, "neither": 1}


def test_units_without_declared_criteria_are_excluded_from_the_split(tmp_path):
    """A unit with no criteria cannot testify about what criteria would have
    caught; counting it would understate their value using plan coverage."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"))
    cycles_log.record_acceptance(workdir=tmp_path, stage_name="pr-1", declared=False, results=[])
    assert sum(cycles_query.gate_vs_acceptance(tmp_path).values()) == 0


def test_render_includes_every_section(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"))
    cycles_log.record_acceptance(
        workdir=tmp_path, stage_name="pr-1", declared=True, results=[{"id": "A", "passed": True}]
    )
    out = cycles_query.render(tmp_path)
    assert "role attribution (exact)" in out
    assert "budget:" in out
    assert "acceptance coverage:" in out
    assert "gate vs acceptance" in out
    # the approximate proxy stays out unless explicitly asked for
    assert "APPROXIMATE" not in out


def test_effective_proxy_is_opt_in_and_labelled(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c"))
    out = cycles_query.render(tmp_path, include_effective=True)
    assert "APPROXIMATE" in out
    assert "base-rate caveat" in out


def _log_fix(workdir, unit, account, *, cycle=1):
    cycles_log.record_dispatch(
        workdir=workdir, stage_name=unit, stage="review", cycle=cycle,
        role="backend", model=ResolvedModel("r", "m", "a", "high", "flag"),
        result=ReviewResult(role_status=RoleStatus.COMPLETE),
        fix_account=account,
    )


def test_fix_accounts_reports_the_rejection_rate_across_dispatches(tmp_path):
    """The number the review-rejection investigation ran on for its whole
    first half with no way to produce it -- 27%, counted by hand off one
    transcript, reproducible by nobody."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))  # render() needs a finding row
    _log_fix(tmp_path, "pr-1", {"fixed": 3, "not_fixed": 1, "unaccounted": ["k1"]})
    _log_fix(tmp_path, "pr-2", {"fixed": 5, "not_fixed": 1, "unaccounted": []}, cycle=2)

    r = cycles_query.fix_accounts(tmp_path)
    assert (r.fixed, r.not_fixed, r.unaccounted, r.dispatches) == (8, 2, 1, 2)
    # A FRACTION, not a percentage -- the unit a `*_rate` field must carry
    # so two readers cannot disagree by 100x in silence.
    assert r.rejection_rate == 0.2
    assert "(20%)" in cycles_query.render(tmp_path)


def test_fix_accounts_is_empty_when_no_dispatch_recorded_one(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    r = cycles_query.fix_accounts(tmp_path)
    assert r.dispatches == 0
    assert r.rejection_rate is None
    assert "fix accounts" not in cycles_query.render(tmp_path)


def test_fix_accounts_aggregates_by_disposition_across_dispatches(tmp_path):
    """§3.51: `by_disposition.advisory` is what makes `by_disposition.
    must_fix.rejection_rate` comparable across projects, regardless of
    whether either side's ADVISORY accounting policy changes again."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log_fix(tmp_path, "pr-1", {
        "fixed": 3, "not_fixed": 1, "unaccounted": [],
        "by_disposition": {
            "must_fix": {"fixed": 3, "not_fixed": 1, "unaccounted": [], "reason_missing": 1},
            "advisory": {"fixed": 2, "not_fixed": 2, "unaccounted": ["k9"]},
        },
    })

    r = cycles_query.fix_accounts(tmp_path)
    assert r.by_disposition["must_fix"].fixed == 3
    assert r.by_disposition["must_fix"].not_fixed == 1
    assert r.by_disposition["must_fix"].reason_missing == 1
    assert r.by_disposition["must_fix"].rejection_rate == 0.25
    assert r.by_disposition["advisory"].fixed == 2
    assert r.by_disposition["advisory"].not_fixed == 2
    assert r.by_disposition["advisory"].unaccounted == 1
    assert r.by_disposition["advisory"].rejection_rate == 0.5
    assert "advisory accounted: fixed=2 not fixed=2 (50%)  never mentioned=1" in cycles_query.render(tmp_path)


def test_fix_accounts_aggregates_the_unclassified_bucket_too(tmp_path):
    """A path naming neither MUST_FIX nor ADVISORY -- `extra_paths`' own
    per-line mirror, `fix_account._classify_lines()`'s third bucket."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log_fix(tmp_path, "pr-1", {
        "fixed": 1, "not_fixed": 0, "unaccounted": [],
        "by_disposition": {
            "must_fix": {"fixed": 1, "not_fixed": 0, "unaccounted": [], "reason_missing": 0},
            "advisory": {"fixed": 0, "not_fixed": 0, "unaccounted": []},
            "unclassified": {"fixed": 1, "not_fixed": 1},
        },
    })

    r = cycles_query.fix_accounts(tmp_path)
    assert (r.by_disposition["unclassified"].fixed, r.by_disposition["unclassified"].not_fixed) == (1, 1)


def test_fix_accounts_by_disposition_defaults_to_zero_without_the_field(tmp_path):
    """A row written before §3.51 (no `by_disposition` key at all) must not
    raise -- every dispatch this project has ever recorded predates it."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log_fix(tmp_path, "pr-1", {"fixed": 1, "not_fixed": 0, "unaccounted": []})

    r = cycles_query.fix_accounts(tmp_path)
    assert r.by_disposition["must_fix"].rejection_rate is None
    assert r.by_disposition["advisory"].rejection_rate is None
    assert "advisory accounted" not in cycles_query.render(tmp_path)


def test_render_shows_the_prior_note_verdicts_only_when_some_were_stated(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log_fix(tmp_path, "pr-1", {"fixed": 1, "not_fixed": 0, "unaccounted": []})
    assert "prior-cycle note judged" not in cycles_query.render(tmp_path)

    _log_fix(tmp_path, "pr-1", {"fixed": 1, "not_fixed": 0, "prior_related": 1}, cycle=2)
    assert "prior-cycle note judged: related=1 unrelated=0" in cycles_query.render(tmp_path)


def test_rates_are_none_rather_than_zero_when_nothing_was_measured(tmp_path):
    """"No note was attached" and "every attached note was related" are
    different facts, and a rate is the wrong shape to state the first in."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))  # render() needs a finding row
    _log_fix(tmp_path, "pr-1", {"fixed": 0, "not_fixed": 0, "unaccounted": []})
    r = cycles_query.fix_accounts(tmp_path)
    assert r.dispatches == 1
    assert r.rejection_rate is None
    assert r.prior_unrelated_rate is None
    assert "(n/a)" in cycles_query.render(tmp_path)


def test_render_counts_account_lines_naming_a_path_no_finding_sits_in(tmp_path):
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log_fix(tmp_path, "pr-1", {
        "fixed": 2, "not_fixed": 0, "unaccounted": [], "extra_paths": ["src/other.rs"],
    })
    r = cycles_query.fix_accounts(tmp_path)
    assert r.extra_paths == 1
    assert "paths with no finding=1" in cycles_query.render(tmp_path)


def test_roll_up_separates_a_summarized_dispatch_from_a_silent_one(tmp_path):
    """`unaccounted` flattens the two, and only one of them is a formatting
    habit a sharper instruction can move. The distinction was recorded per
    row and then lost again in the layer that reports it."""
    _log(tmp_path, "pr-1", "reviewer", _f("a.rs", "x", "c1"))
    _log_fix(tmp_path, "pr-1", {"fixed": 2, "not_fixed": 0, "counters": 0})
    _log_fix(tmp_path, "pr-1", {"fixed": 0, "not_fixed": 0, "counters": 2}, cycle=2)
    _log_fix(tmp_path, "pr-1", {"fixed": 0, "not_fixed": 0, "counters": 0}, cycle=3)

    r = cycles_query.fix_accounts(tmp_path)
    assert (r.dispatches_with_items, r.dispatches_summary_only, r.dispatches_silent) == (1, 1, 1)
    assert "itemized=1  summary only=1  silent=1" in cycles_query.render(tmp_path)
