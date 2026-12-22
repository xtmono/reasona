import itertools
import json
import subprocess
from pathlib import Path

import pytest

from reasona import (
    config_file, cycles_log, final_phase, gh_pr, gh_review, ledger, plan_doc, plan_history, run_artifacts, ship_plan,
)
from reasona.finding_adapter import RoleStatus
from reasona.gh_review import GhReviewResult
from reasona.model_config import ResolvedModel
from reasona.squash import SquashMessage

#: A stand-in dev model for `_build_fix_role_adapter()`'s own adapter --
#: the model is now a naming input (docs/plans/03-run-log-naming.md), so
#: `model=None` can no longer stand in for "the adapter ignores this
#: field" the way it did before this PR.
_MODEL = ResolvedModel(role="dev", adapter="claude", model="sonnet", effort="medium", source="default")

#: This suite was written around the issue path, so it runs with `pr: issue:
#: true` (`tests/conftest.py`). A test of the default path unlinks that global
#: file first.
pytestmark = pytest.mark.usefixtures("pr_issue_on")

# --- fixtures & helpers -------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _rev(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _branch(repo: Path) -> str:
    """`repo`'s own currently-checked-out branch -- every caller of this
    asserts it stays exactly what it was BEFORE `run_ship_plan()` was
    called, since the driver's own git work happens entirely inside its
    ship worktree and never touches `repo`'s checkout at all."""
    return subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _repo_state(repo: Path, *, ship_set_path: str) -> list[str]:
    """`git status --porcelain -uall` for `repo`, minus the only two paths
    this command may write there: the ship-set file (delivered back over
    the operator's copy on the merged path) and its own `_STATE_ROOT`.
    Whatever is left has to be identical before and after a run -- the
    write rule asserted rather than sampled by a sibling draft or two."""
    out = subprocess.run(
        ["git", "status", "--porcelain", "-uall"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    entries = (line for line in out.splitlines() if line.strip())
    return sorted(
        line for line in entries
        if line[3:] != ship_set_path and not line[3:].startswith(".reasona/")
    )


@pytest.fixture
def repo(tmp_path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-B", "main")
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "Test")
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    (work / ".gitignore").write_text(".reasona/*\n!.reasona/reasona.yml\n", encoding="utf-8")
    _git(work, "add", "README.md", ".gitignore")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")
    return work


def _pr_unit_yaml(index: int, title: str) -> str:
    return f'  - index: {index}\n    title: "{title}"\n    type: feat\n    depends_on: []\n    files: []\n'


def _section(index: int, title: str) -> str:
    return (
        f"## PR {index}: {title}\n\n**Items**:\n- [ ] do the thing\n\n"
        "**Design / cross-PR notes**: notes\n\n**Tests (positive + negative)**: tests\n\n"
        "**Rollback**: revert\n"
    )


def _plan_text(h1: str = "Plan 9: Sample plan title") -> str:
    return f"""---
plan: sample
index_family: arabic
pr_units:
{_pr_unit_yaml(1, "Add a feature")}---

# {h1}

Some background prose describing why this plan exists. It has two sentences.

{_section(1, "Add a feature")}
"""


def _write_plan(repo: Path, name: str = "09-sample.md") -> Path:
    plans_dir = repo / "docs" / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    p = plans_dir / name
    p.write_text(_plan_text(), encoding="utf-8")
    return p


def _shipped_branch(*, state: str = "author", issue_num: int = 101) -> str:
    """The branch a run lands on once its issue exists, derived through the
    SAME `gh_pr.branch_name()` the driver calls -- so these assertions pin
    the two call sites together instead of restating a name that could drift
    from both. `state` is the document-state suffix `plan_doc` appends to the
    subject (`PRD author` on a new document, `PRD update` on an existing
    one), which is why the slug differs between tests."""
    from reasona import gh_pr

    return gh_pr.branch_name(issue_num, f"Sample plan title PRD {state}")


def _skip_lint(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)


def _stub_gh(
    monkeypatch, *, duplicate=(None, None), duplicate_issue=(None, None), issue=(101, "issue created"),
    pr=("https://github.com/o/r/pull/5", "PR created"), pr_meta_violations=None,
    review=None, up_to_date=(True, "ok"), sync=(True, "ok"), squash_ok=True,
    squash_msg=None, merge_sha="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2", calls: list[str] | None = None,
    merge_state="CLEAN", merge_kwargs: dict | None = None,
):
    def _record(name):
        if calls is not None:
            calls.append(name)

    def _find_duplicate_pr(*a, **k):
        _record("find_duplicate_pr")
        return duplicate

    def _find_duplicate_issue(*a, **k):
        _record("find_duplicate_issue")
        return duplicate_issue

    def _create_issue(*a, **k):
        _record("create_issue")
        return issue

    def _create_pr(*a, **k):
        _record("create_pr")
        return pr

    def _run_gh_review(**k):
        _record("run_gh_review")
        return review or GhReviewResult(passed=True, reason="ci green")

    def _squash_merge(w, m, **kw):
        _record("squash_merge")
        if merge_kwargs is not None:
            merge_kwargs.update(kw)
        return (squash_ok, "squash-merged" if squash_ok else "merge failed")

    monkeypatch.setattr(gh_pr, "find_duplicate_pr", _find_duplicate_pr)
    monkeypatch.setattr(gh_pr, "find_duplicate_issue", _find_duplicate_issue)
    monkeypatch.setattr(gh_pr, "create_issue", _create_issue)
    monkeypatch.setattr(gh_pr, "_view_meta", lambda *a, **k: ("t", "b", ""))
    monkeypatch.setattr(gh_pr, "validate_pr_meta", lambda *a, **k: pr_meta_violations or [])
    monkeypatch.setattr(gh_pr, "repair_pr", lambda *a, **k: (True, "repaired"))
    monkeypatch.setattr(final_phase, "create_pr", _create_pr)
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: up_to_date)
    monkeypatch.setattr(final_phase, "sync_main", lambda *a, **k: sync)
    monkeypatch.setattr(
        final_phase, "build_squash_message",
        lambda **k: squash_msg or (SquashMessage(title="docs: sample plan title PRD author", body=""), "ok"),
    )
    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)
    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)
    # `gh pr view --json mergeStateStatus`, the pre-merge readiness read
    # `_merge_when_ready()` makes before its `squash_merge()` call --
    # stubbed for the same reason `merge_sha` below is: no test may reach
    # the network.
    monkeypatch.setattr(final_phase, "merge_state", lambda w, n: merge_state)
    # `gh pr view --json mergeCommit`, the same shape `_pr_head_branch()`
    # reads and stubbed for the same reason: no test may reach the network.
    monkeypatch.setattr(ship_plan, "_merge_commit_sha", lambda w, url: merge_sha)
    # The fresh required-check read `final_phase.unmergeable_reason()` makes
    # after a race-classified refusal, stubbed for the same reason.
    monkeypatch.setattr(gh_review, "required_never_reported", lambda *a, **k: None)


def _resolved(monkeypatch):
    from reasona.model_config import ResolvedModel

    return {
        "dev": ResolvedModel(role="dev", adapter="claude", model="sonnet", effort="medium", source="default"),
    }


def test_run_ship_plan_threads_stage_name_and_plan_name_into_gh_review(repo, monkeypatch):
    """The pre-existing gap this closes: `ship_plan.py`'s doc-fix dispatches
    reach `cycles_log` for free through `gh_review._dispatch_fix_and_push()`
    once its own `run_gh_review()` call is given a `stage_name`/`plan_name`
    -- verified here at the call-site level (the dispatch itself is tested
    in `tests/test_gh_review.py`)."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    captured = {}

    _stub_gh(monkeypatch, calls=calls)

    def _run_gh_review(**k):
        captured.update(k)
        return GhReviewResult(passed=True, reason="ci green")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert captured["stage_name"] == ship_plan.STAGE_NAME
    assert captured["plan_name"]


def test_run_ship_plan_fails_on_a_sync_conflict_in_its_watch(repo, monkeypatch):
    """ship-plan ships without a person reading the merge, so a conflict in
    its watch still fails rather than going to dev."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    captured = {}

    _stub_gh(monkeypatch, calls=[])

    def _run_gh_review(**k):
        captured.update(k)
        return GhReviewResult(passed=True, reason="ci green")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert captured["sync_conflict"] is gh_review.SyncConflict.FAIL


def test_run_ship_plan_leaves_committing_to_its_fix_role(repo, monkeypatch):
    """The doc adapter commits the ship-set itself and checks that commit
    carries nothing else; gh-review's own fold would amend it afterwards --
    on every watch, the one after the pre-merge push included."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    watches: list[dict] = []

    _stub_gh(monkeypatch, calls=[])

    def _run_gh_review(**k):
        # Left unpushed by the first watch, so the pre-merge push moves the
        # remote and the watch after it runs too.
        if not watches:
            _commit_on_top(Path(k["workdir"]), "a fix the watch made but never pushed\n")
        watches.append(k)
        return GhReviewResult(passed=True, reason="ci green")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert len(watches) == 2
    assert [w.get("fix_commit") for w in watches] == [gh_review.FixCommit.ROLE] * 2


# --- call order ----------------------------------------------------------------


def test_call_order_ledger_through_merge(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []

    orig_load_progress = ledger.load_progress
    orig_known_issue = ledger.known_issue_number
    orig_known_pr = ledger.known_pr_url
    orig_create_branch = ship_plan._create_branch
    orig_save_progress = ledger.save_progress
    orig_stage_commit = ship_plan._stage_and_commit
    orig_clear = ledger.clear

    def _load_progress(*a, **k):
        calls.append("load_progress")
        return orig_load_progress(*a, **k)

    def _known_issue(*a, **k):
        calls.append("known_issue_number")
        return orig_known_issue(*a, **k)

    def _known_pr(*a, **k):
        calls.append("known_pr_url")
        return orig_known_pr(*a, **k)

    def _create_branch(*a, **k):
        calls.append("create_branch")
        return orig_create_branch(*a, **k)

    def _save_progress(*a, **k):
        calls.append("save_progress")
        return orig_save_progress(*a, **k)

    def _stage_commit(*a, **k):
        calls.append("stage_and_commit")
        return orig_stage_commit(*a, **k)

    def _clear(*a, **k):
        calls.append("clear")
        return orig_clear(*a, **k)

    monkeypatch.setattr(ledger, "load_progress", _load_progress)
    monkeypatch.setattr(ledger, "known_issue_number", _known_issue)
    monkeypatch.setattr(ledger, "known_pr_url", _known_pr)
    monkeypatch.setattr(ship_plan, "_create_branch", _create_branch)
    monkeypatch.setattr(ledger, "save_progress", _save_progress)
    monkeypatch.setattr(ship_plan, "_stage_and_commit", _stage_commit)
    monkeypatch.setattr(ledger, "clear", _clear)
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    expected_prefix = [
        "load_progress", "known_issue_number", "known_pr_url", "find_duplicate_pr",
        "create_branch", "save_progress", "stage_and_commit",
        # The duplicate guard runs before creating: `--restart` drops the
        # ledger that recorded the issue, so without it a restart opens a
        # second one for work that already has it.
        "find_duplicate_issue", "create_issue",
        # The branch is renamed onto the issue number here, and the ship-branch
        # marker re-saved, before anything is pushed -- see `WORKING_BRANCH_PREFIX`.
        "save_progress", "create_pr", "run_gh_review",
    ]
    assert calls[: len(expected_prefix)] == expected_prefix
    # `save_progress()` -- the ship branch marker -- lands strictly before
    # the commit, and `clear()` -- wiping that marker along with the issue
    # and PR ones -- only after the merge that follows `squash_merge`.
    assert calls.index("save_progress") < calls.index("stage_and_commit")
    assert calls[-2:] == ["squash_merge", "clear"]


def test_without_pr_issue_the_document_pr_opens_from_its_working_branch(repo, monkeypatch):
    """`pr.issue` absent from both files: no issue is looked up, filed or
    read from the ledger, the branch keeps its working name, and the PR
    body closes nothing."""
    config_file.GLOBAL_CONFIG_PATH.unlink()
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    opened: dict = {}
    orig_known_issue = ledger.known_issue_number
    monkeypatch.setattr(
        ledger, "known_issue_number", lambda *a, **k: calls.append("known_issue_number") or orig_known_issue(*a, **k),
    )
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **k: opened.update(k) or ("https://github.com/o/r/pull/5", "PR created"),
    )

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True, result.reason
    assert result.issue_num is None
    assert not {"known_issue_number", "find_duplicate_issue", "create_issue"} & set(calls)
    working = f"{ship_plan.WORKING_BRANCH_PREFIX}{plan.stem}"
    assert result.branch == working
    assert opened["head"] == working
    assert "closes" not in opened["body"].lower()
    assert "issue:" not in result.render()


def test_with_pr_issue_on_the_document_pr_closes_its_issue(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    opened: dict = {}
    _stub_gh(monkeypatch)
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **k: opened.update(k) or ("https://github.com/o/r/pull/5", "PR created"),
    )

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True, result.reason
    assert result.issue_num == 101
    assert opened["head"] == _shipped_branch()
    assert opened["body"].rstrip().endswith("Closes #101")


def test_the_document_pr_and_issue_follow_the_repository_templates(repo, monkeypatch):
    """The base checkout's PR template shapes the document PR's body, and
    a `docs` unit takes the feature issue template."""
    from tests.test_pr_template import BUG_TEMPLATE, FEATURE_TEMPLATE, KOREAN_HEADINGS, KOREAN_PR_TEMPLATE

    (repo / ".github" / "ISSUE_TEMPLATE").mkdir(parents=True)
    (repo / ".github" / "pull_request_template.md").write_text(KOREAN_PR_TEMPLATE, encoding="utf-8")
    (repo / ".github" / "ISSUE_TEMPLATE" / "bug_report.md").write_text(BUG_TEMPLATE, encoding="utf-8")
    (repo / ".github" / "ISSUE_TEMPLATE" / "feature_request.md").write_text(FEATURE_TEMPLATE, encoding="utf-8")
    _git(repo, "add", ".github")
    _git(repo, "commit", "-m", "templates")
    _git(repo, "push", "origin", "main")
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    opened: dict = {}
    issues: list[str] = []
    _stub_gh(monkeypatch)
    monkeypatch.setattr(gh_pr, "create_issue", lambda *a, **k: issues.append(k["body"]) or (101, "issue created"))
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **k: opened.update(k) or ("https://github.com/o/r/pull/5", "PR created"),
    )

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True, result.reason
    assert [line[3:] for line in opened["body"].splitlines() if line.startswith("## ")] == list(KOREAN_HEADINGS)
    assert opened["body"].rstrip().endswith("Closes #101")
    assert [line[3:] for line in issues[0].splitlines() if line.startswith("## ")] == ["Background", "Proposal"]


def test_the_document_pr_and_squash_title_follow_the_plain_title_style(repo, monkeypatch):
    """Under `pr.title: plain` the document PR and its squash commit carry
    the plan's subject alone, first letter upper-cased."""
    cfg_dir = Path(repo) / ".reasona"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "reasona.yml").write_text("pr:\n  title: plain\n", encoding="utf-8")
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    real_build = final_phase.build_squash_message
    opened: dict = {}
    merged: list = []
    _stub_gh(monkeypatch)
    monkeypatch.setattr(final_phase, "build_squash_message", real_build)
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **k: opened.update(k) or ("https://github.com/o/r/pull/5", "PR created"),
    )
    monkeypatch.setattr(final_phase, "squash_merge", lambda w, m, **kw: merged.append(m) or (True, "squash-merged"))

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True, result.reason
    assert opened["title"] == "Sample plan title PRD author"
    assert merged and merged[0].title == "Sample plan title PRD author"


def test_the_merge_gets_the_pr_and_the_gh_review_wait(repo, monkeypatch):
    """A merge queue makes `squash_merge()` wait on GitHub CI for the
    merge group, so it asks the PR by number and waits as long as
    `gh_review_max_wait_s` lets any GitHub CI wait."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    seen: dict = {}
    _stub_gh(monkeypatch, merge_kwargs=seen)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch), gh_review_max_wait_seconds=777,
    )

    assert result.merged is True
    assert seen == {"pr_num": 5, "queue_wait_seconds": 777}


def test_no_merge_stops_before_squash_merge(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.merged is False
    assert result.merge_sha is None  # no merge, so no squash commit to name
    assert "squash_merge" not in calls
    assert result.pr_url == "https://github.com/o/r/pull/5"
    # Open-PR success is not a merge -- the ship_branch/issue/PR markers
    # this run just saved must survive for a later resume.
    plan_name = plan.stem
    assert ledger.load_progress(repo, plan_name, ship_plan.STAGE_NAME) == {"ship_branch": _shipped_branch()}
    assert ledger.known_pr_url(repo, plan_name, ship_plan.STAGE_NAME) == "https://github.com/o/r/pull/5"


def test_failed_merge_leaves_the_ledger_markers_in_place(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    _stub_gh(monkeypatch, squash_ok=False)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert result.merged is False
    assert ledger.load_progress(repo, plan_name, ship_plan.STAGE_NAME) == {"ship_branch": _shipped_branch()}
    assert _branch(repo) == "main"  # repo_root's own checkout never moves
    assert result.worktree_path is not None  # kept: this run did not merge


def test_merge_true_reaches_the_merge(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert calls[-1] == "squash_merge"


# --- merge race -----------------------------------------------------------------


_BASE_MOVED_REFUSAL = "GraphQL: Base branch was modified. Review and try the merge again."


def test_a_merge_refused_because_base_moved_syncs_before_merging_again(repo, monkeypatch):
    """`run_final_stage()`'s own answer to a merge race: re-enter the round,
    so a base that moved after the gate last looked is merged in, pushed and
    watched before the second attempt. The same `gh pr merge` retried as is
    meets the same refusal."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(True, "up to date"), (False, "branch is behind origin/main")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness, (True, "up to date")))

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        _commit_on_top(Path(workdir), "synced from base\n")
        return True, "merged origin/main in"

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)
    refusals = iter([(False, _BASE_MOVED_REFUSAL)])

    def _squash_merge(workdir, msg, **_kw):
        calls.append("squash_merge")
        return next(refusals, (True, "squash-merged"))

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is True
    assert calls[-4:] == ["squash_merge", "sync_main", "run_gh_review", "squash_merge"]


