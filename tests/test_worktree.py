import subprocess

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


def test_ensure_unit_worktree_copies_the_project_local_reasona_config(tmp_path):
    """The incident this closes: `config_file.load_project()`/
    `prompt_profile.resolve_prompt()` both resolve relative to
    `workdir=<worktree>`, and `.reasona/` is gitignored everywhere, so a
    plain `git worktree add` never carries the project-local config/prompts
    across on its own."""
    repo = _repo(tmp_path)
    (repo / ".reasona" / "prompts" / "rust-dev").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yaml").write_text("dev-models:\n  dev: claude:sonnet:high\n")
    (repo / ".reasona" / "prompts" / "rust-dev" / "review.md").write_text("review this\n")

    path, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")

    assert (path / ".reasona" / "reasona.yaml").read_text() == "dev-models:\n  dev: claude:sonnet:high\n"
    assert (path / ".reasona" / "prompts" / "rust-dev" / "review.md").read_text() == "review this\n"
    assert not (path / ".legacy").exists()
    assert not (path / "legacy.yaml").exists()


def test_ensure_unit_worktree_skips_reasona_config_missing_at_the_source(tmp_path):
    """An operator relying purely on the global `~/.reasona/` layer has
    nothing project-local to copy -- that is a supported configuration,
    not something to fail or warn about."""
    repo = _repo(tmp_path)

    path, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")

    assert not (path / ".reasona").exists()


def test_ensure_unit_worktree_resyncs_reasona_config_on_resume_too(tmp_path):
    """A resumed run against an already-existing worktree must pick up
    whatever the top-level repo's config currently is, not a stale copy
    from when the worktree was first created."""
    repo = _repo(tmp_path)
    (repo / ".reasona").mkdir()
    (repo / ".reasona" / "reasona.yaml").write_text("goal: v1\n")

    path, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    assert (path / ".reasona" / "reasona.yaml").read_text() == "goal: v1\n"

    (repo / ".reasona" / "reasona.yaml").write_text("goal: v2\n")
    path2, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")

    assert path2 == path
    assert (path / ".reasona" / "reasona.yaml").read_text() == "goal: v2\n"


