import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest

from reasona import session_store

PLAN = "testplan"


def _save(tmp_path, stage_name="pr-1", phase="main", role="review", index=1, session_id="sess-1"):
    session_store.save_session(
        tmp_path, PLAN, stage_name, phase, role, index, session_id,
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z",
    )


def test_session_is_none_by_default(tmp_path):
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_session_roundtrips_for_the_same_key(tmp_path):
    _save(tmp_path)
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert entry["session_id"] == "sess-1"
    assert entry["tool"] == "claude"
    assert entry["model"] == "claude:sonnet:high"
    assert entry["warmed_at"] == "2026-08-25T00:00:00Z"


def test_two_reviewer_indices_on_one_role_keep_separate_ids(tmp_path):
    _save(tmp_path, role="review", index=1, session_id="sess-1")
    _save(tmp_path, role="review", index=2, session_id="sess-2")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-1"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 2)["session_id"] == "sess-2"


def test_two_roles_on_one_unit_keep_separate_ids(tmp_path):
    _save(tmp_path, role="review", index=1, session_id="sess-review")
    _save(tmp_path, role="dev", index=1, session_id="sess-dev")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-review"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "dev", 1)["session_id"] == "sess-dev"


def test_two_units_keep_separate_ids(tmp_path):
    _save(tmp_path, stage_name="pr-1", session_id="sess-pr1")
    _save(tmp_path, stage_name="pr-2", session_id="sess-pr2")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-pr1"
    assert session_store.load_session(tmp_path, PLAN, "pr-2", "main", "review", 1)["session_id"] == "sess-pr2"


def test_a_resaved_key_overwrites_rather_than_merges(tmp_path):
    _save(tmp_path, session_id="sess-old")
    _save(tmp_path, session_id="sess-new")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-new"


def test_concurrent_saves_of_different_keys_all_survive(tmp_path):
    """Regression for the read-modify-write race on a single shared
    `sessions.json`: PR 5 warms every reviewer/recheck index of a unit
    concurrently, so four `save_session()` calls for four different
    indices can land at the same instant. Before the per-key-file split,
    this reproduced 40/40 trials with three of the four entries silently
    dropped."""
    indices = range(1, 9)
    with ThreadPoolExecutor(max_workers=len(indices)) as pool:
        futures = [
            pool.submit(_save, tmp_path, "pr-1", "main", "review", i, f"sess-{i}")
            for i in indices
        ]
        for future in as_completed(futures):
            future.result()

    for i in indices:
        entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", i)
        assert entry is not None, f"index {i} lost its entry"
        assert entry["session_id"] == f"sess-{i}"


def test_store_path_is_resolved_under_the_target_repository_regardless_of_cwd(tmp_path):
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    cwd = os.getcwd()
    os.chdir(elsewhere)
    try:
        session_store.save_session(
            str(workdir), PLAN, "pr-1", "main", "review", 1, "sess-1",
            tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z",
        )
    finally:
        os.chdir(cwd)

    expected = workdir / ".reasona" / "log" / "dev" / PLAN / "pr-1" / "sessions" / "main-review-1.json"
    assert expected.is_file()
    assert session_store.load_session(workdir, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-1"


def test_session_entry_path_is_namespaced_by_plan_then_stage_then_key(tmp_path):
    assert session_store.session_entry_path(tmp_path, "my-plan", "pr-3", "main", "review", 2) == (
        tmp_path / ".reasona" / "log" / "dev" / "my-plan" / "pr-3" / "sessions" / "main-review-2.json"
    )


# ---- `phase` (docs/plans/03-run-log-naming.md PR 5) -- key widened beside
# `(plan_name, stage_name, role, index)` --------------------------------------


def test_two_phases_of_the_same_role_and_index_keep_separate_ids(tmp_path):
    """Every fix dispatch resolves `role == "dev"` regardless of which phase
    asked for it -- a `main` fix and a `bugbot` fix on the same unit must
    land on two distinct entries, never one shared conversation."""
    _save(tmp_path, phase="main", role="dev", index=1, session_id="sess-main")
    _save(tmp_path, phase="bugbot", role="dev", index=1, session_id="sess-bugbot")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "dev", 1)["session_id"] == "sess-main"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "bugbot", "dev", 1)["session_id"] == "sess-bugbot"


