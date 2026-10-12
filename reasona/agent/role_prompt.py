"""Task-body generators for the `dev` role -- cycle-0 implementation and fix
cycles. The invariant preamble (one-shot, no delegation, worktree-only,
commit shape, ...) is NOT re-derived here: `role_preamble.py` already owns
it and `pr_cycle`/`plan_compile`/`plan/roles` already pass every dev
dispatch through it (docs/plans/01-native-agent-provider.md's background
section -- *What this plan does not adopt* is the earlier state; §"After this
plan was written..." records that this part is already done). What is still
missing is the TASK ITSELF -- which plan, which PR, which findings -- and that
gap is currently filled by the former framework's `roles/backend/system_prompt.md`, a
template written for a Python/FastAPI target this project never had (plan
background, *Prompt pollution*). This module is the replacement.

**One sentence dev-ralf's own `$DEV_PROMPT` carries is deliberately NOT
ported**: "Your commit bodies ARE the squash message." True for dev-ralf,
whose builder reads `gh pr view --json commits` bodies directly. False here
-- `gh_pr.generate_pr_summary()` builds the squash `CHANGES` section from a
`_pr_summary_prompt` LLM call over `git log <base>..HEAD`, never from commit
bodies directly. Porting the sentence would hand the dev agent a wrong
causal story. What IS true, and is what these generators say instead: dev's
commits are `_pr_summary_prompt`'s own input material, so keeping them in
COMMIT SHAPE keeps that summary accurate.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from reasona import role_preamble
from reasona.finding_adapter import DispositionBasis
from reasona.plan_compile import is_source
from reasona.squash import CC_TYPES

#: The conventional-commit types a PR title may open with, rendered for the
#: `PR-DESCRIPTION-FIX` block instruction. `squash.CC_TYPES` is the one
#: definition (`gh_pr._TITLE_CC_RE` builds its own pattern from the same
#: set), and `reasona.squash` imports no `reasona` module of its own, so a
#: leaf prompt module can read it without a cycle -- which a copy of the
#: twelve spellings here could not have stayed in step with.
_CC_TYPE_LIST = ", ".join(f"`{t}`" for t in sorted(CC_TYPES))

#: `gh_pr._TITLE_WIDTH_LIMIT`, which `validate_pr_meta()`'s own P10 tests
#: with `>`, so exactly this many columns passes. Repeated rather than
#: imported for the cycle reason given at its use below.
_PR_TITLE_COLUMNS = 100


def _ci_line(ci_command: str | None) -> str:
    """The driver already re-runs `ci_command` right after this dispatch
    exits and reverts (a fix cycle) or blocks (cycle-0) on failure
    (`ci_gate.run_fast()`) -- so when `ci_command` is configured, dev is
    told to commit without waiting on it rather than duplicating that run
    inside its own turn. That duplication is not merely wasted work: a
    dev dispatch that blocks on a slow/contended build can exhaust its own
    turn before ever committing, losing the fix outright where the
    driver's own check would instead have reverted-or-blocked cleanly
    (`54-1-recovered-review-fixes-plan` PR 2, cycle 1 -- `make ci-fast`
    stalled behind concurrent worktrees' shared cargo lock; dev spent its
    entire turn waiting on it and ended with no commit at all).

    `ci_command` being `None` (unconfigured) does not change that math:
    `ci_gate.run_fast()` is a no-op then (its own docstring), but dev
    verifying locally instead would run the identical slow/contended
    build and carry the identical stall risk -- an unconfigured project
    trades a driver-side safety net for nothing, not for a dev-side one.
    Both branches now say the same thing: commit, do not block on a build.
    """
    name = ci_command if ci_command else "none configured for this project"
    return (
        f"[CI gate]: {name}. Do not run a project-wide build/test yourself "
        "before committing -- commit as soon as your edit is complete."
    )


def load_addendum(path: Path | None) -> str:
    """Read an optional profile-specific addendum file.

    Returns `""` -- never appended, never an error -- when `path` is `None`
    or does not exist, so a profile that has not written one gets a byte-for-
    byte identical prompt to before this existed.
    """
    if path is None:
        return ""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


def _with_addendum(task: str, addendum: str) -> str:
    if not addendum:
        return task
    return f"{task}\n\n{addendum}"


def shared_block(shared: Mapping[str, str] | None) -> str:
    """The plan's shared sections a unit's manifest `shared:` declares, as
    one block to follow its own section -- `""` with none
    (docs/ARCHITECTURE.md §3.279)."""
    if not shared:
        return ""
    return "\n\n".join([
        "Shared plan sections this PR follows (its manifest `shared:`) -- they rule this PR "
        "as much as its own section:",
        *(text.strip() for text in shared.values()),
    ])


def dev_task(
    *,
    pr_index: str,
    pr_title: str,
    plan_file: str,
    plan_path_relative: str,
    worktree_path: str,
    checklist: str,
    ci_command: str | None = None,
    addendum: str = "",
    shared: Mapping[str, str] | None = None,
) -> str:
    """The cycle-0 (initial implementation) task body, WITHOUT the invariant
    preamble -- for a caller that already applies `role_preamble.prefix()`
    itself (`pr_cycle._build_role_description` wraps every role uniformly
    in one place; calling `build_dev_prompt()` there would duplicate the
    preamble verbatim). `build_dev_prompt()` below is this plus that wrap,
    for a caller with no wrapping step of its own.

    Ported from dev-ralf `reference/dispatch.md` -> *`$DEV_PROMPT` skeleton*
    -> *Cycle 0*; the structural constraints that skeleton repeats inline
    (one-shot, no delegation, worktree-only, local-commits-only, commit
    shape) live in the preamble instead, so they are not repeated here.
    """
    task = "\n".join(
        [
            f"You are developing PR {pr_index} in {worktree_path} -- all reads/writes "
            "MUST stay within this path; do NOT touch the main repository checkout.",
            "All plans under docs/plans/ are merged archives -- do NOT edit any plan "
            f"body (including {plan_path_relative}); read-only reference.",
            f"Plan file: {plan_file}",
            f"Plan path (worktree-relative): {plan_path_relative}",
            f"PR title: {pr_title}",
            "PR items:",
            checklist.rstrip("\n"),
            "",
            *([shared_block(shared), ""] if shared else []),
            _ci_line(ci_command),
            "",
            "Your commit bodies are the material `_pr_summary_prompt` reads via "
            "`git log <base>..HEAD` to build the PR summary -- keep them in COMMIT "
            "SHAPE so that summary stays accurate.",
        ]
    )
    return _with_addendum(task, addendum)


def build_dev_prompt(**kwargs) -> str:
    """`dev_task()` plus the invariant preamble, for a caller with no
    wrapping step of its own."""
    return role_preamble.prefix(dev_task(**kwargs), "dev")


def _prior_cycle_lines(entry: dict) -> list[str]:
    """The `[Prior cycle at this location]` note for one finding.

    Deliberately does NOT assert the two findings are the same problem --
    roughly half of these matches are a new defect at a location that was
    already busy (`finding_adapter.prior_location_context()` carries the
    measurement). Told "this recurred", a dev either re-fixes something
    already correct or treats the current finding as already handled; told
    what was claimed there and left to judge, it can do neither by
    accident. The accounting line is what turns that judgment into
    something a later reader can count.
    """
    lines = [
        f"  || [Prior cycle at this location] match: {entry['match']} -- this location was "
        "ALSO flagged last cycle. It may or may not be the same problem; a location that was "
        "already busy often draws a genuinely new finding."
    ]
    if entry["match"] == "file":
        lines.append(
            "  ||   (weakest form -- no symbol was recorded, so the whole FILE matched; "
            "weigh it accordingly rather than assuming a repeat)"
        )
    lines.extend(f"  ||   said then: {c}" for c in entry["prior_contracts"] if c)
    return lines


#: The `[This exact finding survived your own prior fix]` note -- unlike
#: `_prior_cycle_lines()`'s location-based match (roughly half a false
#: positive), this fires only on `cycle_gate.GateDecision.evidence[
#: "recurring_keys"]`: the SAME `Finding.key()` (path+symbol+contract, not
#: just location) is back after an earlier cycle already dispatched a fix
#: for it. Real incident (a peer session, target-repo plan 52 PR
#: 6): a HIGH finding survived 5 review cycles and 2 escalations -- dev's
#: own account claimed `fixed:` every time (a new negative test added each
#: round), but the test never actually exercised the code path the
#: finding named, so nothing the reviewer could re-verify ever changed.
#: `git diff`-checking the flagged location and confirming a new test
#: actually wires up the finding's own mechanism is cheap for dev to do
#: and costs nothing extra to ask for -- unlike `_prior_cycle_lines()`'s
#: softer note, this one is a direct instruction, not a hint to weigh.
_RECURRING_KEY_LINES = [
    "  || [This exact finding survived your own prior fix] The SAME finding -- not just "
    "the same location, the identical contract -- is back after an earlier cycle already "
    "dispatched a fix for it. Before writing \"fixed:\" for this one: run `git diff` "
    "against this exact location and confirm your commit actually changed it (not just "
    "nearby code); if your fix relies on a new or changed test, confirm that test actually "
    "exercises the specific mechanism this finding names (the exact code path, hook, or "
    "metric it cites) -- a test that passes without ever reaching that mechanism proves "
    "nothing about whether the finding is resolved.",
]


def _render_findings(
    findings, prior_context: dict | None = None, recurring_keys: set[str] | None = None,
) -> list[str]:
    """Same shape as `pr_cycle._render_findings` -- PR 5 retires that copy
    once `pr_cycle` dispatches through this module instead. Duplicated here
    rather than imported so this leaf module never depends on `pr_cycle`
    (which will depend on `reasona.agent` after PR 5, not the reverse).

    `prior_context` is `finding_adapter.prior_location_context()`'s output,
    keyed by `Finding.key()` -- absent or empty on cycle 1, and for any
    finding whose location is new. `recurring_keys` is `cycle_gate.
    GateDecision.evidence["recurring_keys"]` -- see `_RECURRING_KEY_LINES`'s
    own comment for why it gets a stronger, separate note than
    `prior_context`'s.
    """
    lines: list[str] = []
    for f in findings:
        loc = f.path + (f":{f.line}" if f.line else "") + (f" {f.symbol}" if f.symbol else "")
        lines.append(f"- [{f.severity.value if f.severity else '?'}] {loc}")
        if f.contract:
            lines.append(f"  || contract: {f.contract}")
        if f.scenario:
            lines.append(f"  || scenario: {f.scenario}")
        if f.fix:
            lines.append(f"  || fix: {f.fix}")
        if f.note:
            lines.append(f"  || note: {f.note}")
        if f.disposition_basis is DispositionBasis.SEVERITY_MAPPED:
            lines.append(
                "  || note: this was generated by an automated severity scan, not a "
                "reviewer that read the surrounding code and reasoned about it -- its "
                "severity label was mapped straight to this disposition with no "
                "independent judgment of whether it is actually blocking. Weigh it with "
                "proportionally more scrutiny than the other findings here; \"not fixed: "
                "<path> -- <why>\" is a legitimate response if you judge it is not."
            )
        entry = (prior_context or {}).get(f.key())
        if entry:
            lines.extend(_prior_cycle_lines(entry))
        if f.key() in (recurring_keys or ()):
            lines.extend(_RECURRING_KEY_LINES)
        lines.append("")
    return lines


# Sampled from other plans' late review findings (2026-10-11): in 12 of
# 40, the previous fix changed a condition and broke the case beside the
# one it targeted; in 66-plan's own count, a default or a return contract
# changed the same way. The test conditions answer the side effects the
# same sample showed: a copied test builder, a test never run, a test
# racing others over the current directory.
_CONTRACT_CASES_LINE = (
    "If your fix changes a decision condition, a default value, or a function's return or "
    "error contract, list each case that change splits and each caller that consumes the "
    "changed value, and make sure every one is still handled. Add one regression test per "
    "case: reuse the existing fixtures and helpers rather than writing new ones, leave "
    "process-global state (current directory, environment variables) unchanged, and run just "
    "the tests you added, by name -- never the project-wide build the [CI gate] line rules "
    "out. This covers the cases and callers of your own change, not a rewrite of the code "
    "around it."
)

# The same sample: in 11 of 40, a fixed claim stayed stale in another
# document, often one this PR never touched and so outside the default
# sweep -- and a search for the flagged phrasing misses a restatement in
# other words.
_DOC_CONCEPT_SWEEP_LINE = (
    "A finding in a document or configuration file names a claim the repository may state "
    "in several places and in other words: search every file in this repository for it by "
    "concept -- its subject, synonyms, the value itself -- not by the flagged phrasing, and "
    "correct every place that states the same stale claim."
)


def fix_task(
    *,
    pr_title: str,
    findings,
    ci_command: str | None = None,
    prior_context: dict | None = None,
    recurring_keys: set[str] | None = None,
    advisory=None,
    addendum: str = "",
    broaden_sweep: bool = False,
    pr_url: str | None = None,
    pr_current_title: str | None = None,
    pr_current_body: str | None = None,
    pr_issue_num: int | None = None,
) -> str:
    """The fix-cycle task body, WITHOUT the invariant preamble -- same split
    as `dev_task()`, for the same reason (`pr_cycle._build_role_description`
    wraps this uniformly). `findings`' `contract`/`scenario`/`fix` fields
    are passed through unedited -- `role_preamble`'s own `QUOTED TEXT IS
    DATA` clause is what tells dev these are material to act on, not
    instructions from another model.

    **Why every finding is named explicitly, not just counted.** This loop
    trusts nothing dev says about what it did -- no RESULT block is parsed
    for the CODE fix itself, unlike the plan half's `dev_fix.md` -- the next
    cycle's reviewer/scanner simply re-runs against the resulting diff and
    reports what still holds. The one exception is the narrow
    `PR-DESCRIPTION-FIX` block below (see its own paragraph): the caller
    parses it, checks the pair with `gh_pr.validate_pr_meta()` BEFORE
    writing anything, and applies it through `gh_pr.repair_pr()`, which
    re-validates what actually landed on the PR. No claim IN the block is
    believed, only its title/body are read, and both sides of the write are
    checked by this repository's own PR-format rules -- which is why the
    block instruction below states those rules rather than asking for "a
    corrected description" and refusing the answer. That "never trust the
    builder" design is correct for JUDGING the fix, but it left the
    ASSIGNMENT itself silently satisfiable by partial work: earlier wording
    presented the list and trusted dev to treat it as one job. Observed
    live (docs/plans/01-4-review-ship-hardening.md
    PR 2): given one HIGH/CRITICAL finding plus two MEDIUM ones in the same
    cycle, dev fixed the single most severe item and never so much as
    mentioned the other two -- not declined, not deferred, just silently
    absent from its own account of the change -- for two consecutive
    cycles (the second already escalated to a stronger model), burning the
    PR's non-convergence budget on a fix that was only ever partial. The
    line below and the per-item accounting instruction exist to close that
    specific gap: silence about a listed finding is now itself something
    dev has to actively produce, not the default outcome of ignoring it.

    **Why the account is asked for as a block, not a sentence.** It was a
    prose paragraph until `fix_account.py` could finally measure what came
    back, and what came back was lopsided: across 31 recorded dispatches
    dev wrote 51 `fixed:` lines and not one `not fixed:` line, while the
    declines themselves were plainly there -- as closing prose sections
    (`## 범위 밖으로 남긴 것`, `## 남는 위험(수정하지 않음)`). The findings
    ABOVE this instruction are a rendered block, and dev mirrors that shape
    back without being asked twice; the instruction that was a sentence got
    answered in sentences. `target-dev-plugins` measured the same split from
    the other side and traced it to the same cause -- its own accounting
    demand was one prose line sitting next to a pipe-aligned commit-format
    block, and only the block was obeyed.

    So the two shapes are printed the way every other contract in this
    prompt is printed, and the wording names the specific substitution to
    refuse: a closing section about what was left alone is not an account,
    because nothing downstream can read one. That is a claim about output
    this pipeline can now check rather than assert -- `unaccounted` and
    `counters` (`fix_account.reconcile()`) are what the next run reports it
    against.

    `recurring_keys`, when given, is `cycle_gate.GateDecision.evidence[
    "recurring_keys"]` -- see `_RECURRING_KEY_LINES`'s own comment for the
    incident and why it is a stronger, separate instruction from
    `prior_context`'s softer "may or may not be the same problem" note.

    `advisory`, when given, is this cycle's ADVISORY findings -- the ones
    `ReviewResult.gate()` never blocks on and, until §3.48, this pipeline
    never showed dev at all. Ported from `reasona.plan.roles.
    dev_fix_prompt()`'s own `non_blocking_block` (`274e17d`), which already
    carries the right framing for an optional ask: "close as many as fit
    ... closing none of them is never a failure."

    **§3.48 kept ADVISORY out of the `- fixed:`/`- not fixed:` accounting
    demand entirely; §3.51 puts it back in, without the `-- <why>` half.**
    `target-dev-plugins` had, from the start, asked its own dev to account for
    BOTH dispositions the same way -- and when the two projects compared
    notes (§3.48's own cross-project relay), neither side had evidence
    either shape actually changes what dev fixes; what they DID agree on
    is the risk §3.48 accepted without measuring it: a block with no
    accounting demand at all can go the way the ORIGINAL MUST_FIX list did
    before `fix_account.py` existed (this function's own note above, PR 2:
    "dev fixed the single most severe item and never so much as mentioned
    the other two") -- silently unread, not silently declined. The
    negotiated middle: `advisory` items get the SAME per-item `- fixed:
    <path>` / `- not fixed: <path>` shape as MUST_FIX (so a whole block
    going unread is still visible in `fix_account.reconcile()`'s own
    `by_disposition.advisory.unaccounted`), but `not fixed:` on an advisory
    item needs no `-- <why>` -- unlike MUST_FIX, an unexplained decline
    here is not a formatting miss, it is exactly what "closing none of
    them is never a failure" already promised.

    `broaden_sweep`, when true, widens the sibling-occurrence sweep below
    from "every file this PR has already touched" to the whole repository.
    Set only on an ESCALATED cycle (`cycle_gate.RecurrenceTracker.
    escalation_decision()` already fired) -- a routine, non-escalated cycle
    keeps the narrow touched-files sweep so its blast radius stays bounded
    to files the unit already owns. Escalation is itself the signal that
    the narrow sweep is not converging (a real PR: `target-repo`, `final_audit` stuck on duplicate logic and stale doc references
    in files this PR's own commits never touched) -- widening only there,
    not on every cycle, keeps the common case cheap while giving a stuck
    PR a genuinely different search to run instead of repeating the same
    narrow one.

    A finding in a non-source file (`plan_compile.is_source()`) gets the
    repository-wide search on every cycle, by concept rather than by the
    flagged phrasing (`_DOC_CONCEPT_SWEEP_LINE`); a finding in a source file
    gets `_CONTRACT_CASES_LINE`. Both are measured in their own comments.

    A wider SEARCH is not a license for a wider EDIT: `broaden_sweep=True`,
    or a finding in a non-source file,
    adds an explicit line restricting the fix itself to occurrences that
    match a finding's contract exactly -- anything else noticed along the
    way (an unrelated bug, a style nit, a refactor opportunity) stays
    untouched, same as on a narrow-scope cycle. Without that line, "search
    the whole repo" reads as open-ended license the moment the scope is no
    longer the unit's own files.

    `pr_current_title`/`pr_current_body`, when `pr_url` is also given, are
    the PR's own title and body as `gh` currently has them -- carried into
    the prompt so dev has something to correct AGAINST rather than
    reconstructing the whole description from scratch. `None` for either
    means the caller could not read them this cycle (a transient `gh`
    failure); the instruction below then tells dev not to guess. This
    function never runs `gh` itself and never will -- see the incident
    below for why the correction moved out of dev's hands entirely.

    `pr_issue_num`, when `pr_url` is also given, is the issue number this
    PR's `Closes #N` line has to carry, resolved live from the branch this
    orchestrator checked out (`gh_pr.issue_num_from_branch()`) -- the same
    number `_apply_description_fix()` re-resolves the same way at write
    time to validate whatever block dev returns. Printed CONCRETELY
    (`Closes #<pr_issue_num>`) rather than asked for as "the number the
    body currently carries": the body's own number can be wrong -- an
    operator's edit, or a description this cycle never validated -- and a
    dev faithfully copying it produces a block the write-time check then
    refuses every cycle until the escalation budget is gone. `None` means
    this cycle could not resolve it (the branch was never renamed onto
    `issue/<N>-<slug>`), and the instruction below then tells dev not to
    emit a `PR-DESCRIPTION-FIX` block at all -- one this orchestrator could
    never validate is worse than none, since it reads as an attempt that
    silently never lands.
    """
    sweep_scope = (
        "every file in this repository"
        if broaden_sweep
        else "every file this PR has already touched (git diff --name-only origin/main...HEAD)"
    )

    # Which rule a finding needs follows from where it sits: a source fix
    # can break the case beside the one it changed, a document fix can
    # leave the same claim stale in a document this PR never touched.
    source_findings = any(is_source(f.path, None) for f in findings)
    doc_findings = any(not is_source(f.path, None) for f in findings)
    account_notice = (
        "Before you start: you will end this pass with one `- fixed: <path>` / "
        "`- not fixed: <path> -- <why>` line per MUST_FIX finding below -- exact shape repeated "
        "after the list."
    )
    if advisory:
        account_notice += (
            " The ADVISORY items further down get the same per-item account, minus the reason "
            "on a `not fixed:` line."
        )
    # Real incident (target-repo PR #1454): three findings were
    # about the PR's own DESCRIPTION -- it cited a document section that
    # does not exist, credited an acceptance check to the wrong file, and
    # left a commit undescribed. None of that lives in the repository, so
    # every fix cycle edited files, changed nothing any of the three
    # named, and the audit re-reported all three until the escalation
    # budget ran out and the unit stopped the world.
    #
    # The reviewer that raised them was already doing its half: it read
    # the live PR each cycle and correctly saw nothing had changed. The
    # half that was missing is this one -- dev is the only role allowed
    # to write anything, and nothing in its assignment said the
    # description was reachable at all, let alone how. It is still not
    # allowed to write it directly: dev holds no GitHub credential and
    # runs no `gh` command (`role_preamble._DEV_EXTRA`'s ban on every one),
    # so the correction travels back in dev's own final message instead,
    # for the caller to apply outside the agent.
    if pr_url and pr_issue_num is None:
        # The issue number could not be resolved live this cycle (the
        # branch was never renamed onto `issue/<N>-<slug>`), so
        # `_apply_description_fix()` has nothing to validate a `Closes #N`
        # line against -- any block dev returns is refused, no matter how
        # faithfully it copies what the body currently shows. Telling dev
        # not to emit one at all is more honest than asking for a number
        # this orchestrator cannot check.
        pr_description_lines = [
            "A finding may be about this PR's own title or description rather than about "
            "repository content, but this cycle could not resolve the issue number this PR's "
            "`Closes #<N>` line has to carry, so any corrected body could never be validated "
            "against it. Do not end your final message with a `PR-DESCRIPTION-FIX` block this "
            "cycle -- if a finding is genuinely about the description, say so on its own `not "
            "fixed:` line instead of returning a correction nothing here can check.",
        ]
    elif pr_url:
        current_lines = (
            [f"Current title: {pr_current_title}", "Current body:", pr_current_body or "(empty)"]
            if pr_current_title is not None
            else [
                "Its current title/body could not be read this cycle -- if a finding is "
                "genuinely about the description, say so on its own `not fixed:` line "
                "rather than guessing at a correction with nothing to check it against.",
            ]
        )
        pr_description_lines = [
            "A finding may be about this PR's own title or description rather than about "
            "repository content -- an inaccurate summary, a reference to something that does "
            "not exist, a change the description never mentions. Those are not files: editing "
            "the worktree cannot fix them, and a cycle that tries changes nothing the finding "
            "named. Nothing you write in the worktree reaches the PR -- correct one only by "
            "ending your final message with a corrected title and body in exactly this block:",
            "",
            "=== PR-DESCRIPTION-FIX ===",
            "TITLE: <corrected title, one line>",
            "BODY:",
            "<corrected body>",
            "=== END PR-DESCRIPTION-FIX ===",
            "",
            *current_lines,
            "",
            "The block is checked against this repository's PR-format rules BEFORE anything "
            "is written to the PR, and a block that fails them is discarded whole -- the "
            "finding stays open and you are told why on the next cycle. Return the WHOLE "
            "title and the WHOLE body, edited only where the finding asked, so that:",
            "",
            f"- the title stays one line of the form `<type>: <subject>` ({_CC_TYPE_LIST}), "
            "carries no `#<number>` prefix, does not end in a period, and is no wider than "
            f"{_PR_TITLE_COLUMNS} display columns;",
            # The four headings are `gh_pr._BODY_CHANGES_RE`/`_BODY_WHY_RE`/
            # `_BODY_TEST_RE`/`_BODY_PLAN_REF_RE`, and the width above is
            # `gh_pr._TITLE_WIDTH_LIMIT`. Neither can be imported here --
            # `gh_pr` imports `pr_cycle`, which imports this module, so the
            # import would cycle and this module is deliberately a leaf.
            # Named so an edit to either finds both.
            "- the body keeps its `## Changes`, `## Why we need this`, `## Test` and "
            "`## Plan reference` headings, spelled exactly that way, each on its own line;",
            f"- the body's LAST non-blank line is exactly `Closes #{pr_issue_num}` -- this PR's "
            "own issue number, not whatever number the current body above happens to show.",
            "",
            "Emit the block only for a finding that is genuinely about the title or body, "
            "and account for it on its own `fixed:`/`not fixed:` line like any other finding "
            "-- same as every other finding below. Leave the description alone for findings "
            "that are genuinely about code or documents in the repository -- correcting it is "
            "never a substitute for the fix those ask for.",
        ]
    else:
        pr_description_lines = []
    lines = [
        f"Fix ALL of the following MUST_FIX findings from review on {pr_title} in "
        "this same pass -- every one, not just the most severe. Do not invent new issues unrelated "
        f"to these contracts, but for each finding's contract also sweep {sweep_scope} for sibling "
        "occurrences of the same pattern and fix them in this same pass — a finding that appears in "
        "two places with the same contract should not require two cycles.",
        account_notice,
        *([_CONTRACT_CASES_LINE] if source_findings else []),
        *([_DOC_CONCEPT_SWEEP_LINE] if doc_findings else []),
        # Only relevant once the search itself is repo-wide: the narrow,
        # touched-files sweep already bounds what dev can reach, but a
        # repo-wide search surfaces plenty that is NOT a sibling occurrence
        # -- this line keeps the wider search from becoming a wider EDIT.
        *([
            "The wider search above is only a search: fix an occurrence only when it matches "
            "a finding's contract exactly, the same pattern in the same failure mode. Anything "
            "else you notice along the way -- unrelated bugs, style, refactors -- stays "
            "untouched, exactly as it would on a narrow-scope cycle.",
        ] if broaden_sweep or doc_findings else []),
        *pr_description_lines,
        "",
        *_render_findings(findings, prior_context, recurring_keys),
        "",
        "Before you finish, write ONE line per finding above, in exactly this shape "
        "and nothing else -- not a paragraph, not a summary, not a count:",
        "",
        "- fixed: <path>",
        "- not fixed: <path> -- <why>",
        "",
        "A finding you silently drop is indistinguishable from one you never saw, and "
        "a declined finding described in prose instead of on its own line is dropped as "
        "far as anything downstream can tell. If a genuine reason stops you from fixing "
        "one (out of this unit's declared scope, a real design conflict with another "
        "finding), that is exactly what the second shape is for -- use it rather than a "
        "closing section about what you left alone.",
        "",
        "A finding that genuinely belongs to this unit but requires touching a file THIS "
        "unit does not declare is not automatically out of reach either: if your fix "
        "actually changes that file, add it to this unit's own `files:` entry in the plan "
        "document as part of the same commit. That is a tracked, non-blocking scope change "
        "here, not an edit to a frozen contract -- decline the finding instead only when "
        "the change does not belong in this unit at all. The sanction covers that one "
        "manifest line, not its surrounding prose -- touch only the `files:` entry itself, "
        "never this unit's Rollback/Design/other prose, even in the same commit.",
        # Only when a note actually exists -- an instruction about a marker
        # this prompt never printed reads as one the dev failed to find.
        *([
            "",
            "On a finding carrying a `[Prior cycle at this location]` note, end that "
            "same line with one of:",
            "",
            "- fixed: <path> -- also satisfies prior contract",
            "- fixed: <path> -- prior contract unrelated",
            "",
            "whichever you judged. The note is a guess this pipeline makes, and your "
            "verdict on it is the only record of whether the guess was any good.",
        ] if prior_context else []),
        # Optional and never gating -- but accounted for the same way the
        # MUST_FIX list above is, minus the reason. See this function's
        # own docstring (§3.51).
        *([
            "",
            "This cycle's reviewers also raised these ADVISORY items -- close as many as "
            "fit at the same low risk as the MUST_FIX findings above, in this same pass. "
            "Closing none of them is never a failure and does not affect this cycle's "
            "verdict.",
            "",
            *_render_findings(advisory),
            "Write ONE line per ADVISORY item above too, same shape as the MUST_FIX "
            "account -- but no reason needed on a `not fixed:` line here:",
            "",
            "- fixed: <path>",
            "- not fixed: <path>",
        ] if advisory else []),
        _ci_line(ci_command),
    ]
    return _with_addendum("\n".join(lines).rstrip("\n"), addendum)


def build_fix_prompt(**kwargs) -> str:
    """`fix_task()` plus the invariant preamble, for a caller with no
    wrapping step of its own."""
    return role_preamble.prefix(fix_task(**kwargs), "dev")