def test_remove_unit_worktree_deletes_the_checkout_and_its_current_branch(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    assert path.is_dir()

    worktree.remove_unit_worktree(repo, "plan", "pr-1")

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


def test_remove_unit_worktree_on_a_never_created_worktree_does_not_raise(tmp_path):
    repo = _repo(tmp_path)
    worktree.remove_unit_worktree(repo, "plan", "pr-1")  # nothing to remove -- must not raise


def test_run_worktree_path_is_namespaced_by_plan_with_a_fixed_run_segment(tmp_path):
    assert worktree.run_worktree_path(tmp_path, "my-plan") == (
        tmp_path / ".worktrees" / "my-plan" / "_run"
    )


def test_run_branch_name_is_namespaced_by_plan_with_a_fixed_run_segment():
    assert worktree.run_branch_name("my-plan") == "reasona/my-plan/_run"


def test_run_worktree_path_is_a_sibling_of_a_unit_worktree_for_the_same_plan(tmp_path):
    """The fixed `_run` segment is what keeps `.worktrees/<plan>/_run`
    a SIBLING of `.worktrees/<plan>/pr-1` rather than that unit worktree's
    own parent directory -- without it, `run_worktree_path()` would BE
    `unit_worktree_path()`'s parent, and `git worktree add`-ing the unit
    into a path that a run worktree already occupies (or vice versa) would
    fail outright."""
    run_path = worktree.run_worktree_path(tmp_path, "same-name")
    unit_path = worktree.unit_worktree_path(tmp_path, "same-name", "pr-1")
    assert run_path != unit_path
    assert run_path.parent == unit_path.parent


def test_run_and_unit_worktrees_coexist_for_the_same_plan_name(tmp_path):
    """The reason `run_worktree_path()`/`run_branch_name()` carry a fixed
    `_run` segment rather than stopping at the plan name: git stores refs
    as a hierarchical directory tree, so `refs/heads/reasona/<plan>` (a
    file) and `refs/heads/reasona/<plan>/<stage>` (a directory) cannot
    coexist. `make-plan` and `run-plan` both derive `plan_name` from the
    plan document's filename stem, so the same plan name is the ordinary
    case, not an edge case -- this must succeed in either creation order."""
    repo = _repo(tmp_path)

    run_path, run_branch = worktree.ensure_run_worktree(repo, "same-name", base="main")
    unit_path, unit_branch = worktree.ensure_unit_worktree(repo, "same-name", "pr-1", base="main")
    assert run_path.is_dir()
    assert unit_path.is_dir()
    assert run_branch != unit_branch

    worktree.remove_run_worktree(repo, "same-name")
    worktree.remove_unit_worktree(repo, "same-name", "pr-1")

    # reversed order must succeed too
    unit_path2, _ = worktree.ensure_unit_worktree(repo, "same-name", "pr-1", base="main")
    run_path2, _ = worktree.ensure_run_worktree(repo, "same-name", base="main")
    assert unit_path2.is_dir()
    assert run_path2.is_dir()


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


def test_ensure_run_worktree_copies_the_project_local_reasona_config(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".reasona" / "prompts" / "rust-dev").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yaml").write_text("dev-models:\n  dev: claude:sonnet:high\n")
    (repo / ".reasona" / "prompts" / "rust-dev" / "review.md").write_text("review this\n")

    path, _ = worktree.ensure_run_worktree(repo, "my-plan", base="main")

    assert (path / ".reasona" / "reasona.yaml").read_text() == "dev-models:\n  dev: claude:sonnet:high\n"
    assert (path / ".reasona" / "prompts" / "rust-dev" / "review.md").read_text() == "review this\n"


def test_ensure_run_worktree_reuses_an_existing_worktree_on_resume(tmp_path):
    repo = _repo(tmp_path)
    path, branch = worktree.ensure_run_worktree(repo, "my-plan", base="main")
    (path / "mid-run.txt").write_text("draft in progress\n")

    path2, branch2 = worktree.ensure_run_worktree(repo, "my-plan", base="main")
    assert path2 == path and branch2 == branch
    assert (path2 / "mid-run.txt").is_file()  # not recreated -- in-progress work survives


def test_ensure_run_worktree_resyncs_reasona_config_on_resume_too(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".reasona").mkdir()
    (repo / ".reasona" / "reasona.yaml").write_text("goal: v1\n")

    path, _ = worktree.ensure_run_worktree(repo, "my-plan", base="main")
    assert (path / ".reasona" / "reasona.yaml").read_text() == "goal: v1\n"

    (repo / ".reasona" / "reasona.yaml").write_text("goal: v2\n")
    path2, _ = worktree.ensure_run_worktree(repo, "my-plan", base="main")

    assert path2 == path
    assert (path / ".reasona" / "reasona.yaml").read_text() == "goal: v2\n"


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


def _repo_with_tracked_reasona_yaml(tmp_path, content):
    """Same shape as `_repo()`, plus a `.reasona/reasona.yaml` actually
    COMMITTED to the repo -- this repository's own choice (§3.46's own
    live example), not the gitignored default `.reasona/`'s module
    docstring otherwise assumes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "a.txt").write_text("x\n")
    (repo / ".reasona").mkdir()
    (repo / ".reasona" / "reasona.yaml").write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    return repo


def test_discard_synced_config_restores_a_tracked_entry_to_the_worktrees_own_commit(tmp_path):
    """The incident this closes: `.reasona/reasona.yaml` changing on the
    top-level repo AFTER a unit's worktree already exists leaves that
    worktree's synced copy as an uncommitted change to a TRACKED path --
    exactly what blocks `git merge` outright
    (`final_phase.sync_main()`'s own docstring)."""
    repo = _repo_with_tracked_reasona_yaml(tmp_path, "dev-limits:\n  escalations: 2\n")
    path, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    assert (path / ".reasona" / "reasona.yaml").read_text() == "dev-limits:\n  escalations: 2\n"

    # The top-level config changes, and a resumed dispatch resyncs it --
    # `ensure_unit_worktree()` itself calls `_sync_reasona_config()` again
    # on an already-existing worktree, the same call site a real resumed
    # `run-plan` invocation goes through.
    (repo / ".reasona" / "reasona.yaml").write_text("dev-limits:\n  escalations: 3\n")
    worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    assert (path / ".reasona" / "reasona.yaml").read_text() == "dev-limits:\n  escalations: 3\n"

    status = subprocess.run(
        ["git", "status", "--porcelain", ".reasona/reasona.yaml"],
        cwd=path, capture_output=True, text=True, check=True,
    ).stdout
    assert status.strip() != ""  # uncommitted change to a tracked path -- would block a merge

    worktree.discard_synced_config(path)

    status = subprocess.run(
        ["git", "status", "--porcelain", ".reasona/reasona.yaml"],
        cwd=path, capture_output=True, text=True, check=True,
    ).stdout
    assert status.strip() == ""
    assert (path / ".reasona" / "reasona.yaml").read_text() == "dev-limits:\n  escalations: 2\n"


def test_discard_synced_config_does_not_raise_on_an_untracked_or_missing_entry(tmp_path):
    """`.reasona/prompts` is gitignored even in this repository's own
    tracked-`reasona.yaml` setup -- `git checkout --` on a path git does
    not track fails ("did not match any file(s) known to git"), and that
    failure must never surface: an untracked entry was never the thing
    blocking the merge in the first place."""
    repo = _repo(tmp_path)
    path, _ = worktree.ensure_unit_worktree(repo, "plan", "pr-1", base="main")
    worktree.discard_synced_config(path)  # no .reasona/ at all here -- must not raise
