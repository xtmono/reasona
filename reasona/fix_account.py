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
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from reasona.finding_adapter import Finding

#: `fixed: <loc>` / `not fixed: <loc> -- <why>`, at the start of a line and
#: tolerant of the bullet or bold marker a model reaches for unprompted.
#: `•` is in the bullet class on `target-dev-plugins`' request and has been
#: seen in NEITHER project's logs: a model writing a prose list reaches for
#: it, and a reader that accepts only the shapes its own corpus happens to
#: contain is calibrated to an accident (the principle that put this
#: project's bold marker into that project's reader, at zero occurrences
#: there).
#: `<loc>` stops at the first ` -- ` (also an em/en dash, since a model
#: asked for `--` in a prose paragraph frequently types one) so a reason
#: never lands in the location.
#: `not_fixed` and `not-fixed` are here because a real dispatch wrote both
#: (see `_COUNTER_RE`): the separator between the two words is the model's
#: choice, not the contract's, and requiring a space made the negative half
#: of a summary block invisible while its positive half still matched.
_ACCOUNT_RE = re.compile(
    r"^\s*[-*•]?\s*\**(?P<outcome>not[\s_-]+fixed|fixed)\**\s*:\s*"
    r"(?P<rest>.+?)\s*$",
    re.IGNORECASE,
)
_REASON_SPLIT_RE = re.compile(r"\s+(?:--|—|–)\s+")

#: A COUNT where a location belongs -- `1`, `1/1`, `3 / 3`. Every dev
#: dispatch measured in this repo's own log that used one wrote it inside a
#: RESULT summary block of its own invention, which no prompt here asks
#: for:
#:
#:     RESULT: PASS          RESULT:
#:     FIXED: 1              - status: PASS
#:     NOT_FIXED: 0          - fixed: 1/1
#:                           - not_fixed: 0/1
#:
#: The habit is not hard to explain -- every other role in this pipeline
#: ends on a RESULT block (a reviewer's `VERDICT:`, the plan half's
#: `=== reasona-plan-dev RESULT ===`), so a model told to "state in one line
#: whether you fixed it" reaches for a structured summary and happens to
#: name its fields after the words the instruction used.
#:
#: Read as accounting lines these are corrosive in both directions at once:
#: the `fixed` counter inflates the numerator while the `not_fixed` counter
#: -- spelled with an underscore, so the old keyword pattern missed it
#: entirely -- vanished. Measured over 31 real dispatches, the two together
#: reported a 0% rejection rate for a pipeline whose whole investigation
#: began at 27%.
_COUNTER_RE = re.compile(r"^\d+(?:\s*/\s*\d+)?$")

#: One account line may name several files. Split on COMMAS only: `/` is a
#: path separator, and the `a.rs / :524` shorthand -- one file, a second
#: location in it -- splits into a file that does not exist. The shorthand
#: therefore keeps only its leading path, which is the file either half
#: meant.
_PATH_SPLIT_RE = re.compile(r"\s*,\s*")

#: A fragment is a path only if it carries a `.` or a `/`. Without this,
#: widening the line match at all turns `fixed: everything looks good` into
#: an accounted finding -- the failure mode opposite to the counters above,
#: and one this parser had until the same exchange surfaced both. Every
#: shape here was observed in one of the two projects' real logs; neither
#: reader accepts only what its OWN corpus happens to contain, because what
#: a model emits varies by project and by run.
_PATHISH_RE = re.compile(r"[./]")

#: A heading dev puts over one disposition's account, alone on its line:
#: `## MUST_FIX`, `MUST_FIX:`, `**ADVISORY**`. Seen in project-d pr-6
#: bugbot c1 and project-e plan 62-1 PR 2; no prompt asks for it.
_SECTION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?\**\s*(?P<name>must[\s_-]*fix|advisory)\s*\**\s*:?\s*\**\s*$",
    re.IGNORECASE,
)

#: The verdict `fix_task()` asks for on a finding carrying a §3.42 note.
_PRIOR_RELATED = re.compile(r"also\s+satisfies\s+prior\s+contract", re.IGNORECASE)
_PRIOR_UNRELATED = re.compile(r"prior\s+contract\s+unrelated", re.IGNORECASE)


