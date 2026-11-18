import json
import shutil
import subprocess
from pathlib import Path

import pytest

from reasona import cycles_log, pr_cycle, session_store
from reasona.agent import dispatch as agent_dispatch
from reasona.agent import warmup
from reasona.agent import worktree_guard
from reasona.cycle_gate import MAX_INCONCLUSIVE_ATTEMPTS, MAX_REVIEW_CYCLES, FixBudget
from reasona.finding_adapter import ReviewResult, RoleStatus, parse_text_contract
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import (
    RoleRunResult,
    _build_fix_prompt,
    _build_role_description,
    _current_unit_manifest,
    _is_docs_only,
    _manifest_changed,
    _manifest_fingerprint,
    _number_reviewer_elements,
    _recurrence_from_progress,
    _run_dev_fix,
    _session_index_for,
    _warmup_log_path_for,
    _warmup_targets,
    resolve_unit_session,
    run_pr_cycle,
    run_role,
    warm_unit_sessions,
)
from tests.conftest import write_result_log

_RESOLVED = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
    "review": ResolvedModel("review", "opus", "claude", "high", "default"),
    "bugbot": ResolvedModel("bugbot", "deepseek-v4-pro", "kilo", "high", "default"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "high", "default"),
    "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "default"),
    "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "default"),
}

# Every role on a REGISTERED provider (`kilo`, `_RESOLVED`'s own bugbot
# adapter, is not) -- used by tests that exercise `run_pr_cycle()`'s real
# (non-stubbed) `run_role_fn=run_role` path, where a dispatch's session
# resolution genuinely looks the adapter up in `reasona.agent.providers.
# registry`.
_RESOLVED_ALL_CLAUDE = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
    "review": ResolvedModel("review", "opus", "claude", "high", "default"),
    "bugbot": ResolvedModel("bugbot", "sonnet", "claude", "high", "default"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "high", "default"),
    "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "default"),
    "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "default"),
}

PASS_TEXT = "VERDICT: PASS\n"
MUST_FIX_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] src/a.rs:10 foo\n"
    "  || contract: c\n"
    "  || scenario: s\n"
    "  || fix: f\n"
    "\n"
    "VERDICT: FAIL\n"
)
MUST_FIX_WITH_ADVISORY_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] src/a.rs:10 foo\n"
    "  || contract: c\n"
    "  || scenario: s\n"
    "  || fix: f\n"
    "\n"
    "ADVISORY:\n"
    "- [MEDIUM] src/util.rs:88 parse_ttl -- boundary handling is missing\n"
    "\n"
    "VERDICT: FAIL\n"
)


def _stub_role_fn(*, script):
    """Returns a run_role_fn stand-in that pops pre-scripted ReviewResults
    per role in call order -- keeps tests independent of any real the former framework
    server (HTTP or otherwise).
    """
    calls = {"n": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        # The recurrence judge is not a scripted role: it reads no answer
        # here and falls back to exact keys, leaving every script entry to
        # the role it was written for.
        if role == pr_cycle.recurrence_judge.ROLE:
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        idx = calls["n"]
        calls["n"] += 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    return _fn


def test_clean_pass_no_fix_cycles(tmp_path, rust_dev_prompts):
    script = [parse_text_contract(PASS_TEXT), None, None]  # review, bugbot, compliance
    script[1] = parse_text_contract(PASS_TEXT)
    script[2] = parse_text_contract(PASS_TEXT)
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert result.review_cycles == 1
    assert result.scan_cycles == 1


def test_cycles_and_memory_land_in_repo_workdir_not_the_units_own_worktree(tmp_path, rust_dev_prompts):
    """The incident this closes: `orchestrate._process_unit()` calls
    `run_pr_cycle(workdir=<unit's own worktree>, ...)`, and that worktree
    is deleted outright by `worktree.remove_unit_worktree()` on a
    successful merge -- cycles.jsonl/`.reasona/memory/` written there are
    lost the moment that happens. `repo_workdir` (the TOP-LEVEL repo) is
    where they must actually land."""
    from reasona import cycles_log

    # `rust_dev_prompts` seeds prompts at `tmp_path/.reasona/prompts/`; the
    # top-level "repo" the log must land in is a genuinely separate
    # directory, standing in for the real top-level repo a unit's own
    # worktree is never the same directory as. Prompt resolution now reads
    # from `repo_workdir` too (this project's own fix for the "worktree's
    # .reasona is a synced copy, not the source of truth" bug) -- seed it
    # there as well, standing in for `worktree._sync_reasona_config()`'s
    # real copy running in the other direction (repo -> worktree).
    unit_worktree = tmp_path
    top_level_repo = tmp_path / "repo"
    top_level_repo.mkdir()
    shutil.copytree(rust_dev_prompts, top_level_repo / ".reasona" / "prompts" / "rust-dev")

    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    run_pr_cycle(
        workdir=unit_worktree, repo_workdir=top_level_repo,
        pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )

    assert not cycles_log.cycles_path(unit_worktree).exists()
    assert cycles_log.cycles_path(top_level_repo).is_file()
    assert len(cycles_log.read_records(top_level_repo)) > 0


def test_run_pr_cycle_resolves_prompts_from_repo_workdir_not_the_worktree(tmp_path, monkeypatch):
    """The bug this closes: `run_pr_cycle()` used to resolve every
    prompt (review, recheck, bugbot, compliance) and the `ci: fast:`
    command against `workdir` -- this unit's own worktree -- reading
    whatever `.reasona/reasona.yml`/`.reasona/prompts/`
    `worktree._sync_reasona_config()` had already copied there, instead of
    the top-level repo's own. Spies on `resolve_prompt` directly (no real
    prompt files needed) to prove every call now names `repo_workdir`."""
    import reasona.pr_cycle as pr_cycle_mod

    unit_worktree = tmp_path / "worktree"
    unit_worktree.mkdir()
    top_level_repo = tmp_path / "repo"
    top_level_repo.mkdir()

    seen_workdirs = []

    def _fake_resolve_prompt(role, *, profile, workdir):
        seen_workdirs.append(workdir)
        return f"{role} prompt\n"

    monkeypatch.setattr(pr_cycle_mod, "resolve_prompt", _fake_resolve_prompt)

    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    run_pr_cycle(
        workdir=unit_worktree, repo_workdir=top_level_repo,
        pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )

    assert seen_workdirs  # resolve_prompt was actually called at least once
    assert all(w == top_level_repo for w in seen_workdirs)
    assert unit_worktree not in seen_workdirs


def test_review_fix_required_then_passes(tmp_path, rust_dev_prompts):
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1: FIX_REQUIRED
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix (ignored, empty parse)
        parse_text_contract(PASS_TEXT),  # review c2: PASS
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PASS_TEXT),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert result.review_cycles == 2
    # role_results carries the fix dispatch too
    assert any(r.role == "backend" for r in result.role_results)


PR_BODY_MUST_FIX_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] PR body\n"
    "  || contract: the PR body must cite ## Plan reference\n"
    "  || scenario: a PR opened without it\n"
    "  || fix: add the section once the PR exists\n"
    "\n"
    "VERDICT: FAIL\n"
)


def test_a_pr_body_must_fix_never_blocks_review_no_pr_exists_yet(tmp_path, rust_dev_prompts):
    """The 61-dev report: a reviewer that read the target repo's own
    PR-body convention filed a MUST_FIX about `## Plan reference` while
    `run_pr_cycle()` was still in its review stage -- before `ship_plan.py`
    ever creates this unit's PR. dev had no PR to fix, reported
    `not fixed: PR_BODY`, and the cycle was misread as a no-op failure.
    Demoted before the gate ever sees it: no dev fix dispatch at all."""
    script = [
        parse_text_contract(PR_BODY_MUST_FIX_TEXT),  # review c1: would have been FIX_REQUIRED
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PASS_TEXT),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert result.review_cycles == 1
    assert not any(r.role == "backend" for r in result.role_results)  # no dev fix dispatched


def test_a_scan_finding_on_an_open_prs_body_section_never_blocks_the_scan(tmp_path, rust_dev_prompts):
    """project-c plan 017 PR 7: a re-run unit whose PR #794 is already
    open. compliance filed `<url> Test` -- a section of the body -- dev could
    not edit the body mid-cycle, so the fix made no commit and the scan
    blocked. Demoted before the gate: no dev fix dispatch at all."""
    pr_url = "https://example.invalid/org/scanners/pull/794"
    script = [
        parse_text_contract(PASS_TEXT),  # review c1
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PR_BODY_MUST_FIX_TEXT.replace("PR body", f"{pr_url} Test")),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 7", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script), open_pr_url=pr_url,
    )
    assert result.verdict == "PASS"
    assert not any(r.role == "backend" for r in result.role_results)


def test_without_an_open_pr_a_url_filed_scan_finding_still_blocks(tmp_path, rust_dev_prompts):
    pr_url = "https://example.invalid/org/scanners/pull/794"
    script = [
        parse_text_contract(PASS_TEXT),  # review c1
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PR_BODY_MUST_FIX_TEXT.replace("PR body", f"{pr_url} Test")),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 7", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert any(r.role == "backend" for r in result.role_results)


def _git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args],
        cwd=str(repo), check=True, capture_output=True,
    )


def test_a_dangling_doc_reference_blocks_review_as_a_safety_net(tmp_path, rust_dev_prompts):
    """The 61-dev report (project-e plan 60 PR 6): a unit moved a section out of
    `docs/deployment.md` while `config.yaml`'s own comment still pointed at
    it, undeclared in the unit's `files:` -- undetected until the final
    check deadlocked with no new commit possible. `refine-plan`'s own
    ADVISORY pass (`plan.doc_move_check.check()`) is the prevention; this
    is the safety net for whatever it missed, BLOCKING at review time on
    the same detector, scoped to what THIS unit's own diff (base -> HEAD)
    actually touched."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## Boot config\n\nold content\n")
    (tmp_path / "config.yaml").write_text("# see docs/deployment.md#boot-config\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n")
    _git(tmp_path, "commit", "-aqm", "move the section out")

    calls = {"n": 0}
    script = [
        parse_text_contract(PASS_TEXT),  # review c1 -- would otherwise PASS
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),  # review c2
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PASS_TEXT),  # compliance
    ]

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if role == "backend":
            # The dev's own real fix: repoint the reference so it no
            # longer names the moved doc's path -- a stub script entry
            # alone cannot clear the synthetic finding, since it is
            # computed fresh from the live diff every cycle, not parsed
            # from the dev's own RESULT text.
            (Path(workdir) / "config.yaml").write_text("# see docs/index.md instead\n")
            _git(workdir, "commit", "-aqm", "repoint the reference")
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
        files=["docs/deployment.md"], base_branch="base",
    )

    assert result.verdict == "PASS"
    assert result.review_cycles == 2  # cycle 1's synthetic finding forced a fix dispatch
    assert any(r.role == "backend" for r in result.role_results)


def test_a_doc_move_finding_carries_its_message_into_the_fix_prompt(tmp_path, rust_dev_prompts):
    """`role_prompt._render_findings()` renders `Finding.note`, never
    `Finding.raw` -- a doc-move Finding built with only `raw=h` set
    (as this one originally was) reaches dev as a bare `- [MEDIUM]
    docs/deployment.md` with no contract, scenario, fix, or note at all.
    Several real dev declines across the project-d/62-dev reports read
    exactly like a model reacting to that empty shape ("empty finding (no
    contract/scenario/fix); nothing actionable without inventing an
    issue") -- `check_unit()`'s own message, the one actual explanation of
    what is wrong, was computed and then never handed to dev at all."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## Boot config\n\nold content\n")
    (tmp_path / "config.yaml").write_text("# see docs/deployment.md#boot-config\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n")
    _git(tmp_path, "commit", "-aqm", "move the section out")

    prompts: list[str] = []
    script = [parse_text_contract(PASS_TEXT), ReviewResult(role_status=RoleStatus.COMPLETE),
              parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    calls = {"n": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if role == "backend":
            prompts.append(prompt)
            (Path(workdir) / "config.yaml").write_text("# see docs/index.md instead\n")
            _git(workdir, "commit", "-aqm", "repoint the reference")
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
        files=["docs/deployment.md"], base_branch="base",
    )

    assert len(prompts) == 1
    assert "docs/deployment.md" in prompts[0]
    assert "config.yaml:1: # see docs/deployment.md#boot-config" in prompts[0]  # the dangling line itself


def _doc_move_unit(tmp_path, referencing: str):
    """A unit that removed `## 2.1 Ports` from `docs/deployment.md` while
    `config.yaml`, outside its files:, holds `referencing`."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## 1.1 Build\nkeep\n\n## 2.1 Ports\nold\n")
    (tmp_path / "config.yaml").write_text(referencing)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## 1.1 Build\nkeep\n")
    _git(tmp_path, "commit", "-aqm", "move the ports section out")


def _run_doc_move_unit(tmp_path, prompts):
    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "reviewer":
            prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    return run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, files=["docs/deployment.md"], base_branch="base",
    )


@pytest.mark.parametrize("referencing", [
    # project-e plan 63 PR 17: another doc's section number on the same line.
    "# `docs/glossary.md` §4.25 and `docs/deployment.md` §1.1\n",
    # Measured on project-e plans 62-1 and 63: a section gone before the PR began.
    "# see docs/deployment.md §9.6\n",
])
def test_no_doc_move_finding_for_a_line_this_diff_did_not_break(tmp_path, rust_dev_prompts, referencing):
    _doc_move_unit(tmp_path, referencing)

    result = _run_doc_move_unit(tmp_path, [])

    assert result.verdict == "PASS"
    assert result.review_cycles == 1


def test_a_stale_reference_is_recorded_for_the_plan_report(tmp_path, rust_dev_prompts):
    from reasona import ledger

    _doc_move_unit(tmp_path, "# see docs/deployment.md §9.6\n")

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan", stage_name="pr-1",
        files=["docs/deployment.md"], base_branch="base",
    )

    assert ledger.read_stale_references(tmp_path, "plan", "pr-1") == {
        "docs/deployment.md": ["config.yaml:1: # see docs/deployment.md §9.6  [gone: §9.6]"],
    }


def test_a_path_only_reference_to_a_doc_a_heading_left_goes_to_the_reviewers(tmp_path, rust_dev_prompts):
    """project-e plan 60 PR 6: `the procedure docs/deployment.md` named no target
    to check. The reviewers are shown it and asked; no finding is raised."""
    _doc_move_unit(tmp_path, "# the procedure docs/deployment.md\n")
    prompts: list[str] = []

    result = _run_doc_move_unit(tmp_path, prompts)

    assert result.verdict == "PASS"
    assert "config.yaml:1: # the procedure docs/deployment.md" in prompts[0]
    assert "name the doc by path alone" in prompts[0]


def test_no_reviewer_note_when_every_reference_names_a_target(tmp_path, rust_dev_prompts):
    _doc_move_unit(tmp_path, "# see docs/deployment.md#11-build\n")
    prompts: list[str] = []

    _run_doc_move_unit(tmp_path, prompts)

    assert "name the doc by path alone" not in prompts[0]
    assert "deleted or renamed" not in prompts[0]


def _deleted_doc_unit(tmp_path, referencing: str, *, renamed_to: str | None = None):
    """A unit that deleted `docs/deployment.md`, or renamed it to
    `renamed_to`, while `config.yaml`, outside its files:, holds
    `referencing`."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## 2.1 Ports\nold\n")
    (tmp_path / "config.yaml").write_text(referencing)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    if renamed_to:
        (tmp_path / renamed_to).parent.mkdir(parents=True, exist_ok=True)
        _git(tmp_path, "mv", "docs/deployment.md", renamed_to)
    else:
        _git(tmp_path, "rm", "-q", "docs/deployment.md")
    _git(tmp_path, "commit", "-qm", "retire the doc")


def _run_unit_with_files(tmp_path, prompts, files):
    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "reviewer":
            prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    return run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, files=files, base_branch="base",
    )


def test_a_deleted_docs_remaining_citation_goes_to_the_reviewers(tmp_path, rust_dev_prompts):
    """project-e plan 66: 19 lines citing a deleted doc were reported nowhere. The
    reviewers are shown them and asked; no finding is raised, so a record
    citing the old path blocks nothing."""
    _deleted_doc_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    prompts: list[str] = []

    result = _run_unit_with_files(tmp_path, prompts, ["docs/deployment.md"])

    assert result.verdict == "PASS"
    assert result.review_cycles == 1
    assert "config.yaml:1: # see docs/deployment.md §2.1  [gone: docs/deployment.md]" in prompts[0]
    assert "deleted or renamed" in prompts[0]


def test_a_renamed_docs_old_path_citation_goes_to_the_reviewers(tmp_path, rust_dev_prompts):
    _deleted_doc_unit(tmp_path, "# see docs/deployment.md\n", renamed_to="docs/ops/deployment.md")
    prompts: list[str] = []

    _run_unit_with_files(tmp_path, prompts, ["docs/deployment.md", "docs/ops/deployment.md"])

    assert "config.yaml:1: # see docs/deployment.md  [gone: docs/deployment.md]" in prompts[0]


def test_no_doc_move_finding_when_the_edit_only_adds_content(tmp_path, rust_dev_prompts):
    """62-dev report (project-e plan 62 PR 8, 2026-09-22): a unit only appended a
    row to a table already referenced-by-path from 336 files repo-wide (no
    line removed, nothing moved) and still hit the same synthetic MUST_FIX
    every cycle, un-fixable since there was nothing to change -- dev
    correctly declined it with a reason every cycle, but the finding is
    regenerated from the live diff, not from reviewer judgment, so no
    account-based reconfirmation can ever clear it. An external path
    reference can only go dangling when content actually leaves the doc;
    a pure addition leaves every existing line (and therefore every anchor
    an external file might reference) exactly where it was."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\nold content\n")
    (tmp_path / "config.yaml").write_text("# see docs/deployment.md\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\nold content\n\nmore content\n")
    _git(tmp_path, "commit", "-aqm", "append a row, nothing removed")

    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
        files=["docs/deployment.md"], base_branch="base",
    )

    assert result.verdict == "PASS"
    assert result.review_cycles == 1  # no synthetic finding -- nothing was removed


def test_no_doc_move_finding_when_references_name_only_the_path(tmp_path, rust_dev_prompts):
    """62-1-dev, project-e plan 62-1 PR 2 (2026-09-24): the unit removed lines
    from a doc that nine files named by path, none of them pointing at a
    section it removed. Both reviewers passed; the finding alone failed
    the unit at review cycle 6. A path-only reference cannot dangle while
    the doc exists."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## Boot config\n\nold content\n")
    (tmp_path / "config.yaml").write_text("# see docs/deployment.md\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## Boot config\n\nnew content\n")
    _git(tmp_path, "commit", "-aqm", "reword in place")

    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
        files=["docs/deployment.md"], base_branch="base",
    )

    assert result.verdict == "PASS"
    assert result.review_cycles == 1


def test_no_doc_move_finding_when_the_referencer_is_already_declared(tmp_path, rust_dev_prompts):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n\n## Boot config\n\nold content\n")
    (tmp_path / "config.yaml").write_text("# see docs/deployment.md#boot-config\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "docs" / "deployment.md").write_text("# Deployment\n")
    _git(tmp_path, "commit", "-aqm", "move the section out")

    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
        files=["docs/deployment.md", "config.yaml"], base_branch="base",
    )

    assert result.verdict == "PASS"
    assert result.review_cycles == 1


_HANDOVER_PLAN = """---
plan: p
index_family: arabic
pr_units:
  - index: 1
    title: "Split the deployment doc"
    type: docs
    depends_on: []
    files: [docs/deployment.md]
  - index: 2
    title: "Repoint the config comments"
    type: chore
    depends_on: [1]
    files: [config.yaml]
---

## PR 1: Split the deployment doc

**Items**:
- [ ] move the ports section out of docs/deployment.md

**Design / cross-PR notes**: PR 2 repoints the comments.

**Tests (positive + negative)**: tests

**Rollback**: revert

## PR 2: Repoint the config comments

**Items**:
- [ ] repoint the comments

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""


def _handover_unit(tmp_path, referencing: str):
    """`_doc_move_unit()` with a plan whose PR 2 depends_on PR 1 and
    declares `config.yaml`."""
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "p.md").write_text(_HANDOVER_PLAN)
    _doc_move_unit(tmp_path, referencing)


def _run_plan_unit(tmp_path, index, files, run_role_fn):
    return run_pr_cycle(
        workdir=tmp_path, pr_title=f"PR {index}", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=run_role_fn, files=files, base_branch="base",
        plan_name="p", stage_name=f"pr-{index}", pr_index=index,
        plan_path=str(tmp_path / "docs" / "plans" / "p.md"),
    )


def test_a_line_a_later_dependent_unit_declares_is_handed_to_it(tmp_path, rust_dev_prompts):
    """project-e plan 64 PR 19: the plan left the source comments pointing at the
    split sections to PR 41-43, which depend on it. Raised here, the unit
    failed with both reviewers passing."""
    from reasona import ledger

    _handover_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    prompts: list[str] = []

    result = _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder(prompts))

    assert result.verdict == "PASS"
    assert result.review_cycles == 1
    assert ledger.read_handed_references(tmp_path, "p", "pr-1") == {"2": {"docs/deployment.md": {
        "broken": ["config.yaml:1: # see docs/deployment.md §2.1  [gone: §2.1]"], "prose": [], "gone": ["§2.1"],
    }}}


def test_a_later_units_files_widened_on_this_branch_take_no_handover(tmp_path, rust_dev_prompts):
    """project-e plan 64 PR 16: its dev added a file to PR 41's files: on its own
    branch, which handed PR 41 a line the plan on main never gave it. Only
    the base's plan names what a later unit takes."""
    from reasona import ledger

    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_HANDOVER_PLAN.replace("files: [config.yaml]", "files: [other.yaml]"))
    _doc_move_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    plan.write_text(_HANDOVER_PLAN)
    _git(tmp_path, "commit", "-aqm", "widen PR 2's files")

    result = _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder([]))

    assert result.review_cycles > 1  # the line stays this unit's MUST_FIX
    assert ledger.read_handed_references(tmp_path, "p", "pr-1") == {}


_KEEPS_2_1 = '    kept_references:\n      config.yaml: ["§2.1"]\n'


def _kept_plan(plan_text: str) -> str:
    """`_HANDOVER_PLAN` with PR 1 keeping `config.yaml`'s `§2.1` line and
    PR 2 declaring another file, so the line is PR 1's alone."""
    return plan_text.replace("files: [config.yaml]", "files: [other.yaml]").replace(
        "    files: [docs/deployment.md]\n", "    files: [docs/deployment.md]\n" + _KEEPS_2_1,
    )


def test_a_line_the_base_plan_keeps_as_a_record_raises_nothing(tmp_path, rust_dev_prompts):
    """project-e plan 64 PR 20: two backlog lines cited the removed sections as a
    defect's evidence and a move's history. Dev declined them and both
    reviewers agreed; the synthetic MUST_FIX alone failed the unit."""
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_kept_plan(_HANDOVER_PLAN))
    _doc_move_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    prompts: list[str] = []

    result = _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder(prompts))

    assert result.review_cycles == 1
    assert "config.yaml:1: # see docs/deployment.md §2.1  [gone: §2.1]" in prompts[0]
    assert "kept_references" in prompts[0]


def test_a_keep_declared_only_on_this_branch_keeps_nothing(tmp_path, rust_dev_prompts):
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_kept_plan(_HANDOVER_PLAN).replace(_KEEPS_2_1, ""))
    _doc_move_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    plan.write_text(_kept_plan(_HANDOVER_PLAN))
    _git(tmp_path, "commit", "-aqm", "keep the line")

    result = _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder([]))

    assert result.review_cycles > 1


def test_a_handed_path_only_line_is_not_shown_to_this_units_reviewers(tmp_path, rust_dev_prompts):
    _handover_unit(tmp_path, "# the procedure docs/deployment.md\n")
    prompts: list[str] = []

    _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder(prompts))

    assert "config.yaml:1" not in prompts[0]


def test_this_units_reviewers_are_told_which_unit_takes_its_handed_files(tmp_path, rust_dev_prompts):
    """project-e plan 64 PR 16: one reviewer read the plan's assignment of the
    source comments to PR 41-43 and passed; the other, never shown it,
    raised 47 of them."""
    _handover_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    prompts: list[str] = []

    _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder(prompts))

    assert "- `config.yaml` -> PR 2" in prompts[0]


def test_no_assignment_note_when_no_later_unit_declares_the_file(tmp_path, rust_dev_prompts):
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_HANDOVER_PLAN.replace("files: [config.yaml]", "files: [other.yaml]"))
    _doc_move_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    prompts: list[str] = []

    _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _prompt_recorder(prompts))

    assert "-> PR" not in prompts[0]


def _received_handover(tmp_path, referencing: str, *, broken=(), prose=(), gone=()):
    """The tree PR 2 sees after PR 1 removed `## 2.1 Ports` and handed it
    these lines."""
    from reasona import ledger

    _handover_unit(tmp_path, referencing)
    _git(tmp_path, "branch", "-f", "base")
    ledger.save_handed_references(tmp_path, "p", "pr-1", {"2": {"docs/deployment.md": {
        "broken": list(broken), "prose": list(prose), "gone": list(gone),
    }}})


def test_a_handed_line_still_dangling_blocks_the_unit_it_was_handed_to(tmp_path, rust_dev_prompts):
    _received_handover(tmp_path, "# see docs/deployment.md §2.1\n",
                       broken=["config.yaml:1: # see docs/deployment.md §2.1  [gone: §2.1]"], gone=["§2.1"])
    dev_prompts: list[str] = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            dev_prompts.append(prompt)
            (Path(workdir) / "config.yaml").write_text("# see docs/deployment.md §1.1\n")
            _git(workdir, "commit", "-aqm", "repoint the reference")
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    result = _run_plan_unit(tmp_path, "2", ["config.yaml"], _fn)

    assert result.verdict == "PASS"
    assert result.review_cycles == 2
    assert "config.yaml:1: # see docs/deployment.md §2.1  [gone: §2.1]" in dev_prompts[0]


def test_a_handed_line_already_repointed_raises_nothing(tmp_path, rust_dev_prompts):
    _received_handover(tmp_path, "# see docs/deployment.md §1.1\n",
                       broken=["config.yaml:1: # see docs/deployment.md §2.1  [gone: §2.1]"], gone=["§2.1"])

    result = _run_plan_unit(tmp_path, "2", ["config.yaml"], _prompt_recorder([]))

    assert result.verdict == "PASS"
    assert result.review_cycles == 1


def test_a_handed_path_only_line_goes_to_the_receiving_units_reviewers(tmp_path, rust_dev_prompts):
    _received_handover(tmp_path, "# the procedure docs/deployment.md\n",
                       prose=["config.yaml:1: # the procedure docs/deployment.md"])
    prompts: list[str] = []

    result = _run_plan_unit(tmp_path, "2", ["config.yaml"], _prompt_recorder(prompts))

    assert result.verdict == "PASS"
    assert "config.yaml:1: # the procedure docs/deployment.md" in prompts[0]
    assert "PR 1" in prompts[0]


def _prompt_recorder(prompts: list[str]):
    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "reviewer":
            prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    return _fn


