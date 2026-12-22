# Usage

Running, resuming and stopping a plan; authoring and shipping plan documents.

**Run a plan** (per unit: its own worktree → cycle-0 → review → scan →
ship_gate verdict → PR → CI/bot watch → squash-merge):
```bash
reasona run-plan docs/plans/<plan>.md --workdir .
```

**PR creation and merge run by default.** Shipping a passing plan the whole
way to a merged PR is run-plan's own point: it opens a real PR (structural
title/body validation+repair, then CI/bot watching with an auto-fix loop --
see `docs/ARCHITECTURE.md` §3.12/§3.13; an issue per PR only with
`pr: issue: true`; the body follows the repository's own PR template, written
in `pr.language`, the title shaped by `pr.title`, see [configuration](configuration.md)) and
squash-merges it once that settles
-- both outward-facing, hard-to-undo actions on the target repo's real
GitHub state, so opt OUT explicitly when that is not what you want:
```bash
reasona run-plan docs/plans/<plan>.md --workdir . --no-merge  # open the PR, stop before merging
reasona run-plan docs/plans/<plan>.md --workdir . --no-ship   # stop at the review/scan verdict, no PR
```

**Interrupted partway (network failure, killed process)? Just run the exact
same command again:**
```bash
reasona run-plan docs/plans/<plan>.md --workdir .
```
A progress ledger (`.reasona/log/dev/<plan>/`) skips cycle-0 per unit if it
already ran (reusing that unit's own worktree), resumes any PR unit's
review/scan cycle from where it stopped (not from cycle 1), and skips any
PR unit that already shipped -- all automatically, no flags needed, even
when the ledger itself is empty or missing: each not-yet-known unit is also
checked against GitHub's own merged PRs before it is re-run. A unit whose
ledger AND worktree are both empty but whose PR is already OPEN on GitHub is
never auto-resumed into -- there is no way to verify from a title/body match
alone that the branch is still safe to push to or merge, so it is reported
`blocked` and left for a human to resolve. `--until-pr
<index>[,<index>...]` stops the run after those units ship (inclusive), for
bounding one invocation's blast radius -- a plan whose units fork into
independent branches needs one index per branch, and naming only some of
a touched branch is an error rather than a guess (`--skip-pr` leaves a
branch out on purpose, see below); `--skip-dev` is a manual
override for the rare
case cycle-0 ran by hand; `--restart` develops every not-yet-shipped unit
again from scratch -- closing its open PR, removing its worktree, clearing
its ledger and sessions -- while leaving shipped units whole (use only when
the plan itself changed).

Ctrl-C, or a `kill` of reasona itself, stops every command at once and
takes the agents it started down with it -- each runs in a session of its
own, which no signal to reasona reaches, so they used to keep running.

To stop a running (or future) `run-plan` or `refine-plan` gracefully -- instead of watching
its logs and killing the process, which can cut a dispatch off mid-turn --
run `reasona stop docs/plans/<plan>.md --workdir .` from another
terminal. It only leaves a marker every cycle/unit boundary already checks
(the same points that re-read `reasona.yml` live), so the in-flight
dispatch always finishes and checkpoints normally; nothing is killed. A
plain re-run of `run-plan` afterward resumes exactly where it stopped, the
same as any other interruption. refine-plan honors a plain stop between two
review cycles, ends `STOPPED`, removes the marker, and a plain re-run of
`refine-plan` resumes from that cycle; `--after-pr` and `--drain` act at
run-plan's unit boundary only, so refine-plan ignores them. `--clear` cancels a pending request instead
of making one. With no `--after-pr`, the stop is unconditional -- the next
cycle/unit boundary anywhere honors it. `stop --after-pr <index>[,...]`
scopes it instead: the named unit(s) and everything they depend on are left
to finish normally, and only units outside that closure are stopped from
starting -- validated against the plan document the moment `stop` runs, the
same branch-completeness check `--until-pr` applies. Unlike `--until-pr`,
which is decided inside `run-plan`'s own process before its first unit even
dispatches (so it can safely bound a run from before it starts), `stop
--after-pr` is a live signal for a run already going (or not yet told) --
keep `--until-pr` for pre-declaring a run's scope up front, and use `stop
--after-pr` to bound one already in flight.
`stop --drain` names no unit: every unit already started runs to the end,
ship stage included, and no other unit starts -- the way to wind down a run
whose in-flight units sit on several branches of a fork.

Configuration: [configuration](configuration.md). Design rationale: [decision records](decisions/README.md).

## Open decisions

A plan's `## Open decisions (human)` section must have every entry
marked `decided: <choice>` before `run-plan` dispatches a single agent — even choosing the printed
default is a decision that must be recorded. `run-plan` refuses to start, listing every undecided
entry, otherwise.

## Running a plan

```bash
reasona run-plan docs/plans/<plan>.md --workdir .
```

`run-plan` validates the plan and dispatches cycle-0 for the first unit
itself before `orchestrate.py` takes over: resolves each unit's profile,
orders by `depends_on`, skips a unit whose dependency didn't ship (rather
than attempting it), and gives every unit its own git worktree from before
cycle-0 even runs. Progress is recorded in a ledger (`reasona/
ledger.py`) as each unit ships, so a re-run after an interruption resumes
at the first not-yet-shipped unit automatically -- no flags needed for the
common case. `--no-ship`/`--no-merge` -- or `no_ship`/`no_merge` under
`run_plan:` in `reasona.yml` -- opt OUT of PR creation and squash-merge
(both on by default -- see the PR caveat above); `--until-pr`/`--skip-dev`
manually override the ledger, and `--restart` discards it for the units
that have not shipped. Design rationale
for each of these choices, plus how a role is dispatched
(`reasona/agent/dispatch.py`), the quality-budget shape, and the
generated-memory design: all in `docs/ARCHITECTURE.md` (§3.37, §3.7,
§3.11, §3.7.7).