def test_a_merge_race_that_never_clears_is_bounded_by_final_phase_rounds(repo, monkeypatch):
    """Bounded the way `run_final_stage()`'s re-entry is, by
    `final_phase_rounds`: the classifier is best-effort, so a permanent
    refusal it misreads as a race must still end the run."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    cfg_dir = Path(repo) / ".reasona"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "reasona.yml").write_text("ship_plan:\n  final_phase_rounds: 2\n", encoding="utf-8")
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    def _squash_merge(workdir, msg, **_kw):
        calls.append("squash_merge")
        return False, _BASE_MOVED_REFUSAL

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is False
    assert calls.count("squash_merge") == 2
    assert _BASE_MOVED_REFUSAL in result.reason


def test_a_race_refusal_on_a_required_check_never_reported_ends_the_run_at_once(repo, monkeypatch):
    """Measured on the test repository PR #4: re-entering on this refusal spent
    `final_phase_rounds` (16) readiness waits of 120s -- 37 minutes with no
    log line -- and failed anyway, since the check was never posted."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(gh_review, "required_never_reported", lambda *a, **k: ["changes"])
    refusal = "gh pr merge failed: X Pull request o/r#5 is not mergeable: the base branch policy prohibits the merge."

    def _squash_merge(workdir, msg, **_kw):
        calls.append("squash_merge")
        return False, refusal

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is False
    assert calls.count("squash_merge") == 1
    assert "changes" in result.reason


def test_a_merge_refusal_that_is_no_race_ends_the_run_at_once(repo, monkeypatch):
    """Auth/permission or PR state: no round can change it, so the run ends
    on the first refusal, as `run_final_stage()` blocks on it."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    def _squash_merge(workdir, msg, **_kw):
        calls.append("squash_merge")
        return False, "permission denied"

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is False
    assert calls.count("squash_merge") == 1
    assert "permission denied" in result.reason


def test_merge_when_ready_awaits_readiness_before_the_merge_call(monkeypatch):
    """Both merge paths ask GitHub the same "will this actually merge"
    question before calling `gh pr merge` -- `run_final_stage()`'s own
    merge call does this too (`final_phase.await_merge_readiness()`)."""
    calls: list[str] = []

    def _await(workdir, pr_num, *, max_wait_seconds, sleep_fn=None):
        calls.append("await")
        return "CLEAN", False

    def _squash_merge(workdir, msg, **_kw):
        calls.append("squash_merge")
        return True, "squash-merged"

    monkeypatch.setattr(final_phase, "await_merge_readiness", _await)
    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)
    merged, reason = ship_plan._merge_when_ready(
        Path("/x"), SquashMessage(title="t", body=""), pr_num=1, repo_root=Path("/x"), queue_wait_seconds=None,
    )
    assert (merged, reason) == (True, "squash-merged")
    assert calls == ["await", "squash_merge"]


def test_merge_when_ready_still_merges_after_the_readiness_wait_exhausts(monkeypatch):
    """The wait narrows a race; it must never become a second gate that can
    block a mergeable PR -- a wait that exhausts still merges, and the
    exhaustion is named in the returned reason rather than swallowed."""
    monkeypatch.setattr(
        final_phase, "await_merge_readiness",
        lambda workdir, pr_num, *, max_wait_seconds, sleep_fn=None: ("BLOCKED", True),
    )
    monkeypatch.setattr(final_phase, "squash_merge", lambda workdir, msg, **_kw: (True, "squash-merged"))
    merged, reason = ship_plan._merge_when_ready(
        Path("/x"), SquashMessage(title="t", body=""), pr_num=1, repo_root=Path("/x"), queue_wait_seconds=None,
    )
    assert merged is True
    assert "squash-merged" in reason
    assert "exhaust" in reason.lower()


def test_merge_when_ready_resolves_its_wait_budget_against_repo_root(monkeypatch, tmp_path):
    """`ship_plan` already keeps `repo_root` and the ship worktree apart
    deliberately (`_dispatch_doc_fix()`'s own `config_root`/`workdir`
    split) -- a worktree carries no `.reasona/reasona.yml`, so resolving
    the wait's budget there would silently return the default whatever the
    operator configured in `repo_root`'s own checkout."""
    repo_root = tmp_path / "repo"
    (repo_root / ".reasona").mkdir(parents=True)
    (repo_root / ".reasona" / "reasona.yml").write_text("ship_plan:\n  merge_readiness_wait_s: 5\n")
    worktree_dir = tmp_path / "worktree"
    worktree_dir.mkdir()

    seen: dict[str, int] = {}

    def _await(workdir, pr_num, *, max_wait_seconds, sleep_fn=None):
        seen["workdir"] = workdir
        seen["max_wait_seconds"] = max_wait_seconds
        return "CLEAN", False

    monkeypatch.setattr(final_phase, "await_merge_readiness", _await)
    monkeypatch.setattr(final_phase, "squash_merge", lambda workdir, msg, **_kw: (True, "squash-merged"))
    ship_plan._merge_when_ready(
        worktree_dir, SquashMessage(title="t", body=""), pr_num=1, repo_root=repo_root, queue_wait_seconds=None,
    )
    assert seen["max_wait_seconds"] == 5
    assert seen["workdir"] == worktree_dir


def test_non_ascii_plan_name_survives_the_post_commit_scope_check(repo, monkeypatch):
    """`git show --name-only` C-quotes a non-ASCII path the same way `git
    status --porcelain`/`git diff --name-only` do -- `_committed_file_names()`
    must decode it back before comparing against `ship_set_path`, or a
    Korean-named plan document trips the "commit carried more than the
    ship-set" refusal on a commit that is, in fact, exactly the ship-set."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo, name="09-계획.md")
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert "carried more than the ship-set" not in result.reason


def test_identity_mismatch_before_the_pr_creating_push_fails_without_creating_a_pr(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    # Something switches the checkout away from the branch this driver just
    # created, right after the issue is filed but before the PR's own push
    # -- a concurrent process, or an earlier bug -- simulated by pinning
    # what the driver itself observes as "current branch" to the starting
    # one regardless of the real branch this call creates.
    monkeypatch.setattr(ship_plan, "_current_branch", lambda w: "main")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "drifted" in result.reason
    assert "before the PR-creating push" in result.reason
    assert calls.count("create_issue") == 1  # filed BEFORE the guard fired -- the ordering this test pins
    assert "create_pr" not in calls


def test_unparsable_pr_number_fails_cleanly_instead_of_carrying_none(repo, monkeypatch):
    """`gh_review.run_gh_review()` types `pr_num` as a plain `int` and
    builds GitHub API paths straight from it -- a `pr_url` this regex
    cannot parse must fail right here, not hand `None` on to a much later,
    harder-to-diagnose failure deep inside that call."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, pr=("https://github.com/o/r/pull/5/files", "PR created"), calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not parse a PR number" in result.reason
    assert "run_gh_review" not in calls


# --- takeover --------------------------------------------------------------------


def test_takeover_from_duplicate_pr_uses_no_second_branch(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)  # an untracked draft sitting in the working tree on `main`

    # A PR already exists with its head pushed to origin -- pushed straight
    # from a branch pointer, never checked out locally, so the untracked
    # draft above is never touched by this setup.
    _git(repo, "branch", "docs/existing-pr")
    subprocess.run(["git", "push", "origin", "docs/existing-pr"], cwd=repo, check=True, capture_output=True)
    _git(repo, "branch", "-D", "docs/existing-pr")
    # An unrelated starting branch -- this driver's own git work never
    # touches `repo`'s checkout, on any path, so it must still be here
    # after the run regardless of what the ship worktree does.
    _git(repo, "checkout", "-b", "feature/unrelated-dup")

    calls: list[str] = []
    _stub_gh(monkeypatch, duplicate=(5, "https://github.com/o/r/pull/5"), calls=calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: ("docs/existing-pr", ""))

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.branch == "docs/existing-pr"
    assert result.branch_created is False
    # repo_root's own checkout never moved -- this driver's git work happens
    # entirely inside its ship worktree.
    assert _branch(repo) == "feature/unrelated-dup"


def test_takeover_commit_reaches_the_prs_remote_head(repo, monkeypatch):
    """The takeover path below reuses an existing PR. The commit
    `_stage_and_commit()` makes on top of the taken-over branch must reach
    origin, or the PR's real remote head stays on whatever it was before
    this run."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    _git(repo, "branch", "docs/existing-pr")
    subprocess.run(["git", "push", "origin", "docs/existing-pr"], cwd=repo, check=True, capture_output=True)
    _git(repo, "branch", "-D", "docs/existing-pr")
    _git(repo, "checkout", "-b", "feature/unrelated-dup")

    calls: list[str] = []
    _stub_gh(monkeypatch, duplicate=(5, "https://github.com/o/r/pull/5"), calls=calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: ("docs/existing-pr", ""))

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert result.passed is True

    local_head = subprocess.run(
        ["git", "rev-parse", "docs/existing-pr"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()
    origin = repo.parent / "origin.git"
    remote_head = subprocess.run(
        ["git", "rev-parse", "refs/heads/docs/existing-pr"], cwd=origin, check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert remote_head == local_head


def test_takeover_refuses_to_force_move_a_diverged_local_branch(repo, monkeypatch):
    """`git fetch origin <head>:<head>` refuses a non-fast-forward update
    when a local branch named `head` already exists and carries commits the
    remote PR head does not -- an earlier fix force-reset the local branch
    onto the remote in that case, silently discarding whatever local-only
    commits it carried. `_take_over_branch()` must instead refuse outright
    and leave the local branch exactly where it was."""
    _git(repo, "branch", "docs/existing-pr")
    subprocess.run(["git", "push", "origin", "docs/existing-pr"], cwd=repo, check=True, capture_output=True)

    _git(repo, "checkout", "docs/existing-pr")
    (repo / "local-only.md").write_text("work nobody pushed\n", encoding="utf-8")
    _git(repo, "add", "local-only.md")
    _git(repo, "commit", "-m", "docs: local-only work")
    diverged_head = subprocess.run(
        ["git", "rev-parse", "docs/existing-pr"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()
    _git(repo, "checkout", "main")

    ok, reason = ship_plan._take_over_branch(repo, "docs/existing-pr")

    assert ok is False
    assert "diverged" in reason
    local_head = subprocess.run(
        ["git", "rev-parse", "docs/existing-pr"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert local_head == diverged_head  # never force-moved


def test_resume_from_committed_state_does_not_commit_again(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    _git(repo, "checkout", "-b", f"docs/{plan_name}")
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample plan title PRD author")
    _git(repo, "checkout", "main")
    # `repo`'s own checkout never moves once this driver runs -- `main`
    # never tracked the plan file, so re-write it here to match what the
    # branch above already carries. This is what a real operator's disk
    # would still show too: they wrote the file, ship-plan committed it
    # onto a branch of its own, and their own working copy was never
    # touched by that.
    _write_plan(repo)

    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": f"docs/{plan_name}"})

    calls: list[str] = []
    orig_stage_commit = ship_plan._stage_and_commit

    def _stage_commit(*a, **k):
        calls.append("stage_and_commit")
        return orig_stage_commit(*a, **k)

    monkeypatch.setattr(ship_plan, "_stage_and_commit", _stage_commit)
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.state == "committed"
    assert "stage_and_commit" not in calls
    assert result.branch == _shipped_branch(state="update")  # renamed off the legacy name
    assert result.branch_created is False


def test_first_run_still_commits_when_repo_roots_head_already_carries_the_doc(repo, monkeypatch):
    """`doc_state` classifies `repo_root`'s own `ref` (`HEAD` here, no ledger
    yet), which can read `committed` on the very FIRST run: the operator
    committed the plan doc to their own local `main` themselves, ahead of
    `origin/main`, and never pushed it. The ship worktree is cut from
    `origin/main` (PR 4), so it carries none of that commit -- skipping the
    commit step on `doc_state == "committed"` alone would leave the
    worktree's branch with an untracked file and nothing to push."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: operator's own local commit")
    # deliberately not pushed -- origin/main (the worktree's base) stays
    # behind repo_root's own HEAD.

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.state == "committed"
    branch = _shipped_branch(state="update")
    assert result.branch == branch
    origin = repo.parent / "origin.git"
    touched = subprocess.run(
        ["git", "log", "refs/heads/main..refs/heads/" + branch, "--name-only", "--pretty=format:"],
        cwd=origin, check=True, capture_output=True, text=True,
    ).stdout
    assert "docs/plans/09-sample.md" in touched


def test_ledger_checkout_failure_is_a_terminal_failure_not_a_silent_continue(repo, monkeypatch):
    """A recorded ship branch that DOES exist locally (unlike the "no
    longer exists" case) can still fail to check out -- a dirty tree, say.
    The command must not silently keep going as though it were standing on
    that branch; it has no idea which branch it is actually on."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    _git(repo, "checkout", "-b", f"docs/{plan_name}")
    _git(repo, "checkout", "main")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": f"docs/{plan_name}"})

    real_run = ship_plan._shell.run

    def _fake_run(cmd, workdir, **kw):
        if cmd[:2] == ["git", "checkout"] and cmd[-1] == f"docs/{plan_name}":
            return 1, "", "error: Your local changes would be overwritten by checkout"
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(ship_plan._shell, "run", _fake_run)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not check out recorded ship branch" in result.reason
    assert "overwritten by checkout" in result.reason


# --- repo_root's own checkout never moves -----------------------------------------


def test_rejection_never_moves_repo_roots_checkout(repo, monkeypatch):
    """`repo`'s own `HEAD` and checked-out branch never move on a rejection
    either: this driver's git work happens entirely inside its own ship
    worktree and never touches `repo`'s checkout at all."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    # tracked, unchanged, no commit ahead -> nothing-to-ship
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: pre-existing")
    _git(repo, "push", "origin", "main")

    _git(repo, "checkout", "-b", "feature/unrelated")
    head_before = _rev(repo, "HEAD")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "nothing to ship" in result.reason
    assert _branch(repo) == "feature/unrelated"
    assert _rev(repo, "HEAD") == head_before


