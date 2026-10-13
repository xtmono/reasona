from reasona import console, ledger

PLAN = "testplan"


# ---- console progress reporting ---------------------------------------------


def test_mark_dev_dispatched_reports_progress(tmp_path, capsys):
    ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-1")
    err = capsys.readouterr().err
    assert "[pr-1]" in err and "cycle-0" in err


def test_save_progress_reports_the_phase_and_cycle(tmp_path, capsys):
    ledger.save_progress(tmp_path, PLAN, "pr-1", {"phase": "review", "review_cycle": 2})
    err = capsys.readouterr().err
    assert "[pr-1] review cycle 2" in err


def test_mark_unit_terminal_reports_status_and_reason(tmp_path, capsys):
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="blocked", reason="gh-review timeout")
    err = capsys.readouterr().err
    assert "[pr-1] blocked -- gh-review timeout" in err


def test_mark_pr_created_reports_the_url(tmp_path, capsys):
    ledger.mark_pr_created(tmp_path, PLAN, "pr-1", "https://github.com/x/y/pull/1")
    err = capsys.readouterr().err
    assert "[pr-1]" in err and "https://github.com/x/y/pull/1" in err


def test_mark_issue_created_reports_the_number(tmp_path, capsys):
    ledger.mark_issue_created(tmp_path, PLAN, "pr-1", 42)
    err = capsys.readouterr().err
    assert "[pr-1]" in err and "#42" in err


def test_console_disabled_silences_ledger_reporting(tmp_path, capsys):
    console.set_enabled(False)
    try:
        ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-1")
    finally:
        console.set_enabled(True)
    assert capsys.readouterr().err == ""


def test_dev_not_dispatched_by_default(tmp_path):
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-1") is False


def test_mark_dev_dispatched_is_read_back(tmp_path):
    ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-1")
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-1") is True


def test_dev_dispatched_flag_is_per_unit(tmp_path):
    """Cycle-0 is now dispatched per PR unit, into that unit's own
    worktree -- the flag must not leak across units in the same plan."""
    ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-1")
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-1") is True
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-2") is False


def test_dev_dispatched_flag_is_plan_scoped(tmp_path):
    """Two plans that both exist under the same workdir must not share a
    cycle-0 flag -- see reasona/ledger.py's own docstring on why every
    path here is namespaced by plan_name."""
    ledger.mark_dev_dispatched(tmp_path, "plan-a", "pr-1")
    assert ledger.dev_already_dispatched(tmp_path, "plan-a", "pr-1") is True
    assert ledger.dev_already_dispatched(tmp_path, "plan-b", "pr-1") is False


def test_dev_dispatched_flag_survives_alongside_terminal_status(tmp_path):
    """Both live in the same unit ledger.json -- marking one must not
    clobber the other."""
    ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-1")
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-1") is True
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"


def test_unit_status_is_none_by_default(tmp_path):
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") is None


def test_mark_unit_terminal_is_read_back(tmp_path):
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"


def test_units_are_tracked_independently(tmp_path):
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-2", status="failed", reason="review did not converge")
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"
    assert ledger.unit_status(tmp_path, PLAN, "pr-2") == "failed"


def test_units_are_tracked_independently_per_plan(tmp_path):
    """Two different plans naming a unit `pr-1` (the common, unavoidable
    case -- `plan_compile._stage_name()` is just `f"pr-{index}"`) must not
    share a ledger file."""
    ledger.mark_unit_terminal(tmp_path, "plan-a", "pr-1", status="shipped", reason="merged")
    ledger.mark_unit_terminal(tmp_path, "plan-b", "pr-1", status="failed", reason="broke")
    assert ledger.unit_status(tmp_path, "plan-a", "pr-1") == "shipped"
    assert ledger.unit_status(tmp_path, "plan-b", "pr-1") == "failed"


def test_progress_roundtrips(tmp_path):
    progress = {"phase": "review", "review_cycle": 2, "route": "BOUNDED"}
    ledger.save_progress(tmp_path, PLAN, "pr-1", progress)
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") == progress


def test_progress_is_none_by_default(tmp_path):
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") is None


def test_marking_a_unit_shipped_clears_its_progress(tmp_path):
    """A shipped unit is the only outcome `run_plan()` ever skips outright
    on resume -- its `progress` is never read again, so a stale
    in-progress checkpoint left behind would just outlive its meaning."""
    ledger.save_progress(tmp_path, PLAN, "pr-1", {"phase": "review", "review_cycle": 1})
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") is None
    # the terminal status itself must survive that same write
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"


