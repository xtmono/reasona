from pathlib import Path

import pytest

from reasona import final_phase, gh_pr
from reasona.plan_compile import PRUnit

UNIT = PRUnit(
    index="1", title="add subtract()", unit_type="feat",
    section="## PR 1: add subtract()\n\n- [ ] implement it\n",
)


# --- resolve_type_subject -----------------------------------------------------

def test_resolve_type_subject_uses_the_units_own_fields():
    assert gh_pr.resolve_type_subject(UNIT) == ("feat", "add subtract()")


def test_resolve_type_subject_defaults_to_feat_when_unset():
    unit = PRUnit(index="1", title="x")
    assert gh_pr.resolve_type_subject(unit) == ("feat", "x")


# --- build_pr_title (deterministic, sanitized) --------------------------------

def test_build_pr_title_basic():
    assert gh_pr.build_pr_title("feat", "add subtract()") == "feat: add subtract()"


def test_build_pr_title_strips_a_leading_issue_number():
    assert gh_pr.build_pr_title("feat", "#42 add subtract()") == "feat: add subtract()"


def test_build_pr_title_strips_a_trailing_period():
    assert gh_pr.build_pr_title("feat", "add subtract().") == "feat: add subtract()"


def test_build_pr_title_falls_back_to_feat_for_an_unrecognized_type():
    assert gh_pr.build_pr_title("bogus", "x").startswith("feat: ")


# --- _title_from_summary (LLM-proposed title, sanitized via build_pr_title) ---

def test_title_from_summary_splits_and_sanitizes_the_llm_title():
    summary = {"changes": "x", "why": "y", "test": "z", "title": "fix: correct the thing."}
    assert gh_pr._title_from_summary(summary) == "fix: correct the thing"  # trailing period stripped


def test_title_from_summary_none_when_summary_has_no_title():
    assert gh_pr._title_from_summary({"changes": "x", "why": "y", "test": "z"}) is None
    assert gh_pr._title_from_summary(None) is None


def test_title_from_summary_none_when_the_title_has_no_colon():
    summary = {"changes": "x", "why": "y", "test": "z", "title": "just a subject with no type"}
    assert gh_pr._title_from_summary(summary) is None


# --- build_pr_body -------------------------------------------------------------

def test_build_pr_body_has_the_required_sections_and_closing_ref():
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT)
    assert "Closes #7" in body
    assert "## Changes" in body
    assert "## Why we need this" in body
    assert "## Test" in body


def test_build_pr_body_uses_the_summary_when_given():
    summary = {"changes": "reverted the error.rs edit", "why": "poc-scope violation", "test": "533 tests pass"}
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT, summary=summary)
    assert "reverted the error.rs edit" in body
    assert "poc-scope violation" in body
    assert "533 tests pass" in body
    assert UNIT.section not in body


def test_build_pr_body_falls_back_to_plan_section_without_a_summary():
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT)
    assert "implement it" in body  # from UNIT.section


# --- _parse_pr_summary / generate_pr_summary ------------------------------------

def test_parse_pr_summary_extracts_all_three_labeled_sections():
    text = "CHANGES: did the thing\nWHY: because reasons\nTEST: ran pytest, 12 passed"
    summary = gh_pr._parse_pr_summary(text)
    assert summary == {"changes": "did the thing", "why": "because reasons", "test": "ran pytest, 12 passed"}


def test_parse_pr_summary_tolerates_leading_prose_and_reordering():
    text = "Sure, here it is:\n\nWHY: because reasons\nTEST: ran pytest\nCHANGES: did the thing"
    summary = gh_pr._parse_pr_summary(text)
    assert summary == {"changes": "did the thing", "why": "because reasons", "test": "ran pytest"}


def test_parse_pr_summary_none_when_a_section_is_missing():
    assert gh_pr._parse_pr_summary("CHANGES: x\nWHY: y") is None


def test_parse_pr_summary_none_for_unrelated_text():
    assert gh_pr._parse_pr_summary("just some random output") is None


def test_parse_pr_summary_extracts_the_optional_title():
    text = "TITLE: fix: correct the thing\nCHANGES: did it\nWHY: because\nTEST: ran it"
    summary = gh_pr._parse_pr_summary(text)
    assert summary["title"] == "fix: correct the thing"


def test_parse_pr_summary_valid_without_a_title():
    """`title` is optional -- a missing/malformed TITLE: line must not
    invalidate an otherwise-complete summary (falls back to
    build_pr_title() instead)."""
    text = "CHANGES: did it\nWHY: because\nTEST: ran it"
    summary = gh_pr._parse_pr_summary(text)
    assert summary is not None
    assert "title" not in summary


