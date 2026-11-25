"""Role prompt builders + RESULT-block parsers -- port of plan-ralf's
`reference/roles.md`.

The prompt TEXT itself lives in `reference/prompts/<profile>/*.md`
(default profile `default-plan` -- see `prompt_profile.py`'s own docstring for
why), resolved per-project/global/packaged through `prompt_profile.py` (the
same convention reasona uses for its own dev/review/bugbot prompts)
rather than as Python string literals here -- this module's job is filling
in `string.Template` placeholders (`$plan_file`, `$plan_format_block`, ...)
and parsing the RESULT block back, never authoring prose.

Every prompt embeds the plan-format invariants fence (SINGLE AUTHORITY: the
fence in `reference/plan-format.md` is the one place those rules are
written; `plan_format_block()` extracts it rather than restating it here)
and an explicit instruction to write the RESULT block to a file this
module then reads back.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from importlib import resources
from pathlib import Path
from string import Template

from reasona import role_preamble
from reasona.plan import finding_key, prompt_profile

_ROLE_INVARIANTS_FENCE = re.compile(
    r"<!-- BEGIN ROLE-INVARIANTS -->\n(.*?)\n<!-- END ROLE-INVARIANTS -->",
    re.DOTALL,
)


def plan_format_block() -> str:
    """Extract the `<!-- BEGIN/END ROLE-INVARIANTS -->` fence from the
    packaged `reference/plan-format.md`. Raises if the fence is missing --
    a silently empty block would turn every reviewer into a format-blind
    critic (roles.md's own words), so this must fail loudly, not degrade.
    """
    text = resources.files("reasona.plan.reference").joinpath("plan-format.md").read_text(encoding="utf-8")
    m = _ROLE_INVARIANTS_FENCE.search(text)
    if not m:
        raise RuntimeError("reference/plan-format.md: ROLE-INVARIANTS fence not found")
    return m.group(1)


class RoleStatus(str, Enum):
    """Verification-execution status for a dispatched role, named to match
    `reasona.finding_adapter.RoleStatus` -- worker.md calls the "no
    verdict came back" state INCONCLUSIVE, and the two halves of this
    project should name it the same way rather than each inventing their
    own spelling for the same failure (docs/plans/01-1-model-spec-parser.md
    PR 6).

    A missing or unparseable RESULT block is the absence of a verdict, never
    a verdict of its own -- `ReviewResult.role_status`/`DevResult.role_status`
    derive this from `.parsed` so a caller branches on the STATUS, not on
    whether `.verdict`/`.result` happens to hold a leftover "FAIL" default.
    """

    COMPLETE = "COMPLETE"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass
class Finding:
    ref: str | None
    desc: str
    fix: str = ""
    reviewer: int | None = None
    key: str | None = None
    scope: str | None = None  # `finding_key.make_key()`'s own scope for `.key` -- never re-derived from the string
    tag: str | None = None  # "ESCALATE" | "REGRESSION" | "ADVISORY" | None

    def line(self) -> str:
        prefix = f"[reviewer {self.reviewer}] " if self.reviewer is not None else ""
        tag = f"{self.tag}: " if self.tag else ""
        ref = f"{self.ref} — " if self.ref else ""
        fix = f" — {self.fix}" if self.fix else ""
        # `[sig: ...]`, not `[key: ...]` -- this is the orchestrator's own
        # matcher, and `dev` copies it verbatim into an escalated entry's
        # `[sig: ...]` tag. Rendering it under the NAME's tag would invite
        # exactly the mis-copy the two-tag split exists to prevent.
        #
        # Stamped, never a bare key -- `finding_key.unstamp_key()` is the
        # only reader that accepts this frame, and it rejects a bare value
        # the same way it rejects a foreign one, so a key `dev` copies
        # verbatim always round-trips.
        sig = f"  [sig: {finding_key.stamp_key(self.key)}]" if self.key else ""
        return f"- {prefix}{tag}{ref}{self.desc}{fix}{sig}"


@dataclass
class ReviewResult:
    verdict: str  # PASS | FAIL
    blocking: list[str] = field(default_factory=list)
    non_blocking: list[str] = field(default_factory=list)
    parsed: bool = True

    @property
    def role_status(self) -> RoleStatus:
        return RoleStatus.COMPLETE if self.parsed else RoleStatus.INCONCLUSIVE


@dataclass
class DevResult:
    result: str  # PASS | FAIL
    changes: str = ""
    conflict: str = "none"
    escalated: str = "none"
    scope: str = "n/a"
    non_blocking_closed: str = "none"
    parsed: bool = True
    # Never parsed from the model's own RESULT block -- `orchestrate.py`'s
    # `dev_fix()`/`consolidate()` set this after the fact, from
    # `open_decisions.strip_self_decided()`, when dev wrote `decided:` onto
    # an Open-decisions entry itself this turn. Deciding is the operator's
    # step; the plan file already had the decision reverted by the time
    # this reaches a caller, and this field is only the record of it.
    self_decided_reverted: tuple[str, ...] = ()
    # Also never parsed from the RESULT block -- `orchestrate.dev_fix()` sets
    # this from a plain before/after comparison of the plan file's own text.
    # `run()`'s own no-progress guard reads it: a fix cycle that leaves the
    # plan text byte-for-byte where it found it cannot have addressed
    # anything a human has not already decided, so dispatching another one
    # over the same BLOCKING would only repeat it.
    plan_unchanged: bool = False

    @property
    def role_status(self) -> RoleStatus:
        return RoleStatus.COMPLETE if self.parsed else RoleStatus.INCONCLUSIVE


_RESULT_BLOCK = re.compile(r"===\s*(?P<name>\S[^=]*?)\s*RESULT\s*===\n(?P<body>.*?)\n===\s*END\s*===", re.DOTALL)


def _extract_block(text: str) -> str | None:
    m = _RESULT_BLOCK.search(text)
    return m.group("body") if m else None


def _bulleted(body: str, heading: str) -> list[str]:
    """Lines under `<heading>:` up to the next ALLCAPS `<word>:` heading."""
    lines = body.splitlines()
    out: list[str] = []
    capturing = False
    for ln in lines:
        stripped = ln.strip()
        if re.match(rf"^{heading}:\s*$", stripped):
            capturing = True
            continue
        if capturing and re.match(r"^[A-Z_]+:\s*", stripped):
            break
        if capturing and stripped.startswith("-"):
            out.append(stripped[1:].strip())
    return out


def parse_review_result(text: str) -> ReviewResult:
    """A missing or unparseable RESULT block is a dispatch failure, not a
    verdict -- worker.md:105's rule ("not a finding") means neither this
    case nor a present block with no readable VERDICT line may synthesize a
    `blocking` entry. `blocking=[]` here keeps that closed at its head:
    `parsed=False` (and the `role_status` it derives) is what tells the
    caller a dispatch produced nothing to act on, never a made-up finding
    string that `make_key()`/the escalation drop could turn into a plan-file
    `## Open decisions (human)` entry for a human to puzzle over.
    """
    body = _extract_block(text)
    if body is None:
        return ReviewResult(verdict="FAIL", parsed=False)
    m = re.search(r"^VERDICT:\s*(PASS|FAIL)\s*$", body, re.MULTILINE)
    verdict = m.group(1) if m else "FAIL"
    blocking = _bulleted(body, "BLOCKING")
    non_blocking = _bulleted(body, "NON_BLOCKING")
    return ReviewResult(verdict=verdict, blocking=blocking, non_blocking=non_blocking, parsed=m is not None)


def _kv(body: str, key: str) -> str | None:
    m = re.search(rf"^{key}:\s*(.*)$", body, re.MULTILINE)
    return m.group(1).strip() if m else None


def parse_dev_result(text: str) -> DevResult:
    """`parsed` keys off the `RESULT:` line, exactly as
    `parse_review_result()` keys off its `VERDICT:` line -- a block that
    exists but carries no readable `RESULT:` (bolded `**RESULT: PASS**`,
    the line dropped altogether) is the ABSENCE of a verdict, never a
    RESULT FAIL. Both are what `_parsed_ok()` retries on and what
    `_require_conclusive_dev()` aborts on, so leaving the dev half at an
    unconditional `parsed=True` would re-open on this side the very
    early-return the review side already closed: one attempt instead of
    three, then an abort blaming the dev for a fix it did apply.
    """
    body = _extract_block(text)
    if body is None:
        return DevResult(result="FAIL", parsed=False)
    result = _kv(body, "RESULT")
    readable = result in ("PASS", "FAIL")
    return DevResult(
        result=result if readable else "FAIL",
        changes=_kv(body, "CHANGES") or "",
        conflict=_kv(body, "CONFLICT") or "none",
        escalated=_kv(body, "ESCALATED") or "none",
        scope=_kv(body, "SCOPE") or "n/a",
        # report-only (never `role_status`/`readable`) -- an older prompt
        # profile, or a dev that simply never writes the line, defaults to
        # "none" the same way an absent CONFLICT/ESCALATED does, and never
        # blocks parsing.
        non_blocking_closed=_kv(body, "NON_BLOCKING_CLOSED") or "none",
        parsed=readable,
    )


@dataclass
class ReformatResult:
    dev: DevResult
    baseline: int | None = None
    files: list[str] = field(default_factory=list)


def parse_reformat_result(text: str) -> ReformatResult:
    """`make-prd`'s RESULT block: the dev fields `parse_dev_result()` reads,
    plus `BASELINE:` -- how many PRs the source has, by the dev's own count
    -- and `FILES:`, what it wrote. An unreadable `BASELINE:` is `None`,
    never 0: a count nobody gave cannot be checked against."""
    body = _extract_block(text) or ""
    count = re.match(r"\d+", _kv(body, "BASELINE") or "")
    files = [f.strip() for f in (_kv(body, "FILES") or "").split(",") if f.strip()]
    return ReformatResult(dev=parse_dev_result(text), baseline=int(count.group()) if count else None, files=files)


def _confirm_regression_block(*, workdir: str | Path, profile: str, prior: ReviewResult | None, dev_changes: str | None) -> str:
    template = prompt_profile.resolve("confirm_regression", workdir=workdir, profile=profile)
    prior_findings = "\n".join(prior.blocking) if prior and prior.blocking else "(none — you PASSed last cycle)"
    return Template(template).substitute(prior_findings=prior_findings, dev_changes=dev_changes or "(no CHANGES reported)")


def _final_confirm_regression_block(*, workdir: str | Path, profile: str, prior: ReviewResult | None, dev_changes: str | None) -> str:
    template = prompt_profile.resolve("final_confirm_regression", workdir=workdir, profile=profile)
    prior_findings = "\n".join(prior.blocking) if prior and prior.blocking else "(none)"
    return Template(template).substitute(prior_findings=prior_findings, dev_changes=dev_changes or "(no CHANGES reported)")


def _operator_decided(keys: Sequence[str]) -> str:
    """`keys` as review.md/final_review.md's `$operator_decided` names them."""
    return ", ".join(f"`{k}`" for k in keys) or "none"


def _advisories_block(advisories: Sequence[str]) -> str:
    """The format gate's advisories (`check_plan`), legal as written -- the
    candidates consolidate and the plan reviewers judge in one pass, and
    the same list a dev fix gets tagged ADVISORY."""
    if not advisories:
        return ""
    items = "\n".join(f"- {a}" for a in advisories)
    return f"\nThe format gate flagged these shapes. Each is legal as written; judge each by the rules above:\n{items}\n"


def review_prompt(
    *, plan_file: str, repo_root: str, cycle: int, result_path: str, workdir: str | Path,
    profile: str = prompt_profile.DEFAULT_PROFILE, prior: ReviewResult | None = None, dev_changes: str | None = None,
    operator_decided: Sequence[str] = (), advisories: Sequence[str] = (),
) -> str:
    template = prompt_profile.resolve("review", workdir=workdir, profile=profile)
    confirm_block = ""
    if cycle >= 1:
        confirm_block = _confirm_regression_block(workdir=workdir, profile=profile, prior=prior, dev_changes=dev_changes)
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(),
        cycle=cycle, result_path=result_path, confirm_regression_block=confirm_block,
        operator_decided=_operator_decided(operator_decided), advisories_block=_advisories_block(advisories),
    ), "review", role_preamble.Output.FILE)


