"""Builds the PR title, PR body, issue title and issue body for a plan
document, from `plan_doc.PlanDocContext` alone.

Fully deterministic, title included -- see `[key: body-source]` in
docs/plans/02-plan-document-ship.md: PR 3 may later prefer an LLM-written
body when a model and a rundir are both available, but this module's output
is always the fallback, never edited to know that. A new module rather than
`gh_pr.build_pr_body()` because that function's fallback text comes from one
`PRUnit`'s own plan section, and the document path has no unit -- only the
document -- while the section skeleton itself (the repository's PR template,
`## Plan reference` included, `none` under it when there is nothing to cite)
is the one `build_pr_body()` renders too, which is why both builders' output
passes one `gh_pr.validate_pr_meta()` against that template unmodified.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from reasona import gh_pr
from reasona.config_file import TitleStyle
from reasona.plan_doc import PlanDocContext
from reasona.pr_template import DEFAULT_ISSUE, DEFAULT_PR, BodyTemplate, Fill, render

#: The authority for the shortening bound, once it exists -- raising it
#: later needs no other change. Starting value per the plan's own item.
WHY_MAX_CHARS = 1500

_TEST_LEAD = "The acceptance criteria this document's PR units describe have not run yet."

#: A capturing group around the separator -- `re.split()` keeps a captured
#: group in its result list, so `_shorten()` can drop a trailing sentence
#: without normalizing every OTHER separator (a paragraph break, a bullet
#: list's newline) down to a single space.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(\s+)")
_HEADING_RE = re.compile(r"^(#{1,6})(\s+\S)")
#: A GitHub issue/PR reference the DOCUMENT wrote for its own readers --
#: `#12`, or `owner/repo#12`. The lookarounds exclude a reference already
#: wrapped the way `_neutralize_refs()` itself wraps one, so neutralizing an
#: already-neutralized text changes nothing. `/` sits in the lookbehind with
#: the word characters so the optional `owner/repo` half cannot start in the
#: MIDDLE of a path: without it `docs/plans/x.md#12` matched from `plans/`
#: on, splitting one path into a bare prefix and a code span.
_ISSUE_REF_RE = re.compile(r"(?<![`\w/])((?:[\w.-]+/[\w.-]+)?#\d+)(?![`\w])")

#: The GitHub closing-keyword form -- `close(s/d)`/`fix(es/ed)`/`resolve(s/d)`
#: followed by `#N`. Applied to EVERY position of every line -- fence and
#: inline code span alike -- unlike `_ISSUE_REF_RE` above:
#: `gh_pr.validate_pr_meta()`'s own `P4` check (`_BODY_CLOSES_RE`) reads the
#: body as flat text and has no notion of EITHER construct, so a `Closes #12`
#: phrase inside a fenced example or inside an author's own `` `Closes #12` ``
#: span -- the two most likely places a plan about shipping PRs quotes the
#: skeleton it emits -- is still the first closing reference P4 finds, even
#: though GitHub itself would link neither. The exemptions that correctly
#: protect a bare `#12` example (`_ISSUE_REF_RE`, left untouched inside a
#: fence and inside a span) cannot extend to this phrase: the gate reading
#: the body honors neither, so this pass cannot pretend it does. Inside a
#: span the added backticks split the author's one span in two, which is the
#: cost of the only neutralization the flat-text gate actually reads.
#: Only `#N` is captured and wrapped -- the keyword itself stays plain text,
#: matching how `_ISSUE_REF_RE` wraps just the reference, never the prose
#: around it.
_CLOSING_REF_RE = re.compile(
    r"(?i)(\b(?:clos(?:e|es|ed)|fix(?:e[sd])?|resolv(?:e|es|ed))\s+)(#\d+)"
)

#: An opening or closing fence line, backtick or tilde. The full marker is
#: kept, not just its first character -- CommonMark closes a fence only on a
#: later marker of the SAME character and at least as many repeats, so a
#: ```` block containing a bare ``` line stays open through it.
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

#: A single-backtick inline code span on one line -- markdown's OTHER
#: consumer of backticks, distinct from the triple-backtick block `_FENCE_RE`
#: matches. `_neutralize_refs()` must not add a backtick inside one: a
#: reference the document already set in code (`` `curl url#12` ``) is
#: rendered literally, and a backtick inserted inside it splits one span
#: into two rather than leaving the author's formatting alone.
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


@dataclass
class PlanDocBody:
    pr_title: str
    pr_body: str
    issue_title: str
    issue_body: str


def _cut_at_word_boundary(text: str, max_chars: int) -> str:
    """Fit `text` within `max_chars`, backing up to the last word boundary
    -- hard-splitting by character only the one word that alone is wider
    than the WHOLE budget, the same distinction `plan_doc._truncate_to_width()`
    draws for a title. Slicing at `max_chars` and then backing up to
    whatever space happens to fall inside that slice (an earlier version of
    this function) discards every character already kept whenever the FIRST
    space in the slice sits near its start: `"a " + "가" * 2000` collapsed to
    `"a"` even though nearly the whole budget was still unspent."""
    if len(text) <= max_chars:
        return text
    out = ""
    for word in text.split(" "):
        sep = " " if out else ""
        candidate = f"{out}{sep}{word}"
        if len(candidate) <= max_chars:
            out = candidate
            continue
        if len(word) > max_chars:
            head = out
            for ch in f"{sep}{word}":
                widened = head + ch
                if len(widened) > max_chars:
                    break
                head = widened
            out = head
        break
    return out.rstrip()


def _shorten(text: str, max_chars: int) -> str:
    """Drops whole trailing sentences until what remains fits `max_chars`. A
    single sentence longer than the bound is cut at a word boundary rather
    than returned over-length.

    Splits (and rejoins) on the ORIGINAL separator between sentences rather
    than normalizing every gap to one space -- `_SENTENCE_SPLIT_RE`'s
    capturing group keeps each separator as its own list element, so a
    paragraph break, a bullet list or a sub-heading in the surviving prose
    keeps its own line breaks. Rejoining with `" ".join()` collapsed those
    into a single space, which also hid a heading from `_demote_headings()`
    afterwards -- that function only recognizes one at the start of a line.

    The under-the-bound return routes through `_balance_within()` too, not
    a bare `return text` -- `_balance_fences()`'s own docstring names the
    invariant it exists to hold (no fence left open to swallow every
    section after it into one literal code block), and a document short
    enough to skip shortening can still open a fence and never close it.
    """
    text = text.strip()
    if len(text) <= max_chars:
        return _balance_within(text, max_chars)
    # Alternates [sentence, separator, sentence, separator, ..., sentence].
    parts = _SENTENCE_SPLIT_RE.split(text)
    while len(parts) > 1:
        parts = parts[:-2]  # drop the trailing separator and the sentence after it
        candidate = "".join(parts).strip()
        if len(candidate) <= max_chars:
            return _balance_within(candidate, max_chars)
    cut = _close_dangling_span(_cut_at_word_boundary(parts[0] if parts else text, max_chars))
    return _balance_within(cut, max_chars)


def _balance_within(candidate: str, max_chars: int) -> str:
    """`_balance_fences(candidate)`, re-cutting FIRST when closing the fence
    would push the result past `max_chars` -- `_shorten()`'s own docstring
    promises the bound holds on the way OUT, not only on the way in, and
    appending the marker after both cut paths already spent the whole
    budget broke that promise whenever a fence had to be closed. Reserves
    the marker's own width before the second cut, the same shape
    `preflight()` already uses for its `PRD author`/`PRD update` marker.

    `candidate` is trusted to already be free of a cut-induced dangling
    span: `_shorten()` runs `_close_dangling_span()` itself right after the
    word-boundary cut that can cause one, and the whole-sentence-drop path
    performs no cut at all, so there is nothing here for it to repair. This
    function only calls it again after the SECOND cut below, the one this
    function performs on `candidate` to make room for a fence marker --
    that cut is the only one whose result this function hasn't already
    checked. Calling it unconditionally on entry instead used to slice
    apart a kept sentence that merely carried its own pre-existing,
    uncut single backtick, which is the plan's other shortening path and
    not this function's to touch."""
    balanced = _balance_fences(candidate)
    if len(balanced) <= max_chars:
        return balanced
    marker_width = len(balanced) - len(candidate)  # the trailing "\n" + fence appended
    # `max(0, ...)`: a marker wider than the whole budget must not turn into
    # a negative `max_chars` for `_cut_at_word_boundary()` -- a negative
    # index there slices from the END of `candidate` instead of clamping to
    # empty, growing the result rather than shrinking it.
    reduced = _cut_at_word_boundary(candidate, max(0, max_chars - marker_width))
    result = _balance_fences(_close_dangling_span(reduced))
    # `_close_dangling_span()` can GROW its input: its own fixed-point
    # `_CLOSING_REF_RE` re-neutralization re-wraps a closing reference the
    # orphan-backtick deletion exposed (`Closes #N` -> `` Closes `#N` ``),
    # adding two characters neither `reduced` nor `marker_width` above
    # accounted for. Re-cutting `reduced` itself by that exact overage and
    # re-running both passes holds the bound on the way OUT even when that
    # growth pushes `result` past `max_chars` -- `reduced` strictly shrinks
    # each pass, so this always terminates.
    while len(result) > max_chars:
        reduced = _cut_at_word_boundary(reduced, max(0, len(reduced) - (len(result) - max_chars)))
        result = _balance_fences(_close_dangling_span(reduced))
    return result


