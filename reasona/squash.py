"""Deterministic squash-merge message builder + guard.

A builder/guard split: the builder is
the only thing allowed to construct a message, the guard re-checks the
builder's own output by re-deriving it independently. A violation means the
two disagree with each other, never "go fix the message by hand".
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from reasona.config_file import TitleStyle

#: The Conventional Commits types this pipeline accepts, and the SINGLE
#: authority for that set -- `reasona.gh_pr` imports it rather than keeping
#: a second list.
#:
#: It used to be a shorter list written out here by hand, and `gh_pr` had its
#: own longer one. Three types (`deps`, `revert`, `style`) were in `gh_pr`'s and
#: not in this one, which made them a DEAD END: `build_pr_title()` emits
#: `deps: ...` happily, the PR opens, review, both scans, CI, ship_gate and
#: gh-review all run, and only then does `guard()` reject the title as `T1` --
#: at the one step with nothing downstream to repair it. `plan-format.md`'s
#: manifest allows all twelve, so all twelve belong here.
CC_TYPES: frozenset[str] = frozenset(
    "feat fix docs refactor test chore perf build ci deps revert style".split()
)

_TITLE_RE = re.compile(
    r"^(?P<type>" + "|".join(sorted(CC_TYPES)) + r")"
    r"(?P<scope>\([\w./-]+\))?: (?P<subject>.+)$"
)
#: A Conventional Commits type opening a title -- what a `plain` title
#: (`TitleStyle.PLAIN`) must not carry.
_TYPE_PREFIX_RE = re.compile(r"^(" + "|".join(sorted(CC_TYPES)) + r")(\([^)]*\))?!?:")
_FORBIDDEN_IN_TITLE = (
    re.compile(r"^#\d+"),           # no leading issue-number prefix
    re.compile(r"#\d+"),            # no closing-ref anywhere
)

# B2 -- the full trailer list.
# `co-authored-by` and `generated (with|by)` alone missed `signed-off-by`,
# `assisted-by`, `created-by`, `made-with`, and the bare tool name `cursor`.
_TRAILER_WORDS = (
    r"co-authored-by|made-with|generated(-|\s)(with|by)|assisted-by"
    r"|created-by|signed-off-by|cursor"
)
_TRAILER_LINE = re.compile(rf"(?i)^\s*({_TRAILER_WORDS})\b.*$")
_TRAILER_INLINE = re.compile(rf"(?i)({_TRAILER_WORDS})\b[^\n]*")
# B1 -- a closing reference (`closes #N`).
_CLOSING_REF = re.compile(r"\b(close[sd]?|fix(es|ed)?|resolve[sd]?)\s+#\d+", re.I)

# B3: DISPLAY COLUMNS per line. Columns, not codepoints: a wide glyph costs
# two, so under a codepoint cap a Korean line reached roughly 180 columns.
# Measured on one repository's history: bullet width climbed from a 64-column
# median in 2026-04 to 83 in 2026-08, 32% of them past 100 columns, the widest
# at 168.
_BODY_LINE_LIMIT = 100

# Same budget and unit (display columns) as `_BODY_LINE_LIMIT` and
# `gh_pr._TITLE_WIDTH_LIMIT` / `--title-limit 100` -- one number, not three.
# The PR title path (`gh_pr.validate_pr_meta()` P10) already enforces it at
# creation time; `squash.guard()` re-derives it here so the artifact that
# actually lands on the default branch never exceeds it regardless of which
# title source was used (LLM-derived vs deterministic fallback).
_TITLE_WIDTH_LIMIT = 100

def display_width(s: str) -> int:
    """Terminal columns -- East Asian Wide/Fullwidth glyphs occupy two."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)

# `_HEADLINE_TAIL`/`_FRAGMENT_BULLET` and guard code `B7`. GitHub splits a commit's first line at its headline budget: the
# GraphQL `messageHeadline` keeps the head with a trailing ellipsis and the
# REMAINDER of that same line opens `messageBody`, prefixed with the same
# ellipsis. A builder reading only `messageBody` takes that tail for content and
# turns it into a bullet -- measured on example-org/target-repo, 26 of
# the last 300 merged commits carry one (e.g. `- ...get-rayon-pool`, from the
# branch `issue/1271-thread-budget-rayon-pool`).
#
# This project's own `body_lines` come from the LLM-written section describing
# the change (`gh_pr.generate_pr_summary()`), never from `gh pr view --json commits`, so the
# fragment has no path in today -- the rule is carried anyway because the shape
# is worthless in a squash body no matter which layer produced it.
#
# The trailing `\S` is what separates a split-subject fragment from an ellipsis
# a human wrote (`... 그리고`): GitHub splits mid-token, so a fragment always
# resumes a word.
_FRAGMENT_BULLET = re.compile(r"^(?:\u2026|\.\.\.)\S")
_B7_LINE = re.compile(r"(?m)^\s*[-*]\s+(?:\u2026|\.\.\.)\S")

