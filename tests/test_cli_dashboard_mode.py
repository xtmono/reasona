from reasona import cli

RUN_PLAN_MANIFEST = """\
---
plan: sample
pr_units:
  - index: 1
    title: "shared contract"
    files: [src/a.py]
---

## PR 1: shared contract

- [ ] do it
"""

REFINE_PLAN_DRAFT = """\
# Some feature idea

Rough notes, no PR structure yet, no manifest frontmatter.
"""


def test_dashboard_defaults_to_auto_mode():
    parser = cli.build_parser()
    args = parser.parse_args(["dashboard", "plan.md"])
    assert args.mode == "auto"


def test_dashboard_accepts_an_explicit_mode():
    parser = cli.build_parser()
    args = parser.parse_args(["dashboard", "plan.md", "--mode", "refine-plan"])
    assert args.mode == "refine-plan"


def test_detect_dashboard_mode_reads_run_plan_manifest_as_run_plan(tmp_path):
    assert cli._detect_dashboard_mode(RUN_PLAN_MANIFEST, tmp_path) == "run-plan"


def test_detect_dashboard_mode_reads_a_draft_with_no_pr_units_as_refine_plan(tmp_path):
    assert cli._detect_dashboard_mode(REFINE_PLAN_DRAFT, tmp_path) == "refine-plan"


def test_detect_dashboard_mode_reads_prose_with_pr_style_headings_as_refine_plan(tmp_path):
    """A DRAFT can already have `## PR <n>:` headings mid-authoring, before
    it ever gains `pr_units:` frontmatter -- `parse_plan_units()`'s own
    heuristic parser (which `resolve_plan_units()` falls back to) would
    happily resolve this into PR units, but that fallback exists for
    `run-plan` itself, not for telling `refine-plan` drafts apart from
    finished manifests. Only real frontmatter counts."""
    draft_with_headings = """\
## PR 1: shared contract

- [ ] do it
"""
    assert cli._detect_dashboard_mode(draft_with_headings, tmp_path) == "refine-plan"
