import json
import subprocess
from pathlib import Path

import pytest

from reasona import cli, gh_pr, plan_report, report_calibration
from reasona.plan_compile import PRUnit
from reasona.report_calibration import Origin

PLAN = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add the widget"
    type: feat
    depends_on: []
    files: [src/lib.rs, src/dir/]
  - index: 2
    title: "Add the gadget"
    type: feat
    depends_on: [1]
    files: [src/gadget.rs]
---

## PR 1: Add the widget

**Items**:
- [ ] add `present_fn`, `gone_fn` and `never_fn`
- [ ] give `Widget.shape` a default

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert

## PR 2: Add the gadget

**Items**:
- [ ] add `gadget_fn`, retire `src/old.rs` and `src/deep.rs`, never add `src/none.rs`
- [ ] follow `docs/plans/02-draft.md`; document `txt_only_fn`

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path) -> Path:
    """`gone_fn`, `shape`, `src/old.rs` and `crates/core/src/deep.rs`
    existed once and are gone; `present_fn`/`gadget_fn` exist;
    `never_fn`, `Widget` and `src/none.rs` only ever appear in the plan,
    which identifier lookup leaves out; `docs/plans/02-draft.md` exists and
    counts as its own evidence; `txt_only_fn` lives only in a tracked
    `.txt`, a type the report does not read."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "crates" / "core" / "src").mkdir(parents=True)
    (root / "docs" / "plans").mkdir(parents=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "Test"]):
        _git(root, *args)
    (root / "src" / "old.rs").write_text("fn gone_fn() {}\nfn shape() {}\n", encoding="utf-8")
    (root / "crates" / "core" / "src" / "deep.rs").write_text("fn deep() {}\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "old")
    (root / "src" / "old.rs").unlink()
    (root / "crates" / "core" / "src" / "deep.rs").unlink()
    (root / "src" / "lib.rs").write_text("fn present_fn() {}\n", encoding="utf-8")
    (root / "src" / "gadget.rs").write_text("fn gadget_fn() {}\n", encoding="utf-8")
    (root / "notes.txt").write_text("call txt_only_fn first\n", encoding="utf-8")
    (root / "docs" / "plans" / "01-sample.md").write_text(PLAN, encoding="utf-8")
    (root / "docs" / "plans" / "02-draft.md").write_text("no manifest here\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "new")
    return root


def _ledger(repo: Path, stage: str, **record) -> None:
    unit = repo / ".reasona" / "log" / "dev" / "01-sample" / stage
    unit.mkdir(parents=True, exist_ok=True)
    (unit / "ledger.json").write_text(json.dumps(record), encoding="utf-8")


def _absent(c) -> set[str]:
    return {n for p in c.plans for ns in p.absent.values() for n in ns}


def test_absent_names_split_by_whether_history_ever_had_them(repo):
    c = report_calibration.calibrate(repo)

    assert [p.plan for p in c.plans] == ["01-sample.md"]
    assert c.skipped[0].startswith("02-draft.md")
    assert _absent(c) == {
        "gone_fn", "never_fn", "Widget.shape", "src/old.rs", "src/deep.rs", "src/none.rs", "txt_only_fn",
    }
    assert c.origins["gone_fn"] is Origin.EXISTED
    assert c.origins["Widget.shape"] is Origin.LAST_SEGMENT
    # Written in a committed plan, but a plan naming a name is not the name existing.
    assert c.origins["never_fn"] is Origin.NEVER


def test_a_path_is_looked_up_among_the_paths_history_touched(repo):
    c = report_calibration.calibrate(repo)

    assert c.origins["src/old.rs"] is Origin.EXISTED
    assert c.origins["src/deep.rs"] is Origin.EXISTED  # cited from below its repository root
    assert c.origins["src/none.rs"] is Origin.NEVER
    # In the tree today, in a file the report does not read.
    assert c.origins["txt_only_fn"] is Origin.UNSEARCHED


def test_a_name_the_plans_own_commit_held_is_set_apart_as_removed(repo):
    """`present_fn` was in the tree the plan was committed against, so its
    deletion is a cited name gone, not a promise missed -- the split
    run-plan's report makes. `never_fn`, added after the plan and deleted
    again, is the drift EXISTED is left to name."""
    (repo / "src" / "lib.rs").write_text("fn other() {}\n", encoding="utf-8")
    (repo / "src" / "later.rs").write_text("fn never_fn() {}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "later")
    (repo / "src" / "later.rs").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "gone")

    c = report_calibration.calibrate(repo)

    assert c.plans[0].removed == {"1": ["present_fn"]}
    assert "present_fn" not in _absent(c)
    assert "present_fn" not in c.origins
    assert c.origins["never_fn"] is Origin.EXISTED
    assert "1 removed after their plan's commit" in report_calibration.render(c)


def test_scope_leaves_out_a_file_a_declared_directory_covers(repo, monkeypatch):
    _ledger(repo, "pr-1", status="shipped", pr_url="https://github.com/o/r/pull/7")
    _ledger(repo, "pr-2", status="blocked", pr_url="https://github.com/o/r/pull/8")

    def _files(workdir, number):
        assert number == 7, "a unit that did not ship is not measured"
        return {"src/lib.rs", "src/dir/x.rs", "src/extra.rs"}

    monkeypatch.setattr(gh_pr, "pr_changed_files", _files)

    c = report_calibration.calibrate(repo)

    assert c.measured_units == 1
    assert [(u.stage, u.undeclared) for u in c.units] == [("pr-1", ["src/extra.rs"])]


def test_a_unit_whose_pr_files_cannot_be_read_is_listed_not_measured(repo, monkeypatch):
    _ledger(repo, "pr-1", status="shipped", pr_url="https://github.com/o/r/pull/7")
    monkeypatch.setattr(gh_pr, "pr_changed_files", lambda workdir, number: set())

    c = report_calibration.calibrate(repo)

    assert c.measured_units == 0
    assert c.units == []
    assert c.unreadable == ["01-sample/pr-1: gh returned no files"]


def test_completeness_many_reads_the_repository_once_and_leaves_every_plan_out(tmp_path, monkeypatch):
    plan_a, plan_b = tmp_path / "a.md", tmp_path / "b.md"
    plan_a.write_text("names `only_in_b`\n", encoding="utf-8")
    plan_b.write_text("mentions only_in_b\n", encoding="utf-8")
    unit = PRUnit(index="1", title="t", section="Add `only_in_b`.")
    reads = []
    real = plan_report._corpus_text
    monkeypatch.setattr(plan_report, "_corpus_text", lambda *a: reads.append(1) or real(*a))

    many = plan_report.completeness_many(tmp_path, [([unit], plan_a), ([unit], plan_b)])

    assert len(reads) == 1
    assert [r.absent for r in many] == [{"1": ["only_in_b"]}, {"1": ["only_in_b"]}]
    # One plan at a time, the other plan still counts as evidence.
    assert plan_report.completeness(tmp_path, [unit], plan_path=plan_a).clean


def test_cli_prints_both_halves(repo, monkeypatch, capsys):
    _ledger(repo, "pr-1", status="shipped", pr_url="https://github.com/o/r/pull/7")
    monkeypatch.setattr(gh_pr, "pr_changed_files", lambda workdir, number: {"src/lib.rs", "src/extra.rs"})

    assert cli.main(["calibrate-report", "--workdir", str(repo)]) == 0

    out = capsys.readouterr().out
    assert "completeness -- 1 plan(s) in docs/plans" in out
    assert "7 absent" in out
    assert "01-sample.md: never_fn, src/none.rs" in out
    assert "1 of 1 unit(s) (100.0%) touched 1 undeclared source or workflow file(s)" in out
