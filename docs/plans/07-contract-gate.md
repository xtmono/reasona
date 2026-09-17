---
plan: contract-gate
index_family: arabic
pr_units:
  - index: 1
    title: "Apply PR description fixes through the orchestrator"
    type: feat
    depends_on: []
    files:
      - reasona/agent/role_prompt.py
      - reasona/pr_cycle.py
      - reasona/gh_pr.py
      - reasona/final_phase.py
      - reasona/fix_account.py
      - reasona/cycle_gate.py
      - docs/ARCHITECTURE.md
      - docs/plans/07-contract-gate.md
      - tests/agent/test_role_prompt.py
      - tests/test_pr_cycle.py
      - tests/test_gh_pr.py
      - tests/test_final_phase.py
      - tests/test_fix_account.py
      - tests/test_cycle_gate.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/agent/test_role_prompt.py tests/test_pr_cycle.py tests/test_gh_pr.py tests/test_final_phase.py tests/test_cycle_gate.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -n 'gh pr edit' reasona/agent/role_prompt.py"
        expect: exit_nonzero
  - index: 2
    title: "Give the final audit the PR's title and description"
    type: feat
    depends_on: [1]
    files:
      - reasona/final_phase.py
      - docs/ARCHITECTURE.md
      - tests/test_final_phase.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/test_final_phase.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
  - index: 3
    title: "Hold a unit's merge when it rewrote the plan contract"
    type: feat
    depends_on: [2]
    files:
      - reasona/plan_contract.py
      - reasona/final_phase.py
      - reasona/orchestrate.py
      - reasona/gh_review.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_plan_contract.py
      - tests/test_final_phase.py
      - tests/test_orchestrate.py
      - tests/test_gh_review.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/test_plan_contract.py tests/test_final_phase.py tests/test_orchestrate.py tests/test_gh_review.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "grep -n 'def diff_contract' reasona/plan_contract.py"
        expect: exit0
  - index: 4
    title: "Resolve a held unit from run-plan"
    type: feat
    depends_on: [3]
    files:
      - reasona/cli.py
      - reasona/orchestrate.py
      - reasona/final_phase.py
      - reasona/ledger.py
      - reasona/plan_contract.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_cli.py
      - tests/test_orchestrate.py
      - tests/test_final_phase.py
      - tests/test_ledger.py
      - tests/test_plan_contract.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q tests/test_cli.py tests/test_orchestrate.py tests/test_final_phase.py tests/test_ledger.py tests/test_plan_contract.py"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-4-3
        cmd: "grep -oE -- '--(accept|reject)-plan-change' reasona/cli.py | sort -u | wc -l | tr -d ' '"
        expect: stdout_matches
        pattern: "^2$"
---

# Plan 7: contract gate

A unit states two things to a human that its code diff does not carry: the pull request's own title and
description, and the plan document it implements. An agent writes both today. `role_prompt.fix_task()`
tells `dev` to correct a description with `gh pr edit`, and a fix commit may edit any part of the plan
document, which the squash merge carries to the trunk unread.

This plan gives the first to the orchestrator (PR 1 for the write, PR 2 for the read) and puts a check
before the merge for the second (PR 3, PR 4). When a unit changed what a human decided, the merge waits
for a human; smaller changes merge and are reported. Which change falls on which side is enumerated in
one place, the tier table in PR 3's first Item, and nowhere else; `[key: contract-tiers]` records the
choice and the measurement behind it. The human answers with a re-run that accepts or rejects that exact
change (PR 4, `[key: hold-resolution]`). The check has no off switch: `no_merge` already stops every unit
at an open PR before any merge is attempted (`[key: gate-switch]`).

PR 1 and PR 2 also come first for a reason outside this plan. Plan 100 (`100-agent-containment`) removes
the GitHub credentials from every agent process, which breaks both the `gh pr edit` path and the audit's
own live read of the PR for good, so plan 100's first PR depends on both PR 1 and PR 2 here
(`[key: pr-description-fixes]`). Each of the two stands on a reason
inside this repository regardless: PR 1 on the fix prompt contradicting `role_preamble._DEV_EXTRA`, which
forbids that dispatch every `gh` command, and PR 2 on the audit's otherwise unsanctioned live read.

## Background

### What a unit states outside its code

**The PR's own title and description.** GitHub writes are the orchestrator's by construction, with one
exception: `gh pr create` and `gh pr merge` run only in `final_phase.py` and `gh_pr.py`, and no prompt
under `reasona/reference/prompts/` or `reasona/plan/reference/prompts/` tells an agent to run `gh` or
`git push`. The exception is the fix prompt `role_prompt.fix_task()` builds when it is given a PR URL: a
finding about the PR's own title or description is to be corrected on the PR itself with `gh pr edit` and
accounted for on its own `fixed:`/`not fixed:` line, and `final_phase.pr_meta_fingerprint()` counts the
changed description as the fix landing. That instruction also contradicts `role_preamble._DEV_EXTRA`,
which forbids the same dispatch every `gh` command.

The final audit reads the live PR too. `run_final_audit()` appends only `[Current PR unit]` and
`[Worktree]` to the audit prompt, and `final_audit.md` scopes the audit to the worktree's diff and names
no PR metadata, so a finding the audit raises about the description can only have come from a `gh` call
the audit agent made itself under its bypass flags.

