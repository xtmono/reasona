---
plan: review-ship-hardening
index_family: arabic
pr_units:
  - index: 1
    title: "Fold cycle NON_BLOCKING findings into plan-half DEV_FIX"
    type: fix
    depends_on: []
    files:
      - reasona/plan/orchestrate.py
      - reasona/plan/roles.py
      - reasona/plan/reference/prompts/rust-plan/dev_fix.md
      - reasona/plan/report.py
      - tests/plan/test_orchestrate.py
      - tests/plan/test_roles.py
      - tests/plan/test_report.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/plan -q"
        expect: exit0
  - index: 2
    title: "Sync gh-review's auto-fix loop with origin/main"
    type: fix
    depends_on: []
    files:
      - reasona/gh_review.py
      - reasona/_shell.py
      - reasona/final_phase.py
      - tests/test_gh_review.py
      - tests/test_final_phase.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/test_gh_review.py tests/test_final_phase.py -q"
        expect: exit0
  - index: 3
    title: "Sweep sibling occurrences, track deferred backlog"
    type: feat
    depends_on: [2]
    files:
      - reasona/gh_review.py
      - tests/test_gh_review.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/test_gh_review.py -q"
        expect: exit0
  - index: 4
    title: "Enforce a PR title width limit before squash fails"
    type: feat
    depends_on: []
    files:
      - reasona/squash.py
      - reasona/gh_pr.py
      - reasona/orchestrate.py
      - reasona/final_phase.py
      - tests/test_squash.py
      - tests/test_gh_pr.py
      - tests/test_orchestrate.py
      - tests/test_final_phase.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/test_squash.py tests/test_gh_pr.py tests/test_orchestrate.py tests/test_final_phase.py -q"
        expect: exit0
  - index: 5
    title: "Validate and repair the issue title independently"
    type: feat
    depends_on: [4]
    files:
      - reasona/gh_pr.py
      - tests/test_gh_pr.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run pytest tests/test_gh_pr.py -q"
        expect: exit0
  - index: 6
    title: "Build the PR title's type regex from squash's CC_TYPES"
    type: fix
    depends_on: [5]
    files:
      - reasona/gh_pr.py
      - tests/test_gh_pr.py
    acceptance:
      - id: AC-6-1
        cmd: "uv run pytest tests/test_gh_pr.py tests/test_squash.py -q"
        expect: exit0
  - index: 7
    title: "Report source files two or more PRs touched, undeclared"
    type: feat
    depends_on: []
    files:
      - reasona/plan_report.py
      - tests/test_plan_report.py
    acceptance:
      - id: AC-7-1
        cmd: "uv run pytest tests/test_plan_report.py -q"
        expect: exit0
---

# Seven gaps between target-dev-plugins and its reasona port

## Background -- why this plan holds

`~/repository/target-dev-plugins` is the Claude-Code-skill source `reasona` ports from
(`docs/plans/01-native-agent-provider.md` and its `01-1`..`01-3` successors record the ongoing port).
This plan was written in two passes over that source's full history (72 commits at the time of
writing). The first pass read the 20 most recent commits against the current state of this
repository and turned up five gaps (PRs 1-5 below). The second pass read the remaining 52 --
the rest of the history, back to the initial commit -- and turned up two more (PRs 6-7): one a small
drift the first pass's own findings foreshadowed, the other a teardown-reporting check whose absence
only became clear once `reasona/plan_report.py`, the module it belongs in, was read in full rather
than grepped for a keyword.

Sixty-five of the seventy-two commits are not in this plan, for three different reasons:

