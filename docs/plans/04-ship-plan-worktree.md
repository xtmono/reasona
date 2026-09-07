---
plan: ship-plan-worktree
index_family: arabic
pr_units:
  - index: 1
    title: "Read the shipping document's state from a named ref"
    type: refactor
    depends_on: []
    files:
      - reasona/ship_plan.py
      - tests/test_ship_plan.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/test_ship_plan.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
  - index: 2
    title: "Ship a plan document from its own worktree"
    type: refactor
    depends_on: [1]
    files:
      - reasona/ship_plan.py
      - reasona/worktree.py
      - tests/test_ship_plan.py
      - tests/test_worktree.py
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-2
        cmd: "grep -rn 'restored_branch\\|restore_rule\\|_restore_terminal_branch' reasona/"
        expect: exit_nonzero
      - id: AC-2-3
        cmd: "grep -n 'SHIP_SEGMENT' reasona/worktree.py reasona/ship_plan.py"
        expect: exit0
---

# Plan 4: ship-plan worktree

`run-plan`, `make-plan` and `ship-plan` all take a base, cut a branch from it, and land the result on
`main`. Two of the three now agree on how: cut a worktree from `origin/<base>`, work there, leave the
operator's own checkout alone. `ship-plan` is the third, and it works **in the operator's checkout** —
`git checkout -b` in the repo root, commit there, then put the branch back on the way out.

That means a shipping run and whatever the operator is doing share one working tree and one `HEAD`.
The command carries a whole subsystem (`_restore_terminal_branch()`, `ShipPlanResult.restored_branch`,
`restore_rule`) whose only job is to undo that borrowing, and whose docstring says what it is for: "on
every path OTHER than a successful merge, end on the branch this command started on".

This plan moves `ship-plan` onto the same footing as the other two and retires the subsystem that
exists only because it was not.

## Background

`0.1.68` (`775d3cf`) closed the two easy halves of the same problem:

- `make-plan`'s run worktree moved from local `HEAD` to `origin/main`, so a plan is authored and
  reviewed against the tree its own PRs will be cut from;
- `final_phase.fast_forward_base()` carries the operator's own checkout forward after a merge, which
  `run-plan` never did.

`ship-plan` was left out because its move is not a change of base — it is a change of **where the
command works at all**, and that turns out to reach further than it looks.

### Why this is two PRs and not one

An attempt at it in one pass (branch `plan-base-uniform`, commit `af61391`, kept for reference) left
10 of 84 `ship-plan` tests red with every other suite green. The failures were not the worktree
mechanics — those worked — but `plan_doc.preflight()`.

`preflight()` decides the document's **state** (`author` / `update` / `committed`), which in turn names
the branch and the issue. It derives that from three reads of a git checkout:

| input | question it answers |
|---|---|
| `tracked` | is this document tracked here? |
| `working_tree_changed` | has it been edited since its last commit? |
| `commits_ahead` | is there a commit past `base` that touches it? |

The old driver arranged for all three to be taken **while standing on the ship branch**, because it had
just checked that branch out. Move the git work into a worktree and the reads happen in the operator's
checkout instead, where all three answer differently — and reconstructing them one at a time produces a
sequence of point fixes rather than a contract. PR 1 makes the ref explicit first, while the driver is
still standing on the branch and the answers are therefore unchanged; PR 2 then moves the driver.

## PR 1: Read the shipping document's state from a named ref

**Items**:
- [ ] Give `_commits_touching()` a `ref` parameter (default `HEAD`), replacing the hardcoded
      `f"{base}..HEAD"` range.
- [ ] Give `_is_tracked()` the same parameter, reading against a ref rather than the index.
- [ ] Decide `working_tree_changed`'s subject explicitly — see `[key: resume-state-basis]` — and
      express it as a comparison against a named ref rather than against whatever is checked out.
- [ ] In `run_ship_plan()`, pass the recorded ship branch as that ref when the ledger names one and it
      exists locally; pass `HEAD` otherwise.
- [ ] Name, in each function's own docstring, why the ref is a parameter: the caller used to guarantee
      it by standing on the branch, and is about to stop.

**Design / cross-PR notes**: This PR changes no behaviour. The driver still checks the recorded branch
out in the repo root, so `HEAD` **is** that branch and every ref-parameterised read returns exactly what
it returned before — which is what makes the existing suite a real check on it rather than a formality.
The value is that PR 2 then has one place to change instead of three, and a green suite here means any
red in PR 2 is the worktree move and not the state derivation.

`preflight()` itself is not touched: it consumes the three values, it does not read git.

**Tests (positive + negative)**: Positive — the existing `ship-plan` suite passes unchanged, which is
the whole claim. Add a direct test that `_commits_touching()` reads a branch that is **not** checked
out and returns what it returns when it is, so the parameter is exercised rather than merely accepted.
Negative — a ref that does not exist yields an empty list rather than raising, and a document with no
commit past `base` still reports `author`, so the widened signature does not turn every fresh run into
a resume.

