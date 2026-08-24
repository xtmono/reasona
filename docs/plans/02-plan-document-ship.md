---
plan: plan-document-ship
index_family: arabic
pr_units:
  - index: 1
    title: "Add plan-document preflight and ship-set decision"
    type: feat
    depends_on: []
    files:
      - reasona/plan_doc.py
      - tests/test_plan_doc.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/test_plan_doc.py -q"
        expect: exit0
  - index: 2
    title: "Add the issue and PR body builder for plan docs"
    type: feat
    depends_on: []
    files:
      - reasona/plan_doc_body.py
      - tests/test_plan_doc_body.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/test_plan_doc_body.py -q"
        expect: exit0
  - index: 3
    title: "Add the unimplemented B4, B5, B6 to the squash guard"
    type: feat
    depends_on: []
    files:
      - reasona/squash.py
      - tests/test_squash.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/test_squash.py -q"
        expect: exit0
  - index: 4
    title: "Add the pr-plan driver and CLI subcommand"
    type: feat
    depends_on: [1, 2, 3]
    files:
      - reasona/pr_plan.py
      - reasona/cli.py
      - tests/test_pr_plan.py
      - tests/test_cli.py
      - README.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/test_pr_plan.py tests/test_cli.py -q"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run reasona pr-plan --help"
        expect: exit0
      - id: AC-4-3
        cmd: "uv run pytest tests/ -q"
        expect: exit0
---

# The plan-document ship command -- `reasona pr-plan`

## Background -- why this plan holds

`run-plan` drives one unit from cycle-0 through squash-merge in a single invocation. The unit's
output is code, and everything that judges that code -- review, scan, acceptance criteria -- is a
mechanical decision, so there is no point where a human has to step in.

`make-plan` is not like that. Its output is a plan document, and whether that document is right is
settled by a person reading it. Convergence in `make-plan` means the reviewer roles agreed, not that
a human approved, and the document may still carry `## Open decisions (human)`. So authoring and
shipping cannot be one command; a document whose authoring is finished has to be shipped separately,
after a person has read it.

That separation exists in the port sources too. `dev-ralf` finished the code path in one action, and
`plan-ralf` called `gh-plan` separately after convergence to put the document on main. `reasona`
has `run-plan` (= `dev-ralf`) and `make-plan` (= `plan-ralf`); only the equivalent of `gh-plan` is
missing. This plan fills that slot.

### What can and cannot be reused from `run-plan`'s ship path

`run-plan`'s ship path is `gh_pr.run_gh_pr()` -> `gh_review.run_gh_review()` ->
`final_phase.squash_merge()`. Setting each step against what shipping a document needs gives this.

| Step | Current implementation | On the document path |
|---|---|---|
| structure gate | none (CI judges code) | reuse `plan.check_plan.check()` + `plan.parse_plan.parse()` |
| markdown lint | `ci.full` inside `gh_pr` | reuse `plan.format_gate.gate()` |
| duplicate PR check | `gh_pr.find_duplicate_pr()` | reuse as-is |
| issue creation | `gh_pr.create_issue()` | reuse as-is |
| securing a branch | `gh_pr.rename_branch_for_pr()` -- **renames the current branch** | not reusable, needs new code |
| PR body | `gh_pr.build_pr_body()` -- `## Plan reference` fixed | not reusable, needs new code |
| PR meta validation and repair | `gh_pr.validate_pr_meta()` / `repair_pr()` | reuse as-is |
| PR creation | `final_phase.create_pr()` | reuse as-is |
| CI and bot watching | `gh_review.run_gh_review()` | reuse as-is -- it is not tied to a unit |
| up-to-date gate | `final_phase.is_up_to_date()` / `sync_main()` | reuse as-is |
| squash body | `squash.build()` / `squash.guard()` | reuse, but the guard needs extending |
| squash merge | `final_phase.squash_merge()` | reuse as-is |
| resume markers | `ledger`'s issue and PR markers | reuse as-is |

Only two entries are not reusable, but `run_gh_pr()` runs these steps in order inside one function
and takes a single `PRUnit` as its argument. A plan document has no `PRUnit` -- and even if it did,
that would be the unit the document *describes*, not the document itself -- so because of those two
entries the function cannot be called whole. This plan therefore **does not reuse `run_gh_pr()`; a
new driver assembles the primitives underneath it directly.**