## Authoring a plan (`refine-plan`)

`run-plan` above consumes a *finished* plan document. `refine-plan` is how you
get one: a human writes the ideation + skeleton DRAFT (the PRs, their intent,
rough decomposition), and `refine-plan` does the mechanical assurance part --
a one-time pass merges overlapping PRs and maximizes inter-PR parallelism,
then it loops **dev** (revise the plan) ↔ **review** (one or more independent
critics) until every reviewer PASSes, then a **final holistic full-plan
review** catches anything the incremental cycles missed. It enforces the
bundled plan-format rule every cycle and reports the finished plan's PR
execution order (parallel waves) and its open human decisions ranked by
importance.

```bash
reasona refine-plan docs/plans/<plan>.md --workdir <target-repo> \
  --dev claude:opus:high \
  --review claude:opus:high --review codex:gpt-5.6-sol \
  --final-audit claude:opus:high
```

The convergence loop's cap comes from `refine_plan: cycles` (see "Caps and
timeouts" above) and is re-read every cycle, so it can be raised on a
run already going. `--max-cycles N` pins it instead, for operators who want
one run bounded regardless of what the config says.

**Interrupted partway? Run the exact same command again** -- a progress
state (`<target-repo>/.reasona/log/plan/<plan-name>/state.json`) resumes at
the exact `(cycle, phase)` it stopped at, never restarting from the draft.
When `--workdir` is a git repository, the revision itself happens in a
dedicated worktree (`<target-repo>/.worktrees/<plan-name>/_run`). Every
role -- dev and reviewer(s) alike -- dispatches under that worktree (a
single reviewer directly inside it; two or more, each in its own
throwaway worktree branched from it -- see below), never against your
checkout directly, so your own checked-out copy of the plan is not written
to during a run: only a fully converged run copies the finished document
back onto your file, and an interrupted run leaves it exactly as you last
edited it, with the in-progress revision recoverable from the worktree
instead. `--restart` sets that state aside under
`.reasona/log/plan/<plan-name>/restarted/<time>/`, removes the worktree and
reruns everything from scratch (use it when the draft itself changed, or to
review a finished plan again).

