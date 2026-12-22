from reasona import gh_pr, plan_doc_body, pr_template
from reasona.plan_doc import PlanDocContext, PlanDocUnit
from reasona.plan_doc_body import WHY_MAX_CHARS, build
from tests.test_pr_template import FEATURE_TEMPLATE, KOREAN_HEADINGS, KOREAN_PR_TEMPLATE


def _context(
    *,
    subject: str = "Sample plan title PRD author",
    background: str = "Some background prose. It has two sentences.",
    units: list[PlanDocUnit] | None = None,
    undecided: int = 0,
    undecided_keys: list[str] | None = None,
    lint_tool: str | None = "markdownlint-cli2",
) -> PlanDocContext:
    units = units or [
        PlanDocUnit(index="1", title="Add a feature", depends_on=[]),
        PlanDocUnit(index="2", title="Add another feature", depends_on=["1"]),
    ]
    return PlanDocContext(
        h1=subject,
        subject=subject,
        background=background,
        units=units,
        open_decision_total=undecided,
        open_decision_undecided=undecided,
        open_decision_undecided_keys=undecided_keys or [],
        lint_tool=lint_tool,
    )


def test_issue_title_identical_to_pr_title():
    body = build(_context(), issue_num=42)
    assert body.issue_title == body.pr_title


def test_the_titles_follow_the_title_style():
    from reasona.config_file import TitleStyle

    plain = build(_context(subject="sample plan title"), issue_num=42, title_style=TitleStyle.PLAIN)
    assert plain.pr_title == plain.issue_title == "Sample plan title"
    assert gh_pr.validate_pr_meta(
        title=plain.pr_title, body=plain.pr_body, issue_num=42, title_style=TitleStyle.PLAIN,
    ) == []
    assert build(_context(subject="sample plan title"), issue_num=42).pr_title == "docs: sample plan title"


def test_output_passes_validate_pr_meta_with_zero_violations():
    body = build(_context(), issue_num=42)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []


def test_output_passes_validate_issue_meta_with_zero_violations():
    body = build(_context(), issue_num=42)
    assert gh_pr.validate_issue_meta(title=body.issue_title, body=body.issue_body) == []


def test_pr_body_carries_plan_reference_none():
    body = build(_context(), issue_num=1)
    assert "## Plan reference\n\nnone" in body.pr_body


def test_closes_n_matches_issue_number():
    body = build(_context(), issue_num=77)
    assert body.pr_body.strip().endswith("Closes #77")


def test_without_an_issue_the_pr_body_closes_nothing():
    body = build(_context(), issue_num=None)
    assert "closes" not in body.pr_body.lower()
    assert body.pr_body.rstrip().endswith("## Plan reference\n\nnone")
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=None) == []


def test_issue_body_carries_all_three_sections_in_order():
    body = build(_context(), issue_num=1)
    headings = [line[3:] for line in body.issue_body.splitlines() if line.startswith("## ")]
    assert headings == list(pr_template.DEFAULT_ISSUE.headings())


def test_the_bodies_follow_the_repository_templates():
    """A repository PR template with a section the plan document has no text
    for, and an issue template named unlike the default sections."""
    template = pr_template.with_reference(pr_template.parse(KOREAN_PR_TEMPLATE))
    issue_template = pr_template.parse(FEATURE_TEMPLATE.split("---\n", 2)[2])
    body = build(_context(), issue_num=12, template=template, issue_template=issue_template)

    headings = [line[3:] for line in body.pr_body.splitlines() if line.startswith("## ")]
    assert headings == list(KOREAN_HEADINGS)
    assert "<!--" not in body.pr_body
    assert "PR 제목이 Conventional Commits 형식이다" not in body.pr_body
    assert "## Checklist\n\n(none)" in body.pr_body
    assert body.pr_body.rstrip().splitlines()[-1] == "Closes #12"
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=12, template=template) == []

    assert gh_pr.validate_issue_meta(title=body.issue_title, body=body.issue_body, template=issue_template) == []
    assert "- Add a feature" in body.issue_body.split("## Proposal", 1)[0]