def test_a_phase_never_reads_another_phases_entry(tmp_path):
    _save(tmp_path, phase="main", role="dev", index=1, session_id="sess-main")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "compliance", "dev", 1) is None


def test_entry_file_name_carries_the_phase(tmp_path):
    _save(tmp_path, phase="bugbot", role="dev", index=1, session_id="sess-1")
    names = {p.name for p in session_store.session_dir(tmp_path, PLAN, "pr-1").iterdir()}
    assert names == {"bugbot-dev-1.json"}


def test_review_and_recheck_share_a_phase_but_stay_separate_by_role(tmp_path):
    """`review` and `recheck` are two SEPARATE session-store roles that
    share one phase (`main`) and one naming `kind` (`review`) -- the phase
    segment alone would not be enough to keep them apart; `role` still
    does that half of the job."""
    _save(tmp_path, phase="main", role="review", index=1, session_id="sess-review")
    _save(tmp_path, phase="main", role="recheck", index=1, session_id="sess-recheck")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-review"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "recheck", 1)["session_id"] == "sess-recheck"


def test_clear_removes_every_phases_entries_for_a_unit(tmp_path):
    """`clear()` itself takes no `phase` -- it removes the whole `sessions/`
    directory per stage, so it wipes every phase's entries whatever the key
    shape is. This pins that the wider key did not quietly narrow that."""
    _save(tmp_path, stage_name="pr-1", phase="main", role="dev", index=1, session_id="sess-main")
    _save(tmp_path, stage_name="pr-1", phase="bugbot", role="dev", index=1, session_id="sess-bugbot")
    _save(tmp_path, stage_name="pr-1", phase="compliance", role="dev", index=1, session_id="sess-compliance")

    session_store.clear(tmp_path, PLAN, ["pr-1"])

    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "dev", 1) is None
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "bugbot", "dev", 1) is None
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "compliance", "dev", 1) is None


def test_clear_removes_exactly_one_units_entries(tmp_path):
    _save(tmp_path, stage_name="pr-1", session_id="sess-pr1")
    _save(tmp_path, stage_name="pr-2", session_id="sess-pr2")

    session_store.clear(tmp_path, PLAN, ["pr-1"])

    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None
    assert session_store.load_session(tmp_path, PLAN, "pr-2", "main", "review", 1)["session_id"] == "sess-pr2"


def test_clear_does_not_touch_a_different_plan(tmp_path):
    session_store.save_session(
        tmp_path, "plan-a", "pr-1", "main", "review", 1, "sess-1",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z",
    )

    session_store.clear(tmp_path, PLAN, ["pr-1"])  # a different (unrelated) plan

    assert session_store.load_session(tmp_path, "plan-a", "pr-1", "main", "review", 1)["session_id"] == "sess-1"


def test_clear_on_a_never_written_store_does_not_raise(tmp_path):
    session_store.clear(tmp_path, PLAN, ["pr-1", "pr-2"])  # nothing to clear -- must not raise


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the directory mode this test relies on")
def test_clear_that_removes_nothing_raises_rather_than_reporting_success(tmp_path):
    """`clear()` tolerates only the never-warmed unit. A removal that
    actually fails must surface: a `--restart` whose clear silently kept
    its entries would resume the very conversations the restart exists to
    discard, and the caller would have no way to know."""
    _save(tmp_path, stage_name="pr-1", session_id="sess-pr1")
    sessions = session_store.session_dir(tmp_path, PLAN, "pr-1")
    sessions.chmod(0o500)  # readable and listable, but its entries cannot be unlinked
    try:
        with pytest.raises(PermissionError):
            session_store.clear(tmp_path, PLAN, ["pr-1"])
        assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)["session_id"] == "sess-pr1"
    finally:
        sessions.chmod(0o700)


