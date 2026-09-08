---
plan: scheduler-and-merge-readiness
index_family: arabic
pr_units:
  - index: 1
    title: "Ask GitHub whether the merge is ready before calling it"
    type: feat
    depends_on: []
    files:
      - reasona/final_phase.py
      - reasona/ship_plan.py
      - reasona/config_file.py
      - reasona.yaml.example
      - docs/ARCHITECTURE.md
      - tests/test_final_phase.py
      - tests/test_ship_plan.py
      - tests/test_config_file.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/test_final_phase.py tests/test_ship_plan.py tests/test_config_file.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -n 'def await_merge_readiness' reasona/final_phase.py"
        expect: exit0
      - id: AC-1-4
        cmd: "uv run python -c \"from reasona import config_file as c; assert 'merge_readiness_wait_s' in c.RUN_PLAN_DEFAULTS and 'merge_readiness_wait_s' in c.SHIP_PLAN_DEFAULTS\""
        expect: exit0
      - id: AC-1-5
        cmd: "grep -n 'await_merge_readiness' reasona/ship_plan.py"
        expect: exit0
      - id: AC-1-6
        cmd: "grep -c '^  merge_readiness_wait_s' reasona.yaml.example"
        expect: stdout_matches
        pattern: "^2$"
  - index: 2
    title: "Run every plan through one scheduler"
    type: refactor
    depends_on: [1]
    files:
      - reasona/orchestrate.py
      - reasona/cli.py
      - reasona/config_file.py
      - reasona.yaml.example
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_orchestrate.py
      - tests/test_cli.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/test_orchestrate.py tests/test_cli.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "grep -c 'if job > 1' reasona/orchestrate.py"
        expect: exit_nonzero
      - id: AC-2-4
        cmd: "grep -rn 'strictly-sequential' reasona/ tests/ README.md docs/ARCHITECTURE.md"
        expect: exit_nonzero
      - id: AC-2-5
        cmd: "grep -nEi 'sequential (unit )?(loop|scheduler|path)|two per-unit loops|two schedulers|both schedulers|both loops' reasona/orchestrate.py tests/test_orchestrate.py"
        expect: exit_nonzero
      - id: AC-2-6
        cmd: "grep -nEi 'option is read ONCE|read .{0,2}once at startup|options are read once|exception is .{0,3}gh_unresolved|gh_unresolved.{0,3}(is the (single )?exception| does:)|One option that is read live' docs/ARCHITECTURE.md reasona/config_file.py reasona/cli.py reasona.yaml.example README.md"
        expect: exit_nonzero
---

# Plan 5: scheduler and merge readiness

Two defects found while shipping `0.1.68`'s follow-ups. Neither was fixed then, because each is a
change of structure rather than a line, and both were named in the commit that worked around them.

`722c93c` taught the merge-race classifier one more phrase so a merge refused by a required check that
had not yet reported gets retried instead of ending the unit. That closed the symptom. The cause is
that nothing asks GitHub whether the merge is ready — the phase reads the checks it can SEE and then
calls `gh pr merge`, and a required check that has not been created yet is invisible to the first
question and blocking to the second.

`ad7fa0e` made `job` re-readable while a run is in flight, so an operator can retune concurrency
without killing the run. It works only for a run started with `job > 1`, because `run_plan()` forks
there into a second, sequential scheduler that the live value never reaches.

The two are different deliverables over different code paths and share no runtime contract: neither
one's behaviour depends on the other's. They are ordered anyway — PR 2 carries an explicit
`depends_on: [1]`, for the reason its own Design section gives.

## Background

### What the merge actually asks GitHub

The final phase ends in a fixed order:

```
sync -> final_audit -> ship_gate -> pre-merge push -> post-push gh-review -> squash_merge
```

The post-push `run_gh_review()` exists precisely because that push is a `pull_request` synchronize
event that wakes the bots on a state nobody has read. So a watch DOES run after the push. It is not
missing; it answers a different question.

