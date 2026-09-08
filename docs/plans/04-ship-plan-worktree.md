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
    title: "Key a run worktree by a segment its command chooses"
    type: refactor
    depends_on: []
    files:
      - reasona/worktree.py
      - reasona/plan/orchestrate.py
      - tests/test_worktree.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/test_worktree.py tests/plan/test_orchestrate.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "grep -n 'class RunSegment' reasona/worktree.py"
        expect: exit0
  - index: 3
    title: "Name an orphaned pushed branch when the push is refused"
    type: feat
    depends_on: [1]
    files:
      - reasona/ship_plan.py
      - tests/test_ship_plan.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/test_ship_plan.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "grep -n 'def _open_pr_for_head' reasona/ship_plan.py"
        expect: exit0
  - index: 4
    title: "Ship a plan document from its own worktree"
    type: refactor
    depends_on: [1, 2, 3]
    files:
      - reasona/ship_plan.py
      - reasona/cli.py
      - tests/test_ship_plan.py
      - docs/ARCHITECTURE.md
      - README.md
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-4-2
        cmd: "grep -rn 'restored_branch\\|restore_rule\\|_restore_terminal_branch' reasona/ tests/ docs/ARCHITECTURE.md"
        expect: exit_nonzero
      - id: AC-4-3
        cmd: "grep -n 'RunSegment' reasona/ship_plan.py"
        expect: exit0
      - id: AC-4-4
        cmd: "grep -n 'repo_workdir=' reasona/ship_plan.py"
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

### Why the move does not land in one PR

It was attempted in one pass first, and that attempt is the evidence for splitting it. Reaching across
`reasona/ship_plan.py`, `reasona/worktree.py` and `tests/test_ship_plan.py`, it left 10 of 84
`ship-plan` tests red with every other suite green. The worktree mechanics were not what failed —
creating the worktree, carrying the ship set into it, committing and merging from it, and retiring the
branch-restore subsystem all worked. `plan_doc.preflight()` was.

`preflight()` decides the document's **state** (`new` / `update` / `committed`), which in turn names
the branch and the issue. It derives that from three reads of a git checkout:

| input | question it answers |
|---|---|
| `tracked` | is this document tracked here? |
| `working_tree_changed` | has it been edited since its last commit? |
| `commits_ahead` | is there a commit past `base` that touches it? |

The old driver arranged for all three to be taken **while standing on the ship branch**, because it had
just checked that branch out. Move the git work into a worktree and the reads happen in the operator's
checkout instead, where all three answer differently.

Reconstructing them one at a time is what the failed attempt actually did, and the shape of that
failure is the argument: parameterising `commits_ahead` alone moved the red count from 16 to 10 and
then stopped moving it, because `tracked` and `working_tree_changed` answer the same way for the same
reason. A fix that addresses one third of a contract looks like progress exactly once.

So the state derivation is made explicit first (PR 1), while the driver is still standing on the branch
and the answers are therefore unchanged. `worktree.py`'s run-worktree pair, keyed today by plan name
alone, gains the one axis a second command needs to hold a worktree for the same plan (PR 2). Neither
touches the other's files and neither needs the other, so they open together.

PR 3 is the one part of the move's failure surface that does not need the move. A push refused because
`origin` already carries the branch is reachable today, and turning that refusal into an actionable
message is a contract of its own — a failure report, not a change of where the command works. It lands
ahead of the move for two reasons: `reasona/ship_plan.py` is one file and PR 1 and PR 4 both rewrite
it, so the three cannot be open at once; and the move's `--restart` turns that state from an accident
into the ordinary outcome of restarting an interrupted run, so the message is better already there when
the move arrives.

PR 4 then moves the driver onto all three, and a red suite there is the move rather than the groundwork
under it.

## PR 1: Read the shipping document's state from a named ref

**Items**:

- [ ] Give `_commits_touching()` a `ref` parameter (default `HEAD`), replacing the hardcoded
      `f"{base}..HEAD"` range.
- [ ] Give `_is_tracked()` the same parameter, reading against a ref (`git ls-tree`) rather than
      against the index of whatever is checked out.
- [ ] Extract `run_ship_plan()`'s inline `git status --porcelain -- <path>` derivation of
      `working_tree_changed` into a named function alongside the other two, taking the same `ref`
      parameter, so all three state inputs are read the same way and each is directly testable rather
      than reachable only through the driver.
- [ ] Decide `working_tree_changed`'s subject explicitly — see `[key: resume-state-basis]` — and
      express it as a comparison of the operator's file against the named ref's content, keeping the
      module's "a failed `git` read is never `False`" rule: a read that fails raises rather than
      reporting a clean tree.
- [ ] In `run_ship_plan()`, pass the recorded ship branch as that ref to all three when the ledger
      names one and it exists locally; pass `HEAD` otherwise.