# B8 -- a bullet ends in a NOUN (`갱신`/`명시`/`추가`), never a declarative
# verb (`도입한다`/`고쳤다`). The house rule is that a heading is a noun
# phrase ("제목은 명사구"), and it held unenforced until it stopped: declarative bullets were 0% of every month through 2026-06, 8% in
# July, 22% in August.
_B8_TAIL = re.compile(r"다[.]?$")
_BULLET_LINE = re.compile(r"^\s*[-*]\s+\S")
_CONT_LINE = re.compile(r"^\s+\S")

# B5 -- a commit message never carries a plan's
# `docs/plans/*.md` path. Another plan's path is rewritten to its name
# (`_plan_name_for()`); this unit's own plan is not named at all
# (`_own_plan_re()`) -- the PR body's `## Plan reference` carries it.
#
# Case-SENSITIVE on purpose: `docs/plans/` is a literal on-disk directory,
# so a body spelling it any other way is not citing a path this repository
# has, and B5 has nothing to say about it.
_PLAN_PATH = re.compile(r"docs/plans/\S*\.md")

# B6 -- a plan-internal unit number (`PR 7`, `PR-7`, `§PR 7`) never reaches a
# commit message: the target repositories forbid it there, and it belongs to
# the PR body's `## Plan reference`. A GitHub number (`PR #2540`) is not one.
#
# Case-SENSITIVE: lowercase `pr-<n>` is this pipeline's own identifier for a
# unit's branch and its log directory (`.reasona/log/dev/<plan>/pr-<n>/`), not
# the prose spelling of a unit.
_UNIT_REF = re.compile(r"§?\bPR[ -]\d+\b")

# A unit or plan used as a LABEL (`PR 1: <title>`, `Plan 66-3: <title>`) --
# `ship_plan` lists a plan document's units this way. The label goes and what
# it labels stays; a reference anywhere else drops its bullet.
_REF_LABEL = re.compile(r"(?:§?\bPR[ -]\d+|\b[Pp]lan \d[\w.-]*)\s*:\s+")

# B9 -- a local filesystem path records an account name and a machine's
# directory layout in history for good, so it is masked wherever this module
# builds a message. Repository-relative paths and URLs are not local paths:
# the lookbehind keeps `https://host/home/...` and `src/home/...` out.
_LOCAL_PATH = re.compile(
    r"(?<![\w./~-])(?:/Users/|/home/|/private/(?:tmp|var)/|/var/folders/|~/)[^\s`'\"()<>\[\]]*"
)
LOCAL_PATH_MARK = "<local path>"

# `[A-Za-z0-9_-]` rather than `\w` around a plan name: a Korean particle
# follows a name directly (`plan 66-3의`), and `\w` would refuse that match.
_NAME_EDGE = "A-Za-z0-9_-"

#: Codes reported without downgrading a merge -- see `classify()`.
RECORD_ONLY = ("B8",)


@dataclass
class SquashMessage:
    title: str
    body: str


def _plan_name_for(m: re.Match[str]) -> str:
    """`docs/plans/02-plan-document-ship.md` -> ``plan `02-plan-document-ship```.

    A path is replaced by a name rather than deleted: deleting it left the
    sentence around it broken -- "see docs/plans/02-plan-document-ship.md for
    detail" became "see for detail". The name is the document's own stem, the
    same value `ledger.run_dir()` keys a run by. When the stem is this unit's
    own plan, `_own_plan_re()` then drops the bullet.
    """
    stem = m.group(0).rsplit("/", 1)[-1][: -len(".md")]
    return f"plan `{stem}`"


