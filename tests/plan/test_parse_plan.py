from reasona.plan.parse_plan import parse

VALID = """---
plan: sample
index_family: arabic
pr_units:
  - index: 1
    title: "Add config loader"
    type: feat
    depends_on: []
    files: [src/config.py]
  - index: 2
    title: "Add config consumer"
    type: feat
    depends_on: [1]
    files: [src/consumer.py]
---

## PR 1: Add config loader

**Items**:
- [ ] load config

**Design / cross-PR notes**: none

**Tests (positive + negative)**: unit test

**Rollback**: revert commit

## PR 2: Add config consumer

**Items**:
- [ ] consume config

**Design / cross-PR notes**: depends on PR 1

**Tests (positive + negative)**: unit test

**Rollback**: revert commit
"""


def test_a_well_formed_plan_parses_with_both_units_and_section_lines(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text(VALID, encoding="utf-8")
    d = parse(str(p))
    assert d["has_manifest"] is True
    assert d["index_family"] == "arabic"
    assert [u["pr_index"] for u in d["pr_units"]] == ["1", "2"]
    assert d["pr_units"][0]["section_lines"] is not None
    assert d["pr_units"][1]["pr_depends_on"] == ["1"]


def test_a_plan_with_no_frontmatter_falls_back(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text("# just prose\n\nno manifest here\n", encoding="utf-8")
    d = parse(str(p))
    assert d == {"has_manifest": False, "plan_file": str(p), "reason": "no frontmatter"}


def test_unterminated_frontmatter_falls_back(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text("---\nplan: x\n", encoding="utf-8")
    d = parse(str(p))
    assert d["has_manifest"] is False
    assert d["reason"] == "unterminated frontmatter"


def test_frontmatter_with_no_pr_units_falls_back(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text("---\nplan: x\nindex_family: arabic\n---\nbody\n", encoding="utf-8")
    d = parse(str(p))
    assert d["has_manifest"] is False
    assert d["reason"] == "no pr_units in frontmatter"


def test_a_unit_with_no_matching_section_gets_none_section_lines(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text(
        "---\nplan: x\nindex_family: arabic\npr_units:\n  - index: 9\n    title: orphan\n---\n\nno matching heading\n",
        encoding="utf-8",
    )
    d = parse(str(p))
    assert d["has_manifest"] is True
    assert d["pr_units"][0]["section_lines"] is None


def test_a_fenced_heading_stays_in_its_section(tmp_path):
    """project-e plans 09-11 quote a PR body template, `## Changes` included, in a
    fence; a quoted `## PR 2:` is example text too."""
    fenced = "- [ ] load config\n\n```markdown\n## Changes\n## PR 2: example\n```\n\nafter the fence\n"
    p = tmp_path / "plan.md"
    p.write_text(VALID.replace("- [ ] load config\n", fenced), encoding="utf-8")

    d = parse(str(p))

    lines = p.read_text(encoding="utf-8").splitlines()
    start, end = d["pr_units"][0]["section_lines"]
    assert "after the fence" in "\n".join(lines[start - 1:end])
    assert lines[d["pr_units"][1]["section_lines"][0] - 1] == "## PR 2: Add config consumer"
