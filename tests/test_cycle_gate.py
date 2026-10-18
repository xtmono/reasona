import subprocess
from dataclasses import replace

import pytest

from reasona.cycle_gate import (
    MAX_ESCALATIONS,
    MAX_FINAL_CYCLES,
    MAX_FINAL_PHASE_ROUNDS,
    GH_REVIEW_MAX_CYCLE,
    MAX_INCONCLUSIVE_ATTEMPTS,
    MAX_REVIEW_CYCLES,
    MAX_SCAN_CYCLES,
    MAX_SHIP_CYCLES,
    MAX_SYNC_CYCLES,
    MAX_TOTAL_FIX_CYCLES,
    NAMED_PATHS_LIMIT,
    ConvergenceTracker,
    FixBudget,
    RecurrenceTracker,
    evaluate,
    recheck_route,
)
from reasona.finding_adapter import (
    MISSING_BLOCK_CAUSE, Finding, ReviewResult, RoleStatus, Disposition, Severity, VerdictMismatch,
)


def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "src").mkdir()
    (repo / "src" / "a.rs").write_text("fn a() {}\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    return repo, head


def test_recheck_route_empty_diff_is_full_not_bounded(tmp_path):
    """Real incident (project-e plan 49 PR2, 2026-08-22): a dev-fix dispatch's
    commit never landed on the unit branch (the former framework's own merge-back
    step did not run), so `pre_fix_head..HEAD` diffed completely empty.
    The empty set is trivially a subset of any `finding_files`, so the old
    `fix_files <= finding_files` check misrouted this as BOUNDED -- as if
    a real, narrowly-scoped fix had landed. Must be FULL: there was no fix
    to confirm at all."""
    repo, head = _git_repo(tmp_path)
    assert recheck_route(str(repo), head, {"src/a.rs"}) == "FULL"


def test_recheck_route_bounded_when_fix_touches_only_finding_files(tmp_path):
    repo, head = _git_repo(tmp_path)
    (repo / "src" / "a.rs").write_text("fn a() { 1 }\n")
    subprocess.run(["git", "commit", "-q", "-am", "fix"], cwd=repo, check=True)
    assert recheck_route(str(repo), head, {"src/a.rs"}) == "BOUNDED"


def test_recheck_route_full_when_fix_touches_a_file_outside_findings(tmp_path):
    repo, head = _git_repo(tmp_path)
    (repo / "src" / "b.rs").write_text("fn b() {}\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix"], cwd=repo, check=True)
    assert recheck_route(str(repo), head, {"src/a.rs"}) == "FULL"


def _commit_files(repo, *paths):
    for path in paths:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("x\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix"], cwd=repo, check=True)


@pytest.mark.parametrize("spill", [
    "tests/a_cases.rs",
    "src/ext_proc/tests.rs",
    "tests/test_a.py",
    "src/a_test.go",
    "docs/guide.md",
    "config/defaults.yaml",
])
def test_recheck_route_marks_a_spill_into_tests_or_documents(tmp_path, spill):
    """A fix asked to add a regression test per case, or to sweep
    documents by concept (§3.268), edits files no finding named. The
    recheck stays full, but the route says the spill was only tests or
    documents, so it does not count as `scope_exceeded`."""
    repo, head = _git_repo(tmp_path)
    _commit_files(repo, "src/a.rs", spill)
    assert recheck_route(str(repo), head, {"src/a.rs"}) == "FULL_TESTS_DOCS"


@pytest.mark.parametrize("source", ["src/b.rs", "src/latest.rs", "src/attest.py"])
def test_recheck_route_stays_full_when_the_spill_includes_source(tmp_path, source):
    """A name that merely contains "test" is still source."""
    repo, head = _git_repo(tmp_path)
    _commit_files(repo, "tests/a_cases.rs", "docs/guide.md", source)
    assert recheck_route(str(repo), head, {"src/a.rs"}) == "FULL"


def test_every_stage_cap_matches_dev_ralfs_budget_py():
    """Pinned against `target-dev-plugins/plugins/dev/skills/
    dev-ralf/tools/budget.py`'s `STAGE_CAPS` -- the single authority there,
    mirrored into worker.md's section headings and SKILL.md's table -- so a
    cap cannot drift from it silently. `MAX_FINAL_CYCLES` did drift once,
    and only a source-level re-check found it (docs/ARCHITECTURE.md
    §3.14.6); it has since moved again, in BOTH projects together, and is
    pinned here at its current shared value rather than exempted (§3.14.8).
    """
    assert MAX_SCAN_CYCLES == 8         # budget.py STAGE_CAPS["scan"]
    # `review`/`final` DIVERGE from budget.py's 8/6, raised on measured
    # spend (docs/ARCHITECTURE.md §3.118): two of 68 target-repo
    # units reached 8 in review and two reached 6 in final, which that
    # project already ran at 10 by hand. `final` had moved 3 -> 2 -> 3 -> 5
    # -> 6 in both projects together before this.
    assert MAX_REVIEW_CYCLES == 10
    assert MAX_FINAL_CYCLES == 10
    # `sync`/`ship` deliberately DIVERGE from `budget.py`'s 3 (docs/
    # ARCHITECTURE.md §3.112). Each of reasona's own stages pays for a
    # consumer dev-ralf's does not: a budgeted CI-fix loop over the sync
    # resolution (`final_phase.run_sync_cycle()`) and over the pre-PR full
    # gate (`gh_pr.run_gh_pr(budget=...)`, whose `budget=None` default is the
    # block-on-first-failure behaviour dev-ralf still has). Confirmed by
    # reading that project's own source: `worker.md` -> *Sync* spends `sync`
    # per conflict dispatch only, and *ship* per failing acceptance
    # criterion only. A fail-fast CI chain costs one round per LAYER, so 3
    # shared with the other consumer left two for a chain measured at four.
    #
    # Recorded here rather than exempted, the same discipline this test
    # exists for: if dev-ralf ever adds either loop, its caps need the same
    # widening, and this is where that conversation starts.
    assert MAX_SYNC_CYCLES == 6
    assert MAX_SHIP_CYCLES == 6
    # `total` DIVERGES from dev-ralf's TOTAL_FIX_BUDGET (16) the same way:
    # it is the only cap reasona's fix-gate CI repair rounds spend from
    # (`ci_repair_rounds`, docs/ARCHITECTURE.md §3.118), a consumer dev-ralf
    # does not have. Raised on target-repo's measured spend.
    assert MAX_TOTAL_FIX_CYCLES == 20
    # MAX_FINAL_PHASE_ROUNDS is pinned to the INVARIANT that actually
    # matters, not a literal cross-project value, as of target-repo
    # a PR: run_final_phase() now detects genuine round-boundary
    # non-convergence by MUST_FIX key recurrence, not round COUNT (see that
    # function's own docstring/comments), so this cap is a pure backstop --
    # it can never bind before MAX_TOTAL_FIX_CYCLES does, since a round that
    # changes anything spends at least one cycle from that same shared pool.
    # dev-ralf ported the identical key-recurrence check and the identical
    # `final_phase_rounds == total_fix_cycles` relationship (both at 16,
    # confirmed against its own source) -- the two projects' NUMBERS happen
    # to match again, but this assertion pins the relationship, not the
    # coincidence, so it stays correct even if one side's total_fix_cycles
    # default moves without the other's.
    assert MAX_FINAL_PHASE_ROUNDS == MAX_TOTAL_FIX_CYCLES
    assert GH_REVIEW_MAX_CYCLE == 3     # worker.md /gh-review: --max-cycle 3 (a ceiling, not a stage)
    assert MAX_INCONCLUSIVE_ATTEMPTS == 3  # worker.md: "3 attempts total"


