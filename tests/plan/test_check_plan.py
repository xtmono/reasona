from pathlib import Path

import pytest

from reasona.plan.check_plan import check
from reasona.plan.finding_key import stamp_key

#: The plan whose own `[key: legacy-signature-keys]` entry quotes `escalated:`
#: in prose -- the case that exposed the unanchored match.
_DECISION_NAMES_PLAN = Path(__file__).resolve().parents[2] / "docs" / "plans" / "08-decision-names.md"


def _plan(pr_units_yaml: str, sections: str, open_decisions: str = "") -> str:
    return f"""---
plan: sample
index_family: arabic
pr_units:
{pr_units_yaml}
---

{sections}
{open_decisions}
"""


def _pr(index: int, title: str, deps: list[int] | None = None, files: list[str] | None = None) -> str:
    deps = deps or []
    files = files or []
    return (
        f"  - index: {index}\n"
        f'    title: "{title}"\n'
        "    type: feat\n"
        f"    depends_on: {deps!r}\n"
        f"    files: {files!r}\n"
    )


def _section(index: int, title: str, extra_items: str = "") -> str:
    return f"""## PR {index}: {title}

**Items**:
- [ ] do the thing
{extra_items}

**Design / cross-PR notes**: some notes

**Tests (positive + negative)**: some tests

**Rollback**: revert commit

"""


def test_a_well_formed_single_pr_plan_passes(tmp_path):
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert r["violations"] == []
    assert r["pr_count"] == 1