def test_a_fix_that_amends_an_existing_commit_is_recommitted_on_top(tmp_path, rust_dev_prompts):
    """project-d pr-20: the rule against rewriting existing commits was
    prompt text only, and a fix's amend surfaced at the pre-merge push."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.rs").write_text("fn a() {}\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "unit work")
    start = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True,
                           text=True, check=True).stdout.strip()
    calls = {"n": 0}
    script = [parse_text_contract(MUST_FIX_TEXT), None, parse_text_contract(PASS_TEXT)]

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if role == "backend":
            (Path(workdir) / "a.rs").write_text("fn a() { fixed() }\n")
            _git(workdir, "commit", "-qa", "--amend", "-m", "unit work, reworded")
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        result = script[idx] if idx < len(script) and script[idx] else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "PASS", result.reason
    parent = subprocess.run(["git", "rev-parse", "HEAD^"], cwd=tmp_path, capture_output=True,
                            text=True, check=True).stdout.strip()
    assert parent == start
    assert (tmp_path / "a.rs").read_text() == "fn a() { fixed() }\n"


def test_review_and_scan_cycles_report_progress_via_console(tmp_path, rust_dev_prompts, monkeypatch):
    """The blind window this closes: `console.report()` carried nothing for
    the review/scan loops' own cycle boundaries -- the same gap
    `final_phase.py`'s `final_audit` loop had until 0.1.35, but never
    applied to the stage that usually runs the MOST cycles of all."""
    from reasona import console

    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1: FIX_REQUIRED
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),  # review c2: PASS
        parse_text_contract(MUST_FIX_TEXT),  # bugbot c1: FIX_REQUIRED
        parse_text_contract(PASS_TEXT),  # compliance c1: PASS
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),  # bugbot c2: PASS
        parse_text_contract(PASS_TEXT),  # compliance c2: PASS
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    msgs = [m for _, m in reports]
    assert any("review: dispatching cycle 1" in m for m in msgs)
    assert any("review cycle 1: 1 MUST_FIX found, dispatching fix" in m for m in msgs)
    assert any("review: clean after cycle 2" in m for m in msgs)
    assert any("scan: dispatching cycle 1" in m for m in msgs)
    assert any("scan cycle 1:" in m and "MUST_FIX found, dispatching fix" in m for m in msgs)
    assert any("scan: clean after cycle 2" in m for m in msgs)


def test_a_review_fix_and_a_scan_fix_at_the_same_cycle_never_collide(tmp_path, rust_dev_prompts):
    """Call-site regression for the `_run_dev_fix()` call the scan loop
    makes (reasona/pr_cycle.py, the `merged.must_fix` dispatch): before
    this fix it left `phase` at the function's own `"main"` default, the
    same phase the review loop's fix dispatch (reasona/pr_cycle.py,
    the `pending_confirm` dispatch) already carries -- so cycle 1 of a
    review fix and cycle 1 of a scan fix named identically and
    `run_artifacts.rotate()` read the review fix as an earlier generation
    of the scan fix. `tests/test_run_artifacts.py`'s own collision tests
    build `DispatchDescriptor` by hand and so cannot see a call site that
    simply omits the field -- this drives the real `run_pr_cycle()` loops
    instead and reads the `phase` each dev-fix dispatch actually received.
    """
    seen_phases: list[str] = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None,
            phase="main", **_):
        if role == "backend":
            seen_phases.append(phase)
            return RoleRunResult(role=role, cycle=cycle,
                                  review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                  raw_output_path=Path("/dev/null"))
        text = {
            0: MUST_FIX_TEXT,  # review c1: FIX_REQUIRED
            1: PASS_TEXT,  # review c2: PASS
            2: MUST_FIX_TEXT,  # bugbot c1: FIX_REQUIRED
            3: PASS_TEXT,  # compliance c1: PASS
            4: PASS_TEXT,  # bugbot c2: PASS
            5: PASS_TEXT,  # compliance c2: PASS
        }[fn.calls]
        fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                              raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    assert seen_phases == ["main", "bugbot"]  # review's fix, then scan's -- never the same phase


def test_stop_requested_mid_review_stops_before_the_next_cycle(tmp_path, rust_dev_prompts):
    """A stop requested WHILE cycle 1's own dispatch is running (here, as a
    side effect of the fake `run_role_fn`, standing in for `reasona
    stop` issued mid-dispatch) still lets that cycle's own dev fix land --
    it only suppresses the NEXT cycle's dispatch, checked at the same
    point `dev_limits` is re-resolved."""
    from reasona import ledger

    calls = {"n": 0}
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1: FIX_REQUIRED
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),  # review c2 -- must never be reached
    ]

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if idx == 0:
            ledger.request_stop(tmp_path, "plan", reason="pausing")
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan",
    )

    assert result.verdict == "STOPPED"
    assert result.stage == "review"
    assert result.review_cycles == 1
    assert calls["n"] == 2  # review c1 + its dev fix only -- review c2 never dispatched
    # No longer cleared here -- `orchestrate.run_plan()` is the one place
    # that clears it now, once every unit in the run has settled, so it
    # stays visible to any other in-flight or not-yet-ready unit that
    # still needs to see it this run.
    assert ledger.stop_requested(tmp_path, "plan") is not None


def test_stop_requested_mid_scan_stops_before_the_next_cycle(tmp_path, rust_dev_prompts):
    """Same check, scan stage: review passes clean (1 cycle), scan's own
    bugbot+compliance batch finds a MUST_FIX on cycle 1, and a stop
    requested during that batch's own dev fix must be honored before scan
    cycle 2 -- never before review, which already finished."""
    from reasona import ledger

    calls = {"n": 0}
    script = [
        parse_text_contract(PASS_TEXT),  # review c1: PASS
        parse_text_contract(MUST_FIX_TEXT),  # bugbot c1: FIX_REQUIRED
        parse_text_contract(PASS_TEXT),  # compliance c1: PASS
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),  # bugbot c2 -- must never be reached
    ]

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if idx == 2:  # right after compliance c1 -- scan cycle 1 is now FIX_REQUIRED
            ledger.request_stop(tmp_path, "plan", reason="pausing")
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan",
    )

    assert result.verdict == "STOPPED"
    assert result.stage == "scan"
    assert result.review_cycles == 1
    assert result.scan_cycles == 1
    assert calls["n"] == 4  # review c1 + scan c1's bugbot/compliance/fix only


def test_a_drain_request_does_not_stop_an_in_flight_review(tmp_path, rust_dev_prompts):
    """`stop --drain` keeps new units from starting; the unit already in
    its review loop runs on to its verdict."""
    from reasona import ledger

    calls = {"n": 0}
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1: FIX_REQUIRED
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
    ]

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if idx == 0:
            ledger.request_stop(tmp_path, "plan", mode=ledger.StopMode.DRAIN)
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan",
    )

    assert result.verdict != "STOPPED"
    assert result.review_cycles >= 2


def test_review_budget_exhausted_fails(tmp_path, rust_dev_prompts):
    # Same finding key every cycle -> RecurrenceTracker escalates up to
    # MAX_ESCALATIONS times then FAILs, inside MAX_REVIEW_CYCLES so budget
    # itself isn't the limiter here -- this exercises the ESCALATE -> FAIL
    # path. The script also feeds each cycle's dev fix, so it is sized from
    # the cap rather than from a count that only held for one default.
    script = [parse_text_contract(MUST_FIX_TEXT) for _ in range(3 * MAX_REVIEW_CYCLES)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "FAIL"
    assert result.stage == "review"


def _must_fix_text(n: int) -> str:
    # A DIFFERENT finding key each cycle (unique symbol) so
    # RecurrenceTracker never sees a repeat -- isolates the plain
    # budget-exhaustion exit from the escalation path the test above
    # already covers.
    return (
        "MUST_FIX:\n"
        f"- [HIGH] src/a.rs:{n} distinct_finding_{n}\n"
        "  || contract: c\n"
        "  || scenario: s\n"
        "  || fix: f\n"
        "\n"
        "VERDICT: FAIL\n"
    )


def test_dev_limits_edited_mid_run_take_effect_on_the_very_next_cycle(tmp_path, rust_dev_prompts):
    """The whole point of `config_file.resolve_dev_limits()` being called
    fresh at the top of every review cycle (`pr_cycle.py`'s loop), rather
    than resolved once and cached: an operator editing `run_plan:` in
    `.reasona/reasona.yml` partway through an in-progress run must change
    the very next cycle's decision, not require a process restart. Proven
    here by writing the config file DURING cycle 1's own review dispatch
    (a live edit, not a pre-set one) and observing cycle 3 fail on the
    lowered cap instead of running to the default MAX_REVIEW_CYCLES (8)."""
    reasona_dir = tmp_path / ".reasona"
    reasona_dir.mkdir(parents=True, exist_ok=True)
    calls = {"n": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        if idx == 0:
            # Live-edit the project config from INSIDE cycle 1's review
            # dispatch -- `pr_cycle.py` already captured cycle 1's own
            # `dev_limits` before this call started, so this can only be
            # observed starting cycle 2.
            (reasona_dir / "reasona.yml").write_text("run_plan:\n  review_cycles: 2\n")
            result = parse_text_contract(_must_fix_text(0))
        elif role == "backend":
            result = parse_text_contract(PASS_TEXT)  # dev-fix dispatches -- content unused
        else:
            result = parse_text_contract(_must_fix_text(idx))
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )
    assert result.verdict == "FAIL"
    assert result.stage == "review"
    assert result.review_cycles == 3  # cycle 3 is the first to see the lowered cap
    assert "budget exhausted" in result.reason


def test_resolve_models_fn_edited_mid_run_takes_effect_on_the_very_next_cycle(tmp_path, rust_dev_prompts):
    """Mirrors `test_dev_limits_edited_mid_run_take_effect_...` above, for
    `dev-models:` instead of `run_plan:`. `resolve_models_fn`, when
    given, is called fresh at the top of every review cycle -- captured
    BEFORE the dispatches that cycle makes, so a change made from inside
    cycle 1's own review dispatch can only be observed starting cycle 2.
    `run_role_fn` here is a bare stub (no real `resolve_unit_session()`
    involved), so this only proves the DISPATCHED model switches --
    session-mismatch handling on a real switch is already covered by
    `tests/agent/test_dispatch.py::test_resolve_session_warms_fresh_when_
    the_stored_entry_is_a_different_tool` / `..._different_model`."""
    switch = {"flip": False}
    dispatched_dev_models: list[str] = []

    def _resolve_models():
        if not switch["flip"]:
            return _RESOLVED
        swapped = dict(_RESOLVED)
        swapped["dev"] = ResolvedModel("dev", "opus", "claude", "high", "runtime")
        return swapped

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            dispatched_dev_models.append(model.model)
        if role != "backend":
            switch["flip"] = True  # flip right after cycle 1's own review dispatch
            result = parse_text_contract(_must_fix_text(cycle))
        else:
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, resolve_models_fn=_resolve_models,
        carried_budget=FixBudget(review_cycles=6),  # stop after 2 more review cycles
    )
    assert dispatched_dev_models[0] == "sonnet"  # cycle 1's dev-fix -- pre-switch
    assert dispatched_dev_models[1] == "opus"    # cycle 2's dev-fix -- switched mid-run
    assert result.stage == "review"


def test_review_cycle_folds_advisory_findings_into_the_dev_fix_prompt(tmp_path, rust_dev_prompts):
    """ADVISORY findings used to vanish entirely once review returned --
    never shown to dev, only their COUNT ever reaching a log. Folded into
    the fix dispatch as an optional ask, same as `plan/roles.py`'s
    `non_blocking_block` already does for the refine-plan pipeline."""
    seen_prompts: list[str] = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            seen_prompts.append(prompt)
            result = parse_text_contract(PASS_TEXT)
        else:
            result = parse_text_contract(MUST_FIX_WITH_ADVISORY_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
        carried_budget=FixBudget(review_cycles=7),  # stop after 1 dev-fix dispatch
    )
    assert seen_prompts
    assert "ADVISORY" in seen_prompts[0]
    assert "src/util.rs" in seen_prompts[0]
    assert "boundary handling is missing" in seen_prompts[0]


def test_dev_fix_reports_live_when_a_must_fix_not_fixed_line_has_no_reason(tmp_path, monkeypatch):
    """The bug this closes: a MUST_FIX `not fixed:` line missing its own
    `-- <why>` was only ever visible in `cycles-report`'s offline
    analytics, long after a run finished -- never during the run itself,
    even though `fix_account.summarize()` already computed `reason_missing`
    on every dispatch. Surfaced live via `console.report()` now, at zero
    cost (never gates -- the next review/scan cycle re-verifies the actual
    code regardless of what dev claimed)."""
    from reasona import console

    findings = parse_text_contract(MUST_FIX_TEXT).must_fix
    raw_output_path = tmp_path / "backend-c1.raw.txt"
    raw_output_path.write_text("- not fixed: src/a.rs\n\nRESULT\nVERDICT: PASS\n")
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                              raw_output_path=raw_output_path)

    _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=findings, dev_model=_RESOLVED["dev"],
        escalated_model=None, rundir=tmp_path / "run", cycle=1, run_role_fn=_fn,
    )

    assert any("reason_missing" not in msg and "-- <why>" in msg for _, msg in reports)


def test_fix_prompt_flags_a_finding_that_survived_devs_own_prior_fix():
    """Real incident (a peer session, target-repo plan 52 PR 6): a
    HIGH finding survived 5 review cycles and 2 escalations -- dev's own
    account claimed `fixed:` every time (a new negative test added each
    round), but the test never actually exercised the code path the
    finding named, so nothing the reviewer could re-verify ever changed.
    `recurring_keys` (`cycle_gate.GateDecision.evidence["recurring_keys"]`)
    is the SAME finding key surviving an earlier fix -- a stronger signal
    than `prior_context`'s location match -- and must land a directive
    self-verification instruction only on the finding it actually names,
    not on every finding in the cycle."""
    text = (
        "MUST_FIX:\n"
        "- [HIGH] src/a.rs:10 foo\n"
        "  || contract: c\n"
        "  || scenario: s\n"
        "  || fix: f\n"
        "\n"
        "- [HIGH] src/b.rs:20 bar\n"
        "  || contract: c2\n"
        "  || scenario: s2\n"
        "  || fix: f2\n"
        "\n"
        "VERDICT: FAIL\n"
    )
    findings = parse_text_contract(text).must_fix
    recurring = findings[0]  # src/a.rs:10 foo -- survived dev's own prior fix
    fresh = findings[1]      # src/b.rs:20 bar -- new this cycle

    prompt = _build_fix_prompt("PR 1", findings, recurring_keys={recurring.key()})

    assert "[This exact finding survived your own prior fix]" in prompt
    a_block = prompt.split("src/a.rs:10")[1].split("src/b.rs:20")[0]
    b_block = prompt.split("src/b.rs:20")[1]
    assert "[This exact finding survived your own prior fix]" in a_block
    assert "[This exact finding survived your own prior fix]" not in b_block


def test_the_pr_description_affordance_is_absent_before_a_pr_exists():
    """The review/scan loops run before `gh_pr` has created anything, so a
    finding there cannot be about a description that does not yet exist.
    Dev is never told to run `gh pr edit` -- it holds no GitHub credential --
    and the `PR-DESCRIPTION-FIX` block instruction appears only once a URL
    is actually available."""
    text = (
        "MUST_FIX:\n"
        "- [HIGH] src/a.rs:10 foo\n"
        "  || contract: c\n"
        "  || scenario: s\n"
        "  || fix: f\n"
        "\n"
        "VERDICT: FAIL\n"
    )
    findings = parse_text_contract(text).must_fix

    without_pr = _build_fix_prompt("PR 1", findings)
    with_pr = _build_fix_prompt(
        "PR 1", findings, pr_url="https://gh/pr/9",
        pr_current_title="fix: old title", pr_current_body="old body", pr_issue_num=9,
    )

    assert "gh pr edit" not in without_pr
    assert "gh pr edit" not in with_pr
    assert "PR-DESCRIPTION-FIX" not in without_pr
    assert "PR-DESCRIPTION-FIX" in with_pr
    assert "fix: old title" in with_pr
    assert "old body" in with_pr


def test_dev_fix_sweep_stays_narrow_when_not_escalated(tmp_path):
    findings = parse_text_contract(MUST_FIX_TEXT).must_fix
    seen_prompts: list[str] = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        seen_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                              raw_output_path=Path("/dev/null"))

    _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=findings, dev_model=_RESOLVED["dev"],
        escalated_model=None, rundir=tmp_path / "run", cycle=1, run_role_fn=_fn,
    )
    assert "every file this PR has already touched" in seen_prompts[0]
    assert "every file in this repository" not in seen_prompts[0]


def test_dev_fix_sweep_widens_to_the_whole_repository_when_escalated(tmp_path):
    """Escalation is itself the signal the narrow, touched-files-only sweep
    is not converging (real incident: target-repo, stuck on
    duplicate logic in files this PR's own commits never touched) -- so a
    cycle dispatched with an escalated model asks dev to search wider."""
    findings = parse_text_contract(MUST_FIX_TEXT).must_fix
    seen_prompts: list[str] = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        seen_prompts.append(prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                              raw_output_path=Path("/dev/null"))

    _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=findings, dev_model=_RESOLVED["dev"],
        escalated_model=_RESOLVED["dev_escalation"], rundir=tmp_path / "run", cycle=1, run_role_fn=_fn,
    )
    assert "every file in this repository" in seen_prompts[0]
    assert "every file this PR has already touched" not in seen_prompts[0]


# --- _manifest_fingerprint / _recurrence_from_progress ------------------------

def test_manifest_fingerprint_is_stable_for_the_same_files_and_section():
    assert _manifest_fingerprint(["b.py", "a.py"], "sec") == _manifest_fingerprint(["a.py", "b.py"], "sec")


def test_manifest_fingerprint_changes_with_files_or_section():
    base = _manifest_fingerprint(["a.py"], "sec")
    assert _manifest_fingerprint(["a.py", "b.py"], "sec") != base
    assert _manifest_fingerprint(["a.py"], "different sec") != base


def test_recurrence_from_progress_with_no_progress_is_fresh():
    tracker = _recurrence_from_progress(None, files=["a.py"], section="sec")
    assert tracker.survived == {}
    assert tracker.escalation_count == 0


def test_recurrence_from_progress_resets_when_the_manifest_changed():
    """Real incident (project-e 51-identity-attribute-model-plan, 2026-08-27): a
    finding recurred every cycle because dev could not fix it under the
    OLD declared scope; once the plan's manifest was widened to legitimately
    allow the file, the stale `survived`/`escalation_count` state must not
    carry over and treat the first REAL attempt as already chronic."""
    progress = {
        "manifest_fingerprint": _manifest_fingerprint(["a.py"], "old section"),
        "recurrence": {"survived": {"key1": 3}, "escalated": 2, "previous_keys": ["key1"]},
    }
    tracker = _recurrence_from_progress(progress, files=["a.py", "b.py"], section="old section")
    assert tracker.survived == {}
    assert tracker.escalation_count == 0
    assert tracker.previous_keys == set()


def test_recurrence_from_progress_keeps_state_when_the_manifest_is_unchanged():
    fp = _manifest_fingerprint(["a.py"], "sec")
    progress = {
        "manifest_fingerprint": fp,
        "recurrence": {"survived": {"key1": 3}, "escalated": 1, "previous_keys": ["key1"]},
    }
    tracker = _recurrence_from_progress(progress, files=["a.py"], section="sec")
    assert tracker.survived == {"key1": 3}
    assert tracker.escalation_count == 1


def test_recurrence_from_progress_without_a_stored_fingerprint_keeps_old_behavior():
    """A checkpoint written before this fix has no `manifest_fingerprint`
    key at all -- treated as "no mismatch detected", not "always reset",
    so a run already in flight when this fix ships doesn't lose real
    accumulated state on its very next checkpoint."""
    progress = {"recurrence": {"survived": {"key1": 2}, "escalated": 0, "previous_keys": []}}
    tracker = _recurrence_from_progress(progress, files=["a.py"], section="sec")
    assert tracker.survived == {"key1": 2}


def test_missing_review_prompt_aborts(tmp_path):
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="nonexistent-profile", run_role_fn=_stub_role_fn(script=[]),
    )
    assert result.verdict == "ABORT"
    assert result.stage == "review"


def test_role_error_status_aborts_immediately(tmp_path, rust_dev_prompts):
    script = [ReviewResult(role_status=RoleStatus.ERROR)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    # cycle_gate.evaluate(): ERROR (role/model unavailable) -> abort action ->
    # CycleResult ABORT, distinct from FAIL -- orchestrate.py reports this as
    # a `blocked` unit outcome, not `failed` (§3.7.11.1): the role never
    # actually ran, so nothing about the code was judged deficient.
    assert result.verdict == "ABORT"
    assert result.stage == "review"


def test_model_unavailable_abort_stops_the_unit_at_once_during_review(tmp_path, rust_dev_prompts):
    """PR 4's `MODEL_UNAVAILABLE` classification (a marker match, or a
    second consecutive empty dispatch) is a hard blocker -- the unit aborts
    immediately, names the role/model/marker, and dispatches nothing
    DOWNSTREAM of the fan-out batch (no dev fix, no next review cycle, no
    scan). PR 9: the SAME cycle's fan-out reviewers now dispatch
    concurrently, so a sibling already in flight when one hard-blocks
    cannot be "un-dispatched" the way the old sequential loop could skip
    it -- both `reviewer` and `reviewer_2` are called, but nothing after
    the batch is."""
    from reasona.pr_cycle import ModelUnavailableAbort

    resolved = dict(_RESOLVED)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    calls = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        key = label or role
        calls.append(key)
        if key == "reviewer":
            raise ModelUnavailableAbort(
                RoleRunResult(
                    role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.ERROR),
                    raw_output_path=Path("/dev/null"),
                ),
                reason=f"model unavailable for role 'reviewer' ({model.adapter}:{model.model}:{model.effort}): usage limit",
                model=model,
            )
        return RoleRunResult(role=key, cycle=cycle, review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "ABORT"
    assert result.stage == "review"
    assert "usage limit" in result.reason
    assert "reviewer" in result.reason
    # PR 9: both fan-out reviewers dispatch concurrently (order between
    # them is not guaranteed), but nothing DOWNSTREAM of this one batch
    # (dev fix, next review cycle, scan) ever runs.
    assert set(calls) == {"reviewer", "reviewer_2"}


# --- `run_pr_cycle()` retries a `SESSION_LOST` reviewer/scanner instead of --
# aborting the run (docs/plans/09-session-liveness.md PR 3) --------------


def test_run_pr_cycle_retries_review_on_a_session_lost_reviewer(tmp_path, rust_dev_prompts):
    """A reviewer that loses its conversation gets a bounded retry -- a
    fresh conversation, not the immediate hard abort `ERROR` earns -- and
    the run continues normally once the retry comes back clean."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    script = [
        lost,                              # review cycle 1: session lost
        parse_text_contract(PASS_TEXT),    # review cycle 2: the retry, clean
        parse_text_contract(PASS_TEXT),    # bugbot
        parse_text_contract(PASS_TEXT),    # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert result.review_cycles == 2  # the retry counted as its own cycle


def test_run_pr_cycle_aborts_when_the_same_reviewer_loses_its_session_twice(tmp_path, rust_dev_prompts):
    """Bounded exactly like a discard's retry -- the SAME role losing its
    conversation a second time in one stage is a hard blocker, not a
    second freebie."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=[lost, lost]),
    )
    assert result.verdict == "ABORT"
    assert result.stage == "review"
    assert "session" in result.reason
    assert "role/model unavailable" not in result.reason


def test_run_pr_cycle_session_retry_allowance_is_per_role(tmp_path, rust_dev_prompts):
    """`reviewer` loses its own conversation once and retries; `reviewer_2`
    loses ITS OWN, independent conversation once too, in a later cycle --
    unaffected by `reviewer`'s already-spent allowance, because the bound
    is per role, not per stage."""
    resolved = dict(_RESOLVED)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    passing = parse_text_contract(PASS_TEXT)

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        key = label or role
        if key == "reviewer" and cycle == 1:
            return RoleRunResult(role=key, cycle=cycle, review_result=lost, raw_output_path=Path("/dev/null"))
        if key == "reviewer_2" and cycle == 2:
            return RoleRunResult(role=key, cycle=cycle, review_result=lost, raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=key, cycle=cycle, review_result=passing, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    assert result.review_cycles == 3


def test_run_pr_cycle_aborts_on_a_second_loss_mixed_into_a_fresh_ones_batch(tmp_path, rust_dev_prompts):
    """`reviewer` loses its session, retries, then loses it AGAIN in the
    SAME cycle `reviewer_2` loses its OWN session for the first time --
    the retry must not be granted just because ONE role in the batch has
    never retried: `reviewer` is out of retries on its own, and re-
    dispatching the whole batch (a session retry always does) would give
    it a THIRD attempt in this stage, riding `reviewer_2`'s fresh
    allowance."""
    resolved = dict(_RESOLVED)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "o1", "codex", "high", "flag"),
    ]
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    passing = parse_text_contract(PASS_TEXT)

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        key = label or role
        if key == "reviewer" and cycle in (1, 2):
            return RoleRunResult(role=key, cycle=cycle, review_result=lost, raw_output_path=Path("/dev/null"))
        if key == "reviewer_2" and cycle == 2:
            return RoleRunResult(role=key, cycle=cycle, review_result=lost, raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=key, cycle=cycle, review_result=passing, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "ABORT"
    assert result.stage == "review"
    assert "session" in result.reason
    assert result.review_cycles == 2


def test_run_pr_cycle_session_retry_allowance_is_independent_across_review_and_recheck(
    tmp_path, rust_dev_prompts,
):
    """The FULL review's first reviewer and a LATER BOUNDED recheck cycle's
    first reviewer both dispatch under the bare label "reviewer", but they
    resolve two independent sessions (`role="review"` vs `role="recheck"`).
    A session loss retried in the FULL cycle must not spend the recheck's
    OWN, never-yet-retried allowance -- this is the exact collision
    docs/plans/09-session-liveness.md PR 3's `[key: session-retry-budget]`
    requires the two to stay apart on."""
    _init_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "add src/a.rs", cwd=tmp_path)

    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "backend":
            # the fix touches EXACTLY the finding's own file -> BOUNDED
            (Path(workdir) / "src" / "a.rs").write_text("fixed\n")
            _run("git", "add", "-A", cwd=workdir)
            _run("git", "commit", "-q", "-m", "fix", cwd=workdir)
            return RoleRunResult(
                role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                raw_output_path=Path("/dev/null"),
            )
        if role != "reviewer":  # bugbot/compliance -- never touch the worktree
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        if cycle == 1:
            # FULL review cycle 1: the review-role session is lost -> retried
            return RoleRunResult(role=label or role, cycle=cycle, review_result=lost, raw_output_path=Path("/dev/null"))
        if cycle == 2:
            # FULL review cycle 2 (the retry): a real MUST_FIX -> spawns a fix
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(MUST_FIX_TEXT), raw_output_path=Path("/dev/null"),
            )
        if cycle == 3:
            # BOUNDED recheck cycle 1: the recheck-role session is lost too --
            # its OWN first loss, even though the label "reviewer" already
            # spent a retry back in cycle 1 under the review role.
            return RoleRunResult(role=label or role, cycle=cycle, review_result=lost, raw_output_path=Path("/dev/null"))
        # BOUNDED recheck cycle 2 (the retry): clean
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    assert result.review_cycles == 4


def test_run_pr_cycle_retries_scan_on_a_session_lost_scanner(tmp_path, rust_dev_prompts):
    """The scan stage's own merge (`bugbot`+`compliance`) grants the same
    retry -- `merge()`'s `SESSION_LOST` branch is not review-specific."""
    script = [
        parse_text_contract(PASS_TEXT),                          # review
        ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[]),  # bugbot cycle 1: lost
        parse_text_contract(PASS_TEXT),                          # compliance cycle 1
        parse_text_contract(PASS_TEXT),                          # bugbot cycle 2: the retry, clean
        parse_text_contract(PASS_TEXT),                          # compliance cycle 2
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert result.scan_cycles == 2


def test_run_pr_cycle_scan_session_retry_allowance_is_per_store_role(tmp_path, rust_dev_prompts):
    """`bugbot`'s DISPATCHED label ("bugbot") never changes, but its
    session-store role can -- a `resolve_models_fn` swap between cycles
    (e.g. a `dev-models:` edit mid-run). Each independent store role must
    earn its own retry, keyed by `(model.role, r.role)` -- never collide on
    the bare dispatched label alone, which is exactly what a bare `r.role`
    key (the defect this test regresses) would do."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    passing = parse_text_contract(PASS_TEXT)
    bugbot_calls = {"n": 0}

    def _resolve_models():
        resolved = dict(_RESOLVED)
        # The FIRST bugbot dispatch (cycle 1) resolves store role "scan-a";
        # every dispatch from the SECOND on (the retry, cycle 2) resolves a
        # DIFFERENT store role, "scan-b" -- an independent conversation,
        # never the one "scan-a" already spent its retry on.
        store_role = "scan-a" if bugbot_calls["n"] < 1 else "scan-b"
        resolved["bugbot"] = ResolvedModel(store_role, "m", "kilo", "high", "default")
        return resolved

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "reviewer":
            return RoleRunResult(role=label or role, cycle=cycle, review_result=passing, raw_output_path=Path("/dev/null"))
        if role == "bugbot":
            bugbot_calls["n"] += 1
            # Cycle 1 and cycle 2 (the retry) both lose their OWN session;
            # cycle 3 is clean.
            result = lost if bugbot_calls["n"] <= 2 else passing
            return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=role, cycle=cycle, review_result=passing, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, resolve_models_fn=_resolve_models,
    )
    assert result.verdict == "PASS"
    assert result.scan_cycles == 3


def test_model_unavailable_abort_stops_the_unit_at_once_during_scan(tmp_path, rust_dev_prompts):
    """The same hard blocker mid-scan-stage: review passes clean, then
    bugbot's dispatch is classified model-unavailable. compliance is in
    the same concurrent batch, so it still dispatches and stays on
    record -- but nothing dispatches after that batch."""
    from reasona.pr_cycle import ModelUnavailableAbort

    calls = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        calls.append(role)
        if role == "bugbot":
            raise ModelUnavailableAbort(
                RoleRunResult(
                    role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.ERROR),
                    raw_output_path=Path("/dev/null"),
                ),
                reason=f"model unavailable for role 'bugbot' ({model.adapter}:{model.model}:{model.effort}): quota",
                model=model,
            )
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "ABORT"
    assert result.stage == "scan"
    assert "quota" in result.reason
    assert "bugbot" in result.reason
    assert sorted(calls) == ["bugbot", "compliance", "reviewer"]
    assert [r.role for r in result.role_results if r.role in ("bugbot", "compliance")] == ["compliance", "bugbot"]


def test_scan_stage_runs_bugbot_and_compliance_in_kv_shape(tmp_path, rust_dev_prompts):
    kv_pass = (
        "=== ext-bugbot RESULT ===\nVERDICT: PASS\nBLOCKING_JSON=[]\nNON_BLOCKING_JSON=[]\n=== END ===\n"
    )
    from reasona.finding_adapter import parse_kv_contract

    script = [
        parse_text_contract(PASS_TEXT),  # review
        parse_kv_contract(kv_pass),  # bugbot
        parse_kv_contract(kv_pass),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"


def test_is_docs_only_true_when_every_file_matches():
    assert _is_docs_only(["docs/a.md", "config.yaml", "pyproject.toml", "data.json"])


def test_is_docs_only_false_with_any_source_file():
    assert not _is_docs_only(["docs/a.md", "src/a.rs"])


@pytest.mark.parametrize("files", [
    ["config/x.yml"],           # the same format as `.yaml`
    ["docs/notes.markdown"],    # the same format as `.md`
    ["docs/a.md", "Cargo.lock"],
])
def test_is_docs_only_true_for_every_markdown_and_config_file(files):
    assert _is_docs_only(files)


@pytest.mark.parametrize("files", [
    ["data/pii/tlds.txt"],      # a data file a test may read
    ["Makefile"],
])
def test_is_docs_only_false_for_a_file_no_list_knows(files):
    assert not _is_docs_only(files)


# --- worktree guard: step scope, untrust-the-whole-step, retry+abort -------


def _run(*args, cwd):
    subprocess.run(list(args), cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_repo(path: Path) -> None:
    _run("git", "init", "-q", cwd=path)
    _run("git", "config", "user.email", "t@t.test", cwd=path)
    _run("git", "config", "user.name", "t", cwd=path)
    (path / "a.txt").write_text("original\n")
    _run("git", "add", "-A", cwd=path)
    _run("git", "commit", "-q", "-m", "init", cwd=path)


def test_guard_captures_once_per_step_not_once_per_dispatch(tmp_path, rust_dev_prompts, monkeypatch):
    """A two-reviewer FULL cycle plus a bugbot+compliance scan is FOUR role
    dispatches, but only TWO steps (the reviewer batch, the scan batch) --
    `worktree_guard.enforce()` (one snapshot/check pair's own "check" half)
    must be called once per STEP, not once per dispatch (PR 10's own move
    from dispatch scope to step scope).
    """
    _init_repo(tmp_path)
    enforce_calls = {"n": 0}
    real_enforce = worktree_guard.enforce

    def _counting_enforce(*, workdir, before):
        enforce_calls["n"] += 1
        return real_enforce(workdir=workdir, before=before)

    monkeypatch.setattr(worktree_guard, "enforce", _counting_enforce)

    resolved = dict(_RESOLVED)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "sonnet", "claude", "high", "flag"),
    ]
    script = [
        parse_text_contract(PASS_TEXT),  # reviewer
        parse_text_contract(PASS_TEXT),  # reviewer_2
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PASS_TEXT),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    # one for the reviewer batch (2 dispatches) + one for the scan batch
    # (2 dispatches) -- FOUR role dispatches, TWO steps.
    assert enforce_calls["n"] == 2


def test_guard_never_wraps_the_dev_fix_dispatch(tmp_path, rust_dev_prompts, monkeypatch):
    """`dev`/escalated-dev is the one role kind meant to write -- its own
    fix dispatch must never sit inside a `capture()`/`enforce()` pair."""
    _init_repo(tmp_path)
    enforce_calls = {"n": 0}
    real_enforce = worktree_guard.enforce

    def _counting_enforce(*, workdir, before):
        enforce_calls["n"] += 1
        return real_enforce(workdir=workdir, before=before)

    monkeypatch.setattr(worktree_guard, "enforce", _counting_enforce)

    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1: FIX_REQUIRED
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix -- must NOT be guard-wrapped
        parse_text_contract(PASS_TEXT),  # review c2: PASS
        parse_text_contract(PASS_TEXT),  # bugbot
        parse_text_contract(PASS_TEXT),  # compliance
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    # review c1 (1) + review c2 (1) + scan (1) = 3 steps -- the dev fix
    # dispatch in between contributes none.
    assert enforce_calls["n"] == 3


def test_review_step_guard_trip_untrusts_every_role_in_the_step(tmp_path, rust_dev_prompts):
    """One of two reviewers writes into the worktree mid-step; the OTHER
    reviewer's perfectly clean MUST_FIX report is discarded too -- "there
    is no way to attribute a mid-batch write to one of N ... processes
    sharing the same worktree" (worktree_guard's own module docstring).
    The step is classified INCONCLUSIVE, never ERROR, and produces no
    Finding; the NEXT cycle (nothing left to trip) recovers to PASS.
    """
    _init_repo(tmp_path)
    resolved = dict(_RESOLVED)
    resolved["review_all"] = [
        ResolvedModel("review", "opus", "claude", "high", "flag"),
        ResolvedModel("review", "sonnet", "claude", "high", "flag"),
    ]
    calls = {"n": 0}

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        calls["n"] += 1
        if role != "reviewer":
            # bugbot/compliance -- never touch the worktree, always clean.
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        if cycle == 1 and label == "reviewer":
            # this one dispatch is the entire violation -- but the OTHER
            # reviewer in the SAME step gets untrusted too.
            (Path(workdir) / "rogue.txt").write_text("written by a read-only role\n")
        result = parse_text_contract(MUST_FIX_TEXT) if cycle == 1 else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=label or role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=resolved, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"
    assert result.review_cycles == 2  # cycle 1 tripped and retried, cycle 2 was clean
    assert not (tmp_path / "rogue.txt").exists()  # clean -fd caught it

    cycle1_reviewers = [
        r for r in result.role_results if r.cycle == 1 and r.role in ("reviewer", "reviewer_2")
    ]
    assert len(cycle1_reviewers) == 2
    for r in cycle1_reviewers:
        assert r.review_result.role_status is RoleStatus.INCONCLUSIVE
        assert r.review_result.role_status is not RoleStatus.ERROR
        assert r.review_result.findings == []  # the MUST_FIX it reported is discarded
        assert r.guard_tripped is True
        assert r.error_detail  # the guard's own detail, recorded


def test_review_step_guard_trip_retries_then_aborts_after_three_attempts(tmp_path, rust_dev_prompts):
    """A step that trips the guard EVERY cycle exhausts the same
    three-attempt INCONCLUSIVE budget review/scan already carry
    (`MAX_INCONCLUSIVE_ATTEMPTS`) and aborts -- naming the stage it
    aborted in -- rather than retrying forever."""
    _init_repo(tmp_path)

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        (Path(workdir) / "rogue.txt").write_text("written by a read-only role\n")
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "ABORT"
    assert result.stage == "review"
    # MAX_INCONCLUSIVE_ATTEMPTS retries, then the abort itself on the next
    # cycle -- `test_cycle_gate.test_inconclusive_retries_then_aborts()`
    # shows the same "N retries, abort on attempt N+1" shape.
    assert result.review_cycles == MAX_INCONCLUSIVE_ATTEMPTS + 1
    assert not (tmp_path / "rogue.txt").exists()
    # the generic cycle_gate reason alone doesn't say WHY verification
    # never ran -- the guard's own detail must be diagnosable from the
    # abort reason string itself, matching final_audit's own detail level.
    assert "worktree guard trip" in result.reason
    assert "reverted" in result.reason


def test_a_clean_step_records_no_guard_trip(tmp_path, rust_dev_prompts):
    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert all(not r.guard_tripped for r in result.role_results)


def test_recheck_step_guard_trip_untrusts_every_role_in_the_batch(tmp_path, rust_dev_prompts):
    """The BOUNDED recheck branch is a SEPARATE code path from the FULL
    review branch above -- both need their own guard pair, not just FULL.
    A fix that lands entirely inside the finding's own file routes the next
    cycle BOUNDED; the recheck dispatch that follows trips the guard, gets
    classified INCONCLUSIVE (never ERROR) with no Finding, and retries the
    SAME recheck step; a clean re-run recovers to PASS."""
    _init_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "add src/a.rs", cwd=tmp_path)

    recheck_dispatches = {"n": 0}

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "backend":
            # the fix touches EXACTLY the finding's own file -> BOUNDED
            (Path(workdir) / "src" / "a.rs").write_text("fixed\n")
            _run("git", "add", "-A", cwd=workdir)
            _run("git", "commit", "-q", "-m", "fix", cwd=workdir)
            return RoleRunResult(
                role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                raw_output_path=Path("/dev/null"),
            )
        if role != "reviewer":  # bugbot/compliance -- never touch the worktree
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        if cycle == 1:
            # the initial FULL review: MUST_FIX on src/a.rs
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(MUST_FIX_TEXT), raw_output_path=Path("/dev/null"),
            )
        # the BOUNDED recheck dispatch(es) -- trip the guard on the FIRST one
        recheck_dispatches["n"] += 1
        if recheck_dispatches["n"] == 1:
            (Path(workdir) / "rogue.txt").write_text("written during recheck\n")
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"
    assert not (tmp_path / "rogue.txt").exists()  # clean -fd caught it
    tripped_recheck = [
        r for r in result.role_results if r.role == "reviewer" and r.cycle == 2
    ]
    assert len(tripped_recheck) == 1
    r = tripped_recheck[0]
    assert r.review_result.role_status is RoleStatus.INCONCLUSIVE
    assert r.review_result.role_status is not RoleStatus.ERROR
    assert r.review_result.findings == []
    assert r.guard_tripped is True


def test_scan_step_guard_trip_marks_bugbot_and_compliance_individually(tmp_path, rust_dev_prompts):
    """The scan batch's guard trip must be visible on EACH dispatched
    role's own `RoleRunResult` (bugbot, compliance, and any evidence-
    correction re-query), not just observable indirectly through how many
    times `enforce()` was called."""
    _init_repo(tmp_path)
    tripped_once = {"n": 0}

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "reviewer":
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        if role == "bugbot" and cycle == 1:
            tripped_once["n"] += 1
            (Path(workdir) / "rogue.txt").write_text("written by bugbot\n")
        result = parse_text_contract(MUST_FIX_TEXT) if cycle == 1 else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"
    assert tripped_once["n"] == 1
    assert not (tmp_path / "rogue.txt").exists()  # clean -fd caught it

    cycle1_scanners = [
        r for r in result.role_results if r.cycle == 1 and r.role in ("bugbot", "compliance")
    ]
    assert len(cycle1_scanners) == 2
    for r in cycle1_scanners:
        assert r.review_result.role_status is RoleStatus.INCONCLUSIVE
        assert r.review_result.role_status is not RoleStatus.ERROR
        assert r.review_result.findings == []  # the MUST_FIX each reported is discarded
        assert r.guard_tripped is True
        assert r.error_detail


def test_is_docs_only_false_with_no_declared_files():
    assert not _is_docs_only(None)
    assert not _is_docs_only([])


def test_is_docs_only_extension_match_is_case_insensitive():
    assert _is_docs_only(["README.MD"])


def test_docs_only_unit_skips_bugbot_but_still_runs_compliance(tmp_path, rust_dev_prompts):
    """worker.md's Bug + compliance scan: target-bugbot only runs when the PR
    changes code -- no source path in the declared files (docs/config-only:
    .md/.toml/.yaml/.json) skips it. compliance always runs regardless."""
    calls = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        calls.append(role)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["docs/readme.md", "config.yaml"],
    )
    assert result.verdict == "PASS"
    assert "bugbot" not in calls
    assert "compliance" in calls


def test_a_unit_with_any_source_file_still_dispatches_bugbot(tmp_path, rust_dev_prompts):
    calls = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        calls.append(role)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["docs/readme.md", "src/a.rs"],
    )
    assert "bugbot" in calls


def test_no_declared_files_is_not_treated_as_docs_only(tmp_path, rust_dev_prompts):
    """A unit with no `files:` metadata at all is not KNOWN to be
    docs-only -- bugbot still runs, the safe default."""
    calls = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        calls.append(role)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert "bugbot" in calls


def test_review_and_scan_fix_cycles_share_one_budget_pool(tmp_path, rust_dev_prompts):
    """A-2 regression: `review_budget`/`scan_budget` used to be two
    separate `FixBudget()` instances, so a review-stage fix never counted
    toward the PR's total. Here review needs one fix and scan is clean --
    the returned budget's `total_used` must reflect the review fix, the
    case that used to look identical to zero fixes anywhere."""
    script = [
        parse_text_contract(MUST_FIX_TEXT),  # review c1: FIX_REQUIRED
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),  # review c2: PASS
        parse_text_contract(PASS_TEXT),  # bugbot: clean
        parse_text_contract(PASS_TEXT),  # compliance: clean
    ]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"
    assert result.budget is not None
    assert result.budget.review_cycles == 1
    assert result.budget.total_used == 1  # the review fix counted against the SHARED pool


def test_pr_section_is_appended_to_the_review_prompt(tmp_path, rust_dev_prompts):
    """A-1 regression: without the plan's own `## PR <N>:` section in the
    prompt, a dispatched reviewer has no way to execute the review
    prompt's own COMPLETENESS mandate ("enumerate every checklist item ...
    named in the plan's section"). `run_pr_cycle(pr_index=..., pr_section=...)`
    must thread that text into the review dispatch."""
    seen_prompts = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        seen_prompts.append(prompt)
        return RoleRunResult(role=label or role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"))

    section = "**Items**:\n- [ ] implement resolve_flow_part_compat\n- [ ] add DimensionProfile.risk_model"
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 3: Add flow compat", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, pr_index="3", pr_section=section,
    )
    assert result.verdict == "PASS"
    review_prompt = seen_prompts[0]
    assert "resolve_flow_part_compat" in review_prompt
    assert "DimensionProfile.risk_model" in review_prompt
    assert "PR 3" in review_prompt
    assert str(tmp_path) in review_prompt  # the worktree identity is also present


def test_manifest_files_are_listed_in_the_compliance_prompt(tmp_path, rust_dev_prompts):
    """Real incident (project-e plan 49 PR1): the diff edited a file declared by a
    DIFFERENT unit's manifest entry, and internal compliance review never
    flagged it because it had no way to see this unit's own `files:` list.
    `run_pr_cycle(files=...)` must make that list explicit to compliance
    (`compliance.md`'s poc-scope check consumes it)."""
    seen = {}

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        seen.setdefault(label or role, prompt)
        return RoleRunResult(
            role=label or role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
            raw_output_path=Path("/dev/null"),
        )

    files = ["crates/target-plan/src/scaling_fixture.rs", "crates/target-plan/src/lib.rs"]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=files, pr_index="1", pr_section="prose",
    )
    assert result.verdict == "PASS"
    assert "crates/target-plan/src/scaling_fixture.rs" in seen["compliance"]
    assert "crates/target-plan/src/lib.rs" in seen["compliance"]
    assert "[Manifest files for this PR unit]" in seen["compliance"]
    assert "routine merge from origin/main" in seen["compliance"]


def test_a_fix_widening_this_units_own_manifest_reaches_the_very_next_compliance_prompt(
    tmp_path, rust_dev_prompts,
):
    """The bug this closes (reported live by a peer session, target-
    repo plan 52 PR 5): `compliance.md`'s own poc-scope check offers a
    role a fix it can actually take -- "add the file to THIS unit's
    manifest entry" -- but without `plan_path`, `files`/`pr_section` stay
    frozen at whatever `run_pr_cycle()` was called with, so a fix commit
    that does EXACTLY that (edits the plan document to widen its own
    unit's `files:`) could never reach the next cycle's scope-check
    prompt. Same finding recurred identically until the escalation budget
    was exhausted. `plan_path`, given here, must make the very next
    compliance dispatch see the widened list -- and since the fix ALSO
    genuinely touches `src/b.rs` (not just declares it), the diff-touched
    guardrail (the sibling test below) must not reject this one."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    plan_file = tmp_path / "docs" / "plans" / "sample.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(
        "---\n"
        "plan: sample\n"
        "pr_units:\n"
        '  - index: "1"\n'
        '    title: "x"\n'
        "    files: [src/a.rs]\n"
        "---\n\n"
        "## PR 1: x\n\n"
        "- [ ] x\n"
    )
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "add src/a.rs and the plan", cwd=tmp_path)

    compliance_prompts: list[str] = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "backend":
            # The fix a dev role would actually make: widen THIS unit's
            # own manifest entry to declare src/b.rs, exactly as
            # compliance's own finding instructs -- and actually create it.
            (Path(workdir) / "src" / "b.rs").write_text("new\n")
            text = (Path(workdir) / "docs" / "plans" / "sample.md").read_text()
            (Path(workdir) / "docs" / "plans" / "sample.md").write_text(
                text.replace("files: [src/a.rs]", "files: [src/a.rs, src/b.rs]")
            )
            _run("git", "add", "-A", cwd=workdir)
            _run("git", "commit", "-q", "-m", "fix: declare src/b.rs", cwd=workdir)
            return RoleRunResult(
                role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                raw_output_path=Path("/dev/null"),
            )
        if role == "reviewer":
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        if role == "bugbot":
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        # compliance
        compliance_prompts.append(prompt)
        text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(text), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED,
        rundir=tmp_path / "run", profile="rust-dev", run_role_fn=fn,
        files=["src/a.rs"], pr_index="1", pr_section="prose", plan_path=str(plan_file),
        base_branch="base",
    )

    assert result.verdict == "PASS", result.reason
    assert len(compliance_prompts) == 2
    assert "src/b.rs" not in compliance_prompts[0]  # cycle 1: not yet declared
    assert "src/b.rs" in compliance_prompts[1]      # cycle 2: the fix's own manifest edit is live


def test_manifest_widening_a_file_this_unit_never_touched_is_ignored(tmp_path, rust_dev_prompts):
    """The guardrail `test_a_fix_widening_...` above proves does not block:
    a fix that declares a file it did NOT actually edit must not have that
    declaration take effect -- otherwise a manifest edit alone becomes a
    way to pre-emptively grow scope with no corresponding work, defeating
    the point of a fix ever having to touch a file before claiming it."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    plan_file = tmp_path / "docs" / "plans" / "sample.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(
        "---\n"
        "plan: sample\n"
        "pr_units:\n"
        '  - index: "1"\n'
        '    title: "x"\n'
        "    files: [src/a.rs]\n"
        "---\n\n"
        "## PR 1: x\n\n"
        "- [ ] x\n"
    )
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "add src/a.rs and the plan", cwd=tmp_path)

    compliance_prompts: list[str] = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "backend":
            # Declares src/c.rs WITHOUT ever touching it.
            text = (Path(workdir) / "docs" / "plans" / "sample.md").read_text()
            (Path(workdir) / "docs" / "plans" / "sample.md").write_text(
                text.replace("files: [src/a.rs]", "files: [src/a.rs, src/c.rs]")
            )
            _run("git", "add", "-A", cwd=workdir)
            _run("git", "commit", "-q", "-m", "fix: declare src/c.rs (never touched)", cwd=workdir)
            return RoleRunResult(
                role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                raw_output_path=Path("/dev/null"),
            )
        if role in ("reviewer", "bugbot"):
            return RoleRunResult(
                role=label or role, cycle=cycle,
                review_result=parse_text_contract(PASS_TEXT), raw_output_path=Path("/dev/null"),
            )
        compliance_prompts.append(prompt)
        text = MUST_FIX_TEXT if cycle == 1 else PASS_TEXT
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=parse_text_contract(text), raw_output_path=Path("/dev/null"),
        )

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED,
        rundir=tmp_path / "run", profile="rust-dev", run_role_fn=fn,
        files=["src/a.rs"], pr_index="1", pr_section="prose", plan_path=str(plan_file),
        base_branch="base",
    )

    assert result.verdict == "PASS", result.reason
    assert len(compliance_prompts) == 2
    assert "src/c.rs" not in compliance_prompts[1]  # never trusted -- this unit never touched it