def _result_with(findings):
    return ReviewResult(role_status=RoleStatus.COMPLETE, findings=findings)


def _mf(path="a.rs", desc="bug") -> Finding:
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH,
        path=path, line=1, symbol=None,
        contract="c", scenario="s", fix="f",
    )


def test_pass_when_no_findings():
    d = evaluate(_result_with([]), FixBudget(), "review", RecurrenceTracker(), 0)
    assert d.action == "pass"


def test_spawn_fix_first_occurrence():
    d = evaluate(_result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0)
    assert d.action == "spawn_fix"


def test_unchanged_since_last_fix_fails_immediately_without_spending_an_escalation():
    """Real incident (target-repo PR #1454): a fix cycle that
    landed no new commit on the surface a caller re-checks (`final_phase.
    py`'s `run_final_audit()`: no push happened) left every LATER cycle
    reporting the identical MUST_FIX, and burned all `MAX_ESCALATIONS`
    before failing -- `observed_recurrence` never fired, since a fresh
    escalated dispatch that changes nothing is not the same shape as one
    MODEL repeating its own wording. A caller that already knows the
    previous fix landed no observable change must fail on THIS verdict,
    not spend another escalation finding out the same way."""
    tracker = RecurrenceTracker()
    budget = FixBudget()
    d = evaluate(
        _result_with([_mf()]), budget, "review", tracker, 0,
        unchanged_since_last_fix=True,
    )
    assert d.action == "fail"
    assert "made no new commit" in d.reason
    # The check compares LOCAL HEAD; naming the remote sent a reader to
    # the push step on target-repo plan 56 PR 2, where the
    # real cause was an edit that was never committed.
    assert "remote" not in d.reason


def test_the_no_op_block_names_each_finding_still_open():
    """A block that said only "made no new commit" sent the reader back to
    the logs to find WHICH finding kept coming back (project-e plan 60)."""
    first = replace(_mf("docs/a.md"), line=12, contract="the Test section must show `make ci`")
    second = replace(_mf("PR"), line=None, symbol="body", contract="drop the stale bullet")
    d = evaluate(
        _result_with([first, second]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
    )
    assert d.action == "fail"
    assert "docs/a.md:12: the Test section must show `make ci`" in d.reason
    assert "PR body: drop the stale bullet" in d.reason


def test_the_no_op_block_lists_only_the_first_few_findings():
    findings = [_mf(f"f{i}.rs") for i in range(NAMED_PATHS_LIMIT + 2)]
    d = evaluate(
        _result_with(findings), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
    )
    assert f"f{NAMED_PATHS_LIMIT - 1}.rs:1" in d.reason
    assert f"f{NAMED_PATHS_LIMIT}.rs:1" not in d.reason
    assert "and 2 more" in d.reason


def test_a_discarded_fix_is_reported_as_discarded_not_as_a_no_op():
    """54-2 pr-1: dev committed a fix, `make ci-fast` ran past its budget,
    and the CI gate reverted the commit away. The block message said "no
    new commit reached the remote" -- true, and read by everyone as "dev
    did nothing", so the commit was found only by hand. The two cases need
    opposite responses, so the message must tell them apart and name where
    the work was kept."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, last_fix_discarded="c44a7a4820fbd6db824ceb298b5e46328a64526e",
        discard_retry_used=True,
    )
    assert d.action == "fail"
    assert "discarded it" in d.reason
    assert "c44a7a4820fb" in d.reason
    assert "refs/discarded/c44a7a4820fbd6db824ceb298b5e46328a64526e" in d.reason
    assert "made no new commit" not in d.reason


def test_no_discard_still_reports_the_plain_no_op():
    """Negative case for the branch above -- without a discarded sha the
    original wording stands, so a genuine no-op is not mislabelled either."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
    )
    assert d.action == "fail"
    assert "made no new commit" in d.reason
    # The check compares LOCAL HEAD; naming the remote sent a reader to
    # the push step on target-repo plan 56 PR 2, where the
    # real cause was an edit that was never committed.
    assert "remote" not in d.reason
    assert "discarded" not in d.reason


def test_meta_landed_excuses_the_plain_no_op_when_neither_discard_nor_uncommitted_explains_it():
    """A dispatch that only corrects the PR's own description leaves `HEAD`
    exactly where it was, and `unchanged_since_last_fix` reads that as a
    plain no-op unless something explains it. `meta_landed` is that
    explanation for the one case neither `last_fix_discarded` nor
    `last_fix_uncommitted` covers: the code truly did not move, but the
    dispatch was not idle -- it corrected the description instead. A
    fresh finding with nothing yet survived falls through to an ordinary
    `spawn_fix`, the same one a cycle with `unchanged_since_last_fix=False`
    would get."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, meta_landed=True,
    )
    assert d.action == "spawn_fix"
    assert "made no new commit" not in d.reason


def test_meta_landed_excuses_only_the_no_op_and_lets_recurrence_still_escalate():
    """`meta_landed` must not bypass `observed_recurrence`: a finding that
    already survived a prior cycle still escalates even when the previous
    cycle's dispatch only corrected the PR's own description. An earlier
    version of this contract returned `spawn_fix` unconditionally whenever
    `meta_landed` was True, which let a dev alternate valid-but-still-wrong
    descriptions and spend the whole final budget at the same model
    without the recurring finding ever escalating."""
    finding = _mf()
    tracker = RecurrenceTracker(survived={finding.key(): 1})
    d = evaluate(
        _result_with([finding]), FixBudget(), "final", tracker, 0,
        unchanged_since_last_fix=True, meta_landed=True,
    )
    assert d.action == "spawn_fix_escalated"
    assert d.escalation_trigger == "observed_recurrence"
    assert "made no new commit" not in d.reason
    assert "corrected the PR's own title or description" not in d.reason


def test_meta_landed_never_overrides_an_explained_discard_or_uncommitted_state():
    """`meta_landed` is checked LAST, after discard and uncommitted -- a
    dispatch that BOTH corrects the description and has its code commit
    discarded (or left uncommitted) must still get the discard/uncommitted
    priority for the surviving code finding, not the generic 'nothing to
    explain' spawn_fix `meta_landed` alone grants."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, meta_landed=True,
        last_fix_discarded="c44a7a4820fbd6db824ceb298b5e46328a64526e", discard_retry_used=True,
    )
    assert d.action == "fail"
    assert "discarded it" in d.reason
    assert "corrected the PR's own title or description" not in d.reason


