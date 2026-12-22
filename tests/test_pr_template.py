"""`pr_template`: the PR and issue body skeleton a target repository asks
for -- its own GitHub templates where it has them, the built-in default
otherwise."""

from pathlib import Path

import pytest

from reasona import config_file, pr_template
from reasona.pr_template import Fill

#: A PR template of the shape a Korean-writing repository keeps: a title line
#: and a header comment above the first section, guidance in HTML comments, an
#: empty bullet placeholder, checklists (one item ticked, one spanning two
#: lines) and a `Closes #` placeholder at the end.
KOREAN_PR_TEMPLATE = """\
# Pull Request

<!--
이 골격은 사람이 여는 PR 과 자동화가 여는 PR 의 형식을 같게 유지한다.
`## Changes` 절은 삭제하지 않는다.
-->

## Changes

<!-- 무엇을 변경하였는가. 변경 하나에 불릿 하나이며, 명사형으로 끝맺는다. -->

-

## Why we need this

<!-- 왜 필요한가. 관련 이슈는 #번호 로 참조한다. -->

## Test

<!-- 어떻게 확인하였는가. 실행한 명령과 결과를 기재한다. -->

- [ ] `make check` 통과
- [x] 양성·음성 시험을 함께 추가하거나 갱신하였다

## Plan reference

<!-- 플랜 이름과 유닛 번호로 기재한다. -->

## Checklist

<!-- 사람이 여는 PR 전용. -->

- [ ] PR 제목이 Conventional Commits 형식이다
- [ ] 로컬 경로를 남기지 않았고, 플랜 이름은
  `## Plan reference` 에만 기재하였다

Closes #
"""

KOREAN_HEADINGS = ("Changes", "Why we need this", "Test", "Plan reference", "Checklist")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _section(template, heading):
    return next(s for s in template.sections if s.heading == heading)


# --- parse ---------------------------------------------------------------------


def test_parse_reads_every_section_in_order():
    template = pr_template.parse(KOREAN_PR_TEMPLATE, source=".github/pull_request_template.md")
    assert template.headings() == KOREAN_HEADINGS
    assert template.source == ".github/pull_request_template.md"


def test_parse_keeps_html_comments_as_guidance_and_never_as_output():
    template = pr_template.parse(KOREAN_PR_TEMPLATE)
    changes = _section(template, "Changes")
    assert "무엇을 변경하였는가" in changes.guidance
    for section in template.sections:
        assert "<!--" not in section.guidance and "-->" not in section.guidance


def test_parse_drops_what_stands_above_the_first_section():
    """The `# Pull Request` title and the header comment belong to no
    section: they address a person filling the form in, not a section."""
    template = pr_template.parse(KOREAN_PR_TEMPLATE)
    every = " ".join(s.guidance for s in template.sections)
    assert "Pull Request" not in every
    assert "형식을 같게 유지한다" not in every


def test_parse_reads_checklists_as_guidance_with_their_continuation_lines():
    """A checklist item asks a person to confirm something: the model reads
    it like any guidance, and no body carries it."""
    template = pr_template.parse(KOREAN_PR_TEMPLATE)
    assert _section(template, "Test").guidance.splitlines()[-2:] == [
        "- [ ] `make check` 통과",
        "- [x] 양성·음성 시험을 함께 추가하거나 갱신하였다",
    ]
    checklist = _section(template, "Checklist").guidance
    assert "- [ ] PR 제목이 Conventional Commits 형식이다" in checklist
    assert "`## Plan reference` 에만 기재하였다" in checklist
    assert "[ ]" not in _section(template, "Changes").guidance


def test_parse_drops_the_closing_reference_placeholder():
    template = pr_template.parse(KOREAN_PR_TEMPLATE)
    for section in template.sections:
        assert "Closes" not in section.guidance


def test_parse_reads_no_heading_inside_a_comment_or_a_fence():
    text = (
        "## Summary\n\n<!--\n## Hidden\n-->\n\n```md\n## Example\n```\n\n## Notes\n"
    )
    assert pr_template.parse(text).headings() == ("Summary", "Notes")


def test_parse_of_a_text_without_sections_is_none():
    assert pr_template.parse("# Title only\n\nFill this in.\n") is None
    assert pr_template.parse("") is None


def test_fills_follow_the_default_headings_whatever_their_case():
    template = pr_template.parse(KOREAN_PR_TEMPLATE)
    assert [s.fill for s in template.sections] == [
        Fill.CHANGES, Fill.PURPOSE, Fill.VERIFICATION, Fill.REFERENCE, Fill.TEMPLATE,
    ]
    assert pr_template.parse("## changes\n\n## PLAN REFERENCE\n").sections[1].fill is Fill.REFERENCE