### Three hazards specific to a plan document

**First, the branch rename lands on `main`.** `rename_branch_for_pr()` renames whichever branch is
currently checked out. `run-plan` calls it on the unit branch of a unit-scoped worktree, so it is
safe. `pr-plan` starts on the target repository's own checkout, and that checkout is usually `main`.
Calling the same function from the same place renames `main`. So the driver **creates its own branch
and moves onto it before anything else**, then proceeds.

**Second, the concept of a ship-set does not yet exist in this repository.** Under `run-plan` the dev
role commits inside its own worktree, so the driver has never decided what to stage. `pr-plan`
commits directly in the target repository's checkout. And a repository in the middle of planning
**normally carries several untracked plan drafts.** Staging a sibling draft alongside puts an
unreviewed document on `main`, where it reads as an approved one until someone reverts it. The
ship-set is confined to the one named plan file, and after the commit it is verified that only that
one actually went in.

**Third, the squash body guard does not implement the codes this path needs most.**
`guard()` in `reasona/squash.py` implements only B1, B2, B3, B7, and B8 -- as its own comment
says -- and **B4, B5, and B6 are unimplemented.** B5 is "do not write a `docs/plans/*.md` path in the
body" and B6 is "do not write `PR-<n>`". Shipping a plan document is exactly the moment the urge to
name the file path and to call the document's own units `PR-1` is strongest. That they went
unimplemented without incident so far is because those two spellings rarely appear in a code PR's
body, and opening document PRs changes that condition.

### What is done differently from the port source

`gh-plan` locates `check_plan.py` and `squash_guard.py` by probing host paths (`$HOME/.claude`,
`$HOME/.codex`, ...), because the two tools live in different skill packages. In `reasona` both
are modules in the same package, so no probing is needed and the "probe failed" failure path
disappears with it.

`gh-plan` finishes through the merge in one call. This plan follows `run-plan`'s convention instead:
**PR creation is the default and merging happens only when `--merge` is given.** Not putting an
outward-facing, hard-to-undo change to the target repository's real GitHub state in the default is a
convention this repository already settled.

### What this plan does not adopt

- No worktree is created. The output is one document and there are no units to run in parallel.
- No dev, review, bugbot, compliance, or final_audit cycle is run. `make-plan` already reviewed the
  document's content, and the judgement after that belongs to a person.
- `ship_gate` and acceptance-criteria execution are not called. What has acceptance criteria to run
  is the units the document describes, not the document itself.
- Several plan documents are not shipped at once. One document, one PR, per invocation.

### Execution order

PR 1, 2, and 3 do not overlap -- 1 and 2 each create one new module and 3 modifies one existing
module. All three can run at the same time. PR 4 gathers the three into the driver and the CLI
surface. PR 3 is a predecessor of PR 4 not because of file overlap but because the B5 and B6 guards
have to exist by the time the first document PR is opened.

## PR 1: Add plan-document preflight and ship-set decision

**Items**:
- [ ] Create `reasona/plan_doc.py`. It is a pure module that reads one plan document, decides
      whether it is in a shippable state, and returns the values shipping needs in a single result
      object. This module makes no `git` or `gh` call and starts no process -- the repository state
      the decision needs arrives as arguments.
- [ ] Call the structure gate. If `reasona.plan.check_plan.check()` returns a `FAIL` verdict,
      reject and carry its `violations` through. Reject the same way when
      `reasona.plan.parse_plan.parse()` reports `has_manifest` false or an empty `pr_units`.
- [ ] Call the markdown lint gate. Use `reasona.plan.format_gate.gate()`, and when the target
      repository has no lint configuration and the gate is skipped, do not reject -- record it in the
      diagnostics only.
- [ ] Classify the document state three ways: **new** (the file is untracked), **update** (tracked
      with changes in the working tree), and **nothing-to-ship** (tracked, no changes, and no commits
      ahead of base). The third is a rejection, and it is what stops a re-run after a successful
      merge from opening an empty PR.
