import subprocess

from reasona.plan import doc_move_check
from reasona.plan_compile import PRUnit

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


def _plan_in_a_run_worktree(tmp_path):
    """refine-plan's shape: the plan it checks is the copy in its run
    worktree, and the files it reads are the operator's checkout. A plan
    beside it under `docs/plans/` cites the moved document too."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "docs" / "plans" / "60-merged.md").write_text("see docs/deployment.md\n")
    (repo / "notes.md").write_text("see docs/deployment.md\n")
    (repo / "docs" / "plans" / "62-running.md").write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))
    _commit_all(repo)
    run = repo / ".worktrees" / "62-running" / "_run"
    _git(repo, "worktree", "add", "-q", str(run))
    return repo, run / "docs" / "plans" / "62-running.md"


def test_a_plan_beside_the_run_worktrees_copy_is_never_a_referencer(tmp_path):
    """project-e plan 66 refine-plan: the plan's path was taken against the
    operator's checkout, so the copy in the run worktree read as
    `.worktrees/.../_run/docs/plans/...`, and every plan under `docs/plans/`
    was listed as a referencer (a replay: 478 cited places, 382 without)."""
    repo, plan = _plan_in_a_run_worktree(tmp_path)

    advisories = doc_move_check.check(str(plan), repo)

    assert len(advisories) == 1
    assert "notes.md" in advisories[0]
    assert "60-merged.md" not in advisories[0]


def test_a_plan_outside_any_checkout_takes_its_path_against_workdir(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "docs" / "plans" / "60-merged.md").write_text("see docs/deployment.md\n")
    (repo / "notes.md").write_text("see docs/deployment.md\n")
    plan = repo / "docs" / "plans" / "62-running.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))
    _commit_all(repo)

    advisories = doc_move_check.check(str(plan), repo)

    assert len(advisories) == 1
    assert "notes.md" in advisories[0]
    assert "60-merged.md" not in advisories[0]


def test_a_workdir_below_the_checkout_top_still_excludes_the_plans(tmp_path):
    """Paths are read against `workdir`, so the plan's must be too, even
    when `workdir` is a directory inside the checkout."""
    top = tmp_path / "top"
    _init_repo(top)
    repo = top / "sub"
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "deployment.md").write_text("# Deployment\n")
    (repo / "docs" / "plans" / "60-merged.md").write_text("see docs/deployment.md\n")
    (repo / "notes.md").write_text("see docs/deployment.md\n")
    plan = repo / "docs" / "plans" / "62-running.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))
    _commit_all(top)

    advisories = doc_move_check.check(str(plan), repo)

    assert len(advisories) == 1
    assert "notes.md" in advisories[0]
    assert "60-merged.md" not in advisories[0]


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


#: Latin-1 text, as an external source copied verbatim holds it: `0xa0` is
#: not UTF-8 (project-d plan 08 PR 1, `iban-registry-v101.txt`). The
#: Korean line is valid UTF-8 and must survive the same decode.
_NON_UTF8 = "caf\xa0e\n".encode("latin-1") + "한글 줄\n".encode("utf-8")


def test_diff_removes_content_reads_a_moved_non_utf8_file(tmp_path):
    """A text file git diffs (not `Binary files differ`) whose bytes are
    not UTF-8: the move removes every line from the old path and adds them
    at the new one."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "tests").mkdir()
    (repo / "tests" / "registry.txt").write_bytes(_NON_UTF8)
    _commit_all(repo)
    _git(repo, "branch", "base")
    _git(repo, "mv", "tests", "conformance")
    _git(repo, "commit", "-qm", "move tests/ to conformance/")

    assert doc_move_check.diff_removes_content(repo, "base", "tests/registry.txt") is True
    assert doc_move_check.diff_removes_content(repo, "base", "conformance/registry.txt") is False


def test_diff_removes_content_false_for_an_addition_to_a_non_utf8_file(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "registry.txt").write_bytes(_NON_UTF8)
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "registry.txt").write_bytes(_NON_UTF8 + b"more\xa0\n")
    _git(repo, "commit", "-aqm", "append, nothing removed")

    assert doc_move_check.diff_removes_content(repo, "base", "registry.txt") is False