def consolidate_prompt(
    *, plan_file: str, repo_root: str, result_path: str, workdir: str | Path,
    profile: str = prompt_profile.DEFAULT_PROFILE, advisories: Sequence[str] = (),
) -> str:
    template = prompt_profile.resolve("consolidate", workdir=workdir, profile=profile)
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(), result_path=result_path,
        advisories_block=_advisories_block(advisories),
    ), "doc", role_preamble.Output.FILE)


def reformat_prompt(
    *, source_file: str, repo_root: str, staging_dir: str, out_dir: str, result_path: str,
    workdir: str | Path, scope: str | None = None, violations: list[str] | None = None,
    profile: str = prompt_profile.DEFAULT_PROFILE,
) -> str:
    template = prompt_profile.resolve(prompt_profile.REFORMAT_ROLE, workdir=workdir, profile=profile)
    scope_clause = f"\nReformat only this slice of the source: {scope}. BASELINE counts the PRs in that slice." if scope else ""
    violations_block = ""
    if violations:
        items = "\n".join(f"- {v}" for v in violations)
        violations_block = (
            f"\nYour previous pass left files in {staging_dir} that failed these checks. Fix them there, "
            f"in place, and write the RESULT block again:\n{items}\n"
        )
    return role_preamble.prefix(Template(template).substitute(
        source_file=source_file, repo_root=repo_root, staging_dir=staging_dir, out_dir=out_dir,
        scope_clause=scope_clause, plan_format_block=plan_format_block(),
        violations_block=violations_block, result_path=result_path,
    ), "doc", role_preamble.Output.FILE)