def test_scope_guard_refuses_a_tracked_modification_outside_the_ship_set(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _git(repo, "checkout", "-b", "docs/scope-test")
    other = repo / "README.md"
    other.write_text("changed outside the ship-set\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "unrelated change")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "scope guard" in result.reason
    assert _branch(repo) == "docs/scope-test"
    assert result.worktree_path is None  # no ship worktree was created


def test_sibling_untracked_draft_left_alone_does_not_refuse_startup(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    sibling = repo / "docs" / "plans" / "10-sibling-draft.md"
    sibling.write_text("# A sibling draft nobody committed yet\n", encoding="utf-8")
    second_sibling = repo / "docs" / "plans" / "11-another-draft.md"
    second_sibling.write_text("# A second draft nobody committed yet\n", encoding="utf-8")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert sibling.read_text(encoding="utf-8") == "# A sibling draft nobody committed yet\n"
    assert second_sibling.read_text(encoding="utf-8") == "# A second draft nobody committed yet\n"


def test_merge_success_never_moves_repo_roots_checkout(repo, monkeypatch):
    """The merge still lands, and `repo`'s own `HEAD` and checked-out
    branch still never moved -- the write rule this driver's own module
    docstring states, asserted rather than described."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    sibling = repo / "docs" / "plans" / "10-sibling-draft.md"
    sibling.write_text("# A sibling draft nobody committed yet\n", encoding="utf-8")
    _git(repo, "checkout", "-b", "feature/unrelated-start")
    head_before = _rev(repo, "HEAD")
    ship_set_path = str(plan.relative_to(repo))
    state_before = _repo_state(repo, ship_set_path=ship_set_path)

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert _branch(repo) == "feature/unrelated-start"
    assert _rev(repo, "HEAD") == head_before
    assert result.worktree_path is None  # removed once the merge's own cleanup ran
    # Nothing under `repo` changed except the ship-set file and `_STATE_ROOT`
    # -- the sibling draft above is inside the compared set, not carved out
    # of it, so a stray write anywhere else fails here too.
    assert _repo_state(repo, ship_set_path=ship_set_path) == state_before


# --- open-pr / merge gating ------------------------------------------------------


def test_no_merge_never_calls_the_up_to_date_gate_or_squash_message(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    def _fail_is_up_to_date(*a, **k):
        pytest.fail("must not check up-to-date under --no-merge")

    def _fail_build_squash(**k):
        pytest.fail("must not build a squash message under --no-merge")

    _stub_gh(monkeypatch)
    monkeypatch.setattr(final_phase, "is_up_to_date", _fail_is_up_to_date)
    monkeypatch.setattr(final_phase, "build_squash_message", _fail_build_squash)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert result.passed is True
    assert result.merged is False


def test_merge_function_never_called_when_no_message_comes_back(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls, squash_msg=(None, "squash message rejected by its own guard: T1"))

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "squash message rejected" in result.reason
    assert "squash_merge" not in calls


def test_up_to_date_gate_exhaustion_fails_without_merging(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls, up_to_date=(False, "branch is behind origin/main"))

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "up-to-date gate" in result.reason
    assert "squash_merge" not in calls


_commit_on_top_seq = itertools.count(1)


def _commit_on_top(repo: Path, text: str) -> None:
    """A commit that moves `HEAD` the way `final_phase.sync_main()` moves it
    when it really does merge the base branch in.

    The body carries a per-call counter so repeated calls each produce a
    REAL commit: `run_ship_plan()` syncs twice on the merge path (once
    before the PR-creating push, once at the pre-merge gate), and a fake
    that writes identical content the second time would fail `git commit`
    on an empty diff rather than move `HEAD` as the real one does."""
    (repo / "README.md").write_text(f"{text}{next(_commit_on_top_seq)}\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "chore: sync base in"], cwd=repo, check=True, capture_output=True)


def test_a_base_sync_that_moves_the_head_is_watched_again_before_the_merge(repo, monkeypatch):
    """The gate's own reason for existing: once the base branch is merged
    in, the PR's head is no longer the commit CI passed on, so the watch
    runs a second time before the merge."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(False, "branch is behind origin/main"), (True, "up to date")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness))

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        _commit_on_top(Path(workdir), "synced from base\n")
        return True, "merged origin/main in"

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert calls[-4:] == ["run_gh_review", "sync_main", "run_gh_review", "squash_merge"]


def test_synced_base_merge_commit_reaches_origin_even_on_a_clean_rewatch(repo, monkeypatch):
    """`run_gh_review()` only pushes when its own fix-role adapter dispatches
    something actionable (`_stub_gh`'s stand-in never does) -- a clean
    re-watch after `sync_main()` merged base in must not leave that merge
    commit stranded locally, or the squash-merge that follows ships whatever
    the remote PR still holds."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(False, "branch is behind origin/main"), (True, "up to date")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness))

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        _commit_on_top(Path(workdir), "synced from base\n")
        return True, "merged origin/main in"

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)

    # Captured from inside the (stubbed) squash-merge call -- BEFORE
    # `_cleanup_after_merge()` deletes the ship branch both locally and on
    # origin, which a check made after `run_ship_plan()` returns is too late
    # to observe at all.
    captured: dict[str, str] = {}

    def _squash_merge_capture(workdir, msg, **_kw):
        calls.append("squash_merge")
        captured["local_head"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=workdir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        # `workdir` here is the ship worktree, not `repo` -- the bare
        # origin sits beside `repo` itself (`repo.parent`), regardless of
        # which worktree this call runs from.
        origin = repo.parent / "origin.git"
        captured["remote_head"] = subprocess.run(
            ["git", "rev-parse", f"refs/heads/{_shipped_branch()}"], cwd=origin, check=True, capture_output=True, text=True,
        ).stdout.strip()
        return True, "squash-merged"

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge_capture)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert captured["remote_head"] == captured["local_head"]


def test_a_fix_commit_the_watch_left_unpushed_reaches_origin_before_the_merge(repo, monkeypatch):
    """`gh_review.run_gh_review()` can return `passed=True` while a commit the
    fix-role adapter already made is still local -- its backlog-cleanup branch
    treats its own push failure as non-fatal and returns green regardless. The
    up-to-date gate is fresh on that same head, so nothing else pushes before
    the squash-merge, and `gh pr merge` would ship whatever the remote PR still
    holds."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    _stub_gh(monkeypatch)

    watched: list[int] = []

    def _run_gh_review(**k):
        if not watched:
            _commit_on_top(Path(k["workdir"]), "a fix the watch made but never pushed\n")
        watched.append(1)
        return GhReviewResult(passed=True, reason="ci green (backlog cleanup push failed: no network)")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    captured: dict[str, str] = {}

    def _squash_merge_capture(workdir, msg, **_kw):
        captured["local_head"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=workdir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        # `workdir` here is the ship worktree, not `repo` -- the bare
        # origin sits beside `repo` itself (`repo.parent`), regardless of
        # which worktree this call runs from.
        origin = repo.parent / "origin.git"
        captured["remote_head"] = subprocess.run(
            ["git", "rev-parse", f"refs/heads/{_shipped_branch()}"], cwd=origin, check=True, capture_output=True, text=True,
        ).stdout.strip()
        return True, "squash-merged"

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge_capture)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert captured["remote_head"] == captured["local_head"]


def test_a_fix_the_post_push_watch_leaves_unpushed_is_watched_before_the_merge(repo, monkeypatch):
    """The same hole one step later: the watch after the pre-merge push can
    return green with its own fix still local. Pushing that and merging
    would ship a head that woke the bots with no watch reading them, so the
    round re-enters, as `run_final_stage()` does on a head that watch
    moved, and the next pre-merge push is watched."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    watches: list[dict] = []
    fix_heads: list[str] = []

    def _run_gh_review(**k):
        watches.append(k)
        calls.append("run_gh_review")
        # The first watch's fix makes the pre-merge push move `origin`; the
        # second's is the one under test.
        if len(watches) <= 2:
            _commit_on_top(Path(k["workdir"]), "a fix the watch made but never pushed\n")
            fix_heads.append(_rev(Path(k["workdir"]), "HEAD"))
        return GhReviewResult(passed=True, reason="ci green (backlog cleanup push failed: no network)")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is True
    assert len(watches) == 3
    assert watches[2]["initial_head_sha"] == fix_heads[1]
    assert calls[-2:] == ["run_gh_review", "squash_merge"]


def test_a_fix_left_unpushed_every_round_ends_the_run_unmerged(repo, monkeypatch):
    """Bounded by `final_phase_rounds`: with the rounds spent and a fix still
    off `origin`, merging would drop it and pushing it would ship a head no
    watch read, so the run ends with neither."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    cfg_dir = Path(repo) / ".reasona"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "reasona.yml").write_text("ship_plan:\n  final_phase_rounds: 2\n", encoding="utf-8")
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    def _run_gh_review(**k):
        calls.append("run_gh_review")
        _commit_on_top(Path(k["workdir"]), "a fix the watch made but never pushed\n")
        return GhReviewResult(passed=True, reason="ci green (backlog cleanup push failed: no network)")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is False
    assert "squash_merge" not in calls
    assert calls.count("run_gh_review") == 3
    assert "final_phase_rounds" in result.reason


def test_an_unreadable_local_and_origin_head_is_not_merged(repo, monkeypatch):
    """After the post-push watch, `origin` equal to the local head is what
    lets the merge go ahead. With neither head readable that equality says
    nothing, so the round re-enters instead of merging."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    cfg_dir = Path(repo) / ".reasona"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "reasona.yml").write_text("ship_plan:\n  final_phase_rounds: 2\n", encoding="utf-8")
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(gh_review, "run_gh_review", lambda **k: GhReviewResult(passed=True, reason="ci green"))
    monkeypatch.setattr(cycles_log, "head_sha", lambda w: None)
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: None)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is False
    assert "squash_merge" not in calls
    assert "still not on origin" in result.reason


def test_a_pre_merge_push_that_fails_stops_before_the_merge(repo, monkeypatch):
    """The other half: an unpushable head is the exact state the pre-merge push
    exists to catch, so it fails the run rather than merging a remote head this
    driver's own commit never reached."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    pushes = iter([(True, "pushed")])

    def _push_branch(workdir, branch):
        calls.append("push")
        return next(pushes, (False, "git push failed: remote rejected"))

    monkeypatch.setattr(ship_plan, "_push_branch", _push_branch)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "remote rejected" in result.reason
    assert "squash_merge" not in calls


def test_a_base_sync_that_leaves_the_head_alone_does_not_watch_a_second_time(repo, monkeypatch):
    """The other half of the same rule: the watch is re-run for a CHANGED
    head, not for the sync call itself, so a sync that merged nothing costs
    no second cycle."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(False, "branch is behind origin/main"), (True, "up to date")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness))

    def _sync_main(*a, **k):
        calls.append("sync_main")
        return True, "already up to date"

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert calls.count("run_gh_review") == 1
    assert calls[-3:] == ["run_gh_review", "sync_main", "squash_merge"]


def test_an_unconverged_up_to_date_gate_reports_the_gates_own_reason(repo, monkeypatch):
    """"did not converge" names when this driver gave up, never what it gave
    up on -- the gate's own last reason is what an operator has to act on."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(
        monkeypatch, calls=calls, up_to_date=(False, "branch is behind origin/main -- re-run sync"),
        sync=(True, "already up to date"),
    )

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "up-to-date gate did not converge" in result.reason
    assert "branch is behind origin/main -- re-run sync" in result.reason
    assert "squash_merge" not in calls


def test_a_preflight_that_passes_without_a_state_is_refused_not_dereferenced(repo, monkeypatch):
    """`PlanDocResult` types `state`/`context` optional for its rejection
    shape. A passing result carries both by contract, so this is unreachable
    in practice -- but it is refused by name rather than raising an
    `AttributeError` deep inside the shipping steps."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    real_preflight = plan_doc.preflight

    def _stateless_preflight(**kw):
        passed = real_preflight(**kw)
        passed.state = None
        return passed

    monkeypatch.setattr(plan_doc, "preflight", _stateless_preflight)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "preflight passed without a document state" in result.reason
    assert calls == []


def test_a_failed_git_tree_read_during_preflight_fails_without_raising(repo, monkeypatch):
    """`_is_tracked()` raising `GitStatusError` during preflight must land
    as a failed `ShipPlanResult`, not propagate -- this module's own
    "always return a `ShipPlanResult`, never raise" contract covers the
    new preflight containment branches the same way it already covers
    `_diff_against_base()`'s and `_baseline_fingerprints()`'s."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    def _raising_is_tracked(*args, **kwargs):
        raise ship_plan.GitStatusError("git ls-tree HEAD -- doc.md failed: simulated")

    monkeypatch.setattr(ship_plan, "_is_tracked", _raising_is_tracked)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not read git tree state for" in result.reason
    assert calls == []


def test_a_failed_base_sync_fails_without_merging(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(
        monkeypatch, calls=calls, up_to_date=(False, "branch is behind origin/main"),
        sync=(False, "merge conflict in README.md"),
    )

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not merge origin/main in" in result.reason
    assert "merge conflict in README.md" in result.reason
    assert "squash_merge" not in calls


def test_a_re_watch_that_fails_on_the_synced_head_fails_without_merging(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(False, "branch is behind origin/main"), (True, "up to date")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness))

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        _commit_on_top(Path(workdir), "synced from base\n")
        return True, "merged origin/main in"

    watches = iter([
        GhReviewResult(passed=True, reason="ci green"),
        GhReviewResult(passed=False, reason="ci red on the synced head"),
    ])

    def _run_gh_review(**k):
        calls.append("run_gh_review")
        return next(watches)

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)
    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert result.reason == "ci red on the synced head"
    assert calls.count("run_gh_review") == 2
    assert "squash_merge" not in calls


def test_identity_mismatch_before_the_re_watch_fails_without_merging(repo, monkeypatch):
    """The synced head is pushed by the re-watch itself, so the identity
    invariant is checked once more between the sync and that watch."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(False, "branch is behind origin/main"), (True, "up to date")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness))

    drifted = {"yet": False}
    real_current_branch = ship_plan._current_branch

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        _commit_on_top(Path(workdir), "synced from base\n")
        # Drifts on the PRE-MERGE sync only, not the pre-PR one: this test
        # pins the identity check that guards the RE-WATCH, and drifting on
        # the first sync would trip the earlier check that guards the first
        # `run_gh_review()` instead -- a different guard with its own test.
        if calls.count("sync_main") > 1:
            drifted["yet"] = True  # something moves the checkout while the sync runs
        return True, "merged origin/main in"

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)
    monkeypatch.setattr(
        ship_plan, "_current_branch",
        lambda workdir: "some-other-branch" if drifted["yet"] else real_current_branch(workdir),
    )

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "drifted" in result.reason
    assert "the re-watch after syncing base in" in result.reason
    assert calls.count("run_gh_review") == 1
    assert "squash_merge" not in calls


def test_a_fix_halt_in_the_re_watch_reaches_the_result_without_merging(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    freshness = iter([(False, "branch is behind origin/main"), (True, "up to date")])
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: next(freshness))

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        _commit_on_top(Path(workdir), "synced from base\n")
        return True, "merged origin/main in"

    def _run_gh_review(**k):
        calls.append("run_gh_review")
        if calls.count("run_gh_review") == 1:
            return GhReviewResult(passed=True, reason="ci green")
        raise ship_plan.FixHalted("fix-role dispatch changed nothing", None)

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)
    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "fix-role halted: fix-role dispatch changed nothing" in result.reason
    assert "squash_merge" not in calls


def test_pr_meta_violation_repaired_before_watching(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls, pr_meta_violations=["P5"])
    repaired = {"ok": False}

    def _repair_pr(*a, **k):
        repaired["ok"] = True
        return True, "repaired after 1 attempt(s)"

    monkeypatch.setattr(gh_pr, "repair_pr", _repair_pr)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert repaired["ok"] is True


def test_dispatch_doc_fix_uses_the_dev_shaped_timeout(repo, monkeypatch, tmp_path):
    """`"doc"` is not in `role_preamble.DEV_ROLES` (just `{"backend"}`), so
    `agent_dispatch.role_dispatch_timeout()` would otherwise hand it the
    shorter `review_dispatch_timeout_s` budget by default -- wrong for a
    dev-shaped edit dispatch. `_dispatch_doc_fix()` must pass the dev
    timeout explicitly rather than let that default apply."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona.agent.dispatch import DispatchResult
    from reasona.model_config import ResolvedModel

    seen = {}

    def _fake_run_role(**kw):
        seen.update(kw)
        return DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", adapter="claude", model="sonnet", effort="medium", source="default")
    rundir = tmp_path / "rundir"
    group = run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=rundir, phase="ship", scope="w1", cycle="c1", kind="dev",
            model=f"{model.adapter}:{model.model}:{model.effort}",
        ),
    )
    ship_plan._dispatch_doc_fix(workdir=repo, config_root=repo, prompt="do it", model=model, group=group)

    assert seen["role"] == "doc"
    assert seen["timeout"] == seen["limits"]["dev_dispatch_timeout_s"]


# --- fix-role adapter / FixHalted -------------------------------------------------


def test_fix_role_adapter_halts_when_the_dispatch_wrote_outside_the_ship_set(repo):
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    sibling = repo / "docs" / "plans" / "10-sibling.md"
    sibling.write_text("original\n", encoding="utf-8")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: something\n", encoding="utf-8")
        sibling.write_text("rewritten by the dispatch\n", encoding="utf-8")  # writes outside the ship-set
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    head_before = cycles_log.head_sha(repo)
    with pytest.raises(ship_plan.FixHalted, match="outside the ship-set"):
        adapter(
            workdir=repo, role="backend", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )
    assert cycles_log.head_sha(repo) == head_before  # halted before the adapter's own commit


def test_fix_role_adapter_asks_for_one_output_channel(repo):
    """The doc fix answers in its response text; its preamble must not
    say an output file is read (§3.385)."""
    prompts = []

    class _Stop(Exception):
        pass

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        prompts.append(prompt)
        raise _Stop

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / "docs" / "plans" / "09-sample.md"), ship_set=frozenset({"docs/plans/09-sample.md"}),
        baseline={}, repo_root=repo, dispatch_fn=_dispatch_fn,
    )
    with pytest.raises(_Stop):
        adapter(
            workdir=repo, role="backend", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )

    assert "names an absolute file path" not in prompts[0]
    assert prompts[0].count("final answer") >= 2


def test_fix_role_adapter_halts_when_the_dispatch_wrote_outside_the_ship_set_deletion(repo, monkeypatch):
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    sibling = repo / "docs" / "plans" / "10-sibling.md"
    sibling.write_text("original\n", encoding="utf-8")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: something\n", encoding="utf-8")
        sibling.unlink()  # deletes a sibling draft outside the ship-set
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    head_before = cycles_log.head_sha(repo)
    with pytest.raises(ship_plan.FixHalted, match="outside the ship-set"):
        adapter(
            workdir=repo, role="backend", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )
    assert cycles_log.head_sha(repo) == head_before  # halted before the adapter's own commit


def test_fix_role_adapter_dispatches_a_full_cycle_with_untouched_sibling_drafts(repo, monkeypatch):
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")

    sibling = repo / "docs" / "plans" / "10-sibling.md"
    sibling.write_text("original\n", encoding="utf-8")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: closed a review finding\n", encoding="utf-8")
        (repo / plan_rel).write_text(_plan_text() + "\nAn extra sentence.\n", encoding="utf-8")
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    result = adapter(
        workdir=repo, role="backend", prompt="fix it", model=_MODEL,
        rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
    )

    assert result.raw_output_path.read_text(encoding="utf-8") == "FIXED: closed a review finding\n"
    assert sibling.read_text(encoding="utf-8") == "original\n"
    code = subprocess.run(
        ["git", "status", "--porcelain", "--", plan_rel], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    assert code.strip() == ""  # the adapter committed the edit itself


def test_fix_role_adapter_namespaces_raw_output_by_watch_pass(repo, monkeypatch):
    """`run_ship_plan()` builds a fresh adapter per watch pass (the initial
    watch, and again after every base-sync round) and `run_gh_review()`
    restarts its own cycle counter at 1 on each call -- without namespacing
    by `watch_pass` as well as `cycle`, a re-watch's cycle-1 dispatch would
    silently overwrite the first watch's own cycle-1 raw output, the only
    record of what that earlier dispatch did."""
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})
    rundir = repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan"

    def _make_dispatch_fn(marker: str):
        def _dispatch_fn(*, workdir, config_root, prompt, model, group):
            raw_output_path = group.out
            raw_output_path.parent.mkdir(parents=True, exist_ok=True)
            raw_output_path.write_text(marker, encoding="utf-8")
            (repo / plan_rel).write_text(_plan_text() + f"\n{marker}\n", encoding="utf-8")
            return object()

        return _dispatch_fn

    first_adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo,
        dispatch_fn=_make_dispatch_fn("first watch\n"), watch_pass=1,
    )
    first_result = first_adapter(
        workdir=repo, role="backend", prompt="fix it", model=_MODEL, rundir=rundir, cycle=1,
    )

    second_adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo,
        dispatch_fn=_make_dispatch_fn("second watch\n"), watch_pass=2,
    )
    second_result = second_adapter(
        workdir=repo, role="backend", prompt="fix it", model=_MODEL, rundir=rundir, cycle=1,
    )

    assert first_result.raw_output_path != second_result.raw_output_path
    assert first_result.raw_output_path.name == "ship-w1-c1-dev-out_claude_sonnet_medium.txt"
    assert second_result.raw_output_path.name == "ship-w2-c1-dev-out_claude_sonnet_medium.txt"
    assert first_result.raw_output_path.read_text(encoding="utf-8") == "first watch\n"
    assert second_result.raw_output_path.read_text(encoding="utf-8") == "second watch\n"


def test_fix_role_adapter_halts_when_nothing_changed(repo, monkeypatch):
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("DEFERRED: nothing fit at this risk\n", encoding="utf-8")
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    with pytest.raises(ship_plan.FixHalted, match="changed nothing"):
        adapter(
            workdir=repo, role="backend", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )


def test_fix_role_adapter_accepts_an_unchanged_file_on_a_backlog_only_cycle(repo, monkeypatch):
    """A backlog-only cycle's items are non-blocking: closing none of them
    is a normal outcome, not a halt."""
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("DEFERRED: nothing fit at this risk\n", encoding="utf-8")
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    result = adapter(
        workdir=repo, role="backend", prompt=gh_review.BACKLOG_ONLY_PROMPT_PREFIX + " a leftover nit",
        model=_MODEL, rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
    )

    assert result.review_result.role_status == RoleStatus.COMPLETE


