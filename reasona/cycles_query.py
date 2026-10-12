"""Queries over `cycles.jsonl` -- the half of the measurement that turns a
log into a decision.

**Why this module is not optional.** `cycles_log` records; without a query
the record is inert, and every question it was built to answer stays
answerable only by opinion. The deferred decisions in this project are
explicitly conditioned on "once measurement exists" -- which of
review/bugbot/compliance to drop, whether an undeclared acceptance criterion
should become a refusal, whether the 8/8/16 cycle caps are anywhere near the
observed distribution. A log with no query cannot discharge any of them, so
the deferral would be permanent by construction rather than by evidence.

**Every query here is exact.** Counting, grouping, set membership. Nothing
estimates, and nothing that requires a judgment call is computed -- the
output is a table for a person to decide from, never a recommendation.

**The one approximation is isolated and labelled.** `effective_findings()`
asks whether a finding mattered, using the proxy "a later commit touched the
same file" (`--effective` in the CLI). That is a genuine heuristic: a commit
can touch a file for unrelated reasons, and a finding can matter without
producing a commit at all. The original analysis this project draws on ran
into precisely this and warned that a comparable measure carried a base rate
high enough to be uninformative on its own -- so it is off by default,
reported separately, and never mixed into the exact counts.

**Reading the output.** The question the numbers are for is not "which role
found the most" -- a role that finds many findings nobody acts on is not
carrying its weight. It is:

    first_catch    findings this role reported before any other role did
    duplicate      findings another role also reported (redundancy)
    unique         findings ONLY this role reported (irreplaceability)

A role with high `duplicate` and near-zero `unique` is the candidate to
drop, and that is a conclusion the table supports directly rather than one
requiring interpretation.
"""

from __future__ import annotations

import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from reasona import cycles_log


@dataclass
class RoleAttribution:
    role: str
    first_catch: int = 0
    duplicate: int = 0
    unique: int = 0
    total_reported: int = 0


@dataclass
class BudgetReport:
    units: int = 0
    review_cycles: dict[str, int] = field(default_factory=dict)
    scan_cycles: dict[str, int] = field(default_factory=dict)
    terminal_reasons: dict[str, int] = field(default_factory=dict)
    escalations: int = 0


@dataclass
class AcceptanceCoverage:
    units_total: int = 0
    units_declaring: int = 0
    units_passing: int = 0
    units_failing: int = 0

    @property
    def coverage_pct(self) -> float:
        return 100.0 * self.units_declaring / self.units_total if self.units_total else 0.0


@dataclass(frozen=True)
class CiEvent:
    """One time a check stopped grading the code -- see
    `cycles_log.record_ci_event()` for what each `event` means."""

    stage_name: str
    event: str
    check: str
    attempts: int


def _dispatches(records: list[dict]) -> list[dict]:
    return [r for r in records if r.get("kind") is None]


def ci_events(workdir: str | Path) -> list[CiEvent]:
    """Every check that reached green without failing honestly on the code.

    In recorded order, which is the order the watch made the decisions.
    Empty for an ordinary run, and that is the point -- anything here is a
    green that some check did not take part in.
    """
    return [
        CiEvent(
            stage_name=r.get("stage_name") or "?",
            event=r.get("event") or "?",
            check=r.get("check") or "?",
            attempts=r.get("attempts") or 0,
        )
        for r in cycles_log.read_records(workdir)
        if r.get("kind") == "ci_event"
    ]


def ci_events_line(workdir: str | Path) -> str:
    """One line for a teardown report, or `""` when nothing was forgiven.

    Empty rather than "0 events" on purpose: a line that prints after every
    run is a line readers learn to skip, and this one only matters on the
    runs where it says something.
    """
    events = ci_events(workdir)
    if not events:
        return ""

    reruns = [e for e in events if e.event == "rerun"]
    skipped = [e for e in events if e.event == "skipped"]
    parts = []
    if reruns:
        names = ", ".join(sorted({e.check for e in reruns}))
        parts.append(f"{len(reruns)} re-dispatched after crashing ({names})")
    if skipped:
        names = ", ".join(sorted({e.check for e in skipped}))
        parts.append(f"{len(skipped)} skipped without a verdict ({names})")
    return (
        "ci events -- this run's green did not include every check: "
        + "; ".join(parts)
        + " -- see `reasona cycles-report`"
    )


