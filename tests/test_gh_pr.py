import json
import re
from pathlib import Path

import pytest

from reasona import ci_gate  # noqa: F401
from reasona import config_file, final_phase, gh_pr, pr_template, squash
from reasona.cycle_gate import FixBudget
from reasona.finding_adapter import ReviewResult, RoleStatus
from reasona.model_config import ResolvedModel
from reasona.plan_compile import PRUnit
from reasona.pr_cycle import RoleRunResult
from tests.test_pr_template import BUG_TEMPLATE, FEATURE_TEMPLATE, KOREAN_HEADINGS, KOREAN_PR_TEMPLATE

#: This suite was written around the issue path, so it runs with `pr: issue:
#: true` (`tests/conftest.py`). A test of the default path calls
#: `_without_pr_issue()` first.
pytestmark = pytest.mark.usefixtures("pr_issue_on")


def _without_pr_issue():
    """`pr.issue` absent from both files -- the default -- for one test."""
    config_file.GLOBAL_CONFIG_PATH.unlink()


#: The one role `run_gh_pr()`'s own dispatches need (`dev`), shared by the
#: pre-PR CI fix tests below.
_RESOLVED = {"dev": ResolvedModel("dev", "sonnet", "claude", "high", "default")}

def guard_title_ok(title: str) -> bool:
    """`squash.guard()`'s own verdict on a title -- the builder and both
    validators here must agree with it, since `final_phase` hands this very
    string to `squash.build()` as the squash subject."""
    codes = squash.guard(squash.SquashMessage(title=title, body=""))
    return not any(c.startswith("T") for c in codes)


UNIT = PRUnit(
    index="1", title="add subtract()", unit_type="feat",
    section="## PR 1: add subtract()\n\n- [ ] implement it\n",
)


# --- resolve_type_subject -----------------------------------------------------

def test_resolve_type_subject_uses_the_units_own_fields():
    assert gh_pr.resolve_type_subject(UNIT) == ("feat", "add subtract()")


def test_resolve_type_subject_defaults_to_feat_when_unset():
    unit = PRUnit(index="1", title="x")
    assert gh_pr.resolve_type_subject(unit) == ("feat", "x")


# --- build_pr_title (deterministic, sanitized) --------------------------------

def test_build_pr_title_basic():
    assert gh_pr.build_pr_title("feat", "add subtract()") == "feat: add subtract()"


def test_build_pr_title_strips_a_leading_issue_number():
    assert gh_pr.build_pr_title("feat", "#42 add subtract()") == "feat: add subtract()"


def test_build_pr_title_strips_a_trailing_period():
    assert gh_pr.build_pr_title("feat", "add subtract().") == "feat: add subtract()"


def test_build_pr_title_falls_back_to_feat_for_an_unrecognized_type():
    assert gh_pr.build_pr_title("bogus", "x").startswith("feat: ")


# --- build_pr_title (title width limit, P10) -----------------------------------

def test_build_pr_title_leaves_a_title_already_under_the_limit_unchanged():
    title = gh_pr.build_pr_title("feat", "add subtract()")
    assert title == "feat: add subtract()"
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == []


def test_build_pr_title_collapses_whitespace_in_a_subject_under_the_limit():
    """The truncation path already normalizes whitespace (`subject.split()`);
    the under-budget early return must produce the same SHAPE, or a subject
    carrying a newline reaches `squash.guard()` as a `T1` the builder was
    supposed to make impossible."""
    title = gh_pr.build_pr_title("feat", "add subtract()\n(chosen from the diff)")
    assert title == "feat: add subtract() (chosen from the diff)"
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == []
    assert guard_title_ok(title)


def test_build_pr_title_truncates_an_overlong_subject_at_a_word_boundary():
    subject = " ".join(f"word{i}" for i in range(30))  # well over 100 columns
    title = gh_pr.build_pr_title("feat", subject)
    assert squash.display_width(title) <= gh_pr._TITLE_WIDTH_LIMIT
    # truncated at a word boundary -- no partial word in the output
    trimmed_subject = title.split(": ", 1)[1]
    assert all(word in subject.split() for word in trimmed_subject.split())
    assert "P10" not in gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1)


def test_build_pr_title_hard_splits_a_single_word_wider_than_the_whole_budget():
    subject = "x" * 200
    title = gh_pr.build_pr_title("feat", subject)
    assert squash.display_width(title) <= gh_pr._TITLE_WIDTH_LIMIT


def test_build_pr_title_hard_splits_a_later_overlong_word_into_the_remaining_budget():
    """A short first word must not stop a later overlong word from being
    hard-split -- the remaining columns after the first word are still
    columns available to fill, not budget to drop on the floor."""
    subject = "hi " + "x" * 200
    title = gh_pr.build_pr_title("feat", subject)
    assert squash.display_width(title) == gh_pr._TITLE_WIDTH_LIMIT
    assert title.startswith("feat: hi x")
    assert "P10" not in gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1)


def test_build_pr_title_stops_at_a_word_boundary_for_ordinary_prose():
    """Only a genuinely OVERLONG token (wider than the whole budget on its
    own) gets hard-split -- an ordinary word that merely doesn't fit the
    columns left over must stop the truncation at the word before it, not
    get cut mid-word. This is the function's own first-sentence contract
    ("Truncate `subject` at a word boundary")."""
    subject = (
        "lorem ipsum dolor sit amet consectetur adipiscing elit sed do "
        "eiusmod tempor incididunt ut labore et dolore magna aliqua ut "
        "enim ad minim veniam"
    )
    title = gh_pr.build_pr_title("feat", subject)
    assert squash.display_width(title) <= gh_pr._TITLE_WIDTH_LIMIT
    trimmed_subject = title.split(": ", 1)[1]
    assert all(word in subject.split() for word in trimmed_subject.split())
    assert not trimmed_subject.endswith("lab")  # the mid-word cut a prior bug produced
    assert "P10" not in gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1)


def test_build_pr_title_truncates_a_korean_subject_by_columns_not_codepoints():
    subject = "한" * 80  # each glyph is 2 display columns -- 160 columns total
    title = gh_pr.build_pr_title("feat", subject)
    assert squash.display_width(title) <= gh_pr._TITLE_WIDTH_LIMIT
    assert "P10" not in gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1)


def test_build_pr_title_strips_a_trailing_period_created_by_truncation():
    """Truncation can land right after a word that itself ends in a period
    (an abbreviation, mid-subject) even though the untruncated subject's own
    trailing period was already stripped before truncation ran -- the
    returned title must never end in a period either way."""
    subject = "e.g. " + "y" * 91  # fits the 94-col budget alone, so the cut lands right after "e.g."
    title = gh_pr.build_pr_title("feat", subject)
    assert not title.endswith(".")
    assert "P3" not in gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1)


@pytest.mark.parametrize(
    "subject",
    [
        "ellipsis ending...",             # a run of periods, not one
        "trailing space then period. ",   # a period the trailing whitespace hides from `\\.$`
        "double period..",
        "period then dots . . .",
        " ".join(f"word{i}" for i in range(30)) + "...",  # a run surviving truncation too
    ],
)
def test_build_pr_title_strips_a_whole_trailing_period_run(subject):
    """`\\.$` strips one character, so an ellipsis or a period followed by
    whitespace left a period behind -- the builder then handed
    `validate_pr_meta()` a title its own `P3` check rejected."""
    title = gh_pr.build_pr_title("feat", subject)
    assert not title.endswith(".")
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == []


def test_build_pr_title_keeps_content_when_truncation_leaves_only_punctuation():
    """A leading punctuation-only token (`...`, an ellipsis an LLM title
    line opens with) can be the ONLY word that fits before the next word
    overruns the budget -- the trailing-period-run strip then erases the
    truncation back to `""` and the builder returns an empty subject
    (`P2`), even though the subject it was handed carried 93 columns of
    real content. A punctuation-only accumulation carries no subject, so
    it is dropped in favour of the word that does."""
    subject = "... " + "y" * 93  # "..." fits the 95-col budget; the y-run does not
    title = gh_pr.build_pr_title("fix", subject)
    assert title.split(": ", 1)[1]  # a non-empty subject, not `"fix: "`
    assert squash.display_width(title) <= gh_pr._TITLE_WIDTH_LIMIT
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == []


def test_build_pr_title_hard_splits_past_a_punctuation_only_accumulation():
    """Same drop, with the content word itself wider than the whole budget
    -- the columns the punctuation held must go to the hard-split word
    rather than back to the empty-subject path."""
    subject = "... " + "y" * 200
    title = gh_pr.build_pr_title("fix", subject)
    assert title == "fix: " + "y" * 95
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == []


def test_build_pr_title_strips_a_period_run_subject_to_empty():
    """A subject that is nothing but periods/whitespace (`fix: ...`) has the
    trailing-period-run strip erase it to `""` unconditionally -- the
    builder does not restore the pre-strip subject to dodge `P2` (no
    Conventional Commits subject at all), because that would just hand back
    the `P3` trailing-period violation the strip means to fix. Callers that
    have a fallback title source available (`_title_from_summary()`) must
    catch a period-run subject before it ever reaches this function."""
    title = gh_pr.build_pr_title("fix", "...")
    assert title == "fix: "
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == ["P2"]


PLAIN = config_file.TitleStyle.PLAIN


def test_build_pr_title_plain_is_the_subject_alone_upper_cased():
    assert gh_pr.build_pr_title("fix", "handle tabs in the parser.", PLAIN) == "Handle tabs in the parser"
    assert gh_pr.build_pr_title("feat", "#12 파서의 탭 처리", PLAIN) == "파서의 탭 처리"
    # The default is unchanged.
    assert gh_pr.build_pr_title("fix", "handle tabs in the parser.") == "fix: handle tabs in the parser"


def test_build_pr_title_plain_spends_the_whole_width_on_the_subject():
    subject = " ".join(["word"] * 30)
    title = gh_pr.build_pr_title("feat", subject, PLAIN)
    assert len(title) == 99 and title.startswith("Word word")
    assert gh_pr.title_identity("feat", subject, PLAIN) is gh_pr.TitleIdentity.TRUNCATED
    assert gh_pr.title_identity("feat", "short one", PLAIN) is gh_pr.TitleIdentity.UNIQUE


# --- _title_from_summary (LLM-proposed title, sanitized via build_pr_title) ---

def test_title_from_summary_splits_and_sanitizes_the_llm_title():
    summary = gh_pr.PrSummary(title="fix: correct the thing.", texts={})
    assert gh_pr._title_from_summary(summary) == "fix: correct the thing"  # trailing period stripped


def test_title_from_summary_plain_keeps_the_line_and_drops_a_type_prefix():
    plain = lambda t: gh_pr._title_from_summary(gh_pr.PrSummary(title=t, texts={}), PLAIN)  # noqa: E731
    assert plain("Fix the parser: handle tabs.") == "Fix the parser: handle tabs"
    assert plain("feat(parser): handle tabs") == "Handle tabs"
    assert plain("feat: ...") is None
    assert plain("  ") is None
    # Conventional still splits at the first colon.
    assert gh_pr._title_from_summary(gh_pr.PrSummary(title="fix: x", texts={})) == "fix: x"


def test_title_from_summary_normalizes_a_multi_line_llm_title():
    """HIGH finding: a title read from a model can carry a second line, and
    a newline left in the subject Under the width limit that title used to pass
    both `validate_pr_meta()` and `validate_issue_meta()` untouched and only
    fail later, as `squash.guard()`'s `T1`, where `build_squash_message()`
    silently falls back to the plan's title instead of the PR's own."""
    raw = "feat: rayon 워크스페이스 의존성 추가\n(diff 기준으로 고른 제목)"
    title = gh_pr._title_from_summary(gh_pr.PrSummary(title=raw, texts={}))
    assert title == "feat: rayon 워크스페이스 의존성 추가 (diff 기준으로 고른 제목)"
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == []
    assert gh_pr.validate_issue_meta(title=title, body=_valid_issue_body()) == []
    assert guard_title_ok(title)


def test_title_from_summary_none_when_summary_has_no_title():
    assert gh_pr._title_from_summary(gh_pr.PrSummary(title=None, texts={"changes": "x"})) is None
    assert gh_pr._title_from_summary(None) is None


def test_title_from_summary_none_when_the_title_has_no_colon():
    summary = gh_pr.PrSummary(title="just a subject with no type", texts={})
    assert gh_pr._title_from_summary(summary) is None


def test_title_from_summary_none_when_subject_is_a_period_run():
    """A subject that is nothing but periods/whitespace (`fix: ...`) must be
    caught here, before `build_pr_title()` strips it to `""` -- the caller's
    cue to keep the deterministic title instead of shipping a title with no
    subject at all."""
    summary = gh_pr.PrSummary(title="fix: ...", texts={})
    assert gh_pr._title_from_summary(summary) is None


def test_title_from_summary_none_when_subject_is_hash_prefix_and_period_run():
    """A subject that is a leading `#N` prefix followed by nothing but
    periods/whitespace (`fix: #12 ...`) must also be caught here --
    `build_pr_title()` strips the hash prefix before the period-run strip,
    so this guard has to test the subject the same way, not just the raw
    period-run case, or it hands `build_pr_title()` a subject that still
    collapses to `""` there."""
    summary = gh_pr.PrSummary(title="fix: #12 ...", texts={})
    assert gh_pr._title_from_summary(summary) is None


def test_title_from_summary_truncates_an_overlong_llm_title_the_same_way():
    """`_title_from_summary()` routes through `build_pr_title()`, so an
    LLM-proposed title too wide for `_TITLE_WIDTH_LIMIT` is truncated
    identically to a deterministic one -- no second truncation rule."""
    overlong_subject = " ".join(f"word{i}" for i in range(30))
    summary = gh_pr.PrSummary(title=f"fix: {overlong_subject}", texts={})
    title = gh_pr._title_from_summary(summary)
    assert squash.display_width(title) <= gh_pr._TITLE_WIDTH_LIMIT


# --- build_pr_body -------------------------------------------------------------

def test_build_pr_body_has_the_required_sections_and_closing_ref():
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT)
    assert "Closes #7" in body
    assert "## Changes" in body
    assert "## Why we need this" in body
    assert "## Test" in body


def test_build_pr_body_uses_the_summary_when_given():
    summary = gh_pr.PrSummary(title=None, texts={
        "changes": "reverted the error.rs edit", "why we need this": "poc-scope violation", "test": "533 tests pass",
    })
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT, summary=summary)
    assert "reverted the error.rs edit" in body
    assert "poc-scope violation" in body
    assert "533 tests pass" in body
    assert UNIT.section not in body


def test_build_pr_body_falls_back_to_plan_section_without_a_summary():
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT)
    assert "implement it" in body  # from UNIT.section


def test_build_pr_body_fallback_cites_the_unit_only_in_the_plan_reference():
    body = gh_pr.build_pr_body(issue_num=7, plan_name="07-retry-plan", unit=UNIT)
    assert body.count("PR 1") == 1
    assert gh_pr.plan_unit_reference("07-retry-plan", "1") in body
    assert body.count("07-retry") == 1


def test_build_pr_body_keeps_the_identity_line_beside_a_scrubbed_summary():
    summary = gh_pr.PrSummary(title=None, texts={"changes": "- parser bound check", "why we need this": "w"})
    body = gh_pr.build_pr_body(issue_num=7, plan_name="07-retry-plan", unit=UNIT, summary=summary)
    assert gh_pr.body_has_reference(body, gh_pr.plan_unit_reference("07-retry-plan", "1"))


# --- _parse_pr_summary / generate_pr_summary ------------------------------------

def _default_prompt():
    return gh_pr._pr_summary_prompt(
        unit=UNIT, plan_name="p", cc_types=frozenset({"feat", "fix"}),
        sections=gh_pr._summary_sections(pr_template.DEFAULT_PR, None), language="en",
    )


def test_pr_summary_prompt_states_the_section_shape_before_the_plan_section_too():
    """§3.76: the output shape used to be stated only after the plan's
    `## PR <n>:` section text -- stated again up front now, same convention
    as every other content-then-format prompt in this project."""
    prompt = _default_prompt()
    front_idx = prompt.index("Before you start")
    section_idx = prompt.index(UNIT.section.strip())
    back_idx = prompt.index("Output exactly this")
    assert front_idx < section_idx < back_idx


def test_pr_summary_prompt_asks_the_default_sections_by_number():
    prompt = _default_prompt()
    assert "ONLY a TITLE line and 3 numbered section blocks" in prompt
    for i, heading in enumerate(["Changes", "Why we need this", "Test"], 1):
        assert f"SECTION {i} -- `## {heading}`" in prompt
        assert f"=== SECTION {i} ===" in prompt
    assert "squash commit body" in prompt.split("SECTION 1 --", 1)[1].split("SECTION 2 --", 1)[0]


def test_pr_summary_prompt_examples_carry_no_korean_text():
    """The TITLE/CHANGES illustrations used to be written in Korean
    (`rayon 워크스페이스 의존성 추가`, `추가한다`/`바꾸었다`) -- ported from a
    target repo whose own convention is Korean prose. Read against a repo
    with no such convention (this project's own history), an unlabelled
    example primes the model to answer in the example's language rather
    than the repo's. The illustration itself must carry no Hangul; the
    language is `pr.language`'s to name."""
    assert not re.search(r"[가-힣]", _default_prompt())


def test_generate_pr_summary_returns_none_on_dispatch_error(tmp_path):
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    def failing_run_role_fn(**kw):
        return RoleRunResult(
            role="backend", cycle=1, review_result=ReviewResult(role_status=RoleStatus.ERROR),
            raw_output_path=tmp_path / "missing.raw.txt", error_detail="no output",
        )

    summary = gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="myplan",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", run_role_fn=failing_run_role_fn,
    )
    assert summary is None


