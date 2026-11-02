import itertools

from reasona import plan_doc
from reasona.plan_doc import DocState, classify_state, preflight, scope_guard, ship_set_delta


def _pr_unit_yaml(index: int, title: str, deps: list[int] | None = None) -> str:
    deps = deps or []
    return (
        f"  - index: {index}\n"
        f'    title: "{title}"\n'
        "    type: feat\n"
        f"    depends_on: {deps!r}\n"
        "    files: []\n"
    )


def _section(index: int, title: str) -> str:
    return f"""## PR {index}: {title}

**Items**:
- [ ] do the thing

**Design / cross-PR notes**: notes

**Tests (positive + negative)**: tests

**Rollback**: revert
"""


def _plan(
    h1: str = "Plan 12: Sample plan title",
    *,
    units: list[tuple[int, str, list[int]]] | None = None,
    background: str = "Some background prose describing why this plan exists. It has two sentences.",
    open_decisions: str = "",
) -> str:
    units = units or [(1, "Add a feature", [])]
    units_yaml = "".join(_pr_unit_yaml(i, t, d) for i, t, d in units)
    sections = "\n".join(_section(i, t) for i, t, _ in units)
    return f"""---
plan: sample
index_family: arabic
pr_units:
{units_yaml}---

# {h1}

{background}

{sections}
{open_decisions}
"""


def _skip_lint(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)


