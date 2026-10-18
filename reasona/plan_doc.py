"""Plan-document preflight -- decides whether one plan document is shippable.

Pure: no `git`/`gh` call, no subprocess of its own (`plan.format_gate.gate()`
shells out to a lint tool, never to `git`/`gh`), no process started. `gate()`
itself reaches for `git rev-parse --show-toplevel` only when its own
`repo_root` argument is `None` -- `preflight()` never passes it `None`: its
own `repo_root` is required of the caller, so the root handed on is always
the real repository root and that probe is never reached. The repository
state a decision needs -- tracked or not, working-tree changes,
commits ahead of base that touch the file -- arrives as arguments; querying
it is `ship_plan.py`'s job (PR 3), not this module's.

`preflight()` is the single entry point most callers want: structure gate,
markdown lint gate, document-state classification, subject derivation and
context extraction, in one pass, collapsed into one `PlanDocResult`.
`classify_state()`, `ship_set_delta()` and `scope_guard()` are exposed
separately too -- each is a total, pure function in its own right, and PR 3's
driver calls them again on its own (post-commit, post-dispatch) snapshots
that `preflight()` never sees.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from reasona import open_decisions as decisions
from reasona.plan import format_gate
from reasona.plan_compile import fenced_lines, pr_sections
from reasona.plan import parse_plan as plan_parser
from reasona.squash import SquashMessage, display_width
from reasona.squash import guard as squash_guard

#: Same budget and unit (display columns) `gh_pr._TITLE_WIDTH_LIMIT` and
#: `squash._TITLE_WIDTH_LIMIT` use for a PR/commit title. A third literal
#: `100`, not a shared one -- both of those are private to their own modules
#: and neither file sits in this PR's manifest, so consolidating the three
#: into one constant is not this PR's change to make.
_SUBJECT_TOTAL_WIDTH = 100

_PLAN_PREFIX_RE = re.compile(r"^Plan\s+\S+:\s*")
_PLAN_PATH_RE = re.compile(r"docs/plans/\S+\.md")
_H1_RE = re.compile(r"^#\s+(.+?)\s*$")


class DocState(str, Enum):
    """The document's shippability state, over the three driver-supplied
    inputs `classify_state()` totals: tracked-or-not, working-tree changes,
    commits ahead of base that touch the file."""

    NEW = "new"
    UPDATE = "update"
    COMMITTED = "committed"
    NOTHING_TO_SHIP = "nothing-to-ship"


@dataclass
class PlanDocUnit:
    index: str
    title: str
    depends_on: list[str] = field(default_factory=list)


@dataclass
class PlanDocContext:
    """What `plan_doc_body.build()` consumes -- one shape, defined once here
    so the preflight and the body builder never restate it."""

    h1: str
    subject: str
    background: str
    units: list[PlanDocUnit]
    open_decision_total: int
    open_decision_undecided: int
    open_decision_undecided_keys: list[str]
    #: The markdown lint tool that actually ran (`diagnostics["lint"]["tool"]`),
    #: `None` when the gate was skipped for want of configuration. A passing
    #: `PlanDocResult` is reached either way, so without this the body builder
    #: cannot tell a lint gate that PASSED from one that never ran, and its
    #: `## Test` sentence would claim a gate that did not run.
    lint_tool: str | None


@dataclass
class PlanDocResult:
    """`passed=True` verifies the structure gate, the markdown lint gate and
    the document state only -- it says NOTHING about scope. `preflight()`
    never calls `scope_guard()` or `ship_set_delta()` itself; those are
    separate, pure functions the driver runs on its own git snapshots
    (`ship_plan.py`, PR 3). A passing result here does not mean nothing
    outside the ship-set was touched -- that half still has to be run."""

    passed: bool
    reason: str
    violations: list[str]
    state: DocState | None
    #: Exactly as the caller passed it -- absolute or relative, unnormalized.
    #: NOT the git namespace: use it to name the file the caller named, never
    #: to match a `git status`/`git diff` line.
    plan_file: str
    #: Repo-root-relative -- the namespace `git status --porcelain` prints and
    #: `ship_set_delta()` compares against.
    ship_set: frozenset[str]
    branch: str | None
    commits_ahead: list[str]
    context: PlanDocContext | None
    diagnostics: dict = field(default_factory=dict)


def classify_state(
    *, tracked: bool, working_tree_changed: bool, commits_ahead: Sequence[str] = (),
) -> DocState:
    """Total over the three inputs: `new` when untracked; else `update` when
    the working tree carries a change; else `committed` when a commit ahead
    of base already carries the file; else `nothing-to-ship`."""
    if not tracked:
        return DocState.NEW
    if working_tree_changed:
        return DocState.UPDATE
    if commits_ahead:
        return DocState.COMMITTED
    return DocState.NOTHING_TO_SHIP


#: The one-character C escapes `git` emits inside a quoted path, mapped to
#: the byte each one stands for. Anything else after a backslash is an octal
#: `\NNN` byte.
_PORCELAIN_ESCAPES = {
    "a": 0x07, "b": 0x08, "f": 0x0C, "n": 0x0A,
    "r": 0x0D, "t": 0x09, "v": 0x0B, '"': 0x22, "\\": 0x5C,
}
_OCTAL_DIGITS = "01234567"


def _unquote_porcelain(path: str) -> str:
    r"""Decode the C-style quoting `git status --porcelain` applies to any path
    outside plain ASCII (`core.quotePath`, on by default): a plan file named
    `docs/plans/03-계획.md` is printed as
    `"docs/plans/03-\352\263\204\355\232\215.md"`. Stripping the quotes alone
    leaves the octal escapes in place, which puts the status line in a
    different path namespace from `ship_set` and the fingerprint maps -- the
    one namespace `ship_set_delta()` exists to compare within.

    An unquoted path is returned unchanged; `git` quotes only when it has to.
    """
    if len(path) < 2 or not (path.startswith('"') and path.endswith('"')):
        return path

    body = path[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        if body[i] != "\\":
            out.extend(body[i].encode("utf-8"))
            i += 1
            continue

        escape = body[i + 1] if i + 1 < len(body) else ""
        if escape in _PORCELAIN_ESCAPES:
            out.append(_PORCELAIN_ESCAPES[escape])
            i += 2
            continue

        octal = body[i + 1 : i + 4]
        if len(octal) == 3 and all(digit in _OCTAL_DIGITS for digit in octal):
            value = int(octal, 8)
            # `git` only ever emits `\000`-`\377` (one byte), but `\400`-
            # `\777` are valid octal DIGITS that `bytearray.append()` would
            # reject outright (`ValueError`, not out of range 0-255).
            # Falling through to the raw-backslash branch below keeps a
            # value `git` would never actually produce from crashing this
            # function instead of guessing at a byte it does not have.
            if value <= 0xFF:
                out.append(value)
                i += 4
                continue

        # A backslash `git` never emits -- keep it rather than drop a byte.
        out.extend(body[i].encode("utf-8"))
        i += 1

    return out.decode("utf-8", "replace")


def _porcelain_paths(line: str) -> list[str]:
    """One path for an ordinary status line, two for a rename (`R  old ->
    new`) -- `git status --porcelain` reports a rename as one modification
    to the destination AND the source's deletion, so a caller that reads
    only the destination misses half of what the line actually says.

    A copy (`C  old -> new`, `status.renames=copies`) uses the same `old ->
    new` shape but leaves `old` untouched -- only `new` is reported, or the
    source would enter the delta as a deletion that never happened.

    Neither half is `.strip()`ped: `git` does not C-quote a path for
    carrying leading or trailing whitespace (`_unquote_porcelain()` only
    unwraps a quoted path), so stripping here would silently map such a
    path to a different one than `ship_set`/the fingerprint maps hold."""
    if len(line) < 4:
        return []
    status, rest = line[:2], line[3:]
    if " -> " in rest:
        source, destination = rest.split(" -> ", 1)
        if "C" in status:
            return [_unquote_porcelain(destination)]
        return [_unquote_porcelain(destination), _unquote_porcelain(source)]
    return [_unquote_porcelain(rest)]


def ship_set_delta(
    status_lines: Sequence[str],
    baseline: Mapping[str, str | None],
    current: Mapping[str, str | None],
    ship_set: Iterable[str],
) -> frozenset[str]:
    """Every tracked modification `git status --porcelain` reports, plus
    every path that became untracked-and-present since `baseline`, plus
    every `baseline` path whose content or presence has since changed --
    minus the ship-set itself. A pure function of its four arguments; no I/O.

    A `baseline` entry left byte-for-byte alone (`current[p] == baseline[p]`)
    stays out -- that is the ordinary "several untracked plan drafts sit in
    the checkout" case. The same path rewritten (`current[p] != baseline[p]`)
    or deleted (`current[p] is None`, `baseline[p]` was not) is in.

    `status_lines` is expected in the file-path namespace this function and
    `ship_set` share -- the caller must pass `git status --porcelain -uall`,
    not the default, which collapses an untracked directory into one `??
    docs/` entry: a member's own path would never appear in `status_lines`
    at all, and `docs/` itself, absent from `baseline`, would enter the
    delta as a bogus non-markdown path.
    """
    ship = frozenset(ship_set)
    delta: set[str] = set()
    for line in status_lines:
        if line[:2] in ("##", "!!"):
            continue  # a branch header (`-b`) or an ignored entry (`--ignored`), not a path
        paths = _porcelain_paths(line)
        if not paths:
            continue
        if line[:2] == "??":
            if paths[0] not in baseline:
                delta.add(paths[0])
        else:
            delta.update(paths)
    for path, base_fingerprint in baseline.items():
        if current.get(path) != base_fingerprint:
            delta.add(path)
    return frozenset(delta - ship)


def scope_guard(*, diff_against_base: Iterable[str], delta: Iterable[str]) -> list[str]:
    r"""Two sources, two tests. Against `diff_against_base` (what this branch
    already committed) a path is rejected when it is non-markdown, and
    equally when it is markdown outside `docs/plans/`. Against `delta` (the
    ship-set delta) the test is the non-markdown property alone -- a sibling
    plan draft is markdown, so delta membership by itself never trips this
    guard; what a rewritten or deleted sibling trips lives in PR 3's adapter,
    not here.

    Both sources are decoded through `_unquote_porcelain()` first, for the
    same reason `ship_set_delta()` decodes its status lines: `git diff
    --name-only` C-quotes a non-ASCII path exactly the way `git status
    --porcelain` does, and a quoted `"docs/plans/03-\352\263\204...md"`
    ends in `"` rather than `.md` and begins in `"` rather than
    `docs/plans/`, so BOTH committed-half tests reject the one path this
    guard exists to allow. The committed half of the scope rule lives here
    and only here, so this is the boundary that owes the decoding."""
    violations: list[str] = []
    for path in map(_unquote_porcelain, diff_against_base):
        if not path.endswith(".md"):
            violations.append(f"{path}: committed change outside scope (non-markdown)")
        elif not path.startswith("docs/plans/"):
            violations.append(f"{path}: committed markdown change outside docs/plans/")
    for path in map(_unquote_porcelain, delta):
        if not path.endswith(".md"):
            violations.append(f"{path}: ship-set delta carries a non-markdown path")
    return violations


#: The two line endings a document can use. reasona holds a document as
#: LF text (`Path.read_text()`) and writes it back in the ending it had.
CRLF = "\r\n"
LF = "\n"


def newline_of(data: bytes) -> str:
    """The line ending most of `data`'s lines end with, `CRLF` or `LF`.

    A CRLF document written back as LF changes every line in git. A file
    mixing the two takes the ending most of its lines use."""
    crlf = data.count(b"\r\n")
    return CRLF if crlf > data.count(b"\n") - crlf else LF


def as_text(data: bytes, errors: str = "strict") -> str:
    """`data` decoded as `Path.read_text()` reads a file: UTF-8, every
    line ending made LF -- so text read from bytes compares equal to text
    read from the file."""
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors=errors).read()


def rewrite(path: Path, text: str) -> None:
    """Write `text`, LF text as reasona holds it, over `path` in the line
    ending `path` already uses (LF for a new file)."""
    newline = newline_of(path.read_bytes()) if path.is_file() else LF
    path.write_text(text, encoding="utf-8", newline=newline)


def blob_bytes(repo_root: Path, ref: str, path: str) -> bytes | None:
    """`path` at `ref`, verbatim, or `None` when `ref` has no such path.
    Read as bytes because this content is about to BE a shipped or
    delivered document: a text-mode decode and newline translation would
    rewrite it in passing."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "blob", f"{ref}:{path}"],
        capture_output=True, check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def merge_revision(
    ours: bytes, ancestor: bytes, theirs: bytes, *, labels: tuple[str, str, str],
) -> tuple[bytes | None, str]:
    """`theirs`' changes since `ancestor` merged into `ours`, in memory
    (`git merge-file -p` on scratch copies): `(merged, "")`, or `(None, why
    not)` -- how many conflicts, or why the merge could not run. `labels`
    name the three sides in that order.

    The three sides merge as LF and the result takes `ours`' line ending:
    a side read as LF text and a CRLF blob would otherwise differ on every
    line and always conflict."""
    newline = newline_of(ours)
    scratch = tempfile.mkdtemp(prefix="reasona-plan-merge-")
    try:
        sides = []
        for name, content in (("current", ours), ("base", ancestor), ("other", theirs)):
            path = Path(scratch) / name
            path.write_bytes(content.replace(b"\r\n", b"\n"))
            sides.append(str(path))
        proc = subprocess.run(
            ["git", "merge-file", "-p", "-L", labels[0], "-L", labels[1], "-L", labels[2], *sides],
            capture_output=True, check=False,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if proc.returncode == 0:
        return proc.stdout.replace(b"\n", newline.encode()), ""
    if proc.returncode > 0:
        return None, f"{proc.returncode} conflict(s)"
    return None, f"git merge-file failed: {proc.stderr.decode(errors='replace').strip()[:200]}"


def _extract_h1_and_background(lines: list[str]) -> tuple[str, str]:
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                body_start = i + 1
                break

    fenced = fenced_lines(lines)

    h1_idx = None
    h1_text = ""
    for i in range(body_start, len(lines)):
        if fenced[i]:
            continue
        m = _H1_RE.match(lines[i])
        if m:
            h1_idx = i
            h1_text = m.group(1)
            break
    if h1_idx is None:
        return "", ""

    # The first PR heading `run-plan` reads (`plan_compile.pr_sections()`).
    text = "\n".join(lines)
    starts = (text.count("\n", 0, m.start()) for m, _ in pr_sections(text))
    pr_idx = next((i for i in starts if i > h1_idx), len(lines))

    background = "\n".join(lines[h1_idx + 1 : pr_idx]).strip()
    return h1_text, background


def _truncate_to_width(text: str, budget: int) -> str:
    """Truncate `text` at a word boundary within `budget` display columns,
    hard-splitting by character only a word wider than the WHOLE budget on
    its own -- the same distinction `gh_pr._truncate_subject()` draws for
    a PR/commit title, restated here because that function is private to
    its module and this one derives a different marker suffix (`PRD
    author`/`PRD update`) than any unit title ever carries.

    An earlier version broke out of the word loop the moment a word merely
    did not fit what was left of the budget, even when that word was
    narrower than the FULL budget -- silently dropping every column the
    words already kept had not spent, on an H1 whose second word alone was
    longer than the budget."""
    if display_width(text) <= budget:
        return text
    out = ""
    for word in text.split():
        sep = " " if out else ""
        candidate = f"{out}{sep}{word}"
        if display_width(candidate) <= budget:
            out = candidate
            continue
        if display_width(word) > budget:
            head = out
            for ch in f"{sep}{word}":
                widened = head + ch
                if display_width(widened) > budget:
                    break
                head = widened
            out = head
        break
    return out


def _ship_set_path(plan_file: str, repo_root: str | Path) -> str:
    """`plan_file` as `git status --porcelain` would print it -- repo-root
    relative -- so `ship_set`, `ship_set_delta()`'s status lines and the
    baseline/current fingerprint maps all share one path namespace. Left
    verbatim only when `plan_file` resolves outside `repo_root`, where no
    repo-root-relative form of it exists.

    A relative `plan_file` resolves against the process working directory,
    same as `preflight()`'s own `open()`/`parse()` calls on it -- so the
    result names the same file those calls actually read only when the
    caller's CWD is `repo_root`. `preflight()` requires that of its callers
    for exactly this reason."""
    try:
        return str(Path(plan_file).resolve().relative_to(Path(repo_root).resolve()))
    except ValueError:
        return plan_file


def _rejected(
    *, reason: str, violations: list[str], plan_file: str, ship_set: frozenset[str],
    branch: str | None, commits_ahead: list[str], state: DocState | None = None,
    diagnostics: dict | None = None,
) -> PlanDocResult:
    return PlanDocResult(
        passed=False, reason=reason, violations=violations, state=state,
        plan_file=plan_file, ship_set=ship_set, branch=branch,
        commits_ahead=commits_ahead, context=None, diagnostics=diagnostics or {},
    )


def preflight(
    *,
    plan_file: str,
    repo_root: str | Path,
    tracked: bool,
    working_tree_changed: bool,
    commits_ahead: Sequence[str] = (),
    branch: str | None = None,
) -> PlanDocResult:
    """Reads `plan_file`, decides whether it is shippable, and returns the
    single result object the driver builds everything else from.

    **Path convention.** `repo_root` is required, and it must be the real
    repository root: `plan_file`'s parent would keep `format_gate.gate()`
    off its `git rev-parse` probe just as well, but it also sends the lint
    gate looking for `repo_root / "Makefile"` in `docs/plans/`, so the
    `make lint-md` tier is unreachable and a repository that DOES configure
    lint gets a gate that reports itself skipped. `plan_file` may be
    absolute or repo-root-relative -- `ship_set` is normalized to be
    repo-root-relative either way, matching `git status --porcelain`. A
    relative `plan_file` is read, parsed and named in `ship_set` relative to
    the process working directory, not to `repo_root`, so the caller's CWD
    must be `repo_root` for a relative `plan_file` to name the file it
    actually reads.

    Rejection order: structure gate (`check_plan.check()`'s own violations,
    manifest presence and empty `pr_units` among them), markdown lint,
    `nothing-to-ship` state, a missing H1, an H1 naming the plan by path, an
    H1 whose derived subject `squash.guard()` would itself reject.
    Every other combination reaches a passing result carrying the state, the
    ship-set, the derived subject and the body builder's context."""
    ship_set = frozenset({_ship_set_path(plan_file, repo_root)})
    commits_ahead = list(commits_ahead)

    # Both calls below open `plan_file` with no guard of their own (`parse()`
    # directly, `gate()` through its own `check_plan.check()`), so a mistyped
    # `plan_file` path -- nonexistent, unreadable, not UTF-8 -- raises out of
    # either one instead of reaching the structure-gate rejection this
    # function documents. Catching it here, at this function's one boundary
    # with the filesystem, keeps that raise from being the caller's problem.
    # `gate()` also shells out to a lint tool with its own timeout
    # (`format_gate._LINT_TIMEOUT`) -- a hung `markdownlint-cli2` raises
    # `subprocess.TimeoutExpired`, a filesystem problem in kind even though
    # it is not an `OSError` subclass, and belongs at this same boundary.
    try:
        parsed = plan_parser.parse(plan_file)
        # One `check()` call, not two: `gate_report` already carries every field
        # `check()` returns (`gate()` builds its own report FROM `check()`'s),
        # plus `lint`. The one violation `gate()` adds of its own is the lint
        # message, and it is reconstructed here rather than recovered by
        # position: where in the list `gate()` appends it is that function's
        # implementation, not its documented contract, and `gate()` is not this
        # PR's to give an explicit key. Removing it BY VALUE recovers the
        # structure-only violations without a second `check()`/parse.
        gate_report = format_gate.gate(plan_file, repo_root)
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError) as e:
        # A distinct reason from the structure gate's own -- the violation
        # already carries the real cause, and reporting the generic
        # structure-gate reason here reads a mistyped `plan_file` path as a
        # malformed plan document to whatever reports this to the operator.
        return _rejected(
            reason="plan document could not be read",
            violations=[f"cannot read file: {e}"],
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
        )
    lint = gate_report.get("lint", {"tool": None, "ok": True, "output": ""})
    diagnostics = {"lint": lint}
    lint_violation = f"markdown lint ({lint['tool']}): {lint['output'][:500]}"
    structure_violations = [v for v in gate_report.get("violations", []) if v != lint_violation]

    if structure_violations:
        return _rejected(
            reason="plan document failed the structure gate",
            violations=structure_violations,
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
            diagnostics=diagnostics,
        )
    if not lint["ok"]:
        return _rejected(
            reason="plan document failed the markdown lint gate",
            violations=[lint_violation],
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
            diagnostics=diagnostics,
        )

    state = classify_state(
        tracked=tracked, working_tree_changed=working_tree_changed, commits_ahead=commits_ahead,
    )
    if state is DocState.NOTHING_TO_SHIP:
        return _rejected(
            reason=(
                "nothing to ship: the plan file is tracked, unchanged, and no "
                "commit ahead of base carries it"
            ),
            violations=[], state=state,
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
            diagnostics=diagnostics,
        )

    with open(plan_file, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    h1, background = _extract_h1_and_background(lines)
    if not h1:
        return _rejected(
            reason="plan document has no top-level heading to derive a subject from",
            violations=[], state=state,
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
            diagnostics=diagnostics,
        )

    core_subject = _PLAN_PREFIX_RE.sub("", h1.strip())
    path_match = _PLAN_PATH_RE.search(core_subject)
    if path_match:
        return _rejected(
            reason=(
                f"plan H1 names the plan by path ({path_match.group(0)!r}) instead "
                "of by name -- rename the heading, not the file"
            ),
            violations=[], state=state,
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
            diagnostics=diagnostics,
        )

    suffix = "PRD author" if state is DocState.NEW else "PRD update"
    budget = _SUBJECT_TOTAL_WIDTH - display_width("docs: ")
    # Reserve the marker's own width FIRST, then truncate only the H1-derived
    # half against what is left. Truncating `f"{core_subject} {suffix}"` as
    # one string would let a long-but-not-yet-over-budget `core_subject`
    # consume the whole budget by itself, word by word, before truncation
    # ever reaches `suffix` -- silently dropping, or word-splitting, the
    # `PRD author`/`PRD update` marker every state requires, exactly where a
    # title runs long enough to make it matter.
    marker_width = display_width(f" {suffix}")
    core_budget = max(0, budget - marker_width)
    subject = f"{_truncate_to_width(core_subject, core_budget)} {suffix}".strip()

    # `ship_plan.py` later feeds THIS subject -- truncated and suffixed,
    # exactly as shipped -- to `final_phase.build_squash_message()` with no
    # `fallback`: "this title is deterministic". So `squash.guard()`'s own T2
    # rule (a leading or embedded `#N`, a trailer word such as the bare
    # `cursor`) is the ONE thing standing between a shipped title that embeds
    # one and a squash-merge block with nothing downstream to repair it. The
    # probe MUST run on `subject` itself, not on the untruncated
    # `core_subject` -- truncation lands the cut at an arbitrary width and
    # can expose or create a T2-forbidden sequence (e.g. a `#123` split into
    # view, or the `PRD author`/`PRD update` suffix landing next to a
    # forbidden trailer word) that never existed in `core_subject`. T4 (a
    # unit number, this plan's own name, a local path) has the same reach,
    # judged against the document's stem as `ship_plan` names the plan.
    # Only T2 and T4 are checked -- T3 (title width) cannot fire since `subject` is already
    # truncated to `_SUBJECT_TOTAL_WIDTH`; T1 cannot fire on a
    # `docs: `-prefixed, non-empty subject. Probed via `squash.guard()`
    # rather than restated: `squash.build()` is the only constructor its own
    # module allows, so this reuses the real rule instead of re-deriving
    # `_FORBIDDEN_IN_TITLE`/`_TRAILER_INLINE` by hand.
    probe = SquashMessage(title=f"docs: {subject}", body="")
    title_violations = [
        v for v in squash_guard(probe, plan_name=Path(plan_file).stem) if v.startswith(("T2", "T4"))
    ]
    if title_violations:
        return _rejected(
            reason=(
                "plan H1 derives a subject squash's own title guard forbids "
                f"({'; '.join(title_violations)}) -- remove the offending "
                "text from the heading"
            ),
            violations=[], state=state,
            plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
            diagnostics=diagnostics,
        )

    units = [
        PlanDocUnit(index=u["pr_index"], title=u["pr_title"], depends_on=list(u["pr_depends_on"]))
        for u in parsed["pr_units"]
    ]
    open_decisions = gate_report.get("open_decisions", {})
    undecided_texts = open_decisions.get("undecided", [])
    undecided_keys = []
    for text in undecided_texts:
        m = decisions._KEY_TAG.search(text)
        if m and m.group(1):
            undecided_keys.append(m.group(1))

    context = PlanDocContext(
        h1=h1,
        subject=subject,
        background=background,
        units=units,
        open_decision_total=open_decisions.get("entries", 0),
        open_decision_undecided=len(undecided_texts),
        open_decision_undecided_keys=undecided_keys,
        lint_tool=lint["tool"],
    )

    return PlanDocResult(
        passed=True, reason="", violations=[], state=state,
        plan_file=plan_file, ship_set=ship_set, branch=branch, commits_ahead=commits_ahead,
        context=context, diagnostics=diagnostics,
    )