def test_drop_removes_one_entry(tmp_path):
    _save(tmp_path, role="review", index=1, session_id="sess-1")
    session_store.drop(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_drop_leaves_its_siblings_in_the_same_unit_untouched(tmp_path):
    _save(tmp_path, role="review", index=1, session_id="sess-review")
    _save(tmp_path, role="dev", index=1, session_id="sess-dev")
    session_store.drop(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "dev", 1)["session_id"] == "sess-dev"


def test_drop_on_a_key_with_no_entry_does_not_raise(tmp_path):
    session_store.drop(tmp_path, PLAN, "pr-1", "main", "review", 1)  # never written -- must not raise


def test_a_missing_store_reads_as_absent(tmp_path):
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_a_corrupt_entry_reads_as_absent(tmp_path):
    path = session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1)
    path.parent.mkdir(parents=True)
    path.write_text("{not valid json")
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_an_undecodable_entry_reads_as_absent(tmp_path):
    """On-disk corruption (or a hand-edit saved in a non-UTF-8 encoding)
    fails in `read_text()`, before `json.loads()` runs, so it raises
    `UnicodeDecodeError` rather than `JSONDecodeError`. It is the same
    "warm fresh" case as any other unreadable entry and must not escape
    to the caller as an exception."""
    path = session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'\xff\xfe{"session_id": "sess-1"}')
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_a_wrong_shape_entry_reads_as_absent(tmp_path):
    """A structurally corrupt entry (valid JSON, but not an object -- a
    hand-edit or a future format change) must not be handed back verbatim:
    a bare string has no `["session_id"]` and would raise in the caller
    instead of triggering a fresh warmup."""
    path = session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps("sess-1"))
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_an_entry_missing_session_id_reads_as_absent(tmp_path):
    """A dict entry missing the `session_id` key entirely (a hand-edit that
    dropped the line, or a future format change) still passes the bare
    `isinstance(data, dict)` check -- handed back verbatim it would raise
    `KeyError` in the caller instead of triggering a fresh warmup."""
    path = session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"tool": "claude", "model": "m", "warmed_at": "x"}))
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_an_entry_with_a_null_session_id_reads_as_absent(tmp_path):
    """`{"session_id": null}` must not hand the caller `None` disguised as
    a real id -- that would look like a successful lookup and skip the
    warmup a real session never had."""
    path = session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"session_id": None}))
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1) is None


def test_a_read_for_an_unknown_key_returns_none_not_a_default(tmp_path):
    _save(tmp_path, role="review", index=1)
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 2) is None
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "scan", 1) is None
    assert session_store.load_session(tmp_path, PLAN, "pr-9", "main", "review", 1) is None


def test_no_prompt_or_role_output_present_anywhere_in_the_file(tmp_path):
    session_store.save_session(
        tmp_path, PLAN, "pr-1", "main", "review", 1, "sess-1",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z",
    )
    path = session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1)
    raw = path.read_text()
    data = json.loads(raw)
    assert set(data) == {"session_id", "tool", "model", "warmed_at"}
    assert "prompt" not in raw.lower()
    assert "output" not in raw.lower()


# ---- `half` (docs/plans/01-2-session-reuse.md PR 6): dev half vs plan half root ----


def test_half_defaults_to_dev_so_every_call_site_before_pr_6_is_unaffected(tmp_path):
    assert session_store.session_entry_path(tmp_path, PLAN, "pr-1", "main", "review", 1) == (
        tmp_path / ".reasona" / "log" / "dev" / PLAN / "pr-1" / "sessions" / "main-review-1.json"
    )


def test_plan_half_sessions_land_under_the_plan_half_root(tmp_path):
    """The plan half has no PR-unit sublevel (`paths_for()`'s own
    docstring: "it stops one level shallower") -- passing `stage_name=""`
    collapses the usual `<half>/<plan_name>/<stage_name>/sessions/` shape
    to land `sessions/` directly under `.reasona/log/plan/<plan_name>/`,
    matching `paths_for()`'s own root exactly."""
    session_store.save_session(
        tmp_path, PLAN, "", "main", "review", 1, "sess-plan-half",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", half="plan",
    )
    expected = tmp_path / ".reasona" / "log" / "plan" / PLAN / "sessions" / "main-review-1.json"
    assert expected.is_file()
    entry = session_store.load_session(tmp_path, PLAN, "", "main", "review", 1, half="plan")
    assert entry["session_id"] == "sess-plan-half"


def test_dev_half_and_plan_half_sessions_never_collide_for_the_same_key(tmp_path):
    """The advisory this regresses: `resolve_session()` calling the store
    with its dev-shaped default would put plan-half session state under the
    dev half's own `log/dev/` root -- a collision surface the moment a plan
    name and a dev plan name coincide. Saving the SAME `(plan_name,
    stage_name, phase, role, index)` key under each half must produce two
    completely independent entries -- and the separation is the half's
    alone, so it must hold whatever the phase: the `final` pair below is a
    phase only the plan half ever names, and the dev half must still not
    see it."""
    session_store.save_session(
        tmp_path, PLAN, "pr-1", "main", "review", 1, "sess-dev-half",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", half="dev",
    )
    session_store.save_session(
        tmp_path, PLAN, "pr-1", "main", "review", 1, "sess-plan-half",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", half="plan",
    )
    session_store.save_session(
        tmp_path, PLAN, "pr-1", "final", "review", 1, "sess-plan-half-final",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", half="plan",
    )
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1, half="dev")["session_id"] == "sess-dev-half"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1, half="plan")["session_id"] == "sess-plan-half"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "final", "review", 1, half="plan")["session_id"] == "sess-plan-half-final"
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "final", "review", 1, half="dev") is None


