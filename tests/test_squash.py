import pytest

from reasona.config_file import TitleStyle
from reasona.squash import SquashMessage, build, classify, guard, scrub


def test_clean_title_passes():
    msg = build("feat", "add JWT rotation", ["body line one"])
    assert msg.title == "feat: add JWT rotation"
    assert classify(guard(msg)) == "PASS"


def test_a_plain_title_is_the_subject_alone():
    msg = build("feat", "Add JWT rotation", ["body line one"], style=TitleStyle.PLAIN)
    assert msg.title == "Add JWT rotation"
    assert build("feat", "add JWT rotation", [], style=TitleStyle.PLAIN).title == "add JWT rotation"
    assert classify(guard(msg, style=TitleStyle.PLAIN)) == "PASS"
    assert classify(guard(SquashMessage("JWT 회전 추가", ""), style=TitleStyle.PLAIN)) == "PASS"


@pytest.mark.parametrize("title", ["feat: add JWT rotation", "fix(auth): add JWT rotation", "add JWT rotation", ""])
def test_a_plain_title_with_a_type_or_a_lowercase_start_fails_t1(title):
    v = guard(SquashMessage(title, ""), style=TitleStyle.PLAIN)
    assert any(c.startswith("T1") for c in v)


def test_a_conventional_guard_fails_a_plain_title():
    v = guard(SquashMessage("Add JWT rotation", ""))
    assert any(c.startswith("T1") for c in v)


def test_issue_number_prefix_is_title_violation():
    msg = build("feat", "add JWT rotation", [])
    msg.title = "#42 " + msg.title  # simulate a bad title reaching guard directly
    v = guard(msg)
    assert classify(v) == "FAIL"
    assert any(c.startswith("T") for c in v)


def test_co_authored_by_in_body_is_stripped_by_builder():
    # build() actively drops trailer lines. A well-formed message never reaches guard() with a
    # trailer still in it.
    msg = build("fix", "correct off-by-one", ["Co-Authored-By: someone"])
    assert "Co-Authored-By" not in msg.body
    assert classify(guard(msg)) == "PASS"


def test_co_authored_by_reaching_guard_directly_is_title_only():
    # Simulates a trailer that reaches guard() without going through build()
    # (e.g. hand-edited after construction) -- same pattern as
    # test_issue_number_prefix_is_title_violation above.
    msg = build("fix", "correct off-by-one", [])
    msg.body = "Co-Authored-By: someone"
    v = guard(msg)
    assert classify(v) == "TITLE_ONLY"
    assert any(c.startswith("B2") for c in v)


def test_signed_off_by_is_also_forbidden():
    # B2 covers seven trailer forms, not only co-authored-by and generated-by.
    msg = build("fix", "correct off-by-one", [])
    msg.body = "Signed-off-by: someone"
    v = guard(msg)
    assert any(c.startswith("B2") for c in v)


def test_closing_ref_in_body_is_stripped_by_builder():
    msg = build("fix", "correct off-by-one", ["fixes bug, closes #42"])
    assert "#42" not in msg.body
    assert classify(guard(msg)) == "PASS"


def test_long_body_line_is_wrapped_not_dropped():
    long_text = " ".join(f"word{i}" for i in range(40))  # well over 100 codepoints
    msg = build("feat", "add JWT rotation", [long_text])
    assert all(len(line) <= 100 for line in msg.body.splitlines())
    # nothing is silently dropped -- every word survives somewhere in the body
    for i in range(40):
        assert f"word{i}" in msg.body
    assert classify(guard(msg)) == "PASS"


def test_github_closing_ref_suffix_not_added_by_builder():
    msg = build("chore", "cleanup", [])
    assert "#" not in msg.title


def test_headline_fragment_bullet_is_dropped_by_builder():
    """GitHub splits a long commit subject across `messageHeadline` /
    `messageBody`, leaving the tail as a line opening with an ellipsis. It
    describes nothing and must never reach the squash body."""
    msg = build("feat", "add JWT rotation", ["실제 변경 내용", "…get-rayon-pool"])
    assert msg.body.splitlines() == ["- 실제 변경 내용"]
    assert classify(guard(msg)) == "PASS"


def test_human_written_ellipsis_survives():
    """An ellipsis followed by a space is prose, not a split-subject fragment."""
    msg = build("feat", "add JWT rotation", ["… 그리고 이것도 갱신"])
    assert msg.body.splitlines() == ["- … 그리고 이것도 갱신"]
    assert classify(guard(msg)) == "PASS"


def test_headline_fragment_reaching_guard_directly_is_title_only():
    msg = build("feat", "add JWT rotation", [])
    msg.body = "- …get-rayon-pool"
    v = guard(msg)
    assert any(c.startswith("B7") for c in v)
    assert classify(v) == "TITLE_ONLY"