def test_changes_lists_units_in_manifest_index_order():
    body = build(_context(), issue_num=1)
    idx_1 = body.pr_body.index("- Add a feature")
    idx_2 = body.pr_body.index("- Add another feature")
    assert "PR 1" not in body.pr_body
    assert idx_1 < idx_2


def test_undecided_count_and_keys_appear_when_present():
    ctx = _context(undecided=2, undecided_keys=["foo", "bar"])
    body = build(ctx, issue_num=1)
    assert "2 open decision(s)" in body.pr_body
    assert "`foo`" in body.pr_body
    assert "`bar`" in body.pr_body


def test_undecided_key_with_closing_keyword_does_not_break_p4():
    """A key drawn straight from a `[key: ...]` tag can carry any text, a
    `closes #12` included -- unneutralized, that would be the FIRST closing
    reference `validate_pr_meta()`'s P4 finds, tripping it even though the
    real `Closes #77` line is still last."""
    ctx = _context(undecided=1, undecided_keys=["closes #12"])
    body = build(ctx, issue_num=77)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=77) == []
    assert "closes `#12`" in body.pr_body


def test_undecided_key_with_a_stray_backtick_is_escaped_not_leaked():
    """`_format_key()`'s old guard was `if "`" in neutralized`, true both for
    a neutralized reference's own balanced pair AND for a lone backtick the
    author's key text happened to carry -- the latter got returned unwrapped,
    putting an unbalanced backtick straight into the `## Changes` sentence.
    An odd backtick count now escapes to a double-backtick span instead."""
    ctx = _context(undecided=1, undecided_keys=["a`b"])
    body = build(ctx, issue_num=1)
    assert "``a`b``" in body.pr_body


def test_undecided_sentence_absent_when_none():
    ctx = _context(undecided=0, undecided_keys=[])
    body = build(ctx, issue_num=1)
    assert "open decision(s)" not in body.pr_body


def test_undecided_count_uses_the_count_field_not_the_key_list_length():
    """`open_decision_undecided` is the field that means the count -- an
    undecided entry with no `[key: ...]` tag leaves the key list short of
    it, and the sentence must still report the real count (and still
    appear) rather than reading `len(open_decision_undecided_keys)`."""
    ctx = _context(undecided=2, undecided_keys=["foo"])
    body = build(ctx, issue_num=1)
    assert "2 open decision(s)" in body.pr_body


def test_shorten_loses_exactly_last_sentence_one_char_over_bound():
    first_sentence = "A" * (WHY_MAX_CHARS - 10) + "."
    last_sentence = "B" * 8 + "."
    text = f"{first_sentence} {last_sentence}"
    assert len(text) == WHY_MAX_CHARS + 1

    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert shortened == first_sentence
    assert len(shortened) <= WHY_MAX_CHARS


def test_shorten_passes_text_exactly_at_bound_unchanged():
    text = "x" * WHY_MAX_CHARS
    assert plan_doc_body._shorten(text, WHY_MAX_CHARS) == text


def test_shorten_closes_a_fence_left_open_in_text_under_the_bound():
    """The early return for text already within `WHY_MAX_CHARS` used to skip
    `_balance_within()` entirely, so a Background short enough to need no
    shortening at all could still open a fence and never close it, swallowing
    every section GitHub renders after it into one literal code block."""
    text = "```\n" + "A" * 20
    assert len(text) <= WHY_MAX_CHARS

    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert shortened.count("```") == 2
    assert shortened == f"{text}\n```"


