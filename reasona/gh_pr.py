"""Opens a unit's PR: issue -> branch rename -> push -> PR, with
structural title/body validation and repair. The issue and the rename run only
with `pr.issue` on (`config_file.IssueLink.CREATE`); off, the default, the
PR is opened from the unit's branch as it is and its body closes nothing.

**No unconditional build/test gate, and why.** This module does not run
a fixed command such as `make ci`/`make lint-md` before creating the PR
for every source-touching change. reasona has no such unconditional gate
anywhere -- its equivalent, `acceptance.py`, is opt-in PER PLAN UNIT (a
unit that declares no `acceptance:` passes with a warning, not a failure;
see `acceptance.py`'s own docstring and docs/ARCHITECTURE.md §3.7.3). This
module does not re-add a build/test gate of its own: when the plan DID
declare acceptance criteria, `ship_gate` already ran them against the
exact code being shipped, and re-running here would duplicate that; when
the plan did NOT declare any, that is an under-specified plan (the
author's responsibility, not something this module should silently paper
over by inventing its own build command reasona cannot know is
correct for this repo).

**The branch is always renamed in place.** A standalone PR tool would
create its own branch (`issue/<N>-<slug>`) against whatever the caller
already has checked out -- `checkout -b` from base, or `branch -m` in place
on a feature branch. This module is never invoked standalone: by the
time it runs, the unit already has its own dedicated worktree (`reasona.worktree`), checked out on a
unit-named branch, from before cycle-0 even started. There is no "on base"
case to handle -- the worktree's branch is never literally base -- so with
`pr.issue` on this always takes the "on a feature/temp branch: rename in
place" path (`rename_branch_for_pr()`), never
`checkout -b`.

**Title/body are built deterministically, then independently re-checked --
the same `build()`/`guard()` split `reasona.squash` already uses.**
`build_pr_title()`/`build_pr_body()` sanitize the plan's own freeform
`## PR <index>: <title>` heading text (strip a stray `#N` prefix, a
trailing period, an unrecognized type) the same way `squash.build()`
sanitizes commit body lines, so a P1-P5 violation on a fresh build should
be vanishingly rare. The body's skeleton is the repository's own PR template
(`pr_template`), the built-in four sections without one.
`validate_pr_meta()` re-derives the same checks independently of the
builder, against the same template, and
`repair_pr()` pushes a corrected title/body via `gh pr edit` (never
`gh pr create` again) up to `MAX_PR_REPAIR_ATTEMPTS` times before the unit
is reported `blocked` -- not `failed`: a PR-metadata violation is not a
judgment about the code's quality.

**The issue gets the same independent re-check, but a softer outcome.**
`validate_issue_meta()` re-derives `I1`-`I2` against the issue's own
title/body right after `create_issue()` succeeds (`I1` reuses the exact
`P1`-`P3`+`P10` rules, collapsed into one code -- an issue title and a PR
title are, in this pipeline, the exact same string), and `repair_issue()`
pushes a fix via `gh issue edit` the same bounded way `repair_pr()` does for
the PR. A violation that survives every repair attempt is recorded in
`GhPrResult.reason`, never `blocked` -- the PR itself is still worth
creating even with an imperfect issue.

**Both re-checks validate the OBJECT'S ACTUAL STATE (`gh <kind> view`),
not the local `title`/`body` strings just handed to `gh <kind> create`/
`edit`** (`_view_meta()`) -- those are only what this process asked for,
not necessarily what GitHub's own template or a server-side mangling
stored, and re-validating the same local string on every repair attempt
would just reproduce the same violation. A `gh ... view` failure falls
back to the local strings, the best information still available.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from reasona import (
    _shell, base_ci, ci_fix, ci_gate, config_file, console, cycles_log, final_phase, ledger, pr_template, squash,
)
from reasona.config_file import TitleStyle
from reasona.model_config import ResolvedModel
from reasona.cycle_gate import FixBudget, name_paths
from reasona.plan_compile import PRUnit
from reasona.pr_cycle import ModelUnavailableAbort, _uncommitted_paths, repo_bound, run_role
from reasona.pr_template import BodyTemplate, Fill, Section

MAX_PR_REPAIR_ATTEMPTS = config_file.RUN_PLAN_DEFAULTS["pr_repair_attempts"]

# The type set lives in `reasona.squash` -- `guard()` is what actually
# rejects a title, so the builder must not carry a second, wider list. It did:
# `deps`/`revert`/`style` were accepted here and rejected there, which dead-ended
# a unit at squash time after every earlier stage had already passed.
from reasona.squash import CC_TYPES as _CC_TYPES
from reasona.squash import display_width as _display_width

# Same value and the same unit (display columns) `squash.py`'s `_BODY_LINE_LIMIT`
# uses, and the source skill's own default `--title-limit 100` -- one number,
# not three things meaning the same thing across this pipeline.
_TITLE_WIDTH_LIMIT = 100

_TITLE_HASH_PREFIX_RE = re.compile(r"^#\d+\s+")
_TITLE_TRAILING_PERIOD_RE = re.compile(r"\.$")
#: What the BUILDER strips, as opposed to what `P3` detects. `\.$` matches one
#: character, so a subject ending in an ellipsis (`...`) or in a period followed
#: by whitespace (`. `) kept a period after a single substitution -- the builder
#: then handed `validate_pr_meta()` a title its own `P3` check rejected. `P3`
#: itself keeps the one-character form: it asks "does this title end in a
#: period", which is exactly one character of evidence.
_TITLE_TRAILING_PERIOD_RUN_RE = re.compile(r"[.\s]+$")
_TITLE_CC_RE = re.compile(
    r"^(" + "|".join(sorted(_CC_TYPES)) + r")"
    r"(\([a-z0-9._/-]+\))?:\s+\S"
)
#: A title read back from `gh <kind> view` never went through
#: `build_pr_title()`, so the validators cannot assume its shape. `_TITLE_CC_RE`
#: anchors only the head of the line; a newline further along leaves the title
#: matching it while `squash.guard()`'s own `T1` (`.+$`, no DOTALL) rejects the
#: same string -- the exact builder/guard divergence these checks exist to
#: catch. `display_width()` counts a newline as one column, so `P10`/`I1`'s
#: width test does not see it either.
_TITLE_MULTI_LINE_RE = re.compile(r"\n")
_BODY_CLOSES_RE = re.compile(r"\bcloses\s+#(?P<n>\d+)\b", re.IGNORECASE)
_BODY_CLOSES_LAST_LINE_RE = re.compile(r"^closes\s+#(?P<n>\d+)$", re.IGNORECASE)


@dataclass
class GhPrResult:
    passed: bool
    reason: str
    pr_url: str | None = None
    pr_num: int | None = None
    issue_num: int | None = None
    branch: str | None = None
    duplicate: bool = False
    # The title actually used for the PR -- LLM-generated (from `generate_pr_summary()`'s
    # `title` key) when available and structurally valid, else `build_pr_title()`'s
    # deterministic fallback. Exposed so `final_phase.py`'s squash-merge message uses
    # the SAME title the PR itself carries, rather than the plan's own possibly-stale
    # one -- see `docs/ARCHITECTURE.md` on why both are LLM-generated now.
    title: str | None = None
    # The model's text for the PR section describing the change
    # (`pr_template.Fill.CHANGES`), split into lines -- `final_phase.py`'s
    # squash-merge message reuses this as its `body_lines` so the squash
    # commit describes what actually changed. `None` when the model wrote
    # none -- the squash body is then empty.
    body_lines: list[str] | None = None
    # `pr.title`: how `title` is shaped, so the squash message keeps it --
    # a `plain` title is the subject whole, colon and all.
    title_style: TitleStyle = TitleStyle.CONVENTIONAL


def _kebab(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "unit"


def resolve_type_subject(unit: PRUnit) -> tuple[str, str]:
    """`unit.unit_type`/`unit.title` -- already resolved from the plan
    document's own `## PR <index>: <title>` heading and `type:` line by
    `plan_compile.py`, so there is no diff-inference heuristic to run here
    the way a standalone invocation with no plan context would need. `unit_type` falls back to `"feat"` when the plan left it
    unset, matching `squash.build()`'s own default.
    """
    return unit.unit_type or "feat", unit.title


def _truncate_subject(prefix: str, subject: str) -> str:
    """Truncate `subject` at a word boundary so `prefix + subject` stays
    within `_TITLE_WIDTH_LIMIT` display columns -- hard-splitting an
    OVERLONG token (one wider than the whole budget on its own, not merely
    wider than whatever is left of it) by column into whatever budget
    remains, the same fallback `squash._wrap()` already applies -- its own
    `while display_width(word) > budget:` gate is the condition restored
    here. An earlier version of this function gated the hard-split on `out`
    being empty instead, which silently dropped a later overlong word
    rather than using the columns still available for it; a version after
    that dropped the gate entirely, which hard-split ANY word that merely
    didn't fit the remaining space -- turning ordinary prose truncation
    into mid-word cuts and breaking the word-boundary contract this
    docstring's first sentence states.

    An accumulation of nothing but periods/whitespace counts as no
    accumulation at all: `build_pr_title()`'s post-truncation strip erases
    exactly that text, so returning it yields an empty subject (`P2`) even
    though the caller supplied real content. A leading `...` token is the
    live case -- it fits the budget, the word after it does not, and the
    whole 93-column subject behind it is lost."""
    budget = _TITLE_WIDTH_LIMIT - _display_width(prefix)
    if _display_width(subject) <= budget:
        return subject
    out, used = "", 0
    for word in subject.split():
        sep = " " if out else ""
        added = _display_width(sep + word)
        if used + added <= budget:
            out += sep + word
            used += added
            continue
        # `word` overruns the budget. Punctuation held onto here would be
        # stripped back to `""` anyway, so spend its columns on `word`.
        if out and not _TITLE_TRAILING_PERIOD_RUN_RE.sub("", out):
            out, used, sep = "", 0, ""
            added = _display_width(word)
            if added <= budget:
                out, used = word, added
                continue
        if _display_width(word) > budget:
            head, head_used = "", 0
            for ch in sep + word:
                cw = _display_width(ch)
                if used + head_used + cw > budget:
                    break
                head += ch
                head_used += cw
            out += head
        break
    return out


def _sanitize_subject(subject: str) -> str:
    """The subject text `build_pr_title()` truncates -- stray `#N` prefix and
    trailing period run already removed. Shared with `title_identity()` so
    both agree on what "the whole subject" is: text the sanitizer erases was
    never going to reach the title, and must not read as truncation.

    Also collapses internal whitespace. One title is one line: an LLM
    `TITLE:` line with a second line under it (see `_title_from_summary()`)
    would otherwise keep its embedded newline all the way to
    `squash.build()`, where `guard()` rejects it as `T1`."""
    subject = _TITLE_HASH_PREFIX_RE.sub("", subject.strip())
    subject = " ".join(subject.split())
    return _TITLE_TRAILING_PERIOD_RUN_RE.sub("", subject)


def _title_prefix(unit_type: str, style: TitleStyle) -> str:
    if style is TitleStyle.PLAIN:
        return ""
    return f"{unit_type if unit_type in _CC_TYPES else 'feat'}: "


class TitleIdentity(Enum):
    """Whether a built title still identifies ONE unit.

    `UNIQUE` -- `build_pr_title()` kept the whole (sanitized) subject, so the
    title carries everything that distinguishes this unit's heading text.
    `TRUNCATED` -- the subject was cut at `_TITLE_WIDTH_LIMIT`, so two units
    whose subjects differ only past that column build the SAME title and the
    title is no longer an identity at all.
    """

    UNIQUE = "unique"
    TRUNCATED = "truncated"


def title_identity(
    unit_type: str, subject: str, style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> TitleIdentity:
    """Re-derives whether `build_pr_title(unit_type, subject, style)` had
    to truncate, without the caller keeping the pre-truncation text around."""
    sanitized = _sanitize_subject(subject)
    if _truncate_subject(_title_prefix(unit_type, style), sanitized) == sanitized:
        return TitleIdentity.UNIQUE
    return TitleIdentity.TRUNCATED


def build_pr_title(unit_type: str, subject: str, style: TitleStyle = TitleStyle.CONVENTIONAL) -> str:
    """Deterministic construction, sanitized the same way `squash.build()`
    sanitizes commit text -- never emits a leading `#N` or trailing period.
    `style` (`pr.title`) `CONVENTIONAL` opens with a recognized Conventional
    Commits type; `PLAIN` is the subject alone, its first letter upper-cased
    (`str.upper()` on that one character), `unit_type` unused. `subject` is truncated at
    a word boundary, if needed, so the whole title stays within
    `_TITLE_WIDTH_LIMIT` display columns.

    A subject that is nothing BUT trailing periods/whitespace (an LLM title
    line of `fix: ...`) has the period-run strip below erase it down to
    `""`. This function does not paper over that with a pre-strip fallback
    -- restoring the stripped text would just hand back the P3 violation
    (trailing period) this strip exists to remove. Callers that can still
    fall back to a different title source when the subject was punctuation-
    only (`_title_from_summary()`) must check for that BEFORE calling this
    function; a subject that reaches here empty-after-strip surfaces as a
    `""` subject (`validate_pr_meta()`'s P2), a stable, honest failure
    instead of a silently restored P3 title."""
    subject = _sanitize_subject(subject)
    if style is TitleStyle.PLAIN:
        subject = subject[:1].upper() + subject[1:]
    prefix = _title_prefix(unit_type, style)
    truncated = _truncate_subject(prefix, subject)
    # Truncation can land right after a word that itself ends in a period
    # (an abbreviation, a mid-subject clause) even though the untruncated
    # subject's own trailing period was already stripped above -- re-strip
    # so the returned title never ends in a period either way.
    truncated = _TITLE_TRAILING_PERIOD_RUN_RE.sub("", truncated)
    return prefix + truncated


@dataclass(frozen=True)
class PrSummary:
    """What `generate_pr_summary()`'s model wrote: an optional title and
    each section's text, keyed by `Section.key` (the heading case-folded).
    A section the model left out or left empty has no key; the body
    builders fall back for it alone."""

    title: str | None
    texts: dict[str, str]


class _Target(Enum):
    """Where a summary section's text goes, as the prompt names it."""

    SQUASH = "PR body, and the squash commit body"
    BOTH = "PR body and issue body"
    PR = "PR body"
    ISSUE = "issue body"


@dataclass(frozen=True)
class _AskedSection:
    """One section the summary prompt asks for, and where its text goes."""

    section: Section
    target: _Target

    @property
    def heading(self) -> str:
        return self.section.heading


def _summary_sections(template: BodyTemplate, issue_template: BodyTemplate | None) -> list[_AskedSection]:
    """The sections one summary dispatch writes: the PR template's, then
    the issue template's whose heading the PR template does not already
    have -- an issue section named like a PR section takes that section's
    text, so one change is described once. `## Plan reference` is never
    asked for: it is the unit's identity line, not the model's to write.
    The PR section describing the change is the squash commit body."""
    issue_keys = {s.key for s in issue_template.sections} if issue_template else set()
    squash_section = template.section_for(Fill.CHANGES)
    asked = [
        _AskedSection(
            s, _Target.SQUASH if s is squash_section else _Target.BOTH if s.key in issue_keys else _Target.PR,
        )
        for s in template.sections if s.fill is not Fill.REFERENCE
    ]
    pr_keys = {s.key for s in template.sections}
    for s in issue_template.sections if issue_template else ():
        if s.key not in pr_keys and s.fill is not Fill.REFERENCE:
            asked.append(_AskedSection(s, _Target.ISSUE))
    return asked


#: What each kind of section asks the model for, before the template's own
#: guidance. The squash body section's own rule is `_SQUASH_BODY_RULE`.
_FILL_ASKS = {
    Fill.PURPOSE: "why this change is needed -- plain prose, concise",
    Fill.VERIFICATION: (
        "how this change was verified -- cite the actual test/review evidence you find (test "
        "files, CI config, review artifacts), not a generic claim -- plain prose, concise"
    ),
    Fill.TEMPLATE: (
        "what this section asks for, as its guidance below describes, based on the actual "
        f"change -- or `{pr_template.EMPTY_TEXT}` when it asks for nothing this change has"
    ),
}

_SQUASH_BODY_RULE = (
    "what this PR actually changed, based on the diff/commits you just read. ONE change per "
    "line, each line a `- ` bullet under 100 display columns (a CJK glyph counts as two), each "
    "ending in a NOUN (`update`/`add`/`removal`) and never in a declarative verb "
    "(`updates`/`added`). These lines become the squash commit body verbatim, where "
    "`reasona.squash`'s B3/B8 check exactly that -- and nothing downstream can rewrite a verb "
    "ending for you"
)


def _section_brief(number: int, asked: _AskedSection) -> str:
    """One numbered section as the summary prompt describes it."""
    # Outside the squash body, a `CHANGES` section is only the template's
    # first one standing in for a missing `Changes` heading -- a position,
    # not a meaning -- so its own guidance says what it asks for.
    fill = asked.section.fill
    ask = (
        _SQUASH_BODY_RULE if asked.target is _Target.SQUASH
        else _FILL_ASKS[Fill.TEMPLATE] if fill is Fill.CHANGES
        else _FILL_ASKS[fill]
    )
    lines = [f"SECTION {number} -- `## {asked.heading}` ({asked.target.value}): {ask}."]
    if asked.section.guidance:
        lines += ["The template's guidance for this section (read it, do not copy it):", asked.section.guidance]
    return "\n".join(lines)


_SECTION_MARK_RE = re.compile(r"(?m)^[ \t]*===[ \t]*SECTION[ \t]+(\d+)[ \t]*===[ \t]*$")
_SECTIONS_END_RE = re.compile(r"(?m)^[ \t]*===[ \t]*END SECTIONS[ \t]*===[ \t]*$")
_TITLE_LINE_RE = re.compile(r"(?im)^[ \t]*TITLE[ \t]*:[ \t]*(?P<title>.*)$")


def _pr_summary_prompt(
    *, unit: PRUnit, plan_name: str, cc_types: frozenset[str], sections: list[_AskedSection], language: str,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> str:
    """Asks the dispatched role to describe what this unit's diff ACTUALLY
    did, not what the plan originally intended -- the two can diverge (a
    fix made mid-review, a scope correction), and the plan's own prose is
    only the starting intent, not necessarily the final shape of the
    change. See `generate_pr_summary()`'s docstring for why this exists.

    `sections` (`_summary_sections()`) come from the repository's templates:
    each is asked for by number, with the template's guidance (its
    checklist lines included), and the answer comes back as one numbered block per section
    (`_parse_pr_summary()`). `language` is `pr.language`, handed over as
    written. `title_style` (`pr.title`) is the TITLE line's shape."""
    count = len(sections)
    briefs = "\n\n".join(_section_brief(i, s) for i, s in enumerate(sections, 1))
    if title_style is TitleStyle.PLAIN:
        title_shape = (
            "the subject alone, no type prefix (no `feat:`/`fix:`) -- an imperative phrase opening "
            "with a capital letter, naming what changed (`Add rayon workspace dependency`), never a "
            "past-tense or declarative sentence (`Added rayon` / `This adds rayon`) -- the one line a "
            "squash subject keeps forever since it cannot be amended after the merge"
        )
        kept = "Keep code identifiers"
    else:
        title_shape = (
            "a single Conventional Commits line, `type: subject` -- type must be exactly one "
            f"of: {', '.join(sorted(cc_types))}; the subject is a NOUN PHRASE naming what changed "
            "(`add rayon workspace dependency`), never a sentence ending in a declarative verb "
            "(`adds rayon` / `changed the workspace`) -- the same rule the commit bullets follow, and "
            "the one a squash subject keeps forever since it cannot be amended after the merge"
        )
        kept = "Keep the `type:` prefix, code identifiers"
    shape = "\n".join([
        f"TITLE: <{title_shape}; under 60 chars, no trailing period, no leading `#N`, no `Closes #N` -- "
        "describing what this PR ACTUALLY did, based on the diff/commits you just read, not the plan's "
        "original title if it diverged>",
        *(f"=== SECTION {i} ===\n<the text for SECTION {i}>" for i in range(1, count + 1)),
        "=== END SECTIONS ===",
    ])
    return (
        "You are writing the title and description for a pull request this "
        "pipeline is about to open (and for its issue, where the repository asks for one), AND "
        "the commit message it will squash "
        "onto the default branch as (same title, one of the two carries a "
        "short body too -- your TITLE line drives both). Before you start: you will output "
        f"ONLY a TITLE line and {count} numbered section blocks -- nothing before or after; "
        "exact shape given again below. Look at the "
        "ACTUAL change in the current worktree -- `git log <base>..HEAD "
        "--oneline` and `git diff <base>...HEAD` (against this repo's "
        "default base branch) -- to see what this PR really did. If it "
        "diverged from the plan's original intent below, describe what "
        "actually happened, not the original plan.\n\n"
        f"The plan's own `## PR {unit.index}:` section for this unit "
        "(starting intent, for reference only):\n\n"
        f"{unit.section.strip() or '(no plan section)'}\n\n"
        f"Write the TITLE subject and every section in this language: {language}. {kept}, "
        "file paths, commands and quoted text exactly as they are.\n\n"
        "Never cite the plan by name or path, never a plan unit number (`PR 7`), never a local "
        "filesystem path (`/Users/...`, `~/...`), in the title or any section: the plan reference "
        "lives in the PR body's own section, and a line carrying one is dropped (an edit to the "
        "plan document itself is described without them).\n\n"
        "The sections, from the repository's own PR template (and issue template, where an "
        "issue is filed). This pipeline writes each `##` heading itself, so write only the text "
        "under it:\n\n"
        f"{briefs}\n\n"
        "Output exactly this, nothing before or after:\n\n"
        f"{shape}"
    )


def _parse_pr_summary(text: str, keys: list[str]) -> PrSummary | None:
    """The numbered blocks in `text`, each keyed by `keys[number - 1]` (the
    prompt's section order), tolerating prose around them -- real LLM
    output is not guaranteed to match a single rigid template. `None` when
    `text` holds no section block at all, the caller's one fallback
    condition for the whole summary. A block numbered outside `keys`, or
    left empty, is left out, so that section alone falls back; a number
    given twice keeps its last block.

    `title` is the last `TITLE:` line above the first block, `None` without
    one -- its own structural validity is re-checked by `validate_pr_meta()`/
    `repair_pr()` downstream, so a malformed or missing title just falls
    back to the deterministic `build_pr_title()`."""
    marks = list(_SECTION_MARK_RE.finditer(text))
    if not marks:
        return None
    end = _SECTIONS_END_RE.search(text, marks[-1].end())
    limit = end.start() if end else len(text)

    texts: dict[str, str] = {}
    for i, mark in enumerate(marks):
        stop = marks[i + 1].start() if i + 1 < len(marks) else limit
        number, body = int(mark.group(1)), text[mark.end():stop].strip()
        if 1 <= number <= len(keys) and body:
            texts[keys[number - 1]] = body

    titles = list(_TITLE_LINE_RE.finditer(text, 0, marks[0].start()))
    title = titles[-1].group("title").strip() if titles else None
    return PrSummary(title=title or None, texts=texts)


def generate_pr_summary(
    *, workdir: Path, unit: PRUnit, plan_name: str, model: ResolvedModel,
    rundir: str | Path, run_role_fn=None,
    stage_name: str | None = None, log_workdir: Path | None = None,
    template: BodyTemplate = pr_template.DEFAULT_PR, issue_template: BodyTemplate | None = None,
    language: str = config_file.PR_LANGUAGE_DEFAULT, title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> PrSummary | None:
    """Dispatch a role against THIS unit's own worktree to summarize what
    its diff/commits actually did, for the issue/PR bodies about to be
    created -- instead of dumping the plan's own pre-development prose
    verbatim (`build_pr_body()`'s old, and still fallback, behavior).

    **Why this exists.** A static template can only ever describe the
    plan's original INTENT (`unit.section`), never what the unit's diff
    actually ended up doing -- and the two are not guaranteed to match (a
    fix made mid-review can change scope, correct an approach, or touch
    something the plan didn't anticipate). An agent writes this summary at
    PR-creation time for exactly this reason (`docs/ARCHITECTURE.md` --
    gh-pr body generation).

    Reuses the `"backend"` role name (`role_preamble.DEV_ROLES`, same
    classification `reasona.agent.dispatch` uses for its dev-vs-review
    timeout split) rather than a new role of its own, for what is a
    text-summarization task well within `"backend"`'s existing remit.
    `label="pr_body"` keeps this dispatch's raw-output filename and
    `cycles_log` entry distinct from any other `"backend"` dispatch in the
    same cycle.

    Returns `None` -- never raises -- on any ORDINARY dispatch failure or
    unparsable output; `run_gh_pr()` falls back to `build_pr_body()`'s
    deterministic plan-section dump in that case, so a flaky/exhausted
    model never blocks PR creation outright. A section the output leaves
    out falls back alone (`pr_template.render()`). The optional `title`
    (see `_parse_pr_summary()`) similarly falls back to `build_pr_title()`
    when absent or structurally invalid -- `validate_pr_meta()`/
    `repair_pr()` catch that the same way they already catch any other
    title violation.

    `template` is the PR body's skeleton and `issue_template` the issue's,
    `None` when no issue is filed: one dispatch writes the sections of
    both (`_summary_sections()`), in `language` (`pr.language`), its title
    shaped by `title_style` (`pr.title`).

    `ModelUnavailableAbort` (PR 4's hard blocker) is the one exception this
    still lets through -- swallowing it here would turn "the configured
    model is confirmed unavailable, stop" into "PR body generation had a
    hiccup, fall back to the template", silently hiding the exact condition
    that exception exists to make loud.
    """
    if run_role_fn is None:
        from reasona.pr_cycle import run_role as run_role_fn
    sections = _summary_sections(template, issue_template)
    try:
        result = run_role_fn(
            workdir=workdir, role="backend", label="pr_body",
            phase="pr",
            prompt=_pr_summary_prompt(
                unit=unit, plan_name=plan_name, cc_types=_CC_TYPES, sections=sections, language=language,
                title_style=title_style,
            ),
            model=model, rundir=Path(rundir), cycle=1,
        )
    except ModelUnavailableAbort:
        raise
    except Exception:
        return None
    # Was never recorded to `cycles_log` at all before this -- a real,
    # pre-existing gap -- omitted when `stage_name` is not given (a caller
    # with no `cycles_log`-scoped identity to record under, e.g. a test).
    if stage_name:
        from reasona import cycles_log
        from reasona.finding_adapter import ReviewResult, RoleStatus

        cycles_log.record_dispatch(
            workdir=workdir, log_workdir=log_workdir or workdir, plan_name=plan_name, stage_name=stage_name,
            stage="gh-pr", cycle=1,
            role="pr_body", model=model,
            result=ReviewResult(role_status=RoleStatus.ERROR if result.error_detail else RoleStatus.COMPLETE),
            error_detail=result.error_detail,
            returncode=result.returncode, duration_seconds=result.duration_seconds,
            started_at=result.started_at, timed_out=result.timed_out,
        )
    if result.error_detail or not result.raw_output_path.is_file():
        return None
    text = result.raw_output_path.read_text(encoding="utf-8")
    return _scrub_summary(_parse_pr_summary(text, [s.section.key for s in sections]), plan_name)


def _scrub_summary(summary: PrSummary | None, plan_name: str) -> PrSummary | None:
    """`summary` with every plan reference and local path gone
    (`squash.scrub()`), once, since the PR body, the issue body and the squash
    body are all built from it. A section the scrub empties is left out, so
    it falls back like one the model never wrote. A title naming either is
    dropped, so `build_pr_title()`'s takes its place, rather than cut into a
    broken subject."""
    if summary is None:
        return None
    texts = {key: squash.scrub(text, plan_name) for key, text in summary.texts.items()}
    title = summary.title
    if title and squash.cites_plan(title, plan_name):
        title = None
    return PrSummary(
        title=squash.mask_local_paths(title) if title else None,
        texts={key: text for key, text in texts.items() if text.strip()},
    )


def scrub_pr_body(body: str, plan_name: str | None) -> str:
    """A whole PR body as `_scrub_summary()` and `pr_template.render()`
    leave its sections: every section but `## Plan reference` goes through
    `squash.scrub()` and loses its task-list boxes (`pr_template.unbox()`).
    That one names the plan on purpose -- it is the unit's identity line
    (`plan_unit_reference()`) -- so it loses only local paths. Whatever
    template the body follows, that section carries this heading
    (`pr_template.with_reference()`), compared case-insensitively."""
    out: list[str] = []
    for section in re.split(r"(?m)^(?=## )", body):
        heading = section.split("\n", 1)[0].strip().removeprefix("## ").strip()
        if section.startswith("## ") and heading.casefold() == pr_template.PLAN_REFERENCE.casefold():
            out.append(squash.mask_local_paths(section))
            continue
        text = section.rstrip("\n")
        out.append(pr_template.unbox(squash.scrub(text, plan_name)) + section[len(text):])
    return "".join(out)


def plan_unit_reference(plan_name: str, unit_index: str) -> str:
    """The exact `## Plan reference` line `build_pr_body()` writes for this
    unit -- an untruncated, per-unit identity fingerprint a PR/issue body
    carries that `build_pr_title()`'s title text does not: `build_pr_title()`
    truncates an overlong subject at `_TITLE_WIDTH_LIMIT`, so two units with
    different subjects that happen to share the same truncated prefix build
    the SAME title. `find_duplicate_pr()` and `orchestrate._shipped_on_github()`
    both need this to disambiguate a title match from an actual identity match.
    """
    return f"plan `{plan_name}` -- PR {unit_index}"


#: The `## Plan reference` line in every dash form a PR tool has been
#: seen to write, reduced to one canonical string before any identity
#: comparison. `plan_unit_reference()` still EMITS `--` and nothing here
#: changes that; this is about READING a line this project did not write.
#: Another PR tool used on the same repositories writes an em dash for the
#: same plans -- read byte-exactly, that line is not a reference at all (see `body_has_reference()` for what that
#: cost).
#:
#: Three tolerances, each with a reason and a limit:
#:
#: - **Any dash form, single `-` included.** The backticks delimit the plan
#:   name, so a name full of hyphens (`51-1-audit`) cannot be split by one.
#:   Without the backticks this would be unsafe, which is why they are
#:   required rather than optional here.
#: - **`plan`/`PR` case-insensitive**, since a model writing this line
#:   varies the case of a bare word. The plan NAME is not folded: it is an
#:   identifier taken from a file stem, and folding an identifier buys
#:   nothing while risking a collision between two plans that differ only
#:   in case. Folding the whole line would be broader; this reader is
#:   narrower on purpose.
#: - **Whitespace runs collapse**, so a double space around the dash is not
#:   a different reference.
_REF_LINE_RE = re.compile(
    r"^\s*plan\s+`(?P<plan>[^`]*)`\s*(?:—|–|--|-)\s*PR\s+(?P<index>\S+)\s*$",
    re.IGNORECASE,
)


def _canonical_reference(line: str) -> str | None:
    """`line` as one canonical reference string, or `None` when it is not a
    reference line at all."""
    parts = _reference_parts(line)
    return None if parts is None else f"plan `{parts[0]}` -- PR {parts[1]}"


def _reference_parts(line: str) -> tuple[str, str] | None:
    """`(plan_name, unit_index)` as written, or `None` when `line` is not a
    reference line.

    The two halves are kept apart because the callers below compare them
    separately: one knows the plan and the unit, another knows only the
    unit index. Folding them back into a single string first, then
    comparing that, is what hid the second case -- see
    `body_names_a_different_index()`.
    """
    m = _REF_LINE_RE.match(line)
    if m is None:
        return None
    return m.group("plan").strip(), m.group("index")


def body_has_reference(body: str, reference: str) -> bool:
    """Whether `reference` (a `plan_unit_reference()` line) is present in
    `body` as a WHOLE LINE, not merely a substring.

    Unit `1`'s reference (`plan `name` -- PR 1`) is a substring of unit
    `10`'s (`plan `name` -- PR 10`), and likewise `1` is a substring of
    `1.1` -- plain `in` matching would treat a different unit's PR body as
    this unit's own. `build_pr_body()` always writes the reference on its
    own line, so exact-line membership is the correct identity check.

    **Exact on everything except the dash.** Another PR tool used on the
    same repositories writes this same line with an em dash, and the comparison used to reject it --
    not as a DIFFERENT unit's reference, but as no reference at all, which
    routed the body into `_shipped_on_github()`'s legacy referenceless
    fallback. That fallback accepts a title match only while
    `title_identity()` is `UNIQUE`, so the two tools interoperated by
    accident and stopped doing so precisely where a unit's subject ran past
    `_TITLE_WIDTH_LIMIT`: the title reads `TRUNCATED`, the fallback
    refuses, and the unit is re-developed and shipped a second time even
    though its PR is already merged. Folding the dash makes the identity
    line do the job it exists for on both tools' bodies, and leaves the
    fallback for the genuinely referenceless bodies it was written for.
    """
    wanted = _canonical_reference(reference)
    return wanted is not None and any(
        _canonical_reference(line) == wanted for line in body.splitlines()
    )


def body_has_any_reference(body: str) -> bool:
    """Whether `body` carries a `plan_unit_reference()`-shaped line for ANY
    unit, not necessarily the one being checked against.

    `build_pr_body()` writes `plan_unit_reference("none", unit.index)` under
    `## Plan reference` when `plan_name` is falsy -- so that case still
    carries a per-unit reference and this function still returns `True` for
    it. No driver in this project reaches it any more (`--restart` used to,
    through a `resume=False` mode that no longer exists, ARCHITECTURE §3.111),
    but PRs written while it did are on GitHub and still get read. A body with
    NO reference line at all only remains possible for PRs written before
    that fallback was per-unit (a bare `none`); it is NOT evidence the PR
    belongs to a different unit, so the caller falls back to trusting the
    title match instead of rejecting it. Only a body that names a DIFFERENT
    unit's reference is real evidence of a mismatch.

    Splits `body` with `str.splitlines()` -- the same rule `body_has_reference()`
    uses -- and matches each line individually instead of `re.MULTILINE`
    against the whole string. `splitlines()` breaks on line boundaries (e.g.
    `\\x1c`-`\\x1e`, `\\x85`, `\\u2028/\\u2029`) that `re.MULTILINE`'s `^`/`$`
    do not treat as line breaks, so the two helpers disagreed on where a
    line starts and ended up building different truncated identities for
    the same body. One rule for both closes that gap.
    """
    return any(_canonical_reference(line) is not None for line in body.splitlines())


def body_names_a_different_unit(body: str, *references: str) -> bool:
    """Whether `body` carries a reference line for a unit that is NOT any of
    `references` -- the disqualifier callers use before falling back to a
    title match.

    **A plan name differing only in case is not a different unit.** The
    exact comparison in `body_has_reference()` is deliberately
    case-sensitive on the plan name (an identifier from a file stem, see
    `_REF_LINE_RE`), but "these are not the same identity" and "this is
    somebody else's identity" are different claims, and only the second one
    justifies refusing the title fallback. Treating a case-only difference
    as the second is how a correct PR gets disqualified -- no match, unit
    reads un-shipped, and an already-merged unit is developed and shipped
    again, which is the exact failure this line exists to prevent.

    So a case-only difference asserts only that THIS line cannot decide,
    which is true, and the fallback gets to try. As a three-way verdict:
    exact match `MATCH`, case-only `ABSENT`, other plan `MISMATCH`.
    """
    wanted = {_folded_parts(r) for r in references}
    return any(
        parts is not None and _folded(parts) not in wanted
        for parts in map(_reference_parts, body.splitlines())
    )


def _folded(parts: tuple[str, str]) -> tuple[str, str]:
    return parts[0].casefold(), parts[1].casefold()


def _folded_parts(reference: str) -> tuple[str, str]:
    parts = _reference_parts(reference)
    return _folded(parts) if parts is not None else (reference.casefold(), "")


def body_names_a_different_index(body: str, unit_index: str) -> bool:
    """Whether `body` carries a reference line for a unit index that is NOT
    `unit_index` -- `body_names_a_different_unit()`'s counterpart for the
    caller that knows the index but not the plan name.

    **Not folding an identifier is not the same as having no ambiguity
    about it.** That conflation is why this function did not exist: the two
    index-only call sites kept the old shape-only disqualifier on the
    reasoning that an unfolded index leaves nothing to relax. The opposite
    follows -- BECAUSE the index is compared exactly, `PR iv` fails to match
    unit `IV`, and the shape-only check then reads that failure as evidence
    of a different unit. Claim refused, fallback refused, duplicate PR
    opened: the same mirror `body_names_a_different_unit()` closes for the
    plan name, one field over.

    So a case-only index difference decides nothing here either, and the
    title fallback gets to try. The rule: compare identifiers exactly, and
    let a case-only ambiguity decide in neither direction.
    """
    wanted = unit_index.casefold()
    return any(
        parts is not None and parts[1].casefold() != wanted
        for parts in map(_reference_parts, body.splitlines())
    )


def body_has_reference_for_index(body: str, unit_index: str) -> bool:
    """Whether `body` carries a `plan_unit_reference()`-shaped line ending in
    `-- PR {unit_index}`, for ANY plan name -- the identity check available
    to a caller that knows `unit_index` but not `plan_name` -- a standalone
    `find_duplicate_pr()` call, and the PRs already on GitHub whose bodies a
    since-removed `--restart` mode wrote with no plan name
    (ARCHITECTURE §3.111).

    Narrower than `body_has_any_reference()` (any unit, any plan) and looser
    than `body_has_reference()` (this exact plan and unit): it rules out a
    title collision with a DIFFERENT unit's reference even when the plan
    name half of the identity is unavailable here.
    """
    suffix = f"-- PR {unit_index}"
    canonical = (_canonical_reference(line) for line in body.splitlines())
    return any(line is not None and line.endswith(suffix) for line in canonical)


def pr_changed_files(workdir: Path, pr_number: int) -> set[str]:
    """`gh pr view <number> --json files` -- the paths a merged PR actually
    touched, for `orchestrate._match_unit_pr()`'s body-reference fallback
    (see that function's own docstring): a title rewritten from the
    actual diff (`generate_pr_summary()`) can drift arbitrarily far from
    `build_pr_title()`'s plan-derived recomputation, so a reference-only
    match there corroborates against this instead of title agreement.
    Empty set (never raises) on a `gh` failure or unparsable output -- the
    caller then has no evidence to corroborate with and treats the
    candidate as unconfirmed, never as a reason to error the whole run
    over one fallback lookup.
    """
    code, out, _ = _shell.run(["gh", "pr", "view", str(pr_number), "--json", "files"], workdir, timeout=30, retries=2)
    if code != 0 or not out.strip():
        return set()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return set()
    if not isinstance(data, dict):
        return set()
    return {f["path"] for f in data.get("files", []) if f.get("path")}


def build_pr_body(
    *, issue_num: int | None, plan_name: str, unit: PRUnit, summary: PrSummary | None = None,
    template: BodyTemplate = pr_template.DEFAULT_PR,
) -> str:
    """`template`'s sections in order, then the `Closes #N` line P4 checks
    for. Without a repository template that is `## Changes`, `## Why we
    need this`, `## Test`, `## Plan reference`, `Closes #N`. `issue_num`
    `None` (`pr.issue` off) ends the body at the last section: the PR
    closes nothing.

    **The default's order and section set were measured, not chosen.**
    Over the 60 most recently merged PRs in one target repository: the
    first three appeared in 59, `## Plan reference` in only 39, and `Closes`
    sat at the top in 49 bodies and at the bottom in 10, with one missing it
    entirely. The shape restores the one that repository's early PRs used,
    with `Closes` last so the body reads as a description that ends by
    naming what it closes. A repository with a PR template of its own gets
    that template's sections instead (`pr_template.load_pr()`).

    **`## Plan reference` cites the plan by NAME and unit index, never by a
    `docs/plans/*.md` path.** A path goes stale when a plan is renamed or
    moved, and this function is not given the plan's location anyway, only
    its identity. `plan_name` falsy writes
    `plan_unit_reference("none", unit.index)` instead of a bare `none` --
    `unit.index` is still known even when `plan_name` is not, so the body
    keeps a per-unit identity line that `find_duplicate_pr()` and
    `orchestrate._shipped_on_github()` can match against a TRUNCATED title.
    Every template carries the section (`pr_template.with_reference()`).

    `summary`, when given (`generate_pr_summary()`'s parsed output), fills
    each section it wrote. A section it did not write -- or every section,
    without a summary -- falls back to what this pipeline knows without a
    model call (`_unit_fallbacks()`). Each section's text has its own
    headings demoted below `##`, so no text can add or reorder a section."""
    reference = plan_unit_reference(plan_name or "none", unit.index)
    return pr_template.render(
        template, written=_demoted_texts(summary),
        fallback={**_unit_fallbacks(plan_name, unit), Fill.REFERENCE: reference}, closes=issue_num,
    )


def _unit_fallbacks(plan_name: str, unit: PRUnit) -> dict[Fill, str]:
    """A section's text without a model: the unit's plan section as the
    change description, its title as the purpose, and the gates already
    passed as the verification. Always English -- `pr.language` reaches
    only text a model writes."""
    return {
        Fill.CHANGES: _demote_headings(squash.scrub(unit.section.strip(), plan_name) or unit.title),
        Fill.PURPOSE: f"Implements {unit.title}.",
        Fill.VERIFICATION: (
            "Verified by this pipeline's review/scan cycle and the plan's own executable "
            "acceptance criteria (ship_gate)."
        ),
    }


def _demoted_texts(summary: PrSummary | None) -> dict[str, str]:
    return {key: _demote_headings(text) for key, text in summary.texts.items()} if summary else {}


def build_issue_body(
    *, plan_name: str, unit: PRUnit, summary: PrSummary | None = None,
    template: BodyTemplate = pr_template.DEFAULT_ISSUE,
) -> str:
    """`template`'s sections, always all of them, always in order --
    without a repository issue template, `## Why we need this` /
    `## Changes` / `## Test` (`pr_template.DEFAULT_ISSUE`).

    Fed by the same parsed `summary` the PR body uses, so the issue and the PR
    never describe the change differently. Without one, the fallbacks say what
    this pipeline knows without a model call. An issue names no plan, so a
    template's `## Plan reference` section, if it has one, says `(none)`."""
    return pr_template.render(
        template, written=_demoted_texts(summary), fallback=_unit_fallbacks(plan_name, unit), closes=None,
    )


def _demote_headings(text: str, *, floor: int = 3) -> str:
    """Push any markdown heading in `text` below the skeleton's own level.

    The fallback path drops a plan unit's prose in verbatim, and that prose
    opens with its own `## PR <n>:` heading -- which lands as a sibling of
    the template's headings and splits the body into sections the
    template never declared. A model's text can carry one just the same.
    Demoting keeps the injected text as content of the section it was
    placed in, which is what it is.
    """
    out: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^(#{1,6})(\s+\S)", line)
        out.append(f"{'#' * max(floor, len(m.group(1)) + 1)}{m.group(2)}{line[m.end():]}"
                   if m else line)
    return "\n".join(out)


def _headings_in_order(body: str, template: BodyTemplate) -> bool:
    """Whether every `template` heading stands on a line of its own in
    `body`, spelled as the template spells it, in the template's order.
    Other headings may sit between them."""
    lines = body.splitlines()
    pos = 0
    for heading in template.headings():
        pattern = re.compile(rf"^## {re.escape(heading)}\s*$")
        found = next((i for i in range(pos, len(lines)) if pattern.match(lines[i])), None)
        if found is None:
            return False
        pos = found + 1
    return True


def validate_issue_meta(
    *, title: str, body: str, template: BodyTemplate = pr_template.DEFAULT_ISSUE,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> list[str]:
    """Independent re-derivation of the I1-I2 issue checks --
    never consults `build_issue_body()`'s own logic, the same
    `validate_pr_meta()` re-derives the PR body's rather than trusting it.
    Returns the violated check codes, `[]` if clean.

    **I1 re-checks the title against the exact `P1`-`P3`+`P10` rules**
    (same regexes, `_TITLE_MULTI_LINE_RE`, `_display_width()`, and width
    limit), collapsed into one code rather than four -- an issue title and
    a PR title are, in this pipeline, the exact same string
    (`run_gh_pr()`'s own `issue_title = title`), so there is one title
    here to fail, not four independent ones.

    **I2: every `template` heading, in order** (`_headings_in_order()`).
    `_demote_headings()` guarantees injected text never adds a heading of
    the template's level, so a match here is always the real section
    header, not prose that happens to contain the same words."""
    violations = []
    if (
        _TITLE_HASH_PREFIX_RE.match(title)
        or not _title_shape_ok(title, title_style)
        or _TITLE_TRAILING_PERIOD_RE.search(title)
        or _display_width(title) > _TITLE_WIDTH_LIMIT
    ):
        violations.append("I1")
    if not _headings_in_order(body, template):
        violations.append("I2")
    return violations


def _title_shape_ok(title: str, style: TitleStyle) -> bool:
    """`P2`/`I1`'s shape rule for `style`: one line of `<type>: <subject>`,
    or a plain subject."""
    if style is TitleStyle.PLAIN:
        return squash.plain_title_ok(title)
    return bool(_TITLE_CC_RE.match(title)) and not _TITLE_MULTI_LINE_RE.search(title)


def _title_from_summary(summary: PrSummary | None, style: TitleStyle = TitleStyle.CONVENTIONAL) -> str | None:
    """Extract and sanitize an LLM-proposed `TITLE:` line, splitting `type:
    subject` the same way a caller building one by hand would, then reusing
    `build_pr_title()`'s own sanitization (strip a stray `#N` prefix, a
    trailing period, an unrecognized type) rather than duplicating it.
    Returns `None` -- the caller's cue to keep the deterministic
    `build_pr_title()` title -- when `summary` has no title, the line has
    no `:` to split into type/subject at all, or the subject collapses to
    nothing once stripped of a leading `#N` prefix and trailing periods/
    whitespace the same way `build_pr_title()` strips it (`fix: ...`,
    `fix: #12 ...`) -- checking only the raw period-run case would miss a
    subject that is empty once the hash prefix is gone too, and hand
    `build_pr_title()` a subject that still collapses to `""` there.

    Under `style` `PLAIN` the whole line is the subject -- a colon in it is
    the subject's own (`Fix the parser: handle tabs`) -- and a Conventional
    Commits type the model wrote anyway is dropped (`squash.drop_type_prefix()`)."""
    if not summary or not summary.title:
        return None
    raw = summary.title.strip()
    if style is TitleStyle.PLAIN:
        cc_type, subject = "", squash.drop_type_prefix(raw)
    elif ":" not in raw:
        return None
    else:
        cc_type, _, subject = raw.partition(":")
    subject = subject.strip()
    stripped = _TITLE_HASH_PREFIX_RE.sub("", subject)
    stripped = _TITLE_TRAILING_PERIOD_RUN_RE.sub("", stripped)
    if not subject or not stripped:
        return None
    return build_pr_title(cc_type.strip().lower(), subject, style)


def validate_pr_meta(
    *, title: str, body: str, issue_num: int | None, template: BodyTemplate = pr_template.DEFAULT_PR,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> list[str]:
    """Independent re-derivation of the PR checks -- P1-P5, P9, P10 --
    never consults `build_pr_title()`/`build_pr_body()`'s own logic, the
    same `squash.guard()` re-derives `squash.build()`'s output rather than
    trusting it. Returns the violated check codes, `[]` if clean.

    `issue_num` is the issue the body must close, or `None` when the PR
    closes none (`pr.issue` off): P4 and P9 then do not apply, every other
    check does.

    **P5: every `template` heading, on a line of its own, in the template's
    order** (`_headings_in_order()`). `template` is the repository's PR
    template with `## Plan reference` in it (`pr_template.load_pr()`), the
    built-in four sections without one. Only the headings are checked, never
    what stands under them, so a PR with no plan behind it, writing `none`
    under `## Plan reference`, passes like any other. P6-P8 were the four
    fixed headings' own codes before the template decided them; their
    numbers are not reused.

    **P9 (`Closes #N` is the LAST non-blank line) is independent of P4**
    (`Closes #N` present, with the right N, ANYWHERE in the body) --
    `build_pr_body()` always places it last by construction, but nothing
    before this re-derived it, so a body assembled a different way (a
    future caller, a hand-edited repair) could satisfy P4 while still
    reading like a reference buried mid-description rather than the
    closing line.

    **P10 (title within `_TITLE_WIDTH_LIMIT` display columns)** has a
    number of its own so no code means two things.

    **P2 follows `title_style`** (`pr.title`): one line of `<type>: <subject>`,
    or a plain subject (`squash.plain_title_ok()`)."""
    violations = []
    if _TITLE_HASH_PREFIX_RE.match(title):
        violations.append("P1")
    if not _title_shape_ok(title, title_style):
        violations.append("P2")
    if _TITLE_TRAILING_PERIOD_RE.search(title):
        violations.append("P3")
    m = _BODY_CLOSES_RE.search(body)
    if issue_num is not None and (not m or int(m.group("n")) != issue_num):
        violations.append("P4")
    if not _headings_in_order(body, template):
        violations.append("P5")
    non_blank = [line.strip() for line in body.splitlines() if line.strip()]
    last_m = _BODY_CLOSES_LAST_LINE_RE.match(non_blank[-1]) if non_blank else None
    if issue_num is not None and (not last_m or int(last_m.group("n")) != issue_num):
        violations.append("P9")
    if _display_width(title) > _TITLE_WIDTH_LIMIT:
        violations.append("P10")
    return violations


#: What each `validate_pr_meta()` code means, said the way the rule itself
#: reads. The codes are this validator's own vocabulary: useful in a log,
#: useless to a role being asked to satisfy the rule, which is the state a
#: rejected `PR-DESCRIPTION-FIX` block leaves a dev fix cycle in. The
#: sentences below are kept beside the checks that produce them so the two
#: move together; the width limit is interpolated from its constant, and
#: P5's headings come from the template (`describe_pr_meta()`).
#: `P4` and `P9` come only from a PR that closes an issue (`pr.issue` on), so
#: a role correcting a PR without one is never told to add a `Closes` line.
_PR_META_CONDITIONS = {
    "P1": "the title must not open with a `#<number>` prefix",
    "P2": "the title must read `<type>: <subject>` on a single line",
    "P3": "the title must not end in a period",
    "P4": "the body must carry a `Closes #<N>` line for this PR's own issue",
    "P9": "the body's last non-blank line must be `Closes #<N>` for this PR's own issue",
    "P10": f"the title must fit within {_TITLE_WIDTH_LIMIT} display columns",
}
#: `P2` under `pr.title: plain`.
_PLAIN_TITLE_CONDITION = (
    "the title must be the subject alone on a single line -- no type prefix, opening with a capital letter"
)


def describe_pr_meta(
    codes: Collection[str], *, template: BodyTemplate = pr_template.DEFAULT_PR,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> str:
    """`validate_pr_meta()`'s codes as the conditions they stand for, joined
    for a sentence. A code with no entry is passed through as itself rather
    than dropped -- an unexplained code is still evidence, and silence is
    not. `template` names P5's headings, `title_style` P2's shape.

    `run_final_audit()` renders a refused `PR-DESCRIPTION-FIX` block's
    reason through this, so the refusal and the block instruction
    `role_prompt.fix_task()` prints describe the same rules in the same
    words."""
    said = {
        **_PR_META_CONDITIONS,
        "P2": _PLAIN_TITLE_CONDITION if title_style is TitleStyle.PLAIN else _PR_META_CONDITIONS["P2"],
        "P5": f"the body must keep these headings, each on its own line and in this order: {template.heading_list()}",
    }
    return "; ".join(said.get(code, code) for code in codes)


def _body_identifies_unit(body: str, reference: str, unit_index: str, identity: TitleIdentity) -> bool:
    """Whether a candidate PR body belongs to the unit `reference` names,
    given how much identity the matched title itself carries.

    A body that fails the exact `reference` match can still name THIS
    unit under the `none` plan identity -- `build_pr_body()` writes
    `plan_unit_reference("none", unit.index)` when a `--restart` run's
    ship stage calls it with `plan_name=None`, so a PR opened that way
    carries `none -- PR <unit_index>` rather than this call's real
    `plan_name -- PR <unit_index>`. That one alternative (`none`) is the
    only other line this caller can name, so the check is narrowed to
    those two exact references rather than any ` -- PR <unit_index>` suffix
    from another plan, the same way `orchestrate._shipped_on_github()`
    matches a merged PR's body before falling back to the referenceless/title-only check.
    """
    if body_has_reference(body, reference):
        return True

    none_reference = plan_unit_reference("none", unit_index)
    if body_has_reference(body, none_reference):
        return True

    # No reference naming a DIFFERENT unit -- only the title is left to go
    # on, and it is trustworthy only when it survived untruncated. A line
    # that matches this unit case-insensitively is not somebody else's
    # identity, so it does not block the fallback
    # (`body_names_a_different_unit()`).
    return identity is TitleIdentity.UNIQUE and not body_names_a_different_unit(
        body, reference, none_reference,
    )


def _body_identifies_unit_index(body: str, unit_index: str, identity: TitleIdentity) -> bool:
    """Same policy as `_body_identifies_unit()`, for the case `find_duplicate_pr()`
    knows `unit_index` but not `plan_name`: matches a reference line for
    THIS unit index regardless of which plan it names, instead of skipping
    body verification entirely."""
    if body_has_reference_for_index(body, unit_index):
        return True

    return identity is TitleIdentity.UNIQUE and not body_names_a_different_index(
        body, unit_index,
    )


def find_duplicate_pr(
    workdir: Path, *, title: str, plan_name: str | None = None, unit_index: str | None = None,
    identity: TitleIdentity = TitleIdentity.UNIQUE,
) -> tuple[int | None, str | None]:
    """Duplicate-PR guard: before creating anything, search open
    PRs for this unit's `<type>: <subject>` title, matching either that
    exact title or a PR whose title STARTS WITH it. Returns
    `(pr_number, pr_url)` on a match, else `(None, None)`.

    The prefix branch exists because `build_pr_title()` truncates an
    overlong subject at a word boundary -- a PR opened before that
    truncation existed (or a `--restart`-lost ledger's original PR) still
    carries the full, untruncated title on GitHub, which is always a
    prefix of the truncated title this run builds. Matching only the exact
    string would miss that PR and open a second one for the same unit; see
    `list_merged_pr_titles()` for the identical gap on the merged-PR path.

    Guards against `create_pr()`'s own idempotency check
    (`existing_pr_url()`, branch-scoped: "does THIS branch already have an
    open PR") missing a duplicate opened under a DIFFERENT branch for the
    SAME logical unit -- the case a `--restart` after a lost/cleared ledger
    can produce, when a prior run's PR still exists on GitHub but this
    run's ledger no longer remembers it.

    `title` alone is not a safe identity key: `build_pr_title()` truncates
    an overlong subject at a word boundary, so two DIFFERENT units in the
    same plan can build the identical title once truncated. When both
    `plan_name` and `unit_index` are given (the normal, plan-driven call),
    a title match is only treated as a real duplicate when the candidate
    PR's body also carries this unit's `plan_unit_reference()` line --
    `build_pr_body()` always writes it, untruncated. A body carrying THIS
    unit's index under the `none` plan still counts -- the exact
    `--restart` case below (`plan_name=None`, body cites `none
    -- PR <unit_index>`) can be the CANDIDATE PR here too, so
    `_body_identifies_unit()` also checks `plan_unit_reference("none",
    unit_index)` before giving up on the exact match, the same way
    `orchestrate._shipped_on_github()` does for a merged PR. A body
    carrying the same index under a different real plan does not count --
    only those two references belong to this unit, not any ` -- PR
    <index>` suffix from another plan.

    A caller can give `unit_index` without `plan_name` -- a standalone
    invocation, or one reading a PR body written by the since-removed
    `--restart` mode that shipped with no plan name (ARCHITECTURE §3.111).
    Dropping identity checking entirely in that case would over-trust the
    title match exactly where a truncated title makes it unsafe. When
    `plan_name` is absent but `unit_index` is known, this
    matches on the unit-index suffix of the reference line instead
    (`body_has_reference_for_index()`), regardless of which plan it names --
    narrower than title-only, even though the plan name half of the identity
    is unavailable here. Only with NEITHER given (a standalone invocation)
    does this fall back to title-only matching, the sole identity available.

    A body with NO reference line at all (`## Plan reference` / `none` --
    `build_pr_body()`'s own fallback when `plan_name` is falsy, e.g. a
    `--restart` run) is treated the same as "no plan context": the title
    match is accepted rather than rejected. Rejecting it would make
    `--restart`-created PRs permanently invisible to this guard, since they
    never carry their own reference line to match against. Only a body
    naming a DIFFERENT unit's reference is real evidence of a mismatch.

    That referenceless fallback rests entirely on the title being this
    unit's identity, so `identity` gates it: a `TRUNCATED` title is exactly
    the case where it is NOT -- two units of one plan whose subjects differ
    only past `_TITLE_WIDTH_LIMIT` build the same title, and accepting a
    referenceless body under it would report the OTHER unit's PR as this
    one's duplicate and skip creating this unit's PR entirely. Truncation
    only disables the fallback; a body carrying this unit's own reference
    still matches, because that line is untruncated. The default is
    `UNIQUE`, the correct reading for a standalone caller whose title is
    the whole subject; the plan-driven caller (`create_pr()`) derives it
    from the same `(unit_type, subject)` it built the title from.
    """
    code, out, _ = _shell.run(
        ["gh", "pr", "list", "--state", "open", "--search", f"{title} in:title",
         "--json", "number,title,url,body"],
        workdir, timeout=60, retries=2,
    )
    if code != 0 or not out.strip():
        return None, None
    try:
        items = json.loads(out)
    except json.JSONDecodeError:
        return None, None
    reference = plan_unit_reference(plan_name, unit_index) if plan_name and unit_index else None
    norm_title = " ".join(title.split())
    # Mirror of `orchestrate._shipped_on_github()`'s exact/prefix split:
    # `none -- PR <index>` carries strictly less identity than a referenceless
    # body, so it is accepted only for exact-key candidates. Prefix-derived
    # candidates (TRUNCATED title's prefix scan) must match the exact
    # `plan_unit_reference(plan_name, unit_index)` line, never `none`.
    exact_candidates: list[dict] = []
    prefix_candidates: list[dict] = []
    for item in items:
        item_title = item.get("title") or ""
        # Whitespace-normalized comparison: a heading with an accidental
        # double-space or trailing whitespace builds a single-space title,
        # but a GitHub-stored title can still carry the unnormalized form.
        # Comparing raw strings would miss an exact match and its prefix
        # fallback alike.
        norm_item_title = " ".join(item_title.split())
        if norm_item_title == norm_title:
            exact_candidates.append(item)
        elif identity is TitleIdentity.TRUNCATED and norm_item_title.startswith(norm_title):
            prefix_candidates.append(item)
        else:
            continue
    if reference is not None:
        none_reference = plan_unit_reference("none", unit_index)  # type: ignore[arg-type]
        for item in exact_candidates + prefix_candidates:
            body = item.get("body") or ""
            if body_has_reference(body, reference):
                return item.get("number"), item.get("url")
        for item in exact_candidates:
            body = item.get("body") or ""
            if body_has_reference(body, none_reference):
                return item.get("number"), item.get("url")
        for item in exact_candidates + prefix_candidates:
            body = item.get("body") or ""
            if identity is TitleIdentity.UNIQUE and not body_names_a_different_unit(
                body, reference, none_reference,
            ):
                return item.get("number"), item.get("url")
        return None, None
    elif unit_index:
        for item in exact_candidates:
            body = item.get("body") or ""
            if body_has_reference_for_index(body, unit_index):
                return item.get("number"), item.get("url")
        for item in exact_candidates + prefix_candidates:
            body = item.get("body") or ""
            if identity is TitleIdentity.UNIQUE and not body_names_a_different_index(
                body, unit_index,
            ):
                return item.get("number"), item.get("url")
        return None, None
    else:
        if exact_candidates + prefix_candidates:
            return (exact_candidates + prefix_candidates)[0].get("number"), (exact_candidates + prefix_candidates)[0].get("url")
        return None, None
def _list_pr_titles_by_state(
    workdir: Path, *, state: str, limit: int,
) -> dict[str, list[tuple[int, str, str]]]:
    """Shared fetch/parse core for `list_merged_pr_titles()` and
    `list_open_pr_titles()` -- title -> a list of `(pr_number, pr_url,
    pr_body)`, in ONE `gh pr list --state <state>` call. See
    `list_merged_pr_titles()`'s own docstring for why a list, not a single
    tuple, and why a batch fetch rather than a per-unit search.

    Empty dict (never raises) on an unreachable `gh`/empty result -- the
    caller degrades to "ledger is the only source of truth", the behavior
    before this existed.
    """
    code, out, _ = _shell.run(
        ["gh", "pr", "list", "--state", state, "--limit", str(limit), "--json", "number,title,url,body"],
        workdir, timeout=60, retries=2,
    )
    if code != 0 or not out.strip():
        return {}
    try:
        items = json.loads(out)
    except json.JSONDecodeError:
        return {}
    titles: dict[str, list[tuple[int, str, str]]] = {}
    for item in items:
        title = item.get("title")
        if not title:
            continue
        titles.setdefault(title, []).append(
            (item.get("number"), item.get("url"), item.get("body") or "")
        )
    return titles


def list_merged_pr_titles(workdir: Path, *, limit: int = 200) -> dict[str, list[tuple[int, str, str]]]:
    """B-4 (a scoped-down GitHub-state sweep): title -> a list of
    `(pr_number, pr_url, pr_body)` for every recently-merged PR carrying
    that exact title, in ONE `gh` call for a whole plan run. Keyed on each
    PR's own recorded title -- `orchestrate._shipped_on_github()` looks up
    this dict by the title THIS run builds, and falls back to scanning for
    a key that STARTS WITH it when no exact key exists, so a PR merged
    before `build_pr_title()` started truncating (whose recorded title is
    the full, untruncated subject) still matches.

    A list, not a single tuple, because `build_pr_title()` truncates an
    overlong subject -- two DIFFERENT units in the same (or a different)
    plan can legitimately merge PRs that build the same truncated title.
    Collapsing those into one dict entry would silently drop one of them;
    keeping every merged PR under its title lets `orchestrate._shipped_on_
    github()` disambiguate by body (`plan_unit_reference()`) instead of
    trusting the title alone as identity.

    Reused deliberately as a single batch fetch rather than a per-PR
    title-normalization + body-scoring heuristic AND rather than one
    `gh pr list` search per unit: this project's local
    `ledger.json` is a disk file, not context an LLM scheduler can lose to
    compaction, so the only real gap this closes is a LOST or
    `--restart`-cleared ledger re-developing a unit GitHub already shows as
    done -- an exact-title match against one batch listing is enough for
    that case, and costs the SAME one network round trip per run regardless
    of plan size (an N-unit plan making N separate `gh pr list --search`
    calls, every single run including a completely fresh one with nothing
    to find yet, was the wrong shape for what is meant to be a rare-path
    safety net, not a per-unit step).
    """
    return _list_pr_titles_by_state(workdir, state="merged", limit=limit)


def list_open_pr_titles(workdir: Path, *, limit: int = 200) -> dict[str, list[tuple[int, str, str]]]:
    """Same shape and fetch discipline as `list_merged_pr_titles()`, for
    OPEN PRs instead -- `orchestrate._open_pr_for_unit()`'s own source.

    A RUN never acts on what this returns beyond warning
    (`orchestrate.run_plan()`'s own docstring on why this never triggers an
    automatic resume): unlike a merged PR, where the only meaningful action
    is "skip, it's done", an open PR neither the ledger nor a local worktree
    knows about could be stale, abandoned, or a person's in-progress review
    -- there is no safe automatic action to take on it, only a safe
    automatic action to STOP and report it.

    `orchestrate.restart_units()` is the one exception, and it is not a run:
    `--restart` is the operator saying, explicitly, that this plan's
    unfinished work is to be discarded and redone. The judgment this
    function cannot make is then already made, so that path closes the PR
    (`close_pr()`) instead of reporting it.
    """
    return _list_pr_titles_by_state(workdir, state="open", limit=limit)


def close_pr(workdir: Path, pr_number: int, *, comment: str) -> tuple[bool, str]:
    """Close an open PR and delete the branch behind it, leaving `comment`
    on it to say why. Returns `(ok, detail)`.

    The branch goes with the PR deliberately. What calls this
    (`orchestrate.restart_units()`) then re-cuts the unit's worktree from
    `base` and develops it again under the SAME branch name; a surviving
    remote branch still carrying the discarded run's commits would make
    that unit's first push a non-fast-forward, and this project never
    force-pushes a unit branch (`final_phase.create_pr()` pushes with
    `git push -u origin HEAD`).

    The comment is what a person reading the closed PR later sees. Closing
    without one leaves a PR that appears to have been abandoned silently.
    """
    code, _, err = _shell.run(
        ["gh", "pr", "close", str(pr_number), "--delete-branch", "--comment", comment],
        workdir, timeout=60, retries=2,
    )
    if code != 0:
        return False, f"gh pr close failed: {err.strip()[:200]}"
    return True, "closed, branch deleted"


def find_duplicate_issue(
    workdir: Path, *, title: str, identity: TitleIdentity = TitleIdentity.UNIQUE,
) -> tuple[int | None, str | None]:
    """`find_duplicate_pr()`'s counterpart for the ISSUE half: before
    creating one, search OPEN issues for this title, matching either it
    exactly or an issue whose title starts with it. Returns
    `(issue_number, issue_url)` on a match, else `(None, None)`.

    The gap this closes: `--restart` drops the ledger, and the ledger is the
    only record that an issue was already created. Without this, restarting
    a run whose PR guard correctly re-adopts its existing PR still opens a
    SECOND issue for the same work -- and the re-adopted PR's body is then
    rewritten to close the new one, orphaning the first.

    Identity is the title and nothing else. Unlike a PR body, an issue body
    carries no reference line to disambiguate with -- `build_issue_body()`
    names neither the plan nor the unit number, so an issue has no
    fingerprint at all.
    That makes `identity` load-bearing rather than advisory -- a `TRUNCATED`
    title is shared by every unit of a plan whose subjects differ only past
    `_TITLE_WIDTH_LIMIT`, and adopting one of those would have this unit's
    PR close a DIFFERENT unit's issue. Refused outright in that case: a
    duplicate issue is untidy, closing the wrong one is a defect.
    """
    if identity is TitleIdentity.TRUNCATED:
        return None, None
    code, out, _ = _shell.run(
        ["gh", "issue", "list", "--state", "open", "--search", f"{title} in:title",
         "--json", "number,title,url"],
        workdir, timeout=60, retries=2,
    )
    if code != 0 or not out.strip():
        return None, None
    try:
        items = json.loads(out)
    except json.JSONDecodeError:
        return None, None
    norm_title = " ".join(title.split())
    for item in items:
        candidate = " ".join(str(item.get("title") or "").split())
        # Same exact-or-prefix split `find_duplicate_pr()` applies, and for
        # the same reason: an issue opened before `build_pr_title()`
        # truncated this subject still carries the full text on GitHub,
        # which is always a prefix of the title this run builds.
        if candidate == norm_title or candidate.startswith(norm_title):
            return item.get("number"), item.get("url")
    return None, None


def create_issue(workdir: Path, *, title: str, body: str) -> tuple[int | None, str]:
    code, out, err = _shell.run(
        ["gh", "issue", "create", "--title", title, "--body", body], workdir, timeout=120,
    )
    if code != 0:
        return None, f"gh issue create failed: {err.strip()[:200]}"
    # `gh issue create` prints the issue URL on its last stdout line.
    line = out.strip().splitlines()[-1] if out.strip() else ""
    m = re.search(r"/issues/(\d+)\s*$", line)
    if not m:
        return None, f"could not parse issue number from gh output: {line[:200]!r}"
    return int(m.group(1)), "issue created"


def branch_name(issue_num: int, subject: str) -> str:
    """`branch_name = issue/<NUM>-<kebab-case-summary>`.

    The one definition. Target repositories enforce this shape in CI (a
    `check-branch-name` workflow with an `^issue/[0-9]+(-[a-z0-9-]+)?$`
    allow-list is the case that made it matter), so a second spelling
    anywhere is a PR that cannot pass and, for a document PR, cannot be
    repaired either -- the fix role may only edit the document, never the
    branch it sits on. `ship_plan.run_ship_plan()` calls this too.
    """
    return f"issue/{issue_num}-{_kebab(subject)}"


#: The reverse of `branch_name()` -- `issue_num_from_branch()`'s own match.
_BRANCH_ISSUE_RE = re.compile(r"^issue/(\d+)(?:-|$)")


def issue_num_from_branch(branch: str) -> int | None:
    """The issue number encoded in a checked-out `issue/<N>-<slug>` branch,
    or `None` when `branch` does not carry that shape (not yet renamed onto
    it, or a branch this pipeline never created). The live counterpart to
    `branch_name()`: given a branch this project renamed onto, recovers the
    number `rename_branch_for_pr()` put there, without threading it down
    from the call that created it."""
    m = _BRANCH_ISSUE_RE.match(branch)
    return int(m.group(1)) if m else None


#: Serializes `git branch -m` across one run's unit threads. Every unit
#: worktree shares the main checkout's `.git`, and git moves a renamed
#: branch's reflog through the one fixed path `.git/logs/refs/
#: .tmp-renamed-log` -- even for a rename to the same name. Units shipping
#: in the same second collided there (`unable to move logfile`), the same
#: shape as `worktree._WORKTREE_ADD_LOCK`.
_BRANCH_RENAME_LOCK = threading.Lock()

#: The file lock in the git common dir that serializes `git branch -m`
#: across processes: two runs on one repository (two plans at once) share
#: that reflog temp file too, and `_BRANCH_RENAME_LOCK` cannot see the other
#: process.
_BRANCH_RENAME_LOCK_FILE = "reasona-branch-rename.lock"


def _git_common_dir(workdir: Path) -> Path | None:
    """The `.git` every worktree of this repository shares, or None outside
    a repository."""
    code, out, _err = _shell.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], workdir, timeout=30)
    if code != 0 or not out.strip():
        return None
    return Path(out.strip())


@contextlib.contextmanager
def _branch_rename_lock(workdir: Path):
    """Hold the rename lock for this process's threads and, in a repository,
    for every other process using the same `.git`."""
    with _BRANCH_RENAME_LOCK:
        common_dir = _git_common_dir(workdir)
        if common_dir is None:
            yield
            return
        with open(common_dir / _BRANCH_RENAME_LOCK_FILE, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def rename_branch_for_pr(workdir: Path, *, issue_num: int, subject: str) -> tuple[str | None, str]:
    """`git branch -m issue/<N>-<slug>` -- always the rename path (see
    module docstring on why `checkout -b` never applies here). A branch
    already so named -- a resumed unit -- is left as it is."""
    branch = branch_name(issue_num, subject)
    if final_phase._current_branch(workdir) == branch:
        return branch, "branch already named"

    with _branch_rename_lock(workdir):
        code, out, err = _shell.run(["git", "branch", "-m", branch], workdir, timeout=30)
    if code != 0:
        return None, f"git branch -m failed: {(err or out).strip()[:200]}"
    return branch, "branch renamed"


def _view_meta(workdir: Path, *, kind: str, ref: str) -> tuple[str, str, str]:
    """`gh <kind> view <ref> --json title,body` -- the actual, current
    title/body of the edited object, as GitHub itself now has it. A repair
    loop that re-validates the local `title`/`body` strings it was CALLED
    with instead is checking that Python still holds the value it already
    held, not that `gh ... edit` actually landed it -- the same string
    trivially reproduces the same violation on every attempt, and any
    attempt after the first is dead weight. Returns `("", "", <reason>)` on
    a `gh` failure or unparsable JSON -- the caller treats that as "could not
    confirm the repair," not as a clean result."""
    code, out, err = _shell.run(["gh", kind, "view", ref, "--json", "title,body"], workdir, timeout=30, retries=2)
    if code != 0:
        return "", "", f"gh {kind} view failed: {err.strip()[:200]}"
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return "", "", f"gh {kind} view returned unparsable output: {out.strip()[:200]!r}"
    # Valid JSON of the wrong shape (`null`, `[]`, a bare string) parses
    # cleanly and then has no `.get()` -- an AttributeError out of a
    # confirmation read, which every caller here treats as "could not
    # confirm", never as a crash.
    if not isinstance(data, dict):
        return "", "", f"gh {kind} view returned no object: {out.strip()[:200]!r}"
    return data.get("title", ""), data.get("body", ""), ""


#: `role_prompt.fix_task()`'s own `PR-DESCRIPTION-FIX` block, when `pr_url`
#: is given: dev's proposed correction for a finding about the PR's own
#: title or body, ending its final message. `re.DOTALL` so `BODY:` may span
#: several lines; the last match wins, the same tolerance
#: `fix_account.parse()` gives a model that revises its own answer mid-
#: message. `TITLE:` itself is bounded by `[ \t]*`, not `\s*` -- under
#: `re.DOTALL`, `\s*` also eats the newline after an EMPTY title, so the
#: title capture (needing at least one character) then has to swallow the
#: literal `BODY:` line hunting for one, and the whole block fails to
#: match instead of parsing an empty title `validate_pr_meta()` can refuse
#: with a reason.
_DESCRIPTION_FIX_RE = re.compile(
    r"===\s*PR-DESCRIPTION-FIX\s*===\s*\n"
    r"TITLE:[ \t]*(?P<title>.*?)[ \t]*\n"
    r"BODY:\s*\n?"
    r"(?P<body>.*?)"
    r"\n?\s*===\s*END PR-DESCRIPTION-FIX\s*===",
    re.DOTALL,
)


def parse_description_fix(text: str) -> tuple[str, str] | None:
    """`(title, body)` from dev's `PR-DESCRIPTION-FIX` block in `text` --
    dev's own raw output for one fix dispatch -- or `None` when no block is
    present, the ordinary case: most fix cycles correct code, not the
    description.

    This is data, not a verdict: the caller (`final_phase.run_final_audit()`)
    runs `validate_pr_meta()` on whatever comes back BEFORE writing it and
    `repair_pr()` re-validates the PR's ACTUAL post-edit state after, rather
    than trusting `title`/`body` here directly -- see
    `role_prompt.fix_task()`'s own docstring on what is and is not trusted
    from this block.

    Nothing here judges the CONTENT, deliberately, and the caller's
    pre-write check is what that leans on. The unfilled template from the
    prompt (`TITLE: <corrected title, one line>`) parses as cleanly as a
    real answer, and what stops it reaching the PR is `validate_pr_meta()`
    refusing a title of that shape; a change that drops the pre-write check
    has to put an equivalent one somewhere.
    """
    matches = list(_DESCRIPTION_FIX_RE.finditer(text))
    if not matches:
        return None
    m = matches[-1]
    return m.group("title").strip(), m.group("body").strip()


def repair_pr(
    workdir: Path, *, pr_url: str, title: str, body: str, issue_num: int | None,
    max_attempts: int = MAX_PR_REPAIR_ATTEMPTS,
    expected: tuple[str, str] | None = None,
    owned: list[tuple[str, str]] | None = None,
    template: BodyTemplate = pr_template.DEFAULT_PR,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> tuple[bool | None, str]:
    """Push the correctly-built title/body via `gh pr edit` (never
    `gh pr create` again), re-validating after each attempt against the
    PR's actual post-edit state (`gh pr view`), not the local `title`/`body`
    this function was called with -- see `_view_meta()`. Bounded -- still
    failing after `max_attempts` is reported to the caller as `blocked`, not
    retried forever. A failed confirmation read spends an attempt like any
    other -- absorbing a transient `gh` failure is what the budget is for,
    and `run_gh_pr()`'s own detection reads treat the same failure as
    "could not confirm," never as a verdict.

    `expected`, when given, is the title/body baseline `title`/`body` were
    composed against (`final_phase._apply_description_fix()`'s own
    `current`), and it guards EVERY `gh pr edit` this call makes, not only
    the first. Before each one the PR is read and classified, and the
    classification differs before and after this call's own first
    confirmed write:

    - before any write of this call's has landed: still `expected` --
      nothing has changed yet, write; anything else -- a third party's
      pair (an operator's own edit, landing before this call ever wrote)
      -- nothing is written, and the return is `(None, <reason>)`;
    - after a write of this call's has landed: exactly the requested pair
      -- the write is on the PR: validate it, and write again only if it
      violates. `expected` reappearing is NOT treated as still-safe here,
      even though it is the same value that was safe to write over before
      the first write: an operator can restore that exact baseline between
      two attempts, and writing over it a second time would silently
      discard the restoration. So `expected` reappearing, or any other
      pair that is not the exact requested one -- including what a
      confirmation read shows right after one of this call's own edits,
      when it differs from what was just requested -- is third-party/
      ambiguous once this call has written -- nothing more is written, and
      the return is `(False, <reason>)`, never `(None, ...)`: a write this
      call made may be what the PR now carries, so the state is unsafe,
      not untouched.

    `(None, ...)` therefore means "the PR carries nothing this call put
    there", which is true only for a pre-mutation guard refusing before
    `gh pr edit` was ever invoked on this attempt -- the `expected`-baseline
    checks above, or a confirmation read that fails before the first landed
    edit; `final_phase._apply_description_fix()` relies on `None` to skip
    `_settle_failed_repair()`'s restore, which would otherwise put the old
    baseline over an edit this call never made. Once `gh pr edit` has been
    invoked, nothing is `None` again, landed or not: a nonzero exit does
    not prove the mutation never reached GitHub -- the client can time out
    or lose the response after the edit already applied -- so a `gh pr
    edit` failure, an unconfirmed read, or a confirmed read that differs
    from the exact pair this call requested -- right after its own edit --
    is `False`, because this call's own write may be what the PR now
    carries and only the exact requested pair is ever attributable to it.
    Without `expected`, the loop is the unguarded one `run_gh_pr()` and
    `ship_plan` rely on to repair a pair they built themselves.

    `owned`, when given, is filled in place with every pair this call
    counts as its own doing. With `expected` (the guarded path above),
    that is the exact requested pair alone: a confirmation read that
    differs from it is ambiguous, per the classification above, and the
    call stops rather than count it as owned. Without `expected`, there is
    no operator baseline to protect, so the requested pair and whatever a
    confirmation read showed right after one of its edits both count
    (GitHub can store a pair that differs from the one sent). A `False`
    return leaves the PR in one of those states or in a third party's, and
    only this list can tell them apart afterwards: `final_phase.
    _settle_failed_repair()` restores over a pair in it, and refuses any
    other. Passed as a list rather than returned so every caller that
    unpacks `ok, reason` keeps its shape."""
    violations: list[str] = []
    view_reason = ""
    ours: list[tuple[str, str]] = owned if owned is not None else []
    if (title, body) not in ours:
        ours.append((title, body))
    wrote = False
    for attempt in range(1, max_attempts + 1):
        if expected is not None:
            live_title, live_body, live_reason = _view_meta(workdir, kind="pr", ref=pr_url)
            live = (live_title, live_body)
            if live_reason:
                if not wrote:
                    return None, f"could not confirm the expected baseline before writing: {live_reason}"
                return False, f"could not re-read the PR before repair attempt {attempt}: {live_reason}"
            if wrote:
                # `expected` reappearing here is not "nothing has landed" --
                # this call already wrote once, so the baseline coming back
                # means an operator restored it between attempts, and it is
                # exactly as third-party as any other pair we did not write.
                if live in ours:
                    violations = validate_pr_meta(
                        title=live_title, body=live_body, issue_num=issue_num, template=template,
                        title_style=title_style,
                    )
                    if not violations:
                        return True, f"repaired after {attempt - 1} attempt(s)"
                else:
                    return False, (
                        "the PR changed to a title/body this repair did not write, between two "
                        "repair attempts -- stopping without overwriting it"
                    )
            elif live != expected:
                return None, (
                    "stale baseline: the PR no longer carries the title/body this correction was "
                    "composed against"
                )
        code, _, err = _shell.run(
            ["gh", "pr", "edit", pr_url, "--title", title, "--body", body], workdir, timeout=60,
        )
        if code != 0:
            # A nonzero exit does not prove this edit never reached GitHub
            # -- the client can time out or lose the response after the
            # write already landed -- so the mutation this call just
            # attempted is uncertain, never provably a no-op. `None` is
            # reserved for a refusal before `gh pr edit` was ever invoked
            # (the `expected`-guard checks above); once the mutation itself
            # has been attempted, only `False` is safe.
            return False, f"gh pr edit failed (attempt {attempt}): {err.strip()[:200]}"
        wrote = True
        actual_title, actual_body, view_reason = _view_meta(workdir, kind="pr", ref=pr_url)
        if view_reason:
            continue
        if expected is not None and (actual_title, actual_body) != (title, body):
            # An operator can edit in the window between this call's own
            # `gh pr edit` and this confirmation read, and a pair that
            # differs from what was requested cannot be told apart from
            # that: it is not necessarily GitHub normalizing this call's
            # own write. Only the exact requested pair is attributable
            # here, so anything else is third-party/ambiguous -- stop
            # without counting it as owned and without writing again.
            # `gh pr edit` just succeeded, so `None` (reserved for a path
            # that never wrote) would read this as untouched when a write
            # may in fact be sitting on the PR right now -- `False` carries
            # that to `_settle_failed_repair()` instead of skipping it.
            return False, (
                "the PR reads differently than the title/body this call requested right after "
                "its own edit -- an operator edit may have landed before this confirmation read, "
                "so it was not counted as this call's own"
            )
        # Outside the guarded path there is no baseline to protect
        # (`run_gh_pr()`/`ship_plan` repairing a pair they just built), so
        # what GitHub shows right after this call's own edit is still this
        # call's doing, even where it differs from the requested pair.
        if (actual_title, actual_body) not in ours:
            ours.append((actual_title, actual_body))
        violations = validate_pr_meta(
            title=actual_title, body=actual_body, issue_num=issue_num, template=template,
            title_style=title_style,
        )
        if not violations:
            return True, f"repaired after {attempt} attempt(s)"
    if view_reason:
        return False, f"{view_reason} (after {max_attempts} repair attempt(s))"
    return False, f"pr-meta violation persisted after {max_attempts} repair attempt(s): {violations}"


def restore_pr_meta(
    workdir: Path, *, pr_url: str, title: str, body: str,
    max_attempts: int = MAX_PR_REPAIR_ATTEMPTS,
    rejected: tuple[str, str] | None = None,
) -> tuple[bool, str]:
    """Put an EXACT title/body back on the PR and confirm that pair is what
    GitHub now holds. `(True, <reason>)` only on a confirmed match.

    Deliberately not `repair_pr()`, and deliberately not validating: this
    restores a state the PR already had, which may be the very state a
    finding was raised about, so `validate_pr_meta()` would refuse to put
    back what was there and leave the PR holding a description nobody
    chose. What must be verified here is identity, not format -- the PR
    reads exactly as it did before the write being undone.

    The caller is `final_phase._apply_description_fix()`, undoing a write
    `repair_pr()` made before it rejected its own result: `gh pr edit` runs
    first and the validation second, so a refused repair can leave the
    edited pair on the PR. Bounded by the same `MAX_PR_REPAIR_ATTEMPTS`
    budget for the same reason -- a transient `gh` failure is worth another
    try, an unrecoverable one is the caller's problem to report, and this
    never loops forever.

    `rejected`, when given, is the pair this restore is undoing --
    `final_phase._settle_failed_repair()`'s own fresh read of what the PR
    holds right now -- and it guards EVERY write this call makes, not only
    the first. Before each attempt the PR is read: already `title`/`body`
    is a confirmed restore with nothing to write; still `rejected`, with
    this call never yet having attempted a mutation, is the one state this
    call may write over; anything else, or an unreadable answer, stops the
    loop without writing, as `(False, <reason>)`, which the caller treats
    as `_DESC_UNSAFE` rather than a confirmed restore.

    That `rejected` check alone is an ABA hole once this call has attempted
    a `gh pr edit`, landed or not: `wrote` marks the attempt itself, set
    before the exit code is even checked, because a nonzero exit does not
    prove the edit never reached GitHub -- the client can time out or lose
    the response after the write already landed, the same uncertainty
    `repair_pr()` treats the same way. Once `wrote` is `True`, a live read
    of `rejected` reappearing on a later attempt is no longer "still hasn't
    been restored" -- it can only be an operator deliberately putting that
    exact pair back after this call's own attempt may have landed, which is
    a decision to leave alone, not a stale state safe to overwrite again.
    So after `wrote`, anything other than the confirmed `title`/`body`
    target stops the loop as unsafe, `rejected` included.
    """
    reason = "no attempt was made"
    wrote = False
    for attempt in range(1, max_attempts + 1):
        if rejected is not None:
            live_title, live_body, live_reason = _view_meta(workdir, kind="pr", ref=pr_url)
            if live_reason:
                return False, (
                    f"could not confirm the write being undone before restore attempt {attempt}: "
                    f"{live_reason}"
                )
            live = (live_title, live_body)
            if live == (title, body):
                return True, f"restored after {attempt - 1} attempt(s)"
            if wrote:
                return False, (
                    "a previous restore attempt's edit may have already landed, and what the PR "
                    "reads now cannot be told apart from an operator putting the prior pair back "
                    "deliberately -- stopping without writing over it again"
                )
            if live != rejected:
                return False, (
                    "the PR no longer carries the write being undone, so restoring now could "
                    "overwrite an unrelated change"
                )
        # A nonzero exit below does not prove this edit never reached
        # GitHub -- the client can time out or lose the response after the
        # write already landed -- so this call's state is uncertain from
        # the moment the mutation is attempted, not only once it succeeds;
        # the `rejected` guard above must refuse another write on the next
        # attempt even when `gh pr edit` itself reports failure.
        wrote = True
        code, _, err = _shell.run(
            ["gh", "pr", "edit", pr_url, "--title", title, "--body", body], workdir, timeout=60,
        )
        if code != 0:
            reason = f"gh pr edit failed (attempt {attempt}): {err.strip()[:200]}"
            continue
        actual_title, actual_body, view_reason = _view_meta(workdir, kind="pr", ref=pr_url)
        if view_reason:
            reason = view_reason
            continue
        if (actual_title, actual_body) == (title, body):
            return True, f"restored after {attempt} attempt(s)"
        reason = "the PR still does not read as it did before the write"
    return False, f"{reason} (after {max_attempts} restore attempt(s))"


def repair_issue(
    workdir: Path, *, issue_num: int, title: str, body: str,
    max_attempts: int = MAX_PR_REPAIR_ATTEMPTS,
    template: BodyTemplate = pr_template.DEFAULT_ISSUE,
    title_style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> tuple[bool, str]:
    """Push the correctly-built title/body via `gh issue edit`, re-validating
    after each attempt against the issue's actual post-edit state
    (`gh issue view`), not the local `title`/`body` this function was called
    with -- see `_view_meta()`. The same bounded, best-effort loop
    `repair_pr()` runs for the PR, reusing `MAX_PR_REPAIR_ATTEMPTS`
    unchanged: one repair-attempt budget for both kinds of bounded
    `gh ... edit` loop, not a second counter of its own. A failed
    confirmation read spends an attempt rather than ending the loop, for
    the reason given in `repair_pr()`."""
    violations: list[str] = []
    view_reason = ""
    for attempt in range(1, max_attempts + 1):
        code, _, err = _shell.run(
            ["gh", "issue", "edit", str(issue_num), "--title", title, "--body", body], workdir, timeout=60,
        )
        if code != 0:
            return False, f"gh issue edit failed (attempt {attempt}): {err.strip()[:200]}"
        actual_title, actual_body, view_reason = _view_meta(workdir, kind="issue", ref=str(issue_num))
        if view_reason:
            continue
        violations = validate_issue_meta(
            title=actual_title, body=actual_body, template=template, title_style=title_style,
        )
        if not violations:
            return True, f"repaired after {attempt} attempt(s)"
    if view_reason:
        return False, f"{view_reason} (after {max_attempts} repair attempt(s))"
    return False, f"issue-meta violation persisted after {max_attempts} repair attempt(s): {violations}"


#: What the pre-PR full-CI gate tells a fix dispatch it is looking at.
#: Deliberately different from `SYNC_CI_FIX_LEAD`/`CYCLE0_CI_FIX_LEAD`: by
#: the time this runs the unit has already passed review, scan, sync and
#: final audit, so the instruction is "the accumulated work does not build
#: or test clean", not "the thing you just committed does not".
PRESHIP_CI_FIX_LEAD = (
    "Everything this unit has accumulated does not pass this project's FULL "
    "CI check, which runs once here before a PR is opened. Review, scan and "
    "the final audit have all already passed, so what the output below names "
    "is something none of them look at -- a test that only fails under the "
    "full suite, or one whose result depends on timing or load. Fix it in "
    "place, then stage and commit. Do not re-run the CI command yourself; it "
    "runs again after you return."
)


def _base_failure_reason(
    full_ci: ci_gate.CiRun, *, workdir: Path, log_workdir: Path, plan_name: str, base: str,
    command: str | None, timeout: int, stage_name: str, rundir: str | Path | None,
) -> str | None:
    """The block reason when the base fails the pre-PR CI where the unit
    does, so no fix round is spent on it; `None` otherwise -- a pass, a run
    that did not finish, or a base that could not be run (`base_ci.py`)."""
    if full_ci.outcome is not ci_gate.CiOutcome.FAIL or not command:
        return None
    # The host failed it: that says nothing about whose code did, and a
    # base run minutes later finds a host already recovered (§3.344).
    # `ci_fix.run_rounds()` runs it again instead.
    if full_ci.host_fault:
        return None

    console.report(stage_name, "gh-pr: full CI failed -- running it on the base to tell whose failure it is")
    answer = base_ci.run_on_base(
        workdir, repo_workdir=log_workdir, plan_name=plan_name, base=base, command=command, timeout=timeout,
    )
    if answer is None:
        return None

    sha, base_run = answer
    if not base_ci.shares_failure(full_ci, base_run):
        console.report(stage_name, f"gh-pr: the base {sha[:12]} does not fail it -- the failure is the unit's")
        return None
    return (
        f"full CI {ci_fix.block_summary(full_ci, Path(rundir) if rundir else None)} -- the base {sha[:12]} "
        "fails the same check, so no fix is dispatched here: fix the base, then resume"
    )


def _unit_issue(
    *, workdir: Path, log_workdir: Path, stage_name: str, unit: PRUnit, plan_name: str | None,
    title: str, summary: PrSummary | None, identity: TitleIdentity, repair_attempts: int,
    template: BodyTemplate, title_style: TitleStyle,
) -> tuple[int | None, str, str | None]:
    """The issue this unit's PR closes, with `pr.issue` on: the one the
    ledger recorded on an earlier run, an open one carrying this title, or
    a new one. Returns `(issue_num, reason, meta_reason)`: `issue_num`
    `None` when none could be had, with `reason` saying why; `meta_reason`
    naming an issue-meta violation no repair cleared, which is recorded and
    never blocks.

    `identity` is derived from the PLAN's own `(unit_type, subject)`, not
    from `title` -- which may by now be an LLM-generated title this module
    never truncated. The question the duplicate gate asks is whether THIS
    UNIT's subject is long enough that a sibling unit could share its built
    title, and a subject that fails that test fails it whichever string ends
    up on the issue. Refusing adoption there is the conservative direction:
    an extra issue is untidy, closing another unit's is a defect."""
    known_issue = ledger.known_issue_number(log_workdir, plan_name, stage_name) if plan_name else None
    if known_issue is not None:
        return known_issue, "issue known from an earlier run", None

    issue_title = title  # same title the PR itself will carry (LLM-generated when available)
    issue_body = build_issue_body(plan_name=plan_name or "", unit=unit, summary=summary, template=template)
    # Checked before creating, the same way `find_duplicate_pr()` is:
    # `--restart` wipes the ledger that recorded the issue, and without
    # this a restart opens a second one for work that already has it.
    dup_issue, _dup_url = find_duplicate_issue(workdir, title=issue_title, identity=identity)
    if dup_issue is not None:
        issue_num, issue_reason = dup_issue, "issue already open"
    else:
        issue_num, issue_reason = create_issue(workdir, title=issue_title, body=issue_body)
    if issue_num is None:
        return None, issue_reason, None
    if plan_name:
        ledger.mark_issue_created(log_workdir, plan_name, stage_name, issue_num)

    # Detect against the issue's ACTUAL state (`gh issue view`), not the
    # local `issue_title`/`issue_body` strings just handed to
    # `create_issue()` -- see `_view_meta()`'s docstring. A `gh issue
    # view` failure falls back to the local strings, the best
    # information still available.
    actual_title, actual_body, view_reason = _view_meta(workdir, kind="issue", ref=str(issue_num))
    if view_reason:
        actual_title, actual_body = issue_title, issue_body
    issue_violations = validate_issue_meta(
        title=actual_title, body=actual_body, template=template, title_style=title_style,
    )
    if not issue_violations:
        return issue_num, issue_reason, None

    issue_repaired, _issue_repair_reason = repair_issue(
        workdir, issue_num=issue_num, title=issue_title, body=issue_body, max_attempts=repair_attempts,
        template=template, title_style=title_style,
    )
    if issue_repaired:
        return issue_num, issue_reason, None
    # Recorded, never blocked: the PR itself is still worth creating even
    # with an imperfect issue -- see module docstring's `repair_pr()`/
    # `P1`-`P5` rationale for why a metadata violation is not a judgment
    # about the code.
    return issue_num, issue_reason, f"issue-meta violation persisted: {issue_violations}"


def run_gh_pr(
    *,
    workdir: str | Path,
    repo_workdir: str | Path | None = None,
    stage_name: str,
    unit: PRUnit,
    plan_name: str | None,
    base: str = "origin/main",
    resolved: dict[str, ResolvedModel] | None = None,
    rundir: str | Path | None = None,
    run_role_fn=None,
    budget: FixBudget | None = None,
) -> GhPrResult:
    """`duplicate check -> summarize actual diff -> create issue -> rename
    branch -> push + create PR -> validate/repair`. The issue and the rename
    run only with `pr.issue` on (`config_file.resolve_pr_issue()`, read from
    `repo_workdir`); off, the PR opens from the branch checked out in
    `workdir` and `GhPrResult.issue_num` stays `None`.

    `repo_workdir`, when given, is the top-level target repo -- the one
    every `.reasona/` read below resolves against (the `ci:` commands, the
    caps, the `pr:` keys, the ledger) and the one the PR and issue
    templates are read from (`pr_template.for_repo()`), same `workdir`-is-this-unit's-own-
    worktree / `repo_workdir`-is-the-source-of-truth split
    `pr_cycle.run_pr_cycle()` and `final_phase.run_sync_cycle()` already
    make. Defaults to `workdir` when not given.

    `plan_name`, when given, is the same resume flag `final_phase.py`
    already threads through: with `pr.issue` on, a known issue number from
    an earlier, interrupted run of this unit is reused (never a second
    throwaway issue for the same unit), and a newly created issue's number
    is recorded back for the next resume, mirroring `ledger.known_pr_url()`/
    `mark_pr_created()`'s existing pattern for the PR itself.

    `resolved`/`rundir`, when both given, drive one `generate_pr_summary()`
    dispatch, in `pr.language` -- reused for BOTH the issue body and the PR
    body, since by
    the time this function runs (after review/scan/dev cycles already
    completed), the same actual-diff summary describes what a freshly
    created issue is documenting and what the PR that closes it changed.
    Omitted (either is `None`, e.g. an older caller/test not yet passing
    them), both bodies fall back to `build_pr_body()`'s deterministic
    plan-section dump -- unchanged from this function's behavior before
    LLM-generated bodies existed.

    **No pre-push branch guard.** Such a guard would check, before creating
    anything, whether this unit's OWN temp branch already exists on the
    remote -- evidence some other role pushed it, an overstep this function
    alone should own. It protects against independently-scheduled agents
    racing each other; it has no analogue here -- `create_pr()` (via `final_phase.py`) is the ONLY
    code path in this project that ever runs `git push`/`gh pr create` for
    a unit, called exactly once per unit per run by this single-process
    orchestrator, so the race that guard exists to catch cannot occur in
    this architecture.
    """
    workdir = Path(workdir)
    log_workdir = Path(repo_workdir) if repo_workdir is not None else workdir
    run_role_fn = repo_bound(run_role if run_role_fn is None else run_role_fn, repo_workdir)
    # Resolved ONCE per `run_gh_pr()` call (this function runs once per PR
    # unit, not in a cycle loop) -- both the issue-repair and PR-repair/CI
    # call sites below reuse it, same shape as `pr_cycle.py`'s own
    # `ci_fast_command`/`ci_doc_command` resolution.
    dev_limits = config_file.resolve_limits(
        config_file.RUN_PLAN, project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
    )
    unit_type, subject = resolve_type_subject(unit)
    base_branch = base.split("/", 1)[1] if "/" in base else base
    # Read before the title: `pr.title` shapes it, and one dispatch below
    # writes the PR's sections and, with `pr.issue` on, the issue's.
    pr_format = pr_template.for_repo(log_workdir)

    title = build_pr_title(unit_type, subject, pr_format.title)
    # Read the ledger's own record BEFORE the duplicate search below, and
    # skip that search entirely when it is already known. `find_duplicate_pr()`
    # (the duplicate-PR guard) exists to catch a DIFFERENT/stray PR
    # from a LOST ledger record -- it has no way to tell "some other PR for
    # this unit" apart from "this unit's own already-recorded PR", so a
    # second `run_gh_pr()` call on the same unit (e.g. `_needs_review()`'s
    # "retry this whole stage from the top" after a substantive pre-ship
    # sync conflict) always finds its OWN prior PR and, unguarded, reported
    # that legitimate resume as a fatal duplicate -- even though the reuse
    # path a few lines below (`known_pr_url` passed to `create_pr()`) exists
    # precisely to handle it correctly.
    known_pr_url = ledger.known_pr_url(log_workdir, plan_name, stage_name) if plan_name else None
    if not known_pr_url:
        dup_num, dup_url = find_duplicate_pr(
            workdir, title=title, plan_name=plan_name, unit_index=unit.index,
            identity=title_identity(unit_type, subject, pr_format.title),
        )
        if dup_num is not None:
            return GhPrResult(
                passed=False,
                reason=f"duplicate: PR #{dup_num} already open for this unit -- not creating a second one",
                pr_url=dup_url, pr_num=dup_num, duplicate=True,
            )

    issue_link = config_file.resolve_pr_issue(config_file.load_project(log_workdir), config_file.load_global())
    issue_template = (
        pr_template.load_issue(log_workdir, unit_type) if issue_link is config_file.IssueLink.CREATE else None
    )

    summary = None
    if resolved is not None and rundir is not None:
        summary = generate_pr_summary(
            workdir=workdir, unit=unit, plan_name=plan_name or "", model=resolved["dev"],
            rundir=rundir, run_role_fn=run_role_fn,
            stage_name=stage_name, log_workdir=log_workdir,
            template=pr_format.pr, issue_template=issue_template, language=pr_format.language,
            title_style=pr_format.title,
        )
        llm_title = _title_from_summary(summary, pr_format.title)
        if llm_title:
            title = llm_title

    issue_num: int | None = None
    issue_meta_reason: str | None = None
    if issue_link is config_file.IssueLink.CREATE:
        issue_num, issue_reason, issue_meta_reason = _unit_issue(
            workdir=workdir, log_workdir=log_workdir, stage_name=stage_name, unit=unit, plan_name=plan_name,
            title=title, summary=summary, identity=title_identity(unit_type, subject, pr_format.title),
            repair_attempts=dev_limits["pr_repair_attempts"], template=issue_template, title_style=pr_format.title,
        )
        if issue_num is None:
            return GhPrResult(passed=False, reason=issue_reason)
        branch, branch_reason = rename_branch_for_pr(workdir, issue_num=issue_num, subject=subject)
    else:
        # No issue to name the branch after: the PR opens from the branch
        # the unit was built on, and the ledger's issue from an earlier run
        # with `pr.issue` on is left unread -- the setting decides.
        branch = final_phase._current_branch(workdir)
        branch_reason = "could not read the branch checked out in the unit's worktree"
    if branch is None:
        return GhPrResult(passed=False, reason=branch_reason, issue_num=issue_num)

    body = build_pr_body(
        issue_num=issue_num, plan_name=plan_name or "", unit=unit, summary=summary, template=pr_format.pr,
    )

    # B-5: the full CI gate -- once, right before
    # a PR is created, never per fix cycle (that is `ci.fast`'s job, inside
    # `pr_cycle._run_dev_fix()`). `ci.fast` stands in for an unconfigured
    # `ci.full` (`config_file.resolve_pre_pr_ci()`); a no-op with neither.
    # `ci.doc` substitutes for `ci.full` -- source/doc/neither classified
    # from `workdir`'s live git diff against `base` (the ref this unit's
    # worktree was cut from, e.g. "origin/main" -- NOT the stripped local
    # `base_branch` above, which is only the PR's target branch NAME and
    # may not even be a resolvable ref inside this worktree), never
    # cached, matching `pr_cycle.py`'s own iterative-gate substitution
    # (`ci_gate.classify_change()`'s own module docstring).
    ci_source_command, ci_source_kind = config_file.resolve_pre_pr_ci(
        config_file.load_project(log_workdir), config_file.load_global(),
    )
    ci_doc_command = config_file.resolve_ci_command(
        "doc", config_file.load_project(log_workdir), config_file.load_global(),
    )
    ship_change_kind = ci_gate.classify_change(workdir, base)
    ci_command = {
        "source": ci_source_command, "doc": ci_doc_command, "neither": None,
    }[ship_change_kind]
    # `ci_fast_timeout_s` bounds a `ci.fast` run wherever it runs.
    fast_in_place = ship_change_kind == "source" and ci_source_kind == "fast"
    ci_timeout = dev_limits["ci_fast_timeout_s" if fast_in_place else "ci_full_timeout_s"]
    if skip := ci_gate.checks_skip(ci_gate.CiScope.FROM_PR, log_workdir):
        console.report(stage_name, f"gh-pr: full CI skipped by {skip}")
        ci_command = None
    elif fast_in_place:
        console.report(stage_name, "gh-pr: no ci.full configured -- running ci.fast in its place")
    full_ci = ci_gate.run_full(workdir, ci_command, timeout=ci_timeout)
    # A failure the base shares is the base's to fix, not this unit's (§3.311).
    if budget is not None and plan_name:
        shared = _base_failure_reason(
            full_ci, workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, base=base,
            command=ci_command, timeout=ci_timeout, stage_name=stage_name, rundir=rundir,
        )
        if shared:
            return GhPrResult(passed=False, reason=shared, issue_num=issue_num, branch=branch)

    # A bounded fix loop, spending the unit's own `ship_cycles` -- this IS
    # the ship gate's CI, so it draws on the ship stage's budget (issue #21).
    #
    # This is the harshest gate in the pipeline and it guards the tree in its
    # BEST state: review clean, scan clean, sync merged, final audit
    # converged. It used to end the unit on one red run while whatever budget
    # the unit had not needed earlier sat unreachable -- and, unlike
    # `pr_cycle._run_dev_fix()`'s own CI check, there is nothing to revert
    # here, so the only recovery was an operator re-running the whole thing.
    #
    # It also converted any NON-DETERMINISTIC failure into a terminal one.
    # The pipeline does not assume determinism elsewhere:
    # `gh_review_watch.classify_ci_failure()` splits GitHub-side failures into
    # CODE and INFRA and re-dispatches the latter. Local gates had no
    # equivalent, and this one's failure mode was the worst of them -- no
    # rerun AND no fix round. Measured nearby: a wall-clock-dependent test in
    # target-repo passed 65/65 locally and failed GitHub CI after a
    # merge. That landed on post-merge CI, which is reporting-only. On this
    # gate the same flake would have ended the unit.
    #
    # `budget=None` (every caller but `run_final_stage()`) keeps the old
    # behaviour exactly: one run, no fix, block. The loop is opt-in with the
    # budget that pays for it.
    #
    # This gate is also where a flake is most likely to land (a loaded runner
    # running the full suite), and a flake is exactly the failure no dev edit
    # changes -- `ci_fix.run_rounds()` stops on one that repeats unchanged.
    if budget is not None:
        def _preship_fix(round_num: int, prompt: str, fail_log: str | None) -> None:
            pre_fix_head = cycles_log.head_sha(workdir)
            dev_model = (resolved or {})["dev"]
            fix_result = run_role_fn(
                workdir=workdir, role="backend", label="backend",
                phase="final-preship", name_scope=None, suffix=("ci",),
                prompt=prompt, model=dev_model, rundir=rundir, cycle=round_num,
            )
            cycles_log.record_dispatch(
                workdir=workdir, log_workdir=log_workdir, plan_name=plan_name, stage_name=stage_name,
                stage="ship", cycle=round_num,
                role=fix_result.role, model=dev_model,
                result=fix_result.review_result, error_detail=fix_result.error_detail,
                session_id=fix_result.session_id or None,
                returncode=fix_result.returncode, duration_seconds=fix_result.duration_seconds,
                started_at=fix_result.started_at, timed_out=fix_result.timed_out, ci_fail_log=fail_log,
            )
            # `run_full()` folds nothing of its own, unlike `run_fast()`.
            ci_gate.fold_uncommitted(workdir, pre_fix_head)

        preship = ci_fix.run_rounds(
            full_ci,
            rerun=lambda: ci_gate.run_full(workdir, ci_command, timeout=ci_timeout),
            dispatch=_preship_fix, lead=PRESHIP_CI_FIX_LEAD,
            budget=budget, stage="ship", preserve_dir=rundir,
            limits=lambda: config_file.resolve_limits(
                config_file.RUN_PLAN,
                project_cfg=config_file.load_project(log_workdir), global_cfg=config_file.load_global(),
            ),
            subject=stage_name, what="gh-pr: full CI",
        )
        full_ci = preship.ci
        if preship.stop is ci_fix.CiStop.HOST:
            return GhPrResult(
                passed=False,
                reason=f"full CI {ci_fix.block_summary(full_ci, rundir)} -- {ci_fix.host_block(full_ci)}",
                issue_num=issue_num, branch=branch,
            )

    if not full_ci.passed:
        return GhPrResult(
            passed=False, reason=f"full CI {ci_fix.block_summary(full_ci, rundir)} -- refusing to open a PR",
            issue_num=issue_num, branch=branch,
        )

    # The last point before anything is pushed. Every fix gate folds what a
    # fix left behind into its own commit, so work still uncommitted here
    # reached no commit at all -- and the gate above read the working tree,
    # while the push carries only commits (target-repo plan 56 PR 2).
    leftover = _uncommitted_paths(workdir)
    if leftover:
        return GhPrResult(
            passed=False,
            reason=(
                f"{len(leftover)} uncommitted file(s) in the worktree ({name_paths(leftover)}) "
                "-- refusing to open a PR its commits do not carry"
            ),
            issue_num=issue_num, branch=branch,
        )

    # `known_pr_url` was already read above, before the duplicate search.
    url, pr_reason = final_phase.create_pr(
        workdir, title=title, body=body, head=branch, base=base_branch, known_pr_url=known_pr_url,
    )
    if url is None:
        return GhPrResult(passed=False, reason=pr_reason, issue_num=issue_num, branch=branch)
    console.report(stage_name, f"gh-pr: {pr_reason} -- {url}")
    if plan_name:
        ledger.mark_pr_created(log_workdir, plan_name, stage_name, url)

    pr_num_match = re.search(r"/pull/(\d+)\s*$", url)
    pr_num = int(pr_num_match.group(1)) if pr_num_match else None

    # Same detection fix as the issue's own I1-I2 check above: validate the
    # PR's ACTUAL state (`gh pr view`), not the local `title`/`body` strings
    # just handed to `create_pr()` -- see `_view_meta()`'s docstring.
    actual_pr_title, actual_pr_body, pr_view_reason = _view_meta(workdir, kind="pr", ref=url)
    if pr_view_reason:
        actual_pr_title, actual_pr_body = title, body
    violations = validate_pr_meta(
        title=actual_pr_title, body=actual_pr_body, issue_num=issue_num, template=pr_format.pr,
        title_style=pr_format.title,
    )
    if violations:
        repaired, repair_reason = repair_pr(
            workdir, pr_url=url, title=title, body=body, issue_num=issue_num,
            max_attempts=dev_limits["pr_repair_attempts"], template=pr_format.pr, title_style=pr_format.title,
        )
        if not repaired:
            return GhPrResult(
                passed=False, reason=f"pr-meta violation: {violations}; {repair_reason}",
                pr_url=url, pr_num=pr_num, issue_num=issue_num, branch=branch,
            )

    return GhPrResult(
        passed=True,
        reason=f"{pr_reason}; {issue_meta_reason}" if issue_meta_reason else pr_reason,
        pr_url=url, pr_num=pr_num, issue_num=issue_num, branch=branch,
        title=title, body_lines=_squash_body_lines(summary, pr_format.pr), title_style=pr_format.title,
    )


def _squash_body_lines(summary: PrSummary | None, template: BodyTemplate) -> list[str] | None:
    """The model's text for the section describing the change -- the
    squash commit body -- as lines, or `None` when the model wrote none."""
    section = template.section_for(Fill.CHANGES)
    text = summary.texts.get(section.key) if summary and section else None
    return text.splitlines() if text else None