def test_a_removed_heading_of_a_non_utf8_doc_is_broken(tmp_path):
    """The merge-base text is decoded the way the HEAD text is, so a
    heading holding a non-UTF-8 byte is the same name on both sides."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_bytes(
        b"# Deployment\n\n## 1.1 Build\nkeep\n\n## 2.1 Caf\xa0 Ports\nport table\n"
    )
    (repo / "a.md").write_text("see docs/deployment.md 「Caf Ports」\n")
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_bytes(b"# Deployment\n\n## 1.1 Build\nkeep\n")
    _commit_all(repo)

    refs = _check(repo)

    assert refs.broken == ["a.md:1: see docs/deployment.md 「Caf Ports」  [gone: 「Caf Ports」]"]
    assert refs.stale == []


def _edited_doc_repo(tmp_path, referencing: str, *, base_doc=None, head_doc=None):
    """A repo whose `base` branch has the full doc and whose HEAD removed its
    `## 2.1 Ports` section; `a.md` holds `referencing`."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text(
        base_doc or "# Deployment\n\n## 1.1 Build\nkeep\n\n## 2.1 Ports\nsee `PORT_TABLE`\n"
    )
    (repo / "a.md").write_text(referencing)
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "docs" / "deployment.md").write_text(head_doc or "# Deployment\n\n## 1.1 Build\nkeep\n")
    _commit_all(repo)
    return repo


def _check(repo):
    return doc_move_check.check_diff(["docs/deployment.md"], repo, "base", "docs/deployment.md")


def test_a_reference_into_a_removed_heading_is_broken(tmp_path):
    repo = _edited_doc_repo(tmp_path, (
        "see docs/deployment.md#21-ports\n"
        "see docs/deployment.md §2.1\n"
        "see docs/deployment.md 「Ports」\n"
    ))

    refs = _check(repo)

    assert refs.broken == [
        "a.md:1: see docs/deployment.md#21-ports  [gone: #21-ports]",
        "a.md:2: see docs/deployment.md §2.1  [gone: §2.1]",
        "a.md:3: see docs/deployment.md 「Ports」  [gone: 「Ports」]",
    ]
    assert refs.stale == []


def test_a_reference_whose_target_remains_is_not_broken(tmp_path):
    repo = _edited_doc_repo(tmp_path, (
        "see docs/deployment.md#11-build\n"
        "see docs/deployment.md §1.1\n"
        "see docs/deployment.md 「Build」\n"
        "see docs/deployment.md for `PORT_TABLE`\n"
    ))

    assert _check(repo).broken == []


def test_another_docs_section_on_the_same_line_is_not_the_docs(tmp_path):
    """project-e plan 63 PR 17: `validation.md:468` named schema-routing.md's two
    remaining headings and SoT's `§7.4.0`, which schema-routing.md never
    had; reading every `§N` on the line as the doc's own raised it."""
    repo = _edited_doc_repo(tmp_path, "`docs/glossary.md` §4.25 and `docs/deployment.md` §1.1\n")

    refs = _check(repo)

    assert (refs.broken, refs.stale) == ([], [])


def test_a_target_joined_by_one_short_word_is_the_docs(tmp_path):
    """project-e plans 65-1 to 66-8: 18 of the 20 stale targets past the doc's first
    one pointed into it this way."""
    repo = _edited_doc_repo(tmp_path, (
        "see docs/deployment.md 「Build」의 「Ports」\n"
        "see `docs/deployment.md` 의 「Ports」\n"
        "see docs/deployment.md(§2.1 참조)\n"
        "see docs/deployment.md §1.1 and §2.1\n"
    ))

    assert _check(repo).broken == [
        "a.md:1: see docs/deployment.md 「Build」의 「Ports」  [gone: 「Ports」]",
        "a.md:2: see `docs/deployment.md` 의 「Ports」  [gone: 「Ports」]",
        "a.md:3: see docs/deployment.md(§2.1 참조)  [gone: §2.1]",
        "a.md:4: see docs/deployment.md §1.1 and §2.1  [gone: §2.1]",
    ]


def test_a_target_past_a_longer_gap_is_not_the_docs(tmp_path):
    """project-e plans 65-1 to 66-8: 27 stale targets past the doc's first one named
    the referencing file's own section, a plan's, or a statute."""
    repo = _edited_doc_repo(tmp_path, (
        "`docs/deployment.md` 「Build」가 정의한다. 폐기 철자는 이 문서 §2.1\n"
        "`docs/deployment.md` 「Build」 · plan §2.1\n"
        "`docs/deployment.md` 「Build」가, 옛 §9 Observability 는\n"
        "`docs/deployment.md` 「Build」가 정한다. 근거는 「정보공개법」 제9조\n"
    ))

    refs = _check(repo)

    assert (refs.broken, refs.stale) == ([], [])