def test_unchanged_since_last_fix_does_not_affect_a_clean_result():
    """The flag is a FIX_REQUIRED-only axis -- it must never turn a
    genuinely clean verdict into a failure."""
    d = evaluate(
        _result_with([]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
    )
    assert d.action == "pass"


def test_recurring_key_escalates_up_to_max_escalations_then_fails():
    """`MAX_ESCALATIONS`: a key that survives an escalated fix earns
    ANOTHER escalated attempt rather than failing immediately, up to the
    cap -- widened from the original one-escalation cap after a real PR's
    single escalated fix addressed only one of three findings and left no
    further attempt (`MAX_ESCALATIONS`'s own comment). Generalized over
    the cap's current value rather than hardcoding it, so a later widening
    (as already happened once, 1 -> 2 -> 3) does not leave this test
    describing a smaller pipeline than the one actually running."""
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()

    # cycle 1: first sighting -- nothing to have survived yet
    tracker.record_cycle([f])
    d1 = evaluate(_result_with([f]), budget, "review", tracker, 0)
    assert d1.action == "spawn_fix"

    # cycles 2..MAX_ESCALATIONS+1: the SAME key recurs each time, earning
    # one more escalated attempt each cycle, up to the cap.
    for _ in range(MAX_ESCALATIONS):
        tracker.record_cycle([f])
        d = evaluate(_result_with([f]), budget, "review", tracker, 0)
        assert d.action == "spawn_fix_escalated"
        assert d.escalated_model is not None
        assert d.escalation_trigger == "observed_recurrence"

    # one more recurrence, with every escalation now spent -- stop-the-world
    tracker.record_cycle([f])
    d_final = evaluate(_result_with([f]), budget, "review", tracker, 0)
    assert d_final.action == "fail"


def test_a_brand_new_finding_on_a_later_cycle_is_not_a_recurrence():
    """worker.md / `finding_merge.escalation_decision`: observed_recurrence
    is `set(current) & set(prior)`. A finding that appears for the FIRST
    time on cycle 2 never survived anything, so it must not escalate --
    `record_cycle` used to increment every MUST_FIX present from cycle 2 on,
    which made a fresh finding look like a survivor."""
    tracker = RecurrenceTracker()
    first, second = _mf(path="a.rs"), _mf(path="b.rs")
    budget = FixBudget()

    tracker.record_cycle([first])
    assert evaluate(_result_with([first]), budget, "review", tracker, 0).action == "spawn_fix"

    tracker.record_cycle([second])  # a DIFFERENT key -- no intersection
    d = evaluate(_result_with([second]), budget, "review", tracker, 0)
    assert d.action == "spawn_fix"
    assert d.escalation_trigger is None


def _restating(prior: Finding, contract: str) -> Finding:
    """The same defect reported again in other words: a new `key()`."""
    return replace(prior, contract=contract, line=(prior.line or 0) + 7)


def test_a_restated_finding_survives_like_an_exact_repeat():
    """A reviewer rarely repeats its own wording, so `key()` (which hashes
    the description) changes while the defect stays. When the recurrence
    judge maps this cycle's finding to the previous cycle's, it has
    survived that cycle's fix exactly as an identical key would have."""
    tracker = RecurrenceTracker()
    first = _mf()
    reworded = _restating(first, "the same rule, said differently")
    assert reworded.key() != first.key()
    budget = FixBudget()

    tracker.record_cycle([first])
    evaluate(_result_with([first]), budget, "review", tracker, 0)
    tracker.record_cycle([reworded], restated={reworded.key(): (first.key(),)})
    d = evaluate(_result_with([reworded]), budget, "review", tracker, 0)

    assert d.action == "spawn_fix_escalated"
    assert d.escalation_trigger == "observed_recurrence"
    assert d.evidence["recurring_keys"] == [reworded.key()]
    assert d.evidence["restated_keys"] == {reworded.key(): [first.key()]}


def test_a_restated_finding_escalates_but_never_fails_the_unit():
    """Each restatement escalates while escalations remain. Once they are
    spent it proceeds with an ordinary fix rather than failing: in project-e plan
    66 a fail on a judged restatement would have stopped two units that the
    next ordinary fix carried to a pass (§3.275)."""
    from reasona.cycle_gate import MAX_ESCALATIONS
    tracker = RecurrenceTracker()
    budget = FixBudget()
    f = _mf()
    tracker.record_cycle([f])
    evaluate(_result_with([f]), budget, "review", tracker, 0)

    actions = []
    for i in range(MAX_ESCALATIONS + 1):
        g = _restating(f, f"wording {i}")
        tracker.record_cycle([g], restated={g.key(): (f.key(),)})
        actions.append(evaluate(_result_with([g]), budget, "review", tracker, 0).action)
        f = g

    assert tracker.survived[f.key()] == MAX_ESCALATIONS + 1
    assert actions == ["spawn_fix_escalated"] * MAX_ESCALATIONS + ["spawn_fix"]


def test_an_identical_key_still_fails_after_a_restated_streak():
    """The fail on an exhausted budget stays for a key repeated verbatim,
    whatever led up to it."""
    from reasona.cycle_gate import MAX_ESCALATIONS
    tracker = RecurrenceTracker()
    budget = FixBudget()
    f = _mf()
    tracker.record_cycle([f])
    evaluate(_result_with([f]), budget, "review", tracker, 0)
    for i in range(MAX_ESCALATIONS):
        g = _restating(f, f"wording {i}")
        tracker.record_cycle([g], restated={g.key(): (f.key(),)})
        evaluate(_result_with([g]), budget, "review", tracker, 0)
        f = g

    tracker.record_cycle([f])
    d = evaluate(_result_with([f]), budget, "review", tracker, 0)

    assert d.action == "fail"

def test_a_restatement_of_an_older_cycle_is_not_a_recurrence():
    """Recurrence means surviving the LAST fix. A mapping that names a key
    the previous cycle did not raise (two cycles back, or never) proves
    nothing about that fix, so it is ignored."""
    tracker = RecurrenceTracker()
    budget = FixBudget()
    old, other = _mf(path="a.rs"), _mf(path="b.rs")
    reworded = _restating(old, "old defect again")

    tracker.record_cycle([old])
    tracker.record_cycle([other])
    tracker.record_cycle([reworded], restated={reworded.key(): (old.key(),)})
    d = evaluate(_result_with([reworded]), budget, "review", tracker, 0)

    assert d.escalation_trigger is None
    assert d.evidence["recurring_keys"] == []
    assert d.evidence["restated_keys"] == {}


def test_record_cycle_keeps_the_findings_the_judge_compares_against():
    tracker = RecurrenceTracker()
    first, second = _mf(path="a.rs"), _mf(path="b.rs")

    tracker.record_cycle([first, second])

    assert tracker.previous_findings == [first, second]


def test_cross_reviewer_convergence_escalates_on_the_very_first_sighting():
    """worker.md's `cross_reviewer_convergence`: >=2 independently
    dispatched reviewers flagging the SAME key in the SAME cycle earns the
    one-time escalation immediately -- unlike `observed_recurrence`, it
    does NOT require having already survived a prior fix."""
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()

    tracker.record_cycle([f])
    d1 = evaluate(_result_with([f]), budget, "review", tracker, 0, convergent_keys={f.key()})
    assert d1.action == "spawn_fix_escalated"
    assert d1.escalated_model is not None
    assert d1.escalation_trigger == "cross_reviewer_convergence"


def test_scope_exceeded_outranks_diverging():
    """`finding_merge.escalation_decision`'s order is convergence >
    recurrence > scope_exceeded; this project's own fourth trigger,
    `diverging`, sits below all three -- it names exactly one."""
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()
    convergence = ConvergenceTracker()
    convergence.record(1)
    convergence.record(1)
    convergence.record(1)  # would also satisfy `diverging` on its own

    tracker.record_cycle([f])
    d = evaluate(
        _result_with([f]), budget, "review", tracker, 0, route_full=True,
        convergence=convergence, convergence_window=3,
    )
    assert d.action == "spawn_fix_escalated"
    assert d.escalation_trigger == "scope_exceeded"


def test_diverging_escalates_instead_of_failing_outright():
    """The gap a real incident (target-repo) exposed: three
    `final_audit` rounds each raised a DIFFERENT MUST_FIX key, so
    `observed_recurrence` never fired, the stage runs one reviewer so
    `cross_reviewer_convergence` never applies, and it runs no recheck
    routing so `scope_exceeded` never applies either -- `diverging` used to
    be the only trigger with no escalation step of its own, going straight
    to a stop-the-world fail with no stronger model and no widened sweep
    ever offered first."""
    tracker = RecurrenceTracker()
    convergence = ConvergenceTracker()
    budget = FixBudget()

    for count, desc in [(1, "a"), (1, "b"), (2, "c")]:  # counts: [1, 1, 2] -- PR-7's own numbers
        findings = [_mf(path=f"{desc}{i}.rs", desc=f"{desc}{i}") for i in range(count)]
        tracker.record_cycle(findings)
        d = evaluate(
            _result_with(findings), budget, "review", tracker, 0,
            convergence=convergence, convergence_window=3,
        )
    assert d.action == "spawn_fix_escalated"
    assert d.escalated_model is not None
    assert d.escalation_trigger == "diverging"


def test_convergence_outranks_recurrence_and_scope():
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()

    tracker.record_cycle([f])
    tracker.record_cycle([f])  # now also a recurrence
    d = evaluate(
        _result_with([f]), budget, "review", tracker, 0,
        convergent_keys={f.key()}, route_full=True,
    )
    assert d.escalation_trigger == "cross_reviewer_convergence"


def test_a_key_without_any_trigger_does_not_escalate():
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()

    tracker.record_cycle([f])
    d = evaluate(_result_with([f]), budget, "review", tracker, 0)
    assert d.action == "spawn_fix"
    assert d.escalation_trigger is None


def test_a_repeat_location_alone_never_escalates():
    """Locks the separation §3.42 was measured into existence for. The fix
    prompt now receives location-level repeats as context
    (`finding_adapter.prior_location_context()`), and the obvious next step
    -- feeding the same signal to the gate -- was measured and rejected:
    at `path::symbol` granularity roughly half the matches are a new defect
    at an already-busy location, which at a low `MAX_ESCALATIONS` would fail
    units that were converging normally. If someone wires it in later, this
    fails."""
    same_symbol = Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH,
        path="a.rs", line=1, symbol="parse", contract="the first rule", scenario="s", fix="f",
    )
    reworded = Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH,
        path="a.rs", line=9, symbol="parse", contract="a second, unrelated rule",
        scenario="s", fix="f",
    )
    assert same_symbol.location() == reworded.location()
    assert same_symbol.key() != reworded.key()

    tracker = RecurrenceTracker()
    budget = FixBudget()
    tracker.record_cycle([same_symbol])
    evaluate(_result_with([same_symbol]), budget, "review", tracker, 0)
    tracker.record_cycle([reworded])
    d = evaluate(_result_with([reworded]), budget, "review", tracker, 0)

    assert d.action == "spawn_fix"
    assert d.escalation_trigger is None
    assert d.evidence["recurring_keys"] == []


