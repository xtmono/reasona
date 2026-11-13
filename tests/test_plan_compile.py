import pytest

from reasona import plan_compile
from reasona.plan_compile import PlanError, compile_plan_units, covers, is_source, overlap, parse_plan_units

PLAN = """\
# Sample plan

## PR 1: bootstrap config
type: feat
depends_on: none

- [ ] add config.rs

## PR 2: use config in server
type: feat
depends_on: 1

- [ ] wire config into src/server.rs
"""


def test_parses_two_units_with_dependency():
    units = parse_plan_units(PLAN)
    assert [u.index for u in units] == ["1", "2"]
    assert units[1].depends_on == ["1"]


def test_compile_plan_units_returns_every_unit_in_order(tmp_path):
    units = compile_plan_units(PLAN, workdir=tmp_path)
    assert [u.index for u in units] == ["1", "2"]
    assert units[1].depends_on == ["1"]


def test_only_index_returns_a_single_unit(tmp_path):
    """`reasona.orchestrate` dispatches each unit's cycle-0 separately,
    into that unit's own worktree -- `only_index` is what filters the plan
    down to the one unit that dispatch needs."""
    units = compile_plan_units(PLAN, workdir=tmp_path, only_index="2")
    assert len(units) == 1
    assert units[0].index == "2"
    assert units[0].depends_on == ["1"]  # the unit's OWN declaration is untouched


def test_only_index_matching_nothing_raises(tmp_path):
    with pytest.raises(PlanError, match="only_index"):
        compile_plan_units(PLAN, workdir=tmp_path, only_index="99")


_MANIFEST = """---
plan: p
index_family: arabic
pr_units:
  - index: 1
    title: one
    files: [a.py]
  - index: 2
    title: two
    files: [b.py]
---
"""

_TAIL = """
## Open decisions (human)

- [key: cap] Which cap? Options: `option_not_chosen`
"""


@pytest.mark.parametrize("head", [_MANIFEST, ""], ids=["manifest", "prose"])
def test_the_last_units_section_ends_at_the_next_top_level_heading(head):
    """project-e plan 65-3: the last PR's section ran on through `## Open
    decisions (human)`, so that unit carried every entry as its own."""
    text = head + PLAN.replace("bootstrap config", "one").replace("use config in server", "two") + _TAIL

    last = parse_plan_units(text)[-1]

    assert "wire config into src/server.rs" in last.section
    assert "Open decisions" not in last.section and "option_not_chosen" not in last.section


def test_a_heading_between_two_units_belongs_to_neither():
    text = PLAN.replace("## PR 2:", "## Notes for later\n\nnot a unit's text\n\n## PR 2:")

    first = parse_plan_units(text)[0]

    assert "add config.rs" in first.section
    assert "not a unit's text" not in first.section


def test_a_fenced_heading_inside_a_section_stays_in_it():
    """project-e plans 09-11 quote a PR body template, `## Changes` included,
    inside a code fence of the unit's own section."""
    fenced = "- [ ] add config.rs\n\n```markdown\n## Changes\nbody template\n```\n\nafter the fence\n"
    text = PLAN.replace("- [ ] add config.rs\n", fenced)

    first = parse_plan_units(text)[0]

    assert "body template" in first.section and "after the fence" in first.section


def test_no_pr_markers_falls_back_to_single_unit():
    units = parse_plan_units("just prose, no PR headings")
    assert len(units) == 1
    assert units[0].index == "1"


def test_strict_plan_refuses_a_manifest_with_defects(tmp_path):
    bad = """---
plan: p
index_family: arabic
pr_units:
  - index: 1
    title: "x"
    type: feat
    depends_on: []
    acceptance:
      - id: ""
        cmd: "true"
        expect: exit0
---

## PR 1: x

- [ ] x
"""
    with pytest.raises(PlanError, match="defect"):
        compile_plan_units(bad, workdir=tmp_path)