def attribution(workdir: str | Path) -> list[RoleAttribution]:
    """Per-role first-catch / duplicate / unique counts over distinct findings.

    "First" is resolved by append order, which is the order the driver
    recorded the dispatches in -- within a scan cycle bugbot is recorded
    before compliance, so a finding both report is credited to bugbot. That is a
    real ordering bias and it is why `unique` matters more than
    `first_catch` when comparing two roles that run in the same cycle.
    """
    records = _dispatches(cycles_log.read_records(workdir))

    first_by_key: dict[str, str] = {}
    roles_by_key: dict[str, set[str]] = defaultdict(set)
    reported_by_role: dict[str, int] = defaultdict(int)

    for r in records:
        role = r.get("role") or "?"
        for f in r.get("findings") or []:
            key = f.get("key")
            if not key:
                continue
            reported_by_role[role] += 1
            roles_by_key[key].add(role)
            first_by_key.setdefault(key, role)

    out: dict[str, RoleAttribution] = {
        role: RoleAttribution(role=role, total_reported=n)
        for role, n in reported_by_role.items()
    }
    for key, roles in roles_by_key.items():
        first = first_by_key[key]
        out.setdefault(first, RoleAttribution(role=first)).first_catch += 1
        for role in roles:
            entry = out.setdefault(role, RoleAttribution(role=role))
            if len(roles) == 1:
                entry.unique += 1
            else:
                entry.duplicate += 1
    return sorted(out.values(), key=lambda a: (-a.unique, -a.first_catch, a.role))


def budget(workdir: str | Path) -> BudgetReport:
    """How many cycles units actually consumed, and which rule ended them.

    The caps are 8/8/16. If the observed distribution never approaches them,
    the caps are not what constrains cost and lowering them changes nothing;
    if units routinely hit them, they are. Either finding is actionable and
    neither is available without this count.
    """
    records = cycles_log.read_records(workdir)
    report = BudgetReport()
    seen_units: set[str] = set()
    max_cycle: dict[tuple[str, str], int] = {}

    for r in records:
        unit = r.get("stage_name")
        if unit:
            seen_units.add(unit)
        stage, cycle = r.get("stage"), r.get("cycle")
        if unit and stage and isinstance(cycle, int):
            k = (unit, stage)
            max_cycle[k] = max(max_cycle.get(k, 0), cycle)
        if r.get("kind") == "decision":
            action = r.get("action") or "?"
            if action in ("fail", "abort"):
                report.terminal_reasons[r.get("reason") or "?"] = (
                    report.terminal_reasons.get(r.get("reason") or "?", 0) + 1
                )
            if action == "spawn_fix_escalated":
                report.escalations += 1

    report.units = len(seen_units)
    for (unit, stage), n in max_cycle.items():
        target = report.review_cycles if stage == "review" else report.scan_cycles
        target[unit] = n
    return report


def acceptance_coverage(workdir: str | Path) -> AcceptanceCoverage:
    """How many PR units declare executable criteria, and how they fared.

    This is the number that decides when an undeclared unit should stop
    passing with a warning and start being refused. Flipping that switch on
    a guess would block every plan written before the field existed;
    flipping it once coverage is high is a formality.
    """
    records = cycles_log.read_records(workdir)
    cov = AcceptanceCoverage()
    units: set[str] = set()
    seen_acceptance: dict[str, dict] = {}

    for r in records:
        unit = r.get("stage_name")
        if unit:
            units.add(unit)
        if r.get("kind") == "acceptance" and unit:
            seen_acceptance[unit] = r  # last row per unit wins

    cov.units_total = len(units)
    for row in seen_acceptance.values():
        if not row.get("declared"):
            continue
        cov.units_declaring += 1
        if row.get("passed"):
            cov.units_passing += 1
        else:
            cov.units_failing += 1
    return cov