def test_current_unit_manifest_trusts_its_own_entry_despite_a_sibling_units_defect(tmp_path):
    """`parse_manifest_units()` validates the WHOLE plan document and
    returns one shared `errors` list, but builds each `pr_units` entry
    independently -- a defect in unit 2's `acceptance:` block must not
    make this function distrust unit 1's own, perfectly valid entry and
    fall back to the cruder prose parser (which has no manifest data,
    i.e. no `files:` at all)."""
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        "---\n"
        "plan: sample\n"
        "pr_units:\n"
        '  - index: "1"\n'
        '    title: "x"\n'
        "    files: [src/a.rs, src/b.rs]\n"
        '  - index: "2"\n'
        '    title: "y"\n'
        "    files: [src/c.rs]\n"
        "    acceptance:\n"
        '      - id: ""\n'  # malformed -- triggers a global `errors` entry
        '        cmd: "true"\n'
        "        expect: exit0\n"
        "---\n\n"
        "## PR 1: x\n\n- [ ] x\n\n"
        "## PR 2: y\n\n- [ ] y\n"
    )

    files, section = _current_unit_manifest(
        workdir=tmp_path, log_workdir=tmp_path, plan_path=str(plan_file), pr_index="1",
        stage_name="pr-1", base_branch=None,
        fallback_files=["stale"], fallback_section="stale section",
    )

    assert files == ["src/a.rs", "src/b.rs"]  # the manifest path, not the prose fallback
    assert section != "stale section"


def test_manifest_files_scope_note_exempts_a_routine_merge_from_origin_main():
    """Real incident (01-4-review-ship-hardening, live run 2026-08-27): a
    file totally unrelated to this plan (`.reasona/reasona.yml`) was
    edited on `origin/main` while several PR units were still in flight.
    Every unit's own sync step merges `origin/main` in, so that file shows
    up in EVERY unit's diff even though no unit's own commits ever touched
    it -- and with no exception stated, `poc-scope` flagged it as a
    CRITICAL out-of-scope violation on every single review/scan/final-audit
    cycle, in a unit whose manifest never declared it and whose own commits
    never edited it. The scope note must tell a role apart: a file that
    arrived ONLY via a routine merge (this unit's own commits never
    touched its content) is not a violation regardless of declaration,
    and even a file this unit's own commits DID touch outside its manifest
    is advisory, never a blocking MUST_FIX."""
    from reasona.pr_cycle import _pr_unit_context_block

    block = _pr_unit_context_block(
        pr_index="4", pr_title="PR 4", workdir=Path("/tmp/w"), section=None,
        files=["reasona/squash.py", "reasona/gh_pr.py"],
    )
    assert "routine merge from origin/main" in block
    assert "this unit's own commits never touched" in block
    assert "advisory" in block and "never a blocking MUST_FIX" in block


def test_role_description_no_longer_instructs_a_task_id_commit_stamp():
    """PR 5 (docs/plans/01-native-agent-provider.md) drops the
    `the former framework-Task: <id>` commit-trailer instruction -- it existed only so
    the former framework's janitor could attribute a completed task's work by `git log
    --grep=<task_id>` for its own merge-back step, and merge-back no longer
    exists once this project dispatches through its own agent runner."""
    description = _build_role_description("do the thing")
    assert "the former framework-Task" not in description
    assert "task_id" not in description.lower()


def test_role_description_no_longer_asks_for_a_file_handoff():
    """The bug this closes at the root (a peer session, target-repo
    plan 52 PR 6): a dev fix dispatch wrote its output file three times in
    one dispatch, revising as it went -- a LATER write silently dropped
    content only an EARLIER write had (a `not fixed: <path> -- <why>`
    line's own reason, gone by the final write). `run_role()` now extracts
    the final answer straight from the dispatch log instead of waiting on
    a role-written file, so there is no longer a separate, re-writable
    artifact for that class of bug to happen to -- the prompt asks for the
    answer directly, never a file write."""
    description = _build_role_description("do the thing")
    assert "final answer" in description
    assert "do not write it to a file" in description
    assert "raw.txt" not in description


def _git_repo(tmp_path, *, mark_base=False):
    import subprocess

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("v1\n")
    # Matches this project's own real .gitignore -- without it, reasona's
    # OWN bookkeeping (`.reasona/log/cycles.jsonl`, written by every dispatch)
    # would show up as an untracked non-markdown file and corrupt
    # `ci_gate.classify_change()`'s live-diff classification in this test.
    (tmp_path / ".gitignore").write_text(".reasona/*\n!.reasona/reasona.yml\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=tmp_path, check=True,
    )
    if mark_base:
        # A `base` ref at this point -- everything a fix cycle commits
        # afterward is what `ci_gate.classify_change()` diffs against,
        # mirroring a unit worktree cut from `origin/main`.
        subprocess.run(["git", "branch", "base"], cwd=tmp_path, check=True)


def test_ci_fast_failure_reverts_the_fix_and_records_it(tmp_path, rust_dev_prompts):
    """B-5: a configured `ci.fast` command that fails after a dev fix
    commits reverts that commit -- a fix that does not even compile must
    not survive into the recheck route's diff -- once the repair rounds its
    stage pays for stop changing the failure."""
    _git_repo(tmp_path)
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  fast: 'echo same-failure; exit 1'\n")

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            if "CI output" in prompt:  # a repair round that repairs nothing
                return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
            (tmp_path / "a.txt").write_text("v2 -- broken fix\n")
            import subprocess

            subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                cwd=tmp_path, check=True,
            )
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
        script = [
            parse_text_contract(MUST_FIX_TEXT),
            None,  # the fix dispatch, handled above
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
        ]
        idx = fn.calls
        fn.calls += 1
        result = script[idx] if idx < len(script) and script[idx] is not None else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    fix_result = next(r for r in result.role_results if r.role == "backend")
    assert fix_result.error_detail is not None
    assert "ci-fast failed" in fix_result.error_detail
    assert (tmp_path / "a.txt").read_text() == "v1\n"  # reverted


def test_ci_fast_check_reports_via_console_before_running(tmp_path, rust_dev_prompts, monkeypatch):
    """`ci_gate.run_fast()` is a plain blocking subprocess call with no
    dispatch log of its own -- the same invisible-block class §3.70's
    ship_gate fix closed, but this one runs after EVERY dev fix cycle
    (review, scan, final_audit, sync), more often than ship_gate's own
    acceptance check."""
    from reasona import console

    _git_repo(tmp_path)
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  fast: 'true'\n")
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            (tmp_path / "a.txt").write_text("v2\n")
            import subprocess

            subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                cwd=tmp_path, check=True,
            )
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
        script = [
            parse_text_contract(MUST_FIX_TEXT), None, parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT),
        ]
        idx = fn.calls
        fn.calls += 1
        result = script[idx] if idx < len(script) and script[idx] is not None else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    msgs = [m for _, m in reports]
    assert any("dev fix c1: running source CI check" in m for m in msgs)


def test_ci_fast_unconfigured_never_touches_git(tmp_path, rust_dev_prompts):
    """No `ci:` key at all -- the pre-existing behavior, unaffected."""
    _git_repo(tmp_path)

    script = [parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stub_role_fn(script=script),
    )
    assert result.verdict == "PASS"


