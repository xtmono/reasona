---
plan: make-plan-worktree
index_family: arabic
pr_units:
  - index: 1
    title: "Add a run-scoped worktree helper"
    type: feat
    depends_on: []
    files:
      - reasona/worktree.py
      - tests/test_worktree.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/test_worktree.py -q"
        expect: exit0
  - index: 2
    title: "Run make-plan in its own worktree and deliver the result"
    type: feat
    depends_on: [1]
    files:
      - reasona/plan/orchestrate.py
      - reasona/cli.py
      - tests/plan/test_orchestrate.py
      - tests/test_cli.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/plan/test_orchestrate.py tests/test_cli.py -q"
        expect: exit0
  - index: 3
    title: "Guard read-only roles on the plan half"
    type: feat
    depends_on: [2]
    files:
      - reasona/plan/orchestrate.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/plan -q"
        expect: exit0
  - index: 4
    title: "Document make-plan's worktree and its guard"
    type: docs
    depends_on: [2, 3]
    files:
      - README.md
      - docs/INSTALL.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/ -q"
        expect: exit0
---

# make-plan gets a worktree, and the plan half gets its guard

## Background -- why this plan holds

`run-plan` gives every PR unit its own git worktree, and a read-only role that mutates it is
detected, reverted, and classified `ERROR` (`reasona/agent/worktree_guard.py`). `make-plan` has
neither. Its roles run in the operator's own checkout, and nothing checks what they leave behind.

This plan is numbered `01-3` because it supplements plan 01, the same as its siblings `01-1` and
`01-2`. Plan 01 built the dispatcher that runs a role directly in whatever directory it is handed;
this plan settles what that directory is for `make-plan`, and what happens when a role that may not
write writes anyway.

### What make-plan does today

`dispatch_role()` resolves its working directory in one line:

```python
dispatch_cwd = cwd or paths.repo_root
```

`cwd` is non-`None` only for a reviewer dispatched concurrently -- `_make_reviewer_worktree()` is
called when `len(reviewers) > 1 and paths.is_git_repo`, and its own docstring states the reason:
"Reviewers here are read-only, so a worktree is not needed for content safety -- only to give each
concurrent dispatch its own directory to run in." Every other dispatch, including the `dev` role that
edits the plan document and including the single-reviewer case, runs in `paths.repo_root`.

That produces two exposures, and the second is the sharper one:

| Configuration | Where roles run | What a read-only role can do |
|---|---|---|
| two or more reviewers | each in a throwaway worktree | mutate that throwaway tree, unnoticed |
| **one reviewer** | **the operator's own checkout** | **edit the plan document it is reviewing, or anything else, unnoticed** |

The single-reviewer case is the default configuration -- `plan-models: review:` resolves to one spec
unless the operator writes a list -- so the exposed path is the common one.

### Why "read-only, so a worktree is not needed" no longer holds

That docstring's premise is that a reviewer does not write, so there is nothing to isolate. The
premise is a prompt instruction, not a property. `role_preamble`'s review block says
`READ-ONLY. Do not edit, create, or delete any file in the worktree, and do not commit.` and the dev
half stopped trusting that sentence: `worktree_guard.py` exists precisely because a role told not to
write can still write.

The concrete case is ordinary. A reviewer reading a plan document finds a sentence that contradicts
itself, or a manifest entry whose `files:` list is missing a path. Fixing it is one edit and the model
is trying to help. On the plan half the consequence is worse than on the dev half, because **the
artifact under review is the file being edited**: the reviewer changes the document it is judging,
the next cycle's dev role sees a document it did not write, and the change is attributed to nobody.
`draft.orig.md` -- the copy `setup()` makes of the operator's original draft -- is the only record
that anything moved, and it cannot say who moved it.

### Why a worktree first, and the guard second

The dev half's guard reverts with `git reset --hard <captured HEAD>`. That is safe there because a
unit worktree is disposable and holds nothing but that unit's work. It is **not** safe in an
operator's checkout, which can hold unrelated local work that a reset would destroy. So the guard
cannot simply be pointed at `paths.repo_root`: `make-plan` needs a disposable tree of its own first,
and then the same guard applies to it unchanged.