def test_marking_a_unit_blocked_or_failed_preserves_its_progress(tmp_path):
    """Real incident (project-e plan 49 PR2, 2026-08-22, docs/ARCHITECTURE.md
    §3.24): unlike `shipped`, a `blocked`/`failed` unit IS reprocessed on
    the next resume (`run_plan()`'s skip check is `== "shipped"` only) --
    so clearing `progress` for these discards a resumed unit's actual
    review/scan checkpoint (cycle counts, route, budget, recurrence) for
    no reason, forcing a full re-review even when nothing about the code
    changed since the block/failure."""
    progress = {"phase": "scan", "review_cycle": 2, "scan_cycle": 1}
    ledger.save_progress(tmp_path, PLAN, "pr-1", progress)
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="blocked", reason="gh-review timeout")
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") == progress
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "blocked"

    ledger.save_progress(tmp_path, PLAN, "pr-2", progress)
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-2", status="failed", reason="review did not converge")
    assert ledger.load_progress(tmp_path, PLAN, "pr-2") == progress
    assert ledger.unit_status(tmp_path, PLAN, "pr-2") == "failed"


def test_clear_progress_leaves_the_terminal_status_alone(tmp_path):
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    ledger.save_progress(tmp_path, PLAN, "pr-1", {"phase": "review", "review_cycle": 1})
    ledger.clear_progress(tmp_path, PLAN, "pr-1")
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") is None
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"


def test_pr_url_hint_roundtrips(tmp_path):
    assert ledger.known_pr_url(tmp_path, PLAN, "pr-1") is None
    ledger.mark_pr_created(tmp_path, PLAN, "pr-1", "https://github.com/x/y/pull/1")
    assert ledger.known_pr_url(tmp_path, PLAN, "pr-1") == "https://github.com/x/y/pull/1"


def test_clear_pr_url_drops_the_hint(tmp_path):
    ledger.mark_pr_created(tmp_path, PLAN, "pr-1", "https://github.com/x/y/pull/1")
    ledger.clear_pr_url(tmp_path, PLAN, "pr-1")
    assert ledger.known_pr_url(tmp_path, PLAN, "pr-1") is None


def test_clear_pr_url_on_nothing_recorded_does_not_raise(tmp_path):
    ledger.clear_pr_url(tmp_path, PLAN, "pr-1")
    assert ledger.known_pr_url(tmp_path, PLAN, "pr-1") is None


def test_clear_wipes_dev_flag_and_every_unit_ledger(tmp_path):
    ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-1")
    ledger.mark_dev_dispatched(tmp_path, PLAN, "pr-2")
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-2", status="shipped", reason="merged")

    ledger.clear(tmp_path, PLAN, ["pr-1", "pr-2"])

    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-1") is False
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-2") is False
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") is None
    assert ledger.unit_status(tmp_path, PLAN, "pr-2") is None


def test_clear_does_not_touch_a_different_plan(tmp_path):
    ledger.mark_dev_dispatched(tmp_path, "plan-a", "pr-1")
    ledger.mark_unit_terminal(tmp_path, "plan-a", "pr-1", status="shipped", reason="merged")

    ledger.clear(tmp_path, PLAN, ["pr-1"])  # a different (unrelated) plan

    assert ledger.dev_already_dispatched(tmp_path, "plan-a", "pr-1") is True
    assert ledger.unit_status(tmp_path, "plan-a", "pr-1") == "shipped"


def test_clear_on_a_never_written_ledger_does_not_raise(tmp_path):
    ledger.clear(tmp_path, PLAN, ["pr-1", "pr-2"])  # nothing to clear -- must not raise


def test_a_corrupt_ledger_file_is_treated_as_absent(tmp_path):
    path = ledger.unit_dir(tmp_path, PLAN, "pr-1") / "ledger.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not valid json")
    assert ledger.dev_already_dispatched(tmp_path, PLAN, "pr-1") is False
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") is None


def test_issue_number_hint_roundtrips(tmp_path):
    assert ledger.known_issue_number(tmp_path, PLAN, "pr-1") is None
    ledger.mark_issue_created(tmp_path, PLAN, "pr-1", 42)
    assert ledger.known_issue_number(tmp_path, PLAN, "pr-1") == 42


