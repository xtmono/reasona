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
  runs at `refine-plan` time, ADVISORY -- the plan is still a draft, so a
  false positive costs the author one line of judgment.
- `pr_cycle.run_pr_cycle()`'s own review-cycle hook calls `check_diff()`
  per doc THIS unit's diff removed content from. It reads each referencing
  line for what it points at inside the doc (`#anchor`, `§N`, `「heading」`
  after the doc's path) and compares the doc's outline at the merge base
  with HEAD (`References`). Only a target the diff removed is BLOCKING
  (`broken`) -- a fact dev can always clear by repointing the line, so the
  gate needs no way to decline it. A target missing before the PR (`stale`)
  is reported, and a path-only line is the reviewers' to judge (`prose`).
  A doc the diff deleted or renamed away has no outline at HEAD: every
  line still naming it is the reviewers' to judge too (`deleted`).
  Measured on project-e plans 62-1 and 63 (2026-09-30): the line-level guess
  this replaced flagged 314 lines, none of them broken by their PR's diff.
  A broken or prose line whose file a later unit declares, one that
  depends_on this unit directly or through another (`successors()`), is
  handed to that unit instead (`References.handed`), and that unit's own
  review raises it while it still dangles (`still_dangling()`). Measured
  on project-e plan 64 (2026-10-01): the plan left the source comments pointing
  at the sections PR 19 and PR 24 split to PR 41-43, so the doc PRs share
  no source file with the units running beside them; raised here instead,
  each failed with both reviewers passing.

`check_unit()` stays at path-string level: at refine-plan time there is no
diff to say which section moves. `check()` reads the plan's own prose
instead and checks only a doc its PR says it moves or removes content out
of (`_moves_out()`): a doc edited in place keeps every pointer to it valid,
and flagging each referenced one raised nine advisories on project-d
plan 04 (2026-09-29) with nothing to act on. The doc's path is matched at a token
boundary so a longer path that merely contains it (`docs/deployment.md.bak`,
`old/docs/deployment.md`) is not mistaken for a live pointer to it. A
referencer a later dependent unit declares is that unit's, as at review time.

Plan documents in the running plan's own directory are never referencers
(`_is_plan_doc()`): the running plan restates the doc as authoring, and a
merged one is a record the target repository may forbid editing (project-e
`agent/agent-guide.md`) -- naming it as a file to add leaves dev nothing it
may do.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from reasona import worktree
from reasona.plan import parse_plan
from reasona.plan_compile import PRUnit, covers, parse_manifest_units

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
    hits = []
    for rel in _candidate_files(workdir, doc_path):
        if covers(rel, declared) or _is_plan_doc(rel, plan_path):
            continue
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(_mentions(line, doc_path, rel) for line in text.splitlines()):
            hits.append(rel)
    return sorted(hits)


_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
# A paragraph's bold label at its line's start, its own `.`/`:` dropped:
# `**X**.`, `**X.**`, `- **X** —`.
_LABEL_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?\*\*([^*\n]+?)[.:]?\*\*", re.MULTILINE)
# A label's closing note, which a citation leaves out: `**X (D4, 2026-07-14)**`
# is cited 「X」. Set off by a space: `**양성(D6)**` and `**f()**` keep theirs.
_LABEL_NOTE_RE = re.compile(r"\s+\([^()]+\)$")
# A heading's number, after any symbol it leads with: `## ⚠ 3. N+3` is §3.
_LEADING_NUMBER_RE = re.compile(r"^[^\w\s]*\s*(\d+(?:\.\d+)*)\.?(?:\s|$)")
# What a reference can point at inside a doc, when written right after its
# path: `doc.md#anchor`, `doc.md §2.1`, `doc.md 「heading」`, `` doc.md §`name` ``.
_ANCHOR_RE = re.compile(r"#([^\s)\]>`'\"]+)")
_TARGET_RE = re.compile(r"§\s*`(?P<named>[^`\n]+)`|「(?P<name>[^」]+)」|§\s*(?P<number>\d+(?:\.\d+)*)")
# What may stand between a doc's path and its first target, and between two
# targets: quote, link and list punctuation, then at most one word of up to
# three characters -- `「A」의 「B」`, `§1.1 and §2.1`, `doc.md(§7.3`. A longer
# gap starts another phrase, whose target is not the doc's: `「A」, plan §3.9`,
# `「A」가 정의한다. 이 문서 §5.5`.
_TARGET_GAP_RE = re.compile(r"(?:[`'\"*\s,;/·&+()]|\]\([^)]*\))*(?:[^\s「」§#`,;()\[\]]{1,3}\s+)?")
# Any doc path: where one doc's reference ends and the next one's begins.
_DOC_PATH_RE = re.compile(r"[\w.-]*[\w-](?:/[\w.-]+)*\.(?:md|rst|adoc)\b")
# A table cell's end, unless escaped: a doc's reference stays in its cell.
_CELL_END_RE = re.compile(r"(?<!\\)\|")


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: `## 2.1 Ports` -> `21-ports`."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("`", "").strip()).lower()


@dataclass(frozen=True)
class _Outline:
    """The headings a doc's text carries, in the three forms a reference
    names them by, and its paragraphs' bold labels."""

    slugs: frozenset[str]
    numbers: frozenset[str]
    names: tuple[str, ...]
    labels: frozenset[str]

    @classmethod
    def of(cls, text: str) -> "_Outline":
        headings = _HEADING_RE.findall(text)
        labels = _LABEL_RE.findall(text)
        unnoted = (_LABEL_NOTE_RE.sub("", label) for label in labels)
        return cls(
            slugs=frozenset(_slug(h) for h in headings),
            numbers=frozenset(m.group(1) for h in headings if (m := _LEADING_NUMBER_RE.match(h.strip()))),
            names=tuple(_norm(h) for h in headings),
            labels=frozenset(_norm(label) for label in [*labels, *unnoted] if label.strip()),
        )

    def has(self, target: str) -> bool:
        kind, value = target[0], target[1:]
        if kind == "#":
            return value.lower() in self.slugs
        if kind == "§":
            return value in self.numbers
        name = _norm(value.strip("「」"))
        return any(name == h or name in h for h in self.names)

    def finds(self, target: str) -> bool:
        """`has()`, or a `「name」` that is a paragraph's whole bold label
        (project-e plan 66-3, six lines), with or without its closing note
        (`_LABEL_NOTE_RE`; project-e plan 66-7). Asked of the tree a line points
        into now, never of the base: a label is no heading, so removing one
        is reported (`stale`) and never blocks (`broken`). Whole, since a
        doc holds many short labels (project-e: 12,285, 941 of four characters or
        fewer) that a part of a name would match by chance."""
        return self.has(target) or (target[0] == "「" and _norm(target.strip("「」")) in self.labels)


def _mentions(line: str, doc: str, rel: str) -> list[re.Match[str]]:
    """Where `line`, a line of the file `rel`, names `doc`. A Markdown
    link's target is relative to `rel`'s directory: `(README.md)` in
    `docs/config/axes.md` is `docs/config/README.md`, not the root one
    (project-e plan 66-3)."""
    return [m for m in _boundary_pattern(doc).finditer(line) if not _links_elsewhere(line, m, doc, rel)]


def _links_elsewhere(line: str, mention: re.Match[str], doc: str, rel: str) -> bool:
    if not line.endswith("](", 0, mention.start()):
        return False
    return posixpath.normpath(posixpath.join(posixpath.dirname(rel), mention.group(0))) != doc


def _targets(line: str, doc: str, rel: str) -> list[str]:
    """What `line`, a line of the file `rel`, points at inside `doc`: `#anchor`,
    `§N`, `「name」` and `` §`name` `` written right after a mention of its
    path, each joined to the one before by `_TARGET_GAP_RE`, before the next
    doc path or table cell. A `§N` inside a `「name」` is part of the name,
    and one after another doc's path is that doc's -- read otherwise,
    `glossary.md §4.25 and implementation.md §12.4` checked `§4.25` against
    the second doc (project-e plan 63, 268 of 314 flagged lines). One in the next
    cell is not the doc's either (project-e plan 66-3, `| axes.md §8 | 이 문서 §4.14 |`),
    nor one past a longer gap (project-e plans 65-1 to 66-8: 27 of 47 stale targets
    past the first one, and 2 of the other 20 lost)."""
    targets: list[str] = []
    for mention in _mentions(line, doc, rel):
        next_doc = next(
            (m.start() for m in _DOC_PATH_RE.finditer(line, mention.end()) if not _same_doc(m.group(0), mention.group(0))),
            len(line),
        )
        cell_end = _CELL_END_RE.search(line, mention.end())
        end = min(next_doc, cell_end.start()) if cell_end else next_doc

        pos = mention.end()
        if anchor := _ANCHOR_RE.match(line, pos, end):
            targets.append("#" + anchor.group(1))
            pos = anchor.end()

        # Each target, then the gap to the next: the chain ends at the first gap
        # no target follows.
        while target := _TARGET_RE.match(line, _TARGET_GAP_RE.match(line, pos, end).end(), end):
            number, name = target["number"], target["named"] or target["name"]
            targets.append(f"§{number}" if number else f"「{name}」")
            pos = target.end()
    return targets


def _same_doc(path: str, doc_path: str) -> bool:
    """`path` is `doc_path` written relative -- a Markdown link's own target,
    `[`docs/config/axes.md`](config/axes.md) §8`, which does not end the
    doc's reference."""
    return doc_path == path or doc_path.endswith("/" + path.lstrip("./"))


@dataclass(frozen=True)
class Handover:
    """The broken and prose lines a later unit takes over
    (`References.handed`), and the targets this unit's diff removed among
    them -- what that unit's own review checks its lines no longer point
    at (`still_dangling()`)."""

    broken: list[str] = field(default_factory=list)
    prose: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class References:
    """The lines outside a unit's `files:` that name a doc its diff changed,
    as `path:line: text`, in three kinds, plus the ones handed on:

    - `broken`: a target the doc had at the merge base and no longer has --
      this diff broke it. Suffixed `  [gone: <targets>]`.
    - `stale`: every missing target was already missing at the merge base --
      a pointer this diff did not break.
    - `prose`: a path with no target to check, listed only when a heading
      left the doc; whether it means the moved content is a reviewer's call
      (project-e plan 60 PR 6: `the procedure docs/deployment.md`).
    - `handed`: a broken or prose line whose file a later unit declares
      (`successors()`), keyed by that unit's index. The plan assigned it
      there, so this unit is not asked to fix it (project-e plan 64 PR 19).
    - `kept`: a broken line whose every removed target this unit's
      `kept_references:` declares for its file. It cites the target as a
      record, so repointing it would falsify it (project-e plan 64 PR 20).
    - `deleted`: a line naming a doc this diff deleted or renamed away.
      Suffixed `  [gone: <doc path>]`. The reviewers' to judge, never
      BLOCKING: a changelog or a decision record cites an old path on
      purpose (project-e plan 66: 19 such lines were reported nowhere). Handed
      on as `prose`.
    """

    broken: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    prose: list[str] = field(default_factory=list)
    handed: dict[str, Handover] = field(default_factory=dict)
    kept: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)