def test_fix_role_adapter_halts_when_the_dispatch_produced_no_output(repo, monkeypatch):
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    class _Dispatch:
        returncode = 1

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        return _Dispatch()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    with pytest.raises(ship_plan.FixHalted, match="no output"):
        adapter(
            workdir=repo, role="backend", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )


def test_fix_role_adapter_halts_when_the_dispatch_failed_despite_leaving_output(repo, monkeypatch):
    """A dispatch can leave a raw-output file behind -- stale from an
    earlier cycle, or a partial write before it crashed -- and still
    report its own failure. The file's mere presence must not read as a
    productive cycle."""
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    baseline = ship_plan._baseline_fingerprints(repo)
    ship_set = frozenset({plan_rel})

    class _Dispatch:
        returncode = 1

        @property
        def ok(self):
            return False

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("stale output from an earlier cycle\n", encoding="utf-8")
        (repo / plan_rel).write_text(_plan_text() + "\nAn extra sentence.\n", encoding="utf-8")
        return _Dispatch()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, repo_root=repo, dispatch_fn=_dispatch_fn,
    )

    with pytest.raises(ship_plan.FixHalted, match="dispatch failed"):
        adapter(
            workdir=repo, role="backend", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )
    # Never committed -- the halt must fire before the adapter's own commit step.
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", plan_rel], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    assert status.strip() != ""


def test_identity_mismatch_before_gh_review_fails_without_watching(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    # Something switched the checkout away from the PR's own head branch
    # right before the watch would start.
    monkeypatch.setattr(ship_plan, "_current_branch", lambda w: "some-other-branch")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "drifted" in result.reason
    assert "run_gh_review" not in calls
    assert "squash_merge" not in calls


@pytest.mark.parametrize("halt_reason", [
    # The three halts `_build_fix_role_adapter()` raises, each asserted to
    # reach the driver's own result rather than only the adapter's caller.
    "fix-role dispatch changed nothing",
    "fix-role dispatch failed",
    "fix-role dispatch wrote outside the ship-set: ['docs/plans/10-sibling.md']",
])
def test_fix_halted_from_gh_review_stops_before_any_push_and_reaches_the_result(repo, monkeypatch, halt_reason):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    watched: dict = {}

    def _run_gh_review(**k):
        calls.append("run_gh_review")
        watched["budget"] = k["budget"]  # the FixBudget the driver itself constructed
        role_run_fn = k["run_role_fn"]
        role_run_fn(workdir=k["workdir"], role="backend", prompt="p", model=None, rundir=k["rundir"], cycle=1)
        pytest.fail("must not reach a push after the adapter halts")

    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    def _fake_adapter_build(*, plan_file, ship_set, baseline, repo_root, dispatch_fn=None, watch_pass=1):
        def _adapter(**kw):
            raise ship_plan.FixHalted(halt_reason, None)
        return _adapter

    monkeypatch.setattr(ship_plan, "_build_fix_role_adapter", _fake_adapter_build)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "fix-role halted" in result.reason
    assert halt_reason in result.reason
    # The `review` stage is never charged for a halted cycle: `FixHalted`
    # unwinds out of `run_gh_review()` before it spends anything, and the
    # driver builds no second budget to hide that in.
    assert watched["budget"].review_cycles == 0
    assert watched["budget"].total_used == 0


# --- takeover and resume from the ledger's own markers ----------------------------


def _local_branches(repo: Path) -> list[str]:
    """Every local branch `repo` (and its worktrees -- branches are shared
    repository-wide, not per-worktree) currently holds, excluding the ship
    worktree's own `RunSegment.SHIP` scaffold branch
    (`worktree.run_branch_name(..., segment=RunSegment.SHIP)`'s
    `reasona/<plan>/_ship` shape) -- implementation noise every ship-plan
    run creates via `ensure_run_worktree()` and only ever removes on
    `--restart` or a successful merge's own cleanup, not something any of
    these tests care about."""
    out = subprocess.run(
        ["git", "branch", "--format=%(refname:short)"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    names = (line.strip() for line in out.splitlines() if line.strip())
    return sorted(n for n in names if not n.startswith("reasona/"))


def _push_branch(repo: Path, branch: str) -> None:
    subprocess.run(["git", "push", "origin", branch], cwd=repo, check=True, capture_output=True)


def test_takeover_from_a_remembered_ledger_pr_uses_no_second_branch(repo, monkeypatch):
    """The ledger's PR marker -- not a duplicate check -- is what names the
    PR on this path, and the command still ends up standing on that PR's
    own head branch, creating none of its own, and returning to the
    unrelated branch it started on."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    # The PR's head is already on the remote, exactly as an earlier
    # interrupted run would have left it.
    _git(repo, "branch", "docs/remembered-pr")
    _push_branch(repo, "docs/remembered-pr")
    _git(repo, "branch", "-D", "docs/remembered-pr")
    _git(repo, "checkout", "-b", "feature/unrelated")
    ledger.mark_pr_created(repo, plan_name, ship_plan.STAGE_NAME, "https://github.com/o/r/pull/7")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: ("docs/remembered-pr", ""))

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.branch == "docs/remembered-pr"
    assert result.branch_created is False
    assert _shipped_branch(state="update") not in _local_branches(repo)
    assert "find_duplicate_pr" not in calls  # the ledger already named the PR
    assert _branch(repo) == "feature/unrelated"


def test_a_remembered_pr_url_is_handed_to_create_pr_rather_than_re_checked(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    _git(repo, "branch", "docs/remembered-pr")
    _push_branch(repo, "docs/remembered-pr")
    _git(repo, "branch", "-D", "docs/remembered-pr")
    ledger.mark_pr_created(repo, plan_name, ship_plan.STAGE_NAME, "https://github.com/o/r/pull/7")

    calls: list[str] = []
    seen: dict = {}
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: ("docs/remembered-pr", ""))

    def _create_pr(workdir, **kw):
        calls.append("create_pr")
        seen.update(kw)
        return "https://github.com/o/r/pull/7", "PR already open"

    monkeypatch.setattr(final_phase, "create_pr", _create_pr)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert seen["known_pr_url"] == "https://github.com/o/r/pull/7"
    assert "find_duplicate_pr" not in calls


def test_a_run_interrupted_after_the_issue_resumes_without_a_second_issue(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    first_calls: list[str] = []
    _stub_gh(monkeypatch, calls=first_calls, pr=(None, "gh pr create failed: network"))
    first = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert first.passed is False
    assert first.issue_num == 101
    assert _branch(repo) == "main"
    assert ledger.known_issue_number(repo, plan_name, ship_plan.STAGE_NAME) == 101

    second_calls: list[str] = []
    _stub_gh(monkeypatch, calls=second_calls)
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert second.passed is True
    assert second.state == "committed"
    assert second.issue_num == 101
    assert "create_issue" not in second_calls
    assert _local_branches(repo) == [_shipped_branch(), "main"]


def test_a_run_interrupted_after_the_pr_resumes_without_a_second_pr(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    first_calls: list[str] = []
    _stub_gh(monkeypatch, calls=first_calls, review=GhReviewResult(passed=False, reason="ci red"))
    first = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert first.passed is False
    assert first.pr_url == "https://github.com/o/r/pull/5"
    assert ledger.known_pr_url(repo, plan_name, ship_plan.STAGE_NAME) == "https://github.com/o/r/pull/5"

    second_calls: list[str] = []
    _stub_gh(monkeypatch, calls=second_calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (_shipped_branch(), ""))
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert second.passed is True
    assert second.state == "committed"
    assert second.pr_url == "https://github.com/o/r/pull/5"
    assert "find_duplicate_pr" not in second_calls  # the ledger's own URL, not a second look
    assert "create_issue" not in second_calls
    assert _local_branches(repo) == [_shipped_branch(), "main"]


def test_a_recorded_ship_branch_that_no_longer_exists_continues_as_a_fresh_run(repo, monkeypatch, capsys):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": "docs/deleted-by-somebody"})
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.branch == _shipped_branch()  # the recorded branch was gone: a fresh, legal name
    assert result.branch_created is True
    assert "no longer exists" in capsys.readouterr().err


def test_a_plan_absent_on_the_recorded_branch_is_rejected_not_classified_new(repo, monkeypatch):
    """The document lives only in a commit on its own branch, and the
    recorded ship branch is a different one that never received it. The
    file is therefore absent on the branch the command finally stands on,
    which is a rejection naming the read failure -- never a silent `new`."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    _git(repo, "checkout", "-b", f"docs/{plan_name}")
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample")
    _git(repo, "checkout", "main")
    _git(repo, "branch", "docs/wrong-branch")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": "docs/wrong-branch"})

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not be read" in result.reason
    assert result.state is None
    assert calls == []


# --- negative paths: nothing created before the refusal ---------------------------


def test_no_branch_is_created_when_the_preflight_rejects(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    # tracked, unchanged, no commit ahead -> nothing-to-ship
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: pre-existing")
    _git(repo, "push", "origin", "main")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "nothing to ship" in result.reason
    assert _local_branches(repo) == ["main"]
    assert result.worktree_path is None  # no ship worktree was created
    assert calls == []


def test_an_occupied_non_worktree_path_returns_a_failed_result(repo, monkeypatch):
    """`ensure_run_worktree()` refuses to reuse an ordinary directory
    sitting where the ship worktree belongs -- a stray copy, an editor's
    scratch tree, a `worktree add` interrupted before registration. That
    refusal raises, and this driver's own contract is to always RETURN a
    result: it must not propagate, must not fall back to working in place
    the way `refine-plan`'s `setup()` does, and must leave the operator's own
    directory exactly as it found it."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    occupied = ship_plan.worktree.run_worktree_path(
        repo, plan.stem, segment=ship_plan.worktree.RunSegment.SHIP,
    )
    occupied.mkdir(parents=True)
    (occupied / "operator-scratch.txt").write_text("someone else's directory\n", encoding="utf-8")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not create the ship worktree" in result.reason
    assert calls == []  # nothing created on GitHub
    assert _local_branches(repo) == ["main"]
    # No partially-populated tree left behind: the planted directory still
    # holds exactly the one file it started with.
    assert sorted(p.name for p in occupied.iterdir()) == ["operator-scratch.txt"]
    assert (occupied / "operator-scratch.txt").read_text(encoding="utf-8") == "someone else's directory\n"


def test_a_duplicate_whose_head_cannot_be_fetched_creates_no_branch_and_no_pr(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, duplicate=(5, "https://github.com/o/r/pull/5"), calls=calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (None, "gh pr view failed: not found"))

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "could not read PR head branch" in result.reason
    assert _local_branches(repo) == ["main"]  # no second branch for a PR that already has one
    assert "create_issue" not in calls
    assert "create_pr" not in calls
    assert _branch(repo) == "main"


def test_a_commit_carrying_a_second_path_fails_before_the_issue_and_the_pr(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    real_stage_and_commit = ship_plan._stage_and_commit

    def _stage_a_stowaway_too(workdir, rel_path, subject):
        # A second markdown document under `docs/plans/` -- inside the scope
        # guard's own reach on both halves, so the ONLY check that can
        # reject this commit is the post-commit `git show --name-only` one.
        stowaway = Path(workdir) / "docs" / "plans" / "10-stowaway.md"
        stowaway.write_text("# A second document nobody asked to ship\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "--", "docs/plans/10-stowaway.md"], cwd=workdir, check=True, capture_output=True,
        )
        return real_stage_and_commit(workdir, rel_path, subject)

    monkeypatch.setattr(ship_plan, "_stage_and_commit", _stage_a_stowaway_too)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "carried more than the ship-set" in result.reason
    assert "create_issue" not in calls
    assert "create_pr" not in calls


def test_identity_mismatch_before_the_merge_fails_without_merging(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    # The drift starts only once the squash message has been built, so every
    # earlier identity check (the PR-creating push, the watch) passes and the
    # one that fires is the merge's own.
    drifted = {"yet": False}
    real_current_branch = ship_plan._current_branch

    def _current_branch(workdir):
        return "some-other-branch" if drifted["yet"] else real_current_branch(workdir)

    def _build_squash_message(**k):
        drifted["yet"] = True
        return SquashMessage(title="docs: sample plan title", body=""), "ok"

    monkeypatch.setattr(ship_plan, "_current_branch", _current_branch)
    monkeypatch.setattr(final_phase, "build_squash_message", _build_squash_message)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "drifted" in result.reason
    assert "before the merge" in result.reason
    assert "squash_merge" not in calls


# --- the merge tail: SHA, cleanup warning, ship worktree ---------------------------


def test_the_merge_sha_is_recorded_and_rendered_on_the_merged_path(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch, merge_sha="feedfacefeedfacefeedfacefeedfacefeedface")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is True
    assert result.merge_sha == "feedfacefeedfacefeedfacefeedfacefeedface"
    assert "feedfacefeedfacefeedfacefeedfacefeedface" in result.render()


def test_a_cleanup_failure_is_a_warning_and_not_a_failed_run(repo, monkeypatch):
    """`_cleanup_after_merge()`'s own base fast-forward
    (`final_phase.fast_forward_base()`) refuses a checked-out base branch
    with a dirty working tree -- exactly what an operator's own checkout
    normally looks like. This never touches `repo`'s checkout to set up (no
    `git checkout`/mocked shell needed): `repo` is already sitting on `main`
    (`base_branch`) with an uncommitted change the moment the fixture hands
    it over."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    (repo / "README.md").write_text("operator's own in-progress edit\n", encoding="utf-8")
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert result.base_synced is False
    assert "not fast-forwarding" in result.cleanup_warning
    # The refusal is exactly why the fast-forward declined -- the dirty
    # tree it exists to protect is still there afterwards.
    assert (repo / "README.md").read_text(encoding="utf-8") == "operator's own in-progress edit\n"


def test_a_delivery_failure_keeps_the_worktree_and_still_reports_a_merged_run(repo, monkeypatch):
    """A delivery failure (the operator's own copy made read-only, say)
    leaves the ship worktree in place (with its path reported) rather than
    torn down over content it could not deliver -- the merge has already
    landed, so this is a `cleanup_warning`, never a failed result. The base
    fast-forward still runs regardless, since it acts on `repo_root`'s own
    base branch, independent of the delivery step."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)
    plan.chmod(0o444)
    try:
        result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))
    finally:
        plan.chmod(0o644)

    assert result.passed is True
    assert result.merged is True
    assert "could not deliver the shipped document" in result.cleanup_warning
    assert result.worktree_path is not None
    assert Path(result.worktree_path).is_dir()
    # the base fast-forward still ran despite the delivery failure: the plan
    # doc `_write_plan()` left untracked is at no path the merge changes, so
    # it no longer stands in the fast-forward's way.
    assert result.base_synced is True


def test_a_body_tripping_b4_merges_title_only_with_the_body_dropped(repo, monkeypatch):
    """Two halves of one rule, both read off real code rather than off a
    verdict string. `build_squash_message()` itself turns the manifest unit
    list into the `- ` bullets B4 asks for, so B4 never fires on the
    driver's own body; and when a body-only code DOES fire, what that
    function returns is a message with the body already dropped -- which is
    all the driver looks at, since it merges the returned message and never
    classifies anything itself.

    B4 rather than the B5 the plan's own Tests block names: `squash.build()`
    rewrites every `docs/plans/*.md` path into the plan's name before it
    assembles the body, so a message that function produced can never carry
    a B5 violation and no test can reach one through this driver. B4 is the
    body-only code that IS reachable from a hand-built message, and the
    half the plan asks to pin -- a body-only code collapsing to a title-only
    message -- is identical either way."""
    from reasona import squash

    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    real_build_squash_message = final_phase.build_squash_message
    built, build_reason = real_build_squash_message(
        unit_type="docs", title="sample plan title", body_lines=["Add a feature"],
    )
    assert built.body == "- Add a feature"
    assert squash.guard(built) == []
    assert build_reason == "ok"

    # The B4 case itself: a prose body line, guarded and classified by the
    # same two functions `build_squash_message()` calls, collapses to a
    # title-only message -- never to the FAIL a driver would refuse on.
    prose = SquashMessage(title=built.title, body="a prose line, not a bullet")
    violations = squash.guard(prose)
    assert any(v.startswith("B4") for v in violations)
    assert squash.classify(violations) == "TITLE_ONLY"

    merged_with: dict = {}

    def _squash_merge(workdir, msg, **_kw):
        merged_with["msg"] = msg
        return True, "squash-merged"

    _stub_gh(
        monkeypatch,
        squash_msg=(SquashMessage(title=prose.title, body=""), "body dropped (guard: body-only violation)"),
    )
    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert merged_with["msg"].title == prose.title
    assert merged_with["msg"].body == ""


# --- the two `gh pr view` reads ----------------------------------------------------


@pytest.mark.parametrize(("shell_result", "expected"), [
    ((0, '{"headRefName": "docs/09-sample"}', ""), ("docs/09-sample", "")),
    ((1, "", "no pull requests found"), (None, "gh pr view failed: no pull requests found")),
    ((0, "not json at all", ""), (None, "gh pr view returned unparsable output: 'not json at all'")),
    ((0, '{"url": "https://github.com/o/r/pull/5"}', ""), (None, "gh pr view returned no headRefName")),
])
def test_pr_head_branch_reports_its_read_failures_by_cause(tmp_path, monkeypatch, shell_result, expected):
    """Every driver test that reaches a takeover stubs this function out to
    keep the network out of the suite, so its own failure branches are
    exercised here instead -- against a stubbed `_shell.run`, one cause per
    case, since the driver turns each of them into the same refusal."""
    monkeypatch.setattr(ship_plan._shell, "run", lambda *a, **k: shell_result)

    assert ship_plan._pr_head_branch(tmp_path, "https://github.com/o/r/pull/5") == expected


@pytest.mark.parametrize(("shell_result", "expected"), [
    ((0, '{"mergeCommit": {"oid": "feedfacefeedfacefeedfacefeedfacefeedface"}}', ""),
     "feedfacefeedfacefeedfacefeedfacefeedface"),
    ((1, "", "could not resolve to a PullRequest"), None),
    ((0, "}{ not json", ""), None),
    ((0, '{"mergeCommit": null}', ""), None),
    ((0, '{"mergeCommit": {"oid": ""}}', ""), None),
])
def test_merge_commit_sha_is_none_on_every_unreadable_answer(tmp_path, monkeypatch, shell_result, expected):
    """The merge has already happened by the time this runs, so every
    failure shape yields `None` rather than an exception or a partial SHA."""
    monkeypatch.setattr(ship_plan._shell, "run", lambda *a, **k: shell_result)

    assert ship_plan._merge_commit_sha(tmp_path, "https://github.com/o/r/pull/5") == expected


# --- the orphaned-branch push diagnosis ---------------------------------------


@pytest.mark.parametrize(("shell_result", "expected"), [
    ((0, '[{"url": "https://github.com/o/r/pull/9"}]', ""), ("https://github.com/o/r/pull/9", "")),
    ((0, "[]", ""), (None, "")),
    ((1, "", "rate limit exceeded"), (None, "gh pr list failed: rate limit exceeded")),
    ((0, "not json at all", ""), (None, "gh pr list returned unparsable output: 'not json at all'")),
    ((0, "[{}]", ""), (None, "gh pr list returned a PR with no url")),
    ((0, '{"url": "https://github.com/o/r/pull/9"}', ""),
     (None, "gh pr list returned unparsable output: '{\"url\": \"https://github.com/o/r/pull/9\"}'")),
    ((0, "5", ""), (None, "gh pr list returned unparsable output: '5'")),
    ((0, '[{}, {"url": "https://github.com/o/r/pull/9"}]', ""), ("https://github.com/o/r/pull/9", "")),
])
def test_open_pr_for_head_reports_its_read_failures_by_cause(tmp_path, monkeypatch, shell_result, expected):
    """One `gh pr list --head` shape at a time, isolated from the network --
    a non-empty reason must only ever mean the query itself failed, never
    "no PR owns this branch", since `_orphaned_push_reason()` trusts an
    empty reason as a positive negative answer. Includes shapes `gh` should
    never actually emit for `--json url` (a bare object, a number) so a
    surprise there degrades to "unparsable" instead of an unhandled
    exception, and two open PRs sharing one head branch where only the
    first lacks a `url`, which must not suppress the second."""
    monkeypatch.setattr(ship_plan._shell, "run", lambda *a, **k: shell_result)

    assert ship_plan._open_pr_for_head(tmp_path, "issue/9-sample") == expected


@pytest.mark.parametrize("raw", [
    "! [rejected] HEAD -> issue/9-sample (non-fast-forward)",
    "! [rejected] HEAD -> issue/9-sample (fetch first)",
    "! [REJECTED] HEAD -> issue/9-sample (FETCH FIRST)",
])
def test_is_non_fast_forward_push_failure_matches_both_git_markers(raw):
    """`_orphaned_push_reason()` widens on both the same-checkout marker
    ("non-fast-forward") and the stale-tracking-ref marker ("fetch first") a
    fresh clone or a second machine re-running an interrupted plan prints
    instead -- case-insensitively, since git's own casing is not a contract."""
    assert ship_plan._is_non_fast_forward_push_failure(raw) is True


def test_orphaned_push_reason_names_the_branch_once_all_three_premises_hold(tmp_path, monkeypatch):
    """The positive case: a non-fast-forward rejection, a `_remote_branch_head()`
    that reads a real sha, and an `_open_pr_for_head()` that positively answers
    "no PR" -- the state a run interrupted between `_push_branch()` and
    `create_pr()` actually leaves behind."""
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: "deadbeef")
    monkeypatch.setattr(ship_plan, "_open_pr_for_head", lambda w, b: (None, ""))

    reason = ship_plan._orphaned_push_reason(
        tmp_path, "issue/9-sample", "git push failed: ! [rejected] HEAD -> issue/9-sample (non-fast-forward)",
    )

    assert "issue/9-sample" in reason
    assert "delete" in reason
    assert "open a PR" not in reason


def test_orphaned_push_reason_is_untouched_by_a_non_classifying_failure(tmp_path, monkeypatch):
    """Negative 1: authentication and network failures collapse into the same
    bare `_push_branch()` `False` a real non-fast-forward does -- without the
    literal marker text, this must never widen into delete advice."""
    calls: list[str] = []
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: calls.append("remote_head") or "deadbeef")
    monkeypatch.setattr(ship_plan, "_open_pr_for_head", lambda w, b: calls.append("open_pr") or (None, ""))
    raw = "git push failed: Permission to o/r.git denied to bot-account"

    reason = ship_plan._orphaned_push_reason(tmp_path, "issue/9-sample", raw)

    assert reason == raw
    assert calls == []  # neither premise is even worth checking once the first fails


def test_orphaned_push_reason_is_untouched_when_the_remote_head_cannot_be_read(tmp_path, monkeypatch):
    """Negative 2: a non-fast-forward rejection whose own `git ls-remote`
    read fails means "could not read", not "no branch" -- not enough to
    confirm the branch is really there to be deleted."""
    calls: list[str] = []
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: None)
    monkeypatch.setattr(ship_plan, "_open_pr_for_head", lambda w, b: calls.append("open_pr") or (None, ""))
    raw = "git push failed: ! [rejected] HEAD -> issue/9-sample (non-fast-forward)"

    reason = ship_plan._orphaned_push_reason(tmp_path, "issue/9-sample", raw)

    assert reason == raw
    assert calls == []  # the third premise is never even asked once the second fails


