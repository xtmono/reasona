import subprocess
from pathlib import Path

from reasona.agent import worktree_guard


def _run(*args, cwd):
    subprocess.run(list(args), cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _run("git", "init", "-q", cwd=path)
    _run("git", "config", "user.email", "t@t.test", cwd=path)
    _run("git", "config", "user.name", "t", cwd=path)
    (path / "a.txt").write_text("original\n")
    _run("git", "add", "-A", cwd=path)
    _run("git", "commit", "-q", "-m", "init", cwd=path)


# ---- role_may_write ---------------------------------------------------------


def test_dev_role_may_write():
    assert worktree_guard.role_may_write("backend") is True


def test_reviewer_shaped_roles_may_not_write():
    assert worktree_guard.role_may_write("reviewer") is False
    assert worktree_guard.role_may_write("bugbot") is False
    assert worktree_guard.role_may_write("compliance") is False
    assert worktree_guard.role_may_write("final_audit") is False


# ---- capture ------------------------------------------------------------------


def test_capture_sees_both_commits_and_uncommitted_changes(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)

    clean = worktree_guard.capture(repo)
    assert clean.porcelain == ""

    (repo / "a.txt").write_text("dirty\n")
    dirty = worktree_guard.capture(repo)
    assert dirty.porcelain != ""
    assert dirty.head == clean.head  # HEAD unmoved, only the working tree changed

    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "second", cwd=repo)
    committed = worktree_guard.capture(repo)
    assert committed.head != clean.head


def test_capture_is_step_scoped_not_dispatch_scoped(tmp_path):
    """The same `capture()`/`enforce()` pair works unchanged whether the
    caller brackets one dispatch or several -- moving from per-dispatch to
    per-step scope (PR 10) is a CALLER change, not a change to what these
    two functions do. Simulating a two-reviewer step: capture ONCE before
    both dispatches, and the pair still sees whatever either dispatch did
    in between, exactly like it would for a single dispatch.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)

    before = worktree_guard.capture(repo)  # one snapshot for the whole step
    # dispatch 1: read-only, does nothing
    # dispatch 2: read-only, but writes anyway
    (repo / "a.txt").write_text("written by the SECOND of two dispatches\n")

    result = worktree_guard.enforce(workdir=repo, before=before)  # one check for the whole step

    assert result.violated is True
    assert (repo / "a.txt").read_text() == "original\n"


# ---- enforce: no-op when nothing changed ---------------------------------------


def test_enforce_does_not_intervene_when_nothing_changed(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is False
    assert result.detail is None
    assert (repo / "a.txt").read_text() == "original\n"


# ---- enforce: tracked-file modification, no commit -----------------------------


def test_enforce_reverts_an_uncommitted_tracked_file_change(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)

    (repo / "a.txt").write_text("mutated by a read-only role\n")

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    assert "reverted" in result.detail
    assert (repo / "a.txt").read_text() == "original\n"
    after = worktree_guard.capture(repo)
    assert after.porcelain == ""


# ---- enforce: a real commit ------------------------------------------------------


def test_enforce_resets_to_the_captured_head_when_the_role_committed(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)

    (repo / "b.txt").write_text("added by a read-only role\n")
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "rogue commit", cwd=repo)

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    after = worktree_guard.capture(repo)
    assert after.head == before.head
    assert not (repo / "b.txt").exists()


# ---- enforce: clean -fd catches a CREATED (untracked) file ----------------------


def test_enforce_removes_an_untracked_file_a_role_created(tmp_path):
    """`git reset --hard` alone never removes an untracked file -- it takes
    `git clean -fd` after it to catch a read-only role that CREATED a file
    rather than editing one. This is the behavior PR 10 adds; a bare
    `reset --hard` (PR 8's contract) would have left `rogue.txt` behind.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)

    (repo / "rogue.txt").write_text("created by a read-only role\n")

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    assert not (repo / "rogue.txt").exists()


def test_enforce_removes_a_created_directory_too(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)

    scratch = repo / "scratch"
    scratch.mkdir()
    (scratch / "output.raw.txt").write_text("role output\n")

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    assert not scratch.exists()


# ---- enforce: a .gitignore'd path survives the revert ----------------------------


def test_enforce_leaves_a_gitignored_path_untouched(tmp_path):
    """Plain `-fd`, never `-x`/`-X` -- a `.gitignore`d per-worktree build/cache
    directory must survive even though the step DID trip the guard on an
    unrelated tracked-file change.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".gitignore").write_text("build/\n")
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "add gitignore", cwd=repo)
    build_dir = repo / "build"
    build_dir.mkdir()
    (build_dir / "artifact.o").write_text("gitignored build output\n")

    before = worktree_guard.capture(repo)
    (repo / "a.txt").write_text("mutated by a read-only role\n")

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    assert (build_dir / "artifact.o").read_text() == "gitignored build output\n"


def test_clean_is_never_invoked_with_dash_x_or_dash_capital_x(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)
    (repo / "a.txt").write_text("mutated\n")

    seen_argv: list[list[str]] = []
    real_run = subprocess.run

    def _spy(argv, **kw):
        seen_argv.append(list(argv))
        return real_run(argv, **kw)

    monkeypatch.setattr(worktree_guard.subprocess, "run", _spy)

    worktree_guard.enforce(workdir=repo, before=before)

    clean_calls = [argv for argv in seen_argv if "clean" in argv]
    assert clean_calls, "expected a `git clean` call on a violated step"
    for argv in clean_calls:
        assert "-x" not in argv
        assert "-X" not in argv
        assert "-fd" in argv or ("-f" in argv and "-d" in argv)


# ---- enforce: dispatch output outside the worktree is never touched -------------


def test_enforce_never_touches_the_role_artifact_because_it_lives_outside_the_worktree(tmp_path):
    """Role output is always written to the top-level workdir's log
    directory by absolute path, never inside a unit worktree
    (`pr_cycle.run_role`'s own convention) -- simulated here with a
    completely separate `rundir` sibling to the unit's own worktree, the
    same layout production code uses. `reset --hard` + `clean -fd` only
    ever run `git -C <repo>`, so a path outside `repo` is never in scope
    to begin with, guard trip or not.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    rundir = tmp_path / "rundir"  # sibling, NOT inside repo
    rundir.mkdir()
    artifact = rundir / "reviewer-c1.raw.txt"
    artifact.write_text("role output\n")

    before = worktree_guard.capture(repo)
    (repo / "a.txt").write_text("mutated by a read-only role\n")
    (repo / "rogue.txt").write_text("created by a read-only role\n")

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    assert (repo / "a.txt").read_text() == "original\n"
    assert not (repo / "rogue.txt").exists()
    assert artifact.read_text() == "role output\n"
