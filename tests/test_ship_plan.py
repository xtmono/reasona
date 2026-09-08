import ast
import inspect
import itertools
import subprocess
from pathlib import Path

import pytest

from reasona import final_phase, gh_pr, gh_review, ledger, plan_doc, run_artifacts, ship_plan
from reasona.gh_review import GhReviewResult
from reasona.model_config import ResolvedModel
from reasona.squash import SquashMessage

#: A stand-in dev model for `_build_fix_role_adapter()`'s own adapter --
#: the model is now a naming input (docs/plans/03-run-log-naming.md), so
#: `model=None` can no longer stand in for "the adapter ignores this
#: field" the way it did before this PR.
_MODEL = ResolvedModel(role="dev", adapter="claude", model="sonnet", effort="medium", source="default")

# --- fixtures & helpers -------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _rev(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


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
    (work / ".gitignore").write_text(".reasona/*\n!.reasona/reasona.yaml\n", encoding="utf-8")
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

    def _squash_merge(w, m):
        _record("squash_merge")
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
    # `gh pr view --json mergeCommit`, the same shape `_pr_head_branch()`
    # reads and stubbed for the same reason: no test may reach the network.
    monkeypatch.setattr(ship_plan, "_merge_commit_sha", lambda w, url: merge_sha)


def _resolved(monkeypatch):
    from reasona.model_config import ResolvedModel

    return {
        "dev": ResolvedModel(role="dev", adapter="claude", model="sonnet", effort="medium", source="default"),
    }


# --- NOT_ON_DOCUMENT_PATH / AST completeness ----------------------------------


_CROSS_MODULE_PREFIXES = ("ledger", "final_phase", "config_file", "ci_gate")


def _own_functions(module) -> set[str]:
    return {
        name for name, obj in vars(module).items()
        if inspect.isfunction(obj) and obj.__module__ == module.__name__
    }


def _primitives_called_by(func, *, own_functions: set[str]) -> set[str]:
    src = inspect.getsource(func)
    tree = ast.parse(src)
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Name) and f.id in own_functions:
            names.add(f.id)
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in _CROSS_MODULE_PREFIXES:
            names.add(f.attr)
    return names


def _leaf_names_called_by_ship_plan() -> set[str]:
    src = inspect.getsource(ship_plan)
    tree = ast.parse(src)
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Name):
            names.add(f.id)
        elif isinstance(f, ast.Attribute):
            names.add(f.attr)
    return names


def test_not_on_document_path_mapping_is_exhaustive():
    own_functions = _own_functions(gh_pr)
    primitives = _primitives_called_by(gh_pr.run_gh_pr, own_functions=own_functions)
    called_by_driver = _leaf_names_called_by_ship_plan()
    missing = [
        name for name in sorted(primitives)
        if name not in called_by_driver and name not in ship_plan.NOT_ON_DOCUMENT_PATH
    ]
    assert missing == [], (
        f"run_gh_pr() now calls {missing}, which ship_plan.py neither calls itself nor "
        "names in NOT_ON_DOCUMENT_PATH -- decide where it belongs."
    )


def test_not_on_document_path_entries_are_all_real_primitives():
    """The inverse direction: every mapping entry actually names something
    `run_gh_pr()` calls -- a stale entry (the primitive was renamed or
    removed) is exactly as misleading as a missing one."""
    own_functions = _own_functions(gh_pr)
    primitives = _primitives_called_by(gh_pr.run_gh_pr, own_functions=own_functions)
    stale = [name for name in ship_plan.NOT_ON_DOCUMENT_PATH if name not in primitives]
    assert stale == []


def _gh_review_backlog_only_prompt_prefix() -> str:
    """The literal string `gh_review.run_gh_review()` builds its BACKLOG-ONLY
    cycle prompt from, read straight out of its own source via `ast` rather
    than duplicated by hand -- the one `prompt = (...)` assignment in that
    function whose value is string concatenation."""
    src = inspect.getsource(gh_review.run_gh_review)
    tree = ast.parse(src)
    for node in ast.walk(tree):
        is_prompt_assign = isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "prompt" for target in node.targets
        )
        if not is_prompt_assign:
            continue
        value = node.value
        if isinstance(value, ast.BinOp) and isinstance(value.left, ast.Constant) and isinstance(value.left.value, str):
            return value.left.value
    raise AssertionError("run_gh_review() no longer builds a concatenated `prompt` string -- update this test")


