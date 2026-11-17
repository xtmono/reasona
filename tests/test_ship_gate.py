import json
import subprocess

from reasona import cycles_log, ship_gate
from reasona.plan_compile import acceptance_path


def _repo(tmp_path, *, files=None, cfg=None):
    for rel, content in (files or {"a.rs": "x\n"}).items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    if cfg:
        (tmp_path / ".reasona").mkdir(exist_ok=True)
        (tmp_path / ".reasona" / "reasona.yml").write_text(cfg)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=tmp_path, check=True,
    )
    return tmp_path


PLAN_NAME = "testplan"


def _write_criteria(workdir, stage, criteria):
    path = acceptance_path(workdir, stage, plan_name=PLAN_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage_name": stage, "criteria": criteria}))


def test_both_clean_passes(tmp_path):
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "true", "expect": "exit0"}])
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert d.passed
    assert [o.name for o in d.outcomes] == ["review", "acceptance"]


def test_failing_review_fails_the_gate(tmp_path):
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "true", "expect": "exit0"}])
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="FAIL")
    assert not d.passed
    assert [o.name for o in d.failures] == ["review"]


def test_failing_acceptance_fails_even_when_review_passed(tmp_path):
    """Conjunction with no weighting -- a thorough review does not excuse a
    criterion the plan itself declared and that does not hold."""
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "false", "expect": "exit0"}])
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert not d.passed
    assert [o.name for o in d.failures] == ["acceptance"]
    assert "AC-1" in d.reason


def test_undeclared_criteria_pass_with_a_warning(tmp_path):
    repo = _repo(tmp_path)
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert d.passed
    ac = [o for o in d.outcomes if o.name == "acceptance"][0]
    assert ac.warning is not None


def test_absent_cycle_verdict_is_reported_as_skipped_not_passed(tmp_path):
    """Silently treating "not asserted" as "passed" is how a gate stops
    meaning anything."""
    repo = _repo(tmp_path)
    d = ship_gate.evaluate(repo, "pr-1")
    review = [o for o in d.outcomes if o.name == "review"][0]
    assert "skipped" in review.detail


def test_verdict_and_acceptance_outcome_are_recorded(tmp_path):
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "false", "expect": "exit0"}])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")

    rows = cycles_log.read_records(repo)
    ship = [r for r in rows if r.get("kind") == "ship"][0]
    accept = [r for r in rows if r.get("kind") == "acceptance"][0]
    assert ship["passed"] is False
    assert ship["gates"] == {"review": True, "acceptance": False}
    assert accept["declared"] is True
    assert accept["criteria"][0]["id"] == "AC-1"


def test_undeclared_criteria_are_still_recorded(tmp_path):
    """Coverage is what decides when this becomes a refusal -- a row never
    written cannot be counted."""
    repo = _repo(tmp_path)
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    accept = [r for r in cycles_log.read_records(repo) if r.get("kind") == "acceptance"][0]
    assert accept["declared"] is False


def test_no_record_suppresses_logging(tmp_path):
    repo = _repo(tmp_path)
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS", record=False)
    assert cycles_log.read_records(repo) == []


def test_cli_exit_codes(tmp_path):
    ok = _repo(tmp_path / "ok")
    _write_criteria(ok, "pr-1", [{"id": "AC-1", "cmd": "true", "expect": "exit0"}])
    assert ship_gate.main(["pr-1", str(ok), PLAN_NAME]) == 0

    bad = _repo(tmp_path / "bad")
    _write_criteria(bad, "pr-1", [{"id": "AC-1", "cmd": "false", "expect": "exit0"}])
    assert ship_gate.main(["pr-1", str(bad), PLAN_NAME]) == 1


def test_both_report_even_after_one_fails(tmp_path):
    """The author should see everything wrong in one round."""
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "false", "expect": "exit0"}])
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="FAIL")
    assert len(d.outcomes) == 2
    assert {o.name for o in d.failures} == {"review", "acceptance"}


def test_the_module_cli_without_a_plan_name_reads_no_criteria(tmp_path):
    """The gate invoked outside a run (a CI call) has no run directory to
    read, which reads the same as a plan that declared none."""
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "false", "expect": "exit0"}])
    assert ship_gate.main(["pr-1", str(repo)]) == 0
    assert ship_gate.main(["pr-1", str(repo), PLAN_NAME]) == 1


_TIMEOUT_PLAN = """\
---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "slow check"
    type: feat
    depends_on: []
    files: [a.rs]
    acceptance:
      - id: AC-1
        cmd: "sleep 3"
        expect: exit0{declared}
---

## PR 1: slow check

- [ ] add a.rs
"""


def _compile_timeout_plan(repo, declared=""):
    from reasona.plan_compile import compile_plan_units

    compile_plan_units(
        _TIMEOUT_PLAN.format(declared=declared), plan_name=PLAN_NAME, description="d",
        workdir=repo, write_legacy_yaml=False,
    )


def test_a_criterion_without_its_own_timeout_follows_the_configured_one(tmp_path):
    """A compiled plan that names no `timeout_s:` must leave the bound to
    `run_plan.acceptance_timeout_s` at gate time. Writing the 600 s
    fallback into the file pinned every such criterion to it, whatever the
    operator configured."""
    repo = _repo(tmp_path, cfg="run_plan:\n  acceptance_timeout_s: 1\n")
    _compile_timeout_plan(repo)
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    # `sleep 3` exits 0, so only the configured 1 s bound can fail it.
    assert [o.name for o in d.failures] == ["acceptance"]


