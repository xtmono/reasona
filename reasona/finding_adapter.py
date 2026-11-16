"""Deterministic text-contract adapter for reviewer output.

Parses the reviewer text contract (dev-ralf-renewal §3.4 / §4):

    MUST_FIX:
    - [CRITICAL] src/session.rs:142 rotate_token
      || contract: the previous refresh token must be rejected after rotation
      || scenario: two requests refresh successfully with the same token
      || fix: include the previous-token state in the atomic update condition

    ADVISORY:
    - [MEDIUM] src/util.rs:88 parse_ttl
      || note: boundary handling is missing

    VERDICT: PASS|FAIL

Rules this module enforces (not the reviewer's prompt -- the parser is the
source of truth regardless of what the model actually wrote):

- Section membership (MUST_FIX / ADVISORY) is the only authoritative
  disposition. The bracketed [SEVERITY] tag is a label, never a gate input.
- The trailing ``VERDICT:`` line is a parsing anchor only. A mismatch between
  VERDICT and section membership is recorded, never trusted.
- ``line`` is evidence, never identity. The finding key excludes it so a fix
  that shifts line numbers does not spuriously read as a new finding.
- OCR's JSON (``{status, comments[], failed[]}``) normalizes directly into
  the same canonical shape -- no separate LLM adapter, no re-prompting.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field, replace
from enum import Enum


class Disposition(str, Enum):
    MUST_FIX = "MUST_FIX"
    ADVISORY = "ADVISORY"


class DispositionBasis(str, Enum):
    """How `disposition` above was decided -- never a gate input, purely
    provenance for dev and for post-hoc measurement (`cycles_log.py`'s own
    `disposition_basis` counts, docs/ARCHITECTURE.md §3.49).

    `JUDGED` -- a reviewer that read the surrounding code read the finding
    and decided which section/JSON array to place it in
    (`parse_text_contract()`/`parse_kv_contract()`, both authoritative on
    SECTION membership, never on the severity tag alone).

    `SEVERITY_MAPPED` -- disposition was read straight off a fixed
    severity->disposition table with no independent judgment of whether
    THIS finding is actually blocking (`parse_ocr_result()`'s own
    `_OCR_SEVERITY_TO_DISPOSITION`, currently the only caller). Distinct
    from `severity` itself: a `SEVERITY_MAPPED` finding still carries a
    real severity value, just no reasoning step that looked at it and
    decided blocking-or-not for this specific instance.
    """

    JUDGED = "judged"
    SEVERITY_MAPPED = "severity_mapped"


class Severity(str, Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class RoleStatus(str, Enum):
    """Verification-execution status. Never a code finding (dev-ralf-renewal §6).

    `SESSION_LOST` -- the dispatch produced no usable result AND a
    post-failure probe (`reasona.agent.dispatch.probe_and_drop_session()`)
    confirmed the resumed conversation is gone, never derived from the
    dispatch's own exit code or text (docs/plans/09-session-liveness.md
    PR 3). Distinct from `ERROR` (a provider genuinely unavailable) and
    from `INCONCLUSIVE` (verification simply did not run this time): a
    lost conversation is an environment fault this project can recover
    from by resuming with a fresh session, which is neither of the other
    two responses.
    """

    COMPLETE = "COMPLETE"
    INCONCLUSIVE = "INCONCLUSIVE"
    ERROR = "ERROR"
    SESSION_LOST = "SESSION_LOST"


# OCR's existing severity mapping is reused verbatim -- it already coincides
# with the four-tier scheme (dev-ralf-renewal-claude.md §3.4).
_OCR_SEVERITY_TO_DISPOSITION = {
    "critical": (Disposition.MUST_FIX, Severity.CRITICAL),
    "high": (Disposition.MUST_FIX, Severity.HIGH),
    "medium": (Disposition.ADVISORY, Severity.MEDIUM),
    "low": (Disposition.ADVISORY, Severity.LOW),
}


@dataclass
class Finding:
    disposition: Disposition
    severity: Severity | None
    path: str
    line: int | None
    symbol: str | None
    contract: str | None = None
    scenario: str | None = None
    fix: str | None = None
    note: str | None = None
    raw: str = ""
    contract_incomplete: bool = False
    disposition_basis: DispositionBasis = DispositionBasis.JUDGED

    def key(self) -> str:
        """Stable identity: path + symbol + normalized description.

        Line numbers are excluded on purpose -- a fix commit shifts them,
        and doing otherwise makes recurrence detection spuriously blind
        (dev-ralf-renewal §5 / dev-ralf-renewal-claude.md §3.5).
        """
        desc = self.contract or self.note or ""
        norm = re.sub(r"\s+", " ", desc.strip().lower())
        parts = [self.path, self.symbol or "", norm]
        return hashlib.sha256("||".join(parts).encode("utf-8")).hexdigest()[:16]

    def location(self) -> str:
        """`path::symbol` only -- dev-ralf `finding_merge.py`'s convergence
        grouping key, deliberately narrower than `key()`. Two independent
        reviewers describing the SAME real defect in different words share
        a location but not a `key()` (which folds the description text in);
        grouping by `key()` for convergence -- as an earlier version of
        `convergent_keys()` below did -- makes cross_reviewer_convergence
        require near-verbatim wording agreement, which independent models
        essentially never produce, so the trigger almost never fires."""
        return f"{self.path}::{self.symbol or ''}"

    def is_evidence_complete(self) -> bool:
        if self.disposition is not Disposition.MUST_FIX:
            return True
        return bool(self.contract and self.scenario and self.fix)

    def to_dict(self) -> dict:
        """JSON roundtrip -- `reasona.ledger` checkpoints `pending_confirm`
        (the MUST_FIX list a bounded recheck confirms) between cycles.
        `disposition`/`severity` are `str`-subclassed enums, so `json.dumps`
        already serializes them as their plain string value; `from_dict`
        re-wraps that string back into the enum so `is disposition.MUST_FIX`
        identity checks elsewhere keep working after a resume."""
        d = asdict(self)
        d["disposition"] = self.disposition.value
        d["severity"] = self.severity.value if self.severity is not None else None
        d["disposition_basis"] = self.disposition_basis.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Finding":
        d = dict(d)
        d["disposition"] = Disposition(d["disposition"])
        d["severity"] = Severity(d["severity"]) if d.get("severity") is not None else None
        # A ledger written before this field existed has no key at all --
        # `JUDGED` (every finding's meaning before `SEVERITY_MAPPED` was
        # introduced) is the correct backfill, not a KeyError.
        d["disposition_basis"] = DispositionBasis(d["disposition_basis"]) if d.get("disposition_basis") else DispositionBasis.JUDGED
        return cls(**d)


#: Why an answer with no block is not a verdict, for the dispatch's
#: `error_detail` and for the abort reason once the retries run out.
MISSING_BLOCK_CAUSE = (
    "the role's output holds no MUST_FIX/ADVISORY section and no VERDICT line -- "
    "a turn cut short, or an answer that is not a review"
)


class VerdictMismatch(str, Enum):
    """How a role's own `VERDICT` line disagreed with its sections.

    Section membership is authoritative and stays so (dev-ralf-renewal-
    claude.md §3.4) -- this records what the role CLAIMED alongside it,
    because the two directions of the disagreement call for opposite
    responses and a single boolean could not tell them apart.

    `UNSUBSTANTIATED_FAIL` is the one that changes a gate. The role says
    it rejected the code and then lists nothing to fix, and its output
    cannot distinguish "found something and failed to write it into the
    section" from "the VERDICT line is simply wrong". The first is a lost
    MUST_FIX -- a pass on code the reviewer rejected, the direction this
    module must never fail in. So it reads as `INCONCLUSIVE`: verification
    did not produce a readable result, re-dispatch the SAME role, and
    abort on the existing budget rather than dispatching a fix against
    nothing.

    `UNDECLARED_FINDINGS` is the reverse and changes nothing: findings the
    role listed are real work whatever its VERDICT claimed, so the gate
    stays `FIX_REQUIRED` and they go to dev. Re-reviewing would discard
    them.
    """

    NONE = "none"
    UNSUBSTANTIATED_FAIL = "unsubstantiated_fail"   # VERDICT: FAIL, no MUST_FIX listed
    UNDECLARED_FINDINGS = "undeclared_findings"     # VERDICT: PASS, MUST_FIX listed


@dataclass
class ReviewResult:
    role_status: RoleStatus
    findings: list[Finding] = field(default_factory=list)
    verdict_tail: str | None = None  # parsing anchor only, never authoritative
    mismatch: VerdictMismatch = VerdictMismatch.NONE
    schema_version: int = 2
    #: The text held no section and no VERDICT line (`_BLOCK_MARK_RE`). On a
    #: `COMPLETE` result it is the parser's observation, and says nothing of
    #: a role that owes no review -- dev answers a fix in its own words. On
    #: an `INCONCLUSIVE` one it is why: `pr_cycle._hold_missing_block()`.
    missing_block: bool = False

    @property
    def must_fix(self) -> list[Finding]:
        return [f for f in self.findings if f.disposition is Disposition.MUST_FIX]

    @property
    def advisory(self) -> list[Finding]:
        return [f for f in self.findings if f.disposition is Disposition.ADVISORY]

    def gate(self) -> str:
        """Deterministic gate -- dev-ralf-renewal-claude.md §3.2.

        The model never declares this. It is computed, always, from the
        parsed section membership.
        """
        if self.role_status is RoleStatus.INCONCLUSIVE:
            return "INCONCLUSIVE"
        if self.role_status is RoleStatus.ERROR:
            return "ERROR"
        if self.role_status is RoleStatus.SESSION_LOST:
            return "SESSION_LOST"
        if self.must_fix:
            return "FIX_REQUIRED"
        # Checked only once the sections are known to be empty: with
        # findings present the two directions agree, or the role's own
        # VERDICT is the wrong one and the findings still stand.
        if self.mismatch is VerdictMismatch.UNSUBSTANTIATED_FAIL:
            return "INCONCLUSIVE"
        if self.advisory:
            return "PASS_WITH_NOTES"
        return "PASS"


# One disposition heading, alone on its line, in every shape a live run wrote:
# `MUST_FIX:`, `## MUST_FIX`, `**MUST_FIX:**`, `__ADVISORY__`, `Must fix`.
# Each shape once went unread: `## MUST_FIX` dropped every item under it and
# the role reported PASS (findings sitting in its output); `**MUST_FIX:**`
# (project-e plan 66 PR 11) read as an unsubstantiated FAIL and blocked the unit.
_SECTION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?[*_]*\s*(?P<name>must[\s_-]*fix|advisory)\s*[*_]*\s*:?\s*[*_]*\s*$",
    re.IGNORECASE,
)


# A line that opens a block, whether or not `section_heading()` reads a
# heading there: `MUST_FIX: 없음` on one line (project-e plan 63 pr-15) is a role
# answering its sections. A name in the middle of a line is not one -- "the
# cycle 5 report (VERDICT: PASS) still stands" is a note about a review.
_BLOCK_MARK_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?[*_]*\s*(?:must[\s_-]*fix|advisory|blocking|non_blocking)\s*[*_]*\s*(?::|$)",
    re.IGNORECASE | re.MULTILINE,
)


def section_heading(line: str) -> Disposition | None:
    """The disposition `line` opens as a section heading, else None.

    Shared by the reviewer's findings (`parse_text_contract()`) and dev's
    fix account (`fix_account.parse()`): one heading grammar for both.
    """
    m = _SECTION_RE.match(line)
    if not m:
        return None
    return Disposition.ADVISORY if m.group("name").lower() == "advisory" else Disposition.MUST_FIX


# Tolerances here are not politeness -- each one was a finding LOST in a live
# run, and a lost MUST_FIX makes the review gate report PASS on output that
# found a CRITICAL. Observed in one real reviewer response, both at once:
#
#   - [CRITICAL] src/store.py [delete]
#   - [LOW] src/store.py — No dedicated test file present. ...
#
# The first writes the symbol in brackets, because the prompt's own notation
# spells the optional field as `[symbol]` and a model can reasonably
# reproduce that literally. The second separates its description with an em
# dash instead of the ASCII `--` the prompt shows. Neither line matched, both
# findings vanished, and the cycle recorded `gate=PASS mf=0` for a review
# that had correctly identified missing code. Only the acceptance gate caught
# it.
#
# The rule this settles: where a model's rendering is a reasonable reading of
# the prompt, the PARSER accommodates it. A contract whose failure mode is a
# silent false PASS cannot also be strict about punctuation.
_NOTE_DASH = r"(?:--|—|–)"
_ITEM_RE = re.compile(
    r"^-\s*\[(?P<severity>CRITICAL|HIGH|MEDIUM|LOW)\]\s*"
    r"(?P<path>\S+?)(?::(?P<line>\d+))?"
    # symbol, bare or bracketed
    r"(?:\s+\[?(?P<symbol>[A-Za-z_][\w:]*)\]?)?"
    + rf"(?:\s*{_NOTE_DASH}\s*(?P<inline_note>.+?))?" +
    r"\s*$"
)

# The catch-all. Anything that opens with a severity tag inside a
# MUST_FIX/ADVISORY section IS a finding, whatever else the model did with
# the rest of the line.
#
# Widening `_ITEM_RE` one rendering at a time does not converge: one live run
# produced `[delete]`, `[keys function]` (a bracketed symbol WITH a space),
# `(no test file)`, `:9-10` (a line RANGE), and an em dash -- and each miss
# was silent, so a MUST_FIX became "no findings" and the gate reported PASS.
# For a gate whose failure mode is a false PASS, "I could not parse this" must
# never render as "there was nothing here".
#
# So the strict shape is tried first (it extracts path/line/symbol properly),
# and anything else that still looks like an item becomes a finding carrying
# the raw remainder, flagged `contract_incomplete`. Section membership decides
# disposition exactly as before, so an unparsed line in MUST_FIX still blocks.
_LOOSE_ITEM_RE = re.compile(
    r"^-\s*\[(?P<severity>CRITICAL|HIGH|MEDIUM|LOW)\]\s*(?P<rest>\S.*?)\s*$"
)

_EVIDENCE_RE = re.compile(r"^\s*\|\|\s*(?P<key>contract|scenario|fix|note):\s*(?P<val>.+)$")
_VERDICT_RE = re.compile(r"^VERDICT:\s*(PASS|FAIL)\s*$", re.MULTILINE)


def _verdict_mismatch(verdict_tail: str | None, section_says_fail: bool) -> VerdictMismatch:
    """Classify the role's own VERDICT against what its sections carry.

    `None` is no claim, not agreement -- a role that wrote no VERDICT line
    has nothing to disagree with, and must not be re-reviewed for staying
    silent.
    """
    if verdict_tail is None:
        return VerdictMismatch.NONE
    if verdict_tail == "FAIL" and not section_says_fail:
        return VerdictMismatch.UNSUBSTANTIATED_FAIL
    if verdict_tail != "FAIL" and section_says_fail:
        return VerdictMismatch.UNDECLARED_FINDINGS
    return VerdictMismatch.NONE


def parse_text_contract(text: str) -> ReviewResult:
    """Parse the ``||``-delimited text contract (dev-ralf-renewal-claude.md §3.4).

    Never uses a secondary LLM to extract structure -- deterministic only.
    A v1 fallback (bare ``BLOCKING``/``NON_BLOCKING`` + trailing ``VERDICT``,
    no evidence fields) is accepted and mapped onto MUST_FIX/ADVISORY with
    ``contract_incomplete=True`` on every MUST_FIX item, since v1 output
    carries no evidence fields to parse.
    """
    lines = text.splitlines()
    findings: list[Finding] = []
    current_disposition: Disposition | None = None
    current: Finding | None = None

    def _flush() -> None:
        if current is not None:
            findings.append(current)

    for raw_line in lines:
        if (heading := section_heading(raw_line)) is not None:
            _flush()
            current = None
            current_disposition = heading
            continue
        # v1 fallback headings
        if raw_line.strip() in ("## BLOCKING", "BLOCKING:"):
            _flush()
            current = None
            current_disposition = Disposition.MUST_FIX
            continue
        if raw_line.strip() in ("## NON_BLOCKING", "NON_BLOCKING:"):
            _flush()
            current = None
            current_disposition = Disposition.ADVISORY
            continue

        item = _ITEM_RE.match(raw_line)
        if item and current_disposition is not None:
            _flush()
            current = Finding(
                disposition=current_disposition,
                severity=Severity(item.group("severity")),
                path=item.group("path"),
                line=int(item.group("line")) if item.group("line") else None,
                symbol=item.group("symbol"),
                # An inline `-- description` seeds `note`; a later
                # `|| note:` line overwrites it, so the explicit evidence
                # field still wins over the shorthand.
                note=item.group("inline_note"),
                raw=raw_line,
            )
            continue

        loose = _LOOSE_ITEM_RE.match(raw_line)
        if loose and current_disposition is not None:
            _flush()
            rest = loose.group("rest")
            # First whitespace token is the best available path guess; the
            # whole remainder is kept as the note so nothing is thrown away.
            current = Finding(
                disposition=current_disposition,
                severity=Severity(loose.group("severity")),
                path=rest.split()[0],
                line=None,
                symbol=None,
                note=rest,
                raw=raw_line,
                contract_incomplete=True,
            )
            continue

        ev = _EVIDENCE_RE.match(raw_line)
        if ev and current is not None:
            key, val = ev.group("key"), ev.group("val").strip()
            setattr(current, key, val)
            current.raw += "\n" + raw_line
            continue

    _flush()

    for f in findings:
        if f.disposition is Disposition.MUST_FIX and not f.is_evidence_complete():
            f.contract_incomplete = True

    verdict_match = _VERDICT_RE.search(text)
    verdict_tail = verdict_match.group(1) if verdict_match else None

    # Section membership is authoritative; a VERDICT that disagrees is logged,
    # never trusted (dev-ralf-renewal-claude.md §3.4).
    section_says_fail = any(f.disposition is Disposition.MUST_FIX for f in findings)
    mismatch = _verdict_mismatch(verdict_tail, section_says_fail)

    return ReviewResult(
        role_status=RoleStatus.COMPLETE,
        findings=findings,
        verdict_tail=verdict_tail,
        mismatch=mismatch,
        missing_block=verdict_tail is None and not _BLOCK_MARK_RE.search(text),
    )


_KV_BLOCKING_RE = re.compile(r"^BLOCKING_JSON=(.*)$", re.MULTILINE)
_KV_NON_BLOCKING_RE = re.compile(r"^NON_BLOCKING_JSON=(.*)$", re.MULTILINE)


def parse_kv_contract(text: str) -> ReviewResult:
    """Parse an external skill's own KV wire shape (worker.md -> *Role I/O*:
    dev-ralf's ``finding_adapter.py --input kv`` mode) -- the
    ``=== <skill> RESULT ===`` ... ``=== END ===`` block that external
    review skills (``ext-bugbot``/``ext-review``) emit:

        === ext-bugbot RESULT ===
        VERDICT: PASS|FAIL
        COUNT_BLOCKING=<n>
        ...
        BLOCKING_JSON=<single-line JSON array>
        NON_BLOCKING_JSON=<single-line JSON array>
        === END ===

    Same "section membership is authoritative, VERDICT is a parsing anchor
    only" rule as :func:`parse_text_contract` -- MUST_FIX/ADVISORY
    membership comes from BLOCKING_JSON/NON_BLOCKING_JSON, never from
    VERDICT. Each JSON element is
    ``{file, line, severity, title, description, additional_locations}``;
    this wire shape carries no contract/scenario/fix breakdown, so every
    MUST_FIX finding is marked ``contract_incomplete`` the same way a v1
    text-contract fallback finding is.

    A block missing BOTH ``BLOCKING_JSON`` and ``NON_BLOCKING_JSON`` is a
    parse failure, not "zero findings" -- worker.md -> *RESULT parsing*:
    "Missing block: ext-bugbot/ext-review -> cycle FAIL". Returned as
    ``role_status=ERROR`` so the caller retries the dispatch rather than
    silently recording a clean pass.
    """
    blocking_match = _KV_BLOCKING_RE.search(text)
    non_blocking_match = _KV_NON_BLOCKING_RE.search(text)
    if blocking_match is None and non_blocking_match is None:
        return ReviewResult(role_status=RoleStatus.ERROR, findings=[])

    def _elements(match: re.Match[str] | None) -> list[dict] | None:
        """This block's findings, or `None` when it is PRESENT but cannot
        be read as a list of objects.

        The distinction is the whole point. `[]` means the reviewer found
        nothing; `None` means nobody knows what it found. Both used to
        return `[]`, so a block whose JSON was truncated -- which is what
        an agent produces whenever its dispatch is killed or it hits a
        token limit -- reached `gate()` as a clean PASS. That is this
        module's own stated failure ("a lost MUST_FIX makes the review
        gate report PASS on output that found a CRITICAL"), silently
        rather than by a crash.

        A missing block stays `[]`: absence is handled above, where BOTH
        missing is `ERROR`, and one reviewer omitting a section it had
        nothing to put in is ordinary.
        """
        if match is None:
            return []
        try:
            data = json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            return None
        if not isinstance(data, list):
            return None
        # The container was checked here before; its ENTRIES were not, so
        # `[null]` or `["text"]` raised on the `.get()` below -- the same
        # gap `parse_ocr_result()` had one field over. A sparse but
        # well-formed `{}` is NOT this case: it is degraded on purpose and
        # gets `contract_incomplete` further down.
        if not all(isinstance(elem, dict) for elem in data):
            return None
        return data

    findings: list[Finding] = []
    for disposition, match in (
        (Disposition.MUST_FIX, blocking_match),
        (Disposition.ADVISORY, non_blocking_match),
    ):
        elements = _elements(match)
        if elements is None:
            return ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])
        for elem in elements:
            severity_raw = str(elem.get("severity", "")).upper()
            severity = Severity(severity_raw) if severity_raw in Severity.__members__ else None
            findings.append(
                Finding(
                    disposition=disposition,
                    severity=severity,
                    path=elem.get("file", ""),
                    line=elem.get("line"),
                    symbol=None,
                    contract=elem.get("description") or elem.get("title"),
                    note=elem.get("title"),
                    raw=json.dumps(elem),
                )
            )

    for f in findings:
        if f.disposition is Disposition.MUST_FIX and not f.is_evidence_complete():
            f.contract_incomplete = True

    verdict_match = _VERDICT_RE.search(text)
    verdict_tail = verdict_match.group(1) if verdict_match else None
    section_says_fail = any(f.disposition is Disposition.MUST_FIX for f in findings)
    mismatch = _verdict_mismatch(verdict_tail, section_says_fail)

    return ReviewResult(
        role_status=RoleStatus.COMPLETE,
        findings=findings,
        verdict_tail=verdict_tail,
        mismatch=mismatch,
    )


def parse_ocr_result(payload: dict) -> ReviewResult:
    """Normalize OCR's JSON (``{status, comments[], failed[]}``) directly.

    worker.md -> *`ocr` reviewers*: any non-empty ``failed[]`` is a
    verification failure (INCONCLUSIVE), never a synthetic finding -- this
    was the actual bug in the pre-renewal contract (dev-ralf-renewal-claude.md
    §1.3).

    Only ``failed[]`` gates INCONCLUSIVE -- the top-level ``status`` string
    is NOT checked against a fixed value like ``"success"``. ocr has been
    observed returning ``"complete"`` on a clean run with an empty
    ``failed[]``; gating on an exact ``status`` string would misclassify
    that as INCONCLUSIVE and discard real findings (2026-08-27, cross-
    checked against dev-ralf's ``finding_adapter.py`` hitting the same
    class of bug).
    """
    failed = payload.get("failed") or []
    if failed:
        return ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])

    # `or []`, never `get(key, [])`: the default substitutes only when the
    # KEY IS ABSENT, and ocr sends `"comments": null` on some clean runs.
    # That `None` reached the loop as an iterable and raised, killing plan
    # 54-2's whole run mid-review. Every collection read from this payload
    # takes the `or []` form for that reason, `failed` above included.
    comments = payload.get("comments") or []
    if not isinstance(comments, list):
        return ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])

    findings: list[Finding] = []
    for c in comments:
        # A comment this function cannot map is INCONCLUSIVE for the whole
        # result, never a skipped entry. Skipping would DISCARD a real
        # finding and let the defect it names through review -- the one
        # direction this module must not fail in (see the `status` note
        # above, which exists for the same reason). INCONCLUSIVE costs a
        # bounded re-dispatch and nothing else.
        mapped = _OCR_SEVERITY_TO_DISPOSITION.get(c.get("severity")) if isinstance(c, dict) else None
        if mapped is None or not c.get("path"):
            return ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])
        disposition, severity = mapped
        findings.append(
            Finding(
                disposition=disposition,
                severity=severity,
                path=c["path"],
                line=c.get("start_line"),
                symbol=None,
                note=c.get("content"),
                raw=str(c),
                disposition_basis=DispositionBasis.SEVERITY_MAPPED,
            )
        )
    return ReviewResult(role_status=RoleStatus.COMPLETE, findings=findings)


def prior_location_context(
    current: list[Finding], prior: list[Finding],
) -> dict[str, dict]:
    """For each current MUST_FIX sitting where the PREVIOUS cycle also
    flagged one, that cycle's contract text -- keyed by `Finding.key()`, for
    the fix prompt to attach to the matching finding's block.

    **Context for a prompt, never an input to the gate.** The measurement
    is what settles that (§3.42): over this repo's own 102 consecutive
    cycle pairs, `location()` matches 39 times where `key()` matches twice
    -- but reading the 39 rather than counting them, only about half are
    the same defect recurring. The rest are a genuinely NEW defect at a
    location that was already busy (one unit's cycle 1 flagged a sentinel
    constant and its cycle 2 flagged the same function's once-only
    recording rule -- same symbol, unrelated contracts). Excluding
    locations carrying more than one finding still leaves 23 false matches
    in 78 pairs. Fed to `RecurrenceTracker`, that error rate would spend
    the two-escalation budget of units that were converging normally and
    fail them; attached to a prompt, the same error costs one paragraph
    the dev reads and dismisses.

    `match` separates a real symbol hit from a file-level one: an empty
    `symbol` makes `location()` the whole FILE, which collides far more
    readily. This repo's own 39 matches were all symbol-level, but 15 of
    its 208 MUST_FIX findings carry no symbol at all, so the weaker form
    is reachable -- and it is the COMMON case in `target-dev-plugins`'
    corpus, which is why both projects pass the distinction through rather
    than flattening it.
    """
    by_location: dict[str, list[Finding]] = {}
    for f in prior:
        by_location.setdefault(f.location(), []).append(f)

    out: dict[str, dict] = {}
    for f in current:
        hits = by_location.get(f.location())
        if not hits:
            continue
        out[f.key()] = {
            "location": f.location(),
            "match": "symbol" if f.symbol else "file",
            "prior_contracts": [h.contract or h.note or "" for h in hits],
        }
    return out


def convergent_keys(*results: ReviewResult) -> set[str]:
    """worker.md's `cross_reviewer_convergence` signal: the set of MUST_FIX
    keys flagged by >=2 of the given results in the SAME cycle -- >=2
    INDEPENDENTLY dispatched reviewers agreeing on the same `path::symbol`
    LOCATION, cross-model agreement rather than one model's own
    self-assessment. Meant for the review stage's `resolved["review_all"]`
    fan-out (>=2 reviewers); with exactly one reviewer this is always
    empty, which is correct -- there is no second reviewer to agree with.
    `cycle_gate.RecurrenceTracker.decide(key, converged=...)` is the
    consumer: a key found here earns the SAME one-time escalation
    `observed_recurrence` (surviving a prior fix) earns, just triggered by
    cross-reviewer agreement instead of cross-cycle recurrence.

    Grouping is by `Finding.location()` (path+symbol), matching dev-ralf's
    own `finding_merge.merge_findings()` exactly -- NOT by `Finding.key()`
    (which also folds in the description text). Two independent reviewers
    describing one real defect in their own words share a location, not a
    `key()`; grouping by `key()` would demand near-verbatim wording
    agreement between models that essentially never produce it, leaving
    this trigger dead in practice. The returned set is still `key()`
    values (the actual finding identities `RecurrenceTracker` tracks) --
    only the GROUPING criterion is the location.
    """
    location_reviewers: dict[str, set[int]] = {}
    keys_at_location: dict[str, set[str]] = {}
    for reviewer_idx, r in enumerate(results):
        seen_locations: set[str] = set()  # a reviewer's own dup findings count once
        for f in r.must_fix:
            loc = f.location()
            if loc not in seen_locations:
                location_reviewers.setdefault(loc, set()).add(reviewer_idx)
                seen_locations.add(loc)
            keys_at_location.setdefault(loc, set()).add(f.key())
    convergent_locations = {loc for loc, ids in location_reviewers.items() if len(ids) >= 2}
    out: set[str] = set()
    for loc in convergent_locations:
        out |= keys_at_location[loc]
    return out


def merge(*results: ReviewResult) -> ReviewResult:
    """Merge across reviewers.

    Any MUST_FIX from ANY reviewer blocks -- equivalent to the former framework's
    ``review --pipeline`` ``strategy: all`` aggregator (verified against
    installed 3.15.1 source: ``core/quality/review_pipeline/verdict.py``).
    This function exists for the case where the pipeline's own aggregator
    cannot be used (e.g. merging OCR's JSON output with a text-contract
    reviewer's output ahead of a single ``strategy: all`` stage).
    """
    inconclusive = [r for r in results if r.role_status is RoleStatus.INCONCLUSIVE]
    if inconclusive:
        # The reason has to outlive the merge, as `mismatch` does below:
        # the abort it may end in names it (`cycle_gate.evaluate()`).
        return ReviewResult(
            role_status=RoleStatus.INCONCLUSIVE, findings=[],
            missing_block=any(r.missing_block for r in inconclusive),
        )
    if any(r.role_status is RoleStatus.ERROR for r in results):
        return ReviewResult(role_status=RoleStatus.ERROR, findings=[])
    # Checked LAST -- a retry re-dispatches the WHOLE reviewer set
    # (`_dispatch_reviewer_set()`), so a batch holding one lost conversation
    # and one genuinely unavailable provider must still take the hard abort
    # rather than re-dispatch the blocked role, and a batch holding a lost
    # conversation and an inconclusive reviewer must retry the whole set
    # (billed to `inconclusive_attempts`) rather than the narrower session
    # allowance.
    if any(r.role_status is RoleStatus.SESSION_LOST for r in results):
        return ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])

    seen: dict[str, Finding] = {}
    for r in results:
        for f in r.findings:
            seen.setdefault(f.key(), f)

    return ReviewResult(
        role_status=RoleStatus.COMPLETE,
        findings=list(seen.values()),
        # `verdict_tail` is per-role and does not survive a merge, so the
        # JUDGEMENT has to: one scanner's unsubstantiated FAIL would
        # otherwise vanish into a clean merged pass.
        mismatch=next(
            (r.mismatch for r in results if r.mismatch is not VerdictMismatch.NONE),
            VerdictMismatch.NONE,
        ),
    )


#: Where a finding about a PR's own title or body is filed -- there is no
#: repository file for such a finding to name, so it is filed under this
#: word instead (or under the PR's own URL, once one exists -- see
#: `same_pr_url()`). Shared by `final_phase.py`'s final-audit gate (a PR
#: already exists there) and `pr_cycle.py`'s review/scan (before the PR
#: exists, or while a re-reviewed unit's PR stays open).
PR_META_PATH = "pr"
PR_META_SUBJECTS = frozenset({"title", "body", "description"})

#: An item line's location and what follows it, severity tag removed --
#: `pr_meta_subject()`'s fallback for a finding whose `symbol` field came
#: back empty (a location styled `PR body` parses `path="PR"` with no
#: bracketed/bare symbol token after it).
_PR_META_ITEM_REST_RE = re.compile(r"^\s*-\s*\[\w+\]\s*(?P<rest>.*)")


def same_pr_url(location: str, pr_url: str) -> bool:
    """Whether `location` is `pr_url` itself, allowing only a trailing
    slash and letter case -- GitHub's owner and repository names are
    case-insensitive. Always `False` when `pr_url` is empty (no PR
    resolvable, or none exists yet)."""
    def _norm(url: str) -> str:
        return url.strip().rstrip("/").casefold()

    return bool(pr_url) and _norm(location) == _norm(pr_url)


def pr_meta_subject(f: Finding) -> str:
    """The parsed symbol, else the word after the location on the item line."""
    if f.symbol:
        return f.symbol
    m = _PR_META_ITEM_REST_RE.match(f.raw or "")
    words = m.group("rest").split() if m else []
    return words[1] if len(words) > 1 else ""


def _filed_under_pr(f: Finding, pr_url: str) -> bool:
    """Whether `f`'s location is the PR itself -- `PR_META_PATH` or this
    PR's own URL -- whatever subject follows it."""
    path = f.path.strip()
    return path.casefold() == PR_META_PATH or same_pr_url(path, pr_url)


def pr_meta_fix_authorized(findings: list[Finding], *, pr_url: str) -> bool:
    """Whether `findings` contains one filed under the PR-metadata location
    `PR_META_PATH` -- or this PR's own URL, `pr_url`, compared by
    `same_pr_url()` -- with a `title`, `body` or `description` subject.
    `pr_url=""` (no PR yet) leaves only `PR_META_PATH` reachable, which is
    exactly the shape a finding about a not-yet-existing PR is filed
    under.

    A subject followed by a section of the body (`PR body Changes`) does
    not fit the strict item shape, so it arrives with no symbol; its
    subject then reads as the word right after the location
    (`pr_meta_subject()`'s fallback)."""
    for f in findings:
        if not _filed_under_pr(f, pr_url):
            continue
        if pr_meta_subject(f).casefold() in PR_META_SUBJECTS:
            return True
    return False


def demote_pr_meta_findings(result: ReviewResult, *, pr_url: str) -> tuple[ReviewResult, list[Finding]]:
    """`result`, with every MUST_FIX filed under the PR itself (`pr`, or
    `pr_url`) reclassified ADVISORY, and the list of findings this demoted.

    `pr_cycle.run_pr_cycle()`'s review and scan stages dispatch dev with no
    way to edit a PR: before the PR exists (`ship_plan.py` creates it
    afterward) there is no text to fix, and once it is open -- a unit
    re-reviewed after its diff or contract changed -- the body is still out
    of dev's reach mid-cycle. A finding there made the fix a no-op, and the
    unit blocked on it (project-c plan 017 PR 7: `<url> Test`, a section
    of the open PR's body). The body IS written and checked by
    `gh_pr.build_pr_body()` and `final_phase.py`'s own final-audit gate,
    which can edit it, so demoting here drops no real check.

    The location alone decides, not the subject after it: a repository
    file has no `pr` or PR-URL path, while reviewers name the body's own
    sections (`Test`, `Changes`) as the subject. `pr_meta_fix_authorized()`
    stays strict on purpose -- it licenses a write to the PR."""
    demoted = [
        f for f in result.findings
        if f.disposition is Disposition.MUST_FIX and _filed_under_pr(f, pr_url)
    ]
    if not demoted:
        return result, []
    demoted_keys = {f.key() for f in demoted}
    findings = [
        replace(f, disposition=Disposition.ADVISORY) if f.key() in demoted_keys else f
        for f in result.findings
    ]
    return replace(result, findings=findings), demoted


def _requests_forbidden_command(f: Finding, *, forbidden_command: str) -> bool:
    """Whether `f`'s own instructed `fix` -- the concrete corrective action,
    never `contract`/`scenario`, which may only NAME the command in passing
    -- asks dev to run `forbidden_command` verbatim, as a whole word rather
    than a bare substring (`forbidden_command="ci"` must not fire on
    `cicd.sh`)."""
    pattern = r"(?<!\w)" + re.escape(forbidden_command.strip()) + r"(?!\w)"
    return bool(re.search(pattern, f.fix or "", re.IGNORECASE))


def demote_forbidden_ci_findings(
    result: ReviewResult, *, forbidden_command: str | None,
) -> tuple[ReviewResult, list[Finding]]:
    """`result`, with every MUST_FIX whose own `fix` instructs dev to run
    `forbidden_command` reclassified ADVISORY, and the list this demoted.

    Measured on `target-repo` plan 61 PR 11: `final_phase.py`'s
    final-audit review repeated a MUST_FIX demanding `make ci` (the
    project's `ci.full`) across three straight cycles, while dev's own
    dispatch prompt forbids running anything but `ci.fast` ("[CI gate]:
    make ci-fast. Do not run a project-wide build/test yourself before
    committing"). Dev declined it every time on exactly that ground
    (`fix_account`'s `not fixed: ... -- CI gate forbids it`), and the
    follow-up audit prompt's own soft nudge -- "if [dev's] reason holds,
    do not report it again" -- did not hold across three independent
    dispatches of the same reviewer model.

    `forbidden_command` is the caller's own resolved `ci.full` string
    (`config_file.resolve_ci_command("full", ...)`), never a guessed
    English phrase like "project-wide build" -- the same shape
    `demote_pr_meta_findings()` uses a STRUCTURAL field for (`path ==
    "PR"`) rather than free text, here the literal command name the
    project itself configured. `None`/blank (no `ci.full` configured, so
    nothing is forbidden mid-cycle) is a no-op.

    Dropping no real check: the PR's own GitHub Actions CI runs `ci.full`
    on every push regardless of what this stage's review demands
    (`gh_review.py`'s CI-watch path already covers a real failure there),
    so demoting here only removes a duplicate, locally-forbidden demand
    for something a different path already verifies."""
    if not forbidden_command:
        return result, []
    demoted = [
        f for f in result.findings
        if f.disposition is Disposition.MUST_FIX and _requests_forbidden_command(f, forbidden_command=forbidden_command)
    ]
    if not demoted:
        return result, []
    demoted_keys = {f.key() for f in demoted}
    findings = [
        replace(f, disposition=Disposition.ADVISORY) if f.key() in demoted_keys else f
        for f in result.findings
    ]
    return replace(result, findings=findings), demoted


# The literal markers an external-skill KV block always carries. Presence of
# either is what makes output KV -- nothing is inferred from role names.
_KV_MARKER_RE = re.compile(r"^(?:BLOCKING_JSON=|NON_BLOCKING_JSON=|=== .+ RESULT ===)", re.MULTILINE)


def parse_role_output(text: str) -> ReviewResult:
    """Parse a role's raw output, choosing the contract by what it IS.

    **Why detection rather than a per-role table.** `pr_cycle` used to pick
    the parser from the role name (`bugbot`/`compliance` -> KV, everything
    else -> text), which encodes an assumption that is false the moment a
    profile changes: the wire shape is a property of the PROMPT, not the
    role. dev-ralf's Rust-monorepo profile delegates bugbot to an external
    skill that emits the KV block; this project's own `rust-dev` profile
    asks for the same `||` text contract as review. Both are legitimate, and
    the role is `bugbot` either way.

    Live consequence of getting this wrong: the `rust-dev` profile's bugbot
    and compliance prompts produced perfectly well-formed text contracts, the
    KV parser found no `BLOCKING_JSON=`, correctly reported that as
    `role_status=ERROR` ("missing block -> cycle FAIL"), and the whole scan
    stage aborted on output that had nothing wrong with it.

    Detection is exact: a KV block always carries a literal
    `BLOCKING_JSON=` / `NON_BLOCKING_JSON=` line or a `=== <skill> RESULT ===`
    header. Absent those, the output is the text contract. Nothing is
    guessed from shape or content, so a malformed KV block still fails as a
    malformed KV block rather than being silently re-read as prose.
    """
    if _KV_MARKER_RE.search(text):
        return parse_kv_contract(text)
    return parse_text_contract(text)