def test_shorten_cuts_a_single_overlong_sentence_at_a_word_boundary():
    text = "word " * (WHY_MAX_CHARS // 4)
    text = text.strip() + "."  # one sentence, well over the bound
    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert len(shortened) <= WHY_MAX_CHARS
    assert not shortened.endswith(" ")


def test_shorten_preserves_paragraph_breaks_in_surviving_text():
    first_paragraph = "A" * (WHY_MAX_CHARS - 10) + "."
    last_sentence = "B" * 8 + "."
    text = f"{first_paragraph}\n\n{last_sentence}"
    assert len(text) > WHY_MAX_CHARS
    assert len(first_paragraph) <= WHY_MAX_CHARS

    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert shortened == first_paragraph
    assert "\n" not in shortened  # the surviving paragraph itself carries none


def test_shorten_keeps_a_heading_at_line_start_so_it_still_demotes():
    heading = "## Sneaky heading"
    kept_sentence = "A" * (WHY_MAX_CHARS - 30) + "."
    dropped_sentence = "B" * 10 + "."
    text = f"{heading}\n\n{kept_sentence}\n\n{dropped_sentence}"
    assert len(text) > WHY_MAX_CHARS

    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert shortened == f"{heading}\n\n{kept_sentence}"
    demoted = plan_doc_body._demote_headings(shortened)
    assert "### Sneaky heading" in demoted


def test_all_four_sections_filled_with_no_background_at_all():
    ctx = _context(background="")
    body = build(ctx, issue_num=1)
    for header in ("## Changes", "## Why we need this", "## Test", "## Plan reference"):
        idx = body.pr_body.index(header)
        after = body.pr_body[idx + len(header) :].lstrip("\n")
        assert after.strip() != ""


def test_a_heading_in_the_document_does_not_leak_at_skeleton_level():
    ctx = _context(background="## Sneaky heading\n\nSome prose under it.")
    body = build(ctx, issue_num=1)
    assert "\n## Sneaky heading" not in body.pr_body
    assert "### Sneaky heading" in body.pr_body

    issue = build(ctx, issue_num=1).issue_body
    assert "\n## Sneaky heading" not in issue


def test_test_section_names_the_lint_tool_that_ran():
    body = build(_context(lint_tool="markdownlint-cli2"), issue_num=1)
    assert "passed under `markdownlint-cli2`" in body.pr_body
    assert "skipped" not in body.pr_body


def test_test_section_says_skipped_when_no_lint_tool_ran():
    body = build(_context(lint_tool=None), issue_num=1)
    assert "skipped for want of configuration" in body.pr_body
    assert "markdown lint gate passed" not in body.pr_body


def test_closing_reference_in_background_does_not_take_over_p4():
    ctx = _context(background="This supersedes the approach closes #7 described.")
    body = build(ctx, issue_num=42)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []
    assert "closes `#7`" in body.pr_body
    assert body.pr_body.strip().endswith("Closes #42")


def test_closing_reference_in_a_unit_title_is_neutralized():
    units = [PlanDocUnit(index="1", title="Fixes #9 in the parser", depends_on=[])]
    body = build(_context(units=units), issue_num=42)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []
    assert "Fixes `#9` in the parser" in body.pr_body


def test_repo_qualified_reference_in_background_is_neutralized():
    ctx = _context(background="Precedent: owner/repo#126 settled it.")
    body = build(ctx, issue_num=1)
    assert "`owner/repo#126`" in body.pr_body
    assert "`owner/repo#126`" in body.issue_body


def test_neutralizing_an_already_neutralized_reference_changes_nothing():
    once = plan_doc_body._neutralize_refs("see closes #7 there")
    assert plan_doc_body._neutralize_refs(once) == once


def test_reference_inside_a_fenced_block_is_left_alone():
    ctx = _context(background="Prose.\n\n```sh\ngit log --grep '#12'\n```\n\nMore prose #13.")
    body = build(ctx, issue_num=1)
    assert "git log --grep '#12'" in body.pr_body
    assert "More prose `#13`." in body.pr_body


def test_a_closing_keyword_reference_inside_a_fenced_block_is_still_neutralized():
    """`gh_pr.validate_pr_meta()`'s P4 (`_BODY_CLOSES_RE`) reads the body as
    flat text with no notion of a fence, so a fenced example describing
    this very command's own output -- the skeleton this builder emits --
    is the most likely place a `Closes #N` phrase shows up verbatim. A
    bare `#12` example (the case above) is correctly left alone; the
    closing-keyword form is not, because the gate reading it does not
    honor fences either."""
    ctx = _context(
        background=(
            "The command writes the closing line itself:\n\n"
            "```md\n## Plan reference\nnone\nCloses #12\n```\n"
        )
    )
    body = build(ctx, issue_num=42)
    assert "Closes `#12`" in body.pr_body
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []


def test_a_cross_line_closing_keyword_reference_is_still_neutralized():
    """`_BODY_CLOSES_RE` is `\\bcloses\\s+#(?P<n>\\d+)\\b`, and `\\s+` matches
    a newline -- so a keyword and its `#N` split across a line break still
    read as ONE closing reference to the flat-text gate, even though the
    closing-keyword pass used to apply line by line and could never see a
    match spanning two of them, and the bare-reference pass that WOULD
    catch a standalone `#12` is fence-exempt by design. Found by the fuzz
    corpus above once it started pairing `Closes`/`#7` across a random
    line break."""
    ctx = _context(
        background="Body skeleton:\n\n```md\n## Plan reference\nnone\n\nCloses\n#12\n```\n"
    )
    body = build(ctx, issue_num=42)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []


def test_a_closing_keyword_reference_in_an_inline_code_span_is_still_neutralized():
    """Same reason as the fenced case above: `_BODY_CLOSES_RE` reads the body
    flat and honors an inline code span no more than it honors a fence, so a
    `Closes #12` an author already set in code is still the FIRST closing
    reference P4 finds unless this pass rewrites it too."""
    ctx = _context(background="Prose. See `Closes #12` in the skeleton above.")
    body = build(ctx, issue_num=42)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []
    assert "Closes #12" not in body.pr_body
    assert body.pr_body.strip().endswith("Closes #42")


def test_heading_inside_a_fenced_block_is_not_demoted():
    ctx = _context(background="Prose.\n\n```md\n## An example heading\n```")
    body = build(ctx, issue_num=1)
    assert "\n## An example heading" in body.pr_body
    assert "### An example heading" not in body.pr_body


def test_a_tilde_fence_does_not_close_a_backtick_fence():
    text = "```\n~~~\n#12\n```\n#13"
    assert plan_doc_body._neutralize_refs(text) == "```\n~~~\n#12\n```\n`#13`"


def test_a_path_with_an_anchor_is_not_split_mid_way():
    text = "See docs/plans/02-plan-document-ship.md#12 for the item."
    assert plan_doc_body._neutralize_refs(text) == text


def test_a_short_fence_marker_inside_a_longer_fence_does_not_close_it():
    text = "````\n```\n#12\n````\n#13"
    assert plan_doc_body._neutralize_refs(text) == "````\n```\n#12\n````\n`#13`"


def test_reference_inside_an_inline_code_span_is_left_alone():
    text = "The command `curl example.com/x#12` fails, unlike #13."
    assert plan_doc_body._neutralize_refs(text) == (
        "The command `curl example.com/x#12` fails, unlike `#13`."
    )


def test_shorten_closes_a_fence_the_cut_left_open():
    first_sentence = "```\n" + "A" * (WHY_MAX_CHARS - 10) + "."
    last_sentence = "```\n" + "B" * 8 + "."
    text = f"{first_sentence} {last_sentence}"
    assert len(first_sentence) <= WHY_MAX_CHARS
    assert len(text) > WHY_MAX_CHARS

    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert shortened == f"{first_sentence}\n```"
    assert shortened.count("```") == 2


def test_shorten_stays_within_bound_even_when_closing_the_fence_would_overflow_it():
    """The kept sentence alone already sits right at the bound, so appending
    the closing marker AFTER the cut (the old behavior) pushed the result
    past `WHY_MAX_CHARS` -- exactly the case `test_shorten_closes_a_fence_
    the_cut_left_open` above does not cover, because that fixture lands
    under budget by arithmetic accident."""
    first_sentence = "```\n" + "A" * 1496 + "."
    shortened = plan_doc_body._shorten(f"{first_sentence} " + "B" * 8 + ".", WHY_MAX_CHARS)
    assert len(shortened) <= WHY_MAX_CHARS
    assert shortened.count("```") == 2


def test_cut_at_word_boundary_keeps_the_budget_when_the_early_space_is_near_the_start():
    """A window whose only space sits right near the start used to back up
    all the way to it, discarding nearly the whole budget already spent --
    `plan_doc._truncate_to_width()` solves the same problem, in the same
    PR, by hard-splitting the one word wider than the budget instead."""
    text = "a " + "가" * 2000
    cut = plan_doc_body._cut_at_word_boundary(text, WHY_MAX_CHARS)
    assert len(cut) == WHY_MAX_CHARS
    assert cut.startswith("a ")


def test_shorten_of_a_single_overlong_fenced_sentence_stays_within_bound():
    """Same overflow, reached through the single-overlong-sentence path
    (`_cut_at_word_boundary()`) rather than the sentence-drop path above."""
    text = "```\n" + "word " * 500
    assert len(text) > WHY_MAX_CHARS
    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert len(shortened) <= WHY_MAX_CHARS
    assert shortened.count("```") == 2


def test_shorten_drops_the_half_of_a_code_span_the_cut_left_open():
    """A space-free run -- ordinary in this repository's Korean plan prose --
    sends `_cut_at_word_boundary()` down its raw-index fallback, which can
    slice between the two backticks `_neutralize_refs()` itself added. What
    survives must not carry the opening half alone."""
    text = plan_doc_body._neutralize_refs("가" * 1495 + "(#12)" + "가" * 60)
    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert len(shortened) <= WHY_MAX_CHARS
    assert shortened.count("`") % 2 == 0
    assert not shortened.endswith("`")


def test_shorten_keeps_a_code_span_the_cut_left_whole():
    """The repair above drops only a span the cut actually broke -- a
    reference that survived the cut intact keeps both of its backticks."""
    text = plan_doc_body._neutralize_refs("가" * 1400 + " (#12) " + "가" * 200)
    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert "`#12`" in shortened


def test_shorten_via_sentence_drop_keeps_a_pre_existing_unbalanced_backtick():
    """The kept sentence carries its own uncut, unbalanced backtick (an
    author typo, not a span `_neutralize_refs()` added) -- nothing in this
    module cut it, so `_close_dangling_span()` must not touch it. Before
    the fix, `_balance_within()` ran that repair unconditionally on the
    sentence-drop candidate and sliced away everything from the backtick
    on, even though the sentence-drop path performs no cut at all."""
    first_sentence = "See `odd span note" + "A" * (WHY_MAX_CHARS - 30) + "."
    last_sentence = "B" * 20 + "."
    text = f"{first_sentence} {last_sentence}"
    assert len(first_sentence) <= WHY_MAX_CHARS
    assert len(text) > WHY_MAX_CHARS

    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert shortened == first_sentence


def test_shorten_finds_a_dangling_opener_that_sits_a_line_above_the_cut():
    """A code span's opener on one line, the line the raw-index cut actually
    lands on has no backtick of its own -- an odd/even check scoped to only
    the LAST line would see zero backticks there and conclude nothing was
    left dangling, missing the real opener one line up. No `.`/`!`/`?`
    anywhere sends `_shorten()` straight to the cut path with no sentence
    to drop first, and no space anywhere sends `_cut_at_word_boundary()`
    down its raw-index fallback rather than backing up to a word boundary
    that would have dropped the whole span instead of splitting it."""
    opener_line = "가" * 20 + "`" + "다" * 5
    tail_line = "나" * 2000
    text = f"{opener_line}\n{tail_line}"
    shortened = plan_doc_body._shorten(text, WHY_MAX_CHARS)
    assert len(shortened) <= WHY_MAX_CHARS
    assert "`" not in shortened


def test_close_dangling_span_keeps_lines_after_the_opener():
    """The opener sits on an early line, a backtick-free line follows it,
    then more prose past that. Only the opener's own backtick is dropped --
    the word it was attached to, and every line after it, carry no backtick
    of their own and were never a cut's doing, so they must survive."""
    text = "intro `opener\nno backtick here\nmore trailing prose"
    closed = plan_doc_body._close_dangling_span(text)
    assert closed == "intro opener\nno backtick here\nmore trailing prose"


def test_close_dangling_span_drops_only_the_backtick_when_opener_is_last():
    """The opener IS the last line -- the fix drops only the dangling
    backtick character itself, never the prose that follows it on that same
    line, even when that prose is the last thing in the text."""
    text = "kept line one\nkept line two `opener with no partner"
    closed = plan_doc_body._close_dangling_span(text)
    assert closed == "kept line one\nkept line two opener with no partner"


def test_close_dangling_span_keeps_prose_past_an_early_orphan_on_a_long_line():
    """The true orphan is the AUTHOR's own stray backtick early on the line,
    not the last backtick in scan order sitting near the line's end: `stray`
    pairs with the next backtick (closing `` `code` ``), leaving the third,
    unpaired backtick as the true orphan -- with nearly 2000 characters of
    unrelated prose after it on the same line. The old tail-truncating
    implementation discarded all of that prose; the fix must drop only the
    one orphan character and keep the rest close to `WHY_MAX_CHARS`."""
    background = "intro `stray opener and then `code` here " + "w " * 900
    shortened = plan_doc_body._shorten(background, WHY_MAX_CHARS)
    assert len(shortened) <= WHY_MAX_CHARS
    assert WHY_MAX_CHARS - len(shortened) < 50
    assert shortened.count("`") % 2 == 0


def test_neutralize_refs_does_not_double_wrap_a_reference_the_closing_pass_wrapped():
    """`Closes #12` inside an author-written inline span: the closing-keyword
    pass wraps the `#12` first (it runs on every line, span included), and
    the bare-reference pass that follows must recognize that reference as
    already wrapped rather than wrapping it a second time. Before the fix,
    `_sub_outside_inline_code()` matched per-segment between code spans,
    which fed `_ISSUE_REF_RE`'s lookbehind a slice that starts right where
    the span ends -- hiding the real preceding backtick and causing a
    second, overlapping pair to be added."""
    text = "`Closes #12`"
    neutralized = plan_doc_body._neutralize_refs(text)
    assert neutralized == "`Closes `#12``"
    assert neutralized.count("`") == 4


def test_a_backtick_the_closing_pass_adds_does_not_expose_a_later_keyword():
    """`Resolved #7closes #1` -- the first pass wraps `#7` but skips `closes
    #1`, because `\\b` fails between the digit `7` and `c`. That wrap itself
    supplies the missing boundary: a single-pass substitution left `closes
    #1` live for `gh_pr.validate_pr_meta()`'s P4 to read as the body's first
    closing reference. Looping the closing-keyword pass to a fixed point
    catches it on the second pass instead."""
    ctx = _context(background="Resolved #7closes #1`code` rest.")
    body = build(ctx, issue_num=42)
    assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=42) == []
    assert "Resolved `#7`closes `#1``code` rest." in body.pr_body