def test_ci_doc_runs_instead_of_ci_fast_when_the_live_diff_is_markdown_only(tmp_path, rust_dev_prompts):
    """A fix cycle whose actual (live-diffed) change is all markdown has no
    source to build -- `ci.doc` runs in its place, never `ci.fast`
    (target-dev-plugins parity: `ci_gate.classify_change()`)."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "ci:\n  fast: exit 1\n  doc: 'echo same-failure; exit 1'\n"
    )

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            if "CI output" in prompt:  # a repair round that repairs nothing
                return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
            (tmp_path / "docs").mkdir(exist_ok=True)
            (tmp_path / "docs" / "plan.md").write_text("v2 -- broken fix\n")
            import subprocess

            subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                cwd=tmp_path, check=True,
            )
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
        script = [
            parse_text_contract(MUST_FIX_TEXT),
            None,  # the fix dispatch, handled above
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
        ]
        idx = fn.calls
        fn.calls += 1
        result = script[idx] if idx < len(script) and script[idx] is not None else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["docs/plan.md"], base_branch="base",
    )
    assert result.verdict == "PASS"
    fix_result = next(r for r in result.role_results if r.role == "backend")
    assert fix_result.error_detail is not None
    assert "ci-fast failed" in fix_result.error_detail  # the gate's own label, regardless of which key ran
    assert not (tmp_path / "docs" / "plan.md").exists()  # reverted, driven by ci.doc, not ci.fast


def _ci_kind_for_a_fix_on_a_source_branch(
    tmp_path, monkeypatch, fix_path: str, *, checks: str = "all",
) -> list[str]:
    """Reports from one fix cycle that commits only `fix_path`, on a branch
    that already carries a source change ahead of `base`."""
    import subprocess

    from reasona import console

    _git_repo(tmp_path, mark_base=True)
    (tmp_path / "src.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "cycle-0"],
        cwd=tmp_path, check=True,
    )
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        f"ci:\n  fast: 'true'\n  doc: 'true'\n  checks: {checks}\n"
    )
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            target = tmp_path / fix_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixed\n")
            subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                cwd=tmp_path, check=True,
            )
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
        script = [parse_text_contract(MUST_FIX_TEXT), None]
        idx = fn.calls
        fn.calls += 1
        result = script[idx] if idx < len(script) and script[idx] is not None else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["src.py", fix_path], base_branch="base",
    )
    assert result.verdict == "PASS"
    return reports


def test_a_markdown_only_fix_runs_ci_doc_on_a_branch_that_already_changed_source(tmp_path, rust_dev_prompts, monkeypatch):
    """The fix cycle's own diff picks the check: the source already on the
    branch passed its own check when it landed, and `ci.full` re-checks the
    whole branch before the PR opens."""
    reports = _ci_kind_for_a_fix_on_a_source_branch(tmp_path, monkeypatch, "docs/plan.md")
    assert any("dev fix c1: running doc CI check" in m for m in reports)
    assert not any("running source CI check" in m for m in reports)


def test_a_source_fix_still_runs_ci_fast_on_that_branch(tmp_path, rust_dev_prompts, monkeypatch):
    reports = _ci_kind_for_a_fix_on_a_source_branch(tmp_path, monkeypatch, "lib/util.py")
    assert any("dev fix c1: running source CI check" in m for m in reports)


def test_ci_checks_pr_skips_the_review_fix_ci(tmp_path, rust_dev_prompts, monkeypatch):
    """`ci.full` re-checks the whole branch before the PR opens."""
    reports = _ci_kind_for_a_fix_on_a_source_branch(tmp_path, monkeypatch, "lib/util.py", checks="pr")
    assert not any("running source CI check" in m for m in reports)
    assert any("skipped by ci.checks=pr" in m for m in reports)


def test_ci_doc_unconfigured_does_not_fall_back_to_ci_fast_when_the_live_diff_is_markdown_only(tmp_path, rust_dev_prompts):
    """`ci.doc` unset for a markdown-only live diff skips the gate entirely
    -- it must never fall back to `ci.fast` (that command may try to build
    source a markdown-only diff does not have)."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  fast: exit 1\n")

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            (tmp_path / "docs").mkdir(exist_ok=True)
            (tmp_path / "docs" / "plan.md").write_text("v2 -- fix, never reverted\n")
            import subprocess

            subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                cwd=tmp_path, check=True,
            )
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
        script = [
            parse_text_contract(MUST_FIX_TEXT),
            None,  # the fix dispatch, handled above
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
        ]
        idx = fn.calls
        fn.calls += 1
        result = script[idx] if idx < len(script) and script[idx] is not None else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["docs/plan.md"], base_branch="base",
    )
    assert result.verdict == "PASS"
    fix_result = next(r for r in result.role_results if r.role == "backend")
    assert fix_result.error_detail is None  # ci.fast never ran, so no ci-fast failure recorded
    assert (tmp_path / "docs" / "plan.md").read_text() == "v2 -- fix, never reverted\n"


def test_ci_gate_skips_entirely_when_the_live_diff_is_neither_source_nor_markdown(tmp_path, rust_dev_prompts):
    """A fix cycle whose live diff is only config/asset files (`.json`
    here) runs neither `ci.fast` nor `ci.doc` -- both are configured for
    source/doc, and this change is neither (target-dev-plugins parity)."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  fast: exit 1\n  doc: exit 1\n")

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            (tmp_path / "config.json").write_text("{\"v\": 2}\n")
            import subprocess

            subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                cwd=tmp_path, check=True,
            )
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=Path("/dev/null"))
        script = [
            parse_text_contract(MUST_FIX_TEXT),
            None,  # the fix dispatch, handled above
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
            parse_text_contract(PASS_TEXT),
        ]
        idx = fn.calls
        fn.calls += 1
        result = script[idx] if idx < len(script) and script[idx] is not None else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=["config.json"], base_branch="base",
    )
    assert result.verdict == "PASS"
    fix_result = next(r for r in result.role_results if r.role == "backend")
    assert fix_result.error_detail is None  # neither gate ran -- both were configured to fail
    assert (tmp_path / "config.json").read_text() == '{"v": 2}\n'


# --- PR 5 fix: `ModelUnavailableAbort` crossing into `orchestrate.py` ------

def test_orchestrate_converts_a_final_stage_model_unavailable_abort_to_a_blocked_outcome(tmp_path):
    """`pr_cycle.run_role()` (via `final_phase.py`'s own `run_role_fn=run_role`
    default) can raise `ModelUnavailableAbort` from a dispatch INSIDE the
    final stage (sync/final_audit/ship-fix), not just from `run_pr_cycle()`'s
    own review/scan dispatches -- `run_pr_cycle()` already converts its OWN
    occurrences into an ordinary ABORT `CycleResult`, but nothing inside
    `final_phase.py` catches this for ITS dispatches. Left unhandled it would
    propagate straight out of `orchestrate._process_unit()`, through
    `run_plan()`, crashing the whole plan run instead of reporting exactly
    ONE unit as `blocked` the way every other environment failure in this
    pipeline already does."""
    from reasona import orchestrate
    from reasona.pr_cycle import CycleResult, ModelUnavailableAbort

    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("dev-profile: rust-dev\n")

    plan = (
        "---\n"
        "plan: single\n"
        "pr_units:\n"
        "  - index: 1\n"
        "    title: \"only unit\"\n"
        "    files: [src/a.rs]\n"
        "---\n\n"
        "## PR 1: only unit\n\n"
        "- [ ] do it\n"
    )

    def cycle_fn(**kw):
        return CycleResult(verdict="PASS", stage="scan", reason="clean")

    def final_stage_fn(**kw):
        raise ModelUnavailableAbort(
            None, reason="model unavailable for role 'backend' (claude:sonnet:high): usage limit",
            model=_RESOLVED["dev"],
        )

    result = orchestrate.run_plan(
        workdir=repo, plan_name="testplan", plan_text=plan, resolved=_RESOLVED,
        rundir=tmp_path / "run", ship=True,
        run_pr_cycle_fn=cycle_fn, final_stage_fn=final_stage_fn,
        ensure_worktree_fn=lambda workdir, plan_name, stage_name, *, base: (
            workdir, f"reasona/{plan_name}/{stage_name}",
        ),
        remove_worktree_fn=lambda workdir, plan_name, stage_name: None,
        dispatch_cycle0_fn=lambda **kw: (True, "ok"),
        warm_sessions_fn=lambda **kw: (True, "ok"),
    )

    assert len(result.outcomes) == 1
    outcome = result.outcomes[0]
    assert outcome.status == "blocked"
    assert "usage limit" in outcome.reason


# --- session reuse (docs/plans/01-2-session-reuse.md PR 5) ------------------


def test_session_index_for_reviewer_and_recheck_labels():
    # single-reviewer / non-fan-out roles are always index 1
    assert _session_index_for(None, "backend") == 1
    assert _session_index_for("backend-escalated", "backend") == 1
    assert _session_index_for(None, "bugbot") == 1
    # `_dispatch_reviewer_set()`'s own numbering
    assert _session_index_for("reviewer", "reviewer") == 1
    assert _session_index_for("reviewer_2", "reviewer") == 2
    assert _session_index_for("ocr_reviewer", "reviewer") == 1
    assert _session_index_for("ocr_reviewer_3", "reviewer") == 3
    # an evidence-correction dispatch resolves to its PARENT reviewer's index
    assert _session_index_for("reviewer_3-evidence-correction-1", "reviewer") == 3


def test_resolve_unit_session_anchors_storage_to_repo_workdir_not_the_unit_worktree(tmp_path):
    """`claude` is `warmup_required = False`, so `resolve_unit_session()`
    alone writes no entry (PR 1's own split) -- confirming with
    `agent_dispatch.confirm_session()`, the way `pr_cycle.run_role()` does
    after a successful dispatch, is what anchors it under `repo_workdir`
    and lets a later resolution reuse it."""
    unit_workdir = tmp_path / "unit"
    repo_workdir = tmp_path / "repo"
    unit_workdir.mkdir()
    repo_workdir.mkdir()
    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")

    resolution = resolve_unit_session(
        model=model, phase="main", index=1, naming_index=1, workdir=unit_workdir, repo_workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", rundir=tmp_path / "run",
    )
    assert resolution.session_id
    assert resolution.new_session is True
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None
    # never written under the unit's own worktree -- that gets deleted on ship
    assert not (unit_workdir / ".reasona").exists()

    agent_dispatch.confirm_session(
        model=model, role=model.role, phase="main", workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", index=1,
        session_id=resolution.session_id, created_in=unit_workdir,
    )
    stored = session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1)
    assert stored is not None
    assert stored["session_id"] == resolution.session_id
    assert stored["created_in"] == str(unit_workdir)
    assert not (unit_workdir / ".reasona").exists()

    second = resolve_unit_session(
        model=model, phase="main", index=1, naming_index=1, workdir=unit_workdir, repo_workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", rundir=tmp_path / "run",
    )
    assert second.session_id == resolution.session_id
    assert second.new_session is False


def test_resolve_unit_session_two_phases_of_the_same_dev_role_keep_separate_entries(tmp_path):
    """The CRITICAL defect this regresses: `resolve_unit_session()` used to
    derive `phase` from `_WARMUP_NAMING[model.role]` instead of taking the
    caller's own -- every fix dispatch resolves `model.role == "dev"`
    regardless of phase, so a `main` fix and a `bugbot` fix collapsed onto
    one entry, `sessions/main-dev-1.json`, no matter which phase asked.
    `claude` writes no entry until confirmed (PR 1), so each phase's
    resolution is confirmed here the way `pr_cycle.run_role()` would after
    a successful dispatch, before checking the two stayed separate."""
    repo_workdir = tmp_path / "repo"
    repo_workdir.mkdir()
    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")

    main_resolution = resolve_unit_session(
        model=model, phase="main", index=1, naming_index=1, workdir=tmp_path / "unit", repo_workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", rundir=tmp_path / "run",
    )
    agent_dispatch.confirm_session(
        model=model, role=model.role, phase="main", workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", index=1, session_id=main_resolution.session_id,
    )
    bugbot_resolution = resolve_unit_session(
        model=model, phase="bugbot", index=1, naming_index=1, workdir=tmp_path / "unit", repo_workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", rundir=tmp_path / "run",
    )
    agent_dispatch.confirm_session(
        model=model, role=model.role, phase="bugbot", workdir=repo_workdir,
        plan_name="plan", stage_name="pr-1", index=1, session_id=bugbot_resolution.session_id,
    )
    assert main_resolution.session_id != bugbot_resolution.session_id
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1)["session_id"] == main_resolution.session_id
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "bugbot", "dev", 1)["session_id"] == bugbot_resolution.session_id


def test_resolve_unit_session_final_audit_never_touches_the_store(tmp_path):
    model = ResolvedModel("final_audit", "opus", "claude", "high", "default")
    resolution = resolve_unit_session(
        model=model, phase="final", index=1, naming_index=1, workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo",
        plan_name="plan", stage_name="pr-1", rundir=tmp_path / "run",
    )
    assert resolution.session_id == ""
    assert not session_store.session_dir(tmp_path / "repo", "plan", "pr-1").exists()


def test_resolve_unit_session_ocr_never_touches_the_store(tmp_path):
    model = ResolvedModel("review", "n/a", "ocr", "high", "default")
    resolution = resolve_unit_session(
        model=model, phase="main", index=1, naming_index=1, workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo",
        plan_name="plan", stage_name="pr-1", rundir=tmp_path / "run",
    )
    assert resolution.session_id == ""
    assert not session_store.session_dir(tmp_path / "repo", "plan", "pr-1").exists()


def _resolved_for_warmup(**overrides):
    base = {
        "dev": ResolvedModel("dev", "m", "claude", "high", "default"),
        "review": ResolvedModel("review", "m", "codex", "high", "default"),
        "recheck": ResolvedModel("recheck", "m", "codex", "high", "default"),
        "bugbot": ResolvedModel("bugbot", "m", "codex", "high", "default"),
        "compliance": ResolvedModel("compliance", "m", "codex", "high", "default"),
    }
    base.update(overrides)
    return base


def test_warmup_targets_excludes_dev_claude_and_ocr_reviewers():
    """`claude` (`warmup_required = False`) and `ocr` (`supports_session =
    False`) have nothing a THROWAWAY warmup dispatch could establish ahead
    of time -- pre-resolving either would consume `resolve_session()`'s
    one-time create-vs-continue decision on a call whose result is then
    discarded, so their real first dispatch never appears in this batch."""
    resolved = _resolved_for_warmup(
        review_all=[
            ResolvedModel("review", "m", "codex", "high", "default"),
            ResolvedModel("review", "m", "ocr", "high", "default"),
        ],
    )
    targets = _warmup_targets(resolved, files=None)
    adapters = [m.adapter for _, _, m in targets]
    assert "claude" not in adapters  # dev
    assert "ocr" not in adapters
    assert adapters.count("codex") == 4  # 1 review_all element + recheck + bugbot + compliance


def test_warmup_targets_numbers_review_all_the_same_way_dispatch_does_when_ocr_leads():
    """Regression: `[ocr, codex, opencode]` used to warm `codex` (the
    second LIST element) under index 2 -- a bare positional
    `enumerate(..., start=1)` counted the leading `ocr` too -- while
    `_dispatch_reviewer_set()` dispatches `codex` as index 1 (`ocr` counts
    against its own separate `ocr_idx`, never `review_idx`). That off-by-one
    handed `opencode` (dispatched as index 2) the session `codex`'s own
    warmup had actually minted. `_warmup_targets()` must number a
    `review_all`/`recheck_all` fan-out through the SAME
    `_number_reviewer_elements()` + `_session_index_for()` pair
    `_dispatch_reviewer_set()` itself resolves a real dispatch's index
    through, so the two can never diverge again."""
    review_all = [
        ResolvedModel("review", "m", "ocr", "high", "default"),
        ResolvedModel("review", "m", "codex", "high", "default"),
        ResolvedModel("review", "m", "opencode", "high", "default"),
    ]
    resolved = _resolved_for_warmup(review_all=review_all)

    targets = _warmup_targets(resolved, files=None)
    warmed_index_by_adapter = {m.adapter: i for _, i, m in targets if m.role == "review"}

    dispatch_index_by_adapter = {
        model.adapter: _session_index_for(label, role)
        for role, label, model, is_ocr in _number_reviewer_elements(review_all)
        if not is_ocr
    }

    assert warmed_index_by_adapter == dispatch_index_by_adapter
    assert warmed_index_by_adapter == {"codex": 1, "opencode": 2}


def test_warmup_targets_names_by_fan_out_position_not_by_session_index():
    """The naming index and the session index are two different numbers for
    one element, and a warmup has to carry BOTH. `[ocr, codex, opencode]`
    dispatches as review1/review2/review3 by POSITION
    (`_dispatch_reviewer_set()`'s own `enumerate(entries, start=1)`), while
    `codex`/`opencode` resolve their SESSIONS as index 1 and 2 (`ocr` counts
    against its own `ocr_idx`). Feeding the session number to the file name
    put `codex`'s warmup log on `main-warmup-review1-...` next to `ocr`'s own
    `main-c1-review1-...` cycle log -- one `index` field meaning two things in
    one run directory."""
    review_all = [
        ResolvedModel("review", "m", "ocr", "high", "default"),
        ResolvedModel("review", "m", "codex", "high", "default"),
        ResolvedModel("review", "m", "opencode", "high", "default"),
    ]
    resolved = _resolved_for_warmup(review_all=review_all)

    targets = [(n, i, m) for n, i, m in _warmup_targets(resolved, files=None) if m.role == "review"]
    assert [(n, i, m.adapter) for n, i, m in targets] == [
        (2, 1, "codex"),
        (3, 2, "opencode"),
    ]

    # The positions `_dispatch_reviewer_set()` really names its dispatches
    # under -- the warmup log has to land on the same ones.
    dispatch_positions = {
        model.adapter: position
        for position, (_role, _label, model, _is_ocr) in enumerate(
            _number_reviewer_elements(review_all), start=1,
        )
    }
    assert {m.adapter: n for n, _i, m in targets} == {
        "codex": dispatch_positions["codex"], "opencode": dispatch_positions["opencode"],
    }

    names = [_warmup_log_path_for(Path("/run"), phase="main", model=m, naming_index=n).name for n, _i, m in targets]
    assert names == [
        "main-warmup-review2-log_codex_m_high.log",
        "main-warmup-review3-log_opencode_m_high.log",
    ]


def test_warmup_targets_numbers_each_bugbot_all_element():
    resolved = _resolved_for_warmup(
        bugbot_all=[
            ResolvedModel("bugbot", "m1", "codex", "high", "default"),
            ResolvedModel("bugbot", "m2", "codex", "high", "default"),
        ],
    )

    bugbots = [(n, i, m.model) for n, i, m in _warmup_targets(resolved, files=["src/a.rs"]) if m.role == "bugbot"]

    assert bugbots == [(1, 1, "m1"), (2, 2, "m2")]


def test_warmup_targets_skips_bugbot_for_a_docs_only_unit():
    resolved = _resolved_for_warmup()
    targets = _warmup_targets(resolved, files=["README.md"])
    assert all(m.role != "bugbot" for _, _, m in targets)
    targets_with_code = _warmup_targets(resolved, files=["src/a.rs"])
    assert any(m.role == "bugbot" for _, _, m in targets_with_code)


def test_warmup_targets_numbers_review_all_and_recheck_all_independently_by_index():
    resolved = _resolved_for_warmup(
        review_all=[
            ResolvedModel("review", "m1", "codex", "high", "default"),
            ResolvedModel("review", "m2", "codex", "high", "default"),
        ],
        recheck_all=[ResolvedModel("recheck", "m3", "codex", "high", "default")],
    )
    targets = _warmup_targets(resolved, files=None)
    review_targets = [(i, m) for _, i, m in targets if m.role == "review"]
    recheck_targets = [(i, m) for _, i, m in targets if m.role == "recheck"]
    assert [i for i, _ in review_targets] == [1, 2]
    assert [i for i, _ in recheck_targets] == [1]


def test_warm_unit_sessions_warms_every_target_concurrently(tmp_path):
    """Sequential warmups of N reviewers would serialize N times the
    warmup budget for no reason -- every target must be IN FLIGHT at once,
    proven here by a barrier that only releases once every target has
    actually started (a sequential caller would deadlock this test)."""
    import threading

    resolved = _resolved_for_warmup(
        review_all=[
            ResolvedModel("review", "m1", "codex", "high", "default"),
            ResolvedModel("review", "m2", "codex", "high", "default"),
        ],
    )
    targets = _warmup_targets(resolved, files=None)
    barrier = threading.Barrier(len(targets), timeout=5)
    calls = []

    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None, now_fn=None):
        calls.append((role, index))
        barrier.wait()
        return agent_dispatch.SessionResolution(session_id=f"{role}-{index}", new_session=False)

    ok, reason = warm_unit_sessions(
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan",
        stage_name="pr-1", resolved=resolved, rundir=tmp_path / "run",
        resolve_session_fn=fake_resolve_session_fn,
    )
    assert ok, reason
    assert len(calls) == len(targets)


def test_warm_unit_sessions_names_the_failing_role_and_resolved_spec(tmp_path):
    resolved = _resolved_for_warmup()

    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None, now_fn=None):
        if role == "review":
            return warmup.WarmupOutcome(
                ok=False, tool="codex", spec="codex:m:high", reason="warmup exited 1",
            )
        return agent_dispatch.SessionResolution(session_id=f"{role}-{index}", new_session=False)

    ok, reason = warm_unit_sessions(
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan",
        stage_name="pr-1", resolved=resolved, rundir=tmp_path / "run",
        resolve_session_fn=fake_resolve_session_fn,
    )
    assert not ok
    assert "review" in reason
    assert "codex:m:high" in reason
    assert "warmup exited 1" in reason


def _warm_with_one_role_failing(tmp_path, failing_role, markers, **resolved):
    """`markers` are the failed `WarmupOutcome`'s marker fields set true:
    `"at_capacity"`, `"timed_out"`, or both."""
    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None, now_fn=None):
        if role == failing_role:
            return warmup.WarmupOutcome(
                ok=False, tool="codex", spec="codex:m:high", reason="warmup exited 1", **{m: True for m in markers},
            )
        return agent_dispatch.SessionResolution(session_id=f"{role}-{index}", new_session=False)

    return warm_unit_sessions(
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan",
        stage_name="pr-1", resolved=_resolved_for_warmup(**resolved), rundir=tmp_path / "run",
        resolve_session_fn=fake_resolve_session_fn,
    )


@pytest.mark.parametrize("role", ["dev", "review", "recheck", "bugbot", "compliance"])
def test_warm_unit_sessions_does_not_block_on_a_role_at_capacity(tmp_path, role):
    """Whether the unit can go on without that role is decided where it is
    dispatched. The warmup batch only prepares sessions, and that role's
    first dispatch warms it again."""
    ok, reason = _warm_with_one_role_failing(
        tmp_path, role, ("at_capacity",), dev=ResolvedModel("dev", "m", "codex", "high", "default"),
    )
    assert ok, reason


@pytest.mark.parametrize("role", ["dev", "review", "recheck", "bugbot", "compliance"])
def test_warm_unit_sessions_leaves_a_timed_out_role_to_its_first_dispatch(tmp_path, role, capsys):
    """A provider that sends nothing for the whole timeout held the unit
    back here, before dev's cycle 0 ran, though it often answers again
    within the cycle-0 dispatch. The role's first dispatch warms it again
    and blocks the unit there if it still cannot start."""
    ok, reason = _warm_with_one_role_failing(
        tmp_path, role, ("timed_out",), dev=ResolvedModel("dev", "m", "codex", "high", "default"),
    )
    assert ok, reason
    assert f"warmup: {role} index 1 (codex:m:high) timed out -- left for its first dispatch" in capsys.readouterr().err


def test_warm_unit_sessions_leaves_a_timeout_that_also_reports_capacity_as_at_capacity(tmp_path, capsys):
    """A try can print the capacity notice and then hang until killed; its
    outcome carries both markers. It was left to the first dispatch as
    capacity before timeouts were, and still is."""
    ok, reason = _warm_with_one_role_failing(
        tmp_path, "review", ("at_capacity", "timed_out"), dev=ResolvedModel("dev", "m", "codex", "high", "default"),
    )
    assert ok, reason
    assert "warmup: review index 1 (codex:m:high) at capacity -- left for its first dispatch" in capsys.readouterr().err


def _record_on_capacity(monkeypatch, tmp_path) -> dict[str, list]:
    """What each role's `warmup.warm()` call was told to do at capacity."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "unit").mkdir()
    (tmp_path / "repo").mkdir()
    seen: dict[str, list] = {}

    def fake_warm(*, model, workdir, log_path, limits=None, on_capacity):
        seen.setdefault(model.role, []).append(on_capacity)
        return warmup.WarmupOutcome(
            ok=False, tool=model.adapter, spec="codex:m:high", reason="warmup exited 1", at_capacity=True,
        )

    monkeypatch.setattr(warmup, "warm", fake_warm)
    return seen


_CODEX_DEV = ResolvedModel("dev", "m", "codex", "high", "default")


def test_the_warmup_batch_waits_on_no_role_at_capacity(tmp_path, monkeypatch):
    """Half an hour here held cycle 0 back, and the role's first dispatch
    waited the same half hour again."""
    seen = _record_on_capacity(monkeypatch, tmp_path)

    ok, reason = warm_unit_sessions(
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan",
        stage_name="pr-1", resolved=_resolved_for_warmup(dev=_CODEX_DEV), rundir=tmp_path / "run",
    )

    assert ok, reason
    assert set(seen) == {"dev", "review", "recheck", "bugbot", "compliance"}
    assert all(told == [warmup.OnCapacity.RETURN] for told in seen.values())


def test_a_dispatch_s_own_warmup_waits_on_capacity(tmp_path, monkeypatch):
    seen = _record_on_capacity(monkeypatch, tmp_path)

    resolve_unit_session(
        model=_CODEX_DEV, phase="main", index=1, naming_index=1,
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan", stage_name="pr-1",
        rundir=tmp_path / "run",
    )

    assert seen == {"dev": [warmup.OnCapacity.WAIT]}


def test_warm_unit_sessions_reports_a_raised_exception_as_a_blocked_result(tmp_path):
    """A warmup thread's own bug (e.g. an unregistered adapter reaching
    `registry.get()`) must not crash the whole run -- `fut.result()`
    re-raises whatever the thread raised, and this must be caught the same
    way an unusable worktree already is, converted into an ordinary
    `(False, reason)` failure."""
    resolved = _resolved_for_warmup()

    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None, now_fn=None):
        if role == "review":
            raise RuntimeError("boom")
        return agent_dispatch.SessionResolution(session_id=f"{role}-{index}", new_session=False)

    ok, reason = warm_unit_sessions(
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan",
        stage_name="pr-1", resolved=resolved, rundir=tmp_path / "run",
        resolve_session_fn=fake_resolve_session_fn,
    )
    assert not ok
    assert "review" in reason
    assert "boom" in reason


def test_warm_unit_sessions_still_warms_the_dev_target_under_the_main_phase(tmp_path):
    """Negative half of PR 5 Tests, at the pre-cycle-0 warmup batch:
    `warm_unit_sessions()` has no dispatch phase of its own, so it must
    keep resolving `dev`'s session under `main` (`_WARMUP_NAMING["dev"][0]`)
    -- unaffected by `resolve_unit_session()` now taking `phase` as the
    caller's own rather than deriving it from `model.role`. `dev` is
    overridden to `codex` -- the fixture's own default `claude` has
    `warmup_required = False` and is filtered out of this batch entirely
    (`test_warmup_targets_excludes_dev_claude_and_ocr_reviewers`), which
    would make this test vacuously true for the one role it exists to
    check."""
    resolved = _resolved_for_warmup(dev=ResolvedModel("dev", "m", "codex", "high", "default"))
    recorded = {}

    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None, now_fn=None):
        recorded[role] = phase
        return agent_dispatch.SessionResolution(session_id=f"{role}-{index}", new_session=False)

    ok, reason = warm_unit_sessions(
        workdir=tmp_path / "unit", repo_workdir=tmp_path / "repo", plan_name="plan",
        stage_name="pr-1", resolved=resolved, rundir=tmp_path / "run",
        resolve_session_fn=fake_resolve_session_fn,
    )
    assert ok, reason
    assert recorded["dev"] == "main"
    assert recorded["review"] == "main"
    assert recorded["bugbot"] == "bugbot"
    assert recorded["compliance"] == "compliance"


def test_run_role_resolves_two_phases_of_a_dev_fix_to_two_different_entries(tmp_path, monkeypatch):
    """Positive half of PR 5 Tests -- "two phases dispatching the same
    role/index resolve two distinct entries and two distinct ids" -- driven
    through the REAL `pr_cycle.run_role()`, not `resolve_unit_session()`
    called by hand. This is the gap the CRITICAL findings identified: every
    prior test exercising this asserted against a hand-written `phase=`,
    never against what a real fix dispatch's own `phase` argument produces."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    recorded_phases = []

    def recording_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None, now_fn=None):
        recorded_phases.append(phase)
        return agent_dispatch.SessionResolution(session_id=f"sess-{phase}", new_session=False)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=tmp_path / "repo",
        resolve_session_fn=recording_resolve_session_fn,
    )
    run_role(cycle=1, phase="main", **common)
    run_role(cycle=1, phase="bugbot", **common)

    assert recorded_phases == ["main", "bugbot"]


def test_run_role_resumes_the_same_dev_session_across_two_dispatches(tmp_path, monkeypatch):
    """A plain dev cycle-0-shaped dispatch and a LATER dev fix dispatch --
    both dispatched via `run_role()` under `role="backend"` -- must resume
    the SAME `model.role == "dev"` session rather than each minting its
    own."""
    captured = []

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured.append((session_id, new_session))
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=tmp_path / "repo",
    )
    run_role(cycle=1, **common)
    run_role(cycle=2, **common)

    assert len(captured) == 2
    (sid1, new1), (sid2, new2) = captured
    assert sid1 and sid1 == sid2
    assert new1 is True
    assert new2 is False


# ---- `run_role()` confirms a new session after a successful dispatch (PR 1) --


def test_run_role_confirms_a_new_session_with_the_unit_workdir_as_created_in(tmp_path, monkeypatch):
    """`claude` is `warmup_required = False`: `resolve_session()` above
    withholds the entry, so this dispatch actually SUCCEEDING is the only
    thing that ever writes one -- and it must record the directory THIS
    dispatch ran in (the unit's own worktree), not the storage anchor
    (`repo_workdir`)."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    unit_workdir = tmp_path / "unit"
    repo_workdir = tmp_path / "repo"
    run_role(
        workdir=unit_workdir, role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=repo_workdir,
    )

    stored = session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1)
    assert stored is not None
    assert stored["created_in"] == str(unit_workdir)