def test_a_target_already_missing_on_base_is_stale_not_broken(tmp_path):
    """Measured on project-e plans 62-1 and 63: 46 of 314 flagged lines pointed at
    a section the doc had lost before the PR began."""
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md §9.6\nsee docs/deployment.md §2.1 and §9.6\n")

    refs = _check(repo)

    assert refs.stale == ["a.md:1: see docs/deployment.md §9.6  [gone: §9.6]"]
    assert refs.broken == ["a.md:2: see docs/deployment.md §2.1 and §9.6  [gone: §2.1]"]


def test_a_path_only_reference_is_prose_when_a_heading_left_the_doc(tmp_path):
    """project-e plan 60 PR 6: `the procedure docs/deployment.md` named no target
    to check. Whether it points at the moved content is the reviewers' call."""
    repo = _edited_doc_repo(tmp_path, "the procedure docs/deployment.md\nsee docs/deployment.md#11-build\n")

    refs = _check(repo)

    assert refs.prose == ["a.md:1: the procedure docs/deployment.md"]
    assert refs.broken == []


def test_no_prose_when_no_heading_left_the_doc(tmp_path):
    repo = _edited_doc_repo(
        tmp_path, "the procedure docs/deployment.md\n",
        base_doc="# Deployment\n\n## 1.1 Build\nold words\n",
        head_doc="# Deployment\n\n## 1.1 Build\nnew words\n",
    )

    assert _check(repo).prose == []


def test_references_are_never_capped(tmp_path):
    repo = _edited_doc_repo(tmp_path, "".join(f"docs/deployment.md#21-ports {n}\n" for n in range(40)))

    assert len(_check(repo).broken) == 40