def _close_dangling_span(text: str) -> str:
    """Drop the orphan backtick of an inline code span a cut left without its
    partner. `_cut_at_word_boundary()`'s fallback for a window with no space
    -- ordinary in this repository's Korean plan prose -- slices at a raw
    character index, which can land between the two backticks
    `_neutralize_refs()` itself added and end the text on `` (`#12 ``.
    Dropping the orphan costs a single character of prose already being cut,
    where appending its partner would re-open the overflow `_balance_within()`
    exists to prevent.

    The odd/even check runs over the WHOLE text, not just its last line --
    CommonMark lets a code span's own closing backtick sit on a later line
    than its opener (a soft line break inside the span becomes a space), so
    a single-sentence background with no `.`/`!`/`?` to split on can carry
    its opener several lines above the line the cut actually lands on. That
    line can show an even count of its own (zero, even) while the span
    opened earlier is still dangling -- a per-line check misses exactly the
    case a multi-line, punctuation-free background reaches. Every pair
    `_neutralize_refs()` adds is complete before a cut ever runs, and a cut
    only ever removes from the tail, so at most one backtick is ever left
    unpaired, and it is always the LAST one outside a fence in scan order --
    but "last in scan order" is not "near the end of the text": an author's
    own stray backtick can pair with the next one that follows it, leaving
    the true orphan sitting early on a long line with unrelated prose after
    it. Only the one orphan character is removed here, never the text after
    it, so that prose survives.

    Deleting the orphan in place can turn a `Closes `#N`` this module already
    neutralized into `Closes #N` (the removed backtick was one half of that
    wrap) or expose one the closing-keyword pass never reached in the first
    place -- so the result is re-run through the same fixed-point
    `_CLOSING_REF_RE` substitution `_neutralize_refs()` itself uses, after
    the deletion rather than before it.

    Text with a fence still open is left alone -- backticks there are block
    content, not a span, and the fence half of the balance is
    `_balance_fences()`'s to close. Fence MARKER lines are excluded from the
    count for the same reason: their backticks are never a span's, and an
    asymmetric marker pair (a longer closing fence than its opener, which
    this module's own `_balance_fences()` still accepts) would otherwise skew
    the parity."""
    if _balance_fences(text) != text:
        return text
    lines = text.splitlines()
    if not lines:
        return text
    fenced = _fence_mask(lines)
    span_ticks = sum(line.count("`") for line, is_fenced in zip(lines, fenced) if not is_fenced)
    if span_ticks % 2 == 0:
        return text
    for i in range(len(lines) - 1, -1, -1):
        if fenced[i] or "`" not in lines[i]:
            continue
        idx = lines[i].rindex("`")
        lines[i] = lines[i][:idx] + lines[i][idx + 1 :]
        break
    result = "\n".join(lines).rstrip()
    while True:
        substituted = _CLOSING_REF_RE.sub(r"\1`\2`", result)
        if substituted == result:
            break
        result = substituted
    return result