def _own_plan_re(plan_name: str | None) -> re.Pattern[str] | None:
    """Every spelling of this unit's own plan a message has carried.

    For `66-3-retired-history-comment-cleanup-plan`: the stem, the stem
    without `-plan`, and its number with the word plan (`plan 66-3`,
    `66-3 plan`). The number alone is not matched -- `66-3` is as likely a
    version or a range. `plan 66-30` and `plan 66` are other plans. A stem
    with no hyphen (`plan`, `sample`) is an ordinary word in prose, so only
    its number form is matched.
    """
    if not plan_name:
        return None
    stem = plan_name.removesuffix(".md")
    names = [n for n in (stem, stem.removesuffix("-plan")) if "-" in n]
    patterns = [rf"(?<![{_NAME_EDGE}])(?:{'|'.join(map(re.escape, names))})(?![{_NAME_EDGE}])"] if names else []
    number = re.match(r"\d+(?:-\d+)*", stem)
    if number:
        num = re.escape(number.group(0))
        patterns.append(rf"(?i:\bplan)\s+`?{num}`?(?!-?\d)")
        patterns.append(rf"(?<![\d-]){num}\s+(?i:plan)\b")
    return re.compile("|".join(patterns)) if patterns else None


def mask_local_paths(text: str) -> str:
    """Replace every local filesystem path in `text` with `LOCAL_PATH_MARK`."""
    return _LOCAL_PATH.sub(LOCAL_PATH_MARK, text)


def cites_plan(text: str, plan_name: str | None = None) -> bool:
    """Whether `text` carries a unit number or `plan_name`'s own plan."""
    own = _own_plan_re(plan_name)
    return bool(_UNIT_REF.search(text) or (own and own.search(text)))


def scrub(text: str, plan_name: str | None = None) -> str:
    """`text` as a PR or issue body section may carry it: local paths masked,
    unit and plan labels dropped, and every bullet still citing a unit number
    or this unit's plan removed with its continuation lines.

    Measured on the target repository (2026-10): such bullets described the
    plan document's own `files:` edit, nothing the diff did elsewhere. A prose
    line keeps its words and loses only the reference; a heading that was
    nothing but the reference (`## PR 2`) goes.
    """
    own = _own_plan_re(plan_name)
    out: list[str] = []
    dropping = False
    for line in text.splitlines():
        if dropping and _CONT_LINE.match(line) and not _BULLET_LINE.match(line):
            continue
        dropping = False

        line = _REF_LABEL.sub("", mask_local_paths(line))
        if not cites_plan(line, plan_name):
            out.append(line)
            continue
        if _BULLET_LINE.match(line):
            dropping = True
            continue

        line = _UNIT_REF.sub("", line)
        if own:
            line = own.sub("", line)
        if line.strip("# \t"):
            out.append(re.sub(r"(?<=\S) {2,}", " ", line).rstrip())
    return "\n".join(out)


def _strip_noise(line: str) -> str:
    """Drop a trailer or a
    closing-ref embedded mid-line, rewrite another plan's path into its name,
    mask a local path, and drop a unit or plan label, without dropping the
    line itself. Every body rule the builder CAN repair by substitution is
    repaired here rather than left for `guard()` to merely report -- the LLM
    prompt this feeds (`gh_pr._pr_summary_prompt()`) tells the model what a
    CHANGES bullet must look like but cannot guarantee it, so this is the one
    place that actually enforces it before the message is built."""
    line = _TRAILER_INLINE.sub("", line)
    line = _CLOSING_REF.sub("", line)
    line = _PLAN_PATH.sub(_plan_name_for, line)
    line = mask_local_paths(line)
    line = _REF_LABEL.sub("", line)
    return re.sub(r"\s{2,}", " ", line).strip(" \t,;:-")


def _wrap(text: str, first: str = "- ", cont: str = "  ") -> list[str]:
    """Fit `text` under `_BODY_LINE_LIMIT` by continuing it onto indented
    lines, never truncating. Truncation
    would silently drop what the line actually said."""
    out: list[str] = []
    prefix, budget = first, _BODY_LINE_LIMIT - display_width(first)
    line = ""
    for word in text.split():
        while display_width(word) > budget:
            if line:
                out.append(prefix + line)
                prefix, budget = cont, _BODY_LINE_LIMIT - display_width(cont)
                line = ""
                continue
            head, used = "", 0
            for ch in word:
                cw = display_width(ch)
                if used + cw > budget:
                    break
                head += ch
                used += cw
            out.append(prefix + head)
            word = word[len(head):]
            prefix, budget = cont, _BODY_LINE_LIMIT - display_width(cont)
        if not line:
            line = word
        elif display_width(line) + 1 + display_width(word) <= budget:
            line += " " + word
        else:
            out.append(prefix + line)
            prefix, budget = cont, _BODY_LINE_LIMIT - display_width(cont)
            line = word
    if line:
        out.append(prefix + line)
    return out