This ordering is the whole shape of the plan. PR 1 and PR 2 give `make-plan` a worktree; PR 3 puts
the existing guard on it.

### What the port source is doing

`plan-ralf`'s SKILL.md currently states "**No hooks, no worktrees.**" -- its roles run in the
operator's checkout, and it has no guard either, so this is a gap the two tools share rather than a
divergence from the source. The source is being changed in the same direction: a request has gone to
`target-dev-plugins` to give `plan-ralf` worktrees and a guard scoped to them, alongside a matching
request for `dev-ralf`'s own read-only guard.

Because that design does not exist yet, this plan does not try to match its details. What it matches
is the shape `dev-ralf` already has and `run-plan` already ported -- a disposable tree per run, and a
capture/compare/revert around every dispatch by a role that may not write. The two open decisions
below are the places where a later `plan-ralf` design could still argue for a different answer, and
they are worth re-reading when it lands.

### What this plan does not adopt

- The per-reviewer throwaway worktrees are not removed. They exist so concurrent dispatches do not
  share a directory, and that reason survives; they simply branch off the run's worktree instead of
  off the checkout.
- `run-plan`'s per-unit worktree model is not imposed on `make-plan`. There are no PR units here, so
  the run is the only boundary a worktree could have.
- Nothing about the RESULT-block contract, the convergence loop, the escalation drop, or the
  format gate changes. This plan moves where roles run and adds one check around them.
- The dev role is not guarded. It is the role that may write, and the plan document is what it is
  there to write.

### Execution order

PR 1 adds the helper with no caller. PR 2 makes `make-plan` use it and settles how the finished
document gets back to the operator. PR 3 puts the guard on the tree PR 2 created. PR 4 documents
both. PR 2 and PR 3 are a chain rather than siblings because they edit the same module, and splitting
them keeps the worktree move revertible without also reverting the guard.

## PR 1: Add a run-scoped worktree helper

**Items**:
- [ ] Add a run-scoped counterpart to `ensure_unit_worktree()` in `reasona/worktree.py` --
      keyed by plan name alone, with no stage segment, because `make-plan` has no PR units.
- [ ] Reuse `_sync_reasona_config()` unchanged. A `make-plan` worktree needs the project-local
      `.reasona/` config for exactly the same reason a unit worktree does: `git worktree add` does
      not carry ignored files over, and prompt profiles and model settings are resolved from that
      directory.
- [ ] Reuse the existing directory convention -- `<workdir>/.worktrees/<name>` -- so an operator
      finds a `make-plan` worktree where they already look for a `run-plan` one.
- [ ] Reuse on resume rather than recreate, matching `ensure_unit_worktree()`'s own rule: an existing
      directory is an earlier interrupted run of the same plan, and recreating it would throw away
      the draft revisions already in it.
- [ ] Add a removal counterpart that mirrors `remove_unit_worktree()`, including its process reaping,
      so a finished or restarted run leaves nothing behind.
- [ ] Do not change `ensure_unit_worktree()` or any of its callers. This unit adds a sibling.

**Design / cross-PR notes**: the two helpers are separate functions over shared internals rather than
one function with an optional stage, because the branch names must not collide. A unit worktree's
branch carries a stage; a run worktree's does not, and a plan whose name happens to match a stage
name would otherwise land two different things on one branch.

Reuse-on-resume is what makes a re-run of the same `make-plan` command continue rather than restart,
which is the resume mechanism this project already relies on everywhere else.

**Tests (positive + negative)**: a run worktree created at the expected path with the expected branch;
`.reasona/` config present inside it; a second call on an existing directory reusing it and
re-syncing the config rather than failing; removal deleting the directory and pruning the
registration; `ensure_unit_worktree()`'s own behaviour unchanged. On the negative path: a run
worktree's branch name never equal to any unit branch name for the same plan; removal of a
non-existent worktree not raising; a non-git target rejected with a clear error rather than a
partially created directory.

**Rollback**: additive on one module with no callers, so reverting is one commit.