def test_generate_pr_summary_parses_the_dispatched_roles_output(tmp_path):
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    seen_phases = []

    def fake_run_role_fn(*, workdir, role, prompt, model, rundir, cycle, label=None,
                          phase="main", **_):
        seen_phases.append(phase)
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            "=== SECTION 1 ===\ndid x\n=== SECTION 2 ===\nneeded for y\n=== SECTION 3 ===\n5 tests pass",
            encoding="utf-8",
        )
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    summary = gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="myplan",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
    )
    assert summary == gh_pr.PrSummary(
        title=None, texts={"changes": "did x", "why we need this": "needed for y", "test": "5 tests pass"},
    )
    # docs/plans/03-run-log-naming.md's own naming field: `generate_pr_
    # summary()` dispatches under `phase="pr"`.
    assert seen_phases == ["pr"]


def test_generate_pr_summary_drops_plan_refs_and_masks_local_paths(tmp_path):
    """The summary feeds the PR body, the issue body and the squash body, so
    it is cleaned once here: a bullet citing the unit's plan or a unit number
    goes, a local path is masked, and a title naming either is dropped for
    `build_pr_title()`'s."""
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    raw = (
        "TITLE: docs: plan 66-3 PR 7 files 확장\n"
        "=== SECTION 1 ===\n- plan 66-3 PR 7 `files:` 확장\n- parser bound check in /Users/alice/x.rs\n"
        "=== SECTION 2 ===\nthe bound was off by one\n"
        "=== SECTION 3 ===\nran pytest under ~/repo"
    )

    def fake_run_role_fn(*, workdir, role, prompt, model, rundir, cycle, label=None,
                          phase="main", **_):
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(raw, encoding="utf-8")
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    summary = gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="66-3-retired-history-comment-cleanup-plan",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
    )
    assert summary == gh_pr.PrSummary(title=None, texts={
        "changes": "- parser bound check in <local path>",
        "why we need this": "the bound was off by one",
        "test": "ran pytest under <local path>",
    })


def test_generate_pr_summary_logs_to_cycles_log_when_given_a_stage_name(tmp_path):
    """The pre-existing gap this closes: PR body/title generation was
    never recorded to `cycles_log` at all -- despite a docstring claiming
    `label="pr_body"` "keeps this dispatch's ... `cycles_log` entry
    distinct", no `cycles_log.record_dispatch()` call existed anywhere in
    this file."""
    from reasona import cycles_log
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    def fake_run_role_fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("=== SECTION 1 ===\ndid x", encoding="utf-8")
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="myplan",
        model=ResolvedModel("dev", "sonnet", "claude", "high", "default"),
        rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
        stage_name="pr-1",
    )
    rows = cycles_log.read_records(tmp_path)
    assert any(r["stage"] == "gh-pr" and r.get("role") == "pr_body" for r in rows)


# --- validate_pr_meta (P1-P10) -------------------------------------------------

def _valid_body():
    return "## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n\n## Plan reference\nnone\n\nCloses #1\n"


def _clean_pr_body(issue_num):
    """Like `_valid_body()`, but with a `Closes #N` that actually matches
    `issue_num` -- for stubbing `gh pr view`'s response against whatever
    issue number a given test's `run_gh_pr()` call produces."""
    return f"## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n\n## Plan reference\nnone\n\nCloses #{issue_num}\n"


def test_validate_pr_meta_clean_title_and_body():
    assert gh_pr.validate_pr_meta(title="feat: add subtract()", body=_valid_body(), issue_num=1) == []


def test_validate_pr_meta_p1_hash_prefix():
    v = gh_pr.validate_pr_meta(title="#1 feat: add subtract()", body=_valid_body(), issue_num=1)
    assert "P1" in v


def test_validate_pr_meta_p2_not_conventional_commits():
    v = gh_pr.validate_pr_meta(title="add subtract()", body=_valid_body(), issue_num=1)
    assert "P2" in v


def test_validate_pr_meta_p2_multi_line_title():
    """A title read back from `gh pr view` never went through
    `build_pr_title()` -- `P2` must reject the shape `squash.guard()`
    rejects as `T1`, not just the head of the line."""
    title = "feat: add subtract()\n(second line)"
    assert gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1) == ["P2"]
    assert not guard_title_ok(title)


def test_validate_pr_meta_p3_trailing_period():
    v = gh_pr.validate_pr_meta(title="feat: add subtract().", body=_valid_body(), issue_num=1)
    assert "P3" in v


def test_validate_pr_meta_p4_missing_closes():
    body = "## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n"
    v = gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1)
    assert "P4" in v


def test_validate_pr_meta_without_an_issue_requires_no_closes_line():
    """`issue_num=None` -- `pr.issue` off: the PR closes nothing, so neither
    P4 nor P9 applies, and the rest of the checks still do."""
    body = "## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n\n## Plan reference\nnone\n"
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=None) == []
    assert gh_pr.validate_pr_meta(title="feat: x.", body=body.replace("## Test\n", ""), issue_num=None) == [
        "P3", "P5",
    ]


def test_build_pr_body_without_an_issue_keeps_the_four_sections_and_closes_nothing():
    body = gh_pr.build_pr_body(issue_num=None, plan_name="plan", unit=UNIT)

    assert "closes" not in body.lower()
    assert body.rstrip().splitlines()[-1] == gh_pr.plan_unit_reference("plan", UNIT.index)
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=None) == []
    # The same body is NOT acceptable where an issue is required.
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=3) == ["P4", "P9"]


def test_validate_pr_meta_p4_closes_the_wrong_issue():
    v = gh_pr.validate_pr_meta(title="feat: x", body=_valid_body(), issue_num=99)
    assert "P4" in v


@pytest.mark.parametrize("heading", ["Changes", "Why we need this", "Test", "Plan reference"])
def test_validate_pr_meta_flags_each_missing_default_heading(heading):
    """Any one of the default template's headings missing is P5, with
    nothing else flagged."""
    body = _valid_body().replace(f"## {heading}\n", "")
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1) == ["P5"]


def test_validate_pr_meta_p5_every_section_missing():
    assert gh_pr.validate_pr_meta(title="feat: x", body="Closes #1\n", issue_num=1) == ["P5"]


# --- _TITLE_CC_RE is derived from squash.CC_TYPES, not independently typed out --

def test_title_cc_re_alternation_is_exactly_cc_types():
    alternation = re.match(r"^\^\(([^)]+)\)", gh_pr._TITLE_CC_RE.pattern).group(1)
    assert set(alternation.split("|")) == set(gh_pr._CC_TYPES)


def test_title_cc_re_rejects_a_type_not_in_cc_types():
    assert gh_pr._TITLE_CC_RE.match("madeuptype: x") is None


def test_validate_pr_meta_accepts_every_cc_type():
    for cc_type in gh_pr._CC_TYPES:
        v = gh_pr.validate_pr_meta(title=f"{cc_type}: add subtract()", body=_valid_body(), issue_num=1)
        assert "P2" not in v


def test_validate_pr_meta_p2_rejects_a_type_not_in_cc_types():
    v = gh_pr.validate_pr_meta(title="madeuptype: add subtract()", body=_valid_body(), issue_num=1)
    assert "P2" in v


def test_title_cc_re_tracks_a_new_member_added_to_cc_types(monkeypatch):
    """A future member added to `squash.CC_TYPES` must be picked up by
    `_TITLE_CC_RE`'s construction with no second edit to gh_pr.py -- the whole
    point of deriving the alternation from `_CC_TYPES` instead of typing it
    out again. Reload gh_pr so its module-level regex is rebuilt from the
    extended set, exactly as it would be on a fresh import."""
    import importlib

    from reasona import squash

    monkeypatch.setattr(squash, "CC_TYPES", squash.CC_TYPES | {"zzznew"})
    reloaded = importlib.reload(gh_pr)
    try:
        assert reloaded._TITLE_CC_RE.match("zzznew: x")
    finally:
        monkeypatch.undo()
        importlib.reload(gh_pr)


def test_validate_pr_meta_p5_missing_plan_reference():
    body = "Closes #1\n\n## Changes\nx\n\n## Why we need this\ny\n\n## Test\nz\n"
    v = gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1)
    assert "P5" in v


def test_validate_pr_meta_p5_passes_with_a_none_plan_reference():
    """P5 only requires the heading to exist -- a PR with no plan behind it
    writes `none` under it, same as a real plan name, and both pass."""
    assert gh_pr.validate_pr_meta(title="feat: x", body=_valid_body(), issue_num=1) == []


def test_validate_pr_meta_p9_closes_not_the_last_line():
    """`Closes #N` present and correct (P4 clean) is not enough -- P9 also
    requires it to be the LAST non-blank line, so the body reads as a
    description that ends by naming what it closes."""
    body = (
        "Closes #1\n\n## Changes\nx\n\n## Why we need this\ny\n\n"
        "## Test\nz\n\n## Plan reference\nnone\n"
    )
    v = gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1)
    assert "P9" in v
    assert "P4" not in v  # P4 (present, correct N) is satisfied independently of position


def test_validate_pr_meta_p9_passes_when_closes_is_last():
    body = _valid_body()
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1) == []


def test_validate_pr_meta_p9_trailing_blank_lines_after_closes_are_ignored():
    body = _valid_body() + "\n\n"
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=1) == []


def test_validate_pr_meta_p10_oversized_title_bypassing_the_builder():
    """A hand-built title reaching `validate_pr_meta()` directly (never
    through `build_pr_title()`) must be caught independently -- `P10`
    re-derives the limit rather than trusting the builder's own truncation."""
    oversized = "feat: " + " ".join(f"word{i}" for i in range(30))
    v = gh_pr.validate_pr_meta(title=oversized, body=_valid_body(), issue_num=1)
    assert "P10" in v


def test_validate_pr_meta_p10_never_fires_on_a_builder_produced_title():
    for subject in ("add subtract()", " ".join(f"word{i}" for i in range(30)), "한" * 80):
        title = gh_pr.build_pr_title("feat", subject)
        assert "P10" not in gh_pr.validate_pr_meta(title=title, body=_valid_body(), issue_num=1)


# --- validate_issue_meta (I2-I4) helper, reused across `run_gh_pr()` tests -----

def _valid_issue_body():
    return "## Why we need this\nb\n\n## Changes\nc\n\n## Test\nt\n"


# --- create_issue / rename_branch_for_pr (mocked subprocess) ------------------

def test_create_issue_parses_the_issue_number(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, *, timeout=300):
        assert cmd[:3] == ["gh", "issue", "create"]
        return 0, "https://github.com/o/r/issues/42\n", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    num, reason = gh_pr.create_issue(tmp_path, title="t", body="b")
    assert num == 42


def test_create_issue_reports_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "boom"))
    num, reason = gh_pr.create_issue(tmp_path, title="t", body="b")
    assert num is None and "boom" in reason


def test_rename_branch_for_pr_builds_the_issue_slug(tmp_path, monkeypatch):
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    branch, reason = gh_pr.rename_branch_for_pr(tmp_path, issue_num=42, subject="Add Subtract()!")
    assert branch == "issue/42-add-subtract"
    assert [c for c in calls if c[:2] == ["git", "branch"]] == [["git", "branch", "-m", branch]]


def test_rename_branch_for_pr_skips_a_branch_already_named(tmp_path, monkeypatch):
    """A resumed unit is already on its issue branch; `git branch -m` to the
    same name still moves the reflog through a shared temp file."""
    calls = []
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: calls.append(cmd) or (0, "", ""))
    monkeypatch.setattr(gh_pr.final_phase, "_current_branch", lambda workdir: "issue/42-add-subtract")
    branch, _reason = gh_pr.rename_branch_for_pr(tmp_path, issue_num=42, subject="Add Subtract()!")
    assert branch == "issue/42-add-subtract"
    assert calls == []


def test_rename_branch_for_pr_renames_a_differently_named_branch(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: calls.append(cmd) or (0, "", ""))
    monkeypatch.setattr(gh_pr.final_phase, "_current_branch", lambda workdir: "reasona/65/pr-1")
    branch, _reason = gh_pr.rename_branch_for_pr(tmp_path, issue_num=42, subject="Add Subtract()!")
    assert [c for c in calls if c[:2] == ["git", "branch"]] == [["git", "branch", "-m", branch]]


def test_concurrent_branch_renames_never_overlap(tmp_path, monkeypatch):
    """Every worktree shares one `.git`, and git moves each renamed reflog
    through the fixed `.git/logs/refs/.tmp-renamed-log`: units shipping in
    the same second collided there (`unable to move logfile`)."""
    import threading
    import time

    active, peak, lock = [0], [0], threading.Lock()

    def _fake_run(cmd, workdir, **kw):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(gh_pr.final_phase, "_current_branch", lambda workdir: "reasona/65/pr-1")
    threads = [
        threading.Thread(target=gh_pr.rename_branch_for_pr, args=(tmp_path,), kwargs={"issue_num": n, "subject": "s"})
        for n in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1


def _git_init(path):
    import subprocess
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    return path


def test_a_rename_waits_for_another_process_holding_the_repository_lock(tmp_path, monkeypatch):
    """Two run-plan processes on one repository (two plans at once) share
    the same `.git` and the same reflog temp file; a lock held inside one
    process cannot see the other. The rename takes a file lock in the git
    common dir, so it waits for a holder outside this process's own lock."""
    import fcntl
    import threading
    import time

    repo = _git_init(tmp_path)
    real_run = gh_pr._shell.run
    renamed_at = []

    def _run(cmd, workdir, **kw):
        if cmd[:3] == ["git", "branch", "-m"]:
            renamed_at.append(time.monotonic())
            return 0, "", ""
        return real_run(cmd, workdir, **kw)

    monkeypatch.setattr(gh_pr._shell, "run", _run)
    monkeypatch.setattr(gh_pr.final_phase, "_current_branch", lambda workdir: "reasona/66/pr-1")
    held, released_at = threading.Event(), []

    def _other_process():
        # A separate open file description, as another process would hold.
        with open(repo / ".git" / gh_pr._BRANCH_RENAME_LOCK_FILE, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            held.set()
            time.sleep(0.3)
            released_at.append(time.monotonic())
            fcntl.flock(fh, fcntl.LOCK_UN)

    holder = threading.Thread(target=_other_process)
    holder.start()
    assert held.wait(timeout=5), "the stand-in process never took the lock"
    branch, _ = gh_pr.rename_branch_for_pr(repo, issue_num=7, subject="s")
    holder.join()

    assert branch == "issue/7-s"
    assert renamed_at and renamed_at[0] >= released_at[0]


def test_a_rename_outside_a_git_repository_still_runs(tmp_path, monkeypatch):
    """No common dir to lock in: the rename runs under this process's own
    lock alone and reports git's own answer, never a lock error."""
    calls = []
    real_run = gh_pr._shell.run
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: calls.append(cmd) or (0, "", "") if cmd[:2] == ["git", "branch"] else real_run(cmd, workdir, **kw),
    )
    monkeypatch.setattr(gh_pr.final_phase, "_current_branch", lambda workdir: "reasona/66/pr-1")
    branch, reason = gh_pr.rename_branch_for_pr(tmp_path, issue_num=7, subject="s")
    assert branch == "issue/7-s" and reason == "branch renamed"
    assert calls == [["git", "branch", "-m", "issue/7-s"]]


def test_issue_num_from_branch_reverses_branch_name():
    assert gh_pr.issue_num_from_branch(gh_pr.branch_name(42, "Add Subtract()!")) == 42


def test_issue_num_from_branch_accepts_the_bare_number_form():
    """`branch_name()` always appends a slug, but the CI allow-list
    `branch_name()`'s own docstring names (`^issue/[0-9]+(-[a-z0-9-]+)?$`)
    makes the slug optional -- a branch renamed by hand without one still
    resolves."""
    assert gh_pr.issue_num_from_branch("issue/7") == 7


def test_issue_num_from_branch_rejects_a_branch_this_pipeline_never_renamed():
    assert gh_pr.issue_num_from_branch("main") is None
    assert gh_pr.issue_num_from_branch("feature/issue-42-not-it") is None


# --- parse_description_fix reads dev's `PR-DESCRIPTION-FIX` block back out
# of its raw output -- `role_prompt.fix_task()`'s own block instruction.

def test_parse_description_fix_reads_title_and_multiline_body():
    text = (
        "some prose dev wrote first\n\n"
        "=== PR-DESCRIPTION-FIX ===\n"
        "TITLE: fix: correct the title\n"
        "BODY:\n"
        "line one\n"
        "line two\n"
        "=== END PR-DESCRIPTION-FIX ===\n"
        "trailing prose\n"
    )
    assert gh_pr.parse_description_fix(text) == ("fix: correct the title", "line one\nline two")


def test_parse_description_fix_returns_none_without_a_block():
    assert gh_pr.parse_description_fix("fixed: src/a.rs\nnot fixed: src/b.rs -- out of scope\n") is None


def test_parse_description_fix_takes_the_last_block_when_several_appear():
    text = (
        "=== PR-DESCRIPTION-FIX ===\nTITLE: first draft\nBODY:\nfirst body\n"
        "=== END PR-DESCRIPTION-FIX ===\n\n"
        "on reflection:\n\n"
        "=== PR-DESCRIPTION-FIX ===\nTITLE: final draft\nBODY:\nfinal body\n"
        "=== END PR-DESCRIPTION-FIX ===\n"
    )
    assert gh_pr.parse_description_fix(text) == ("final draft", "final body")


# --- repair_pr / repair_issue re-validate the actual `gh ... view` state,
# not the local title/body strings they were called with -- see
# `gh_pr._view_meta()`'s own docstring for why. `_view_json()` stubs that
# `gh <kind> view` call's JSON output.

def _view_json(title, body):
    return json.dumps({"title": title, "body": body})


def test_repair_pr_succeeds_immediately_when_the_edit_is_clean(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", _valid_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert ok and "1 attempt" in reason


def test_repair_pr_gives_up_after_max_attempts(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("not-conventional", ""), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="not-conventional", body="", issue_num=1, max_attempts=2,
    )
    assert not ok and "2 repair attempt(s)" in reason


def test_repair_pr_reports_false_on_a_gh_edit_failure_immediately(tmp_path, monkeypatch):
    """A nonzero `gh pr edit` does not prove nothing landed -- the client
    can time out or lose the response after GitHub already applied the
    edit -- so even the very first failed call must report `False`, not
    `None`: `None` is reserved for a refusal before `gh pr edit` was ever
    invoked, and `final_phase._settle_failed_repair()` needs `False` here
    to read the PR back rather than assume nothing landed."""
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert ok is False
    assert "not authenticated" in reason


def test_repair_pr_reports_false_on_a_guarded_gh_edit_failure(tmp_path, monkeypatch):
    """The same nonzero-exit uncertainty under `expected=`: a guarded first
    attempt that fails must also report `False`, never `None`, since
    `gh pr edit` was already invoked and its outcome is uncertain, not
    provably a no-op."""
    before = ("feat: before", _valid_body())
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 1, "", "HTTP 502: Bad Gateway"
        return 0, _view_json(*before), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=before,
    )
    assert ok is False
    assert "HTTP 502" in reason
    assert len(edits) == 1


def test_repair_pr_reports_false_when_a_later_edit_fails_after_an_earlier_one_landed(
    tmp_path, monkeypatch,
):
    """The other reading of the same `gh pr edit` failure: attempt 1 landed
    (still violates format, so the loop retries) and attempt 2's edit call
    itself fails. This call DID write once, so `ok` must be `False`, not
    `None` -- there is something on the PR that may need undoing."""
    calls = {"n": 0}

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            calls["n"] += 1
            return (0, "", "") if calls["n"] == 1 else (1, "", "rate limited")
        # Confirms attempt 1's edit landed but still violates format.
        return 0, _view_json("not-conventional", ""), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="not-conventional", body="", issue_num=1,
    )
    assert ok is False
    assert "rate limited" in reason
    assert calls["n"] == 2