- [ ] Name, in each function's own docstring, why the ref is a parameter: the caller used to guarantee
      it by standing on the branch, and is about to stop.

**Design / cross-PR notes**: This PR changes no behaviour. The driver still checks the recorded branch
out in the repo root, so `HEAD` **is** that branch and every ref-parameterised read returns exactly what
it returned before — which is why the existing driver suite cannot, on its own, tell a genuinely
ref-relative read from one that still consults the checkout. That is what the direct tests below are
for: they are the only check that discriminates, and without them PR 4 is where the difference would
first surface, which is precisely the sequencing this split exists to avoid.

`preflight()` itself is not touched: it consumes the three values, it does not read git. Nothing in
`docs/ARCHITECTURE.md` states the old arrangement as a rule of the state derivation, so the reason for
the parameter lives in the docstrings this PR writes; the section that records the move as a whole is
PR 4's.

**Tests (positive + negative)**: Every direct test builds the same fixture — a repository whose `HEAD`
is on one branch and whose named ref is another branch carrying a different revision of the document —
so each read is exercised against a ref that is *not* checked out.

Positive: `_commits_touching()` finds the commit that touches the document on the named ref and reports
what it reports when that branch is checked out; `_is_tracked()` returns true for a document tracked on
the named ref while it is absent from `HEAD`'s tree; the `working_tree_changed` read reports true when
the operator's file differs from the named ref's content and false when it matches.

Negative — one per read, each failing today for a read that still consults the checkout: a document
tracked on `HEAD` but absent from the named ref reports NOT tracked; a document whose content matches
`HEAD` but differs from the named ref reports CHANGED, and the mirror case (matching the named ref
while differing from `HEAD`) reports unchanged; a ref that does not exist yields an empty commit list
rather than raising; and a document with no commit past `base` still reports `author`, so the widened
signature does not turn every fresh run into a resume. The whole existing `ship-plan` suite passes
unchanged alongside them, which is the no-behaviour-change half of the claim.

**Rollback**: Revert the commit. The parameters are defaulted and nothing persists them, so no data or
on-disk state carries the change forward.

## PR 2: Key a run worktree by a segment its command chooses

**Items**:

- [ ] Add a `RunSegment` enum to `reasona/worktree.py` with exactly two members: `MAKE`, holding the
      `_run` value the run-worktree pair hardcodes today, and `SHIP`, holding `_ship`.
- [ ] Add a `segment: RunSegment` parameter, defaulting to `RunSegment.MAKE`, to
      `run_worktree_path()`, `run_branch_name()`, `ensure_run_worktree()` and `remove_run_worktree()`.
- [ ] Reject anything that is not a `RunSegment` at the one place path and branch both derive the
      segment's text from, with a `TypeError` naming the parameter — Python enforces no annotation at
      runtime, and a raw string reaching the interpolation is what would let a value escape the
      layout.
- [ ] Pass `RunSegment.MAKE` explicitly at `make-plan`'s own call sites in
      `reasona/plan/orchestrate.py`, so the axis has two named users rather than one named and one
      implicit.
- [ ] Rewrite the module docstring's and `ensure_run_worktree()`'s own account of the `_run` segment:
      what has to hold is that a segment is FINAL and is a name no unit stage can produce
      (`plan_compile._stage_name()` yields `pr-<index>`), not that there is only one of them.

**Design / cross-PR notes**: The invariant the fixed segment was carrying does not weaken here. A run
worktree must be a **sibling** of a unit worktree rather than its parent, and
`refs/heads/reasona/<plan>/<segment>` a sibling ref path rather than a file where a unit branch needs a
directory — git cannot represent a ref as both at once, and without that the two `git worktree add`
calls deadlock on a ref-lock conflict in whichever order they run.

A closed enum is what carries that invariant, not a validator over a string. The two functions that
build a path and a ref out of the segment append it directly, so a plain string parameter would let
`pr-1` collide with a unit's own worktree and ref, a slash split one ref name into two levels, and `..`
climb out of `.worktrees/<plan>/` entirely. With an enum the unrepresentable cases cannot be
constructed at all, and the members are the audit: adding a third command means adding a member, which
is where the "final, and no unit stage produces it" check belongs.

`RunSegment.SHIP` lands here with no caller yet: PR 4 is its consumer, and this PR states that in the
member's own comment rather than leaving a reader to guess. Splitting the other way — folding the axis
into PR 4 — would put a signature change to a module `run-plan` and `make-plan` both depend on inside a
PR whose subject is a different command's driver, where its own blast radius is the part nobody
reviews.

Nothing here reaches `docs/ARCHITECTURE.md`. The reason a second segment exists is `ship-plan`'s, and
PR 4's section is the one place that records it; the make-plan bullet that today gives the segment as
fixed is corrected there too, so the fact has one location rather than two.

