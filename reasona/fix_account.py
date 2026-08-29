"""Reads dev's own account of a fix cycle -- the `fixed:` / `not fixed:`
lines `role_prompt.fix_task()` has always demanded and nothing has ever
read.

**Why this is worth its own module.** Those lines were fully specified and
fully produced, and no code consumed them, so they did nothing while
failing nothing. `target-dev-plugins` hit the identical shape twice in two
days -- a `## Plan reference` line its `/gh-pr` wrote and its own P8 gate
checked the HEADING of without ever reading the line (§3.43), and before
that an escalation key file its worker hand-built in a format the tool
comparing it could not match. Its own summary of the second one is the
rule this module exists under: a check that confirms an artifact is
PRESENT proves neither that it is correct nor that anything uses it. The
`fixed:`/`not fixed:` contract was this project's copy of that shape.

**What it is not.** Nothing here gates. A parsed account never changes a
verdict, spends budget, or blocks a unit -- it is written to `cycles.jsonl`
next to the dispatch it describes and nothing more. The reason is the same
one §3.42 records for cross-cycle location matches: a dev's own report of
its work is exactly the evidence this pipeline was built never to trust
("never trust the builder" -- the next cycle's reviewer re-runs against
the diff and reports what still holds). Trusting it enough to LOG it costs
nothing and is the only way to answer questions the logs cannot answer
today; trusting it enough to ACT on it would hand the builder a way to
declare its own work done.

**What it makes answerable.** Three, none of which the log could report
before:

- the fix-step rejection rate -- how often dev declines a finding, and
  with what stated reason. This is the number the whole review-rejection
  investigation started from (27%, measured by hand off a transcript,
  reproducible by nobody);
- whether §3.41's reviewer-policy change worked, since the rejections it
  targets are the ones dev declines on policy grounds;
- whether §3.42's prior-cycle notes are any good, from the
  `-- also satisfies prior contract` / `-- prior contract unrelated`
  verdict the same line carries.

**Silent omission stays measurable, not blocking.** A finding with no
account line at all is what `fix_task()`'s wording was written against,
and `unaccounted` now names it. Whether that should block is a separate
decision, deliberately not taken here: it would make a model's formatting
compliance a gate on a real fix, which is a trade this module has no
evidence to make yet. Measure first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from reasona.finding_adapter import Finding

#: `fixed: <loc>` / `not fixed: <loc> -- <why>`, at the start of a line and
#: tolerant of the bullet or bold marker a model reaches for unprompted.
#: `<loc>` stops at the first ` -- ` (also an em/en dash, since a model
#: asked for `--` in a prose paragraph frequently types one) so a reason
#: never lands in the location.
_ACCOUNT_RE = re.compile(
    r"^\s*[-*]?\s*\**(?P<outcome>not\s+fixed|fixed)\**\s*:\s*"
    r"(?P<rest>.+?)\s*$",
    re.IGNORECASE,
)
_REASON_SPLIT_RE = re.compile(r"\s+(?:--|—|–)\s+")

#: The verdict `fix_task()` asks for on a finding carrying a §3.42 note.
_PRIOR_RELATED = re.compile(r"also\s+satisfies\s+prior\s+contract", re.IGNORECASE)
_PRIOR_UNRELATED = re.compile(r"prior\s+contract\s+unrelated", re.IGNORECASE)


@dataclass
class AccountLine:
    outcome: str  # "fixed" | "not_fixed"
    location: str  # as dev wrote it -- `path`, `path:line`, or `path:line symbol`
    reason: str | None = None  # the `-- <why>` half of a `not fixed:` line
    prior_verdict: str | None = None  # "related" | "unrelated" | None


def _prior_verdict(text: str) -> str | None:
    if _PRIOR_RELATED.search(text):
        return "related"
    if _PRIOR_UNRELATED.search(text):
        return "unrelated"
    return None


def parse(text: str) -> list[AccountLine]:
    """Every account line in a dev dispatch's raw output, in order.

    Deliberately permissive about the shape around the line (a leading
    bullet, `**fixed:**`, trailing prose) and strict about the two keywords
    themselves. A model that ignored the instruction entirely produces an
    empty list, which is a measurement, not an error -- and is exactly what
    `reconcile()` reports as fully unaccounted.
    """
    out: list[AccountLine] = []
    for raw in text.splitlines():
        m = _ACCOUNT_RE.match(raw)
        if not m:
            continue
        outcome = "not_fixed" if m.group("outcome").lower().startswith("not") else "fixed"
        parts = _REASON_SPLIT_RE.split(m.group("rest"), maxsplit=1)
        location = parts[0].strip().strip("`")
        tail = parts[1].strip() if len(parts) > 1 else ""
        if not location:
            continue
        out.append(AccountLine(
            outcome=outcome,
            location=location,
            reason=tail or None,
            prior_verdict=_prior_verdict(tail),
        ))
    return out


def _matches(line: AccountLine, finding: Finding) -> bool:
    """Whether an account line names this finding.

    Matched on PATH alone, not `path:line`. The prompt hands dev
    `path:line`, but the line number it writes back is the one AFTER its
    own edit, which the fix itself has usually moved -- the same reason
    `Finding.key()` excludes line numbers. Two findings in one file
    therefore share every line naming that file; `reconcile()` counts
    accounts, not per-finding verdicts, so that ambiguity costs nothing it
    reports.
    """
    return line.location.split(":")[0].strip() == finding.path


def reconcile(lines: list[AccountLine], findings: list[Finding]) -> dict:
    """What dev said about the findings it was given, as a `cycles.jsonl` row.

    `unaccounted` carries `Finding.key()` values, the same identity every
    other row in that file joins on, so a later reader can follow a
    silently-dropped finding into the next cycle's own findings rows and
    see whether it came back.

    `extra_paths` is its mirror: a line naming a path no dispatched finding
    sits in. Two different things produce one, and they are worth telling
    apart from each other only by looking, which is why the paths
    themselves are recorded rather than a count. A sibling edit the fix
    pulled in is ordinary and expected. An account for a finding that was
    never dispatched is dev reporting work on something nothing asked
    for -- the one failure mode a report of one's own work can have that
    counting only the reported items cannot see. Ported from
    `target-dev-plugins`' own `reconcile`, which added it for the same reason.
    """
    accounted = {f.key() for f in findings for ln in lines if _matches(ln, f)}
    finding_paths = {f.path for f in findings}
    return {
        "extra_paths": sorted(
            {ln.location.split(":")[0].strip() for ln in lines} - finding_paths
        ),
        "fixed": sum(1 for ln in lines if ln.outcome == "fixed"),
        "not_fixed": sum(1 for ln in lines if ln.outcome == "not_fixed"),
        "not_fixed_reasons": [ln.reason for ln in lines if ln.outcome == "not_fixed" and ln.reason],
        # A `not fixed:` with no `-- <why>` breaks `fix_task()`'s stated
        # contract, and is counted rather than raised: it is a formatting
        # miss on a report ABOUT a fix, never a reason to re-run the fix
        # itself. `target-dev-plugins` counts the same thing for the same
        # reason.
        "reason_missing": sum(1 for ln in lines if ln.outcome == "not_fixed" and not ln.reason),
        "prior_related": sum(1 for ln in lines if ln.prior_verdict == "related"),
        "prior_unrelated": sum(1 for ln in lines if ln.prior_verdict == "unrelated"),
        "unaccounted": sorted({f.key() for f in findings} - accounted),
    }


def summarize(text: str, findings: list[Finding]) -> dict:
    """`reconcile(parse(text), findings)` -- the one call `pr_cycle` makes."""
    return reconcile(parse(text), findings)