- [ ] Compute the ship-set. It is the named plan file and **nothing else**. Other untracked drafts in
      the same directory and unrelated modified files are all excluded. Carry that set in the result
      object so the driver uses it directly for staging.
- [ ] Apply the scope guard. Reject when a single non-markdown path appears in the diff against base
      or in the working-tree changes. Untracked sibling drafts never enter the ship-set, so they do
      not trip this guard -- the guard looks only at **the ship-set and what is already committed**.
- [ ] Derive the commit subject. Take the document's first `# ` line, strip a `Plan <n>: ` prefix,
      and append `PRD author` (new) or `PRD update` (update) depending on the state. Shorten the
      subject side so the whole thing including `docs: ` stays within 100 display columns. The
      display-column calculation reuses the width computation `reasona.squash` already has and is
      not built a second time.
- [ ] Extract the context the body builder (PR 2) will use at the same time: the document's H1, the
      prose between the H1 and the first `## PR ` (the part corresponding to `## Background` or
      `## Context`), the manifest's unit count with each unit's index, title, and `depends_on`, and
      the total and undecided entry counts under `## Open decisions (human)`. The prose is carried
      whole and not truncated -- summarizing is the body builder's responsibility.

**Design / cross-PR notes**: this module does not query repository state directly, for the sake of
testing. Depending on `git` output would mean building a temporary repository to test a single state
classification, and covering the three states crossed with the scope guard would need more than ten
of them. The querying is done by PR 4's driver, and this module receives the already-queried values
(tracked or not, the working-tree change list, the change list against base). The result object's
field names follow this repository's existing result objects (`GhPrResult`, `GhReviewResult`) rather
than `gh-plan`'s RESULT block names.

**The reason for reusing the display-column calculation** is a record the port source left. `gh-plan`'s
own `T2` check counted bytes, which rejected an ordinary Korean subject line the shared tool passes,
and that record survives as the sentence "a second implementation of the same rules is how they drift
apart". `squash.py` in this repository already counts display columns, so a second implementation is
not built.

**Tests (positive + negative)**: a document that passes both the structure and lint gates judged
shippable; the three states new / update / nothing-to-ship each classified correctly; `PRD author`
appended for new and `PRD update` for update; a `Plan 12: ` prefix stripped; a long CJK title
shortened to within 100 display columns including `docs: ` (with wide characters counted as two
columns); an untracked sibling draft staying out of the ship-set; the manifest context (unit count,
undecided-decision count) extracted exactly. On the negative path: a document failing the structure
gate rejected with its violations carried in the result; a document with no manifest rejected;
nothing-to-ship rejected; a committed change outside the ship-set carrying a `.rs` or `.py` path
rejected; markdown outside `docs/plans/` disposed of in the way `[key: scope-guard]` decides; no
rejection when the lint gate is skipped for want of configuration.

**Rollback**: only two new files are added and nothing on an existing path calls them, so reverting
is one commit.

## PR 2: Add the issue and PR body builder for plan docs

**Items**:
- [ ] Create `reasona/plan_doc_body.py`. It takes the context PR 1 extracted and produces the PR
      title, the PR body, the issue title, and the issue body.
- [ ] The PR title is `docs: <subject>` and nothing else. A plan document is a document whatever it
      describes, so the type is always `docs`. Title assembly reuses `gh_pr.build_pr_title()`.
- [ ] The PR body is four parts: `## Changes`, `## Why we need this`, `## Test`, and `Closes #N`.
      **The `## Plan reference` section is not included** -- in this PR the plan is the change, so
      there is no upstream plan to reference, and a reference pointing at itself is not information.
- [ ] This module does not itself verify that the title and body it produced pass
      `gh_pr.validate_pr_meta()`'s P1 through P7. The validation is done by the driver with the
      existing function. It does have to produce output that passes, and that fact is pinned by a
      test.
- [ ] The issue body uses `gh_pr.ISSUE_SECTIONS`' three-section skeleton as-is. The skeleton itself
      came from the target repository's conventions, so there is no reason for a document PR to
      differ.