**Tests (positive + negative)**: Positive — `run_worktree_path()`/`run_branch_name()` return the `_run`
path and branch unchanged when `segment` is omitted, so every existing caller is pinned;
`ensure_run_worktree()` called twice for ONE plan name under the two members produces two real
checkouts on two branches, neither `git worktree add` failing on the other's ref; and
`remove_run_worktree()` removes only the member it was given, leaving the other command's worktree
standing.

Negative — the rejection cases the enum exists for, each passed as a raw string and each expected to
raise rather than build a path or a ref: `"pr-1"` (collides with a unit worktree and its branch),
`"a/b"` (a nested ref level), `".."` (escapes the plan's own directory), and the empty string. The
existing sibling test still holds for each member: a run worktree and a unit worktree for the same plan
name never collide, whichever segment the run used.

**Rollback**: Revert the commit. The parameter is defaulted and the enum is additive, so nothing
persisted or on disk depends on it — `RunSegment.MAKE`'s path is the only one any caller produced
before PR 4 lands.

## PR 3: Name an orphaned pushed branch when the push is refused

**Items**:

- [ ] Name the state a refused PR-creating push can mean and today reports as `_push_branch()`'s bare
      reason: a run interrupted between `_push_branch()` and `create_pr()` leaves a branch on `origin`
      that no PR owns. A later run finds no PR, rebuilds the same deterministic `issue/<N>-<slug>` name
      over a local branch that does not carry the pushed commit, and its push is refused as a
      non-fast-forward. Give that failure the two ways out — delete the branch on `origin`, or open a
      PR on it so the next run's takeover path adopts it — instead of a bare `git push failed`.
- [ ] Reach that message only through a POSITIVE confirmation of all three of its premises, never
      through the absence of a signal — `_push_branch()` collapses every push error, authentication
      and network included, into one `False`, and `find_duplicate_pr()` reports a failed `gh pr list`
      as "no duplicate", so "a refused push while `pr_url` is `None`" equally describes an outage on a
      branch an open PR does own, and telling that operator to delete it would be destructive advice.
      The three: the rejection classifies as a non-fast-forward (`final_phase.MERGE_RACE_MARKERS` is
      the project's precedent for reading a git/`gh` failure's text, and its own comment — "inherently
      a best-effort classifier, not a guarantee" — is why that alone is not enough, and why the safe
      direction for it to be wrong in is reporting the raw failure); `_remote_branch_head()` returns a
      sha rather than `None`, which means
      "could not read"; and a head-scoped open-PR lookup answers "none" rather than "could not ask".
      Any other combination reports `_push_branch()`'s own raw reason unchanged, and a lookup that
      finds an owning PR names that PR instead — the branch is not orphaned, and nothing about it
      should be deleted.
- [ ] Add that head-scoped lookup as `_open_pr_for_head()` beside `_pr_head_branch()` in
      `reasona/ship_plan.py`, in the same `(value, reason)` shape that module already uses for a `gh`
      read, so a non-empty reason means the question went unanswered and is structurally incapable of
      reading as "no PR". `find_duplicate_pr()` cannot serve here: it is title-scoped, and it collapses
      a failed query into a negative answer, which is the exact failure mode this gate exists to
      refuse.

**Design / cross-PR notes**: This PR reaches only the PR-creating push's failure path. It creates
nothing, deletes nothing, and does not change what a successful run does, so no passage in
`docs/ARCHITECTURE.md` or `README.md` states the current bare reason as a rule and neither document is
in `files`.

It consumes no contract of PR 1's. The `depends_on: [1]` edge, and PR 4's edge onto this PR, are the
`reasona/ship_plan.py`/`tests/test_ship_plan.py` overlap made explicit rather than left to an implicit
shared-`files` ordering a later reader would have to reconstruct. Ordered ahead of PR 4 because PR 4's
`--restart` deletes the local ship branch unconditionally, which makes this refusal the ordinary
outcome of restarting a run interrupted at that point rather than the corner it is today.

**Tests (positive + negative)**: Positive — a run whose deterministic `issue/<N>-<slug>` name already
exists on `origin` carrying a commit the local branch does not have, with no PR owning it, fails at the
push; the reason names that branch and both ways out; and nothing on GitHub is created or mutated by
the attempt.

Negative — one per premise the gate can fail on, each asserting the same two things: the operator is
shown `_push_branch()`'s own raw reason, and no advice to delete anything. A push refused for a reason
that does not classify as a non-fast-forward (authentication, a network failure) is the first. A
non-fast-forward whose `_remote_branch_head()` read fails — "could not read", not "no branch" — is the
second. A `find_duplicate_pr()` whose `gh pr list` failed, so the run reached the push believing there
was no PR while an open PR does own the branch, is the third; there `_open_pr_for_head()` answers, and
the failure names that PR rather than calling the branch orphaned. The fourth is `_open_pr_for_head()`
itself failing, where "could not ask" is again not "none".

**Rollback**: Revert the commit. The gate only reads and only widens a failure message, nothing
persists it, and no other path calls `_open_pr_for_head()`, so a revert restores the bare reason and
takes the whole footprint with it.

## PR 4: Ship a plan document from its own worktree

**Items**:

- [ ] In `run_ship_plan()`, bind `repo_root` for everything that belongs to the operator's checkout —
      the ledger, `reasona.yaml`, the document, and the start-up scope check over it.
- [ ] After `preflight()` passes and the scope check clears, create the ship worktree from
      `origin/<base>` with `segment=RunSegment.SHIP`, and check out the recorded ship branch in it when
      the ledger names one.
- [ ] Seed the ship set into the worktree from `repo_root` only when the branch checked out there does
      not ALREADY carry a revision of the document — which is the `commits_ahead` read PR 1
      parameterised by ref, asked of the same ref. `make-plan`'s `setup()` is the precedent for not
      re-seeding a worktree a previous call populated, but its `existed` test alone is not the guard
      here: the revision that must not be discarded lives on the BRANCH, so a worktree removed by hand
      between two runs would still let an existence-only guard overwrite it. Copying unconditionally is
      what would take a fix-role revision the watch committed inside the worktree, overwrite it with the
      operator's older bytes, and — since `[key: resume-state-basis]` makes that difference read as
      `update` rather than `committed` — commit and push the revert onto the open PR's own head.
- [ ] Warn — do not stop — when the operator's own copy has changed since this run's baseline, and
      continue with the revision the branch carries. `make-plan`'s `setup()` already answers this
      exact question and its answer is one warning: it keeps a baseline copy of the operator's
      document in the run directory (`draft.orig.md`), compares against it on a resume, and says
      "this run continues the worktree's in-progress revision; to pick up your edit, use --restart".
      Reuse that mechanism verbatim — the same file, the same comparison, the same disposition — with
      one substitution: `ship-plan`'s `--restart` re-adopts the PR and fetches its head back, so it
      does NOT pick the operator's edit up. The warning therefore names the ship worktree as where to
      put bytes the operator wants shipped instead, and the two commands stay one mechanism with one
      differing sentence rather than two mechanisms.
- [ ] Resist deriving a gate from that comparison. A resume after a fix-role cycle ALWAYS shows the
      operator's copy differing from the branch — the fix landed in the worktree, not in their file —
      so a rule keyed on that difference stops every ordinary resume; and a rule keyed on the baseline
      instead, if it stopped rather than warned, would need a resolution predicate, a checkpoint for
      spending it, and two recovery paths, none of which `make-plan` needs for the same question. The
      operator's copy is not authoritative here once a run has committed a revision, which is what
      makes a warning sufficient.
- [ ] Catch `ensure_run_worktree()`'s `RuntimeError` and return a failed `ShipPlanResult` from it —
      `run_ship_plan()`'s stated contract is to always return a result, never raise, and the driver
      must NOT fall back to working in place the way `make-plan`'s `setup()` does, because the terminal
      branch rule that made working in place survivable is deleted below.
- [ ] Rebind the driver's git/`gh` work to the worktree from that point on.
- [ ] Pass `repo_workdir=repo_root` to every `gh_review.run_gh_review()` call, so the watch resolves
      `dev-limits:` from the operator's live `reasona.yaml` and `cycles_log.record_dispatch()` writes
      the durable cycle history under `repo_root` rather than into a worktree the merged path deletes.
- [ ] Give `_dispatch_doc_fix()` a config root separate from its dispatch cwd, so
      `config_file.load_project()` reads `repo_root` while the agent still runs in the ship worktree —
      it derives both from one `workdir` argument today.
- [ ] Re-take the baseline fingerprint snapshot inside the worktree once the ship set is in place, and
      hand THAT one to `_build_fix_role_adapter()` — its post-dispatch `_delta()` runs in the worktree,
      so a baseline taken in `repo_root` would compare two different trees.
- [ ] Move the POST-COMMIT `_scope_violations()` call — `run_ship_plan()` makes two, and only the
      start-up one belongs to `repo_root` — into the worktree, against the worktree baseline the Item
      above re-takes. Its own recorded reason is that taking over an existing PR's head branch can land
      the checkout on a branch the start-up check never saw, and after this PR that takeover happens in
      the worktree, so left on `repo_root` it can no longer see the tree it was added to inspect.
- [ ] Bind the driver's own `_committed_file_names()` call to the worktree as well: it reads the commit
      at `HEAD`, and after this PR that commit is made in the worktree. The fix-role adapter's second
      call site needs no edit — it already passes its dispatch `workdir`, so it follows the move on its
      own — and the Item says so rather than leaving a reader to check.
- [ ] Bind `_build_fix_role_adapter()`'s `plan_file` to the WORKTREE's copy of the ship-set path, not to
      `run_ship_plan()`'s own `plan_file`, which `reasona/cli.py::_cmd_ship_plan` has already made
      absolute under the operator's checkout. The adapter interpolates it into three prompt strings —
      the "Edit only `{plan_file}` -- no other file" instruction, the STAY-IN-THE-WORKTREE note whose
      rationale the sweep Item below rewrites anyway, and the "changed nothing" halt's own explanation
      — so leaving it bound to `repo_root` would send the role to edit a file outside its dispatch cwd:
      the adapter's `_delta()`/`_hash_paths()` would then see the worktree copy unchanged and halt every
      cycle with `FixHalted`, while the edit itself landed in `repo_root`, against the write rule this
      PR states below.
- [ ] Have `_stage_and_commit()` report WHICH of two outcomes it reached — a commit was made, or
      nothing was staged — rather than collapsing the second into the flat failure it is today.
      "Nothing staged" is a success here: on a resume the branch already carries this revision, a state
      the old driver could not reach because it never stood on a branch a previous run had committed to.
- [ ] Run the `_committed_file_names()` post-commit check only on the first of those two outcomes. It
      reads `git show --name-only --pretty=format: HEAD`, which prints nothing at all for a MERGE
      commit, and a merge commit at the ship branch's head is ordinary rather than exotic: this driver
      calls `final_phase.sync_main()` before the PR-creating push and again inside its up-to-date gate
      loop. Left ungated, the outcome above turns every resume onto such a head into
      `commit carried more than the ship-set: []` — a check asserting about a commit this run did not
      make. `[key: resume-state-basis]`'s decided (i) is what makes that path routine: a resume after a
      fix-role cycle always reports `working_tree_changed`, so `plan_doc.classify_state()` returns
      `update`, so the commit block runs on every one of them.
- [ ] Extend `--restart` to tear the ship worktree down before anything reads it, mutating nothing on
      GitHub. Read the branch the retained worktree actually stands on first — the same
      read-it-now-rather-than-derive-it step `remove_unit_worktree()` already makes — then remove the
      worktree, which disposes of the scaffold branch `ensure_run_worktree()` owns, then delete that
      read-back branch too. Fail closed — a worktree still present afterwards ends the run with a
      failed result naming its path, rather than resuming into a tree whose `HEAD` this run did not
      choose. `make-plan`'s `clear_run()` is the precedent; it warns and reuses, which is safe for a
      document revision and is not safe for something that pushes.
- [ ] Delete the `RunSegment.SHIP` scaffold branch BY NAME in that same teardown, UNCONDITIONALLY —
      whether or not a worktree directory is still there to be read. `remove_run_worktree()` does not
      cover this on its own: it returns early when the path is not a directory and so never reaches its
      own `git branch -D`, and `_remove_worktree()`'s two calls are unchecked best effort, so a
      `git worktree remove` that does not take still leaves the branch standing. A directory the
      operator removed by hand puts the repository in exactly that state — likelier after this PR,
      which renders the worktree path as the run's own result line. And the state does not resolve
      itself: `_create_worktree_or_raise()` adds with `git worktree add -b <branch>`, which fails
      outright on a branch that already exists, so every later run reaches
      `ensure_run_worktree()`'s `RuntimeError` — including `--restart`, and including the in-place
      fallback the Item above forbids this driver from taking.
- [ ] Name that branch in the reason the `ensure_run_worktree()` failure path returns, so an operator
      who reaches it without `--restart` is told which ref is in the way rather than only that
      `git worktree add` failed.
- [ ] Delete that branch unconditionally — no remote lookup, no exemption. A local branch is never the
      thing a resume needs: when an open PR owns the name, `_take_over_branch()` fetches it back from
      `origin` under that name, and a local copy is what makes that fetch REFUSE (it declines a
      diverged local branch, and a failed run's own branch is exactly what diverges). What deleting it
      discards is unpushed commits, which is what `--restart` asks for. The one state the deletion does
      not resolve — a branch on `origin` that no PR owns — is PR 3's, and after this PR it is the
      ordinary outcome of restarting a run interrupted between the push and `create_pr()` rather than
      the corner it was.
- [ ] Rewrite `_cleanup_after_merge()` to take both the worktree and `repo_root`: delete the remote
      branch, deliver the shipped document to the operator's copy (next Item), remove the ship
      worktree, delete the local ship branch, prune, then `fast_forward_base(repo_root)`.
- [ ] Deliver on `make-plan`'s own copy-back contract rather than a bare overwrite: back the operator's
      current bytes up to `operator.pre-copyback.md` under `ledger.unit_dir(repo_root, …)` FIRST, then
      write the shipped bytes over their copy. When the two differ — an operator edit made while the
      watch ran, or a fix-role revision — say so in `cleanup_warning` and name the backup, so the
      superseded bytes are recoverable rather than merely gone.
- [ ] Keep the worktree and report its path when that delivery fails, and let the run stay a merged
      success: the merge has already landed, so an `OSError` here is a `cleanup_warning`, not a failed
      result. `_finish_converged()` aborts instead because for `make-plan` the worktree copy IS the
      deliverable and nothing has shipped yet; here it has.
- [ ] Delete `_restore_terminal_branch()`, `ShipPlanResult.restored_branch`, `restore_rule`, and the
      `render()` line that prints them.
- [ ] Replace that rendered line with the ship worktree's path, so a run that keeps its worktree names
      the tree it kept instead of a branch it no longer moves.
- [ ] Sweep every in-place-checkout rationale in `reasona/ship_plan.py`, by symbol: the module
      docstring's account of the ship-set delta ("commits directly in the target repository's own
      checkout — there is no per-unit worktree to isolate it"), `_STATE_ROOT`'s comment (the ledger and
      raw output stay under `repo_root`, while two of `_delta()`'s three readers now inspect the
      worktree instead — see the reader-by-reader rule below),
      `NOT_ON_DOCUMENT_PATH["rename_branch_for_pr"]` (delete it: the driver calls that primitive, and
      its recorded reason is the "would rename main" hazard this PR removes), and
      `_build_fix_role_adapter()`'s prompt note telling the role it has no worktree and stands in the
      target repository's own checkout.
- [ ] Sweep `docs/ARCHITECTURE.md`'s `ship-plan` section BY PASSAGE — its heading and every bold-lead
      paragraph under it — the way the `reasona/ship_plan.py` Item above sweeps that module by symbol.
      The sweep is stated as a rule over the whole section, so a passage added there by another plan
      before this one lands is covered by it rather than left out of an enumeration. These passages
      give the operator's checkout as the REASON for a design rather than as a description, and each
      is falsified here:
      the HEADING, which advertises "the terminal branch rule" this PR deletes outright;
      **The branch-rename hazard.**, whose premise is that the command starts on whatever branch the
      operator happened to be on;
      **Three reused functions act on the current checkout, not on a PR you name.**, which states that
      "a takeover can start from any branch the operator happened to be on" — after this PR a takeover
      starts from the `RunSegment.SHIP` scaffold branch inside the ship worktree and never from the
      operator's checkout, and what the three assertions guard is unchanged;
      **The `.reasona/` state-root carve-out.**, which places this driver's own writes "inside the SAME
      checkout the scope guard inspects" — one tree for all three `_delta()` readers, which the
      reader-by-reader rule below splits across two;
      **The terminal branch rule.**, whose entire subject this PR removes;
      and **What this buys, together.**, which has a resumed run check the ship branch out "before the
      plan file is even read" when this PR moves that checkout into the worktree AFTER `preflight()`
      passes, and which closes on "the terminal rule moves back off it afterward", naming a rule that
      no longer exists.
      AC-4-2 matches identifiers only and reaches none of this prose, so the by-passage sweep is what
      catches it. `AGENTS.md` makes this document override every other file, so a passage left standing
      here states the opposite of the code that ships beside it.
- [ ] DELETE that section's `sync_main()` config-discard carve-out rather than rewriting its reason.
      The paragraph explains a `discard_config=False` argument, and `final_phase.sync_main()` carries no
      such parameter any more — a later section of the same document records the removal, and
      `reasona/ship_plan.py` already calls it without one. There is nothing left to restate under the
      move: the prose describes a call that no longer exists.
- [ ] Write, in that same section, the account of why a run worktree is now keyed by a segment its
      command chooses rather than by a fixed one, and correct the make-plan run-worktree bullet that
      gives `_run` as fixed. This is the account PR 1's and PR 2's own sections defer to, so this PR
      authors it rather than only editing around it.
- [ ] Update `README.md`'s `ship-plan` section, which tells an operator no worktree is created and the
      command runs directly against `--workdir`'s own checkout, and add the recovery line the base
      fast-forward boundary below needs.
- [ ] Update `ship-plan`'s `--restart` help text in `reasona/cli.py`, which today offers "a fresh
      issue, branch and PR" and promises that "Nothing on GitHub is touched". The GitHub half stays
      true and the local half stops being it: after this PR the flag also tears the ship worktree down
      and deletes the local ship branch unconditionally, discarding unpushed commits. `--help` is an
      operator-facing statement of the same class as the `README.md` passage above, which is why that
      one is in `files` too.

**Design / cross-PR notes**: Ordering inside the worktree is load-bearing twice. The recorded branch is
checked out **before** the ship set is copied in, because the copy leaves the document untracked there
and `git checkout` refuses to overwrite an untracked file with a tracked one of the same name. The
worktree is removed **before** the local branch is deleted, because git refuses to delete a branch a
worktree still stands on.

`ensure_run_worktree()` creates the worktree on the branch `run_branch_name()` derives from
`RunSegment.SHIP`, which is scaffolding rather than the ship branch: the driver's own branch resolution
moves off it immediately, onto the recorded branch, the taken-over PR head, or a fresh working name.
On the merged path `remove_run_worktree()` deletes that scaffold branch on the way out, and the ship
branch is deleted separately — two names, two deletions. On `--restart` the scaffold branch is deleted
by name instead, for the reason its own Item gives.

**What `repo_root` still owns, and what the worktree owns.** `_delta()` has three readers, and they do
not all move together — "the scope guard" is not one thing here. The START-UP scope check stays on
`repo_root` and stays blocking: it asks whether the ship set is complete and unambiguous in the
operator's checkout, which is where the document lives and where an unrelated stray edit would be, and
asking it of the worktree would make it ask about a tree this command has just populated itself, where
the answer is always yes. The POST-COMMIT scope check moves to the worktree, because the branch it was
added to inspect — a taken-over PR head the start-up check never saw — is checked out there and the
commit was made there. The fix-role adapter's POST-DISPATCH check moves for the same reason: the role
edits the copy in the worktree, so that is the tree its delta is read against. Each of the two that
move compares against the worktree baseline, never the `repo_root` one. Config and durable logs go with
`repo_root`, not with the dispatch: `gh_review.run_gh_review()` already separates the two
(`repo_workdir` selects the config and cycle-log root while `workdir` stays the checkout it pushes),
and `ship-plan` is simply a caller that has, until now, had no reason to pass it.

**One rule for what this command writes into `repo_root`,** and every other statement here refers to
it rather than restating it. `HEAD` and the checked-out branch never move, on any path. Of the
repository's own content, only the ship-set file is ever written, and only on the merged path's
delivery step. Everything else this run writes lands under `_STATE_ROOT` — the ledger, the fix-role
raw output and log, `cycles.jsonl`, the `draft.orig.md` baseline the warning above compares against,
and the pre-copyback backup — which is runtime state, not
repository content, and is exactly the carve-out `_delta()` already applies so that this driver's own
writes never reach a scope check as if a role had made them. Binding the ledger to `repo_root` is what
keeps that carve-out pointing at the tree the writes actually land in.

The merged path writes the ship-set file for a reason the move creates: fix-role cycles edit the
document inside the worktree, so without the delivery step the operator's copy would stay at the
revision they wrote and silently diverge from what shipped. `make-plan`'s `_finish_converged()` does
the same, for the same reason, on its own converged path — and this PR takes its safety contract with
it, not only its copy.

**The base fast-forward is a best-effort boundary, and stays one.** `fast_forward_base()` refuses to
advance a base branch that is checked out with a dirty working tree, and an operator's checkout in the
middle of planning normally is dirty — the shipped document is untracked there on an `author` run, and
sibling drafts are untracked whatever the state. So the post-merge call will often decline, exactly as
it declines today for `run-plan` under the same conditions. This PR does not widen it: clearing the
operator's tree to make a fast-forward possible would mean deleting or reverting files in a checkout
this command otherwise promises not to touch. The refusal is reported as the `cleanup_warning` it
already is, the result still reports the merge as the success it is, and `README.md` carries the
one-line recovery (`git pull --ff-only` once the operator's own tree is clean).

**The worktree that a non-merged run leaves behind** is governed by `[key: ship-worktree-lifetime]`;
this section does not restate the rule, and `--restart`'s teardown above is how a run that no longer
wants it says so.

**`--restart` keeps its existing reach, and this PR does not widen it.** The alternative was considered
and rejected: making a restart able to discard a revision an open PR already carries means
force-pushing over that PR's head or closing it, and `docs/ARCHITECTURE.md`'s `ship-plan` sections
already settle that question the other way — a restart drops the ledger and leaves the issue and the PR
exactly where they are for a human. That contract is not this plan's to reopen; its subject is where
the command works, not what a restart is allowed to destroy on GitHub. Unwidened, `--restart` is still
the way to accept what the branch carries, which its re-fetch gives for free, and the operator who
wants their own bytes shipped is routed through the ship worktree instead. Both mutate nothing
published, and neither is a gate the run has to clear.

`ARCHITECTURE.md` and `README.md` are in `files` because passages in both state the old arrangement as
a reason rather than as a description, and a reader reaching them after this PR would be told the
opposite of what the code does.

**Tests (positive + negative)**: Positive — a full ship run commits, opens a PR and merges while
`repo_root`'s `HEAD` and branch never move and nothing under it changes except the ship-set file and
`_STATE_ROOT`, which is the write rule above asserted rather than described. On the merged path the
operator's own copy ends up holding the bytes that shipped, including an edit a fix-role cycle made
inside the worktree, and their previous bytes are readable at the backup the warning names. This
replaces the two tests that pinned the branch-restore rule
(`test_rejection_restores_starting_branch`, `test_merge_success_ends_on_base`), which asserted that
the checkout was put back and are superseded by asserting it never moved. Resume paths: a run
interrupted after the issue, and after the PR, each continue onto the recorded branch without a second
issue or PR. One of those resumes stands on a branch whose own `HEAD` is a base-sync merge commit
rather than the document's commit, and it ships end to end: the `_committed_file_names()` check does
not run, because this run staged nothing and made no commit for it to be about, while the post-commit
scope check still does. A `reasona.yaml` present in `repo_root`
and absent (or different) in the worktree is the
one the watch's caps are resolved from, and the `cycles.jsonl` a fix cycle writes is still readable
under `repo_root` after the merged path has removed the worktree.

Each tree binding above gets a test that discriminates it, because every one of them is invisible to a
fixture where the two trees hold the same bytes. The fix-role prompt names a path UNDER the ship
worktree — asserted on the prompt string the adapter builds, since the pre-PR binding produces an
absolute path under `repo_root` that would pass any check phrased on the file's basename alone — and a
cycle whose dispatch edits the worktree's copy is productive rather than halting on "changed nothing".
The post-commit scope check reads the worktree: a stray non-markdown file planted in the worktree after
the commit is caught, and its mirror negative is that the same file planted in `repo_root` instead is
NOT caught there — the start-up check's tree, already past.

The seed rule gets one case per branch of it. A first run — no worktree, no revision of the document on
any branch — seeds from `repo_root` and ships the operator's bytes. A resume onto a branch that already
carries a fix-role revision keeps the worktree's copy AND runs to completion: the shipped revision is
still what the PR head carries afterwards and no revert commit is pushed. That second case is the one a
rule phrased on "the operator's copy differs from the branch" would wrongly stop — the fix landed in
the worktree, not in the operator's file, so that difference is present on EVERY such resume — which is
why the assertion is that it merges rather than that it warns.

The baseline warning is asserted separately, and asserted to be only a warning. Positive: the
operator's copy edited between runs raises it, the run still merges, and what merges is the branch's
revision rather than the operator's bytes. Negative: an untouched operator copy raises nothing, so the
warning does not fire on the ordinary resume above. A second negative pins the disposition itself —
the result is merged, not blocked — since a warning that halts the run is the mechanism this rule
exists instead of.

`--restart` gets one case per state a prior run can be interrupted in, because the states differ in
what is on `origin` rather than in what is local. Pre-issue, with an unpushed local branch behind —
the working name the next run would otherwise check out and build on: the restarted run starts from a
worktree cut fresh from `origin/<base>` carrying none of the old run's commits. Interrupted with a PR
open on the pushed branch: the local branch is gone, the run finds that PR and takes it over,
fetching the branch back under its own name rather than opening a second PR. Interrupted between the
push and `create_pr()`: the teardown leaves neither the worktree nor the local branch behind, the run
reaches the push refusal PR 3 defines, and nothing on GitHub is mutated — asserted here on the
teardown and on that last fact, with the refusal message's own content left to PR 3's own case.

Negative — a document missing from the operator's checkout fails in `preflight()` with no worktree
created, and a scope-guard rejection likewise creates nothing; a `git worktree add` that fails (an
occupied, non-worktree path at the target) returns a failed `ShipPlanResult` with nothing created on
GitHub and no partially-populated tree left behind, rather than raising or continuing in place; a
`--restart` whose worktree removal does not take ends the run with a failed result naming the path,
rather than reusing it; a leftover `RunSegment.SHIP` branch with NO worktree directory beside it — the
state a hand-deleted directory leaves — is cleared by `--restart` and the run proceeds to create its
worktree, where without the by-name deletion every run including that one would fail at
`git worktree add`, and the failure an operator meets WITHOUT `--restart` names that branch; a failing merge leaves the worktree in place and the result names its path; a
delivery step that cannot write the operator's copy (their file made read-only) keeps the worktree,
names it in `cleanup_warning`, and still reports the run as merged; a `fast_forward_base()` refusal on
a dirty operator checkout is likewise a cleanup warning and does not turn a merged run into a failed
one; and a fix-role dispatch that writes a sibling file inside the worktree still halts. Fixtures that simulated the old in-place branch switching by checking out away
from the document must stop doing so — that state is unreachable once the commit happens in a
worktree.

**Rollback**: Revert the commit. Reverting this alone is enough — PR 2's parameter is defaulted, so it
keeps compiling with no caller naming `RunSegment.SHIP`, and PR 3's push-failure gate reads only the
push result and does not depend on where the driver works. The ship worktree is disposable and the
ledger is untouched by this change, so a revert needs no data migration; a worktree left behind by an
interrupted run is at the path `run_worktree_path()` derives from `RunSegment.SHIP` and is removed with
`git worktree remove`.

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
