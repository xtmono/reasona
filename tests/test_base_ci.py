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


# -- record_gh_failure ------------------------------------------------------

#: The end of `test (libs)` in target-repo plan 66-3 (2026-10-15),
#: as two units' jobs printed it: the runner's timestamps, the thread id and
#: the test time differ, and stderr's `error:` line lands elsewhere.
_LIBS_A = """\
2026-10-15T18:46:05.1Z test tests::trace_context_preserves_the_existing_wire_shape ... ok
2026-10-15T18:46:05.2Z test tests::tas_inspection_does_not_depend_on_tas_engine_or_tas_decision ... FAILED
2026-10-15T18:46:05.2Z error: test failed, to rerun pass `-p target-inspection --lib`
2026-10-15T18:46:05.3Z thread 'tests::tas_inspection_does_not_depend_on_tas_engine_or_tas_decision' (14845) panicked at crates/target-inspection/src/lib.rs:1680:9:
2026-10-15T18:46:05.3Z cargo metadata failed
2026-10-15T18:46:05.3Z test result: FAILED. 15 passed; 1 failed; 0 ignored; finished in 0.13s
2026-10-15T18:46:05.4Z ##[error]Process completed with exit code 2.
"""

_LIBS_B = """\
2026-10-15T18:50:41.7Z test tests::trace_context_preserves_the_existing_wire_shape ... ok
2026-10-15T18:50:41.8Z test tests::tas_inspection_does_not_depend_on_tas_engine_or_tas_decision ... FAILED
2026-10-15T18:50:41.8Z thread 'tests::tas_inspection_does_not_depend_on_tas_engine_or_tas_decision' (14759) panicked at crates/target-inspection/src/lib.rs:1680:9:
2026-10-15T18:50:41.8Z cargo metadata failed
2026-10-15T18:50:41.9Z error: test failed, to rerun pass `-p target-inspection --lib`
2026-10-15T18:50:41.9Z test result: FAILED. 15 passed; 1 failed; 0 ignored; finished in 0.25s
2026-10-15T18:50:42.0Z ##[error]Process completed with exit code 2.
"""

_OWN_FAILURE = _LIBS_B.replace("cargo metadata failed", "assertion `left == right` failed").replace(
    "tas_inspection_does_not_depend_on_tas_engine_or_tas_decision", "inspection_outcome_serde_round_trip",
)


@pytest.fixture
def _no_failures(monkeypatch):
    monkeypatch.setattr(base_ci, "_FAILURES", {})


def test_the_first_unit_to_fail_shares_with_nobody(_no_failures):
    assert base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A) == []


def test_a_second_unit_failing_the_same_way_shares_the_failure(_no_failures):
    base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A)
    assert base_ci.record_gh_failure("66-3", "pr-14", "test (libs)", _LIBS_B) == ["pr-9"]
    assert base_ci.record_gh_failure("66-3", "pr-18", "test (libs)", _LIBS_A) == ["pr-14", "pr-9"]


def test_a_unit_failing_another_test_shares_nothing(_no_failures):
    base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A)
    assert base_ci.record_gh_failure("66-3", "pr-14", "test (libs)", _OWN_FAILURE) == []


def test_a_unit_failing_again_is_not_its_own_witness(_no_failures):
    base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A)
    assert base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_B) == []


def test_the_same_log_on_another_check_or_plan_shares_nothing(_no_failures):
    base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A)
    assert base_ci.record_gh_failure("66-3", "pr-14", "test (bins)", _LIBS_B) == []
    assert base_ci.record_gh_failure("66-4", "pr-14", "test (libs)", _LIBS_B) == []


def test_the_first_unit_failing_again_is_not_held_by_a_later_one(_no_failures):
    """A Go plan (2026-11-06): the later unit was held as the first one's
    witness, and the first one's next failure was then held as the later
    one's -- neither got a fix."""
    base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A)
    assert base_ci.record_gh_failure("66-3", "pr-14", "test (libs)", _LIBS_B) == ["pr-9"]

    assert base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", _LIBS_A) == []
    assert base_ci.record_gh_failure("66-3", "pr-14", "test (libs)", _LIBS_B) == ["pr-9"]


def _go_log(failure: str) -> str:
    """A `go test` job: the failing test's output, then one summary line per
    package -- the same packages, and so the same tail, in every unit."""
    packages = "".join(
        f"2026-11-06T12:55:14.{i}Z ok  \texample.com/svc/internal/pkg{i}\t{i}.0{i}s\n"
        for i in range(base_ci.SIGNATURE_LINES)
    )
    return (
        f"2026-11-06T11:25:42.0Z {failure}\n"
        "2026-11-06T11:25:42.1Z FAIL\n"
        "2026-11-06T11:25:42.2Z FAIL\texample.com/svc/cmd/svc\t55.946s\n"
        + packages
        + "2026-11-06T12:56:09.1Z FAIL\n"
        "2026-11-06T12:56:09.3Z make[1]: *** [Makefile:202: test-race] Error 1\n"
        "2026-11-06T12:56:09.3Z ##[error]Process completed with exit code 2.\n"
    )


def test_go_units_failing_different_tests_share_nothing(_no_failures):
    base_ci.record_gh_failure("03", "pr-6", "go-ci", _go_log("--- FAIL: TestOutputDeadlineReleased (0.30s)"))

    assert base_ci.record_gh_failure(
        "03", "pr-10", "go-ci", _go_log("--- FAIL: TestRunAPIDeliversAuditOutbox (10.15s)"),
    ) == []


def test_go_units_failing_the_same_test_share_it(_no_failures):
    base_ci.record_gh_failure("03", "pr-6", "go-ci", _go_log("--- FAIL: TestOutputDeadlineReleased (0.30s)"))

    assert base_ci.record_gh_failure(
        "03", "pr-10", "go-ci", _go_log("--- FAIL: TestOutputDeadlineReleased (0.14s)"),
    ) == ["pr-6"]


def test_failures_told_apart_only_at_the_end_share_nothing(_no_failures):
    """A linter prints no failure word of its own: what it found is at the
    end of the log, beside the `make`/runner lines every failure ends on."""
    def lint(finding):
        return (
            f"2026-11-06T11:25:42.0Z internal/api/server.go:12:2: {finding}\n"
            "2026-11-06T11:25:42.3Z make: *** [Makefile:90: lint] Error 1\n"
            "2026-11-06T11:25:42.3Z ##[error]Process completed with exit code 2.\n"
        )

    base_ci.record_gh_failure("03", "pr-6", "go-ci", lint("ineffectual assignment to err"))

    assert base_ci.record_gh_failure("03", "pr-10", "go-ci", lint("unused parameter: ctx")) == []


def test_what_units_compiled_is_not_compared(_no_failures):
    """Units differ in what they compiled and in what order. The test run
    that ends the log is the same."""
    def compiled(names):
        return "".join(f"2026-10-15T18:40:00.0Z   Compiling {n} v0.1.0\n" for n in names)

    passed = "".join(f"2026-10-15T18:46:00.0Z test tests::case_{i} ... ok\n" for i in range(base_ci.SIGNATURE_LINES))
    names = [f"crate-{chr(97 + i)}" for i in range(26)]
    base_ci.record_gh_failure("66-3", "pr-9", "test (libs)", compiled(names) + passed + _LIBS_A)
    assert base_ci.record_gh_failure(
        "66-3", "pr-14", "test (libs)", compiled(reversed(names[3:])) + passed + _LIBS_B,
    ) == ["pr-9"]