def test_a_longer_path_is_no_reference(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see old/docs/deployment.md#21-ports\n")

    refs = _check(repo)

    assert (refs.broken, refs.stale, refs.prose) == ([], [], [])


def test_a_declared_referencer_is_not_checked(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md#21-ports\n")

    refs = doc_move_check.check_diff(["docs/deployment.md", "a.md"], repo, "base", "docs/deployment.md")

    assert refs.broken == []


def test_a_korean_heading_name_resolves(tmp_path):
    repo = _edited_doc_repo(
        tmp_path, "`docs/deployment.md` 「신원 신뢰 경계」\n`docs/deployment.md` 「감사 레코드」\n",
        base_doc="# D\n\n## 신원 신뢰 경계 (Identity Trust Boundary, SoT §7.4.0)\n\n## 감사 레코드\n",
        head_doc="# D\n\n## 신원 신뢰 경계 (Identity Trust Boundary, SoT §7.4.0)\n",
    )

    assert _check(repo).broken == ["a.md:2: `docs/deployment.md` 「감사 레코드」  [gone: 「감사 레코드」]"]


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


def test_a_link_to_the_same_doc_does_not_end_its_reference(tmp_path):
    """project-e plan 63: `[`docs/config/axes.md`](config/axes.md) §8` -- the link
    target is the same doc, so the `§8` after it is still the doc's."""
    repo = _edited_doc_repo(tmp_path, "[`docs/deployment.md`](deployment.md) §2.1\n")

    assert _check(repo).broken == ["a.md:1: [`docs/deployment.md`](deployment.md) §2.1  [gone: §2.1]"]


def test_a_section_named_in_backticks_is_a_target(tmp_path):
    """project-e plan 63: `docs/config/schema-runtime.md` §`scan_cache`."""
    repo = _edited_doc_repo(
        tmp_path, "see docs/deployment.md §`PORT_TABLE`\nsee docs/deployment.md §`BUILD_TABLE`\n",
        base_doc="# D\n\n## `BUILD_TABLE`\n\n## `PORT_TABLE`\n",
        head_doc="# D\n\n## `BUILD_TABLE`\n",
    )

    assert _check(repo).broken == ["a.md:1: see docs/deployment.md §`PORT_TABLE`  [gone: 「PORT_TABLE」]"]


def _unit(index, depends_on, files):
    return PRUnit(index=index, title=f"PR {index}", depends_on=depends_on, files=files)


def test_successors_are_every_unit_depending_on_the_unit_directly_or_through_another():
    units = [
        _unit("1", [], ["docs/deployment.md"]),
        _unit("2", ["1"], ["a.rs"]),
        _unit("3", ["2"], ["b.rs"]),
        _unit("4", [], ["c.rs"]),
    ]

    assert [u.index for u in doc_move_check.successors(units, "1")] == ["2", "3"]
    assert doc_move_check.successors(units, "4") == []


def test_a_line_a_later_dependent_unit_declares_is_handed_to_it(tmp_path):
    """project-e plan 64 PR 19: the plan assigned the source comments pointing at
    the split sections to PR 41-43, which depend on it, so a doc PR never
    shares a source file with the units running beside it."""
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md §2.1\nthe procedure docs/deployment.md\n")

    refs = doc_move_check.check_diff(
        ["docs/deployment.md"], repo, "base", "docs/deployment.md",
        successors=[_unit("41", ["19"], ["a.md"])],
    )

    assert (refs.broken, refs.prose) == ([], [])
    assert refs.handed == {"41": doc_move_check.Handover(
        broken=["a.md:1: see docs/deployment.md §2.1  [gone: §2.1]"],
        prose=["a.md:2: the procedure docs/deployment.md"],
        gone=["§2.1"],
    )}


def test_a_line_no_later_dependent_unit_declares_stays_broken(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md §2.1\n")

    refs = doc_move_check.check_diff(
        ["docs/deployment.md"], repo, "base", "docs/deployment.md",
        successors=[_unit("41", ["19"], ["b.md"])],
    )

    assert refs.broken == ["a.md:1: see docs/deployment.md §2.1  [gone: §2.1]"]
    assert refs.handed == {}


def _handed_repo(tmp_path, referencing):
    """The tree a receiving unit sees: the earlier unit already removed
    `## 2.1 Ports`, and `a.md` holds `referencing`."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## 1.1 Build\nkeep\n")
    (repo / "a.md").write_text(referencing)
    _commit_all(repo)
    return repo


def test_a_handed_line_still_pointing_at_a_removed_heading_is_dangling(tmp_path):
    repo = _handed_repo(tmp_path, "see docs/deployment.md §2.1\nsee docs/deployment.md §9.6\n")

    lines = doc_move_check.still_dangling(repo, "docs/deployment.md", ["§2.1"], ["a.md"])

    assert lines == ["a.md:1: see docs/deployment.md §2.1  [gone: §2.1]"]


def test_a_repointed_or_undeclared_handed_line_is_not_dangling(tmp_path):
    repo = _handed_repo(tmp_path, "see docs/deployment.md §1.1\n")
    (repo / "b.md").write_text("see docs/deployment.md §2.1\n")

    assert doc_move_check.still_dangling(repo, "docs/deployment.md", ["§2.1"], ["a.md"]) == []


def test_no_advisory_when_a_later_dependent_unit_declares_the_referencer(tmp_path):
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(_two_unit_plan(depends_on="[1]"))

    assert doc_move_check.check(str(plan), repo) == []


def test_an_advisory_when_the_unit_declaring_the_referencer_does_not_depend_on_the_move(tmp_path):
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(_two_unit_plan(depends_on="[]"))

    [advisory] = doc_move_check.check(str(plan), repo)
    assert "config/engine_boot.yaml" in advisory


def _two_unit_plan(*, depends_on):
    return PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "---\n\n## PR 1",
        "  - index: 2\n"
        '    title: "Repoint the boot config comment"\n'
        "    type: chore\n"
        f"    depends_on: {depends_on}\n"
        "    files: [config/engine_boot.yaml]\n"
        "---\n\n## PR 1",
    ) + (
        "\n## PR 2: Repoint the boot config comment\n\n**Items**:\n- [ ] repoint it\n\n"
        "**Design / cross-PR notes**: notes\n\n**Tests (positive + negative)**: tests\n\n**Rollback**: revert\n"
    )


def test_a_line_the_unit_keeps_as_a_record_is_not_broken(tmp_path):
    """project-e plan 64 PR 20: a backlog entry cites the removed section as the
    evidence of a defect; repointing it would erase the evidence."""
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md §2.1\n")

    refs = doc_move_check.check_diff(
        ["docs/deployment.md"], repo, "base", "docs/deployment.md", kept={"a.md": ["§2.1"]},
    )

    assert refs.broken == []
    assert refs.kept == ["a.md:1: see docs/deployment.md §2.1  [gone: §2.1]"]


def test_a_kept_declaration_for_another_file_or_target_keeps_nothing(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md §2.1 and docs/deployment.md 「2.1 Ports」\n")

    for kept in ({"b.md": ["§2.1"]}, {"a.md": ["§3.1"]}, {"a.md": ["§2.1"]}):
        refs = doc_move_check.check_diff(
            ["docs/deployment.md"], repo, "base", "docs/deployment.md", kept=kept,
        )
        assert refs.kept == [], kept
        assert len(refs.broken) == 1, kept


def test_a_kept_line_is_not_handed_to_the_later_unit_declaring_its_file(tmp_path):
    repo = _edited_doc_repo(tmp_path, "see docs/deployment.md §2.1\n")

    refs = doc_move_check.check_diff(
        ["docs/deployment.md"], repo, "base", "docs/deployment.md",
        successors=[_unit("41", ["19"], ["a.md"])], kept={"a.md": ["§2.1"]},
    )

    assert refs.handed == {}
    assert refs.kept == ["a.md:1: see docs/deployment.md §2.1  [gone: §2.1]"]


def _kept_plan(kept: str) -> str:
    return PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "    files: [docs/deployment.md]\n",
        f"    files: [docs/deployment.md]\n    kept_references:\n      {kept}\n",
    )


def test_the_advisory_lists_the_lines_a_unit_keeps_instead_of_flagging_them(tmp_path):
    repo = _referenced_doc_repo(tmp_path)
    (repo / "notes.md").write_text("the old docs/deployment.md 「Content store」 section\n")
    _commit_all(repo)
    plan = repo / "plan.md"
    plan.write_text(_kept_plan('notes.md: ["「Content store」"]'))

    advisories = doc_move_check.check(str(plan), repo)

    assert not any("notes.md" in a and "Account for each" in a for a in advisories)
    [kept] = [a for a in advisories if "keeps these lines" in a]
    assert "notes.md:1: the old docs/deployment.md 「Content store」 section" in kept


def test_the_advisory_names_a_kept_declaration_that_matches_no_line(tmp_path):
    repo = _referenced_doc_repo(tmp_path)
    (repo / "notes.md").write_text("the old docs/deployment.md 「Content store」 section\n")
    _commit_all(repo)
    plan = repo / "plan.md"
    plan.write_text(_kept_plan('notes.md: ["§9"]'))

    [kept] = [a for a in doc_move_check.check(str(plan), repo) if "keeps these lines" in a]
    assert "notes.md" in kept and "§9" in kept and "no line" in kept


def _sectioned_doc_repo(tmp_path):
    """`docs/deployment.md` with two sections, pointed at from `a.md` by
    section and from `b.yaml` by path alone."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "deployment.md").write_text("# Deployment\n\n## 6 Ports\nx\n\n## 7 Build\ny\n")
    (repo / "a.md").write_text("see docs/deployment.md §6\nand docs/deployment.md §7\n")
    (repo / "b.yaml").write_text("# docs/deployment.md\n# docs/deployment.md again\n")
    _commit_all(repo)
    return repo


def test_the_advisory_lists_where_each_section_is_named(tmp_path):
    """project-e plan 64 PR 20: the advisory named only the referencing files, so
    the author could not see the two backlog lines citing §6 and §7 as a
    defect's evidence and a move's history, and declared neither."""
    repo = _sectioned_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "- [ ] move the content-store section out of docs/deployment.md",
        "- [ ] move docs/deployment.md §6 out to docs/ports.md",
    ))

    [advisory] = doc_move_check.check(str(plan), repo)

    assert "§6 (named in this PR): a.md:1" in advisory
    assert "§7: a.md:2" in advisory
    assert "By path alone, a reviewer's to judge unless a later PR takes the file: b.yaml" in advisory
    assert "b.yaml:" not in advisory


def test_the_advisory_marks_no_line_when_the_pr_names_no_section(tmp_path):
    repo = _sectioned_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))

    [advisory] = doc_move_check.check(str(plan), repo)

    assert "§6: a.md:1" in advisory
    assert "named in this PR" not in advisory