`run_gh_review()` classifies the checks present on the PR. Its own vocabulary says so: a gate with no
integration installed reads `missing`, and the watch passes on `ci=passing compliance=missing
bugbot=missing`. GitHub's merge rule reasons about the checks a ruleset REQUIRES. A required check
that has not yet been created is `missing` to the first and blocking to the second, and the two
readings are both correct about their own question.

Measured on target-repo PR #1522: review, scan, `final_audit` and `ship_gate` all passed, the
pre-merge push landed, the post-push watch passed, and `gh pr merge` was refused with

```
GraphQL: Repository rule violations found
Required status check "changes" is expected.
```

That check reported SUCCESS minutes later. The push had created a commit and the merge ran before the
required check for it existed. The unit went terminal and two dependent units stalled behind it.

`gh pr view --json mergeStateStatus` is GitHub's own answer to the question the phase never asks, on
the PR's current head. `BLOCKED` covers both "a required check has not reported" and permanent
conditions such as "a review is required", which is why PR 1 waits on it but never lets it decide the
merge: the wait is bounded and ends by attempting the merge regardless, leaving `722c93c`'s classifier
as the backstop it already is.

### Why two schedulers cost more than one

`run_plan()` forks:

```python
if job > 1:
    return _run_units_concurrently(...)
# a second, sequential scheduler follows
```

Both loops settle a unit without dispatching it on exactly the same conditions, and both build the
`UnitOutcome` for each. This list is that set, and it is the only place this plan states it:

- an unconditional `reasona stop` marker
- a `stop --after-pr` closure the unit falls outside of
- a dependency that did not ship (`_blocking_dependency()`)
- a unit the ledger already records as shipped, on a resume
- a unit GitHub already shows merged, which the ledger did not know (`_shipped_on_github()`)
- an open PR that blocks the resume (`_open_pr_blocker()`)

The concurrent scheduler factors them into `_resolve_immediately()`; the sequential one writes them
inline. A rule added to one has to be found in the other, and `ad7fa0e` is what that costs in
practice: a live `job` reaches only the scheduler it was written in, and a run started at `job=1` can
never widen no matter what the operator edits.

The concurrent scheduler already handles a cap of 1 correctly — the cap is compared against the
in-flight count, so a cap of 1 dispatches one unit at a time. There is no behaviour the sequential
loop provides that it does not. What it provides is a second place to edit.

One thing it does provide is a distinction that has to survive the deletion. `run_plan()`'s `job`
ARGUMENT is a fixed number a Python caller passed, defaulting to 1; `_run_units_concurrently()`
ignores that argument and re-resolves `job` through `config_file.resolve_option()` at the top of every
round, which is what makes a live `reasona.yaml` edit reach a running scheduler and what `ad7fa0e`
added. Those two are different contracts, and today the fork is what keeps them apart: a bare
`run_plan(job=1)` never enters the resolver at all. Routing every run through the concurrent scheduler
without saying which contract applies would silently widen that call to `RUN_PLAN_OPTIONS["job"]`.
PR 2 states the rule that replaces the fork.

## PR 1: Ask GitHub whether the merge is ready before calling it

**Items**:

- [ ] Add `merge_state(workdir, pr_num)` reading `gh pr view <n> --json mergeStateStatus` and returning
      the status string, or `None` when the read fails or returns nothing parsable — an unreadable
      state is "cannot tell", never "ready".
- [ ] Add `await_merge_readiness(workdir, pr_num, *, max_wait_seconds, sleep_fn=time.sleep)` polling
      that state until it is anything other than `BLOCKED`, or the budget runs out. Returns the last
      state observed and whether the wait ended on a budget exhaustion, so the caller can report which
      of the two happened.
- [ ] Add `merge_readiness_wait_s` to BOTH `RUN_PLAN_DEFAULTS` and `SHIP_PLAN_DEFAULTS` in
      `reasona/config_file.py` — the unit path resolves it under `run_plan` and the document path under
      `ship_plan`, the same split every other cap these two pipelines share already has — resolved
      fresh at each call like every other cap. Its default value is the one `[key: readiness-budget]`
      decides; that entry is where the number is stated, and this Item does not restate it.