- **Already covered.** The GitHub-headline-fragment fix (`squash.py`'s `B7`), the commit-body
  width/verb-ending rule (`B8`), the no-delegation clause (`role_preamble.py`), the worktree guard for
  read-only roles (`agent/worktree_guard.py`, plans `01-1`/`01-3`), the fixed PR/issue body skeletons
  (`build_pr_body()`/`build_issue_body()`), the finding-contract-v2/escalation machinery
  (`finding_adapter.py`), the `mechanical`/`substantive` final-review reverify split
  (`orchestrate.py`'s `dr.scope`), the deterministic squash builder/guard (`squash.py`, from its very
  first version), the Open Decisions Gate (`open_decisions.py`) including its table-authorship
  violation, and the plan-completeness reporter (`plan_report.py`'s `completeness()`, a strict
  superset of the source's own symbol-landed check) were all ported before this plan was written --
  most of them independently of the source commit that introduced them, several during the initial
  design of `reasona` itself, since that design started from an already-mature `target-dev-plugins`.
- **No code analogue.** `target-dev-plugins` is a set of Markdown skills read by an agent turn by turn,
  and a large share of its history is that reader's own infrastructure: `SubagentStop`/`Notification`
  hooks, a watchdog teammate, `Monitor` render output, a `DEV_RALF_OFF` kill switch, session/CLI-tool
  adapters (`kilo`/`opencode`/`agy`/`omp`), and skill-manual prose restated more precisely for a
  reader reasona does not have (a merge-barrier stated in words, `--reviewer` argument order
  stated in words) where the equivalent reasona code already gets the same property by
  construction -- `asyncio`/list-comprehension order is deterministic without a restated rule, and
  `review_all()`/`final_review()` already implement a barrier because they are ordinary function
  calls, not a concurrently-dispatched agent batch a prompt has to be told to wait for. One
  (`a587573`, orphan-worktree reaping) answers a failure mode specific to the source's own
  `Agent(isolation="worktree")` mechanism, which this project's worktrees (`reasona/worktree.py`)
  do not use.
- **Superseded by a stronger reasona mechanism.** A handful of the source's early bug fixes
  (gate false-positives that could halt a run a human had already unblocked; a worker RESULT block
  gated only by prose parsing) targeted a 2026-08-06/07 prototype whose failure shape this project's
  design avoided from the start -- `final_phase.py` decides a merge by calling `gh pr merge` and
  reading its exit code directly, never by trusting an LLM's self-reported `merged:` field, so the
  specific inconsistency those fixes close cannot arise here.

The seven gaps that remain split into three groups by which part of the pipeline they touch.

### Group A -- the plan half (PR 1)

`reasona/plan/orchestrate.py` already parses and accumulates every reviewer's `NON_BLOCKING`
list (`review.reviewer_results[*].non_blocking`) into `st.unaddressed_non_blocking`, and
`report.py` already prints it as "Unaddressed NON_BLOCKING (never folded in, accumulated across the
whole run)". What never happens is the fold-in the report's own wording promises: `dev_fix()` is
called with `blocking_with_advisories` only, so a cheap, already-reported suggestion is never once
handed to the dev role that could close it in the same pass it is already fixing BLOCKING findings.
Source commit `13f7905` closed exactly this gap in `plan-ralf`.

### Group B -- the ship half (PRs 2-6)

`reasona/gh_review.py` (the auto-fix loop over CI/compliance/bugbot) and `reasona/gh_pr.py`
(PR and issue creation) both have a source counterpart three fixes ahead of what was ported:

- `gh-review`'s auto-fix loop never syncs with `origin/main` before touching a finding, so a bot
  re-flagging content this PR never touched -- because another PR landed on `main` while this one
  waited -- costs a full fix cycle discovering that, instead of the sync absorbing it for free
  (`43687b4`).
- Every fix prompt in `gh_review.py` (`_ci_fix_prompt`/`_compliance_fix_prompt`/`_bugbot_fix_prompt`)
  tells the fixer to address only the flagged `file:line`. A stale fact or a repeated defect pattern
  commonly recurs elsewhere in the same PR's changed files, phrased differently each time, and a
  literal fix at one location leaves the others to be re-flagged in a later cycle (`43687b4`).
  The same commit also tracks non-blocking findings across cycles instead of dropping them once
  their triggering signal turns green.
- `gh_pr.validate_pr_meta()` checks seven PR-meta rules and none of them is a title-width limit. The
  same title becomes the squash subject (`squash.build()`), where every `T#` violation is
  `verdict = FAIL` with **no repair loop** -- so an oversized title is only ever caught after the PR
  has already paid for review, both scans, `make ci`, and `/gh-review`, at the one step that cannot
  fix it (`0218705`). `reasona/squash.py`'s own `guard()` has no width check either, so this
  project currently enforces title width at **no stage at all**.
- `create_issue()` builds and files an issue title with no validation and no repair loop.
  `build_pr_title()` already sanitizes and (after PR 4) width-limits every title this pipeline
  builds, and the issue is filed with that exact string (`gh_pr.py`'s `issue_title = title`) -- but
  nothing re-derives that check independently the way `validate_pr_meta()` re-derives the PR's own,
  which is the same "the guard never trusts the builder" principle `squash.guard()` and
  `validate_pr_meta()` already apply everywhere else in this pipeline (`b856212`).
- `gh_pr.py`'s own `_TITLE_CC_RE` re-states the Conventional-Commits type set as a second literal
  (`(feat|fix|docs|style|refactor|test|chore|perf|build|ci|deps|revert)`) instead of building it from
  `squash.CC_TYPES` (imported three lines above it as `_CC_TYPES`, and already used for membership
  checks and prompt text). The comment directly above that import names the exact failure this
  duplication risks reintroducing: `deps`/`revert`/`style` were once accepted by `gh_pr.py` and
  rejected by `squash.py`, so a title could clear every check up through `/gh-review` and only die,
  unrepairable, at the one step that cannot fix it. `squash.CC_TYPES` changing again would silently
  reopen that exact gap, because nothing keeps the two type sets equal except that nobody has edited
  either since. `target-dev-plugins`' own `0374df5` closed the source-side counterpart of this by
  delegating its title-grammar check entirely to `squash_guard.py`.

### Group C -- teardown reporting (PR 7)

`reasona/plan_report.py` already ports half of the source's `scope_report.py`: `scope_divergence()`
flags a source file a unit changed without declaring it in its own `files:` (`ScopeReport.undeclared`,
keyed per unit). What it does not port is the half the source's own commit message calls "the part
worth acting on": a source file that two or more PR units actually touched while fewer than two of
them declared it in `files:` -- a pair the plan's implicit DAG edge (`check_plan.py`, built entirely
from declared `files:` intersections) could never have serialized, because it never saw the file in
either unit's declared list. This is not a hypothetical for reasona specifically: `orchestrate.py`
runs PR units concurrently in wave order (`_run_units_concurrently()`, `job>1`), and two units in the
same wave with no `depends_on` edge between them run in separate worktrees at the same time -- an
undeclared file both of them happen to touch is exactly the race the DAG's own edge inference exists
to prevent, and exactly the case it cannot see. Source commit `7c30b65` measured this on a real repo
at 53% of merged PRs touching an undeclared source file, one file shared by 21 PRs and declared by
none.

### Execution order

PR 1 stands alone -- a different module, a different half of the pipeline, no shared file with
anything else here. PR 2 and PR 3 both edit `gh_review.py`'s `run_gh_review()`; PR 3 depends on PR 2
because the backlog PR 3 adds is tracked across the SAME per-cycle loop PR 2 changes the entry of, and
splitting them keeps the sync fix revertible without also reverting the backlog. PR 4, PR 5, and PR 6
all touch `gh_pr.py` and chain in that order -- PR 5 reuses PR 4's width helper, and PR 6's regex fix
is a small, unrelated edit to the same file serialized onto the end of the chain purely to avoid two
PRs racing the same few lines. PR 7 stands alone, in a module (`plan_report.py`) none of the other six
touch. Three independent chains (`1`, `2->3`, `4->5->6`) plus one standalone PR (`7`) is the plan's
whole parallelism: any PR can run alongside any PR from a different chain.

## PR 1: Fold cycle NON_BLOCKING findings into plan-half DEV_FIX

**Items**:
- [ ] Thread this cycle's merged `NON_BLOCKING` list (`{item for r in review.reviewer_results for
      item in r.non_blocking}`, already computed in `orchestrate.py`'s review phase as
      `new_non_blocking` before it is folded into `st.unaddressed_non_blocking`) into `dev_fix()` and
      `_dev_fix_and_gate()` as a new keyword argument, alongside `blocking`.
- [ ] Add a `$non_blocking_block` placeholder to
      `reasona/plan/reference/prompts/rust-plan/dev_fix.md`, rendered only when the list is
      non-empty, instructing the dev role to close as many as fit at the same low risk as the
      BLOCKING findings above, in the same pass -- and stating explicitly that closing none of them
      is never a failure and never gates `RESULT`.
- [ ] Extend `roles.dev_fix_prompt()` to accept and render this list, matching the shape
      `findings_block`/`blocking` already use.
- [ ] Add an optional `NON_BLOCKING_CLOSED:` field to the dev RESULT block and `DevResult`
      (default `"none"`, same convention `conflict`/`escalated`/`scope` already use), parsed by
      `parse_dev_result()`. A dev turn that omits the line (an older prompt profile, or the dev simply
      not writing it) never blocks parsing -- this field is report-only, never part of
      `role_status`/`readable`.
- [ ] Only THIS cycle's non-blocking items go into the prompt -- never the full accumulated
      `st.unaddressed_non_blocking` backlog. Re-presenting the whole backlog every cycle would grow
      the prompt without bound and repeatedly re-ask for an item the dev already declined to close,
      which the source's own fold-in restricts the same way (`13f7905`: "the merged NON_BLOCKING list
      **from the same cycle**").
- [ ] `report.py`'s "Unaddressed NON_BLOCKING" section keeps reading `st.unaddressed_non_blocking`
      unchanged -- an item this cycle's dev closed is still accumulated there (PR 1 does not touch
      the accumulation), so the report continues to show everything ever raised, only now some of
      those entries were, in fact, addressed. Add one line under the section, when any cycle reported
      a non-"none" `NON_BLOCKING_CLOSED`, naming what closed -- so a reader is not told an item was
      "never folded in" when it was.

**Design / cross-PR notes**: `blocking_with_advisories` (the parameter `_dev_fix_and_gate()` already
takes) stays exactly what it is -- BLOCKING findings plus format-gate advisories, both of which DO
gate `RESULT`/`VERDICT` if left unaddressed at the wrong point in the loop. NON_BLOCKING is a third,
separate list threaded alongside it rather than merged into it, because merging would make a
non-gating suggestion indistinguishable from a gating finding at the one place (`dev_fix_prompt`'s
`findings_block`) that already tells the dev "resolve each, do not lose scope" -- language that must
stay true of BLOCKING and must not become true of NON_BLOCKING.

**Tests (positive + negative)**: a cycle with reviewer NON_BLOCKING items passes them to `dev_fix()`
in the same call as BLOCKING; a cycle with none passes an empty list and the prompt template renders
no non-blocking block at all; `parse_dev_result()` reading a RESULT block with and without
`NON_BLOCKING_CLOSED:` (defaulting to `"none"` when absent, matching `conflict`/`escalated`); the
report naming what closed when a cycle reports one, and staying exactly as it reads today when every
cycle reports `"none"`. On the negative path: a non-empty `NON_BLOCKING_CLOSED` never affects
`dr.result`/`role_status`/retry behavior; the full `st.unaddressed_non_blocking` backlog from an
earlier cycle never appears in a LATER cycle's prompt, only that cycle's own fresh items; a dev RESULT
FAIL with non-blocking items present is retried exactly as a dev RESULT FAIL without them is today
(*Errors*, unchanged).

**Rollback**: one new keyword argument threaded through three call sites, one template placeholder,
one optional parsed field. Reverting drops the argument and the placeholder; `dev_fix()` and the
report both keep working exactly as before this PR, since nothing downstream depends on the new field
being present.

## PR 2: Sync gh-review's auto-fix loop with origin/main

**Items**:
- [ ] Add `_sync_with_origin_main()` and call it at the top of the `status == "actionable"` branch in
      `gh_review.run_gh_review()`, **after** the cycle budget check and **before** `prompts` is built
      -- an exhausted `FixBudget.gh_review_cap()` returns `blocked` without ever fetching `base`,
      since syncing a tree this call is about to give up on anyway would merge commits it will never
      push. The sync itself: `git fetch <remote> --quiet`, then `git rev-list --count HEAD..<base>`; a
      nonzero count merges with `git merge --no-edit <base>`. `base` defaults to `origin/main` but is
      caller-supplied (matching `final_phase.sync_main()`/`is_up_to_date()`/`capture_changed_files()`),
      so `--base origin/develop --ship` syncs this loop against develop too.
- [ ] A clean merge (or nothing to merge, or a fetch that fails) falls through into the existing
      actionable-cycle body unchanged -- the fix dispatch that follows now runs against an
      already-current tree, so a bot re-flagging content this PR never touched (because `base` moved
      while this PR waited) does not happen on the NEXT poll, instead of costing a whole cycle to
      discover after the fact. A failed `git fetch` is a transient blip, not fatal: skip the sync for
      this cycle and retry on the next actionable cycle.
- [ ] A merge conflict is a different PR's changes overlapping this one's -- the plan DAG is supposed
      to prevent that, but when it still happens this loop does not own resolving it:
      `final_phase.run_sync_cycle()`'s dev dispatch (plus `parse_conflict_kind()`'s mechanical/
      substantive gate) already runs after this loop returns and already owns conflict resolution.
      Abort the merge (`git merge --abort`) and return, the same as "nothing to merge" -- **not** a
      terminal failure of this loop, and the cycle's fix budget is still spent as normal. Distinguish
      a genuine conflict (`_shell.conflicted_files()` non-empty) from a merge that failed before it
      started, e.g. a dirty tree from a prior dispatch that failed to commit/push (no `MERGE_HEAD`, no
      conflicted paths) or a non-conflict failure that does leave `MERGE_HEAD` set (a hook rejecting
      the commit, a killed merge) -- the latter two abort the merge too, then return a fatal
      `"dev agent error: sync with {base} failed: ..."` distinct from the deferred-conflict case.
      `git rev-list` itself failing is likewise fatal (`"dev agent error: git rev-list failed: ..."`).
- [ ] Run the sync check on every actionable cycle, not once per `run_gh_review()` call -- a second
      or third cycle can encounter the same base-move mid-run, and the fetch/rev-list pair is cheap
      relative to a full fix dispatch.

**Design / cross-PR notes**: the sync runs inside the `actionable` branch, never inside `continue`/
`terminal`/timeout handling, so a run that never needs a fix never pays for a fetch either -- syncing
is conditioned on there being work to do this cycle, matching the source's own placement ("before
touching any finding this cycle"), adjusted to run after this loop's OWN budget check rather than
before it (see Items above). The conflicted-paths check moves out of `final_phase.py` into a shared
`_shell.conflicted_files()` so both `_sync_with_origin_main()` and `final_phase.sync_main()` draw the
conflict/non-conflict line the same way; `final_phase.run_final_stage()` threads its own `base`
argument into `run_gh_review()` so both sync points agree on which branch is "current".

**Tests (positive + negative)**: `origin/main` ahead of `HEAD` merging cleanly before the fix dispatch
runs, verified by asserting the merge happens after the budget check and before `run_role_fn` is
called; `origin/main` unchanged skipping the merge (no `git merge` invocation) and proceeding straight
to the existing dispatch; a failed `git fetch` skipping the sync without failing the cycle. On the
negative path: the sync never runs once `FixBudget.gh_review_cap()` is already `0` (no `git fetch`
call recorded); a genuine conflict aborts the merge, does NOT fail the cycle, and the fix dispatch
still runs (deferred to `final_phase.run_sync_cycle()`, not resolved here); a dirty-tree or other
non-conflict merge failure aborts the merge and fails the cycle with a reason starting
`"dev agent error: sync with {base} failed:"`, distinguishable from the conflict case, from a
`git rev-list` failure, and from a `git push` failure, so a caller reading `GhReviewResult.reason` can
tell all of them apart.

**Rollback**: one new function (`_sync_with_origin_main()`), one call site inside an existing branch,
one extracted-but-behavior-preserving helper (`_shell.conflicted_files()`, replacing
`final_phase._conflicted_files()`), and one threaded `base` parameter. Reverting removes all of them;
the loop returns to dispatching fixes against whatever `HEAD` happens to be, exactly as today.

## PR 3: Sweep sibling occurrences, track deferred backlog

**Items**:
- [ ] Extend `_ci_fix_prompt()`/`_compliance_fix_prompt()`/`_bugbot_fix_prompt()` with one added
      instruction: treat the reviewer's/bot's `file:line` as a starting point, identify the
      underlying fact/pattern/defect it corrects, then `git diff --name-only origin/main...HEAD` sweep
      this PR's own changed files for the same thing stated or repeated elsewhere, and fix every
      occurrence found in this one pass -- not only the flagged line.
- [ ] Add a `_DEFERRED_LINE_RE`/`_parse_deferred_bullets()` pair mirroring the existing
      `_FIXED_LINE_RE`/`_parse_fixed_bullets()`, and extend `_FIXED_BULLETS_INSTRUCTION` (or add a
      sibling constant) asking the fixing dispatch to end its output with one
      `DEFERRED: <item, one line>` per non-blocking item from this cycle's bot bodies that it saw but
      did not close, alongside the `FIXED:` lines it already writes. Self-reported the same way
      `FIXED:` already is -- this project has no independent verifier for "was this actually fixed"
      today either, and adding one for the non-blocking case alone would be an asymmetry with no
      analogue elsewhere in this module.
- [ ] Add a `deferred_notes: list[str]` local, initialized empty before `run_gh_review()`'s `while`
      loop -- in-process scratch state, not a file, matching `cycles.jsonl`'s role for the review-cycle
      loop but scoped to this one call.
- [ ] When entering an actionable cycle with a non-empty `deferred_notes`, include it in the combined
      fix prompt (a line ahead of the CI/compliance/bugbot sections: "the following non-blocking items
      are also still open from an earlier cycle -- close what fits at the same low risk"), then replace
      `deferred_notes` with whatever this cycle's `DEFERRED:` lines report -- the backlog is always the
      fixer's own most recent account of what remains, never independently re-derived.
- [ ] When a poll classifies `terminal` (every gating signal passed) AND `deferred_notes` is
      non-empty AND `cycle < max_cycles`: spend one more cycle closing it. Dispatch the same `backend`
      role with a prompt built from `deferred_notes` alone (no CI/compliance/bugbot section, since
      none is failing), push, and re-poll from the top of the loop exactly as an ordinary actionable
      cycle does -- this is the one case `terminal` does not return immediately.
- [ ] `terminal` with an empty `deferred_notes`, or with `cycle >= max_cycles`, returns
      `passed=True` exactly as today. Budget exhaustion never turns a passing run into a failing one
      over backlog alone -- the items ride into `GhReviewResult.deferred_notes` (new field, default
      `[]`) unresolved, for the caller to see, never a reason to fail.
- [ ] The backlog-closing cycle spends from the SAME `review`-stage `budget` a content fix cycle does
      (`budget.spend("review")`, gated on `budget.can_spend("review")`, unchanged from the existing
      rule) rather than a separate, unbounded allowance. A push landing a commit is what the existing
      rule keys on, not what kind of finding produced it -- adding a second budget dimension for
      marginal, optional cleanup is not worth the added state, and if budget is genuinely too scarce
      for it, the items simply ride unresolved into the report exactly as the source's own design
      intends (`43687b4`: "never a reason to re-dispatch... just do not leave it unaddressed
      indefinitely" -- "indefinitely" bounded by the SAME budget everything else in this loop already
      is).

**Design / cross-PR notes**: the sibling sweep changes only prompt text -- no new state, no new
control flow -- so it is one unit with the backlog tracking rather than its own PR; both edit the same
three prompt-builder functions and the same fix-dispatch call site PR 2 already touches, and splitting
prose-only changes from the state they inform would serialize two PRs over the same few lines for no
independent value. The backlog itself is deliberately NOT derived by parsing bot-comment markdown for
a "Non-blocking" heading -- compliance/bugbot body formats are free text this project does not
control, and a heading-based parser would be exactly the kind of prose-driven cleaning
`squash_build.py`'s own docstring already names as the failure mode worth avoiding. Self-reporting via
`DEFERRED:` reuses a pattern (`_parse_fixed_bullets`) this module already trusts for the symmetric
case.

**Tests (positive + negative)**: a fix prompt for each of the three signal kinds carrying the sweep
instruction; `DEFERRED:` lines parsed into `deferred_notes` the same way `FIXED:` lines already are;
a subsequent actionable cycle's prompt including the standing backlog; a `terminal` poll with backlog
and budget remaining dispatching one more cycle instead of returning immediately; a `terminal` poll
with backlog and budget exhausted returning `passed=True` with `deferred_notes` populated; a
`terminal` poll with no backlog returning immediately, unchanged from today. On the negative path: a
non-empty `deferred_notes` never turns a `terminal` classification into a failure; the backlog-only
cycle counts toward `max_cycles` and `budget` exactly like any other; `_parse_deferred_bullets()`
returning `[]` (no `DEFERRED:` lines written) leaves `deferred_notes` empty rather than raising; the
sweep instruction never expands scope to files outside `git diff --name-only origin/main...HEAD`.

**Rollback**: one module, its prompt strings, and its tests. Reverting removes the sweep instruction
and the backlog local; the loop returns to fixing only the flagged line and returning immediately on
`terminal`, exactly as before this PR -- PR 2's sync step is untouched either way.

## PR 4: Enforce a PR title width limit before squash fails

**Items**:
- [ ] Rename `squash.py`'s `_display_width()` to `display_width()` (drop the leading underscore) and
      update its own call sites (`_wrap()`, `guard()`'s `B3` check) to the new name. It already crosses
      one module boundary in spirit -- `CC_TYPES` sits in `squash.py` specifically so `gh_pr.py` has
      one authority to import rather than a second list, per that constant's own docstring -- and this
      unit adds the second cross-module import under the same rule.
  - [ ] `gh_pr.py` imports it as `from reasona.squash import display_width as _display_width`,
        matching the existing `from reasona.squash import CC_TYPES as _CC_TYPES` import already
        there.
- [ ] Add `_TITLE_WIDTH_LIMIT = 100` to `gh_pr.py` -- the same value and the same unit (display
      columns) `squash.py`'s `_BODY_LINE_LIMIT` and the source's own default `--title-limit 100` use,
      so one number does not mean three things across this pipeline.
- [ ] Change `build_pr_title()` to truncate `subject` at a word boundary, if needed, so
      `f"{cc_type}: {subject}"` stays within `_TITLE_WIDTH_LIMIT` display columns -- reusing the same
      column-counting hard-split `squash.py`'s `_wrap()` already applies to a single overlong word, so
      one overlong token is handled identically in both places rather than two slightly different
      truncation rules. `_title_from_summary()` calls `build_pr_title()` internally already, so an
      LLM-proposed title is width-limited by the same one change, with no second call site to keep in
      sync.
- [ ] Add `P10` to `validate_pr_meta()`, checking `display_width(title) <= _TITLE_WIDTH_LIMIT`
      independently -- re-deriving the limit rather than trusting `build_pr_title()`'s own truncation,
      the same way P1-P7 already re-derive every other title/body rule rather than trusting the
      builder that (usually) already satisfies them.
- [ ] No change to `repair_pr()`'s retry structure. Every title `repair_pr()` is ever called with
      already passed through `build_pr_title()` (directly, or via `_title_from_summary()`), so it
      already satisfies `P10` by construction; `P10` exists in `validate_pr_meta()` to catch a FUTURE
      caller that constructs a title some other way, the same defense-in-depth P1-P3 already provide
      against a title that reaches `validate_pr_meta()` without having gone through the builder.

**Design / cross-PR notes**: extracting `display_width()` rather than duplicating the East-Asian-width
column count in `gh_pr.py` keeps the unit that "one line of git history" is measured in defined once,
which matters here specifically because `T2`/`B3`/`P10` all have to agree on what "100" means for a
squash subject, a squash body line, and a PR title to stay in the relationship the source's own
rationale states: "the squash subject IS this title."

**Tests (positive + negative)**: `build_pr_title()` given a subject that pushes the whole title past
100 display columns returning a title at or under the limit, truncated at a word boundary; a Korean
subject (wide glyphs) truncated by columns, not codepoints, matching `squash.py`'s own `_wrap()` tests
for the same property; `validate_pr_meta()` flagging `P10` on a hand-built oversized title passed in
directly (bypassing the builder); `_title_from_summary()`'s LLM-proposed title truncated the same way
a deterministic one is. On the negative path: a title already under the limit passing through
`build_pr_title()` unchanged (no truncation applied when none is needed); `P10` never firing on any
title `build_pr_title()`/`_title_from_summary()` produced; `squash.guard()`'s own `T1`/`T2` behavior
unchanged by the rename (asserted by the existing `test_squash.py` suite continuing to pass
unmodified); `display_width()` (public name) and any remaining internal use inside `squash.py`
agreeing on every input the existing width tests already cover.

**Rollback**: one rename (mechanical, no behavior change on its own), one new constant, one guarded
truncation inside an existing builder, one new independent check. Reverting `build_pr_title()`'s
truncation and `P10` returns exactly to today's behavior; the `display_width()` rename can be kept or
reverted independently, since nothing besides its two call sites (one pre-existing, one new) depends
on the name.

## PR 5: Validate and repair the issue title independently

**Items**:
- [ ] Add `validate_issue_meta(*, title: str, body: str) -> list[str]`, re-deriving four checks the
      same way `validate_pr_meta()` re-derives P1-P7: `I1` (title matches the same CC-prefix/no-`#N`/
      no-trailing-period/width rules `P1`-`P3`+`P10` already check -- reusing those same regexes and
      `display_width()`, since an issue title and a PR title are, in this pipeline, already the exact
      same string), `I2`/`I3`/`I4` (the body carries `## 배경`, `## 변경 사항`, `## 검증` respectively,
      the three headings `build_issue_body()` already emits in that order).
