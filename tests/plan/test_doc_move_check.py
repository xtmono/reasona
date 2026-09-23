import subprocess

from reasona.plan import doc_move_check

PLAN_TEMPLATE = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Move the content-store section"
    type: docs
    depends_on: []
    files: [{files}]
---

## PR 1: Move the content-store section

**Items**:
- [ ] move it

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)


def _init_repo(repo):
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")


def _commit_all(repo):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def test_flags_a_reference_outside_the_units_declared_files(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## Content store\nsome text\n")
    (repo / "config").mkdir()
    (repo / "config" / "engine_boot.yaml").write_text(
        "# content store, referenced from docs/deployment.md's content-store section\nkey: value\n"
    )
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))

    advisories = doc_move_check.check(str(plan), repo)

    assert len(advisories) == 1
    assert "docs/deployment.md" in advisories[0]
    assert "config/engine_boot.yaml" in advisories[0]
    assert "PR 1" in advisories[0]


def test_no_advisory_when_the_referencer_is_already_declared(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "config").mkdir()
    (repo / "config" / "engine_boot.yaml").write_text("# see docs/deployment.md\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md, config/engine_boot.yaml"))

    assert doc_move_check.check(str(plan), repo) == []


def test_no_advisory_when_the_doc_does_not_exist_yet(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "config").mkdir()
    (repo / "config" / "engine_boot.yaml").write_text("# see docs/new-doc.md\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/new-doc.md"))

    assert doc_move_check.check(str(plan), repo) == []


def test_a_longer_path_that_merely_contains_the_doc_path_is_not_flagged(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "docs" / "deployment.md.bak").write_text("stale backup, mentions docs/deployment.md.bak\n")
    (repo / "old").mkdir()
    (repo / "old" / "docs").mkdir()
    (repo / "old" / "docs" / "deployment.md").write_text("see old/docs/deployment.md for history\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))

    assert doc_move_check.check(str(plan), repo) == []


def test_no_manifest_returns_no_advisories(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "README.md").write_text("readme\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text("not a strict plan\n")

    assert doc_move_check.check(str(plan), repo) == []


def test_no_advisory_when_the_only_referencer_is_the_running_plan_document(tmp_path):
    # project-d incident (2026-09-21): the plan document that describes
    # this very unit inevitably contains the doc's own path -- its `files:`
    # manifest line for this PR and for any sibling PR that also declares
    # it, plus any Item prose instructing the doc be edited. None of that
    # is a dangling pointer; it is the plan authoring itself, not a file
    # this PR's diff will ship.
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "README.md").write_text("# Readme\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="README.md"))
    _commit_all(repo)  # ship-plan commits the plan document itself

    assert doc_move_check.check(str(plan), repo) == []


def test_a_real_external_referencer_is_still_flagged_even_when_the_plan_also_mentions_the_doc(tmp_path):
    # Excluding the plan document must not swallow a genuine dangling
    # pointer living in some OTHER file, even though the plan text itself
    # also happens to mention the same doc path.
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "README.md").write_text("# Readme\n")
    (repo / "config").mkdir()
    (repo / "config" / "engine_boot.yaml").write_text("# see README.md's content-store section\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="README.md"))
    _commit_all(repo)

    advisories = doc_move_check.check(str(plan), repo)

    assert len(advisories) == 1
    assert "config/engine_boot.yaml" in advisories[0]
    assert "plan.md" not in advisories[0]


def test_non_doc_files_are_never_checked(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "lib.rs").write_text("fn main() {}\n")
    (repo / "other.rs").write_text("// src/lib.rs\n")
    _commit_all(repo)

    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="src/lib.rs"))

    assert doc_move_check.check(str(plan), repo) == []


def test_diff_removes_content_true_when_a_line_is_deleted(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nold content\n")
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    _git(repo, "commit", "-aqm", "move the section out")

    assert doc_move_check.diff_removes_content(repo, "base", "docs/deployment.md") is True


def test_diff_removes_content_false_for_a_pure_addition(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nold content\n")
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nold content\n\nmore content\n")
    _git(repo, "commit", "-aqm", "append, nothing removed")

    assert doc_move_check.diff_removes_content(repo, "base", "docs/deployment.md") is False


def test_diff_removes_content_fails_open_on_an_unresolvable_base(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    _commit_all(repo)

    assert doc_move_check.diff_removes_content(repo, "no-such-branch", "docs/deployment.md") is True


def test_diff_fingerprint_matches_across_calls_when_the_diff_is_unchanged(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nold text\n")
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nnew text\n")
    _git(repo, "commit", "-aqm", "reword in place")

    first = doc_move_check.diff_fingerprint(repo, "base", "docs/deployment.md")
    second = doc_move_check.diff_fingerprint(repo, "base", "docs/deployment.md")
    assert first == second
    assert first != ""


def test_diff_fingerprint_changes_when_a_later_edit_removes_more(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nold text\n\nkeep\n")
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nnew text\n\nkeep\n")
    _git(repo, "commit", "-aqm", "reword in place")
    before = doc_move_check.diff_fingerprint(repo, "base", "docs/deployment.md")

    (repo / "docs" / "deployment.md").write_text("# Deployment\n\nnew text\n")
    _git(repo, "commit", "-aqm", "remove another line")
    after = doc_move_check.diff_fingerprint(repo, "base", "docs/deployment.md")

    assert before != after


def test_diff_fingerprint_is_empty_on_an_unresolvable_base(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    _commit_all(repo)

    assert doc_move_check.diff_fingerprint(repo, "no-such-branch", "docs/deployment.md") == ""


def test_reference_lines_quotes_each_referencing_line_with_its_location(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "config.yaml").write_text("key: 1\n# see docs/deployment.md#ports\n")
    _commit_all(repo)

    lines = doc_move_check.reference_lines(repo, "docs/deployment.md", ["config.yaml"], limit=10)

    assert lines == ["config.yaml:2: # see docs/deployment.md#ports"]


def test_reference_lines_skips_a_longer_path_and_stops_at_the_limit(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "a.md").write_text(
        "see old/docs/deployment.md\n"
        "see docs/deployment.md one\n"
        "see docs/deployment.md two\n"
        "see docs/deployment.md three\n"
    )
    _commit_all(repo)

    lines = doc_move_check.reference_lines(repo, "docs/deployment.md", ["a.md"], limit=2)

    assert lines == ["a.md:2: see docs/deployment.md one", "a.md:3: see docs/deployment.md two"]