def test_orphaned_push_reason_names_an_owning_pr_instead_of_calling_it_orphaned(tmp_path, monkeypatch):
    """Negative 3: `_open_pr_for_head()` finds an open PR that already owns
    the branch -- it is not orphaned, and telling the operator to delete it
    would destroy that PR's work."""
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: "deadbeef")
    monkeypatch.setattr(ship_plan, "_open_pr_for_head", lambda w, b: ("https://github.com/o/r/pull/9", ""))
    raw = "git push failed: ! [rejected] HEAD -> issue/9-sample (non-fast-forward)"

    reason = ship_plan._orphaned_push_reason(tmp_path, "issue/9-sample", raw)

    assert "https://github.com/o/r/pull/9" in reason
    assert "delete" not in reason
    assert raw in reason


def test_orphaned_push_reason_is_untouched_when_the_pr_lookup_cannot_ask(tmp_path, monkeypatch):
    """Negative 4: `_open_pr_for_head()` itself fails -- "could not ask",
    which is again not "none", so the raw reason is reported unchanged
    rather than calling the branch orphaned on missing information."""
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: "deadbeef")
    monkeypatch.setattr(ship_plan, "_open_pr_for_head", lambda w, b: (None, "gh pr list failed: rate limit exceeded"))
    raw = "git push failed: ! [rejected] HEAD -> issue/9-sample (non-fast-forward)"

    reason = ship_plan._orphaned_push_reason(tmp_path, "issue/9-sample", raw)

    assert reason == raw


def test_the_pr_creating_push_widens_a_non_fast_forward_refusal(repo, monkeypatch):
    """End-to-end through the driver: the PR-creating push call site (not the
    pre-merge one) routes its failure through `_orphaned_push_reason()`, and
    nothing on GitHub gets created once it fails."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    def _push_branch(workdir, branch):
        return False, f"git push failed: ! [rejected] HEAD -> {branch} (non-fast-forward)"

    monkeypatch.setattr(ship_plan, "_push_branch", _push_branch)
    monkeypatch.setattr(ship_plan, "_remote_branch_head", lambda w, b: "deadbeef")
    monkeypatch.setattr(ship_plan, "_open_pr_for_head", lambda w, b: (None, ""))

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    branch = _shipped_branch()
    assert result.passed is False
    assert branch in result.reason
    assert "delete" in result.reason
    assert "open a PR" not in result.reason
    assert "create_pr" not in calls


def test_up_to_date_gate_reads_final_phase_rounds_after_the_watch_not_before(repo, monkeypatch):
    """`run_gh_review()` can hold this driver for its whole stall budget.
    A `final_phase_rounds` read before that watch is a value from before
    the operator was even watching, so the gate below resolves it fresh --
    the same liveness every other `ship_plan` read in this project has.

    Written as a LOWERED bound: the run's own `reasona.yml` edit lands
    while `run_gh_review()` is running, and the gate must honour it."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    cfg_dir = Path(repo) / ".reasona"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "reasona.yml").write_text("ship_plan:\n  final_phase_rounds: 16\n", encoding="utf-8")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    real_gh_review = ship_plan.gh_review.run_gh_review

    def _gh_review_then_lower(**kw):
        # The edit an operator makes while the watch is polling.
        (cfg_dir / "reasona.yml").write_text(
            "ship_plan:\n  final_phase_rounds: 1\n", encoding="utf-8"
        )
        return real_gh_review(**kw)

    monkeypatch.setattr(ship_plan.gh_review, "run_gh_review", _gh_review_then_lower)
    # Never fresh -- the gate spends every round it has and then reports it.
    monkeypatch.setattr(final_phase, "is_up_to_date", lambda *a, **k: (False, "branch is behind origin/main"))

    def _sync_main(workdir, **k):
        calls.append("sync_main")
        # Distinct content per round -- a repeat of the same text is not a
        # commit, and the crash would mask the count this asserts on.
        _commit_on_top(Path(workdir), f"synced from base {len(calls)}\n")
        return True, "merged origin/main in"

    monkeypatch.setattr(final_phase, "sync_main", _sync_main)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    # One round, the lowered bound -- not the 16 the file held when the
    # driver first resolved its limits. Counted from AFTER the watch: the
    # driver also syncs once before the PR-creating push (so the PR does
    # not open on a stale base), and that one is not a gate round.
    gate_rounds = calls[calls.index("run_gh_review") + 1:]
    assert gate_rounds.count("sync_main") == 1


# --- branch naming, restart, and the halt message -------------------------------

def test_the_branch_a_pr_is_opened_on_matches_the_repo_wide_shape(repo, monkeypatch):
    """target-repo plan 53: `ship-plan` opened its PR on
    `docs/<plan-name>`, which the target repo's own `check-branch-name`
    workflow rejects (`^issue/[0-9]+(-[a-z0-9-]+)?$`). The PR could not be
    repaired either -- the fix role may only edit the document, never the
    branch -- so the run halted with nothing to do."""
    import re

    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert re.fullmatch(r"issue/[0-9]+(-[a-z0-9-]+)?", result.branch), result.branch
    assert result.branch == _shipped_branch()


def test_ship_plan_and_run_plan_derive_the_branch_from_one_function(repo, monkeypatch):
    """The defect's root: the name was defined twice, in `gh_pr` and in
    `ship_plan`, and only one of them was legal. Asserted against the shared
    helper so a second definition cannot come back unnoticed."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert result.branch == gh_pr.branch_name(101, "Sample plan title PRD author")


def test_the_working_branch_never_reaches_the_first_push(repo, monkeypatch):
    """The issue that supplies the real name is created only after the
    commit's scope guard passes, so the branch has a working name while the
    commit lands. That name must be gone before anything is pushed."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert not result.branch.startswith(ship_plan.WORKING_BRANCH_PREFIX)
    assert f"{ship_plan.WORKING_BRANCH_PREFIX}{plan_name}" not in _local_branches(repo)
    # And the ledger names what the run actually stands on, not what it left.
    assert ledger.load_progress(repo, plan_name, ship_plan.STAGE_NAME) == {"ship_branch": result.branch}


def test_taking_over_an_existing_prs_head_never_renames_it(repo, monkeypatch):
    """Renaming a PR's head branch CLOSES that PR on GitHub. Whatever the
    existing head is called, including a legacy `docs/...` name, it is left
    exactly as it is."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    legacy = f"docs/{plan_name}"
    # What an older ship-plan run left behind: the document committed on the
    # legacy name, a PR already open. `repo`'s own checkout returns to
    # `main` -- this driver's own ship worktree checks `legacy` out for
    # itself, and git refuses to check the SAME branch out in two worktrees
    # at once, so leaving `repo` standing on it would make this scenario
    # unreachable rather than tested.
    _git(repo, "checkout", "-b", legacy)
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample plan title PRD author")
    _git(repo, "checkout", "main")
    _write_plan(repo)  # `repo`'s own disk copy, matching what `legacy` carries

    _stub_gh(monkeypatch)
    ledger.mark_pr_created(repo, plan_name, ship_plan.STAGE_NAME, "https://github.com/o/r/pull/5")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": legacy})
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (legacy, ""))

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.branch == legacy
    assert legacy in _local_branches(repo)


def test_restart_drops_the_ledger_so_a_dead_pr_is_not_resumed_into(repo, monkeypatch):
    """A ledger can outlive what it points at -- a PR someone closed, a
    branch someone renamed. Without `--restart` the only way out was editing
    the ledger JSON by hand."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    ledger.mark_issue_created(repo, plan_name, ship_plan.STAGE_NAME, 900)
    ledger.mark_pr_created(repo, plan_name, ship_plan.STAGE_NAME, "https://github.com/o/r/pull/1391")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": f"docs/{plan_name}"})

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.issue_num == 101  # a fresh issue, not the recorded 900
    assert result.pr_url == "https://github.com/o/r/pull/5"
    assert "create_issue" in calls and "create_pr" in calls
    assert result.branch == _shipped_branch()


def test_without_restart_a_dead_pr_still_fails_but_names_the_way_out(repo, monkeypatch):
    """The failure a human actually meets. `--restart` must be in the
    message, not only in `--help`."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch, review=GhReviewResult(passed=False, reason="pr not open: CLOSED"))

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is False
    assert "pr not open: CLOSED" in result.reason
    assert "--restart" in result.reason


def test_a_reason_that_is_not_about_a_dead_pr_gets_no_restart_hint():
    """A hint on every failure is a hint nobody reads."""
    assert "--restart" not in ship_plan._with_recovery_hint("ci red: 2 checks failing")
    assert "--restart" in ship_plan._with_recovery_hint("pr not open: MERGED")


def test_the_changed_nothing_halt_says_why_nothing_could_change(repo, monkeypatch):
    """`fix-role dispatch changed nothing` alone sent a human looking at the
    document. The cause was a branch-name check the fix role cannot reach."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    ship_set = {str(plan.relative_to(repo))}
    def _dispatch(*, workdir, config_root, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.write_text("FIXED: nothing, actually\n", encoding="utf-8")
        return type("R", (), {"returncode": 0})()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(plan.relative_to(repo)), ship_set=ship_set,
        baseline=ship_plan._baseline_fingerprints(repo), repo_root=repo, watch_pass=1,
        dispatch_fn=_dispatch,
    )
    rundir = repo / ".reasona" / "run"
    rundir.mkdir(parents=True, exist_ok=True)

    try:
        adapter(
            workdir=repo, role="backend", prompt="CI is failing on check-branch-name",
            model=_resolved(monkeypatch)["dev"], rundir=rundir, cycle=1,
        )
        assert False, "expected FixHalted"
    except ship_plan.FixHalted as exc:
        assert "changed nothing" in exc.reason
        assert "may only edit" in exc.reason
        assert "branch-name" in exc.reason


def test_restart_adopts_an_already_open_issue_instead_of_opening_a_second(repo, monkeypatch):
    """The rough edge `--restart` shipped with in 0.1.54: it drops the
    ledger, which is the only record that an issue exists, so a restart
    whose PR guard correctly re-adopted its own PR still opened a SECOND
    issue -- and the re-adopted PR's body was then rewritten to close the
    new one, orphaning the first."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    ledger.mark_issue_created(repo, plan_name, ship_plan.STAGE_NAME, 1390)
    ledger.mark_pr_created(repo, plan_name, ship_plan.STAGE_NAME, "https://github.com/o/r/pull/1391")

    calls: list[str] = []
    _stub_gh(
        monkeypatch, calls=calls,
        duplicate_issue=(1390, "https://github.com/o/r/issues/1390"),
    )

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.issue_num == 1390          # the one already open, not a new one
    assert "create_issue" not in calls
    # And it is back in the ledger, so the next resume finds it without a search.
    assert ledger.known_issue_number(repo, plan_name, ship_plan.STAGE_NAME) == 1390


def test_restart_still_opens_an_issue_when_none_is_open(repo, monkeypatch):
    """The negative case: the guard must not suppress issue creation on a
    run that genuinely has no issue."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    ledger.mark_issue_created(repo, plan_name, ship_plan.STAGE_NAME, 1390)

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls, duplicate_issue=(None, None))

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.issue_num == 101
    assert "create_issue" in calls


def test_restart_ignores_the_recorded_branch_instead_of_checking_it_out(repo, monkeypatch):
    """0.1.54's `--restart` cleared the ledger seventy lines AFTER the code
    that reads it, so a restart still checked out the recorded ship branch
    -- and failed outright when that checkout could not proceed, reporting
    a "recorded ship branch" the flag was supposed to have discarded.

    Reproduced with a dirty working tree, which is what makes the checkout
    fail (observed live on target-repo plan 53)."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    legacy = f"docs/{plan_name}"
    _git(repo, "checkout", "-b", legacy)
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample plan title PRD author")
    _git(repo, "checkout", "main")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": legacy})
    # The document is committed on `legacy` and absent from `main`, so an
    # untracked copy here is exactly what `git checkout legacy` refuses to
    # overwrite -- the shape observed live.
    _write_plan(repo)

    _stub_gh(monkeypatch)
    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert "recorded ship branch" not in (result.reason or "")
    assert result.branch != legacy


def test_without_restart_the_recorded_branch_is_still_honoured(repo, monkeypatch):
    """The negative case: dropping the ledger is what `--restart` is for,
    and an ordinary run must still resume onto what it recorded."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    legacy = f"docs/{plan_name}"
    _git(repo, "checkout", "-b", legacy)
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample plan title PRD author")
    _git(repo, "checkout", "main")
    # `repo`'s own checkout never moves once this driver runs -- re-write
    # the file here to match what `legacy` already carries, the same as a
    # real operator's own untouched disk copy would.
    _write_plan(repo)
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": legacy})

    _stub_gh(monkeypatch)
    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    # Resumed onto the recorded branch, then renamed off the legacy name
    # (0.1.54) because no PR was open on it.
    assert result.branch == _shipped_branch(state="update")