def test_repair_pr_reports_a_gh_view_failure_after_a_clean_edit(tmp_path, monkeypatch):
    """The edit itself can exit `0` while the actual PR state is still
    unconfirmed (e.g. `gh pr view` cannot reach GitHub) -- that must not be
    read as "repaired" just because the edit call succeeded."""
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "view"]:
            return 1, "", "rate limited"
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert not ok and "rate limited" in reason


def test_repair_pr_spends_the_remaining_budget_after_a_transient_view_failure(tmp_path, monkeypatch):
    """A confirmation read that fails once (rate limit, network blip) says
    nothing about whether `gh pr edit` landed -- the attempt budget exists
    to absorb exactly that, so the loop must retry instead of blocking the
    whole unit on one bad read."""
    views = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "view"]:
            views.append(cmd)
            if len(views) == 1:
                return 1, "", "API rate limit exceeded"
            return 0, _view_json("feat: x", _valid_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert ok and "2 attempt" in reason


def test_view_meta_reads_json_that_is_not_an_object_as_unconfirmed(tmp_path, monkeypatch):
    """A zero exit carrying valid JSON of the wrong shape (`null`, `[]`)
    parses cleanly and then has no `.get()`. Every caller here treats an
    unreadable confirmation as "could not confirm", so this must reach them
    as a reason, never as an AttributeError out of a repair loop."""
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "null", ""))
    title, body, reason = gh_pr._view_meta(tmp_path, kind="pr", ref="https://gh/pr/1")
    assert (title, body) == ("", "")
    assert "no object" in reason


def test_restore_pr_meta_confirms_the_exact_pair_it_wrote(tmp_path, monkeypatch):
    """The restore path after a rejected write: identity is what matters,
    not format -- the pair being put back is one the PR already had, which
    may be exactly what a finding was raised about."""
    held = {"title": "feat: before", "body": "a body no validator would accept"}

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            held["title"] = cmd[cmd.index("--title") + 1]
            held["body"] = cmd[cmd.index("--body") + 1]
            return 0, "", ""
        return 0, _view_json(held["title"], held["body"]), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="a body no validator would accept",
    )
    assert ok and "1 attempt" in reason


def test_restore_pr_meta_gives_up_when_the_pair_never_comes_back(tmp_path, monkeypatch):
    """Bounded like every other `gh ... edit` loop here: a PR that keeps
    reading differently is reported to the caller, which has its own
    fail-closed answer for it."""
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return 0, _view_json("something else", "and another body"), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="b",
    )
    assert not ok and "does not read as it did" in reason
    assert len(edits) == gh_pr.MAX_PR_REPAIR_ATTEMPTS


def test_describe_pr_meta_says_the_condition_not_the_code():
    """A refused `PR-DESCRIPTION-FIX` block's reason is read by the same
    role the block instruction is written for, and `P4` means nothing to
    it."""
    said = gh_pr.describe_pr_meta(gh_pr.validate_pr_meta(
        title="feat: x", body=_valid_body().replace("Closes #1", ""), issue_num=1,
    ))
    assert "Closes #<N>" in said
    assert "P4" not in said and "P9" not in said


def test_repair_pr_consumes_every_attempt_when_the_view_keeps_failing(tmp_path, monkeypatch):
    """Only after the budget is exhausted is an unconfirmable repair
    reported as blocked, and the reason carries the last read's failure."""
    views = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "view"]:
            views.append(cmd)
            return 1, "", "rate limited"
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert not ok and "rate limited" in reason
    assert len(views) == gh_pr.MAX_PR_REPAIR_ATTEMPTS


def test_repair_pr_refuses_a_stale_expected_baseline_without_writing(tmp_path, monkeypatch):
    """`expected`, when given, is checked once before the first `gh pr
    edit` this call would otherwise make. A PR that no longer reads as
    `expected` means somebody changed it since the caller's own check --
    nothing here should be written at all, and the caller (`final_phase.
    _apply_description_fix()`) needs `None`, not `False`, to tell "never
    wrote" apart from "wrote and failed"."""
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            # An operator's edit, not the baseline this correction assumed.
            return 0, _view_json("feat: someone else's title", "someone else's body"), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=("feat: before", _valid_body()),
    )
    assert ok is None
    assert "stale baseline" in reason
    assert edits == []


def test_repair_pr_proceeds_when_the_expected_baseline_still_holds(tmp_path, monkeypatch):
    held = {"pair": ("feat: before", _valid_body())}

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            held["pair"] = (cmd[cmd.index("--title") + 1], cmd[cmd.index("--body") + 1])
            return 0, "", ""
        return 0, _view_json(*held["pair"]), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=("feat: before", _valid_body()),
    )
    assert ok is True and "1 attempt" in reason


def test_repair_pr_reports_the_expected_check_read_failing_without_writing(tmp_path, monkeypatch):
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return 1, "", "rate limited"

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=("feat: before", _valid_body()),
    )
    assert ok is None
    assert "rate limited" in reason
    assert edits == []


def test_restore_pr_meta_refuses_when_the_rejected_pair_is_no_longer_live(tmp_path, monkeypatch):
    """`rejected` is what this restore is undoing. If the PR no longer
    carries it -- an operator's own edit landed first -- writing `title`/
    `body` back now would overwrite that edit instead of the write being
    undone, so nothing is written and the caller reads this as unsafe."""
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return 0, _view_json("feat: operator's own edit", "operator's own body"), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="a body no validator would accept",
        rejected=("feat: the bad pair repair_pr wrote", "bad body"),
    )
    assert not ok
    assert "no longer carries the write being undone" in reason
    assert edits == []


def test_restore_pr_meta_proceeds_when_the_rejected_pair_is_still_live(tmp_path, monkeypatch):
    held = {"title": "feat: the bad pair repair_pr wrote", "body": "bad body"}

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            held["title"] = cmd[cmd.index("--title") + 1]
            held["body"] = cmd[cmd.index("--body") + 1]
            return 0, "", ""
        return 0, _view_json(held["title"], held["body"]), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="a body no validator would accept",
        rejected=("feat: the bad pair repair_pr wrote", "bad body"),
    )
    assert ok and "1 attempt" in reason
    assert (held["title"], held["body"]) == ("feat: before", "a body no validator would accept")


def _scripted_views(*answers):
    """A `gh pr view` stub that answers from `answers` in order, one per
    call, repeating the last. Each answer is `(title, body)` or `None` for a
    failed read."""
    queue = list(answers)

    def _next():
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if answer is None:
            return 1, "", "rate limited"
        return 0, _view_json(*answer), ""

    return _next


def test_repair_pr_stops_when_an_operator_edits_between_attempts(tmp_path, monkeypatch):
    """Attempt 1 writes, its confirmation read fails, and an operator edits
    the PR before attempt 2. Re-running the same `gh pr edit` would
    overwrite that edit, so the loop re-reads first and stops -- reporting
    `False`, since attempt 1's own write may be what the PR now carries;
    the never-written `None` is reserved for a refusal before this call's
    first edit ever landed."""
    before = ("feat: before", _valid_body())
    operator = ("feat: the operator's own title", _valid_body())
    edits = []
    view = _scripted_views(
        before,     # guard before attempt 1: still the baseline
        None,       # attempt 1's confirmation read fails
        operator,   # guard before attempt 2: somebody else's pair
    )

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return view()

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=before,
    )
    assert ok is False
    assert "did not write" in reason
    assert len(edits) == 1


def test_repair_pr_stops_when_an_operator_restores_the_exact_expected_baseline(tmp_path, monkeypatch):
    """The narrower case the operator's pair happening to differ from
    `expected` does not cover: attempt 1 writes, its confirmation read
    fails, and an operator restores the PR to the EXACT `expected` pair
    before attempt 2 -- not some other edit, the original baseline itself.
    `live == expected` was previously read as "nothing has landed yet" on
    every attempt, so attempt 2 wrote straight over the operator's
    restoration. Once this call has written, `expected` reappearing is as
    third-party as any other pair it did not itself produce, so the outcome
    is `False`, never the never-written `None`."""
    before = ("feat: before", _valid_body())
    edits = []
    view = _scripted_views(
        before,   # guard before attempt 1: still the baseline
        None,     # attempt 1's confirmation read fails
        before,   # guard before attempt 2: an operator restored the baseline
    )

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return view()

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=before,
    )
    assert ok is False
    assert "did not write" in reason
    # Exactly one edit: the second attempt must never fire.
    assert len(edits) == 1


def test_repair_pr_accepts_its_own_landed_write_after_a_failed_confirmation(tmp_path, monkeypatch):
    """The other reading of the same re-read: the pair on the PR is the one
    this call asked for, so the write landed and nothing is written again."""
    before = ("feat: before", _valid_body())
    edits = []
    view = _scripted_views(before, None, ("feat: x", _valid_body()))

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return view()

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=before,
    )
    assert ok is True
    assert len(edits) == 1


def test_repair_pr_treats_a_differing_post_edit_read_as_an_operators_race_not_its_own(
    tmp_path, monkeypatch,
):
    """An operator can edit the PR in the window between this call's own
    `gh pr edit` and its confirmation read -- the same race
    `test_repair_pr_stops_when_an_operator_edits_between_attempts` covers
    for the window BETWEEN attempts, one step earlier. A pair the
    confirmation read shows that differs from the exact pair just
    requested cannot be told apart from that operator edit landing in the
    window: crediting it as this call's own (an earlier version of this
    contract did, on the theory that GitHub can reformat what it stores)
    let `owned` carry a pair this call never actually wrote, which
    `final_phase._settle_failed_repair()` would then treat as safe to
    restore over -- overwriting the operator's edit a second time. Only
    the exact requested pair is attributable in the guarded (`expected`)
    path; anything else stops the call cold: no second write, nothing
    counted as owned beyond what was actually asked for. `gh pr edit` just
    succeeded, so the outcome is `False`, never `None` -- that result is
    reserved for a path that never wrote, and a write may in fact be
    sitting on the PR right now."""
    before = ("feat: before", _valid_body())
    operator = ("feat: an operator's own edit", _valid_body())
    edits = []
    view = _scripted_views(before, operator)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return view()

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    owned: list[tuple[str, str]] = []
    ok, reason = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
        expected=before, owned=owned,
    )
    assert ok is False
    assert "an operator edit may have landed" in reason
    # Exactly one write -- the ambiguous read stops the loop instead of
    # writing again, and `owned` never grows past the exact requested pair
    # for `_settle_failed_repair()` to (correctly) refuse restoring over.
    assert len(edits) == 1
    assert owned == [("feat: x", _valid_body())]


def test_repair_pr_without_expected_keeps_its_unguarded_loop(tmp_path, monkeypatch):
    """`run_gh_pr()` and `ship_plan` repair a pair they built themselves and
    pass no baseline; their loop reads nothing before writing."""
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd[:3])
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", _valid_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, _ = gh_pr.repair_pr(
        tmp_path, pr_url="https://gh/pr/1", title="feat: x", body=_valid_body(), issue_num=1,
    )
    assert ok is True
    assert calls == [["gh", "pr", "edit"], ["gh", "pr", "view"]]


def test_restore_pr_meta_stops_when_an_operator_edits_after_a_failed_restore(tmp_path, monkeypatch):
    """The first restore edit fails and an operator edits the PR before the
    second. A nonzero `gh pr edit` does not prove that edit never reached
    GitHub, so this call's state is ambiguous from that attempt on: any
    live pair other than the confirmed target -- the operator's own edit
    included -- stops the loop rather than authorize a second write."""
    rejected = ("feat: the bad pair repair_pr wrote", "bad body")
    operator = ("feat: the operator's own title", "operator's own body")
    edits = []
    view = _scripted_views(rejected, operator)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 1, "", "HTTP 502: Bad Gateway"
        return view()

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="b", rejected=rejected,
    )
    assert not ok
    assert "cannot be told apart from an operator putting the prior pair back" in reason
    assert len(edits) == 1


def test_restore_pr_meta_stops_after_an_ambiguous_edit_even_if_rejected_reappears(tmp_path, monkeypatch):
    """The same failed first edit, with nobody else touching the PR: the
    `rejected` pair is still what it carries, but a nonzero `gh pr edit`
    does not prove attempt 1 never landed -- an operator could have
    deliberately restored `rejected` right after it did. That is no longer
    authorization to write again; only a confirmed `title`/`body` target is
    success, so the loop stops without a second edit."""
    rejected = ("feat: the bad pair repair_pr wrote", "bad body")
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 1, "", "HTTP 502: Bad Gateway"
        return 0, _view_json(*rejected), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="b", rejected=rejected,
    )
    assert not ok
    assert "cannot be told apart from an operator putting the prior pair back" in reason
    assert len(edits) == 1


def test_restore_pr_meta_stops_when_the_rejected_pair_reappears_after_a_landed_write(tmp_path, monkeypatch):
    """The ABA hazard this function's own docstring names, exercised
    directly: attempt 1's `gh pr edit` succeeds, but its OWN confirmation
    read fails on a transient error, so `wrote` carries `True` into
    attempt 2 without ever confirming what that write actually landed. If
    attempt 2's guard read then shows the exact `rejected` pair again,
    that is no longer "still hasn't been restored" -- it can only be an
    operator putting that exact pair back deliberately after this call's
    own write landed, which is a decision to leave alone, not a stale
    state safe to overwrite a second time. Checking `rejected` alone,
    without `wrote`, would have written straight over that restoration --
    the original overwrite defect this guard exists to close."""
    rejected = ("feat: the bad pair repair_pr wrote", "bad body")
    edits = []
    views = {"n": 0}

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        views["n"] += 1
        if views["n"] == 1:
            return 0, _view_json(*rejected), ""  # guard before attempt 1: still `rejected`
        if views["n"] == 2:
            return 1, "", "rate limited"          # attempt 1's own confirmation read fails
        return 0, _view_json(*rejected), ""       # guard before attempt 2: `rejected` again

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="b", rejected=rejected,
    )
    assert not ok
    assert "cannot be told apart from an operator putting the prior pair back" in reason
    # Exactly one edit -- the second attempt must never fire, since attempt
    # 1's own write may already be what an operator's restoration covers.
    assert len(edits) == 1


def test_restore_pr_meta_writes_nothing_when_the_target_is_already_back(tmp_path, monkeypatch):
    edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
            return 0, "", ""
        return 0, _view_json("feat: before", "b"), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, _ = gh_pr.restore_pr_meta(
        tmp_path, pr_url="https://gh/pr/1", title="feat: before", body="b",
        rejected=("feat: the bad pair", "bad body"),
    )
    assert ok
    assert edits == []


def test_run_gh_pr_passes_through_a_transient_view_failure_during_repair(tmp_path, monkeypatch):
    """The unit is not blocked by one unreadable confirmation: the second
    `gh pr view` inside `repair_pr()` confirms the edit landed, so
    `run_gh_pr()` reports the PR as created."""
    views = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: add subtract()", _valid_issue_body()), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            views.append(cmd)
            if len(views) == 1:
                # Post-create detection read: reports a violation.
                return 0, _view_json("not-conventional", ""), ""
            if len(views) == 2:
                # First confirmation read inside repair_pr() -- transient.
                return 1, "", "API rate limit exceeded"
            return 0, _view_json("feat: add subtract()", _clean_pr_body(42)), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is True
    assert result.pr_url == "https://github.com/o/r/pull/7"


# --- repair_issue -----------------------------------------------------------------

