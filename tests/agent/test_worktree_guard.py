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


# ---- enforce: dispatch output outside the worktree is never touched -------------


def test_enforce_never_touches_untracked_output_outside_the_worktree_scope(tmp_path):
    """Role output is always written to the top-level workdir's log
    directory by absolute path, never inside a unit worktree -- but this
    also confirms `git reset --hard` itself never removes an untracked
    file even if one happened to land inside the worktree."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = worktree_guard.capture(repo)

    (repo / "a.txt").write_text("mutated\n")
    reasona_dir = repo / ".reasona"
    reasona_dir.mkdir()
    (reasona_dir / "output.raw.txt").write_text("role output\n")

    result = worktree_guard.enforce(workdir=repo, before=before)

    assert result.violated is True
    assert (repo / "a.txt").read_text() == "original\n"
    assert (reasona_dir / "output.raw.txt").read_text() == "role output\n"