def _fuzz_backgrounds(seed: int, count: int) -> list[str]:
    """Random backgrounds covering the classes `_shorten()`/`_neutralize_refs()`
    treat specially: fences (opened, closed, straddling the eventual cut),
    headings, bare and keyword references (plain and already author-wrapped),
    a stray single backtick, and a space-free Korean run. `"Closes"` and
    `"#7"` are separate chunks precisely so a random walk sometimes lands
    them adjacent with a `\n`/`\n\n` separator between -- `_BODY_CLOSES_RE`
    reads `closes` and `#N` across a newline too, and this is the case
    `_neutralize_refs()` used to miss (see `test_a_cross_line_closing_
    keyword_reference_is_still_neutralized`)."""
    rng = __import__("random").Random(seed)
    chunks = [
        "```", "````", "~~~",
        "## Heading", "### Sub-heading",
        "#12", "owner/repo#3",
        "Closes #7", "`Closes #7`", "fixes #4",
        "Closes", "#7",
        "`inline span`", "`",
        "가나다라마바사아자차카타파하" * 3,
        "plain prose words go here",
    ]
    out = []
    for _ in range(count):
        n = rng.randint(1, 25)
        parts = []
        for _ in range(n):
            parts.append(rng.choice(chunks))
            parts.append(rng.choice([" ", "\n", "\n\n", ". "]))
        out.append("".join(parts))
    return out