def test_unit_dir_is_namespaced_by_plan_then_stage(tmp_path):
    assert ledger.unit_dir(tmp_path, "my-plan", "pr-3") == tmp_path / ".reasona" / "log" / "dev" / "my-plan" / "pr-3"


# --- graceful stop ------------------------------------------------------------

def test_no_pending_stop_by_default(tmp_path):
    assert ledger.stop_requested(tmp_path, PLAN) is None


def test_request_stop_roundtrips_the_reason(tmp_path):
    ledger.request_stop(tmp_path, PLAN, reason="pausing for review")
    stop = ledger.stop_requested(tmp_path, PLAN)
    assert stop is not None
    assert stop["reason"] == "pausing for review"
    assert isinstance(stop["requested_at"], (int, float))


def test_request_stop_with_no_reason_is_still_pending(tmp_path):
    ledger.request_stop(tmp_path, PLAN)
    stop = ledger.stop_requested(tmp_path, PLAN)
    assert stop is not None
    assert stop["reason"] == ""


def test_request_stop_with_no_targets_is_unconditional(tmp_path):
    ledger.request_stop(tmp_path, PLAN)
    assert ledger.stop_requested(tmp_path, PLAN)["targets"] == []


def test_request_stop_roundtrips_targets(tmp_path):
    ledger.request_stop(tmp_path, PLAN, targets=["3", "5"])
    assert ledger.stop_requested(tmp_path, PLAN)["targets"] == ["3", "5"]


def test_only_an_unconditional_stop_halts_an_in_flight_unit(tmp_path):
    """A plain stop ends every loop at its next cycle. `--after-pr` and
    `--drain` only keep units from starting -- an in-flight unit's own
    loops must read them as no stop at all."""
    assert not ledger.halts_in_flight(ledger.stop_requested(tmp_path, PLAN))

    ledger.request_stop(tmp_path, PLAN)
    assert ledger.halts_in_flight(ledger.stop_requested(tmp_path, PLAN))

    ledger.request_stop(tmp_path, PLAN, targets=["3"])
    assert not ledger.halts_in_flight(ledger.stop_requested(tmp_path, PLAN))

    ledger.request_stop(tmp_path, PLAN, mode=ledger.StopMode.DRAIN)
    assert not ledger.halts_in_flight(ledger.stop_requested(tmp_path, PLAN))


def test_clear_stop_cancels_a_pending_request(tmp_path):
    ledger.request_stop(tmp_path, PLAN, reason="x")
    ledger.clear_stop(tmp_path, PLAN)
    assert ledger.stop_requested(tmp_path, PLAN) is None


def test_clear_stop_on_nothing_pending_does_not_raise(tmp_path):
    ledger.clear_stop(tmp_path, PLAN)  # must not raise


def test_stop_request_does_not_touch_a_different_plan(tmp_path):
    ledger.request_stop(tmp_path, "plan-a", reason="x")
    assert ledger.stop_requested(tmp_path, PLAN) is None
    assert ledger.stop_requested(tmp_path, "plan-a") is not None


# ---- a re-run starts every unit on a fresh allowance -------------------------

def test_reset_allowances_clears_what_bounds_a_unit_and_keeps_where_it_is(tmp_path):
    """Re-running a plan is a human act whose whole intent is "try again".
    A unit that stopped with its allowances spent would do nothing on that
    second run -- the operator would have to edit config or wipe the
    ledger to get any work out of it. So a re-run resets what BOUNDS the
    unit, and keeps what says WHERE it is: the phase, the cycle counts,
    the route, the findings awaiting confirmation, and the facts
    (`manifest_fingerprint`, `final_audit_clean_sha`) later checks compare
    against."""
    progress = {
        "phase": "scan", "review_cycle": 5, "scan_cycle": 2,
        "route": "BOUNDED", "scope_suffix": " (x)",
        "pending_confirm": [{"ref": "a.py:1"}],
        "manifest_fingerprint": "fp", "final_audit_clean_sha": "abc123", "final_audit_passes": 1,
        "budget": {"review_cycles": 5, "total_used": 5},
        "recurrence": {"escalated": 3, "previous_keys": ["k1"]},
        "review_convergence": {"counts": [9, 7, 3, 3, 9]},
        "scan_convergence": {"counts": [2]},
        "review_inconclusive": 2, "scan_inconclusive": 1,
    }
    ledger.save_progress(tmp_path, PLAN, "pr-1", progress)

    ledger.reset_allowances(tmp_path, PLAN, ["pr-1"])

    after = ledger.load_progress(tmp_path, PLAN, "pr-1")
    assert "budget" not in after
    assert "recurrence" not in after
    assert "review_convergence" not in after and "scan_convergence" not in after
    assert "review_inconclusive" not in after and "scan_inconclusive" not in after
    assert after == {
        "phase": "scan", "review_cycle": 5, "scan_cycle": 2,
        "route": "BOUNDED", "scope_suffix": " (x)",
        "pending_confirm": [{"ref": "a.py:1"}],
        "manifest_fingerprint": "fp", "final_audit_clean_sha": "abc123", "final_audit_passes": 1,
    }