def test_run_role_does_not_confirm_a_new_session_after_a_failed_dispatch(tmp_path, monkeypatch):
    """A dispatch that carried `new_session=True` and then failed (nonzero
    exit) must leave no entry behind -- the next resolution mints a fresh
    id and tries again, rather than resuming a conversation this dispatch
    may never have actually created."""
    captured = []

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured.append((session_id, new_session))
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    repo_workdir = tmp_path / "repo"
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=repo_workdir,
    )
    run_role(cycle=1, **common)

    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None

    run_role(cycle=2, **common)

    (sid1, new1), (sid2, new2) = captured
    assert new1 is True
    assert new2 is True  # the next resolution creates again rather than resuming
    assert sid2 != sid1  # a freshly minted id, not the failed dispatch's


def test_run_role_never_confirms_a_reused_session(tmp_path, monkeypatch):
    """A dispatch resuming an already-confirmed session (`new_session ==
    False`) has nothing new to confirm -- `confirm_session()` would be a
    no-op there anyway, but this pins that the call site does not even try,
    by confirming `warmed_at` never moves off the original confirm."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    repo_workdir = tmp_path / "repo"
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=repo_workdir,
    )
    run_role(cycle=1, **common)
    first_warmed_at = session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1)["warmed_at"]
    run_role(cycle=2, **common)
    second_warmed_at = session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1)["warmed_at"]

    assert first_warmed_at == second_warmed_at


def test_run_role_does_not_confirm_a_zero_exit_transient_dispatch(tmp_path, monkeypatch):
    """A locally minted `claude`/`muse` dispatch that exits 0 with an
    essentially-empty log classifies TRANSIENT (`_empty_kind()`'s first-
    offense case), not COMPLETED -- `dispatch.ok` alone is true, but that
    is not positive evidence the conversation this id names was ever
    established. Confirming here would store an id the next resolution
    then resumes as though it existed, exactly the tombstone this PR
    closes -- only reachable from the other direction (a nonzero exit)."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(
            returncode=0, stderr_tail="",
            classification=agent_dispatch.DispatchClassification(agent_dispatch.DispatchKind.TRANSIENT),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    repo_workdir = tmp_path / "repo"
    run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=repo_workdir,
    )

    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None


def test_run_role_does_not_confirm_a_zero_exit_marker_dispatch(tmp_path, monkeypatch):
    """A locally minted dispatch can exit 0 and still classify
    MODEL_UNAVAILABLE (an exhaustion/auth marker in its own log) -- the
    hard-blocker abort below fires either way, but the confirm must never
    run first: this pins that no entry lands even transiently before that
    abort unwinds."""
    from reasona.pr_cycle import ModelUnavailableAbort

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(
            returncode=0, stderr_tail="",
            classification=agent_dispatch.DispatchClassification(
                agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="usage limit",
            ),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    repo_workdir = tmp_path / "repo"
    try:
        run_role(
            workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
            rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
            repo_workdir=repo_workdir,
        )
    except ModelUnavailableAbort:
        pass

    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None


def test_run_role_reads_dispatch_timeout_limits_from_repo_workdir_not_the_worktree(tmp_path, monkeypatch):
    """`pr_cycle.run_role()` resolves `run_plan:` fresh every dispatch and
    passes it through to `agent_dispatch.run_role()` as `limits` -- read
    from `repo_workdir` (the top-level repo), never `workdir` (this unit's
    own worktree, whose `.reasona/reasona.yml` is only a synced copy),
    same split every other live `run_plan` read in this project makes."""
    captured = {}

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured["limits"] = limits
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    unit_worktree = tmp_path / "worktree"
    unit_worktree.mkdir()
    top_level_repo = tmp_path / "repo"
    (top_level_repo / ".reasona").mkdir(parents=True)
    (top_level_repo / ".reasona" / "reasona.yml").write_text(
        "run_plan:\n  dev_dispatch_timeout_s: 9000\n"
    )

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    run_role(
        workdir=unit_worktree, repo_workdir=top_level_repo, role="backend", title="t",
        prompt="p", model=model, rundir=tmp_path / "run", cycle=1,
    )

    assert captured["limits"]["dev_dispatch_timeout_s"] == 9000


def test_run_role_no_extractable_answer_after_a_clean_exit_is_inconclusive_not_error(tmp_path, monkeypatch):
    """Real incident (01-4-review-ship-hardening pr-1, 2026-08-27; the
    identical pattern independently reproduced on project-e's own ocr reviewer,
    2026-08-27): the dispatch completed a full turn -- `dispatch exit=0`,
    real substantive content in its own log -- but the log carried no
    extractable final-answer event (originally: never wrote the
    role-written handoff file this project has since stopped asking for --
    see `_build_role_description()`'s own docstring). `dispatch.
    classification.kind is MODEL_UNAVAILABLE` (marker match / repeated-
    empty-dispatch pattern) is the confident signal for a genuinely
    unavailable model, checked above this branch and absent here. Without
    that marker, a clean exit with nothing extractable is an ambiguous
    one-off, not evidence the role/model itself is down, so it must get
    the SAME bounded retry `INCONCLUSIVE` already gives a verification
    failure -- never the immediate `role/model unavailable -- hard
    blocker, never swap` abort `RoleStatus.ERROR` earns via `cycle_gate.
    evaluate()`'s `gate == "ERROR"` branch."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("substantive completed output, but no type:\"result\" event in it\n")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="compliance", index=1, title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=4,
    )
    assert result.review_result.role_status is RoleStatus.INCONCLUSIVE
    assert "no extractable final answer" in result.error_detail
    assert (tmp_path / "run" / "main-c4-review1-out_claude_sonnet_high.txt").read_text() == ""


#: project-d plan 01 pr-19 (2026-09-23): dev's fix dispatch ended on this
#: and it was recorded as dev's report, with nothing fixed.
_REVOKED_RESULT = {
    "type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
    "api_error_status": 401,
    "result": "Failed to authenticate. API Error: 401 OAuth access token has been revoked.",
}


def _run_role_on_log(tmp_path, monkeypatch, events, *, role="backend", rc=1):
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        return agent_dispatch.DispatchResult(returncode=rc, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)
    return run_role(
        workdir=tmp_path / "unit", role=role, index=None if role == "backend" else 1, title="t", prompt="p",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", cycle=1,
    )


def test_run_role_does_not_take_a_failed_turn_for_an_answer(tmp_path, monkeypatch):
    """The CLI's own error text is not what the role had to say. Nothing is
    handed over as its answer, and the failure is named."""
    result = _run_role_on_log(tmp_path, monkeypatch, [_REVOKED_RESULT])

    assert result.review_result.role_status is RoleStatus.ERROR
    assert result.raw_output_path.read_text() == ""
    assert _REVOKED_RESULT["result"] in result.error_detail


def test_run_role_still_takes_the_answer_of_a_turn_that_completed(tmp_path, monkeypatch):
    """A nonzero exit alone does not make an answer untrustworthy -- only
    the CLI saying the turn failed does."""
    answer = {"type": "result", "subtype": "success", "is_error": False, "result": "- fixed: src/a.rs:10 foo"}

    result = _run_role_on_log(tmp_path, monkeypatch, [answer])

    assert result.review_result.role_status is RoleStatus.COMPLETE
    assert result.raw_output_path.read_text() == "- fixed: src/a.rs:10 foo"


def _turn(text):
    return {"type": "result", "subtype": "success", "is_error": False, "result": text}


_REVIEW = "MUST_FIX:\n- [HIGH] src/a.rs:10 foo\n  || contract: c\n  || scenario: s\n  || fix: f\n\nVERDICT: FAIL"
_NOTE = "The background wait ended. Nothing changed, and the report above stands."


def test_run_role_takes_the_review_when_a_note_followed_it(tmp_path, monkeypatch):
    """project-d plan 07 pr-21: a background command finished after the
    reviewer had answered, the CLI ran one more turn for it, and that
    turn's note was the dispatch's answer. The review was in the log."""
    result = _run_role_on_log(tmp_path, monkeypatch, [_turn(_REVIEW), _turn(_NOTE)], role="reviewer", rc=0)

    assert result.raw_output_path.read_text() == _REVIEW
    assert len(result.review_result.must_fix) == 1


def test_run_role_takes_devs_account_when_a_note_followed_it(tmp_path, monkeypatch):
    """Same plan, dev's fix: the `fixed:` lines were in the turn before the
    note, and the account read from the note was empty."""
    report = "Rotated the token.\n\n- fixed: src/a.rs:10 foo"

    result = _run_role_on_log(tmp_path, monkeypatch, [_turn("Working on it."), _turn(report), _turn(_NOTE)], rc=0)

    assert result.raw_output_path.read_text() == report


@pytest.mark.parametrize(("turns", "answer"), [
    pytest.param(["I will read the diff first.", _REVIEW], _REVIEW, id="progress-then-the-review"),
    pytest.param([_REVIEW, "MUST_FIX:\n\nADVISORY:\n\nVERDICT: PASS"], "MUST_FIX:\n\nADVISORY:\n\nVERDICT: PASS",
                 id="a-review-then-its-revision"),
    pytest.param(["Implemented the parser.", _NOTE], _NOTE, id="prose-then-prose"),
    pytest.param([_REVIEW], _REVIEW, id="one-turn"),
])
def test_run_role_takes_the_last_turn_otherwise(tmp_path, monkeypatch, turns, answer):
    """The last turn is the answer whenever it reads as one, and whenever
    no turn does: a later review replaces an earlier one, and prose with no
    contract to tell it by is taken as it always was."""
    result = _run_role_on_log(tmp_path, monkeypatch, [_turn(t) for t in turns], role="reviewer", rc=0)

    assert result.raw_output_path.read_text() == answer


def test_run_role_missing_output_after_a_nonzero_exit_is_still_error(tmp_path, monkeypatch):
    """The other half of the same distinction -- a genuinely nonzero exit
    with no output file is still treated as ERROR (unchanged), since a
    real crash is not the ambiguous "agent forgot the handoff step" case
    the fix above carves out."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("crashed\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="compliance", index=1, title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1,
    )
    assert result.review_result.role_status is RoleStatus.ERROR


# --- `run_role()` classifies `SESSION_LOST` through a post-failure probe --
# (docs/plans/09-session-liveness.md PR 3) -- the first case below is not a
# stub: it writes a REAL `claude` entry into a store under `tmp_path` and
# runs the production provider probe against it, the same shape
# `tests/agent/test_dispatch.py`'s own `probe_and_drop_session()` tests use.


def _claude_entry(tmp_path, monkeypatch, *, repo_workdir, role="dev", index=1, phase="main"):
    from reasona.agent.providers import claude as claude_provider

    created_in = str(tmp_path / "unit")
    config_root = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    project_dir = config_root / "projects" / claude_provider._encode_project_key(created_in)
    project_dir.mkdir(parents=True)
    id_file = project_dir / "sess-1.jsonl"
    id_file.write_text("{}\n")
    session_store.save_session(
        repo_workdir, "plan", "pr-1", phase, role, index, "sess-1",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )
    return id_file


def test_run_role_classifies_session_lost_through_the_production_provider(tmp_path, monkeypatch):
    """The conversation disappears DURING this dispatch -- present when
    `resolve_session()` reused it (so the entry is not warmed fresh), gone
    by the time this dispatch's own post-failure probe asks again."""
    repo_workdir = tmp_path / "repo"
    id_file = _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        assert session_id == "sess-1"  # reused, not warmed fresh
        id_file.unlink()  # the conversation vanishes during this dispatch
        log_path.write_text("substantive completed output, but no type:\"result\" event in it\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=repo_workdir,
    )

    assert result.review_result.role_status is RoleStatus.SESSION_LOST
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None


def test_run_role_provider_switch_does_not_misread_the_old_tools_entry(tmp_path, monkeypatch):
    """A role switches provider (`muse` -> `claude`). `resolve_session()`'s
    tool-mismatch path mints a fresh `claude` id locally without saving it
    (`claude`'s `warmup_required = False`), so the store still holds the
    OLD `muse` entry until `confirm_session()` replaces it. If the fresh
    dispatch produces no usable result, the post-failure probe must not ask
    `claude`'s provider about the stale `muse` id -- doing so would misread
    a possibly still-live muse conversation as this dispatch's own claude
    conversation being gone, and drop it besides. This is a REAL run
    through `agent_dispatch.probe_and_drop_session()` (only `resolve_
    session_fn` and the inner dispatch are stubbed), so the fix is proven
    at the same seam the false ABSENT would have come from -- `created_in`
    below names a REAL claude project directory that exists (so the
    pre-fix code would have asked `claude`'s real provider about
    `"muse-sess-1"`, found no such id file inside it, and answered ABSENT
    -- a NOT_KNOWN from a merely-missing `CLAUDE_CONFIG_DIR` would prove
    nothing)."""
    from reasona.agent.providers import claude as claude_provider

    repo_workdir = tmp_path / "repo"
    created_in = str(tmp_path / "unit")
    config_root = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    (config_root / "projects" / claude_provider._encode_project_key(created_in)).mkdir(parents=True)
    session_store.save_session(
        repo_workdir, "plan", "pr-1", "main", "dev", 1, "muse-sess-1",
        tool="muse", model="muse:m:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None):
        # The tool-mismatch path: a fresh id minted locally, never saved.
        return agent_dispatch.SessionResolution(session_id="claude-fresh-id", new_session=True)

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        assert session_id == "claude-fresh-id"
        log_path.write_text("substantive completed output, but no type:\"result\" event in it\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=repo_workdir, resolve_session_fn=fake_resolve_session_fn,
    )

    assert result.review_result.role_status is RoleStatus.ERROR
    # The stale muse entry is untouched -- it names a different
    # conversation than the one this dispatch resolved, so it is neither
    # confirmed nor dropped by the failed probe.
    entry = session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1)
    assert entry["session_id"] == "muse-sess-1"
    assert entry["tool"] == "muse"


@pytest.mark.parametrize(("role", "resolves"), [("backend", True), (pr_cycle.recurrence_judge.ROLE, False)])
def test_run_role_starts_the_recurrence_judge_in_a_fresh_session(tmp_path, monkeypatch, role, resolves):
    """project-e plan 66 pr-34: a unit's own `run_role_fn` binds `plan_name`, so
    the judge, dispatched with the dev model, resumed the dev's fix session
    (store key dev/main/1) on every review cycle. Every other role keeps
    resolving its session from the store."""
    resolved, dispatched = [], []

    def fake_resolve_session_fn(*, model, role, phase, workdir, plan_name, stage_name, log_path, index=1, warm_fn=None):
        resolved.append(role)
        return agent_dispatch.SessionResolution(session_id="dev-session", new_session=False)

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        dispatched.append(session_id)
        write_result_log(log_path, "[]")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    run_role(
        workdir=tmp_path / "unit", role=role, title="t", prompt="p", model=_RESOLVED["dev"],
        rundir=tmp_path / "run", cycle=2, index=None if resolves else 1, suffix=() if resolves else (role,),
        plan_name="plan", stage_name="pr-1", repo_workdir=tmp_path / "repo",
        resolve_session_fn=fake_resolve_session_fn,
    )

    assert resolved == (["dev"] if resolves else [])
    assert dispatched == (["dev-session"] if resolves else [""])
    assert session_store.load_session(tmp_path / "repo", "plan", "pr-1", "main", "dev", 1) is None


def test_run_role_never_probes_a_caller_supplied_session_id(tmp_path, monkeypatch):
    """`final_phase.run_final_audit()`'s shape: the caller owns the
    conversation, so a failed dispatch on it must classify exactly as it
    does today, whatever a probe would say -- confirmed here by never even
    calling one."""
    def _no_probe(**kw):
        raise AssertionError("probe_and_drop_session() must not run for a caller-supplied session_id")

    monkeypatch.setattr(agent_dispatch, "probe_and_drop_session", _no_probe)

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("substantive completed output, but no type:\"result\" event in it\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, session_id="caller-owned-session",
    )
    assert result.review_result.role_status is RoleStatus.ERROR


def test_run_role_with_no_stored_entry_classifies_unchanged(tmp_path, monkeypatch):
    """A locally minted id's first dispatch after PR 1 -- no entry exists
    yet for the probe to find, so it answers NOT_KNOWN and classification
    is unaffected."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("substantive completed output, but no type:\"result\" event in it\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=tmp_path / "repo",
    )
    assert result.review_result.role_status is RoleStatus.ERROR


def test_run_role_session_still_present_classifies_unchanged(tmp_path, monkeypatch):
    """The conversation is still there -- a failed dispatch on it is a
    genuine, unrelated failure, and must classify exactly as it does
    today rather than as a session loss."""
    repo_workdir = tmp_path / "repo"
    _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)  # id_file left in place -- PRESENT

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("crashed\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=repo_workdir,
    )
    assert result.review_result.role_status is RoleStatus.ERROR
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is not None


def test_run_role_session_probe_not_known_classifies_unchanged(tmp_path, monkeypatch):
    """The `NOT_KNOWN` half of the plan's "present or not known" negative
    case, distinct from `test_run_role_with_no_stored_entry_classifies_
    unchanged` above: a REAL, stored entry whose provider genuinely cannot
    tell (here, no project directory at all for `created_in` to resolve
    to), never one reached through `entry is None`."""
    repo_workdir = tmp_path / "repo"
    created_in = str(tmp_path / "unit")
    config_root = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_root))
    # No `projects/<key>` directory created at all -- `claude`'s own probe
    # answers NOT_KNOWN for a missing project directory, never ABSENT
    # (ABSENT requires the directory to EXIST with the id file missing).
    session_store.save_session(
        repo_workdir, "plan", "pr-1", "main", "dev", 1, "sess-1",
        tool="claude", model="claude:sonnet:high", warmed_at="2026-08-25T00:00:00Z", created_in=created_in,
    )

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        assert session_id == "sess-1"
        log_path.write_text("crashed\n")
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="boom")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=repo_workdir,
    )
    assert result.review_result.role_status is RoleStatus.ERROR
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is not None


def test_run_role_with_no_session_id_at_all_classifies_unchanged(tmp_path, monkeypatch):
    """`ocr`'s `supports_session=False` exemption: `resolve_session()`
    never engages the store for it, so this dispatch carries no session id
    at all even with `plan_name`/`stage_name` given -- classification must
    stay exactly as it does today."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        assert session_id == ""
        log_path.write_text("Error: resolve LLM endpoint\n=== REASONA-AGENT DONE 0 ===\n")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("review", "", "ocr", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="ocr_reviewer", index=1, title="t", prompt="p",
        model=model, rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
        repo_workdir=tmp_path / "repo",
    )
    assert result.review_result.role_status is RoleStatus.INCONCLUSIVE


def test_run_role_retries_with_a_fresh_session_after_the_drop(tmp_path, monkeypatch):
    """The positive claim checked directly, not just by the entry being
    gone: the VERY NEXT resolution for this role mints a genuinely
    different id, never the one this probe just confirmed gone."""
    repo_workdir = tmp_path / "repo"
    id_file = _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)

    captured_session_ids = []

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        captured_session_ids.append(session_id)
        if len(captured_session_ids) == 1:
            id_file.unlink()  # the conversation vanishes during this first dispatch
            log_path.write_text("substantive completed output, but no type:\"result\" event in it\n")
            return agent_dispatch.DispatchResult(returncode=1, stderr_tail="")
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=repo_workdir,
    )
    first = run_role(cycle=1, **common)
    second = run_role(cycle=2, **common)

    assert first.review_result.role_status is RoleStatus.SESSION_LOST
    assert captured_session_ids[0] == "sess-1"
    assert captured_session_ids[1] not in ("", "sess-1")  # a genuinely fresh id
    assert second.review_result.role_status is RoleStatus.COMPLETE


def _empty_runner(*, rc=0, on_call=None):
    """Stands in for `agent.runner.run` so the REAL `agent_dispatch.run_role()`
    -- and its real `classify_dispatch()` against the caller's tracker --
    runs, while the child itself writes nothing. `on_call(n)` runs inside
    the n-th dispatch (from 1), after the resolve-time probe."""
    from reasona.agent.runner import RunResult

    calls = {"n": 0}

    def _run(cmd, *, cwd, timeout, outfile, mode=None, merge_logs=False, env=None):
        calls["n"] += 1
        if on_call is not None:
            on_call(calls["n"])
        Path(outfile).write_text("")
        return RunResult(rc=rc, timed_out=False)

    return _run


def test_run_role_markerless_empty_streak_on_a_lost_session_is_session_lost(tmp_path, monkeypatch):
    """The streak path through the production classifier: a first empty
    dispatch on a present conversation is TRANSIENT; the conversation then
    disappears, and the retry's second empty dispatch on the SAME tracker
    key classifies markerless MODEL_UNAVAILABLE. The probe decides before
    the abort -- a lost conversation is `SESSION_LOST`, not a model outage."""
    repo_workdir = tmp_path / "repo"
    id_file = _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)

    def _lose_on_retry(n):
        if n == 2:
            id_file.unlink()  # gone between the resolve-time check and the probe

    monkeypatch.setattr(agent_dispatch, "run_process", _empty_runner(on_call=_lose_on_retry))

    tracker = agent_dispatch.DispatchTracker()
    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=repo_workdir,
        tracker=tracker,
    )
    first = run_role(cycle=1, **common)
    assert first.review_result.role_status is RoleStatus.INCONCLUSIVE

    second = run_role(cycle=2, **common)

    assert second.review_result.role_status is RoleStatus.SESSION_LOST
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None


def test_run_role_resets_the_empty_streak_after_a_session_lost_classification(tmp_path, monkeypatch):
    """A conversation lost mid-streak must not carry its own empty
    dispatches into the FRESH session the retry mints -- left standing, a
    single empty dispatch on that fresh session would read as a second
    consecutive empty (the OLD streak plus one) and abort the run as
    model-unavailable instead of granting the ordinary first-offense
    INCONCLUSIVE retry a truly fresh session earns."""
    repo_workdir = tmp_path / "repo"
    id_file = _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)

    def _lose_on_retry(n):
        if n == 2:
            id_file.unlink()  # gone between the resolve-time check and the probe

    monkeypatch.setattr(agent_dispatch, "run_process", _empty_runner(on_call=_lose_on_retry))

    tracker = agent_dispatch.DispatchTracker()
    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=repo_workdir,
        tracker=tracker,
    )
    first = run_role(cycle=1, **common)  # TRANSIENT (present session) -- streak -> 1
    assert first.review_result.role_status is RoleStatus.INCONCLUSIVE

    second = run_role(cycle=2, **common)  # streak trips markerless; probe confirms ABSENT
    assert second.review_result.role_status is RoleStatus.SESSION_LOST
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is None

    third = run_role(cycle=3, **common)  # the retry's fresh session, also empty once
    assert third.review_result.role_status is RoleStatus.INCONCLUSIVE


def test_run_role_markerless_empty_streak_on_a_present_session_still_aborts(tmp_path, monkeypatch):
    """Negative: the conversation is still there, so the same streak keeps
    the immediate model-unavailable abort and the entry stays."""
    from reasona.pr_cycle import ModelUnavailableAbort

    repo_workdir = tmp_path / "repo"
    _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)
    monkeypatch.setattr(agent_dispatch, "run_process", _empty_runner())

    tracker = agent_dispatch.DispatchTracker()
    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    common = dict(
        workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
        rundir=tmp_path / "run", plan_name="plan", stage_name="pr-1", repo_workdir=repo_workdir,
        tracker=tracker,
    )
    run_role(cycle=1, **common)
    with pytest.raises(ModelUnavailableAbort) as excinfo:
        run_role(cycle=2, **common)

    assert "consecutive empty" in excinfo.value.reason
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is not None


def test_run_role_marker_outage_aborts_without_asking_the_probe(tmp_path, monkeypatch):
    """Negative: a marker is the tool's own outage text -- the abort stands
    even when the stored conversation is gone, and the probe is never asked."""
    from reasona.pr_cycle import ModelUnavailableAbort

    repo_workdir = tmp_path / "repo"
    id_file = _claude_entry(tmp_path, monkeypatch, repo_workdir=repo_workdir)

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        id_file.unlink()
        log_path.write_text("usage limit\n")
        return agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="",
            classification=agent_dispatch.DispatchClassification(
                agent_dispatch.DispatchKind.MODEL_UNAVAILABLE, marker="usage limit",
            ),
        )

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    real_probe = agent_dispatch.probe_and_drop_session
    probes = []

    def _counting_probe(**kw):
        probes.append(kw)
        return real_probe(**kw)

    monkeypatch.setattr(agent_dispatch, "probe_and_drop_session", _counting_probe)

    model = ResolvedModel("dev", "sonnet", "claude", "high", "default")
    with pytest.raises(ModelUnavailableAbort) as excinfo:
        run_role(
            workdir=tmp_path / "unit", role="backend", title="t", prompt="p", model=model,
            rundir=tmp_path / "run", cycle=1, plan_name="plan", stage_name="pr-1",
            repo_workdir=repo_workdir,
        )
    assert "usage limit" in excinfo.value.reason
    assert len(probes) == 1  # the resolve-time check only, never a post-failure probe
    assert session_store.load_session(repo_workdir, "plan", "pr-1", "main", "dev", 1) is not None

_OCR_JSON = (
    '{"status": "complete", "failed": [], "comments": '
    '[{"path": "src/a.rs", "start_line": 7, "content": "unchecked unwrap", "severity": "high"}]}'
)


def test_ocr_findings_come_from_its_stdout_not_a_handoff_file(tmp_path, monkeypatch):
    """`ocr` prints one JSON object and exits -- it has no write tool, so it
    can never produce the `raw_output_path` handoff file every other role
    is told to write. Waiting for one turned every ocr dispatch this
    project ever made into an empty INCONCLUSIVE, with `parse_ocr_result()`
    reachable only from tests."""
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text(f"{_OCR_JSON}\n=== REASONA-AGENT DONE 0 ===\n")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("review", "", "ocr", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="ocr_reviewer", label="ocr_reviewer", index=1,
        title="t", prompt="p", model=model, rundir=tmp_path / "run", cycle=1,
    )
    assert result.review_result.role_status is RoleStatus.COMPLETE
    assert len(result.review_result.must_fix) == 1
    assert result.review_result.must_fix[0].path == "src/a.rs"
    assert result.raw_output_path.is_file()  # materialized for cycles_log/diagnostics


def test_ocr_unparseable_stdout_is_inconclusive_never_a_silent_pass(tmp_path, monkeypatch):
    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        log_path.write_text("Error: resolve LLM endpoint\n=== REASONA-AGENT DONE 0 ===\n")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    model = ResolvedModel("review", "", "ocr", "high", "default")
    result = run_role(
        workdir=tmp_path / "unit", role="ocr_reviewer", index=1, title="t", prompt="p",
        model=model, rundir=tmp_path / "run", cycle=1,
    )
    assert result.review_result.role_status is RoleStatus.INCONCLUSIVE
    assert result.review_result.findings == []


def test_ocr_background_names_no_worktree_path(tmp_path, monkeypatch):
    """Told to read from a worktree path, ocr's review model calls its own
    `file_read` with `<worktree>/<file>`, which ocr resolves as
    `git show HEAD:<abs>` -- every read then fails "exists on disk, but not
    in 'HEAD'" (project-e plan 51 PR4). Nothing ocr receives may name a path."""
    seen = {}

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        seen["prompt"] = prompt
        log_path.write_text(f"{_OCR_JSON}\n=== REASONA-AGENT DONE 0 ===\n")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    unit = tmp_path / "unit"
    prompt = (
        "Review this unit.\n\n---\n[Current PR unit]: PR 1 -- add subtract()\n"
        f"[Worktree]: {unit}\n"
    )
    model = ResolvedModel("review", "", "ocr", "high", "default")
    run_role(
        workdir=unit, role="ocr_reviewer", index=1, title="t", prompt=prompt, model=model,
        rundir=tmp_path / "run", cycle=1,
    )
    assert str(unit) not in seen["prompt"]
    assert "[Worktree]:" not in seen["prompt"]
    assert "[Current PR unit]: PR 1 -- add subtract()" in seen["prompt"]  # kept
    assert "STAY IN THE WORKTREE" not in seen["prompt"]  # preamble, not wrapped
    assert "write your ENTIRE output" not in seen["prompt"]  # file handoff, dropped


def test_cycles_log_carries_the_session_id_next_to_the_resolved_model(tmp_path, rust_dev_prompts, monkeypatch):
    from reasona import cycles_log

    def fake_dispatch_run_role(*, role, prompt, model, workdir, log_path, limits=None, tracker=None, tracker_key=None, session_id="", new_session=False, prompt_path=None):
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)

    run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED_ALL_CLAUDE,
        rundir=tmp_path / "run", profile="rust-dev", plan_name="plan", stage_name="pr-1",
    )
    records = cycles_log.read_records(tmp_path)
    reviewer_rows = [r for r in records if r.get("role") == "reviewer"]
    assert reviewer_rows
    assert all(r.get("session_id") for r in reviewer_rows)