def test_repair_issue_succeeds_immediately_when_the_edit_is_clean(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert ok and "1 attempt" in reason


def test_repair_issue_gives_up_after_max_attempts(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("not-conventional", ""), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(
        tmp_path, issue_num=42, title="not-conventional", body="", max_attempts=2,
    )
    assert not ok and "2 repair attempt(s)" in reason


def test_repair_issue_reports_a_gh_edit_failure_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert not ok and "not authenticated" in reason


def test_repair_issue_reports_a_gh_view_failure_after_a_clean_edit(tmp_path, monkeypatch):
    """Mirrors `test_repair_pr_reports_a_gh_view_failure_after_a_clean_edit`
    -- the same contract applies to the issue side of the same bug."""
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            return 1, "", "rate limited"
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert not ok and "rate limited" in reason


def test_repair_issue_spends_the_remaining_budget_after_a_transient_view_failure(tmp_path, monkeypatch):
    """Same contract as `repair_pr()`: one unreadable confirmation consumes
    an attempt, it does not end the loop."""
    views = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            views.append(cmd)
            if len(views) == 1:
                return 1, "", "API rate limit exceeded"
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert ok and "2 attempt" in reason


def test_repair_issue_consumes_every_attempt_when_the_view_keeps_failing(tmp_path, monkeypatch):
    views = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            views.append(cmd)
            return 1, "", "rate limited"
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert not ok and "rate limited" in reason
    assert len(views) == gh_pr.MAX_PR_REPAIR_ATTEMPTS


def test_repair_issue_calls_gh_issue_edit_with_the_issue_number(tmp_path, monkeypatch):
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert calls[0] == ["gh", "issue", "edit", "42", "--title", "feat: x", "--body", _valid_issue_body()]


def test_repair_issue_revalidates_the_actual_post_edit_issue_state(tmp_path, monkeypatch):
    """HIGH finding: re-validation must target what `gh issue view` reports
    after the edit, not the local `title`/`body` strings `repair_issue()`
    was called with -- those never change between attempts, so validating
    them instead of the real state would make every attempt after the
    first dead weight regardless of what actually happened on GitHub's
    side."""
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            # The edit was called with a violating (empty) title/body, but
            # the actual issue is reported clean (e.g. a concurrent fix
            # landed first) -- repair_issue() must trust THIS, not the
            # stale local strings.
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="", body="")
    assert ok and "1 attempt" in reason


def test_repair_issue_default_attempt_budget_matches_max_pr_repair_attempts(tmp_path, monkeypatch):
    """No `max_attempts` override -- `repair_issue()` reuses
    `MAX_PR_REPAIR_ATTEMPTS`, the same constant `repair_pr()` uses, as one
    shared repair-attempt budget rather than a second one of its own."""
    edit_calls = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "edit"]:
            edit_calls.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(gh_pr, "validate_issue_meta", lambda *, title, body, **_: ["I2"])
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=_valid_issue_body())
    assert not ok
    assert len(edit_calls) == gh_pr.MAX_PR_REPAIR_ATTEMPTS


def test_repair_issue_and_repair_pr_have_independent_attempt_budgets_in_one_run(tmp_path, monkeypatch):
    """MEDIUM finding: within ONE `run_gh_pr()` call, an issue-meta
    violation that exhausts `repair_issue()`'s whole budget must not leave
    `repair_pr()` with a smaller budget of its own for the same unit --
    each spends the full `MAX_PR_REPAIR_ATTEMPTS`, independently."""
    issue_edits, pr_edits = [], []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "edit"]:
            issue_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            pr_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", _valid_body()), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(gh_pr, "validate_issue_meta", lambda *, title, body, **_: ["I2"])
    monkeypatch.setattr(gh_pr, "validate_pr_meta", lambda *, title, body, issue_num, **_: ["P1"])
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert len(issue_edits) == gh_pr.MAX_PR_REPAIR_ATTEMPTS
    assert len(pr_edits) == gh_pr.MAX_PR_REPAIR_ATTEMPTS
    assert result.passed is False
    assert "pr-meta violation" in result.reason


# --- find_duplicate_pr (duplicate-PR guard) --------------------------------------

def test_find_duplicate_pr_finds_an_exact_title_match(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        assert cmd[:3] == ["gh", "pr", "list"]
        return 0, '[{"number": 9, "title": "feat: add subtract()", "url": "https://gh/pr/9"}]', ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_ignores_a_non_matching_title(tmp_path, monkeypatch):
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, '[{"number": 9, "title": "fix: something else", "url": "https://gh/pr/9"}]', ""),
    )
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num is None and url is None


def test_find_duplicate_pr_no_open_prs(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "[]", ""))
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num is None and url is None


def test_find_duplicate_pr_returns_none_on_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: add subtract()")
    assert num is None and url is None


def test_find_duplicate_pr_rejects_a_title_match_for_a_different_unit(tmp_path, monkeypatch):
    """`build_pr_title()` can truncate two different units' subjects down
    to the same title -- a title match for ANOTHER unit's PR must not be
    reported as a duplicate of this one."""
    other_reference = gh_pr.plan_unit_reference("myplan", "2")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{other_reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
    )
    assert num is None and url is None


def test_find_duplicate_pr_rejects_a_reference_that_is_only_a_prefix_match(tmp_path, monkeypatch):
    """Unit `1`'s reference (`plan `myplan` -- PR 1`) is a substring of unit
    `10`'s (`plan `myplan` -- PR 10`) -- a plain substring check would wrongly
    treat unit `10`'s PR as unit `1`'s own duplicate."""
    unit_10_reference = gh_pr.plan_unit_reference("myplan", "10")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{unit_10_reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
    )
    assert num is None and url is None


def test_find_duplicate_pr_accepts_a_title_match_for_the_same_unit(tmp_path, monkeypatch):
    reference = gh_pr.plan_unit_reference("myplan", "1")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
    )
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_accepts_a_title_match_when_body_has_no_reference_at_all(tmp_path, monkeypatch):
    """`build_pr_body()` writes `none` under `## Plan reference` when
    `plan_name` is falsy -- the case a `--restart` run's ship stage hits
    (`plan_name=None`). Such a PR carries no per-unit identity to compare
    against, so a title match must still be accepted as this unit's own,
    not rejected for lacking a reference it was never given."""
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": "## Plan reference\n\nnone"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
    )
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_rejects_a_referenceless_match_when_the_title_is_truncated(tmp_path, monkeypatch):
    """The referenceless fallback trusts the title as identity. A TRUNCATED
    title is not an identity -- two units of one plan whose subjects differ
    only past column 100 build the same title -- so the fallback must not
    be taken there."""
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": "## Plan reference\n\nnone"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
        identity=gh_pr.TitleIdentity.TRUNCATED,
    )
    assert num is None and url is None


def test_find_duplicate_pr_accepts_a_referenced_match_when_the_title_is_truncated(tmp_path, monkeypatch):
    """Truncation only disables the referenceless fallback. This unit's own
    untruncated reference line still identifies the PR positively."""
    reference = gh_pr.plan_unit_reference("myplan", "1")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
        identity=gh_pr.TitleIdentity.TRUNCATED,
    )
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_accepts_a_prefix_title_match_when_the_title_is_truncated(tmp_path, monkeypatch):
    """Prefix fallback: a PR opened before `build_pr_title()` truncated
    carries the full, untruncated subject as its recorded title -- the
    truncated title is a prefix of that original, not an exact match. With
    `identity=TRUNCATED` the guard must match on prefix plus a reference
    line, not exact alone."""
    reference = gh_pr.plan_unit_reference("myplan", "1")
    truncated = "feat: shared title"
    longer = truncated + " with extra words beyond the width limit"
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": longer, "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title=truncated, plan_name="myplan", unit_index="1",
        identity=gh_pr.TitleIdentity.TRUNCATED,
    )
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_rejects_a_prefix_referenceless_match_when_the_title_is_truncated(tmp_path, monkeypatch):
    """A TRUNCATED title is not an identity: a longer title that merely
    shares the truncated prefix plus a referenceless body must not count as
    a match, the same gate that `test_find_duplicate_pr_rejects_a_referenceless_match_when_the_title_is_truncated`
    asserts for the exact-title case."""
    truncated = "feat: shared title"
    longer = truncated + " with extra words beyond the width limit"
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": longer, "url": "https://gh/pr/9",
             "body": "## Plan reference\n\nnone"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title=truncated, plan_name="myplan", unit_index="1",
        identity=gh_pr.TitleIdentity.TRUNCATED,
    )
    assert num is None and url is None




def test_find_duplicate_pr_does_not_match_prefix_when_identity_is_unique(tmp_path, monkeypatch):
    """Prefix branch is gated on `identity is TRUNCATED` (gh_pr.py:806).
    A `UNIQUE` title that is a prefix of a longer open PR title must not
    match, even with a correct `plan_unit_reference` line -- otherwise a short
    subject like `fix: Update docs` would spuriously match
    `fix: Update docs for v2` via `startswith` and suppress the current unit's
    own PR creation."""
    reference = gh_pr.plan_unit_reference("myplan", "1")
    truncated_like = "feat: shared title"
    longer = truncated_like + " with extra words beyond the width limit"
    # "shared title" is short, so identity would be UNIQUE -- default.
    assert gh_pr.title_identity("feat", "shared title") is gh_pr.TitleIdentity.UNIQUE
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": longer, "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title=truncated_like, plan_name="myplan", unit_index="1",
        identity=gh_pr.TitleIdentity.UNIQUE,
    )
    assert num is None and url is None


def test_find_duplicate_pr_matches_on_unit_index_alone_when_plan_name_is_unknown(tmp_path, monkeypatch):
    """A caller can know `unit.index` but not `plan_name` -- a standalone
    call, or a PR body written by the since-removed `--restart` mode that
    shipped without one. The only identity check available there is
    `body_has_reference_for_index()`: a reference line for THIS unit index
    counts as a match regardless of which plan name it carries."""
    other_plan_reference = gh_pr.plan_unit_reference("otherplan", "1")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{other_plan_reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name=None, unit_index="1",
        identity=gh_pr.TitleIdentity.TRUNCATED,
    )
    assert num == 9 and url == "https://gh/pr/9"


def test_find_duplicate_pr_rejects_a_different_units_index_when_plan_name_is_unknown(tmp_path, monkeypatch):
    """Same call as above, but the candidate body names a DIFFERENT unit
    index -- `body_has_reference_for_index()` must reject it, not accept
    any plan-reference-shaped line as evidence of a match."""
    other_index_reference = gh_pr.plan_unit_reference("myplan", "2")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{other_index_reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name=None, unit_index="1",
        identity=gh_pr.TitleIdentity.TRUNCATED,
    )
    assert num is None and url is None


def test_find_duplicate_pr_accepts_a_restart_bodys_reference_for_the_same_unit(tmp_path, monkeypatch):
    """A `--restart` run's ship stage calls `create_pr()` with `plan_name=None`
    (`orchestrate._process_unit()`), so `build_pr_body()` writes
    `plan_unit_reference("none", unit.index)` under `## Plan reference` --
    a real per-unit identity line, just under the `none` plan name instead
    of this unit's actual plan. A LATER call that DOES know the real
    `plan_name` must still recognize that PR as this unit's own: the exact
    `reference` match fails (`none` != `myplan`), but the unit-index suffix
    still identifies it, the same way `orchestrate._shipped_on_github()`
    matches a merged PR written the same way."""
    restart_reference = gh_pr.plan_unit_reference("none", "1")
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": f"## Plan reference\n\n{restart_reference}"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
    )
    assert num == 9 and url == "https://gh/pr/9"


def test_title_identity_reports_whether_the_subject_survived_whole(tmp_path):
    assert gh_pr.title_identity("feat", "add subtract()") is gh_pr.TitleIdentity.UNIQUE
    overlong = " ".join(["word"] * 40)
    assert gh_pr.title_identity("feat", overlong) is gh_pr.TitleIdentity.TRUNCATED


def test_title_identity_ignores_text_the_builder_sanitizes_away(tmp_path):
    """`build_pr_title()` strips a `#N` prefix and a trailing period run
    before truncating -- text removed by sanitizing is not truncation."""
    assert gh_pr.title_identity("feat", "#12 add subtract()...") is gh_pr.TitleIdentity.UNIQUE


def test_list_merged_pr_titles_maps_title_to_number_and_url(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        assert cmd[:3] == ["gh", "pr", "list"]
        assert "--state" in cmd and "merged" in cmd
        return 0, (
            '[{"number": 9, "title": "feat: add subtract()", "url": "https://gh/pr/9", "body": "b9"},'
            ' {"number": 11, "title": "fix: rounding error", "url": "https://gh/pr/11", "body": "b11"}]'
        ), ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    titles = gh_pr.list_merged_pr_titles(tmp_path)
    assert titles == {
        "feat: add subtract()": [(9, "https://gh/pr/9", "b9")],
        "fix: rounding error": [(11, "https://gh/pr/11", "b11")],
    }


def test_list_merged_pr_titles_keeps_every_pr_sharing_a_truncated_title(tmp_path, monkeypatch):
    """Two DIFFERENT units can build the SAME (truncated) title -- a dict
    keyed by title alone must not let the second merged PR silently
    overwrite the first."""
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, (
            '[{"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9", "body": "b9"},'
            ' {"number": 10, "title": "feat: shared title", "url": "https://gh/pr/10", "body": "b10"}]'
        ), ""),
    )
    titles = gh_pr.list_merged_pr_titles(tmp_path)
    assert titles == {
        "feat: shared title": [(9, "https://gh/pr/9", "b9"), (10, "https://gh/pr/10", "b10")],
    }


def test_list_merged_pr_titles_is_one_call_regardless_of_result_size(tmp_path, monkeypatch):
    calls = []

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        return 0, "[]", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    gh_pr.list_merged_pr_titles(tmp_path)
    assert len(calls) == 1


def test_list_merged_pr_titles_returns_empty_on_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    assert gh_pr.list_merged_pr_titles(tmp_path) == {}


def test_list_merged_pr_titles_returns_empty_on_malformed_json(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "not json", ""))
    assert gh_pr.list_merged_pr_titles(tmp_path) == {}


def test_list_open_pr_titles_queries_the_open_state(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        assert cmd[:3] == ["gh", "pr", "list"]
        assert "--state" in cmd and "open" in cmd
        return 0, '[{"number": 4, "title": "feat: in progress", "url": "https://gh/pr/4", "body": "b4"}]', ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    titles = gh_pr.list_open_pr_titles(tmp_path)
    assert titles == {"feat: in progress": [(4, "https://gh/pr/4", "b4")]}


def test_list_open_pr_titles_returns_empty_on_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    assert gh_pr.list_open_pr_titles(tmp_path) == {}


def test_pr_changed_files_returns_the_paths_a_merged_pr_touched(tmp_path, monkeypatch):
    def _fake_run(cmd, workdir, **kw):
        assert cmd == ["gh", "pr", "view", "9", "--json", "files"]
        return 0, '{"files": [{"path": "src/a.py"}, {"path": "src/b.py"}]}', ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    assert gh_pr.pr_changed_files(tmp_path, 9) == {"src/a.py", "src/b.py"}


def test_pr_changed_files_returns_empty_on_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    assert gh_pr.pr_changed_files(tmp_path, 9) == set()


def test_pr_changed_files_returns_empty_on_malformed_json(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (0, "not json", ""))
    assert gh_pr.pr_changed_files(tmp_path, 9) == set()


# --- run_gh_pr composition -------------------------------------------------------

def test_run_gh_pr_refuses_to_create_a_duplicate(tmp_path, monkeypatch):
    """Duplicate-PR guard: a sibling already has this unit's
    exact title open -- do not create a second issue or PR."""
    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, '[{"number": 9, "title": "feat: add subtract()", "url": "https://gh/pr/9"}]', ""
        pytest.fail(f"must not go any further -- duplicate found (call: {cmd})")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert result.duplicate is True
    assert result.pr_num == 9
    assert result.pr_url == "https://gh/pr/9"
    assert "duplicate" in result.reason


def test_run_gh_pr_does_not_accept_a_referenceless_match_when_the_title_is_truncated(tmp_path, monkeypatch):
    """ab1acb0: `run_gh_pr()` must pass `identity=title_identity(unit_type,
    subject)` through to `find_duplicate_pr()`. Fixing `identity` to
    `UNIQUE` regardless of this unit's own title would let a referenceless
    body under a shared TRUNCATED title stand in for this unit's own
    duplicate, so this unit's real PR would never get created."""
    long_subject = " ".join(f"word{i}" for i in range(30))  # over 100 display columns
    unit = PRUnit(index="1", title=long_subject, unit_type="feat", section="## PR 1\n\n- [ ] x\n")
    assert gh_pr.title_identity("feat", long_subject) is gh_pr.TitleIdentity.TRUNCATED
    title = gh_pr.build_pr_title("feat", long_subject)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([
                {"number": 9, "title": title, "url": "https://gh/pr/9",
                 "body": "## Plan reference\n\nnone"},
            ]), ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] in (["gh", "issue", "view"], ["gh", "pr", "view"]):
            # Not stubbed with real content -- `_view_meta()` falls back to
            # the local, deterministically clean title/body either way.
            return 1, "", "not stubbed"
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=unit, plan_name=None)
    assert result.duplicate is False
    assert result.passed


def _stub_shell(monkeypatch, *, issue_out="https://github.com/o/r/issues/42\n"):
    issue_num = int(re.search(r"/issues/(\d+)", issue_out).group(1))

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, issue_out, ""
        if cmd[:3] == ["gh", "issue", "view"]:
            # run_gh_pr() detects I1-I4 against the issue's actual `gh issue
            # view` state -- a clean one so the common-case tests using this
            # stub never trip `repair_issue()`.
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        if cmd[:3] == ["gh", "pr", "view"]:
            # Same for P1-P10 against the PR's actual `gh pr view` state.
            return 0, _view_json("feat: x", _clean_pr_body(issue_num)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)