- [ ] Each section's content is built from the plan document's context. `Changes` lists the
      manifest's units one per line, `Why` is the document's background prose shortened to a set
      length, and `Test` is the fact that the acceptance criteria the document describes have not run
      yet and that the structure and lint gates passed.
- [ ] **Do not paste the plan document in full into the body.** A pasted body drifts from the
      document every time the document is revised, and the reader cannot tell which one is
      authoritative.
- [ ] When undecided `## Open decisions (human)` entries exist, state their count and each entry's
      `key` in the body. Someone opening the PR should be able to see what is still unsettled without
      opening the document.

**Design / cross-PR notes**: whether the body is built deterministically or by burning one LLM
summary is decided by `[key: body-source]`. Either way this module's outer shape is the same -- take
a context, return four strings -- so a late decision does not block PR 4's assembly. The default is
deterministic extraction because a plan document is already prose written for a person to read, and
running a summarizing model over it again buys little.

The reason for a new module rather than changing `build_pr_body()` to make `## Plan reference`
optional is that the function's section composition is a contract fixed by measuring the target
repository's 60 most recently merged PRs. Keeping a different contract in a different function
preserves both contracts whole, where branching one would not.

**Tests (positive + negative)**: the produced title and body giving zero violations from
`gh_pr.validate_pr_meta()`; no `## Plan reference` in the body; the N in `Closes #N` equal to the
issue number given; the issue body carrying all three sections in the fixed order; the unit list in
manifest index order; the count and keys appearing in the body for a document with undecided
decisions; that sentence absent for a document with none. On the negative path: the body staying
within its set length even for a document with very long background prose; all four sections filled
even for a document with no background section at all; a `##` heading inside the document not leaking
out at the same level as the body skeleton's sections (the same problem `gh_pr._demote_headings`
solves).

**Rollback**: only two new files are added and nothing on an existing path calls them, so reverting
is one commit.

## PR 3: Add the unimplemented B4, B5, B6 to the squash guard

**Items**:
- [ ] Add **B5** to `guard()` in `reasona/squash.py`. A markdown path under `docs/plans/`
      appearing in the body is a violation. The rule that a plan is named by its name and unit index
      rather than by a path is already recorded, on the same grounds, in `gh_pr.build_pr_body()`'s
      comment.
- [ ] Add **B6**. A `PR-<n>` spelling in the body is a violation. Calling the document's units
      `PR 1`, with a space, stays allowed.
- [ ] Add **B4**. The body must consist of `- ` bullets only, and a prose line mixed in is a
      violation. A bullet's continuation lines (indented follow-ons) are not prose.
- [ ] Decide whether the three codes belong in the `RECORD_ONLY` set. That set is what splits
      `classify()` between demoting to `TITLE_ONLY` and passing as `PASS_WITH_NOTES`. Unlike B8,
      which is record-only, B4, B5, and B6 are violations an author can fix, so they do not go in.
- [ ] Remove the module comment's sentence saying "B4-B6 are unimplemented". Leaving it makes the
      next reader hunt for a defect that is not there.

**Design / cross-PR notes**: these three codes already exist under those numbers in the port source's
own code list. They are filled in under the original numbers rather than renumbered because someone
reading logs from both tools has to read one code, `B5`, as one rule. It is the same reason
`squash.py`'s existing comment left B7 as B7 instead of pulling it down to B4.

B5 judges the body string only. A plan's name appearing in the squash **title** is normal (the
subject of `docs: <subject>` is the plan's own title), and a path in the title is already handled
separately by T2.

**Tests (positive + negative)**: a normal body with no path giving zero violations; the `PR 1` and
`PR 2` spellings allowed; a body of bullets only passing; the three codes classified `TITLE_ONLY` by
`classify()`. On the negative path: B5 raised for a body containing
`docs/plans/02-plan-document-ship.md`; B6 raised for a `PR-1` spelling; B4 raised when one prose line
sits between bullets; an indented continuation line not triggering B4; the existing B1, B2, B3, B7,
and B8 tests still passing.

**Rollback**: this adds three checks in one existing module, so reverting is one commit. Reverting
breaks no other unit -- the guard just loosens.

## PR 4: Add the pr-plan driver and CLI subcommand

