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


def test_refine_plan_returns_zero_on_convergence(tmp_path, monkeypatch, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(
        orchestrate, "dispatch_role",
        lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS,
    )
    rc = cli.main(["refine-plan", str(plan), "--workdir", str(tmp_path)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "outcome: CONVERGED" in err


def test_refine_plan_returns_nonzero_when_aborted(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text("\n", encoding="utf-8")
    rc = cli.main(["refine-plan", str(plan), "--workdir", str(tmp_path)])
    assert rc == 1


def test_refine_plan_refuses_a_second_run_already_in_progress(tmp_path, capsys):
    from reasona import run_lock

    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    with run_lock.acquire(tmp_path, "plan", "refine-plan"):
        rc = cli.main(["refine-plan", str(plan), "--workdir", str(tmp_path)])
    assert rc == 1
    assert "already running against plan" in capsys.readouterr().err


def test_review_flag_is_repeatable():
    parser = cli.build_parser()
    args = parser.parse_args(["refine-plan", "plan.md", "--review", "claude:opus:high", "--review", "codex:gpt-5.6-sol"])
    assert args.review == ["claude:opus:high", "codex:gpt-5.6-sol"]


def test_workdir_defaults_to_none_and_resolves_to_cwd():
    # reasona's own cli.py resolves --workdir=None to cwd centrally in
    # _workdir(), unlike the former standalone reasona-plan cli.py which
    # defaulted the argparse value itself to ".".
    parser = cli.build_parser()
    args = parser.parse_args(["refine-plan", "plan.md"])
    assert args.workdir is None


def test_max_cycles_defaults_to_unpinned_not_to_a_number():
    """The flag defaults to `None`, not to 8: a number here would be
    indistinguishable from an operator typing `--max-cycles 8`, and
    `orchestrate.run()` reads that as "pin this run", switching off the
    per-cycle `refine_plan.plan_cycles` read. The 8 lives in
    `config_file.DEFAULT_LIMITS` instead."""
    parser = cli.build_parser()
    args = parser.parse_args(["refine-plan", "plan.md"])
    assert args.max_cycles is None
    assert config_file.REFINE_PLAN_DEFAULTS["cycles"] == 8

    assert parser.parse_args(["refine-plan", "plan.md", "--max-cycles", "12"]).max_cycles == 12


def test_refine_plan_passes_its_profile_flag_to_the_run(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(VALID_PLAN, encoding="utf-8")
    seen: dict = {}
    real_run = orchestrate.run

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real_run(*args, **kwargs)

    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(orchestrate, "run", spy)
    monkeypatch.setattr(
        orchestrate, "dispatch_role",
        lambda *, role, **kw: REVIEW_PASS if role == "plan_reviewer" else DEV_PASS,
    )

    assert cli.main(["refine-plan", str(plan), "--workdir", str(tmp_path), "--profile", "default-plan"]) == 0
    assert seen["profile_flag"] == "default-plan"


def test_the_profile_flag_is_unset_unless_given():
    parser = cli.build_parser()
    assert parser.parse_args(["refine-plan", "plan.md"]).profile is None
    assert parser.parse_args(["make-prd", "prd.md"]).profile is None