**The plan document it implements.**

- *Its own `files:` and section.* `pr_cycle._current_unit_manifest()` re-reads the unit's `files:` and
  `## PR <N>:` section from the unit's own worktree every cycle, so a fix can widen its scope and the next
  cycle's scope check sees it. It trusts a newly added file only when the unit's own diff touches it. The
  section is re-read without a check, and it is the text review and compliance judge the diff against.
  That flexibility stays; what this plan adds is a check before the merge.
- *Any other part of the document.* The document is a tracked file in the unit's worktree, so a fix commit
  can edit other units' entries, the Open decisions section, or the background, and the squash merge
  carries the edit to the trunk. `open_decisions.undecided_entries()` runs when a run starts, not when a
  unit merges.
- `pr_cycle._manifest_fingerprint()` hashes a unit's `files:` and section, but only to reset recurrence
  state and to re-review a resumed PR (`_manifest_changed()`); nothing blocks on it. **Its two sides are
  asymmetric, and this bullet is where that fact is defined — everything below refers here rather than
  restating it.** The STORED side is snapshotted by `pr_cycle._snapshot()` from the `files`/`pr_section`
  locals that `_current_unit_manifest()` reassigns from the unit's own WORKTREE at the top of every review
  cycle and every scan cycle, so it does observe a worktree edit. The COMPARED-AGAINST side is
  `_process_unit()`'s `up.unit.files`/`up.unit.section`, which come from the run's startup `plan_text`.
  The consequence: a resumed unit is reviewed again when the edit was in its OWN `files:` or section AND
  landed before the last review/scan snapshot, and is not when it was anywhere else (another unit's entry,
  an Open decisions entry, the background) or arrived after that snapshot, as an edit by the final-audit
  or gh-review fix path does.

The acceptance criteria the ship gate runs were a third case and are settled: they used to live in the
unit worktree's gitignored `.reasona/`, where an edit appeared in no diff, and now live under
`ledger.unit_dir()` in the repository checkout (shipped 2026-09-16, `e93cfed`). An agent can still reach
that directory — nothing confines it until plan 100's sandbox — but this run's gate reads the criteria the
unit started with, and an edit no longer hides in a gitignored path.

### Measured frequency (target-repo, 2026-08-16 to 2026-09-15, non-normative)

Every first-parent commit on the trunk that modified an existing plan document was parsed before and after
with `plan_compile._parse_manifest()` and compared per unit. 16 plans ran; 190 code PRs merged (two
dependency bumps excluded).

| Outcome | PRs |
|---|---|
| Edited the plan at all | 24 |
| Only added files to its own unit's `files:` | 16 |
| Any other change (the check as first proposed would block) | 8, across 5 of the 16 plans |
| Under the two-tier rule of PR 3, blocking | 3 |

The blocking cases, by shape:

- A unit rewrote six later units' specifications (a security condition, two new Items) and changed a
  **decided** Open decision from (i) to (i)+(ii).
- A unit replaced one of its own Items ("add a new function") with another ("reuse the existing one"),
  removed a file and added an acceptance criterion.
- A hand-made recovery PR moved an Item from one unit to another.

The remaining cases in the row above added Items for files the unit also added, or explained those files
in Design or Rollback prose. Blocking them would have stopped plan 52 four times in one run.

### What already stands before the merge

`final_phase.unmergeable_reason()` asks `gh_review.review_pending()` first and blocks a unit whose PR waits
on a required approving review, naming the decision and the next step (shipped 2026-09-16, `7f4065c`).
That is the repository's own human gate, set on GitHub and binding on every tool that merges. PR 3's check
is a second, reasona-side hold for a case GitHub has no rule about; where it sits in `run_final_stage()`
is defined by PR 3's own placement Item, which is also the only place that fact is stated.

## PR 1: Apply PR description fixes through the orchestrator

**Items**:

- [ ] In `role_prompt.fix_task()`, replace the `gh pr edit` instruction. When the prompt is given a PR URL, it
      carries the PR's current title and body and asks `dev` to return a corrected title and body in a
      delimited block of its final message, for findings about the description only. The prompt no longer
      names `gh`, so it no longer contradicts `role_preamble._DEV_EXTRA`'s ban on every `gh` command. The
      paragraph's second obligation survives the rewrite word for word: a description finding is still
      accounted for on its own `fixed:`/`not fixed:` line like any other finding, because
      `fix_account.reconcile()` keys `unaccounted` by `Finding.key()` and would otherwise count every
      description finding as silently unaccounted.
- [ ] After a fix dispatch whose prompt carried a PR URL, parse that block from the dispatch's result. When
      one is present, apply it outside the agent with `gh_pr.repair_pr()`, which validates the PR's post-edit
      state with `validate_pr_meta()`. Apply it before the post-fix `pr_meta_fingerprint()` read, so a
      description fix still counts as landed. The issue number `repair_pr()` needs is resolved live from the
      checked-out `issue/<N>-<slug>` branch, the way the PR URL is resolved live today. When it cannot be
      resolved, or `repair_pr()` fails, the block is not applied and the reason is added to the next fix
      cycle's dispatch as an addendum; the finding stays open.