def test_a_quiet_trigger_records_the_keys_it_compared():
    """The distinction `escalation_trigger` alone cannot make: a trigger
    that correctly stayed quiet vs. one that never had matching input.
    `observed_recurrence` has never fired in this repo's recorded history,
    and without the compared keys on the row there is no way to tell which
    of the two that history describes."""
    tracker = RecurrenceTracker()
    f = _mf()

    tracker.record_cycle([f])
    d = evaluate(_result_with([f]), FixBudget(), "review", tracker, 0)

    assert d.escalation_trigger is None
    assert d.evidence == {
        "must_fix_keys": 1,
        "recurring_keys": [],
        "restated_keys": {},
        "convergent_keys": [],
        "route_full": False,
        "diverging": False,
        "escalations_spent": 0,
    }


def test_evidence_names_the_key_that_actually_triggered_the_escalation():
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()

    tracker.record_cycle([f])
    evaluate(_result_with([f]), budget, "review", tracker, 0)
    tracker.record_cycle([f])
    d = evaluate(_result_with([f]), budget, "review", tracker, 0)

    assert d.escalation_trigger == "observed_recurrence"
    assert d.evidence["recurring_keys"] == [f.key()]
    # Spent BEFORE this decision -- the escalation it is about to grant is
    # not counted in its own inputs.
    assert d.evidence["escalations_spent"] == 0


@pytest.mark.parametrize(("flags", "action"), [
    ({"unseen_findings": True}, "spawn_fix"),
    ({"all_settled_by_account": True}, "recheck_settled"),
    ({}, "fail"),
    ({"last_fix_discarded": "a" * 40}, "spawn_fix"),
    ({"last_fix_uncommitted": ["src/a.rs"]}, "spawn_fix"),
    ({"desc_fix_retry": True}, "spawn_fix"),
])
def test_an_early_decision_records_the_recurrence_it_saw(flags, action):
    """§3.275: each decision row carries the pairing. A decision on an
    unmoved tree returns before the escalation weighing, and its fix still
    reads `recurring_keys` to tell dev the finding survived its own fix."""
    tracker = RecurrenceTracker()
    f = _mf()
    tracker.record_cycle([f])
    tracker.record_cycle([f])

    d = evaluate(_result_with([f]), FixBudget(), "review", tracker, 0, unchanged_since_last_fix=True, **flags)

    assert d.action == action
    assert d.evidence["recurring_keys"] == [f.key()]
    assert d.evidence["diverging"] is None


def test_no_evidence_outside_a_fix_required_cycle():
    """A PASS/ERROR cycle never reaches the escalation decision, so there
    are no compared keys to record and an empty dict would read as
    "compared nothing" rather than "never compared"."""
    assert evaluate(_result_with([]), FixBudget(), "review", RecurrenceTracker(), 0).evidence is None


def test_escalation_is_capped_at_max_escalations_per_pr_not_one_per_key():
    """`MAX_ESCALATIONS` is a whole-PR budget, not one per key -- an
    UNRELATED key must not earn its own escalation once the PR's own cap
    is spent (widened from worker.md's original "ONE escalation per PR ...
    not an uncapped ladder", still a hard cap, just a higher one -- see
    `MAX_ESCALATIONS`'s own comment). One DISTINCT key per cycle, each
    convergent on its own -- `MAX_ESCALATIONS` of them each earn an
    escalation, and the next one beyond the cap gets an ordinary fix
    instead, regardless of the cap's current value."""
    tracker = RecurrenceTracker()
    budget = FixBudget()

    for i in range(MAX_ESCALATIONS):
        finding = _mf(path=f"{chr(ord('a') + i)}.rs")
        tracker.record_cycle([finding])
        d = evaluate(_result_with([finding]), budget, "review", tracker, 0, convergent_keys={finding.key()})
        assert d.action == "spawn_fix_escalated"  # the PR's Nth escalation, still available

    beyond_cap = _mf(path="z.rs")
    tracker.record_cycle([beyond_cap])
    d_final = evaluate(_result_with([beyond_cap]), budget, "review", tracker, 0, convergent_keys={beyond_cap.key()})
    assert d_final.action == "spawn_fix"  # ordinary fix -- every escalation is now spent
    assert d_final.escalation_trigger is None