- [ ] Add `repair_issue()`, mirroring `repair_pr()`: `gh issue edit <num> --title <title> --body
      <body>`, re-validate with `validate_issue_meta()`, up to `MAX_PR_REPAIR_ATTEMPTS` (reused,
      unchanged constant -- one repair-attempt budget for both PR and issue repair, since both are the
      same kind of bounded, best-effort `gh ... edit` loop) attempts, returning `(bool, str)` the same
      shape.
- [ ] Wire it into `run_gh_pr()`: immediately after `create_issue()` succeeds, run
      `validate_issue_meta()` on `issue_title`/`issue_body`; on any violation, call `repair_issue()`
      before continuing to branch rename / PR creation. Still failing after the repair attempts is
      reported in `GhPrResult.reason` (`f"issue-meta violation persisted: {violations}"`) and does
      **not** abort the run -- the PR itself is still worth creating even with an imperfect issue, so
      this failure is recorded, never `blocked`.
- [ ] Since `issue_title` is already exactly `title` (`gh_pr.py`'s own `issue_title = title`) and PR 4
      makes `title` satisfy `I1`'s width component by construction, `I1` firing in practice means the
      title violated one of P1-P3's rules some other way -- this unit's own value is the independent
      check existing, not a title shape this project expects to see often; the check exists for the
      same reason `validate_pr_meta()`'s P1-P3 exist despite `build_pr_title()` already sanitizing.

**Design / cross-PR notes**: `I2`-`I4` are close to redundant with `build_issue_body()`'s own fixed
skeleton -- exactly as close as `P4`-`P7` are to `build_pr_body()`'s. Both pairs exist anyway, for the
one case the deterministic builder does not cover: `generate_pr_summary()`'s LLM-produced `summary`
fills the sections with model-written text, and nothing today re-confirms that text still carries the
three headings after the model has had a turn with it. This is the same justification
`validate_pr_meta()`'s own module docstring already gives for re-deriving P1-P7 rather than trusting
`build_pr_body()`.

**Tests (positive + negative)**: `validate_issue_meta()` flagging each of `I1`-`I4` independently on a
title/body built to violate exactly one; a violation triggering `repair_issue()`, which calls
`gh issue edit` and re-validates; `run_gh_pr()` continuing to branch rename / PR creation after a
successful issue repair; a still-failing issue after `MAX_PR_REPAIR_ATTEMPTS` recorded in
`GhPrResult.reason` without blocking the rest of the unit. On the negative path: a clean issue (the
common case, `create_issue()`'s output already satisfying all four) never calls `gh issue edit` at
all; an issue-repair failure never sets `GhPrResult.passed = False` on its own; `repair_issue()`'s
attempt count is independent of, and does not consume, `repair_pr()`'s own budget for the same unit;
the PR's own `title`/`body` are untouched by an issue repair (the two are separate `gh` objects even
though they started from the same strings).

**Rollback**: one new function, one new call site inside `run_gh_pr()`, reusing an existing constant.
Reverting removes the post-creation check; an issue is filed and never re-validated, exactly as
before this PR -- the PR's own P1-P10 checks (PR 4) are unaffected either way.

## PR 6: Build the PR title's type regex from squash's CC_TYPES

**Items**:
- [ ] Replace `_TITLE_CC_RE`'s hardcoded alternation with one built from `_CC_TYPES`
      (`re.compile(r"^(" + "|".join(sorted(_CC_TYPES)) + r")(\([a-z0-9._/-]+\))?:\s+\S")`), the same
      construction `squash.py`'s own `_TITLE_RE` already uses over the same set, so the two regexes
      stay textually derived from one source rather than independently typed out.
- [ ] Do not otherwise change `_TITLE_CC_RE`'s shape -- the scope clause, the trailing
      `:\s+\S` (a type/scope prefix with a non-empty subject), and its use inside `validate_pr_meta()`
      (`P2`) are unaffected; only where the type alternation's TEXT comes from changes.
- [ ] Sort `_CC_TYPES` before joining. A `frozenset`'s iteration order is not guaranteed stable across
      Python versions/runs, and an unsorted alternation would make the compiled pattern's source
      (though not its matching behavior) nondeterministic between runs -- a reproducibility property
      worth keeping even though it costs nothing here.

**Design / cross-PR notes**: this is the same fix `0374df5` applied on the source side, adapted to
reasona's shape -- the source delegates the WHOLE check to `squash_guard.py` (it has no PR-side
grammar check of its own to keep in sync); reasona's `validate_pr_meta()` deliberately keeps its
own independent re-derivation (per PR 4/PR 5's "the guard never trusts the builder" principle), so the
fix here is narrower: derive the ALTERNATION from the one authority, not eliminate the second check
entirely.

**Tests (positive + negative)**: `_TITLE_CC_RE`'s compiled pattern containing every member of
`_CC_TYPES` and no other alternative, asserted by iterating `_CC_TYPES` rather than by re-typing the
list a third time into the test; a title using each of the twelve types validating cleanly through
`validate_pr_meta()`; a title using a type NOT in `_CC_TYPES` (a made-up one) still rejected as `P2`.
On the negative path: `test_squash.py`'s existing `CC_TYPES`-driven tests unaffected (the constant
itself does not move); a hypothetical future member added to `squash.CC_TYPES` accepted by
`_TITLE_CC_RE` with no second edit required -- covered by a test that monkeypatches `_CC_TYPES` with
an extra member and asserts `_TITLE_CC_RE` matches it without touching `gh_pr.py` again.