- [ ] Apply the block at every dispatch site that passes a PR URL to `fix_task()`, found by reference — today
      the final-round fix loop in `final_phase.py`, which reaches `fix_task()` through
      `pr_cycle._build_fix_prompt()`.
- [ ] Update the comment above the instruction in `fix_task()`, the `pr_url` paragraph of the `pr_cycle`
      docstring that describes it, and `pr_meta_fingerprint()`'s docstring, which name a `gh pr edit` run by
      `dev`. Update `fix_task()`'s own docstring paragraph stating that this loop parses no RESULT block from
      dev's result — after this PR it parses one, for the description block only, and the paragraph must say
      what is and is not trusted from it. Add a `docs/ARCHITECTURE.md` section for the change.

**Design / cross-PR notes**: The failure this prevents is the one `fix_task()`'s own comment records: a
finding about the description that no fix could reach, re-reported until the escalation budget ran out.
Plan 100's first PR brings it back by removing the GitHub credentials from every agent process, under
`yolo` as well. Moving the write to the orchestrator keeps that removal unconditional
(`[key: pr-description-fixes]`).

Parsing a block from dev's result is a narrow exception to this loop's "trust nothing dev says" rule, not a
retreat from it. The block is data the orchestrator validates (`validate_pr_meta()`) and applies itself; no
claim in it about what was fixed is believed, and the next cycle's reviewer still re-runs against the
resulting PR. The orchestrator already writes the PR's title and body (`repair_pr()`), so this PR adds a
reader of the agent's result, not a second writer. `dev` still decides what the corrected description says.

No code in this PR depends on another PR of this plan. PR 2 carries the edge to it, for the shared files
rather than for a contract — see PR 2's own note.

**Tests (positive + negative)**: `gh` stubbed at the call seam.

Positive: a fix prompt given a PR URL carries the PR's title and body with the block instruction, keeps the
`fixed:`/`not fixed:` accounting demand for description findings, and does not name `gh pr edit`; a `dev`
result with a valid block calls `repair_pr()` once with that title and body, and the fix counts as landed
through the fingerprint; a description finding accounted for on its own line leaves `fix_account`'s
`unaccounted` list empty.

Negative: a `dev` result without the block makes no `gh pr edit` call and no `repair_pr()` call; a block
whose `repair_pr()` fails, and a block on a branch with no issue number, apply nothing and put the reason in
the next cycle's dispatch as an addendum; a fix prompt without a PR URL carries no title, body or block
instruction.

**Rollback**: Revert the commit. `dev` runs `gh pr edit` itself again, which works only while agent processes
hold GitHub credentials, so revert plan 100's first PR first if it has merged.

## PR 2: Give the final audit the PR's title and description

**Items**:

- [ ] Give the final audit the PR's current title and body. `run_final_audit()` reads them once per audit
      cycle with the orchestrator's own `gh` call (the read `pr_meta_fingerprint()` already makes) and adds
      them to the prompt trailer beside `[Current PR unit]` and `[Worktree]`. When the read fails, the trailer
      says the description could not be read, so the audit has no reason to run `gh` itself.
- [ ] The same trailer states that the title and body it carries are themselves auditable: the audit may
      raise a finding about the PR's own description — an inaccurate summary, a reference to something that
      does not exist, a change the description never mentions — and reports it the way it reports any other
      finding. Without that sentence the audit has the data and no sanction to use it: the packaged
      `final_audit.md` scopes the audit to the worktree's diff and names no PR metadata.
- [ ] Update `run_final_audit()`'s docstring and the `docs/ARCHITECTURE.md` passage that lists what the audit
      prompt carries.

**Design / cross-PR notes**: `final_audit.md` names no PR metadata, so today a description finding from the
audit can only come from a `gh` call the audit agent made itself under its bypass flags. Plan 100's first PR
removes the credential that call needs, so the audit has to be handed both the metadata and the
sanction to judge it; that is why plan 100's first PR depends on this PR as well as on PR 1
(`[key: pr-description-fixes]`).

The sanction goes in the trailer, not in the prompt files. `prompt_profile.resolve_prompt()` resolves
`final_audit.md` from the project `.reasona/prompts/<profile>/` layer, then the global one, then the
packaged copy, so an operator override never receives an edit made to the packaged file — and there are two
packaged copies (`python-dev`, `rust-dev`) to keep in step. The trailer is appended by
`run_final_audit()` itself and reaches every profile, overridden or not.

This PR does not need PR 1's block: PR 1 changes how a description fix is WRITTEN, this one changes what the
audit READS, and either half works with the other reverted. The `depends_on` edge on PR 1 exists only
because both edit `final_phase.py`, `docs/ARCHITECTURE.md` and `tests/test_final_phase.py` — stated
explicitly rather than left to reasona's implicit shared-`files` serialization.

**Tests (positive + negative)**: `gh` stubbed at the call seam.

Positive: the audit prompt carries the title and body the stub returns, in the trailer beside
`[Current PR unit]` and `[Worktree]`, together with the sentence naming them auditable; with a stubbed audit
agent that makes no `gh` call, a title/description finding raised from the trailer alone reaches the fix
loop as a MUST_FIX; the metadata is read once per audit cycle, not once per finding; an operator override
of `final_audit.md` still receives the trailer.