- [ ] Poll on a fixed module constant, `final_phase._MERGE_READINESS_POLL_SECONDS` = 10, rather than a
      second configurable axis — the same shape `ship_plan._MERGE_RACE_RETRY_DELAY_SECONDS` already
      uses for the retry it sits in front of. What an operator tunes is how long to wait, not how
      often to ask.
- [ ] Spell the key out under BOTH the `run_plan:` and `ship_plan:` sections of `reasona.yaml.example`.
      That file's header states every default is written there, so a key absent from it is a key
      outside the surface the file claims to show.
- [ ] Call it in `run_final_stage()` immediately before `squash_merge()`, on every path rather than
      only when `pushed_now`: a required check can be pending on a head this run did not push (an
      earlier round's push, a fix `run_gh_review()` itself committed).
- [ ] Call it from `ship_plan._squash_merge_with_race_retry()` too, threading the PR number in from
      the caller that already holds it, so both merge paths ask GitHub the same question before
      merging.
- [ ] Resolve the ship path's budget against `repo_root`, the operator's own checkout, not against
      the ship worktree `_squash_merge_with_race_retry()` runs its `gh` calls in. `ship_plan`
      already keeps those two apart deliberately — `_dispatch_doc_fix()` takes `config_root` and
      `workdir` as separate arguments for this exact reason, and `final_phase_rounds` and the dev
      limits both resolve from `repo_root`. A worktree carries no `.reasona/reasona.yaml`, so
      resolving there would silently return the default whatever the operator configured.
- [ ] Report a budget exhaustion through `console.report()` and attempt the merge anyway. The wait
      narrows a race; it must never become a second gate that can block a mergeable PR, and
      `is_merge_race_failure()` already handles the refusal if the wait guessed wrong.
- [ ] Name in the docstring why `BLOCKED` is waited on rather than treated as a failure: it covers
      permanent conditions too, and this function cannot tell them apart from a pending check.
- [ ] Add a `docs/ARCHITECTURE.md` section naming the two questions — what the checks say, and whether
      GitHub will merge — as separate reads that both have to happen, since the whole defect was
      assuming the first answers the second.

**Design / cross-PR notes**: This narrows the window `722c93c` widened the retry for; it does not
replace it. Both stay. A merge attempted after the wait can still race — GitHub can create a required
check between the last poll and the merge call — and the classifier is what catches that. Deleting
either one would leave a real path uncovered, so this PR adds a function and changes two call sites,
and removes nothing.

One deliverable across two call sites: the contract is "every merge path asks GitHub for its own
readiness answer first", and shipping half of it leaves the difference between the two paths to be
rediscovered from a stalled run (`[key: ship-readiness-wait]`, decided (i)). What the two paths do
NOT share is how they budget and report the wait: the unit path has a round loop and reports
through `console.report()` on its own
stage, while `ship_plan._squash_merge_with_race_retry()` has one shot and folds the outcome into the
reason it returns. That is why the wait is a function both paths CALL rather than a step inside
`squash_merge()` — putting it there would hide the difference and give the shipping path a poll it
could neither budget nor explain.

`merge_readiness_wait_s` is its own limit rather than a reuse of `gh_review_max_wait_s`, and its
default is a specific number, both settled in `[key: readiness-budget]` — see that entry for the
value and the reasoning. It follows the existing scope convention rather than inventing one: a key
both `run-plan` and `ship-plan` need is declared in each one's defaults, the way
`final_phase_rounds` and `gh_review_max_wait_s` already are, so a document
PR's pre-merge pause is tunable separately from a code PR's.

**Tests (positive + negative)**: `gh` is stubbed at `_run`, so every case is a scripted sequence of
`mergeStateStatus` values.

Positive: a state that reads `BLOCKED` twice and then `CLEAN` returns after three polls with `CLEAN`
and no budget exhaustion; `squash_merge()` is called exactly once, after the wait; a state that is
already `CLEAN` polls once and never sleeps; the key resolves under both `run_plan` and `ship_plan`,
to the value `[key: readiness-budget]` names, which is the half of the config work a single-scope
addition would silently skip.

Negative — each failing today: a state that stays `BLOCKED` for the whole budget still reaches
`squash_merge()` (the wait is not a gate), and reports the exhaustion; a `DIRTY` state ends the wait
immediately rather than being waited on, since it is not the pending case; and `UNKNOWN` — GitHub's
answer while it is still recomputing mergeability, which is the state closest to the race this PR is
about — ends the wait the same way, the merge is attempted, and `722c93c`'s classifier backstops it.
`BLOCKED` is the only state waited on, and these two are how that is pinned rather than left to the
implementer.

The whole existing final-phase suite passes unchanged, which is the "no new gate" half of the claim
— but only once the readiness read has a seam it can be stubbed at. `tests/test_final_phase.py`'s
shared `_stub()` helper stubs `squash_merge` directly and never stubs `_run`, so a read inserted
before `squash_merge()` would spawn a real `gh pr view` in every existing merge-path test, passing
only because `gh` happens to fail in a fixture repo with no remote. Extend `_stub()` to cover the
readiness read, the way it already covers `remote_head`, so the claim holds by design rather than by
accident of the fixture.

Negative, unreadable state — one case per way `gh` can answer without answering, since "returns
`None`" is a contract a happy-path implementation satisfies by accident. `gh` exiting non-zero; `gh`
exiting ZERO with malformed JSON; exiting zero with an empty body; and exiting zero with a
well-formed JSON object that carries no `mergeStateStatus` key. Each one asserts the same three
things: `merge_state()` returns `None` rather than raising, the wait ends on that poll instead of
looping on `None`, and `squash_merge()` is still reached.

The ship path gets the same pair on its own seam: `_squash_merge_with_race_retry()` waits before its
first `squash_merge()` call, and a run whose wait exhausts still merges, with the exhaustion named in
the returned reason rather than swallowed.

**Rollback**: Revert the commit. The wait is a read and a sleep with no persisted state at either call
site, and the merge-race classifier it sits in front of is unchanged, so both paths return to retrying
the refusal rather than pre-empting it. `merge_readiness_wait_s` disappears from both scopes with the
revert; a `reasona.yaml` still carrying the key is ignored, the same as any other unknown limit.

## PR 2: Run every plan through one scheduler

**Items**:

- [ ] Delete `run_plan()`'s `if job > 1` fork and its sequential loop, routing every run through
      `_run_units_concurrently()`.
- [ ] Move the sequential loop's `ledger.clear_stop()` comment — the one recording why a stop marker is
      cleared once after every unit settles rather than by its first consumer — onto the surviving call
      site, which already does the same thing. The incident it records is the reason the rule exists
      and must not be deleted with the loop that happens to carry it.
- [ ] Widen `run_plan()`'s `job` parameter to `int | None`, keeping its default of 1, and implement
      inside `_run_units_concurrently()` the two branches Design's *Fixed argument, live resolver*
      note defines: resolve at the top of every round only when the argument was `None`, use the int
      verbatim otherwise.
- [ ] State the fixed-int / live-resolver rule in `run_plan()`'s OWN docstring, which is where a
      Python caller reads what `job` means and which today describes the contract this PR replaces
      (`job>1` selects `_run_units_concurrently()`, `job=1` a second loop, plus the comparison of
      the two that follows). That docstring is the single caller-facing authority for the
      parameter; leaving it stating the retired rule would be the defect this PR exists to remove,
      one level up.
- [ ] Correct `_run_units_concurrently()`'s docstring, which states the live re-read unconditionally.
      It becomes a property of one branch, and the docstring says which.
- [ ] Have `cli.py` pass `None` rather than the `job` value `_resolved_options()` produced at startup:
      the CLI is the live-resolver branch's caller, and its `--job` flag reaches the scheduler through
      the pin rather than through the argument. The startup resolution stays where it is — it is what
      rejects a bad `--job` at launch instead of thirty minutes in.
- [ ] Move every test that asserts the `job` VALUE `cli.py` hands `run_plan()` onto what now carries
      it: the argument is the branch selector (`None`), and `--job` is observed through
      `config_file.option_pin()` or a resolution beside it. For scale sense only (remeasure at
      startup; variance is not a defect) that is the default-is-4 test and the flag-reaches-orchestrate
      pair in `tests/test_cli.py` and `tests/test_orchestrate.py`. What each test proves does not
      change — the flag still reaches the scheduler, the CLI default is still 4 — only where it is
      observed.
- [ ] Move the two mid-run retune tests that exist today —
      `test_raising_job_mid_run_widens_concurrency` and
      `test_lowering_job_mid_run_narrows_concurrency` — onto the live-resolver branch. They pass an
      int today and still observe a live resolution, because the argument is currently discarded; that
      is the very behaviour this PR replaces, so they become tests OF that branch rather than
      casualties of it. Every other test that passes an explicit `job=N` keeps its literal cap.
- [ ] Verify `_run_units_concurrently()` at `job=1` produces the same `result.outcomes` ORDER as the
      loop it replaces — it settles into a pre-sized list indexed by the plan's own topological order,
      which is what makes this true, and the test below is what proves it.
- [ ] Sweep BY CONCEPT rather than by a list: every passage in `reasona/orchestrate.py` and
      `tests/test_orchestrate.py` that names the sequential loop, the sequential path, or the
      two-scheduler pair as a rule of how a run is scheduled TODAY. AC-2-5 is the post-condition and
      is what defines the set — an enumeration written here would go stale the moment somebody adds
      a passage. For scale sense only (remeasure at startup; variance is not a defect) it currently
      catches passages in the module docstring, `_shares_source_files()`, `_open_pr_blocker()`,
      `_process_unit()`, `_deps_resolved()`, `_resolve_immediately()`, the surviving `return result`
      comment, and one test docstring.
- [ ] Sweep the same concept through `docs/ARCHITECTURE.md`, which AC-2-5 deliberately does not
      reach: that file carries incident records describing what the code did AT THE TIME, and those
      stay as written. What goes is any passage stating the pair as a rule a reader would follow today.
      Prose describing what units DO — one at a time at a cap of 1, in dependency order — is
      behaviour that survives the deletion and is not swept; only the reference to a second code
      path is.
- [ ] Sweep the user-facing wording that calls `--job 1` "the original strictly-sequential path".
      AC-2-4 names the surface this is checked over and is exhaustive; the two an operator actually
      reads are `reasona/cli.py`'s `--job` help string and `README.md`'s `--job` paragraph. A cap of
      1 still dispatches one unit at a time, so what is removed is the reference to a second code
      path, not the description of the behaviour.
- [ ] Revise every passage that states `gh_unresolved` is the ONLY option read live, or that a run
      option is read once at startup — both claims this PR makes false by adding a second live
      option. AC-2-6 is the post-condition and is what defines the set; for scale sense only
      (remeasure at startup; variance is not a defect) it currently catches `docs/ARCHITECTURE.md`
      §3.100 including its title and the option/cap contrast that precedes it,
      `reasona/config_file.py`'s `RUN_PLAN_OPTIONS` comment, `LimitScope.options`' own field comment
      and `resolve_option()`'s docstring, `reasona/cli.py`'s `_pin_option_flags()` and
      `_resolved_options()` docstrings, `reasona.yaml.example`'s header, and `README.md`'s
      caps-versus-options paragraph. `docs/ARCHITECTURE.md` is this project's single source of truth
      (`AGENTS.md`), so it is where the revised rule is STATED — that `job` is live on the
      live-resolver branch, and what selects that branch — and every other passage names `job`
      alongside `gh_unresolved` and points there rather than restating the reasoning.

**Design / cross-PR notes**: The behaviour claim is narrow and testable: at a cap of 1 the concurrent
scheduler dispatches one unit at a time, in dependency order, and settles outcomes in plan order. The
first two follow from the cap being compared against the in-flight count; the third from `outcomes`
being a pre-sized list written by index rather than appended to. The scope of what else changes is
stated once below, with the fixed-int contract it belongs to.

One side effect is worth naming here rather than leaving to be discovered: after the deletion a
`job=1` run executes its unit on a `ThreadPoolExecutor` worker instead of on the main thread, so an
interrupt is deferred to the pool's `shutdown(wait=True)` on the way out of
`_run_units_concurrently()`'s `with` block. Every `job>1` run already has that property — including
every CLI run, whose `--job` defaults to 4 — so this is a note for the reader, not a change of
plan.

The per-unit decisions the sequential loop makes inline — the set §Why two schedulers cost more than
one enumerates — all exist in `_resolve_immediately()` already, so this PR removes a copy rather than
porting logic. If any of them turns out to exist in only one of the two, that is a defect this PR
surfaces rather than one it introduces, and it is fixed by adding the missing case to the survivor
with its own test.

**Fixed argument, live resolver — the rule that replaces the fork.** §Why two schedulers cost more
than one states the distinction today's fork keeps apart and what deleting it without a rule would do
to a bare call. Here is the rule that replaces the fork, and the one place this plan states it —
Items implement these two branches, Tests assert them, and neither restates them:

- **fixed-int branch.** `job=N` is a cap the scheduler uses verbatim and re-resolves nothing. The
  parameter's default of 1 therefore keeps its promise: a bare `run_plan(job=1)` runs one unit at a
  time whatever a `reasona.yaml`, an env var or a pin says.
- **live-resolver branch.** `job=None` re-resolves at the top of every round through
  `config_file.resolve_option()` on `RUN_PLAN`'s `job` option — what `_run_units_concurrently()` does
  unconditionally today. `cli.py` takes this branch, so `--job` still wins through the
  `config_file.pin_options()` pin `_pin_option_flags()` already sets, and an unpinned run still picks
  up a `reasona.yaml` edit mid-run, which is what `ad7fa0e` bought.

An int is a caller who has decided; `None` is a caller who wants the operator to keep deciding. That
is one deliverable with the deletion and not a second — a caller-facing default that silently widens
is the deletion done wrong, not a follow-up to it, and shipping the halves separately would put
exactly that state on main.

One behaviour does change for a Python caller, deliberately and as part of the same deliverable: an
explicit `job=N` becomes the cap the run actually uses, where today the concurrent path discards it.
Nothing else about a run changes, and no bug is fixed alongside this. The `ad7fa0e` limitation the
deletion removes — a run started at `job=1` cannot widen — is a consequence of the CLI taking the
live-resolver branch, not a separate change.

`depends_on: [1]` is what orders these two, and nothing infers it from the shared documentation.
`orchestrate._shares_source_files()` intersects only entries whose SUFFIX is in
`plan_report._SOURCE_EXT`, and that tuple carries neither `.md` nor `.example`;
`plan.check_plan._SOURCE_EXT`'s own comment states the consequence outright — a shared documentation
or configuration file no longer serializes two PRs. So neither `docs/ARCHITECTURE.md` (PR 1 adds a
section, this PR revises the scheduler and live-option passages) nor `reasona.yaml.example`
contributes any edge.

The one entry the two share that the suffix rule DOES count is `reasona/config_file.py` — a `.py`
module whatever its name suggests — so an implicit edge would fire there. The explicit `depends_on: [1]` is what makes the
ordering a reader sees rather than derives, and it is the reason the format gate reports no advisory
for the pair. Their edits to that file do not collide in content — PR 1 adds
`merge_readiness_wait_s` to the two `*_DEFAULTS` dicts, this PR corrects the `RUN_PLAN_OPTIONS`
comment and `resolve_option()`'s docstring about which options are read live — and no contract PR 1
introduces is needed here. The edge exists to keep two PRs out of one source file at once, not
because either depends on the other's behaviour.

**Tests (positive + negative)**: The existing `job=1` suite is the safety net and must pass unchanged
— it was written against the loop being deleted, which is exactly what makes it the right net. The
tests that do move are the ones Items name, and they move shape rather than assertion: what they
prove is unchanged, only where they observe it.

Positive: a run at `job=1` over a plan whose units fan out still reports outcomes in the plan's
topological order; a `reasona stop` marker at `job=1` suppresses every unsubmitted unit and is cleared
once at the end; `--after-pr` at `job=1` suppresses only units outside the closure.

Positive, on the fixed-int branch: `run_plan(job=1)` with no flag pin, no env var and a
`reasona.yaml` naming a wider `job` still dispatches one unit at a time.

Negative — each failing today: on the live-resolver branch, a run against a config naming one unit
widens once that file is edited mid-run, which is the limitation this PR removes and cannot pass while
the fork stands; a `--job` pin still beats the file it is re-read beside, so the flag does not become
advisory; and a cap of 1 never runs two units at once, proved by the same barrier shape the existing
concurrency tests use, so the removal of the sequential loop is not mistaken for a removal of the
cap.

**Rollback**: Revert the commit; the sequential loop returns with it, the swept wording with it, and
`job` goes back to an int the concurrent path ignores. The live-option corrections revert too, and
they are correct again the moment they do: with the fixed-int/live-resolver rule gone, `job` is no
longer a caller-selectable live option and `gh_unresolved` is once more the only one. No on-disk
state is written differently by either scheduler — `ledger.json` is per unit and
`cycles.jsonl` is append-only — so a run interrupted under one and resumed under the other reads the
same markers either way.

## Open decisions (human)

- [key: readiness-budget] How long does the pre-merge readiness wait get, and where does the number
  come from?
  - Context: too short and the wait buys nothing over the existing retry; too long and a PR blocked
    for a permanent reason (a required human review) pays that wall clock on every attempt, once per
    final-phase round. The wait only has to outlast GitHub creating a required check's RECORD for a
    head that was just pushed — not the check running, which the post-push watch already covers.
  - Options: (i) a new `merge_readiness_wait_s` limit with a default of its own, re-resolved at the
    call like every other cap · (ii) reuse `gh_review_max_wait_s`, already configured, already about
    waiting for GitHub, and set for a far longer stall · (iii) a fixed constant in `final_phase.py`
    with no configuration
  - Default if unresolved: (i)
  - decided: (i), default **120 seconds** — the only statement of that value anywhere in this plan.
    PR 1's Items and Tests refer here rather than repeating it, and `reasona/config_file.py` plus
    `reasona.yaml.example` carry it as the shipped value. This bounded interval is sized to what the
    wait is for: the refusal this plan is about named a check record that did not exist yet and
    existed seconds later, so the budget only has to cover GitHub being slow at creating that record,
    and a PR blocked by a required human review pays that same bounded interval per round rather than
    a stall budget's worth.
    The reuse in (ii) was rejected because the two waits answer different questions and end
    differently: `gh_review_max_wait_s` is a stall budget for a watch that BLOCKS when it expires;
    this one expires into a merge attempt. Sharing one value would tie a number tuned for "how long
    can a bot take to report" to one that only has to outlast a check record appearing, and an
    operator lengthening one would silently lengthen the other. (iii) was rejected for the same reason
    every other cap here is configurable: the right value depends on the repository's own ruleset,
    which this project cannot know.

- [key: ship-readiness-wait] Does `ship-plan`'s own merge get the same wait?
  - Context: `ship_plan.py` merges through `_squash_merge_with_race_retry()`, which already reuses
    `is_merge_race_failure()` rather than duplicating the marker list, so the retry half is shared
    today and only the wait would not be.
  - Options: (i) yes — thread the PR number through and call the same function, so both merge paths ask
    the same question · (ii) no — a plan document's PR carries no source changes, so required source
    checks are less likely to be pending on it, and the retry alone is enough
  - Default if unresolved: (i)
  - decided: (i) — "less likely" is not "cannot", and a ruleset requires what it requires regardless of
    what a PR changes: the same `Required status check ... is expected` refusal reaches `ship-plan`,
    which is exactly why `_squash_merge_with_race_retry()` already reuses `is_merge_race_failure()`
    rather than keeping its own marker list. Giving one merge path a narrower race window than the
    other would leave the difference to be rediscovered from a stalled run.