def test_run_gh_pr_creates_issue_renames_branch_and_creates_pr(tmp_path, monkeypatch):
    _stub_shell(monkeypatch)
    seen = {}

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        seen["title"] = title
        seen["head"] = head
        seen["base"] = base
        return "https://github.com/o/r/pull/7", "PR created"

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert result.pr_url == "https://github.com/o/r/pull/7"
    assert result.pr_num == 7
    assert result.issue_num == 42
    assert seen["head"] == "issue/42-add-subtract"
    assert seen["base"] == "main"
    assert seen["title"] == "feat: add subtract()"


def _issueless_unit_repo(path):
    """A committed repository checked out on the unit branch `worktree`
    names, the branch an issueless PR is opened from as it is."""
    import subprocess

    from reasona import worktree

    _committed_repo(path)
    branch = worktree.unit_branch_name("plan", "pr-1")
    subprocess.run(["git", "checkout", "-q", "-b", branch], cwd=path, check=True)
    return branch


def _stub_shell_without_issues(monkeypatch):
    """`gh` for a run with `pr.issue` off: every issue call and every branch
    rename fails the test, and `gh pr view` reads a body that closes
    nothing."""
    def _fake_run(cmd, workdir, **kw):
        if cmd[:2] == ["gh", "issue"]:
            pytest.fail(f"no issue call when pr.issue is off: {cmd}")
        if cmd[:3] == ["git", "branch", "-m"]:
            pytest.fail(f"no branch rename when pr.issue is off: {cmd}")
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", gh_pr.build_pr_body(issue_num=None, plan_name="plan", unit=UNIT)), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)


def test_run_gh_pr_without_pr_issue_opens_the_pr_from_the_unit_branch(tmp_path, monkeypatch):
    """`pr.issue` absent from both files: no issue, no rename, and a body
    that keeps the four sections and closes nothing."""
    from reasona import ledger

    _without_pr_issue()
    branch = _issueless_unit_repo(tmp_path)
    _stub_shell_without_issues(monkeypatch)
    seen = {}

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        seen.update(head=head, body=body)
        return "https://github.com/o/r/pull/7", "PR created"

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan")

    assert result.passed, result.reason
    assert result.issue_num is None
    assert result.branch == branch
    assert seen["head"] == branch
    assert "closes" not in seen["body"].lower()
    assert gh_pr.validate_pr_meta(title="feat: x", body=seen["body"], issue_num=None) == []
    assert ledger.known_issue_number(tmp_path, "plan", "pr-1") is None


def test_run_gh_pr_without_pr_issue_ignores_an_issue_an_earlier_run_recorded(tmp_path, monkeypatch):
    """A unit resumed with `pr.issue` off after a run that had it on: the
    setting decides, so the ledger's issue is neither closed by the body
    nor used to rename the branch."""
    from reasona import ledger

    _without_pr_issue()
    branch = _issueless_unit_repo(tmp_path)
    ledger.mark_issue_created(tmp_path, "plan", "pr-1", 99)
    _stub_shell_without_issues(monkeypatch)
    seen = {}
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, *, title, body, head, base, known_pr_url: seen.update(head=head, body=body)
        or ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan")

    assert result.passed, result.reason
    assert result.issue_num is None
    assert seen["head"] == branch
    assert "#99" not in seen["body"]


def test_run_gh_pr_with_pr_issue_on_closes_the_issue_and_renames_the_branch(tmp_path, monkeypatch):
    """The same repository with `pr: issue: true`: the issue path runs."""
    _issueless_unit_repo(tmp_path)
    _stub_shell(monkeypatch)
    seen = {}
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, *, title, body, head, base, known_pr_url: seen.update(head=head, body=body)
        or ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)

    assert result.passed, result.reason
    assert result.issue_num == 42
    assert seen["head"] == "issue/42-add-subtract"
    assert seen["body"].rstrip().splitlines()[-1] == "Closes #42"


def test_run_gh_pr_reports_the_created_pr_via_console(tmp_path, monkeypatch):
    """PR creation was entirely silent before this -- no `console.report()`
    call anywhere in `run_gh_pr()`."""
    from reasona import console

    _stub_shell(monkeypatch)
    reports: list[tuple[str, str]] = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append((stage, msg)))
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, *, title, body, head, base, known_pr_url: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    msgs = [(stage, m) for stage, m in reports if stage == "pr-1"]
    assert any("https://github.com/o/r/pull/7" in m for _, m in msgs)


def test_run_gh_pr_uses_the_llm_title_for_issue_pr_and_the_result(tmp_path, monkeypatch):
    """`generate_pr_summary()`'s own `TITLE:` line, when it parses cleanly,
    drives the issue title, the PR title, AND `GhPrResult.title` (which
    `final_phase.py` then reuses for the squash-merge commit) -- not the
    plan's deterministic `build_pr_title()` output."""
    from reasona.finding_adapter import ReviewResult, RoleStatus
    from reasona.model_config import ResolvedModel
    from reasona.pr_cycle import RoleRunResult

    _stub_shell(monkeypatch)
    seen = {}

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        seen["pr_title"] = title
        return "https://github.com/o/r/pull/7", "PR created"

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)

    issue_titles = []
    real_shell_run = gh_pr._shell.run

    def _shell_with_issue_capture(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            issue_titles.append(cmd[cmd.index("--title") + 1])
        return real_shell_run(cmd, workdir, **kw)

    monkeypatch.setattr(gh_pr._shell, "run", _shell_with_issue_capture)

    def fake_run_role_fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            "TITLE: fix: correct the actual bug\n=== SECTION 1 ===\nx\n=== SECTION 2 ===\ny\n=== SECTION 3 ===\nz",
            encoding="utf-8",
        )
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    resolved = {"dev": ResolvedModel("dev", "sonnet", "claude", "high", "default")}
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=resolved, rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
    )
    assert result.passed
    assert result.title == "fix: correct the actual bug"
    assert seen["pr_title"] == "fix: correct the actual bug"
    assert issue_titles == ["fix: correct the actual bug"]
    assert result.body_lines == ["x"]


def test_run_gh_pr_leaves_body_lines_none_without_a_summary(tmp_path, monkeypatch):
    """No `resolved`/`rundir` given -- `run_gh_pr()` never dispatches
    `generate_pr_summary()`, so `GhPrResult.body_lines` stays `None` rather
    than an empty list (the caller's cue there is nothing LLM-written to
    fold into the squash-merge body)."""
    _stub_shell(monkeypatch)
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"),
    )
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert result.body_lines is None


def test_run_gh_pr_reads_ci_full_from_repo_workdir_not_the_worktree(tmp_path, monkeypatch):
    """`ci: full:` is a repo-wide operator setting -- `.reasona/
    reasona.yml` inside this unit's own worktree (`workdir` here) is only
    a synced COPY of the top-level repo's (`worktree._sync_reasona_
    config()`), not the source of truth. `repo_workdir`, when given, must
    be what actually gets read."""
    _stub_shell(monkeypatch)
    repo = tmp_path / "top-level-repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", lambda workdir, command, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "build failed"))

    result = gh_pr.run_gh_pr(workdir=tmp_path, repo_workdir=repo, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert "full CI failed" in result.reason


def _full_ci_result(tmp_path, monkeypatch, checks: str):
    _stub_shell(monkeypatch)
    repo = tmp_path / "top-level-repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text(f"ci:\n  full: whatever\n  checks: {checks}\n")
    monkeypatch.setattr(
        gh_pr.ci_gate, "run_full",
        # `run_full()` runs nothing, and passes, for an unset command.
        lambda workdir, command, **kw: ci_gate.CiRun(
            ci_gate.CiOutcome.FAIL if command else ci_gate.CiOutcome.PASS, "build failed" if command else "",
        ),
    )
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"),
    )
    return gh_pr.run_gh_pr(workdir=tmp_path, repo_workdir=repo, stage_name="pr-1", unit=UNIT, plan_name=None)


def test_ci_checks_pr_keeps_the_full_ci_before_the_pr(tmp_path, monkeypatch):
    result = _full_ci_result(tmp_path, monkeypatch, "pr")
    assert result.passed is False and "full CI failed" in result.reason


def test_ci_checks_gh_skips_the_full_ci_before_the_pr(tmp_path, monkeypatch):
    """The PR's own GitHub CI runs the same check once the PR opens."""
    assert _full_ci_result(tmp_path, monkeypatch, "gh").passed


def _pre_pr_runs(tmp_path, monkeypatch, ci_yaml: str, outcome=ci_gate.CiOutcome.PASS):
    """What the check before the PR ran under `ci_yaml`: the `run_gh_pr()`
    result, and each `(command, timeout)` handed to the gate."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text(ci_yaml)
    runs: list[tuple] = []

    def _run_full(workdir, command, *, timeout):
        runs.append((command, timeout))
        return ci_gate.CiRun(outcome if command else ci_gate.CiOutcome.PASS, "timed out" if command else "")

    monkeypatch.setattr(gh_pr.ci_gate, "run_full", _run_full)
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"),
    )
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    return result, runs


_BOTH_TIMEOUTS = "run_plan:\n  ci_fast_timeout_s: 111\n  ci_full_timeout_s: 999\n"


def test_ci_fast_runs_before_the_pr_when_there_is_no_ci_full(tmp_path, monkeypatch):
    """Under its own budget: `ci_fast_timeout_s` bounds a `ci.fast` run
    wherever it runs."""
    result, runs = _pre_pr_runs(tmp_path, monkeypatch, "ci:\n  fast: make ci-fast\n" + _BOTH_TIMEOUTS)

    assert result.passed
    assert runs == [("make ci-fast", 111)]


def test_ci_fast_in_ci_fulls_place_refuses_the_pr_like_ci_full(tmp_path, monkeypatch):
    """A run that does not finish included -- the case this stands in for
    is a fix the final stage kept over two unfinished runs."""
    result, _ = _pre_pr_runs(
        tmp_path, monkeypatch, "ci:\n  fast: make ci-fast\n", outcome=ci_gate.CiOutcome.UNKNOWN,
    )

    assert result.passed is False
    assert "refusing to open a PR" in result.reason


def test_ci_full_runs_before_the_pr_when_both_are_configured(tmp_path, monkeypatch):
    result, runs = _pre_pr_runs(
        tmp_path, monkeypatch, "ci:\n  fast: make ci-fast\n  full: make ci\n" + _BOTH_TIMEOUTS,
    )

    assert result.passed
    assert runs == [("make ci", 999)]


def test_ci_checks_gh_runs_no_ci_fast_before_the_pr_either(tmp_path, monkeypatch):
    result, runs = _pre_pr_runs(tmp_path, monkeypatch, "ci:\n  fast: make ci-fast\n  checks: gh\n")

    assert result.passed
    assert [command for command, _ in runs] == [None]


def test_the_full_ci_failure_that_refuses_a_pr_is_kept_whole(tmp_path, monkeypatch):
    """The pre-PR gate ends a unit on its failure, and nothing after it
    keeps the output -- a reason carrying the last 500 bytes was all a
    person reading the block had."""
    import re

    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    monkeypatch.setattr(
        gh_pr.ci_gate, "run_full",
        lambda workdir, command, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "failed", output="build failed in full"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None, rundir=tmp_path / "r")

    kept = re.search(r"\(full output: ([^)]+)\)", result.reason)
    assert kept and Path(kept.group(1)).read_text() == "build failed in full"


def test_run_gh_pr_refuses_to_create_a_pr_when_full_ci_fails(tmp_path, monkeypatch):
    """B-5: a full CI failure blocks PR creation outright,
    never opening a PR whose accumulated commits do not build/test clean."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", lambda workdir, command, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "build failed"))

    create_pr_calls = []
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: create_pr_calls.append(1) or (None, "should not be called"))

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert "full CI failed" in result.reason
    assert create_pr_calls == []


def _committed_repo(path):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    (path / ".gitignore").write_text(".reasona/\n")
    (path / "a.txt").write_text("v1\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=path, check=True)


def test_run_gh_pr_refuses_a_pr_while_the_worktree_holds_uncommitted_work(tmp_path, monkeypatch):
    """The last point before anything is pushed. Every fix gate folds what
    a fix left behind into its own commit, so work still uncommitted here
    reached no commit at all -- and the full gate above read the working
    tree, while the push carries only commits (target-repo plan 56
    PR 2)."""
    _stub_shell(monkeypatch)
    _committed_repo(tmp_path)
    (tmp_path / "left.txt").write_text("never committed\n")
    create_pr_calls = []
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: create_pr_calls.append(1) or (None, "should not be called"))

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)

    assert result.passed is False
    assert "uncommitted" in result.reason and "left.txt" in result.reason
    assert create_pr_calls == []


def test_run_gh_pr_opens_the_pr_from_a_clean_worktree(tmp_path, monkeypatch):
    _stub_shell(monkeypatch)
    _committed_repo(tmp_path)
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"))

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)

    assert result.passed is True


def test_a_failing_full_ci_gets_a_budgeted_fix_round_before_it_blocks(tmp_path, monkeypatch):
    """The harshest gate in the pipeline guarded the tree in its BEST
    state -- review clean, scan clean, sync merged, final audit converged --
    and had no fix round at all. One red run ended the unit while whatever
    budget it had not needed earlier sat unreachable (issue #21). Now it
    spends from the same `FixBudget` the sync gate already does."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")

    runs = {"n": 0}

    def _red_then_green(workdir, command, **kw):
        runs["n"] += 1
        if runs["n"] == 1:
            return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "assertion failed at line 9")
        return ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok")

    monkeypatch.setattr(gh_pr.ci_gate, "run_full", _red_then_green)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )
    # `generate_pr_summary()` drives the same `run_role_fn`, so the CI-fix
    # dispatches are identified by their own phase rather than counted raw.
    from reasona import role_preamble, run_artifacts

    dispatched = []

    def _fix(**kwargs):
        # Named the way `pr_cycle.run_role()` names every dispatch, so a
        # phase or suffix outside the naming vocabulary fails here as it does
        # in a real run -- target-repo plan 57 pr-2 crashed on
        # `unknown suffix 'ship'` the first time this round ever fired.
        run_artifacts.DispatchDescriptor(
            rundir=tmp_path, phase=kwargs.get("phase", "main"), scope=kwargs.get("name_scope"),
            cycle=f"c{kwargs.get('cycle', 1)}", kind=role_preamble.role_kind(kwargs["role"]),
            index=kwargs.get("index"), suffix=kwargs.get("suffix", ()), model="claude:sonnet:high",
        )
        if kwargs.get("phase") == "final-preship":
            dispatched.append(kwargs)
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    budget = FixBudget()
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=_RESOLVED, rundir=tmp_path / "r", run_role_fn=_fix, budget=budget,
    )

    assert result.passed is True
    assert runs["n"] == 2  # the gate was re-run after the fix, not trusted blind
    assert len(dispatched) == 1
    # The failure has to REACH the role that can act on it -- a re-dispatch
    # without it reproduces whatever the role did the first time.
    assert "assertion failed at line 9" in dispatched[0]["prompt"]
    assert budget.ship_cycles == 1 and budget.total_used == 1


def _base_check(tmp_path, monkeypatch, *, base_run):
    """`run_gh_pr()` with its full CI red on `audit` and the base's own run
    answering `base_run`; returns the result, the fix phases dispatched,
    and the base runs asked for."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    red = ci_gate.CiRun(
        ci_gate.CiOutcome.FAIL, "", output="error: 4 vulnerabilities found!\nmake: *** [Makefile:346: audit] Error 1\n",
    )
    runs = {"n": 0}

    def _gate(workdir, command, **kw):
        runs["n"] += 1
        return red if runs["n"] == 1 else ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok")

    asked = []
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", _gate)
    monkeypatch.setattr(
        gh_pr.base_ci, "run_on_base",
        lambda workdir, **kw: asked.append(kw) or ("1a2b3c4d5e6f7a8b", base_run),
    )
    monkeypatch.setattr(final_phase, "create_pr", lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"))
    dispatched = []

    def _fix(**kwargs):
        dispatched.append(kwargs.get("phase"))
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=tmp_path / "out.txt",
        )

    budget = FixBudget()
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan",
        resolved=_RESOLVED, rundir=tmp_path / "r", run_role_fn=_fix, budget=budget,
    )
    fixes = [phase for phase in dispatched if phase == "final-preship"]
    return result, fixes, asked, budget


def test_a_full_ci_failure_the_base_shares_blocks_without_a_fix(tmp_path, monkeypatch):
    """target-repo plan 66-2: a RustSec advisory turned `make
    audit` red on main with no commit. Each of six units bumped the lockfile
    on its own, a final audit then had it reverted as a dependency change
    outside the unit, and GitHub CI failed on the revert. A failure the base
    carries is fixed once, on the base."""
    shared = ci_gate.CiRun(
        ci_gate.CiOutcome.FAIL, "", output="error: 4 vulnerabilities found!\nmake: *** [Makefile:346: audit] Error 1\n",
    )

    result, fixes, asked, budget = _base_check(tmp_path, monkeypatch, base_run=shared)

    assert result.passed is False
    assert "1a2b3c4d5e6f" in result.reason and "base" in result.reason
    assert fixes == []
    assert budget.total_used == 0
    assert asked[0]["plan_name"] == "plan" and asked[0]["command"] == "whatever"


def test_a_full_ci_failure_the_base_does_not_share_is_fixed_as_before(tmp_path, monkeypatch):
    result, fixes, _asked, budget = _base_check(
        tmp_path, monkeypatch, base_run=ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok"),
    )

    assert result.passed is True
    assert len(fixes) == 1
    assert budget.total_used == 1