**Rollback**: one regex construction line. Reverting returns to the literal alternation, which remains
correct today (the two lists happen to agree) and only regresses if `squash.CC_TYPES` changes without
a matching edit here -- the exact drift this PR exists to make impossible rather than merely unlikely.

## PR 7: Report source files two or more PRs touched, undeclared

**Items**:
- [ ] Add `cross_unit_conflicts(outcomes) -> dict[str, list[str]]` (path -> sorted `stage_name`s) to
      `reasona/plan_report.py`: build `touched_by: dict[str, set[str]]` from every measured
      outcome's `changed_files` (source-ext only, same `_SOURCE_EXT`/measurement gate
      `scope_divergence()` already uses -- only outcomes with a non-empty `changed_files` count) and
      `declared_by: dict[str, set[str]]` from each outcome's `unit.files`; return the paths where
      `len(touched_by[path]) >= 2` and `len(declared_by.get(path, set())) < 2`.
- [ ] Add a `conflicts: dict[str, list[str]]` field to `ScopeReport` (or a sibling dataclass, whichever
      keeps `scope_divergence()`'s existing per-unit `undeclared` field and this new cross-unit field
      independently readable -- they answer different questions and a caller may want either without
      the other), populated by a call to `cross_unit_conflicts()` alongside the existing per-unit walk
      in `scope_divergence()`, over the SAME `outcomes` pass rather than a second iteration.