@dataclass
class AccountLine:
    outcome: str  # "fixed" | "not_fixed"
    location: str  # as dev wrote it -- `path`, `path:line`, `a.rs, b.rs:94`, ...
    # Every file `location` names, line numbers and symbols stripped. More
    # than one when a single line accounts for several files at once, which
    # `target-dev-plugins` measured at 19 of its own lines; matching on the
    # first alone silently reported the rest unaccounted.
    paths: list[str] = field(default_factory=list)
    reason: str | None = None  # the `-- <why>` half of a `not fixed:` line
    prior_verdict: str | None = None  # "related" | "unrelated" | None
    # "must_fix" | "advisory" when the line sits under dev's own heading
    # for that disposition (`_SECTION_RE`), else None.
    section: str | None = None


@dataclass
class ParsedAccount:
    """`lines` is the account proper; `counters` is what a summary block
    contributed instead (`_COUNTER_RE`).

    Kept apart rather than dropped. A dispatch that wrote only counters did
    not ignore the instruction -- it answered a different question, in
    aggregate, about the same findings -- and that is a different state
    from one that wrote nothing at all. Only the first is a formatting
    habit a sharper instruction can move.
    """

    lines: list[AccountLine]
    counters: int = 0


def _paths(location: str, dispatched: Collection[str] = ()) -> list[str]:
    """Every location `location` names, in order, deduplicated.

    Each comma-separated fragment is cut at its first `:` (a line number)
    and then at its first space (a trailing symbol or parenthetical), and
    kept only if what remains still looks like a path. A fragment naming a
    bare line (`:524`, the `a.rs / :524` shorthand's second half) leaves
    nothing path-shaped and drops out, which is why the shorthand resolves
    to the one file it always meant.

    `dispatched` is the set of `Finding.path` values this dispatch's own
    findings carry (`summarize()` passes them), and it widens the
    path-shaped test by exactly that set -- never further. What is compared
    against it is the same first token every fragment is already cut down
    to, not the whole fragment: a finding about the PR's own description
    renders as `PR description` in the prompt (`path` `PR`, `symbol`
    `description`), so dev's `- fixed: PR description` line cuts to `PR`,
    which is the `path` the dispatch handed out. The symbol plays no part
    in the match, here or for a file path.

    Not every finding names a file, which is why this exists: the fix loop
    now dispatches findings about the PR's own title and body
    (`role_prompt.fix_task()`'s `PR-DESCRIPTION-FIX` block), whose location
    carries neither `.` nor `/`, so exactly the line the prompt asks for
    parsed to nothing and left the finding permanently `unaccounted`.
    Accepting a token this dispatch itself handed out closes that without
    reopening what `_PATHISH_RE` exists to keep out: `fixed: everything
    looks good` cuts to `everything`, which no dispatched finding names, so
    it is still dropped.

    A PR-metadata finding may also be filed under the PR's own URL
    (`final_phase._pr_meta_fix_authorized()`), which renders as
    `https://github.com/o/r/pull/41 description`. Cutting at the first `:`
    before checking `dispatched` lands on the URL's own scheme colon --
    `https` -- which names no dispatched finding and drops out, leaving an
    authorized finding permanently unaccounted. So every dispatched
    location is tried as a literal prefix FIRST, longest first so a short
    one never wins a match a longer, more specific one also fits; only a
    fragment matching none of them falls back to the `:`/space cut above.
    """
    out: list[str] = []
    by_length = sorted(dispatched, key=len, reverse=True)
    for fragment in _PATH_SPLIT_RE.split(location):
        # `**` survives a `**fixed:**` line's own closing emphasis, and a
        # backtick-quoted path is as common as a bare one.
        cleaned = fragment.strip(" \t*`")
        if not cleaned:
            continue
        head = next(
            (d for d in by_length if cleaned == d or cleaned.startswith((d + " ", d + ":"))),
            None,
        )
        if head is None:
            head = cleaned.split(":")[0].split()[0] if cleaned.split(":")[0].split() else ""
        if not head or head in out:
            continue
        if _PATHISH_RE.search(head) or head in dispatched:
            out.append(head)
    return out


def _prior_verdict(text: str) -> str | None:
    if _PRIOR_RELATED.search(text):
        return "related"
    if _PRIOR_UNRELATED.search(text):
        return "unrelated"
    return None