**Rollback**: Revert the commit. The parameters have one caller each and no persisted state.

## PR 2: Ship a plan document from its own worktree

**Items**:
- [ ] Add a `segment` parameter to `run_worktree_path()` / `run_branch_name()` /
      `ensure_run_worktree()` / `remove_run_worktree()`, with `MAKE_SEGMENT` and `SHIP_SEGMENT`
      constants, so `make-plan` and `ship-plan` can hold a worktree for the same plan at once.
- [ ] In `run_ship_plan()`, bind `repo_root` for everything that belongs to the operator's checkout —
      the ledger, `reasona.yaml`, the document, and the start-up scope check over it.
- [ ] After `preflight()` passes and the scope check clears, create the ship worktree from
      `origin/<base>`; check out the recorded ship branch in it when the ledger names one; then copy
      the ship set in from `repo_root`.
- [ ] Rebind the driver's git/`gh` work to the worktree from that point on.
- [ ] Treat "nothing staged" in `_stage_and_commit()` as success — on a resume the branch already
      carries this revision, a state the old driver could not reach.
- [ ] Rewrite `_cleanup_after_merge()`: delete the remote branch, remove the ship worktree, delete the
      local branch, prune, then `fast_forward_base(repo_root)`.
- [ ] Delete `_restore_terminal_branch()`, `ShipPlanResult.restored_branch`, `restore_rule`, and the
      `render()` line that prints them.
- [ ] Update `docs/ARCHITECTURE.md`'s `ship-plan` section, including the two places that give "a plan
      document has no unit worktree" as the reason it works in place.

**Design / cross-PR notes**: Ordering inside the worktree is load-bearing twice. The recorded branch is
checked out **before** the ship set is copied in, because the copy leaves the document untracked there
and `git checkout` refuses to overwrite an untracked file with a tracked one of the same name. The
worktree is removed **before** the local branch is deleted, because git refuses to delete a branch a
worktree still stands on.

The scope guard stays on `repo_root` and stays blocking. It asks whether the ship set is complete and
unambiguous in the operator's checkout, which is where the document lives; moving it into the worktree
would make it ask about a tree this command just populated itself, where the answer is always yes.

A failed run keeps its worktree, matching `run-plan`'s units and `make-plan`'s own run worktree — the
worktree is the evidence. Only the merged path removes it.

`ARCHITECTURE.md` is in `files` because two of its passages state the old arrangement as a reason
rather than as a description, and a reader reaching them after this PR would be told the opposite of
what the code does.

**Tests (positive + negative)**: Positive — a full ship run commits, opens a PR and merges with the
repo root's `HEAD` and working tree untouched throughout; this replaces the two tests that pinned the
branch-restore rule (`test_rejection_restores_starting_branch`, `test_merge_success_ends_on_base`),
which asserted that the checkout was put back and are superseded by asserting it never moved. Resume
paths: a run interrupted after the issue, and after the PR, each continue onto the recorded branch
without a second issue or PR. Negative — a document missing from the operator's checkout fails in
`preflight()` with no worktree created, and a scope-guard rejection likewise creates nothing; a failing
merge leaves the worktree in place. Fixtures that simulated the old in-place branch switching by
checking out away from the document must stop doing so — that state is unreachable once the commit
happens in a worktree.

**Rollback**: Revert the commit; `af61391` on `plan-base-uniform` is the reference for what was
attempted, not a base to restore. The ship worktree is disposable and the ledger is untouched by this
change, so a revert needs no data migration — a `.worktrees/<plan>/_ship` left behind by an
interrupted run is removed with `git worktree remove`.

## Open decisions (human)

- [key: resume-state-basis] On a resume, is the document's state judged against the ship branch or
  against the operator's checkout?
  - Context: `preflight()` names the branch and issue from this (`…-prd-author` vs `…-prd-update`), so
    the answer is visible on GitHub, not only internal.
  - Options: (i) the ship branch — "has this document already been committed for shipping?", with
    `working_tree_changed` comparing the operator's copy against that branch's content ·
    (ii) the operator's checkout — a resumed run re-derives the state from scratch and may rename the
    branch it is resuming onto · (iii) the ledger records the state at first ship and later runs reuse it
  - Default if unresolved: (i)
  - decided: (i) — the ship branch is where the previous run left the document, and it is the only
    input that survives the operator editing, reverting or deleting their own copy between runs.
    (iii) was rejected because a recorded state cannot notice the operator editing the document after
    the first run, which is exactly what `update` is for.

- [key: ship-worktree-lifetime] Does a ship worktree survive a failed run?
  - Options: (i) kept on every non-merged path, removed only after a successful merge ·
    (ii) always removed · (iii) kept only when the run got as far as a PR
  - Default if unresolved: (i)
  - decided: (i) — same rule `run-plan` applies to a blocked unit and `make-plan` to an INCOMPLETE
    run. The worktree holds the commits and the resolved state an operator needs to see, and
    `--restart` already exists for the case where they would rather it did not.