- [ ] Render a `conflict:` line in `render()`, parallel to the existing `scope:` line, when
      `conflicts` is non-empty: "N source file(s) touched by 2+ PRs while fewer than 2 declared them
      (the plan DAG could not have serialized these)", followed by one line per path naming the PRs
      that touched it. Omit the line entirely when `conflicts` is empty, matching how the `scope:`
      line already omits its per-unit detail when clean.
- [ ] Leave `scope_divergence()`'s existing per-unit `undeclared` behavior untouched -- a file can
      appear in BOTH reports at once (each of the two units individually under-declared it, AND
      together they form a cross-unit conflict); this PR adds a second lens over the same
      `changed_files`/`files:` data, not a replacement for the first.

**Design / cross-PR notes**: "declared" here means the SAME thing `check_plan.py`'s implicit DAG edge
already means -- membership in a unit's own `files:` list -- not the explicit `depends_on` graph. A
pair of units CAN carry an explicit `depends_on` edge for a reason unrelated to this file (ordinary
plan sequencing) and still be the exact case this report exists to catch, because the edge that
matters for concurrency safety is the one `check_plan.py`'s advisory tries to infer from shared
`files:`, and inferring nothing is inferring nothing regardless of what other edges happen to exist.
Reusing the same criterion keeps the pre-execution advisory (`check_plan.py`, what the DAG COULD infer
from the plan alone) and this post-execution report (`plan_report.py`, what units ACTUALLY touched)
answering the identical question from opposite ends of a run, so a reader who understands one
understands the other.