def test_a_second_review_cycle_carries_the_first_cycles_contract_into_the_fix_prompt(
    tmp_path, rust_dev_prompts,
):
    """The observed three-cycle case (`_sync_with_origin_main`, pr-2/final):
    the same symbol was re-flagged in wording so different that `key()`
    could not see it, and the dev re-fixed the spot blind each cycle
    because nothing told it the location had been flagged before.
    """
    reworded = MUST_FIX_TEXT.replace("|| contract: c", "|| contract: the very same rule, restated")
    fix_prompts = []

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            fix_prompts.append(prompt)
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        if role == pr_cycle.recurrence_judge.ROLE:
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        # Reviewer dispatches only -- the branches above return without
        # consuming an index.
        script = [MUST_FIX_TEXT, reworded]
        idx = fn.calls
        fn.calls += 1
        text = script[idx] if idx < len(script) else PASS_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    fn.calls = 0
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert len(fix_prompts) >= 2
    # Cycle 1 has nothing to compare against.
    assert "[Prior cycle at this location]" not in fix_prompts[0]
    # Cycle 2 quotes cycle 1's contract, on a finding whose own key differs.
    assert "[Prior cycle at this location]" in fix_prompts[1]
    assert "said then: c" in fix_prompts[1]


def test_the_dev_fix_dispatch_records_its_own_account_of_what_it_did(tmp_path, rust_dev_prompts):
    """The `fixed:`/`not fixed:` lines `fix_task()` has always demanded now
    reach `cycles.jsonl`. Until this landed they were fully specified,
    fully produced, and read by nothing -- so the fix-step rejection rate
    the whole review-rejection investigation started from could not be
    reported from this project's own logs at all."""
    account = tmp_path / "fix.raw.txt"
    account.write_text(
        "fixed: src/a.rs:10\n"
        "not fixed: src/b.rs -- out of this unit's declared scope\n",
        encoding="utf-8",
    )

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=account)
        text = MUST_FIX_TEXT if fn.calls == 0 else PASS_TEXT
        fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    fn.calls = 0
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    from reasona import cycles_log

    dev_row = next(
        r for r in cycles_log.read_records(tmp_path)
        if r.get("role") == "backend" and r.get("fix_account")
    )
    assert dev_row["fix_account"]["fixed"] == 1
    assert dev_row["fix_account"]["not_fixed"] == 1
    assert "declared scope" in dev_row["fix_account"]["not_fixed_reasons"][0]


def test_an_unreadable_dev_output_never_fails_the_fix_that_landed(tmp_path, rust_dev_prompts):
    """Instrumentation must not be able to fail a PR cycle -- the same rule
    `cycles_log` states for itself."""
    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=tmp_path / "does-not-exist.txt")
        text = MUST_FIX_TEXT if fn.calls == 0 else PASS_TEXT
        fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )
    assert result.verdict == "PASS"
    assert next(r for r in result.role_results if r.role == "backend").fix_account is None


# --- a dispatch that never ran is INCONCLUSIVE, never ERROR ----------------

def _dispatch(returncode, *, timed_out=False):
    return agent_dispatch.DispatchResult(
        returncode=returncode, stderr_tail="", duration_seconds=1.0, timed_out=timed_out,
    )


def test_a_timed_out_dispatch_is_inconclusive_not_a_verdict_on_the_model():
    """`ERROR` earns `cycle_gate.evaluate()`'s immediate abort, reported as
    "role/model unavailable". A dispatch killed for wall clock establishes
    nothing about the model's availability -- it is the same "verification
    did not run" condition `INCONCLUSIVE` already covers, with the bounded
    retry that goes with it."""
    status = pr_cycle._status_for_failed_dispatch(_dispatch(124, timed_out=True))
    assert status is RoleStatus.INCONCLUSIVE


def test_a_conclusive_nonzero_exit_stays_an_error():
    """The negative case: a real crash is a hard blocker, and widening the
    INCONCLUSIVE branch must not swallow it into an unbounded retry."""
    status = pr_cycle._status_for_failed_dispatch(_dispatch(1))
    assert status is RoleStatus.ERROR


def test_a_clean_exit_that_produced_nothing_is_still_inconclusive():
    """The pre-existing rule this change must not disturb."""
    status = pr_cycle._status_for_failed_dispatch(_dispatch(0))
    assert status is RoleStatus.INCONCLUSIVE


# --- `session_lost` is a caller-supplied fact, never re-derived (PR 3) ----


def test_session_lost_flag_wins_over_a_clean_exit():
    status = pr_cycle._status_for_failed_dispatch(_dispatch(0), session_lost=True)
    assert status is RoleStatus.SESSION_LOST


def test_session_lost_flag_wins_over_a_conclusive_nonzero_exit():
    status = pr_cycle._status_for_failed_dispatch(_dispatch(1), session_lost=True)
    assert status is RoleStatus.SESSION_LOST


def test_session_lost_flag_defaults_to_todays_behavior():
    """Every caller before this parameter existed never passes it."""
    assert pr_cycle._status_for_failed_dispatch(_dispatch(1)) is RoleStatus.ERROR
    assert pr_cycle._status_for_failed_dispatch(_dispatch(0)) is RoleStatus.INCONCLUSIVE


def test_session_lost_flag_wins_over_a_timed_out_dispatch():
    """Deliberate, not an oversight: `session_lost` is checked ahead of the
    `timed_out` branch too. A hang that was actually the CLI blocking on a
    conversation the probe now confirms gone is exactly the case this probe
    exists for, and naming the session is more useful than the generic
    `INCONCLUSIVE` an ORDINARY timeout gets -- the negative case
    (`test_a_timed_out_dispatch_is_inconclusive_not_a_verdict_on_the_model`)
    covers that ordinary case, where `session_lost` is never `True`."""
    status = pr_cycle._status_for_failed_dispatch(_dispatch(124, timed_out=True), session_lost=True)
    assert status is RoleStatus.SESSION_LOST


# --- a dev dispatch cut off mid-work resumes at dev, not at review --------

class _DevSpy:
    """Fake `run_role_fn` that times out for the first `timeouts` calls."""

    def __init__(self, timeouts):
        self.timeouts = timeouts
        self.prompts: list[str] = []

    def __call__(self, *, workdir, role, prompt, cycle, **kwargs):
        self.prompts.append(prompt)
        out = workdir / f"out-{len(self.prompts)}.txt"
        out.write_text("done\n")
        timed_out = len(self.prompts) <= self.timeouts
        return RoleRunResult(
            role=role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=out, returncode=124 if timed_out else 0, timed_out=timed_out,
        )


def _fix(spy, tmp_path, **kw):
    return pr_cycle._run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=[],
        dev_model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        escalated_model=None,
        rundir=tmp_path, cycle=1, run_role_fn=spy, **kw,
    )


def test_a_timed_out_dev_dispatch_is_resumed_before_control_returns(tmp_path):
    """A killed dev leaves half-finished edits in the worktree, and they
    are kept on purpose -- they are the evidence for why it stalled. But
    the next thing to run must be dev again, not review: a reviewer handed
    a half-written tree reports findings about work nobody finished."""
    spy = _DevSpy(timeouts=1)
    result = _fix(spy, tmp_path, timeout_resumes=2)

    assert len(spy.prompts) == 2  # the interrupted dispatch, then its resume
    assert result.timed_out is False
    assert pr_cycle.RESUME_NOTICE in spy.prompts[1]
    assert pr_cycle.RESUME_NOTICE not in spy.prompts[0]


def test_a_dev_dispatch_that_completes_is_never_resumed(tmp_path):
    """The negative case -- the resume must key off the timeout, not run
    unconditionally."""
    spy = _DevSpy(timeouts=0)
    _fix(spy, tmp_path, timeout_resumes=2)

    assert len(spy.prompts) == 1


def test_dev_resumes_are_bounded(tmp_path):
    """A dispatch that times out every time must not loop forever."""
    spy = _DevSpy(timeouts=99)
    result = _fix(spy, tmp_path, timeout_resumes=2)

    assert len(spy.prompts) == 3  # the first attempt plus its two resumes
    assert result.timed_out is True


def test_no_resume_budget_keeps_the_single_dispatch(tmp_path):
    """Default behaviour for a caller that passes no budget."""
    spy = _DevSpy(timeouts=99)
    _fix(spy, tmp_path)

    assert len(spy.prompts) == 1


# --- a fix that fails CI is repaired on top, not reverted ---------------------

_BROKEN_GATE = "if [ -e broken ]; then echo gate-still-red; exit 1; fi"


def _commit_all(repo, message):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message],
        cwd=repo, check=True,
    )


class _CiRepairSpy:
    """Fake `run_role_fn`: the fix lands with a file that fails
    `_BROKEN_GATE`; a CI-fix dispatch removes it when `repairs`, and
    otherwise commits a change that leaves the gate failing the same way."""

    def __init__(self, repo, *, repairs, breaks=True):
        self.repo = repo
        self.repairs = repairs
        self.breaks = breaks
        self.labels: list[str | None] = []

    def __call__(self, *, workdir, role, prompt, cycle, label=None, **_):
        self.labels.append(label)
        if "CI output" not in prompt:
            (self.repo / "a.txt").write_text("v2 -- the fix\n")
            if self.breaks:
                (self.repo / "broken").write_text("x\n")
            _commit_all(self.repo, "fix")
        elif self.repairs:
            (self.repo / "broken").unlink()
            _commit_all(self.repo, "repair CI")
        else:
            (self.repo / "b.txt").write_text(f"attempt {len(self.labels)}\n")
            _commit_all(self.repo, "try again")
        return RoleRunResult(
            role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        )


def test_a_fix_that_fails_ci_is_repaired_on_top_instead_of_reverted(tmp_path):
    """project-e plan 56 PR-10: fix c4 was thrown away whole over one failing
    assertion, the next discard ended the unit, and an operator had to
    cherry-pick it back from the rescue ref. The gate's output now goes back
    to dev on top of the fix, so what the next review reads is the fix,
    repaired. The round is paid from the unit's shared total alone: it
    repairs a fix rather than answering a finding, so it spends none of the
    review allowance the next finding will need."""
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)
    spy = _CiRepairSpy(tmp_path, repairs=True)
    budget = FixBudget()

    result = _fix(
        spy, tmp_path, pre_fix_head=pre, ci_fast_command=_BROKEN_GATE, budget=budget, limits={},
    )

    assert result.ci_discarded is None
    assert (tmp_path / "a.txt").read_text() == "v2 -- the fix\n"
    assert spy.labels == ["backend", "backend-ci"]
    assert len(result.ci_fix_rounds) == 1
    assert budget.to_dict()["review_cycles"] == 0
    assert budget.total_used == 1


def test_the_failure_a_repair_round_answered_is_kept_beside_the_dispatch(tmp_path):
    """A failure the round repairs is never discarded, so it used to leave
    only the round's 2KB prompt behind -- target-repo plan 55's
    `audit_target_selection` failed once and passed on the rerun."""
    _git_repo(tmp_path)
    spy = _CiRepairSpy(tmp_path, repairs=True)

    result = _fix(
        spy, tmp_path, pre_fix_head=cycles_log.head_sha(tmp_path), ci_fast_command=_BROKEN_GATE,
        budget=FixBudget(), limits={},
    )

    assert result.ci_fail_log is None  # the fix itself answered no gate failure
    [repair] = result.ci_fix_rounds
    assert repair.ci_fail_log is not None
    assert "gate-still-red" in Path(repair.ci_fail_log).read_text()


def test_a_ci_failure_the_rounds_cannot_move_still_reverts_the_fix(tmp_path):
    """The bound. A failure that comes back unchanged after a round ends
    the rounds, and the fix is then discarded exactly as before: pinned
    under the rescue ref, the tree back at the pre-fix head."""
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)
    spy = _CiRepairSpy(tmp_path, repairs=False)

    result = _fix(
        spy, tmp_path, pre_fix_head=pre, ci_fast_command=_BROKEN_GATE,
        budget=FixBudget(), limits={},
    )

    assert result.ci_discarded is not None
    assert cycles_log.head_sha(tmp_path) == pre
    assert (tmp_path / "a.txt").read_text() == "v1\n"
    assert spy.labels == ["backend", "backend-ci"]


def test_a_fix_gate_with_no_budget_reverts_without_a_round(tmp_path):
    """No allowance to spend is no round -- the old immediate discard."""
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)
    spy = _CiRepairSpy(tmp_path, repairs=True)

    result = _fix(spy, tmp_path, pre_fix_head=pre, ci_fast_command=_BROKEN_GATE)

    assert result.ci_discarded is not None
    assert spy.labels == ["backend"]
    assert (tmp_path / "a.txt").read_text() == "v1\n"


def test_a_fix_whose_ci_passes_spends_no_round(tmp_path):
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)
    spy = _CiRepairSpy(tmp_path, repairs=True, breaks=False)
    budget = FixBudget()

    result = _fix(
        spy, tmp_path, pre_fix_head=pre, ci_fast_command=_BROKEN_GATE,
        budget=budget, limits={},
    )

    assert result.ci_discarded is None
    assert spy.labels == ["backend"]
    assert result.ci_fix_rounds == []
    assert budget.total_used == 0


class _ChangingFailureSpy:
    """Fake `run_role_fn` whose every dispatch commits a new `attempt.txt`,
    so a gate that prints it fails differently each round and never reads
    as a repeat -- only a cap can stop the rounds."""

    def __init__(self, repo):
        self.repo = repo
        self.labels: list[str | None] = []

    def __call__(self, *, workdir, role, prompt, cycle, label=None, **_):
        self.labels.append(label)
        (self.repo / "attempt.txt").write_text(f"attempt {len(self.labels)}\n")
        _commit_all(self.repo, f"attempt {len(self.labels)}")
        return RoleRunResult(
            role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        )


def test_repair_rounds_stop_at_ci_repair_rounds_for_one_fix(tmp_path):
    """The per-fix bound. A failure that keeps changing is converging as far
    as the repeat check can tell, so without its own cap one fix could drain
    the whole unit's total on repairs."""
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)
    spy = _ChangingFailureSpy(tmp_path)
    budget = FixBudget()

    result = _fix(
        spy, tmp_path, pre_fix_head=pre, ci_fast_command="cat attempt.txt; exit 1",
        budget=budget, limits={"ci_repair_rounds": 2},
    )

    assert spy.labels == ["backend", "backend-ci", "backend-ci"]
    assert result.ci_discarded is not None
    assert budget.total_used == 2


def test_repair_rounds_stop_when_the_units_total_is_spent(tmp_path):
    """The unit-wide bound: a repair round is still a dev dispatch, so it
    never spends past `total_fix_cycles`, however many rounds this fix has
    left."""
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)
    spy = _ChangingFailureSpy(tmp_path)
    budget = FixBudget(total_used=19)

    _fix(
        spy, tmp_path, pre_fix_head=pre, ci_fast_command="cat attempt.txt; exit 1",
        budget=budget, limits={"ci_repair_rounds": 4, "total_fix_cycles": 20},
    )

    assert spy.labels == ["backend", "backend-ci"]
    assert budget.total_used == 20


def test_the_review_loop_records_a_ci_round_as_its_own_dispatch(tmp_path, rust_dev_prompts):
    _git_repo(tmp_path)
    (tmp_path / ".reasona" / "reasona.yml").write_text(f"ci:\n  fast: '{_BROKEN_GATE}'\n")
    spy = _CiRepairSpy(tmp_path, repairs=True)

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **kw):
        if role == "backend":
            return spy(workdir=workdir, role=role, prompt=prompt, cycle=cycle, label=label)
        text = MUST_FIX_TEXT if fn.calls == 0 else PASS_TEXT
        fn.calls += 1
        return RoleRunResult(
            role=role, cycle=cycle, review_result=parse_text_contract(text), raw_output_path=Path("/dev/null"),
        )

    fn.calls = 0
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"
    assert (tmp_path / "a.txt").read_text() == "v2 -- the fix\n"
    assert len([r for r in result.role_results if r.role == "backend"]) == 2


def test_review_and_scan_fixes_hand_their_gate_the_budget_and_the_repair_cap(tmp_path, rust_dev_prompts, monkeypatch):
    """Both loops pass the unit's budget and the limits carrying
    `ci_repair_rounds`. A caller that forgot either would silently get the
    old immediate revert instead of repair rounds."""
    seen: list[tuple[object, dict | None]] = []
    real = pr_cycle._run_dev_fix

    def _spy(**kw):
        seen.append((kw.get("budget"), kw.get("limits")))
        return real(**kw)

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _spy)

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        if role == "backend":
            return RoleRunResult(role=role, cycle=cycle,
                                 review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = MUST_FIX_TEXT if fn.calls in (0, 2) else PASS_TEXT  # review c1, bugbot c1
        fn.calls += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    fn.calls = 0
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert len(seen) == 2  # review c1, then scan c1
    assert all(isinstance(budget, FixBudget) for budget, _ in seen)
    assert all(limits and "ci_repair_rounds" in limits for _, limits in seen)


# --- what a fix leaves uncommitted goes into its commit, gate or no gate ------

class _PartialCommitSpy:
    """Fake `run_role_fn`: the fix commits `a.txt` and, when `leaves`, leaves
    `b.txt` behind uncommitted."""

    def __init__(self, repo, *, leaves):
        self.repo = repo
        self.leaves = leaves

    def __call__(self, *, workdir, role, prompt, cycle, **_):
        (self.repo / "a.txt").write_text("v2 -- the fix\n")
        _commit_all(self.repo, "fix")
        if self.leaves:
            (self.repo / "b.txt").write_text("the half left behind\n")
        return RoleRunResult(
            role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        )


def test_a_fix_with_no_ci_gate_still_folds_what_it_left_uncommitted(tmp_path, monkeypatch):
    """The fold cannot live only inside the gate: a unit with no `ci.fast`
    configured runs no gate, and its push still carries only commits."""
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)

    result = _fix(_PartialCommitSpy(tmp_path, leaves=True), tmp_path, pre_fix_head=pre)

    tracked = subprocess.run(["git", "ls-files", "b.txt"], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert tracked.stdout.strip() == "b.txt"
    assert any("folded" in m and "b.txt" in m for m in reports), reports
    assert result.uncommitted_paths == ()


def test_a_fix_the_formatter_amended_says_so(tmp_path, monkeypatch):
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)

    _fix(
        _PartialCommitSpy(tmp_path, leaves=False), tmp_path, pre_fix_head=pre,
        ci_fast_command="true", ci_format_command=f"printf 'formatted\\n' > {tmp_path / 'a.txt'}",
    )

    assert any("formatter" in m for m in reports), reports


def test_a_fix_that_committed_everything_reports_no_fold(tmp_path, monkeypatch):
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    _git_repo(tmp_path)
    pre = cycles_log.head_sha(tmp_path)

    _fix(_PartialCommitSpy(tmp_path, leaves=False), tmp_path, pre_fix_head=pre)

    assert not any("folded" in m for m in reports), reports


# --- a discarded fix has to reach the next cycle's dispatch (issue #33) ------

def test_a_discarded_review_fix_tells_the_next_cycle_what_ci_rejected(tmp_path, rust_dev_prompts, monkeypatch):
    """Measured on target-repo plan 55 §PR 7: review cycles 1
    through 5 produced the byte-identical `error_detail` -- the same file,
    the same clippy lint, the same line -- and burned all five escalations
    before failing. `_run_dev_fix()` RECORDED the discard and its CI output
    on the result, and `final_phase.py` was the only reader; the review and
    scan loops threw it away, so dev restarted from the same place every
    cycle knowing neither that its fix had been reverted nor why. A human
    added one type alias and the next run converged 9 -> 1 -> 0."""
    addenda: list[str] = []
    script = [
        parse_text_contract(MUST_FIX_TEXT),   # review c1
        parse_text_contract(MUST_FIX_TEXT),   # review c2
        parse_text_contract(PASS_TEXT),       # review c3
        parse_text_contract(PASS_TEXT),       # scan
        parse_text_contract(PASS_TEXT),
    ]
    calls = {"n": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        addenda.append(kw.get("addendum") or "")
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.ci_discarded = "c44a7a4820fbd6db824ceb298b5e46328a64526e"
        result.ci_discard_tail = "error: could not compile `target-engine`\nmake: *** [clippy] Error 101"
        return result

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _fake_dev_fix)
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert addenda[0] == "", "cycle 1 has no prior discard to report"
    assert "make: *** [clippy] Error 101" in addenda[1], (
        "cycle 2's dispatch never learned what CI rejected the cycle-1 fix"
    )
    assert "reverted away" in addenda[1]


def test_a_review_fix_that_was_kept_adds_no_discard_notice(tmp_path, rust_dev_prompts, monkeypatch):
    """The negative. A fix that passed CI is still on HEAD, so telling the
    next cycle it was 'reverted away' would send dev looking for work that
    is right there."""
    addenda: list[str] = []
    script = [parse_text_contract(MUST_FIX_TEXT), parse_text_contract(MUST_FIX_TEXT),
              parse_text_contract(PASS_TEXT), parse_text_contract(PASS_TEXT)]
    calls = {"n": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["n"]
        calls["n"] += 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    def _fake_dev_fix(**kw):
        addenda.append(kw.get("addendum") or "")
        return RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _fake_dev_fix)
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )
    assert all(a == "" for a in addenda)


# --- a discarded cycle must not be charged as a survived fix (issue #33) -----

