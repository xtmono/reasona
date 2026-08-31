"""Deterministic squash-merge message builder + guard.

Ports dev-ralf's `squash_build.py` / `squash_guard.py` split: the builder is
the only thing allowed to construct a message, the guard re-checks the
builder's own output by re-deriving it independently. A violation means the
two disagree with each other, never "go fix the message by hand"
(dev-ralf worker.md -> *Squash merge*).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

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
_FORBIDDEN_IN_TITLE = (
    re.compile(r"^#\d+"),           # no leading issue-number prefix
    re.compile(r"#\d+"),            # no closing-ref anywhere
)

# dev-ralf squash_build.py / squash_guard.py B2_RE -- the full trailer list.
# `co-authored-by` and `generated (with|by)` alone missed `signed-off-by`,
# `assisted-by`, `created-by`, `made-with`, and the bare tool name `cursor`.
_TRAILER_WORDS = (
    r"co-authored-by|made-with|generated(-|\s)(with|by)|assisted-by"
    r"|created-by|signed-off-by|cursor"
)
_TRAILER_LINE = re.compile(rf"(?i)^\s*({_TRAILER_WORDS})\b.*$")
_TRAILER_INLINE = re.compile(rf"(?i)({_TRAILER_WORDS})\b[^\n]*")
# dev-ralf squash_build.py _CLOSING / squash_guard.py B1_RE.
_CLOSING_REF = re.compile(r"\b(close[sd]?|fix(es|ed)?|resolve[sd]?)\s+#\d+", re.I)

# dev-ralf squash_build.py BODY_LIMIT -- squash.md B3: DISPLAY COLUMNS per
# line. Columns, not codepoints: a wide glyph costs two, so a Korean line used
# to reach the cap at roughly 180 columns. dev-ralf changed the unit after
# measuring its own history (bullet width climbed from a 64-column median in
# 2026-04 to 83 in 2026-08, 32% of them past 100 columns, the widest at 168);
# this module tracks that change so one limit does not mean two things.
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

# dev-ralf squash_build.py `_HEADLINE_TAIL`/`_FRAGMENT_BULLET` + squash_guard.py
# `B7_RE`. GitHub splits a commit's first line at its headline budget: the
# GraphQL `messageHeadline` keeps the head with a trailing ellipsis and the
# REMAINDER of that same line opens `messageBody`, prefixed with the same
# ellipsis. A builder reading only `messageBody` takes that tail for content and
# turns it into a bullet -- measured on example-org/target-repo, 26 of
# the last 300 merged commits carry one (e.g. `- ...get-rayon-pool`, from the
# branch `issue/1271-thread-budget-rayon-pool`).
#
# This project's own `body_lines` come from the LLM-written `CHANGES` section
# (`gh_pr.generate_pr_summary()`), never from `gh pr view --json commits`, so the
# fragment has no path in today -- the rule is carried anyway because this module
# exists to stay a faithful port, and because the shape is worthless in a squash
# body no matter which layer produced it.
#
# The trailing `\S` is what separates a split-subject fragment from an ellipsis
# a human wrote (`... 그리고`): GitHub splits mid-token, so a fragment always
# resumes a word.
_FRAGMENT_BULLET = re.compile(r"^(?:\u2026|\.\.\.)\S")
_B7_LINE = re.compile(r"(?m)^\s*[-*]\s+(?:\u2026|\.\.\.)\S")

# dev-ralf squash_guard.py `B8_RE` -- a bullet ends in a NOUN (`갱신`/`명시`/
# `추가`), never a declarative verb (`도입한다`/`고쳤다`). The house rule is
# ~/.claude/rules/document.md §7 ("제목은 명사구"), and it held unenforced until
# it stopped: declarative bullets were 0% of every month through 2026-06, 8% in
# July, 22% in August.
_B8_TAIL = re.compile(r"다[.]?$")
_BULLET_LINE = re.compile(r"^\s*[-*]\s+\S")
_CONT_LINE = re.compile(r"^\s+\S")

# dev-ralf squash_guard.py `B5_RE` -- a plan is cited by NAME and unit index,
# never by its `docs/plans/*.md` path (`gh_pr.build_pr_body()`'s docstring
# states the same rule for the PR body this module re-checks).
#
# Case-SENSITIVE on purpose: `docs/plans/` is a literal on-disk directory,
# so a body spelling it any other way is not citing a path this repository
# has, and B5 has nothing to say about it.
_PLAN_PATH = re.compile(r"docs/plans/\S*\.md")
# dev-ralf squash_guard.py `B6_RE` -- `PR-<n>` is forbidden, `PR <n>` (a
# space) is the document's own spelling for a unit and stays allowed.
#
# Case-SENSITIVE, unlike `_TRAILER_LINE`/`_CLOSING_REF`: what B6 forbids is
# the PROSE spelling of a unit, and lowercase `pr-<n>` is not prose here --
# it is this pipeline's own identifier for a unit's branch and its log
# directory (`.reasona/log/dev/<plan>/pr-<n>/`). Under `(?i)` a CHANGES
# bullet describing this pipeline's own plumbing raised B6 for the very
# directory name it had to write, and the builder rewrote that name into a
# path no machine has.
_PR_DASH_NUM = re.compile(r"\bPR-\d+\b")

#: Codes reported without downgrading a merge -- see `classify()`. Must stay
#: identical to dev-ralf squash_guard.py's own `RECORD_ONLY`: a code that means
#: one thing in one tool and another in the other is the drift this port exists
#: to avoid.
RECORD_ONLY = ("B8",)


@dataclass
class SquashMessage:
    title: str
    body: str


def _plan_name_for(m: re.Match[str]) -> str:
    """`docs/plans/02-plan-document-ship.md` -> ``plan `02-plan-document-ship```.

    B5 asks for a citation by NAME, so the repair puts a name there rather
    than a hole. Deleting the path outright left the sentence around it
    broken -- "see docs/plans/02-plan-document-ship.md for detail" became
    "see for detail" -- and lost the one thing the bullet was citing. The
    name is the document's own stem, the same value `ledger.run_dir()` keys
    a run by and `gh_pr.plan_unit_reference()` prints.
    """
    stem = m.group(0).rsplit("/", 1)[-1][: -len(".md")]
    return f"plan `{stem}`"


def _strip_noise(line: str) -> str:
    """dev-ralf squash_build.py `_strip_noise` -- drop a trailer or a
    closing-ref embedded mid-line, and rewrite a plan path or a `PR-<n>`
    spelling into the form its rule asks for, without dropping the line
    itself. Every body rule the builder CAN repair by substitution is
    repaired here rather than left for `guard()` to merely report -- the LLM
    prompt this feeds (`gh_pr._pr_summary_prompt()`) tells the model what a
    CHANGES bullet must look like but cannot guarantee it, so this is the one
    place that actually enforces it before the message is built."""
    line = _TRAILER_INLINE.sub("", line)
    line = _CLOSING_REF.sub("", line)
    line = _PLAN_PATH.sub(_plan_name_for, line)
    line = _PR_DASH_NUM.sub(lambda m: m.group(0).replace("-", " ", 1), line)
    return re.sub(r"\s{2,}", " ", line).strip(" \t,;:-")


def _wrap(text: str, first: str = "- ", cont: str = "  ") -> list[str]:
    """Fit `text` under `_BODY_LINE_LIMIT` by continuing it onto indented
    lines, never truncating -- dev-ralf squash_build.py `_wrap`. Truncation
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