def test_declarative_bullet_is_recorded_not_dropped():
    """B8 reports, and the body still merges -- the builder cannot rewrite a
    verb ending, so title-only would delete an accurate body over grammar."""
    msg = build("feat", "add JWT rotation", ["플랜 49-1 PRD 를 도입한다"])
    v = guard(msg)
    assert any(c.startswith("B8") for c in v)
    assert classify(v) == "PASS_WITH_NOTES"
    assert msg.body.splitlines() == ["- 플랜 49-1 PRD 를 도입한다"]


def test_noun_ending_bullet_passes():
    msg = build("feat", "add JWT rotation", ["§12.7 streaming 정책을 매트릭스로 갱신"])
    assert classify(guard(msg)) == "PASS"


def test_b8_reads_a_wrapped_bullet_as_one():
    """After wrapping, the ending sits on the continuation line."""
    msg = build("feat", "add JWT rotation", ["앞부분이 " + "길어서 " * 25 + "도입한다"])
    assert len(msg.body.splitlines()) > 1
    assert any(c.startswith("B8") for c in guard(msg))


def test_korean_body_wraps_at_display_columns():
    msg = build("feat", "add JWT rotation", ["한" * 90 + " 갱신"])
    import unicodedata
    w = lambda s: sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    assert all(w(line) <= 100 for line in msg.body.splitlines())
    assert classify(guard(msg)) == "PASS"

def test_t3_oversized_title_triggers_fail():
    """T3 fires when the title exceeds _TITLE_WIDTH_LIMIT display columns."""
    from reasona.squash import SquashMessage, display_width, _TITLE_WIDTH_LIMIT
    # >100 columns must be FAIL; covers the >= vs > off-by-one and the
    # deleted-check regression described in the review finding.
    title = "feat: " + "a" * (_TITLE_WIDTH_LIMIT)  # 6 + 100 = 106 > 100
    assert display_width(title) > _TITLE_WIDTH_LIMIT
    msg = SquashMessage(title=title, body="- ok")
    v = guard(msg)
    assert any(c.startswith("T3") for c in v), v
    assert classify(v) == "FAIL"


def test_t3_does_not_fire_at_exactly_limit_with_ascii_and_cjk():
    """Exactly 100 columns must NOT fire T3 -- boundary for both widths."""
    from reasona.squash import SquashMessage, display_width, _TITLE_WIDTH_LIMIT
    # ASCII boundary: "feat: " is 6 columns, so 94 "a" fills exactly 100.
    ascii_title = "feat: " + "a" * 94
    assert display_width(ascii_title) == _TITLE_WIDTH_LIMIT
    v = guard(SquashMessage(title=ascii_title, body="- ok"))
    assert not any(c.startswith("T3") for c in v), v
    # CJK boundary: "feat: " is 6, each "한" is 2 columns -> 47*2=94, same 100.
    cjk_title = "feat: " + "한" * 47
    assert display_width(cjk_title) == _TITLE_WIDTH_LIMIT
    v2 = guard(SquashMessage(title=cjk_title, body="- ok"))
    assert not any(c.startswith("T3") for c in v2), v2
    # Just over with CJK must fire.
    cjk_over = "feat: " + "한" * 48  # 6 + 96 = 102 > 100
    assert display_width(cjk_over) > _TITLE_WIDTH_LIMIT
    v3 = guard(SquashMessage(title=cjk_over, body="- ok"))
    assert any(c.startswith("T3") for c in v3), v3


def test_plan_path_in_body_is_rewritten_to_the_plan_name_by_builder():
    # Another plan's path becomes its name rather than a hole -- deleting it
    # left "see  for detail" behind.
    msg = build("docs", "align plan decisions", ["see docs/plans/02-plan-document-ship.md for detail"])
    assert "docs/plans" not in msg.body
    assert "plan `02-plan-document-ship`" in msg.body
    assert msg.body == "- see plan `02-plan-document-ship` for detail"
    assert classify(guard(msg)) == "PASS"


def test_plan_path_reaching_guard_directly_is_title_only():
    # Simulates a path that reaches guard() without going through build().
    msg = build("docs", "align plan decisions", [])
    msg.body = "- see docs/plans/02-plan-document-ship.md for detail"
    v = guard(msg)
    assert any(c.startswith("B5") for c in v), v
    assert classify(v) == "TITLE_ONLY"


