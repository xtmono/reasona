"""Plan-level teardown reporting -- item 6 of the dev-ralf source-level
parity re-check (docs/ARCHITECTURE.md §3.14.7). Ports dev-ralf's
`completeness.py` (names a plan promised that the repo never got) and
`scope_report.py` (source files a unit touched but never declared). Both
report and never block.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace

from reasona import plan_report
from reasona.final_phase import MERGED, TailResult
from reasona.orchestrate import UnitOutcome
from reasona.plan_compile import PRUnit


def _unit(index="1", section="", files=None):
    return PRUnit(index=index, title=f"unit {index}", section=section, files=files or [])


# --- completeness ---------------------------------------------------------

def test_a_promised_name_that_exists_is_not_reported(tmp_path):
    (tmp_path / "src.py").write_text("def resolve_flow_part():\n    pass\n")
    units = [_unit(section="Add `resolve_flow_part` to the resolver.")]
    r = plan_report.completeness(tmp_path, units)
    assert r.clean
    assert r.checked == 1


def test_a_promised_name_the_repo_never_got_is_reported(tmp_path):
    (tmp_path / "src.py").write_text("def something_else():\n    pass\n")
    units = [_unit(section="Add `resolve_flow_part` to the resolver.")]
    r = plan_report.completeness(tmp_path, units)
    assert not r.clean
    assert r.absent["1"] == ["resolve_flow_part"]


def test_a_promised_file_path_counts_as_present_when_the_path_exists(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "thing.py").write_text("x = 1\n")
    units = [_unit(section="Create `pkg/thing.py`.")]
    assert plan_report.completeness(tmp_path, units).clean


def test_a_qualified_attribute_reached_only_through_an_instance_is_not_reported(tmp_path):
    """`ClassName.attr` almost never appears verbatim in Python source --
    code reaches the field through an instance (`result.reason`). A plan
    quoting the qualified form for clarity must not flag a field that
    genuinely exists just because the dotted spelling itself is absent."""
    (tmp_path / "src.py").write_text(
        "class GhReviewResult:\n"
        "    reason: str\n"
        "\n"
        "def f():\n"
        "    result = GhReviewResult(passed=False, reason='x')\n"
        "    return result.reason\n"
    )
    units = [_unit(section="A caller reading `GhReviewResult.reason` can tell them apart.")]
    assert plan_report.completeness(tmp_path, units).clean


def test_a_qualified_name_whose_attribute_genuinely_does_not_exist_is_still_reported(tmp_path):
    """The fallback must not paper over a real absence -- only the
    qualifier existing is not enough if the attribute itself is nowhere."""
    (tmp_path / "src.py").write_text("class GhReviewResult:\n    passed: bool\n")
    units = [_unit(section="See `GhReviewResult.reason`.")]
    r = plan_report.completeness(tmp_path, units)
    assert not r.clean
    assert r.absent["1"] == ["GhReviewResult.reason"]


def test_a_qualified_name_whose_qualifier_does_not_exist_is_still_reported(tmp_path):
    (tmp_path / "src.py").write_text("reason = 'x'\n")
    units = [_unit(section="See `GhReviewResult.reason`.")]
    r = plan_report.completeness(tmp_path, units)
    assert not r.clean
    assert r.absent["1"] == ["GhReviewResult.reason"]


def test_a_call_chain_whose_parts_share_a_file_is_not_reported(tmp_path):
    """project-e plan 66-7: `route.selection.grades.effective_subject()` was
    reported though the code reaches it through bindings, never by that
    spelling."""
    (tmp_path / "src.rs").write_text(
        "let selection = &route.selection;\nlet subject = selection.grades.effective_subject();\n"
    )
    units = [_unit(section="Read `route.selection.grades.effective_subject()`.")]
    assert plan_report.completeness(tmp_path, units).clean


def test_a_call_chain_whose_parts_are_in_different_files_is_still_reported(tmp_path):
    (tmp_path / "a.rs").write_text("let selection = &route.selection;\n")
    (tmp_path / "b.rs").write_text("let subject = grades.effective_subject();\n")
    units = [_unit(section="Read `route.selection.grades.effective_subject()`.")]
    assert plan_report.completeness(tmp_path, units).absent["1"] == ["route.selection.grades.effective_subject"]


def test_a_call_chain_whose_parts_are_only_file_paths_is_still_reported(tmp_path):
    for name in ("route.txt", "selection.txt", "grades.txt", "effective_subject.txt"):
        (tmp_path / name).write_text("x\n")
    units = [_unit(section="Read `route.selection.grades.effective_subject()`.")]
    assert plan_report.completeness(tmp_path, units).absent["1"] == ["route.selection.grades.effective_subject"]


def test_a_file_name_whose_parts_share_a_file_is_still_reported(tmp_path):
    """`app.config.yaml` is a file to create, not a call chain."""
    (tmp_path / "src.py").write_text("app = load(config, 'yaml')\n")
    units = [_unit(section="Create `app.config.yaml`.")]
    assert plan_report.completeness(tmp_path, units).absent["1"] == ["app.config.yaml"]


def test_a_name_present_only_in_another_units_output_still_counts(tmp_path):
    """Plan-level, not per-PR: a plan legitimately names something a LATER
    unit builds, which is exactly why dev-ralf abandoned the per-PR variant
    (19.7% flagged, 0 real findings)."""
    (tmp_path / "src.py").write_text("def built_by_unit_two():\n    pass\n")
    units = [
        _unit(index="1", section="Unit 2 will add `built_by_unit_two`."),
        _unit(index="2", section="Add `built_by_unit_two`."),
    ]
    assert plan_report.completeness(tmp_path, units).clean


def test_plan_documents_are_excluded_from_the_corpus(tmp_path):
    """A name appearing ONLY in the plan that promised it is the absence
    being looked for -- the plan file must not be its own evidence."""
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "p.md").write_text("Add `never_implemented_thing`.\n")
    units = [_unit(section="Add `never_implemented_thing`.")]
    r = plan_report.completeness(tmp_path, units)
    assert r.absent["1"] == ["never_implemented_thing"]


def test_the_plan_file_itself_is_excluded_even_outside_docs_plans(tmp_path):
    """`run-plan` takes a plan file from anywhere, so the `docs/plans/`
    prefix dev-ralf hardcodes is not enough: a plan kept anywhere else was
    its own evidence and made this report silently always clean. Caught by
    running the reporter against a real repo, not by the fixture above
    (which happened to use the conventional directory)."""
    plan = tmp_path / "plan.md"
    plan.write_text("Add `never_built_thing`.\n")
    (tmp_path / "src.py").write_text("x = 1\n")
    units = [_unit(section="Add `never_built_thing`.")]

    assert plan_report.completeness(tmp_path, units).clean  # without the exclusion: wrong
    r = plan_report.completeness(tmp_path, units, plan_path=plan)
    assert r.absent["1"] == ["never_built_thing"]


def test_prose_and_short_tokens_are_not_treated_as_promised_names(tmp_path):
    (tmp_path / "src.py").write_text("x = 1\n")
    units = [_unit(section="Use `the parser` and `a` and `ok` carefully.")]
    r = plan_report.completeness(tmp_path, units)
    assert r.checked == 0
    assert r.clean


# --- scope divergence -----------------------------------------------------

def _outcome(stage_name, declared, changed):
    return UnitOutcome(
        stage_name=stage_name, profile="rust-dev", status="shipped", reason="ok",
        unit=_unit(index=stage_name, files=declared),
        tail=TailResult(stage_name=stage_name, status=MERGED, reason="ok", changed_files=changed),
    )


def test_a_file_the_unit_widened_its_files_to_is_not_undeclared():
    """project-e plan 65-1: the end-of-run scope line said 14 of 41 units touched
    an undeclared source file, judged against the startup `files:`; the
    units had added all but one of those files to their own `files:`."""
    out = _outcome("pr-1", ["src/a.py"], ["src/a.py", "src/widened.py", "src/stray.py"])
    out.tail.declared_files = ["src/a.py", "src/widened.py", "docs/plans/p.md"]

    r = plan_report.scope_divergence([out])

    assert r.undeclared["pr-1"] == ["src/stray.py"]


def test_two_units_widening_to_one_file_still_conflict():
    """The conflict line says the scheduler could not have serialized the
    pair, and it scheduled from the startup `files:`."""
    outs = [_outcome(f"pr-{i}", ["src/a.py"], ["src/shared.py"]) for i in (1, 2)]
    for out in outs:
        out.tail.declared_files = ["src/a.py", "src/shared.py"]

    r = plan_report.scope_divergence(outs)

    assert r.conflicts == {"src/shared.py": ["pr-1", "pr-2"]}
    assert r.undeclared == {}


def test_a_unit_that_stayed_inside_its_declared_files_is_clean():
    r = plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py"])])
    assert r.clean
    assert r.measured_units == 1


def test_a_unit_that_touched_an_undeclared_source_file_is_reported():
    r = plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py", "src/b.py"])])
    assert not r.clean
    assert r.undeclared["pr-1"] == ["src/b.py"]
    assert r.undeclared_units == 1


def test_a_unit_with_no_tail_falls_back_to_its_own_worktree(tmp_path, monkeypatch):
    """Real incident (01-4-review-ship-hardening / project-e
    51-identity-attribute-model-plan, 2026-08-27): a unit blocked before
    ever reaching `final_phase` (cycle-0 CI failure, scan
    non-convergence, a final-audit budget exhaustion) never constructs a
    `TailResult` at all, so it used to be silently counted out of scope
    measurement entirely -- even with 40 real changed files sitting in
    its still-present worktree. Given `workdir`/`plan_name`,
    `scope_divergence()` must read that worktree instead."""
    from reasona import worktree

    stage = "pr-1"
    workdir = tmp_path / "repo"
    wt_path = worktree.unit_worktree_path(workdir, "myplan", stage)
    wt_path.mkdir(parents=True)

    def _fake_capture(path, **kw):
        return ["src/a.py", "src/b.py"] if Path(path) == wt_path else []

    monkeypatch.setattr(plan_report.final_phase, "capture_changed_files", _fake_capture)

    outcome = UnitOutcome(
        stage_name=stage, profile="rust-dev", status="blocked",
        reason="scan: no net reduction in MUST_FIX over 5 cycles",
        unit=_unit(index=stage, files=["src/a.py"]),
    )
    r = plan_report.scope_divergence([outcome], workdir=workdir, plan_name="myplan")
    assert r.measured_units == 1
    assert not r.clean
    assert r.undeclared["pr-1"] == ["src/b.py"]


def test_a_shipped_units_removed_worktree_still_reads_zero_not_an_error(tmp_path):
    """The other half of the same fallback: a SHIPPED unit's worktree is
    removed right after merging (`orchestrate.py`'s own teardown), and by
    then `tail.changed_files` already has the real answer -- the fallback
    must never be reached, let alone raise, for that ordinary case."""
    outcome = _outcome("pr-1", ["src/a.py"], ["src/a.py"])
    r = plan_report.scope_divergence(
        [outcome], workdir=tmp_path / "repo", plan_name="myplan",
    )
    assert r.clean
    assert r.measured_units == 1


def test_scope_divergence_without_workdir_keeps_the_old_no_tail_behavior():
    """Omitted `workdir`/`plan_name` (every caller written before this
    fallback existed) -- a no-`tail` unit is still counted out, not
    measured, exactly as before."""
    outcome = UnitOutcome(
        stage_name="pr-1", profile="rust-dev", status="blocked", reason="x",
        unit=_unit(index="pr-1", files=["src/a.py"]),
    )
    r = plan_report.scope_divergence([outcome])
    assert r.measured_units == 0


def test_an_undeclared_NON_source_file_is_not_reported():
    """dev-ralf's scope report is about source scope; a README or config
    touched alongside is not the signal."""
    r = plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py", "README.md"])])
    assert r.clean


def test_a_unit_with_no_recorded_changed_files_is_counted_out_not_clean():
    """A unit that never reached the merge step has nothing to compare --
    counting it as clean would overstate the coverage of this report."""
    out = UnitOutcome(stage_name="pr-1", profile="rust-dev", status="failed", reason="x",
                      unit=_unit(files=["src/a.py"]))
    r = plan_report.scope_divergence([out])
    assert r.measured_units == 0
    assert r.clean


def test_a_unit_that_declared_nothing_reports_every_source_file_it_touched():
    r = plan_report.scope_divergence([_outcome("pr-1", [], ["src/a.py"])])
    assert r.undeclared["pr-1"] == ["src/a.py"]


def test_an_undeclared_ci_workflow_is_reported():
    """A workflow is configuration, but it changes what every PR runs --
    target-repo plan 57 shipped a labeler workflow edit no unit
    declared, and this report did not name it."""
    r = plan_report.scope_divergence(
        [_outcome("pr-1", ["src/a.py"], ["src/a.py", ".github/workflows/labeler.yaml"])]
    )
    assert r.undeclared["pr-1"] == [".github/workflows/labeler.yaml"]


def test_a_file_under_a_declared_directory_or_glob_is_not_reported():
    r = plan_report.scope_divergence(
        [_outcome("pr-1", ["src/", "tests/*.py"], ["src/deep/a.py", "tests/test_a.py"])]
    )
    assert r.clean


def test_scope_divergence_leaves_out_a_file_no_language_owns():
    """A data file (`tlds.txt`) is out of the scope report; a CI workflow
    is in it, as it changes what every PR runs."""
    r = plan_report.scope_divergence([
        _outcome("pr-1", ["src/a.py"], ["src/a.py", "data/tlds.txt", ".github/workflows/ci.yml"]),
    ])
    assert r.undeclared == {"pr-1": [".github/workflows/ci.yml"]}


# --- cross-unit conflicts --------------------------------------------------

def test_two_units_sharing_an_undeclared_path_is_a_conflict():
    outcomes = [
        _outcome("pr-1", ["src/a.py"], ["src/a.py", "src/shared.py"]),
        _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"]),
    ]
    conflicts = plan_report.scope_divergence(outcomes).conflicts
    assert conflicts == {"src/shared.py": ["pr-1", "pr-2"]}


def test_two_units_sharing_a_path_ONE_of_which_declared_it_is_still_a_conflict():
    """Fewer than two declarers means the DAG could not have inferred the
    edge -- one declarer is still not enough."""
    outcomes = [
        _outcome("pr-1", ["src/shared.py"], ["src/a.py", "src/shared.py"]),
        _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"]),
    ]
    conflicts = plan_report.scope_divergence(outcomes).conflicts
    assert conflicts == {"src/shared.py": ["pr-1", "pr-2"]}


def test_two_units_sharing_a_path_BOTH_declared_is_not_a_conflict():
    """Both units named the path in their own `files:` -- the DAG could
    have inferred the edge from that, so this is not the gap being
    reported."""
    outcomes = [
        _outcome("pr-1", ["src/shared.py"], ["src/a.py", "src/shared.py"]),
        _outcome("pr-2", ["src/shared.py"], ["src/c.py", "src/shared.py"]),
    ]
    assert plan_report.scope_divergence(outcomes).conflicts == {}


def test_a_single_toucher_is_not_a_conflict_even_if_undeclared():
    """Needs two touchers, not one -- a lone undeclared file is
    `scope_divergence()`'s per-unit signal, not this cross-unit one."""
    outcomes = [_outcome("pr-1", ["src/a.py"], ["src/a.py", "src/only.py"])]
    assert plan_report.scope_divergence(outcomes).conflicts == {}


def test_a_unit_with_no_changed_files_is_excluded_from_both_sides():
    """A unit that never reached the merge step contributes to neither
    `touched_by` nor `declared_by`, exactly as `scope_divergence()`
    already excludes it from `measured_units`."""
    never_merged = UnitOutcome(
        stage_name="pr-1", profile="rust-dev", status="failed", reason="x",
        unit=_unit(index="pr-1", files=["src/shared.py"]),
    )
    merged = _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"])
    assert plan_report.scope_divergence([never_merged, merged]).conflicts == {}


def test_conflicts_ignore_a_blocked_units_worktree_diff(tmp_path, monkeypatch):
    """`scope_divergence()`'s per-unit `undeclared` check reads a
    blocked/failed unit's own worktree (the fix for the real incident:
    01-4-review-ship-hardening / project-e 51-identity-attribute-model-plan,
    2026-08-27), but its `conflicts` must not count that same
    unsettled diff toward a CROSS-unit collision -- an unshipped unit's
    diff can still change on its next retry, so treating a coincidental
    overlap with it as a real conflict is noise (`target-dev-plugins`' own
    `scope_report.py` scopes its equivalent check to `COMPLETED` PRs for
    the identical reason, confirmed independently the same day)."""
    from reasona import worktree

    blocked = UnitOutcome(
        stage_name="pr-1", profile="rust-dev", status="blocked", reason="x",
        unit=_unit(index="pr-1", files=["src/a.py"]),
    )
    shipped = _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"])

    wt_path = worktree.unit_worktree_path(tmp_path / "repo", "myplan", "pr-1")
    wt_path.mkdir(parents=True)
    monkeypatch.setattr(
        plan_report.final_phase, "capture_changed_files",
        lambda path, **kw: ["src/shared.py"] if Path(path) == wt_path else [],
    )

    r = plan_report.scope_divergence(
        [blocked, shipped], workdir=tmp_path / "repo", plan_name="myplan",
    )
    assert r.undeclared["pr-1"] == ["src/shared.py"]  # the per-unit check sees it
    assert r.conflicts == {}  # and scope_divergence()'s own conflicts stays gated the same way


def test_a_non_source_extension_never_enters_touched_by():
    outcomes = [
        _outcome("pr-1", [], ["README.md"]),
        _outcome("pr-2", [], ["README.md"]),
    ]
    assert plan_report.scope_divergence(outcomes).conflicts == {}


def test_scope_divergence_populates_conflicts_from_a_one_shot_iterator():
    """`scope_divergence()` must fold conflicts into its own single walk,
    not walk `outcomes` a second time afterwards -- a plain
    `for outcome in outcomes` loop already exhausts a one-shot iterator, so
    a second pass over the same `outcomes` argument would silently see
    nothing and always report zero conflicts."""
    outcomes = [
        _outcome("pr-1", ["src/a.py"], ["src/a.py", "src/shared.py"]),
        _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"]),
    ]
    r = plan_report.scope_divergence(iter(outcomes))
    assert r.conflicts == {"src/shared.py": ["pr-1", "pr-2"]}


def test_scope_divergence_populates_conflicts_alongside_undeclared():
    """A file can appear in BOTH reports at once -- each unit individually
    under-declared it (the existing per-unit `undeclared` field), and
    together they form a cross-unit conflict (the new `conflicts`
    field)."""
    outcomes = [
        _outcome("pr-1", ["src/a.py"], ["src/a.py", "src/shared.py"]),
        _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"]),
    ]
    r = plan_report.scope_divergence(outcomes)
    assert r.undeclared["pr-1"] == ["src/shared.py"]
    assert r.undeclared["pr-2"] == ["src/shared.py"]
    assert r.conflicts == {"src/shared.py": ["pr-1", "pr-2"]}


# --- render / build -------------------------------------------------------

def test_render_names_both_axes_when_clean(tmp_path):
    (tmp_path / "src.py").write_text("def foo_bar():\n    pass\n")
    out = plan_report.render(
        plan_report.completeness(tmp_path, [_unit(section="Add `foo_bar`.")]),
        plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py"])]),
    )
    assert "all present" in out
    assert "none touched an undeclared source or workflow file" in out


def test_render_lists_the_offenders_when_not_clean(tmp_path):
    (tmp_path / "src.py").write_text("x = 1\n")
    out = plan_report.render(
        plan_report.completeness(tmp_path, [_unit(section="Add `missing_symbol`.")]),
        plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py", "src/b.py"])]),
    )
    assert "missing_symbol" in out
    assert "src/b.py" in out


def test_render_omits_the_conflict_line_when_conflicts_is_empty(tmp_path):
    (tmp_path / "src.py").write_text("def foo_bar():\n    pass\n")
    out = plan_report.render(
        plan_report.completeness(tmp_path, [_unit(section="Add `foo_bar`.")]),
        plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py"])]),
    )
    assert "conflict:" not in out


def test_render_scope_line_is_unchanged_when_conflicts_is_added_but_empty(tmp_path):
    """The `conflicts` field is additive -- the existing `scope:` line's own
    output must stay byte-for-byte the same whether or not `conflicts` is
    populated elsewhere in the report."""
    scope_report = plan_report.scope_divergence([_outcome("pr-1", ["src/a.py"], ["src/a.py"])])
    completeness_report = plan_report.completeness(tmp_path, [])
    scope_line = next(
        ln for ln in plan_report.render(completeness_report, scope_report).splitlines()
        if ln.startswith("  scope:")
    )
    assert scope_line == "  scope: 1 unit(s) measured, none touched an undeclared source or workflow file"


def test_render_shows_a_conflict_line_naming_the_prs_and_path(tmp_path):
    outcomes = [
        _outcome("pr-1", ["src/a.py"], ["src/a.py", "src/shared.py"]),
        _outcome("pr-2", ["src/c.py"], ["src/c.py", "src/shared.py"]),
    ]
    out = plan_report.render(plan_report.completeness(tmp_path, []), plan_report.scope_divergence(outcomes))
    lines = out.splitlines()
    conflict_line = next(ln for ln in lines if ln.startswith("  conflict:"))
    assert "1 source or workflow file(s) touched by 2+ PRs" in conflict_line
    detail_line = next(ln for ln in lines if ln.startswith("    src/shared.py:"))
    assert "pr-1" in detail_line and "pr-2" in detail_line


def test_build_never_raises_even_on_a_broken_input(tmp_path):
    """This runs after every unit has already merged -- a reporting bug
    must not turn a finished run into a traceback."""
    out = plan_report.build(tmp_path, [object()], [object()])
    assert isinstance(out, str)
    assert out  # either a real report or a "skipped (...)" line, never an exception


def test_build_catches_a_failure_confined_to_the_new_conflict_code_path(tmp_path):
    """`completeness()` succeeds (well-formed `units`) and the pre-existing
    `undeclared` check never touches `outcome.stage_name` (the touched path
    is fully declared, so `extra` is empty) -- but conflict accumulation
    needs `stage_name` unconditionally whenever `changed_files` is
    non-empty. `build()`'s `except Exception` must still catch that
    failure, exactly as it already catches one in the old per-unit path."""
    (tmp_path / "src.py").write_text("def foo_bar():\n    pass\n")
    units = [_unit(index="1", section="Add `foo_bar`.", files=["src/a.py"])]
    broken_outcome = SimpleNamespace(
        unit=SimpleNamespace(files=["src/a.py"]),
        tail=SimpleNamespace(changed_files=["src/a.py"]),
    )  # no stage_name -- old undeclared check never needs one here, new one does
    out = plan_report.build(tmp_path, units, [broken_outcome])
    assert isinstance(out, str)
    assert out


# --- completeness: what counts as evidence ---------------------------------


def _git_repo(root: Path, files: dict[str, str]) -> Path:
    """`root` as a git repository with `files` committed -- the tracked tree
    the report reads."""
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(content, encoding="utf-8")
    for args in (
        ["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "Test"],
        ["add", "-A"], ["commit", "-qm", "init"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    return root


def test_a_name_only_an_untracked_file_quotes_is_still_absent(tmp_path):
    """An untracked file quotes a plan without implementing it -- refine-plan's
    own state under `.reasona/log/plan/` carries every name the plan wrote."""
    repo = _git_repo(tmp_path, {"src/lib.rs": "fn other() {}\n"})
    state = repo / ".reasona" / "log" / "plan" / "p" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"quoted": "promised_fn"}', encoding="utf-8")

    r = plan_report.completeness(repo, [_unit(section="Add `promised_fn`.")])

    assert r.absent == {"1": ["promised_fn"]}


def test_a_cited_plan_document_is_evidence_of_itself(tmp_path):
    repo = _git_repo(tmp_path, {"docs/plans/07-other-plan.md": "# other\n", "src/lib.rs": "fn x() {}\n"})

    r = plan_report.completeness(repo, [_unit(section="Follow `docs/plans/07-other-plan.md`, not `08-missing-plan.md`.")])

    assert r.absent == {"1": ["08-missing-plan.md"]}


def test_a_cited_file_of_an_unsearched_type_is_evidence_of_itself(tmp_path):
    repo = _git_repo(tmp_path, {"fixtures/case_1/expected.txt": "ok\n"})

    r = plan_report.completeness(repo, [_unit(section="Update `case_1/expected.txt`, not `case_2/expected.txt`.")])

    assert r.absent == {"1": ["case_2/expected.txt"]}


def test_a_parent_relative_citation_is_resolved(tmp_path):
    repo = _git_repo(tmp_path, {"src/ext_proc.rs": "fn run() {}\n"})

    r = plan_report.completeness(repo, [_unit(section="See `../src/ext_proc.rs` and `../src/gone.rs`.")])

    assert r.absent == {"1": ["../src/gone.rs"]}


def test_a_commit_id_or_a_version_is_not_a_promised_name(tmp_path):
    (tmp_path / "src.py").write_text("x = 1\n")

    r = plan_report.completeness(
        tmp_path, [_unit(section="Reverts `dfc25ff`, pins `1.13.2`, adds `missing_fn`; keeps `deadbeef`.")],
    )

    assert r.checked == 2
    assert r.absent == {"1": ["deadbeef", "missing_fn"]}


def test_a_section_after_the_last_unit_is_not_its_promise(tmp_path):
    """project-e plan 65-3: the last PR's section ran to the end of the plan, so
    the options its operator left unchosen in `## Open decisions (human)`
    were reported as names that PR never built."""
    from reasona.plan_compile import parse_plan_units

    (tmp_path / "src.py").write_text("x = 1\n")
    plan = (
        "## PR 1: last unit\n\nAdds `missing_fn`.\n\n"
        "## Open decisions (human)\n\n"
        "- [key: deadline] Options: (i) `on_block_deadline_ms` · (ii) `stage_skipped_by_on_redact`\n"
    )

    r = plan_report.completeness(tmp_path, parse_plan_units(plan))

    assert r.absent == {"1": ["missing_fn"]}


def test_a_name_cited_from_another_plan_is_not_a_promise(tmp_path):
    (tmp_path / "src.py").write_text("x = 1\n")
    section = "band 조정은 plan 66 §PR 6의 `band_offsets`가 맡고, 이 PR은 `missing_fn`을 더한다."

    r = plan_report.completeness(tmp_path, [_unit(section=section)])

    assert r.absent == {"1": ["missing_fn"]}


def test_a_manifest_key_is_not_a_promise(tmp_path):
    (tmp_path / "src.py").write_text("x = 1\n")
    section = "plan 문서는 `kept_references`로 보존하고 `depends_on`은 두지 않으며 `missing_fn`을 더한다."

    r = plan_report.completeness(tmp_path, [_unit(section=section)])

    assert r.absent == {"1": ["missing_fn"]}


def _commit(root: Path, files: dict[str, str | None]) -> None:
    """Write (or, for `None`, delete) `files` and commit them."""
    for rel, content in files.items():
        if content is None:
            (root / rel).unlink()
            continue
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(content, encoding="utf-8")
    for args in (["add", "-A"], ["commit", "-qm", "change"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


_REMOVAL_PLAN = "Delete `disposition_tag` and `skip_source_tag`; add `disposition_label` and `disposition_detail`."


def test_a_name_the_plan_removed_is_not_reported_missing(tmp_path):
    """project-e plan 58 PR 7 deleted `disposition_tag` and `skip_source_tag` as
    promised, and the report listed both as promised names the repo lacks."""
    repo = _git_repo(tmp_path, {
        "docs/plans/p.md": _REMOVAL_PLAN,
        "tests/golden.rs": "fn disposition_tag() {}\nfn skip_source_tag() {}\n",
    })
    _commit(repo, {"tests/golden.rs": None, "src/labels.rs": "fn disposition_label() {}\n"})

    r = plan_report.completeness(repo, [_unit(section=_REMOVAL_PLAN)], plan_path=repo / "docs/plans/p.md")

    assert r.absent == {"1": ["disposition_detail"]}
    assert r.removed == {"1": ["disposition_tag", "skip_source_tag"]}
    assert r.checked == 2


def test_a_name_built_after_the_plan_and_gone_again_is_still_missing(tmp_path):
    """Only the tree the plan was committed against makes a name a citation;
    one a unit built and a later change lost was still a promise."""
    repo = _git_repo(tmp_path, {"docs/plans/p.md": _REMOVAL_PLAN, "src/lib.rs": "fn x() {}\n"})
    _commit(repo, {"src/labels.rs": "fn disposition_detail() {}\n"})
    _commit(repo, {"src/labels.rs": None})

    r = plan_report.completeness(repo, [_unit(section=_REMOVAL_PLAN)], plan_path=repo / "docs/plans/p.md")

    assert r.absent == {"1": ["disposition_detail", "disposition_label", "disposition_tag", "skip_source_tag"]}
    assert r.removed == {}


def test_an_uncommitted_plan_reports_every_missing_name(tmp_path):
    repo = _git_repo(tmp_path, {"tests/golden.rs": "fn disposition_tag() {}\n"})
    _commit(repo, {"tests/golden.rs": None, "src/lib.rs": "fn x() {}\n"})
    plan = repo / "plan.md"
    plan.write_text(_REMOVAL_PLAN, encoding="utf-8")

    r = plan_report.completeness(repo, [_unit(section=_REMOVAL_PLAN)], plan_path=plan)

    assert "disposition_tag" in r.absent["1"]
    assert r.removed == {}


def test_render_lists_removed_names_apart_from_missing_ones(tmp_path):
    repo = _git_repo(tmp_path, {
        "docs/plans/p.md": _REMOVAL_PLAN,
        "tests/golden.rs": "fn disposition_tag() {}\nfn skip_source_tag() {}\n",
    })
    _commit(repo, {
        "tests/golden.rs": None,
        "src/labels.rs": "fn disposition_label() {}\nfn disposition_detail() {}\n",
    })
    report = plan_report.completeness(repo, [_unit(section=_REMOVAL_PLAN)], plan_path=repo / "docs/plans/p.md")

    lines = plan_report.render(report, plan_report.scope_divergence([])).splitlines()

    assert lines[1:4] == [
        "  completeness: 2 promised name(s) checked, all present",
        "  removed: 2 name(s) the repo had when the plan was committed are gone",
        "    PR 1: disposition_tag, skip_source_tag",
    ]


def test_a_name_spelled_differently_in_the_code_is_present(tmp_path):
    """dev-ralf's allowance, measured there as 12% of its identifier
    absences: `generated_by` lands as `generatedBy`, `at_240` as `at240_`."""
    (tmp_path / "src.ts").write_text("const generatedBy = 1; function at240_gate() {}\n")

    r = plan_report.completeness(tmp_path, [_unit(section="Add `generated_by`, `at_240_gate` and `never_written`.")])

    assert r.absent == {"1": ["never_written"]}


def test_human_review_lists_every_agent_only_judgment(tmp_path):
    """§3.183/§3.193 let agents settle what no reviewer judged: a file a
    gh-review fix added to its own `files:`, and a unit's own `files:`
    rewrite. Each is listed at the end of a run
    so a person can check the agents' call."""
    from reasona import ledger

    ledger.record_widened_files(tmp_path, "plan", "pr-13", ["crates/sink.rs"], commit="89f4bd1a", cycle=2)
    ledger.save_contract_listing(tmp_path, "plan", "pr-25", {"blocking": [], "reported": [{
        "category": "unit-files", "provenance": "commit: f282054 fix: align shim layout",
    }]})
    ledger.save_contract_listing(tmp_path, "plan", "pr-27", {"blocking": [], "reported": [{
        "category": "unit-kept-references", "provenance": "commit: 6a448fb docs: keep record lines",
    }]})
    outcomes = [_outcome(s, [], []) for s in ("pr-13", "pr-25", "pr-26", "pr-27")]

    out = plan_report.human_review(tmp_path, outcomes, plan_name="plan")

    assert "pr-13" in out and "crates/sink.rs" in out and "89f4bd1a" in out
    assert "pr-25" in out and "f282054" in out
    assert "pr-26" not in out
    assert "pr-27: kept_references" in out and "6a448fb" in out


def test_human_review_says_so_when_nothing_needs_a_look(tmp_path):
    out = plan_report.human_review(tmp_path, [_outcome("pr-1", [], [])], plan_name="plan")
    assert "nothing" in out


def _recorded_as_is(monkeypatch):
    """Each recorded entry read back unchanged, for a test of how the
    report lists them rather than of the re-check (`recheck_stale()`)."""
    from reasona.plan import doc_move_check

    monkeypatch.setattr(doc_move_check, "recheck_stale", lambda workdir, doc, entry: [entry])


def test_stale_references_list_each_pointer_a_unit_found_already_dangling(tmp_path, monkeypatch):
    """Measured on project-e plans 62-1 and 63: 46 flagged lines pointed at a
    section their doc had lost before the PR began. No unit breaks them, so
    none raises them; the run's closing report lists them once each."""
    from reasona import ledger

    _recorded_as_is(monkeypatch)

    line = "docs/config/README.md:196: `docs/deployment.md` §9.6 링크  [gone: §9.6]"
    ledger.save_stale_references(tmp_path, "plan", "pr-2", {"docs/deployment.md": [line]})
    ledger.save_stale_references(tmp_path, "plan", "pr-9", {"docs/deployment.md": [line]})
    outcomes = [_outcome(s, [], []) for s in ("pr-2", "pr-9", "pr-10")]

    out = plan_report.stale_references(tmp_path, outcomes, plan_name="plan")

    assert out.count(line) == 1
    assert "pr-2, pr-9" in out
    assert "pr-10" not in out


def test_a_stale_reference_found_at_two_line_numbers_is_listed_once(tmp_path, monkeypatch):
    """project-e plan 65-3: units on trees one line apart reported the same
    reference as `glossary.md:634` and `glossary.md:635`."""
    from reasona import ledger

    _recorded_as_is(monkeypatch)

    text = "계약 본문은 `config/boot/README.md`(§7.3 을 이  [gone: §7.3]"
    ledger.save_stale_references(tmp_path, "plan", "pr-17", {"config/boot/README.md": [f"docs/glossary.md:634: {text}"]})
    ledger.save_stale_references(tmp_path, "plan", "pr-16", {"config/boot/README.md": [f"docs/glossary.md:635: {text}"]})
    ledger.save_stale_references(tmp_path, "plan", "pr-12", {"config/boot/README.md": ["docs/glossary.md:90: 다른 줄 §7.3  [gone: §7.3]"]})
    outcomes = [_outcome(s, [], []) for s in ("pr-17", "pr-16", "pr-12")]

    out = plan_report.stale_references(tmp_path, outcomes, plan_name="plan")

    assert out.count("§7.3 을 이") == 1
    assert f"docs/glossary.md:634, 635: {text}  (pr-17, pr-16)" in out
    assert "docs/glossary.md:90: 다른 줄 §7.3  [gone: §7.3]  (pr-12)" in out


def test_a_long_stale_reference_line_is_cut_around_its_target(tmp_path, monkeypatch):
    """project-e plan 65-3: a table row thousands of characters long was printed whole."""
    from reasona import ledger

    _recorded_as_is(monkeypatch)

    row = "| " + "가" * 1500 + " `docs/x.md` §7.3 참조 " + "나" * 1500 + " |"
    ledger.save_stale_references(tmp_path, "plan", "pr-1", {"docs/x.md": [f"docs/glossary.md:53: {row}  [gone: §7.3]"]})

    out = plan_report.stale_references(tmp_path, [_outcome("pr-1", [], [])], plan_name="plan")

    (line,) = out.splitlines()[1:]
    assert "`docs/x.md` §7.3 참조" in line and "[gone: §7.3]" in line
    assert line.count("…") == 2
    assert len(line) < 300


def _stale_tree(tmp_path, doc: str, referencing: str | None):
    """The run's final tree: `docs/x.md` holding `doc`, `a.md` holding
    `referencing` (absent when `None`), and pr-1's record of `a.md:1`
    pointing at a `§9.6` the doc had lost."""
    from reasona import ledger

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "x.md").write_text(doc)
    if referencing is not None:
        (tmp_path / "a.md").write_text(referencing)
    ledger.save_stale_references(
        tmp_path, "plan", "pr-1", {"docs/x.md": ["a.md:1: see docs/x.md §9.6  [gone: §9.6]"]},
    )
    return plan_report.stale_references(tmp_path, [_outcome("pr-1", [], [])], plan_name="plan")


def test_a_stale_reference_fixed_before_the_run_ended_is_not_listed(tmp_path):
    """project-e plan 66-3: five of the closing report's dangling references had
    been fixed by later units -- the line repointed, the heading restored,
    or the file gone."""
    assert _stale_tree(tmp_path, "# X\n\n## 1.1 Build\n", "see docs/x.md §1.1\n") == ""


def test_a_stale_reference_whose_heading_came_back_is_not_listed(tmp_path):
    assert _stale_tree(tmp_path, "# X\n\n## 9.6 Ports\n", "see docs/x.md §9.6\n") == ""


def test_a_stale_reference_whose_file_is_gone_is_not_listed(tmp_path):
    assert _stale_tree(tmp_path, "# X\n", None) == ""


def test_a_stale_reference_still_dangling_is_listed_where_it_now_is(tmp_path):
    out = _stale_tree(tmp_path, "# X\n\n## 1.1 Build\n", "new line\n\nsee docs/x.md §9.6\n")

    assert "a.md:3: see docs/x.md §9.6  [gone: §9.6]  (pr-1)" in out
    assert "a.md:1:" not in out


def test_no_stale_reference_section_when_none_was_found(tmp_path):
    assert plan_report.stale_references(tmp_path, [_outcome("pr-1", [], [])], plan_name="plan") == ""


def test_build_ends_with_the_stale_references(tmp_path, monkeypatch):
    from reasona import ledger

    _recorded_as_is(monkeypatch)
    line = "a.md:1: see docs/x.md §9.6  [gone: §9.6]"
    ledger.save_stale_references(tmp_path, "plan", "pr-1", {"docs/x.md": [line]})

    out = plan_report.build(tmp_path, [], [_outcome("pr-1", [], [])], plan_path=tmp_path / "plan.md")

    assert out.rstrip().endswith(f"{line}  (pr-1)")


def test_agent_kept_references_list_what_reviewers_accepted_as_records(tmp_path):
    """The lines reviewers kept as records in place of a human's
    kept_references, listed so a human can confirm them after the run."""
    from reasona import ledger

    ledger.save_agent_kept_references(tmp_path, "plan", "pr-20", {"docs/backlog/x.md": ["§6", "§7"]})
    outcomes = [_outcome(s, [], []) for s in ("pr-20", "pr-21")]

    out = plan_report.agent_kept_references(tmp_path, outcomes, plan_name="plan")

    assert "pr-20: docs/backlog/x.md [§6, §7]" in out
    assert "pr-21" not in out


def test_no_agent_kept_section_when_none_was_kept(tmp_path):
    assert plan_report.agent_kept_references(tmp_path, [_outcome("pr-1", [], [])], plan_name="plan") == ""


def _skip(stage, cycle, role, model="codex:gpt:xhigh"):
    return {"stage": stage, "cycle": cycle, "role": role, "model": model, "reason": "at capacity"}


def test_skipped_roles_name_each_stage_that_went_on_without_a_role(tmp_path):
    """A stage that passed without one of its roles reads like any other
    pass in the run's own lines. The closing report is where a person
    learns which reviews did not happen."""
    from reasona import ledger

    ledger.record_skipped_role(tmp_path, "plan", "pr-18", _skip("scan", 1, "bugbot"))
    ledger.record_skipped_role(tmp_path, "plan", "pr-18", _skip("review", 2, "reviewer_2", "claude:opus:high"))
    outcomes = [_outcome(s, [], []) for s in ("pr-18", "pr-19")]

    out = plan_report.skipped_roles(tmp_path, outcomes, plan_name="plan")

    assert "pr-18: scan cycle 1 -- bugbot (codex:gpt:xhigh)" in out
    assert "pr-18: review cycle 2 -- reviewer_2 (claude:opus:high)" in out
    assert "pr-19" not in out


def test_no_skipped_roles_section_when_every_role_answered(tmp_path):
    assert plan_report.skipped_roles(tmp_path, [_outcome("pr-1", [], [])], plan_name="plan") == ""


def test_build_reports_the_skipped_roles(tmp_path):
    from reasona import ledger

    ledger.record_skipped_role(tmp_path, "plan", "pr-1", _skip("scan", 1, "compliance"))

    out = plan_report.build(tmp_path, [], [_outcome("pr-1", [], [])], plan_path=tmp_path / "plan.md")

    assert "pr-1: scan cycle 1 -- compliance (codex:gpt:xhigh)" in out
