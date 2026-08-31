---
plan: plan-document-ship
index_family: arabic
pr_units:
  - index: 1
    title: "Add the plan-document preflight and body builder"
    type: feat
    depends_on: []
    files:
      - reasona/plan_doc.py
      - reasona/plan_doc_body.py
      - tests/test_plan_doc.py
      - tests/test_plan_doc_body.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/test_plan_doc.py tests/test_plan_doc_body.py -q"
        expect: exit0
  - index: 2
    title: "Add the unimplemented B4, B5, B6 to the squash guard"
    type: feat
    depends_on: []
    files:
      - reasona/squash.py
      - tests/test_squash.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/test_squash.py -q"
        expect: exit0
  - index: 3
    title: "Add the ship-plan driver and CLI subcommand"
    type: feat
    depends_on: [1, 2]
    files:
      - reasona/ship_plan.py
      - reasona/cli.py
      - tests/test_ship_plan.py
      - tests/test_cli.py
      - README.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/test_ship_plan.py tests/test_cli.py -q"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run reasona ship-plan --help"
        expect: exit0
      - id: AC-3-3
        cmd: "uv run pytest tests/ -q"
        expect: exit0
---

# The plan-document ship command -- `reasona ship-plan`

## Background -- why this plan holds

`run-plan` drives one unit from cycle-0 through squash-merge in a single
invocation. The unit's output is code, and everything that judges that code
-- review, scan, acceptance criteria -- is a mechanical decision, so there is
no point where a human has to step in.

`make-plan` is not like that. Its output is a plan document, and whether that
document is right is settled by a person reading it. Convergence in
`make-plan` means the reviewer roles agreed, not that a human approved, and
the document may still carry `## Open decisions (human)`. So authoring and
shipping cannot be one command; a document whose authoring is finished has to
be shipped separately, after a person has read it.

That separation exists in the port sources too. `dev-ralf` finished the code
path in one action, and `plan-ralf` called `gh-plan` separately after
convergence to put the document on main. `reasona` has `run-plan`
(= `dev-ralf`) and `make-plan` (= `plan-ralf`); only the equivalent of
`gh-plan` is missing. This plan fills that slot.

### What can and cannot be reused from `run-plan`'s ship path

`run-plan`'s ship path is `gh_pr.run_gh_pr()` -> `gh_review.run_gh_review()`
-> `final_phase.squash_merge()`. The list below sets each step of that path
against what shipping a document needs, in the order `run_gh_pr()` runs them.

**This list is a reading aid, not the authority for what the document path
has to cover.** That authority lives in code: PR 3 keeps a
`NOT_ON_DOCUMENT_PATH` mapping in `ship_plan.py` and derives its check from
`run_gh_pr()`'s own source, so a step added there later fails a test instead
of quietly falling out of a list nobody re-reads.

- **Structure gate.** None today, because CI judges the code. On the document
  path, reuse `plan.check_plan.check()` together with
  `plan.parse_plan.parse()`.