**Items**:
- [ ] Create `reasona/pr_plan.py`. It is the driver that takes PR 1's decision and PR 2's bodies
      and performs the actual shipping in order.
- [ ] Query repository state and pass it to PR 1's decision function. Read whether the file is
      tracked, the working-tree change list, and the change list against base with `git`. On a
      rejection, stop here and report the reason verbatim.
- [ ] **Create the branch first.** Before staging the plan file, create a new branch and move onto
      it. Do not call `rename_branch_for_pr()` -- it renames the current branch, and the place this
      command starts is usually `main`.
- [ ] Stage and commit the ship-set only. The commit subject is `docs: <subject>`. Right after the
      commit, confirm with `git show --name-only` that only that one file went in, and if more did,
      fail out without proceeding to the merge.
- [ ] Check with `gh_pr.find_duplicate_pr()` whether an open PR with the same title exists. If one
      does, take it over rather than creating a second.
- [ ] Read the `ledger`'s existing issue and PR markers first. If an earlier run already created an
      issue or a PR, reuse it rather than creating another. Record the marker when one is newly
      created. This is the same convention `run-plan` uses for a unit; only the plan name and stage
      name combination differs.
- [ ] Proceed `gh_pr.create_issue()` -> `final_phase.create_pr()`, and when
      `gh_pr.validate_pr_meta()` reports violations, repair them within the attempt limit using
      `gh_pr.repair_pr()`.
- [ ] Call `gh_review.run_gh_review()` and watch until CI and bot findings settle. Which role fixes a
      finding is decided by `[key: fix-role]`.
- [ ] Apply the up-to-date gate. When `final_phase.is_up_to_date()` is false, merge base in, and when
      the head SHA changed, run the watch again. Repeat within the attempt limit and fail out when it
      is exhausted.
- [ ] Merge only when `--merge` was given. Build the body with `squash.build()`, check it with
      `squash.guard()`, then call `final_phase.squash_merge()`. Do not merge when the guard returns
      `FAIL`. Without `--merge`, stop at the open PR and report that.
- [ ] Clean up after the merge. Return to base, `git pull -p --ff-only`, delete the remote branch,
      delete the local branch, and then **prune a second time**. The first pull ran before the remote
      ref was deleted, so a tracking ref survives it. A cleanup failure is a warning and not a
      failure -- the document is already on main.
- [ ] Build the result object. It holds the plan path, the issue number, the PR number and URL, the
      branch, whether the merge happened and its SHA, whether the local base is synced, whether the
      branch was deleted, the manifest's unit count, the undecided-decision count, and the failure
      reason. Render a human-readable summary the same way `run-plan` renders its result.
- [ ] Add a `pr-plan` subcommand to `reasona/cli.py`. It takes the plan file as a positional
      argument plus `--workdir`, `--base`, `--merge`, `--gh-review-max-wait`, and the role model flag
      used for fixing findings. Follow the same absolute-path `_workdir()` convention the existing
      subcommands use.
- [ ] Note this command in `README.md` as the step after `make-plan`. Add a new section to
      `docs/ARCHITECTURE.md` recording why `run_gh_pr()` is not reused and the branch rename hazard.

**Design / cross-PR notes**: the order is the contract. **Branch creation comes before staging**,
**ship-set post-verification comes before PR creation**, and **passing the guard comes before
merging**. None of the three can be moved later -- each leads to a hard-to-undo outcome: renaming
`main`, merging an unreviewed sibling document, and a squash commit that breaks the convention.

Unlike `run-plan`, this command creates no worktree, so it changes the target repository's checkout
directly. Running it in a repository where `run-plan` is executing puts the two in contention over
the same checkout. The driver confirms at the start that the working tree is clean apart from the
ship-set, and does not proceed otherwise.

`gh_review.run_gh_review()` requires a `FixBudget`. A document PR has none of the other budget axes
(review, scan, final), so this command builds a budget with the gh-review axis filled and passes it.