def test_backlog_only_prompt_prefix_pinned_to_gh_review_source():
    """`ship_plan._BACKLOG_ONLY_PROMPT_PREFIX` recognizes a BACKLOG-ONLY
    cycle purely by matching `gh_review.py`'s own prompt wording verbatim
    (see that constant's own docstring) -- there is no shared constant or
    flag between the two modules. This pins the coupling: if `gh_review.py`
    ever rewords its opening sentence, this test fails at the source of the
    change instead of the adapter silently misclassifying every
    BACKLOG-ONLY cycle as actionable and halting on "changed nothing"."""
    assert _gh_review_backlog_only_prompt_prefix().startswith(ship_plan._BACKLOG_ONLY_PROMPT_PREFIX)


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
    assert result.restored_branch == "main"  # the terminal branch rule on a failure path


def test_merge_true_reaches_the_merge(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert calls[-1] == "squash_merge"


# --- merge-race retry -----------------------------------------------------------


def test_squash_merge_with_race_retry_succeeds_after_a_transient_race(monkeypatch):
    """A `gh pr merge` rejection that classifies as a race (GitHub's own
    required-check propagation lagging behind the rollup `run_gh_review()`
    already read as green -- `final_phase.is_merge_race_failure()`) is
    retried rather than failed outright. `final_phase.py`'s own PR-unit
    driver retries the identical text by re-entering its round loop;
    `run_ship_plan()` has no round loop of its own, so the retry lives in
    this helper instead."""
    attempts: list[int] = []

    def _squash_merge(workdir, msg):
        attempts.append(1)
        if len(attempts) < 2:
            return False, "Pull request #1 is not mergeable: the base branch policy prohibits the merge."
        return True, "squash-merged"

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)
    sleeps: list[float] = []
    merged, reason = ship_plan._squash_merge_with_race_retry(
        Path("/x"), SquashMessage(title="t", body=""), sleep_fn=sleeps.append,
    )
    assert (merged, reason) == (True, "squash-merged")
    assert len(attempts) == 2
    assert sleeps == [ship_plan._MERGE_RACE_RETRY_DELAY_SECONDS]


def test_squash_merge_with_race_retry_gives_up_after_the_attempt_cap(monkeypatch):
    """Bounded, not open-ended: the classifier is best-effort (`final_phase.
    is_merge_race_failure()`'s own docstring), so a misclassified permanent
    rejection must still fail within a few tries rather than retry
    forever."""
    attempts: list[int] = []

    def _squash_merge(workdir, msg):
        attempts.append(1)
        return False, "Pull request #1 is not mergeable: the base branch policy prohibits the merge."

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)
    merged, reason = ship_plan._squash_merge_with_race_retry(
        Path("/x"), SquashMessage(title="t", body=""), sleep_fn=lambda s: None,
    )
    assert merged is False
    assert len(attempts) == ship_plan._MERGE_RACE_RETRY_ATTEMPTS


def test_squash_merge_with_race_retry_does_not_retry_a_non_race_failure(monkeypatch):
    """A rejection outside the classifier's marker list (auth/permission,
    PR state) blocks immediately -- exactly as before this retry existed,
    never held for a race it never was."""
    attempts: list[int] = []

    def _squash_merge(workdir, msg):
        attempts.append(1)
        return False, "permission denied"

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge)
    merged, reason = ship_plan._squash_merge_with_race_retry(
        Path("/x"), SquashMessage(title="t", body=""), sleep_fn=lambda s: pytest.fail("must not retry"),
    )
    assert (merged, reason) == (False, "permission denied")
    assert len(attempts) == 1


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
    # An unrelated starting branch, like the ledger takeover's own: on `main`
    # the restored branch would equally be the base fallback, so the two
    # halves of the terminal rule would be indistinguishable here.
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
    # Restored to the branch it started on, since this is an open-PR success, not a merge.
    assert result.restored_branch == "feature/unrelated-dup"


def test_takeover_commit_reaches_the_prs_remote_head(repo, monkeypatch):
    """`final_phase.create_pr()` short-circuits to `known_pr_url`/`existing`
    without ever pushing once either is truthy -- exactly the takeover path
    below. The commit `_stage_and_commit()` makes on top of the taken-over
    branch must still reach origin on its own, or the PR's real remote head
    stays on whatever it was before this run."""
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


# --- terminal branch rule --------------------------------------------------------