def parse(text: str, dispatched: Collection[str] = ()) -> ParsedAccount:
    """Every account line in a dev dispatch's raw output, in order, with the
    summary-block counters separated out.

    `dispatched`, when given, is this dispatch's own finding locations --
    see `_paths()` for the one thing it changes and the one thing it does
    not.

    Deliberately permissive about the shape around the line (a leading
    bullet, `**fixed:**`, trailing prose) and strict about what follows the
    colon: the instruction asks for a LOCATION there, so a count is not a
    malformed account line, it is a different statement that happens to
    share the keyword. Nothing here tries to reconstruct an account from
    one -- a count cannot say WHICH finding, which is the only thing
    `reconcile()` needs.

    A model that ignored the instruction entirely produces no lines at all,
    which is a measurement, not an error, and is exactly what `reconcile()`
    reports as fully unaccounted.
    """
    lines: list[AccountLine] = []
    counters = 0
    section = None
    for raw in text.splitlines():
        if heading := _SECTION_RE.match(raw):
            section = "advisory" if heading.group("name").lower() == "advisory" else "must_fix"
            continue
        m = _ACCOUNT_RE.match(raw)
        if not m:
            continue
        outcome = "not_fixed" if m.group("outcome").lower().startswith("not") else "fixed"
        parts = _REASON_SPLIT_RE.split(m.group("rest"), maxsplit=1)
        location = parts[0].strip().strip("`")
        tail = parts[1].strip() if len(parts) > 1 else ""
        if not location:
            continue
        if _COUNTER_RE.match(location):
            counters += 1
            continue
        paths = _paths(location, dispatched)
        if not paths:
            # A keyword and a colon over prose ("fixed: everything looks
            # good") is a sentence about the work, not an account of a
            # finding -- and counted as one it inflates the numerator the
            # same way a summary counter did.
            continue
        lines.append(AccountLine(
            outcome=outcome,
            location=location,
            paths=paths,
            reason=tail or None,
            prior_verdict=_prior_verdict(tail),
            section=section,
        ))
    return ParsedAccount(lines=lines, counters=counters)


def _classify_lines(
    lines: list[AccountLine], must_fix: list[Finding], advisory: list[Finding],
) -> dict[str, list[AccountLine]]:
    """Exclusive per-line classification into `"must_fix"`/`"advisory"`/
    `"unclassified"` -- never more than one bucket for the same line.
    Splitting one line across two buckets (an earlier version did)
    pollutes the separation `by_disposition` exists to provide.

    A line naming a path only MUST_FIX carries is `"must_fix"`. A line
    whose path BOTH lists carry is decided by dev's own heading over it
    (`AccountLine.section`), else by the order `fix_task()` asks for --
    the MUST_FIX account first: at each such path, the first N lines are
    `"must_fix"`, N being the MUST_FIX findings there, and the rest
    `"advisory"`. Path alone cannot tell them apart: `PR title` and
    `PR body` both cut to `PR`, and one file carries both kinds. Reading
    every such line as `"must_fix"` (the `target-dev-plugins` port, `102f844`)
    counted project-d's reason-less ADVISORY lines as MUST_FIX
    `reason_missing` in 30 cycles of one plan, and let an ADVISORY line
    account for a MUST_FIX dev never mentioned.

    `"unclassified"` -- a path naming neither -- is `extra_paths`'
    per-line mirror: that field names the PATHS, this bucket carries
    their fixed/not_fixed counts, the same two views `target-dev-plugins`
    keeps of the identical set (its own `unclassified` bucket, this
    project's own `extra_paths`).
    """
    must_fix_paths = {f.path for f in must_fix}
    advisory_paths = {f.path for f in advisory}
    quota = Counter(f.path for f in must_fix)
    buckets: dict[str, list[AccountLine]] = {"must_fix": [], "advisory": [], "unclassified": []}
    for ln in lines:
        shared = [p for p in ln.paths if p in must_fix_paths and p in advisory_paths]
        if any(p in must_fix_paths and p not in advisory_paths for p in ln.paths):
            bucket = "must_fix"
        elif shared:
            bucket = ln.section or ("must_fix" if quota[shared[0]] > 0 else "advisory")
            if bucket == "must_fix":
                quota[shared[0]] -= 1
        elif any(p in advisory_paths for p in ln.paths):
            bucket = "advisory"
        else:
            bucket = "unclassified"
        buckets[bucket].append(ln)
    return buckets