def test_a_key_surviving_every_escalated_fix_fails():
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()

    tracker.record_cycle([f])
    assert evaluate(_result_with([f]), budget, "review", tracker, 0,
                    convergent_keys={f.key()}).action == "spawn_fix_escalated"

    # survives one more escalated fix each cycle -- still owed one more, up to the cap
    for _ in range(MAX_ESCALATIONS - 1):
        tracker.record_cycle([f])
        assert evaluate(_result_with([f]), budget, "review", tracker, 0).action == "spawn_fix_escalated"

    tracker.record_cycle([f])  # survived every escalated fix -- nothing left to try
    assert evaluate(_result_with([f]), budget, "review", tracker, 0).action == "fail"


def test_recurrence_tracker_round_trips_through_json():
    tracker = RecurrenceTracker()
    f = _mf()
    tracker.record_cycle([f])
    tracker.record_cycle([f])
    tracker.escalation_count = 2

    back = RecurrenceTracker.from_dict(tracker.to_dict())
    assert back.survived == tracker.survived
    assert back.escalation_count == 2
    assert back.previous_keys == {f.key()}
    assert back.previous_findings == [f]


def test_recurrence_tracker_reads_a_ledger_without_previous_findings():
    """A ledger written before the recurrence judge existed carries keys
    only: it resumes with nothing to judge against, so its first cycle
    falls back to exact keys."""
    back = RecurrenceTracker.from_dict({"previous_keys": ["k1"]})
    assert back.previous_keys == {"k1"}
    assert back.previous_findings == []


def test_recurrence_tracker_accepts_every_older_escalated_shape():
    """`escalated` has carried three shapes across this project's history:
    a LIST of escalated keys (non-empty meant "the one escalation is
    spent"), a per-PR `bool` (the ONE-escalation design), and now an `int`
    count (the `MAX_ESCALATIONS` widening). A ledger written under any of
    the first two still deserializes -- as exactly what it could ever have
    meant under its own design, never fewer or more."""
    assert RecurrenceTracker.from_dict({"escalated": ["k1"]}).escalation_count == 1
    assert RecurrenceTracker.from_dict({"escalated": []}).escalation_count == 0
    assert RecurrenceTracker.from_dict({"escalated": True}).escalation_count == 1
    assert RecurrenceTracker.from_dict({"escalated": False}).escalation_count == 0
    assert RecurrenceTracker.from_dict({"escalated": 2}).escalation_count == 2
    assert RecurrenceTracker.from_dict({}).escalation_count == 0


def test_recurrence_tracker_clamps_an_out_of_range_escalation_count():
    """A ledger from a future/misconfigured build carrying a count above
    THIS build's `MAX_ESCALATIONS` must not grant more escalations than
    this build allows -- clamped, not trusted verbatim."""
    from reasona.cycle_gate import MAX_ESCALATIONS
    assert RecurrenceTracker.from_dict({"escalated": 99}).escalation_count == MAX_ESCALATIONS


@pytest.mark.parametrize("trigger", ["observed_recurrence", "cross_reviewer_convergence"])
def test_escalation_follows_the_configured_model_even_when_it_matches_dev(trigger):
    """Which model escalation uses is the operator's choice, even one no
    stronger than dev (project-e plan 63: both `opus`, at different efforts). The
    gate used to compare model names alone and FAIL a recurrence instead of
    dispatching it."""
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()
    tracker.record_cycle([f])
    if trigger == "observed_recurrence":
        tracker.record_cycle([f])

    d = evaluate(
        _result_with([f]), budget, "review", tracker, 0,
        convergent_keys={f.key()} if trigger == "cross_reviewer_convergence" else None,
        escalation_model="opus",
    )

    assert d.action == "spawn_fix_escalated"
    assert d.escalated_model == "opus"
    assert d.escalation_trigger == trigger
    assert budget.review_cycles == 1


def test_desc_fix_retry_outranks_the_no_op_fast_fail():
    """`unchanged_since_last_fix` reads "the previous fix produced no new
    commit" as a no-op -- true for an ordinary fix, but wrong for a
    `PR-DESCRIPTION-FIX` block the orchestrator itself failed to land: dev
    DID write a correction, HEAD just never had to move for it to apply.
    `desc_fix_retry` must win this priority regardless of which one a
    caller also happens to set."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, desc_fix_retry=True,
    )
    assert d.action == "spawn_fix"
    assert "PR-DESCRIPTION-FIX" in d.reason


def test_desc_fix_retry_outranks_observed_recurrence_even_when_escalations_are_exhausted():
    """Real gap this closes: a `PR-DESCRIPTION-FIX` block fails to land two
    cycles running (same reviewer finding both times, so the SAME key
    survives -- `observed_recurrence`), and by the second cycle every
    escalation is already spent. Without its own priority, `desc_fix_retry`
    would never even be consulted -- `escalation_decision()`'s own
    exhausted-budget branch returns `fail` before this function's caller-
    supplied `desc_fix_retry` flag is read at all -- ending the stage one
    cycle before the retry's prompt could ever carry the reason."""
    tracker = RecurrenceTracker()
    f = _mf()
    budget = FixBudget()
    tracker.escalation_count = MAX_ESCALATIONS  # every escalation already spent
    tracker.record_cycle([f])
    tracker.record_cycle([f])  # same key survives -> observed_recurrence

    without_retry = evaluate(_result_with([f]), budget, "final", tracker, 0)
    assert without_retry.action == "fail"

    d = evaluate(
        _result_with([f]), budget, "final", tracker, 0, desc_fix_retry=True,
    )
    assert d.action == "spawn_fix"


def test_desc_fix_retry_still_respects_the_exhausted_stage_budget():
    """The allowance is a priority ORDERING among FIX_REQUIRED exits, not a
    free cycle -- an exhausted stage budget fails exactly as it does for
    every other FIX_REQUIRED verdict."""
    budget = FixBudget()
    budget.final_cycles = MAX_FINAL_CYCLES  # nothing left to spend

    d = evaluate(
        _result_with([_mf()]), budget, "final", RecurrenceTracker(), 0, desc_fix_retry=True,
    )
    assert d.action == "fail"
    assert "budget exhausted" in d.reason


def test_a_spent_total_names_the_total_not_the_stage():
    """A target run's unit stopped on `scan budget exhausted (20/20)` with
    its scan cap at 5/8: the shared pool was spent, and the message named
    the stage it happened to be in."""
    budget = FixBudget()
    budget.scan_cycles = 5
    budget.total_used = 20

    d = evaluate(_result_with([_mf()]), budget, "scan", RecurrenceTracker(), 0, limits={"total_fix_cycles": 20})

    assert d.action == "fail"
    assert d.reason == "fix budget exhausted (scan 5/8, total 20/20)"


def test_a_spent_stage_cap_names_the_stage():
    budget = FixBudget()
    budget.scan_cycles = 8
    budget.total_used = 12

    d = evaluate(_result_with([_mf()]), budget, "scan", RecurrenceTracker(), 0, limits={"total_fix_cycles": 20})

    assert d.action == "fail"
    assert d.reason == "fix budget exhausted (scan 8/8, total 12/20)"