def _fence_mask(lines: list[str]) -> list[bool]:
    """True for every line that opens, closes or sits inside a fenced code
    block -- shared by `_close_dangling_span()` above to keep a fence
    marker's own backticks out of its span-parity count."""
    mask = [False] * len(lines)
    fence: str | None = None
    for i, line in enumerate(lines):
        m = _FENCE_RE.match(line)
        if fence is not None:
            mask[i] = True
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            continue
        if m:
            fence = m.group(1)
            mask[i] = True
    return mask


def _balance_fences(text: str) -> str:
    """Close a fence a cut left open. Both cut paths in `_shorten()` above
    work on the flat string with no notion of a ```` block the dropped tail
    happened to be inside -- an odd fence left open here swallows every
    section GitHub renders after `Why we need this` (`## Test`, `## Plan
    reference`, the `Closes #N` line) into one literal code block, leaving
    the pipeline's only closing line invisible as anything but pre-formatted
    text next to the description a reviewer actually reads. Appending the
    same marker that opened it closes the block without dropping any more
    of what shortening chose to keep."""
    fence: str | None = None
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if not m:
            continue
        marker = m.group(1)
        if fence is None:
            fence = marker
        elif marker[0] == fence[0] and len(marker) >= len(fence):
            fence = None
    if fence is None:
        return text
    return f"{text}\n{fence}"


