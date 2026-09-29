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
- [ ] move the content-store section out of {files}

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


def _referenced_doc_repo(tmp_path):
    """A repo whose `docs/deployment.md` another file points at."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## Content store\nsome text\n")
    (repo / "config").mkdir()
    (repo / "config" / "engine_boot.yaml").write_text("# see docs/deployment.md\n")
    _commit_all(repo)
    return repo


def test_no_advisory_when_the_pr_only_edits_the_doc(tmp_path):
    """project-d plan 04: nine advisories on PRs that edit a referenced
    doc in place. A pointer to a doc nobody moves out of cannot dangle."""
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "move the content-store section out of", "add a retention note to"))

    assert doc_move_check.check(str(plan), repo) == []


def test_a_move_stated_in_korean_across_wrapped_lines_is_flagged(tmp_path):
    """project-e plan 60 PR 6's own wording: the verb sits two lines below the
    doc's path in one list item."""
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "move the content-store section out of docs/deployment.md",
        "콘텐츠 계약을 새 문서로 정리한다. 대상은 `docs/deployment.md`의\n      콘텐츠 저장소 배포 절 계열이며,\n"
        "      그 절을 새 문서로 옮긴다."))

    [advisory] = doc_move_check.check(str(plan), repo)
    assert "`docs/deployment.md`" in advisory and "config/engine_boot.yaml" in advisory


def test_a_deletion_named_only_in_rollback_is_no_advisory(tmp_path):
    """Rollback undoes the PR; it never describes what the PR itself removes."""
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "move the content-store section out of", "add a retention note to").replace(
        "**Rollback**: revert", "**Rollback**: delete the note from docs/deployment.md"))

    assert doc_move_check.check(str(plan), repo) == []


def test_a_verb_inside_a_path_is_no_move(tmp_path):
    """project-e plan 63 PR 7 files renamed keys under `docs/retired-keys.md`;
    the doc's own name is not the PR saying it retires anything."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "retired-keys.md").write_text("# Retired keys\n")
    (repo / "README.md").write_text("see docs/retired-keys.md\n")
    _commit_all(repo)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/retired-keys.md").replace(
        "move the content-store section out of", "list the old key names in"))

    assert doc_move_check.check(str(plan), repo) == []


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


def _edited_doc_repo(tmp_path, referencing: str):
    """A repo whose `base` branch has the full doc, and whose HEAD removed
    the `## Ports` section (heading, `PORT_TABLE` term, §2.1)."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text(
        "# Deployment\n\n## 1.1 Build\nkeep\n\n## 2.1 Ports\nsee `PORT_TABLE`\n"
    )
    (repo / "a.md").write_text(referencing)
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## 1.1 Build\nkeep\n")
    _commit_all(repo)
    return repo


def test_suspect_references_flag_only_what_points_at_removed_content(tmp_path):
    """62-dev, project-e plan 62 PR 8: a settled doc had 115 referencing files, and
    the audit was shown the first 10 lines. A path-only reference cannot
    dangle while the doc exists; only one pointing INTO it can. Those are
    found mechanically, and every one of them is returned."""
    repo = _edited_doc_repo(tmp_path, (
        "see docs/deployment.md\n"
        "see docs/deployment.md#11-build\n"
        "see docs/deployment.md#21-ports\n"
        "see docs/deployment.md §2.1\n"
        "see docs/deployment.md for `PORT_TABLE`\n"
    ))

    suspects, total = doc_move_check.suspect_references(repo, "base", "docs/deployment.md", ["a.md"])

    assert total == 5
    assert suspects == [
        "a.md:3: see docs/deployment.md#21-ports",
        "a.md:4: see docs/deployment.md §2.1",
        "a.md:5: see docs/deployment.md for `PORT_TABLE`",
    ]


def test_suspect_references_are_never_capped(tmp_path):
    repo = _edited_doc_repo(tmp_path, "".join(f"docs/deployment.md#21-ports {n}\n" for n in range(40)))

    suspects, total = doc_move_check.suspect_references(repo, "base", "docs/deployment.md", ["a.md"])

    assert len(suspects) == total == 40


def test_suspect_references_skip_a_longer_path(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see old/docs/deployment.md#21-ports\n")

    assert doc_move_check.suspect_references(repo, "base", "docs/deployment.md", ["a.md"]) == ([], 0)


def test_check_diff_names_only_the_lines_pointing_at_removed_content(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md\nsee docs/deployment.md#21-ports\n")

    suspects = doc_move_check.check_diff(["docs/deployment.md"], repo, "base", "docs/deployment.md")

    assert suspects == ["a.md:2: see docs/deployment.md#21-ports"]
    assert doc_move_check.suspect_file(suspects[0]) == "a.md"
    assert "a.md:2: see docs/deployment.md#21-ports" in doc_move_check.diff_message(
        "PR 1", "docs/deployment.md", suspects,
    )


def test_check_diff_is_silent_when_every_reference_names_only_the_path(tmp_path):
    """62-1-dev, project-e plan 62-1 PR 2: nine files named the doc by path, none
    pointed into removed content, and the unit failed on the finding."""
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md\n")

    assert doc_move_check.check_diff(["docs/deployment.md"], repo, "base", "docs/deployment.md") == []


def _plans_repo(tmp_path):
    """`docs/plans/` holds the running plan and a merged one that cites the
    doc's `## Ports` section; `notes.md` outside it cites the same."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## Ports\nkept\n")
    (repo / "docs" / "plans" / "60-merged.md").write_text("see docs/deployment.md#ports\n")
    (repo / "notes.md").write_text("see docs/deployment.md#ports\n")
    _commit_all(repo)
    return repo


def test_a_sibling_plan_document_is_never_a_referencer(tmp_path):
    """62-1-dev, project-e plan 62-1 PR 2: merged plans under `docs/plans/` were
    named as files to add, and the repository forbids editing them."""
    repo = _plans_repo(tmp_path)

    refs = doc_move_check.referencers(
        repo, "docs/deployment.md", ["docs/deployment.md"], plan_path="docs/plans/62-1-running.md",
    )

    assert refs == ["notes.md"]


def test_a_plan_at_the_repository_root_excludes_only_itself(tmp_path):
    repo = _plans_repo(tmp_path)

    refs = doc_move_check.referencers(repo, "docs/deployment.md", ["docs/deployment.md"], plan_path="plan.md")

    assert refs == ["docs/plans/60-merged.md", "notes.md"]


def _runbook_repo(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "runbook").mkdir(parents=True)
    (repo / "docs" / "alert.md").write_text("# Alert\n")
    (repo / "docs" / "runbook" / "on-call.md").write_text("see docs/alert.md#routing\n")
    (repo / "notes.md").write_text("see docs/alert.md#routing\n")
    _commit_all(repo)
    return repo


def test_a_file_under_a_declared_directory_or_glob_is_declared(tmp_path):
    """62-1-dev, project-e plan 62-1 PR 2: `files:` declared `docs/runbook/`, and
    the files under it were still named as referencers to add -- a finding
    dev could not fix."""
    repo = _runbook_repo(tmp_path)

    for entry in ("docs/runbook/", "docs/runbook/*.md"):
        refs = doc_move_check.referencers(repo, "docs/alert.md", ["docs/alert.md", entry])

        assert refs == ["notes.md"], entry


def test_a_directory_declaration_covers_nothing_outside_it(tmp_path):
    repo = _runbook_repo(tmp_path)

    refs = doc_move_check.referencers(repo, "docs/alert.md", ["docs/alert.md", "docs/run/", "docs/*.txt"])

    assert refs == ["docs/runbook/on-call.md", "notes.md"]