def test_the_total_is_what_actually_bounds_a_pr_not_the_stage_caps():
    """budget.py's own docstring: "The total is the actual bound: the caps
    alone sum to 24, past 16." Still true at final=5 (they sum to 27), so
    the extra final-audit cycles are only reachable by a PR that has not
    already spent its pool elsewhere."""
    assert (
        MAX_REVIEW_CYCLES + MAX_SCAN_CYCLES + MAX_FINAL_CYCLES
        + MAX_SYNC_CYCLES + MAX_SHIP_CYCLES
    ) > MAX_TOTAL_FIX_CYCLES


def test_the_budget_has_exactly_dev_ralfs_five_stages():
    """dev-ralf `budget.py`'s `STAGE_CAPS` is `review/scan/final/sync/ship`
    -- five stages, and gh-review is NOT one of them. reasona had a
    sixth `gh_review` stage, which handed gh-review its own 3 cycles ON TOP
    of review's 8 instead of out of them."""
    b = FixBudget()
    for stage in ("review", "scan", "final", "sync", "ship"):
        assert b.can_spend(stage) is True
    with pytest.raises(KeyError):
        b.spend("gh_review")


def test_gh_review_cap_shrinks_with_the_shared_pool_and_floors_at_zero():
    b = FixBudget()
    assert b.gh_review_cap() == GH_REVIEW_MAX_CYCLE  # fresh: the fixed ceiling
    b.total_used = MAX_TOTAL_FIX_CYCLES - 2
    assert b.gh_review_cap() == 2                    # pool is the binding side now
    b.total_used = MAX_TOTAL_FIX_CYCLES
    assert b.gh_review_cap() == 0                    # never negative


def test_budget_exhaustion_fails():
    budget = FixBudget(review_cycles=MAX_REVIEW_CYCLES)
    d = evaluate(_result_with([_mf()]), budget, "review", RecurrenceTracker(), 0)
    assert d.action == "fail"
    assert "budget" in d.reason


def test_inconclusive_retries_then_aborts():
    inc = ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])
    for n in range(3):
        d = evaluate(inc, FixBudget(), "review", RecurrenceTracker(), n)
        assert d.action == "inconclusive_retry"
    d = evaluate(inc, FixBudget(), "review", RecurrenceTracker(), 3)
    assert d.action == "abort"
    assert "environment problem" in d.reason


def test_a_missing_block_aborts_naming_the_output_not_the_environment():
    """project-e plan 66 pr-59: the reviewer's turn was cut short. Its dispatch
    ran and answered; what was missing is the review."""
    held = ReviewResult(role_status=RoleStatus.INCONCLUSIVE, missing_block=True)
    assert evaluate(held, FixBudget(), "review", RecurrenceTracker(), 0).action == "inconclusive_retry"

    d = evaluate(held, FixBudget(), "review", RecurrenceTracker(), 3)
    assert d.action == "abort"
    assert "environment problem" not in d.reason
    assert MISSING_BLOCK_CAUSE in d.reason


def test_an_unreadable_fail_aborts_naming_the_output_not_the_environment():
    """project-e plan 66 PR 11: the reviewer wrote `VERDICT: FAIL` over findings
    the parser could not read, and the abort blamed the environment. The
    output was there; what failed was reading it."""
    unread = ReviewResult(
        role_status=RoleStatus.COMPLETE, findings=[], mismatch=VerdictMismatch.UNSUBSTANTIATED_FAIL,
    )
    d = evaluate(unread, FixBudget(), "review", RecurrenceTracker(), 3)
    assert d.action == "abort"
    assert "environment problem" not in d.reason
    assert "VERDICT: FAIL" in d.reason and "no MUST_FIX" in d.reason


def test_error_is_hard_blocker_not_retryable():
    err = ReviewResult(role_status=RoleStatus.ERROR, findings=[])
    d = evaluate(err, FixBudget(), "review", RecurrenceTracker(), 0)
    assert d.action == "abort"
    assert "role/model unavailable" in d.reason


# --- `SESSION_LOST` (docs/plans/09-session-liveness.md PR 3) ---------------


def test_session_lost_grants_a_retry_when_not_yet_used():
    """A lost conversation is an environment fault, not a verdict on the
    model -- the observed run's own case: the SAME model passed `bugbot` in
    the same cycle `compliance` lost its session in."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    d = evaluate(lost, FixBudget(), "review", RecurrenceTracker(), 0)
    assert d.action == "session_retry"
    assert "session" in d.reason
    assert "role/model unavailable" not in d.reason


def test_session_lost_aborts_on_a_second_loss_in_one_stage():
    """Bounded exactly like a discard's retry -- the same role losing its
    conversation twice in one stage is a hard blocker, not a second
    freebie."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    d = evaluate(lost, FixBudget(), "review", RecurrenceTracker(), 0, session_retry_used=True)
    assert d.action == "abort"
    assert "session" in d.reason
    # The wording that stays on the genuine-outage branch must not leak
    # onto this one -- it would misreport a recoverable environment fault
    # as the model itself being unavailable.
    assert "role/model unavailable" not in d.reason


def test_session_lost_never_spends_the_fix_budget():
    budget = FixBudget()
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    evaluate(lost, budget, "review", RecurrenceTracker(), 0)
    assert budget.total_used == 0


# --- `limits=` overrides (config_file.DEFAULT_LIMITS) --------------------

def test_can_spend_honors_a_limits_override():
    b = FixBudget(review_cycles=MAX_REVIEW_CYCLES)  # at the hardcoded cap
    assert b.can_spend("review") is False
    assert b.can_spend("review", limits={"review_cycles": MAX_REVIEW_CYCLES + 2}) is True


def test_can_spend_honors_a_total_fix_cycles_override():
    b = FixBudget(review_cycles=1, total_used=MAX_TOTAL_FIX_CYCLES)  # at the hardcoded total cap
    assert b.can_spend("review") is False
    assert b.can_spend("review", limits={"total_fix_cycles": MAX_TOTAL_FIX_CYCLES + 4}) is True


def test_gh_review_cap_honors_a_limits_override():
    b = FixBudget()
    assert b.gh_review_cap(limits={"gh_review_max_cycle": 7}) == 7
    b.total_used = MAX_TOTAL_FIX_CYCLES - 2
    assert b.gh_review_cap(limits={"gh_review_max_cycle": 7}) == 2  # pool still binds


def test_escalation_decision_honors_a_max_escalations_override():
    tracker = RecurrenceTracker()
    f = _mf()
    tracker.record_cycle([f])  # cycle 1: no prior -- not yet a recurrence
    tracker.record_cycle([f])  # cycle 2: same key as cycle 1 -- now recurring
    action, trigger = tracker.escalation_decision([f], max_escalations=1)
    assert (action, trigger) == ("escalate", "observed_recurrence")
    tracker.record_cycle([f])
    action, _ = tracker.escalation_decision([f], max_escalations=1)
    assert action == "fail"  # spent its ONE escalation, unlike the default of 2


def test_evaluate_honors_a_limits_override_for_budget_and_inconclusive():
    budget = FixBudget(review_cycles=6)
    d = evaluate(
        _result_with([_mf()]), budget, "review", RecurrenceTracker(), 0,
        limits={"review_cycles": 6},
    )
    assert d.action == "fail"
    assert "budget" in d.reason

    inc = ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])
    d = evaluate(
        inc, FixBudget(), "review", RecurrenceTracker(), 2,
        limits={"inconclusive_attempts": 2},
    )
    assert d.action == "abort"  # attempt 2 >= the overridden cap of 2, not the default of 3