def plain_title_ok(title: str) -> bool:
    """Whether `title` has a `plain` title's shape: one non-empty line,
    not opening with a lowercase letter or a Conventional Commits type."""
    return bool(
        title.strip() and "\n" not in title and not title[:1].islower() and not _TYPE_PREFIX_RE.match(title)
    )


def drop_type_prefix(title: str) -> str:
    """`title` without a leading Conventional Commits type and the space
    after it: `feat(parser): handle tabs` -> `handle tabs`."""
    m = _TYPE_PREFIX_RE.match(title)
    return title[m.end():].lstrip() if m else title


def build(
    pr_type: str, subject: str, body_lines: list[str], plan_name: str | None = None,
    style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> SquashMessage:
    """The ONLY place a squash message is constructed.

    Title is `<type>: <subject>` (`style` `CONVENTIONAL`), or the subject
    alone (`PLAIN`, `pr_type` unused), taken as given: a subject that is no
    plain title (`feat: x`, `add x`) is `guard()`'s `T1`, never rewritten.
    Never a `#NUM` prefix -- a PR-checking bot in one target repository
    failed `#NUM type:` titles non-deterministically.

    Body lines carrying a trailer (Co-Authored-By, Signed-off-by, ...) are
    dropped outright, and so is a line citing a unit number or `plan_name`'s
    own plan (`cites_plan()`), once a leading `PR <n>:` label is gone; a
    closing reference embedded in an otherwise-kept line is stripped, another
    plan's `docs/plans/*.md` path becomes its name, and a local path in the
    title or the body is masked -- so `guard()`'s own `B1`/`B5`/`B6`/`B9`
    and the path half of `T4` can never fire on this function's output; a
    line that is a truncated-headline fragment (`_FRAGMENT_BULLET`) is
    dropped so `guard()`'s own `B7` can never fire on this function's output;
    every surviving line is wrapped at `_BODY_LINE_LIMIT` codepoints instead
    of being merged in raw (`_wrap`).

    A unit number or plan name in the TITLE is not repaired: removing it
    leaves a broken subject, so `guard()` fails it as `T4` and the caller's
    deterministic fallback title takes over.
    """
    subject = mask_local_paths(subject.strip())
    title = subject if style is TitleStyle.PLAIN else f"{pr_type}: {subject}"

    wrapped: list[str] = []
    for raw in body_lines:
        if not raw.strip() or _TRAILER_LINE.match(raw):
            continue
        text = _strip_noise(raw)
        if not text or _FRAGMENT_BULLET.match(text) or cites_plan(text, plan_name):
            continue
        wrapped.extend(_wrap(text))
    body = "\n".join(wrapped)
    # GitHub appends ` (#<pr_num>)` on squash merge automatically -- never
    # add it here ourselves, that would double it.
    return SquashMessage(title=title, body=body)


def guard(
    msg: SquashMessage, plan_name: str | None = None, style: TitleStyle = TitleStyle.CONVENTIONAL,
) -> list[str]:
    """Re-derive validity independently of `build()`. Returns violation codes.

    `style` is the title shape `T1` checks: `<type>(<scope>)?: <subject>`,
    or a `plain` subject (`plain_title_ok()`).

    `plan_name`, when given, is this unit's own plan: naming it is `T4` in
    the title and `B5` in the body. Without it only a path is `B5`.

    `T#` codes: the title itself is malformed -- verdict=FAIL, do not merge.
    `B#` codes: body-only violations -- merge with title-only, record codes.
    """
    violations: list[str] = []

    if style is TitleStyle.PLAIN and not plain_title_ok(msg.title):
        violations.append("T1: title is not a plain subject (one line, no type prefix, no lowercase start)")
    if style is TitleStyle.CONVENTIONAL and not _TITLE_RE.match(msg.title):
        violations.append("T1: title does not match `<type>(<scope>)?: <subject>`")
    for pattern in _FORBIDDEN_IN_TITLE:
        if pattern.search(msg.title):
            violations.append(f"T2: forbidden pattern in title: {pattern.pattern}")
    if _TRAILER_INLINE.search(msg.title):
        violations.append("T2: forbidden trailer in title")
    if display_width(msg.title) > _TITLE_WIDTH_LIMIT:
        violations.append(f"T3: title {display_width(msg.title)} columns > {_TITLE_WIDTH_LIMIT}: {msg.title[:40]!r}")
    if cites_plan(msg.title, plan_name) or _LOCAL_PATH.search(msg.title):
        violations.append(f"T4: title carries a unit number, its plan's name or a local path: {msg.title[:40]!r}")

    if _CLOSING_REF.search(msg.body):
        violations.append("B1: body carries a closing reference (Closes/Fixes/Resolves #N)")
    if _TRAILER_INLINE.search(msg.body):
        violations.append("B2: forbidden trailer in body")
    for line in msg.body.splitlines():
        if display_width(line) > _BODY_LINE_LIMIT:
            violations.append(
                f"B3: body line {display_width(line)} columns > {_BODY_LINE_LIMIT}: {line[:40]!r}"
            )
            break
    # B4 -- the body must consist of `- `
    # bullets only, a prose line mixed in is a violation. Reuses
    # `_BULLET_LINE`/`_CONT_LINE` (defined above for `_logical_bullets()`'s
    # `B8` use): a continuation line only stays exempt while it follows a
    # bullet already seen -- the same `out`-gated rule `_logical_bullets()`
    # applies -- so an indented line with no preceding bullet (e.g. the
    # first line of a malformed body) still counts as prose.
    seen_bullet = False
    for line in msg.body.splitlines():
        if not line.strip():
            continue
        if _BULLET_LINE.match(line):
            seen_bullet = True
            continue
        if seen_bullet and _CONT_LINE.match(line):
            continue
        violations.append(f"B4: body carries a non-bullet line: {line[:40]!r}")
        break
    own = _own_plan_re(plan_name)
    m5 = _PLAN_PATH.search(msg.body) or (own and own.search(msg.body))
    if m5:
        violations.append(f"B5: body cites a plan by path or names its own plan: {m5.group(0)!r}")
    m6 = _UNIT_REF.search(msg.body)
    if m6:
        violations.append(f"B6: body carries a plan-internal unit number: {m6.group(0)!r}")
    m9 = _LOCAL_PATH.search(msg.body)
    if m9:
        violations.append(f"B9: body carries a local path: {m9.group(0)[:40]!r}")
    if _B7_LINE.search(msg.body):
        violations.append(
            "B7: body carries a truncated-headline continuation bullet "
            "(a bullet opening with an ellipsis)"
        )
    for bullet in _logical_bullets(msg.body):
        if _B8_TAIL.search(bullet):
            violations.append(
                "B8: bullet ends in a declarative verb, not a noun "
                f"(record only, never title-only): {bullet[:40]!r}"
            )
            break

    return violations


def _logical_bullets(body: str) -> list[str]:
    """One entry per bullet, its indented continuations folded back in.

    `_wrap` moves a bullet's overflow onto continuation lines, so the ending a
    reader sees lands on the LAST line of the group rather than on the line
    carrying the `- `. A per-line check would miss every bullet long enough to
    wrap -- which is most of the ones `B8` exists for.
    """
    out: list[str] = []
    for line in body.splitlines():
        if _BULLET_LINE.match(line):
            out.append(line.strip()[1:].strip())
        elif out and _CONT_LINE.match(line):
            out[-1] = (out[-1] + " " + line.strip()).strip()
    return out


def classify(violations: list[str]) -> str:
    """PASS | PASS_WITH_NOTES | TITLE_ONLY | FAIL.

    `PASS_WITH_NOTES` means every violation is in `RECORD_ONLY`: report it,
    merge the body as built.
    """
    if not violations:
        return "PASS"
    if any(v.startswith("T") for v in violations):
        return "FAIL"
    if all(v.split(":", 1)[0] in RECORD_ONLY for v in violations):
        # `B8` alone must never cost the body. The builder can repair every
        # other body rule by substitution but cannot rewrite a verb ending --
        # over 370 declarative bullets in the target repo since 2026-07 end in
        # `않는다`/`남긴다`/`아니다`/`있었다`/`고쳤다` as often as in a Sino-Korean
        # `~한다`, and only the latter has a mechanical nominal form. Dropping
        # the body over grammar deletes an accurate account of the change,
        # which is worse than the inconsistency it corrects.
        return "PASS_WITH_NOTES"
    return "TITLE_ONLY"
