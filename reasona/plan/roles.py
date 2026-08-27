"""Role prompt builders + RESULT-block parsers -- port of plan-ralf's
`reference/roles.md`.

The prompt TEXT itself lives in `reference/prompts/<profile>/*.md`
(default profile `rust-plan` -- see `prompt_profile.py`'s own docstring for
why), resolved per-project/global/packaged through `prompt_profile.py` (the
same convention reasona uses for its own dev/review/bugbot prompts)
rather than as Python string literals here -- this module's job is filling
in `string.Template` placeholders (`$plan_file`, `$plan_format_block`, ...)
and parsing the RESULT block back, never authoring prose.

Every prompt embeds the plan-format invariants fence (SINGLE AUTHORITY: the
fence in `reference/plan-format.md` is the one place those rules are
written; `plan_format_block()` extracts it rather than restating it here)
and an explicit instruction to write the RESULT block to a file this
module then reads back -- see `legacy_dispatch.py`'s docstring for why
(no CLI session to `--resume`, so the artifact file is the only reliable
handoff).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from importlib import resources
from pathlib import Path
from string import Template

from reasona import role_preamble
from reasona.plan import prompt_profile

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
    tag: str | None = None  # "ESCALATE" | "REGRESSION" | "ADVISORY" | None

    def line(self) -> str:
        prefix = f"[reviewer {self.reviewer}] " if self.reviewer is not None else ""
        tag = f"{self.tag}: " if self.tag else ""
        ref = f"{self.ref} — " if self.ref else ""
        fix = f" — {self.fix}" if self.fix else ""
        key = f"  [key: {self.key}]" if self.key else ""
        return f"- {prefix}{tag}{ref}{self.desc}{fix}{key}"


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


def _confirm_regression_block(*, workdir: str | Path, profile: str, prior: ReviewResult | None, dev_changes: str | None) -> str:
    template = prompt_profile.resolve("confirm_regression", workdir=workdir, profile=profile)
    prior_findings = "\n".join(prior.blocking) if prior and prior.blocking else "(none — you PASSed last cycle)"
    return Template(template).substitute(prior_findings=prior_findings, dev_changes=dev_changes or "(no CHANGES reported)")


def _final_confirm_regression_block(*, workdir: str | Path, profile: str, prior: ReviewResult | None, dev_changes: str | None) -> str:
    template = prompt_profile.resolve("final_confirm_regression", workdir=workdir, profile=profile)
    prior_findings = "\n".join(prior.blocking) if prior and prior.blocking else "(none)"
    return Template(template).substitute(prior_findings=prior_findings, dev_changes=dev_changes or "(no CHANGES reported)")


def review_prompt(
    *, plan_file: str, repo_root: str, cycle: int, result_path: str, workdir: str | Path,
    profile: str = prompt_profile.DEFAULT_PROFILE, prior: ReviewResult | None = None, dev_changes: str | None = None,
) -> str:
    template = prompt_profile.resolve("review", workdir=workdir, profile=profile)
    confirm_block = ""
    if cycle >= 1:
        confirm_block = _confirm_regression_block(workdir=workdir, profile=profile, prior=prior, dev_changes=dev_changes)
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(),
        cycle=cycle, result_path=result_path, confirm_regression_block=confirm_block,
    ), "review")


def consolidate_prompt(*, plan_file: str, repo_root: str, result_path: str, workdir: str | Path, profile: str = prompt_profile.DEFAULT_PROFILE) -> str:
    template = prompt_profile.resolve("consolidate", workdir=workdir, profile=profile)
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(), result_path=result_path,
    ), "doc")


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
    ), "doc")


def final_review_prompt(
    *, plan_file: str, repo_root: str, pass_number: int, result_path: str, workdir: str | Path,
    profile: str = prompt_profile.DEFAULT_PROFILE, prior: ReviewResult | None = None, dev_changes: str | None = None,
) -> str:
    template = prompt_profile.resolve("final_review", workdir=workdir, profile=profile)
    confirm_block = ""
    if pass_number >= 2:
        confirm_block = _final_confirm_regression_block(workdir=workdir, profile=profile, prior=prior, dev_changes=dev_changes)
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(),
        pass_number=pass_number, result_path=result_path, confirm_regression_block=confirm_block,
    ), "review")