def test_generate_pr_summary_returns_none_on_dispatch_error(tmp_path):
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    def failing_run_role_fn(**kw):
        return RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.ERROR),
            raw_output_path=tmp_path / "missing.raw.txt", error_detail="no output",
        )

    summary = gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="myplan",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", run_role_fn=failing_run_role_fn,
    )
    assert summary is None


def test_generate_pr_summary_parses_the_dispatched_roles_output(tmp_path):
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    def fake_run_role_fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None):
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("CHANGES: did x\nWHY: needed for y\nTEST: 5 tests pass", encoding="utf-8")
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    summary = gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="myplan",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
    )
    assert summary == {"changes": "did x", "why": "needed for y", "test": "5 tests pass"}


# --- validate_pr_meta (P1-P7) --------------------------------------------------

def _valid_body(issue_num=1):
    return "## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n\n## Plan reference\nnone\n\nCloses #1\n"


def test_validate_pr_meta_clean_title_and_body():
    assert gh_pr.validate_pr_meta(title="feat: add subtract()", body=_valid_body(), issue_num=1) == []


def test_validate_pr_meta_p1_hash_prefix():
    v = gh_pr.validate_pr_meta(title="#1 feat: add subtract()", body=_valid_body(), issue_num=1)
    assert "P1" in v


def test_validate_pr_meta_p2_not_conventional_commits():
    v = gh_pr.validate_pr_meta(title="add subtract()", body=_valid_body(), issue_num=1)
    assert "P2" in v


def test_validate_pr_meta_p3_trailing_period():
    v = gh_pr.validate_pr_meta(title="feat: add subtract().", body=_valid_body(), issue_num=1)
    assert "P3" in v


def test_validate_pr_meta_p4_missing_closes():
    body = "## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n"
    v = gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1)
    assert "P4" in v


def test_validate_pr_meta_p4_closes_the_wrong_issue():
    v = gh_pr.validate_pr_meta(title="feat: x", body=_valid_body(), issue_num=99)
    assert "P4" in v


def test_validate_pr_meta_p5_p6_p7_missing_sections():
    v = gh_pr.validate_pr_meta(title="feat: x", body="Closes #1\n", issue_num=1)
    assert {"P5", "P6", "P7"} <= set(v)


def test_validate_pr_meta_p8_missing_plan_reference():
    body = "Closes #1\n\n## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n"
    v = gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1)
    assert "P8" in v


def test_validate_pr_meta_p8_passes_with_a_none_plan_reference():
    """P8 only requires the header to exist -- a PR with no plan behind it
    writes `none` under it, same as a real plan name, and both pass."""
    assert gh_pr.validate_pr_meta(title="feat: x", body=_valid_body(), issue_num=1) == []


def test_validate_pr_meta_p9_closes_not_the_last_line():
    """`Closes #N` present and correct (P4 clean) is not enough -- P9 also
    requires it to be the LAST non-blank line, so the body reads as a
    description that ends by naming what it closes."""
    body = (
        "Closes #1\n\n## Changes\nx\n\n## Why we need this\ny\n\n"
        "## Test\nz\n\n## Plan reference\nnone\n"
    )
    v = gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1)
    assert "P9" in v
    assert "P4" not in v  # P4 (present, correct N) is satisfied independently of position


def test_validate_pr_meta_p9_passes_when_closes_is_last():
    body = _valid_body()
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1) == []


def test_validate_pr_meta_p9_trailing_blank_lines_after_closes_are_ignored():
    body = _valid_body() + "\n\n"
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1) == []


# --- create_issue / rename_branch_for_pr (mocked subprocess) ------------------

def test_create_issue_parses_the_issue_number(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, *, timeout=300):
        assert cmd[:3] == ["gh", "issue", "create"]
        return 0, "https://github.com/o/r/issues/42\n", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    num, reason = gh_pr.create_issue(tmp_path, title="t", body="b")
    assert num == 42


def test_create_issue_reports_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "boom"))
    num, reason = gh_pr.create_issue(tmp_path, title="t", body="b")
    assert num is None and "boom" in reason


def test_rename_branch_for_pr_builds_the_issue_slug(tmp_path, monkeypatch):
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    branch, reason = gh_pr.rename_branch_for_pr(tmp_path, issue_num=42, subject="Add Subtract()!")
    assert branch == "issue/42-add-subtract"
    assert calls == [["git", "branch", "-m", branch]]


# --- repair_pr ------------------------------------------------------------------