**Tests (positive + negative)**: two units in `outcomes` whose recorded `changed_files` share a path
neither declared -- reported as a conflict naming both `stage_name`s; the same pair where ONE of them
declared the path -- still reported (fewer than two declared, per the stated rule); the same pair
where BOTH declared it -- not reported (the DAG could have inferred the edge); a single unit touching
an undeclared path with no second unit sharing it -- reported by `scope_divergence()`'s existing
per-unit check but NOT by `conflicts` (needs two touchers, not one); `render()` omitting the
`conflict:` line entirely when `conflicts` is empty, and the existing `scope:` line's own output
byte-for-byte unchanged when `conflicts` is added but empty. On the negative path: a unit with no
recorded `changed_files` (never reached the merge step) excluded from both `touched_by` and
`declared_by`, exactly as `scope_divergence()` already excludes it from `measured_units`; a path
outside `_SOURCE_EXT` (docs/config) never entering `touched_by` regardless of how many units touched
it; `build()`'s existing exception-wrapping (`except Exception`) still catching a failure in the new
code path the same way it already catches one in the old.

**Rollback**: one new function, one new field, one new render branch, all additive inside a module
whose contract is already "report and never block". Reverting removes the `conflict:` line and the
`conflicts` field; `scope_divergence()`'s per-unit report is untouched either way, since PR 7 adds a
second computation over the same inputs rather than modifying the first.
