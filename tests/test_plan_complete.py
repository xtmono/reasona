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


# --- a failure resolved by a remediation unit (`orchestrate.complete_plan()`) ---

#: Fails until the fix a remediation unit makes is in the checkout.
AUDIT = (
    "run_plan:\n  plan_complete: |\n"
    "    if [ -f fixed ]; then echo clean; else echo 'RUSTSEC-2026-0001 in foo 1.0'; exit 2; fi\n"
)


def _plan_units(*stages):
    from reasona.orchestrate import UnitPlan
    from reasona.plan_compile import PRUnit

    return [UnitPlan(unit=PRUnit(index=s.removeprefix("pr-"), title=s), stage_name=s, profile="p") for s in stages]


class _Units:
    """`run_units_fn`: records each call and settles the unit as `status`,
    merging a fix into the checkout when it ships."""

    def __init__(self, repo, gh, status="shipped", left=""):
        self.repo, self.gh, self.status, self.left = repo, gh, status, left
        self.calls = []
        self.on_call = lambda: None

    def __call__(self, *, units, command_scan):
        from reasona.orchestrate import UnitOutcome
        from reasona.pr_cycle import CycleResult

        [up] = units
        self.calls.append((up, command_scan))
        self.on_call()
        if self.status == "shipped":
            sha = _commit(self.repo.path, "fixed")
            url = f"https://github.com/o/r/pull/{90 + len(self.calls)}"
            self.gh.merges[url] = sha
            _ship(self.repo.path, up.stage_name, 90 + len(self.calls))
        cycle = CycleResult(verdict="PASS", stage="scan", reason="clean", accepted_failure=self.left)
        return [UnitOutcome(stage_name=up.stage_name, profile=up.profile, status=self.status, reason="r", cycle_result=cycle)]


def _complete(repo, tmp_path, run_units, *, ship=True, merge=True):
    from reasona import orchestrate

    units = _plan_units("pr-1", "pr-2")
    return orchestrate.complete_plan(
        workdir=repo.path, plan_name=PLAN, plan_text="", units=units, scope=[u.stage_name for u in units],
        resolved={}, rundir=tmp_path / "log", ship=ship, merge=merge, run_units_fn=run_units,
    )


@pytest.fixture
def shipped(repo):
    _ship(repo.path, "pr-1", 1)
    _ship(repo.path, "pr-2", 2)


def test_a_passing_command_needs_no_remediation(repo, gh, shipped, tmp_path, run_log):
    _configure(repo.path, ENV_DUMP)
    units = _Units(repo, gh)

    done = _complete(repo, tmp_path, units)

    assert done.passed
    assert units.calls == []


def test_a_failure_is_resolved_by_a_remediation_unit_and_run_again(repo, gh, shipped, tmp_path, run_log):
    _configure(repo.path, AUDIT)
    units = _Units(repo, gh)

    done = _complete(repo, tmp_path, units)

    [(up, scanner)] = units.calls
    assert (up.index, up.stage_name, up.unit.files) == ("complete-1", "pr-complete-1", [])
    assert "RUSTSEC-2026-0001 in foo 1.0" in up.unit.section
    assert "not fixed: plan_complete" in up.unit.section
    assert isinstance(scanner, plan_complete.Scanner)
    assert done.passed
    assert done.line.endswith("; remediation pr-complete-1 shipped")
    assert done.record["remediation"]["status"] == "shipped"
    assert done.record["head_sha"] == _git(repo.path, "rev-parse", "HEAD")


def test_findings_left_after_a_shipped_remediation_still_fail(repo, gh, shipped, tmp_path, run_log):
    _configure(repo.path, AUDIT.replace("-f fixed", "-f never"))
    units = _Units(repo, gh, left="RUSTSEC-2026-0002 in bar 2.0\n")

    done = _complete(repo, tmp_path, units)

    assert not done.passed
    assert done.line.startswith("plan_complete: FAILED -- exit 2 in ")
    assert done.line.endswith("; remediation pr-complete-1 shipped; findings left unresolved")
    assert done.record["remediation"]["left"] == "RUSTSEC-2026-0002 in bar 2.0\n"


def test_a_remediation_that_did_not_ship_still_fails_on_a_second_run(repo, gh, shipped, tmp_path, run_log):
    _configure(repo.path, AUDIT)
    units = _Units(repo, gh, status="blocked")

    done = _complete(repo, tmp_path, units)

    assert not done.passed
    assert "; remediation pr-complete-1 blocked: r" in done.line
    log = (tmp_path / "log" / "lifecycle" / "plan_complete.log").read_text()
    assert log.count("RUSTSEC-2026-0001") == 2


def test_a_base_that_moved_on_can_pass_the_second_run_unremediated(repo, gh, shipped, tmp_path, run_log):
    """The unit shipped nothing, but `main` gained the fix meanwhile: the
    second run, not the unit's outcome, is the plan's verdict."""
    _configure(repo.path, AUDIT)
    units = _Units(repo, gh, status="blocked")
    units.on_call = lambda: (repo.path / "fixed").write_text("by someone else")

    done = _complete(repo, tmp_path, units)

    assert done.passed
    assert done.line.endswith("; remediation pr-complete-1 blocked: r")