def test_a_move_another_pr_makes_is_no_move_of_this_pr(tmp_path):
    """project-e plan 64 PR 21: its Design names `docs/implementation.md` §5.1.2
    as the section "§PR 19가 옮기는", and the advisory read PR 21 as moving it."""
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    for wording in (
        "link the section §PR 2가 옮기는 `docs/deployment.md` §3, unchanged",
        "link the section PR 2 moves out of docs/deployment.md, unchanged",
    ):
        plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
            "move the content-store section out of docs/deployment.md", wording,
        ))
        assert doc_move_check.check(str(plan), repo) == [], wording


def test_a_move_this_pr_makes_beside_another_pr_is_still_a_move(tmp_path):
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md").replace(
        "move the content-store section out of docs/deployment.md",
        "§PR 2와 맞추어 `docs/deployment.md`의 절을 새 문서로 옮긴다",
    ))

    [advisory] = doc_move_check.check(str(plan), repo)
    assert "config/engine_boot.yaml" in advisory


def test_the_advisory_is_also_available_per_unit(tmp_path):
    repo = _referenced_doc_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text(PLAN_TEMPLATE.format(files="docs/deployment.md"))

    by_unit = doc_move_check.check_by_unit(str(plan), repo)

    assert list(by_unit) == ["1"]
    assert by_unit["1"] == doc_move_check.check(str(plan), repo)


