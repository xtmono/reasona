import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reasona import console, final_phase, ledger, plan_complete

PLAN = "087-provider-transition"


@pytest.fixture
def run_log(tmp_path):
    path = tmp_path / "log" / console.RUN_LOG
    console.set_enabled(False)
    console.set_log_file(path)
    yield path
    console.set_log_file(None)
    console.set_enabled(True)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """`main` as three squash merges leave it: a base, then pr-1's and
    pr-2's commits."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    shas = {"base": _commit(repo, "base"), "pr-1": _commit(repo, "one"), "pr-2": _commit(repo, "two")}
    return SimpleNamespace(path=repo, shas=shas)


@pytest.fixture
def gh(monkeypatch, repo):
    """`gh`'s answers: each PR URL's squash commit, and a fast-forward
    that leaves the checkout where it is."""
    merges = {f"https://github.com/o/r/pull/{n}": repo.shas[f"pr-{n}"] for n in (1, 2)}
    calls = SimpleNamespace(merge_reads=[], synced=(True, "already up to date"))
    def _merge(workdir, pr):
        calls.merge_reads.append(pr)
        return merges.get(pr)
    monkeypatch.setattr(final_phase, "merge_commit_sha", _merge)
    monkeypatch.setattr(final_phase, "fast_forward_base", lambda workdir, *, base: calls.synced)
    calls.merges = merges
    return calls


def _configure(workdir: Path, text: str) -> None:
    (workdir / ".reasona").mkdir(exist_ok=True)
    (workdir / ".reasona" / "reasona.yml").write_text(text)


def _ship(workdir: Path, stage: str, number: int) -> None:
    ledger.mark_pr_created(workdir, PLAN, stage, f"https://github.com/o/r/pull/{number}")
    ledger.mark_unit_terminal(workdir, PLAN, stage, status="shipped", reason="merged")


def _units(*stages: str) -> list:
    return [SimpleNamespace(stage_name=s, index=s.removeprefix("pr-")) for s in stages]


def _run(repo, tmp_path, *, units=None, scope=None):
    units = units if units is not None else _units("pr-1", "pr-2")
    return plan_complete.run(
        repo.path, PLAN, units=units, scope=scope or [u.stage_name for u in units],
        base="origin/main", log_base=tmp_path / "log",
    )


ENV_DUMP = (
    "run_plan:\n  plan_complete: |\n"
    '    echo "$REASONA_PLAN_BASE_SHA|$REASONA_PLAN_HEAD_SHA|$REASONA_SHIPPED_UNITS|$REASONA_PLAN" > ran\n'
)


def test_a_complete_plan_runs_the_command_with_its_base_and_head(repo, gh, tmp_path, run_log):
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)

    done = _run(repo, tmp_path)

    assert done.passed
    assert (repo.path / "ran").read_text().strip() == f"{repo.shas['base']}|{repo.shas['pr-2']}|1,2|{PLAN}"
    log = tmp_path / "log" / "lifecycle" / "plan_complete.log"
    assert done.line.startswith("plan_complete: exit 0 in ")
    assert done.line.endswith(f"; output in {log}")
    assert done.record["exit"] == 0
    assert done.record["log"] == str(log)
    assert isinstance(done.record["elapsed_s"], float)


def test_the_base_is_the_first_merges_parent_whatever_the_unit_order(repo, gh, tmp_path, run_log):
    """`pr-2` listed first, as a plan whose second unit has no
    dependency may merge first; the commits decide, not the list."""
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)

    _run(repo, tmp_path, units=_units("pr-2", "pr-1"))

    assert (repo.path / "ran").read_text().startswith(f"{repo.shas['base']}|{repo.shas['pr-2']}|")


def test_the_base_is_kept_for_a_later_run(repo, gh, tmp_path, run_log):
    """A resumed run reads the base an earlier one stored, without
    reading every merged PR's commit again for it."""
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)
    _run(repo, tmp_path)
    assert ledger.read_plan_base(repo.path, PLAN) == repo.shas["base"]

    ledger.save_plan_base(repo.path, PLAN, repo.shas["pr-1"])
    _run(repo, tmp_path)

    assert (repo.path / "ran").read_text().startswith(f"{repo.shas['pr-1']}|{repo.shas['pr-2']}|")