def test_shippable_document_passes_both_gates(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is True
    assert r.violations == []
    assert r.context is not None


def test_classify_state_totals_every_combination():
    expected: dict[tuple[bool, bool, bool], DocState] = {}
    for tracked, working_tree_changed, has_commits in itertools.product([False, True], repeat=3):
        if not tracked:
            expected[(tracked, working_tree_changed, has_commits)] = DocState.NEW
        elif working_tree_changed:
            expected[(tracked, working_tree_changed, has_commits)] = DocState.UPDATE
        elif has_commits:
            expected[(tracked, working_tree_changed, has_commits)] = DocState.COMMITTED
        else:
            expected[(tracked, working_tree_changed, has_commits)] = DocState.NOTHING_TO_SHIP

    seen_states = set()
    for (tracked, working_tree_changed, has_commits), want in expected.items():
        commits_ahead = ["deadbeef"] if has_commits else []
        got = classify_state(
            tracked=tracked, working_tree_changed=working_tree_changed, commits_ahead=commits_ahead,
        )
        assert got is want
        seen_states.add(got)
    assert seen_states == {DocState.NEW, DocState.UPDATE, DocState.COMMITTED, DocState.NOTHING_TO_SHIP}


def test_committed_state_carries_commits_ahead_and_branch(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(
        plan_file=str(p), tracked=True, working_tree_changed=False,
        commits_ahead=["abc123"], branch="ship/sample",
        repo_root=str(tmp_path),
    )
    assert r.passed is True
    assert r.state is DocState.COMMITTED
    assert r.commits_ahead == ["abc123"]
    assert r.branch == "ship/sample"


def test_subject_suffix_new_vs_update_and_committed(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")

    new_r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert new_r.context.subject.endswith("PRD author")

    update_r = preflight(plan_file=str(p), tracked=True, working_tree_changed=True, repo_root=str(tmp_path))
    assert update_r.context.subject.endswith("PRD update")

    committed_r = preflight(
        plan_file=str(p), tracked=True, working_tree_changed=False, commits_ahead=["a"],
        repo_root=str(tmp_path),
    )
    assert committed_r.context.subject.endswith("PRD update")


def test_plan_n_prefix_stripped_from_h1(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(h1="Plan 12: Sample plan title"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.context.subject.startswith("Sample plan title")
    assert "Plan 12" not in r.context.subject


def test_long_cjk_title_shortened_within_100_display_columns(tmp_path, monkeypatch):
    from reasona.squash import display_width

    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    long_title = "계획서 " * 40  # wide glyphs, well past the budget
    p.write_text(_plan(h1=f"Plan 3: {long_title}"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    title = f"docs: {r.context.subject}"
    assert display_width(title) <= 100


def test_ship_set_is_the_named_file_only(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    (tmp_path / "other-draft.md").write_text("draft", encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.ship_set == frozenset({"plan.md"})


def test_ship_set_normalized_relative_to_repo_root(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    p = tmp_path / "docs" / "plans" / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.ship_set == frozenset({"docs/plans/plan.md"})


def test_ship_set_left_verbatim_when_the_plan_sits_outside_repo_root(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    p = outside / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(
        plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(root),
    )
    assert r.ship_set == frozenset({str(p)})


def test_subject_marker_survives_a_long_h1(tmp_path, monkeypatch):
    from reasona.squash import display_width

    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    long_title = "A" * 88  # 88 display columns -- close enough to the 94-column
    # budget that appending " PRD update" (11 columns) alone would overrun it.
    p.write_text(_plan(h1=f"Plan 12: {long_title}"), encoding="utf-8")
    r = preflight(
        plan_file=str(p), tracked=True, working_tree_changed=False, commits_ahead=["a"],
        repo_root=str(tmp_path),
    )
    assert r.passed is True
    assert r.context.subject.endswith(" PRD update")
    assert display_width(f"docs: {r.context.subject}") <= 100


def test_manifest_context_extracted_exactly(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(
        _plan(units=[(1, "Add a feature", []), (2, "Add another feature", [1])]),
        encoding="utf-8",
    )
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    units = r.context.units
    assert [u.index for u in units] == ["1", "2"]
    assert [u.title for u in units] == ["Add a feature", "Add another feature"]
    assert units[1].depends_on == ["1"]


def test_open_decisions_counted_total_and_undecided(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    od = (
        "\n## Open decisions (human)\n\n"
        "- [key: foo] An undecided question.\n"
        "  - Options: A, B\n\n"
        "- [key: bar] A decided question.\n"
        "  - decided: (i)\n"
    )
    p = tmp_path / "plan.md"
    p.write_text(_plan(open_decisions=od), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.context.open_decision_total == 2
    assert r.context.open_decision_undecided == 1
    assert r.context.open_decision_undecided_keys == ["foo"]


def test_open_decisions_absent_when_none(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.context.open_decision_undecided == 0
    assert r.context.open_decision_undecided_keys == []


def test_document_failing_structure_gate_rejected_with_violations(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text("# no frontmatter here\n", encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert r.violations
    assert r.context is None


def test_document_with_no_manifest_rejected(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text("---\nplan: sample\nindex_family: arabic\n---\n\n# Title\n", encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False


def test_nothing_to_ship_rejected(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=True, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert r.state is DocState.NOTHING_TO_SHIP


def test_h1_with_plan_file_path_rejected_then_accepted_once_fixed(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(h1="Plan 2: docs/plans/02-plan-document-ship.md"), encoding="utf-8")
    bad = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert bad.passed is False
    assert "docs/plans/02-plan-document-ship.md" in bad.reason

    p.write_text(_plan(h1="Plan 2: The plan-document ship command"), encoding="utf-8")
    good = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert good.passed is True


def test_h1_carrying_a_closing_ref_rejected(tmp_path, monkeypatch):
    """An H1-derived subject carrying a `#N` reaches `squash.guard()`'s T2
    rule downstream with no `fallback` supplied -- `preflight()` must reject
    it itself, before the PR, CI and gh-review all run for nothing."""
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(h1="Plan 7: Rework the retry path after #123"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert "T2" in r.reason


def test_h1_carrying_a_unit_number_rejected(tmp_path, monkeypatch):
    """A unit number in the H1 reaches the squash title, where `T4` fails it
    with no fallback -- `preflight()` rejects it first."""
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(h1="Plan 7: Split PR 3 into two units"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert "T4" in r.reason


def test_h1_naming_its_own_plan_rejected(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "07-retry-plan.md"
    p.write_text(_plan(h1="Plan 7: Retry path as plan 07 decided"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert "T4" in r.reason


def test_h1_naming_another_plan_passes(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "07-retry-plan.md"
    p.write_text(_plan(h1="Plan 7: Retry path that plan 05 left open"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is True, r.reason


def test_h1_carrying_a_forbidden_trailer_word_rejected(tmp_path, monkeypatch):
    """The bare word `cursor` is one of `squash._TRAILER_WORDS` -- an H1
    that happens to use it in prose must be rejected the same way a `#N`
    is, not only the closing-reference case above."""
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(h1="Plan 3: Cursor adapter parity"), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert "T2" in r.reason


def test_h1_over_title_width_alone_is_not_rejected_here(tmp_path, monkeypatch):
    """T3 (title width) is `squash.guard()`'s to catch on the width-truncated
    subject, not this probe's to catch on the untruncated `core_subject` --
    a long-but-otherwise-clean H1 must still pass, exactly as
    `test_long_cjk_title_shortened_within_100_display_columns` expects."""
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(h1="Plan 3: " + "wide word " * 40), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is True


def test_document_with_no_h1_rejected(tmp_path, monkeypatch):
    """`check_plan.check()` never requires an H1 -- a manifest-valid document
    with `## PR <n>:` sections but no `# ` line passes the structure and
    lint gates and reaches this branch. Left untested, a regression that
    made this branch return a passing result with `context=None` would
    surface downstream as an `AttributeError`, not a stated rejection."""
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(
        "---\n"
        "plan: sample\n"
        "index_family: arabic\n"
        "pr_units:\n"
        f"{_pr_unit_yaml(1, 'Add a feature')}"
        "---\n\n"
        f"{_section(1, 'Add a feature')}",
        encoding="utf-8",
    )
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert r.reason == "plan document has no top-level heading to derive a subject from"
    assert r.context is None


def test_no_rejection_when_lint_skipped_for_want_of_configuration(tmp_path, monkeypatch):
    _skip_lint(monkeypatch)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is True
    assert r.diagnostics["lint"]["tool"] is None
    assert r.diagnostics["lint"]["ok"] is True
    assert r.context.lint_tool is None


def test_shippable_document_actually_passes_the_lint_gate(tmp_path, monkeypatch):
    from reasona.agent import runner

    def fake_which(name):
        return "/usr/bin/markdownlint-cli2" if name == "markdownlint-cli2" else None

    def fake_capture(command, *, cwd, timeout):
        return runner.Captured(rc=0, output="", timed_out=False)

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(runner, "capture", fake_capture)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is True
    assert r.diagnostics["lint"]["tool"] == "markdownlint-cli2"
    assert r.diagnostics["lint"]["ok"] is True
    assert r.context.lint_tool == "markdownlint-cli2"


def test_lint_failure_rejects(tmp_path, monkeypatch):
    from reasona.agent import runner

    def fake_which(name):
        return "/usr/bin/markdownlint-cli2" if name == "markdownlint-cli2" else None

    def fake_capture(command, *, cwd, timeout):
        return runner.Captured(rc=1, output="plan.md:3 MD013 line too long", timed_out=False)

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(runner, "capture", fake_capture)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert any("lint" in v for v in r.violations)


def test_structure_violations_survive_a_simultaneous_lint_failure(tmp_path, monkeypatch):
    from reasona.agent import runner

    def fake_which(name):
        return "/usr/bin/markdownlint-cli2" if name == "markdownlint-cli2" else None

    def fake_capture(command, *, cwd, timeout):
        return runner.Captured(rc=1, output="plan.md:3 MD013 line too long", timed_out=False)

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(runner, "capture", fake_capture)
    p = tmp_path / "plan.md"
    p.write_text("# no frontmatter here\n", encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert r.reason == "plan document failed the structure gate"
    assert r.violations
    assert all("markdown lint" not in v for v in r.violations)


def test_missing_plan_file_rejects_via_the_read_failure_path(tmp_path):
    missing = tmp_path / "does-not-exist.md"
    r = preflight(
        plan_file=str(missing), tracked=False, working_tree_changed=False, repo_root=str(tmp_path),
    )
    assert r.passed is False
    assert r.reason == "plan document could not be read"
    assert any("cannot read file" in v for v in r.violations)


def test_non_utf8_plan_file_rejects_via_the_read_failure_path(tmp_path):
    p = tmp_path / "plan.md"
    p.write_bytes(b"\xff\xfe not valid utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert r.reason == "plan document could not be read"
    assert any("cannot read file" in v for v in r.violations)


def test_hung_lint_tool_rejects_via_the_read_failure_path(tmp_path, monkeypatch):
    """The comment above `preflight()`'s read-failure guard names a hung
    `markdownlint-cli2` raising `subprocess.TimeoutExpired` as the reason
    `subprocess.SubprocessError` sits in that guard's exception tuple
    alongside `OSError`/`UnicodeDecodeError` -- nothing pinned it."""
    import subprocess

    def fake_gate(plan_file, repo_root):
        raise subprocess.TimeoutExpired(cmd=["markdownlint-cli2"], timeout=60)

    monkeypatch.setattr("reasona.plan.format_gate.gate", fake_gate)
    p = tmp_path / "plan.md"
    p.write_text(_plan(), encoding="utf-8")
    r = preflight(plan_file=str(p), tracked=False, working_tree_changed=False, repo_root=str(tmp_path))
    assert r.passed is False
    assert r.reason == "plan document could not be read"
    assert any("cannot read file" in v for v in r.violations)


# --- ship_set_delta ---------------------------------------------------


def test_delta_excludes_a_baseline_sibling_left_byte_for_byte_alone():
    baseline = {"docs/plans/sibling.md": "hash-a"}
    current = {"docs/plans/sibling.md": "hash-a"}
    delta = ship_set_delta(["?? docs/plans/sibling.md"], baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset()


def test_delta_includes_a_baseline_sibling_with_changed_content():
    baseline = {"docs/plans/sibling.md": "hash-a"}
    current = {"docs/plans/sibling.md": "hash-b"}
    delta = ship_set_delta(["?? docs/plans/sibling.md"], baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/sibling.md"})


def test_delta_includes_a_deleted_baseline_sibling():
    baseline = {"docs/plans/sibling.md": "hash-a"}
    current = {"docs/plans/sibling.md": None}
    delta = ship_set_delta([], baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/sibling.md"})


def test_delta_includes_a_path_untracked_only_since_baseline():
    baseline: dict[str, str | None] = {}
    current: dict[str, str | None] = {}
    status_lines = ["?? docs/plans/new-draft.md"]
    delta = ship_set_delta(status_lines, baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/new-draft.md"})


def test_delta_includes_a_tracked_modification_from_status():
    baseline: dict[str, str | None] = {}
    current: dict[str, str | None] = {}
    status_lines = [" M README.md"]
    delta = ship_set_delta(status_lines, baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset({"README.md"})


def test_delta_decodes_a_c_quoted_non_ascii_status_path():
    quoted = r'?? "docs/plans/03-\352\263\204\355\232\215.md"'
    delta = ship_set_delta([quoted], {}, {}, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/03-계획.md"})


def test_a_c_quoted_ship_set_member_is_not_reported_as_delta():
    quoted = r'?? "docs/plans/03-\352\263\204\355\232\215.md"'
    delta = ship_set_delta([quoted], {}, {}, {"docs/plans/03-계획.md"})
    assert delta == frozenset()


def test_delta_decodes_a_c_quoted_rename_destination():
    quoted = r'R  "docs/plans/old.md" -> "docs/plans/03-\352\263\204\355\232\215.md"'
    delta = ship_set_delta([quoted], {}, {}, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/old.md", "docs/plans/03-계획.md"})


def test_delta_carries_a_rename_sources_deletion_when_the_destination_is_the_ship_set():
    """An author who `git mv`s a sibling draft onto the ship-set member and
    stages the rename: the destination alone is excluded by ship-set
    subtraction, but the source's own deletion must still surface, or PR 3's
    adapter sees a clean tree and commits the sibling's deletion unreviewed."""
    line = "R  docs/plans/sibling-draft.md -> docs/plans/target.md"
    delta = ship_set_delta([line], {}, {}, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/sibling-draft.md"})


def test_delta_excludes_a_copy_sources_untouched_content():
    """Unlike a rename, `git mv` never removed the source of a copy (`C`,
    `status.renames=copies`) -- only the destination belongs in the delta."""
    line = "C  docs/plans/sibling-draft.md -> docs/plans/target.md"
    delta = ship_set_delta([line], {}, {}, {"docs/plans/target.md"})
    assert delta == frozenset()


def test_delta_preserves_a_path_with_leading_or_trailing_whitespace():
    status_lines = [" M  leading-space.md"]
    delta = ship_set_delta(status_lines, {}, {}, {"docs/plans/target.md"})
    assert delta == frozenset({" leading-space.md"})


def test_delta_ignores_a_branch_header_and_an_ignored_entry():
    status_lines = ["## main...origin/main", "!! docs/plans/build/", " M README.md"]
    delta = ship_set_delta(status_lines, {}, {}, {"docs/plans/target.md"})
    assert delta == frozenset({"README.md"})


# --- _truncate_to_width ---------------------------------------------------


def test_truncate_to_width_hard_splits_a_second_word_wider_than_the_budget():
    """The first word alone fits the budget; the second is wider than the
    WHOLE budget, not merely what is left of it after the first. Before the
    fix, the loop broke the moment the second word did not fit and returned
    the first word alone, wasting every column the first word had not
    spent -- the same distinction `gh_pr._truncate_subject()` draws for a
    PR/commit title's own overlong word."""
    text = "A " + "B" * 30
    result = plan_doc._truncate_to_width(text, 20)
    assert result == "A " + "B" * 18
    assert len(result) == 20


def test_truncate_to_width_keeps_a_normal_word_boundary_break():
    """A later word merely too wide for what is LEFT of the budget, but
    narrower than the budget as a whole, still breaks at the word boundary
    -- the hard-split only fires for a word wider than the full budget."""
    text = "AAAAAAAAAAAAAAAA BBBBBBBBBB"
    result = plan_doc._truncate_to_width(text, 20)
    assert result == "AAAAAAAAAAAAAAAA"


# --- _extract_h1_and_background -----------------------------------------


def test_h1_scan_skips_a_hash_line_inside_a_fenced_example():
    lines = ["```", "# Not the real H1", "```", "# Real H1", "", "Background prose."]
    h1, background = plan_doc._extract_h1_and_background(lines)
    assert h1 == "Real H1"
    assert background == "Background prose."


def test_background_scan_skips_a_pr_heading_inside_a_fenced_example():
    lines = [
        "# Real H1", "", "Background prose.", "",
        "```", "## PR 1: not a real section", "```",
        "More background.", "", "## PR 1: Real section",
    ]
    h1, background = plan_doc._extract_h1_and_background(lines)
    assert h1 == "Real H1"
    assert background == (
        "Background prose.\n\n```\n## PR 1: not a real section\n```\nMore background."
    )


def test_background_scan_still_finds_the_first_pr_heading_past_an_unclosed_fence():
    """A fence the background opens and never closes: unlike the closed
    example above, this fence must not be allowed to mask every line after
    it -- the real `## PR 1:` heading included -- as still being "inside"
    it. Before the fix, `fenced_lines()` left the mask `True` from the
    open marker all the way to end of file once the fence never found its
    close, so this scan never saw the real heading and `background` grew to
    swallow the rest of the document."""
    lines = [
        "# Real H1", "", "Background prose.", "```", "dangling fence, never closed",
        "## PR 1: Real section",
    ]
    h1, background = plan_doc._extract_h1_and_background(lines)
    assert h1 == "Real H1"
    assert background == "Background prose.\n```\ndangling fence, never closed"


def test_background_ends_at_the_pr_heading_run_plan_reads():
    """A line `run-plan` does not read as a PR heading (two spaces after
    `##`) is background like any other."""
    lines = ["# Real H1", "", "Background prose.", "##  PR 0: a draft note", "", "## PR 1: Real section"]

    h1, background = plan_doc._extract_h1_and_background(lines)

    assert background == "Background prose.\n##  PR 0: a draft note"


def test_delta_excludes_the_ship_set_itself():
    baseline: dict[str, str | None] = {}
    current: dict[str, str | None] = {}
    status_lines = [" M docs/plans/target.md"]
    delta = ship_set_delta(status_lines, baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset()


# --- scope_guard --------------------------------------------------------


def test_scope_guard_passes_when_only_untouched_siblings_sit_outside_ship_set():
    baseline = {"docs/plans/sibling.md": "hash-a"}
    current = {"docs/plans/sibling.md": "hash-a"}
    delta = ship_set_delta([], baseline, current, {"docs/plans/target.md"})
    assert scope_guard(diff_against_base=[], delta=delta) == []


def test_scope_guard_accepts_a_c_quoted_committed_plan_path():
    quoted = r'"docs/plans/03-\352\263\204\355\232\215.md"'
    assert scope_guard(diff_against_base=[quoted], delta=[]) == []


def test_scope_guard_still_rejects_a_c_quoted_path_outside_docs_plans():
    quoted = r'"docs/03-\352\263\204\355\232\215.md"'
    v = scope_guard(diff_against_base=[quoted], delta=[])
    assert v == ["docs/03-계획.md: committed markdown change outside docs/plans/"]


def test_scope_guard_rejects_a_c_quoted_non_markdown_delta_path():
    quoted = r'"src/03-\352\263\204\355\232\215.rs"'
    v = scope_guard(diff_against_base=[], delta=[quoted])
    assert v == ["src/03-계획.rs: ship-set delta carries a non-markdown path"]


def test_scope_guard_rejects_a_committed_non_markdown_path():
    v = scope_guard(diff_against_base=["src/lib.rs"], delta=[])
    assert v
    v2 = scope_guard(diff_against_base=["tool.py"], delta=[])
    assert v2


def test_scope_guard_rejects_a_committed_readme_change():
    v = scope_guard(diff_against_base=["README.md"], delta=[])
    assert v


def test_scope_guard_accepts_a_committed_change_confined_to_docs_plans():
    v = scope_guard(diff_against_base=["docs/plans/other.md"], delta=[])
    assert v == []


def test_scope_guard_ignores_markdown_delta_membership_even_when_rewritten():
    baseline = {"docs/plans/sibling.md": "hash-a"}
    current = {"docs/plans/sibling.md": "hash-b"}
    delta = ship_set_delta([], baseline, current, {"docs/plans/target.md"})
    assert delta == frozenset({"docs/plans/sibling.md"})
    assert scope_guard(diff_against_base=[], delta=delta) == []


# ---------------------------------------------------------------------------
# Line endings: a CRLF document merges, and is written back, in CRLF.

_LABELS = ("ours", "base", "theirs")
_BASE = "# Plan\n\n## A\nalpha\n\n## B\nbeta\n"
_OURS = _BASE.replace("alpha", "alpha edited")
_THEIRS = _BASE.replace("beta", "beta revised")


def _crlf(text: str) -> bytes:
    return text.replace("\n", "\r\n").encode()


def test_lf_ours_merges_with_crlf_blobs_into_lf():
    """refine-plan's case: its revision is LF text, the blobs are a CRLF
    document's bytes. Every line differed, so every merge conflicted."""
    merged, why = plan_doc.merge_revision(_OURS.encode(), _crlf(_BASE), _crlf(_THEIRS), labels=_LABELS)

    assert merged == _OURS.replace("beta", "beta revised").encode(), why


def test_crlf_ours_merges_with_lf_blobs_into_crlf():
    """ship-plan's case under `core.autocrlf` or `eol=crlf`: the working
    copy is CRLF while the blobs are LF."""
    merged, why = plan_doc.merge_revision(_crlf(_OURS), _BASE.encode(), _THEIRS.encode(), labels=_LABELS)

    assert merged == _crlf(_OURS.replace("beta", "beta revised")), why


def test_lf_sides_merge_into_lf():
    merged, why = plan_doc.merge_revision(_OURS.encode(), _BASE.encode(), _THEIRS.encode(), labels=_LABELS)

    assert merged == _OURS.replace("beta", "beta revised").encode(), why


def test_a_real_conflict_across_line_endings_still_conflicts():
    clash = _BASE.replace("alpha", "alpha per them")

    merged, why = plan_doc.merge_revision(_OURS.encode(), _crlf(_BASE), _crlf(clash), labels=_LABELS)

    assert merged is None
    assert "conflict" in why


def test_newline_of_reads_the_ending_most_lines_use():
    assert plan_doc.newline_of(b"a\r\nb\r\nc\n") == "\r\n"
    assert plan_doc.newline_of(b"a\nb\nc\r\n") == "\n"
    assert plan_doc.newline_of(b"no line break") == "\n"


def test_as_text_reads_bytes_as_read_text_does(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_bytes(_crlf(_BASE))

    assert plan_doc.as_text(doc.read_bytes()) == doc.read_text(encoding="utf-8") == _BASE


def test_rewrite_keeps_the_files_crlf(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_bytes(_crlf(_BASE))

    plan_doc.rewrite(doc, _OURS)

    assert doc.read_bytes() == _crlf(_OURS)


def test_rewrite_keeps_the_files_lf(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_bytes(_BASE.encode())

    plan_doc.rewrite(doc, _OURS)

    assert doc.read_bytes() == _OURS.encode()
