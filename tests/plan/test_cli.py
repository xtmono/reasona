from reasona import cli, config_file
from reasona.plan import orchestrate

VALID_PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
    type: feat
    depends_on: []
    files: [src/x.py]
---

## PR 1: Add a feature

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""

REVIEW_PASS = """=== reasona-plan-review RESULT ===
VERDICT: PASS
BLOCKING:
NON_BLOCKING:
=== END ==="""

DEV_PASS = """=== reasona-plan-dev RESULT ===
RESULT: PASS
CHANGES: fixed it
CONFLICT: none
ESCALATED: none
SCOPE: n/a
=== END ==="""


def test_make_plan_returns_zero_on_convergence(tmp_path, monkeypatch, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(
        orchestrate, "dispatch_role",
        lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS,
    )
    rc = cli.main(["make-plan", str(plan), "--workdir", str(tmp_path)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "outcome: CONVERGED" in err


def test_make_plan_returns_nonzero_when_aborted(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text("\n", encoding="utf-8")
    rc = cli.main(["make-plan", str(plan), "--workdir", str(tmp_path)])
    assert rc == 1


def test_make_plan_refuses_a_second_run_already_in_progress(tmp_path, capsys):
    from reasona import run_lock

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    with run_lock.acquire(tmp_path, "plan", "make-plan"):
        rc = cli.main(["make-plan", str(plan), "--workdir", str(tmp_path)])
    assert rc == 1
    assert "already running against plan" in capsys.readouterr().err


def test_review_flag_is_repeatable():
    parser = cli.build_parser()
    args = parser.parse_args(["make-plan", "plan.md", "--review", "claude:opus:high", "--review", "codex:gpt-5.6-sol"])
    assert args.review == ["claude:opus:high", "codex:gpt-5.6-sol"]


def test_workdir_defaults_to_none_and_resolves_to_cwd():
    # reasona's own cli.py resolves --workdir=None to cwd centrally in
    # _workdir(), unlike the former standalone reasona-plan cli.py which
    # defaulted the argparse value itself to ".".
    parser = cli.build_parser()
    args = parser.parse_args(["make-plan", "plan.md"])
    assert args.workdir is None


def test_max_cycles_defaults_to_unpinned_not_to_a_number():
    """The flag defaults to `None`, not to 8: a number here would be
    indistinguishable from an operator typing `--max-cycles 8`, and
    `orchestrate.run()` reads that as "pin this run", switching off the
    per-cycle `make_plan.plan_cycles` read. The 8 lives in
    `config_file.DEFAULT_LIMITS` instead."""
    parser = cli.build_parser()
    args = parser.parse_args(["make-plan", "plan.md"])
    assert args.max_cycles is None
    assert config_file.MAKE_PLAN_DEFAULTS["cycles"] == 8

    assert parser.parse_args(["make-plan", "plan.md", "--max-cycles", "12"]).max_cycles == 12