def test_evaluate_honors_a_limits_override_for_convergence_window_when_unset():
    """`diverging` now escalates before it fails (§3.53) -- a shared
    `RecurrenceTracker` across iterations, so its `escalation_count`
    actually accumulates towards `max_escalations` (`MAX_ESCALATIONS`, the
    default), is needed to reach the eventual fail this test checks for.
    `window=3` diverges on every cycle from the window's own length
    onward (the constant count never shows a reduction), so escalation
    fires on cycles `window`..`window + MAX_ESCALATIONS - 1` and the fail
    this test checks for lands one cycle after that -- `window +
    MAX_ESCALATIONS` iterations total, generalized over the cap's current
    value rather than a hardcoded count."""
    convergence = ConvergenceTracker()
    budget = FixBudget()
    recurrence = RecurrenceTracker()
    d = None
    window = 3
    for count in [3] * (window + MAX_ESCALATIONS):
        d = evaluate(
            _result_with([_mf(desc=str(i)) for i in range(count)]), budget, "review",
            recurrence, 0, convergence=convergence,
            limits={"convergence_window": window},
        )
    assert d.action == "fail"
    assert "not converging" in d.reason
    assert d.escalation_trigger == "diverging"


def test_an_explicit_convergence_window_argument_still_wins_over_limits():
    convergence = ConvergenceTracker()
    budget = FixBudget()
    for count in [3, 3, 3]:
        d = evaluate(
            _result_with([_mf(desc=str(i)) for i in range(count)]), budget, "review",
            RecurrenceTracker(), 0, convergence=convergence,
            convergence_window=5, limits={"convergence_window": 3},
        )
    # window=5 explicit beats limits' 3 -- only 3 cycles have run, so no
    # 5-cycle non-convergence exit can fire yet.
    assert d.action != "fail" or "not converging" not in d.reason


def test_a_block_names_the_round_and_the_verdict_that_produced_it():
    """A peer session read the discard block, saw only the discard, and
    reported a defect that did not exist: it was looking at round 1's
    `cycle 3` (which passed) while the block came from round 2's `cycle 3`
    (which still required a fix). Two rounds each own a `c1`/`c2`/`c3`, so
    the cycle number alone does not identify the cycle, and a message that
    names only the discard reads as if the discard were the whole reason.
    The block must carry both halves of its own argument: findings are
    still open AND the fix that would have closed them never reached the
    surface."""
    d = evaluate(
        _result_with([_mf(), _mf(path="b.py")]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        last_fix_discarded="c44a7a4820fbd6db824ceb298b5e46328a64526e",
        discard_retry_used=True, round_num=2, cycle=3,
    )
    assert d.action == "fail"
    assert "round 2 cycle 3" in d.reason
    assert "2 fix(es)" in d.reason
    assert "gate=FIX_REQUIRED" in d.reason


def test_the_plain_no_op_block_names_them_too():
    """The no-op branch sits one line above the discard branch and shares
    its blind spot -- fixing only the branch that was read once leaves the
    other to produce the same misreading."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, round_num=2, cycle=3,
    )
    assert d.action == "fail"
    assert "round 2 cycle 3" in d.reason
    assert "1 fix(es)" in d.reason
    assert "gate=FIX_REQUIRED" in d.reason


def test_a_block_without_a_round_names_no_round():
    """Negative case: `review`/`scan` have no round axis and pass neither
    value. The prefix must degrade to nothing rather than inventing a
    `round 1` those stages never had."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
    )
    assert d.action == "fail"
    assert "round" not in d.reason
    assert "gate=FIX_REQUIRED" in d.reason


def test_a_first_discard_earns_one_informed_retry_instead_of_a_block():
    """A discarded fix means dev wrote something and the CI gate threw it
    away -- dev never learned WHAT it broke, because the CI output went
    into an operator-facing note and never into a prompt. Blocking on the
    first discard therefore ends the unit on a question dev was never
    asked. One retry, carrying that output, is the cheapest way to find
    out whether dev can close it."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        last_fix_discarded="c44a7a4820fbd6db824ceb298b5e46328a64526e",
        round_num=1, cycle=2,
    )
    assert d.action == "spawn_fix"
    assert "discard" in d.reason


def test_a_second_discard_blocks():
    """The bound. Once the informed retry has itself been discarded, a
    third dispatch repeats a failure dev has already seen the output of,
    so the original block stands."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        last_fix_discarded="c44a7a4820fbd6db824ceb298b5e46328a64526e",
        discard_retry_used=True, round_num=2, cycle=3,
    )
    assert d.action == "fail"
    assert "repeat the same discard" in d.reason


def test_a_no_op_still_blocks_on_the_first_occurrence():
    """Negative case: the retry is earned by a DISCARD, not by any
    unchanged HEAD. A dev that produced nothing has nothing to be told,
    so the no-op branch keeps blocking immediately."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, round_num=1, cycle=2,
    )
    assert d.action == "fail"
    assert "no-op" in d.reason


# --- a fix that edited but never committed (plan 56 PR 2) -------------------

def test_a_fix_that_left_its_work_uncommitted_earns_one_named_retry():
    """Measured on target-repo plan 56 PR 2: final-audit cycle 5
    edited `docs/deployment.md`, never ran `git commit`, and cycle 6
    blocked the unit as a no-op -- PRs 3 through 12 were skipped behind
    it. It was not a no-op. The work was sitting in the worktree, and one
    commit recovered it. A dispatch that is TOLD which files it left
    uncommitted can finish the job; one that is not repeats the same
    omission, so this earns exactly one retry, like a discard does."""
    budget = FixBudget()
    d = evaluate(
        _result_with([_mf()]), budget, "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        last_fix_uncommitted=("docs/deployment.md",),
        round_num=1, cycle=6,
    )
    assert d.action == "spawn_fix"
    assert "docs/deployment.md" in d.reason
    assert "never committed" in d.reason
    assert budget.final_cycles == 1


def test_a_second_uncommitted_fix_blocks_and_says_where_the_work_is():
    """The bound -- without it a role that keeps editing and never
    committing would burn the stage's whole budget. And the block itself
    carries the recovery: the work is in the worktree, uncommitted, so the
    reason names the files rather than calling it a no-op."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        last_fix_uncommitted=("docs/deployment.md",),
        uncommitted_retry_used=True, round_num=1, cycle=7,
    )
    assert d.action == "fail"
    assert "docs/deployment.md" in d.reason
    assert "still in the worktree" in d.reason
    assert "no-op" not in d.reason


# --- a reviewer's stale MUST_FIX dev correctly declined (project-d plan
# 01, PR 7, 2026-09-22) ------------------------------------------------------

def test_a_reasoned_decline_of_every_finding_earns_one_reviewer_reconfirmation():
    """Dev cannot commit a fix for a finding that does not describe the
    current tree; declining it with a reason and making no commit reads,
    to the plain no-op branch, exactly like doing nothing at all. One
    bounded reconfirmation -- the SAME reviewer, told what dev said, looking
    again at the CURRENT tree -- is earned before that block stands, the
    same shape discard/uncommitted already earn."""
    budget = FixBudget()
    d = evaluate(
        _result_with([_mf()]), budget, "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, all_settled_by_account=True,
        round_num=1, cycle=7,
    )
    assert d.action == "recheck_settled"
    assert "declined" in d.reason
    assert budget.review_cycles == 1