Negative: a failed metadata read puts the "could not be read" line in the trailer and raises nothing; with
no PR URL resolvable the trailer carries no metadata lines and no auditable sentence, and the audit still
runs.

**Rollback**: Revert the commit. The audit prompt loses the metadata lines and the audit agent reads the live
PR itself again, which works only while agent processes hold GitHub credentials, so revert plan 100's first PR
first if it has merged.

## PR 3: Hold a unit's merge when it rewrote the plan contract

**Items**:

- [ ] Add `reasona/plan_contract.py` with `diff_contract(base_text, head_text, unit_index)`, returning the
      changes as two lists, `blocking` and `reported`. Every entry carries a one-line description for a
      human AND a canonical IDENTITY for a machine — defined here and nowhere else in this plan: its table
      row (the category), the location it changed (unit index and field, section, heading, decision key),
      and a digest of that location's normalized value on EACH side of the diff, base and head, with an
      absent side (a location added, or removed) recorded as a tombstone no value digest can equal. Both
      sides belong to the identity because the head side alone cannot tell A→B apart from a later C→B, nor
      a removal the operator read from a removal of something else written since: what a human accepts is
      a delta, not a destination. Two edits to one location therefore produce two different identities,
      which is what lets PR 4 bind an acceptance to the exact delta the operator read rather than to a
      description that any later edit of the same location would reproduce. The table below is the single
      authority for which list a change goes to, and it partitions the whole document — every region is named by exactly one row, and
      the last row is what makes that true by construction:

      | Change between base and head | Tier |
      |---|---|
      | This unit's `files:`: entries added or removed | reported |
      | This unit's Items: an entry added | reported |
      | This unit's Items: an entry removed or its text changed | **blocking** |
      | This unit's section body outside Items (Design, Tests, Rollback) | reported |
      | This unit's acceptance: a criterion with a new `id` | reported |
      | This unit's acceptance: a criterion removed or changed | **blocking** |
      | This unit's manifest `index`, `title`, `type`, `depends_on` or `profile` | **blocking** |
      | Any `## PR <index>: <title>` heading line: its index, its title, or an index appearing twice | **blocking** |
      | Another unit's manifest entry or section body; a unit added or removed | **blocking** |
      | An Open decisions entry added, removed or changed | **blocking** |
      | The H1 line, or the prose between it and the first `##` | **blocking** |
      | Any other `##` heading line or its body — `## Background` with its `###` subsections, the `## Open decisions (human)` heading itself | **blocking** |
      | A frontmatter key other than `pr_units`, including one added or removed | **blocking** |
      | Either side unparseable — `plan_compile._parse_manifest()` returns `None`, a manifest index has no `## PR <index>:` heading, or a heading has no manifest entry | **blocking** |
      | Any difference the parser cannot attribute to a row above | **blocking** |

      An Item is a `- [ ]`/`- [x]` bullet under the section's `**Items**` label together with its indented
      continuation lines. Entries compare by text with whitespace normalized and the checkbox state
      ignored, so ticking an Item is no change.
- [ ] Parse the heading line set independently of `plan_compile._sections_by_index()`. That function starts
      each section at `m.end()` and stores one value per index, so it discards every heading's title and
      keeps only the last of a repeated index — neither a retitled heading nor a duplicated index would be
      visible through it. `plan_contract` walks `plan_compile._PR_HEADING_RE` itself and keeps the ordered
      `(index, title)` pairs, so the heading rows above have something to compare. Section bodies,
      manifests and Open decisions entries still come from `plan_compile` and `open_decisions`.
- [ ] Fail closed on a document that does not parse. A `None` from `_parse_manifest()` on either side, a
      manifest index with no heading, or a heading with no manifest entry, is reported as one blocking
      change naming the parse failure — never a skip, never an exception out of the final stage. The text
      being compared is agent-editable, so an unparseable head is itself the change a human needs to see.
      An unparseable BASE is held deliberately, not as a side effect: nothing can be attributed to the
      unit when the baseline does not parse, so the check reports what it cannot judge instead of guessing,
      and the operator accepts it like any other hold.
- [ ] Run the check in `final_phase.run_final_stage()` on the last stretch before the merge: AFTER the
      pre-merge push gate (the `remote_head()` comparison and the `git push origin HEAD` it guards) and
      after the post-push `gh_review.run_gh_review()` watch, which re-enters the round rather than falling
      through when it commits a fix of its own; BEFORE the `ledger.stop_requested()` check and
      `await_merge_readiness()`. The placement is load-bearing, not incidental: every earlier step in the
      phase only MIRRORS its commits with `push_backup()`, so a final-audit or gh-review fix that edits the
      plan is local-only until that gate pushes it. Held before the gate, the PR on GitHub would not carry
      the change the hold's comment asks a human to read, and the manual accept path — merging that PR —
      would drop exactly the edit it was supposed to accept. After the gate, the held `HEAD` is the PR's
      own remote head. The document is compared as committed at `git merge-base HEAD <base>` and at `HEAD`
      in the unit's worktree, so the check judges exactly what the merge would carry, gh-review fixes
      included. `orchestrate._process_unit()` passes the plan's repository-relative path through. The push gate is a
      precondition for the COMMENT, not for the check: under `no_merge` the phase returns at its open PR
      before that gate, so the check still runs and both lists go into the `PR_OPEN` reason and into
      `PlanRunResult.render()`'s line for the unit, while no PR comment is posted — the head is still
      local-only and a comment would name a sha the PR does not carry — and nothing is held, since the
      run is already stopping at the open PR that `[key: gate-switch]` rests on. An operator inspecting
      before merging by hand is exactly who the lists are for. The two absence cases differ and are
      handled separately:
      - absent at BOTH the merge base and `HEAD` — nothing to compare, the check is skipped with a console
        line. This is the ordinary shape of a plan still local to the operator's checkout, which
        `orchestrate.plan_upstream_warning()` warns about and does not block;
      - absent at the merge base but present at `HEAD` — the unit added the plan document on its own
        branch, the largest contract change there is. The whole document goes to `blocking`, with the same
        reason, PR comment and ways out as any other blocking list.
