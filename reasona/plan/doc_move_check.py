"""Does a PR unit declare an EXISTING doc in `files:` that some other,
un-declared file references by path?

Measured incident (project-e plan 60 PR 6, 2026-09-19): a unit moved a section out
of `docs/deployment.md`; `config/boot/engine_boot.yaml`'s own comment pointed
at that section but was not in the unit's `files:`. Fixing the comment was an
out-of-scope edit, leaving it was a merged dangling pointer -- either way the
unit deadlocked at the final check with no new commit possible. The author
of project-e plan 61 avoided the same defect by grepping the target repo by hand
for every moved section's path, once per plan, before `run-plan` started.

Two call sites share this module's `check_unit()`, at different severities:

- `plan.orchestrate._advisory_findings()` (`check()`, the whole-plan form)
  runs at `make-plan` time, ADVISORY -- the plan is still a draft, so a
  false positive costs the author one line of judgment.
- `pr_cycle.run_pr_cycle()`'s own review-cycle hook calls `check_diff()`
  per doc THIS unit's diff touched, BLOCKING -- the safety net for whatever
  the ADVISORY pass missed or a unit added after make-plan converged. Once
  a diff exists it raises only the referencing lines that point at content
  the diff removed (`suspect_references()`): a path-only mention cannot
  dangle while the doc exists, and raising one blocked project-e plan 62-1 PR 2
  (2026-09-24) on nine such files. Still not an expensive fix even here:
  widen this unit's own `files:` while also fixing the reference
  (`docs/plans/11-plan-self-correction.md`'s own REPORTED-tier
  self-correction, not a HOLD), or land a prerequisite PR that repoints it
  first -- see `_message()`.

`check_unit()` stays at path-string level: at make-plan time there is no
diff to say which section moves. `check()` reads the plan's own prose
instead and checks only a doc its PR says it moves or removes content out
of (`_moves_out()`): a doc edited in place keeps every pointer to it valid,
and flagging each referenced one raised nine advisories on project-d
plan 04 (2026-09-29) with nothing to act on. The doc's path is matched at a token
boundary so a longer path that merely contains it (`docs/deployment.md.bak`,
`old/docs/deployment.md`) is not mistaken for a live pointer to it.

Plan documents in the running plan's own directory are never referencers
(`_is_plan_doc()`): the running plan restates the doc as authoring, and a
merged one is a record the target repository may forbid editing (project-e
`agent/agent-guide.md`) -- naming it as a file to add leaves dev nothing it
may do.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from reasona.plan import parse_plan
from reasona.plan_compile import covers

_DOC_EXTS = (".md", ".rst", ".adoc")


def _candidate_files(workdir: Path, doc_path: str) -> list[str]:
    """Files `git grep` reports as containing `doc_path` as a literal
    substring -- a fast, cheap prefilter; `referencers()` re-checks each
    one at a token boundary before trusting it. Empty (never raises) when
    `workdir` is not a git repository or nothing matches."""
    try:
        result = subprocess.run(
            ["git", "-C", str(workdir), "grep", "-lF", "-z", "--", doc_path],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode not in (0, 1):
        return []
    return [p for p in result.stdout.split("\0") if p]


def _boundary_pattern(doc_path: str) -> re.Pattern[str]:
    # Neither side of the match may extend it into a DIFFERENT path --
    # `old/docs/x.md` contains `docs/x.md` as a suffix, and `docs/x.md.bak`
    # contains it as a prefix; both name a different file, not this one.
    return re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(doc_path)}(?![A-Za-z0-9_.-])")


def _is_plan_doc(rel: str, plan_path: str | None) -> bool:
    """`rel` is the running plan, or a plan beside it. A plan at the
    repository root has no plan directory, so only itself matches."""
    if not plan_path:
        return False
    if rel == plan_path:
        return True
    plan_dir = Path(plan_path).parent
    return plan_dir != Path(".") and Path(rel).parent == plan_dir


def referencers(
    workdir: Path, doc_path: str, declared: list[str], *, plan_path: str | None = None,
) -> list[str]:
    """Files outside `declared` that name `doc_path`. A file under a
    declared directory or glob is declared (`covers()`): 62-1-dev, project-e
    plan 62-1 PR 2 declared `docs/runbook/`, and its files were still
    named as ones to add."""
    pattern = _boundary_pattern(doc_path)
    hits = []
    for rel in _candidate_files(workdir, doc_path):
        if covers(rel, declared) or _is_plan_doc(rel, plan_path):
            continue
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if pattern.search(text):
            hits.append(rel)
    return sorted(hits)


_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
_SECTION_NUMBER_RE = re.compile(r"§\s*(\d+(?:\.\d+)*)")
_LEADING_NUMBER_RE = re.compile(r"^(\d+(?:\.\d+)*)")
_BACKTICK_RE = re.compile(r"`([^`\n]{3,120})`")


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: `## 2.1 Ports` -> `21-ports`."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _removed_terms(workdir: Path, base_branch: str, doc_path: str, current: str) -> set[str]:
    """Headings and backticked names the doc's own diff deleted and the doc
    no longer contains anywhere -- what a reference could still be naming."""
    diff = _diff_text(workdir, base_branch, doc_path) or ""
    removed = "\n".join(
        line[1:] for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")
    )
    terms = set(_HEADING_RE.findall(removed)) | set(_BACKTICK_RE.findall(removed))
    return {t for t in terms if len(t) >= 3 and t not in current}


def suspect_references(
    workdir: str | Path, base_branch: str, doc_path: str, files: list[str],
) -> tuple[list[str], int]:
    """`(suspects, total)`: every line in `files` that names `doc_path` and
    points at content the doc no longer has, as `path:line: text`, and how
    many lines name `doc_path` at all.

    A reference that names only the path cannot dangle while the doc
    exists; one that points INTO it can -- a `#anchor` no heading still
    produces, a `§N` no heading still carries, or a heading or backticked
    name this diff deleted. Never capped: 62-dev's project-e plan 62 PR 8 doc had
    115 referencing files, and a judge shown the first 10 lines of that
    list checks 10 lines. Filtering to the lines that can actually be
    broken is what keeps the complete list short enough to read."""
    workdir = Path(workdir)
    try:
        current = (workdir / doc_path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        current = ""
    headings = _HEADING_RE.findall(current)
    slugs = {_slug(h) for h in headings}
    numbers = {m.group(1) for h in headings if (m := _LEADING_NUMBER_RE.match(h.strip()))}
    removed = _removed_terms(workdir, base_branch, doc_path, current)
    pattern = _boundary_pattern(doc_path)
    anchor = re.compile(rf"{re.escape(doc_path)}#([^\s)\]>`'\"]+)")

    suspects: list[str] = []
    total = 0
    for rel in files:
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if not pattern.search(line):
                continue
            total += 1
            dangling = (
                any(frag.lower() not in slugs for frag in anchor.findall(line))
                or any(n not in numbers for n in _SECTION_NUMBER_RE.findall(line))
                or any(term in line for term in removed)
            )
            if dangling:
                suspects.append(f"{rel}:{number}: {line.strip()}")
    return suspects, total


def _diff_text(workdir: str | Path, base_branch: str, doc_path: str) -> str | None:
    """Raw `git diff --unified=0 base...HEAD -- doc_path` output, or `None`
    on any git failure (not a git repo, `base_branch` unreachable, a timed
    out process) -- shared by `diff_removes_content()` and
    `diff_fingerprint()`, the two callers that each need a different
    failure default from the same underlying command."""
    try:
        result = subprocess.run(
            ["git", "-C", str(workdir), "diff", "--unified=0", f"{base_branch}...HEAD", "--", doc_path],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode not in (0, 1):
        return None
    return result.stdout


def diff_removes_content(workdir: str | Path, base_branch: str, doc_path: str) -> bool:
    """True when `doc_path`'s own diff between `base_branch` and `HEAD`
    contains at least one deleted line.

    An external file's reference to `doc_path` names the doc's PATH, not
    a specific line inside it -- the reference only goes dangling when
    content actually leaves the doc (moved elsewhere, or deleted outright).
    A pure addition or in-place edit (a table gets a new row, a paragraph
    gets reworded without shrinking) leaves every existing line, and
    therefore every anchor an external file might reference, exactly
    where it was.

    Real incident (62-dev report, project-e plan 62 PR 8, 2026-09-22): a unit
    only appended to `docs/glossary.md` and 18 other heavily cross-
    referenced docs (336 referencing files repo-wide) and hit
    `pr_cycle.py`'s synthetic MUST_FIX every cycle for 17 cycles straight
    -- un-fixable, since nothing had actually moved. dev correctly
    declined it with a reason every cycle, but the finding is
    RE-COMPUTED from the live diff every cycle by `pr_cycle.
    _add_doc_move_findings()`, not read from the reviewer's own judgment,
    so `fix_account.all_settled()`'s one-time reviewer reconfirmation
    (`cycle_gate.py`'s `recheck_settled`) can never clear it either -- the
    only fix is to stop synthesizing the finding when nothing was removed.

    A `git diff` failure (not a git repo, `base_branch` unreachable) fails
    OPEN (returns True, i.e. "assume content may have moved") -- the same
    safe default `ci_gate.classify_change()` uses for an unresolvable
    `base_branch`: an unnecessary MUST_FIX costs one cycle of judgment, a
    suppressed real one ships a dangling reference."""
    text = _diff_text(workdir, base_branch, doc_path)
    if text is None:
        return True
    return any(
        line.startswith("-") and not line.startswith("---")
        for line in text.splitlines()
    )


def diff_fingerprint(workdir: str | Path, base_branch: str, doc_path: str) -> str:
    """The exact diff text `diff_removes_content()` inspected for
    `doc_path` -- for a caller that needs to tell whether the SAME diff
    dev already gave a reason for is still the one in front of it, or a
    later edit changed what is being judged (`pr_cycle.
    _add_doc_move_findings()`'s own two-consecutive-declines settling: see
    that function's docstring).

    Never `None` -- an unreadable diff fingerprints as the empty string,
    the one value two separate unreadable calls always agree on, so a
    caller comparing fingerprints across cycles reads "still can't tell"
    consistently rather than as a spurious change. `diff_removes_content()`
    reads that same unreadable case as `True` (fail open, block); this
    reads it as an inert fingerprint instead, since a caller that never
    gets a real diff to compare can never legitimately reach two matching
    ones either."""
    return _diff_text(workdir, base_branch, doc_path) or ""


def _message(pr_label: str, doc: str, refs: list[str]) -> str:
    plural = len(refs) != 1
    return (
        f"{pr_label}'s files: declares the existing doc `{doc}`, which "
        f"{', '.join(refs)} reference{'' if plural else 's'} by path but "
        "does not declare in this PR's own files -- if this PR moves or removes content out of "
        f"`{doc}`, add {'them' if plural else 'it'} to `files:` here (and fix the reference), or add a "
        "prerequisite PR that repoints the reference first."
    )


def diff_message(pr_label: str, doc: str, suspects: list[str]) -> str:
    lines = "\n".join(f"  {s}" for s in suspects)
    return (
        f"{pr_label}'s diff removed content from `{doc}` that these lines outside this PR's own "
        f"files: still point at:\n{lines}\n"
        "Add each file to `files:` here and fix the reference, or add a prerequisite PR that "
        "repoints it first. A line that does not point at removed content is declined, not fixed."
    )


def check_diff(
    files: list[str], workdir: str | Path, base_branch: str, doc: str, *,
    plan_path: str | None = None,
) -> list[str]:
    """The lines outside `files` that point at content this unit's diff
    removed from `doc` (`suspect_references()`), empty when none does or
    `doc` is not an existing doc. `plan_path` as `check_unit()`."""
    workdir = Path(workdir)
    if not doc.lower().endswith(_DOC_EXTS) or not (workdir / doc).is_file():
        return []
    refs = referencers(workdir, doc, files, plan_path=plan_path)
    return suspect_references(workdir, base_branch, doc, refs)[0]


def suspect_file(suspect: str) -> str:
    """The referencing file a `suspect_references()` line names:
    `docs/a.md:12: text` -> `docs/a.md`."""
    return suspect.split(":", 1)[0]


def check_unit(
    pr_label: str, files: list[str], docs: list[str], workdir: str | Path, *,
    plan_path: str | None = None,
) -> list[str]:
    """One advisory string per doc in `docs` that some file outside
    `files` still references by path.

    `plan_path` (relative to `workdir`), when given, is never itself
    counted as a referencer. The plan document that describes this very
    unit necessarily restates the doc's path -- this PR's own manifest
    line, a sibling PR's manifest line that also declares it, an Item
    instructing the doc be edited -- none of which is a dangling pointer
    left behind by a move; it is the plan authoring itself, not shipped
    state (project-d incident, 2026-09-21). Other plans in its directory
    are skipped too (`_is_plan_doc()`)."""
    workdir = Path(workdir)
    advisories = []
    for f in docs:
        if not f.lower().endswith(_DOC_EXTS) or not (workdir / f).is_file():
            continue
        refs = referencers(workdir, f, files, plan_path=plan_path)
        if not refs:
            continue
        advisories.append(_message(pr_label, f, refs))
    return advisories


# Words saying a PR takes content out of a doc (project-e plan 60 PR 6: "옮긴다").
_MOVE_RE = re.compile(
    r"\b(?:mov|relocat|remov|delet|renam|split|extract|retir)\w*"
    r"|옮기|옮긴|옮겨|이동|삭제|제거|지우|지운|지워|분리|가르|가른|갈라|떼어|이관|폐기",
    re.IGNORECASE,
)
# A path or a doc's file name, dropped before `_MOVE_RE` looks for a verb:
# `docs/retired-keys.md` names a file, not a retirement.
_PATH_RE = re.compile(r"[\w-]+(?:/[\w.-]+)+|[\w-]+\.(?:md|rst|adoc)\b")
# A list item, a paragraph or a `**Subsection**` label starts a new chunk.
_CHUNK_START_RE = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|\*\*|$)")
_ROLLBACK = "**Rollback"


def _chunks(section: list[str]) -> list[str]:
    """A PR section's list items and paragraphs, each joined across its
    wrapped lines. Rollback is left out: it undoes the PR rather than
    saying what the PR removes."""
    chunks, current, rollback = [], [], False
    for line in section:
        if _CHUNK_START_RE.match(line):
            chunks.append(" ".join(current))
            current = []
        if line.lstrip().startswith("**"):
            rollback = line.lstrip().startswith(_ROLLBACK)
        if not rollback:
            current.append(line.strip())
    chunks.append(" ".join(current))
    return [c for c in chunks if c]


def _moves_out(chunks: list[str], doc: str) -> bool:
    """Whether one chunk names `doc` and says content moves or goes."""
    name = Path(doc).name
    return any(name in c and _MOVE_RE.search(_PATH_RE.sub(" ", c)) for c in chunks)


def check(plan_file: str, workdir: str | Path) -> list[str]:
    """One advisory string per PR unit whose declared, already-existing doc
    its prose moves or removes content out of, and that a file outside the
    unit's own `files:` references by path. Empty when the plan has no
    manifest, or nothing is flagged."""
    parsed = parse_plan.parse(plan_file)
    if not parsed.get("has_manifest"):
        return []
    workdir = Path(workdir)
    try:
        plan_path = str(Path(plan_file).resolve().relative_to(workdir.resolve()))
    except (OSError, ValueError):
        plan_path = None
    lines = Path(plan_file).read_text(encoding="utf-8").splitlines()
    advisories = []
    for unit in parsed["pr_units"]:
        start, end = unit["section_lines"] or (1, 0)
        chunks = _chunks(lines[start - 1:end])
        moved = [f for f in unit["pr_files"] if _moves_out(chunks, f)]
        advisories += check_unit(
            f"PR {unit['pr_index']}", unit["pr_files"], moved, workdir, plan_path=plan_path,
        )
    return advisories