def _bucket(bucket_lines: list[AccountLine], findings: list[Finding], *, require_reason: bool) -> dict:
    """One disposition's own subset of the account -- `reconcile()`'s
    `by_disposition.must_fix`/`by_disposition.advisory`. `bucket_lines`
    is already exclusively classified (`_classify_lines()`) -- a
    MUST_FIX/ADVISORY path collision was already resolved there, never
    split across both buckets here.

    `require_reason` -- only MUST_FIX's `not fixed:` demands a `-- <why>`
    (`fix_task()`'s own accounting instruction); ADVISORY's does not
    (§3.48/§3.51's "closing none of them is never a failure" -- a bare
    `not fixed: <path>` fully satisfies it), so `reason_missing` is
    omitted from the ADVISORY bucket entirely rather than reported as a
    miss against a rule that was never asked of it.
    """
    accounted = {f.key() for f in findings for ln in bucket_lines if _matches(ln, f)}
    result = {
        "fixed": sum(1 for ln in bucket_lines if ln.outcome == "fixed"),
        "not_fixed": sum(1 for ln in bucket_lines if ln.outcome == "not_fixed"),
        "unaccounted": sorted({f.key() for f in findings} - accounted),
    }
    if require_reason:
        result["reason_missing"] = sum(
            1 for ln in bucket_lines if ln.outcome == "not_fixed" and not ln.reason
        )
    return result


def _matches(line: AccountLine, finding: Finding) -> bool:
    """Whether an account line names this finding.

    Matched on PATH alone, not `path:line`. The prompt hands dev
    `path:line`, but the line number it writes back is the one AFTER its
    own edit, which the fix itself has usually moved -- the same reason
    `Finding.key()` excludes line numbers. Two findings in one file
    therefore share every line naming that file; `reconcile()` counts
    accounts, not per-finding verdicts, so that ambiguity costs nothing it
    reports.

    ANY of the line's paths, since one line may account for several files.
    """
    return finding.path in line.paths


def reconcile(parsed: ParsedAccount, findings: list[Finding], advisory: list[Finding] | None = None) -> dict:
    """What dev said about the findings it was given, as a `cycles.jsonl` row.

    `findings` keeps its original name and meaning (MUST_FIX) for every
    existing caller; `advisory` is new (§3.51) and optional -- omitted, this
    function's return shape is byte-identical to before, `by_disposition`
    included, since an empty ADVISORY bucket costs nothing to compute.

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

    **`population`/`by_disposition`, and why the top level is no longer
    MUST_FIX-only.** `fix_task()` used to dispatch only MUST_FIX, so every
    top-level count here answered for a blocking finding and none for an
    advisory one -- while `target-dev-plugins` asked its dev to account for
    both, and the two `rejection_rate`s built the same way from different
    populations were not comparable (§3.48/rationale.md's own "Accounting
    lines" measurement). §3.51 is the negotiated fix, not a unilateral one:
    ADVISORY now gets the same per-item `fixed:`/`not fixed:` demand (never
    `-- <why>`, which stays MUST_FIX-only), and this function's top level
    now spans BOTH (`population: "mixed"` whenever any `advisory` finding
    was passed, `"must_fix"` when none was -- the exact pre-§3.51 shape,
    kept for a caller that never adopts advisory accounting at all).
    `by_disposition.must_fix`/`by_disposition.advisory` (`_bucket()`) are
    the decomposed subsets `target-dev-plugins` already reports under the
    identical name -- the two projects' `by_disposition.must_fix.
    rejection_rate` are the one pair of numbers actually comparable end to
    end, regardless of whether either project's advisory policy ever
    changes again.
    """
    lines = parsed.lines
    advisory = advisory or []
    all_findings = findings + advisory
    accounted = {f.key() for f in all_findings for ln in lines if _matches(ln, f)}
    finding_paths = {f.path for f in all_findings}
    classified = _classify_lines(lines, findings, advisory)
    must_fix_bucket = _bucket(classified["must_fix"], findings, require_reason=True)
    return {
        "population": "mixed" if advisory else "must_fix",
        # Summary-block counts this dispatch wrote where a location
        # belongs. Reported so `unaccounted` can be READ: findings left
        # unaccounted next to a non-zero `counters` is a dispatch that
        # summarized instead of itemizing, which a sharper instruction can
        # move; the same `unaccounted` next to zero is a dispatch that said
        # nothing, which it cannot.
        "counters": parsed.counters,
        "extra_paths": sorted({p for ln in lines for p in ln.paths} - finding_paths),
        "fixed": sum(1 for ln in lines if ln.outcome == "fixed"),
        "not_fixed": sum(1 for ln in lines if ln.outcome == "not_fixed"),
        "not_fixed_reasons": [ln.reason for ln in lines if ln.outcome == "not_fixed" and ln.reason],
        # MUST_FIX only -- see `_bucket()`'s own docstring on why ADVISORY's
        # `not fixed:` is never held to the same `-- <why>` demand.
        "reason_missing": must_fix_bucket["reason_missing"],
        "prior_related": sum(1 for ln in lines if ln.prior_verdict == "related"),
        "prior_unrelated": sum(1 for ln in lines if ln.prior_verdict == "unrelated"),
        "unaccounted": sorted({f.key() for f in all_findings} - accounted),
        "by_disposition": {
            "must_fix": must_fix_bucket,
            "advisory": _bucket(classified["advisory"], advisory, require_reason=False),
            # No `findings` population backs this one (a path naming
            # neither list), so no `unaccounted`/`reason_missing` --
            # `extra_paths` above already names the paths themselves;
            # this is that same set's fixed/not_fixed counts, the two
            # views `target-dev-plugins` keeps of it too.
            "unclassified": {
                "fixed": sum(1 for ln in classified["unclassified"] if ln.outcome == "fixed"),
                "not_fixed": sum(1 for ln in classified["unclassified"] if ln.outcome == "not_fixed"),
            },
        },
    }