def _outside_fences(text: str, transform: Callable[[str], str]) -> str:
    """Apply `transform` line by line, leaving every line inside a fenced
    code block exactly as the document wrote it. A `## heading` or a `#12`
    inside a fence is an EXAMPLE of markdown, not markdown the body has to
    place under the skeleton -- rewriting it changes what the example says.
    """
    out: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)
                out.append(line)
                continue
            out.append(transform(line))
            continue

        if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
            fence = None
        out.append(line)
    return "\n".join(out)


def _demote_headings(text: str, *, floor: int = 3) -> str:
    """Push any markdown heading in injected document prose below the
    skeleton's own `##` sections -- the same problem `gh_pr._demote_headings`
    solves, kept local since that function is private to its module and PR 1
    does not touch `gh_pr.py`."""

    def demote(line: str) -> str:
        m = _HEADING_RE.match(line)
        if not m:
            return line
        level = max(floor, len(m.group(1)) + 1)
        return f"{'#' * level}{m.group(2)}{line[m.end():]}"

    return _outside_fences(text, demote)


def _neutralize_refs(text: str) -> str:
    """Wrap every issue/PR reference the document's own prose carries in a
    code span before it is injected into a PR or issue body.

    Injected verbatim, `closes #12` in a background paragraph is the FIRST
    `closes #N` in the body, which is the one `gh_pr.validate_pr_meta()`'s
    `P4` reads -- so the plan's own requirement that this builder produce
    output passing P1 through P5 fails on a document that merely mentions
    another issue. GitHub reads the same line as a closing keyword and would
    close that issue on merge. A code span settles both: `P4` then finds
    this builder's own `Closes #N` line, and GitHub links nothing.

    Two passes, in this order, because they disagree about fences AND about
    line boundaries. The closing-keyword pass runs first, over the WHOLE
    text in one application, not line by line -- `_BODY_CLOSES_RE`'s own
    `\\s+` matches a newline, so `P4` reads a keyword and its `#N` as one
    closing reference even when a line break sits between them; splitting
    the input into lines first would make that cross-line form invisible
    to a pass meant to close exactly this gap. Only then does the
    fence-exempt bare-reference pass run, via `_outside_fences()`: a `#12`
    in a shell example is not a reference GitHub would link, and backticks
    added there render literally.

    The bare-reference pass also skips any single-backtick inline code span
    the document itself wrote (`` `curl url#12` ``): substituting inside one
    would inject a backtick INTO it, splitting the author's one code span in
    two rather than leaving it alone. The closing-keyword pass cannot afford
    that exemption for the same reason it cannot afford the fence one -- P4
    reads the body flat and finds a `Closes #N` inside a span, or split
    across a line break inside one, just as readily.

    The closing-keyword pass re-substitutes to a fixed point rather than
    once: wrapping one `#N` can turn the word character in front of it into
    the backtick `\\b` needs to treat a FOLLOWING keyword as its own word's
    start -- `#7closes #1` skips `closes #1` on the first pass (`7` and `c`
    are both word characters, so `\\b` fails between them) but not on the
    second, once `#7` reads ``#7` `` and the backtick supplies the boundary
    `\\b` was missing. Looping until the text stops changing catches that
    without reordering the two passes, and terminates because each pass only
    ever inserts a backtick immediately after a keyword -- once one sits
    there, that same keyword's `\\s+#\\d+` no longer matches, so no pass can
    re-fire on ground it already covered."""
    text = "\n".join(text.splitlines())
    while True:
        substituted = _CLOSING_REF_RE.sub(r"\1`\2`", text)
        if substituted == text:
            break
        text = substituted
    return _outside_fences(text, _neutralize_refs_line)