def test_clearing_the_plan_half_never_touches_the_dev_halfs_entries(tmp_path):
    session_store.save_session(
        tmp_path, PLAN, "pr-1", "main", "review", 1, "sess-dev-half",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", half="dev",
    )
    session_store.save_session(
        tmp_path, PLAN, "", "main", "review", 1, "sess-plan-half",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", half="plan",
    )

    session_store.clear(tmp_path, PLAN, [""], half="plan")

    assert session_store.load_session(tmp_path, PLAN, "", "main", "review", 1, half="plan") is None
    assert session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1, half="dev")["session_id"] == "sess-dev-half"


def test_no_stray_temp_files_survive_a_save(tmp_path):
    _save(tmp_path)
    names = {p.name for p in session_store.session_dir(tmp_path, PLAN, "pr-1").iterdir()}
    assert names == {"main-review-1.json"}


# ---- `created_in` (docs/plans/09-session-liveness.md PR 1) --------------------


def test_save_session_omits_created_in_by_default(tmp_path):
    _save(tmp_path)
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert "created_in" not in entry


def test_save_session_writes_created_in_when_given(tmp_path):
    session_store.save_session(
        tmp_path, PLAN, "pr-1", "main", "review", 1, "sess-1",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z",
        created_in="/repo/unit-worktree",
    )
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert entry["created_in"] == "/repo/unit-worktree"


# ---- confirm_session() -- the write withheld for a locally minted id ---------


def _confirm(tmp_path, stage_name="pr-1", phase="main", role="review", index=1,
             session_id="sess-1", created_in=None, warmed_at="2026-08-25T00:00:00Z"):
    session_store.confirm_session(
        tmp_path, PLAN, stage_name, phase, role, index, session_id,
        tool="claude", model="claude:sonnet:high", warmed_at=warmed_at, created_in=created_in,
    )


def test_confirm_session_writes_an_entry_where_none_existed(tmp_path):
    _confirm(tmp_path, session_id="sess-1", created_in="/repo/unit-worktree")
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert entry["session_id"] == "sess-1"
    assert entry["created_in"] == "/repo/unit-worktree"


def test_confirm_session_for_the_same_id_leaves_warmed_at_and_created_in_untouched(tmp_path):
    _confirm(tmp_path, session_id="sess-1", created_in="/repo/first", warmed_at="2026-08-25T00:00:00Z")
    _confirm(tmp_path, session_id="sess-1", created_in="/repo/second", warmed_at="2026-08-25T09:00:00Z")
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert entry["warmed_at"] == "2026-08-25T00:00:00Z"
    assert entry["created_in"] == "/repo/first"


def test_confirm_session_for_a_different_id_replaces_the_entry(tmp_path):
    _confirm(tmp_path, session_id="sess-old", created_in="/repo/old")
    _confirm(tmp_path, session_id="sess-new", created_in="/repo/new", warmed_at="2026-08-25T09:00:00Z")
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert entry["session_id"] == "sess-new"
    assert entry["created_in"] == "/repo/new"
    assert entry["warmed_at"] == "2026-08-25T09:00:00Z"


def test_confirm_session_replaces_an_entry_from_a_different_tool(tmp_path):
    """The tool-swap case `confirm_session()`'s own no-op qualification
    exists for: a stale entry from a superseded tool must not survive a
    confirm for the tool now actually running."""
    _save(tmp_path, session_id="sess-codex")
    session_store.confirm_session(
        tmp_path, PLAN, "pr-1", "main", "review", 1, "sess-claude",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T09:00:00Z",
    )
    entry = session_store.load_session(tmp_path, PLAN, "pr-1", "main", "review", 1)
    assert entry["session_id"] == "sess-claude"
    assert entry["tool"] == "claude"