**Tests (positive + negative)**: the call order decision -> branch -> commit -> issue -> PR -> watch
-> (merge) pinned (each step replaced by a double that records the call order); calling without
`--merge` stopping at the open PR with the merge function never called; calling with `--merge`
reaching the merge after the guard passes; an earlier run's issue and PR markers taken over rather
than recreated; no second PR created when a duplicate exists; the CLI normalizing `--workdir` to an
absolute path; `pr-plan --help` exiting 0. On the negative path: no branch even created when
preflight rejects; no PR created and a failure returned when the commit contains a path other than
the plan file; the merge function never called when `squash.guard()` returns `FAIL`; no merge and a
failure when the up-to-date gate exhausts its attempt limit; the command not starting when the
working tree is dirty with changes outside the ship-set; the result staying a success with a warning
attached when the cleanup step fails.

**Rollback**: this adds one new module and one CLI subparser, so reverting is one commit. PR 1, 2,
and 3 each stand on their own without this unit, and reverting does not change the behaviour of the
existing commands.

## Open decisions (human)

- [key: command-name] What to name the command.
  - Background: the existing commands are `run-plan` and `make-plan`, a `<verb>-plan` shape.
    `pr-plan` puts a noun in the verb slot, but its correspondence with the port source's `gh-plan`
    is clear and it is the name the user specified.
  - Options: (i) `pr-plan` -- the name the user specified; (ii) `ship-plan` -- consistent with the
    existing naming shape and continuous with `run-plan --ship`'s vocabulary; (iii) `pr-plan` as the
    canonical name with `ship-plan` as an alias
  - Default if unresolved: (i)
- [key: merge-optin] Whether merging should be the default behaviour.
  - Background: the port source `gh-plan` finishes through the merge in one call. This repository's
    `run-plan` makes PR creation and merging opt-in via `--ship` and `--merge`. On the document path
    PR creation is the command's whole purpose, so there is no equivalent of `--ship` and only the
    merge is left to decide.
  - Options: (i) opt in with `--merge` -- the same convention as `run-plan`; (ii) merge by default
    with `--no-merge` to opt out -- the same behaviour as `gh-plan`; (iii) merge by default but stop
    without merging when the document still carries undecided decisions
  - Default if unresolved: (i)
- [key: ci-gate] Whether to run the target repository's full CI on a document-only PR.
  - Background: `gh_pr.run_gh_pr()` runs `ci.full` right before opening a PR. Running it on a PR
    where not a line of code changed costs time and can fail for reasons unrelated to the change.
    Not running it, on the other hand, misses the rare case where a document change breaks the build.
  - Options: (i) run the markdown lint only -- `format_gate.gate()`; (ii) run `ci.full` too;
    (iii) lint only by default, with a `--full-ci` flag for the full run
  - Default if unresolved: (i)
- [key: body-source] What to build the PR and issue bodies from.
  - Background: `run-plan` has an LLM summarize the actual diff through
    `gh_pr.generate_pr_summary()`. A plan document is itself prose written for a person to read, so
    extracting deterministically from the document may be enough.
  - Options: (i) extract deterministically from the document -- zero model calls; (ii) burn one LLM
    summary the way `generate_pr_summary()` does; (iii) deterministic by default with a flag to turn
    the LLM summary on
  - Default if unresolved: (i)
- [key: fix-role] Which role to dispatch a fix to when gh-review picks up CI or bot findings.
  - Background: `reasona.role_preamble` has three kinds -- `dev`, `review`, and `doc` -- and
    `doc` carries the constraint "edit exactly one named document and do not run git at all". But a
    fix on this path has to be committed and pushed to the PR.
  - Options: (i) dispatch as the `doc` kind and have the driver do the committing; (ii) dispatch as
    the `dev` kind and let the role commit itself -- the same behaviour as `run-plan`; (iii) do no
    automatic fixing on a document PR and hand it to a person
  - Default if unresolved: (i)
- [key: scope-guard] Whether to allow markdown outside `docs/plans/`.
  - Background: the port source rejects markdown outside `docs/plans/` too. There are real cases,
    though, of wanting to fix one line of `README.md`'s plan list while shipping a plan document.
  - Options: (i) `docs/plans/` only -- reject any path outside it; (ii) do not ask about the path as
    long as it is markdown; (iii) `docs/plans/` only by default, with `--allow <path>` to name an
    exception
  - Default if unresolved: (i)
