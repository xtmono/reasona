"""Plan-level teardown reporting -- what a finished run's plan promised but
the repo never got, and what its PR units touched beyond what they declared.

Ports the two reporters dev-ralf runs once at *Teardown & final report*
(`tools/completeness.py` and `tools/scope_report.py`). Both **report and
never block**: they run after every unit has already reached a terminal
outcome, so there is nothing left for them to gate. reasona had no
plan-level pass at all before this -- `orchestrate.run_plan()` returned
straight out of its per-unit loop and the CLI printed a status tally -- so
a plan that named a symbol nobody implemented, or a unit that edited files
it never declared, produced no signal anywhere.

**Why plan-level rather than per-PR.** dev-ralf measured the per-PR variant
and abandoned it: matching each PR's own section names against only that
PR's diff flagged 19.7% of names with zero real findings, because a plan
legitimately names things a LATER unit builds. Deferring the same check to
the whole plan, against the whole repo, dropped that to a 0% noise floor on
its corpus. This module follows that finding rather than re-deriving it --
`completeness()` only ever asks "did ANY unit of this plan produce this
name, anywhere in the repo".

**Why `changed_files` is captured earlier, not here.** A merged unit's
worktree is removed by `orchestrate.py` the moment it ships, so its branch
diff is gone by teardown. `final_phase.capture_changed_files()` records it
just before the squash-merge and carries it on `TailResult.changed_files`
-- the same ordering constraint worker.md states in its own *Squash merge*
section.
"""

from __future__ import annotations

import functools
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from reasona import final_phase, ledger, plan_compile, worktree
from reasona.plan import doc_move_check
from reasona.plan_compile import _SOURCE_EXT

# Backtick-quoted spans are how a plan document names a concrete artifact.
# Bounded length so a backticked prose sentence is not mistaken for an
# identifier.
_BACKTICK_RE = re.compile(r"`([^`\n]{1,120})`")

# A token worth checking: a path-like name, a dotted/qualified name, or a
# bare identifier long enough not to be an English word by accident.
_PATHLIKE_RE = re.compile(r"^[\w./-]+\.[A-Za-z0-9]{1,8}$")
_QUALIFIED_RE = re.compile(r"^[A-Za-z_][\w]*(?:[.:][A-Za-z_][\w]*)+$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{3,}$")

# A commit id (`dfc25ff`) or a version (`1.13.2`) is a plan citing history or
# a dependency, never a name it promises to build. A hex word with no digit
# (`deadbeef`) could be either, and stays a name.
_COMMIT_ID_RE = re.compile(r"[0-9a-f]{7,40}")
_VERSION_RE = re.compile(r"v?\d+(?:\.\d+)+")

# A name right after a citation of another plan's section (`plan 66 §PR 6의
# `band_offsets``) is that plan's promise, not this one's.
_OTHER_PLAN_NAME_RE = re.compile(r"\bplan\s+\d+(?:-\d+)*\s*§[^`\n]{0,40}`[^`\n]*`", re.I)

# A path cited from inside another directory (`../src/ext_proc.rs`); the
# corpus holds repository-relative paths.
_PARENT_PREFIX_RE = re.compile(r"^(?:\.\.?/)+")

# Extensions worth searching for a promised name. Mirrors dev-ralf
# `completeness.py`'s CORPUS_EXT.
_CORPUS_EXT = (
    ".rs", ".py", ".go", ".ts", ".tsx", ".js", ".toml", ".yaml", ".yml",
    ".json", ".md", ".sh", ".sql", ".proto",
)

# Configuration the scope report counts as source all the same: a CI
# workflow changes what every PR runs (target-repo plan 57's
# undeclared labeler workflow edit).
_BEHAVIOR_DIRS = (".github/workflows/",)


def _scoped(path: str) -> bool:
    """Whether the scope report counts `path` at all."""
    return Path(path).suffix.lower() in _SOURCE_EXT or path.startswith(_BEHAVIOR_DIRS)

# The plan documents themselves are not evidence that a plan was
# implemented -- a name appearing only in the plan that promised it is
# exactly the absence being looked for. dev-ralf hardcodes `docs/plans/`
# because that is where its plans live; `run-plan` takes a plan file from
# anywhere, so the file actually being reported on is excluded BY
# PATH too (`completeness(..., plan_path=...)`). Without that, a plan kept
# anywhere else is its own evidence and the report is silently always
# clean -- caught by running the report against a real repo rather than
# only against fixtures that happened to use the conventional directory.
_EXCLUDE_PREFIXES = ("docs/plans/",)