def _host_check(tmp_path, monkeypatch, *, runs_after):
    """`run_gh_pr()` with its full CI failed by the host (a full disk) and
    each rerun answering the next of `runs_after`; returns the result, the
    fix phases dispatched, the base runs asked for, and the budget."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    host = "error: couldn't create a temp dir: No space left on device (os error 28)\n"
    runs = iter([ci_gate.CiRun(ci_gate.CiOutcome.FAIL, host, output=host), *runs_after])
    asked = []
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", lambda workdir, command, **kw: next(runs))
    monkeypatch.setattr(gh_pr.base_ci, "run_on_base", lambda workdir, **kw: asked.append(kw))
    monkeypatch.setattr(gh_pr.ci_fix, "wait_unless_stopped", lambda seconds: False)
    monkeypatch.setattr(final_phase, "create_pr", lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"))
    dispatched = []

    def _fix(**kwargs):
        dispatched.append(kwargs.get("phase"))
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=tmp_path / "out.txt",
        )

    budget = FixBudget()
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan",
        resolved=_RESOLVED, rundir=tmp_path / "r", run_role_fn=_fix, budget=budget,
    )
    fixes = [phase for phase in dispatched if phase == "final-preship"]
    return result, fixes, asked, budget


def test_a_full_ci_failure_the_host_caused_is_rerun_without_the_base_or_a_fix(tmp_path, monkeypatch):
    """target-repo plan 66-4 pr-58: the linker could not open
    Xcode's developer directory. The base run four minutes later passed,
    so the failure was called the unit's and a dev dispatch answered
    NO_CHANGE. A host failure says nothing about whose code failed."""
    result, dispatched, asked, budget = _host_check(
        tmp_path, monkeypatch, runs_after=[ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok")],
    )

    assert result.passed is True
    assert asked == [] and dispatched == []
    assert budget.total_used == 0


def test_a_full_ci_failure_the_host_keeps_causing_blocks_naming_the_host(tmp_path, monkeypatch):
    host = "error: couldn't create a temp dir: No space left on device (os error 28)\n"
    result, dispatched, asked, budget = _host_check(
        tmp_path, monkeypatch, runs_after=[ci_gate.CiRun(ci_gate.CiOutcome.FAIL, host, output=host)],
    )

    assert result.passed is False
    assert "No space left on device" in result.reason and "fix the host" in result.reason
    assert asked == [] and dispatched == []
    assert budget.total_used == 0


def test_a_passing_full_ci_runs_nothing_on_the_base(tmp_path, monkeypatch):
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    asked = []
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", lambda workdir, command, **kw: ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok"))
    monkeypatch.setattr(gh_pr.base_ci, "run_on_base", lambda workdir, **kw: asked.append(kw))
    monkeypatch.setattr(final_phase, "create_pr", lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"))

    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan",
        rundir=tmp_path / "r", budget=FixBudget(),
    )

    assert result.passed is True
    assert asked == []


def _ship_rows(tmp_path, monkeypatch, *, first_run_passes):
    """The `cycles_log` rows `run_gh_pr()` writes for the ship stage, with
    its full CI failing once (or never)."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    runs = {"n": 0}

    def _gate(workdir, command, **kw):
        runs["n"] += 1
        if runs["n"] == 1 and not first_run_passes:
            return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "assertion failed at line 9")
        return ci_gate.CiRun(ci_gate.CiOutcome.PASS, "ok")

    rows = []
    monkeypatch.setattr(gh_pr.ci_gate, "run_full", _gate)
    monkeypatch.setattr(gh_pr.cycles_log, "record_dispatch", lambda **kw: rows.append(kw))
    monkeypatch.setattr(final_phase, "create_pr", lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"))

    def _fix(**kwargs):
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=tmp_path / "out.txt",
        )

    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=_RESOLVED, rundir=tmp_path / "r", run_role_fn=_fix, budget=FixBudget(),
    )
    assert result.passed is True
    return [row for row in rows if row["stage"] == "ship"]


def test_a_pre_pr_ci_fix_round_is_recorded_in_cycles_log(tmp_path, monkeypatch):
    """The one CI-fix loop whose dispatches never reached `cycles.jsonl`, so
    how much of `ship_cycles` a unit spent could not be read back from a run
    at all -- measured when that was exactly the question being asked."""
    rows = _ship_rows(tmp_path, monkeypatch, first_run_passes=False)

    assert [(row["stage"], row["cycle"]) for row in rows] == [("ship", 1)]


def test_a_full_ci_that_passes_first_time_records_no_ship_row(tmp_path, monkeypatch):
    assert _ship_rows(tmp_path, monkeypatch, first_run_passes=True) == []


def test_a_full_ci_that_never_goes_green_still_blocks_once_the_budget_is_gone(tmp_path, monkeypatch):
    """The negative: a fix round is not a licence to loop. The block
    survives, it just costs the budget first.

    Each run fails DIFFERENTLY, which is the shape that earns every round:
    a loop whose failures keep changing is converging, one round closing
    something and revealing the next. An unchanging one stops earlier --
    that is `is_repeat_failure()`'s own case above."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "ci:\n  full: whatever\n"
        "run_plan:\n  ship_cycles: 2\n"
    )
    runs = {"n": 0}

    def _differently_red(workdir, command, **kw):
        runs["n"] += 1
        return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, f"build failed at step {runs['n']}")

    monkeypatch.setattr(gh_pr.ci_gate, "run_full", _differently_red)
    create_pr_calls = []
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: create_pr_calls.append(1) or (None, "no"))
    dispatched = []

    def _useless(**kwargs):
        if kwargs.get("phase") == "final-preship":
            dispatched.append(kwargs)
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    budget = FixBudget()
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=_RESOLVED, rundir=tmp_path / "r", run_role_fn=_useless, budget=budget,
    )

    assert result.passed is False
    assert "full CI failed" in result.reason
    assert create_pr_calls == []
    assert len(dispatched) == 2 and budget.ship_cycles == 2


def test_a_full_ci_failure_that_never_changes_stops_before_the_budget_is_gone(tmp_path, monkeypatch):
    """Same rule as cycle-0's loop: a fix ran, the gate re-ran, and the
    output is byte-identical, so the rounds after it are the same round
    again. This gate is where a flake is most likely to land -- a loaded
    runner executing the full suite -- and a flake is exactly the failure
    no dev edit changes."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "ci:\n  full: whatever\n"
        "run_plan:\n  ship_cycles: 6\n"
    )
    monkeypatch.setattr(
        gh_pr.ci_gate, "run_full",
        lambda workdir, command, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "the same flake every time"),
    )
    monkeypatch.setattr(final_phase, "create_pr", lambda *a, **kw: (None, "should not be reached"))
    dispatched = []

    def _useless(**kwargs):
        if kwargs.get("phase") == "final-preship":
            dispatched.append(kwargs)
        return RoleRunResult(
            role="backend", cycle=kwargs.get("cycle", 1),
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    budget = FixBudget()
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=_RESOLVED, rundir=tmp_path / "r", run_role_fn=_useless, budget=budget,
    )

    assert result.passed is False
    assert len(dispatched) == 1  # one round, then the repeat is seen -- not six
    assert budget.ship_cycles == 1


def test_a_full_ci_failure_with_no_budget_left_blocks_without_dispatching(tmp_path, monkeypatch):
    """A unit that spent its allowance earlier gets the old behaviour --
    the gate blocks, and nothing is dispatched it cannot pay for."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text(
        "ci:\n  full: whatever\n"
        "run_plan:\n  ship_cycles: 1\n"
    )
    monkeypatch.setattr(
        gh_pr.ci_gate, "run_full",
        lambda workdir, command, **kw: ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "build failed"),
    )

    def _no_ci_fix_dispatch(**kwargs):
        if kwargs.get("phase") == "final-preship":
            pytest.fail("must not dispatch a CI fix on an exhausted budget")
        return RoleRunResult(
            role="backend", cycle=1,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE),
            raw_output_path=tmp_path / "out.txt",
        )

    budget = FixBudget(ship_cycles=1, total_used=1)
    result = gh_pr.run_gh_pr(
        workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None,
        resolved=_RESOLVED, rundir=tmp_path / "r",
        run_role_fn=_no_ci_fix_dispatch,
        budget=budget,
    )

    assert result.passed is False
    assert "full CI failed" in result.reason


def test_a_full_ci_failure_with_no_budget_object_blocks_as_before(tmp_path, monkeypatch):
    """`budget=None` -- every caller outside `run_final_stage()`, and every
    existing test -- keeps the pre-#21 behaviour exactly: one run, no fix,
    block. The fix loop is opt-in with the budget that pays for it."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    runs = {"n": 0}

    def _always_red(workdir, command, **kw):
        runs["n"] += 1
        return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "build failed")

    monkeypatch.setattr(gh_pr.ci_gate, "run_full", _always_red)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)

    assert result.passed is False and runs["n"] == 1


def test_run_gh_pr_uses_ci_doc_instead_of_ci_full_when_the_live_diff_is_markdown_only(tmp_path, monkeypatch):
    """A change whose live diff is all markdown has no source to build/test
    -- `ci.doc` gates PR creation in place of `ci.full`, never `ci.full`
    itself (`ci_gate.classify_change()`).
    `classify_change()` itself is unit-tested against real git state in
    test_ci_gate.py; mocked here (matching this file's own convention for
    `ci_gate.run_full`) since `tmp_path` is not a real git repo."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n  doc: markdownlint\n")
    monkeypatch.setattr(gh_pr.ci_gate, "classify_change", lambda workdir, base: "doc")
    seen_kinds = []

    def fake_run_full(workdir, command, **kw):
        seen_kinds.append(command)
        return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "doc lint failed")

    monkeypatch.setattr(gh_pr.ci_gate, "run_full", fake_run_full)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is False
    assert "full CI failed" in result.reason
    assert seen_kinds == ["markdownlint"]  # ci.doc's command, resolved and run -- never ci.full's "whatever"


def test_run_gh_pr_ci_doc_unconfigured_does_not_fall_back_to_ci_full(tmp_path, monkeypatch):
    """`ci.doc` unset for a markdown-only live diff skips the pre-ship gate
    entirely -- it must never fall back to `ci.full` (that command may try
    to build source a markdown-only diff does not have)."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n")
    monkeypatch.setattr(gh_pr.ci_gate, "classify_change", lambda workdir, base: "doc")
    run_full_calls = []
    monkeypatch.setattr(
        gh_pr.ci_gate, "run_full",
        lambda workdir, command, **kw: run_full_calls.append(command) or ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""),
    )
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is True
    assert run_full_calls == [None]  # ci.doc resolved to nothing -- never ci.full's "whatever"


def test_run_gh_pr_skips_the_gate_entirely_when_the_live_diff_is_neither_source_nor_markdown(tmp_path, monkeypatch):
    """A live diff with no source and no markdown (config/asset files only)
    runs neither `ci.full` nor `ci.doc` -- both are configured for source/
    doc, and this change is neither."""
    _stub_shell(monkeypatch)
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: whatever\n  doc: markdownlint\n")
    monkeypatch.setattr(gh_pr.ci_gate, "classify_change", lambda workdir, base: "neither")
    run_full_calls = []
    monkeypatch.setattr(
        gh_pr.ci_gate, "run_full",
        lambda workdir, command, **kw: run_full_calls.append(command) or ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""),
    )
    monkeypatch.setattr(
        final_phase, "create_pr", lambda *a, **kw: ("https://github.com/o/r/pull/9", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed is True
    assert run_full_calls == [None]


def test_run_gh_pr_reuses_a_known_issue_on_resume(tmp_path, monkeypatch):
    from reasona import ledger

    ledger.mark_issue_created(tmp_path, "plan", "pr-1", 99)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            pytest.fail("must not create a second issue -- one is already known")
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", _clean_pr_body(99)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name="plan")
    assert result.issue_num == 99


def test_run_gh_pr_reuses_a_known_issue_from_repo_workdir_not_the_worktree(tmp_path, monkeypatch):
    """target-repo: a known issue/PR recorded under the
    unit's own disposable worktree (`workdir`) is invisible to every OTHER
    caller in this project, which reads/writes the ledger against the
    top-level repo (`repo_workdir`) -- `orchestrate.py`'s own resume-merge
    check is one such reader. Recording under `workdir` here (as this
    function used to) meant a resumed run could never find its own earlier
    issue/PR, and re-dispatched review/scan from scratch on every restart
    even with an already-open, mergeable PR."""
    from reasona import ledger

    repo = tmp_path / "top-level-repo"
    ledger.mark_issue_created(repo, "plan", "pr-1", 99)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            pytest.fail("must not create a second issue -- one is already known")
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", _clean_pr_body(99)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, repo_workdir=repo, stage_name="pr-1", unit=UNIT, plan_name="plan")
    assert result.issue_num == 99


def test_run_gh_pr_persists_issue_and_pr_ledger_entries_to_repo_workdir(tmp_path, monkeypatch):
    """The write side of the same gap: a freshly created issue/PR must be
    recorded where `orchestrate.py`'s resume-merge check will actually look
    -- the top-level repo -- not the unit's own worktree, which
    `worktree.remove_unit_worktree()` deletes outright on a successful
    merge and which a fresh `run-plan` invocation may not even reuse."""
    from reasona import ledger

    repo = tmp_path / "top-level-repo"
    _stub_shell(monkeypatch)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, repo_workdir=repo, stage_name="pr-1", unit=UNIT, plan_name="plan")
    assert result.passed
    assert ledger.known_issue_number(repo, "plan", "pr-1") == result.issue_num
    assert ledger.known_pr_url(repo, "plan", "pr-1") == "https://github.com/o/r/pull/7"
    assert ledger.known_issue_number(tmp_path, "plan", "pr-1") is None
    assert ledger.known_pr_url(tmp_path, "plan", "pr-1") is None


def test_run_gh_pr_blocks_when_issue_creation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "gh: not authenticated"))
    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert not result.passed
    assert "not authenticated" in result.reason


def test_run_gh_pr_repairs_a_violation_and_still_passes(tmp_path, monkeypatch):
    """The builder is deterministic and should not normally violate P1-P7,
    but if it ever does, repair_pr() should push a corrected version rather
    than failing the unit outright."""
    _stub_shell(monkeypatch)
    edits = []

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        return "https://github.com/o/r/pull/7", "PR created"

    def _fake_validate(*, title, body, issue_num, **_):
        # First call (post-create) reports a violation; the repair_pr()
        # internal re-check (second call) reports clean.
        edits.append(1)
        return ["P4"] if len(edits) == 1 else []

    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)
    monkeypatch.setattr(gh_pr, "validate_pr_meta", _fake_validate)

    def _fake_run_with_edit(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: add subtract()", _valid_body()), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run_with_edit)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed


def test_run_gh_pr_detects_pr_violations_from_the_actual_gh_state_and_repairs_them(tmp_path, monkeypatch):
    """Sibling of `test_run_gh_pr_detects_issue_violations_from_the_actual_gh_state_and_repairs_them`
    for the PR side of the same bug: detection happens against `gh pr
    view`'s actual title/body, not the local `title`/`body` just handed to
    `create_pr()`. Simulates the freshly created PR missing `Closes #N`
    (e.g. GitHub's own PR template stripped it) even though the locally
    built body carries it -- `repair_pr()` must still fire and converge
    once its `gh pr edit` actually lands the correct body."""
    pr_edits = []
    view_calls = []
    expected_body = gh_pr.build_pr_body(issue_num=42, plan_name="", unit=UNIT, summary=None)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: add subtract()", _valid_issue_body()), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            pr_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            view_calls.append(cmd)
            if len(view_calls) == 1:
                # The actual PR, right after creation, is missing `Closes
                # #N` entirely -- as if GitHub's PR template overrode it.
                return 0, _view_json("feat: add subtract()", "## Changes\nx\n"), ""
            # After `repair_pr()`'s `gh pr edit` with the clean local body,
            # the actual PR now matches it.
            return 0, _view_json("feat: add subtract()", expected_body), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert len(pr_edits) == 1
    assert pr_edits[0][pr_edits[0].index("--body") + 1] == expected_body
    assert "pr-meta violation" not in result.reason


# --- run_gh_pr x validate_issue_meta / repair_issue ----------------------------

def test_run_gh_pr_never_calls_gh_issue_edit_when_the_issue_is_clean(tmp_path, monkeypatch):
    """The common case: `create_issue()`'s own output already satisfies all
    three `I2`-`I4` checks, so `validate_issue_meta()` finds nothing and
    `repair_issue()` is never invoked."""
    issue_edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", _valid_issue_body()), ""
        if cmd[:3] == ["gh", "issue", "edit"]:
            issue_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: add subtract()", _clean_pr_body(42)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert issue_edits == []


def test_run_gh_pr_detects_issue_violations_from_the_actual_gh_state_and_repairs_them(tmp_path, monkeypatch):
    """HIGH finding: detection happens against `gh issue view`'s actual
    title/body, not the local `issue_title`/`issue_body` `create_issue()`
    was called with. Simulates GitHub's own issue template altering the
    body on creation -- the locally built body is clean, but the actual
    issue is not, so `repair_issue()` must still fire, and it must be
    called with the correctly-built local strings (never the corrupted
    actual ones) -- see `_view_meta()`'s docstring on why re-sending the
    same broken value back would never converge."""
    issue_edits = []
    view_calls = []
    expected_body = gh_pr.build_issue_body(plan_name="", unit=UNIT, summary=None)

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            view_calls.append(cmd)
            if len(view_calls) == 1:
                # The actual issue, right after creation, carries none of
                # the three headings -- as if GitHub's template overrode
                # the `--body` this pipeline sent.
                return 0, _view_json("feat: add subtract()", "no headings at all"), ""
            # After `repair_issue()`'s `gh issue edit` with the clean local
            # body, the actual issue now matches it -- the repair genuinely
            # took effect, not merely re-confirmed the same broken value.
            return 0, _view_json("feat: add subtract()", expected_body), ""
        if cmd[:3] == ["gh", "issue", "edit"]:
            issue_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: add subtract()", _clean_pr_body(42)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert len(issue_edits) == 1
    assert issue_edits[0][issue_edits[0].index("--body") + 1] == expected_body
    assert "issue-meta" not in result.reason


def test_run_gh_pr_repairs_an_issue_violation_and_still_creates_the_pr(tmp_path, monkeypatch):
    """A violation on the freshly created issue's own title/body does not
    block branch rename / PR creation -- `repair_issue()` pushes a fix via
    `gh issue edit` and the run continues exactly as if the issue had been
    clean. The PR's own title/body, built separately, are untouched."""
    seen = {}

    def _fake_create_pr(workdir, *, title, body, head, base, known_pr_url):
        seen["title"], seen["body"] = title, body
        return "https://github.com/o/r/pull/7", "PR created"

    issue_edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "edit"]:
            issue_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: add subtract()", _valid_issue_body()), ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: add subtract()", _clean_pr_body(42)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(final_phase, "create_pr", _fake_create_pr)

    calls = []

    def _fake_validate_issue(*, title, body, **_):
        # First call (post-create) reports a violation; repair_issue()'s
        # internal re-check (second call) reports clean.
        calls.append(1)
        return ["I2"] if len(calls) == 1 else []

    monkeypatch.setattr(gh_pr, "validate_issue_meta", _fake_validate_issue)

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert result.pr_url == "https://github.com/o/r/pull/7"
    assert len(issue_edits) == 1
    assert "issue-meta" not in result.reason
    assert seen["title"] == "feat: add subtract()"
    assert "## Changes" in seen["body"]
    assert "## Plan reference" in seen["body"]