def gate_vs_acceptance(workdir: str | Path) -> dict[str, int]:
    """The four-way split, per PR unit.

    Answers the question the review budget actually turns on: did the review
    stack catch anything the executable criteria would not have caught on
    their own?

        gate_only        review found MUST_FIX, acceptance passed
        acceptance_only  review found nothing, acceptance failed
        both             both fired
        neither          both clean
    """
    records = cycles_log.read_records(workdir)
    had_must_fix: dict[str, bool] = defaultdict(bool)
    ac_failed: dict[str, bool] = {}

    for r in records:
        unit = r.get("stage_name")
        if not unit:
            continue
        if r.get("kind") is None and (r.get("must_fix_count") or 0) > 0:
            had_must_fix[unit] = True
        if r.get("kind") == "acceptance" and r.get("declared"):
            ac_failed[unit] = not r.get("passed")

    out = {"gate_only": 0, "acceptance_only": 0, "both": 0, "neither": 0}
    # Only units with DECLARED criteria are counted -- a unit with none
    # cannot contribute evidence about what acceptance would have caught,
    # and counting it as "acceptance found nothing" would understate the
    # criteria's value with a number that reflects plan coverage instead.
    for unit, failed in ac_failed.items():
        gate = had_must_fix[unit]
        if gate and failed:
            out["both"] += 1
        elif gate:
            out["gate_only"] += 1
        elif failed:
            out["acceptance_only"] += 1
        else:
            out["neither"] += 1
    return out


def effective_findings(workdir: str | Path, *, window_days: int = 7) -> dict[str, int]:
    """APPROXIMATE. Per-role count of findings whose file was touched again
    by a commit within `window_days`.

    The proxy is weak in both directions -- a later commit may touch the file
    for unrelated reasons, and a finding can matter without ever producing a
    commit. The analysis this measurement descends from hit exactly this and
    found a comparable "fix touched a recent file" rate of 84% against a
    control-group base rate of 77%, i.e. almost entirely base rate. Reported
    separately from the exact counts and never merged into them; treat a
    difference between roles as a hypothesis, not a result.
    """
    workdir = Path(workdir)
    records = _dispatches(cycles_log.read_records(workdir))
    window_s = window_days * 86400
    out: dict[str, int] = defaultdict(int)

    for r in records:
        ts, role = r.get("ts"), r.get("role") or "?"
        if not ts:
            continue
        for f in r.get("findings") or []:
            path = f.get("path")
            if not path:
                continue
            try:
                res = subprocess.run(
                    ["git", "-C", str(workdir), "log", "--format=%ct", "--",
                     path],
                    capture_output=True, text=True, check=True,
                )
            except (subprocess.CalledProcessError, FileNotFoundError, OSError):
                continue
            for line in res.stdout.splitlines():
                try:
                    commit_ts = int(line.strip())
                except ValueError:
                    continue
                if ts < commit_ts <= ts + window_s:
                    out[role] += 1
                    break
    return dict(out)


@dataclass
class _DispositionTotals:
    """One disposition's own subset of `FixAccountReport` -- `by_disposition
    .must_fix`/`by_disposition.advisory`, summed from `fix_account.
    reconcile()`'s own `_bucket()` rows (§3.51). `reason_missing` stays 0
    for `advisory` by construction: ADVISORY's `not fixed:` was never held
    to the `-- <why>` demand, so there is nothing to call missing."""

    fixed: int = 0
    not_fixed: int = 0
    unaccounted: int = 0
    reason_missing: int = 0

    @property
    def rejection_rate(self) -> float | None:
        """Same fraction-not-percentage, same `None`-means-nothing-yet
        contract as `FixAccountReport.rejection_rate` -- see that
        property's own docstring. This is the pair of numbers actually
        comparable across projects end to end (`by_disposition.must_fix.
        rejection_rate` on both sides), regardless of how either project's
        ADVISORY policy is worded."""
        total = self.fixed + self.not_fixed
        return self.not_fixed / total if total else None