A decision you reach while a run is interrupted goes into your own file:
add `decided: <choice>` to the entry, or -- for an entry only the run's copy
has, one it escalated -- add `- [key: <its slug>] decided: <choice>` to your
file's `## Open decisions (human)`, copying the entry's `[key: ...]` NAME
(never its `[sig: ...]` matcher, which only the orchestrator reads), then
re-run. The resume carries the decision into the revision. Any other edit to your file stops the resume
instead of being overwritten on convergence: undo it, or `--restart`. On a
target that is not a git repository, or a git repository where the run
worktree itself failed to create and the run fell back to running in
place, there is no worktree at all -- `dev`'s edits land directly on your
file from the very first cycle, and the "Authoring a plan -- worktree, delivery, and the guard" section below describes the
narrower protection that applies there instead. The finalized plan is
**not staged/committed** -- authoring
the plan is the deliverable; the human (or a later `run-plan`) owns
committing it.

`--review` is repeatable -- each adds one independent reviewer, merged by
`orchestrate.review_all()`. When more than one reviewer is given AND
`--workdir` is a git repository, each reviewer dispatches inside its own
throwaway git worktree (removed after the dispatch completes). Role flags
follow `flag > env var (REASONA_PLAN_*) > project config > global config >
default`, the same priority chain `run-plan` uses, resolved against
`plan-models:` in `.reasona/reasona.yml` (`run-plan`'s own roles use
`dev-models:` -- see [configuration](configuration.md)). **Independence matters**: keep at
least one reviewer on a different vendor than `--dev`; a same-vendor run
prints a one-line WARNING rather than failing.

Role prompts (`review`/`consolidate`/`dev_fix`/`final_review`) resolve
through the same two-layer-then-packaged chain `run-plan`'s own prompts use,
under a separate default profile (`default-plan`, not `run-plan`'s own
`python-dev`) so the two tools' same-named `review` role never collide:

```
<workdir>/.reasona/prompts/<profile>/<role>.md         project-local
~/.reasona/prompts/<profile>/<role>.md                 global
reasona/plan/reference/prompts/<profile>/<role>.md packaged default
```

The profile is `--profile NAME` > `REASONA_PLAN_PROFILE` > `plan-profile:`
in `.reasona/reasona.yml` > the global file > `default-plan`, for
`refine-plan` and `make-prd` alike. `default-plan` is the only one packaged
and assumes no language. A profile of your own is a directory in either
writable layer holding all six `refine-plan` prompts (the four above plus
`confirm_regression` and `final_confirm_regression`), and `reformat` for
`make-prd`: a role it lacks is never taken from `default-plan`, so the run
aborts at startup naming the paths it searched.

`refine-plan`'s internal role labels are `dev` and `plan_reviewer` (NOT
`reviewer` -- that name is `run-plan`'s own review role; see
`docs/ARCHITECTURE.md` Appendix A for why sharing it would be unsafe).
Config file:

```yaml
# <target-repo>/.reasona/reasona.yml
plan-models:
  dev: claude:opus:high
  review: claude:opus:high
  final_audit: claude:opus:high
```

`plan-models:` is read again at the top of every cycle, so an edit moves a role to another model from the
next cycle of a run already going (docs/ARCHITECTURE.md §3.380).

## Calibrating the teardown reports (`calibrate-report`)

`run-plan` ends with two advisory reports (`reasona/plan_report.py`): names a
plan promised that the repository does not contain, and source or CI workflow
files a unit changed without declaring them. `calibrate-report` measures how noisy both
are on a repository's finished plans, and only reads:

```bash
reasona calibrate-report --workdir <target-repo> [--plans docs/plans]
```

It checks every plan against today's tree and splits each absent name by
history -- present but unsearched, gone since, only its last segment, never
written -- then replays every shipped unit under `.reasona/log/dev/` against
the files its PR changed (`gh` must be logged in). `docs/ARCHITECTURE.md`
§3.127 records what one target repository measured.

## Reformatting an existing PRD (`make-prd`)

`refine-plan` authors a plan. When one already exists -- decomposed into PRs,
but in a free-form shape `run-plan` cannot parse -- `make-prd` rewrites it
into the strict format and keeps every PR as it is: nothing merged, split or
invented.

```bash
reasona make-prd <free-form-prd.md> --workdir <target-repo> --out docs/plans
```

One dispatch of `refine-plan`'s dev model (`--dev`, `REASONA_PLAN_DEV_MODEL`,
`plan-models.dev`) writes the result into a staging directory under
`.reasona/log/prd/<source>/` and reports how many PRs the source has. The
file must then parse, pass `refine-plan`'s format gate, and carry exactly that
many PRs; a failure goes back to the dev, up to `refine_plan: format_fixes`
times. Only a file that passes lands in `--out` (default: cwd), never over an
existing one. The source is never edited, and a dispatch that changes
anything else in the repository fails the run without being reverted.
`--scope <focus>` reformats one slice of the source.

## Shipping a plan document (`ship-plan`)

`refine-plan` converges a document; it does not put it on `main`. Once a
plan's reviewers agree (any `## Open decisions (human)` a person still owns
notwithstanding), `ship-plan` is the step that opens the PR (and its issue,
with `pr: issue: true`) and squash-merges it -- `run-plan`'s own ship path
(`gh-pr` -> `gh-review` -> squash-merge), reassembled for a document instead
of a code unit:

```bash
reasona ship-plan docs/plans/<plan>.md --workdir <target-repo>
reasona ship-plan docs/plans/<plan>.md --workdir <target-repo> --no-merge  # open the PR, stop before merging
```

Merging runs by default, matching `run-plan`'s own convention -- `--no-merge`,
or `ship_plan: no_merge: true` in `reasona.yml`, opts out and stops at the
open PR. The CI/bot-watch stall budget comes from
`ship_plan: gh_review_max_wait_s` and is re-read on every poll, so it can
be raised on a watch already stalled; `--gh-review-max-wait` pins it for the
run instead, the same meaning `run-plan --gh-review-max-wait` has. `--dev` selects the model for
the one role `ship-plan` ever dispatches: fixing a CI/bot finding
`gh-review`'s watch loop picks up, run as the `doc` kind (edit exactly the
one named document, commit nothing itself outside it). Omitting `--dev`
falls through the same priority chain as every other role -- env var
(`REASONA_DEV_DEV_MODEL`, see "Environment variables" above) > project
`.reasona/reasona.yml` > global `~/.reasona/reasona.yml` > hardcoded
default.

The branch is `ship-plan/<plan-name>`, and the PR body closes nothing. With
`pr: issue: true` the branch is `issue/<N>-<slug>` instead, the same shape
`run-plan` uses then — a repo that enforces a branch-name rule in CI accepts
both paths identically. It is created under the working name and renamed
once the issue exists, always before the first push, because this command
creates nothing on GitHub until the local commit has passed its scope guard.

`--restart` drops this document's ship ledger and starts over with a fresh
branch and PR (and issue, with `pr: issue: true`). Use it when the recorded
PR no longer exists or was closed — a plain re-run would otherwise find the
same dead PR every time.
It also tears the ship worktree below down and deletes its local branch
unconditionally, discarding any unpushed commit sitting there. Nothing on
GitHub is touched: whatever the ledger pointed at stays where it is.

