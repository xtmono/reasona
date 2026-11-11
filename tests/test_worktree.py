import re
import subprocess

import pytest

from reasona import worktree


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "a.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    return repo


def test_unit_worktree_path_is_namespaced_by_plan_then_stage(tmp_path):
    assert worktree.unit_worktree_path(tmp_path, "my-plan", "pr-3") == (
        tmp_path / ".worktrees" / "my-plan" / "pr-3"
    )


def test_unit_branch_name_is_namespaced_the_same_way():
    assert worktree.unit_branch_name("my-plan", "pr-3") == "reasona/my-plan/pr-3"


def test_ensure_unit_worktree_creates_a_real_checkout(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")

    assert path == worktree.unit_worktree_path(repo, "plan", "pr-1")
    assert (path / "a.txt").is_file()
    assert branch == "reasona/plan/pr-1"

    out = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert out == branch


def test_ensure_unit_worktree_is_isolated_from_a_sibling_units_worktree(tmp_path):
    """The bug this whole module exists to fix: two units must never share
    a checkout, so a commit made in one never appears in the other."""
    repo = _repo(tmp_path)
    path1, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    (path1 / "unit1.txt").write_text("only in unit 1\n")
    subprocess.run(["git", "add", "-A"], cwd=path1, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "unit 1 work"],
        cwd=path1, check=True,
    )

    path2, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-2", base="main")
    assert not (path2 / "unit1.txt").exists()