@dataclass
class CompletenessReport:
    """Names a plan promised that no file in the repo contains."""

    absent: dict[str, list[str]] = field(default_factory=dict)  # unit index -> names
    removed: dict[str, list[str]] = field(default_factory=dict)  # unit index -> names
    checked: int = 0

    @property
    def clean(self) -> bool:
        return not self.absent


@dataclass
class ScopeReport:
    """Source files a unit changed without declaring them in its `files:`."""

    undeclared: dict[str, list[str]] = field(default_factory=dict)  # unit index -> paths
    undeclared_units: int = 0
    measured_units: int = 0
    conflicts: dict[str, list[str]] = field(default_factory=dict)  # path -> stage_names

    @property
    def clean(self) -> bool:
        return not self.undeclared


def _own_text(section: str) -> str:
    """`section` with citations of another plan's names taken out."""
    return _OTHER_PLAN_NAME_RE.sub("", section)


def _candidate_names(section: str) -> set[str]:
    """Backticked tokens from a plan section that look like a real artifact."""
    names: set[str] = set()
    for raw in _BACKTICK_RE.findall(_own_text(section)):
        tok = raw.strip().strip("(),;:")
        if not tok or " " in tok:
            continue
        # A call/expression like `foo()` names `foo`.
        tok = tok.split("(", 1)[0].rstrip(".")
        if not tok:
            continue
        if _VERSION_RE.fullmatch(tok) or (_COMMIT_ID_RE.fullmatch(tok) and any(c.isdigit() for c in tok)):
            continue
        if tok in plan_compile.MANIFEST_ENTRY_KEYS:
            continue
        if _PATHLIKE_RE.match(tok) or _QUALIFIED_RE.match(tok) or _IDENT_RE.match(tok):
            names.add(tok)
    return names


def _repo_files(workdir: Path) -> list[str]:
    """Every file `git` tracks under `workdir` -- or, outside a git
    repository, every file there but `.git/` and `.worktrees/`."""
    proc = subprocess.run(
        ["git", "-C", str(workdir), "ls-files", "-z"], capture_output=True, text=True, timeout=60, check=False,
    )
    if proc.returncode == 0:
        return [rel for rel in proc.stdout.split("\0") if rel]
    files = []
    for path in workdir.rglob("*"):
        rel = path.relative_to(workdir).as_posix()
        if path.is_file() and not rel.startswith((".git/", ".worktrees/")) and "/.worktrees/" not in rel:
            files.append(rel)
    return files