def test_pr_dash_number_bullet_is_dropped_by_builder():
    # A plan-internal unit number is forbidden in a commit message (a repo
    # rule: it belongs to the PR body's `## Plan reference`), and the bullet
    # citing one describes the plan document, not the change.
    msg = build("fix", "correct off-by-one", ["implements PR-1 of the plan", "parser bound check"])
    assert msg.body == "- parser bound check"
    assert classify(guard(msg)) == "PASS"


def test_pr_dash_number_reaching_guard_directly_is_title_only():
    msg = build("fix", "correct off-by-one", [])
    msg.body = "- implements PR-1 of the plan"
    v = guard(msg)
    assert any(c.startswith("B6") for c in v), v
    assert classify(v) == "TITLE_ONLY"


@pytest.mark.parametrize("line", ["plan 66-3 PR 7 `files:` 목록 확장", "§PR 22 `files:` 등재", "PR 23 manifest 갱신"])
def test_pr_space_number_bullet_is_dropped_by_builder(line):
    msg = build("fix", "correct off-by-one", [line, "parser bound check"])
    assert msg.body == "- parser bound check"
    assert classify(guard(msg)) == "PASS"


def test_pr_space_number_reaching_guard_directly_is_title_only():
    msg = build("fix", "correct off-by-one", [])
    msg.body = "- implements PR 1 and §PR 2 of the plan"
    v = guard(msg)
    assert any(c.startswith("B6") for c in v), v
    assert classify(v) == "TITLE_ONLY"


def test_github_pr_number_is_not_a_unit_number():
    msg = build("fix", "correct off-by-one", ["follow-up to PR #2540 parser bound"])
    assert msg.body == "- follow-up to PR #2540 parser bound"
    assert not any(c.startswith("B6") for c in guard(msg))


def test_unit_label_is_stripped_and_its_content_kept():
    # `ship_plan` lists a plan document's units as `PR <n>: <title>`.
    msg = build("docs", "config hash PRD author", ["PR 1: 설정 해시 이름 변경", "Revised: PR 3: 은퇴 주석, PR 5: 감사 입력"])
    assert msg.body == "- 설정 해시 이름 변경\n- Revised: 은퇴 주석, 감사 입력"
    assert classify(guard(msg)) == "PASS"


_OWN_PLAN = "66-3-retired-history-comment-cleanup-plan"


@pytest.mark.parametrize("line", [
    "plan 66-3의 `files:` 목록 보강",
    "Plan 66-3 manifest 확장",
    "66-3 plan 범위 확장",
    "`66-3-retired-history-comment-cleanup-plan` 문서 갱신",
    "66-3-retired-history-comment-cleanup 범위 보강",
    "docs/plans/66-3-retired-history-comment-cleanup-plan.md 갱신",
])
def test_own_plan_name_bullet_is_dropped_by_builder(line):
    msg = build("docs", "retired history cleanup", [line, "주석 정리"], plan_name=_OWN_PLAN)
    assert msg.body == "- 주석 정리"
    assert classify(guard(msg, plan_name=_OWN_PLAN)) == "PASS"


@pytest.mark.parametrize("line", ["plan 48 인용 삭제", "plan 66 결정 반영", "plan 66-30 범위 참조", "plan 166-3 참조"])
def test_another_plan_name_is_kept(line):
    # Another plan named as content -- a citation the change removes -- is
    # not this unit's plan reference.
    msg = build("docs", "retired history cleanup", [line], plan_name=_OWN_PLAN)
    assert msg.body == f"- {line}"
    assert classify(guard(msg, plan_name=_OWN_PLAN)) == "PASS"


def test_own_plan_name_reaching_guard_directly_is_title_only():
    msg = build("docs", "retired history cleanup", [], plan_name=_OWN_PLAN)
    msg.body = "- plan 66-3 manifest 확장"
    v = guard(msg, plan_name=_OWN_PLAN)
    assert any(c.startswith("B5") for c in v), v
    assert classify(v) == "TITLE_ONLY"


def test_unit_number_in_title_fails():
    v = guard(SquashMessage(title="docs: PR 7 범위 정리", body=""))
    assert any(c.startswith("T4") for c in v), v
    assert classify(v) == "FAIL"


def test_own_plan_name_in_title_fails():
    v = guard(SquashMessage(title="docs: plan 66-3 범위 정리", body=""), plan_name=_OWN_PLAN)
    assert any(c.startswith("T4") for c in v), v


@pytest.mark.parametrize("path", [
    "/Users/alice/repo/.reasona/log/x.log",
    "/home/runner/work/repo/src/lib.rs",
    "/private/tmp/claude-501/scratch/out.txt",
    "/private/var/folders/ab/T/x",
    "/var/folders/ab/T/x",
    "~/.reasona/reasona.yml",
])
def test_local_path_in_body_is_masked_by_builder(path):
    msg = build("fix", "correct off-by-one", [f"log read from `{path}` before the fix"])
    assert path not in msg.body
    assert msg.body == "- log read from `<local path>` before the fix"
    assert classify(guard(msg)) == "PASS"