@dataclass
class FixAccountReport:
    """What dev said about the findings it was handed, summed over every
    recorded fix dispatch (`fix_account.summarize()` rows)."""

    fixed: int = 0
    not_fixed: int = 0
    unaccounted: int = 0
    extra_paths: int = 0
    counters: int = 0
    reason_missing: int = 0
    prior_related: int = 0
    prior_unrelated: int = 0
    dispatches: int = 0
    by_disposition: dict = field(default_factory=lambda: {
        "must_fix": _DispositionTotals(), "advisory": _DispositionTotals(),
        # A path naming neither population (`extra_paths`' per-line
        # mirror) -- no `unaccounted`/`reason_missing` ever land here,
        # since no finding list backs it.
        "unclassified": _DispositionTotals(),
    })
    # How each dispatch answered the instruction, which `unaccounted`
    # alone flattens. A dispatch that wrote a summary block instead of
    # itemizing did not ignore the demand -- it answered a different
    # question about the same findings -- and only that one is a
    # formatting habit a sharper instruction can move. The distinction
    # was recorded per row (`fix_account`'s `counters`) and then lost
    # again here, in the layer that actually reports it.
    dispatches_with_items: int = 0
    dispatches_summary_only: int = 0
    dispatches_silent: int = 0

    @property
    def rejection_rate(self) -> float | None:
        """A FRACTION, not a percentage -- `0.212`, never `21.2`.

        A field named `rate` carries no unit, so the unit lives in the
        reader's head, and two readers that disagree are wrong by 100x in
        silence. That is the same defect as every other one in this
        sequence, and the fix is the same: put the meaning where a reader
        cannot miss it. `render()` multiplies for display; nothing else
        does. `target-dev-plugins` reports the fraction, so the two numbers
        can now be set beside each other -- as far as `population` allows.

        `None`, never `0.0`, when nothing was accounted for at all: "no fix
        dispatch has reported a line yet" and "every reported line was a
        fix" are different facts, and a rate is the wrong shape to say the
        first one in.
        """
        total = self.fixed + self.not_fixed
        return self.not_fixed / total if total else None

    @property
    def prior_unrelated_rate(self) -> float | None:
        """Of the prior-cycle notes dev actually judged, the share it called
        unrelated -- a fraction, `None` when no note was judged at all.
        This is the number §3.42's "about half" prediction is checked
        against, and the one cross-project comparison `population` does not
        disturb: its denominator is the notes themselves, which both
        projects attach on the same rule."""
        total = self.prior_related + self.prior_unrelated
        return self.prior_unrelated / total if total else None


def fix_accounts(workdir: str | Path) -> FixAccountReport:
    """The fix-step rejection rate, from the accounting lines dev writes.

    This is the number the review-rejection investigation ran on for its
    whole first half without any way to produce it: 27% was counted by hand
    off one session's transcript and was reproducible by nobody.

    **A stated reason is dev's claim, not a verdict.** Nothing here
    corroborates that a declined finding deserved declining -- the next
    cycle's reviewer, re-running against the diff, is still the only thing
    that judges the fix. What this reports is how often dev declines and
    what it says about it, which is what a prompt change aimed at the
    reviewer (§3.41) has to be measured against.
    """
    out = FixAccountReport()
    for r in cycles_log.read_records(Path(workdir)):
        acct = r.get("fix_account")
        if not isinstance(acct, dict):
            continue
        out.dispatches += 1
        fixed, not_fixed = acct.get("fixed", 0), acct.get("not_fixed", 0)
        counters = acct.get("counters", 0)
        if fixed or not_fixed:
            out.dispatches_with_items += 1
        elif counters:
            out.dispatches_summary_only += 1
        else:
            out.dispatches_silent += 1
        out.fixed += fixed
        out.not_fixed += not_fixed
        out.unaccounted += len(acct.get("unaccounted") or [])
        out.extra_paths += len(acct.get("extra_paths") or [])
        out.counters += counters
        out.reason_missing += acct.get("reason_missing", 0)
        out.prior_related += acct.get("prior_related", 0)
        out.prior_unrelated += acct.get("prior_unrelated", 0)
        # `by_disposition` is absent on a row written before §3.51 (or by a
        # caller that never passed `advisory` to `fix_account.summarize()`)
        # -- `.get(name, {})` reads that the same way `_bucket()`'s own
        # empty-findings case does: zero contribution, never a KeyError.
        by_disp = acct.get("by_disposition") or {}
        for name in ("must_fix", "advisory", "unclassified"):
            bucket = by_disp.get(name) or {}
            totals = out.by_disposition[name]
            totals.fixed += bucket.get("fixed", 0)
            totals.not_fixed += bucket.get("not_fixed", 0)
            totals.unaccounted += len(bucket.get("unaccounted") or [])
            totals.reason_missing += bucket.get("reason_missing", 0)
    return out