def test_repair_pr_succeeds_immediately_when_the_edit_is_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "", ""))
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert ok and "1 attempt" in reason


def test_repair_pr_gives_up_after_max_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "", ""))
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="not-conventional", body="", issue_num=1, max_attempts=2,
    )
    assert not ok and "2 repair attempt(s)" in reason


def test_repair_pr_reports_a_gh_edit_failure_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert not ok and "not authenticated" in reason


# --- find_duplicate_pr (DUP-WORKER guard) ----------------------------------------

def test_find_duplicate_pr_finds_an_exact_title_match(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        assert cmd[:3] == ["gh", "pr", "list"]
        return 0, '[{"number": 9, "title": "feat: add subtract()", "url": "https://gh/pr/9"}]', ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_ignores_a_non_matching_title(tmp_path, monkeypatch):
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, '[{"number": 9, "title": "fix: something else", "url": "https://gh/pr/9"}]', ""),
    )
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num is None and url is None


def test_find_duplicate_pr_no_open_prs(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "[]", ""))
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num is None and url is None


def test_find_duplicate_pr_returns_none_on_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num is None and url is None


def test_list_merged_pr_titles_maps_title_to_number_and_url(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        assert cmd[:3] == ["gh", "pr", "list"]
        assert "--state" in cmd and "merged" in cmd
        return 0, (
            '[{"number": 9, "title": "feat: add subtract()", "url": "https://gh/pr/9"},'
            ' {"number": 11, "title": "fix: rounding error", "url": "https://gh/pr/11"}]'
        ), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    titles = gh_pr.list_merged_pr_titles(tmp_path)
    assert titles == {
        "feat: add subtract()": (9, "https://gh/pr/9"),
        "fix: rounding error": (11, "https://gh/pr/11"),
    }


def test_list_merged_pr_titles_is_one_call_regardless_of_result_size(tmp_path, monkeypatch):
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        return 0, "[]", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    gh_pr.list_merged_pr_titles(tmp_path)
    assert len(calls) == 1


def test_list_merged_pr_titles_returns_empty_on_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    assert gh_pr.list_merged_pr_titles(tmp_path) == {}


def test_list_merged_pr_titles_returns_empty_on_malformed_json(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "not json", ""))
    assert gh_pr.list_merged_pr_titles(tmp_path) == {}


# --- run_gh_pr composition -------------------------------------------------------

def test_run_gh_pr_refuses_to_create_a_duplicate(tmp_path, monkeypatch):
    """worker.md's DUP-WORKER guard: a sibling already has this unit's
    exact title open -- do not create a second issue or PR."""
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, '[{"number": 9, "title": "feat: add subtract()", "url": "https://gh/pr/9"}]', ""
        pytest.fail(f"must not go any further -- duplicate found (call: {cmd})")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert result.duplicate is True
    assert result.pr_num == 9
    assert result.pr_url == "https://gh/pr/9"
    assert "duplicate" in result.reason




def _stub_shell(monkeypatch, *, issue_out="https://github.com/o/r/issues/42\n"):
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, issue_out, ""
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)


def test_run_gh_pr_creates_issue_renames_branch_and_creates_pr(tmp_path, monkeypatch):
    _stub_shell(monkeypatch)
    seen = {}

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        seen["title"] = title
        seen["head"] = head
        seen["base"] = base
        return "https://github.com/o/r/pull/7", "PR created"

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert result.pr_url == "https://github.com/o/r/pull/7"
    assert result.pr_num == 7
    assert result.issue_num == 42
    assert seen["head"] == "issue/42-add-subtract"
    assert seen["base"] == "main"
    assert seen["title"] == "feat: add subtract()"


def test_run_gh_pr_uses_the_llm_title_for_issue_pr_and_the_result(tmp_path, monkeypatch):
    """`generate_pr_summary()`'s own `TITLE:` line, when it parses cleanly,
    drives the issue title, the PR title, AND `GhPrResult.title` (which
    `final_phase.py` then reuses for the squash-merge commit) -- not the
    plan's deterministic `build_pr_title()` output."""
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    _stub_shell(monkeypatch)
    seen = {}

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        seen["pr_title"] = title
        return "https://github.com/o/r/pull/7", "PR created"

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)

    issue_titles = []
    real_shell_run = gh_pr._shell.run

    def _shell_with_issue_capture(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "create"]:
            issue_titles.append(cmd[cmd.index("--title") + 1])
        return real_shell_run(cmd, workdir, **kw)

    monkeypatch.setattr(gh_pr._shell, "run", _shell_with_issue_capture)

    def fake_run_role_fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None):
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            "TITLE: fix: correct the actual bug\nCHANGES: x\nWHY: y\nTEST: z", encoding="utf-8",
        )
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    resolved = {"dev": ResolvedModel("dev", "sonnet", "claude", "high", "default")}
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=resolved, rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
    )
    assert result.passed
    assert result.title == "fix: correct the actual bug"
    assert seen["pr_title"] == "fix: correct the actual bug"
    assert issue_titles == ["fix: correct the actual bug"]
    assert result.body_lines == ["x"]