def test_reset_allowances_leaves_the_terminal_status_alone(tmp_path):
    """A `blocked` unit is reprocessed on the next run; the status is how
    the previous run described itself, not an allowance."""
    ledger.save_progress(tmp_path, PLAN, "pr-1", {"phase": "scan", "budget": {"total_used": 9}})
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="blocked", reason="final budget exhausted")

    ledger.reset_allowances(tmp_path, PLAN, ["pr-1"])

    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "blocked"
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") == {"phase": "scan"}


def test_reset_allowances_on_a_unit_with_no_progress_does_not_raise(tmp_path):
    """A shipped unit has no `progress` (cleared on ship) and a unit that
    never ran has none either -- neither is an error to reset."""
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="merged")
    ledger.reset_allowances(tmp_path, PLAN, ["pr-1", "pr-2"])
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") is None
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"


# --- plan-contract hold (docs/plans/07-contract-gate.md PR 4) ----------------

_RECORD = {
    "base_sha": "aaa111", "base_blob": "blob-base",
    "head_sha": "bbb222", "head_blob": "blob-head",
    "entries": [
        {"category": "unit-item-changed", "tier": "blocking", "location": "unit:1:items#0",
         "description": "PR 1 Items: entry changed", "base_digest": "d1", "head_digest": "d2"},
    ],
}


def test_contract_hold_is_none_by_default(tmp_path):
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") is None


def test_contract_hold_roundtrips(tmp_path):
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") == _RECORD


def test_contract_hold_reports_progress(tmp_path, capsys):
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    err = capsys.readouterr().err
    assert "[pr-1]" in err and "hold" in err


def test_a_later_hold_replaces_the_record(tmp_path):
    """PR 4's own Item: a later hold replaces the record, it does not
    merge with or append to the old one."""
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    second = {**_RECORD, "head_sha": "ccc333", "head_blob": "blob-head-2", "entries": []}
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", second)
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") == second


def test_clear_contract_hold_removes_the_record(tmp_path):
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    ledger.clear_contract_hold(tmp_path, PLAN, "pr-1")
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") is None


def test_clear_contract_hold_on_nothing_held_does_not_raise(tmp_path):
    ledger.clear_contract_hold(tmp_path, PLAN, "pr-1")  # must not raise


def test_contract_hold_survives_alongside_other_ledger_fields(tmp_path):
    """The hold record lives in the same unit `ledger.json` as
    `known_pr_url`/`progress`/`status` -- writing one must not clobber the
    others."""
    ledger.mark_pr_created(tmp_path, PLAN, "pr-1", "https://github.com/x/y/pull/1")
    ledger.save_progress(tmp_path, PLAN, "pr-1", {"phase": "review", "review_cycle": 1})
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    assert ledger.known_pr_url(tmp_path, PLAN, "pr-1") == "https://github.com/x/y/pull/1"
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") == {"phase": "review", "review_cycle": 1}
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") == _RECORD

    ledger.clear_contract_hold(tmp_path, PLAN, "pr-1")
    assert ledger.known_pr_url(tmp_path, PLAN, "pr-1") == "https://github.com/x/y/pull/1"
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") == {"phase": "review", "review_cycle": 1}


def test_contract_hold_is_per_unit(tmp_path):
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-2") is None


def test_contract_hold_is_plan_scoped(tmp_path):
    ledger.save_contract_hold(tmp_path, "plan-a", "pr-1", _RECORD)
    assert ledger.read_contract_hold(tmp_path, "plan-b", "pr-1") is None


# --- plan-contract entry listing (docs/plans/11-plan-self-correction.md PR 1) --

_LISTING = {
    "head_sha": "bbb222", "body": "hold",
    "blocking": _RECORD["entries"], "reported": [], "withdrawn": [], "recorded": [],
}