- [ ] With `blocking` non-empty, return `_blocked()` with a reason that lists the blocking changes and the
      two ways out below. The unit is `blocked`; its dependents wait, as for every other block.
- [ ] With either list non-empty, post one PR comment listing both tiers, through a comment helper
      extracted from `gh_review._post_reply()`'s `gh api .../comments` call. The marker-and-dedupe
      behaviour is a PARAMETER of that helper, not part of it: given a marker, the helper lists the PR's
      existing comments first and posts nothing when that marker is already there; given none, it posts
      blind and best-effort exactly as `_post_reply()` does today. `_post_reply()` calls it without a
      marker, so gh-review's fix replies — keyed by review anchor and short sha, and meant to post once per
      fix rather than once per head — gain no marker line and are never suppressed. This check passes a
      marker naming the head sha, so a re-run at the same head posts no second comment. The state lives on
      the PR, not in the ledger, so this PR adds no ledger field. With only `reported` changes the merge
      proceeds, and `orchestrate.PlanRunResult.render()` lists them under the unit's line.
- [ ] README, beside the "Putting a person before the merge" subsection: what the check blocks and reports
      (pointing at the table above, not restating it), and the two ways out:
      - accept: merge the PR on GitHub — by the placement above, the held head is the PR's own head, so
        the merge carries the change that was read; a re-run finds it merged and continues with its
        dependents;
      - reject: in the unit's worktree, restore the plan document from the base, commit, and re-run. The
        restore clears the hold; whether it also orders a new review depends on where the edit was
        (Background, `_manifest_fingerprint()`), so read the PR before letting it merge.
- [ ] ARCHITECTURE: the check, its place in the final stage, and why ship-plan's merge path does not run
      it (its PR is the plan document itself, authored through make-plan).

**Design / cross-PR notes**: The merge base, not the run's start, is the baseline. The unit branch syncs
with the trunk during the final stage, so plan edits other units already merged sit below the merge base
and are not charged to this unit; each of them passed this check when it merged.

The check reads git objects, not the working tree, so an uncommitted edit neither triggers nor escapes it.
The acceptance criteria the ship gate runs come from the run directory the unit's start wrote, outside
every unit worktree, so an acceptance edit in the unit branch cannot weaken this run's gate; this PR stops
it reaching the trunk. (PR 4 makes the accepted text the source of those criteria, for the one unit an
operator resolves with `--accept-plan-change` — its own Items state that.)

`plan_contract` imports `open_decisions._entries()` and `plan_compile._parse_manifest()`,
`_sections_by_index()` and `_PR_HEADING_RE` as they are, rather than widening either module's public
surface: `undecided_entries()` filters out exactly the decided entries a diff has to compare, and no
public splitter exists for the rest. Cross-module use of a private helper is this repository's existing
practice — `orchestrate` imports `_manifest_changed` and `gh_review` imports `_head_sha` from `pr_cycle`.
Neither module is edited, so neither is in `files`.

The manual reject path restores the plan in the unit's WORKTREE. That always clears the hold for the next
merge check; whether it also forces a new review is conditional, on the terms the Background bullet on
`_manifest_fingerprint()` sets out. PR 4 makes the review unconditional for the flag path; until it
merges, the README's reject entry carries that conditional and tells the operator to read the PR first.

`unmergeable_reason()` already asks `review_pending()` first; this check is a separate step earlier in
`run_final_stage()` and does not touch that function. Nothing here needs a contract PR 1 or PR 2
introduces; the edge to PR 2 (and through it to PR 1) serializes the three PRs' shared `final_phase.py`.

**Tests (positive + negative)**: `diff_contract()`, one fixture per table row, in both directions:

- blocking — an Item's text changed; an Item removed; an acceptance criterion changed and one removed;
  `depends_on` changed; the manifest `index` changed; a heading's title changed with its manifest entry
  left alone; the same index used by two headings; another unit's section changed; another unit's `files:`
  changed; a unit added; an Open decisions entry's `decided:` changed; the H1 changed; the prose between
  the H1 and the first `##` changed; a background section changed; a frontmatter key other than `pr_units`
  added;
- blocking, fail-closed — malformed YAML frontmatter at head; `pr_units` missing or not a list at head;
  the same two at base; a manifest index whose `## PR <index>:` heading was deleted; a heading with no
  manifest entry;
- reported — `files:` added and removed; an Item added; Design, Tests and Rollback prose changed; a
  criterion with a new `id` added;
