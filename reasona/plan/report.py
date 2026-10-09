"""SKILL.md "Report" -- rendered at final PASS / a hard blocker / max-cycles.

Reads `check_plan.check()`'s `dag` field for the PR execution order rather
than recomputing waves here (SKILL.md: "A graph traversal has an exact
answer, and deriving it by reading the manifest is where an off-by-one
wave slips in unnoticed"), and counts escalation overflow from the
escalated entries still undecided against `state.total_blocking_raised` --
ALL BLOCKING raised across the whole run -- never the entry count. A
well-authored plan can legitimately carry several genuine open decisions
with zero escalations (plan-ralf's own `reference/rationale.md`, measured:
a clean run had 6 open decisions, 0 escalations); counting raw entries, or
dividing by them instead of the run's actual BLOCKING volume, would tell
that plan it "needs re-work" when it does not.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from reasona import open_decisions
from reasona.plan.check_plan import check
from reasona.plan.orchestrate import RunPaths, RunResult

_OD_HEADING = re.compile(r"^##\s+Open decisions\s*\(human\)\s*$", re.I)
_OD_ENTRY = re.compile(r"^-\s+\S")
_KEY_TAG = re.compile(r"\[key:\s*([^\]]+)\]")
# Anchored to a line of its own (indentation required, an optional `-`
# bullet marker, then the tag) -- the same shape `check_plan._ESCALATED` and
# `open_decisions._DECIDED_LINE` use, so an entry that merely QUOTES
# `escalated:` in its prose (this plan's own `[key: legacy-signature-keys]`
# entry does) is not classified as an escalation by this SECOND reader
# either.
_ESCALATED = re.compile(r"^\s+(?:-\s+)?escalated:\s*(.*)$", re.I | re.M)
_DECIDED = re.compile(r"\bdecided:\s*(.*)$", re.I | re.M)
_OPTIONS_LINE = re.compile(r"^\s*-\s*Options?:\s*(.*)$", re.I)
_DEFAULT_LINE = re.compile(r"^\s*-\s*Default(?:\s+if\s+unresolved)?:\s*(.*)$", re.I)
#: A digit run right after `PR` -- never a bare `\S+`, which also matches a
#: Korean particle or trailing punctuation glued onto a real PR number in
#: running Korean prose (`PR 27)과`, `PR 을`; 61-dev's report). `\b` after
#: the digits keeps `PR 23-24` from being read as PR `23-24` rather than 23.
_PR_MENTION = re.compile(r"\bPR\s*(\d+)\b")

_ESCALATION_RANK = {"recurred": 0, "oscillat": 0, "conflict": 1, "code-depth": 2, "boundary": 2}


def _escalation_rank(text: str) -> int:
    low = text.lower()
    for needle, rank in _ESCALATION_RANK.items():
        if needle in low:
            return rank
    return 3


def _open_decision_entries(plan_text: str) -> list[dict]:
    lines = plan_text.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if _OD_HEADING.match(ln.strip()):
            start = i + 1
            break
    if start is None:
        return []
    end = len(lines)
    for j in range(start, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for ln in lines[start:end]:
        if _OD_ENTRY.match(ln):
            if cur is not None:
                blocks.append(cur)
            cur = [ln]
        elif cur is not None and (not ln.strip() or ln.startswith(("  ", "\t"))):
            cur.append(ln)
        elif cur is not None:
            blocks.append(cur)
            cur = None
    if cur is not None:
        blocks.append(cur)

    entries = []
    for blk in blocks:
        text = "\n".join(blk)
        decision = _KEY_TAG.sub("", blk[0].strip().lstrip("- ").strip()).strip()
        m = _ESCALATED.search(text)
        km = _KEY_TAG.search(text)
        dm = _DECIDED.search(text)
        options = next((mm.group(1).strip() for ln in blk[1:] if (mm := _OPTIONS_LINE.match(ln))), None)
        default = next((mm.group(1).strip() for ln in blk[1:] if (mm := _DEFAULT_LINE.match(ln))), None)
        entries.append(
            {
                "text": decision,
                "body": text,
                "escalated": bool(m),
                "escalation_reason": m.group(1).strip() if m else "",
                "key": km.group(1).strip() if km else None,
                "reach": sorted({p for p in _PR_MENTION.findall(text)}, key=int),
                "options": options,
                "default": default,
                "decided": dm.group(1).strip() if dm else None,
            }
        )
    return entries


def _diff_stat(draft_orig: Path, plan_file: Path) -> str:
    proc = subprocess.run(
        ["git", "diff", "--no-index", "--stat", str(draft_orig), str(plan_file)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    out = proc.stdout.strip()
    if out:
        return out.splitlines()[-1].strip()
    return "no diff-stat available"


def _rerun_command(result: RunResult, paths: RunPaths) -> str:
    """The `re-run: ...` line `render()` prints, reassembled from the flags
    this run actually resolved.

    `--max-cycles` appears only when the operator PINNED one. A run that
    tracked `dev-limits.plan_cycles` live has `max_cycles is None`, and
    echoing the value it happened to end on would hand the operator a
    command that pins the resumed run to it -- turning the one INCOMPLETE
    outcome where raising the cap is the obvious next move into the one
    that silently stops tracking it.

    The command name has to track `reasona.cli`'s own subparser, not
    this module's history: it said `reasona-plan run` until the merge into
    reasona (docs/ARCHITECTURE.md Appendix A) made `reasona
    make-plan` the only installed spelling, and it kept printing the dead
    one afterwards because no test compared it against the CLI. It is
    spelled out literally rather than reconstructed from the parser --
    argparse exposes no "the flag string that produced this value" -- so
    `tests/plan/test_report.py::test_the_rerun_hint_names_a_subcommand_the_
    cli_actually_has` asserts the pieces against `cli.build_parser()`.

    Names `paths.operator_plan_file`, never `paths.plan_file` -- on
    INCOMPLETE/ABORT with a kept run worktree, `plan_file` is the copy
    INSIDE it (docs/plans/01-3-make-plan-worktree.md PR 2). Printing that
    path would have the operator re-run `make-plan` against the worktree
    copy itself: `paths_for()` would then resolve `repo_root` to the
    worktree, `operator_plan_file == plan_file`, and a later `CONVERGED`'s
    `shutil.copy()` in `_finish_converged()` would raise `SameFileError` --
    copying a file onto itself -- rather than ever landing the result back
    on the operator's own document.
    """
    flags = []
    if result.dev_flag:
        flags.append(f"--dev {result.dev_flag}")
    for r in result.review_flags or []:
        flags.append(f"--review {r}")
    if result.final_audit_flag:
        flags.append(f"--final-audit {result.final_audit_flag}")
    if result.max_cycles is not None:
        flags.append(f"--max-cycles {result.max_cycles}")
    flag_str = (" " + " ".join(flags)) if flags else ""
    return f"reasona make-plan {paths.operator_plan_file} --workdir <workdir>{flag_str}"


def render(result: RunResult, *, dag_wave_job: int = 1) -> str:
    lines: list[str] = []
    paths = result.paths

    st = None
    if paths is not None and paths.state_path.is_file():
        from reasona.plan import state as state_mod

        st = state_mod.load(paths.state_path)

    outcome = {
        "CONVERGED": "CONVERGED",
        "INCOMPLETE": "INCOMPLETE: max cycles",
        "ABORT": f"ABORT: {result.reason}",
        "BLOCKED": f"BLOCKED: {result.reason}",
    }[result.outcome]
    if st and st.reviewers_configured and st.reviewers_answered < st.reviewers_configured:
        # PR 6: a CONVERGED (or INCOMPLETE/ABORT) outcome reached on fewer
        # reviewers than configured must never render identically to one
        # reached on the full set -- the outcome line itself carries the
        # mark, not just a separate WARNING line that scrolls away from it.
        outcome += f" (reduced reviewer set: {st.reviewers_answered}/{st.reviewers_configured})"
    lines.append(f"outcome: {outcome}")
    lines.append(f"total cycles: {result.cycles}")
    if result.final_verdict:
        lines.append(f"final-review verdict: {result.final_verdict}")
    for w in result.warnings:
        lines.append(f"WARNING: {w}")

    if paths is None:
        return "\n".join(lines)

    if st and st.reviewer_prior:
        verdicts = ", ".join(
            f"reviewer {i}: {p['verdict']}" if p else f"reviewer {i}: (not yet run)"
            for i, p in enumerate(st.reviewer_prior)
        )
        lines.append(f"per-reviewer final verdicts: {verdicts}")

    rep = check(str(paths.plan_file), paths.repo_root) if paths.plan_file.is_file() else {}
    if "pr_count" in rep:
        lines.append(f"plan: {paths.plan_file}  PR count: {rep['pr_count']}  index_family: {rep.get('index_family')}")
    if paths.draft_orig.is_file():
        lines.append(f"diff vs draft: {_diff_stat(paths.draft_orig, paths.plan_file)}")
    if result.decision_audit:
        lines.append(result.decision_audit.render())
    if st and st.consolidate_changes:
        lines.append(f"consolidation: {st.consolidate_changes}")

    dag = rep.get("dag") or {}
    waves = dag.get("waves") or []
    if waves:
        from reasona.plan.parse_plan import parse as _parse

        parsed = _parse(str(paths.plan_file))
        pr_title = {u["pr_index"]: u.get("pr_title", "") for u in parsed.get("pr_units", [])}
        lines.append("PR execution order (parallel waves):")
        for k, wave in enumerate(waves):
            names = ", ".join(f'PR {i} "{pr_title.get(i, "")}"' for i in wave)
            lines.append(f"  Wave {k} (parallel, up to {dag_wave_job} at once): {names}")

    for a in rep.get("advisories", []):
        lines.append(f"advisory: {a}")

    plan_text = paths.plan_file.read_text(encoding="utf-8") if paths.plan_file.is_file() else ""
    entries = _open_decision_entries(plan_text)
    # Only what is still open ranks or counts: a decided entry asks nothing
    # more of anyone (the 57-dev report's "13 items ESCALATED" counted them).
    open_entries = [e for e in entries if not e["decided"]]
    escalated = [e for e in open_entries if e["escalated"]]
    non_escalated = [e for e in open_entries if not e["escalated"]]
    escalated.sort(key=lambda e: _escalation_rank(e["escalation_reason"]))
    non_escalated.sort(key=lambda e: -len(e["reach"]))
    ranked = escalated + non_escalated
    if ranked:
        lines.append("Human decisions, ranked by importance:")
        for n, e in enumerate(ranked, 1):
            tag = f" [escalated: {e['escalation_reason']}]" if e["escalated"] and e["escalation_reason"] else (" [escalated]" if e["escalated"] else "")
            reach = f" (reach: {', '.join('PR ' + p for p in e['reach'])} -- gates this many PRs)" if e["reach"] else ""
            lines.append(f"  [{n}] {e['text']}{tag}{reach}")
            if e["options"]:
                lines.append(f"      options: {e['options']}")
            if e["default"]:
                lines.append(f"      default if unresolved: {e['default']}")
            lines.append(
                "      NOT decided -- reasona refuses to start while this entry lacks an explicit "
                "`decided: <choice>` tag, even when the choice would equal the printed default"
            )
    decided = [e for e in entries if e["decided"]]
    if decided:
        lines.append("Already decided:")
        lines += [f"  - {e['text']} -- decided: {e['decided']}" for e in decided]
    moot = open_decisions.moot_entries(plan_text)
    if moot:
        # dev may not remove an operator decision (`open_decisions.
        # restore_operator_decisions()`); whether a moot one goes is the
        # operator's call, made on the plan file after this run.
        lines.append("Decisions dev judged no longer apply (the operator decides whether to remove each entry):")
        lines += [f"  - [key: {key}] -- {reason}" for key, reason in moot]
    revisits = open_decisions.revisit_entries(plan_text)
    if revisits:
        # dev may not change a decision or the body implementing it
        # (`open_decisions.freeze_decided_entries()`); a finding it could
        # not satisfy otherwise reopens the decision here instead.
        lines.append("Decisions dev asks the operator to revisit (each is open until decided):")
        lines += [
            f"  - [key: {key}] reopens [key: {'], [key: '.join(revisited)}]" for key, revisited in revisits
        ]
    if not entries and ("TBD" in plan_text or "assumption" in plan_text.lower()):
        lines.append("Human decisions: section is absent/empty but the plan body still carries TBDs/assumptions -- this is a mis-authoring the reviewers should have caught.")

    if st and st.unaddressed_non_blocking:
        lines.append("Unaddressed NON_BLOCKING (never folded in, accumulated across the whole run):")
        for nb in st.unaddressed_non_blocking:
            lines.append(f"  - {nb}")
        if result.non_blocking_closed:
            lines.append("Some of the above were, in fact, closed during the run: " + "; ".join(result.non_blocking_closed))

    escalated_count = len(escalated)
    total_raised = st.total_blocking_raised if st else 0
    total_open = len(open_entries)
    overflow = escalated_count > 3 or (total_raised and escalated_count > total_raised / 3)
    if overflow and result.outcome == "CONVERGED":
        lines.append(
            f"CONVERGED, but {escalated_count} items ESCALATED (not merely open): the draft likely needs "
            f"human RE-WORK, not just decisions ({escalated_count} escalated of {total_raised} BLOCKING raised across the run)"
        )
    elif overflow:
        lines.append(
            f"{escalated_count} items ESCALATED out of {total_raised} BLOCKING raised across the run -- "
            "high relative to the run's own volume"
        )
    elif total_open:
        lines.append(f"{escalated_count} escalated of {total_open} open decision(s)")

    if result.outcome != "CONVERGED":
        lines.append("remaining BLOCKING:")
        for b in result.remaining_blocking:
            lines.append(f"  - {b}")
        if result.worktree_path:
            lines.append(f"worktree: {result.worktree_path}  (partially revised document -- a re-run resumes it)")
        lines.append(f"re-run: {_rerun_command(result, paths)}")

    return "\n".join(lines)
