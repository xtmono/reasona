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


@dataclass
class DevResult:
    result: str  # PASS | FAIL
    changes: str = ""
    conflict: str = "none"
    escalated: str = "none"
    scope: str = "n/a"
    parsed: bool = True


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
    body = _extract_block(text)
    if body is None:
        return ReviewResult(verdict="FAIL", blocking=["result block missing or unparseable"], parsed=False)
    m = re.search(r"^VERDICT:\s*(PASS|FAIL)\s*$", body, re.MULTILINE)
    verdict = m.group(1) if m else "FAIL"
    blocking = _bulleted(body, "BLOCKING")
    non_blocking = _bulleted(body, "NON_BLOCKING")
    if m is None:
        blocking = ["VERDICT line missing or unparseable"] + blocking
    return ReviewResult(verdict=verdict, blocking=blocking, non_blocking=non_blocking, parsed=m is not None)


def _kv(body: str, key: str) -> str | None:
    m = re.search(rf"^{key}:\s*(.*)$", body, re.MULTILINE)
    return m.group(1).strip() if m else None


def parse_dev_result(text: str) -> DevResult:
    body = _extract_block(text)
    if body is None:
        return DevResult(result="FAIL", changes="result block missing or unparseable", parsed=False)
    result = _kv(body, "RESULT") or "FAIL"
    return DevResult(
        result=result if result in ("PASS", "FAIL") else "FAIL",
        changes=_kv(body, "CHANGES") or "",
        conflict=_kv(body, "CONFLICT") or "none",
        escalated=_kv(body, "ESCALATED") or "none",
        scope=_kv(body, "SCOPE") or "n/a",
        parsed=True,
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
    return role_preamble.prefix(Template(template).substitute(
        plan_file=plan_file, repo_root=repo_root, plan_format_block=plan_format_block(),
        cycle=cycle, findings_block=findings_block, scope_clause=scope_clause, result_path=result_path,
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