def test_without_a_changes_heading_the_first_section_describes_the_change():
    template = pr_template.parse("## Summary\n\n## Motivation\n\n## Screenshots\n")
    assert [s.fill for s in template.sections] == [Fill.CHANGES, Fill.TEMPLATE, Fill.TEMPLATE]

    named = pr_template.parse("## Motivation\n\n## Changes\n")
    assert [s.fill for s in named.sections] == [Fill.TEMPLATE, Fill.CHANGES]


def test_with_reference_appends_the_plan_reference_section_last():
    template = pr_template.with_reference(pr_template.parse("## Summary\n\n## Risk\n"))
    assert template.headings() == ("Summary", "Risk", "Plan reference")
    assert template.sections[-1].fill is Fill.REFERENCE


def test_with_reference_leaves_a_template_that_has_one_alone():
    template = pr_template.parse("## Summary\n\n## Plan Reference\n\n## Risk\n")
    assert pr_template.with_reference(template) == template


def test_the_default_pr_template_is_the_four_fixed_sections():
    assert pr_template.DEFAULT_PR.headings() == ("Changes", "Why we need this", "Test", "Plan reference")
    assert pr_template.DEFAULT_PR.source is None
    assert pr_template.DEFAULT_ISSUE.headings() == ("Why we need this", "Changes", "Test")


# --- render ----------------------------------------------------------------------


def test_render_carries_no_template_checklist():
    """A box reasona leaves unticked reads as a check nobody ran: GitHub
    counted 13 open tasks on PRs whose CI had passed."""
    template = pr_template.parse("## Test\n\n- [x] ran it\n\n## Checklist\n\n- [ ] done\n")
    body = pr_template.render(template, written={"test": "ran pytest"}, fallback={}, closes=None)
    assert body == "## Test\n\nran pytest\n\n## Checklist\n\n(none)"


def test_render_turns_every_task_list_box_into_a_plain_bullet():
    template = pr_template.parse("## Summary\n\n## Test\n")
    body = pr_template.render(
        template, written={"test": "- [x] `make ci` passed\n  on 3.12\n* [ ] lint"},
        fallback={Fill.CHANGES: "**Items**:\n- [ ] add `x()`"}, closes=None,
    )
    assert body == (
        "## Summary\n\n**Items**:\n- add `x()`\n\n## Test\n\n- `make ci` passed\n  on 3.12\n* lint"
    )


def test_render_leaves_brackets_that_are_no_task_list_box():
    template = pr_template.parse("## Test\n")
    text = "a [x] mark mid-line\n[ ] not a list item\n- [link](x) and `- [ ]` quoted"
    body = pr_template.render(template, written={"test": text}, fallback={}, closes=None)
    assert body == f"## Test\n\n{text}"


def test_render_falls_back_by_fill_and_to_none():
    template = pr_template.parse("## Summary\n\n## Risk\n\n## Checklist\n\n- [ ] done\n\n## Plan reference\n")
    body = pr_template.render(
        template, written={"risk": "(none)"},
        fallback={Fill.CHANGES: "the plan's section", Fill.REFERENCE: "plan `p` -- PR 1"}, closes=4,
    )
    assert body == (
        "## Summary\n\nthe plan's section\n\n## Risk\n\n(none)\n\n## Checklist\n\n(none)\n\n"
        "## Plan reference\n\nplan `p` -- PR 1\n\nCloses #4"
    )


def test_render_never_takes_the_reference_from_written_text():
    template = pr_template.DEFAULT_PR
    body = pr_template.render(
        template, written={"plan reference": "plan `other` -- PR 9"},
        fallback={Fill.REFERENCE: "plan `p` -- PR 1"}, closes=None,
    )
    assert "plan `other`" not in body and "plan `p` -- PR 1" in body


# --- the PR template a repository holds ----------------------------------------------


def test_without_a_template_the_default_is_used(tmp_path):
    assert pr_template.load_pr(tmp_path, None) == pr_template.DEFAULT_PR


@pytest.mark.parametrize("where", [
    ".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md",
    "pull_request_template.md", "docs/Pull_Request_Template.md",
])
def test_the_template_is_found_at_each_standard_location(tmp_path, where):
    _write(tmp_path / where, "## Summary\n")
    template = pr_template.load_pr(tmp_path, None)
    assert template.headings() == ("Summary", "Plan reference")
    assert template.source == where


def test_github_dir_wins_over_the_root_and_the_root_over_docs(tmp_path):
    _write(tmp_path / "docs" / "pull_request_template.md", "## From docs\n")
    _write(tmp_path / "pull_request_template.md", "## From root\n")
    assert pr_template.load_pr(tmp_path, None).headings()[0] == "From root"
    _write(tmp_path / ".github" / "pull_request_template.md", "## From github\n")
    assert pr_template.load_pr(tmp_path, None).headings()[0] == "From github"


def test_a_template_directory_holding_one_file_is_used(tmp_path):
    _write(tmp_path / ".github" / "PULL_REQUEST_TEMPLATE" / "only.md", "## Only\n")
    assert pr_template.load_pr(tmp_path, None).headings()[0] == "Only"