- identity — one location changed to two different values across two head texts yields two different
  entry identities with the same category and location; the same location reaching the SAME head value
  from two different base texts likewise yields two different identities; the same location changed the
  same way twice yields the same identity; a location added and a location removed carry the tombstone on
  the absent side, and no value digest equals it; two different locations in the same category never
  collide;
- no change — identical text; whitespace-only reflow; an Item ticked.

A post-condition test drives the partition claim rather than asserting it in prose: a fixture that perturbs
one line in each region of a sample plan — frontmatter, H1, intro prose, each `##` heading and body, each
PR heading and section — asserts every perturbation lands in exactly one list with a non-empty entry, and
none falls through silently.

The shapes of the measured blocking cases (Background) are fixtures, each landing in `blocking`, and
a files-only case lands in `reported` alone.

Final stage: a blocking change returns `blocked` with the changes and both ways out in its reason and never
calls the merge; a reported-only change merges and the run summary lists it; no change posts no comment;
the comment is posted once per head and a second run at the same head finds its own marker and posts
nothing; a plan absent at both the merge base and HEAD skips the check with a console line and still
merges; a plan absent at the merge base but present at HEAD blocks with the whole document in the list.

Placement: a plan edit committed by the final-audit fix path is held only after it is on the PR — with a
stub whose `remote_head()` lags the local head, the check runs after the push and the head sha its comment
marker names equals the sha `remote_head()` reports when the comment is posted; a post-push
`run_gh_review()` fix commit re-enters the round, so the head the check reads is never one the watch
replaced; under `no_merge` the phase returns at its open PR with no merge attempted, and the check HAS run
— both lists appear in the `PR_OPEN` reason and in the run summary line, no PR comment is posted, and the
unit is not held.

**Rollback**: Revert the commit. Units merge as before, plan edits included, and the comment helper
returns into `_post_reply()`.

## PR 4: Resolve a held unit from run-plan

**Items**:

- [ ] Record each hold PR 3 makes in the unit's ledger: the plan document's blob hash at the held merge
      base AND at the held `HEAD`, and the canonical identity of every entry behind it — `blocking` AND
      `reported`, the complete delta `diff_contract()` returned, as PR 3 defines identity. Both blob hashes
      are recorded because one blob names one side of a delta, and what is held — and later accepted — is
      the delta. The `reported` entries are recorded even though they never hold a unit on their own: an
      acceptance makes the held text the unit's contract, so anything the delta does not carry is text no
      acceptance covers. A later hold replaces the record; a merge clears it.
- [ ] Add two run-plan flags, each taking unit indexes the way `--until-pr` does (`INDEX[,INDEX...]`):
      `--accept-plan-change N` and `--reject-plan-change N`. Both are per-run instructions resolved at
      startup, before any dispatch, and reach `orchestrate.run_plan()` as an enum per unit (`ACCEPT`,
      `REJECT`), not as two booleans. Neither writes a standing acceptance into the ledger: a plain re-run
      of a unit still held is held again, so no contract ever merges under an acceptance the run executing
      it was not told about.