- **Markdown lint.** `ci_gate.run_full()`, run inside `gh_pr` right before the
  PR is created -- as of `ci.doc` (`feat: Add ci.doc gate for markdown-only PR
  units`, landed after this plan's own decisions were made), the command it
  runs is no longer always `ci.full`: `ci_gate.classify_change()` picks
  `ci.full`/`ci.doc`/`None` from the live diff, and a markdown-only diff --
  which is what shipping a plan document always is -- already gets `ci.doc`
  there. On the document path, reuse `plan.format_gate.gate()` instead of
  either; whether `ci.doc` also runs is `[key: ci-gate]`.
- **Title derivation.** `gh_pr.resolve_type_subject()` ->
  `gh_pr.build_pr_title()`. Reused, with the type pinned to `docs`.
- **Duplicate PR check.** `gh_pr.find_duplicate_pr()`, run before anything is
  created. Reused as it stands, and in the same position.
- **Actual-diff summary and title override.** `gh_pr.generate_pr_summary()`,
  then `_title_from_summary()` replacing the deterministic title when the
  model proposed one. Runs only when a model and a rundir are both given.
  `[key: body-source]` decides whether the document path takes an
  equivalent step for its BODY text -- **decided: yes**, PR 3 dispatches
  one comparable summary call and prefers its body over
  `plan_doc_body.py`'s deterministic one when a model and a rundir are
  both given, falling back to the deterministic body otherwise, exactly as
  `build_pr_body()` already does on the code path. **The title-override
  half of this step is NOT mirrored** -- unlike a code PR's title, the
  document path's title is pinned to one single deterministic value
  everywhere it appears (PR 1's own item: "the PR title, the issue title
  and the squash title alike"), so nothing on the document path ever
  calls the equivalent of `_title_from_summary()`.
- **Issue creation.** `gh_pr.create_issue()`, filed under the same title the
  PR will carry. Reused as it stands.
- **Issue meta validation and repair.** `gh_pr.validate_issue_meta()` and
  `gh_pr.repair_issue()`, run against the issue's own actual state (`gh issue
  view`) right after creation. Added to `run_gh_pr()` after this plan's own
  `## Background` was first written; reused as it stands, in the same
  position -- right before the branch is secured.
- **Securing a branch.** `gh_pr.rename_branch_for_pr()`, which **renames
  whichever branch is currently checked out**. Not reusable; needs new code.
- **PR body.** `gh_pr.build_pr_body()` takes a `unit: PRUnit` and derives its
  fallback `Changes`/`Why` text from that unit's own plan section; the
  document path has no PRUnit, only the document itself. Not reusable;
  needs new code -- but the same fixed skeleton, `## Plan reference`
  included with `none` under it (`gh_pr.validate_pr_meta()`'s `P8`).
- **PR creation.** `final_phase.create_pr()`, which pushes `HEAD` itself and
  already prefers a live `gh pr view` over the remembered URL. Reused as it
  stands.
- **PR meta validation and repair.** `gh_pr.validate_pr_meta()` and
  `gh_pr.repair_pr()`. Reused as they stand.
- **CI and bot watching.** `gh_review.run_gh_review()`. Reused as it stands
  -- it is not tied to a unit -- but it acts on the CURRENT checkout and
  dispatches under a fixed role name, which PR 3 has to account for.
- **Up-to-date gate.** `final_phase.is_up_to_date()` and
  `final_phase.sync_main()`. Reused as they stand.
- **Squash body.** `final_phase.build_squash_message()`, which chains
  `squash.build()` -> `guard()` -> `classify()` and collapses each verdict.
  Reused whole -- never re-assembled from the three -- but the guard it calls
  needs extending.
- **Squash merge.** `final_phase.squash_merge()`. Reused as it stands, and it
  too resolves the PR from the current checkout.
- **Resume markers.** `ledger.known_issue_number()` / `mark_issue_created()`
  and `ledger.known_pr_url()` / `mark_pr_created()`. Reused as they stand.

The entries the list marks *not reusable* are the branch step and the PR
body. `run_gh_pr()` runs every step above in order inside one function and
takes a single `PRUnit` as its argument. A plan document has no `PRUnit` --
and even if it did, that would be the unit the document *describes*, not the
document itself -- so those two entries make the function uncallable whole.
This plan therefore **does not reuse `run_gh_pr()`; a new driver assembles
the primitives underneath it directly.**

### Hazards specific to a plan document

**The branch rename lands on `main`.** `rename_branch_for_pr()` renames
whichever branch is currently checked out. `run-plan` calls it on the unit
branch of a unit-scoped worktree, so it is safe there. `ship-plan` starts on
the target repository's own checkout, and that checkout is usually `main`.
Calling the same function from the same place renames `main`. So the driver
never renames: it decides where to be -- the head branch of a PR it is taking
over, or a branch it creates -- and only then stages anything.

**Three reused functions act on the current checkout, not on a PR you name.**
`gh_review.run_gh_review()` pushes `HEAD`, `final_phase.create_pr()` pushes
`HEAD`, and `final_phase.squash_merge()` runs `gh pr merge` with no PR
selector. On `run-plan` that is safe because each unit owns a worktree whose
only branch is that unit's. `ship-plan` can legitimately end up on a branch
that is not the PR's head -- it takes PRs over -- so it has to make the
checkout match the PR before it calls any of the three.

**The concept of a ship-set does not yet exist in this repository.** Under
`run-plan` the dev role commits inside its own worktree, so the driver has
never had to decide what to stage. `ship-plan` commits directly in the target
repository's checkout. And a repository in the middle of planning **normally
carries several untracked plan drafts.** Staging a sibling draft alongside
puts an unreviewed document on `main`, where it reads as an approved one
until someone reverts it. The ship-set is confined to the one named plan
file, and after the commit it is verified that only that one actually went
in.

**The squash body guard does not implement the codes this path needs most.**
`guard()` in `reasona/squash.py` implements B1, B2, B3, B7 and B8 -- as
its own comment says -- and **B4, B5 and B6 are unimplemented.** B5 is "do
not write a `docs/plans/*.md` path in the body" and B6 is "do not write
`PR-<n>`". Shipping a plan document is exactly the moment the urge to name
the file path and to call the document's own units `PR-1` is strongest. That
the two went unimplemented without incident so far is because those
spellings rarely appear in a code PR's body, and opening document PRs
changes that condition.

### What is done differently from the port source

`gh-plan` locates `check_plan.py` and `squash_guard.py` by probing host paths
(`$HOME/.claude`, `$HOME/.codex`, ...), because the two tools live in
different skill packages. In `reasona` both are modules in the same
package, so no probing is needed and the "probe failed" failure path
disappears with it.

`gh-plan` finishes through the merge in one call. This plan follows
`run-plan`'s own convention instead: **PR creation and merging both run by
default, with `--no-ship`/`--no-merge` to opt out of either.** `run-plan`
itself used to make both opt-in, then flipped to this shape (`feat: Ship and
merge by default on run-plan`) -- opening a PR and merging it, all the way
through, is each command's own point, and a plain invocation reaching that
is the convention this repository has settled on, not an exception to it.

### What this plan does not adopt

- No worktree is created. The output is one document and there are no units
  to run in parallel.
- No dev, review, bugbot, compliance or final_audit cycle is run.
  `make-plan` already reviewed the document's content, and the judgement
  after that belongs to a person.
- `ship_gate` and acceptance-criteria execution are not called. What has
  acceptance criteria to run is the units the document describes, not the
  document itself.
- Several plan documents are not shipped at once. One document, one PR, per
  invocation.

### Execution order

PR 1 adds new pure modules and PR 2 modifies one existing module. Their
`files` lists are what decides whether they run together -- this sentence
does not restate that decision, it only says what makes it possible: PR 1
consumes `squash.py` by import and never writes to it, so nothing forces the
two into a sequence. PR 3 gathers both into the driver and the CLI surface.

PR 3's edge to PR 2 is not a file overlap. PR 3 is the first caller that
builds a squash body for a plan document, so the B5 and B6 rules have to be
in `guard()` before it can open one; without that order the first document
merge can carry exactly the body those rules exist to reject. The edge costs
nothing in scheduling terms either way, because PR 3 already waits on PR 1.

## PR 1: Add the plan-document preflight and body builder

**Items**:

- [ ] Create `reasona/plan_doc.py`. It is a pure module that reads one
      plan document, decides whether it is in a shippable state, and returns
      the values shipping needs in a single result object. This module makes
      no `git` or `gh` call and starts no process -- the repository state the
      decision needs arrives as arguments.
- [ ] Call the structure gate. If `reasona.plan.check_plan.check()`
      returns a `FAIL` verdict, reject and carry its `violations` through.
      Reject the same way when `reasona.plan.parse_plan.parse()` reports
      `has_manifest` false or an empty `pr_units`.
- [ ] Call the markdown lint gate. Use `reasona.plan.format_gate.gate()`,
      and when the target repository has no lint configuration and the gate
      is skipped, do not reject -- record it in the diagnostics only.
- [ ] **Classify the document state totally**, over the three inputs the
      driver supplies (tracked or not, working-tree changes, commits ahead of
      base that touch this file): **new** -- untracked; **update** -- tracked
      with changes in the working tree; **committed** -- tracked, no
      working-tree change, and a commit ahead of base already carries the
      file; **nothing-to-ship** -- tracked, no working-tree change, nothing
      ahead of base. Every input combination lands in exactly one of the
      four, and a test asserts that by enumerating the combinations rather
      than sampling them.
- [ ] Carry the resume facts next to the state. `committed` is the state an
      interrupted run leaves behind after the driver committed but before or
      during the issue, PR, watch or merge steps, so the result also names
      the commits ahead of base that touch the file and the branch they sit
      on. `update` on a branch that already carries such a commit is a second
      commit on the same branch, not a fresh start; the driver reads both
      fields rather than inferring one from the other.
- [ ] `nothing-to-ship` is the only one of the four that rejects. It is what
      stops a re-run after a successful merge from opening an empty PR.
- [ ] Compute the ship-set. It is the named plan file and **nothing else**.
      Other untracked drafts in the same directory and unrelated modified
      files are all excluded. Carry that set in the result object so the
      driver uses it directly for staging.
- [ ] **Define the ship-set delta once, here, and let every other check
      refer to it.** The delta is what this command is answerable for: every
      tracked modification `git status --porcelain` reports, plus every path
      that became untracked-and-present since the baseline, plus **every
      baseline path whose content or presence has since changed**. The
      exclusion is narrow on purpose -- an untracked sibling draft is ignored
      only while it is BYTE-FOR-BYTE what it was at start-up. The Background
      records that a repository in the middle of planning normally carries
      several untracked plan drafts, so a rule that counted them outright
      would refuse to start in the ordinary case; a rule that ignored them by
      PATH would let an automated fix rewrite or delete somebody's draft and
      report a clean tree, because `git status --porcelain` prints the same
      `?? <path>` for a rewritten draft and drops a deleted one from its
      output entirely.
- [ ] Make the baseline a fingerprint map, not a path set. Each entry is a
      path mapped to its content hash, or to nothing when the path is absent,
      so "modified" and "deleted" are both expressible. The delta is a pure
      function of (status lines, baseline fingerprints, the same paths'
      fingerprints as they stand now, ship-set) -- PR 3 takes both snapshots
      and hands them in, and this module does no I/O to compare them.
- [ ] Apply the scope guard on top of that one definition. It reads two
      sources and applies a different test to each. Against the DIFF AGAINST
      BASE -- what this branch already committed -- a path is rejected when
      it is NON-MARKDOWN, and equally when it is markdown outside
      `docs/plans/`: a committed `README.md` edit is a hard stop, which is
      what `[key: scope-guard]` decides, and this is the only place that half
      of the rule lives. Against the SHIP-SET DELTA the test is the
      NON-MARKDOWN property alone. On neither source does the guard add an
      exclusion of its own or read any other property, so delta membership by
      itself never trips it: a sibling plan draft is `docs/plans/<name>.md`,
      which is markdown, so it is out of this half of the guard's reach
      whether it was left alone, rewritten or deleted. What a rewritten or
      deleted sibling does trip is PR 3's adapter, which halts on any delta
      member outside the ship-set regardless of extension -- that is the one
      place that behaviour lives.
- [ ] Derive the commit subject. Take the document's first `#` heading line,
      strip a leading `Plan <n>:` prefix, and append `PRD author` (new) or
      `PRD update` (update or committed) depending on the state. Shorten the
      subject side so the whole thing including the `docs:` prefix stays
      within 100 display columns. The width computation reuses
      `reasona.squash.display_width` and is not built a second time.
- [ ] Extract the context the body builder consumes, in the same pass: the
      document's H1, the prose between the H1 and the first `## PR` heading
      (the part corresponding to `## Background` or `## Context`), the
      manifest's unit count with each unit's index, title and `depends_on`,
      and the total and undecided entry counts under
      `## Open decisions (human)`. The prose is carried whole and not
      truncated -- summarizing is the body builder's responsibility.
- [ ] Create `reasona/plan_doc_body.py`. It takes that context and
      produces the PR title, the PR body, the issue title and the issue body.
      It imports the context type from `plan_doc` rather than restating its
      shape, so the two halves have one definition of it between them.
- [ ] The PR title is `docs: <subject>` and nothing else. A plan document is
      a document whatever it describes, so the type is always `docs`. Title
      assembly reuses `gh_pr.build_pr_title()`.
- [ ] **Reject a plan-file path in the derived subject.** `build_pr_title()`
      strips a leading `#N` and a trailing period and returns the subject
      otherwise unchanged, so an H1 that happens to contain
      `docs/plans/<name>.md` would carry that path into the PR title, the
      issue title and the squash title alike. The preflight rejects such a
      document with a stated reason -- name the plan, do not spell its path --
      rather than silently rewriting an author's heading. This is the same
      rule B5 applies to a squash body, applied where the title's subject is
      actually built.
- [ ] **The issue title is that same PR title string.** `run_gh_pr()` already
      settled the convention -- it files the issue under the title the PR
      itself will carry -- so the document path reuses it instead of
      inventing a second title shape, and a test pins the two to one value.
- [ ] The PR body is five parts: `## Changes`, `## Why we need this`,
      `## Test`, `## Plan reference`, and `Closes #N`. **`## Plan reference`
      carries `none`, not a citation** -- in this PR the plan is the change,
      so there is no upstream plan to reference, and a reference pointing at
      itself is not information -- but the header itself is not omitted:
      `gh_pr.validate_pr_meta()`'s `P8` requires it to always exist so every
      PR body in the target repository keeps the same skeleton regardless of
      which tool opened it, and `build_pr_body()`'s own `none` fallback is
      the precedent this reuses.
- [ ] The body builder does not itself verify that the title and body it
      produced pass `gh_pr.validate_pr_meta()`'s P1 through P8. The
      validation is done by the driver with the existing function. It does
      have to produce output that passes, and that fact is pinned by a test.
- [ ] The issue body uses `gh_pr.ISSUE_SECTIONS`' three-section skeleton as
      it stands. The skeleton itself came from the target repository's
      conventions, so there is no reason for a document PR to differ.
- [ ] Each section's content is built from the plan document's context.
      `Changes` lists the manifest's units one per line, `Why` is the
      document's background prose shortened, and `Test` is the fact that the
      acceptance criteria the document describes have not run yet and that
      the structure and lint gates passed.
- [ ] **Define the shortening bound once, in code.** `plan_doc_body.py` holds
      a module constant `WHY_MAX_CHARS` (starting value 1500) and shortens by
      dropping whole trailing sentences until what remains fits; a single
      sentence longer than the bound is cut at a word boundary rather than
      returned over-length. The constant is the authority for the value once
      it exists -- this line only fixes where it starts.
- [ ] **Do not paste the plan document in full into the body.** A pasted body
      drifts from the document every time the document is revised, and the
      reader cannot tell which one is authoritative.
- [ ] When undecided `## Open decisions (human)` entries exist, state their
      count and each entry's `key` in the body. Someone opening the PR should
      be able to see what is still unsettled without opening the document.

**Design / cross-PR notes**: **the preflight and the body builder ship as one
PR because they share one contract and nothing else consumes either half.**
The body builder's only input is the context object the preflight defines.
Split across two PRs, either the type sits in one PR and its only consumer in
the other -- so the consumer's tests cannot run until both land -- or the
shape is restated on both sides, which is the same fact in two places. Kept
together, the contract has one definition and one review.

Neither half queries repository state directly, for the sake of testing.
Depending on `git` output would mean building a temporary repository to test
a single state classification, and covering the four states crossed with the
scope guard would need more than ten of them. The querying is done by PR 3's
driver, and the preflight receives the already-queried values (tracked or
not, the working-tree change list, the change list against base, the commits
ahead of base that touch the file). The result object's field names follow
this repository's existing result objects (`GhPrResult`, `GhReviewResult`)
rather than `gh-plan`'s RESULT block names.

**The reason for reusing the display-column calculation** is a record the
port source left. `gh-plan`'s own `T2` check counted bytes, which rejected an
ordinary Korean subject line the shared tool passes, and that record survives
as the sentence "a second implementation of the same rules is how they drift
apart". `squash.py` in this repository already counts display columns, so a
second implementation is not built.

**PR 1 imports `squash.display_width` and does not edit `squash.py`.**
`display_width()` is already a public function of that module (`gh_pr.py`
imports it the same way, as `_display_width`, for its own title truncation),
so this is a plain cross-module import with no visibility question attached
and no reason to put `squash.py` in PR 1's `files` or an edge in its
`depends_on`.

Whether the PR/issue BODY text is built deterministically or by burning one
LLM summary is `[key: body-source]`, **decided: burn one**. This PR 1
module is unaffected either way: `plan_doc_body.py`'s outer shape stays a
context in, four strings out, and it stays fully deterministic -- title
included -- regardless of what PR 3 later does with two of those four
strings. What the decision governs is only whether PR 3, when a model and
a rundir are both available, calls it as the FALLBACK for the PR/issue
BODY rather than as the value it ships: `gh-plan`'s own §2.4 is explicit
that the bodies must "summarize, never paste the plan verbatim", which the
deterministic extraction here does not do -- it shortens, it does not
summarize. The PR/issue TITLE this module produces is never a fallback for
anything; nothing on the document path ever overrides it -- PR 1's own
item above already fixes it as one single value everywhere it appears
("the PR title, the issue title and the squash title alike"), matching
`gh-plan`'s own title derivation in §2.4, which is deterministic with no
model step at all.

The reason for a new module rather than calling `build_pr_body()` as it
stands is `unit: PRUnit` -- that function derives its `Changes`/`Why`
fallback text from one plan unit's own section, and the document path has
no unit, only the document. The section skeleton itself is not the reason:
`## Plan reference` stays required, `none` under it when (as here) there is
no upstream plan to cite, same as `build_pr_body()`'s own fallback --
keeping the same fixed five-part contract is what lets both functions'
output pass one `gh_pr.validate_pr_meta()` unmodified.

**Tests (positive + negative)**: a document that passes both the structure and
lint gates judged shippable; the classifier run over every combination of its
three inputs, each landing in exactly one of the four states, with `committed`
produced for a tracked clean file that a commit ahead of base carries; the
commits-ahead list and its branch carried on the result for that state; `PRD
author` appended for new and `PRD update` for update and committed; a `Plan 12:`
prefix stripped; a long CJK title shortened to within 100 display columns
including the `docs:` prefix (with wide characters counted as two columns); an
untracked sibling draft staying out of the ship-set; a baseline untracked
sibling left byte-for-byte alone excluded from the ship-set delta, while the
same sibling with changed content, the same sibling deleted, and a path
untracked only since the baseline are each included in it; the scope guard
passing for a repository whose only paths outside the ship-set are untouched
pre-existing drafts; the manifest context (unit count, undecided-decision count)
extracted exactly; the issue title identical to the PR title; the produced title
and body giving zero violations from `gh_pr.validate_pr_meta()`; the body
carrying a `## Plan reference` section with `none`; the N in `Closes #N`
equal to the issue number given;
the issue body carrying all three sections in the fixed order; the unit list in
manifest index order; the count and keys appearing in the body for a document
with undecided decisions; that sentence absent for a document with none. On the
negative path: a document failing the structure gate rejected with its
violations carried in the result; a document whose H1 contains a
`docs/plans/<name>.md` path rejected with that stated reason, and the same
document accepted once the path is out of the heading; a document with no
manifest rejected; `nothing-to-ship` rejected; a committed change outside the
ship-set carrying a `.rs` or `.py` path rejected; a committed `README.md` change
rejected as markdown outside `docs/plans/`; a committed change confined to
`docs/plans/` accepted; no rejection when the lint
gate is skipped for want of configuration; a background one character over
`WHY_MAX_CHARS` losing exactly its last sentence; a background exactly at the
bound passed through unchanged; a single sentence longer than the bound cut at a
word boundary and never returned over-length; all four sections filled even for
a document with no background section at all; a `##` heading inside the document
not leaking out at the same level as the body skeleton's sections (the same
problem `gh_pr._demote_headings` solves).

**Rollback**: this PR only adds new files and nothing on an existing path
calls them, so reverting is one commit and no existing command changes
behaviour.

## PR 2: Add the unimplemented B4, B5, B6 to the squash guard

**Items**:

- [ ] Add **B5** to `guard()` in `reasona/squash.py`. A markdown path
      under `docs/plans/` appearing in the body is a violation. The rule that
      a plan is named by its name and unit index rather than by a path is
      already recorded, on the same grounds, in `gh_pr.build_pr_body()`'s
      docstring.
- [ ] Add **B6**. A `PR-<n>` spelling in the body is a violation. Calling the
      document's units `PR 1`, with a space, stays allowed.
- [ ] Add **B4**. The body must consist of `-` bullets only, and a prose line
      mixed in is a violation. A bullet's continuation lines (the indented
      follow-ons `squash._logical_bullets()` already folds back in) are not
      prose.
- [ ] Repair B5 and B6 in the builder, not only report them in the guard.
      `squash._strip_noise()` is already where a trailer and a closing
      reference are taken out of an otherwise-kept line, and a plan path and
      a `PR-<n>` spelling are defects of the same kind -- a spelling, not a
      claim -- so `build()` rewrites them in place. The path becomes the
      plan's NAME, which is the citation form B5 asks for and is the
      document's own stem; `PR-<n>` becomes `PR <n>`. B4 gets no such
      repair: turning a prose line into a bullet would change what the
      author said rather than how it was spelled.
- [ ] Decide whether the three codes belong in the `RECORD_ONLY` set. That
      set is what splits `classify()` between demoting to `TITLE_ONLY` and
      passing as `PASS_WITH_NOTES`. Unlike B8, which is record-only, B4, B5
      and B6 are violations an author can fix, so they do not go in.
- [ ] Remove the module comment's sentence naming B4 through B6 as the
      unimplemented members of the subset. Leaving it makes the next reader
      hunt for a defect that is not there.

**Design / cross-PR notes**: these three codes already exist under those
numbers in the port source's own code list. They are filled in under the
original numbers rather than renumbered because someone reading logs from
both tools has to read one code, `B5`, as one rule. It is the same reason
`squash.py`'s existing comment left B7 as B7 instead of pulling it down to
B4.

B5 judges the body string only, and **no code in this repository checks a
path in a squash TITLE** -- `T2` here is `_FORBIDDEN_IN_TITLE` (`^#\d+`,
`#\d+`) plus the trailer check, none of which looks at a path, and `T2` in
the port source was a title-length check. This PR does not close that gap and
does not claim it is already closed. Two reasons keep B5 body-scoped. A title
check would apply to every `run-plan` code PR as well, which is a change to a
shared contract with its own review, not a side effect of adding three body
codes. And on the document path the gap is closed upstream instead: PR 1's
preflight rejects a plan whose H1-derived subject contains a
`docs/plans/<name>.md` path, so nothing downstream has to. A plan's NAME
appearing in the title is normal and is what the subject is.

**B5 and B6 are repaired by the builder, not only reported by the guard.**
A body built by `squash.build()` therefore never carries either defect, and
`guard()`'s B5/B6 fire only on a message that reached it by some other route
-- a body assembled outside the builder, or one edited after the fact. That
is the relationship `B1`, `B2` and `B7` already have with `build()`, and it
is why the repair belongs in this unit rather than a later one:
`_strip_noise()` is the single place every by-substitution body rule is
enforced, and splitting the six codes across two layers by accident of
arrival order would leave one module answering one question two ways. The
cost is that the builder now rewrites an author's own bullet text. That is
bounded to a substitution which keeps the sentence intact -- the path is
replaced by the plan's name, never deleted -- so no bullet loses what it was
citing.

**Both patterns are case-sensitive.** Lowercase `pr-<n>` is this pipeline's
own identifier for a unit: its branch, and its
`.reasona/log/dev/<plan>/pr-<n>/` log directory. It is not the prose
spelling B6 exists to forbid. A case-insensitive B6 raised a violation for a
CHANGES bullet that merely named one of those directories, and the builder
then rewrote that name into a path no machine has. `docs/plans/` is a
literal on-disk directory for the same kind of reason, so B5's pattern is
case-sensitive too.

This PR stands alone: `guard()` already has callers, and the three codes
tighten what they reject without changing any signature or any name PR 1
imports. It owns `squash.py` -- PR 1 reads from that module and writes
nothing into it -- so the manifest's `files` lists, not a claim in this
paragraph, are where the two PRs' independence is stated.

**Tests (positive + negative)**: a normal body with no path giving zero
violations; the `PR 1` and `PR 2` spellings allowed; a lowercase `pr-<n>`
branch or log-directory name left untouched and raising nothing; a body of
bullets only passing; the three codes classified `TITLE_ONLY` by
`classify()`. On the builder path: a `docs/plans/*.md` path rewritten to the
plan's name and the built message passing; a `PR-1` spelling rewritten to
`PR 1` and the built message passing. On the negative path, where a body
reaches `guard()` without having gone through `build()`: B5 raised for a
`docs/plans/*.md` path and classified `TITLE_ONLY`; B6 raised for a `PR-1`
spelling and classified `TITLE_ONLY`; B4 raised when one prose line sits
between bullets; an indented continuation line not triggering B4; the
existing B1, B2, B3, B7 and B8 tests still passing.

**Rollback**: this adds three checks and two builder repairs in one existing
module, so reverting is one commit. Reverting breaks no other unit: the
guard loosens, and `build()` stops rewriting a plan path and a `PR-<n>`
spelling, leaving both to be reported rather than repaired.

## PR 3: Add the ship-plan driver and CLI subcommand

**Items**:

- [ ] Create `reasona/ship_plan.py`. It is the driver that takes PR 1's
      shippability decision and its four built strings and performs the
      actual shipping in order.
- [ ] **Take the baseline snapshot first and never restate the rule it
      feeds.** Before anything else, record every path already untracked in
      the checkout TOGETHER WITH its content hash (`git hash-object`), which
      is the fingerprint map PR 1's delta expects. Every question of the form
      "did something land outside the ship-set" -- the start-up check, the
      post-commit check and the adapter's post-dispatch check -- is answered
      by re-hashing those same paths and handing the baseline map, the fresh
      map, the current `git status --porcelain` output and the ship-set to
      PR 1's ship-set-delta function. This PR states the rule nowhere; PR 1
      defines it once. So the start-up check refuses on a tracked
      modification outside the ship-set, stays silent about the sibling
      drafts the Background calls normal, and still catches one of those
      drafts being rewritten or deleted while the command runs -- the case a
      path-only baseline could not see.
- [ ] **Read the ledger before reading the document.** The first thing the
      command does is `ledger.load_progress()` for this plan and stage. A
      recorded `ship_branch` means an earlier run already committed; check
      that branch out before anything reads the plan file, because the
      command restores the caller's branch on exit and the document may
      therefore be absent or stale on the branch it starts on. A recorded
      branch that no longer exists is reported and the run continues as a
      fresh one; a plan file absent on the branch finally checked out is a
      rejection with that stated reason, never a silent `new`.
- [ ] Query repository state and pass it to PR 1's decision function. Read
      whether the file is tracked, the working-tree change list, the change
      list against base, and the commits ahead of base that touch the file.
      On a rejection, stop here and report the reason verbatim.
- [ ] **Create nothing before every read is done.** In this order: the ledger
      read and branch restore above; then the preflight; then the `ledger`'s
      issue and PR markers (`ledger.known_issue_number()`,
      `ledger.known_pr_url()`); then `gh_pr.find_duplicate_pr()` against the
      title PR 1 built. Only after all four does the command create a branch,
      a commit, an issue or a PR. This is the order `gh_pr.run_gh_pr()`
      itself uses -- its duplicate check runs before it creates anything --
      and it is the only order in which a takeover is possible at all.
      Moving the checkout onto a branch the ledger already recorded is a
      restore, not a creation, which is why it precedes the reads.
- [ ] **Take over an existing PR by moving onto its head, never by pushing at
      it.** When the ledger or the duplicate check names a PR, read that PR's
      head branch (`gh pr view <url> --json headRefName`), fetch it, and
      check it out. When the head cannot be fetched, or the working tree
      cannot be switched cleanly, stop with that reason -- do not fall
      through to creating a second branch for a PR that already exists.
- [ ] **Hold the branch/PR-head identity invariant.** Immediately before
      `gh_review.run_gh_review()`, before any push, and before
      `final_phase.squash_merge()`, assert the checked-out branch is the PR's
      head branch. All three act on the current checkout --
      `run_gh_review()` pushes `HEAD`, `create_pr()` pushes `HEAD`, and
      `squash_merge()` runs `gh pr merge` with no PR selector -- so a
      mismatch pushes to or merges the wrong PR. Fail out on a mismatch.
- [ ] Create a branch only when nothing was taken over, and only after the
      reads above. Do not call `rename_branch_for_pr()` -- it renames the
      current branch, and the place this command starts is usually `main`.
- [ ] Persist the ship branch the moment it exists, before the commit.
      `ledger.save_progress()` takes an uninterpreted dict, so
      `{"ship_branch": <name>}` needs no change to `ledger.py`; leave its
      `phase` key unset so the progress line it prints stays the generic one.
      `ledger.clear_progress()` runs after a successful merge and at no other
      time -- on any failure the recorded branch is the resume surface.
- [ ] Resume from the `committed` state without committing again. The ledger
      read already put the checkout on the recorded ship branch, so when the
      preflight reports `committed` the commit and branch to use are the ones
      the command is already standing on: skip staging and committing, and
      re-enter at the first step whose marker is missing.
- [ ] Stage and commit the ship-set only, for the `new` and `update` states.
      The commit subject is `docs: <subject>`. Right after the commit,
      confirm with `git show --name-only` that only that one file went in,
      and if more did, fail out without proceeding to the merge.
- [ ] Reuse a remembered issue and PR rather than creating a second. Record
      the marker when one is newly created
      (`ledger.mark_issue_created()`, `ledger.mark_pr_created()`), and pass
      the remembered PR URL into `final_phase.create_pr()`'s own
      `known_pr_url` parameter rather than re-implementing the fallback it
      already has. This is the same convention `run-plan` uses for a unit;
      only the plan name and stage name combination differs.
- [ ] Proceed `gh_pr.create_issue()` -> `final_phase.create_pr()`, and when
      `gh_pr.validate_pr_meta()` reports violations, repair them within the
      attempt limit using `gh_pr.repair_pr()`.
- [ ] **Install the fix-role adapter on `run_gh_review()`'s own seam.**
      `gh_review.run_gh_review()` accepts a `run_role_fn` parameter and
      otherwise dispatches with the role name `backend` and then pushes
      `HEAD` without committing anything itself. Pass an adapter from
      `ship_plan.py` that: dispatches whichever role `[key: fix-role]` selects,
      opening the prompt with `role_preamble.prefix()` for that kind; scopes
      the dispatch to the ship-set; verifies afterwards that
      the ship-set delta contains nothing outside the ship-set; commits
      the edits itself for the `doc` kind, which is forbidden to run `git` at
      all, and verifies the `dev` kind committed its own; and returns a
      `pr_cycle.RoleRunResult` on that productive path, so the push the loop
      performs next has a new `HEAD` and its budget accounting is untouched.
- [ ] **Halt through a raised exception, not through the return value.**
      `run_gh_review()` pushes `HEAD` unconditionally after the dispatch
      returns -- it reads the returned result only to decide whether to parse
      fixed-bullet lines -- so no return value can stop that push. Define
      `FixHalted` in `ship_plan.py`, carrying the reason and the dispatch's
      `RoleRunResult`, and have the adapter RAISE it when the role changed
      nothing, when the role failed, and when the role wrote outside the
      ship-set. The only `except` on that path catches the snapshot fetch
      error, so `FixHalted` unwinds out of `run_gh_review()` before the push
      runs and before the `review` stage is charged; `ship_plan` catches it
      around its own `run_gh_review()` call and turns it into a terminal
      result naming the reason. No signature in `gh_review.py` changes, which
      is why that module and its tests stay out of this PR's `files`.
- [ ] Call `gh_review.run_gh_review()` and watch until CI and bot findings
      settle, with the adapter installed.
- [ ] Apply the up-to-date gate. When `final_phase.is_up_to_date()` is false,
      merge base in, and when the head SHA changed, run the watch again.
      Repeat within the attempt limit and fail out when it is exhausted.
- [ ] Merge by default, skipped only when `--no-merge` was given, and compose
      the message with **`final_phase.build_squash_message()`**, not with
      `squash.build()` -> `guard()` -> `classify()` re-assembled here. That
      function already chains the three and already collapses each verdict:
      `FAIL` becomes a refusal, and `TITLE_ONLY` becomes a message whose body
      is dropped. Re-assembling them would be the second implementation of
      one rule this plan rejects elsewhere -- and it would be wrong in
      exactly the case PR 2 exists for, because B4, B5 and B6 are body-only
      codes that `classify()` reports as `TITLE_ONLY` and never as `FAIL`. A
      driver merging only on `FAIL` would hand `squash_merge()` the body
      intact and land the very prose line B4 rejects -- B4 being the one of
      the three PR 2 leaves detection-only, so it is the one that still
      reaches this decision. Merge the
      returned message when one comes back, report the reason when none
      does, and with `--no-merge` stop at the open PR and report that.
- [ ] Feed `build_squash_message()` from the one place the body already
      exists. `unit_type` is `docs` and `title` is the subject PR 1 derived.
      `body_lines` are rendered from the manifest unit list in PR 1's
      context -- the same list the PR body's `## Changes` section is built
      from -- so the squash body and the PR body cannot describe the change
      differently, and the body is a bullet list by construction, which is
      what B4 asks for. Pass no `fallback`: that parameter exists to recover
      from an LLM-derived title, and this title is deterministic.
- [ ] **Define one terminal branch rule and honour it on every exit.** On a
      successful merge the ship branch is deleted, so the command ends on
      base. On every other terminal path -- rejection, failure and open-PR
      success -- it ends on the branch it started on, when that branch still
      exists; when it does not, it ends on base and the result says so.
      Nothing else decides where the checkout is left. This rule governs
      where the command LEAVES the checkout; the identity invariant above
      governs where the command STANDS while it pushes, watches and merges,
      and the two never compete: a takeover moves onto the PR head to do its
      work and this rule moves back afterwards.
- [ ] Leave the resume surface behind deliberately. The ship branch and its
      commit, the created issue, the created PR, and the `ledger` markers
      naming them are never cleaned up on a failure -- that is what makes the
      next run a resume rather than a restart. What is never left behind is a
      checkout on a branch the caller did not ask for.
- [ ] Clean up after a successful merge, and only then. Return to base,
      `git pull -p --ff-only`, delete the remote branch, delete the local
      branch, and then **prune a second time**. The first pull ran before the
      remote ref was deleted, so a tracking ref survives it. A cleanup
      failure is a warning and not a failure -- the document is already on
      main.
- [ ] Build the result object. It holds the plan path, the document state the
      preflight reported, the issue number, the PR number and URL, the branch
      and whether it was created or taken over, the ship branch recorded in
      the ledger, the branch restored on exit and which rule chose it,
      whether the merge happened and its SHA, whether the local base is
      synced, whether the branch was deleted, the manifest's unit count, the
      undecided-decision count, and the failure reason. Everything left
      behind is named there, so an operator does not have to read the log to
      find it. Render a human-readable summary the same way `run-plan`
      renders its result.
- [ ] **Put the ship-path correspondence in code and derive it from live
      code.** Keep a `NOT_ON_DOCUMENT_PATH` mapping in `ship_plan.py` naming
      each `run_gh_pr()` step the document path deliberately skips, with its
      reason. Add a test that walks the syntax tree of
      `inspect.getsource(gh_pr.run_gh_pr)`, collects the primitives it calls,
      and asserts each is either called by this driver or present in that
      mapping. A step added to `run_gh_pr()` later then fails the test until
      someone decides where it belongs, which a test reading this plan's
      prose list could never do.
- [ ] Add a `ship-plan` subcommand to `reasona/cli.py`. It takes the plan
      file as a positional argument plus `--workdir`, `--base`, `--no-merge`,
      `--gh-review-max-wait`, and the role model flag used for fixing
      findings. Follow the same absolute-path `_workdir()` convention the
      existing subcommands use.
- [ ] Note this command in `README.md` as the step after `make-plan`. Add a
      new section to `docs/ARCHITECTURE.md` recording why `run_gh_pr()` is
      not reused, the branch rename hazard, and the terminal branch rule
      above.

**Design / cross-PR notes**: the order is the contract. **The ledger read
and the branch it restores come before the plan file is read at all**,
**every remaining read comes before the first creation**, **branch selection
comes before staging**, **ship-set post-verification comes before PR
creation**, **the branch/PR-head identity check comes before every push,
watch and merge**, and **the message `build_squash_message()` returns is what
decides whether the merge happens and what body it carries**. None of these
can be moved later -- each leads to a hard-to-undo outcome: a resume
that cannot find its own commit and starts over, a second PR for work that
already has one, renaming `main`, merging an unreviewed sibling document,
pushing into somebody else's PR, and a squash commit that breaks the
convention.

**Why the ledger read has to come first** is the interaction between two
rules that are each right on their own. The terminal branch rule restores the
caller's branch on exit, and a freshly authored plan document is untracked on
that branch -- it exists only in the commit the interrupted run made on the
ship branch. Reading the document before restoring that branch would
therefore classify a resumable run as `new`, or fail to find the file at all,
and open a second PR for work that already has one. Persisting the ship
branch is what makes the two rules compose; the existing issue and PR markers
alone cannot, because neither names a branch.

Unlike `run-plan`, this command creates no worktree, so it changes the target
repository's checkout directly. Running it in a repository where `run-plan`
is executing puts the two in contention over the same checkout. The driver
confirms at the start that the ship-set delta -- PR 1's definition, computed
against the baseline this command snapshots before doing anything -- carries
no tracked modification outside the ship-set, and does not proceed otherwise.
An untouched pre-existing draft is outside that delta, so the check does not
refuse in the state the Background calls normal; the same draft rewritten or
deleted is inside it, so the exclusion is not a hole anything can hide in.

`gh_review.run_gh_review()` takes a `FixBudget`. It has no budget axis of its
own: the fixes it dispatches are charged to the `review` stage, and its own
cycle ceiling comes from `FixBudget.gh_review_cap()`. So this command builds
a fresh `FixBudget` and passes it, and the remaining axes stay unspent
because nothing on the document path spends them.

The adapter exists because the reused watch loop was written for a code PR:
it names one role, expects that role to have committed by the time the loop
pushes, and pushes whether or not anything changed. The return value cannot
express "do not push" -- the loop reads it only to decide whether to parse
fixed-bullet lines -- so the halt path is an exception rather than a value.
Raising is not a stylistic choice here: it is the only seam that reaches
before the push without editing `gh_review.py`. `[key: fix-role]`'s option
(iii) -- no automatic fixing -- means the adapter is simply not installed and
the driver reports the findings for a person; the other two options both need
it, which is why it is specified here rather than left to the decision.

This is the only PR in the plan that touches an existing caller surface
(`reasona/cli.py`) or the two documentation files, so no other PR shares
a file with it and its two edges are the whole of its ordering.

**Tests (positive + negative)**: the call order ledger read -> branch
restore -> preflight -> issue and PR markers -> duplicate read -> branch ->
commit -> issue -> PR -> watch -> (merge) pinned (each step replaced by a
double that records the call order); calling with `--no-merge` stopping at
the open PR with the merge function never called; calling without
`--no-merge` (the default) reaching the merge after the guard passes; a
takeover from a remembered
ledger PR, and one from a duplicate, each starting on an unrelated current
branch, each standing on the PR's own head branch for the watch and any push
with no second branch created, and each ending on the branch the command
started on; the remembered URL handed to `create_pr()` rather than
re-checked by the driver; **a newly authored, untracked plan interrupted
right after the commit, its checkout restored to base so the file is absent
there, and the identical CLI invocation run a second time -- the recorded
ship branch checked out before the plan file is read, the state classified
`committed`, and neither a second branch nor a second commit created**; the
ship branch recorded by `save_progress()` before the commit and cleared by
`clear_progress()` only after a successful merge; the adapter dispatching the
role `[key: fix-role]` selects and committing a `doc`-kind edit before the
loop's push; the reuse mapping's post-condition test passing against the
driver as written; a squash body tripping B4 merged title-only with the body
dropped, asserted through the message `final_phase.build_squash_message()`
returns rather than through a verdict string; the command starting normally
in a checkout carrying several untracked sibling drafts, and the adapter
running a full fix cycle there without halting on them; the adapter halting
with `FixHalted` BEFORE any commit or push when a dispatch rewrote or deleted
one of those pre-existing sibling drafts, asserted for the rewrite and the
deletion separately; the terminal branch
rule asserted as one outcome per path
-- the starting branch on rejection, on failure and on open-PR success, and
base after a merge that deleted the ship branch; the CLI normalizing
`--workdir` to an absolute path; `ship-plan --help` exiting 0. On the negative
path: no branch even created when preflight rejects; no branch and no second
PR created when a duplicate exists but its head cannot be fetched; a mismatch
between the checked-out branch and the PR head failing before the watch,
before the push and before the merge, each separately; no PR created and a
failure returned when the commit contains a path other than the plan file;
`FixHalted` raised and NO `git push` invoked, with the `review` stage
unspent and the halt reason reaching the driver's result, asserted separately
for the role-changed-nothing, role-failed and role-wrote-outside-the-ship-set
cases; a recorded ship branch that no longer exists reported and the run
continuing as a fresh one; a plan file absent on the branch finally checked
out rejected with that reason rather than classified `new`; the merge
function never called when `build_squash_message()` returns no message; no
merge and a failure when the up-to-date gate exhausts its attempt limit; the
command not starting when a TRACKED file outside the ship-set is modified;
interruption simulated after the commit, after issue creation and after PR
creation, each
leaving the branch, commit, issue and ledger markers in place and the
starting branch restored, and each resumed by a second call that creates
nothing twice; the result staying a success with a warning attached when the
cleanup step fails.

**Rollback**: this adds one new module and one CLI subparser, so reverting is
one commit. PR 1 and PR 2 each stand on their own without this unit, and
reverting does not change the behaviour of the existing commands.

## Open decisions (human)

- [key: command-name] What to name the command.
  - Background: the existing commands are `run-plan` and `make-plan`, a
    `<verb>-plan` shape. `pr-plan` puts a noun in the verb slot, but its
    correspondence with the port source's `gh-plan` is clear and it is the
    name the user specified.
  - Options: (i) `pr-plan` -- the name the user specified; (ii) `ship-plan`
    -- consistent with the existing naming shape and continuous with
    `run-plan`'s own "ship" vocabulary (`--no-ship` opts out of it now, but
    the word is `run-plan`'s); (iii) `pr-plan` as the canonical name
    with `ship-plan` as an alias
  - decided: (ii) -- `target-dev-plugins`' own command is `/gh-plan`, a noun,
    so there is no literal name to match here; the choice is between
    `reasona`'s two existing shapes. `ship-plan` keeps every command a
    `<verb>-plan` (`run-plan`, `make-plan`, `ship-plan`), where `pr-plan`
    would be the one noun-slot exception.
- [key: merge-optin] Whether merging should be the default behaviour.
  - Background: the port source `gh-plan` finishes through the merge in one
    call. `run-plan` used to make PR creation and merging opt-in via `--ship`
    and `--merge`, but has since flipped to opt-out (`--no-ship`/
    `--no-merge`) -- a plain invocation now ships and merges. On the document
    path PR creation is the command's whole purpose, so there is no
    equivalent of `--ship`/`--no-ship` and only the merge is left to decide.
  - Options: (i) opt in with `--merge`; (ii) merge by default with
    `--no-merge` to opt out -- the same behaviour as `gh-plan`, and now also
    `run-plan`'s own; (iii) merge by default but stop without merging when the
    document still carries undecided decisions
  - decided: (ii) -- matches `run-plan`'s current convention, which is the
    reason the earlier default of (i) had been given. It also matches
    `gh-plan` itself more closely than any other option: `gh-plan`'s own §1
    flag table has no merge opt-out AT ALL -- a run that reaches its merge
    step (§5.3) always merges -- so (ii)'s "merge unless told not to" is
    the closer reading of the source, and (i)'s "merge only when told to"
    is the one that actually diverges from it.
- [key: ci-gate] Whether to run the target repository's full CI on a
  document-only PR.
  - Background: `gh_pr.run_gh_pr()` runs `ci_gate.run_full()` right before
    opening a PR. Running it on a PR where not a line of code changed costs
    time and can fail for reasons unrelated to the change. Not running it, on
    the other hand, misses the rare case where a document change breaks the
    build. **Updated after this decision was first made:** `ci.doc`
    (`feat: Add ci.doc gate for markdown-only PR units`, landed after the
    decision below) means `run_gh_pr()` no longer reaches for `ci.full`
    unconditionally either -- `ci_gate.classify_change()` already routes a
    markdown-only diff, exactly the shape a document-only PR always has, to
    `ci.doc` instead. This repository's own `.reasona/reasona.yaml` configures
    `ci.doc` as `npx --yes markdownlint-cli2 '**/*.md'`, a repo-wide lint, not
    the single-file scope `format_gate.gate()` runs.
  - Options: (i) run the markdown lint only -- `format_gate.gate()`;
    (ii) run `ci.full` too; (iii) lint only by default, with a `--full-ci`
    flag for the full run; (iv) run `ci.doc` too, alongside
    `format_gate.gate()`, the way a markdown-only code PR already would
    through `run_gh_pr()`
  - decided: (i), unchanged -- `gh-plan` itself never runs anything but the
    markdown gate on a plan-only PR: §2.1's preflight is
    `check_plan`/`parse_plan`, and §3's only cited gate is `/gh-pr`'s own
    `make lint-md`. Nothing in the source touches a full CI/build step for
    this path at all. (iv) was considered once `ci.doc` surfaced, and
    rejected as redundant rather than wrong: `ci.doc` here is configured to
    run `markdownlint-cli2` over the whole repository, while
    `format_gate.gate()` already lints the one file this command touches --
    running both would fail (or pass) on the same tool's verdict twice, once
    scoped and once not. PR 3's `NOT_ON_DOCUMENT_PATH` mapping records `ci.doc`
    by name, alongside `ci.full`, as a step this path does not call, so the
    AST-walk test that derives the mapping from `run_gh_pr()`'s own source
    has a name to match against instead of failing on an unrecognized call.
- [key: body-source] What to build the PR and issue BODY text from -- the
  TITLE is out of this decision's scope, see PR 1's own item on it.
  - Background: `run-plan` has an LLM summarize the actual diff through
    `gh_pr.generate_pr_summary()`, whose result also replaces the
    deterministic title through `_title_from_summary()`. A plan document is
    itself prose written for a person to read, so extracting deterministically
    from the document may be enough for the body. Whichever option is
    taken, PR 3's `NOT_ON_DOCUMENT_PATH` mapping records it, so the skipped
    step stays visible in code.
  - Options: (i) extract the body deterministically from the document --
    zero model calls; (ii) burn one LLM summary for the body, the way
    `generate_pr_summary()` does for its own -- its title-override half is
    not part of any option here, and is never taken on the document path
    regardless of which option is chosen (see PR 1's own item); (iii)
    deterministic by default with a flag to turn the LLM summary on
  - decided: (ii) -- `gh-plan`'s own §2.4 instructs the dispatching agent to
    "summarize, never paste the plan verbatim" when building the issue and
    PR bodies; that same section derives the TITLE with no model step at
    all, which is why the title stays out of this decision on both sides.
    (ii)'s body summarization is a closer match to "summarize" than
    deterministic extraction is; PR 1's `plan_doc_body.py` stays exactly as
    designed and becomes the fallback for when no model or rundir is
    available, mirroring how `build_pr_body()` already coexists with
    `generate_pr_summary()` on the code path. Unlike the code path, the
    document path's title stays out of reach of this summary call entirely
    (see PR 1's own item and the Background above) -- a deliberate,
    document-path-only deviation from `generate_pr_summary()`'s full
    behaviour, not an oversight.
- [key: fix-role] Which role to dispatch a fix to when gh-review picks up CI
  or bot findings.
  - Background: `reasona.role_preamble` has three kinds -- `dev`,
    `review` and `doc` -- and `doc` carries the constraint "edit exactly one
    named document and do not run git at all". But a fix on this path has to
    be committed and pushed to the PR, and the reused
    `gh_review.run_gh_review()` dispatches under one fixed role name and
    pushes `HEAD` without committing anything itself. Every option below
    therefore runs through PR 3's adapter rather than through the loop's own
    dispatch; the choice here is only which role the adapter dispatches.
  - Options: (i) dispatch as the `doc` kind and have the adapter do the
    committing; (ii) dispatch as the `dev` kind and let the role commit
    itself -- the same behaviour as `run-plan`; (iii) do no automatic fixing
    on a document PR: the adapter is not installed and the driver reports the
    findings for a person
  - decided: (i) -- `gh-plan` runs in-process in the SAME agent for its
    whole flow (its own line 27: "It spawns no sub-agents and needs no
    `run.py`") and that agent only ever edits the one plan file it is
    shipping. The `doc` kind's own constraint -- edit exactly one named
    document, never run `git` -- is the closer match to that behaviour
    than `dev`'s open-ended commit access, which exists in this project for
    a role editing arbitrary source across a whole worktree.
- [key: scope-guard] Whether to allow markdown outside `docs/plans/`.
  - Background: the port source rejects markdown outside `docs/plans/` too.
    There are real cases, though, of wanting to fix one line of `README.md`'s
    plan list while shipping a plan document.
  - Options: (i) `docs/plans/` only -- reject any path outside it; (ii) do
    not ask about the path as long as it is markdown; (iii) `docs/plans/`
    only by default, with `--allow <path>` to name an exception
  - decided: (i) -- `gh-plan` §2.3 states this exactly: "any markdown
    outside `docs/plans/`" is a hard stop, on the same line as the
    non-markdown check, with no exception mechanism of its own. (i) is a
    verbatim match, not an approximation.
- [key: md-lint-config] Which markdownlint configuration the format gate
  judges a plan document against.
  - Background: `plan.format_gate.gate()` runs `markdownlint-cli2` with
    whatever configuration the target repository provides. At the time this
    decision was first made, this repository provided none, so markdownlint's
    defaults applied, and the default `MD025.front_matter_title` pattern
    matched the per-unit `title:` keys that `plan-format.md` requires in the
    manifest. Every plan document under `docs/plans/` therefore reported a
    false `MD025`. This document carries an inline
    `markdownlint-configure-file` comment that clears it. **Updated after this
    decision was first made:** `ci.doc` (the same change noted under
    `[key: ci-gate]`) added a repository-level `.markdownlint-cli2.jsonc`,
    unrelated to this plan, that turns `MD025` off for every markdown file in
    the repository. Option (ii) below, previously rejected as its own
    separate change, has therefore already happened -- just not for this
    plan's own reason. The inline comment this document already carries is
    now redundant with the repository config, not in conflict with it.
  - Options: (i) keep the per-file inline comment in each plan document;
    (ii) add a repository-level `.markdownlint-cli2.jsonc` that clears
    `MD025.front_matter_title` for `docs/plans/**`; (iii) change
    `format_gate` to pass its own configuration so no repository file is
    needed
  - decided: (i), unchanged -- the inline comment is harmless to leave in
    place even now that (ii) exists for an unrelated reason, and removing it
    is not a prerequisite for any PR here. The reasoning that first chose (i)
    still holds for why this plan itself does not add or own
    `.markdownlint-cli2.jsonc`: the inline comment was the only remedy that
    worked for a document shipped BEFORE any of this plan's PRs land, which
    is this document's own case, and it adds no file that no PR in this plan
    owns. Options (ii) and (iii) also change the lint verdict of the five plan
    documents already under `docs/plans/`, which is a separate change with
    its own review; whoever takes it up owns
    `.markdownlint-cli2.jsonc` or `reasona/plan/format_gate.py` and
    `tests/plan/test_format_gate.py`, and it is not a prerequisite of any PR
    here.
<!--
  The manifest above gives each PR unit a `title:` key, which plan-format.md
  requires. markdownlint's default `front_matter_title` pattern matches those
  nested keys and then reads the H1 below as a second top-level heading. The
  front matter declares no document title, so clearing the pattern removes a
  false positive rather than silencing a rule. `[key: md-lint-config]` holds
  the question of where this configuration should live.
-->
<!-- markdownlint-configure-file { "MD025": { "front_matter_title": "" } } -->