# --- ref-parameterised state reads (docs/plans/04-ship-plan-worktree.md PR 1) --
#
# Every test below builds a repository whose `HEAD` is on one branch and
# whose named `ref` is another, so each read is exercised against a ref
# that is NOT checked out -- the one case a read that still consulted
# `git status`/`git ls-files` against the checkout cannot tell apart from
# a genuinely ref-relative one (see the plan's own "Design / cross-PR
# notes" for PR 1).
#
# The plan's remaining negative -- "a document with no commit past `base`
# still reports `author`, so the widened signature does not turn every
# fresh run into a resume" -- has no test of its own here: it is where the
# EXISTING fresh-run driver tests already stand, e.g.
# `test_no_merge_stops_before_squash_merge()` and
# `test_failed_merge_leaves_the_ledger_markers_in_place()`, both of which
# assert `_shipped_branch()`'s default `state="author"` and pass unchanged
# through `ref`'s new `"HEAD"` default.


def _doc_on_two_branches(
    repo: Path, rel_path: str = "doc.md", *, main_content: str = "main body\n",
    other_content: str = "other body\n", other_branch: str = "other",
) -> str:
    """`rel_path` tracked on both `main` (`HEAD`, left checked out) and
    `other_branch`, each with its own committed content. Returns `rel_path`
    for convenience at each call site."""
    (repo / rel_path).write_text(main_content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", "add doc on main")
    _git(repo, "checkout", "-b", other_branch)
    (repo / rel_path).write_text(other_content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", "update doc on other")
    _git(repo, "checkout", "main")
    return rel_path


def test_commits_touching_the_named_ref_matches_what_checking_it_out_would_report(repo):
    """Positive: a commit that only exists on a branch other than the one
    checked out is found by naming that branch as `ref` -- the exact
    commit list `_commits_touching()` would report if that branch were
    checked out instead."""
    (repo / "doc.md").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-m", "add doc")
    base = _rev(repo, "HEAD")
    _git(repo, "checkout", "-b", "other")
    (repo / "doc.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-m", "update doc on other")

    checked_out = ship_plan._commits_touching(repo, base, "doc.md")  # HEAD is "other" here
    _git(repo, "checkout", "main")
    via_named_ref = ship_plan._commits_touching(repo, base, "doc.md", ref="other")

    assert via_named_ref == checked_out
    assert len(via_named_ref) == 1


def test_commits_touching_a_ref_that_does_not_exist_returns_empty_not_raises(repo):
    """Negative: a `ref` git cannot resolve makes the underlying `git log`
    fail, and that failure must read as an empty commit list rather than
    propagate -- a fresh run with no such branch yet must not raise."""
    assert ship_plan._commits_touching(repo, "HEAD", "README.md", ref="no-such-ref") == []


def test_is_tracked_true_for_a_path_only_on_the_named_ref(repo):
    """Positive: a document tracked on the named ref while absent from
    `HEAD`'s own tree reports tracked."""
    _git(repo, "checkout", "-b", "other")
    (repo / "only-on-other.md").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "only-on-other.md")
    _git(repo, "commit", "-m", "add only-on-other.md")
    _git(repo, "checkout", "main")

    assert ship_plan._is_tracked(repo, "only-on-other.md", ref="other") is True


def test_is_tracked_false_for_a_path_absent_from_the_named_ref_though_tracked_on_head(repo):
    """Negative: a document tracked on `HEAD` (still checked out) but
    absent from the named ref reports NOT tracked -- the case a read that
    still consulted `git ls-files` against the checked-out index would get
    wrong, since that document IS in the index right now."""
    (repo / "only-on-main.md").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "only-on-main.md")
    _git(repo, "commit", "-m", "add only-on-main.md")
    _git(repo, "checkout", "-b", "other")
    _git(repo, "rm", "only-on-main.md")
    _git(repo, "commit", "-m", "remove only-on-main.md on other")
    _git(repo, "checkout", "main")

    assert ship_plan._is_tracked(repo, "only-on-main.md") is True
    assert ship_plan._is_tracked(repo, "only-on-main.md", ref="other") is False


def test_is_tracked_raises_on_a_ref_git_cannot_resolve(repo):
    """Negative: a `ref` git cannot resolve makes `git ls-tree` fail with a
    nonzero exit distinct from "path absent from a real tree" -- this must
    raise rather than fold that failure into `False`."""
    with pytest.raises(ship_plan.GitStatusError):
        ship_plan._is_tracked(repo, "README.md", ref="no-such-ref")


def test_working_tree_changed_true_when_disk_matches_head_but_differs_from_the_named_ref(repo):
    """Negative: the operator's on-disk copy matches `HEAD`'s own content
    exactly -- a read still comparing against the checkout would call this
    unchanged -- yet the named ref carries different content, so it must
    report changed."""
    rel = _doc_on_two_branches(repo)

    assert ship_plan._working_tree_changed(repo, rel) is False
    assert ship_plan._working_tree_changed(repo, rel, ref="other") is True


def test_working_tree_changed_false_when_disk_matches_the_named_ref_though_it_differs_from_head(repo):
    """Positive/mirror negative: the operator's on-disk copy differs from
    `HEAD`'s committed content (what a checkout-relative read would call
    changed) but matches the named ref's content exactly, so it must
    report unchanged against that ref."""
    rel = _doc_on_two_branches(repo)
    (repo / rel).write_text("other body\n", encoding="utf-8")

    assert ship_plan._working_tree_changed(repo, rel, ref="other") is False
    assert ship_plan._working_tree_changed(repo, rel) is True


def test_working_tree_changed_true_when_the_named_ref_lacks_the_path_entirely(repo):
    """A document not yet present on the named ref at all (the ordinary
    first-ship case) reports changed rather than raising -- `_is_tracked()`
    is what tells the driver this document is new; this read must not
    itself crash on the same fact."""
    (repo / "brand-new.md").write_text("v1\n", encoding="utf-8")
    _git(repo, "checkout", "-b", "other")
    _git(repo, "checkout", "main")

    assert ship_plan._working_tree_changed(repo, "brand-new.md", ref="other") is True


def test_working_tree_changed_raises_on_a_ref_git_cannot_resolve(repo):
    """Negative: the presence probe's own failure must not fold into
    `ref_present = False` -- a `ref` git cannot resolve (`git ls-tree`
    exits nonzero) must raise rather than let a genuinely failed read
    steer `classify_state()` onto the "new document" branch."""
    (repo / "doc.md").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-m", "add doc")

    with pytest.raises(ship_plan.GitStatusError):
        ship_plan._working_tree_changed(repo, "doc.md", ref="no-such-ref")


def test_working_tree_changed_raises_when_the_on_disk_read_fails(repo, monkeypatch):
    """Negative: a `git hash-object` failure on a file that IS on disk is a
    real failure and must raise -- the module's "a failed git read is
    never `False`" rule applies to the disk-side read too. Simulated by
    monkeypatching `_shell.run` rather than `chmod(0o000)`-ing the file:
    that denial does not apply to `root`, so this stays portable to a
    container CI that runs as `root`."""
    rel = _doc_on_two_branches(repo)
    real_run = ship_plan._shell.run

    def _failing_run(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "hash-object"]:
            return 1, "", "simulated git hash-object failure"
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(ship_plan._shell, "run", _failing_run)

    with pytest.raises(ship_plan.GitStatusError):
        ship_plan._working_tree_changed(repo, rel)


# --- the ship worktree: seed rule, resume check, --restart teardown --------------