def summarize(text: str, findings: list[Finding], advisory: list[Finding] | None = None) -> dict:
    """`reconcile(parse(text), findings, advisory)` -- the one call `pr_cycle` makes.

    The findings are handed to `parse()` as well as to `reconcile()`, for
    their locations alone -- see `_paths()`."""
    dispatched = {f.path for f in findings + (advisory or [])}
    return reconcile(parse(text, dispatched), findings, advisory)


def account_lines(
    raw_output_path: Path, must_fix: list[Finding], advisory: Collection[Finding] = (),
) -> list[AccountLine]:
    """Every line of dev's account, `fixed:` and `not fixed:`, that names a
    MUST_FIX in `must_fix` -- minus the lines `_classify_lines()` gives
    to `advisory`, the ADVISORY items dispatched alongside. Without that,
    an ADVISORY `not fixed: X -- <why>` made a MUST_FIX at X that dev
    never mentioned read as declined.

    `[]` on an unreadable output: a missing account only means the caller
    sees no reason, exactly as before. Takes a raw path rather than a
    dispatch result so this module never has to import `pr_cycle`'s
    `RoleRunResult` -- `pr_cycle` already imports THIS module, and a
    reverse import would be circular."""
    paths = {f.path for f in must_fix}
    try:
        text = raw_output_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    advisory = list(advisory)
    lines = parse(text, paths | {f.path for f in advisory}).lines
    return [ln for ln in _classify_lines(lines, must_fix, advisory)["must_fix"] if paths.intersection(ln.paths)]


def declined_lines(account: list[AccountLine]) -> list[AccountLine]:
    """The `not fixed:` lines of `account` that carry a reason."""
    return [ln for ln in account if ln.outcome == "not_fixed" and ln.reason]


#: Most digits `_lines_named()` reads as a line number. `int()` refuses a
#: string past Python's integer-string limit, and dev's account is free text.
_LINE_DIGITS_MAX = 9


def _lines_named(line: AccountLine, path: str) -> set[int]:
    """The line numbers `line.location` gives `path`: `plan.md:14` names 14,
    `a.md, plan.md:14` names 14 for `plan.md`, a bare `plan.md` names none.
    A number longer than `_LINE_DIGITS_MAX` digits is no line number and
    names nothing: account parsing never raises on malformed output."""
    pattern = rf"(?<![\w./-]){re.escape(path)}:(\d{{1,{_LINE_DIGITS_MAX}}})(?![\w./-])"
    return {int(n) for n in re.findall(pattern, line.location)}