def test_a_number_after_a_leading_symbol_is_the_headings_number(tmp_path):
    """project-e plan 66-3: `rolling-deploy.md`'s `## ⚠ 3.` headings read as
    unnumbered, so every `§3` pointing at them was reported stale."""
    repo = _edited_doc_repo(
        tmp_path, "see docs/deployment.md §3\nsee docs/deployment.md §4\n",
        base_doc="# D\n\n## ⚠ 3. Ports\n\n## ⚠️ 4. Build\n",
        head_doc="# D\n\n## ⚠ 3. Ports\n",
    )

    refs = _check(repo)

    assert refs.broken == ["a.md:2: see docs/deployment.md §4  [gone: §4]"]
    assert refs.stale == []


def test_a_heading_with_no_number_after_its_symbol_has_none(tmp_path):
    repo = _edited_doc_repo(
        tmp_path, "see docs/deployment.md §3\n",
        base_doc="# D\n\n## ⚠ Ports 3\n",
        head_doc="# D\n\n## ⚠ Ports 3\nmore\n",
    )

    assert _check(repo).stale == ["a.md:1: see docs/deployment.md §3  [gone: §3]"]


def test_a_table_cell_ends_the_docs_reference(tmp_path):
    """project-e plan 66-3, `glossary.md`: a row's `[axes.md](config/axes.md) §8`
    cell was followed by `이 문서 §4.14` in the next cell, and `§4.14` was
    checked against axes.md."""
    repo = _edited_doc_repo(tmp_path, "| docs/deployment.md §1.1 | this document §9.6 |\n")

    refs = _check(repo)

    assert (refs.broken, refs.stale) == ([], [])


def test_a_target_in_the_docs_own_cell_is_still_the_docs(tmp_path):
    repo = _edited_doc_repo(tmp_path, "| docs/deployment.md §2.1 | other |\n| docs/deployment.md §1.1 \\| §2.1 |\n")

    assert _check(repo).broken == [
        "a.md:1: | docs/deployment.md §2.1 | other |  [gone: §2.1]",
        "a.md:2: | docs/deployment.md §1.1 \\| §2.1 |  [gone: §2.1]",
    ]


def _linked_readme_repo(tmp_path):
    """A root `README.md` whose `## 목록` HEAD removed, a `docs/config/
    README.md` beside it, and two links written `(README.md)`: one from the
    root, one from `docs/config/`."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "config").mkdir(parents=True)
    (repo / "README.md").write_text("# R\n\n## 목록\n\n## Build\n")
    (repo / "docs" / "config" / "README.md").write_text("# C\n\n## 목록\n")
    (repo / "docs" / "config" / "axes.md").write_text("[`docs/config/README.md`](README.md) 「목록」\n")
    (repo / "b.md").write_text("[readme](README.md) 「목록」\n")
    _commit_all(repo)
    _git(repo, "branch", "base")
    (repo / "README.md").write_text("# R\n\n## Build\n")
    _commit_all(repo)
    return repo


def test_a_relative_link_is_the_doc_it_resolves_to(tmp_path):
    """project-e plan 66-3, `docs/config/axes.md`: `(README.md)` links its own
    directory's README, and was checked against the root one."""
    repo = _linked_readme_repo(tmp_path)

    refs = doc_move_check.check_diff(["README.md"], repo, "base", "README.md")

    assert refs.broken == ["b.md:1: [readme](README.md) 「목록」  [gone: 「목록」]"]
    assert (refs.stale, refs.prose) == ([], [])
    assert doc_move_check.referencers(repo, "README.md", []) == ["b.md"]


_LABELLED = (
    "# D\n\n## 1.1 Build\n\n**Port table**. text\n\n- **Gate rule** — text\n\n**`request_id` 채택 규칙.** text\n"
    "\nsee the **Inline label** here\n"
)


