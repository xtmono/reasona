import subprocess

from reasona.plan.format_gate import advisories, gate

VALID = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
---

## PR 1: Add a feature

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""

# Two units whose only shared file is a doc, with an edge between them.
DOC_EDGE = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add a feature"
    files: [docs/a.md]
  - index: 2
    title: "Add another"
    depends_on: [1]
    files: [docs/a.md]
---
""" + "".join(
    f"""
## PR {i}: {t}

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""
    for i, t in ((1, "Add a feature"), (2, "Add another"))
)


def test_advisories_carry_the_plan_checks_advisories(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text(DOC_EDGE, encoding="utf-8")
    assert any("PR 2 depends_on 1 shares only non-source" in a for a in advisories(p, tmp_path))


#: Two units sharing an extensionless file, with no edge between them.
SHARED_MAKEFILE = DOC_EDGE.replace("docs/a.md", "Makefile").replace("    depends_on: [1]\n", "")


def _plan_beside_a_repo_holding_makefile(tmp_path):
    """The plan sits outside the repository, so only the passed root can
    tell that `Makefile` is a file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Makefile").write_text("all:\n")
    p = tmp_path / "plans" / "plan.md"
    p.parent.mkdir()
    p.write_text(SHARED_MAKEFILE, encoding="utf-8")
    return p, repo


def test_advisories_judge_shared_files_against_the_workdir(tmp_path):
    p, repo = _plan_beside_a_repo_holding_makefile(tmp_path)
    assert any("share non-source ['Makefile']" in a for a in advisories(p, repo))


def test_the_gate_judges_shared_files_against_the_repo_root(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    p, repo = _plan_beside_a_repo_holding_makefile(tmp_path)
    assert any("share non-source ['Makefile']" in a for a in gate(p, repo)["advisories"])


def test_a_clean_plan_has_no_advisories(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text(VALID, encoding="utf-8")
    assert advisories(p, tmp_path) == []


def test_a_well_formed_plan_passes_the_gate_even_with_lint_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    p = tmp_path / "plan.md"
    p.write_text(VALID, encoding="utf-8")
    r = gate(str(p), repo_root=str(tmp_path))
    assert r["verdict"] == "PASS"
    assert r["lint"]["ok"] is True
    assert r["lint"]["tool"] is None


def test_a_structurally_broken_plan_fails_the_gate_regardless_of_lint(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    p = tmp_path / "plan.md"
    p.write_text("# no frontmatter here\n", encoding="utf-8")
    r = gate(str(p), repo_root=str(tmp_path))
    assert r["verdict"] == "FAIL"


def test_repo_root_defaults_to_the_git_toplevel_when_omitted(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True)
    monkeypatch.setattr("shutil.which", lambda name: None)
    p = tmp_path / "plan.md"
    p.write_text(VALID, encoding="utf-8")
    r = gate(str(p))
    assert r["verdict"] == "PASS"


def test_a_lint_failure_attributable_to_the_plan_fails_the_gate(tmp_path, monkeypatch):
    def fake_which(name):
        return "/usr/bin/markdownlint-cli2" if name == "markdownlint-cli2" else None

    def fake_run(cmd, cwd, capture_output, text, timeout, check):
        return subprocess.CompletedProcess(cmd, 1, stdout="plan.md:3 MD013 line too long", stderr="")

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr("subprocess.run", fake_run)
    p = tmp_path / "plan.md"
    p.write_text(VALID, encoding="utf-8")
    r = gate(str(p), repo_root=str(tmp_path))
    assert r["verdict"] == "FAIL"
    assert r["lint"]["ok"] is False