## PR 2: Run make-plan in its own worktree and deliver the result

**Items**:
- [ ] Create the run's worktree in `setup()` and carry its path on `RunPaths`. Everything that
      resolves against the plan document -- the dev role's edits, the format gate, the checks -- moves
      to the copy inside it.
- [ ] Change `dispatch_role()`'s default from `paths.repo_root` to the run worktree, so a role's
      working directory is the disposable tree unless a caller names something narrower.
- [ ] Branch the per-reviewer throwaway worktrees off the run worktree rather than off the checkout,
      and keep them for the reason they exist -- concurrent dispatches needing separate directories.
- [ ] Take the draft into the worktree at setup and keep `draft.orig.md` where it is, under the run
      directory. The original the operator wrote is evidence and does not belong inside a tree that
      gets reset.
- [ ] Copy the finished document back over the operator's file **on `CONVERGED` only**
      (`plan-delivery`, decided (i)). The observable result is then what it is today and
      `reasona pr-plan` needs no change, since `docs/plans/02-plan-document-ship.md` defines
      every one of its steps against the target repository's checkout.
- [ ] Do **not** copy back on `INCOMPLETE` or `ABORT`. Leaving the operator's file untouched on a
      run that did not finish is half the point of the worktree; today an aborted run leaves it
      half-rewritten with `draft.orig.md` as the only way back.
- [ ] Remove the worktree after a successful copy-back, and **keep it** on `INCOMPLETE` or `ABORT`
      so the partial revision survives and a re-run resumes it. On `--restart`, remove it before
      starting over, alongside the existing clearing of `state.json`, `cycles.jsonl`, and
      `draft.orig.md`.
- [ ] Report the worktree path whenever it is kept. An operator whose run came back `INCOMPLETE`
      needs to know where the partially revised document is, and that path is the answer.
- [ ] Skip the worktree entirely when the target is not a git repository (`nongit-fallback`,
      decided (i)) and run in place, exactly as today. `paths.is_git_repo` already exists and is
      already consulted; this unit widens what it gates rather than adding a flag. The protection
      for that path is PR 3's narrower check, not this one.

**Design / cross-PR notes**: moving the dev role off the operator's checkout is the change that makes
everything else safe, and it has a second benefit the guard does not: a `make-plan` run that aborts
half-way no longer leaves the operator's own file half-rewritten. Today an aborted run leaves the
document in whatever state the last dev cycle put it, and `draft.orig.md` is the only way back.

`draft.orig.md` staying under the run directory rather than inside the worktree is deliberate. It is
the baseline a revert compares against and the operator's own text; putting it inside a tree that PR
3 will `reset --hard` would make the baseline resettable.

**Tests (positive + negative)**: `setup()` creating the worktree and the plan document present inside
it; the dev role dispatching with the worktree as its working directory; a single reviewer
dispatching in a worktree rather than in the checkout; concurrent reviewers all dispatching in the one
run worktree with no per-reviewer tree created; a commit landing in the worktree after every
dev-authored write; `draft.orig.md` written outside the worktree; the worktree removed after a
successful copy-back and kept otherwise; the report naming the path whenever it is kept. On the negative path: the operator's
checkout unmodified for the whole run under every configuration, single-reviewer included; a resumed
run reusing the existing worktree rather than creating a second; a non-git target handled per the
settled fallback rather than crashing; an aborted run leaving the checkout's own copy of the document
byte-identical to what the operator wrote.

**Rollback**: two modules and their tests. Reverting returns every role to the checkout; nothing
downstream of the run depends on the worktree existing, because PR 2's delivery step puts the
document where it was.

## PR 3: Guard read-only roles on the plan half

**Items**:
- [ ] Apply `reasona.agent.worktree_guard` to every plan-half dispatch by a role that may not
      write -- `plan_reviewer` and `final_audit`. The dev role writes the document and is exempt.
- [ ] Wrap a **step**, not a dispatch. The reviewer batch runs concurrently in one shared worktree
      after PR 2, so one snapshot before the batch and one check after every reviewer has returned is
      the only attributable shape -- `plan-ralf` 0.25.0 states the same rule and the same reason.
      `final_audit` is a single-role step and gets its own pair.