def test_run_gh_pr_records_a_persisting_issue_violation_without_blocking(tmp_path, monkeypatch):
    """`repair_issue()` exhausting every attempt does not fail the unit on
    its own -- the PR is still created, `GhPrResult.passed` stays `True`,
    and the violation is only recorded in `GhPrResult.reason`."""
    issue_edits = []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "list"]:
            return 0, "[]", ""   # no open issue matches -- create one, as before
        if cmd[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "edit"]:
            issue_edits.append(cmd)
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: add subtract()", _valid_issue_body()), ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: add subtract()", _clean_pr_body(42)), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(gh_pr, "validate_issue_meta", lambda *, title, body, **_: ["I2"])
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, **kw: ("https://github.com/o/r/pull/7", "PR created"),
    )

    result = gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None)
    assert result.passed
    assert result.pr_url == "https://github.com/o/r/pull/7"
    assert len(issue_edits) == gh_pr.MAX_PR_REPAIR_ATTEMPTS
    assert "issue-meta violation persisted" in result.reason
    assert "I2" in result.reason


def _unit():
    from reasona.plan_compile import PRUnit
    return PRUnit(index="2", title="rayon 워크스페이스 의존성을 추가", unit_type="deps",
                  section="## PR 2\n\n**Items**:\n- [ ] x")


def test_pr_body_section_order_and_closes_last():
    from reasona.gh_pr import build_pr_body
    body = build_pr_body(issue_num=1265, plan_name="49-plan-compile-scaling-plan",
                         unit=_unit(), summary=_summary(changes="c", why_we_need_this="w", test="t"))
    heads = [l for l in body.splitlines() if l.startswith("## ")]
    assert heads == ["## Changes", "## Why we need this", "## Test", "## Plan reference"]
    assert body.splitlines()[-1] == "Closes #1265"


def test_pr_body_plan_reference_names_no_path():
    from reasona.gh_pr import build_pr_body
    body = build_pr_body(issue_num=1, plan_name="49-plan-compile-scaling-plan",
                         unit=_unit(), summary=None)
    assert "plan `49-plan-compile-scaling-plan` -- PR 2" in body
    assert "docs/plans/" not in body


def test_pr_body_plan_reference_is_none_with_no_plan_name():
    """A PR with no plan behind it still carries a per-unit identity line
    under `## Plan reference` -- `plan `none` -- PR <index>`, not a bare
    `none` -- so `find_duplicate_pr()`/`_shipped_on_github()` can match it
    against a TRUNCATED title via `body_has_reference_for_index()` instead
    of losing identity entirely on a `--restart` run."""
    from reasona.gh_pr import build_pr_body, plan_unit_reference
    unit = _unit()
    body = build_pr_body(issue_num=1, plan_name=None, unit=unit, summary=None)
    assert f"## Plan reference\n\n{plan_unit_reference('none', unit.index)}" in body


def test_issue_body_always_carries_all_three_sections():
    from reasona.gh_pr import build_issue_body
    for summary in (_summary(changes="c", why_we_need_this="w", test="t"), None):
        body = build_issue_body(plan_name="p", unit=_unit(), summary=summary)
        heads = [l[3:] for l in body.splitlines() if l.startswith("## ")]
        assert heads == list(pr_template.DEFAULT_ISSUE.headings())


def test_issue_and_pr_describe_the_same_change():
    from reasona.gh_pr import build_issue_body, build_pr_body
    s = _summary(changes="매트릭스로 갱신", why_we_need_this="선행 고정", test="make ci")
    issue = build_issue_body(plan_name="p", unit=_unit(), summary=s)
    pr = build_pr_body(issue_num=9, plan_name="p", unit=_unit(), summary=s)
    for v in s.texts.values():
        assert v in issue and v in pr


def test_issue_body_demotes_headings_in_injected_prose():
    """A plan unit's own `## PR <n>` heading must not become a sibling of the
    skeleton's sections."""
    from reasona.gh_pr import build_issue_body
    body = build_issue_body(plan_name="p", unit=_unit(), summary=None)
    lines = body.splitlines()
    assert [l for l in lines if l.startswith("## ")] == ["## Why we need this", "## Changes", "## Test"]


def test_issue_body_fallback_cites_no_plan_or_unit_number():
    """An issue body carries no plan reference: the plan's `## PR 2` heading
    and the old `Implements PR 2 of plan` line are gone, the unit title stays."""
    from reasona.gh_pr import build_issue_body
    body = build_issue_body(plan_name="49-plan-compile-scaling-plan", unit=_unit(), summary=None)
    assert "PR 2" not in body
    assert "49-plan-compile-scaling" not in body
    assert "rayon 워크스페이스 의존성을 추가" in body
    assert "- x" in body and "[ ]" not in body


# --- validate_issue_meta (I1-I2) / repair_issue --------------------------------

@pytest.mark.parametrize("title, plain_ok, conventional_ok", [
    ("Handle tabs in the parser", True, False),
    ("파서의 탭 처리", True, False),
    ("feat: handle tabs", False, True),
    ("handle tabs", False, False),
    ("Handle tabs\nin the parser", False, False),
])
def test_the_title_shape_check_follows_the_title_style(title, plain_ok, conventional_ok):
    body, issue_body = _valid_body(), _valid_issue_body()
    pr_plain = gh_pr.validate_pr_meta(title=title, body=body, issue_num=1, title_style=PLAIN)
    assert ("P2" not in pr_plain) is plain_ok
    assert ("P2" not in gh_pr.validate_pr_meta(title=title, body=body, issue_num=1)) is conventional_ok
    issue_plain = gh_pr.validate_issue_meta(title=title, body=issue_body, title_style=PLAIN)
    assert ("I1" not in issue_plain) is plain_ok
    assert ("I1" not in gh_pr.validate_issue_meta(title=title, body=issue_body)) is conventional_ok


def test_describe_pr_meta_names_the_title_style():
    assert "`<type>: <subject>`" in gh_pr.describe_pr_meta(["P2"])
    plain = gh_pr.describe_pr_meta(["P2"], title_style=PLAIN)
    assert "`<type>: <subject>`" not in plain and "no type prefix" in plain


def test_validate_issue_meta_clean_body():
    from reasona.gh_pr import build_issue_body
    body = build_issue_body(plan_name="p", unit=_unit(), summary=None)
    assert gh_pr.validate_issue_meta(title="feat: x", body=body) == []


def test_validate_issue_meta_i1_collapses_every_title_shape_rule_into_one_code():
    """I1 reuses P1-P3+P10's own regexes, collapsed into one code -- any one
    of a `#N` prefix, a non-conventional-commit type, a multi-line title, a
    trailing period, or an oversized title must all surface as `I1`, never
    a title-specific code of their own."""
    for bad_title in (
        "#42 feat: x", "not-conventional", "feat: x\n(second line)", "feat: x.",
        "feat: " + " ".join(f"word{i}" for i in range(30)),
    ):
        assert gh_pr.validate_issue_meta(title=bad_title, body=_valid_issue_body()) == ["I1"]


@pytest.mark.parametrize("heading", ["Why we need this", "Changes", "Test"])
def test_validate_issue_meta_flags_each_missing_default_heading(heading):
    body = _valid_issue_body().replace(f"## {heading}\n", "")
    assert gh_pr.validate_issue_meta(title="feat: x", body=body) == ["I2"]


def test_validate_issue_meta_flags_reordered_headings():
    body = "## Changes\nc\n\n## Why we need this\nb\n\n## Test\nt\n"
    assert gh_pr.validate_issue_meta(title="feat: x", body=body) == ["I2"]


def test_validate_issue_meta_all_missing():
    assert gh_pr.validate_issue_meta(title="feat: x", body="nothing here") == ["I2"]


def test_repair_issue_pushes_the_corrected_title_and_body(tmp_path, monkeypatch):
    calls = []
    clean_body = "## Why we need this\nx\n\n## Changes\ny\n\n## Test\nz\n"

    def _fake_run(cmd, workdir, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "edit"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", clean_body), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, reason = gh_pr.repair_issue(tmp_path, issue_num=42, title="feat: x", body=clean_body)
    assert ok, reason
    assert calls[0][:3] == ["gh", "issue", "edit"]
    assert "42" in calls[0]
    assert "--title" in calls[0]


def test_repair_issue_reports_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "gh: not authenticated"))
    ok, reason = gh_pr.repair_issue(
        tmp_path, issue_num=42, title="feat: x", body="## Why we need this\nx\n\n## Changes\ny\n\n## Test\nz\n",
    )
    assert not ok
    assert "not authenticated" in reason


def test_issue_and_pr_carry_the_same_title(tmp_path, monkeypatch):
    """One change gets one title."""
    _stub_shell(monkeypatch)
    seen = {}
    real_create_issue = gh_pr.create_issue

    def _create_issue(workdir, *, title, body):
        seen["issue"] = title
        return real_create_issue(workdir, title=title, body=body)

    def _create_pr(workdir, *, title, **kw):
        seen["pr"] = title
        return "https://github.com/o/r/pull/7", "PR created"

    monkeypatch.setattr(gh_pr, "create_issue", _create_issue)
    monkeypatch.setattr(final_phase, "create_pr", _create_pr)

    assert gh_pr.run_gh_pr(workdir=tmp_path, stage_name="pr-1", unit=UNIT, plan_name=None).passed
    assert seen["issue"] == seen["pr"] == "feat: add subtract()"


_EM_DASH_REFERENCE = "plan `myplan` — PR 1"  # another PR tool's em-dash form


def test_body_reference_matches_a_sibling_tools_em_dash_line():
    """Another PR tool used on the same repositories writes this identity
    line with an em dash for the same plans. Read
    byte-exactly, that line was not a reference at all."""
    body = f"## Plan reference\n\n{_EM_DASH_REFERENCE}"
    assert gh_pr.body_has_reference(body, gh_pr.plan_unit_reference("myplan", "1"))
    assert gh_pr.body_has_any_reference(body)
    assert gh_pr.body_has_reference_for_index(body, "1")


def test_an_em_dash_reference_for_a_different_unit_is_still_rejected():
    """Folding the dash must not fold the identity: a sibling tool's PR for
    ANOTHER unit is exactly what this check exists to catch."""
    body = "## Plan reference\n\nplan `myplan` — PR 2"
    assert not gh_pr.body_has_reference(body, gh_pr.plan_unit_reference("myplan", "1"))
    assert not gh_pr.body_has_reference_for_index(body, "1")
    assert gh_pr.body_has_any_reference(body)  # a reference, just not this unit's


def test_the_reference_reader_accepts_every_dash_form_either_project_writes():
    """A single `-` is safe because the backticks delimit the plan name: a
    name full of hyphens (`51-1-audit`) cannot be split by one."""
    reference = gh_pr.plan_unit_reference("51-1-audit", "1")
    for dash in ("--", "—", "–", "-"):
        body = f"## Plan reference\n\nplan `51-1-audit` {dash} PR 1"
        assert gh_pr.body_has_reference(body, reference), dash
        assert gh_pr.body_has_reference_for_index(body, "1"), dash


def test_the_reference_reader_folds_keyword_case_and_spacing_but_not_the_name():
    """`plan`/`PR` are bare words a model varies the case of. The plan name
    is an identifier from a file stem -- folding it buys nothing and risks
    collapsing two plans that differ only in case."""
    reference = gh_pr.plan_unit_reference("myplan", "1")
    assert gh_pr.body_has_reference("PLAN  `myplan`  --  pr  1", reference)
    assert not gh_pr.body_has_reference("plan `MyPlan` -- PR 1", reference)


def test_a_hyphenated_plan_name_is_never_split_by_the_separator_match():
    reference = gh_pr.plan_unit_reference("51-1-audit-record-provider", "2")
    assert gh_pr.body_has_reference("plan `51-1-audit-record-provider` — PR 2", reference)
    assert not gh_pr.body_has_reference("plan `51-1-audit-record-provider` — PR 3", reference)


def test_a_case_only_plan_name_difference_does_not_disqualify_the_title_fallback():
    """"Not the same identity" and "somebody else's identity" are different
    claims, and only the second justifies refusing the fallback. Treating a
    case-only difference as the second disqualifies a correct PR -- no
    match, unit reads un-shipped, already-merged unit developed again."""
    reference = gh_pr.plan_unit_reference("myplan", "1")
    none_reference = gh_pr.plan_unit_reference("none", "1")
    body = "## Plan reference\n\nplan `MyPlan` -- PR 1"

    assert not gh_pr.body_has_reference(body, reference)  # still not an exact match
    assert not gh_pr.body_names_a_different_unit(body, reference, none_reference)


def test_a_reference_for_another_unit_still_disqualifies_the_fallback():
    reference = gh_pr.plan_unit_reference("myplan", "1")
    none_reference = gh_pr.plan_unit_reference("none", "1")
    for other in ("plan `myplan` -- PR 2", "plan `otherplan` -- PR 1"):
        body = f"## Plan reference\n\n{other}"
        assert gh_pr.body_names_a_different_unit(body, reference, none_reference), other


def test_a_referenceless_body_names_no_other_unit():
    reference = gh_pr.plan_unit_reference("myplan", "1")
    assert not gh_pr.body_names_a_different_unit("## Summary\n\nno reference here", reference)


def test_find_duplicate_pr_still_finds_a_pr_whose_plan_name_differs_only_in_case(
    tmp_path, monkeypatch,
):
    """End to end: the exposure this closes is a duplicate PR, not a
    mis-parse."""
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": "## Plan reference\n\nplan `MyPlan` -- PR 1"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(
        tmp_path, title="feat: shared title", plan_name="myplan", unit_index="1",
    )
    assert (num, url) == (9, "https://gh/pr/9")


def test_a_case_only_index_difference_does_not_disqualify_the_index_fallback():
    """Not folding an identifier is not the same as having no ambiguity
    about it. BECAUSE the index is compared exactly, `PR iv` fails to match
    unit `IV` -- and a shape-only disqualifier then reads that failure as
    evidence of a different unit."""
    body = "## Plan reference\n\nplan `myplan` -- PR iv"
    assert not gh_pr.body_has_reference_for_index(body, "IV")   # still no claim
    assert not gh_pr.body_names_a_different_index(body, "IV")   # and no refusal


def test_a_different_index_still_disqualifies_the_index_fallback():
    body = "## Plan reference\n\nplan `myplan` -- PR 2"
    assert gh_pr.body_names_a_different_index(body, "1")


def test_find_duplicate_pr_by_index_survives_a_case_only_index_difference(tmp_path, monkeypatch):
    monkeypatch.setattr(
        gh_pr._shell, "run",
        lambda cmd, workdir, **kw: (0, json.dumps([
            {"number": 9, "title": "feat: shared title", "url": "https://gh/pr/9",
             "body": "## Plan reference\n\nplan `myplan` -- PR iv"},
        ]), ""),
    )
    num, url = gh_pr.find_duplicate_pr(tmp_path, title="feat: shared title", unit_index="IV")
    assert (num, url) == (9, "https://gh/pr/9")


# --- find_duplicate_issue -------------------------------------------------------

def _issue_list_stub(monkeypatch, items, *, rc=0):
    seen = {}

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] == ["gh", "issue", "list"]:
            seen["cmd"] = cmd
            return rc, json.dumps(items), ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    return seen


def test_find_duplicate_issue_matches_an_exact_open_title(tmp_path, monkeypatch):
    _issue_list_stub(monkeypatch, [
        {"number": 1390, "title": "docs: audit content retention PRD author",
         "url": "https://github.com/o/r/issues/1390"},
    ])
    num, url = gh_pr.find_duplicate_issue(tmp_path, title="docs: audit content retention PRD author")
    assert (num, url) == (1390, "https://github.com/o/r/issues/1390")


def test_find_duplicate_issue_matches_an_untruncated_title_by_prefix(tmp_path, monkeypatch):
    """Same reason `find_duplicate_pr()` accepts a prefix: an issue opened
    before this subject grew past the width limit still carries the full
    text on GitHub, which is always a prefix of what this run now builds."""
    _issue_list_stub(monkeypatch, [
        {"number": 7, "title": "docs: a subject that was longer once upon a time",
         "url": "https://github.com/o/r/issues/7"},
    ])
    num, _ = gh_pr.find_duplicate_issue(tmp_path, title="docs: a subject that was longer")
    assert num == 7