def test_rejection_restores_starting_branch(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    # tracked, unchanged, no commit ahead -> nothing-to-ship
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: pre-existing")
    _git(repo, "push", "origin", "main")

    _git(repo, "checkout", "-b", "feature/unrelated")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is False
    assert "nothing to ship" in result.reason
    assert result.restored_branch == "feature/unrelated"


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
    assert result.restored_branch == "docs/scope-test"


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


def test_merge_success_ends_on_base(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _git(repo, "checkout", "-b", "feature/unrelated-start")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert result.restored_branch == "main"
    assert result.restore_rule == "merged"


# --- open-pr / merge gating ------------------------------------------------------


def test_no_merge_never_calls_the_up_to_date_gate_or_squash_message(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)

    def _fail_is_up_to_date(*a, **k):
        pytest.fail("must not check up-to-date without --merge")

    def _fail_build_squash(**k):
        pytest.fail("must not build a squash message without --merge")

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

    def _squash_merge_capture(workdir, msg):
        calls.append("squash_merge")
        captured["local_head"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=workdir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        origin = Path(workdir).parent / "origin.git"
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

    def _run_gh_review(**k):
        _commit_on_top(Path(k["workdir"]), "a fix the watch made but never pushed\n")
        return GhReviewResult(passed=True, reason="ci green (backlog cleanup push failed: no network)")

    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    captured: dict[str, str] = {}

    def _squash_merge_capture(workdir, msg):
        captured["local_head"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=workdir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        origin = Path(workdir).parent / "origin.git"
        captured["remote_head"] = subprocess.run(
            ["git", "rev-parse", f"refs/heads/{_shipped_branch()}"], cwd=origin, check=True, capture_output=True, text=True,
        ).stdout.strip()
        return True, "squash-merged"

    monkeypatch.setattr(final_phase, "squash_merge", _squash_merge_capture)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert captured["remote_head"] == captured["local_head"]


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
    ship_plan._dispatch_doc_fix(workdir=repo, prompt="do it", model=model, group=group)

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

    def _dispatch_fn(*, workdir, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: something\n", encoding="utf-8")
        sibling.write_text("rewritten by the dispatch\n", encoding="utf-8")  # writes outside the ship-set
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, dispatch_fn=_dispatch_fn,
    )

    head_before = ship_plan._head_sha(repo)
    with pytest.raises(ship_plan.FixHalted, match="outside the ship-set"):
        adapter(
            workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )
    assert ship_plan._head_sha(repo) == head_before  # halted before the adapter's own commit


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

    def _dispatch_fn(*, workdir, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: something\n", encoding="utf-8")
        sibling.unlink()  # deletes a sibling draft outside the ship-set
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, dispatch_fn=_dispatch_fn,
    )

    head_before = ship_plan._head_sha(repo)
    with pytest.raises(ship_plan.FixHalted, match="outside the ship-set"):
        adapter(
            workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )
    assert ship_plan._head_sha(repo) == head_before  # halted before the adapter's own commit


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

    def _dispatch_fn(*, workdir, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("FIXED: closed a review finding\n", encoding="utf-8")
        (repo / plan_rel).write_text(_plan_text() + "\nAn extra sentence.\n", encoding="utf-8")
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, dispatch_fn=_dispatch_fn,
    )

    result = adapter(
        workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL,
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
        def _dispatch_fn(*, workdir, prompt, model, group):
            raw_output_path = group.out
            raw_output_path.parent.mkdir(parents=True, exist_ok=True)
            raw_output_path.write_text(marker, encoding="utf-8")
            (repo / plan_rel).write_text(_plan_text() + f"\n{marker}\n", encoding="utf-8")
            return object()

        return _dispatch_fn

    first_adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline,
        dispatch_fn=_make_dispatch_fn("first watch\n"), watch_pass=1,
    )
    first_result = first_adapter(
        workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL, rundir=rundir, cycle=1,
    )

    second_adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline,
        dispatch_fn=_make_dispatch_fn("second watch\n"), watch_pass=2,
    )
    second_result = second_adapter(
        workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL, rundir=rundir, cycle=1,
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

    def _dispatch_fn(*, workdir, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("DEFERRED: nothing fit at this risk\n", encoding="utf-8")
        return object()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, dispatch_fn=_dispatch_fn,
    )

    with pytest.raises(ship_plan.FixHalted, match="changed nothing"):
        adapter(
            workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL,
            rundir=repo / ".reasona" / "log" / "dev" / "sample" / "ship-plan", cycle=1,
        )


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

    def _dispatch_fn(*, workdir, prompt, model, group):
        return _Dispatch()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, dispatch_fn=_dispatch_fn,
    )

    with pytest.raises(ship_plan.FixHalted, match="no output"):
        adapter(
            workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL,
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

    def _dispatch_fn(*, workdir, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_output_path.write_text("stale output from an earlier cycle\n", encoding="utf-8")
        (repo / plan_rel).write_text(_plan_text() + "\nAn extra sentence.\n", encoding="utf-8")
        return _Dispatch()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(repo / plan_rel), ship_set=ship_set, baseline=baseline, dispatch_fn=_dispatch_fn,
    )

    with pytest.raises(ship_plan.FixHalted, match="dispatch failed"):
        adapter(
            workdir=repo, role="backend", title="t", prompt="fix it", model=_MODEL,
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
        role_run_fn(workdir=k["workdir"], role="backend", title="t", prompt="p", model=None, rundir=k["rundir"], cycle=1)
        pytest.fail("must not reach a push after the adapter halts")

    _stub_gh(monkeypatch, calls=calls)
    monkeypatch.setattr(gh_review, "run_gh_review", _run_gh_review)

    def _fake_adapter_build(*, plan_file, ship_set, baseline, dispatch_fn=None, watch_pass=1):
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
    out = subprocess.run(
        ["git", "branch", "--format=%(refname:short)"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    return sorted(line.strip() for line in out.splitlines() if line.strip())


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
    assert result.restored_branch == "feature/unrelated"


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
    assert first.restored_branch == "main"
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
    assert calls == []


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
    assert result.restored_branch == "main"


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


# --- the merge tail: SHA, cleanup warning, terminal branch -------------------------


def test_the_merge_sha_is_recorded_and_rendered_on_the_merged_path(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch, merge_sha="feedfacefeedfacefeedfacefeedfacefeedface")

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.merged is True
    assert result.merge_sha == "feedfacefeedfacefeedfacefeedfacefeedface"
    assert "feedfacefeedfacefeedfacefeedfacefeedface" in result.render()


def test_a_cleanup_failure_is_a_warning_and_not_a_failed_run(repo, monkeypatch):
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    _stub_gh(monkeypatch)
    real_run = ship_plan._shell.run

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["git", "pull", "-p"]:
            return 1, "", "fatal: Not possible to fast-forward, aborting"
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(ship_plan._shell, "run", _fake_run)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert result.base_synced is False
    assert "git pull --ff-only failed" in result.cleanup_warning


def test_a_merge_whose_cleanup_never_reached_base_reports_the_branch_it_stands_on(repo, monkeypatch):
    """The terminal branch rule reports the branch actually REACHED. A
    post-merge cleanup whose own `git checkout <base>` failed leaves the
    checkout on the ship branch, and the result has to say so rather than
    name a base branch the command never landed on."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    plan_name = plan.stem
    _stub_gh(monkeypatch)
    real_run = ship_plan._shell.run

    def _fake_run(cmd, workdir, **kw):
        if cmd == ["git", "checkout", "main"]:
            return 1, "", "error: Your local changes would be overwritten by checkout"
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(ship_plan._shell, "run", _fake_run)

    result = ship_plan.run_ship_plan(plan_file=str(plan), workdir=repo, resolved=_resolved(monkeypatch))

    assert result.passed is True
    assert result.merged is True
    assert result.restored_branch == _shipped_branch()
    assert result.restore_rule == "merged"
    assert "git checkout main failed" in result.cleanup_warning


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
        unit_type="docs", title="sample plan title", body_lines=["PR 1: Add a feature"],
    )
    assert built.body == "- PR 1: Add a feature"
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

    def _squash_merge(workdir, msg):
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

    Written as a LOWERED bound: the run's own `reasona.yaml` edit lands
    while `run_gh_review()` is running, and the gate must honour it."""
    _skip_lint(monkeypatch)
    plan = _write_plan(repo)
    cfg_dir = Path(repo) / ".reasona"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "reasona.yaml").write_text("ship_plan:\n  final_phase_rounds: 16\n", encoding="utf-8")

    calls: list[str] = []
    _stub_gh(monkeypatch, calls=calls)
    real_gh_review = ship_plan.gh_review.run_gh_review

    def _gh_review_then_lower(**kw):
        # The edit an operator makes while the watch is polling.
        (cfg_dir / "reasona.yaml").write_text(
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
    # legacy name, the checkout still standing on it, a PR already open.
    _git(repo, "checkout", "-b", legacy)
    _git(repo, "add", "docs/plans/09-sample.md")
    _git(repo, "commit", "-m", "docs: sample plan title PRD author")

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
    def _dispatch(*, workdir, prompt, model, group):
        raw_output_path = group.out
        raw_output_path.write_text("FIXED: nothing, actually\n", encoding="utf-8")
        return type("R", (), {"returncode": 0})()

    adapter = ship_plan._build_fix_role_adapter(
        plan_file=str(plan.relative_to(repo)), ship_set=ship_set,
        baseline=ship_plan._baseline_fingerprints(repo), watch_pass=1,
        dispatch_fn=_dispatch,
    )
    rundir = repo / ".reasona" / "run"
    rundir.mkdir(parents=True, exist_ok=True)

    try:
        adapter(
            workdir=repo, role="backend", title="t", prompt="CI is failing on check-branch-name",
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