def _diff_text(workdir: str | Path, base_branch: str, doc_path: str) -> str | None:
    """Raw `git diff --unified=0 base...HEAD -- doc_path` output, or `None`
    on any git failure (not a git repo, `base_branch` unreachable, a timed
    out process)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(workdir), "diff", "--unified=0", f"{base_branch}...HEAD", "--", doc_path],
            capture_output=True, text=True, errors="ignore", timeout=30,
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

    `pr_cycle._doc_move_references()` reads only a doc this is true of,
    sparing the reference scan on a doc only added to (62-dev, project-e plan 62
    PR 8: 336 referencing files).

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


def _message(pr_label: str, doc: str, by_target: dict[str, list[str]], path_only: list[str], named: set[str]) -> str:
    """Locations only, grouped by the section they name: on project-e plan 64 the
    lines' own text made the advisory 2.6 times the plan, and the advisory
    rides in every plan reviewer's prompt."""
    message = (
        f"{pr_label} moves content out of `{doc}`, and lines outside its files: point into it. Account "
        "for each line pointing at a section this PR moves or removes: fix it here (its file in this "
        "PR's files:), give its file to a later PR that depends_on this one, or declare it in "
        "kept_references if it cites the section as a record. A line left to none is BLOCKING."
    )
    for target, where in sorted(by_target.items()):
        mark = " (named in this PR)" if target in named else ""
        message += f"\n  {target}{mark}: {', '.join(where)}"
    if path_only:
        message += (
            "\n  By path alone, a reviewer's to judge unless a later PR takes the file: " + ", ".join(path_only)
        )
    return message


