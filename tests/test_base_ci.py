import subprocess

import pytest

from reasona import base_ci, ci_gate, worktree


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(base_ci, "_RUNS", {})


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _commit(repo, state):
    (repo / "state.txt").write_text(f"{state}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", state)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    return repo


def _fail(target=None):
    line = f"make: *** [Makefile:346: {target}] Error 1\n" if target else ""
    return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "", output=f"error: 4 vulnerabilities found!\n{line}")


# -- shares_failure ---------------------------------------------------------


def test_a_base_failing_the_same_target_shares_the_failure():
    assert base_ci.shares_failure(_fail("audit"), _fail("audit")) is True


def test_a_base_failing_another_target_does_not_share_it():
    """`make -j` stops on whichever gate fails first: a base red on `audit`
    says nothing about the unit's red `test`."""
    assert base_ci.shares_failure(_fail("test"), _fail("audit")) is False


def test_a_passing_base_does_not_share_the_failure():
    assert base_ci.shares_failure(_fail("audit"), ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok")) is False


def test_a_base_run_that_did_not_finish_shares_nothing():
    unfinished = ci_gate.CiRun(ci_gate.CiOutcome.UNKNOWN, "timed out after 60s")
    assert base_ci.shares_failure(_fail("audit"), unfinished) is False


def test_a_command_that_names_no_target_shares_any_base_failure():
    """A CI command that is not make names no target on either side; the
    base failing at all is then the only comparison there is."""
    assert base_ci.shares_failure(_fail(), _fail()) is True


# -- run_on_base -----------------------------------------------------------


def test_the_base_run_reads_the_commit_the_unit_was_synced_with(tmp_path):
    """The unit holds the base it merged, not wherever the base ref has
    moved since -- a later green base would clear a failure the unit still
    carries."""
    repo = _repo(tmp_path)
    red = _commit(repo, "red")
    _git(repo, "branch", "unit")
    _commit(repo, "green")

    unit = tmp_path / "unit"
    _git(repo, "worktree", "add", "-q", str(unit), "unit")

    sha, run = base_ci.run_on_base(
        unit, repo_workdir=repo, plan_name="plan", base="main",
        command="grep -q green state.txt", timeout=60,
    )

    assert sha == red
    assert run.outcome is ci_gate.CiOutcome.FAIL


def test_a_green_base_reads_as_passing(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "green")

    _sha, run = base_ci.run_on_base(
        repo, repo_workdir=repo, plan_name="plan", base="main",
        command="grep -q green state.txt", timeout=60,
    )

    assert run.passed


def test_one_base_commit_is_run_once(tmp_path):
    """Units of one wave fail on the same base together; the second reads
    the first one's run instead of paying for its own."""
    repo = _repo(tmp_path)
    _commit(repo, "red")
    counter = tmp_path / "runs.txt"
    command = f"echo run >> {counter}; false"

    for _ in range(2):
        base_ci.run_on_base(repo, repo_workdir=repo, plan_name="plan", base="main", command=command, timeout=60)

    assert counter.read_text().splitlines() == ["run"]


def test_the_base_checkout_is_removed_after_the_run(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "red")

    base_ci.run_on_base(repo, repo_workdir=repo, plan_name="plan", base="main", command="true", timeout=60)

    assert not worktree.run_worktree_path(repo, "plan", segment=worktree.RunSegment.BASE).exists()
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_a_checkout_an_interrupted_run_left_is_replaced(tmp_path):
    repo = _repo(tmp_path)
    old = _commit(repo, "red")
    _commit(repo, "green")
    left = worktree.run_worktree_path(repo, "plan", segment=worktree.RunSegment.BASE)
    _git(repo, "worktree", "add", "-q", "--detach", str(left), old)

    _sha, run = base_ci.run_on_base(
        repo, repo_workdir=repo, plan_name="plan", base="main",
        command="grep -q green state.txt", timeout=60,
    )

    assert run.passed


def test_an_unresolvable_base_runs_nothing(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "red")
    counter = tmp_path / "runs.txt"

    result = base_ci.run_on_base(
        repo, repo_workdir=repo, plan_name="plan", base="origin/nowhere",
        command=f"echo run >> {counter}", timeout=60,
    )

    assert result is None
    assert not counter.exists()


def test_a_base_checkout_that_cannot_be_made_runs_nothing(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _commit(repo, "red")

    def _refuse(*a, **kw):
        raise RuntimeError("git worktree add failed")

    monkeypatch.setattr(base_ci.worktree, "base_checkout", _refuse)

    assert base_ci.run_on_base(
        repo, repo_workdir=repo, plan_name="plan", base="main", command="true", timeout=60,
    ) is None