Only the ONE plan file named on the command line is ever staged or
committed -- every other untracked file in the target repository (an
ordinary state while another plan is mid-draft) is left alone, and the
command refuses outright if a NON-MARKDOWN path is modified, or a markdown
change outside `docs/plans/` is already COMMITTED, when it starts. The one
exception is its own `.reasona/` runtime-state root (ledger, fix-role raw
output/log, and its own `draft.orig.md`/`operator.pre-copyback.md`
baselines), excluded from that check so the command's own writes never
trip it. `ship-plan` commits, pushes and merges inside its own disposable
ship worktree (`.worktrees/<plan-name>/_ship`, the same mechanism
`refine-plan`'s own run worktree uses) rather than `--workdir`'s own checkout:
`HEAD` and the checked-out branch there never move, and the ONLY repository
content this command ever writes to it is the plan file itself, once, on
the merged path's own delivery step (below) -- and it interrupts cleanly: a
plain re-run of the same command resumes from wherever an earlier attempt
left off (the ledger under `.reasona/log/dev/<plan-name>/ship-plan/` names
the branch, the issue if any, and the PR it already created). The finished document
is delivered back over your own copy once the merge lands, and the worktree
removed; on a `--no-merge` stop or any failure the worktree is kept instead,
with its path in the result, so you can inspect what shipped or resume it
with a plain re-run. See `docs/ARCHITECTURE.md`'s own section on `ship-plan`
for why it does not reuse `gh_pr.run_gh_pr()` whole and what it deliberately
leaves for a human (review/scan cycles, acceptance criteria -- `refine-plan`
and a person already own those).

A merged run also tries to fast-forward your own local base branch (`main`)
to what it just shipped, best-effort: it declines when that branch is
checked out with an uncommitted change, the same as it always does while
you have work of your own in progress -- unless every uncommitted file
already holds exactly what the branch is moving to (the document itself,
delivered into your checkout), which it clears first. If you see the merge succeed but
your local `main` stay behind, run `git pull --ff-only` once your own tree
is clean.

## Running a plan in detail

`run-plan` drives every PR unit through its own dedicated git worktree
(`<repo>/.worktrees/<plan>/<stage>/`), in dependency order: cycle-0
(dispatched directly, no reasona gate runs on this step) -> review ->
scan -> ship_gate. It stops there by default.

```bash
reasona run-plan docs/plans/<plan>.md --workdir <repo>
```

**PR creation and merge run by default** -- shipping a passing plan the
whole way to a merged PR is run-plan's own point:

```bash
reasona run-plan docs/plans/<plan>.md --workdir <repo>              # ships and merges
reasona run-plan docs/plans/<plan>.md --workdir <repo> --no-merge   # open the PR, stop before merging
reasona run-plan docs/plans/<plan>.md --workdir <repo> --no-ship    # stop at the review/scan verdict
```

Opening a real PR and squash-merging it are outward-facing, hard-to-undo
actions on the target repo's real GitHub state, so opt OUT explicitly
(`--no-ship`/`--no-merge`) when that is not what you want. `--ship` runs
`gh_pr.py` (issue creation with `pr: issue: true`, a body following the
repository's own PR and issue templates, structural title/body validation
and repair) then `gh_review.py` (CI/compliance/bugbot watching
with an auto-fix loop), see docs/ARCHITECTURE.md §3.12/§3.13.
`--gh-review-max-wait SECONDS` (default 1200) bounds how long
the gh-review watch loop can go with NO progress --
it is a stall budget, reset by any changed CI/compliance/bugbot signal or
a pushed fix, not a cumulative total, so a PR needing several genuinely
converging fix cycles is never charged for its own progress.

**A plan's own `acceptance:` criteria are the only build/test gate
anywhere in this pipeline** (docs/ARCHITECTURE.md §3.7.3) -- reasona
runs no build or test command of its own, so nothing runs if the plan
declares nothing. Every PR unit whose `files:` touch
source should declare an acceptance criterion running this repo's own
build/test command to get a build/test gate.

**Resume an interrupted run** (network failure, killed process) by running
the exact same command again:

```bash
reasona run-plan docs/plans/<plan>.md --workdir <repo>
```

A progress ledger under `.reasona/log/dev/<plan>/<stage>/ledger.json` (see
`reasona/ledger.py`) records, per PR unit, whether its own cycle-0 has
already been dispatched (into that unit's own worktree, reused as-is on
resume rather than recreated), its terminal outcome, and its in-progress
review/scan checkpoint (cycle number, phase, `FixBudget`/
`RecurrenceTracker` state, pending findings). `run-plan` checks it
automatically: a unit's cycle-0 is skipped if its own ledger says it
already ran, a unit already marked shipped is reused as-is instead of
re-dispatched, and a unit interrupted mid-review/scan resumes from its
last checkpointed cycle rather than restarting from cycle 1. No flags are
needed for a plain retry.

`create_pr()` still asks `gh pr view` first on every resume (and `gh_pr.py`
applies the same pattern to the GitHub issue it creates with `pr: issue:
true`); the ledger's recorded PR url/issue number is consulted only as a
fallback when that live check finds nothing (e.g. the push succeeded but
the process died before the URL was read back). `sync_main()` uses no ledger at all -- git's
own merge is already idempotent, so re-running it is always safe on its
own.

Where to resume needs no manual override -- the checks above (ledger, then
GitHub) already answer it, ledger or not. `--until-pr <index>[,<index>...]`
answers a different question -- where THIS invocation should stop: every
unit outside the named unit(s)' own `depends_on` closure is dropped from
the run entirely. A plan whose units fork into independent branches needs
one index per branch; naming only part of a branch that shares a
`depends_on` path with a named unit is an error, not a guess.
`--skip-pr <index>[,<index>...]` leaves a branch out on purpose: it drops
the named units and everything depending on them before `--until-pr` is
resolved. With PR 2 and PR 3 both depending on PR 1, `--until-pr 2` alone
is refused, while `--until-pr 2 --skip-pr 3` runs PR 1 and PR 2. A later
run without the flag picks PR 3 up.
`--skip-dev` manually overrides the ledger when cycle-0 was run by hand
(the worktree is still created either way). `--restart` develops every unit
that has not already shipped again from scratch: for each of those it closes
its open PR (deleting that branch), removes its worktree and local branch,
and clears its ledger and warmed sessions. A shipped unit is left whole, and
the run that follows still skips anything GitHub shows as merged. Use it
only when the plan document itself changed, not for a plain retry.

To parse and validate a plan without dispatching anything, `compile-plan`
still works standalone (see [Getting started](getting-started.md#3-use-it-on-your-repository)).

### Authoring a plan (`refine-plan`) -- worktree, delivery, and the guard

When `<repo>` is a git repository, `refine-plan` revises a draft in a
dedicated worktree of its own (`<repo>/.worktrees/<plan-name>/_run`,
`reasona/worktree.py`'s `ensure_run_worktree()`), not against `<repo>`
directly. Every role -- `dev` and every `plan_reviewer`/`final_audit`
dispatch -- runs inside that worktree; the checked-out plan file itself is
never written to mid-run. `<repo>` does gain new content elsewhere during
the run -- `.reasona/log/plan/<plan-name>/` (state, the cycle log,
`draft.orig.md`, per-role results/logs, and `review-worktrees/` under
concurrent review) and the run worktree itself at
`.worktrees/<plan-name>/_run`, on its own `refs/heads/reasona/<plan-name>/_run`
branch that `_commit_worktree()` commits to after every dev-authored write
-- but none of that touches any file the operator had checked out before
the run started. On a non-git `<repo>`, or when worktree creation itself
fails and `setup()` falls back to running in place, there is no such
worktree and `dev` writes straight to `<repo>` from its very first cycle
-- see the non-git paragraph below for what protection still applies
there.

**Where the finished document lands.** `orchestrate._finish_converged()`
copies the worktree's plan file back over the operator's own file only on
`CONVERGED`, then removes the worktree. On `INCOMPLETE` or `ABORT` nothing
is copied back -- the operator's file stays exactly as it was before the
run started, and the worktree is kept in place holding the partial
revision. This delivery rule assumes a run worktree exists in the first
place (`_has_run_worktree()`): on a non-git target, or under `setup()`'s
own worktree-creation-failure fallback, there is no worktree to copy from
and none to keep, because `dev`'s edits have already been landing directly
on the operator's own file every cycle -- an `INCOMPLETE` run there leaves
that file partially revised, not untouched. The run's report names that path
(`RunResult.worktree_path`) whenever it is kept, which is the first place
to look after an `INCOMPLETE`: the revision in progress is there, not in
the operator's own file, and a plain re-run (no flags) reuses that same
worktree and resumes from it. `--restart` removes it and starts over from
the draft.

**The guard -- which roles, what it reverts, what a trip means.**
`reasona.agent.worktree_guard` (the dev-half description in [failure contract](failure-contract.md))
brackets every plan-half dispatch by a role that may not write --
`plan_reviewer` and `final_audit` -- reusing the module unmodified. `dev`
is never wrapped; it is the role that writes the document. As on the dev
half, the guard wraps a STEP, not a single dispatch: one snapshot before
the whole concurrent reviewer batch and one check after every reviewer in
it has returned (`orchestrate.review_all()`), and `final_audit` gets its
own pair since it is a single-role step. `HEAD` plus `git status
--porcelain` is captured before the step and compared after; a change
reverts with `git reset --hard <captured HEAD>` followed by `git clean
-fd` (never `-x`/`-X`, so a `.gitignore`d path is left alone) inside the
run worktree -- safe there because PR 2 made it a disposable tree holding
nothing but this run's own work, unlike the operator's checkout. A trip
does **not** produce a Finding: unlike the dev half's
`_mark_guard_tripped()`, which overwrites every role result with a bare
`RoleStatus.INCONCLUSIVE`, the plan half assigns no `RoleStatus` to a trip
at all -- it simply discards whatever the whole step's roles reported and
retries the step within the same budget an ordinary INCONCLUSIVE dispatch
already gets (`refine_plan: inconclusive_attempts`), untrusting every
role the step ran, not just one -- with N reviewers concurrent in one
worktree there is no way to attribute a mid-batch write to a single one of
them. Exhausting that budget aborts the run, naming the guard's own
detail.

**Non-git targets get a narrower protection, not none.** When `--workdir`
is not a git repository there is no worktree and no `git reset --hard` to
revert with, so the guard falls back to hashing the plan document's own
bytes before and after each read-only step and restoring it from a
copy captured at dispatch time on a mismatch (`orchestrate._PlanHashState`,
`_guard_capture()`/`_guard_enforce()`). This protects the plan document
alone -- a read-only role that writes to some *other* file in `--workdir`
is **not** caught, since detecting that without git would mean walking the
whole tree and risking a false positive on the operator's own unrelated,
concurrent edits. The same narrower, content-hash fallback also applies on
a git target in two cases where a `git status` comparison cannot be
trusted: the run worktree was already dirty before the step (an
uncommitted dev edit that a reviewer's stray edit on top of would not
change the porcelain output for), and `setup()`'s own worktree-creation-failure
fallback, where there is no disposable worktree left to reset at all.

## Measurement

```bash
reasona cycles-report --workdir <repo>
```

Per-role first/duplicate/unique attribution, budget exhaustion/termination
reasons, AC coverage, gate-vs-acceptance breakdown — the basis for which
review role to cut and whether AC-undeclared should become a rejection.
`--effective` adds an approximate file-re-touch metric, off by default
(measured ~base-rate noise).