def test_validate_profiles_can_be_disabled_deliberately(tmp_path):
    # No profile map configured at all in this tmp_path -- with
    # validate_profiles left on, a unit whose files span an undeclared
    # profile boundary would still resolve to nothing and pass here, so
    # this only exercises that the flag is honored, not conflict detection
    # itself (covered by tests/test_unit_profile.py).
    units = compile_plan_units(PLAN, workdir=tmp_path, validate_profiles=False)
    assert len(units) == 2


def test_profile_cfg_workdir_is_consulted_instead_of_workdir_when_given(tmp_path):
    """The bug this closes: `orchestrate.dispatch_unit_cycle0()` used to
    validate a unit's profile against its OWN worktree's `.reasona/
    reasona.yml` -- a synced COPY (`worktree._sync_reasona_config()`),
    not the source of truth. `profile_cfg_workdir` lets a caller point
    validation at the real top-level repo while `workdir` stays the
    worktree (still needed for where the acceptance file gets written)."""
    plan = """\
---
plan: p
pr_units:
  - index: 1
    title: "spans two profiles"
    files: [crates/a.rs, services/api/ingest.py]
---

## PR 1: spans two profiles

- [ ] x
"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()  # no .reasona/ at all -- stands in for an un-synced worktree
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text(
        "dev-profile-map:\n"
        '  "crates/**": rust\n'
        '  "services/**/*.py": python\n'
    )

    # Validated against the worktree alone (no config there) -- passes,
    # since an absent map resolves nothing to conflict over.
    units = compile_plan_units(plan, workdir=worktree)
    assert len(units) == 1

    # Pointed at the real repo's config instead -- the actual conflict
    # the files above span is now caught.
    with pytest.raises(PlanError, match="spans 2 profiles"):
        compile_plan_units(plan, workdir=worktree, profile_cfg_workdir=repo)


def test_write_acceptance_can_be_disabled(tmp_path):
    from reasona import plan_compile

    compile_plan_units(PLAN, plan_name="s", workdir=tmp_path, write_acceptance=False)
    assert not plan_compile.acceptance_path(tmp_path, "pr-1", plan_name="s").exists()


def test_legacy_legacy_kwargs_are_accepted_and_ignored(tmp_path):
    """`plan_name`/`description`/`dev_role`/`dev_model`/`dev_flag`/
    `write_legacy_yaml`/`policy_flags` are call-site compatibility only
    (PR 6, docs/plans/01-native-agent-provider.md) -- passing them must not
    raise, and must not write a `legacy.yaml` anywhere."""
    units = compile_plan_units(
        PLAN, plan_name="sample", description="test plan", dev_role="backend",
        dev_flag="opus", write_legacy_yaml=True, policy_flags={"bugbot": "codex:o1:max"},
        workdir=tmp_path,
    )
    assert len(units) == 2
    assert not (tmp_path / "legacy.yaml").exists()
    assert not (tmp_path / ".legacy").exists()


@pytest.mark.parametrize("path", [
    "crates/x/src/lib.rs",       # the entry itself
    "crates/x/src/deep/mod.rs",  # below a directory entry
    "tests/fixtures/a.json",     # matched by a glob entry
])
def test_a_declared_entry_covers_its_path_directory_and_glob(path):
    assert covers(path, ["crates/x/src/lib.rs", "crates/x/src/", "tests/fixtures/*.json"])


@pytest.mark.parametrize("path", [
    "crates/x/srcx/lib.rs",      # a sibling sharing the directory's prefix
    "crates/x/Cargo.toml",       # above the directory entry
    "tests/fixtures/a.yaml",     # outside the glob
])
def test_a_declared_entry_covers_nothing_else(path):
    assert not covers(path, ["crates/x/src", "tests/fixtures/*.json"])


@pytest.mark.parametrize(("a", "b", "shared"), [
    (["crates/x/src/lib.rs"], ["crates/x/src/lib.rs"], {"crates/x/src/lib.rs"}),  # the same entry
    (["crates/x/src/"], ["crates/x/src/lib.rs"], {"crates/x/src/lib.rs"}),        # a directory above a file
    (["crates/x/"], ["crates/x/src/"], {"crates/x/src/"}),                        # nested directories
    (["crates/x/src/lib.rs"], ["crates/x/src/*.rs"], {"crates/x/src/lib.rs"}),    # a glob matching a file
])
def test_two_files_lists_share_the_narrower_entry(a, b, shared):
    assert overlap(a, b) == shared
    assert overlap(b, a) == shared


@pytest.mark.parametrize(("a", "b"), [
    (["crates/x/src/"], ["crates/x/srcx/lib.rs"]),  # a sibling sharing the prefix
    (["crates/x/src/"], ["crates/x/Cargo.toml"]),   # above the directory
    (["docs/*.md"], ["docs/a.yaml"]),               # outside the glob
])
def test_disjoint_files_lists_share_nothing(a, b):
    assert overlap(a, b) == set()


@pytest.fixture
def tree(tmp_path):
    """A target repository holding a source directory and two
    extensionless files."""
    (tmp_path / "crates" / "x" / "src").mkdir(parents=True)
    (tmp_path / "Makefile").write_text("all:\n")
    (tmp_path / ".gitignore").write_text(".worktrees/\n")
    return tmp_path


@pytest.mark.parametrize("entry", [
    "crates/x/src/lib.rs",  # a source extension
    "crates/x/src/",        # a directory: its files are unknown here
    "crates/x/src",         # the same directory without the slash
    "crates/x/**",          # a glob that names no extension
    "tools/fresh",          # extensionless and not in the tree yet: may be a directory
])
def test_an_entry_that_may_hold_source_is_source(entry, tree):
    assert is_source(entry, tree)


@pytest.mark.parametrize("entry", [
    "docs/a.md", "config/x.yaml", "docs/*.md",
    "Makefile",    # an extensionless file the tree holds
    ".gitignore",  # so is a dotfile
    "data/pii/tlds.txt", "migrations/001_init.sql", "scripts/run.sh",  # files no language owns
])
def test_a_doc_or_config_entry_is_not_source(entry, tree):
    assert not is_source(entry, tree)


def test_an_extensionless_entry_with_no_tree_is_source():
    assert is_source("Makefile", None)


_KEPT_PLAN = """---
plan: p
index_family: arabic
pr_units:
  - index: 1
    title: "Split the doc"
    type: docs
    depends_on: []
    files: [docs/a.md]
    kept_references:
      docs/backlog/x.md: ["§6", "「Runbook」", "#ports"]