- [ ] `--accept-plan-change N` makes the held plan text the authoritative contract for unit N in this run.
      At startup, read that text from unit N's worktree by its recorded held-`HEAD` blob hash (`git
      cat-file blob`), and validate it exactly as `orchestrate.resolve_plan_units()` validates the startup
      plan — manifest defects, profile conflicts, the Open decisions gate — plus PR 3's fail-closed parse
      rules. The validated entry for index N REPLACES unit N's `UnitPlan` for this run, so
      `_process_unit()`'s `_write_acceptance_file()` call writes the ACCEPTED criteria for the ship gate to
      run, `order_units()` and `_shares_source_files()` schedule on the accepted `depends_on` and `files`,
      the scope check reads the accepted section, and the profile resolves from the accepted entry. Nothing
      is taken from the accepted text for any other unit.
- [ ] An `ACCEPT` run executes only the units it names. Every other unit that has not already shipped
      settles `stopped`, with a reason naming the fresh re-run that picks the merged plan up. The accepted
      text can rewrite contracts this run's startup plan still carries for those units — another unit's
      entry and the Open decisions section are both blocking rows — so no other unit is dispatched or
      merged under a contract the operator has just replaced, whether it depends on unit N or has no
      ordering against it. `REJECT` restores the base text and changes no other unit's contract, so the
      rest of the run proceeds as usual.
- [ ] Both resolutions force the unit back through review: `orchestrate._process_unit()` drops the unit's
      `known_pr_url` for that run without consulting `_manifest_changed()`, whose conditional the
      Background bullet on `_manifest_fingerprint()` sets out. Under `ACCEPT` the diff has never been
      judged against the accepted section, and the review that opened the PR read a different one. Under
      `REJECT` the cases that conditional misses — a hold over another unit's entry or an Open decisions
      entry, and an edit the final-audit or gh-review fix path made after the last snapshot — are exactly
      the ones a rejected change most needs re-reviewed, which is why the flag path does not consult it at
      all.
- [ ] At the merge check, a unit resolved `ACCEPT` merges when BOTH recorded blob hashes still match the
      document at the merge base and at `HEAD`, or when the fresh delta's identity set EQUALS the recorded
      one. The blob pair is the fast path and both halves must hold, because a moved base with an unmoved
      head is a different delta. Identity equality is the general path; it spans both tiers, it is
      value-sensitive on both sides (PR 3) — so re-editing an accepted location, or reaching an accepted
      value from a new base, fails it — and any failure holds the unit again with the fresh list, while the
      PR comment and the run summary say the operator accepted the change. Equality, not containment, and
      for a reason on each side:
      - an identity in the fresh delta that the record does not carry is contract the operator never read,
        whichever tier it sits in;
      - an identity in the record that the fresh delta no longer carries is contract the operator read and
        the unit then withdrew. A one-way containment test passes that case vacuously: removing or
        reverting a recorded entry — an Item the accepted text added, a criterion it added under a new
        `id` — makes the entry vanish from the fresh delta, leaving a strict subset of the record while
        `HEAD` no longer holds the accepted text. The ship gate has by then already run the criteria
        `_write_acceptance_file()` compiled from that text, so the merge would carry a contract neither
        the operator nor the gate ever used.
- [ ] `--reject-plan-change N`: in unit N's worktree, restore the plan document from `git merge-base HEAD
      <base>`, commit it, and clear the hold record, before the unit is resumed.
- [ ] Refuse at startup, before any dispatch, when a named unit is not in the plan, has no hold record,
      appears under both flags, falls outside a `--until-pr` closure the same run names, or (for reject)
      has no worktree left; for accept, also when the held blob cannot be read from the worktree, or the
      text it holds does not parse, does not validate, or carries no unit at that index. The error names
      the unit and the reason.
- [ ] Refuse `--restart` together with either resolution flag, in `cli._cmd_run_plan()` and BEFORE
      `orchestrate.restart_units()` is called. Restart is an irreversible preparation step that discards
      the unfinished units' worktrees and ledger state — the very evidence a resolution reads — so the
      same refusal raised at run-plan startup would arrive after the hold record and the held blob were
      already gone.
- [ ] Replace the two ways out in PR 3's blocked reason and README text with these flags; the GitHub merge
      and the by-hand restore stay in the README as the manual equivalents. PR 3's caveat — a by-hand
      restore may or may not order a new review, so read the PR first — stays on the by-hand entry only,
      because `--reject-plan-change` makes the review unconditional.
- [ ] ARCHITECTURE: the hold record, what an acceptance is bound to, the accepted text's authority over
      the named unit, the forced re-review, and the run scope above.

**Design / cross-PR notes**: Acceptance is bound to the delta the operator read, not to the unit.
Accepting "unit N, whatever it does next" would pass changes nobody has read, so a fix that edits the plan
again after the acceptance holds the unit with the new list.

**The record covers the whole delta, not only what blocked.** A `reported` entry never holds a unit by
itself, and outside an acceptance nothing changes about that. Inside one it is different in kind: the
accepted text is what the scope check reads, what `_write_acceptance_file()` compiles, and what the
scheduler orders the unit by, so an Item, a `files:` entry, a Design paragraph or an acceptance criterion
the unit adds — or withdraws — AFTER the hold is contract the operator never saw and no reviewer judged
the diff against, and the blob fast path cannot catch it either, because that same edit moves the head blob
and sends the check down the identity path. Requiring the two identity sets to be equal, in both tiers and
in both directions, is what makes the acceptance cover the text it claims to.

The record carries both plan blobs and the entry identities because the blobs alone re-hold over a
change the unit did not make: the unit branch syncs with the trunk during the final stage
(`is_up_to_date()` and the sync path in `run_final_stage()`), which moves the merge base and the head blob
together whenever another unit's plan edit merges, while `diff_contract()` — whose baseline moves with the
merge base — returns the same entries, on the same locations, over the same text, so the two identity sets
are equal and the merge proceeds. Blob equality is the fast path; identity equality is what preserves the
property, and it preserves it only because the identity is value-sensitive on both sides (PR 3). A
description alone would not: "this unit's Items: an entry's text changed" reads the same however many times
that Item is rewritten, so comparing descriptions would let a second, unread rewrite of an accepted
location merge under the first one's acceptance. Where another unit's merge genuinely absorbs part of this
unit's delta, the sets stop being equal and the unit is held again — failing closed, with the operator
re-reading a delta that is now smaller than the one accepted.

**An acceptance is a contract swap, not a merge permit.** `run_plan()` reads `plan_text` once at startup
and threads it through `resolve_plan_units()` and, per unit, through `plan_compile.compile_plan_units()`,
which writes that unit's `acceptance.json`. Letting an accepted change merge while that startup plan still
governed the unit would ship Items no reviewer judged the diff against, acceptance criteria the ship gate
never ran, and a `depends_on` the scheduler never honoured. Swapping the named unit's contract closes that
for it, and the run scope closes it for every other unit by not running them at all — a fresh re-run reads
the merged plan from the trunk and needs no reconciliation of its own.

Like `--until-pr` and `--restart`, the two flags are per-run instructions and get no env or `reasona.yaml`
layer: an acceptance that outlives the run that granted it is the standing permission this whole design
refuses.

If the fix loop needs a further plan edit to make the code work, the next merge check holds the unit again;
that means the plan itself needs a human decision, and the hold says so.

This PR edits text PR 3 writes (the blocked reason, the README ways out) and the check PR 3 adds to
`final_phase.run_final_stage()`, so it genuinely needs PR 3 first — the edge is a contract dependency, not
a file-sharing one.

**Tests (positive + negative)**: Positive: a held unit re-run with `--accept-plan-change` is reviewed
again, its ship gate runs the criteria compiled from the ACCEPTED text (a criterion the startup plan does
not carry is executed), the unit merges, and the comment names the acceptance; an accepted unit whose head
blob moved because another unit's plan edit merged still merges, because its delta is unchanged and the two
identity sets are equal; an accepted `depends_on`/`files` entry, not the startup plan's, is what the
scheduler orders the unit by;
a held unit re-run with `--reject-plan-change` gets a restore commit, is reviewed again, and ships with the
base plan text; a reject whose hold was over ANOTHER unit's section is reviewed again all the same; a
reject of an edit introduced after the last review/scan snapshot is reviewed again; both flags take a
comma list; the accept run's summary names the units it did not run and the re-run that picks the merged
plan up.

Negative: under `--accept-plan-change`, a dependent of the accepted unit and a unit with no ordering
against it both settle `stopped` without a dispatch, and neither reaches a merge; a plain re-run of a held
unit stays held, no acceptance being read back from the ledger; after an accepted hold, a further plan edit
adds an entry outside the accepted set and holds the unit again; after an accepted hold, a post-hold
REPORTED-tier addition holds the unit again too — an Item added to the unit's own section, and an
acceptance criterion added under a new `id`, each on its own, so the accepted text cannot merge carrying an
Item no reviewer judged the diff against or a criterion the ship gate never ran; the WITHDRAWAL direction
holds it as well, with the fresh set a strict subset of the record — an Item the accepted text added is
deleted again, and a criterion the accepted text added under a new `id` is reverted, each on its own, and
neither merges although every remaining fresh identity is one the record carries; re-editing an ALREADY
ACCEPTED location to a different value holds the unit again — the category and location repeat, the value
digests do not; the same accepted head value reached from a different merge base holds the unit again, and
the blob fast path does not fire because only one of the two recorded blobs matches; an accepted text that
does not parse, that leaves an Open decisions entry undecided, or that carries no unit at the named index
is refused at
startup with the unit named; each other startup refusal (unknown unit, no hold record, both flags, outside
a named `--until-pr` closure, reject without a worktree) exits before any dispatch; `--restart` with either
flag is refused with no unit worktree removed and no ledger file rewritten, asserted on the worktree paths
and the ledger contents rather than on the exit code alone; a unit that was never held is unaffected by
either flag's presence for another unit.

**Rollback**: Revert the commit. The flags disappear; a hold record left in a ledger is not read, and held
units resolve through the manual ways out, with PR 3's caveat back in force — a by-hand restore may or may
not order a new review, so the PR is read before it merges.

## Open decisions (human)

- [key: pr-description-fixes] How is a finding about the PR's own title or description fixed once agents
  hold no GitHub credential?
  - Context: the fix prompt tells `dev` to run `gh pr edit`, and the final audit reads the live PR with its
    own `gh` call. Plan 100 (`100-agent-containment`) removes the credentials both need, under `yolo` as well.
  - Options: (i) the orchestrator puts the PR's current title and body in both prompts, `dev` returns a
    corrected pair, and the orchestrator applies it (the write in PR 1, the audit's read in PR 2) ·
    (ii) keep the GitHub credentials in final-phase `dev` dispatches · (iii) remove the credentials under
    `ENFORCE` only
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16. Credential removal stays unconditional.

- [key: contract-tiers] Which plan edits hold a unit's merge?
  - Context: measured in *Measured frequency*. Blocking every edit but its own `files:` additions would
    have stopped 8 of 190 PRs and 5 of 16 plans, mostly over prose recording the added files.
  - Options: (i) block every change except this unit's `files:` additions · (ii) two tiers: block changes
    to what a human decided, report the rest, with the split enumerated by PR 3's tier table ·
    (iii) report only, never block
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instruction of 2026-09-15, after the measurement: 3 of 190 PRs and 2
    of 16 plans would have been held, each a change a human should see.

- [key: gate-switch] Can the operator turn the hold off?
  - Context: `no_merge` already stops every unit at an open PR for review by hand.
  - Options: (i) no switch; the two ways out and `no_merge` cover it · (ii) a `plan_contract` option,
    `block` or `report`, resolved flag > env > `reasona.yaml`
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-15. The measured hold rate (2 of 16 plans) does
    not justify a switch that, once written into `reasona.yaml` and forgotten, turns the check off for
    good; one can be added later without breaking anything.

- [key: hold-resolution] How does the operator release a held unit?
  - Options: (i) by hand only: merge the PR on GitHub, or restore the plan in the unit's worktree and
    re-run · (ii) run-plan flags that accept or reject the held change, the acceptance bound to the exact
    change the operator saw
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instruction of 2026-09-15, so that a hold is resolved by re-running
    run-plan rather than by leaving it; the manual ways stay documented. PR 4 records the canonical
    identity of every entry in the held delta — reported as well as blocking, as PR 3 defines identity —
    alongside the two plan blobs, so the acceptance covers only the exact delta the operator read while
    surviving a head blob another unit's merge moved.