def _neutralize_refs_line(line: str) -> str:
    return _sub_outside_inline_code(line, _ISSUE_REF_RE, r"`\1`")


def _sub_outside_inline_code(line: str, pattern: re.Pattern[str], repl: str) -> str:
    """`pattern` matched against the WHOLE of `line`, skipping only the
    matches that fall inside a single-backtick inline code span the line
    already carries -- the bare-reference pass's own substitution, so it
    never inserts a backtick into an author's own span. The closing-keyword
    pass deliberately does NOT route through this (see
    `_neutralize_closing_refs_line()`).

    Matching per-SEGMENT between code spans, as an earlier version of this
    function did, fed `pattern` a slice that starts right where a span
    ends -- `_ISSUE_REF_RE`'s lookbehind then sees the start of that slice,
    not the real character before it, so a bare `#12` the closing pass just
    wrapped as `` `#12` `` reads as unwrapped and gets a second, overlapping
    pair of backticks. Matching the real line leaves the lookaround in its
    real context, so a reference already inside a span -- one that pass
    added or one the author wrote -- is excluded by the same lookbehind
    that excludes any other already-wrapped reference, with no segment
    boundary to fool it."""
    code_spans = [m.span() for m in _INLINE_CODE_RE.finditer(line)]

    def _inside_code(start: int, end: int) -> bool:
        return any(cs <= start and end <= ce for cs, ce in code_spans)

    out: list[str] = []
    last = 0
    for m in pattern.finditer(line):
        if _inside_code(m.start(), m.end()):
            continue
        out.append(line[last : m.start()])
        out.append(m.expand(repl))
        last = m.end()
    out.append(line[last:])
    return "".join(out)


def _build_changes(context: PlanDocContext) -> str:
    # Titles only: a unit number is plan-internal and stays out of the squash
    # body these lines become (`squash.cites_plan()`).
    lines = [f"- {_neutralize_refs(u.title)}" for u in context.units]
    changes = "\n".join(lines)
    if context.open_decision_undecided:
        keys = ", ".join(_format_key(k) for k in context.open_decision_undecided_keys)
        changes += (
            f"\n\n{context.open_decision_undecided} open decision(s) "
            f"still undecided: {keys}."
        )
    return changes


def _format_key(key: str) -> str:
    """Wraps an open-decision key -- document prose, via `[key: ...]`, same
    as the title and background text `_neutralize_refs()` protects at its
    other two call sites -- in a single backtick pair for display.

    Neutralizes first: an un-neutralized `closes #12` here would be the
    FIRST closing reference `gh_pr.validate_pr_meta()`'s `P4` finds, same
    failure the two neighbouring sites exist to prevent. Only wraps in an
    outer backtick pair when neutralizing left none behind -- a neutralized
    key already carries its own backtick around the reference it found, and
    a second pair around the whole key would nest inside it, which single
    backtick spans cannot represent.

    An even, non-zero backtick count means `_neutralize_refs()` left one or
    more balanced pairs of its own -- the key is left as is. Zero backticks
    gets the plain single-backtick wrap. An ODD count is neither: a stray
    backtick the author's own key text carried (not one `_neutralize_refs()`
    added, which always adds pairs), so a single-backtick wrap around it
    would itself go unbalanced. A double-backtick span escapes the stray
    backtick instead of leaking it."""
    neutralized = _neutralize_refs(key)
    count = neutralized.count("`")
    if count == 0:
        return f"`{neutralized}`"
    if count % 2 == 0:
        return neutralized
    return f"``{neutralized}``"


_NO_BACKGROUND = "(the document carries no Background/Context prose)"