---

## PR 1: Split the doc
"""


def test_kept_references_map_a_file_to_the_targets_it_keeps():
    [unit], errors = plan_compile.parse_manifest_units(_KEPT_PLAN)

    assert errors == []
    assert unit.kept_references == {"docs/backlog/x.md": ["§6", "「Runbook」", "#ports"]}


def test_a_unit_without_kept_references_keeps_none():
    [unit], errors = plan_compile.parse_manifest_units(_KEPT_PLAN.replace(
        '    kept_references:\n      docs/backlog/x.md: ["§6", "「Runbook」", "#ports"]\n', "",
    ))

    assert errors == []
    assert unit.kept_references == {}


def test_kept_references_that_name_no_target_are_a_plan_error():
    for bad in ('docs/backlog/x.md: ["ports"]', "docs/backlog/x.md: []", "- docs/backlog/x.md"):
        _, errors = plan_compile.parse_manifest_units(_KEPT_PLAN.replace(
            'docs/backlog/x.md: ["§6", "「Runbook」", "#ports"]', bad,
        ))
        assert any("kept_references" in e for e in errors), bad


@pytest.mark.parametrize("head", [_MANIFEST, ""], ids=["manifest", "prose"])
def test_a_fenced_pr_heading_is_not_a_unit(head):
    """A section quoting another unit's heading as an example, inside a
    code fence, must neither add a unit nor replace that unit's own text."""
    fenced = "- [ ] wire config into src/server.rs\n\n```markdown\n## PR 1: example\nexample text\n```\n"
    text = head + PLAN.replace("bootstrap config", "one").replace("use config in server", "two").replace(
        "- [ ] wire config into src/server.rs\n", fenced,
    )

    units = parse_plan_units(text)

    assert [u.index for u in units] == ["1", "2"]
    assert "add config.rs" in units[0].section and "example text" not in units[0].section
    assert "example text" in units[1].section