def render(workdir: str | Path, *, include_effective: bool = False) -> str:
    rows = attribution(workdir)
    b = budget(workdir)
    cov = acceptance_coverage(workdir)
    split = gate_vs_acceptance(workdir)

    events = ci_events(workdir)

    lines = [f"cycles report for {workdir}", ""]

    # `events` keeps this alive when `rows` is empty: a run that reported no
    # findings but skipped a check is exactly the shape worth seeing, and
    # returning early on the finding count alone would hide it.
    if not rows and not events:
        lines.append("no records yet -- run a PR cycle first")
        return "\n".join(lines)

    if rows:
        lines += ["role attribution (exact)", "  role          first  dup  uniq  total"]
        for a in rows:
            lines.append(
                f"  {a.role:<12} {a.first_catch:>5}  {a.duplicate:>3}  {a.unique:>4}  {a.total_reported:>5}"
            )

    if events:
        reruns = sum(1 for e in events if e.event == "rerun")
        skipped = sum(1 for e in events if e.event == "skipped")
        lines += [
            "",
            "ci events -- checks that did not grade the code themselves "
            f"({reruns} re-dispatched, {skipped} skipped)",
        ]
        for e in events:
            lines.append(f"  {e.stage_name:<12} {e.event:<8} {e.check}  x{e.attempts}")

    lines += ["", f"budget: {b.units} unit(s), {b.escalations} escalation(s)"]
    if b.review_cycles:
        vals = sorted(b.review_cycles.values())
        lines.append(f"  review cycles used: min={vals[0]} max={vals[-1]} (cap 8)")
    if b.scan_cycles:
        vals = sorted(b.scan_cycles.values())
        lines.append(f"  scan cycles used:   min={vals[0]} max={vals[-1]} (cap 8)")
    for reason, n in sorted(b.terminal_reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f"  terminal x{n}: {reason}")

    lines += [
        "",
        f"acceptance coverage: {cov.units_declaring}/{cov.units_total} units declare criteria "
        f"({cov.coverage_pct:.0f}%), {cov.units_passing} passed, {cov.units_failing} failed",
        "",
        "gate vs acceptance (units with declared criteria only)",
        f"  gate_only={split['gate_only']}  acceptance_only={split['acceptance_only']}  "
        f"both={split['both']}  neither={split['neither']}",
    ]

    acct = fix_accounts(workdir)
    if acct.dispatches:
        rate = acct.rejection_rate
        lines += [
            "",
            f"fix accounts ({acct.dispatches} dispatch(es)) -- dev's own report, never corroborated",
            f"  itemized={acct.dispatches_with_items}  "
            f"summary only={acct.dispatches_summary_only}  silent={acct.dispatches_silent}",
            f"  fixed={acct.fixed}  not fixed={acct.not_fixed} "
            f"({'n/a' if rate is None else f'{rate * 100:.0f}%'})  never mentioned={acct.unaccounted}"
            + (f"  no reason given={acct.reason_missing}" if acct.reason_missing else "")
            + (f"  paths with no finding={acct.extra_paths}" if acct.extra_paths else "")
            + (f"  summary counts (not itemized)={acct.counters}" if acct.counters else ""),
        ]
        unrelated = acct.prior_unrelated_rate
        if unrelated is not None:
            lines.append(
                f"  prior-cycle note judged: related={acct.prior_related} "
                f"unrelated={acct.prior_unrelated} ({unrelated * 100:.0f}%)"
            )
        # ADVISORY items only started carrying an account at all under §3.51
        # -- a project/version predating it, or one that never had a
        # reviewer raise an ADVISORY finding, contributes an all-zero
        # bucket, which stays silent here rather than printing a hollow
        # "0/0" line.
        advisory_totals = acct.by_disposition["advisory"]
        if advisory_totals.fixed or advisory_totals.not_fixed:
            adv_rate = advisory_totals.rejection_rate
            lines.append(
                f"  advisory accounted: fixed={advisory_totals.fixed} "
                f"not fixed={advisory_totals.not_fixed} "
                f"({'n/a' if adv_rate is None else f'{adv_rate * 100:.0f}%'})  "
                f"never mentioned={advisory_totals.unaccounted}"
            )

    if include_effective:
        eff = effective_findings(workdir)
        lines += ["", "APPROXIMATE -- findings whose file was touched again within 7d:"]
        if eff:
            for role, n in sorted(eff.items(), key=lambda kv: -kv[1]):
                lines.append(f"  {role:<12} {n}")
        else:
            lines.append("  (none, or not a git repo)")
        lines.append("  base-rate caveat applies -- see effective_findings() docstring")

    return "\n".join(lines)


def main(argv: list[str]) -> int:
    import sys

    workdir = argv[0] if argv and not argv[0].startswith("-") else "."
    print(render(workdir, include_effective="--effective" in argv))
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