def build(pr_type: str, subject: str, body_lines: list[str], issue_num: int | None = None) -> SquashMessage:
    """The ONLY place a squash message is constructed.

    Title MUST be `<type>: <subject>` with no `#NUM` prefix -- the
    compliance bot in this org non-deterministically FAILs `#NUM type:`
    (dev-ralf worker.md -> *Ship via /gh-pr*).

    Body lines carrying a trailer (Co-Authored-By, Signed-off-by, ...) are
    dropped outright; a closing reference embedded in an otherwise-kept line
    is stripped, and a `docs/plans/*.md` path or a `PR-<n>` spelling is
    rewritten in place into the form its rule asks for -- the plan's name,
    and `PR <n>` -- so `guard()`'s own `B1`/`B5`/`B6` can never fire on this
    function's output; a line that is a truncated-headline fragment
    (`_FRAGMENT_BULLET`) is dropped so `guard()`'s own `B7` can never fire on
    this function's output; every surviving line is wrapped at
    `_BODY_LINE_LIMIT` codepoints instead of being merged in raw -- dev-ralf
    squash_build.py `clean_body`/`_commit_bullets`/`_wrap`.
    """
    subject = subject.strip()
    title = f"{pr_type}: {subject}"

    wrapped: list[str] = []
    for raw in body_lines:
        if not raw.strip() or _TRAILER_LINE.match(raw):
            continue
        text = _strip_noise(raw)
        if not text or _FRAGMENT_BULLET.match(text):
            continue
        wrapped.extend(_wrap(text))
    body = "\n".join(wrapped)
    # GitHub appends ` (#<pr_num>)` on squash merge automatically -- never
    # add it here ourselves, that would double it.
    return SquashMessage(title=title, body=body)


def guard(msg: SquashMessage) -> list[str]:
    """Re-derive validity independently of `build()`. Returns violation codes.

    `T#` codes: the title itself is malformed -- verdict=FAIL, do not merge.
    `B#` codes: body-only violations -- merge with title-only, record codes.
    """
    violations: list[str] = []

    m = _TITLE_RE.match(msg.title)
    if not m:
        violations.append("T1: title does not match `<type>(<scope>)?: <subject>`")
    for pattern in _FORBIDDEN_IN_TITLE:
        if pattern.search(msg.title):
            violations.append(f"T2: forbidden pattern in title: {pattern.pattern}")
    if _TRAILER_INLINE.search(msg.title):
        violations.append("T2: forbidden trailer in title")
    if display_width(msg.title) > _TITLE_WIDTH_LIMIT:
        violations.append(f"T3: title {display_width(msg.title)} columns > {_TITLE_WIDTH_LIMIT}: {msg.title[:40]!r}")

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
    # dev-ralf squash_guard.py `B4_RE` -- the body must consist of `- `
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
    m5 = _PLAN_PATH.search(msg.body)
    if m5:
        violations.append(f"B5: body cites a plan by path, not by name and unit index: {m5.group(0)!r}")
    m6 = _PR_DASH_NUM.search(msg.body)
    if m6:
        violations.append(f"B6: body uses `PR-<n>` spelling, not `PR <n>`: {m6.group(0)!r}")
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
    """PASS | PASS_WITH_NOTES | TITLE_ONLY | FAIL -- worker.md -> *Squash merge*.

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