def test_a_timed_out_criterion_says_so_in_the_gates_reason(tmp_path):
    """The fix role reads this reason; "criteria failed" alone sends it
    looking for a failing assertion in a command that only ran out of time."""
    repo = _repo(tmp_path, cfg="run_plan:\n  acceptance_timeout_s: 1\n")
    _compile_timeout_plan(repo)
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert "AC-1 (timed out after 1s)" in d.reason


def test_a_criterion_that_only_fails_names_no_cause(tmp_path):
    repo = _repo(tmp_path)
    _write_criteria(repo, "pr-1", [{"id": "AC-1", "cmd": "false", "expect": "exit0"}])
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert d.reason.endswith("criteria failed: AC-1")


def test_a_criterions_own_timeout_outranks_the_configured_one(tmp_path):
    repo = _repo(tmp_path, cfg="run_plan:\n  acceptance_timeout_s: 1\n")
    _compile_timeout_plan(repo, declared="\n        timeout_s: 30")
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert d.passed


# --- passes reused at the same head ------------------------------------------

def _counting(tmp_path, name, *, passes_when=None):
    """A criterion command that appends to a counter file outside the repo,
    and passes unless `passes_when` names a file that does not exist yet."""
    counter = tmp_path / f"{name}.runs"
    cmd = f"echo x >> {counter}"
    if passes_when is not None:
        cmd += f" && test -e {passes_when}"
    return {"id": name, "cmd": cmd, "expect": "exit0"}, counter


def _runs(counter):
    return len(counter.read_text().splitlines()) if counter.exists() else 0


def _commit(repo, rel="b.rs"):
    (repo / rel).write_text("y\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "next"], cwd=repo, check=True)


def test_a_criterion_that_passed_at_this_head_is_not_run_again(tmp_path):
    repo = _repo(tmp_path / "r")
    ac, counter = _counting(tmp_path, "AC-1")
    _write_criteria(repo, "pr-1", [ac])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert d.passed
    assert _runs(counter) == 1
    assert "already passed" in [o for o in d.outcomes if o.name == "acceptance"][0].detail


def test_a_new_commit_runs_every_criterion_again(tmp_path):
    repo = _repo(tmp_path / "r")
    ac, counter = _counting(tmp_path, "AC-1")
    _write_criteria(repo, "pr-1", [ac])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    _commit(repo)
    assert ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS").passed
    assert _runs(counter) == 2


def test_only_the_criterion_that_failed_runs_again_at_the_same_head(tmp_path):
    repo = _repo(tmp_path / "r")
    marker = tmp_path / "fixed"
    ok, ok_counter = _counting(tmp_path, "AC-1")
    flaky, flaky_counter = _counting(tmp_path, "AC-2", passes_when=marker)
    _write_criteria(repo, "pr-1", [ok, flaky])
    assert not ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS").passed
    marker.write_text("")
    d = ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert d.passed
    assert (_runs(ok_counter), _runs(flaky_counter)) == (1, 2)


def test_a_changed_command_under_the_same_id_runs_again(tmp_path):
    repo = _repo(tmp_path / "r")
    ac, counter = _counting(tmp_path, "AC-1")
    _write_criteria(repo, "pr-1", [ac])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    _write_criteria(repo, "pr-1", [{**ac, "cmd": ac["cmd"] + " && true"}])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert _runs(counter) == 2


def test_run_all_ignores_earlier_passes(tmp_path):
    """The `ship-gate` command runs every criterion, as it always has."""
    repo = _repo(tmp_path / "r")
    ac, counter = _counting(tmp_path, "AC-1")
    _write_criteria(repo, "pr-1", [ac])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    ship_gate.evaluate(
        repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS", reuse=ship_gate.AcceptanceReuse.NONE,
    )
    assert _runs(counter) == 2


def test_a_reused_pass_is_recorded_as_reused(tmp_path):
    repo = _repo(tmp_path / "r")
    ac, _ = _counting(tmp_path, "AC-1")
    _write_criteria(repo, "pr-1", [ac])
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    rows = [json.loads(l) for l in (repo / ".reasona" / "log" / "cycles.jsonl").read_text().splitlines()]
    acceptance_rows = [r for r in rows if r["kind"] == "acceptance"]
    assert [c.get("reused", False) for c in acceptance_rows[-1]["criteria"]] == [True]
    assert [c.get("reused", False) for c in acceptance_rows[0]["criteria"]] == [False]


def test_saving_passes_keeps_the_units_other_progress(tmp_path):
    """The final audit's checkpoint lives in the same `progress` dict."""
    from reasona import ledger

    repo = _repo(tmp_path / "r")
    ac, _ = _counting(tmp_path, "AC-1")
    _write_criteria(repo, "pr-1", [ac])
    ledger.save_progress(repo, PLAN_NAME, "pr-1", {"final_audit_clean_sha": "abc"})
    ship_gate.evaluate(repo, "pr-1", plan_name=PLAN_NAME, cycle_verdict="PASS")
    assert ledger.load_progress(repo, PLAN_NAME, "pr-1")["final_audit_clean_sha"] == "abc"