def test_fuzz_shorten_and_neutralize_hold_their_invariants():
    """Regression net for the interaction between `_shorten()`,
    `_balance_within()`, `_close_dangling_span()` and `_neutralize_refs()`:
    the shortened body never exceeds `WHY_MAX_CHARS`, re-neutralizing an
    already-neutralized text changes nothing, and a full `build()` over the
    fuzzed background never earns a `gh_pr.validate_pr_meta()` or
    `validate_issue_meta()` violation."""
    for background in _fuzz_backgrounds(seed=1234, count=300):
        neutralized = plan_doc_body._neutralize_refs(background)
        assert plan_doc_body._neutralize_refs(neutralized) == neutralized

        shortened = plan_doc_body._shorten(neutralized, WHY_MAX_CHARS)
        assert len(shortened) <= WHY_MAX_CHARS

        body = build(_context(background=background), issue_num=1)
        assert gh_pr.validate_pr_meta(title=body.pr_title, body=body.pr_body, issue_num=1) == []
        assert gh_pr.validate_issue_meta(title=body.issue_title, body=body.issue_body) == []


def test_revised_sections_names_the_headings_a_revision_touched():
    """A ship-plan commit's subject is derived from the document's H1 and
    its state, and its body from the manifest -- both stable across
    revisions. Two revisions of one plan therefore produce byte-identical
    commit messages, and `git log --oneline` cannot tell them apart: it
    happened on 731301d and 95c24f8, where the first wrote 526 lines and
    the second reworked one section. Naming the sections the revision
    touched is what makes the history readable, and it is derivable from
    the diff rather than invented."""
    doc = "\n".join([
        "# Plan",            # 1
        "",                  # 2
        "## PR 1: alpha",    # 3
        "body a",            # 4
        "body a2",           # 5
        "## PR 2: beta",     # 6
        "body b",            # 7
        "## PR 3: gamma",    # 8
        "body c",            # 9
    ])
    assert plan_doc_body.revised_sections(doc, {5, 7}) == ["PR 1: alpha", "PR 2: beta"]


def test_revised_sections_reports_a_preamble_edit_under_the_h1():
    """An edit above the first `##` belongs to the document's own opening,
    not to whichever section happens to follow it."""
    doc = "# Plan\n\nintro\n\n## PR 1: alpha\nbody\n"
    assert plan_doc_body.revised_sections(doc, {3}) == ["Plan"]


def test_revised_sections_is_empty_when_nothing_changed():
    """Negative case: no changed lines names no sections, so the caller
    appends nothing rather than an empty label."""
    doc = "# Plan\n\n## PR 1: alpha\nbody\n"
    assert plan_doc_body.revised_sections(doc, set()) == []