_SHARED_PLAN = """---
plan: p
index_family: arabic
pr_units:
  - index: 1
    title: "Move the docs"
    files: [docs/a.md]
    shared: [docs-move, cross]
  - index: 2
    title: "Split the module"
    files: [src/b.py]
---

# Plan

## Cross-cutting rules [shared: cross]

Every PR runs `make lint`.

## PR 1: Move the docs

- [ ] move docs/a.md

## Doc move rules (§PR 1) [shared: docs-move]

Leave an index at the old path.

## PR 2: Split the module

- [ ] split src/b.py
"""


def test_a_unit_carries_the_shared_sections_it_declares():
    """The text a unit follows besides its own section, in its declared
    order, each from its heading to the next top-level heading -- before the
    first PR as well as between two."""
    units, errors = plan_compile.parse_manifest_units(_SHARED_PLAN)

    assert errors == []
    assert list(units[0].shared) == ["docs-move", "cross"]
    assert units[0].shared["docs-move"] == "## Doc move rules (§PR 1) [shared: docs-move]\n\nLeave an index at the old path."
    assert units[0].shared["cross"].endswith("Every PR runs `make lint`.")
    assert "Leave an index" not in units[0].section
    assert units[1].shared == {}


def test_a_shared_key_with_no_section_is_a_plan_error():
    _, errors = plan_compile.parse_manifest_units(_SHARED_PLAN.replace("[shared: cross]", ""))

    assert errors == ["PR 1: shared `cross` names no `## ... [shared: cross]` section"]


def test_a_fenced_shared_heading_is_no_section():
    fenced = _SHARED_PLAN.replace(
        "## Cross-cutting rules [shared: cross]", "```markdown\n## Cross-cutting rules [shared: cross]\n```",
    )

    _, errors = plan_compile.parse_manifest_units(fenced)

    assert errors == ["PR 1: shared `cross` names no `## ... [shared: cross]` section"]


def test_shared_must_list_section_keys():
    _, errors = plan_compile.parse_manifest_units(_SHARED_PLAN.replace("shared: [docs-move, cross]", "shared: cross"))

    assert errors == ["PR 1: shared must be a list of section keys"]


def test_two_sections_under_one_shared_key_are_a_plan_error():
    _, errors = plan_compile.parse_manifest_units(_SHARED_PLAN.replace("[shared: docs-move]", "[shared: cross]"))

    assert "shared key `cross` heads more than one section" in errors


#: A crate's single test binary: every unit adding a test adds one `mod` line.
TEST_MAIN = "crates/x/tests/it/main.rs"
TEST_MAIN_EXEMPT = ("*/tests/it/main.rs",)


def test_an_exempt_entry_is_not_shared():
    files = [TEST_MAIN, "crates/x/src/lib.rs"]

    assert overlap(files, files, exempt=TEST_MAIN_EXEMPT) == {"crates/x/src/lib.rs"}
    assert overlap(files, files) == set(files)


@pytest.mark.parametrize(("a", "b", "shared"), [
    (["crates/x/tests/"], [TEST_MAIN], set()),                        # the narrower entry is exempt
    (["crates/x/tests/"], ["crates/x/tests/"], {"crates/x/tests/"}),  # the directory holds other files
])
def test_an_exempt_file_leaves_the_directory_holding_it_shared(a, b, shared):
    assert overlap(a, b, exempt=TEST_MAIN_EXEMPT) == shared