- [ ] Capture `HEAD` and `git status --porcelain` before the step and compare after, which is what
      the existing guard already does; this unit wires it in rather than reimplementing it.
- [ ] Revert a violation with `git reset --hard <captured HEAD>` followed by `git clean -fd` inside
      the run worktree, which PR 2 made a disposable tree so that this is safe. Plain `-fd` without
      `-x`/`-X` leaves `.gitignore`d paths alone and catches a file a role **created**, which
      `reset --hard` on its own leaves behind.
- [ ] Classify a violated dispatch so its verdict is not trusted. The dev half classifies it `ERROR`;
      the plan half's equivalent is `INCONCLUSIVE`, which `docs/plans/01-1-model-spec-parser.md` PR 6
      introduces -- a verification failure, never a finding, never sent to dev, retried per that
      plan's bound.
- [ ] Record the violation in the run's diagnostics with the role, the resolved
      `agent:model:effort`, and what changed, so a reader can tell a guard trip from an ordinary
      inconclusive dispatch.
- [ ] Untrust every role in a tripped step, not one. With N reviewers concurrent in one tree there is
      no way to attribute a mid-batch write, so the whole round's reports are discarded and the step
      is retried under the three-attempt `INCONCLUSIVE` budget.
- [ ] When the run is not in a git repository, hash the plan document before and after each
      read-only dispatch and restore it from a copy captured at dispatch time on a mismatch
      (`nongit-fallback`, decided (i)). Revert nothing else, and never `reset` anything outside a
      worktree this project created -- the directory is the operator's own and may hold work this
      run knows nothing about.

**Design / cross-PR notes**: this unit reuses `worktree_guard.py` unmodified. Its `role_may_write()`
keys on `role_preamble.DEV_ROLES` (`{"backend"}`), and the plan half's roles are `dev` and
`plan_reviewer` -- neither is in that set, so `dev` would be guarded as read-only, which is wrong.
The plan half passes its own write-allowed set rather than the module changing its default, so the
dev half's single authority stays where it is.

`INCONCLUSIVE` rather than a new state is the point. A guard trip and an unparseable report are
different causes with the same consequence -- no verdict this cycle can use -- and giving them one
state means the retry and abort rules written once in `docs/plans/01-1-model-spec-parser.md` PR 6
cover both. This unit is authored to land after that one.

**Tests (positive + negative)**: a step that changes nothing passing through untouched; a step in
which a reviewer modified a tracked file reverted and the whole step classified inconclusive; a
reviewer that committed having `HEAD` restored; a file a reviewer created removed by `clean -fd`; a
`.gitignore`d path surviving the revert; one snapshot/check pair per step asserted by counting
captures across a two-reviewer round; the step retried under the three-attempt budget and aborting on
exhaustion; the dev role's own edits and its checkpoint commits never reverted. On the negative path:
nothing outside a worktree this project created ever reset; the operator's checkout untouched by a
guard trip; `clean` never invoked with `-x` or `-X`; the role's own output file surviving the revert,
since it is written by absolute path outside the tree; a guard trip never producing a `Finding` and
never reaching the escalation drop; a non-git run using the narrower check rather than skipping the
guard silently.

**Rollback**: one module and its tests. Reverting removes the check and leaves PR 2's worktree in
place, which is a legal state -- the exposure returns to what it is today but confined to a
disposable tree rather than the checkout.

## PR 4: Document make-plan's worktree and its guard

**Items**:
- [ ] State in `README.md` that `make-plan` now runs in its own worktree under
      `<workdir>/.worktrees/`, and that the operator's checkout is not written to during a run.
- [ ] Document in `docs/INSTALL.md` where the finished document lands, per the delivery decision, and
      where a partially revised one sits when a run aborts. That is the first thing an operator looks
      for after an `INCOMPLETE`.
- [ ] Document the guard: which roles it covers, what it reverts, and that a trip makes the dispatch
      inconclusive rather than a finding.