def test_a_name_citing_a_paragraph_label_is_not_dangling(tmp_path):
    """project-e plan 66-3: six of the closing report's lines cited a paragraph's
    bold label, `**route `operation` 허용 집합**.`, by name."""
    repo = _edited_doc_repo(
        tmp_path,
        "see docs/deployment.md 「Port table」\nsee docs/deployment.md 「Gate rule」\n"
        "see docs/deployment.md 「`request_id` 채택 규칙」\n",
        base_doc=_LABELLED + "\n## 2.1 Gone\n", head_doc=_LABELLED,
    )

    refs = _check(repo)

    assert (refs.broken, refs.stale) == ([], [])


def test_only_a_whole_label_at_a_lines_start_is_cited(tmp_path):
    repo = _edited_doc_repo(
        tmp_path, "see docs/deployment.md 「Port」\nsee docs/deployment.md 「Inline label」\n",
        base_doc=_LABELLED + "\n## 2.1 Gone\n", head_doc=_LABELLED,
    )

    assert _check(repo).stale == [
        "a.md:1: see docs/deployment.md 「Port」  [gone: 「Port」]",
        "a.md:2: see docs/deployment.md 「Inline label」  [gone: 「Inline label」]",
    ]


_NOTED = (
    "# D\n\n## 1.1 Build\n\n**observe 선택 근거 (D4, 2026-07-14 갱신)**: text\n\n**(D5)** text\n"
    "\n**Gate (old) rule** text\n\n**양성(D6)** text\n"
)


def test_a_name_citing_a_label_without_its_closing_note_is_not_dangling(tmp_path):
    """project-e plan 66-7, `scanner-backend-activation.md`: 「observe 선택 근거」
    cited `**observe 선택 근거 (D4, 2026-07-14 Relevance 재보정으로 갱신)**`."""
    repo = _edited_doc_repo(
        tmp_path,
        "see docs/deployment.md 「observe 선택 근거」\n"
        "see docs/deployment.md 「observe 선택 근거 (D4, 2026-07-14 갱신)」\n",
        base_doc=_NOTED + "\n## 2.1 Gone\n", head_doc=_NOTED,
    )

    refs = _check(repo)

    assert (refs.broken, refs.stale) == ([], [])


def test_only_a_closing_note_is_dropped_from_a_label(tmp_path):
    """A part of the name, a note mid-label, a note with no space before it,
    and a label that is only a note still name no label."""
    repo = _edited_doc_repo(
        tmp_path,
        "see docs/deployment.md 「observe 선택」\nsee docs/deployment.md 「Gate rule」\nsee docs/deployment.md 「D5」\n"
        "see docs/deployment.md 「양성」\n",
        base_doc=_NOTED + "\n## 2.1 Gone\n", head_doc=_NOTED,
    )

    assert _check(repo).stale == [
        "a.md:1: see docs/deployment.md 「observe 선택」  [gone: 「observe 선택」]",
        "a.md:2: see docs/deployment.md 「Gate rule」  [gone: 「Gate rule」]",
        "a.md:3: see docs/deployment.md 「D5」  [gone: 「D5」]",
        "a.md:4: see docs/deployment.md 「양성」  [gone: 「양성」]",
    ]


def test_a_label_the_diff_removed_is_stale_not_broken(tmp_path):
    """A label is no heading: a PR removing one a line cites is reported,
    and blocks nothing a heading would not."""
    repo = _edited_doc_repo(
        tmp_path, "see docs/deployment.md 「Port table」\n",
        base_doc=_LABELLED, head_doc=_LABELLED.replace("**Port table**. text\n", ""),
    )

    refs = _check(repo)

    assert refs.broken == []
    assert refs.stale == ["a.md:1: see docs/deployment.md 「Port table」  [gone: 「Port table」]"]


# ---------------------------------------------------------------------------
# A doc this unit deleted, or renamed away: its remaining citations.

_GONE_DOC = "docs/deployment.md"


