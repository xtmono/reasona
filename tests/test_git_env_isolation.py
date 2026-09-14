"""The suite's git calls stay inside their own temporary repositories."""
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: A test shaped like the suite's own git fixtures: `git init` and a commit
#: in its tmp directory.
_INNER_TEST = '''
import subprocess


def test_commits_in_its_own_repo(tmp_path):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    (tmp_path / "a.txt").write_text("a")
    git("add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "inner")
    assert git("log", "--format=%s").strip() == "inner"
'''


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def test_a_git_dir_in_the_environment_does_not_reach_the_suites_git_calls(tmp_path):
    """`git rebase -x` exports the repository's GIT_DIR to the command it
    runs, and a fixture's `git init`/`git commit` in its tmp directory then
    ran against that repository -- reasona's own `.git/config` got
    `core.bare = true` and a test identity."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-q")
    _git(outer, "-c", "user.email=o@o", "-c", "user.name=o", "commit", "-q", "--allow-empty", "-m", "outer")
    before = (_git(outer, "rev-parse", "HEAD"), (outer / ".git" / "config").read_text())

    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / "test_inner.py").write_text(_INNER_TEST)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tests.conftest", str(inner)],
        cwd=REPO_ROOT, env={**os.environ, "GIT_DIR": str(outer / ".git")}, capture_output=True, text=True,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert (_git(outer, "rev-parse", "HEAD"), (outer / ".git" / "config").read_text()) == before