def _repo_at(tmp_path):
    """A real git repo, so `cycles_log.head_sha()` reports a stable HEAD the fake dev
    fix below can leave untouched -- which is the whole condition under
    test."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], cwd=tmp_path, check=True)
    return tmp_path


def test_a_discarded_review_fix_is_not_charged_as_a_survived_escalation(tmp_path, rust_dev_prompts, monkeypatch):
    """Measured on target-repo plan 55 PR 7. One clippy lint made
    every fix commit fail CI and be reverted, so five review cycles ran
    against a HEAD that never moved -- `39f5b503` in every reviewer record
    -- and the unit ended `MUST_FIX key survived 5 escalated fix(es) --
    stop-the-world`. Nothing survived anything: no fix ever reached the
    tree the reviewers read.

    `cycle_gate.evaluate()` has answered this since the final-audit loop
    hit it, and the review loop never passed it the two facts it needs."""
    repo = _repo_at(tmp_path)
    calls = {"n": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        calls["n"] += 1
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    def _always_discarded(**kw):
        # The exact shape a CI-gate revert leaves: HEAD is back where it
        # started, and a rescued commit says what was thrown away.
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.ci_discarded = "39f5b503aa11bb22cc33dd44ee55ff6677889900"
        result.ci_discard_tail = "make: *** [clippy] Error 101"
        return result

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _always_discarded)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL"
    # The reason names the CAUSE, not a survival that never happened. The
    # old wording sent a reader to audit dev's fix quality; this one sends
    # them to the CI gate.
    assert "discard" in result.reason
    assert "survived" not in result.reason
    # One informed retry, then stop -- not the whole escalation budget.
    assert result.review_cycles <= 3


def test_a_review_fix_that_leaves_head_untouched_is_not_dispatched_again(tmp_path, rust_dev_prompts, monkeypatch):
    """The no-op twin of the case above, and why the two are told apart:
    dev committed nothing at all, so there is no rescued commit and no CI
    output -- nothing an informed retry could carry. Another dispatch
    repeats the same no-op, so it is not granted one."""
    repo = _repo_at(tmp_path)

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    def _commits_nothing(**kw):
        return RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _commits_nothing)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL"
    assert "no-op" in result.reason
    assert result.review_cycles <= 2


def test_a_review_fix_that_moves_head_is_charged_normally(tmp_path, rust_dev_prompts, monkeypatch):
    """The negative that keeps the guard honest: a fix that actually
    commits leaves neither signal set, so the loop spends its cycles the
    way it always did and a finding that really does survive still reads
    as one."""
    repo = _repo_at(tmp_path)

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    def _really_commits(**kw):
        (repo / "a.txt").write_text(f"cycle {kw['cycle']}\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-qm", f"fix c{kw['cycle']}"], cwd=repo, check=True)
        return RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _really_commits)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL"
    assert "no-op" not in result.reason and "discard" not in result.reason


def test_a_reverted_fix_says_so_on_the_console(tmp_path, rust_dev_prompts, monkeypatch):
    """An operator watching a run saw a normal cycle. The CI failure and
    the revert went into `error_detail` inside `cycles.jsonl` and nothing
    surfaced them, so five cycles against an unmoving HEAD looked like five
    ordinary cycles. The signal most wanted while watching is "did this
    cycle's fix stay on the tree" -- one line, and the fifth cycle would
    not have been reached."""
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    monkeypatch.setattr(
        pr_cycle.ci_gate, "run_fast",
        lambda *a, **kw: pr_cycle.ci_gate.CiRun(pr_cycle.ci_gate.CiOutcome.FAIL, "make: *** [clippy] Error 101"),
    )
    monkeypatch.setattr(
        pr_cycle.ci_gate, "discard",
        lambda workdir, run, **kw: pr_cycle.ci_gate.CiRun(
            run.outcome, run.tail, discarded="39f5b503aa11bb22cc33dd44ee55ff6677889900",
        ),
    )
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **kw: "source")

    _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=[],
        dev_model=_RESOLVED["dev"], escalated_model=None, rundir=tmp_path / "r", cycle=1,
        run_role_fn=lambda **kw: RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        ),
        pre_fix_head="0" * 40, ci_fast_command="make ci-fast",
    )

    reverted = [m for m in reports if "reverted" in m]
    assert reverted, f"the revert was never reported: {reports}"
    assert "39f5b503" in reverted[0], "the rescued commit has to be nameable from the log alone"


def test_a_fix_whose_ci_passed_reports_no_revert(tmp_path, rust_dev_prompts, monkeypatch):
    """The negative -- a green check says nothing, the way it always did.
    A line per passing fix would bury the one that matters."""
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    monkeypatch.setattr(
        pr_cycle.ci_gate, "run_fast",
        lambda *a, **kw: pr_cycle.ci_gate.CiRun(pr_cycle.ci_gate.CiOutcome.PASS, ""),
    )
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **kw: "source")

    _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=[],
        dev_model=_RESOLVED["dev"], escalated_model=None, rundir=tmp_path / "r", cycle=1,
        run_role_fn=lambda **kw: RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        ),
        pre_fix_head="0" * 40, ci_fast_command="make ci-fast",
    )
    assert not [m for m in reports if "reverted" in m or "kept, unverified" in m]


# --- a fix whose CI did not finish ---------------------------------------------

_CI = pr_cycle.ci_gate.CiOutcome


def _fix_through_gate(tmp_path, monkeypatch, outcomes, **kw):
    """One dev fix whose gate ends `outcomes` in turn: the fix, and the
    runs the gate took."""
    left = list(outcomes)
    taken: list = []

    def _run_fast(*a, **k):
        outcome = left.pop(0)
        taken.append(outcome)
        return pr_cycle.ci_gate.CiRun(outcome, "timed out after 900s" if outcome is _CI.UNKNOWN else "boom")

    monkeypatch.setattr(pr_cycle.ci_gate, "run_fast", _run_fast)
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **k: "source")
    monkeypatch.setattr(
        pr_cycle.ci_gate, "discard",
        lambda workdir, run, **k: (
            pr_cycle.ci_gate.CiRun(run.outcome, run.tail, discarded="39f5b503aa11bb22cc33dd44ee55ff6677889900")
            if run.outcome is _CI.FAIL else run
        ),
    )
    fix = _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=[],
        dev_model=_RESOLVED["dev"], escalated_model=None, rundir=tmp_path / "r", cycle=1,
        run_role_fn=lambda **k: RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        ),
        pre_fix_head="0" * 40, ci_fast_command="make ci-fast", **kw,
    )
    return fix, taken


def test_a_fix_whose_ci_did_not_finish_is_kept_and_says_so(tmp_path, rust_dev_prompts, monkeypatch):
    """A review or scan fix: one run, the commit stays, and the fix carries
    how the run ended for whoever must not merge it that way."""
    fix, taken = _fix_through_gate(tmp_path, monkeypatch, [_CI.UNKNOWN])

    assert taken == [_CI.UNKNOWN]
    assert fix.ci_discarded is None
    assert fix.ci_unfinished == "did not finish: timed out after 900s"
    assert "kept, unverified" in fix.error_detail


def test_a_rerun_that_passes_leaves_the_fix_verified(tmp_path, rust_dev_prompts, monkeypatch):
    fix, taken = _fix_through_gate(
        tmp_path, monkeypatch, [_CI.UNKNOWN, _CI.PASS], on_unfinished=pr_cycle.ci_gate.OnUnfinished.RERUN,
    )

    assert taken == [_CI.UNKNOWN, _CI.PASS]
    assert fix.ci_unfinished is None
    assert fix.error_detail is None


def test_a_rerun_that_does_not_finish_either_is_the_last_one(tmp_path, rust_dev_prompts, monkeypatch):
    fix, taken = _fix_through_gate(
        tmp_path, monkeypatch, [_CI.UNKNOWN, _CI.UNKNOWN, _CI.PASS],
        on_unfinished=pr_cycle.ci_gate.OnUnfinished.RERUN,
    )

    assert taken == [_CI.UNKNOWN, _CI.UNKNOWN]
    assert fix.ci_discarded is None
    assert fix.ci_unfinished == "did not finish: timed out after 900s"


def test_a_rerun_that_fails_is_a_verdict_on_the_fix(tmp_path, rust_dev_prompts, monkeypatch):
    """The second run finished and rejected the code, so the fix goes the
    way any failed fix does."""
    fix, taken = _fix_through_gate(
        tmp_path, monkeypatch, [_CI.UNKNOWN, _CI.FAIL], on_unfinished=pr_cycle.ci_gate.OnUnfinished.RERUN,
    )

    assert taken == [_CI.UNKNOWN, _CI.FAIL]
    assert fix.ci_discarded == "39f5b503aa11bb22cc33dd44ee55ff6677889900"
    assert fix.ci_unfinished is None


_HOST_LINE = "error: couldn't create a temp dir: No space left on device (os error 28)"


def _fix_through_host_gate(tmp_path, monkeypatch, runs, **kw):
    """One dev fix whose gate answers `runs` in turn ("host", "code" or
    "pass"): the fix, how many runs the gate took, and the CI-fix rounds."""
    left = list(runs)
    taken: list[str] = []
    outputs = {"host": f"{_HOST_LINE}\n", "code": "error[E0308]: mismatched types\n"}

    def _run_fast(*a, **k):
        kind = left.pop(0)
        taken.append(kind)
        if kind == "pass":
            return pr_cycle.ci_gate.CiRun(_CI.PASS, "ok")
        return pr_cycle.ci_gate.CiRun(_CI.FAIL, outputs[kind], output=outputs[kind])

    monkeypatch.setattr(pr_cycle.ci_gate, "run_fast", _run_fast)
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **k: "source")
    monkeypatch.setattr(pr_cycle.ci_fix, "wait_unless_stopped", lambda seconds: False)
    monkeypatch.setattr(
        pr_cycle.ci_gate, "discard",
        lambda workdir, run, **k: (
            pr_cycle.ci_gate.CiRun(run.outcome, run.tail, discarded="39f5b503aa11bb22cc33dd44ee55ff6677889900")
            if run.outcome is _CI.FAIL else run
        ),
    )
    titles: list[str] = []

    def _role(**k):
        titles.append(k.get("title", ""))
        return RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        )

    fix = _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=[],
        dev_model=_RESOLVED["dev"], escalated_model=None, rundir=tmp_path / "r", cycle=1,
        run_role_fn=_role, pre_fix_head="0" * 40, ci_fast_command="make ci-fast", **kw,
    )
    return fix, taken, [t for t in titles if "CI failure" in t]


def test_a_fix_the_host_keeps_failing_is_kept_unverified(tmp_path, rust_dev_prompts, monkeypatch):
    """A host failure says nothing about the fix. Discarding it lost the
    work, and the retry the discard earned met the same host and ended the
    unit naming a CI failure rather than the host."""
    fix, taken, rounds = _fix_through_host_gate(
        tmp_path, monkeypatch, ["host", "host"], budget=FixBudget(), limits={},
    )

    assert taken == ["host", "host"] and rounds == []
    assert fix.ci_discarded is None
    assert _HOST_LINE in fix.ci_unfinished and "fix the host" in fix.ci_unfinished
    assert "kept, unverified" in fix.error_detail


def test_a_fix_the_host_failed_once_is_judged_by_its_rerun(tmp_path, rust_dev_prompts, monkeypatch):
    fix, taken, rounds = _fix_through_host_gate(
        tmp_path, monkeypatch, ["host", "pass"], budget=FixBudget(), limits={},
    )

    assert taken == ["host", "pass"] and rounds == []
    assert fix.ci_unfinished is None and fix.error_detail is None


def test_a_fix_the_host_failed_with_no_budget_is_kept_unverified(tmp_path, rust_dev_prompts, monkeypatch):
    """`budget=None` runs no round and no rerun; a host failure still
    leaves the fix in place."""
    fix, taken, _rounds = _fix_through_host_gate(tmp_path, monkeypatch, ["host"])

    assert taken == ["host"]
    assert fix.ci_discarded is None
    assert _HOST_LINE in fix.ci_unfinished


def test_a_fix_the_code_failed_with_no_budget_is_still_discarded(tmp_path, rust_dev_prompts, monkeypatch):
    fix, taken, _rounds = _fix_through_host_gate(tmp_path, monkeypatch, ["code"])

    assert fix.ci_discarded == "39f5b503aa11bb22cc33dd44ee55ff6677889900"
    assert fix.ci_unfinished is None


def test_a_run_that_finished_is_not_run_again(tmp_path, rust_dev_prompts, monkeypatch):
    fix, taken = _fix_through_gate(
        tmp_path, monkeypatch, [_CI.PASS, _CI.PASS], on_unfinished=pr_cycle.ci_gate.OnUnfinished.RERUN,
    )

    assert taken == [_CI.PASS]
    assert fix.ci_unfinished is None


# --- a fix that edits but never commits (target-repo plan 56 PR 2) --

def _rev(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_run_dev_fix_names_what_a_fix_left_uncommitted(tmp_path, rust_dev_prompts, monkeypatch):
    """The fact the whole distinction rests on, recorded where the fix
    runs: HEAD did not move, and these paths are still modified. Measured
    AFTER the CI gate, so it names only what a retry can still act on."""
    repo = _repo_at(tmp_path)
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **kw: "neither")

    def _edits_without_committing(**kw):
        (repo / "a.txt").write_text("edited, never committed\n")
        return RoleRunResult(role="backend", cycle=5,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    result = _run_dev_fix(
        workdir=repo, pr_title="PR 2", findings=[], dev_model=_RESOLVED["dev"],
        escalated_model=None, rundir=tmp_path / "r", cycle=5,
        run_role_fn=_edits_without_committing, pre_fix_head=_rev(repo),
    )
    assert result.uncommitted_paths == ("a.txt",)


def test_run_dev_fix_names_nothing_when_the_fix_committed(tmp_path, rust_dev_prompts, monkeypatch):
    """The negative: a fix that moved HEAD landed, whatever else the tree
    holds, so there is nothing uncommitted for the gate to act on."""
    repo = _repo_at(tmp_path)
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **kw: "neither")

    def _commits(**kw):
        (repo / "a.txt").write_text("committed\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                       cwd=repo, check=True)
        return RoleRunResult(role="backend", cycle=1,
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=Path("/dev/null"))

    result = _run_dev_fix(
        workdir=repo, pr_title="PR 2", findings=[], dev_model=_RESOLVED["dev"],
        escalated_model=None, rundir=tmp_path / "r", cycle=1,
        run_role_fn=_commits, pre_fix_head=_rev(repo),
    )
    assert result.uncommitted_paths == ()


def test_a_review_fix_left_uncommitted_gets_one_retry_that_names_the_files(tmp_path, rust_dev_prompts, monkeypatch):
    """The review-loop shape of plan 56 PR 2. First uncommitted fix: one
    retry, and the retry's prompt names the files so the role can commit
    them. Second: block, and the reason says the work is still in the
    worktree rather than calling it a no-op. The operator sees it happen
    on the console, not only in the block reason a cycle later."""
    from reasona import console

    repo = _repo_at(tmp_path)
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    addenda: list[str] = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    def _never_commits(**kw):
        addenda.append(kw.get("addendum") or "")
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        result.uncommitted_paths = ("docs/deployment.md",)
        return result

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _never_commits)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 2", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL"
    assert "still in the worktree" in result.reason
    assert len(addenda) == 2, "the first fix, then exactly one named retry"
    assert addenda[0] == ""
    assert "docs/deployment.md" in addenda[1]
    assert any("never committed" in m and "docs/deployment.md" in m for m in reports)


def test_a_review_fix_that_commits_on_the_named_retry_carries_on(tmp_path, rust_dev_prompts, monkeypatch):
    """The positive that makes the retry worth granting: told which file it
    left, the role commits it, HEAD moves, and the loop runs on normally."""
    repo = _repo_at(tmp_path)
    script = [parse_text_contract(MUST_FIX_TEXT), parse_text_contract(MUST_FIX_TEXT),
              parse_text_contract(PASS_TEXT)]
    calls = {"review": 0, "fix": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        idx = calls["review"]
        calls["review"] += 1
        verdict = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=verdict, raw_output_path=Path("/dev/null"))

    def _commits_on_the_retry(**kw):
        calls["fix"] += 1
        result = RoleRunResult(role="backend", cycle=kw["cycle"], model=kw["dev_model"],
                               review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                               raw_output_path=Path("/dev/null"))
        if calls["fix"] == 1:
            result.uncommitted_paths = ("a.txt",)
            return result
        (repo / "a.txt").write_text("committed on the retry\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
                       cwd=repo, check=True)
        return result

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _commits_on_the_retry)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 2", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert calls["fix"] == 2


def test_a_fixed_claim_with_no_commit_also_earns_one_reviewer_reconfirmation(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The gap project-d's later report found in the fix above: dev
    marked the SAME blocking finding `fixed: ... -- already satisfies
    prior contract` (an earlier cycle's commit already did the work)
    instead of declining it, and made no new commit either way. The
    reconfirmation is earned the same way `fix_account.all_settled()`
    covers both an account's `fixed:` claim and a reasoned decline."""
    repo = _repo_at(tmp_path)
    prompts: list[str] = []
    script = [parse_text_contract(MUST_FIX_TEXT), parse_text_contract(MUST_FIX_TEXT),
              parse_text_contract(PASS_TEXT)]
    calls = {"review": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role != "reviewer":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        prompts.append(prompt)
        idx = calls["review"]
        calls["review"] += 1
        verdict = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=verdict, raw_output_path=Path("/dev/null"))

    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("- fixed: src/a.rs:10 -- also satisfies prior contract\n")

    def _claims_already_fixed(**kw):
        return RoleRunResult(
            role="backend", cycle=kw["cycle"],
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=account_file,
        )

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _claims_already_fixed)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 7", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert calls["review"] == 3, "initial review, then exactly one reconfirmation, no more"
    assert "also satisfies prior contract" in prompts[-1]


def test_a_declined_finding_with_no_commit_earns_one_reviewer_reconfirmation(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The project-d shape (plan 01, PR 7, 2026-09-22): a reviewer's
    MUST_FIX no longer describes the tree, dev correctly declines it with a
    reason, and the fix makes no commit. One bounded reviewer
    reconfirmation is earned before the plain no-op fail -- and when the
    reconfirming reviewer (told what dev said) reverses itself, the unit
    proceeds instead of blocking on dev's honesty."""
    repo = _repo_at(tmp_path)
    prompts: list[str] = []
    script = [parse_text_contract(MUST_FIX_TEXT), parse_text_contract(MUST_FIX_TEXT),
              parse_text_contract(PASS_TEXT)]
    calls = {"review": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role != "reviewer":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        prompts.append(prompt)
        idx = calls["review"]
        calls["review"] += 1
        verdict = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=verdict, raw_output_path=Path("/dev/null"))

    account_file = tmp_path / "fix-out.txt"
    account_file.write_text(
        "- not fixed: src/a.rs:10 -- already deduplicated into boundary.rs, nothing to change\n"
    )

    def _declines_with_reason(**kw):
        return RoleRunResult(
            role="backend", cycle=kw["cycle"],
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=account_file,
        )

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declines_with_reason)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 7", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert calls["review"] == 3, "initial review, then exactly one reconfirmation, no more"
    assert "already deduplicated into boundary.rs" in prompts[-1]
    assert "src/a.rs:10" in prompts[-1]


def test_a_second_unmoved_cycle_after_the_reconfirmation_fails_like_an_ordinary_no_op(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """The bound: if the reconfirming reviewer holds its ground, the SAME
    dev account cannot buy a second reconfirmation -- the unit fails on
    the ordinary no-op reason, not a repeat of the addendum."""
    repo = _repo_at(tmp_path)

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("- not fixed: src/a.rs:10 -- stale finding\n")

    def _declines_with_reason(**kw):
        return RoleRunResult(
            role="backend", cycle=kw["cycle"],
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=account_file,
        )

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declines_with_reason)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 7", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL"
    assert "no-op" in result.reason


def test_a_new_finding_on_an_unmoved_tree_is_dispatched_before_failing(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """62-dev (project-e plan 62 PR 8, 2026-09-23): a restart's FULL re-review
    raised MUST_FIX the previous fix never received, on the tree that fix
    left unmoved, and the unit failed as "the same no-op" without dev ever
    seeing them. The new finding gets one dispatch first."""
    repo = _repo_at(tmp_path)
    new_finding = MUST_FIX_TEXT.replace(
        "\nVERDICT: FAIL\n",
        "- [MEDIUM] src/b.rs:3 bar\n  || contract: c2\n  || scenario: s2\n  || fix: f2\n\nVERDICT: FAIL\n",
    )
    script = [parse_text_contract(MUST_FIX_TEXT), parse_text_contract(new_finding),
              parse_text_contract(PASS_TEXT)]
    calls = {"review": 0, "fix": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role != "reviewer":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        idx = calls["review"]
        calls["review"] += 1
        verdict = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=verdict, raw_output_path=Path("/dev/null"))

    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("- not fixed: src/a.rs:10 -- stale finding\n")

    def _declines(**kw):
        calls["fix"] += 1
        return RoleRunResult(
            role="backend", cycle=kw["cycle"],
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=account_file,
        )

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declines)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 8", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert calls["fix"] == 2


def _scan_scripted(script, prompts=None):
    """A run_role_fn whose review passes and whose bugbot answers `script`
    in turn, PASS once it runs out; compliance always passes."""
    calls = {"bugbot": 0}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        if role != "bugbot":
            return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                                 raw_output_path=Path("/dev/null"))
        if prompts is not None:
            prompts.append(prompt)
        idx = calls["bugbot"]
        calls["bugbot"] += 1
        verdict = parse_text_contract(script[idx] if idx < len(script) else PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=verdict, raw_output_path=Path("/dev/null"))

    return _fn, calls


def _declining_fix(account_file, calls=None):
    def _fix(**kw):
        if calls is not None:
            calls["fix"] = calls.get("fix", 0) + 1
        return RoleRunResult(
            role="backend", cycle=kw["cycle"],
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=account_file,
        )
    return _fix


def test_a_scan_finding_declined_with_no_commit_earns_one_scanner_reconfirmation(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """project-e plan 67 PR 1: dev declined a bugbot MUST_FIX with a reason and
    made no commit, and the scan stage failed on the no-op at once -- the
    review stage would have asked the reviewer to re-check first."""
    repo = _repo_at(tmp_path)
    prompts: list[str] = []
    _fn, calls = _scan_scripted([MUST_FIX_TEXT, MUST_FIX_TEXT, PASS_TEXT], prompts)
    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("- not fixed: src/a.rs:10 -- the plan assigns this to PR 2\n")
    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declining_fix(account_file))

    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert calls["bugbot"] == 3, "initial scan, then exactly one reconfirmation"
    assert "the plan assigns this to PR 2" in prompts[-1]
    assert "the plan assigns this to PR 2" not in prompts[1]


def test_a_scan_reconfirmation_that_holds_fails_like_an_ordinary_no_op(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    repo = _repo_at(tmp_path)
    _fn, calls = _scan_scripted([MUST_FIX_TEXT] * 6)
    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("- not fixed: src/a.rs:10 -- the plan assigns this to PR 2\n")
    fixes: dict = {}
    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declining_fix(account_file, fixes))

    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL" and result.stage == "scan"
    assert "no-op" in result.reason
    assert calls["bugbot"] == 3 and fixes["fix"] == 1


def test_a_scan_finding_with_no_reason_still_fails_on_the_no_op(tmp_path, rust_dev_prompts, monkeypatch):
    """No account settles the finding, so no reconfirmation is offered."""
    repo = _repo_at(tmp_path)
    _fn, calls = _scan_scripted([MUST_FIX_TEXT] * 6)
    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("nothing to account for\n")
    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declining_fix(account_file))

    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict == "FAIL" and "no-op" in result.reason
    assert calls["bugbot"] == 2


def test_a_new_scan_finding_on_an_unmoved_tree_is_dispatched_before_failing(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    repo = _repo_at(tmp_path)
    new_finding = MUST_FIX_TEXT.replace(
        "\nVERDICT: FAIL\n",
        "- [MEDIUM] src/b.rs:3 bar\n  || contract: c2\n  || scenario: s2\n  || fix: f2\n\nVERDICT: FAIL\n",
    )
    _fn, _ = _scan_scripted([MUST_FIX_TEXT, new_finding, PASS_TEXT])
    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("nothing to account for\n")
    fixes: dict = {}
    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declining_fix(account_file, fixes))

    result = run_pr_cycle(
        workdir=repo, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert fixes["fix"] == 2


def test_a_reverted_uncommitted_fix_says_so_on_the_console(tmp_path, rust_dev_prompts, monkeypatch):
    """The console line has to say WHAT was reverted: an uncommitted edit
    that the gate snapshotted is not "the fix commit", and the rescue ref
    is where it went."""
    from reasona import console

    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    monkeypatch.setattr(
        pr_cycle.ci_gate, "run_fast",
        lambda *a, **kw: pr_cycle.ci_gate.CiRun(pr_cycle.ci_gate.CiOutcome.FAIL, "make: *** [clippy] Error 101"),
    )
    monkeypatch.setattr(
        pr_cycle.ci_gate, "discard",
        lambda workdir, run, **kw: pr_cycle.ci_gate.CiRun(
            run.outcome, run.tail,
            discarded="5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a", discarded_uncommitted=True,
        ),
    )
    monkeypatch.setattr(pr_cycle.ci_gate, "classify_change", lambda *a, **kw: "source")

    _run_dev_fix(
        workdir=tmp_path, pr_title="PR 1", findings=[],
        dev_model=_RESOLVED["dev"], escalated_model=None, rundir=tmp_path / "r", cycle=1,
        run_role_fn=lambda **kw: RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=Path("/dev/null"),
        ),
        pre_fix_head="0" * 40, ci_fast_command="make ci-fast",
    )

    line = next(m for m in reports if "reverted" in m)
    assert "uncommitted" in line
    assert "5a5a5a5a" in line


# --- a re-run's reset checkpoint must still be resumable ---------------------

def test_run_pr_cycle_resumes_from_a_checkpoint_reset_allowances_left(tmp_path, rust_dev_prompts):
    """`ledger.reset_allowances()` DELETES the allowance keys, and the dict
    it leaves is still truthy -- phase, cycle and route survive, which is
    the point. An `if progress` guard therefore reads a complete
    checkpoint that is not there, and `progress["budget"]` raised
    `KeyError` on the first unit of every re-run (measured on
    target-repo plan 56 PR-5, which crashed on resume).

    Built through the real `reset_allowances()` rather than a hand-written
    dict, because the bug was in the seam between the two: a test that
    writes its own "reset" progress agrees with whatever the reader
    expects and proves nothing."""
    from reasona import ledger

    ledger.save_progress(
        tmp_path, "plan", "pr-1",
        {
            "phase": "review", "review_cycle": 5, "route": "FULL",
            "pending_confirm": [], "scan_cycle": 0, "scope_suffix": "",
            "budget": {"review_cycles": 5, "total_used": 5},
            "recurrence": {"escalated": 3},
            "review_convergence": {"counts": [9, 7, 3, 3, 9]},
            "scan_convergence": {"counts": []},
            "review_inconclusive": 1, "scan_inconclusive": 0,
        },
    )
    ledger.reset_allowances(tmp_path, "plan", ["pr-1"])

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 5", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan", stage_name="pr-1",
    )

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    # The allowance really is back, not merely non-crashing: the checkpoint
    # this run writes starts from zero rather than the 5 it resumed over.
    saved = ledger.load_progress(tmp_path, "plan", "pr-1")
    assert saved["budget"]["review_cycles"] == 0
    # Empty, not merely short: this cycle PASSED, and `evaluate()` records a
    # count only on the FIX_REQUIRED path -- so the window carries nothing
    # from the five cycles this checkpoint resumed over.
    assert saved["review_convergence"]["counts"] == []


def _scan_checkpoint(fingerprint: str) -> dict:
    """What a unit that passed a BOUNDED review and stopped inside scan left."""
    return {
        "phase": "scan", "review_cycle": 3, "route": "BOUNDED",
        "pending_confirm": [], "scan_cycle": 2, "scope_suffix": "",
        "manifest_fingerprint": fingerprint,
    }


def _review_dispatches(tmp_path, progress) -> int:
    from reasona import ledger

    ledger.save_progress(tmp_path, "plan", "pr-1", progress)
    roles = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        roles.append(role)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan", stage_name="pr-1",
        files=["a.py"], pr_section="new section",
    )
    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    return roles.count("reviewer")


def test_a_checkpoint_under_a_changed_contract_reviews_again_in_full(tmp_path, rust_dev_prompts):
    """The review this checkpoint resumes past passed a section the plan has
    since rewritten. Resuming into scan would ship a diff nothing reviewed
    against the contract that now stands."""
    stale = _manifest_fingerprint(["a.py"], "old section")
    assert _review_dispatches(tmp_path, _scan_checkpoint(stale)) >= 1


def test_a_checkpoint_under_the_same_contract_resumes_into_scan(tmp_path, rust_dev_prompts):
    current = _manifest_fingerprint(["a.py"], "new section")
    assert _review_dispatches(tmp_path, _scan_checkpoint(current)) == 0


def test_a_prior_cycles_own_manifest_widening_does_not_reopen_review(tmp_path, rust_dev_prompts):
    """docs/plans/07-contract-gate.md's own incident: the checkpoint this
    resumes past was fingerprinted from a LIVE worktree re-read
    (`_current_unit_manifest()`, called every cycle -- see its docstring)
    AFTER a fix commit widened this unit's own `files:` entry. The `files`/
    `pr_section` this run is CALLED with are the caller's one-time snapshot
    from before that fix commit landed -- unchanged since, on this
    resumed run, nothing widened anything again. Comparing the checkpoint
    against that stale snapshot instead of a fresh re-read reports a
    contract change that never happened from the worktree's own point of
    view and restarts review FULL over nothing."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    plan_file = tmp_path / "docs" / "plans" / "sample.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(
        "---\n"
        "plan: sample\n"
        "pr_units:\n"
        '  - index: "1"\n'
        '    title: "x"\n'
        "    files: [src/a.rs]\n"
        "---\n\n"
        "## PR 1: x\n\n"
        "- [ ] x\n"
    )
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "add src/a.rs and the plan", cwd=tmp_path)

    # The fix commit a PRIOR cycle already made: widens the plan's own
    # `files:` entry AND actually creates the file it declares, so
    # `_current_unit_manifest()`'s own touched-file guard trusts it.
    (tmp_path / "src" / "b.rs").write_text("new\n")
    plan_file.write_text(
        plan_file.read_text().replace("files: [src/a.rs]", "files: [src/a.rs, src/b.rs]")
    )
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "fix: declare src/b.rs", cwd=tmp_path)

    # The unit's own body text never changed, only its `files:` entry --
    # a PRIOR cycle's own live re-read would have carried this same section.
    section = "- [ ] x"
    widened = _manifest_fingerprint(["src/a.rs", "src/b.rs"], section)
    from reasona import ledger
    ledger.save_progress(tmp_path, "plan", "pr-1", _scan_checkpoint(widened))

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    result = run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED,
        rundir=tmp_path / "run", profile="rust-dev", run_role_fn=_fn,
        plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"], pr_index="1", pr_section=section, plan_path=str(plan_file),
        base_branch="base",
    )
    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    # Resumed straight into scan -- no review dispatch at all this run.
    assert not any(r.role == "reviewer" for r in result.role_results)


def _widening_unit(tmp_path) -> Path:
    """A unit whose plan entry declares only src/a.rs, committed on `base`."""
    _git_repo(tmp_path, mark_base=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.rs").write_text("original\n")
    plan_file = tmp_path / "docs" / "plans" / "sample.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(
        "---\n"
        "plan: sample\n"
        "pr_units:\n"
        '  - index: "1"\n'
        '    title: "x"\n'
        "    files: [src/a.rs]\n"
        "---\n\n"
        "## PR 1: x\n\n"
        "- [ ] x\n"
    )
    _run("git", "add", "-A", cwd=tmp_path)
    _run("git", "commit", "-q", "-m", "add src/a.rs and the plan", cwd=tmp_path)
    return plan_file


def _widen_and_stop(workdir: Path) -> None:
    """The fix this unit's own cycle makes -- declare and create src/b.rs --
    followed by an operator stop, so the run ends on the checkpoint that
    fix produced."""
    from reasona import ledger

    (workdir / "src" / "b.rs").write_text("new\n")
    plan = workdir / "docs" / "plans" / "sample.md"
    plan.write_text(plan.read_text().replace("files: [src/a.rs]", "files: [src/a.rs, src/b.rs]"))
    _run("git", "add", "-A", cwd=workdir)
    _run("git", "commit", "-q", "-m", "fix: declare src/b.rs", cwd=workdir)
    ledger.request_stop(workdir, "plan")


def _run_widening_unit(tmp_path, plan_file, fn):
    return run_pr_cycle(
        workdir=tmp_path, repo_workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED,
        rundir=tmp_path / "run", profile="rust-dev", run_role_fn=fn,
        plan_name="plan", stage_name="pr-1",
        files=["src/a.rs"], pr_index="1", pr_section="- [ ] x", plan_path=str(plan_file),
        base_branch="base",
    )


#: project-e plan 66 PR 22 and PR 14: a fix widened its own unit's `files:` and
#: the run stopped on the checkpoint that fix wrote. The checkpoint carried
#: the fingerprint of the manifest read at the top of that cycle, before
#: the fix, so the resumed run saw a contract change nobody made and sent
#: review back to FULL (PR 14 from scan cycle 1 back to review cycle 4).
def test_a_review_fix_that_widens_its_own_files_checkpoints_the_widened_contract(tmp_path, rust_dev_prompts):
    from reasona import ledger

    plan_file = _widening_unit(tmp_path)

    def fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "backend":
            _widen_and_stop(Path(workdir))
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        return RoleRunResult(role=label or role, cycle=cycle, review_result=parse_text_contract(MUST_FIX_TEXT),
                             raw_output_path=Path("/dev/null"))

    assert _run_widening_unit(tmp_path, plan_file, fn).verdict == "STOPPED"

    progress = ledger.load_progress(tmp_path, "plan", "pr-1")
    assert progress["phase"] == "review"
    live_files, live_section = _current_unit_manifest(
        workdir=tmp_path, log_workdir=tmp_path, plan_path=str(plan_file), pr_index="1",
        stage_name="pr-1", base_branch="base", fallback_files=["src/a.rs"], fallback_section="- [ ] x",
    )
    assert live_files == ["src/a.rs", "src/b.rs"]
    assert not _manifest_changed(progress, files=live_files, section=live_section)


def test_a_scan_fix_that_widens_its_own_files_resumes_into_scan(tmp_path, rust_dev_prompts):
    from reasona import ledger

    plan_file = _widening_unit(tmp_path)

    def first(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        if role == "backend":
            _widen_and_stop(Path(workdir))
            return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                                 raw_output_path=Path("/dev/null"))
        text = MUST_FIX_TEXT if role == "compliance" else PASS_TEXT
        return RoleRunResult(role=label or role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    stopped = _run_widening_unit(tmp_path, plan_file, first)
    assert (stopped.verdict, stopped.stage) == ("STOPPED", "scan")

    ledger.clear_stop(tmp_path, "plan")
    roles: list[str] = []

    def resumed(*, workdir, role, title, prompt, model, rundir, cycle, label=None, files=None, **_):
        roles.append(role)
        return RoleRunResult(role=label or role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    result = _run_widening_unit(tmp_path, plan_file, resumed)
    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert "reviewer" not in roles  # resumed into scan, review not reopened


def test_reasonas_own_state_is_not_work_left_uncommitted(tmp_path, no_global_gitignore):
    """What `gh_pr` refuses a PR over and the named retry names. Neither may
    count reasona's own `.reasona/` writes -- a unit's acceptance file lands
    there in every worktree -- as work a fix left behind."""
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("v1\n")
    subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-qm", "init"], cwd=tmp_path, check=True)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "acceptance-pr-1.json").write_text("{}\n")
    (tmp_path / "b.txt").write_text("left behind\n")

    assert pr_cycle._uncommitted_paths(tmp_path) == ("b.txt",)


def test_every_allowance_key_reset_drops_can_be_absent(tmp_path, rust_dev_prompts):
    """The structural guard on the seam above. `_ALLOWANCE_KEYS` is a list
    one edit away from growing, and a key added there whose reader still
    subscripts `progress[...]` directly reproduces this crash. Driving the
    tuple itself means that edit fails here rather than on someone's run."""
    from reasona import ledger

    complete = {
        "phase": "review", "review_cycle": 2, "route": "FULL",
        "pending_confirm": [], "scan_cycle": 0, "scope_suffix": "",
        "budget": {"review_cycles": 2, "total_used": 2},
        "recurrence": {"escalated": 1},
        "review_convergence": {"counts": [4, 4]},
        "scan_convergence": {"counts": []},
        "review_inconclusive": 1, "scan_inconclusive": 1,
    }
    assert set(ledger._ALLOWANCE_KEYS) <= set(complete), "this fixture no longer covers every allowance key"

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    for dropped in ledger._ALLOWANCE_KEYS:
        stage = f"pr-{dropped}"
        ledger.save_progress(tmp_path, "plan", stage, {k: v for k, v in complete.items() if k != dropped})
        result = run_pr_cycle(
            workdir=tmp_path, pr_title="PR 5", resolved=_RESOLVED, rundir=tmp_path / "run",
            profile="rust-dev", run_role_fn=_fn, plan_name="plan", stage_name=stage,
        )
        assert result.verdict in ("PASS", "PASS_WITH_NOTES"), f"{dropped}: {result.reason}"