def test_a_template_directory_holding_several_files_leaves_the_default(tmp_path):
    _write(tmp_path / ".github" / "PULL_REQUEST_TEMPLATE" / "a.md", "## A\n")
    _write(tmp_path / ".github" / "PULL_REQUEST_TEMPLATE" / "b.md", "## B\n")
    assert pr_template.load_pr(tmp_path, None) == pr_template.DEFAULT_PR


def test_a_template_without_sections_leaves_the_default(tmp_path):
    _write(tmp_path / ".github" / "pull_request_template.md", "Describe your change.\n")
    assert pr_template.load_pr(tmp_path, None) == pr_template.DEFAULT_PR


def test_pr_template_setting_wins_over_discovery(tmp_path):
    _write(tmp_path / ".github" / "pull_request_template.md", "## Discovered\n")
    _write(tmp_path / "templates" / "reasona.md", "## Configured\n")
    setting = config_file.PrTemplateSetting("templates/reasona.md", "project .reasona/reasona.yml")
    template = pr_template.load_pr(tmp_path, setting)
    assert template.headings() == ("Configured", "Plan reference")


def test_pr_template_setting_naming_a_missing_file_is_an_error(tmp_path):
    _write(tmp_path / ".github" / "pull_request_template.md", "## Discovered\n")
    setting = config_file.PrTemplateSetting("templates/missing.md", "global reasona.yml")
    with pytest.raises(config_file.ConfigError, match=r"global reasona.yml: pr.template templates/missing.md"):
        pr_template.load_pr(tmp_path, setting)


def test_for_repo_reads_the_template_and_the_language_from_the_project_file(tmp_path):
    _write(tmp_path / "t.md", "## Summary\n")
    _write(tmp_path / ".reasona" / "reasona.yml", "pr:\n  template: t.md\n  language: ko\n")
    fmt = pr_template.for_repo(tmp_path)
    assert fmt.pr.headings() == ("Summary", "Plan reference")
    assert fmt.language == "ko"


def test_for_repo_without_settings_is_the_default_format(tmp_path):
    assert pr_template.for_repo(tmp_path) == pr_template.DEFAULT_FORMAT
    assert pr_template.DEFAULT_FORMAT.language == "en"


# --- the issue template a repository holds ------------------------------------------

BUG_TEMPLATE = """\
---
name: Bug Report
about: Report a bug
title: "fix: "
labels: bug
---

## Description

<!-- What happened? -->

## Steps to Reproduce

1.
2.
"""

FEATURE_TEMPLATE = """\
---
name: Feature Request
about: Suggest a new feature
title: "feat: "
labels: [enhancement, triage]
---

## Background

<!-- Why is this feature needed? -->

## Proposal
"""


def _issue_templates(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        _write(root / ".github" / "ISSUE_TEMPLATE" / name, text)


@pytest.mark.parametrize("unit_type, first", [
    ("fix", "Description"), ("feat", "Background"), ("docs", "Background"), ("refactor", "Background"),
])
def test_the_issue_template_is_chosen_by_unit_type(tmp_path, unit_type, first):
    _issue_templates(tmp_path, {
        "bug_report.md": BUG_TEMPLATE, "feature_request.md": FEATURE_TEMPLATE,
        "config.yml": "blank_issues_enabled: true\n",
    })
    template = pr_template.load_issue(tmp_path, unit_type)
    assert template.headings()[0] == first
    assert template.source == f".github/ISSUE_TEMPLATE/{'bug_report' if first == 'Description' else 'feature_request'}.md"


def test_the_issue_template_front_matter_is_not_body_text(tmp_path):
    _issue_templates(tmp_path, {"bug_report.md": BUG_TEMPLATE})
    template = pr_template.load_issue(tmp_path, "fix")
    assert template.headings() == ("Description", "Steps to Reproduce")
    assert all("labels" not in s.guidance for s in template.sections)


def test_without_a_matching_template_the_first_by_file_name_is_used(tmp_path):
    _issue_templates(tmp_path, {
        "b_question.md": "---\nname: Question\n---\n\n## Question\n",
        "a_task.md": "---\nname: Task\nlabels: chore\n---\n\n## Task\n",
    })
    assert pr_template.load_issue(tmp_path, "fix").headings() == ("Task",)
    assert pr_template.load_issue(tmp_path, "feat").headings() == ("Task",)


def test_issue_forms_alone_leave_the_default_issue_body(tmp_path):
    _issue_templates(tmp_path, {
        "bug.yml": "name: Bug\nbody:\n  - type: textarea\n", "feature.yaml": "name: Feature\n",
        "config.yml": "blank_issues_enabled: false\n",
    })
    assert pr_template.load_issue(tmp_path, "fix") == pr_template.DEFAULT_ISSUE


def test_without_issue_templates_the_default_issue_body_is_used(tmp_path):
    assert pr_template.load_issue(tmp_path, "feat") == pr_template.DEFAULT_ISSUE