def test_contract_listing_is_none_by_default(tmp_path):
    assert ledger.read_contract_listing(tmp_path, PLAN, "pr-1") is None


def test_contract_listing_roundtrips_whole(tmp_path):
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    assert ledger.read_contract_listing(tmp_path, PLAN, "pr-1") == _LISTING


def test_contract_listing_reports_progress(tmp_path, capsys):
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    err = capsys.readouterr().err
    assert "[pr-1]" in err and "listing" in err


def test_a_later_listing_replaces_the_record(tmp_path):
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    second = {**_LISTING, "head_sha": "ccc333", "blocking": []}
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", second)
    assert ledger.read_contract_listing(tmp_path, PLAN, "pr-1") == second


def test_contract_listing_is_not_the_contract_hold(tmp_path):
    """Writing a listing never makes a unit held: `contract_hold` is a
    separate key, and its presence alone is what holds."""
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") is None


def test_clear_contract_hold_leaves_the_listing_alone(tmp_path):
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    ledger.clear_contract_hold(tmp_path, PLAN, "pr-1")
    assert ledger.read_contract_hold(tmp_path, PLAN, "pr-1") is None
    assert ledger.read_contract_listing(tmp_path, PLAN, "pr-1") == _LISTING


def test_saving_a_hold_leaves_the_listing_alone(tmp_path):
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    ledger.save_contract_hold(tmp_path, PLAN, "pr-1", _RECORD)
    assert ledger.read_contract_listing(tmp_path, PLAN, "pr-1") == _LISTING


def test_restart_clear_removes_the_listing_with_the_file(tmp_path):
    ledger.save_contract_listing(tmp_path, PLAN, "pr-1", _LISTING)
    ledger.clear(tmp_path, PLAN, ["pr-1"])
    assert ledger.read_contract_listing(tmp_path, PLAN, "pr-1") is None


def test_contract_listing_location_names_the_ledger_file_relative_to_the_workdir(tmp_path):
    location = ledger.contract_listing_location(PLAN, "pr-1")
    relative = ledger.unit_dir(tmp_path, PLAN, "pr-1").relative_to(tmp_path) / "ledger.json"
    assert "`contract_listing`" in location
    assert str(relative) in location
    assert str(tmp_path) not in location


# ---- the final-audit fix record (docs/plans/11-plan-self-correction.md PR 4) ----

_FIX_RECORD = {"final_audit_fixes": [{
    "round": 1, "cycle": 1, "pre_fix_head": "a" * 40, "post_fix_head": "b" * 40,
    "must_fix": [{"path": "docs/plans/p.md", "line": 3, "declined": False}],
}]}


def test_a_later_checkpoint_replaces_the_fix_record_with_the_rest_of_progress(tmp_path):
    ledger.save_progress(tmp_path, PLAN, "pr-1", {**_FIX_RECORD, "final_audit_clean_sha": "c" * 40})
    ledger.save_progress(tmp_path, PLAN, "pr-1", {"phase": "review", "review_cycle": 2})
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") == {"phase": "review", "review_cycle": 2}


def test_restart_clear_removes_the_fix_record_with_the_file(tmp_path):
    ledger.save_progress(tmp_path, PLAN, "pr-1", _FIX_RECORD)
    ledger.clear(tmp_path, PLAN, ["pr-1"])
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") is None


def test_clear_progress_removes_the_fix_record_and_leaves_the_terminal_status(tmp_path):
    ledger.save_progress(tmp_path, PLAN, "pr-1", _FIX_RECORD)
    ledger.mark_unit_terminal(tmp_path, PLAN, "pr-1", status="shipped", reason="ok")
    assert ledger.load_progress(tmp_path, PLAN, "pr-1") is None
    assert ledger.unit_status(tmp_path, PLAN, "pr-1") == "shipped"


def test_skipped_roles_accumulate_in_the_order_recorded(tmp_path):
    first = {"stage": "review", "cycle": 1, "role": "reviewer_2", "model": "codex:o1:high", "reason": "at capacity"}
    second = {"stage": "scan", "cycle": 2, "role": "bugbot", "model": "codex:o1:high", "reason": "at capacity"}

    ledger.record_skipped_role(tmp_path, "plan", "pr-1", first)
    ledger.record_skipped_role(tmp_path, "plan", "pr-1", second)

    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == [first, second]


def test_a_unit_that_skipped_no_role_reads_empty(tmp_path):
    assert ledger.read_skipped_roles(tmp_path, "plan", "pr-1") == []