@pytest.mark.parametrize(("configured", "expected"), [
    ("run_plan:\n  exhausted_retries: 4\n", 4),
    ("", 15),
])
def test_a_unit_warmup_waits_by_the_repo_root_s_run_plan_limits(tmp_path, monkeypatch, configured, expected):
    """The unit worktree carries no `.reasona/`, so the limits come from the
    repo root."""
    unit_workdir = tmp_path / "unit"
    repo_workdir = tmp_path / "repo"
    unit_workdir.mkdir()
    (repo_workdir / ".reasona").mkdir(parents=True)
    (repo_workdir / ".reasona" / "reasona.yml").write_text(configured)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    seen = []

    def fake_warm(*, model, workdir, log_path, limits=None, on_capacity):
        seen.append((workdir, limits))
        return warmup.WarmupOutcome(ok=False, tool=model.adapter, spec="codex:m:high", reason="x", raw_tail="")

    monkeypatch.setattr(warmup, "warm", fake_warm)
    resolve_unit_session(
        model=ResolvedModel("dev", "m", "codex", "high", "default"), phase="main", index=1, naming_index=1,
        workdir=unit_workdir, repo_workdir=repo_workdir, plan_name="plan", stage_name="pr-1",
        rundir=tmp_path / "run",
    )

    assert seen[0][0] == unit_workdir
    assert seen[0][1]["exhausted_retries"] == expected


def test_a_no_op_fail_on_findings_outside_files_says_to_assign_them_in_the_plan(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """project-e plan 64 PR 16: every surviving finding sat outside the unit's
    files:, dev declined them, and the fail named only the findings."""
    repo = _repo_at(tmp_path)

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        text = MUST_FIX_TEXT if role == "reviewer" else PASS_TEXT
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    account_file = tmp_path / "fix-out.txt"
    account_file.write_text("- not fixed: src/a.rs:10 -- outside this PR's files:, the plan gives it to PR 41\n")

    def _declines(**kw):
        return RoleRunResult(role="backend", cycle=kw["cycle"],
                             review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=account_file)

    monkeypatch.setattr(pr_cycle, "_run_dev_fix", _declines)
    result = run_pr_cycle(
        workdir=repo, pr_title="PR 16", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, files=["docs/release.md"],
    )

    assert result.verdict == "FAIL"
    assert "outside this PR's files:" in result.reason


_RECORD_CLAIM = "- not fixed: config.yaml:1 -- a record: it quotes §2.1 as the defect's evidence\n"
_CLAIM_RAISED = (
    "MUST_FIX:\n- [HIGH] config.yaml:1 pointer\n  || contract: c\n  || scenario: s\n  || fix: f\n\nVERDICT: FAIL\n"
)


def _record_claim_unit(tmp_path, monkeypatch, *, reviewer_raises: bool):
    """PR 1 removed `## 2.1 Ports`; `config.yaml`, no unit's file, still
    cites it; dev declines it as a record and makes no commit."""
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_HANDOVER_PLAN.replace("files: [config.yaml]", "files: [other.yaml]"))
    _doc_move_unit(tmp_path, "# see docs/deployment.md §2.1\n")
    prompts: list[str] = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        text = PASS_TEXT
        if role == "reviewer":
            prompts.append(prompt)
            if reviewer_raises and "declined these lines as records" in prompt:
                text = _CLAIM_RAISED
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(text),
                             raw_output_path=Path("/dev/null"))

    account = tmp_path / "fix-out.txt"
    account.write_text(_RECORD_CLAIM)
    monkeypatch.setattr(pr_cycle, "_run_dev_fix", lambda **kw: RoleRunResult(
        role="backend", cycle=kw["cycle"], review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
        raw_output_path=account,
    ))
    return _run_plan_unit(tmp_path, "1", ["docs/deployment.md"], _fn), prompts


def test_a_line_dev_declines_as_a_record_is_kept_when_no_reviewer_disputes_it(
    tmp_path, rust_dev_prompts, monkeypatch,
):
    """project-e plan 64 PR 20: dev declined two lines citing the removed sections
    as records and both reviewers agreed, but only a human could exempt
    them; the unit failed on the synthetic MUST_FIX alone."""
    from reasona import ledger

    result, prompts = _record_claim_unit(tmp_path, monkeypatch, reviewer_raises=False)

    assert result.verdict in ("PASS", "PASS_WITH_NOTES"), result.reason
    assert "a record: it quotes §2.1 as the defect's evidence" in prompts[1]
    assert ledger.read_agent_kept_references(tmp_path, "p", "pr-1") == {"config.yaml": ["§2.1"]}


def test_a_record_claim_a_reviewer_disputes_stays_a_must_fix(tmp_path, rust_dev_prompts, monkeypatch):
    from reasona import ledger

    result, _ = _record_claim_unit(tmp_path, monkeypatch, reviewer_raises=True)

    assert result.verdict == "FAIL"
    assert ledger.read_agent_kept_references(tmp_path, "p", "pr-1") == {}


def _judge_finding(path="a.rs", contract="the rule"):
    from reasona.finding_adapter import Disposition, Finding, Severity
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path=path, line=3, symbol="parse",
        contract=contract, scenario="s", fix="f",
    )


def _judge_fn(tmp_path, answer, calls):
    """A run_role stand-in that answers the recurrence judge with `answer`."""
    def _fn(**kwargs):
        calls.append(kwargs)
        out = tmp_path / f"judge-{len(calls)}.txt"
        if answer is not None:
            out.write_text(answer)
        return RoleRunResult(
            role=kwargs["role"], cycle=kwargs["cycle"],
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )
    return _fn


def test_restated_keys_asks_the_dev_model_in_a_fresh_session(tmp_path):
    """§3.275: the dev model judges, and in a session of its own -- no
    store key and no session id, so it carries nothing from the fixes it
    made."""
    from reasona import recurrence_judge
    prior, reworded = _judge_finding(), _judge_finding(contract="the rule, again")
    calls = []

    restated = pr_cycle.restated_keys(
        [prior], [reworded],
        workdir=tmp_path, rundir=tmp_path / "run", cycle=2, phase="main", stage_name="pr-1",
        model=_RESOLVED["dev"], run_role_fn=_judge_fn(tmp_path, '[{"id": "C1", "same_as": ["P1"]}]', calls),
    )

    assert restated == {reworded.key(): (prior.key(),)}
    assert len(calls) == 1
    call = calls[0]
    assert call["role"] == recurrence_judge.ROLE
    assert call["model"] == _RESOLVED["dev"]
    assert call["cycle"] == 2 and call["phase"] == "main"
    assert not {"plan_name", "stage_name", "session_id", "new_session"} & set(call)
    assert recurrence_judge.judge_prompt([prior], [reworded]) == call["prompt"]


def test_restated_keys_skips_the_dispatch_with_nothing_to_judge(tmp_path):
    prior = _judge_finding()
    calls = []
    fn = _judge_fn(tmp_path, "[]", calls)
    common = dict(workdir=tmp_path, rundir=tmp_path, cycle=2, phase="main", stage_name="pr-1",
                  model=_RESOLVED["dev"], run_role_fn=fn)

    assert pr_cycle.restated_keys([], [prior], **common) == {}
    assert pr_cycle.restated_keys([prior], [prior], **common) == {}
    assert pr_cycle.restated_keys([prior], [], **common) == {}
    assert calls == []


@pytest.mark.parametrize("answer", [None, "", "the same defect, I think"])
def test_restated_keys_returns_none_on_an_unusable_answer(tmp_path, answer, monkeypatch):
    prior, reworded = _judge_finding(), _judge_finding(contract="again")
    calls, reports = [], []
    monkeypatch.setattr(pr_cycle.console, "report", lambda stage, msg: reports.append(msg))

    restated = pr_cycle.restated_keys(
        [prior], [reworded],
        workdir=tmp_path, rundir=tmp_path, cycle=2, phase="main", stage_name="pr-1",
        model=_RESOLVED["dev"], run_role_fn=_judge_fn(tmp_path, answer, calls),
    )

    assert restated is None
    assert len(calls) == 1
    assert any("recurrence judge" in m for m in reports)


def test_restated_keys_falls_back_when_the_model_is_unavailable(tmp_path, monkeypatch):
    """The judge is a second opinion on recurrence, not a step the unit
    needs: an unavailable model leaves this cycle on exact keys, and the
    next dev dispatch meets the same model and stops the unit itself."""
    prior, reworded = _judge_finding(), _judge_finding(contract="again")
    reports = []
    monkeypatch.setattr(pr_cycle.console, "report", lambda stage, msg: reports.append(msg))

    def _fn(**kwargs):
        result = RoleRunResult(role=kwargs["role"], cycle=2, review_result=ReviewResult(role_status=RoleStatus.ERROR), raw_output_path=tmp_path / "x")
        raise pr_cycle.ModelUnavailableAbort(result, reason="quota exhausted", model=kwargs["model"])

    restated = pr_cycle.restated_keys(
        [prior], [reworded],
        workdir=tmp_path, rundir=tmp_path, cycle=2, phase="main", stage_name="pr-1",
        model=_RESOLVED["dev"], run_role_fn=_fn,
    )

    assert restated is None
    assert any("quota exhausted" in m for m in reports)


def test_restated_keys_logs_the_judge_dispatch(tmp_path):
    """A row per judgment, so its time and failures show in `cycles.jsonl`
    the way every other dispatch's do. Nothing is logged with nothing to
    judge."""
    prior, reworded = _judge_finding(), _judge_finding(contract="again")
    calls, logged = [], []
    common = dict(workdir=tmp_path, rundir=tmp_path, cycle=2, phase="main", stage_name="pr-1",
                  model=_RESOLVED["dev"], run_role_fn=_judge_fn(tmp_path, "[]", calls),
                  log_fn=lambda r, m: logged.append((r.role, m)))

    pr_cycle.restated_keys([prior], [prior], **common)
    assert logged == []

    pr_cycle.restated_keys([prior], [reworded], **common)
    assert logged == [(pr_cycle.recurrence_judge.ROLE, _RESOLVED["dev"])]


def test_restated_keys_logs_an_unavailable_judge(tmp_path, monkeypatch):
    prior, reworded = _judge_finding(), _judge_finding(contract="again")
    logged = []
    monkeypatch.setattr(pr_cycle.console, "report", lambda stage, msg: None)

    def _fn(**kwargs):
        result = RoleRunResult(role=kwargs["role"], cycle=2, review_result=ReviewResult(role_status=RoleStatus.ERROR), raw_output_path=tmp_path / "x")
        raise pr_cycle.ModelUnavailableAbort(result, reason="quota exhausted", model=kwargs["model"])

    pr_cycle.restated_keys(
        [prior], [reworded],
        workdir=tmp_path, rundir=tmp_path, cycle=2, phase="main", stage_name="pr-1",
        model=_RESOLVED["dev"], run_role_fn=_fn, log_fn=lambda r, m: logged.append(r.review_result.role_status),
    )

    assert logged == [RoleStatus.ERROR]


def _review_finding_text(contract: str) -> str:
    return (
        "MUST_FIX:\n"
        "- [HIGH] src/a.rs:4 parse\n"
        f"  || contract: {contract}\n"
        "  || scenario: s\n"
        "  || fix: f\n"
        "\n"
        "VERDICT: FAIL\n"
    )


def _restating_cycle_fn(tmp_path, judge_answer, dev_models):
    """Review raises one defect, then the same defect in other words, then
    passes; the recurrence judge answers `judge_answer`."""
    contracts = {1: "parse must reject an empty header", 2: "an empty header must not be accepted by parse"}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        out = Path("/dev/null")
        if role == "reviewer" and cycle in contracts:
            result = parse_text_contract(_review_finding_text(contracts[cycle]))
        elif role == pr_cycle.recurrence_judge.ROLE:
            out = tmp_path / f"judge-c{cycle}.txt"
            out.write_text(judge_answer)
            result = ReviewResult(role_status=RoleStatus.COMPLETE)
        else:
            if role == "backend":
                dev_models.append(model)
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=out)

    return _fn


def test_a_restated_review_finding_escalates_the_next_fix(tmp_path, rust_dev_prompts, monkeypatch):
    """§3.275: the judge's pairing reaches `observed_recurrence`, so the
    fix after a restated finding goes to the escalation model. The route is
    a full review that does not escalate on its own (§3.270), leaving
    recurrence the only trigger that can."""
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL_TESTS_DOCS")
    dev_models = []
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_restating_cycle_fn(tmp_path, '[{"id": "C1", "same_as": ["P1"]}]', dev_models),
    )

    assert [m.model for m in dev_models[:2]] == ["sonnet", "opus"]
    from reasona import cycles_log
    judged = [r for r in cycles_log.read_records(tmp_path) if r.get("role") == pr_cycle.recurrence_judge.ROLE]
    assert [(r["stage"], r["cycle"]) for r in judged] == [("review", 2)]


def test_a_review_finding_the_judge_calls_new_is_fixed_by_dev(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL_TESTS_DOCS")
    dev_models = []
    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_restating_cycle_fn(tmp_path, '[{"id": "C1", "same_as": []}]', dev_models),
    )

    assert [m.model for m in dev_models[:2]] == ["sonnet", "sonnet"]


def test_a_restated_scan_finding_escalates_the_next_fix(tmp_path, rust_dev_prompts, monkeypatch):
    """The scan stage pairs restated findings the same way the review
    stage does."""
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL_TESTS_DOCS")
    contracts = {1: "parse must reject an empty header", 2: "an empty header must not be accepted by parse"}
    dev_models = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        out = Path("/dev/null")
        if role == "compliance" and cycle in contracts:
            result = parse_text_contract(_review_finding_text(contracts[cycle]))
        elif role == pr_cycle.recurrence_judge.ROLE:
            out = tmp_path / f"judge-c{cycle}.txt"
            out.write_text('[{"id": "C1", "same_as": ["P1"]}]')
            result = ReviewResult(role_status=RoleStatus.COMPLETE)
        else:
            if role == "backend":
                dev_models.append(model)
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=out)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn,
    )

    assert [m.model for m in dev_models[:2]] == ["sonnet", "opus"]
    from reasona import cycles_log
    judged = [r for r in cycles_log.read_records(tmp_path) if r.get("role") == pr_cycle.recurrence_judge.ROLE]
    assert [(r["stage"], r["cycle"]) for r in judged] == [("scan", 2)]


def test_restated_keys_reverts_a_judge_that_writes_and_drops_its_answer(tmp_path, monkeypatch):
    """The judge is read-only like any reviewer: a write is reverted, and an
    answer from a session that broke that rule is not used."""
    repo = _repo_at(tmp_path)
    prior, reworded = _judge_finding(), _judge_finding(contract="again")
    reports = []
    monkeypatch.setattr(pr_cycle.console, "report", lambda stage, msg: reports.append(msg))
    answer = tmp_path / "answer.txt"
    answer.write_text('[{"id": "C1", "same_as": ["P1"]}]')

    def _fn(**kwargs):
        (repo / "stray.txt").write_text("written by the judge\n")
        return RoleRunResult(role=kwargs["role"], cycle=2, review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
                             raw_output_path=answer)

    restated = pr_cycle.restated_keys(
        [prior], [reworded],
        workdir=repo, rundir=tmp_path / "run", cycle=2, phase="main", stage_name="pr-1",
        model=_RESOLVED["dev"], run_role_fn=_fn,
    )

    assert restated is None
    assert not (repo / "stray.txt").exists()
    assert any("recurrence judge" in m and "reverted" in m for m in reports)


@pytest.mark.parametrize(("contract_changed", "first_fix"), [(True, "sonnet"), (False, "opus")])
def test_a_contract_restart_is_no_scope_exceeded(tmp_path, rust_dev_prompts, contract_changed, first_fix):
    """project-e plan 66 PR 11: a resume that drops the stored route because the
    plan contract changed re-reviews in full with no fix behind it, so the
    fix after that review is ordinary. A stored FULL route, read on a plain
    resume, still escalates it."""
    from reasona import ledger

    ledger.save_progress(tmp_path, "plan", "pr-1", {
        "phase": "review", "review_cycle": 3, "route": "FULL",
        "pending_confirm": [], "scan_cycle": 0, "scope_suffix": "",
        "manifest_fingerprint": "stale" if contract_changed else _manifest_fingerprint(None, None),
    })
    dev_models = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        if role == "reviewer" and cycle == 4:
            result = parse_text_contract(_review_finding_text("parse must reject an empty header"))
        else:
            if role == "backend":
                dev_models.append(model)
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan", stage_name="pr-1",
    )

    assert dev_models[0].model == first_fix


def _first_fix_after_a_cycle_one_retry(tmp_path, **kwargs):
    """Cycle 1's review is inconclusive and retried, the retry raises a
    finding; returns the model of the fix that follows it."""
    dev_models = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        if role == "reviewer" and cycle == 1:
            result = ReviewResult(role_status=RoleStatus.INCONCLUSIVE)
        elif role == "reviewer" and cycle == 2:
            result = parse_text_contract(_review_finding_text("parse must reject an empty header"))
        else:
            if role == "backend":
                dev_models.append(model)
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, **kwargs,
    )
    return dev_models[0].model


def test_a_retried_first_review_is_no_scope_exceeded(tmp_path, rust_dev_prompts):
    """The route still holds its default after an inconclusive cycle 1, with
    no fix behind it."""
    assert _first_fix_after_a_cycle_one_retry(tmp_path) == "sonnet"


def test_a_resumed_default_route_is_no_scope_exceeded(tmp_path, rust_dev_prompts):
    """A checkpoint written before any fix -- here the inconclusive cycle 1's,
    with a stop honored before the retry -- stores no route, so the resume
    does not read the default as a fix's."""
    from reasona import ledger

    def _stop_in_cycle_one(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        ledger.request_stop(tmp_path, "plan")
        return RoleRunResult(role=role, cycle=cycle, review_result=ReviewResult(role_status=RoleStatus.INCONCLUSIVE),
                             raw_output_path=Path("/dev/null"))

    stopped = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_stop_in_cycle_one, plan_name="plan", stage_name="pr-1",
    )
    assert stopped.verdict == "STOPPED"
    ledger.clear_stop(tmp_path, "plan")

    assert _first_fix_after_a_cycle_one_retry(tmp_path, plan_name="plan", stage_name="pr-1") == "sonnet"


def test_a_fix_that_committed_nothing_stores_no_route(tmp_path, rust_dev_prompts):
    """A fix that left HEAD where it was produced no diff, so the FULL route
    read from it is no spill. A stop right after it, then a resume, must
    not escalate the next fix as `scope_exceeded`."""
    from reasona import ledger

    _git_repo(tmp_path)

    def _no_commit_then_stop(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        if role == "reviewer":
            result = parse_text_contract(_review_finding_text("parse must reject an empty header"))
        else:
            ledger.request_stop(tmp_path, "plan")
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    stopped = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_no_commit_then_stop, plan_name="plan", stage_name="pr-1",
    )
    assert stopped.verdict == "STOPPED"
    ledger.clear_stop(tmp_path, "plan")

    dev_models = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        if role == "reviewer" and cycle == 2:
            result = parse_text_contract(_review_finding_text("parse must reject a truncated body"))
        else:
            if role == "backend":
                dev_models.append(model)
            result = parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, plan_name="plan", stage_name="pr-1",
    )

    assert dev_models[0].model == "sonnet"


def test_reviewers_receive_the_units_shared_sections(tmp_path, rust_dev_prompts):
    """A shared section travels wherever the unit's own section does: the
    review fan-out and the scan stage."""
    shared = {"docs-move": "## Doc move rules [shared: docs-move]\n\nLeave an index at the old path."}
    prompts = {}

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, **_):
        prompts.setdefault(role, prompt)
        return RoleRunResult(role=role, cycle=cycle, review_result=parse_text_contract(PASS_TEXT),
                             raw_output_path=Path("/dev/null"))

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fn, pr_index="1", pr_section="- [ ] move the doc",
        pr_shared=shared, files=["src/a.rs"],
    )

    for role in ("reviewer", "compliance"):
        assert "Leave an index at the old path." in prompts[role], role
        assert prompts[role].index("move the doc") < prompts[role].index("Leave an index")


def test_a_unit_without_shared_sections_gets_no_shared_block():
    block = pr_cycle._pr_unit_context_block(
        pr_index="1", pr_title="t", workdir=Path("/w"), section="- [ ] x", files=None, shared={},
    )

    assert "Shared plan sections" not in block


def test_repo_bound_run_role_reads_the_top_level_repo_s_limits(tmp_path, monkeypatch):
    """The real `run_role` comes back with `repo_workdir` filled in, so a
    caller dispatching from a unit's own worktree -- which carries no
    `.reasona/reasona.yml` -- still runs on the repo's `run_plan:` limits."""
    captured = {}

    def fake_dispatch_run_role(*, log_path, limits=None, **_):
        captured["limits"] = limits
        write_result_log(log_path, PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_dispatch_run_role)
    unit_worktree = tmp_path / "worktree"
    unit_worktree.mkdir()
    top_level_repo = tmp_path / "repo"
    (top_level_repo / ".reasona").mkdir(parents=True)
    (top_level_repo / ".reasona" / "reasona.yml").write_text("run_plan:\n  dev_dispatch_timeout_s: 9000\n")

    bound = pr_cycle.repo_bound(run_role, top_level_repo)
    bound(
        workdir=unit_worktree, role="backend", title="t", prompt="p",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", cycle=1,
    )

    assert captured["limits"]["dev_dispatch_timeout_s"] == 9000


def test_repo_bound_leaves_a_test_double_and_a_missing_repo_alone(tmp_path):
    def double(**_):
        return None

    assert pr_cycle.repo_bound(double, tmp_path) is double
    assert pr_cycle.repo_bound(run_role, None) is run_role


# --- a command as a scanner (`run_plan.plan_complete`'s remediation unit) -------


#: Every role that answers with a verdict rather than a fix.
_SCANNING_ROLES = ("reviewer", "recheck", "bugbot", "compliance")


class _Command:
    """A scripted `command_scan`: each call pops the next (rc, output)."""

    def __init__(self, *runs):
        self.runs = list(runs)
        self.calls: list[Path] = []

    def __call__(self, workdir):
        self.calls.append(Path(workdir))
        rc, output = self.runs.pop(0) if self.runs else (0, "clean\n")
        return pr_cycle.CommandCheck(passed=rc == 0, output=output, detail=f"exit {rc}", name="plan_complete")


def _fix_writing(tmp_path, text):
    """A run_role_fn that answers every review/scan PASS and every dev fix
    with `text` as its output file."""
    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None, **_):
        out = tmp_path / f"{role}-{label}-{cycle}.out"
        out.write_text(text if role not in _SCANNING_ROLES else PASS_TEXT)
        result = parse_text_contract(PASS_TEXT) if role in _SCANNING_ROLES else ReviewResult(
            role_status=RoleStatus.COMPLETE)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=out)
    return _fn


def _cycle_with(tmp_path, command, run_role_fn):
    return run_pr_cycle(
        workdir=tmp_path, pr_title="PR complete-1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=run_role_fn, command_scan=command,
    )


def test_a_passing_command_leaves_the_scan_clean(tmp_path, rust_dev_prompts):
    command = _Command((0, "no findings\n"))

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, ""))

    assert result.verdict == "PASS"
    assert result.scan_cycles == 1
    assert command.calls == [tmp_path]
    assert result.accepted_failure == ""


def test_a_failing_command_sends_its_output_to_a_dev_fix(tmp_path, rust_dev_prompts):
    command = _Command((2, "RUSTSEC-2026-0001 in foo 1.0\n"), (0, "no findings\n"))
    prompts = []
    inner = _fix_writing(tmp_path, "fixed: plan_complete\n")

    def _fn(**kw):
        prompts.append((kw["role"], kw["prompt"]))
        return inner(**kw)

    result = _cycle_with(tmp_path, command, _fn)

    assert result.verdict == "PASS"
    assert result.scan_cycles == 2
    fixes = [p for r, p in prompts if r not in _SCANNING_ROLES]
    assert len(fixes) == 1 and "RUSTSEC-2026-0001 in foo 1.0" in fixes[0]
    assert result.accepted_failure == ""


def test_a_failure_dev_declines_ends_the_loop_with_it_left(tmp_path, rust_dev_prompts):
    """dev's `not fixed: plan_complete -- <why>` stops the loop: the
    failure is what the run reports, not a fix the loop keeps asking for."""
    left = "RUSTSEC-2026-0002 in bar 2.0: no patched version\n"
    # Each run reads differently, so only dev's decline can end the loop.
    command = _Command(*[(2, f"run {n}: {left}") for n in range(40)])
    dev = "not fixed: plan_complete -- RUSTSEC-2026-0002 has no patched version\n"

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, dev))

    assert result.verdict == "PASS"
    assert "RUSTSEC-2026-0002" in result.accepted_failure
    assert len(command.calls) == 2


def test_a_fix_that_leaves_the_output_unchanged_ends_the_loop(tmp_path, rust_dev_prompts):
    same = "gitleaks: 1 finding in src/key.rs\n"
    command = _Command((2, same), (2, same), (2, same))

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, "fixed: plan_complete\n"))

    assert result.verdict == "PASS"
    assert "gitleaks" in result.accepted_failure
    assert len(command.calls) == 2


def test_a_command_still_failing_differently_runs_into_the_scan_cap(tmp_path, rust_dev_prompts):
    command = _Command(*[(2, f"finding {n}\n") for n in range(40)])

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, "fixed: plan_complete\n"))

    assert result.verdict == "FAIL"
    assert result.stage == "scan"
    assert result.accepted_failure == ""


def test_a_decline_of_another_name_does_not_end_the_loop(tmp_path, rust_dev_prompts):
    command = _Command(*[(2, f"finding {n}\n") for n in range(40)])
    dev = "not fixed: src/a.rs -- out of scope\n"

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, dev))

    assert result.verdict == "FAIL"
    assert result.accepted_failure == ""


def test_without_a_command_the_scan_runs_no_command(tmp_path, rust_dev_prompts):
    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=_fix_writing(tmp_path, ""),
    )

    assert result.verdict == "PASS"
    assert result.accepted_failure == ""


def test_declining_a_path_that_contains_the_name_is_not_declining_the_command(tmp_path, rust_dev_prompts):
    command = _Command(*[(2, f"finding {n}\n") for n in range(40)])
    dev = "not fixed: reasona/plan_complete.py:120 -- false positive\n"

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, dev))

    assert result.accepted_failure == ""


def test_a_fix_that_made_no_commit_is_not_read_as_no_progress(tmp_path, rust_dev_prompts):
    """In a repository, a fix that committed nothing did not change what
    the command scanned: the same output is no verdict on a fix."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    same = "gitleaks: 1 finding in src/key.rs\n"
    command = _Command(*[(2, same) for _ in range(40)])

    result = _cycle_with(tmp_path, command, _fix_writing(tmp_path, "fixed: plan_complete\n"))

    assert result.accepted_failure == ""


def test_a_run_that_judged_nothing_raises_no_finding(tmp_path, rust_dev_prompts):
    def _timed_out(workdir):
        return pr_cycle.CommandCheck(
            passed=False, output="", detail="timed out after 600s", name="plan_complete", judged=False,
        )

    result = _cycle_with(tmp_path, _timed_out, _fix_writing(tmp_path, ""))

    assert result.verdict == "PASS"
    assert result.scan_cycles == 1
    assert result.accepted_failure == ""


def test_the_command_finding_keeps_one_key_across_runs(tmp_path):
    def check(detail):
        return pr_cycle.CommandCheck(passed=False, output="o", detail=detail, name="plan_complete")

    first = pr_cycle._command_finding(check("exit 2 in 12.3s"), "RUSTSEC-1 at <head>")
    second = pr_cycle._command_finding(check("exit 2 in 12.9s"), "RUSTSEC-1 at <head>")
    other = pr_cycle._command_finding(check("exit 2 in 12.9s"), "RUSTSEC-2 at <head>")

    assert first.key() == second.key()
    assert first.key() != other.key()


def test_the_command_runs_once_per_head(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    commit = ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m"]
    _git(tmp_path, *commit, "one")
    command = _Command((2, "a\n"), (2, "b\n"))
    runs = pr_cycle._CommandRuns(command, tmp_path)

    first, _ = runs.check()
    again, _ = runs.check()
    _git(tmp_path, *commit, "two")
    moved, _ = runs.check()

    assert (first.output, again.output, moved.output) == ("a\n", "a\n", "b\n")
    assert len(command.calls) == 2