@pytest.mark.parametrize("line", [
    "crates/target-route/src/lib.rs bound check",
    "see https://example.com/home/docs/x for the spec",
    "binary under /usr/local/bin",
])
def test_repository_path_and_url_are_not_local_paths(line):
    msg = build("fix", "correct off-by-one", [line])
    assert msg.body == f"- {line}"
    assert classify(guard(msg)) == "PASS"


def test_local_path_reaching_guard_directly_is_title_only():
    msg = build("fix", "correct off-by-one", [])
    msg.body = "- log read from /Users/alice/x.log"
    v = guard(msg)
    assert any(c.startswith("B9") for c in v), v
    assert classify(v) == "TITLE_ONLY"


def test_local_path_in_title_is_masked_by_builder():
    msg = build("fix", "read /Users/alice/x.log once", [])
    assert msg.title == "fix: read <local path> once"
    assert classify(guard(msg)) == "PASS"


def test_local_path_reaching_title_guard_directly_fails():
    v = guard(SquashMessage(title="fix: read /Users/alice/x.log once", body=""))
    assert any(c.startswith("T4") for c in v), v


def test_lowercase_pr_dash_number_is_left_alone():
    # B6 is case-SENSITIVE: lowercase `pr-<n>` is this pipeline's own branch
    # and log-directory identifier, not the prose spelling B6 forbids.
    msg = build("fix", "correct off-by-one", ["log under .reasona/log/dev/02-plan-document-ship/pr-2/"])
    assert "pr-2" in msg.body
    assert classify(guard(msg)) == "PASS"


def test_lowercase_pr_dash_number_reaching_guard_directly_is_not_b6():
    msg = build("fix", "correct off-by-one", [])
    msg.body = "- branch reasona/02-plan-document-ship/pr-2 for this unit"
    v = guard(msg)
    assert not any(c.startswith("B6") for c in v), v
    assert classify(v) == "PASS"


def test_prose_line_between_bullets_is_title_only():
    msg = SquashMessage(
        title="feat: add JWT rotation",
        body="- first bullet\nthis is a prose line, not a bullet\n- second bullet",
    )
    v = guard(msg)
    assert any(c.startswith("B4") for c in v), v
    assert classify(v) == "TITLE_ONLY"


def test_bullet_continuation_line_does_not_trigger_b4():
    msg = SquashMessage(
        title="feat: add JWT rotation",
        body="- first bullet\n  continuation of the first bullet\n- second bullet",
    )
    v = guard(msg)
    assert not any(c.startswith("B4") for c in v), v
    assert classify(v) == "PASS"


def test_indented_line_with_no_preceding_bullet_is_prose_not_continuation():
    # A continuation is only exempt while it follows a bullet already seen
    # (mirrors `_logical_bullets()`'s own `out`-gated rule) -- an indented
    # line at the very start of the body has no bullet to continue.
    msg = SquashMessage(title="feat: add JWT rotation", body="  looks like a continuation but isn't one")
    v = guard(msg)
    assert any(c.startswith("B4") for c in v), v
    assert classify(v) == "TITLE_ONLY"


def test_bullets_only_body_passes():
    msg = build("feat", "add JWT rotation", ["first change", "second change"])
    assert classify(guard(msg)) == "PASS"


def test_scrub_drops_a_citing_bullet_with_its_continuation():
    text = "- `files:` 확장 for plan 66-3\n  of this unit\n- parser bound check\n  for empty input"
    assert scrub(text, _OWN_PLAN) == "- parser bound check\n  for empty input"


def test_scrub_keeps_prose_and_removes_only_the_reference():
    text = "### PR 7: 설정 해시 이름\nThis unit depends on PR 3 for the parser."
    assert scrub(text, _OWN_PLAN) == "### 설정 해시 이름\nThis unit depends on for the parser."


def test_scrub_masks_local_paths():
    assert scrub("- read /Users/alice/x.log once") == "- read <local path> once"


def test_scrub_leaves_clean_text_unchanged():
    text = "- parser bound check\n\nplan 48 인용 삭제, see PR #2540"
    assert scrub(text, _OWN_PLAN) == text


def test_a_one_word_plan_name_is_not_matched_in_prose():
    msg = build("docs", "sample plan title", ["plan wording in the guide"], plan_name="plan")
    assert msg.body == "- plan wording in the guide"
    assert classify(guard(msg, plan_name="plan")) == "PASS"