def _build_why(context: PlanDocContext) -> str:
    """Falls back to `_NO_BACKGROUND` not only when the document has no
    background at all, but also when `_shorten()` empties a background that
    DID exist -- an all-fence or all-orphan-backtick background can shorten
    to nothing, and a blank `## Why we need this` section is the one output
    this builder's contract rules out even for a background-free document."""
    background = context.background or _NO_BACKGROUND
    return _shorten(_neutralize_refs(background), WHY_MAX_CHARS) or _NO_BACKGROUND


def _build_test(context: PlanDocContext) -> str:
    """`preflight()` reaches a passing result both when the markdown lint
    gate PASSED and when it was skipped for want of a lint tool, so the
    sentence names `context.lint_tool` rather than claiming a gate that may
    never have run."""
    lint = (
        f"its markdown lint gate passed under `{context.lint_tool}`"
        if context.lint_tool
        else "its markdown lint gate was skipped for want of configuration"
    )
    return f"{_TEST_LEAD} The document's structure gate passed and {lint}."


def revised_sections(doc_text: str, changed_lines: set[int]) -> list[str]:
    """The document's own section headings that `changed_lines` fall under,
    in document order and without repeats.

    A ship-plan commit's subject comes from the document's H1 and its state
    (`plan_doc.preflight()`: `docs: <subject> PRD update`) and its body from
    the manifest, so two revisions of one plan produce byte-identical commit
    messages. It happened on `731301d` and `95c24f8` -- the first wrote 526
    lines, the second reworked one section -- and `git log --oneline` shows
    the same line twice with no way to tell which is which.

    The subject stays as it is: `ship_plan.py` feeds it to
    `final_phase.build_squash_message()` with no fallback precisely because
    it is deterministic. The body is where a revision can say what it
    touched, and this derives that from the diff rather than inventing it.

    `changed_lines` are 1-based line numbers in `doc_text` as it now
    stands. A line above the first `## ` belongs to the H1's own opening,
    which is why the H1 is seeded as the first section rather than skipped.
    """
    if not changed_lines:
        return []

    lines = doc_text.splitlines()
    fenced = _fence_mask(lines)

    # (first line of the section, its heading text), in document order.
    sections: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        if fenced[i]:
            continue
        stripped = line.lstrip()
        if stripped.startswith("## ") or (not sections and stripped.startswith("# ")):
            sections.append((i + 1, stripped.lstrip("#").strip()))

    if not sections:
        return []

    named: list[str] = []
    for line_no in sorted(changed_lines):
        owner = None
        for start, heading in sections:
            if start > line_no:
                break
            owner = heading
        if owner is not None and owner not in named:
            named.append(owner)
    return named


def build(
    context: PlanDocContext, *, issue_num: int | None,
    template: BodyTemplate = DEFAULT_PR, issue_template: BodyTemplate = DEFAULT_ISSUE,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> PlanDocBody:
    """`context` in, four strings out. Title assembly reuses
    `gh_pr.build_pr_title()` so the PR title, the issue title and the
    eventual squash title are the exact same string everywhere it appears --
    `context.subject` already carries the plan's own H1-derived, path-checked
    subject, so this call only re-sanitizes and re-derives width, never
    picks a different subject. `issue_num` `None` -- no issue yet, or none
    at all with `pr.issue` off -- ends the PR body at its last section.
    `title_style` is `pr.title`: `docs: <subject>`, or the subject alone.

    The bodies follow the repository's templates (`pr_template.load_pr()`,
    `load_issue()`), the built-in skeletons without them. The document's
    unit titles, background and gate results fill the sections named like
    the default ones (`pr_template.Fill`); without a model, any other
    section says `(none)`."""
    pr_title = gh_pr.build_pr_title("docs", context.subject, title_style)
    issue_title = pr_title

    fallback = {
        Fill.CHANGES: _demote_headings(_build_changes(context)),
        Fill.PURPOSE: _demote_headings(_build_why(context)),
        Fill.VERIFICATION: _demote_headings(_build_test(context)),
    }
    pr_body = render(template, written={}, fallback={**fallback, Fill.REFERENCE: "none"}, closes=issue_num)
    issue_body = render(issue_template, written={}, fallback=fallback, closes=None)

    return PlanDocBody(pr_title=pr_title, pr_body=pr_body, issue_title=issue_title, issue_body=issue_body)