def _all_local_branches(repo: Path) -> list[str]:
    """Unlike `_local_branches()`, does NOT filter the `RunSegment.SHIP`
    scaffold branch out -- exactly what the teardown tests below need to
    see."""
    out = subprocess.run(
        ["git", "branch", "--format=%(refname:short)"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    return sorted(line.strip() for line in out.splitlines() if line.strip())


def test_fix_role_adapter_prompt_names_the_worktrees_own_path(repo, monkeypatch):
    """`_build_fix_role_adapter()`'s own `plan_file` must be the ship
    WORKTREE's absolute path, never `repo_root`'s -- the pre-PR binding
    produced a `repo_root`-absolute path that would pass any check phrased
    on the file's basename alone. Driven against a REAL worktree distinct
    from `repo`, so the two paths cannot coincide."""
    plan_rel = "docs/plans/09-sample.md"
    (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / plan_rel).write_text(_plan_text(), encoding="utf-8")
    _git(repo, "add", plan_rel)
    _git(repo, "commit", "-m", "docs: sample")

    wt_path, _scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, "09-sample", base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    (wt_path / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (wt_path / plan_rel).write_text(_plan_text(), encoding="utf-8")

    baseline = ship_plan._baseline_fingerprints(wt_path)
    ship_set = frozenset({plan_rel})
    captured: dict[str, str] = {}

    def _dispatch_fn(*, workdir, config_root, prompt, model, group):
        captured["prompt"] = prompt
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: closed a review finding\n", encoding="utf-8")
        (Path(workdir) / plan_rel).write_text(_plan_text() + "\nAn extra sentence.\n", encoding="utf-8")
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(wt_path / plan_rel), ship_set=ship_set, baseline=baseline,
        repo_root=repo, dispatch_fn=_dispatch_fn,
    )
    result = adapter(
        workdir=wt_path, role="backend", prompt="fix it", model=_MODEL,
        rundir=wt_path / ".reasona" / "run", cycle=1,
    )

    assert result.raw_output_path.read_text(encoding="utf-8") == "FIXED: closed a review finding\n"
    assert str(wt_path / plan_rel) in captured["prompt"]
    assert str(repo / plan_rel) not in captured["prompt"]


def test_run_ship_plan_hands_the_adapter_the_worktrees_own_path(repo, monkeypatch):
    """The other half of the binding: the test above pins that the adapter
    interpolates whatever path it is handed, this one pins WHICH path the
    driver hands it. `_stub_gh()` replaces `run_gh_review()` wholesale, so
    the closure itself never runs end to end -- the `plan_file` the builder
    receives is what discriminates the pre-PR `repo_root`-absolute binding
    from the worktree's own."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)

    seen: list[str] = []
    real_builder = ship_plan._build_fix_role_adapter

    def _spy(**kw):
        seen.append(kw["plan_file"])
        return real_builder(**kw)

    monkeypatch.setattr(ship_plan, "_build_fix_role_adapter", _spy)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    wt_doc = Path(result.worktree_path) / "docs" / "plans" / "09-sample.md"
    assert seen == [str(wt_doc)]
    assert str(plan) not in seen  # never `run_ship_plan()`'s own repo_root-absolute path


def test_dev_limits_resolve_from_repo_root_not_the_worktree(repo, monkeypatch, tmp_path):
    """`_dispatch_doc_fix()`'s own `config_root` is `repo_root` -- a
    `reasona.yml` present under `repo_root` only (never synced into the
    disposable ship worktree) is what dev-limits resolution reads, even
    though the dispatch itself runs with the worktree as its cwd."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona.agent.dispatch import DispatchResult
    from reasona.model_config import ResolvedModel

    (repo / ".reasona").mkdir(parents=True, exist_ok=True)
    (repo / ".reasona" / "reasona.yml").write_text(
        "ship_plan:\n  dev_dispatch_timeout_s: 4242\n", encoding="utf-8",
    )
    worktree_only = tmp_path / "worktree_only"  # never gets a reasona.yml of its own
    worktree_only.mkdir()

    seen: dict = {}

    def _fake_run_role(**kw):
        seen.update(kw)
        return DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", _fake_run_role)

    model = ResolvedModel(role="dev", adapter="claude", model="sonnet", effort="medium", source="default")
    group = run_artifacts.build_group(
        run_artifacts.DispatchDescriptor(
            rundir=tmp_path / "rundir", phase="ship", scope="w1", cycle="c1", kind="dev",
            model=f"{model.adapter}:{model.model}:{model.effort}",
        ),
    )
    ship_plan._dispatch_doc_fix(
        workdir=worktree_only, config_root=repo, prompt="do it", model=model, group=group,
    )

    assert seen["role"] == "doc"
    assert seen["workdir"] == worktree_only  # dispatch cwd IS the worktree
    assert seen["timeout"] == 4242  # resolved from repo_root's own reasona.yml


def test_cycles_log_stays_readable_under_repo_root_after_the_worktree_is_removed(repo, monkeypatch):
    """`gh_review.run_gh_review()`'s own dispatch history (`cycles.jsonl`)
    is written under `repo_workdir` (`repo_root`), never inside the ship
    worktree the merged path removes -- still readable afterwards."""
    from reasona import cycles_log
    from reasona.finding_adapter import ReviewResult as _RR, RoleStatus as _RS

    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)

    def _run_gh_review(**k):
        cycles_log.record_dispatch(
            workdir=k["workdir"], log_workdir=k["repo_workdir"], plan_name=k["plan_name"],
            stage_name=k["stage_name"], stage="review", cycle=1, role="doc",
            model=ResolvedModel("r", "sonnet", "claude", "high", "flag"), result=_RR(role_status=_RS.COMPLETE),
        )
        return GhReviewResult(passed=True, reason="ci green")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert result.worktree_path is None  # removed once the merge's own cleanup ran
    log_path = cycles_log.cycles_path(repo)
    assert log_path.is_file()
    assert '"stage": "review"' in log_path.read_text(encoding="utf-8")


def test_resume_onto_a_base_sync_merge_commit_ships_end_to_end(repo, monkeypatch):
    """One of the plan's own named resume states: a branch whose own `HEAD`
    is a base-sync merge commit rather than the document's commit still
    ships end to end. `_stage_and_commit()` finds nothing staged (the
    worktree's own tracked copy is unchanged), so `_committed_file_names()`
    -- which reads nothing at all for a MERGE commit -- is never asked
    about a commit this run did not make, while the post-commit scope
    check still runs."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is True
    wt_path = Path(first.worktree_path)

    # A commit at the ship branch's own head that carries no change to the
    # document -- exactly what `git show --name-only` reports for a real
    # base-sync MERGE commit too (nothing at all).
    _git(wt_path, "commit", "--allow-empty", "-m", "chore: sync base in")

    # The operator's own copy, meanwhile, looks different from what the
    # branch carries -- doc_state resumes as `update`, not `committed`, so
    # `_stage_and_commit()` actually runs (and finds nothing to stage,
    # since the worktree's own tracked copy never changed).
    plan.write_text(plan.read_text(encoding="utf-8") + "\n<!-- unrelated operator note -->\n", encoding="utf-8")
    # Made the run's baseline too: this test is about the merge-commit head,
    # not the resume's check of the operator's copy, which would refuse a
    # note that is not a decision.
    draft_orig = ledger.unit_dir(repo, plan.stem, ship_plan.STAGE_NAME) / "draft.orig.md"
    draft_orig.write_text(plan.read_text(encoding="utf-8"), encoding="utf-8")

    second_calls: list[str] = []
    _stub_gh(monkeypatch, calls=second_calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (_shipped_branch(), ""))
    second = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert second.passed is True
    assert second.merged is True
    assert second.state == "update"
    assert "create_issue" not in second_calls


def _ship_then_revise(repo, monkeypatch, plan):
    """A first run that opens the PR unmerged, then a fix-role cycle that
    commits a revision inside the ship worktree -- exactly what
    `_build_fix_role_adapter()`'s own adapter does. Returns the worktree
    and the revised text."""
    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is True
    assert first.baseline_note is None
    wt_path = Path(first.worktree_path)
    wt_doc = wt_path / "docs" / "plans" / plan.name
    fixed_text = wt_doc.read_text(encoding="utf-8").replace("# Plan 9", "<!-- fix-role revision -->\n\n# Plan 9")
    wt_doc.write_text(fixed_text, encoding="utf-8")
    _git(wt_path, "add", f"docs/plans/{plan.name}")
    _git(wt_path, "commit", "-m", "docs: address review findings (cycle 1)")
    return first, wt_path, fixed_text


def _resume(repo, monkeypatch, plan, calls=None):
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (_shipped_branch(), ""))
    return ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))


def test_resume_onto_a_fix_role_revision_keeps_the_worktree_copy_and_merges(repo, monkeypatch):
    """[key: resume-state-basis] decided (i): once a revision is committed
    onto the ship branch, the operator's own copy is not authoritative -- a
    resume must not overwrite what the branch carries with the operator's
    older bytes (the seed rule's own guard), and must still ship: a resume
    after a fix-role cycle always shows the two differing."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    original_text = plan.read_text(encoding="utf-8")
    _, _, fixed_text = _ship_then_revise(repo, monkeypatch, plan)

    second_calls: list[str] = []
    second = _resume(repo, monkeypatch, plan, calls=second_calls)

    assert second.passed is True
    assert second.merged is True
    assert "create_issue" not in second_calls  # resumed, no second issue
    assert second.baseline_note is None
    # What shipped is the branch's own fix-role revision, delivered back
    # over the operator's copy -- no revert commit undid the fix.
    assert plan.read_text(encoding="utf-8") == fixed_text
    # The operator's superseded bytes are recoverable at the copy-back
    # backup, and the delivery step names the difference in its own
    # cleanup warning rather than silently dropping it.
    backup = ledger.unit_dir(repo, plan.stem, ship_plan.STAGE_NAME) / "operator.pre-copyback.md"
    assert backup.read_text(encoding="utf-8") == original_text
    assert second.cleanup_warning is not None
    assert "differed from the shipped revision" in second.cleanup_warning
    assert str(backup) in second.cleanup_warning


def test_a_resume_refuses_an_operator_edit_beyond_a_decision(repo, monkeypatch):
    """The 57-dev report's refine-plan item, held on ship-plan too: an edit
    to the operator's own copy on a resume used to draw a warning, ship the
    branch's revision, and overwrite the edit on delivery. Anything but a
    decision now ends the resume, and the operator's copy keeps it."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _ship_then_revise(repo, monkeypatch, plan)
    stale_text = plan.read_text(encoding="utf-8") + "\n<!-- operator's own edit -->\n"
    plan.write_text(stale_text, encoding="utf-8")

    second = _resume(repo, monkeypatch, plan)

    assert second.passed is False
    assert second.merged is False
    assert "only `decided:`" in second.reason
    assert plan.read_text(encoding="utf-8") == stale_text


def _reseeded_after_an_edit(repo, monkeypatch, plan):
    """A first run that seeds the worktree and ends before committing, an
    operator edit, then a run that reseeds from the edited copy and opens
    the PR. Returns the edited text."""
    real = ship_plan._baseline_fingerprints
    monkeypatch.setattr(
        ship_plan, "_baseline_fingerprints",
        lambda root: (_ for _ in ()).throw(RuntimeError("stopped")) if Path(root) != repo else real(root),
    )
    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch))
    assert first.passed is False
    monkeypatch.setattr(ship_plan, "_baseline_fingerprints", real)

    edited = plan.read_text(encoding="utf-8") + "\n<!-- operator's edit before the reseed -->\n"
    plan.write_text(edited, encoding="utf-8")
    _stub_gh(monkeypatch)
    second = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch))
    assert second.passed is True
    return edited


def test_a_resume_after_a_reseed_reads_no_edit_in_the_seeded_copy(repo, monkeypatch):
    """The ship-plan half of 66-plan's project-e plan 66-6 report: a run that
    reseeds from the operator's edited copy kept the first run's baseline,
    so the resume after it read that edit -- already shipped -- as a new
    one and refused."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    edited = _reseeded_after_an_edit(repo, monkeypatch, plan)

    third = _resume(repo, monkeypatch, plan)

    assert third.passed is True, third.reason
    assert third.merged is True
    assert plan.read_text(encoding="utf-8") == edited


def test_a_resume_after_a_reseed_still_refuses_a_later_edit(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    edited = _reseeded_after_an_edit(repo, monkeypatch, plan)
    plan.write_text(edited + "\n<!-- a later edit -->\n", encoding="utf-8")

    third = _resume(repo, monkeypatch, plan)

    assert third.passed is False
    assert "only `decided:`" in third.reason


def test_a_decision_resume_keeps_as_baseline_the_bytes_it_read(repo, monkeypatch):
    """An edit saved right after the resume read the operator's copy would
    become the baseline unread, and the next resume would never see it.
    The baseline and the history record are what the decision came from."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan.write_text(
        _plan_text() + "\n## Open decisions (human)\n\n- [key: retry] What retry policy?\n  - decided: none\n",
        encoding="utf-8",
    )
    _ship_then_revise(repo, monkeypatch, plan)
    decided = plan.read_text(encoding="utf-8").replace("decided: none", "decided: exponential")
    plan.write_text(decided, encoding="utf-8")
    real = ship_plan.open_decisions.take_decisions

    def _then_edit(*args):
        result = real(*args)
        plan.write_text(decided + "\n<!-- a later edit -->\n", encoding="utf-8")
        return result

    monkeypatch.setattr(ship_plan.open_decisions, "take_decisions", _then_edit)
    _stub_gh(monkeypatch)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (_shipped_branch(), ""))
    second = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch))

    assert second.passed is True, second.reason
    draft_orig = ledger.unit_dir(repo, plan.stem, ship_plan.STAGE_NAME) / "draft.orig.md"
    assert draft_orig.read_text(encoding="utf-8") == decided
    hdir = plan_history.history_dir(repo, plan.stem)
    records = [json.loads(line) for line in (hdir / plan_history.INDEX).read_text(encoding="utf-8").splitlines()]
    taken = [r for r in records if r["event"] == "ship-plan-decisions"]
    assert (hdir / taken[-1]["file"]).read_text(encoding="utf-8") == decided


def test_a_decision_resume_on_a_crlf_plan_takes_the_decision_and_keeps_crlf(repo, monkeypatch):
    """A plan saved with CRLF line endings: the resume must read the
    operator's decision, not an edit outside the decision section, and the
    shipped revision must keep CRLF rather than turn every line into LF."""
    _git(repo, "config", "core.autocrlf", "false")
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    lf = _plan_text() + "\n## Open decisions (human)\n\n- [key: retry] What retry policy?\n  - decided: none\n"
    plan.write_bytes(lf.replace("\n", "\r\n").encode())
    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch))
    assert first.passed is True
    wt_path = Path(first.worktree_path)
    wt_doc = wt_path / "docs" / "plans" / plan.name
    wt_doc.write_bytes(wt_doc.read_bytes().replace(b"# Plan 9", b"<!-- fix-role revision -->\r\n\r\n# Plan 9"))
    _git(wt_path, "add", f"docs/plans/{plan.name}")
    _git(wt_path, "commit", "-m", "docs: address review findings (cycle 1)")
    plan.write_bytes(plan.read_bytes().replace(b"decided: none", b"decided: exponential"))

    second = _resume(repo, monkeypatch, plan)

    assert second.passed is True, second.reason
    shipped = plan.read_bytes()
    assert b"<!-- fix-role revision -->" in shipped
    assert b"decided: exponential" in shipped
    assert shipped.count(b"\n") == shipped.count(b"\r\n")


def test_a_decision_resume_on_an_lf_plan_writes_no_cr(repo, monkeypatch):
    _git(repo, "config", "core.autocrlf", "false")
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan.write_text(
        _plan_text() + "\n## Open decisions (human)\n\n- [key: retry] What retry policy?\n  - decided: none\n",
        encoding="utf-8",
    )
    _ship_then_revise(repo, monkeypatch, plan)
    plan.write_text(plan.read_text(encoding="utf-8").replace("decided: none", "decided: exponential"), encoding="utf-8")

    second = _resume(repo, monkeypatch, plan)

    assert second.passed is True, second.reason
    assert b"\r" not in plan.read_bytes()


def test_a_resume_takes_the_operators_decision_into_the_shipped_revision(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan.write_text(
        _plan_text() + "\n## Open decisions (human)\n\n- [key: retry] What retry policy?\n  - decided: none\n",
        encoding="utf-8",
    )
    _ship_then_revise(repo, monkeypatch, plan)
    plan.write_text(plan.read_text(encoding="utf-8").replace("decided: none", "decided: exponential"), encoding="utf-8")

    second = _resume(repo, monkeypatch, plan)

    assert second.passed is True
    assert second.merged is True
    shipped = plan.read_text(encoding="utf-8")
    assert "<!-- fix-role revision -->" in shipped  # the branch's revision, not the operator's text
    assert "decided: exponential" in shipped
    assert "decided: none" not in shipped
    assert "retry" in second.baseline_note


def test_the_refusal_holds_when_only_the_ship_branch_survives(repo, monkeypatch):
    """The check must key on the same fact the seed step decides on
    (`worktree_commits_ahead`, non-empty because the branch carries a
    fix-role revision), not on ship-worktree DIRECTORY presence -- a
    worktree torn down between runs, with the recorded ship branch
    surviving on its own, must not skip the check that keeps the
    operator's edit from being overwritten."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is True
    wt_path = Path(first.worktree_path)
    wt_doc = wt_path / "docs" / "plans" / "09-sample.md"

    # A fix-role cycle commits a revision inside the worktree.
    fixed_text = wt_doc.read_text(encoding="utf-8") + "\n<!-- fix-role revision -->\n"
    wt_doc.write_text(fixed_text, encoding="utf-8")
    _git(wt_path, "add", "docs/plans/09-sample.md")
    _git(wt_path, "commit", "-m", "docs: address review findings (cycle 1)")

    # The worktree directory AND the scaffold branch it stood on are both
    # gone -- the state `_teardown_ship_worktree()` itself leaves behind,
    # and the only one a plain resume can proceed from: a scaffold branch
    # surviving with no directory is a refusal naming it, pinned by its own
    # test below. The recorded ship branch survives on its own, which is
    # the state this test is about.
    import shutil as _shutil

    _shutil.rmtree(wt_path)
    subprocess.run(["git", "worktree", "prune"], cwd=repo, check=True, capture_output=True)
    _git(repo, "branch", "-D", ship_plan.worktree.run_branch_name(
        plan.stem, segment=ship_plan.worktree.RunSegment.SHIP,
    ))
    assert first.branch in _all_local_branches(repo)

    # The operator, meanwhile, edits their own copy -- not a decision.
    stale_text = plan.read_text(encoding="utf-8") + "\n<!-- operator's own stale edit -->\n"
    plan.write_text(stale_text, encoding="utf-8")

    second = _resume(repo, monkeypatch, plan)

    assert second.passed is False
    assert "only `decided:`" in second.reason
    assert plan.read_text(encoding="utf-8") == stale_text
    assert fixed_text not in plan.read_text(encoding="utf-8")


def test_an_untouched_resume_takes_nothing_from_the_operators_copy(repo, monkeypatch):
    """Negative: [key: resume-state-basis]'s own point is that this rule
    must not stop the ORDINARY resume -- a fix-role cycle landing in the
    worktree always shows the operator's copy differing from the branch,
    so a rule keyed on that alone would refuse every resume. The check
    compares the operator's copy with the run's baseline instead, and it
    is untouched here."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is True
    assert first.baseline_note is None

    _stub_gh(monkeypatch)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (_shipped_branch(), ""))
    second = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))
    assert second.passed is True
    assert second.baseline_note is None


def test_a_seed_copy_that_cannot_be_written_fails_the_run_rather_than_raising(repo, monkeypatch):
    """`run_ship_plan()`'s own contract is to always RETURN a
    `ShipPlanResult`, never raise -- so the seed copy, which writes into a
    tree whose document can be read-only, reports the failure the way
    every other read here does rather than becoming a traceback with no
    `render()`."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    real_write = Path.write_bytes

    def _write(self, data):
        if ".worktrees" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", _write)
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is False
    assert "could not seed the ship set" in result.reason
    assert result.worktree_path is not None  # the tree it left behind is still named


def test_a_baseline_capture_that_cannot_be_written_costs_the_check_not_the_run(repo, monkeypatch):
    """The other half: the baseline feeds only a resume's check of the
    operator's copy, so a `.reasona/` that cannot be written (a read-only
    source tree, a full disk) skips the capture and ships anyway -- the
    opposite disposition to the seed copy above, for the opposite reason."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    real_copy = ship_plan.shutil.copy
    real_write = Path.write_bytes

    def _copy(src, dst, *a, **kw):
        if Path(dst).name == "draft.orig.md":
            raise PermissionError(13, "Permission denied", str(dst))
        return real_copy(src, dst, *a, **kw)

    def _write(self, data):
        if self.name == "draft.orig.md":
            raise PermissionError(13, "Permission denied", str(self))
        return real_write(self, data)

    monkeypatch.setattr(ship_plan.shutil, "copy", _copy)
    monkeypatch.setattr(Path, "write_bytes", _write)
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True
    assert result.baseline_note is None
    draft_orig = ledger.unit_dir(repo, plan.stem, ship_plan.STAGE_NAME) / "draft.orig.md"
    assert not draft_orig.exists()


def test_an_unreadable_commits_read_refuses_to_seed_rather_than_overwriting(repo, monkeypatch):
    """`_commits_touching()` reads a FAILED `git log` as an empty commit
    list -- safe for classifying a state, unsafe for the guard that decides
    whether to overwrite the worktree's copy, where it would seed the
    operator's older bytes over a revision the branch already carries. The
    seed site reads the exit code for exactly that reason."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    monkeypatch.setattr(ship_plan, "_commits_touching_read", lambda *a, **k: (124, []))
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is False
    assert "refusing to seed" in result.reason


def test_baseline_resets_after_a_merge_so_the_next_ship_does_not_refuse_falsely(repo, monkeypatch):
    """The MERGED path's own half of the reset: the baseline `draft.orig.md`
    is dropped alongside that path's `ledger.clear()`, or a document shipped
    a second time compares the operator's untouched copy against a STALE
    baseline left over from before the FIRST run ever started, and refuses
    over an edit the operator never made. `--restart`'s own half of the
    same reset is pinned by the test below."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))
    assert first.passed is True
    assert first.merged is True

    # Ship the document a second time, with a real edit -- state `update`.
    plan.write_text(plan.read_text(encoding="utf-8") + "\n<!-- a second, real revision -->\n", encoding="utf-8")
    _stub_gh(monkeypatch)
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert second.passed is True
    assert second.baseline_note is None  # nothing stale to warn about yet

    # A plain re-run, with the operator's copy untouched since the run above.
    _stub_gh(monkeypatch)
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (second.branch, ""))
    third = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert third.passed is True
    assert third.baseline_note is None


def test_restart_resets_the_baseline_so_the_next_resume_does_not_refuse_falsely(repo, monkeypatch):
    """`--restart`'s own half of the same reset. Without the unlink beside
    its `ledger.clear()`, the baseline from before the restart outlives it,
    and the very next resume compares the operator's untouched copy against
    a run this restart discarded -- refusing over an edit they never made,
    on the one flag whose whole point is starting over."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    draft_orig = ledger.unit_dir(repo, plan.stem, ship_plan.STAGE_NAME) / "draft.orig.md"

    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is True
    assert draft_orig.read_text(encoding="utf-8") == plan.read_text(encoding="utf-8")

    # The operator revises their own copy, then restarts.
    revised = plan.read_text(encoding="utf-8") + "\n<!-- the operator's own revision -->\n"
    plan.write_text(revised, encoding="utf-8")

    # Nothing on GitHub is touched by `--restart`, so the PR the first run
    # opened is found again and taken over rather than collided with.
    _stub_gh(monkeypatch, duplicate=(101, first.pr_url))
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (first.branch, ""))
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert second.passed is True
    assert second.baseline_note is None
    # Re-taken from the operator's CURRENT copy, not left at the pre-restart bytes.
    assert draft_orig.read_text(encoding="utf-8") == revised

    # And the ordinary resume after it stays quiet, on a copy untouched since.
    _stub_gh(monkeypatch, duplicate=(101, first.pr_url))
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (second.branch, ""))
    third = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert third.passed is True
    assert third.baseline_note is None


def test_post_commit_scope_check_reads_the_worktree_not_repo_root(repo, monkeypatch):
    """The post-commit scope check moved into the ship worktree -- a stray
    non-markdown file planted there after the commit is caught."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    wt_path = ship_plan.worktree.run_worktree_path(repo, plan_name, segment=ship_plan.worktree.RunSegment.SHIP)

    orig_stage_commit = ship_plan._stage_and_commit

    def _stage_commit(workdir, rel_path, subject):
        outcome = orig_stage_commit(workdir, rel_path, subject)
        (Path(workdir) / "stray.txt").write_text("stray\n", encoding="utf-8")
        return outcome

    monkeypatch.setattr(ship_plan, "_stage_and_commit", _stage_commit)
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is False
    assert "scope guard after commit" in result.reason
    assert (wt_path / "stray.txt").is_file()


def test_post_commit_scope_check_does_not_read_repo_root(repo, monkeypatch):
    """Mirror negative: the same stray file, planted in `repo_root` instead
    of the worktree, is NOT caught by the post-commit check -- that is the
    START-UP check's own tree, already past by the time this runs."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    orig_stage_commit = ship_plan._stage_and_commit

    def _stage_commit(workdir, rel_path, subject):
        outcome = orig_stage_commit(workdir, rel_path, subject)
        (repo / "stray.txt").write_text("stray\n", encoding="utf-8")
        return outcome

    monkeypatch.setattr(ship_plan, "_stage_and_commit", _stage_commit)
    _stub_gh(monkeypatch)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )

    assert result.passed is True


def test_teardown_ship_worktree_removes_worktree_and_both_branches(repo):
    """`--restart`'s own primitive: the worktree, its own renamed branch
    (`_create_branch()`'s -- what the driver actually stands on), and the
    `RunSegment.SHIP` scaffold branch it was created on are all gone
    afterwards."""
    plan_name = "09-sample"
    wt_path, scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    ship_plan._create_branch(wt_path, "issue/101-sample")

    ok, reason = ship_plan._teardown_ship_worktree(repo, plan_name)

    assert (ok, reason) == (True, "")
    assert not wt_path.is_dir()
    branches = _all_local_branches(repo)
    assert scaffold_branch not in branches
    assert "issue/101-sample" not in branches


def test_teardown_ship_worktree_clears_a_leftover_branch_with_no_directory(repo):
    """A worktree directory removed BY HAND still leaves the scaffold
    branch behind -- `remove_run_worktree()` returns early when the path is
    not a directory and never reaches its own `git branch -D`. Without this
    driver's own unconditional-by-name deletion, `git worktree add -b
    <branch>` fails outright on a branch that already exists, so every
    later run (this teardown's own caller included) would fail at
    `ensure_run_worktree()` forever."""
    plan_name = "09-sample"
    wt_path, scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    import shutil as _shutil

    _shutil.rmtree(wt_path)
    subprocess.run(["git", "worktree", "prune"], cwd=repo, check=True, capture_output=True)

    ok, reason = ship_plan._teardown_ship_worktree(repo, plan_name)

    assert (ok, reason) == (True, "")
    assert scaffold_branch not in _all_local_branches(repo)
    # And the run this teardown exists for can now create its own fresh
    # worktree where the old one used to be.
    ship_plan.worktree.ensure_run_worktree(repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP)


def test_teardown_ship_worktree_clears_the_recorded_branch_on_a_detached_head(repo):
    """The read-back branch is one candidate among three, not the only one:
    a worktree on a detached `HEAD` reads back nothing deletable, and the
    recorded ship branch would otherwise survive the teardown that promises
    to clear what a fresh run would collide with."""
    plan_name = "09-sample"
    wt_path, scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    ship_plan._create_branch(wt_path, "issue/101-sample")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": "issue/101-sample"})
    _git(wt_path, "checkout", "--detach")

    ok, reason = ship_plan._teardown_ship_worktree(repo, plan_name)

    assert (ok, reason) == (True, "")
    branches = _all_local_branches(repo)
    assert scaffold_branch not in branches
    assert "issue/101-sample" not in branches


def test_teardown_ship_worktree_clears_the_real_ship_branch_with_no_directory(repo):
    """The scaffold branch is never what a run actually stood on -- the
    ledger's own `ship_branch` (a taken-over PR's head, or the working name)
    is. When the worktree directory is gone by hand, there is no `HEAD` to
    read it from, so without a ledger-derived fallback this branch survives
    teardown, `--restart` builds on top of it, and a diverged remote refuses
    the take-over `_take_over_branch()` would otherwise perform cleanly."""
    plan_name = "09-sample"
    wt_path, scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    ship_plan._create_branch(wt_path, "issue/101-sample")
    ledger.save_progress(repo, plan_name, ship_plan.STAGE_NAME, {"ship_branch": "issue/101-sample"})

    import shutil as _shutil

    _shutil.rmtree(wt_path)
    subprocess.run(["git", "worktree", "prune"], cwd=repo, check=True, capture_output=True)

    ok, reason = ship_plan._teardown_ship_worktree(repo, plan_name)

    assert (ok, reason) == (True, "")
    branches = _all_local_branches(repo)
    assert scaffold_branch not in branches
    assert "issue/101-sample" not in branches