def test_ensure_unit_worktree_reuses_an_existing_worktree_on_resume(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    (path / "mid-run.txt").write_text("work in progress\n")

    path2, branch2 = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    assert path2 == path and branch2 == branch
    assert (path2 / "mid-run.txt").is_file()  # not recreated -- in-progress work survives


def test_ensure_unit_worktree_never_copies_reasona_config_into_the_worktree(tmp_path):
    """a GitHub issue: every config/prompt read this project makes
    (`config_file.load_project()`, `prompt_profile.resolve_prompt()`)
    resolves against the top-level repo directly, never against
    `workdir=<worktree>` -- so nothing needs `.reasona/` physically inside
    a unit worktree, and this must not put it there."""
    repo = _repo(tmp_path)
    (repo / ".reasona" / "prompts" / "rust-dev").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("dev-models:\n  dev: claude:sonnet:high\n")
    (repo / ".reasona" / "prompts" / "rust-dev" / "review.md").write_text("review this\n")

    path, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")

    assert not (path / ".reasona").exists()


def test_remove_unit_worktree_deletes_the_checkout_and_its_current_branch(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    assert path.is_dir()

    assert worktree.remove_unit_worktree(repo, "plan", "pr-1") == ""

    assert not path.is_dir()
    branches = subprocess.run(
        ["git", "branch", "--list", branch], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert branches.strip() == ""
    worktree_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert str(path) not in worktree_list


def test_remove_unit_worktree_follows_a_rename_before_deleting(tmp_path):
    """`gh_pr.py` renames the unit branch to `issue/<N>-<slug>` before this
    is ever called -- cleanup must delete whatever the branch is named NOW,
    not the original `reasona/<plan>/<stage>` name."""
    repo = _repo(tmp_path)
    path, original_branch = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    subprocess.run(["git", "branch", "-m", "issue/42-do-the-thing"], cwd=path, check=True)

    worktree.remove_unit_worktree(repo, "plan", "pr-1")

    assert not path.is_dir()
    for name in (original_branch, "issue/42-do-the-thing"):
        branches = subprocess.run(
            ["git", "branch", "--list", name], cwd=repo, capture_output=True, text=True, check=True,
        ).stdout
        assert branches.strip() == "", f"{name} should have been deleted"


def test_a_removal_that_does_not_finish_is_reported(tmp_path, monkeypatch):
    """project-a plan 081 pr-3: `git worktree remove` on a 28G build tree
    was cut off at 60s. Half the files were gone, the worktree stayed
    registered, and the removal's exit code was dropped."""
    repo = _repo(tmp_path)
    worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    real_run = worktree._shell.run
    timeouts = []

    def cut_off(cmd, workdir, *, timeout=300, retries=0):
        if cmd[:3] == ["git", "worktree", "remove"]:
            timeouts.append(timeout)
            return 124, "", f"{' '.join(cmd)}: timed out after {timeout}s"
        return real_run(cmd, workdir, timeout=timeout, retries=retries)

    monkeypatch.setattr(worktree._shell, "run", cut_off)
    reason = worktree.remove_unit_worktree(repo, "plan", "pr-1")

    assert "timed out" in reason
    assert timeouts and timeouts[0] >= 600, "a large build tree needs minutes, not 60s"


def test_remove_unit_worktree_on_a_never_created_worktree_does_not_raise(tmp_path):
    repo = _repo(tmp_path)
    worktree.remove_unit_worktree(repo, "plan", "pr-1")  # nothing to remove -- must not raise


def test_run_worktree_path_defaults_to_the_make_segment(tmp_path):
    assert worktree.run_worktree_path(tmp_path, "my-plan") == (
        tmp_path / ".worktrees" / "my-plan" / "_run"
    )


def test_run_branch_name_defaults_to_the_make_segment():
    assert worktree.run_branch_name("my-plan") == "reasona/my-plan/_run"


def test_run_worktree_path_is_a_sibling_of_a_unit_worktree_for_the_same_plan(tmp_path):
    """A FINAL segment -- a name `plan_compile._stage_name()` never
    produces -- is what keeps `.worktrees/<plan>/_run` a SIBLING of
    `.worktrees/<plan>/pr-1` rather than that unit worktree's own parent
    directory -- without it, `run_worktree_path()` would BE
    `unit_worktree_path()`'s parent, and `git worktree add`-ing the unit
    into a path that a run worktree already occupies (or vice versa) would
    fail outright."""
    run_path = worktree.run_worktree_path(tmp_path, "same-name")
    unit_path = worktree.unit_worktree_path(tmp_path, "same-name", "pr-1")
    assert run_path != unit_path
    assert run_path.parent == unit_path.parent


@pytest.mark.parametrize("segment", list(worktree.RunSegment))
def test_run_and_unit_worktrees_coexist_for_each_run_segment(tmp_path, segment):
    """The reason `run_worktree_path()`/`run_branch_name()` carry a final
    segment (`RunSegment.REFINE`'s `_run` here) rather than stopping at the
    plan name: git stores refs as a hierarchical directory tree, so
    `refs/heads/reasona/<plan>` (a file) and
    `refs/heads/reasona/<plan>/<stage>` (a directory) cannot coexist.
    `refine-plan` and `run-plan` both derive `plan_name` from the plan
    document's filename stem, so the same plan name is the ordinary case,
    not an edge case -- this must succeed in either creation order, for
    whichever `RunSegment` member is in play."""
    repo = _repo(tmp_path)

    run_path, run_branch = worktree.ensure_run_worktree(repo, "same-name", base="main", segment=segment)
    unit_path, unit_branch = worktree.ensure_unit_worktree(repo, "same-name", "pr-1", base="main")
    assert run_path.is_dir()
    assert unit_path.is_dir()
    assert run_branch != unit_branch

    worktree.remove_run_worktree(repo, "same-name", segment=segment)
    worktree.remove_unit_worktree(repo, "same-name", "pr-1")

    # reversed order must succeed too
    unit_path2, _ = worktree.ensure_unit_worktree(repo, "same-name", "pr-1", base="main")
    run_path2, _ = worktree.ensure_run_worktree(repo, "same-name", base="main", segment=segment)
    assert unit_path2.is_dir()
    assert run_path2.is_dir()


@pytest.mark.parametrize("segment", list(worktree.RunSegment))
def test_run_segment_value_cannot_collide_with_a_unit_stage_or_a_nested_ref(segment):
    """`RunSegment`'s docstring promises every member's value is FINAL: no
    unit stage can ever produce it, no `/` can split it into a nested ref
    level, and no `..` can climb out of `.worktrees/<plan>/`. The enum only
    closes the set of values, not what a value may look like, so this walks
    the members to make that promise executable rather than aspirational."""
    value = segment.value
    assert "/" not in value
    assert value != ".."
    assert not re.fullmatch(r"pr-\d+", value)


def test_ensure_run_worktree_creates_a_real_checkout(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_run_worktree(repo, "my-plan", base="main")

    assert path == worktree.run_worktree_path(repo, "my-plan")
    assert (path / "a.txt").is_file()
    assert branch == "reasona/my-plan/_run"

    out = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert out == branch


def test_ensure_run_worktree_refuses_to_reuse_a_directory_that_is_not_its_own_worktree(tmp_path):
    """Guards against the scenario where something else -- e.g.
    `ensure_unit_worktree()`'s own `path.parent.mkdir(parents=True,
    exist_ok=True)` -- already created `.worktrees/<plan>/_run` as a plain
    directory. `path.is_dir()` alone cannot tell that apart from an
    already-created run worktree, and reusing it would hand back a path
    `git worktree list` never registered."""
    repo = _repo(tmp_path)
    path = worktree.run_worktree_path(repo, "my-plan")
    path.mkdir(parents=True)  # a plain directory, never `git worktree add`-ed

    try:
        worktree.ensure_run_worktree(repo, "my-plan", base="main")
        raised = False
    except RuntimeError:
        raised = True

    assert raised


def test_ensure_run_worktree_never_copies_reasona_config_into_the_worktree(tmp_path):
    """a GitHub issue -- same reasoning as the unit-worktree sibling test."""
    repo = _repo(tmp_path)
    (repo / ".reasona" / "prompts" / "rust-dev").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("dev-models:\n  dev: claude:sonnet:high\n")
    (repo / ".reasona" / "prompts" / "rust-dev" / "review.md").write_text("review this\n")

    path, _ = worktree.ensure_run_worktree(repo, "my-plan", base="main")

    assert not (path / ".reasona").exists()


def test_ensure_run_worktree_reuses_an_existing_worktree_on_resume(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_run_worktree(repo, "my-plan", base="main")
    (path / "mid-run.txt").write_text("draft in progress\n")

    path2, branch2 = worktree.ensure_run_worktree(repo, "my-plan", base="main")
    assert path2 == path and branch2 == branch
    assert (path2 / "mid-run.txt").is_file()  # not recreated -- in-progress work survives


def test_ensure_run_worktree_rejects_a_non_git_target_without_a_partial_directory(tmp_path):
    target = tmp_path / "not-a-repo"
    target.mkdir()

    try:
        worktree.ensure_run_worktree(target, "my-plan", base="main")
        raised = False
    except RuntimeError:
        raised = True

    assert raised
    assert not worktree.run_worktree_path(target, "my-plan").is_dir()
    # the empty `.worktrees/my-plan` (and `.worktrees` itself) that
    # `path.parent.mkdir(parents=True, ...)` created are cleaned back up --
    # `target` itself, which this call did not create, is left in place
    assert not (target / ".worktrees").exists()
    assert target.is_dir()


def test_remove_run_worktree_deletes_the_checkout_and_its_branch(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_run_worktree(repo, "my-plan", base="main")
    assert path.is_dir()

    worktree.remove_run_worktree(repo, "my-plan")

    assert not path.is_dir()
    branches = subprocess.run(
        ["git", "branch", "--list", branch], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert branches.strip() == ""
    worktree_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert str(path) not in worktree_list


def test_remove_run_worktree_on_a_never_created_worktree_does_not_raise(tmp_path):
    repo = _repo(tmp_path)
    worktree.remove_run_worktree(repo, "my-plan")  # nothing to remove -- must not raise


def test_remove_run_worktree_reaps_leftover_processes_before_removal(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    path, _branch = worktree.ensure_run_worktree(repo, "my-plan", base="main")

    calls = []
    from reasona import _shell

    orig_run = _shell.run

    def spy(cmd, workdir, *, timeout=300):
        calls.append(cmd)
        return orig_run(cmd, workdir, timeout=timeout)

    monkeypatch.setattr(worktree._shell, "run", spy)
    worktree.remove_run_worktree(repo, "my-plan")

    pkill_calls = [c for c in calls if c[0] == "pkill"]
    assert len(pkill_calls) == 1
    assert pkill_calls[0] == ["pkill", "-9", "-f", f"{path}/"]
    remove_idx = next(i for i, c in enumerate(calls) if c[:2] == ["git", "worktree"])
    pkill_idx = next(i for i, c in enumerate(calls) if c[0] == "pkill")
    assert pkill_idx < remove_idx


def test_ensure_unit_worktree_survives_concurrent_calls_from_sibling_threads(tmp_path):
    """The bug this lock fixes: `orchestrate._run_units_concurrently()` runs
    same-wave PR units on threads of ONE process, and `git worktree add`
    itself locks `.git/config` to register the new worktree -- two calls
    landing at the same instant used to collide on THAT lock and fail
    outright (`could not lock config file .git/config: File exists`)
    instead of one waiting for the other. Four threads, four distinct
    stages, all must succeed."""
    import threading

    repo = _repo(tmp_path)
    stages = [f"pr-{i}" for i in range(1, 5)]
    results: dict[str, object] = {}

    def worker(stage):
        try:
            results[stage] = worktree.ensure_unit_worktree(repo, "plan", stage, base="main")
        except RuntimeError as exc:
            results[stage] = exc

    threads = [threading.Thread(target=worker, args=(stage,)) for stage in stages]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for stage in stages:
        outcome = results[stage]
        assert not isinstance(outcome, Exception), f"{stage} failed: {outcome}"
        path, _branch = outcome
        assert path.is_dir()


def test_run_worktree_path_and_branch_reject_a_non_run_segment(tmp_path):
    for bad in ("pr-1", "a/b", "..", ""):
        try:
            worktree.run_worktree_path(tmp_path, "my-plan", segment=bad)
            raised = False
        except TypeError as exc:
            raised = "segment" in str(exc)
        assert raised, f"{bad!r} should have raised TypeError naming 'segment'"

        try:
            worktree.run_branch_name("my-plan", segment=bad)
            raised = False
        except TypeError as exc:
            raised = "segment" in str(exc)
        assert raised, f"{bad!r} should have raised TypeError naming 'segment'"


def test_ensure_run_worktree_creates_one_checkout_per_segment_for_the_same_plan(tmp_path):
    """`RunSegment.REFINE` and `RunSegment.SHIP` must coexist for one plan
    name the same way a run and a unit worktree do -- two real checkouts on
    two distinct branches, neither `git worktree add` call failing on the
    other's ref."""
    repo = _repo(tmp_path)

    make_path, make_branch = worktree.ensure_run_worktree(
        repo, "my-plan", base="main", segment=worktree.RunSegment.REFINE,
    )
    ship_path, ship_branch = worktree.ensure_run_worktree(
        repo, "my-plan", base="main", segment=worktree.RunSegment.SHIP,
    )

    assert make_path.is_dir() and ship_path.is_dir()
    assert make_path != ship_path
    assert make_branch != ship_branch


def test_remove_run_worktree_removes_only_the_given_segment(tmp_path):
    repo = _repo(tmp_path)
    make_path, _ = worktree.ensure_run_worktree(repo, "my-plan", base="main", segment=worktree.RunSegment.REFINE)
    ship_path, _ = worktree.ensure_run_worktree(repo, "my-plan", base="main", segment=worktree.RunSegment.SHIP)

    worktree.remove_run_worktree(repo, "my-plan", segment=worktree.RunSegment.REFINE)

    assert not make_path.is_dir()
    assert ship_path.is_dir()


def test_remove_unit_worktree_reaps_leftover_processes_before_removal(tmp_path, monkeypatch):
    """B-6-3: worker.md's post-merge cleanup kills anything still running
    inside the worktree BEFORE `git worktree remove`, needed once a local
    CI command (`ci_gate.py`) can leave a build/test child process
    behind. The pattern must carry a trailing `/` -- a bare path also
    matches a sibling worktree that shares it as a prefix."""
    repo = _repo(tmp_path)
    path, _branch = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")

    calls = []
    from reasona import _shell

    orig_run = _shell.run

    def spy(cmd, workdir, *, timeout=300):
        calls.append(cmd)
        return orig_run(cmd, workdir, timeout=timeout)

    monkeypatch.setattr(worktree._shell, "run", spy)
    worktree.remove_unit_worktree(repo, "plan", "pr-1")

    pkill_calls = [c for c in calls if c[0] == "pkill"]
    assert len(pkill_calls) == 1
    assert pkill_calls[0] == ["pkill", "-9", "-f", f"{path}/"]
    # pkill happened BEFORE the worktree removal, not after
    remove_idx = next(i for i, c in enumerate(calls) if c[:2] == ["git", "worktree"])
    pkill_idx = next(i for i, c in enumerate(calls) if c[0] == "pkill")
    assert pkill_idx < remove_idx