def test_no_frontmatter_manifest_fails(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text("# prose only\n", encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "FAIL"
    assert "no YAML frontmatter manifest" in r["violations"][0]


def test_empty_rollback_subsection_is_a_violation(tmp_path):
    body = """## PR 1: Add a feature

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**

"""
    text = _plan(_pr(1, "Add a feature"), body)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "FAIL"
    assert any("Rollback" in v and "empty" in v for v in r["violations"])


def test_missing_items_checklist_entry_is_a_violation(tmp_path):
    body = """## PR 1: Add a feature

**Items**: none listed yet

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert

"""
    text = _plan(_pr(1, "Add a feature"), body)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("no `- [ ]`" in v for v in r["violations"])


def test_title_over_60_chars_is_a_violation(tmp_path):
    long_title = "A" * 61
    text = _plan(_pr(1, long_title), _section(1, long_title))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any(">60 chars" in v for v in r["violations"])


def test_title_with_trailing_period_is_a_violation(tmp_path):
    text = _plan(_pr(1, "Add a feature."), _section(1, "Add a feature."))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("trailing period" in v for v in r["violations"])


def test_manifest_title_mismatched_with_heading_title_is_a_violation(tmp_path):
    text = _plan(_pr(1, "Add a feature"), _section(1, "A totally different heading"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("manifest title != heading title" in v for v in r["violations"])


def test_self_dependency_is_a_violation(tmp_path):
    text = _plan(_pr(1, "Add a feature", deps=[1]), _section(1, "Add a feature"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("depends_on itself" in v for v in r["violations"])


def test_depends_on_a_nonexistent_index_is_a_violation(tmp_path):
    text = _plan(_pr(1, "Add a feature", deps=[9]), _section(1, "Add a feature"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("not an intra-plan index" in v for v in r["violations"])


def test_a_two_cycle_dependency_graph_is_detected_and_empties_the_dag(tmp_path):
    units = _pr(1, "First", deps=[2]) + _pr(2, "Second", deps=[1])
    sections = _section(1, "First") + _section(2, "Second")
    text = _plan(units, sections)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("cycle" in v for v in r["violations"])
    assert r["dag"]["waves"] == []
    assert r["dag"]["longest_chain"] == []


def test_absolute_files_path_is_a_violation(tmp_path):
    text = _plan(_pr(1, "Add a feature", files=["/etc/passwd"]), _section(1, "Add a feature"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("not repo-relative" in v for v in r["violations"])


def _cited(tmp_path, cite: str) -> list[str]:
    """The advisories of a plan citing `cite`, beside plan 29 (PR 1 and 2)
    and plan 11 (no `## PR` sections, an older format)."""
    (tmp_path / "29-sse-restore-plan.md").write_text(_section(1, "a") + _section(2, "b"), encoding="utf-8")
    (tmp_path / "29-1-follow-up-plan.md").write_text(_section(4, "c"), encoding="utf-8")
    (tmp_path / "11-old-format-plan.md").write_text("### PR 12 — old\n", encoding="utf-8")
    p = tmp_path / "35-this-plan.md"
    p.write_text(_plan(_pr(1, "First"), _section(1, "First", extra_items=f"- [ ] follow {cite}")), encoding="utf-8")
    return [a for a in check(str(p))["advisories"] if "cited" in a]


def test_a_fenced_heading_in_a_section_is_example_text(tmp_path):
    """A fenced `## PR 3:` names no unit, and a fenced `## Changes` does not
    cut the section above its Rollback."""
    fenced = "- [ ] quote\n\n```markdown\n## Changes\n## PR 3: example\n```\n"
    p = tmp_path / "plan.md"
    p.write_text(_plan(_pr(1, "First"), _section(1, "First", extra_items=fenced)), encoding="utf-8")

    r = check(str(p))

    assert r["verdict"] == "PASS", r["violations"]


def test_a_cited_pr_only_quoted_in_a_fence_is_an_advisory(tmp_path):
    (tmp_path / "29-sse-restore-plan.md").write_text(
        _section(1, "a") + "```markdown\n## PR 4: example\n```\n", encoding="utf-8",
    )
    p = tmp_path / "35-this-plan.md"
    p.write_text(_plan(_pr(1, "First"), _section(1, "First", extra_items="- [ ] follow plan 29 §PR 4")), encoding="utf-8")

    assert any("plan 29 §PR 4" in a for a in check(str(p))["advisories"])


def test_a_cited_pr_another_plan_lacks_is_an_advisory(tmp_path):
    """project-e plans 28 and 35 cited plan 29 §PR 4 and §PR 5; plan 29 has PR 1
    and 2. 7 of 333 such citations were stale (2026-10-10)."""
    advisories = _cited(tmp_path, "plan 29 §PR 4")

    assert advisories == ["plan 29 §PR 4 is cited, but 29-sse-restore-plan.md has no `## PR 4:` section"]


def test_a_cited_plan_that_does_not_exist_is_an_advisory(tmp_path):
    assert _cited(tmp_path, "plan 99 §PR 1") == ["plan 99 §PR 1 is cited, but no plan 99 is in this directory"]


def test_a_citation_that_resolves_is_no_advisory(tmp_path):
    assert _cited(tmp_path, "plan 29 §PR 2") == []
    assert _cited(tmp_path, "plan 29-1 §PR 4") == []  # plan 29-1, not plan 29


def test_a_citation_of_a_plan_without_pr_sections_is_not_judged(tmp_path):
    assert _cited(tmp_path, "plan 11 §PR 12") == []


def test_a_files_entry_listed_twice_is_a_violation(tmp_path):
    text = _plan(_pr(1, "Add a feature", files=["src/x.py", "src/y.py", "src/x.py"]), _section(1, "Add a feature"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "FAIL"
    assert "PR 1: duplicate files entries: ['src/x.py']" in r["violations"]


def test_a_dependency_listed_twice_is_a_violation(tmp_path):
    units = _pr(1, "First") + _pr(2, "Second", deps=[1, 1])
    sections = _section(1, "First") + _section(2, "Second")
    p = tmp_path / "plan.md"
    p.write_text(_plan(units, sections), encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "FAIL"
    assert "PR 2: duplicate depends_on entries: ['1']" in r["violations"]


def _shared_plan(tmp_path, shared: str, heading_keys: list[str]) -> dict:
    units = _pr(1, "First") + f"    shared: {shared}\n"
    shared_sections = "".join(f"## Rules {k} [shared: {k}]\n\nA rule.\n\n" for k in heading_keys)
    p = tmp_path / "plan.md"
    p.write_text(_plan(units, shared_sections + _section(1, "First")), encoding="utf-8")
    return check(str(p))


def test_a_declared_shared_section_passes(tmp_path):
    r = _shared_plan(tmp_path, "[docs]", ["docs"])

    assert r["verdict"] == "PASS", r["violations"]
    assert not any("shared" in a for a in r["advisories"])


def test_a_shared_key_with_no_section_is_a_violation(tmp_path):
    r = _shared_plan(tmp_path, "[docs]", [])

    assert "PR 1: shared `docs` names no `## ... [shared: docs]` section" in r["violations"]


def test_a_shared_key_listed_twice_is_a_violation(tmp_path):
    r = _shared_plan(tmp_path, "[docs, docs]", ["docs"])

    assert "PR 1: duplicate shared entries: ['docs']" in r["violations"]


def test_a_shared_section_no_unit_declares_is_an_advisory(tmp_path):
    r = _shared_plan(tmp_path, "[docs]", ["docs", "orphan"])

    assert r["verdict"] == "PASS"
    assert any("`orphan`" in a and "no unit" in a for a in r["advisories"])


def test_one_path_in_two_units_is_no_duplicate(tmp_path):
    units = _pr(1, "First", files=["src/x.py"]) + _pr(2, "Second", deps=[1], files=["src/x.py"])
    sections = _section(1, "First") + _section(2, "Second")
    p = tmp_path / "plan.md"
    p.write_text(_plan(units, sections), encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert not any("duplicate" in v for v in r["violations"])


def test_a_fully_parallel_two_pr_plan_is_one_wave(tmp_path):
    units = _pr(1, "First") + _pr(2, "Second")
    sections = _section(1, "First") + _section(2, "Second")
    text = _plan(units, sections)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert r["dag"]["wave_count"] == 1
    assert sorted(r["dag"]["waves"][0]) == ["1", "2"]


def test_a_dependent_pair_produces_two_waves_and_a_longest_chain(tmp_path):
    units = _pr(1, "First") + _pr(2, "Second", deps=[1])
    sections = _section(1, "First") + _section(2, "Second")
    text = _plan(units, sections)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["dag"]["wave_count"] == 2
    assert r["dag"]["longest_chain"] == ["1", "2"]


def test_shared_source_file_with_no_edge_is_an_advisory_not_a_violation(tmp_path):
    units = _pr(1, "First", files=["src/x.py"]) + _pr(2, "Second", files=["src/x.py"])
    sections = _section(1, "First") + _section(2, "Second")
    text = _plan(units, sections)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert any("share source" in a for a in r["advisories"])


def test_shared_source_file_with_an_explicit_edge_produces_no_advisory(tmp_path):
    units = _pr(1, "First", files=["src/x.py"]) + _pr(2, "Second", deps=[1], files=["src/x.py"])
    sections = _section(1, "First") + _section(2, "Second")
    text = _plan(units, sections)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert not any("share source" in a for a in r["advisories"])


def test_shared_non_source_file_is_a_run_concurrently_advisory(tmp_path):
    units = _pr(1, "First", files=["docs/readme.md"]) + _pr(2, "Second", files=["docs/readme.md"])
    sections = _section(1, "First") + _section(2, "Second")
    text = _plan(units, sections)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("run CONCURRENTLY" in a for a in r["advisories"])


def _advisories(tmp_path, units: str, sections: str) -> list[str]:
    p = tmp_path / "plan.md"
    p.write_text(_plan(units, sections), encoding="utf-8")
    return check(str(p))["advisories"]


def _shared_source(units: list[str], tmp_path) -> list[str]:
    """The shared-source advisory's file lines, in order."""
    sections = "".join(_section(int(u.split("index: ")[1].split("\n")[0]), "T") for u in units)
    found = [a for a in _advisories(tmp_path, "".join(units), sections) if "share source" in a]
    assert len(found) <= 1
    return [line.strip() for a in found for line in a.splitlines()[1:]]


def _span(units: list[str], tmp_path) -> list[str]:
    return [line for line in _shared_source(units, tmp_path) if "serial span" in line]


def test_shared_source_is_one_advisory_with_a_line_per_file(tmp_path):
    """project-e plan 66-4: 275 of 298 advisories said reasona runs two PRs one
    at a time, one line per pair or file, and buried the other 23."""
    units = [_pr(i, "T", files=["src/x.py"]) for i in (1, 2)] + [
        _pr(i, "T", files=["src/y.py"]) for i in (3, 4)
    ]
    assert _shared_source(units, tmp_path) == [
        "`src/x.py`: PRs ['1', '2'], no depends_on edge between any two",
        "`src/y.py`: PRs ['3', '4'], no depends_on edge between any two",
    ]


def test_a_file_mostly_unordered_names_its_ordered_pairs(tmp_path):
    units = [_pr(1, "T", files=["src/x.py"]), _pr(2, "T", deps=[1], files=["src/x.py"]),
             _pr(3, "T", files=["src/x.py"])]
    assert _shared_source(units, tmp_path) == [
        "`src/x.py`: PRs ['1', '2', '3'], a serial span of 3 PRs against a longest depends_on "
        "chain of 2; no depends_on edge between any two except PR 1-PR 2",
    ]


def test_a_file_mostly_ordered_names_its_unordered_pairs(tmp_path):
    units = [_pr(1, "T", files=["src/x.py"]), _pr(2, "T", deps=[1], files=["src/x.py"]),
             _pr(3, "T", deps=[2], files=["src/x.py"]), _pr(4, "T", files=["src/x.py"])]
    assert _shared_source(units, tmp_path) == [
        "`src/x.py`: PRs ['1', '2', '3', '4'], a serial span of 4 PRs against a longest depends_on "
        "chain of 3; no depends_on edge either way: PR 1-PR 4, PR 2-PR 4, PR 3-PR 4",
    ]


def test_the_shared_source_advisory_counts_files_and_pairs(tmp_path):
    units = [_pr(i, "T", files=["src/x.py", "src/y.py"]) for i in (1, 2)]
    sections = _section(1, "T") + _section(2, "T")
    [advisory] = [a for a in _advisories(tmp_path, "".join(units), sections) if "share source" in a]
    assert advisory.splitlines()[0].startswith("2 source files: PRs that share source run at most")
    assert "1 pair with no depends_on edge either way" in advisory.splitlines()[0]


def test_a_shared_doc_stays_out_of_the_shared_source_advisory(tmp_path):
    """Two PRs sharing only a doc run at once: that line stays its own."""
    units = [_pr(i, "T", files=["src/x.py"]) for i in (1, 2)] + [
        _pr(i, "T", files=["docs/a.md"]) for i in (3, 4)
    ]
    sections = "".join(_section(i, "T") for i in (1, 2, 3, 4))
    adv = _advisories(tmp_path, "".join(units), sections)
    [shared] = [a for a in adv if "share source" in a]
    assert "docs/a.md" not in shared
    assert any("PR 3 and PR 4 share non-source ['docs/a.md']" in a for a in adv)


def test_a_source_file_shared_across_independent_prs_reports_its_serial_span(tmp_path):
    """project-d plan 06: ten label PRs each added a check to one
    helper; the pair lines never said that one file set the critical path."""
    units = [_pr(i, "T", files=["src/x.py"]) for i in (1, 2, 3)]
    assert _span(units, tmp_path) == [
        "`src/x.py`: PRs ['1', '2', '3'], a serial span of 3 PRs against a longest depends_on "
        "chain of 1; no depends_on edge between any two",
    ]


def test_a_shared_foundation_does_not_hide_the_serial_span(tmp_path):
    """Every label PR depends_on the foundation, so all of them sit in one
    connected component; the span is still there."""
    units = [_pr(1, "T", files=["src/x.py"])] + [
        _pr(i, "T", deps=[1], files=["src/x.py"]) for i in (2, 3, 4)
    ]
    [line] = _span(units, tmp_path)
    assert "PRs ['1', '2', '3', '4']" in line
    assert "a serial span of 4 PRs against a longest depends_on chain of 2" in line


def test_spans_are_listed_widest_first(tmp_path):
    units = [_pr(i, "T", files=["src/a.py"]) for i in (1, 2, 3)] + [
        _pr(i, "T", files=["src/b.py"]) for i in (4, 5, 6, 7)
    ]
    assert [line.split("`")[1] for line in _span(units, tmp_path)] == ["src/b.py", "src/a.py"]


def test_a_span_lists_its_prs_in_plan_order(tmp_path):
    units = [_pr(i, "T", files=["src/x.py"]) for i in (2, 10, 3)]
    assert "PRs ['2', '10', '3']" in _span(units, tmp_path)[0]


@pytest.mark.parametrize("units", [
    # depends_on already orders every sharer: the serialization is explicit
    [_pr(1, "T", files=["src/x.py"]), _pr(2, "T", deps=[1], files=["src/x.py"]),
     _pr(3, "T", deps=[2], files=["src/x.py"])],
    # two sharers: the pair line already says it
    [_pr(1, "T", files=["src/x.py"]), _pr(2, "T", files=["src/x.py"])],
    # a shared doc runs concurrently
    [_pr(i, "T", files=["docs/a.md"]) for i in (1, 2, 3)],
    # depends_on is already as long as the span: the file sets no new critical path
    [_pr(i, "T", files=["src/x.py"]) for i in (1, 2, 3)]
    + [_pr(4, "T"), _pr(5, "T", deps=[4]), _pr(6, "T", deps=[5])],
])
def test_no_serial_span_without_implicit_serialization(tmp_path, units):
    assert _span(units, tmp_path) == []


def test_an_edge_over_only_a_shared_doc_is_an_advisory(tmp_path):
    """plan-format.md used to ask for this edge; run-plan reconciles a
    shared doc at merge, so it only costs a parallel wave."""
    units = (
        _pr(1, "First", files=["src/a.py", "docs/release.md"])
        + _pr(2, "Second", deps=[1], files=["src/b.py", "docs/release.md", "config/x.yaml"])
    )
    adv = _advisories(tmp_path, units, _section(1, "First") + _section(2, "Second"))
    hits = [a for a in adv if "depends_on 1 shares only" in a]
    assert len(hits) == 1
    assert "PR 2" in hits[0] and "docs/release.md" in hits[0]


@pytest.mark.parametrize(("files_1", "files_2"), [
    (["src/x.py", "docs/release.md"], ["src/x.py", "docs/release.md"]),  # a shared source file
    (["src/a.py"], ["src/b.py"]),                                          # nothing shared: a real ordering
])
def test_an_edge_that_is_not_over_a_shared_doc_alone_is_no_advisory(tmp_path, files_1, files_2):
    units = _pr(1, "First", files=files_1) + _pr(2, "Second", deps=[1], files=files_2)
    adv = _advisories(tmp_path, units, _section(1, "First") + _section(2, "Second"))
    assert not any("shares only" in a for a in adv)


def test_an_edge_over_a_source_directory_is_no_advisory(tmp_path):
    """64-plan: `crates/x/src/` has no extension, so the edge used to read
    as sharing only a doc and reviewers were told to drop it."""
    units = (
        _pr(1, "First", files=["crates/x/src/"])
        + _pr(2, "Second", deps=[1], files=["crates/x/src/main.rs"])
    )
    adv = _advisories(tmp_path, units, _section(1, "First") + _section(2, "Second"))
    assert not any("shares only" in a for a in adv)


def test_an_edge_over_a_doc_glob_is_an_advisory(tmp_path):
    units = _pr(1, "First", files=["docs/*.md"]) + _pr(2, "Second", deps=[1], files=["docs/a.md"])
    adv = _advisories(tmp_path, units, _section(1, "First") + _section(2, "Second"))
    assert any("depends_on 1 shares only non-source ['docs/a.md']" in a for a in adv)


def test_a_directory_over_a_file_with_no_edge_shares_source(tmp_path):
    units = _pr(1, "First", files=["crates/x/src/"]) + _pr(2, "Second", files=["crates/x/src/main.rs"])
    adv = _advisories(tmp_path, units, _section(1, "First") + _section(2, "Second"))
    assert any("share source" in a and "`crates/x/src/main.rs`: PRs ['1', '2']" in a for a in adv)


@pytest.mark.parametrize(("in_tree", "expected"), [
    (True, "share non-source ['Makefile']"),  # the repository holds it as a file
    (False, "`Makefile`: PRs ['1', '2']"),    # not there yet: may be a directory
])
def test_a_shared_extensionless_entry_is_judged_against_the_repository(tmp_path, in_tree, expected):
    """project-d plan 05: a shared `Makefile` read as source, so two
    units that could run concurrently were serialized."""
    if in_tree:
        (tmp_path / "Makefile").write_text("all:\n")
    p = tmp_path / "plan.md"
    units = _pr(1, "First", files=["Makefile"]) + _pr(2, "Second", files=["Makefile"])
    p.write_text(_plan(units, _section(1, "First") + _section(2, "Second")), encoding="utf-8")
    assert any(expected in a for a in check(str(p), tmp_path)["advisories"])


def test_a_transitive_path_over_a_shared_doc_is_no_advisory(tmp_path):
    """Only the edge itself is judged: 3 reaches 1 through 2, and dropping
    nothing would change that."""
    units = (
        _pr(1, "First", files=["docs/release.md"])
        + _pr(2, "Second", deps=[1], files=["src/b.py"])
        + _pr(3, "Third", deps=[2], files=["docs/release.md"])
    )
    sections = _section(1, "First") + _section(2, "Second") + _section(3, "Third")
    assert not any("shares only" in a for a in _advisories(tmp_path, units, sections))


def test_a_pr_touching_three_or_more_crates_gets_a_blast_radius_advisory(tmp_path):
    files = [
        "crates/target-audit/src/lib.rs",
        "crates/target-decision/src/lib.rs",
        "crates/streaming/src/lib.rs",
        "crates/pipeline/src/lib.rs",
    ]
    text = _plan(_pr(1, "Repartition ReasonVolumeAxis", files=files), _section(1, "Repartition ReasonVolumeAxis"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert any("touches 4 crates" in a and "PR 1" in a for a in r["advisories"])


def test_a_pr_touching_two_crates_gets_no_blast_radius_advisory(tmp_path):
    files = ["crates/target-audit/src/lib.rs", "crates/target-decision/src/lib.rs"]
    text = _plan(_pr(1, "Two crates", files=files), _section(1, "Two crates"))
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert not any("touches" in a and "crates" in a for a in r["advisories"])


def test_a_pr_with_no_depends_on_edge_is_no_advisory(tmp_path):
    """A PR nothing depends on and that depends on nothing is the parallel
    wave the depends_on test aims for, not a missing edge."""
    units = _pr(1, "First") + _pr(2, "Second", deps=[1]) + _pr(3, "Third")
    sections = _section(1, "First") + _section(2, "Second") + _section(3, "Third")
    assert _advisories(tmp_path, units, sections) == []


def test_open_decisions_entry_without_key_tag_is_a_violation(tmp_path):
    od = "\n## Open decisions (human)\n\n- Should we do X or Y?\n  - Options: X, Y\n  - Default: X\n"
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("no `[key: ...]` tag" in v for v in r["violations"])


def test_open_decisions_written_as_a_markdown_table_is_a_violation(tmp_path):
    od = "\n## Open decisions (human)\n\n| decision | options |\n| --- | --- |\n| X or Y | X, Y |\n"
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("table row(s) at column 0" in v for v in r["violations"])


def test_a_fenced_open_decisions_example_is_no_section(tmp_path):
    fenced = "```markdown\n## Open decisions (human)\n\n- an example entry\n```\n"
    p = tmp_path / "plan.md"
    p.write_text(_plan(_pr(1, "Add a feature"), _section(1, "Add a feature", extra_items=fenced)), encoding="utf-8")

    assert check(str(p))["open_decisions"]["present"] is False


def test_an_indented_table_under_an_entry_is_a_continuation_not_a_violation(tmp_path):
    od = (
        "\n## Open decisions (human)\n\n"
        "- [key: rejection-delta] Does X inherit Y's contract?\n"
        "  | option | note |\n"
        "  | --- | --- |\n"
        "  | i | accept |\n"
        "  - decided: (i)\n"
    )
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert not any("table row(s)" in v for v in r["violations"])
    assert r["open_decisions"]["entries"] == 1
    assert r["open_decisions"]["decided"] == 1


def test_a_key_shaped_like_a_dumped_signature_is_an_advisory(tmp_path):
    """61-dev's report (project-e plan 61): a dev-authored `[key: ...]` value was a
    dozen prose tokens joined with hyphens (`deliverable-manifest-개수-검증-
    결과만-결함-계약-과제-나눈-남기`) instead of the short kebab-case slug
    PLAN-FORMAT names -- a human reading Open decisions could not tell what
    the entry was about without re-reading the plan's own prose."""
    od = (
        "\n## Open decisions (human)\n\n"
        "- [key: plan-level|deliverable-manifest-count-check-result-only-defect-contract-task] "
        "Does the split leave the manifest short of what the deliverable actually needs?\n"
    )
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert any("does not look like a short kebab-case slug" in a for a in r["advisories"])


def test_a_short_kebab_key_is_not_flagged(tmp_path):
    od = "\n## Open decisions (human)\n\n- [key: rejection-delta] Does X inherit Y's contract?\n"
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert not any("kebab-case slug" in a for a in r["advisories"])


def test_a_well_formed_entry_is_counted_and_carries_its_key(tmp_path):
    od = "\n## Open decisions (human)\n\n- [key: plan-level|foo-bar] A real open question.\n  - Default: foo\n"
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["open_decisions"]["entries"] == 1
    assert r["open_decisions"]["keys"] == ["[key: plan-level|foo-bar]"]
    assert r["open_decisions"]["undecided"] != []


#: Both continuation-tag forms the anchored grammar accepts: bare indent, and
#: indent plus a `- ` bullet marker.
_TAG_PREFIXES = ["  ", "  - "]


@pytest.mark.parametrize("prefix", _TAG_PREFIXES)
def test_an_escalated_entrys_signature_is_collected_apart_from_the_others(tmp_path, prefix):
    od = (
        "\n## Open decisions (human)\n\n"
        "- [key: stuck-finding] A stuck finding.\n"
        f"{prefix}escalated: recurred 2 cycles\n"
        f"{prefix}[sig: {stamp_key('plan-level|foo-bar')}]\n"
        "- [key: plan-level|plain] An ordinary question.\n"
    )
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["open_decisions"]["keys"] == ["[key: stuck-finding]", "[key: plan-level|plain]"]
    # `check_plan` keeps the value FRAMED -- `orchestrate._plan_escalated_
    # keys()` is the sole unstamper (see `[key: repo-key-anchor]`).
    assert r["open_decisions"]["escalated_keys"] == [stamp_key("plan-level|foo-bar")]


@pytest.mark.parametrize("bad_sig", ["k0 plan-level|foo-bar", "plan-level|foo-bar"])
def test_an_escalated_entrys_foreign_or_unstamped_signature_is_an_advisory(tmp_path, bad_sig):
    """A value under a schema this release did not write, or with no schema
    at all (every signature written before this schema existed), is
    UNUSABLE -- reported exactly like a missing `[sig: ...]` tag, never a
    format violation, and the run continues."""
    od = (
        "\n## Open decisions (human)\n\n"
        "- [key: stuck-finding] A stuck finding.\n"
        "  - escalated: recurred 2 cycles\n"
        f"  - [sig: {bad_sig}]\n"
    )
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert r["open_decisions"]["escalated_keys"] == []
    assert any("different key schema" in a for a in r["advisories"])


@pytest.mark.parametrize("prefix", _TAG_PREFIXES)
def test_an_escalated_entry_missing_its_signature_is_an_advisory_not_a_violation(tmp_path, prefix):
    """The defect warns; it never blocks -- a missing `[sig: ...]` costs the
    entry its escalation drop, but the plan-format gate still PASSes and the
    run continues (`[key: legacy-signature-keys]`)."""
    od = f"\n## Open decisions (human)\n\n- [key: stuck-finding] A stuck finding.\n{prefix}escalated: recurred 2 cycles\n"
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["verdict"] == "PASS"
    assert r["open_decisions"]["escalated_keys"] == []
    assert any("no `[sig: ...]` tag" in a for a in r["advisories"])


def test_an_entry_that_only_quotes_escalated_in_prose_is_not_an_escalation(tmp_path):
    """This plan's own `[key: legacy-signature-keys]` entry names the tag
    twice while deciding what happens to a legacy name -- that must not be
    read as an escalation by either reader (`report.py`'s own test asserts
    the same against `_open_decision_entries()`)."""
    plan_text = _DECISION_NAMES_PLAN.read_text(encoding="utf-8")
    section = plan_text[plan_text.index("## Open decisions (human)"):]
    assert "`escalated:` entry" in section  # the entry still quotes the tag
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), "\n" + section)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert "[key: legacy-signature-keys]" in r["open_decisions"]["keys"]
    assert r["open_decisions"]["escalated_keys"] == []
    assert not any("[sig: ...]" in a for a in r["advisories"])


def test_decided_keeps_matching_wherever_it_appears(tmp_path):
    """`decided:` stays UNANCHORED -- only `escalated:`/`[sig: ...]` moved to
    a line of their own. An inline decision on the first bullet line and one
    inside continuation prose both still count."""
    od = (
        "\n## Open decisions (human)\n\n"
        "- [key: inline-decided] Which cap? decided: 10\n"
        "- [key: prose-decided] Which retry policy?\n"
        "  - Context: the operator decided: exponential, in prose\n"
    )
    text = _plan(_pr(1, "Add a feature"), _section(1, "Add a feature"), od)
    p = tmp_path / "plan.md"
    p.write_text(text, encoding="utf-8")
    r = check(str(p))
    assert r["open_decisions"]["decided"] == 2
    assert r["open_decisions"]["undecided"] == []


@pytest.mark.parametrize("deps", [[], [1]])
def test_prs_sharing_only_an_exempt_file_get_no_shared_file_advisory(tmp_path, deps):
    """Every unit adding a test adds a `mod` line to its crate's
    `tests/it/main.rs`: a line per pair would bury the plan's other
    advisories, and the pair runs at once anyway."""
    units = _pr(1, "T", files=["crates/x/tests/it/main.rs"]) + _pr(
        2, "T", deps=deps, files=["crates/x/tests/it/main.rs"],
    )
    p = tmp_path / "plan.md"
    p.write_text(_plan(units, _section(1, "T") + _section(2, "T")), encoding="utf-8")

    exempt = check(str(p), tmp_path, exempt=("*/tests/it/main.rs",))["advisories"]
    plain = check(str(p), tmp_path)["advisories"]

    assert not any("crates/x/tests/it/main.rs" in a for a in exempt)
    assert any("crates/x/tests/it/main.rs" in a for a in plain) is not bool(deps)