def test_run_gh_pr_leaves_body_lines_none_without_a_summary(tmp_path, monkeypatch):
    """No `resolved`/`rundir` given -- `run_gh_pr()` never dispatches
    `generate_pr_summary()`, so `GhPrResult.body_lines` stays `None` rather
    than an empty list (the caller's cue there is nothing LLM-written to
    fold into the squash-merge body)."""
    _stub_shell(monkeypatch)
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"),
    )
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert result.body_lines is None


def test_run_gh_pr_reads_ci_full_from_repo_workdir_not_the_worktree(tmp_path, monkeypatch):
    """`ci: full:` is a repo-wide operator setting -- `.reasona/
    reasona.yaml` inside this unit's own worktree (`workdir` here) is only
    a synced COPY of the top-level repo's (`worktree._sync_reasona_
    config()`), not the source of truth. `repo_workdir`, when given, must
    be what actually gets read."""
    _stub_shell(monkeypatch)
    repo = tmp_path / "top-level-repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yaml").write_text("ci:\n  full: whatever\n")
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", lambda workdir, command, **kw: (False, "build failed"))

    result = gh_pr.run_gh_pr(workdir=tmp_path, repo_workdir=repo, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert "full CI failed" in result.reason


def test_run_gh_pr_refuses_to_create_a_pr_when_full_ci_fails(tmp_path, monkeypatch):
    """B-5: worker.md §4 -- a full CI failure blocks PR creation outright,
    never opening a PR whose accumulated commits do not build/test clean."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yaml").write_text("ci:\n  full: whatever\n")
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", lambda workdir, command, **kw: (False, "build failed"))

    create_pr_calls = []
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: create_pr_calls.append(1) or (None, "should not be called"))

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert "full CI failed" in result.reason
    assert create_pr_calls == []


def test_run_gh_pr_reuses_a_known_issue_on_resume(tmp_path, monkeypatch):
    from reasona import ledger

    ledger.mark_issue_created(tmp_path, "plan", "pr-1", 99)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "create"]:
            pytest.fail("must not create a second issue -- one is already known")
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan")
    assert result.issue_num == 99


def test_run_gh_pr_blocks_when_issue_creation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "gh: not authenticated"))
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert not result.passed
    assert "not authenticated" in result.reason


def test_run_gh_pr_repairs_a_violation_and_still_passes(tmp_path, monkeypatch):
    """The builder is deterministic and should not normally violate P1-P7,
    but if it ever does, repair_pr() should push a corrected version rather
    than failing the unit outright."""
    _stub_shell(monkeypatch)
    edits = []

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        return "https://github.com/o/r/pull/7", "PR created"

    def _fake_validate(*, title, body, issue_num):
        # First call (post-create) reports a violation; the repair_pr()
        # internal re-check (second call) reports clean.
        edits.append(1)
        return ["P4"] if len(edits) == 1 else []

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)
    monkeypatch.setattr(gh_pr, "validate_pr_meta", _fake_validate)

    def _fake_run_with_edit(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run_with_edit)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed


def test_run_gh_pr_repairs_a_broken_issue_body_and_still_passes(tmp_path, monkeypatch):
    """`build_issue_body()` is deterministic and should not normally violate
    I2-I4, but if `validate_issue_meta()` ever reports one (a `gh` mangling
    the body in flight, say), `repair_issue()` should push a corrected
    version rather than failing the unit outright -- the issue-body
    analogue of the PR-body repair test above. `validate_issue_meta()` is
    faked rather than `build_issue_body()`, matching that test's own
    reasoning: a genuinely wrong body can't be fixed by re-pushing the
    SAME wrong body, so this exercises the wiring (repair is attempted,
    and a repair that succeeds lets the unit pass), not content recovery."""
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/7", "PR created"))

    checks = []

    def _fake_validate(*, body):
        checks.append(1)
        return ["I2"] if len(checks) == 1 else []

    monkeypatch.setattr(gh_pr, "validate_issue_meta", _fake_validate)

    edits = []
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "edit"]:
            edits.append(1)
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert edits == [1]
    assert any(c[:3] == ["gh", "issue", "edit"] for c in calls)


def _unit():
    from reasona.plan_compile import PRUnit
    return PRUnit(index="2", title="rayon 워크스페이스 의존성을 추가", unit_type="deps",
                  section="## PR 2\n\n**Items**:\n- [ ] x")


def test_pr_body_section_order_and_closes_last():
    from reasona.gh_pr import build_pr_body
    body = build_pr_body(issue_num=1265, plan_name="49-plan-compile-scaling-plan",
                         unit=_unit(), summary={"changes": "c", "why": "w", "test": "t"})
    heads = [l for l in body.splitlines() if l.startswith("## ")]
    assert heads == ["## Changes", "## Why we need this", "## Test", "## Plan reference"]
    assert body.splitlines()[-1] == "Closes #1265"


def test_pr_body_plan_reference_names_no_path():
    from reasona.gh_pr import build_pr_body
    body = build_pr_body(issue_num=1, plan_name="49-plan-compile-scaling-plan",
                         unit=_unit(), summary=None)
    assert "plan `49-plan-compile-scaling-plan` -- PR 2" in body
    assert "docs/plans/" not in body


def test_pr_body_plan_reference_is_none_with_no_plan_name():
    """P8's own contract: a PR with no plan behind it writes `none` under
    `## Plan reference`, never a bare unit reference that would read as a
    plan citation with nothing actually named."""
    from reasona.gh_pr import build_pr_body
    body = build_pr_body(issue_num=1, plan_name=None, unit=_unit(), summary=None)
    assert "## Plan reference\n\nnone" in body


def test_issue_body_always_carries_all_three_sections():
    from reasona.gh_pr import build_issue_body, ISSUE_SECTIONS
    for summary in ({"changes": "c", "why": "w", "test": "t"}, None):
        body = build_issue_body(plan_name="p", unit=_unit(), summary=summary)
        heads = [l[3:] for l in body.splitlines() if l.startswith("## ")]
        assert heads == list(ISSUE_SECTIONS)


def test_issue_and_pr_describe_the_same_change():
    from reasona.gh_pr import build_issue_body, build_pr_body
    s = {"changes": "매트릭스로 갱신", "why": "선행 고정", "test": "make ci"}
    issue = build_issue_body(plan_name="p", unit=_unit(), summary=s)
    pr = build_pr_body(issue_num=9, plan_name="p", unit=_unit(), summary=s)
    for v in s.values():
        assert v in issue and v in pr


def test_issue_body_demotes_headings_in_injected_prose():
    """A plan unit's own `## PR <n>` heading must not become a sibling of the
    skeleton's sections."""
    from reasona.gh_pr import build_issue_body
    body = build_issue_body(plan_name="p", unit=_unit(), summary=None)
    lines = body.splitlines()
    assert [l for l in lines if l.startswith("## ")] == ["## 배경", "## 변경 사항", "## 검증"]
    assert "### PR 2" in lines


# --- validate_issue_meta (I2-I4) / repair_issue --------------------------------

def test_validate_issue_meta_clean_body():
    from reasona.gh_pr import build_issue_body
    body = build_issue_body(plan_name="p", unit=_unit(), summary=None)
    assert gh_pr.validate_issue_meta(body=body) == []


def test_validate_issue_meta_missing_sections():
    v = gh_pr.validate_issue_meta(body="## 배경\nx\n")
    assert {"I3", "I4"} <= set(v)
    assert "I2" not in v


def test_validate_issue_meta_all_missing():
    assert set(gh_pr.validate_issue_meta(body="nothing here")) == {"I2", "I3", "I4"}


def test_repair_issue_pushes_the_corrected_body(tmp_path, monkeypatch):
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "edit"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, body="## 배경\nx\n\n## 변경 사항\ny\n\n## 검증\nz\n")
    assert ok, reason
    assert calls[0][:3] == ["gh", "issue", "edit"]
    assert "42" in calls[0]


def test_repair_issue_reports_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "gh: not authenticated"))
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, body="## 배경\nx\n\n## 변경 사항\ny\n\n## 검증\nz\n")
    assert not ok
    assert "not authenticated" in reason


def test_issue_and_pr_carry_the_same_title():
    """One change gets one title. reasona already passes the sanitized PR
    title straight to `create_issue`; this pins it so a later edit cannot let
    the issue mint its own (dev-ralf /gh-pr `[ISSUE_TITLE]`)."""
    import inspect
    from reasona import gh_pr
    src = inspect.getsource(gh_pr.run_gh_pr)
    assert "issue_title = title" in src
