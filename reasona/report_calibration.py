"""`reasona calibrate-report` -- how noisy `plan_report`'s two teardown
reports are on a repository's finished plans: the job dev-ralf's
`calibrate_completeness.py` does for its own completeness probe. reasona's
`plan_report.completeness()` extracts and matches names by rules of its
own, so dev-ralf's measured floor says nothing about it. This measures
reasona's, and the scope report as well, which dev-ralf never calibrated.

**Completeness.** Every plan under the plans directory whose manifest
resolves is checked against today's tree, with one read of the repository
for all of them (`plan_report.completeness_many()`). A plan that already
landed should come back clean, so each name it reports is noise -- unless
the repository really lacks it. Today's tree is not the tree each plan
landed on, though: later plans rename and delete what earlier ones built.
So every absent name is also looked up in the history outside the plans
directory and split four ways:

    UNSEARCHED    a name the tree holds today, in a tracked file of a type
                  the report does not read -- the report's own miss, never
                  the plan's
    EXISTED       some commit added it; it is gone since -- drift, which the
                  report run right after the plan merged would not flag
    LAST_SEGMENT  only the final segment of a qualified, dotted or colon
                  name was ever written; the whole never was
    NEVER         no commit ever added it -- extraction noise (a commit id,
                  a version, an external name) or a name the plan promised
                  and nothing built. Telling those two apart takes a person.

A path matches at any depth (`src/x.rs` finds `crates/a/src/x.rs`) against
every path history touched, plans included. Any other name is looked up
first in today's tracked files outside the plans directory, then among the
identifiers that lines added there carried.

**Scope.** Every shipped unit a reasona ledger records is replayed through
`plan_report.scope_divergence()`, with the files its PR changed
(`gh_pr.pr_changed_files()`). A file touched and not declared is a fact,
so the check has one way to be wrong: a `files:` entry that covers the file
as a directory or a glob, compared as an exact path. Those are counted
apart from the rest.

Reads only: nothing is written to the repository.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from reasona import final_phase, gh_pr, ledger, orchestrate, plan_compile, plan_report

#: One identifier, as an added line carries it.
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: A name written whole with its qualifier: `a::b`, `a.b`, `a:b`.
_COMPOUND_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:(?:::|[.:])[A-Za-z_][A-Za-z0-9_]*)+")
_SEPARATOR_RE = re.compile(r"::|[.:]")
_PR_NUMBER_RE = re.compile(r"/pull/(\d+)")
_GLOB_CHARS = "*?[{"

#: What makes a name a file: a directory part or one of these suffixes.
_FILE_SUFFIXES = frozenset({
    ".rs", ".py", ".go", ".ts", ".tsx", ".js", ".toml", ".yaml", ".yml", ".json", ".md",
    ".sh", ".sql", ".proto", ".txt", ".lock", ".h", ".hpp", ".c", ".cc", ".cpp",
})


class Origin(Enum):
    UNSEARCHED = "in the tree, unsearched"
    EXISTED = "existed, gone since"
    LAST_SEGMENT = "last segment only"
    NEVER = "never existed"


@dataclass
class PlanCompleteness:
    plan: str
    checked: int
    absent: dict[str, list[str]]  # unit index -> names


@dataclass
class UnitScope:
    plan: str
    stage: str
    undeclared: list[str]
    covered: list[str]  # of `undeclared`: inside a declared directory or glob


@dataclass
class Calibration:
    plans_dir: str
    plans: list[PlanCompleteness] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    origins: dict[str, Origin] = field(default_factory=dict)
    units: list[UnitScope] = field(default_factory=list)
    measured_units: int = 0
    unreadable: list[str] = field(default_factory=list)
    conflicts: int = 0


@dataclass
class _History:
    idents: set[str] = field(default_factory=set)
    compounds: set[str] = field(default_factory=set)
    now_idents: set[str] = field(default_factory=set)
    now_compounds: set[str] = field(default_factory=set)
    paths_ever: set[str] = field(default_factory=set)


def _git_lines(workdir: Path, *args: str):
    """`git` output one line at a time -- a long history's patch text runs
    to hundreds of megabytes."""
    proc = subprocess.Popen(
        ["git", "-C", str(workdir), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
    )
    assert proc.stdout is not None
    yield from proc.stdout
    proc.wait()


def _suffixes(path: str) -> list[str]:
    """`a/b/c.rs` -> `a/b/c.rs`, `b/c.rs`, `c.rs`: a plan cites a path from
    any depth."""
    parts = path.strip().split("/")
    return ["/".join(parts[i:]) for i in range(len(parts))]


def _history(workdir: Path, plans_dir: str) -> _History:
    """What the repository holds and ever held. Identifiers come from the
    lines commits added outside the plans directory -- a plan naming a
    symbol is not the symbol existing. Paths come from everywhere."""
    history = _History()
    for line in _git_lines(workdir, "log", "-p", "--no-merges", "--format=", "HEAD", "--", ".", f":(exclude){plans_dir}"):
        if line.startswith("+") and not line.startswith("+++"):
            history.idents.update(_IDENT_RE.findall(line))
            history.compounds.update(_COMPOUND_RE.findall(line))
    for line in _git_lines(workdir, "log", "--format=", "--name-only", "HEAD"):
        if line.strip():
            history.paths_ever.update(_suffixes(line))
    for rel in (line.strip() for line in _git_lines(workdir, "ls-files")):
        if not rel or rel.startswith(plans_dir.rstrip("/") + "/"):
            continue
        try:
            text = (workdir / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        history.now_idents.update(_IDENT_RE.findall(text))
        history.now_compounds.update(_COMPOUND_RE.findall(text))
    return history


def _origin(name: str, history: _History) -> Origin:
    if "/" in name or Path(name).suffix.lower() in _FILE_SUFFIXES:
        path = re.sub(r"^(\.\.?/)+", "", name)
        return Origin.EXISTED if path in history.paths_ever else Origin.NEVER
    if name in history.now_idents or name in history.now_compounds:
        return Origin.UNSEARCHED
    if name in history.idents or name in history.compounds:
        return Origin.EXISTED
    last = _SEPARATOR_RE.split(name)[-1]
    if last != name and last in history.idents:
        return Origin.LAST_SEGMENT
    return Origin.NEVER


def _completeness(workdir: Path, calibration: Calibration) -> None:
    plans = []
    for plan_file in sorted((workdir / calibration.plans_dir).glob("*.md")):
        text = plan_file.read_text(encoding="utf-8")
        units = plan_compile.parse_plan_units(text)
        # With neither a manifest nor a `## PR` heading, the parser hands back
        # the whole document as one unit -- `run-plan`'s single-unit mode,
        # not a plan of PRs, and a document dev-ralf's calibrator skips too.
        # Not `resolve_plan_units()`: what it refuses (an undecided open
        # decision) is about running a plan, not about the names it wrote.
        if len(units) == 1 and units[0].section == text.strip():
            calibration.skipped.append(plan_file.name)
            continue
        plans.append((plan_file, units))

    reports = plan_report.completeness_many(workdir, [(units, path) for path, units in plans])
    for (path, _), report in zip(plans, reports):
        calibration.plans.append(PlanCompleteness(plan=path.name, checked=report.checked, absent=report.absent))

    names = {n for p in calibration.plans for ns in p.absent.values() for n in ns}
    if names:
        history = _history(workdir, calibration.plans_dir)
        calibration.origins = {n: _origin(n, history) for n in names}


def _covered(path: str, declared: list[str]) -> bool:
    """Whether a `files:` entry covers `path` as a directory or a glob."""
    for entry in declared:
        if any(c in entry for c in _GLOB_CHARS):
            if fnmatch.fnmatch(path, entry):
                return True
        elif not Path(entry).suffix and path.startswith(entry.rstrip("/") + "/"):
            return True
    return False


def _scope(workdir: Path, calibration: Calibration) -> None:
    for plan_file in sorted((workdir / calibration.plans_dir).glob("*.md")):
        plan_name = plan_file.stem
        if not ledger.run_dir(workdir, plan_name).is_dir():
            continue
        try:
            units = orchestrate.resolve_plan_units(plan_file.read_text(encoding="utf-8"), workdir)
        except ValueError as exc:  # `PlanError`: a plan `run-plan` would refuse today
            calibration.unreadable.append(f"{plan_name}: {str(exc).splitlines()[0][:100]}")
            continue

        outcomes = []
        for up in units:
            record = ledger.read_unit(workdir, plan_name, up.stage_name)
            number = _PR_NUMBER_RE.search(record.get("pr_url") or "")
            if record.get("status") != "shipped" or number is None:
                continue
            changed = gh_pr.pr_changed_files(workdir, int(number.group(1)))
            if not changed:
                calibration.unreadable.append(f"{plan_name}/{up.stage_name}: gh returned no files")
                continue
            tail = final_phase.TailResult(
                stage_name=up.stage_name, status=final_phase.MERGED, reason="", changed_files=sorted(changed),
            )
            outcomes.append(orchestrate.UnitOutcome(
                stage_name=up.stage_name, profile=up.profile, status="shipped", reason="", tail=tail, unit=up.unit,
            ))

        report = plan_report.scope_divergence(outcomes)
        declared = {o.stage_name: o.unit.files for o in outcomes}
        calibration.measured_units += report.measured_units
        calibration.conflicts += len(report.conflicts)
        for stage, paths in sorted(report.undeclared.items()):
            calibration.units.append(UnitScope(
                plan=plan_name, stage=stage, undeclared=paths,
                covered=[p for p in paths if _covered(p, declared[stage])],
            ))


def calibrate(workdir: str | Path, *, plans_dir: str = "docs/plans") -> Calibration:
    workdir = Path(workdir).resolve()
    calibration = Calibration(plans_dir=plans_dir)
    _completeness(workdir, calibration)
    _scope(workdir, calibration)
    return calibration


def _rate(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "-"


def render(c: Calibration) -> str:
    checked = sum(p.checked for p in c.plans)
    absent = sum(len(ns) for p in c.plans for ns in p.absent.values())
    clean = sum(1 for p in c.plans if not p.absent)
    lines = [
        f"completeness -- {len(c.plans)} plan(s) in {c.plans_dir} against today's tree"
        f" ({len(c.skipped)} skipped: neither a manifest nor a PR heading)",
    ]
    for p in c.plans:
        n = sum(len(ns) for ns in p.absent.values())
        if n:
            lines.append(f"  {p.plan[:52]:54s} {p.checked:5d} checked {n:4d} absent {_rate(n, p.checked):>6}")
    lines.append(f"  total: {checked} name(s) checked, {absent} absent ({_rate(absent, checked)}), {clean} plan(s) clean")

    by_origin: dict[Origin, list[str]] = {o: [] for o in Origin}
    for name in (n for p in c.plans for ns in p.absent.values() for n in ns):
        by_origin[c.origins[name]].append(name)
    lines.append(f"  absent names by history outside {c.plans_dir}:")
    for origin in Origin:
        lines.append(f"    {origin.value:22s} {len(by_origin[origin]):5d}  {_rate(len(by_origin[origin]), checked):>6} of checked")
    listed_origins = (
        (Origin.UNSEARCHED, "the report's own miss, in a file it does not read"),
        (Origin.NEVER, "extraction noise or a promise nothing built; read them"),
    )
    for origin, note in listed_origins:
        listed = {}
        for p in c.plans:
            names = sorted({n for ns in p.absent.values() for n in ns if c.origins[n] is origin})
            if names:
                listed[p.plan] = names
        if listed:
            lines.append(f"  {origin.value} -- {note}:")
            lines += [f"    {plan}: {', '.join(names)}" for plan, names in listed.items()]

    flagged = sum(len(u.undeclared) for u in c.units)
    covered = sum(len(u.covered) for u in c.units)
    lines.append(f"scope -- {c.measured_units} shipped unit(s) with a reasona ledger, changed files read from their PRs")
    for u in c.units:
        note = f", {len(u.covered)} inside a declared directory or glob" if u.covered else ""
        lines.append(f"  {u.plan[:44]:46s} {u.stage:7s} {len(u.undeclared):3d} undeclared source file(s){note}")
    lines.append(
        f"  total: {len(c.units)} of {c.measured_units} unit(s) ({_rate(len(c.units), c.measured_units)}) touched "
        f"{flagged} undeclared source file(s); {covered} of them inside a declared directory or glob; "
        f"{c.conflicts} cross-unit conflict(s)"
    )
    if c.unreadable:
        lines.append(f"  not measured: {'; '.join(c.unreadable)}")
    return "\n".join(lines)