def _names_finding(line: AccountLine, finding: Finding, same_path: list[Finding]) -> bool:
    """Whether `line`, which names `finding.path`, is an account of `finding`
    itself. With one MUST_FIX at the path every line naming it is, whatever
    line number dev wrote back. With several, only a line naming the exact
    `path:line` the finding was sent as, and no other finding at the path
    was sent as: a bare path, or a number the fix may have shifted, could be
    any of them."""
    if len(same_path) == 1:
        return True
    if finding.line is None or sum(f.line == finding.line for f in same_path) != 1:
        return False
    return finding.line in _lines_named(line, finding.path)


def _named_lines(finding: Finding, must_fix: list[Finding], account: list[AccountLine]) -> list[AccountLine]:
    """Every line of `account` that is unambiguously an account OF `finding`
    itself, and no other one in `must_fix` -- shared by `declined_finding()`
    and `settled_finding()`. Dev writes back the line number after its own
    edit, which the fix has usually moved, so `plan.md:14` accounts for a
    finding sent as `plan.md:12` only when it is the one MUST_FIX at
    `plan.md`. Anything else is ambiguous, and an ambiguous account marks
    nothing: a label omitted is a fact not stated, a label wrongly marked
    is a false one."""
    same_path = [f for f in must_fix if f.path == finding.path]
    return [ln for ln in account if finding.path in ln.paths and _names_finding(ln, finding, same_path)]


def declined_finding(finding: Finding, must_fix: list[Finding], account: list[AccountLine]) -> bool:
    """Whether `account` shows dev declined `finding`: a `not fixed:` line
    carrying a reason names it (`_named_lines()`) and no `fixed:` line
    does."""
    named = _named_lines(finding, must_fix, account)
    if any(ln.outcome == "fixed" for ln in named):
        return False
    return any(ln.outcome == "not_fixed" and ln.reason for ln in named)


def settled_finding(finding: Finding, must_fix: list[Finding], account: list[AccountLine]) -> bool:
    """Whether `account` shows dev considers `finding` SETTLED -- declined
    with a reason (`declined_finding()`), OR claimed `fixed:` -- with
    neither claim contradicted by the other kind of line for the same
    finding.

    Broader than `declined_finding()` on purpose: a `fixed: <path> --
    already satisfies prior contract` claim with no new commit reads, to
    the caller's own no-op gate, exactly like a declined one -- dev
    believes nothing further needs doing here either way, and the tree
    the gate re-checks did not move regardless of which word dev used.
    Real incident (project-d plan 01, PR 7, 2026-09-22): dev marked the
    blocking finding `fixed: ... -- also satisfies prior contract` (the
    consolidation had already landed in an earlier cycle's commit) rather
    than `not fixed:`, and `declined_finding()` alone read that as an
    unaccounted finding, never earning the reconfirmation a declined one
    would have. Never trusts the `fixed:` claim itself -- same as
    `declined_finding()`, this only ever feeds a bounded REVIEWER
    reconfirmation (`cycle_gate.evaluate()`'s `all_settled`), never a pass."""
    named = _named_lines(finding, must_fix, account)
    fixed = any(ln.outcome == "fixed" for ln in named)
    declined = any(ln.outcome == "not_fixed" and ln.reason for ln in named)
    return fixed or declined


def all_declined(must_fix: list[Finding], account: list[AccountLine]) -> bool:
    """True when `must_fix` is non-empty and dev declined EVERY finding in
    it, unambiguously and each with a stated reason (`declined_finding()`).
    A single unaccounted, ambiguous, or reason-less finding is enough to
    make this False."""
    return bool(must_fix) and all(declined_finding(f, must_fix, account) for f in must_fix)


def all_settled(must_fix: list[Finding], account: list[AccountLine]) -> bool:
    """True when `must_fix` is non-empty and dev's account settles EVERY
    finding in it (`settled_finding()`) -- declined with a reason, or
    claimed fixed. A single unaccounted or ambiguous finding is enough to
    make this False -- the caller (`cycle_gate.evaluate()`'s `all_settled`)
    only ever earns a bounded reviewer reconfirmation from this, never a
    pass, so it costs nothing to keep this strict."""
    return bool(must_fix) and all(settled_finding(f, must_fix, account) for f in must_fix)