- [ ] Document the non-git behaviour, so an operator running `make-plan` against a directory that is
      not a git repository knows what protection they do and do not have.
- [ ] Add a section to `docs/ARCHITECTURE.md` recording why the plan half lacked both: the reviewer
      worktrees were built for concurrency with an explicit "read-only, so a worktree is not needed
      for content safety" premise, and that premise is the one the dev half's own guard already
      stopped trusting.
- [ ] Record that `plan-ralf` had the same gap, that a change was requested there, and what shape was
      requested -- a plan-file-scoped check while it has no worktrees, and the full guard once it
      does. A later reader comparing the two tools should find the divergence explained rather than
      have to rediscover it.

**Design / cross-PR notes**: the architecture section is the part worth writing carefully, because
the premise being retired is stated in a docstring that reads as reasoning rather than as an
assumption. Someone who deletes the guard later will find that docstring first.

**Tests (positive + negative)**: the full suite passing, since this unit changes documentation only.
For the documentation itself the check is correspondence: every role named as guarded appears in PR
3's tests, and the delivery location documented is the one PR 2 implements. On the negative path: no
protection documented that the non-git path does not provide.

**Rollback**: documentation only, no runtime effect.

## Open decisions (human)

- [key: plan-delivery] Where the finished plan document ends up.
  - Background: today `make-plan` edits the operator's own file in place, so when it converges the
    document is simply there. With a worktree, the revised document lives inside a disposable tree,
    and something has to put it where the operator -- and `reasona pr-plan`, which
    `docs/plans/02-plan-document-ship.md` defines against the target repository's checkout -- can
    find it.
  - Options: (i) copy it back over the operator's file when the run reaches a terminal outcome, so
    the observable result is what it is today and `pr-plan` needs no change; (ii) leave it on the
    worktree's branch and teach `pr-plan` to ship from a worktree, so the document is never written
    to the checkout at all; (iii) copy back **and** keep the branch, giving both an in-place result
    and a revision history of the run
  - decided: (i) -- copy back on `CONVERGED` only. The observable result stays what it is today and
    `pr-plan` needs no change, since `docs/plans/02-plan-document-ship.md` is written against the
    checkout throughout. Two sub-rules follow and are items in PR 2: an `INCOMPLETE` or `ABORT` run
    does **not** copy back, because leaving the operator's file untouched on an unfinished run is
    half of what the worktree buys; and the worktree is removed only after a successful copy-back,
    kept otherwise so the partial revision survives and a re-run resumes it. What (i) gives up is a
    per-cycle revision history of the document, which `cycles.jsonl` already covers for "what
    changed and why" -- a branch would only add intermediate snapshots. (iii) was rejected for
    creating two copies of one document, which the human-review step between `make-plan` and
    `pr-plan` would immediately make disagree.
- [key: nongit-fallback] What `make-plan` does when the target is not a git repository.
  - Background: `paths.is_git_repo` already exists because the concurrent-reviewer worktrees need it.
    Without git there is no worktree to create and no `reset --hard` to revert with, but the exposure
    the guard exists to close is still there.
  - Options: (i) run in place and guard the plan document alone by hashing it before and after each
    read-only dispatch, restoring from a captured copy on a mismatch and reverting nothing else;
    (ii) refuse to run and say why, since the protections this plan adds cannot be provided;
    (iii) copy the target into a plain temporary directory and run there, giving isolation without
    git at the cost of no revision history
  - decided: (i) -- run in place, hash the plan document around each read-only dispatch, restore it
    from a captured copy on a mismatch, and revert nothing else. It keeps a configuration that works
    today working: `make-plan` already runs against a non-git target, and `tests/plan/` contains no
    `git init` at all, so (ii) would break the whole plan-half suite as well as any operator drafting
    against a directory that is not yet a repository. It also matches the shape requested of
    `plan-ralf`, which has no worktrees, so the two tools behave identically wherever neither has
    one. The weakness is accepted knowingly: a read-only role that writes some *other* file is not
    caught, and detecting that without git would mean walking the tree and flagging the operator's
    own concurrent edits.