def test_teardown_that_cannot_remove_the_worktree_fails_closed(repo, monkeypatch):
    """The other half of the teardown: a worktree still standing after the
    removal attempt (busy, locked, held by another process) ends the run
    rather than resuming into a tree whose `HEAD` this run never chose.
    `refine-plan`'s own `clear_run()` warns and reuses instead, which is safe
    for a document revision and is not safe for something that pushes."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    wt_path, _scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    # The removal that does not take, at the seam every other test here
    # already uses -- no production hook of its own.
    monkeypatch.setattr(ship_plan.worktree, "remove_run_worktree", lambda *a, **k: None)

    ok, reason = ship_plan._teardown_ship_worktree(repo, plan_name)

    assert ok is False
    assert str(wt_path) in reason
    assert "refusing to resume" in reason  # an explanation, not a bare path
    assert wt_path.is_dir()  # left exactly as it was, never half-cleared

    # And the flag itself, end to end: the run stops there, naming the path,
    # with nothing on GitHub reached.
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, restart=True, resolved=_resolved(monkeypatch),
    )

    assert result.passed is False
    assert str(wt_path) in result.reason
    assert calls == []


def test_a_leftover_scaffold_branch_without_restart_names_it_in_the_failure(repo, monkeypatch):
    """An operator who reaches `ensure_run_worktree()`'s `RuntimeError`
    without `--restart` is told which ref is in the way, not only that
    `git worktree add` failed -- the underlying git error already names it,
    and this driver's own failure reason must not swallow that text."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    wt_path, scaffold_branch = ship_plan.worktree.ensure_run_worktree(
        repo, plan_name, base="origin/main", segment=ship_plan.worktree.RunSegment.SHIP,
    )
    import shutil as _shutil

    _shutil.rmtree(wt_path)
    subprocess.run(["git", "worktree", "prune"], cwd=repo, check=True, capture_output=True)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert scaffold_branch in result.reason


def test_restart_tears_down_an_existing_ship_worktree(repo, monkeypatch):
    """The end-to-end path: `--restart` on a plan with a ship worktree
    already standing does not fail at `ensure_run_worktree()` -- which it
    would if the teardown above had left the scaffold branch behind -- and
    proceeds to ship normally."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    _stub_gh(monkeypatch)
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is True
    wt_path = Path(first.worktree_path)
    assert wt_path.is_dir()

    # Nothing on GitHub is touched by `--restart`: the issue and PR the
    # first run opened are still there, so a real duplicate check would
    # find them again -- this resumed run takes that same PR's head over
    # (re-fetching it, since teardown dropped the LOCAL branch) rather than
    # pushing a second, colliding branch of the identical name.
    _stub_gh(monkeypatch, duplicate=(101, first.pr_url))
    monkeypatch.setattr(ship_plan, "_pr_head_branch", lambda w, url: (first.branch, ""))
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert second.passed is True
    assert second.worktree_path is not None
    assert Path(second.worktree_path).is_dir()
    assert second.pr_url == "https://github.com/o/r/pull/5"
    assert second.branch == first.branch
    assert second.branch_created is False


def test_restart_from_a_pre_issue_interruption_discards_the_old_commit(repo, monkeypatch):
    """`--restart`'s own first named interrupted state: interrupted before
    the issue exists, an unpushed local branch (the `WORKING_BRANCH_PREFIX`
    working name) sits behind with the document's own commit on it. The
    restarted run starts from a worktree cut fresh from `origin/<base>`,
    carrying none of the old run's commits."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(gh_pr, "create_issue", lambda *a, **k: (None, "gh issue create failed: network"))
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is False
    assert first.issue_num is None
    working_branch = f"{ship_plan.WORKING_BRANCH_PREFIX}{plan_name}"
    assert first.branch == working_branch
    old_commit = subprocess.run(
        ["git", "rev-parse", working_branch], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()

    # A trivial edit guarantees the restarted run's own commit is never
    # content-identical to the discarded one -- without this, landing
    # inside the same wall-clock second can produce the SAME commit (same
    # tree, same parent, same author/committer timestamp), which this
    # test's own "carries none of the old commits" assertion cannot then
    # tell apart from a genuine carry-over.
    plan.write_text(plan.read_text(encoding="utf-8") + "\n<!-- restarted run -->\n", encoding="utf-8")

    second_calls: list[str] = []
    _stub_gh(monkeypatch, calls=second_calls)
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert second.passed is True
    assert working_branch not in _all_local_branches(repo)  # the old local branch is gone
    log = subprocess.run(
        ["git", "log", "--format=%H", f"origin/main..{second.branch}"],
        cwd=Path(second.worktree_path), check=True, capture_output=True, text=True,
    ).stdout
    assert old_commit not in log.split()


def test_restart_interrupted_between_push_and_create_pr_reaches_the_push_refusal(repo, monkeypatch):
    """`--restart`'s own third named interrupted state: an earlier run
    pushed its branch to `origin` but was interrupted before `create_pr()`
    ran. The teardown leaves neither the worktree nor the local branch
    behind, and the restarted run -- landing on the identical branch name,
    since the same issue title resolves the same way -- reaches the push
    refusal PR 3 defines rather than silently overwriting what `origin`
    already holds; nothing on GitHub is mutated by this driver's own
    action."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls, pr=(None, "interrupted before create_pr"))
    first = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, resolved=_resolved(monkeypatch),
    )
    assert first.passed is False
    branch_name = first.branch
    assert branch_name is not None
    # The interrupted run's own push landed for real, on the bare origin.
    origin_head = subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch_name}"], cwd=repo.parent / "origin.git",
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert origin_head

    # A trivial edit between the two runs guarantees the two commits are
    # never content-identical -- without this, a restart landing inside the
    # same wall-clock second as the interrupted run can produce the SAME
    # commit (same tree, same parent, same author/committer timestamp),
    # which `git push` reports as an "up to date" no-op rather than the
    # rejection this test exists to pin.
    plan.write_text(plan.read_text(encoding="utf-8") + "\n<!-- restarted run -->\n", encoding="utf-8")

    second_calls: list[str] = []
    _stub_gh(monkeypatch, calls=second_calls)
    second = ship_plan.run_ship_plan(
        plan_file=str(plan), workdir=repo, merge=False, restart=True, resolved=_resolved(monkeypatch),
    )

    assert second.passed is False
    assert branch_name in second.reason  # the orphaned-branch diagnosis names it
    assert "create_pr" not in second_calls
    assert second.worktree_path is not None  # kept: this run did not merge either


def test_an_update_names_the_sections_it_revised_in_the_squash_body(repo, monkeypatch):
    """`731301d` and `95c24f8` shipped the same document four minutes apart
    with byte-identical commit messages -- subject from the H1 and the
    state, body from the manifest, neither of which a revision changes.
    The first wrote 526 lines and the second reworked one section, and
    `git log --oneline` shows one line twice. An update now says which
    sections it touched."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    # The document is already shipped -- tracked on the base branch. Editing
    # it now is what makes the next ship an `update` rather than an author.
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample plan title PRD author")
    _git(repo, "push", "-q", "origin", "main")
    plan.write_text(
        plan.read_text(encoding="utf-8").replace("- [ ] do the thing", "- [ ] do the thing\n- [ ] and another", 1),
        encoding="utf-8",
    )

    bodies: list[str] = []

    def _build_squash_message(*, unit_type, title, body_lines=None, fallback=None, plan_name=None, style=None):
        bodies.append("\n".join(body_lines or []))
        return SquashMessage(title="docs: sample plan title PRD update", body=""), "ok"

    _stub_gh(monkeypatch)
    monkeypatch.setattr(final_phase, "build_squash_message", _build_squash_message)
    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True, result.reason
    assert bodies, "the ship built no squash body"
    assert "Revised:" in bodies[0]


def test_a_new_document_gets_no_revised_line(repo, monkeypatch):
    """Negative case: on a document being authored, the whole content IS
    the revision, so naming sections would list every heading and say
    nothing. Only `DocState.UPDATE` earns the line."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    bodies: list[str] = []

    def _build_squash_message(*, unit_type, title, body_lines=None, fallback=None, plan_name=None, style=None):
        bodies.append("\n".join(body_lines or []))
        return SquashMessage(title="docs: sample plan title PRD author", body=""), "ok"

    _stub_gh(monkeypatch)
    monkeypatch.setattr(final_phase, "build_squash_message", _build_squash_message)
    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert bodies and "Revised:" not in bodies[0]
    assert "PR 1" not in bodies[0]


def test_revised_lines_reads_a_document_that_is_not_utf8(repo):
    """`_revised_lines()` never raises: a Latin-1 byte in the diff
    (`0xa0`) is no reason to lose the lines it changed."""
    doc = repo / "doc.md"
    doc.write_bytes(b"# Title\nold\n")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-m", "add doc")
    _git(repo, "branch", "base")
    doc.write_bytes(b"# Title\ncaf\xa0e\n")
    _git(repo, "commit", "-am", "edit doc")

    assert ship_plan._revised_lines(repo, "base", "doc.md") == {2}


# --- what the base did to this document while the operator was editing -------

def _plan_on_origin(repo: Path, body: str) -> str:
    """A plan file committed and pushed, as every re-ship starts from."""
    path = repo / "docs" / "plans" / "56-sample.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    _git(repo, "add", str(path))
    _git(repo, "commit", "-m", "docs: plan")
    _git(repo, "push", "origin", "main")
    return "docs/plans/56-sample.md"


def _origin_revises(repo: Path, path: str, body: str) -> None:
    """origin/main gains a revision this checkout does not have -- what a PR
    unit whose manifest carries the plan file does as it ships."""
    (repo / path).write_text(body, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-m", "docs: revised by a unit")
    _git(repo, "push", "origin", "main")
    _git(repo, "reset", "--hard", "HEAD~1")


_ORIGINAL = "# Plan\n\n## A\nalpha\n\n## B\nbeta\n"


def _divergence(repo, path, base="origin/main"):
    return ship_plan._base_divergence(repo, base=base, ship_set_path=path, ref="HEAD")


def test_a_plan_the_base_revised_since_this_checkout_is_a_divergence(repo):
    """Measured on target-repo plan 56. The operator edited the
    plan without pulling; meanwhile PR-2, whose manifest carries the plan
    file, shipped a revision of it. This driver copies the operator's
    WORKING TREE file into a worktree cut from the base, so that edit went
    up whole and reverted the revision -- 139 lines added by the unit, 1
    surviving. `git log` shows nothing: the unit's commit is still an
    ancestor, so the revert lives only inside the file."""
    path = _plan_on_origin(repo, _ORIGINAL)
    _origin_revises(repo, path, "# Plan\n\n## A\nalpha\n\n## B\nbeta revised by the unit\n")

    d = _divergence(repo, path)
    assert d is not None and d.added is False


def test_a_plan_the_base_added_independently_is_a_divergence_of_its_own(repo):
    """The other shape, and it is not the same question: there is no
    version both copies descend from, so no three-way merge is even
    defined. Somebody authored this plan while the operator was authoring
    theirs."""
    path = "docs/plans/56-sample.md"
    (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("# Plan\n\ntheirs\n", encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-m", "docs: theirs")
    _git(repo, "push", "origin", "main")
    _git(repo, "reset", "--hard", "HEAD~1")  # takes the file with it
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("# Plan\n\nmine\n", encoding="utf-8")

    d = _divergence(repo, path)
    assert d is not None and d.added is True


def test_an_edit_committed_on_top_of_a_current_base_is_no_divergence(repo):
    """The false positive this must not have. An operator who COMMITS the
    edit has a HEAD blob that differs from the base's by definition --
    comparing those alone would flag every such ship. The question asked
    is narrower: did the BASE change this file since the two diverged."""
    path = _plan_on_origin(repo, _ORIGINAL)
    (repo / path).write_text(_ORIGINAL + "\nmy committed edit\n", encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-m", "docs: my edit")

    assert _divergence(repo, path) is None


def test_a_checkout_behind_on_other_files_is_no_divergence(repo):
    """Being behind is not the question -- being behind ON THIS DOCUMENT
    is. Otherwise every ship would wait on a pull it does not need."""
    path = _plan_on_origin(repo, _ORIGINAL)
    (repo / "other.txt").write_text("moved on\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "chore: unrelated")
    _git(repo, "push", "origin", "main")
    _git(repo, "reset", "--hard", "HEAD~1")

    assert _divergence(repo, path) is None


def test_a_plan_not_yet_on_the_base_is_no_divergence(repo):
    """A first ship: the base has no version of this file, so there is
    nothing the operator's copy could replace."""
    path = "docs/plans/56-sample.md"
    (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("# Plan\n\nbrand new\n", encoding="utf-8")

    assert _divergence(repo, path) is None


def test_a_current_checkout_is_no_divergence(repo):
    path = _plan_on_origin(repo, _ORIGINAL)
    (repo / path).write_text(_ORIGINAL + "\nmy edit\n", encoding="utf-8")

    assert _divergence(repo, path) is None


def test_an_unreadable_base_is_not_read_as_a_divergence(repo):
    """`origin/nope` resolves to nothing, so the question cannot be asked.
    Silence rather than a false alarm -- the default
    `plan_upstream_warning()` already takes."""
    path = _plan_on_origin(repo, _ORIGINAL)

    assert _divergence(repo, path, base="origin/nope") is None


# --- absorbing what the base revised, rather than refusing it ----------------

def test_a_revision_that_touches_other_sections_is_absorbed(repo):
    """The common shape, and why refusing it would be wrong: a unit
    revised section B, the operator edited section A, and both belong in
    what ships. A three-way merge is well defined here -- the two copies
    share an ancestor -- so this is the merge the operator would otherwise
    be told to perform by hand, performed against the base's own copy."""
    path = _plan_on_origin(repo, _ORIGINAL)
    _origin_revises(repo, path, "# Plan\n\n## A\nalpha\n\n## B\nbeta revised by the unit\n")
    (repo / path).write_text("# Plan\n\n## A\nalpha edited by me\n\n## B\nbeta\n", encoding="utf-8")

    merged, detail = ship_plan._absorb_base_revision(
        repo, ours=(repo / path).read_bytes(), divergence=_divergence(repo, path), base="origin/main",
        ship_set_path=path,
    )

    assert merged is not None, detail
    text = merged.decode()
    assert "alpha edited by me" in text, "the operator's own edit must survive"
    assert "beta revised by the unit" in text, "the revision on the base must be absorbed"
    assert "<<<<" not in text


def test_a_crlf_copy_absorbs_a_revision_of_lf_blobs_in_crlf(repo):
    """Under `core.autocrlf` or `eol=crlf` the operator's copy is CRLF
    while the blobs are LF; every line differed, so every revision on the
    base was refused as a conflict."""
    path = _plan_on_origin(repo, _ORIGINAL)
    _origin_revises(repo, path, "# Plan\n\n## A\nalpha\n\n## B\nbeta revised by the unit\n")
    (repo / path).write_bytes(b"# Plan\r\n\r\n## A\r\nalpha edited by me\r\n\r\n## B\r\nbeta\r\n")

    merged, detail = ship_plan._absorb_base_revision(
        repo, ours=(repo / path).read_bytes(), divergence=_divergence(repo, path), base="origin/main",
        ship_set_path=path,
    )

    assert merged == b"# Plan\r\n\r\n## A\r\nalpha edited by me\r\n\r\n## B\r\nbeta revised by the unit\r\n", detail


def test_a_revision_that_collides_with_the_edit_is_refused(repo):
    """The line the absorption stops at. Both copies rewrote the same
    place, so no merge can say which is meant -- and this driver ships the
    result without the operator reading it first, which makes guessing the
    wrong trade."""
    path = _plan_on_origin(repo, _ORIGINAL)
    _origin_revises(repo, path, "# Plan\n\n## A\nalpha per the unit\n\n## B\nbeta\n")
    (repo / path).write_text("# Plan\n\n## A\nalpha per me\n\n## B\nbeta\n", encoding="utf-8")

    merged, detail = ship_plan._absorb_base_revision(
        repo, ours=(repo / path).read_bytes(), divergence=_divergence(repo, path), base="origin/main",
        ship_set_path=path,
    )

    assert merged is None
    assert path in detail
    assert "conflict" in detail


def test_an_absorbed_revision_is_reported(repo):
    """Silence would ship content the operator never wrote and never saw.
    The line says the document that moved and where it came from."""
    path = _plan_on_origin(repo, _ORIGINAL)
    _origin_revises(repo, path, "# Plan\n\n## A\nalpha\n\n## B\nbeta revised by the unit\n")
    (repo / path).write_text("# Plan\n\n## A\nalpha edited by me\n\n## B\nbeta\n", encoding="utf-8")

    _merged, detail = ship_plan._absorb_base_revision(
        repo, ours=(repo / path).read_bytes(), divergence=_divergence(repo, path), base="origin/main",
        ship_set_path=path,
    )

    assert path in detail and "origin/main" in detail


# --- decision drift (plan_history) -------------------------------------------

_CITED_DECIDED = (
    "\nRetries follow [key: retry].\n\n## Open decisions (human)\n\n"
    "- [key: retry] What retry policy?\n  - decided: none\n"
)


def test_a_merged_run_reports_citing_text_its_revision_changed(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan.write_text(_plan_text() + _CITED_DECIDED, encoding="utf-8")
    _, wt_path, _ = _ship_then_revise(repo, monkeypatch, plan)
    wt_doc = wt_path / "docs" / "plans" / plan.name
    wt_doc.write_text(wt_doc.read_text(encoding="utf-8").replace("follow [key: retry].", "follow [key: retry], twice."), encoding="utf-8")
    _git(wt_path, "commit", "-am", "docs: address review findings (cycle 2)")

    second = _resume(repo, monkeypatch, plan)

    assert second.merged is True
    assert list(second.decision_audit.drift.body) == ["retry"]
    assert "body citing a decision changed: [key: retry]" in second.render()


def test_a_decision_taken_on_resume_is_authorized_for_the_merged_audit(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan.write_text(_plan_text() + _CITED_DECIDED, encoding="utf-8")
    _ship_then_revise(repo, monkeypatch, plan)
    plan.write_text(plan.read_text(encoding="utf-8").replace("decided: none", "decided: exponential"), encoding="utf-8")

    second = _resume(repo, monkeypatch, plan)

    assert second.merged is True
    assert second.decision_audit.drift.clean
    assert "decided: exponential" in plan_history.authorized(repo, plan.stem)