def test_a_second_reconfirmation_is_not_earned_twice():
    """The bound: once the reviewer has already had its one look at the
    current tree with dev's reasons in view, a SECOND unmoved cycle falls
    through to the ordinary no-op fail -- the same account cannot buy a
    second retry."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, all_settled_by_account=True, settled_retry_used=True,
        round_num=1, cycle=8,
    )
    assert d.action == "fail"
    assert "no-op" in d.reason


def test_a_fixed_claim_with_no_reason_also_earns_the_reconfirmation():
    """The gap `fix_account.all_settled()` closes over `all_declined()`:
    dev marked the blocking finding `fixed: ... -- already satisfies prior
    contract` (the consolidation had already landed in an earlier commit)
    rather than declining it, and made no new commit either way. The gate
    itself only ever sees `all_settled_by_account` as a caller-supplied
    fact, so this test exercises the SAME branch a reasoned decline does --
    the broadening lives in `fix_account.all_settled()`, not here."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, all_settled_by_account=True,
        round_num=1, cycle=6,
    )
    assert d.action == "recheck_settled"


def test_a_declined_finding_is_not_a_free_pass_when_dev_also_left_uncommitted_work():
    """`all_settled_by_account` is checked AFTER discard/uncommitted, not instead of
    them -- a fix that left files uncommitted (whether or not dev also
    wrote a `not fixed:` line) still gets the more specific, cheaper
    uncommitted retry first."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, all_settled_by_account=True,
        last_fix_uncommitted=("src/lib.rs",),
        round_num=1, cycle=3,
    )
    assert d.action == "spawn_fix"
    assert "never committed" in d.reason


def test_no_decline_is_still_the_plain_no_op():
    """Negative case: `all_settled_by_account=False` (the default -- dev produced
    nothing, or declined only some of the surviving findings) never earns
    the reconfirmation; the plain no-op block fires on the first
    occurrence exactly as before this branch existed."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        round_num=1, cycle=2,
    )
    assert d.action == "fail"
    assert "no-op" in d.reason


def test_a_clean_unchanged_tree_is_still_a_no_op_and_blames_no_remote():
    """The negative: nothing committed AND nothing left behind is the
    genuine no-op -- no work exists for a retry to name, so it still
    blocks at once. Its wording names what was checked, local HEAD, and
    not a remote this check never reads."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, last_fix_uncommitted=(),
        round_num=1, cycle=2,
    )
    assert d.action == "fail"
    assert "no-op" in d.reason
    assert "remote" not in d.reason


def test_a_long_uncommitted_list_is_capped_in_the_reason():
    """A reason is read in a console line and a cycles.jsonl row; forty
    paths in it bury the sentence. The first few are named and the rest
    counted."""
    paths = tuple(f"docs/f{i}.md" for i in range(9))
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, last_fix_uncommitted=paths,
        round_num=1, cycle=2,
    )
    assert "docs/f0.md" in d.reason and "docs/f4.md" in d.reason
    assert "docs/f5.md" not in d.reason
    assert "4 more" in d.reason


def test_a_discard_reason_does_not_claim_a_commit_that_may_not_exist():
    """The CI gate now also discards UNCOMMITTED work (snapshotted and
    pinned before its reset), so "the previous fix cycle committed a fix"
    is not true of every discard. A reason that names the wrong cause is
    the defect this module has had to correct twice already."""
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "final", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True,
        last_fix_discarded="c44a7a4820fbd6db824ceb298b5e46328a64526e",
        discard_retry_used=True, round_num=1, cycle=3,
    )
    assert "committed a fix" not in d.reason
    assert "discarded it" in d.reason


def test_every_stage_reports_its_position_in_one_spelling():
    """Five loops spend a stage allowance and every one of them prints this
    at each dispatch, so an operator can see a cap being approached before
    it binds. Two built the string inline and three printed a bare cycle
    number; `sync_cycles`/`ship_cycles` were then widened on the mechanism
    alone with the measurement deferred to exactly this output
    (docs/ARCHITECTURE.md 3.112), which nothing was printing."""
    from reasona.cycle_gate import FixBudget

    budget = FixBudget(sync_cycles=1, total_used=1)
    assert budget.position("sync") == f"(sync 1/{MAX_SYNC_CYCLES}, total 1/{MAX_TOTAL_FIX_CYCLES})"
    # The shared pool alone, for a spend no stage pays -- a fix gate's CI
    # repair round (`ci_repair_rounds`).
    assert budget.total_position() == f"total 1/{MAX_TOTAL_FIX_CYCLES}"
    # `limits` wins, so the number shown is the one the next decision uses.
    assert budget.position("sync", {"sync_cycles": 3, "total_fix_cycles": 9}) == "(sync 1/3, total 1/9)"
    # Every stage `spend()` accepts can be reported -- a stage this cannot
    # name is a loop that cannot print where it stands.
    for stage in ("review", "scan", "final", "sync", "ship", "cycle0"):
        assert budget.position(stage).startswith(f"({stage} ")


# --- a finding the previous fix never received (62-dev, project-e plan 62 PR 8,
# 2026-09-23) ------------------------------------------------------------------

def test_a_finding_the_last_fix_never_saw_earns_one_dispatch_on_an_unmoved_tree():
    """A restart's FULL re-review raised two new MUST_FIX on a tree the
    previous fix left unmoved. "Another dispatch would repeat the same
    no-op" is false for a finding that dispatch never received."""
    budget = FixBudget()
    d = evaluate(
        _result_with([_mf()]), budget, "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, unseen_findings=True,
        round_num=1, cycle=34,
    )
    assert d.action == "spawn_fix"
    assert "never received" in d.reason
    assert budget.review_cycles == 1


def test_an_unseen_finding_retry_is_not_earned_twice():
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, unseen_findings=True, unseen_retry_used=True,
        round_num=1, cycle=35,
    )
    assert d.action == "fail"
    assert "no-op" in d.reason


def test_without_unseen_findings_an_unmoved_tree_still_fails():
    d = evaluate(
        _result_with([_mf()]), FixBudget(), "review", RecurrenceTracker(), 0,
        unchanged_since_last_fix=True, round_num=1, cycle=34,
    )
    assert d.action == "fail"


def test_a_no_op_block_on_findings_all_outside_the_units_files_says_to_assign_them():
    """project-e plan 64 PR 16: every finding sat in a file outside the unit's
    files:, so dev declined them all and the block named only the
    findings, not that the plan has to give them to some unit."""
    d = evaluate(
        _result_with([_mf("crates/x/src/config.rs"), _mf("crates/y/tests/t.rs")]), FixBudget(), "review",
        RecurrenceTracker(), 0, unchanged_since_last_fix=True, scope=["docs/release.md"],
    )
    assert d.action == "fail"
    assert "outside this PR's files:" in d.reason


def test_a_no_op_block_with_a_finding_dev_may_fix_names_no_plan_fix():
    outside = [_mf("crates/x/src/config.rs"), _mf("crates/y/tests/t.rs")]
    pr_body = replace(_mf("PR"), line=None, symbol="body")
    for findings, scope in (
        (outside, ["docs/release.md", "crates/x/"]), (outside, None), (outside + [pr_body], ["docs/release.md"]),
    ):
        d = evaluate(
            _result_with(findings), FixBudget(), "review",
            RecurrenceTracker(), 0, unchanged_since_last_fix=True, scope=scope,
        )
        assert d.action == "fail"
        assert "outside this PR's files:" not in d.reason, (findings, scope)