def dev_fix_prompt(
    *, plan_file: str, repo_root: str, cycle: int, blocking: list[Finding], result_path: str,
    workdir: str | Path, profile: str = prompt_profile.DEFAULT_PROFILE, from_final_review: bool = False,
    non_blocking: list[str] | None = None,
) -> str:
    template = prompt_profile.resolve("dev_fix", workdir=workdir, profile=profile)
    findings_block = "\n".join(f.line() for f in blocking) if blocking else "(none)"
    scope_clause = ""
    if from_final_review:
        scope_clause = (
            "\nThis cycle's BLOCKING list came from the FINAL REVIEW, not a per-cycle reviewer -- "
            "report the SCOPE field above as mechanical or substantive per the rule stated earlier "
            "in this prompt, not \"n/a\"."
        )
    non_blocking_block = ""
    if non_blocking:
        items = "\n".join(f"- {item}" for item in non_blocking)
        non_blocking_block = (
            "\nThis cycle's reviewers also raised these NON_BLOCKING items -- close as many as fit at "
            "the same low risk as the BLOCKING findings above, in this same pass. Closing none of them "
            f"is never a failure and never gates RESULT:\n{items}\n"
        )
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(),
        cycle=cycle, findings_block=findings_block, scope_clause=scope_clause, result_path=result_path,
        non_blocking_block=non_blocking_block,
    ), "doc", role_preamble.Output.FILE)


def final_review_prompt(
    *, plan_file: str, repo_root: str, pass_number: int, result_path: str, workdir: str | Path,
    profile: str = prompt_profile.DEFAULT_PROFILE, prior: ReviewResult | None = None, dev_changes: str | None = None,
    operator_decided: Sequence[str] = (), advisories: Sequence[str] = (),
) -> str:
    template = prompt_profile.resolve("final_review", workdir=workdir, profile=profile)
    confirm_block = ""
    if pass_number >= 2:
        confirm_block = _final_confirm_regression_block(workdir=workdir, profile=profile, prior=prior, dev_changes=dev_changes)
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(),
        pass_number=pass_number, result_path=result_path, confirm_regression_block=confirm_block,
        operator_decided=_operator_decided(operator_decided), advisories_block=_advisories_block(advisories),
    ), "review", role_preamble.Output.FILE)