def test_a_stopped_run_makes_no_remediation(repo, gh, shipped, tmp_path, run_log):
    from reasona import orchestrate

    _configure(repo.path, AUDIT)
    units = _Units(repo, gh)

    done = orchestrate.complete_plan(
        workdir=repo.path, plan_name=PLAN, plan_text="", units=_plan_units("pr-1", "pr-2"),
        scope=["pr-1", "pr-2"], resolved={}, rundir=tmp_path / "log", ship=True, merge=True, stopped=True,
        run_units_fn=units,
    )

    assert not done.passed
    assert units.calls == []


def test_the_remediation_unit_starts_on_a_fresh_allowance(repo, gh, shipped, tmp_path, run_log, monkeypatch):
    _configure(repo.path, AUDIT)
    reset = []
    monkeypatch.setattr(ledger, "reset_allowances", lambda workdir, plan, stages: reset.append(list(stages)))

    _complete(repo, tmp_path, _Units(repo, gh, status="blocked"))

    assert reset == [["pr-complete-1"]]


@pytest.mark.parametrize(("ship", "merge"), [(False, False), (True, False)])
def test_a_run_that_does_not_merge_makes_no_remediation(repo, gh, shipped, tmp_path, run_log, ship, merge):
    _configure(repo.path, AUDIT)
    units = _Units(repo, gh)

    done = _complete(repo, tmp_path, units, ship=ship, merge=merge)

    assert not done.passed
    assert units.calls == []


def test_a_command_over_its_time_limit_makes_no_remediation(repo, gh, shipped, tmp_path, run_log):
    _configure(repo.path, "run_plan:\n  plan_complete: sleep 5\n  plan_complete_timeout_s: 1\n")
    units = _Units(repo, gh)

    done = _complete(repo, tmp_path, units)

    assert not done.passed
    assert units.calls == []


def test_a_later_run_takes_the_next_index_and_counts_the_earlier_merge(repo, gh, shipped, tmp_path, run_log):
    """complete-1 shipped in an earlier run and its merge is the plan's
    last: the command's head is it, and the next unit is complete-2."""
    _configure(repo.path, ENV_DUMP + "    exit 2\n")
    earlier = _commit(repo.path, "earlier-fix")
    gh.merges["https://github.com/o/r/pull/50"] = earlier
    _ship(repo.path, "pr-complete-1", 50)
    units = _Units(repo, gh, status="blocked")

    _complete(repo, tmp_path, units)

    assert units.calls[0][0].index == "complete-2"
    assert (repo.path / "ran").read_text().split("|")[1] == earlier


def test_an_unfinished_remediation_is_resumed_under_its_own_index(repo, gh, shipped, tmp_path, run_log):
    _configure(repo.path, AUDIT)
    ledger.mark_unit_terminal(repo.path, PLAN, "pr-complete-1", status="blocked", reason="gh down")
    units = _Units(repo, gh, status="blocked")

    _complete(repo, tmp_path, units)

    assert units.calls[0][0].index == "complete-1"


def test_the_scanner_runs_the_command_in_the_worktree_on_its_own_head(repo, gh, tmp_path, run_log):
    _configure(
        repo.path,
        "run_plan:\n  plan_complete: |\n"
        "    echo \"$REASONA_PLAN_HEAD_SHA|$REASONA_PLAN_BASE_SHA|$REASONA_SHIPPED_UNITS|$PWD\"\n    exit 3\n",
    )
    tree = tmp_path / "tree"
    _git(repo.path, "worktree", "add", "-q", str(tree))
    fix = _commit(tree, "fix-in-tree")
    scanner = plan_complete.Scanner(
        workdir=repo.path, plan_name=PLAN, log_base=tmp_path / "log",
        env={"REASONA_PLAN_BASE_SHA": "b4se", "REASONA_PLAN_HEAD_SHA": "plan-head", "REASONA_SHIPPED_UNITS": "1,2"},
        unit=plan_complete.Remediation("complete-1"),
    )

    check = scanner(tree)

    assert not check.passed and check.judged
    assert check.name == "plan_complete"
    assert check.detail.startswith("exit 3 in ")
    assert check.output.strip() == f"{fix}|b4se|1,2|{tree.resolve()}"


def test_a_scanner_run_over_its_time_limit_judges_nothing(repo, gh, tmp_path, run_log):
    _configure(repo.path, "run_plan:\n  plan_complete: sleep 5\n  plan_complete_timeout_s: 1\n")
    scanner = plan_complete.Scanner(
        workdir=repo.path, plan_name=PLAN, log_base=tmp_path / "log", env={}, unit=plan_complete.Remediation("complete-1"),
    )

    check = scanner(repo.path)

    assert not check.passed and not check.judged