def _deleted_doc_repo(tmp_path, referencing: str, *, renamed_to: str | None = None, extra: dict | None = None):
    """A repo whose `base` branch has `docs/deployment.md` and `a.md`
    holding `referencing`, and whose HEAD deleted the doc -- or moved it to
    `renamed_to`."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs").mkdir()
    (repo / _GONE_DOC).write_text("# Deployment\n\n## 2.1 Ports\nold\n")
    (repo / "a.md").write_text(referencing)
    for rel, text in (extra or {}).items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _commit_all(repo)
    _git(repo, "branch", "base")
    if renamed_to:
        (repo / renamed_to).parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", _GONE_DOC, renamed_to)
    else:
        _git(repo, "rm", "-q", _GONE_DOC)
    _commit_all(repo)
    return repo


def test_a_deleted_docs_remaining_citations_are_left_to_the_reviewers(tmp_path):
    """project-e plan 66: a unit deleted `retired-keys.md`, and 19 lines still
    citing it were reported nowhere -- the check read nothing of a doc
    that is no longer a file. Every such line is now the reviewers' to
    judge, never BLOCKING: a changelog or a decision record cites an old
    path on purpose."""
    repo = _deleted_doc_repo(tmp_path, "the procedure docs/deployment.md\nsee docs/deployment.md §2.1\nunrelated\n")

    refs = doc_move_check.check_diff([_GONE_DOC], repo, "base", _GONE_DOC)

    assert refs.deleted == [
        "a.md:1: the procedure docs/deployment.md  [gone: docs/deployment.md]",
        "a.md:2: see docs/deployment.md §2.1  [gone: docs/deployment.md]",
    ]
    assert refs.broken == [] and refs.prose == [] and refs.stale == []


def test_a_renamed_docs_old_path_citations_are_left_to_the_reviewers(tmp_path):
    repo = _deleted_doc_repo(tmp_path, "see docs/deployment.md\n", renamed_to="docs/ops/deployment.md")

    refs = doc_move_check.check_diff([_GONE_DOC, "docs/ops/deployment.md"], repo, "base", _GONE_DOC)

    assert refs.deleted == ["a.md:1: see docs/deployment.md  [gone: docs/deployment.md]"]


def test_no_deleted_citation_while_the_doc_still_exists(tmp_path):
    repo = _edited_doc_repo(tmp_path, "the procedure docs/deployment.md\nsee docs/deployment.md §2.1\n")

    assert _check(repo).deleted == []


def test_a_doc_the_base_never_had_reports_nothing(tmp_path):
    """A doc the unit declares and has not written yet is no deletion."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.md").write_text("see docs/new.md\n")
    _commit_all(repo)
    _git(repo, "branch", "base")

    assert doc_move_check.check_diff(["docs/new.md"], repo, "base", "docs/new.md") == doc_move_check.References()


def test_a_deleted_docs_citation_in_files_or_a_plan_doc_is_not_reported(tmp_path):
    repo = _deleted_doc_repo(
        tmp_path, "see docs/deployment.md\n", extra={"docs/plans/other.md": "see docs/deployment.md\n"},
    )

    refs = doc_move_check.check_diff(
        [_GONE_DOC, "a.md"], repo, "base", _GONE_DOC, plan_path="docs/plans/this.md",
    )

    assert refs == doc_move_check.References()


def test_a_deleted_docs_citation_kept_as_a_record_is_kept(tmp_path):
    """A line whose every target the unit keeps cites them as a record."""
    repo = _deleted_doc_repo(tmp_path, "see docs/deployment.md §2.1\nthe procedure docs/deployment.md\n")

    refs = doc_move_check.check_diff([_GONE_DOC], repo, "base", _GONE_DOC, kept={"a.md": ["§2.1"]})

    assert refs.kept == ["a.md:1: see docs/deployment.md §2.1  [gone: docs/deployment.md]"]
    assert refs.deleted == ["a.md:2: the procedure docs/deployment.md  [gone: docs/deployment.md]"]


def test_a_deleted_docs_citation_a_later_unit_declares_is_handed_to_it(tmp_path):
    repo = _deleted_doc_repo(tmp_path, "see docs/deployment.md\n")

    refs = doc_move_check.check_diff(
        [_GONE_DOC], repo, "base", _GONE_DOC, successors=[_unit("2", ["1"], ["a.md"])],
    )

    assert refs.deleted == []
    assert refs.handed == {
        "2": doc_move_check.Handover(prose=["a.md:1: see docs/deployment.md  [gone: docs/deployment.md]"]),
    }


def test_a_stale_entry_of_a_deleted_doc_is_dropped_once_its_line_is_fixed(tmp_path):
    """The closing report kept an entry as recorded once its doc was gone,
    though a later unit had already repointed the line."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.md").write_text("intro\nsee docs/deployment.md §9.6\n")
    (repo / "b.md").write_text("see docs/index.md instead\n")

    kept = doc_move_check.recheck_stale(repo, _GONE_DOC, "a.md:1: see docs/deployment.md §9.6  [gone: §9.6]")
    fixed = doc_move_check.recheck_stale(repo, _GONE_DOC, "b.md:1: see docs/deployment.md §9.6  [gone: §9.6]")

    assert kept == ["a.md:2: see docs/deployment.md §9.6  [gone: §9.6]"]
    assert fixed == []