def _tree_files(workdir: Path, commit: str) -> list[str]:
    """Every file `commit`'s tree holds."""
    proc = subprocess.run(
        ["git", "-C", str(workdir), "ls-tree", "-r", "-z", "--name-only", commit],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if proc.returncode != 0:
        return []
    return [rel for rel in proc.stdout.split("\0") if rel]


def _commit_texts(workdir: Path, commit: str, files: list[str]) -> list[str]:
    """`files`' text as `commit` holds it, through one `git cat-file --batch`.

    Each answer is `<sha> blob <size>\\n<content>\\n`, or `<spec> missing\\n`
    for a submodule entry.
    """
    specs = "".join(f"{commit}:{rel}\n" for rel in files).encode()
    proc = subprocess.run(
        ["git", "-C", str(workdir), "cat-file", "--batch"],
        input=specs, capture_output=True, timeout=120, check=False,
    )
    if proc.returncode != 0:
        return []

    texts: list[str] = []
    out, pos = proc.stdout, 0
    while pos < len(out):
        end = out.index(b"\n", pos)
        header = out[pos:end]
        pos = end + 1
        if header.endswith(b" missing"):
            continue
        size = int(header.split(b" ")[2])
        texts.append(out[pos:pos + size].decode("utf-8", errors="ignore"))
        pos += size + 1
    return texts


def _worktree_texts(workdir: Path, files: list[str]) -> list[str]:
    texts = []
    for rel in files:
        try:
            texts.append((workdir / rel).read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
    return texts


def _corpus_text(workdir: Path, plan_paths: frozenset[Path] = frozenset(), commit: str | None = None) -> str:
    """Every tracked file's path, and every searchable one's text,
    concatenated once -- from the working tree, or from `commit`'s tree.

    One pass and one big string rather than a grep per name: a plan names
    on the order of hundreds of tokens, and re-walking the tree for each
    would dominate a teardown step that is supposed to be cheap.

    Tracked files only: an untracked one quotes a plan without implementing
    it -- refine-plan's own `.reasona/log/plan/*/state.json`, a demo config
    under `.tmp/`, a build output under `target/`. Read as evidence, they
    hid 44 absent names in 15 target-repo plans
    (docs/ARCHITECTURE.md §3.128). Every tracked path is evidence of a
    promised FILE, the plans directory's and unread types' included: a plan
    citing another plan, or a `.txt` fixture, cites a real file even though
    its text is not searched for names.
    """
    files = _repo_files(workdir) if commit is None else _tree_files(workdir, commit)
    searched = [
        rel for rel in files
        if Path(rel).suffix.lower() in _CORPUS_EXT and not rel.startswith(_EXCLUDE_PREFIXES)
        and not (plan_paths and (workdir / rel).resolve() in plan_paths)
    ]
    texts = _worktree_texts(workdir, searched) if commit is None else _commit_texts(workdir, commit, searched)
    return "\n".join(files) + "".join(f"\n{_FILE_START}{text}" for text in texts)


#: Starts each searched file's text in the corpus (`_corpus_text()`), after the
#: tracked-path list, so `_parts_share_a_file()` can tell one file from the
#: next. No name contains it.
_FILE_START = "\0"


#: Splits a qualified/dotted name's final segment off from its qualifier --
#: `"GhReviewResult.reason"` -> `("GhReviewResult", "reason")`. Handles both
#: separators `_QUALIFIED_RE` accepts (`.` and `::`).
_QUALIFIER_SPLIT_RE = re.compile(r"^(.+)[.:]([A-Za-z_][\w]*)$")


def _qualified_name_present(name: str, corpus: str) -> bool:
    """Fallback for a dotted/qualified name (`Class.attr`, `module::func`)
    the plain substring check missed. Python code overwhelmingly reaches a
    class's attribute through an INSTANCE (`result.reason`), never by
    spelling out `ClassName.attr` verbatim -- a plan quoting the qualified
    form for clarity (`` `GhReviewResult.reason` ``) then never matches,
    even though both the class and the field genuinely exist. Treat the
    name as present when its qualifier (`GhReviewResult`) appears anywhere
    AND its bare final segment (`reason`) appears as its own word -- weaker
    than an exact substring match, but still requires both halves of the
    claim to show up somewhere, not just any word in the corpus. A
    qualifier the corpus never spells gets `_parts_share_a_file()`.
    """
    m = _QUALIFIER_SPLIT_RE.match(name)
    if m is None:
        return False
    qualifier, attr = m.group(1), m.group(2)
    if qualifier not in corpus:
        return _parts_share_a_file(name, corpus)
    return re.search(rf"\b{re.escape(attr)}\b", corpus) is not None


def _parts_share_a_file(name: str, corpus: str) -> bool:
    """Whether every part of a dotted chain appears as a word in one searched
    file. Code reaches a chain through bindings and never spells it whole:
    `let selection = &route.selection;` then `selection.grades.effective_subject()`
    for `route.selection.grades.effective_subject` (project-e plan 66-7). Parts
    spread over several files, or found only in the tracked-path list, are
    no evidence, and a file name (`app.config.yaml`) is no chain.

    Measured on project-e plans 13 to 67: of 439 absent names, 12 count as
    present, each with every part in one code file, and 12 more as
    `removed`, held together in a file of the tree the plan was committed
    on (config keys a later plan deleted). Parts anywhere in the corpus,
    not in one file, would have counted those 12 as present.
    """
    if not _QUALIFIED_RE.match(name) or Path(name).suffix.lower() in _CORPUS_EXT:
        return False

    *others, last = re.split(r"[.:]+", name)
    first_file = corpus.find(_FILE_START)
    if first_file < 0:
        return False

    # Each file holding the last part, once: does it hold the others too?
    seen: set[int] = set()
    for hit in re.compile(rf"\b{re.escape(last)}\b").finditer(corpus, first_file):
        start = corpus.rfind(_FILE_START, 0, hit.start())
        if start in seen:
            continue
        seen.add(start)
        end = corpus.find(_FILE_START, hit.end())
        text = corpus[start:end if end >= 0 else len(corpus)]
        if all(re.search(rf"\b{re.escape(part)}\b", text) for part in others):
            return True
    return False


def completeness(workdir: str | Path, units, *, plan_path: str | Path | None = None) -> CompletenessReport:
    """Which backticked names a plan's units promised that the repo lacks.

    `units` is a list of `plan_compile.PRUnit`. Reports; never blocks. A
    name is "present" if it appears anywhere in the searchable corpus, by
    ANY unit -- see the module docstring on why this is plan-level -- with
    three allowances before it is reported absent (`_present()`): a `../`
    citation is matched below its `../`, a dotted/qualified name gets
    `_qualified_name_present()`, and a plain identifier is matched once more
    ignoring `_`, `-` and case.

    A missing name the tree held when the plan file was first committed is
    a citation, not a promise: the plan named it to delete or change, and
    the run or later work removed it (target-repo plan 58 PR 7's
    `disposition_tag`). It moves from `absent` and `checked` to `removed`.
    """
    return completeness_many(workdir, [(units, plan_path)])[0]


def _plan_commit(workdir: Path, plan: Path) -> str | None:
    """The commit that first added `plan`, across renames; `None` when git
    has no record of it (an uncommitted plan, or no repository)."""
    proc = subprocess.run(
        ["git", "-C", str(workdir), "log", "--follow", "--format=%H", "--", str(plan)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    commits = proc.stdout.split() if proc.returncode == 0 else []
    return commits[-1] if commits else None


def _split_removed(report: CompletenessReport, base_corpus: str) -> None:
    """Move each missing name `base_corpus` holds from `absent` to `removed`."""
    loose_base = functools.cache(lambda: _loose(base_corpus))
    for index, names in list(report.absent.items()):
        removed = [n for n in names if _present(n, base_corpus, loose_base)]
        if not removed:
            continue

        report.removed[index] = removed
        report.checked -= len(removed)
        kept = [n for n in names if n not in removed]
        if kept:
            report.absent[index] = kept
        else:
            del report.absent[index]


def completeness_many(workdir: str | Path, plans) -> list[CompletenessReport]:
    """`completeness()` for several `(units, plan_path)` pairs against ONE
    read of the repository -- the read is the expensive half, and
    `report_calibration` checks a whole plan history at once. Every plan in
    `plans` is left out of that read, so no plan is evidence for another
    either. A plan with a name missing also reads its own first commit's
    tree, one plan at a time: those trees differ per plan, and keeping them
    all would hold a copy of the repository per plan."""
    workdir = Path(workdir)
    plans = [(units, Path(p).resolve() if p is not None else None) for units, p in plans]
    plan_paths = frozenset(p for _, p in plans if p is not None)
    corpus = _corpus_text(workdir, plan_paths)
    loose_corpus = functools.cache(lambda: _loose(corpus))

    reports = []
    for units, plan in plans:
        report = _absent(units, corpus, loose_corpus)
        base = _plan_commit(workdir, plan) if plan is not None and not report.clean else None
        if base is not None:
            _split_removed(report, _corpus_text(workdir, plan_paths, base))
        reports.append(report)
    return reports


def _loose(text: str) -> str:
    """`generated_by` and `generatedBy` alike -- dev-ralf's allowance for
    naming drift, measured there as 12% of its identifier absences
    (`completeness.py`'s `is_present()`)."""
    return re.sub(r"[_\-]", "", text).lower()


def _present(name: str, corpus: str, loose_corpus) -> bool:
    """`loose_corpus()` is called only once a plain identifier has missed
    exactly -- folding the whole corpus costs as much as reading it."""
    if _PARENT_PREFIX_RE.sub("", name) in corpus or _qualified_name_present(name, corpus):
        return True
    return bool(_IDENT_RE.match(name)) and _loose(name) in loose_corpus()


def _absent(units, corpus: str, loose_corpus) -> CompletenessReport:
    report = CompletenessReport()
    for unit in units:
        names = _candidate_names(unit.section or "")
        report.checked += len(names)
        missing = sorted(n for n in names if not _present(n, corpus, loose_corpus))
        if missing:
            report.absent[unit.index] = missing
    return report


def _worktree_changed_files(outcome, workdir, plan_name) -> list[str]:
    """Best-effort fallback for a unit whose `tail` carries no
    `changed_files` -- every outcome that never reached `final_phase`'s
    squash-merge step (blocked at cycle-0 CI, a scan stage that never
    converged, a final-audit budget exhaustion -- none of these ever
    construct a `TailResult` at all, so `outcome.tail` is `None`) used to
    read as "nothing to compare" even though its worktree is left in
    place deliberately for exactly this kind of inspection (a real
    incident measured 40 changed files invisible to this report because
    the unit never shipped: 01-4-review-ship-hardening / project-e
    51-identity-attribute-model-plan, 2026-08-27). Never raises -- this
    feeds a report that must never block anything; a worktree that is
    gone (a shipped unit's, already torn down) or that `git diff` cannot
    read yields `[]`, same as `final_phase.capture_changed_files()`'s own
    contract."""
    if workdir is None or plan_name is None:
        return []
    path = worktree.unit_worktree_path(workdir, plan_name, outcome.stage_name)
    if not path.is_dir():
        return []
    return final_phase.capture_changed_files(path)


def _fold_touched_and_declared(
    outcome, touched_by, declared_by, conflict_touched_by, conflict_declared_by,
    *, workdir=None, plan_name=None,
) -> list[str]:
    """Fold one measured outcome's source-ext `changed_files` into
    `touched_by` and its `unit.files` into `declared_by`, in place -- and,
    only when `outcome.status == "shipped"`, the SAME into
    `conflict_touched_by`/`conflict_declared_by` too.

    That split exists because a per-unit undeclared-file check
    (`scope_divergence()`'s own `undeclared`) and a cross-unit conflict
    check (`cross_unit_conflicts()`) have different tolerance for an
    unsettled diff. A blocked/failed unit's OWN scope creep is real and
    stable regardless of whether it ever ships -- the incident that
    motivated reading its worktree at all (01-4-review-ship-hardening /
    project-e 51-identity-attribute-model-plan, 2026-08-27) was exactly this,
    a single unit touching a file its own manifest never declared. A
    CROSS-unit collision is a different claim: it says two units'
    landed code will race on the same file, and a still-failing/
    retrying unit's diff can still change on its very next cycle, so
    treating that coincidental, unsettled overlap as a real conflict is
    mostly noise -- `target-dev-plugins`' own `scope_report.py` scopes its
    equivalent check to `COMPLETED` PRs for the identical reason
    (`test_only_completed_prs_are_read`), confirmed independently by a
    peer session the same day. `scope_divergence()`'s per-unit measurement
    stays wide (every unit with `changed_files`, `workdir`/`plan_name`
    fallback included); only the cross-unit conflict dicts gate on
    `shipped`.

    Shared by `cross_unit_conflicts()` (which owns its own walk over
    `outcomes`) and `scope_divergence()` (which folds this into its own
    existing per-unit walk instead of calling `cross_unit_conflicts()`
    with the same `outcomes` a second time -- an iterator that is not a
    list would already be exhausted by the first pass). Returns the
    outcome's own `changed_files` list so callers that already need it
    (the per-unit `undeclared` check) do not re-derive it.

    `workdir`/`plan_name`, when given, drive `_worktree_changed_files()`'s
    fallback when `tail` has nothing -- omitted (the default), behavior is
    unchanged from before that fallback existed.
    """
    tail = getattr(outcome, "tail", None)
    changed = list(getattr(tail, "changed_files", []) or []) if tail else []
    if not changed:
        changed = _worktree_changed_files(outcome, workdir, plan_name)
    if not changed:
        return changed
    stage_name = outcome.stage_name
    is_shipped = getattr(outcome, "status", None) == "shipped"
    for path in changed:
        if _scoped(path):
            touched_by.setdefault(path, set()).add(stage_name)
            if is_shipped:
                conflict_touched_by.setdefault(path, set()).add(stage_name)
    declared = set(getattr(getattr(outcome, "unit", None), "files", None) or [])
    for path in declared:
        declared_by.setdefault(path, set()).add(stage_name)
        if is_shipped:
            conflict_declared_by.setdefault(path, set()).add(stage_name)
    return changed


def _filter_conflicts(touched_by, declared_by) -> dict[str, list[str]]:
    return {
        path: sorted(stage_names)
        for path, stage_names in touched_by.items()
        if len(stage_names) >= 2 and len(declared_by.get(path, set())) < 2
    }


def cross_unit_conflicts(outcomes, *, workdir=None, plan_name=None) -> dict[str, list[str]]:
    """Source files two or more PRs touched while fewer than two declared.

    A path with 2+ touchers is exactly the case `check_plan.py`'s implicit
    DAG edge (shared `files:` membership) has nothing to infer an edge
    from unless at least two units' own `files:` name it -- see the
    module's cross-PR design notes. Only `shipped` units contribute --
    `_fold_touched_and_declared()`'s own docstring on why an unsettled
    (still failing/retrying) unit's diff is treated as noise here even
    though `scope_divergence()`'s per-unit check reads that same diff.
    `workdir`/`plan_name`, when given, still let a shipped-but-tail-less
    outcome (defensive; `final_phase` always sets `changed_files` before a
    real squash-merge) read `_worktree_changed_files()`'s fallback.
    """
    touched_by: dict[str, set[str]] = {}
    declared_by: dict[str, set[str]] = {}
    conflict_touched_by: dict[str, set[str]] = {}
    conflict_declared_by: dict[str, set[str]] = {}
    for outcome in outcomes:
        _fold_touched_and_declared(
            outcome, touched_by, declared_by, conflict_touched_by, conflict_declared_by,
            workdir=workdir, plan_name=plan_name,
        )
    return _filter_conflicts(conflict_touched_by, conflict_declared_by)


def scope_divergence(outcomes, *, workdir=None, plan_name=None) -> ScopeReport:
    """Source files each unit changed but never declared in its `files:`.

    `outcomes` is `orchestrate.PlanRunResult.outcomes`. A unit's
    `changed_files` normally comes from `tail` (set once, right before a
    squash-merge); `workdir`/`plan_name`, when given, add a fallback for
    every unit that never reached that point at all -- `_worktree_changed_
    files()`'s own docstring on why that used to mean "nothing to
    compare" for exactly the units (blocked, failed) a scope check most
    needs to cover. Omitted, only units with a `changed_files`-bearing
    `tail` are measured, same as before that fallback existed -- still
    counted out, never silently reported clean.

    `conflicts` is folded into this SAME walk (via `_fold_touched_and_
    declared()`) rather than produced by a separate call to
    `cross_unit_conflicts(outcomes)` after the loop -- `outcomes` may be a
    one-shot iterator, and a second pass over an already-exhausted one
    would silently report zero conflicts. Unlike `undeclared`/
    `measured_units` (every unit with `changed_files`), `conflicts` itself
    only counts `shipped` units -- see `_fold_touched_and_declared()`'s
    own docstring on why an unsettled unit's diff is noise for a
    CROSS-unit claim even though it is real signal for this per-unit one.
    """
    report = ScopeReport()
    touched_by: dict[str, set[str]] = {}
    declared_by: dict[str, set[str]] = {}
    conflict_touched_by: dict[str, set[str]] = {}
    conflict_declared_by: dict[str, set[str]] = {}
    for outcome in outcomes:
        changed = _fold_touched_and_declared(
            outcome, touched_by, declared_by, conflict_touched_by, conflict_declared_by,
            workdir=workdir, plan_name=plan_name,
        )
        if not changed:
            continue
        report.measured_units += 1
        # What the unit had widened its `files:` to, where the merge recorded
        # it; the conflicts above keep the startup `files:` the scheduler used.
        tail = getattr(outcome, "tail", None)
        declared = list(
            getattr(tail, "declared_files", None) or getattr(getattr(outcome, "unit", None), "files", None) or []
        )
        extra = sorted(p for p in changed if _scoped(p) and not plan_compile.covers(p, declared))
        if extra:
            report.undeclared[outcome.stage_name] = extra
            report.undeclared_units += 1
    report.conflicts = _filter_conflicts(conflict_touched_by, conflict_declared_by)
    return report


def _per_pr(names_by_unit: dict[str, list[str]]) -> list[str]:
    return [f"    PR {index}: {', '.join(names)}" for index, names in sorted(names_by_unit.items())]


def render(completeness_report: CompletenessReport, scope_report: ScopeReport) -> str:
    """One compact block for the end of a run. Never raises."""
    lines = ["plan report (reporting only -- nothing here blocked a merge):"]

    if completeness_report.clean:
        lines.append(
            f"  completeness: {completeness_report.checked} promised name(s) checked, all present"
        )
    else:
        total = sum(len(v) for v in completeness_report.absent.values())
        lines.append(
            f"  completeness: {total} promised name(s) not found in the repo "
            f"(of {completeness_report.checked} checked)"
        )
        lines.extend(_per_pr(completeness_report.absent))

    if completeness_report.removed:
        total = sum(len(v) for v in completeness_report.removed.values())
        lines.append(f"  removed: {total} name(s) the repo had when the plan was committed are gone")
        lines.extend(_per_pr(completeness_report.removed))

    if scope_report.measured_units == 0:
        lines.append("  scope: no unit recorded its changed files -- nothing to compare")
    elif scope_report.clean:
        lines.append(
            f"  scope: {scope_report.measured_units} unit(s) measured, "
            "none touched an undeclared source or workflow file"
        )
    else:
        lines.append(
            f"  scope: {scope_report.undeclared_units} of {scope_report.measured_units} "
            "unit(s) touched a source or workflow file they did not declare"
        )
        for stage_name, paths in sorted(scope_report.undeclared.items()):
            lines.append(f"    {stage_name}: {', '.join(paths)}")

    if scope_report.conflicts:
        lines.append(
            f"  conflict: {len(scope_report.conflicts)} source or workflow file(s) touched by 2+ PRs "
            "while fewer than 2 declared them (the plan DAG could not have serialized these)"
        )
        for path, stage_names in sorted(scope_report.conflicts.items()):
            lines.append(f"    {path}: {', '.join(stage_names)}")

    return "\n".join(lines)


def human_review(workdir: str | Path, outcomes, *, plan_name: str) -> str:
    """What an agent alone decided during the run, per unit, for a person to
    check afterwards: a file a gh-review fix added to its own `files:`
    (`gh_review.FixScope.live`), then judged by `final_audit`, and a unit's
    own `files:` or `kept_references:` rewrite. Each relaxation
    that let the run proceed without a reviewer's call is named here, so
    none of them passes unseen. Never raises past `build()`."""
    lines = ["for human review (agents decided these alone; nothing here blocked a merge):"]
    for outcome in outcomes:
        stage = outcome.stage_name
        for entry in ledger.read_widened_files(workdir, plan_name, stage):
            lines.append(
                f"  {stage}: gh-review fix added {entry['path']} to files: "
                f"(commit {entry['commit']}); final_audit judged it"
            )
        listing = ledger.read_contract_listing(workdir, plan_name, stage) or {}
        for entry in (listing.get("blocking") or []) + (listing.get("reported") or []):
            provenance = entry.get("provenance") or "no commit recorded"
            if entry.get("category") == "unit-files":
                lines.append(f"  {stage}: files: entries added or removed ({provenance})")
            if entry.get("category") == "unit-kept-references":
                lines.append(f"  {stage}: kept_references changed ({provenance})")
    if len(lines) == 1:
        lines.append("  nothing -- every judgment in this run had a reviewer")
    return "\n".join(lines)


#: Characters of a stale reference's line kept on each side of the target it
#: names: a table row can run to thousands (project-e plan 65-3, `glossary.md:53`).
_STALE_CONTEXT = 80


def _around_target(text: str, targets: list[str]) -> str:
    """`text` cut to `_STALE_CONTEXT` characters each side of the first
    target it names, each cut marked; whole when it is short enough."""
    at = next((i for t in targets if (i := text.find(t)) >= 0), -1)
    if at < 0:
        at = 0
    start = max(at - _STALE_CONTEXT, 0)
    end = min(at + len(targets[0] if targets else "") + _STALE_CONTEXT, len(text))
    return f"{'…' if start else ''}{text[start:end]}{'…' if end < len(text) else ''}"


def stale_references(workdir: str | Path, outcomes, *, plan_name: str) -> str:
    """Lines that point at a heading, section or anchor their doc lost before
    the unit that read them began (`ledger.read_stale_references()`), each
    once with the units that found it. No unit broke them, so none raised
    them; `""` when there are none.

    Each is read again on `workdir`'s tree, the operator's checkout the run
    fast-forwards after each merge (`doc_move_check.recheck_stale()`): a
    unit's record is its review cycle's, and a later unit may have fixed the
    line (project-e plan 66-3, five of 31).

    One reference is one file, text and target: units on trees a line apart
    find it at two line numbers (project-e plan 65-3, `glossary.md:634` and `635`),
    listed together."""
    seen: dict[tuple[str, str], tuple[list[int], list[str]]] = {}
    for outcome in outcomes:
        stage = outcome.stage_name
        for doc, recorded in ledger.read_stale_references(workdir, plan_name, stage).items():
            for line in (now for entry in recorded for now in doc_move_check.recheck_stale(workdir, doc, entry)):
                rel, number, _gone = doc_move_check.entry_location(line)
                numbers, stages = seen.setdefault((rel, line.split(":", 2)[2].lstrip()), ([], []))
                if number not in numbers:
                    numbers.append(number)
                if stage not in stages:
                    stages.append(stage)
    if not seen:
        return ""
    body = []
    for (rel, rest), (numbers, stages) in sorted(seen.items(), key=lambda kv: (kv[0][0], min(kv[1][0]))):
        text, sep, gone = rest.rpartition("  [gone: ")
        targets = [t for t in gone.rstrip("]").split(", ") if t] if sep else []
        shown = f"{_around_target(text, targets)}{sep}{gone}" if sep else _around_target(rest, [])
        body.append(f"  {rel}:{', '.join(map(str, sorted(numbers)))}: {shown}  ({', '.join(stages)})")
    return "\n".join(
        ["dangling doc references found (reporting only -- already dangling before the unit that found them, "
         "and still at the run's end):"]
        + body
    )


def agent_kept_references(workdir: str | Path, outcomes, *, plan_name: str) -> str:
    """Doc references a unit's reviewers kept as records when dev declined
    them (`ledger.read_agent_kept_references()`), by unit, for a human to
    confirm after the run; `""` when none were kept. The run did not wait
    for that confirmation."""
    body = [
        f"  {outcome.stage_name}: {rel} [{', '.join(targets)}]"
        for outcome in outcomes
        for rel, targets in sorted(ledger.read_agent_kept_references(workdir, plan_name, outcome.stage_name).items())
    ]
    if not body:
        return ""
    return "\n".join(
        ["doc references kept as records by reviewer agreement (confirm each still records an earlier state):"]
        + body
    )


def skipped_roles(workdir: str | Path, outcomes, *, plan_name: str) -> str:
    """Each review or scan cycle that went on without one of its roles
    (`ledger.read_skipped_roles()`), by unit; `""` when every role answered.

    The cycle passed or failed on the roles that did answer, and its own
    console lines read like any other cycle's. This is where a person
    learns that a review they configured did not happen."""
    body = [
        f"  {outcome.stage_name}: {entry['stage']} cycle {entry['cycle']} -- {entry['role']} ({entry['model']})"
        for outcome in outcomes
        for entry in ledger.read_skipped_roles(workdir, plan_name, outcome.stage_name)
    ]
    if not body:
        return ""
    return "\n".join(
        ["roles skipped at capacity (the provider had none after every retry; the cycle was judged without them):"]
        + body
    )


def build(workdir: str | Path, units, outcomes, *, plan_path: str | Path | None = None) -> str:
    """`completeness` + `scope_divergence`, rendered. Never raises.

    Wrapped defensively because this runs at the very end of a real run:
    a reporting bug must not turn a successful plan into a traceback after
    every unit has already merged.
    """
    try:
        plan_name = Path(plan_path).stem if plan_path is not None else None
        outcomes = list(outcomes)
        report = render(
            completeness(workdir, units, plan_path=plan_path),
            scope_divergence(outcomes, workdir=workdir, plan_name=plan_name),
        )
        if plan_name is None:
            return report
        sections = [report, human_review(workdir, outcomes, plan_name=plan_name)]
        sections.append(skipped_roles(workdir, outcomes, plan_name=plan_name))
        sections.append(stale_references(workdir, outcomes, plan_name=plan_name))
        sections.append(agent_kept_references(workdir, outcomes, plan_name=plan_name))
        return "\n".join(s for s in sections if s)
    except Exception as exc:  # noqa: BLE001 -- reporting only, never fatal
        return f"plan report: skipped ({type(exc).__name__}: {exc})"