def test_a_unit_outside_the_runs_scope_does_not_hold_it_back(repo, gh, tmp_path, run_log):
    """`--until-pr 1`: the run asked for pr-1 alone, and pr-1 shipped."""
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)

    done = _run(repo, tmp_path, scope=["pr-1"])

    assert done.passed
    assert (repo.path / "ran").read_text().strip() == f"{repo.shas['base']}|{repo.shas['pr-1']}|1|{PLAN}"


def test_a_partial_run_does_not_run_the_command(repo, gh, tmp_path, run_log):
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    ledger.mark_unit_terminal(repo.path, PLAN, "pr-2", status="blocked", reason="review budget")

    done = _run(repo, tmp_path)

    assert done.passed, "a partial run is not a failed audit"
    assert done.line == "plan_complete: not run -- pr-2 not shipped"
    assert not (repo.path / "ran").exists()
    assert gh.merge_reads == []


def test_a_failing_command_fails_the_completion(repo, gh, tmp_path, run_log):
    _configure(repo.path, "run_plan:\n  plan_complete: |\n    echo new finding >&2\n    exit 3\n")
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)

    done = _run(repo, tmp_path)

    assert not done.passed
    assert done.line.startswith("plan_complete: FAILED -- exit 3 in ")
    assert done.record["exit"] == 3
    assert "new finding" in (tmp_path / "log" / "lifecycle" / "plan_complete.log").read_text()


def test_a_command_over_its_time_limit_fails_the_completion(repo, gh, tmp_path, run_log):
    _configure(repo.path, "run_plan:\n  plan_complete: sleep 30\n  plan_complete_timeout_s: 1\n")
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)

    done = _run(repo, tmp_path)

    assert not done.passed
    assert done.line.startswith("plan_complete: FAILED -- timed out after 1s")
    assert done.record["exit"] is None


def test_a_merge_commit_gh_cannot_read_fails_without_running(repo, gh, tmp_path, run_log):
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)
    del gh.merges["https://github.com/o/r/pull/2"]

    done = _run(repo, tmp_path)

    assert not done.passed
    assert done.line == "plan_complete: FAILED -- not run: no merge commit read for pr-2"
    assert not (repo.path / "ran").exists()


def test_a_checkout_without_the_last_merge_fails_without_running(repo, gh, tmp_path, run_log):
    """The fast-forward was refused and the checkout stops at pr-1."""
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)
    _git(repo.path, "reset", "-q", "--hard", repo.shas["pr-1"])
    gh.synced = (False, "the checkout has uncommitted changes")

    done = _run(repo, tmp_path)

    assert not done.passed
    assert done.line == (
        f"plan_complete: FAILED -- not run: --workdir does not hold {repo.shas['pr-2'][:12]} "
        "(the checkout has uncommitted changes)"
    )
    assert not (repo.path / "ran").exists()


def test_a_checkout_past_the_last_merge_still_runs(repo, gh, tmp_path, run_log):
    """Someone else's commit landed after the plan's last merge."""
    _configure(repo.path, ENV_DUMP)
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)
    _commit(repo.path, "later")

    done = _run(repo, tmp_path)

    assert done.passed
    assert (repo.path / "ran").read_text().startswith(f"{repo.shas['base']}|{repo.shas['pr-2']}|")


def test_a_plan_with_no_shipped_unit_fails_without_running(repo, gh, tmp_path, run_log):
    """The plan file could not be read back after the run."""
    _configure(repo.path, ENV_DUMP)

    done = _run(repo, tmp_path, units=[])

    assert not done.passed
    assert done.line == "plan_complete: FAILED -- not run: no shipped unit to read the plan's commits from"


def test_no_command_reads_nothing(repo, gh, tmp_path, run_log):
    _configure(repo.path, "run_plan:\n  teardown: echo ran > ran\n")
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)

    assert _run(repo, tmp_path) is None
    assert gh.merge_reads == []
    assert "plan_complete" not in run_log.read_text()