def _merge_base_text(workdir: Path, base_branch: str, doc_path: str) -> str:
    """`doc_path` at the merge base of `base_branch` and HEAD -- the tree the
    diff (`base...HEAD`) is taken against -- or `""` when git cannot say.
    Decoded as `check_diff()` reads the HEAD text (`errors="ignore"`), so a
    heading holding a byte that is not UTF-8 is one name on both sides."""
    try:
        base = subprocess.run(
            ["git", "-C", str(workdir), "merge-base", base_branch, "HEAD"],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        if not base:
            return ""
        shown = subprocess.run(
            ["git", "-C", str(workdir), "show", f"{base}:{doc_path}"],
            capture_output=True, text=True, errors="ignore", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return shown.stdout if shown.returncode == 0 else ""


def successors(units: list[PRUnit], index: str) -> list[PRUnit]:
    """The units that depend_on `index`, directly or through another, in
    plan order: each merges after it, so a line one of them declares can be
    left to it."""
    later = {index}
    changed = True
    while changed:
        changed = False
        for unit in units:
            if unit.index not in later and later & set(unit.depends_on):
                later.add(unit.index)
                changed = True
    return [u for u in units if u.index in later and u.index != index]


def _assignee(rel: str, later: list[PRUnit]) -> str | None:
    return next((u.index for u in later if covers(rel, u.files)), None)


def check_diff(
    files: list[str], workdir: str | Path, base_branch: str, doc: str, *,
    plan_path: str | None = None, successors: list[PRUnit] = (), kept: dict[str, list[str]] | None = None,
) -> References:
    """The lines outside `files` that name `doc`, sorted by what this
    unit's diff did to what they point at (`References`). A doc the merge
    base has and HEAD does not, deleted or renamed away, is read as
    `_deleted_references()` reads it; empty when `doc` is no doc, or one
    neither tree has. Never capped: 62-dev's project-e plan 62 PR 8 doc had 115
    referencing files. `plan_path` as `check_unit()`; `successors` as
    `successors()` returns them for this unit; `kept` is this unit's
    `PRUnit.kept_references`."""
    kept = kept or {}
    workdir = Path(workdir)
    refs = References()
    if not doc.lower().endswith(_DOC_EXTS):
        return refs
    if not (workdir / doc).is_file():
        if not _merge_base_text(workdir, base_branch, doc):
            return refs
        return _deleted_references(files, workdir, doc, plan_path=plan_path, successors=successors, kept=kept)
    head = _Outline.of((workdir / doc).read_text(encoding="utf-8", errors="ignore"))
    base = _Outline.of(_merge_base_text(workdir, base_branch, doc))
    heading_left = bool(set(base.names) - set(head.names))

    for rel in referencers(workdir, doc, files, plan_path=plan_path):
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        assignee = _assignee(rel, successors)
        for number, line in enumerate(text.splitlines(), start=1):
            if not _mentions(line, doc, rel):
                continue
            where = f"{rel}:{number}: {line.strip()}"
            targets = _targets(line, doc, rel)
            gone = [t for t in targets if not head.finds(t)]
            broken = [t for t in gone if base.has(t)]
            if gone and not broken:
                refs.stale.append(f"{where}  [gone: {', '.join(gone)}]")
                continue
            if (targets and not broken) or (not targets and not heading_left):
                continue

            # A broken or prose line: kept as a record, this unit's, or the
            # later unit's the plan assigned its file to.
            entry = f"{where}  [gone: {', '.join(broken)}]" if broken else where
            if broken and set(broken) <= set(kept.get(rel, ())):
                refs.kept.append(entry)
                continue
            if assignee is None:
                (refs.broken if broken else refs.prose).append(entry)
                continue
            handover = refs.handed.setdefault(assignee, Handover())
            (handover.broken if broken else handover.prose).append(entry)
            handover.gone.extend(t for t in broken if t not in handover.gone)
    return refs


def _deleted_references(
    files: list[str], workdir: Path, doc: str, *,
    plan_path: str | None, successors: list[PRUnit], kept: dict[str, list[str]],
) -> References:
    """Every line outside `files` still naming `doc`, which this diff
    deleted or renamed away (`References.deleted`). A line whose targets
    the unit keeps as a record is `kept`; one a later unit declares is
    handed to it as `prose`."""
    refs = References()
    for rel in referencers(workdir, doc, files, plan_path=plan_path):
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        assignee = _assignee(rel, successors)
        for number, line in enumerate(text.splitlines(), start=1):
            if not _mentions(line, doc, rel):
                continue
            entry = f"{rel}:{number}: {line.strip()}  [gone: {doc}]"
            targets = _targets(line, doc, rel)
            if targets and set(targets) <= set(kept.get(rel, ())):
                refs.kept.append(entry)
                continue
            if assignee is None:
                refs.deleted.append(entry)
                continue
            refs.handed.setdefault(assignee, Handover()).prose.append(entry)
    return refs


def still_dangling(
    workdir: str | Path, doc: str, gone: list[str], files: list[str], *, plan_path: str | None = None,
) -> list[str]:
    """The lines in `files` that name `doc` and still point at one of
    `gone`, a target an earlier unit removed and handed to this one
    (`Handover`). Read by target rather than by recorded line, so a line
    that moved -- its file split into a module, as project-e plan 64 PR 44 does
    before PR 41 -- is still found."""
    workdir = Path(workdir)
    if not (workdir / doc).is_file():
        return []
    head = _Outline.of((workdir / doc).read_text(encoding="utf-8", errors="ignore"))
    lines = []
    for rel in _candidate_files(workdir, doc):
        if not covers(rel, files) or _is_plan_doc(rel, plan_path):
            continue
        lines += _dangling_in(workdir, rel, doc, gone, head)
    return sorted(lines)


def recheck_stale(workdir: str | Path, doc: str, entry: str) -> list[str]:
    """A `References.stale` entry read again on the tree at `workdir`: the
    lines of its file that still point at one of its missing targets,
    found by target as `still_dangling()` finds them, so a line that moved
    is still found and one repointed is not. When `doc` is no longer a
    file every target is missing, and a line still pointing at one of the
    entry's is kept."""
    workdir = Path(workdir)
    rel, _, gone = entry_location(entry)
    text = (workdir / doc).read_text(encoding="utf-8", errors="ignore") if (workdir / doc).is_file() else ""
    return _dangling_in(workdir, rel, doc, gone, _Outline.of(text))


def _dangling_in(workdir: Path, rel: str, doc: str, gone: list[str], head: _Outline) -> list[str]:
    """The lines of `rel` pointing at one of `gone` that `head` lacks."""
    try:
        text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    lines = []
    for number, line in enumerate(text.splitlines(), start=1):
        missing = [t for t in _targets(line, doc, rel) if t in gone and not head.finds(t)]
        if missing:
            lines.append(f"{rel}:{number}: {line.strip()}  [gone: {', '.join(missing)}]")
    return lines


def entry_location(entry: str) -> tuple[str, int, list[str]]:
    """`(path, line, removed targets)` of a `References.broken` entry,
    `rel:n: text  [gone: §6, 「x」]`."""
    rel, number, _ = entry.split(":", 2)
    gone = entry.rsplit("[gone: ", 1)[1].rstrip("]") if "[gone: " in entry else ""
    return rel, int(number), [t for t in gone.split(", ") if t]


def merge_kept(*declarations: dict[str, list[str]]) -> dict[str, list[str]]:
    """Several `kept_references`-shaped maps as one, targets de-duplicated
    in first-seen order."""
    merged: dict[str, list[str]] = {}
    for kept in declarations:
        for rel, targets in kept.items():
            merged.setdefault(rel, [])
            merged[rel] += [t for t in targets if t not in merged[rel]]
    return merged


def handed_message(pr_label: str, from_label: str, doc: str, lines: list[str]) -> str:
    listed = "\n".join(f"  {line}" for line in lines)
    return (
        f"{from_label}'s diff removed headings of `{doc}` and handed these lines to {pr_label}, whose "
        f"files: declare them; they still point at the removed headings:\n{listed}\n"
        "Repoint each reference."
    )


def broken_message(pr_label: str, doc: str, broken: list[str]) -> str:
    lines = "\n".join(f"  {b}" for b in broken)
    return (
        f"{pr_label}'s diff removed headings of `{doc}` that these lines outside this PR's own "
        f"files: still point at:\n{lines}\n"
        "No later PR that depends_on this one declares these files, so the lines are this PR's, "
        "whatever the plan's prose says about another PR fixing them: add each file to this PR's own "
        "`files:` entry and repoint the line. Never edit another PR's entry. Decline a line only when "
        "it cites the removed heading as a record (a defect's evidence, a move's history), saying so; "
        "the reviewers then judge the claim."
    )


def check_unit(
    pr_label: str, files: list[str], docs: list[str], workdir: str | Path, *,
    plan_path: str | None = None, named: dict[str, set[str]] | None = None,
) -> list[str]:
    """One advisory string per doc in `docs` that some file outside
    `files` names: each section of it a line names, with the `path:line`
    locations naming it, and the files naming it by path alone.
    A section in `named[doc]` -- one this PR's own prose names for that doc
    -- is marked. project-e plan 64 PR 20: an advisory naming only the
    referencing files left its author unable to find the two backlog lines
    that cited the moved sections as records.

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
    for doc in docs:
        if not doc.lower().endswith(_DOC_EXTS) or not (workdir / doc).is_file():
            continue
        by_target: dict[str, list[str]] = {}
        path_only: list[str] = []
        for rel in referencers(workdir, doc, files, plan_path=plan_path):
            try:
                text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            targeted = False
            for number, line in enumerate(text.splitlines(), start=1):
                targets = _targets(line, doc, rel)
                for target in targets:
                    by_target.setdefault(target, []).append(f"{rel}:{number}")
                targeted |= bool(targets)
            if not targeted:
                path_only.append(rel)
        if by_target or path_only:
            advisories.append(_message(pr_label, doc, by_target, path_only, (named or {}).get(doc, set())))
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


# Another PR as the subject of a move, up to its verb: "§PR 19가 옮기",
# "PR 19 moves". project-e plan 64 PR 21's Design named a section "§PR 19가
# 옮기는", and the advisory read PR 21 as moving it.
_OTHER_PR_MOVE_RE = re.compile(
    r"(?:§\s*)?PR[ -]?(?P<index>\d[\w.]*)\s*(?:이|가|은|는)?\s[^.。\n]*?(?:" + _MOVE_RE.pattern + ")",
    re.IGNORECASE,
)


def _moves_out(chunks: list[str], doc: str, index: str) -> bool:
    """Whether one chunk names `doc` and says content moves or goes, not
    counting a move another PR than `index` makes."""
    name = Path(doc).name

    def _own(chunk: str) -> str:
        return _OTHER_PR_MOVE_RE.sub(lambda m: m.group(0) if m.group("index") == index else " ", chunk)

    return any(name in c and _MOVE_RE.search(_PATH_RE.sub(" ", _own(c))) for c in chunks)


def check(plan_file: str, workdir: str | Path) -> list[str]:
    """One advisory string per PR unit whose declared, already-existing doc
    its prose moves or removes content out of, and that a file outside the
    unit's own `files:` references by path, plus each unit's
    `kept_references` to confirm. Empty when the plan has no manifest, or
    nothing is flagged."""
    advisories = []
    for _, moved, kept in _unit_advisories(plan_file, workdir):
        advisories += moved + ([kept] if kept else [])
    return advisories


def check_by_unit(plan_file: str, workdir: str | Path) -> dict[str, list[str]]:
    """`check()`'s moved-doc advisories by unit index, only for units that
    have one -- what `orchestrate.run_plan()` recounts on the tree a run
    starts from."""
    return {index: moved for index, moved, _ in _unit_advisories(plan_file, workdir) if moved}


def _unit_advisories(plan_file: str, workdir: str | Path) -> list[tuple[str, list[str], str | None]]:
    """`(index, moved-doc advisories, kept_references advisory)` per unit,
    in plan order."""
    parsed = parse_plan.parse(plan_file)
    if not parsed.get("has_manifest"):
        return []
    workdir = Path(workdir)
    plan_path: str | None = None
    located = False
    text = Path(plan_file).read_text(encoding="utf-8")
    lines = text.splitlines()
    units = parse_manifest_units(text)[0]
    kept_by_index = {u.index: u.kept_references for u in units}
    result = []
    for unit in parsed["pr_units"]:
        index = unit["pr_index"]
        start, end = unit["section_lines"] or (1, 0)
        chunks = _chunks(lines[start - 1:end])
        moved = [f for f in unit["pr_files"] if _moves_out(chunks, f, index)]
        kept = kept_by_index.get(index, {})
        if moved and not located:
            plan_path, located = _plan_path(Path(plan_file), workdir), True

        # A file a later dependent unit declares is that unit's to fix; a
        # kept one is listed for the author to confirm instead.
        assigned = [f for u in successors(units, index) for f in u.files]
        named = {doc: {t for c in chunks for t in _targets(c, doc, plan_path or "")} for doc in moved}
        advisories = check_unit(
            f"PR {index}", unit["pr_files"] + assigned + list(kept), moved, workdir,
            plan_path=plan_path, named=named,
        )
        kept_message = _kept_advisory(f"PR {index}", kept, unit["pr_files"], workdir) if kept else None
        result.append((index, advisories, kept_message))
    return result


def _plan_path(plan_file: Path, workdir: Path) -> str | None:
    """`plan_file`'s path as the files read from `workdir` are named.

    refine-plan checks the copy in its run worktree while reading `workdir`,
    the operator's checkout: against `workdir` that copy's path named no
    plan directory, and every plan beside it read as a referencer. So the
    plan is placed within its own checkout, at `workdir`'s place within
    `workdir`'s checkout."""
    try:
        plan = plan_file.resolve()
        plan_root = worktree.git_toplevel(plan.parent)
        work_root = worktree.git_toplevel(workdir)
        if plan_root is None or work_root is None:
            return str(plan.relative_to(workdir.resolve()))
        offset = workdir.resolve().relative_to(work_root.resolve())
        return str(plan.relative_to(plan_root.resolve()).relative_to(offset))
    except (OSError, ValueError):
        return None


def _kept_advisory(pr_label: str, kept: dict[str, list[str]], files: list[str], workdir: Path) -> str:
    """The lines `kept` exempts, for the author to confirm each is a
    record, and each declared target no line names -- a typo, or a line
    already gone, that would otherwise keep nothing unseen."""
    docs = [f for f in files if f.lower().endswith(_DOC_EXTS)]
    found, unmatched = [], []
    for rel, targets in kept.items():
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        named = set()
        for number, line in enumerate(text.splitlines(), start=1):
            hits = {t for doc in docs for t in _targets(line, doc, rel)} & set(targets)
            if hits:
                found.append(f"  {rel}:{number}: {line.strip()}")
                named |= hits
        unmatched += [f"  {rel}: {t}" for t in targets if t not in named]
    message = (
        f"{pr_label} keeps these lines citing its docs as a record (kept_references) -- confirm each "
        "records an earlier state, such as a defect's evidence or a move's history, and none tells a "
        "reader where the content is now:\n" + "\n".join(found)
    )
    if unmatched:
        message += "\nThese declared targets match no line naming a doc this PR declares:\n" + "\n".join(unmatched)
    return message