def test_find_duplicate_issue_ignores_an_unrelated_open_issue(tmp_path, monkeypatch):
    """The negative case: a search that returns something must not be read
    as a match just because it returned rows."""
    _issue_list_stub(monkeypatch, [
        {"number": 9, "title": "feat: something else entirely", "url": "u"},
    ])
    assert gh_pr.find_duplicate_issue(tmp_path, title="docs: audit content retention") == (None, None)


def test_find_duplicate_issue_refuses_to_adopt_under_a_truncated_title(tmp_path, monkeypatch):
    """An issue body carries no reference line to disambiguate with
    (`build_issue_body()` writes one only in its no-summary fallback), so
    the title is the whole identity -- and a truncated title is shared by
    every unit whose subject differs only past the width limit. Adopting
    one would have this unit's PR close a DIFFERENT unit's issue."""
    _issue_list_stub(monkeypatch, [{"number": 5, "title": "feat: shared prefix", "url": "u"}])
    assert gh_pr.find_duplicate_issue(
        tmp_path, title="feat: shared prefix", identity=gh_pr.TitleIdentity.TRUNCATED,
    ) == (None, None)


def test_find_duplicate_issue_searches_only_open_issues(tmp_path, monkeypatch):
    """A closed issue is not something to adopt -- it is the state
    `--restart` exists to move past."""
    seen = _issue_list_stub(monkeypatch, [])
    gh_pr.find_duplicate_issue(tmp_path, title="docs: x")
    assert "--state" in seen["cmd"] and seen["cmd"][seen["cmd"].index("--state") + 1] == "open"


def test_find_duplicate_issue_treats_a_failed_search_as_no_match(tmp_path, monkeypatch):
    """Fail toward creating: a second issue is untidy, and silently
    skipping issue creation because `gh` was unreachable is worse."""
    _issue_list_stub(monkeypatch, [], rc=1)
    assert gh_pr.find_duplicate_issue(tmp_path, title="docs: x") == (None, None)


# --- close_pr ----------------------------------------------------------------

def test_close_pr_closes_and_deletes_the_branch(tmp_path, monkeypatch):
    seen = {}

    def _fake_run(cmd, workdir, **kw):
        seen["cmd"] = cmd
        return 0, "", ""

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    ok, detail = gh_pr.close_pr(tmp_path, 42, comment="restarted")
    assert ok
    assert seen["cmd"][:4] == ["gh", "pr", "close", "42"]
    assert "--delete-branch" in seen["cmd"]
    assert seen["cmd"][seen["cmd"].index("--comment") + 1] == "restarted"


def test_close_pr_reports_gh_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(gh_pr._shell, "run", lambda cmd, workdir, **kw: (1, "", "not authenticated"))
    ok, detail = gh_pr.close_pr(tmp_path, 42, comment="restarted")
    assert not ok and "not authenticated" in detail


class _StopAfterSummary(Exception):
    pass


def test_the_pr_summary_dispatch_reads_the_top_level_repo_s_limits(tmp_path, monkeypatch):
    """A unit's own worktree carries no `.reasona/reasona.yml`, so the
    summary dispatch reads `run_plan:` from the top-level repo."""
    from reasona.agent import dispatch as agent_dispatch
    from tests.conftest import write_result_log

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    repo = tmp_path / "repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yml").write_text("run_plan:\n  review_dispatch_timeout_s: 4000\n")
    seen = {}

    def fake(*, role, log_path, limits=None, **_):
        seen[role] = limits
        write_result_log(log_path, "TITLE: x\n")
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    def stop(_summary, _style):
        raise _StopAfterSummary

    monkeypatch.setattr(agent_dispatch, "run_role", fake)
    monkeypatch.setattr(gh_pr, "find_duplicate_pr", lambda *a, **k: (None, None))
    monkeypatch.setattr(gh_pr, "_title_from_summary", stop)

    with pytest.raises(_StopAfterSummary):
        gh_pr.run_gh_pr(
            workdir=worktree, repo_workdir=repo, stage_name="pr-1", unit=UNIT,
            plan_name=None, resolved=_RESOLVED, rundir=tmp_path / "r",
        )

    assert seen["backend"]["review_dispatch_timeout_s"] == 4000


# --- the repository's own PR and issue templates (pr_template) ------------------


KOREAN = pr_template.with_reference(pr_template.parse(KOREAN_PR_TEMPLATE))


def _headings(body: str) -> list[str]:
    return [line[3:] for line in body.splitlines() if line.startswith("## ")]


def _summary(title=None, **texts):
    """A `PrSummary` keyed the way `generate_pr_summary()` keys one: by
    each section's heading, case-folded."""
    return gh_pr.PrSummary(title=title, texts={k.replace("_", " "): v for k, v in texts.items()})


def test_build_pr_body_follows_a_korean_commented_template():
    body = gh_pr.build_pr_body(issue_num=7, plan_name="myplan", unit=UNIT, template=KOREAN)

    assert _headings(body) == list(KOREAN_HEADINGS)
    assert "<!--" not in body and "-->" not in body
    assert "양성·음성 시험을 함께 추가하거나 갱신하였다" not in body
    assert "[ ]" not in body and "[x]" not in body
    assert body.rstrip().splitlines()[-1] == "Closes #7"
    assert body.count("Closes") == 1
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=7, template=KOREAN) == []


def test_build_pr_body_without_a_template_is_the_four_fixed_sections():
    body = gh_pr.build_pr_body(issue_num=None, plan_name="myplan", unit=UNIT)
    assert _headings(body) == ["Changes", "Why we need this", "Test", "Plan reference"]
    assert body.startswith("## Changes\n\n")
    assert "Implements add subtract()." in body
    assert body.rstrip().endswith(gh_pr.plan_unit_reference("myplan", "1"))


def test_build_pr_body_appends_the_plan_reference_to_a_template_without_one():
    template = pr_template.with_reference(pr_template.parse("## Summary\n\n## Risk\n\n## Rollout\n"))
    summary = _summary(summary="- parser bound check", risk="low", rollout="none needed")
    body = gh_pr.build_pr_body(issue_num=3, plan_name="myplan", unit=UNIT, summary=summary, template=template)

    assert _headings(body) == ["Summary", "Risk", "Rollout", "Plan reference"]
    lines = body.rstrip().splitlines()
    assert lines[-1] == "Closes #3"
    assert gh_pr.plan_unit_reference("myplan", "1") in lines
    assert gh_pr.body_has_reference(body, gh_pr.plan_unit_reference("myplan", "1"))


def test_build_pr_body_falls_back_section_by_section():
    """A section the model left out falls back alone: the change description
    for the first section, the gates for `Test`, `(none)` for a section only
    the template names."""
    summary = _summary(why_we_need_this="the bound was off by one")
    body = gh_pr.build_pr_body(issue_num=None, plan_name="myplan", unit=UNIT, summary=summary, template=KOREAN)

    sections = {h: t for h, t in zip(_headings(body), re.split(r"(?m)^## .*\n", body)[1:])}
    assert "implement it" in sections["Changes"]
    assert sections["Why we need this"].strip() == "the bound was off by one"
    assert "Verified by this pipeline" in sections["Test"] and "make check" not in sections["Test"]
    assert sections["Checklist"].strip() == pr_template.EMPTY_TEXT


def test_scrub_pr_body_drops_task_list_boxes_outside_the_plan_reference():
    """A dev-written body is held to the rule `build_pr_body()` follows: no
    task-list box, ticked or not."""
    body = (
        "## Test\n\n- [x] `make ci` passed\n- ran [ ] nothing else\n\n"
        "## Checklist\n\n- [ ] titles checked\n\n## Plan reference\n\nplan `p` -- PR 1\n"
    )
    assert gh_pr.scrub_pr_body(body, "p") == (
        "## Test\n\n- `make ci` passed\n- ran [ ] nothing else\n\n"
        "## Checklist\n\n- titles checked\n\n## Plan reference\n\nplan `p` -- PR 1\n"
    )


def test_validate_pr_meta_checks_the_template_headings_in_order():
    body = gh_pr.build_pr_body(issue_num=None, plan_name="myplan", unit=UNIT, template=KOREAN)
    assert gh_pr.validate_pr_meta(title="feat: x", body=body, issue_num=None, template=KOREAN) == []

    missing = body.replace("## Checklist\n", "")
    assert gh_pr.validate_pr_meta(title="feat: x", body=missing, issue_num=None, template=KOREAN) == ["P5"]

    reordered = body.replace("## Test\n", "## TMP\n").replace("## Changes\n", "## Test\n").replace("## TMP\n", "## Changes\n")
    assert gh_pr.validate_pr_meta(title="feat: x", body=reordered, issue_num=None, template=KOREAN) == ["P5"]

    # The default body lacks the template's `## Checklist`.
    default_body = gh_pr.build_pr_body(issue_num=None, plan_name="myplan", unit=UNIT)
    assert gh_pr.validate_pr_meta(title="feat: x", body=default_body, issue_num=None, template=KOREAN) == ["P5"]


def test_validate_pr_meta_reads_no_heading_inside_a_line():
    body = gh_pr.build_pr_body(issue_num=None, plan_name="myplan", unit=UNIT, template=KOREAN)
    inline = body.replace("## Checklist\n", "see `## Checklist` below\n")
    assert gh_pr.validate_pr_meta(title="feat: x", body=inline, issue_num=None, template=KOREAN) == ["P5"]


def test_describe_pr_meta_names_the_template_headings():
    said = gh_pr.describe_pr_meta(["P5"], template=KOREAN)
    assert said.index("`## Changes`") < said.index("`## Plan reference`") < said.index("`## Checklist`")
    assert "P5" not in said


def test_pr_summary_prompt_carries_the_template_sections_and_the_language():
    sections = gh_pr._summary_sections(KOREAN, None)
    prompt = gh_pr._pr_summary_prompt(
        unit=UNIT, plan_name="p", cc_types=frozenset({"feat", "fix"}), sections=sections, language="Korean",
    )
    assert [s.heading for s in sections] == ["Changes", "Why we need this", "Test", "Checklist"]
    for i, heading in enumerate(["Changes", "Why we need this", "Test", "Checklist"], 1):
        assert f"SECTION {i} -- `## {heading}`" in prompt
    assert "-- `## Plan reference`" not in prompt
    assert "무엇을 변경하였는가" in prompt
    assert "- [ ] `make check` 통과" in prompt
    assert "<!--" not in prompt
    assert "in this language: Korean" in prompt


def test_pr_summary_prompt_asks_for_the_title_style():
    sections = gh_pr._summary_sections(pr_template.DEFAULT_PR, None)
    conventional = gh_pr._pr_summary_prompt(
        unit=UNIT, plan_name="p", cc_types=frozenset({"feat", "fix"}), sections=sections, language="en",
    )
    plain = gh_pr._pr_summary_prompt(
        unit=UNIT, plan_name="p", cc_types=frozenset({"feat", "fix"}), sections=sections, language="en",
        title_style=PLAIN,
    )
    assert "Conventional Commits" in conventional and "Keep the `type:` prefix" in conventional
    assert "Conventional Commits" not in plain and "`type:`" not in plain
    assert "no type prefix" in plain and "imperative" in plain


def test_pr_summary_prompt_names_each_issue_only_section_once():
    issue = pr_template.parse(FEATURE_TEMPLATE.split("---\n", 2)[2] + "\n## Changes\n")
    sections = gh_pr._summary_sections(pr_template.DEFAULT_PR, issue)
    assert [s.heading for s in sections] == ["Changes", "Why we need this", "Test", "Background", "Proposal"]


def test_parse_pr_summary_reads_numbered_section_blocks():
    keys = ["changes", "why we need this", "test"]
    text = (
        "Here it is.\nTITLE: fix: correct the bound\n"
        "=== SECTION 2 ===\nbecause\n=== SECTION 1 ===\n- bound check\n"
        "=== SECTION 3 ===\nran pytest\n=== END SECTIONS ===\ntrailing prose"
    )
    summary = gh_pr._parse_pr_summary(text, keys)
    assert summary == gh_pr.PrSummary(
        title="fix: correct the bound",
        texts={"changes": "- bound check", "why we need this": "because", "test": "ran pytest"},
    )


def test_parse_pr_summary_leaves_out_an_empty_or_unknown_section():
    keys = ["changes", "test"]
    text = "=== SECTION 1 ===\n- x\n=== SECTION 2 ===\n\n=== SECTION 9 ===\nstray\n"
    summary = gh_pr._parse_pr_summary(text, keys)
    assert summary == gh_pr.PrSummary(title=None, texts={"changes": "- x"})


def test_parse_pr_summary_none_without_any_section_block():
    assert gh_pr._parse_pr_summary("TITLE: feat: x\nCHANGES: y", ["changes"]) is None
    assert gh_pr._parse_pr_summary("just some random output", ["changes"]) is None


def test_generate_pr_summary_hands_the_language_and_template_to_the_prompt(tmp_path):
    prompts = []

    def fake_run_role_fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        prompts.append(prompt)
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("=== SECTION 1 ===\n- 경계 검사 추가\n=== SECTION 5 ===\nn/a", encoding="utf-8")
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    summary = gh_pr.generate_pr_summary(
        workdir=tmp_path, unit=UNIT, plan_name="myplan", model=_RESOLVED["dev"],
        rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
        template=KOREAN, language="ko",
    )
    assert "in this language: ko" in prompts[0]
    assert "`## Checklist`" in prompts[0]
    assert summary.texts == {"changes": "- 경계 검사 추가"}


def test_build_issue_body_follows_an_issue_template():
    issue = pr_template.parse(BUG_TEMPLATE.split("---\n", 2)[2])
    summary = _summary(description="the parser read past the end", steps_to_reproduce="1. parse `[]`")
    body = gh_pr.build_issue_body(plan_name="myplan", unit=UNIT, summary=summary, template=issue)

    assert _headings(body) == ["Description", "Steps to Reproduce"]
    assert "<!--" not in body
    assert gh_pr.validate_issue_meta(title="fix: x", body=body, template=issue) == []
    assert gh_pr.validate_issue_meta(title="fix: x", body=body.replace("## Description\n", ""), template=issue) == ["I2"]
    # The default skeleton is not what this template asks for.
    assert gh_pr.validate_issue_meta(title="fix: x", body=_valid_issue_body(), template=issue) == ["I2"]


def _repo_with_templates(root: Path, *, language: str | None = None) -> None:
    (root / ".github" / "ISSUE_TEMPLATE").mkdir(parents=True)
    (root / ".github" / "pull_request_template.md").write_text(KOREAN_PR_TEMPLATE, encoding="utf-8")
    (root / ".github" / "ISSUE_TEMPLATE" / "bug_report.md").write_text(BUG_TEMPLATE, encoding="utf-8")
    (root / ".github" / "ISSUE_TEMPLATE" / "feature_request.md").write_text(FEATURE_TEMPLATE, encoding="utf-8")
    if language:
        (root / ".reasona").mkdir()
        (root / ".reasona" / "reasona.yml").write_text(f"pr:\n  language: {language}\n", encoding="utf-8")


def test_run_gh_pr_writes_the_repository_templates_in_its_language(tmp_path, monkeypatch):
    """The base checkout (`repo_workdir`) holds the templates and the
    setting, not the unit's worktree: the PR body follows the PR template,
    the issue body the issue template a `feat` unit picks, and the summary
    prompt asks for the configured language."""
    repo, worktree = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir(), worktree.mkdir()
    _repo_with_templates(repo, language="ko")
    seen, prompts, issue_bodies = {}, [], []

    def _fake_run(cmd, workdir, **kw):
        if cmd[:3] in (["gh", "pr", "list"], ["gh", "issue", "list"]):
            return 0, "[]", ""
        if cmd[:3] == ["gh", "issue", "create"]:
            issue_bodies.append(cmd[cmd.index("--body") + 1])
            return 0, "https://github.com/o/r/issues/42\n", ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return 0, _view_json("feat: x", issue_bodies[-1]), ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, _view_json("feat: x", seen["body"]), ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "not a git repository"
        if cmd[:3] == ["git", "branch", "-m"]:
            return 0, "", ""
        raise AssertionError(f"unexpected shell call: {cmd}")

    monkeypatch.setattr(gh_pr._shell, "run", _fake_run)
    monkeypatch.setattr(
        final_phase, "create_pr",
        lambda workdir, *, title, body, head, base, known_pr_url: seen.update(body=body)
        or ("https://github.com/o/r/pull/7", "PR created"),
    )

    def fake_run_role_fn(*, workdir, role, prompt, model, rundir, cycle, label=None, **_):
        prompts.append(prompt)
        out = rundir / "pr_body-c1.raw.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            "TITLE: feat: 뺄셈 함수 추가\n=== SECTION 1 ===\n- `subtract()` 추가\n"
            "=== SECTION 5 ===\n두 수의 차이가 필요하다\n=== END SECTIONS ===",
            encoding="utf-8",
        )
        return RoleRunResult(
            role=label or role, cycle=cycle,
            review_result=ReviewResult(role_status=RoleStatus.COMPLETE), raw_output_path=out,
        )

    result = gh_pr.run_gh_pr(
        workdir=worktree, repo_workdir=repo, stage_name="pr-1", unit=UNIT, plan_name="myplan",
        resolved=_RESOLVED, rundir=tmp_path / "run", run_role_fn=fake_run_role_fn,
    )

    assert result.passed, result.reason
    assert "in this language: ko" in prompts[0]
    assert "SECTION 5 -- `## Background`" in prompts[0]
    assert _headings(seen["body"]) == list(KOREAN_HEADINGS)
    assert seen["body"].rstrip().splitlines()[-1] == "Closes #42"
    assert "make check" in prompts[0] and "make check" not in seen["body"]
    assert _headings(issue_bodies[0]) == ["Background", "Proposal"]
    assert "두 수의 차이가 필요하다" in issue_bodies[0]
    assert result.title == "feat: 뺄셈 함수 추가"
    assert result.body_lines == ["- `subtract()` 추가"]
