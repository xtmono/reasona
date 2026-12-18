# Caps and timeouts

Every bound a run applies, and the GitHub gates it waits on.

## Caps and timeouts

Every stage cap, retry ceiling and timeout the pipeline runs under is a key
under a section named after the command it belongs to:

```yaml
# <repo>/.reasona/reasona.yml
run_plan:
  review_cycles: 10
  ci_full_timeout_s: 1200
  dev_dispatch_timeout_s: 3600   # a 46-file type migration needs the hour
refine_plan:
  cycles: 8                      # the dev <-> review convergence loop
  format_fixes: 3
  dev_dispatch_timeout_s: 3600   # one markdown document, its own number
ship_plan:
  gh_review_max_wait_s: 1200     # the CI/bot watch's stall budget
  final_phase_rounds: 16
```

**One section per command, not per half.** The three are different
pipelines that share code, and a key name they share does not mean the same
thing in each: `run_plan.dev_dispatch_timeout_s` bounds a code dev on a
46-file migration, `refine_plan`'s bounds a dev editing one markdown file,
and `inconclusive_attempts` is a 4-dispatched-cycle budget in `run-plan`
against a 3-attempt retry loop in `refine-plan`. One number for two of those
fits neither.

`reasona/config_file.py`'s `RUN_PLAN_DEFAULTS` / `REFINE_PLAN_DEFAULTS` /
`SHIP_PLAN_DEFAULTS` are the full key lists and each one's default.

### When a GitHub check never answers

A check can fail without ever judging the PR — an action that crashed on
GitHub's own infrastructure, or one hung by an upstream bug. Those are
re-dispatched rather than handed to a dev agent, and two keys say how far
that goes:

```yaml
run_plan:
  gh_rerun_attempts: 2      # re-dispatches per check before it is unresolved
  gh_rerun_interval_s: 300  # how long to let one run before re-dispatching again
  gh_unresolved: stop       # stop | skip -- skip proceeds only past a check
                            # the merge does not require (docs/ARCHITECTURE.md §3.109)
ship_plan:
  gh_rerun_attempts: 2
  gh_rerun_interval_s: 300
  gh_unresolved: stop
```

### Which GitHub gates a run waits on

A workflow this tool gates on declares itself by starting its `name:` with
`Reasona -`:

```yaml
# .github/workflows/bugbot.yaml
name: Reasona - Bugbot Analysis
# .github/workflows/review.yaml
name: Reasona - Compliance Review
```

Before its first poll, `gh-review` asks GitHub
(`gh api repos/<owner>/<repo>/actions/workflows`) which of those are
`active`, and reports the answer:

```text
gh-review: GitHub gates active -- compliance, bugbot
```

A gate absent from that list, or disabled, is not waited on — an operator
who disabled a workflow is telling the run not to. The repository's own
`.github/workflows/` is never read for this: `gh workflow disable` leaves
the file exactly where it was, so only GitHub can say. If the query itself
cannot be answered the run stops rather than proceeding with no gates.

`stop` (the default) ends the watch and names the unresolved checks. `skip`
proceeds without them and names them in the result — unless the merge
requires one of them, which blocks the unit instead
(`docs/ARCHITECTURE.md` §3.109). Unlike every other option, this one is
re-read at every poll, so flipping it in `reasona.yml` reaches a watch
already stalled rather than only the next run.

### Putting a person before the merge

Turn on required approving reviews in the base branch's protection rule or
ruleset. reasona then opens the PR, waits out its own gates, and blocks the
unit at the merge with the review decision named, instead of retrying a
refusal no round can clear. Approving the PR and re-running the same command
resumes that unit and merges it — the ledger keeps a blocked unit's
progress, and a head that already passed the final audit is not re-audited.

This needs a second account: GitHub does not let a PR's author approve their
own PR, and reasona opens the PR under the operator's token. With a single
maintainer, use `--no-merge` and merge by hand.

The `gh_` prefix is load-bearing: `gh_*` settings are about GitHub, `ci_*`
about this repository's own `ci:` commands. `ci_fast_timeout_s` bounds a
local `ci.fast` run; `gh_rerun_attempts` bounds re-dispatches of a GitHub
Actions check. Reach for `skip` only
when a check is broken by something outside this repository, where no rerun
and no fix can change the outcome — the alternative in that situation is a
human merging past every gate at once, which skips strictly more.

Each key resolves through the same five layers every role model uses:

```text
--flag > REASONA_<COMMAND>_<KEY> > project .reasona/reasona.yml
       > global ~/.reasona/reasona.yml > hardcoded default
```

The env layer is named after the command too, so the two spellings
correspond exactly — `refine_plan: cycles` is `REASONA_REFINE_PLAN_CYCLES`,
`run_plan: review_cycles` is `REASONA_RUN_PLAN_REVIEW_CYCLES`. A value that
is not a positive integer is an error naming the layer it came from, never
a silent fall-through to the next one.

**The two file layers are read live.** Every key is re-resolved at the
judgment it bounds — each cycle, each poll, each dispatch — so editing
`reasona.yml` changes the very next decision of a run already in flight,
not just the next launch. Raising `refine_plan: cycles` on a run that is
converging but about to run out keeps it going; raising
`ship_plan: gh_review_max_wait_s` rescues a watch already stalled against a
slow CI queue.

A flag or env var cannot do that: both are fixed the moment the process
starts. That is what they are for — pinning ONE run against a file the
other runs are tracking.

Every key has a flag, spelled like the key:

```bash
reasona run-plan docs/plans/x.md --review-cycles 12 --ci-full-timeout-s 2400
reasona refine-plan docs/plans/x.md --inconclusive-attempts 5
reasona ship-plan docs/plans/x.md --final-phase-rounds 4
```

Two caps keep an older flag name instead of gaining a second one:
`refine_plan: cycles` is `refine-plan --max-cycles`, and
`gh_review_max_wait_s` is `--gh-review-max-wait` on both commands that
have it. Every flag means *pin*, not *default* — omit it to track the
config.

### Holding a merge that rewrote the plan

A unit's own worktree carries the plan document too, and a fix commit can
edit any part of it — another unit's section, an Open decisions entry, the
plan's own background. The squash merge would carry that edit to the trunk
unread. Before merging, reasona compares the plan document as committed at
the merge base against the unit's own `HEAD` and splits every difference
into two tiers: a change that **blocks** the merge, and one that is only
**reported** while the merge proceeds. Which change falls on which side is
the tier table in PR 3 of
[`docs/plans/07-contract-gate.md`](plans/07-contract-gate.md); a plan
document that does not parse, or cannot be read, blocks. With either list
non-empty, reasona posts one PR
comment listing both — posted once per head, so a re-run at the same head
adds nothing a second time; the head sha could not be verified, or listing
the PR's existing comments failed, skips the comment instead (a
reported-only delta still merges either way; a blocking one is still held).
Under each entry the comment shows the text that changed. For prose (an
Item, a section body, an Open decisions entry, a heading) that is the base
and head text around the first and last differing words, with a few words
of context on each side; for a structured value (`files:`, an acceptance
criterion, a manifest field, a frontmatter key) it is the two canonical
values around the first and last differing characters. Each side is capped
at 400 characters (`plan_contract.EXCERPT_LIMIT`), counted on the plan text
before it is escaped, so a rendered line can be longer; the bound below
applies to the rendered body. Shared context is given up first, and cut
text is marked with `…`. A differing span that alone
exceeds the cap keeps its beginning and its end, with a marker such as
`[… 412 characters not shown …]` between them. An entry that names a
failure rather than a place — a plan document that does not parse or
cannot be read, or one added or removed whole — shows no excerpt. The
excerpt is rendered inertly: backticks, `<!--`, emphasis, link and math
delimiters and the like are escaped,
so plan text cannot hide the entries or the ways out below it. A hold
record carries the same excerpt, so a still-held re-run and a stale
acceptance's withdrawn list show it too; a record written before excerpts
existed shows its descriptions alone.
Each entry also names its commit, on the line under its description: the
commit's short sha and subject (`commit: 1a2b3c4 Fix the parser Item`).
The commits are those on the unit's own line of history that changed the
plan document between the merge base and the head compared, each judged
against its own parent, so a `sync_main()` merge commit is named only for a
plan change it made itself (a conflict resolution), never for what main
brought in. One commit that inserts an Item and edits a later one is named
for both. An entry the walk cannot tie to one commit reads
`commit: unattributed`: an Item edited by a commit after an earlier commit
of the unit had moved its position, two Items changed to the same text by
different commits after main inserted an Item before them, and any
fine-grained change made by a commit whose plan text does not parse. The
document-level `unparseable` entry is the exception: it is named for the
commit that broke the plan. Every entry also reads `commit: unattributed`
when the walk is skipped: more than 20 commits changed the plan document
(`final_phase.PLAN_STEP_LIMIT`), listing them failed, or the document is
absent or unreadable at one of them. A console line names the cause; what
is held never depends on it. An Item that main's insertion moved is still
named for the unit's own commit, never for the merge. The subject is capped at 80 characters
(`plan_contract.SUBJECT_LIMIT`) and escaped like an excerpt. A hold record
carries the line beside the excerpt, so a still-held re-run and a stale
acceptance's withdrawn list show it; a record written before it existed
shows no such line.
When that commit was made during a final-audit fix, a second line names the
fix: its round and cycle, that the commit was made during it, by its
dispatch or by one of the CI-fix rounds its own CI gate earned, and the
plan-document MUST_FIX locations the fix was dispatched for, each one the
fix declined marked `(declined)`. A location is marked only when dev's
account names that finding: a `not fixed:` line at its exact `path:line`, or
at any line of its path when it is the only MUST_FIX there. Several
MUST_FIX at one path with an account that does not tell them apart, such as
a bare path or a shifted line, mark none of them. The label states what the
unit's ledger records and no more: a fix is dispatched with the whole MUST_FIX list and
may fix several in one commit or decline some, so the label never says a
commit answered a finding. It lists at most three locations
(`plan_contract.FIX_LOCATION_LIMIT`) and counts the rest; the
`contract_listing` record carries all of them. The ledger records a fix when
its head moved and both heads were read. The record lasts until a review or
scan checkpoint saved after the fix replaces the unit's `progress`, or
`--restart` clears the ledger; from then on a change attributed afterwards
shows its sha and subject alone. An entry already saved in a hold or
listing record keeps the label it was saved with, and a stale acceptance's
withdrawn list still shows it. Commits made by the other stages' fixes are named, never
labelled.
The comment is bounded as a whole, marker included, at 60000 bytes
(`plan_contract.BODY_LIMIT`), below GitHub's 65536-character limit; the
reasons a unit returns (held, stale acceptance, still held, the
`--no-merge` summary) are bounded the same way. Its fixed text — the
header, the explanation, the ways out — is always kept whole, and the
entry lists share what remains. Excerpts are given up first, from the
last entry of the body backwards, so a stale acceptance's withdrawn list
loses its excerpts before the fresh delta does. An entry's commit line and
its fix label stay with its description line. Only when the descriptions alone do not
fit, the last line gives how many blocking, reported and
withdrawn entries were not listed and names where the full lists are
kept: the `contract_listing` record of the unit's ledger file,
`.reasona/log/dev/<plan>/<stage>/ledger.json` under the log workdir.
Every comment that lists entries writes that record — an acceptance's and
a reported-only delta's too, and it survives the merge. It is information
only: it is not the hold, and neither flag below reads it.
There is no switch to turn this off; `--no-merge`
already stops every unit at an open PR for review by hand, and the check
still runs there too (both lists reach the run summary, no comment is
posted, and nothing is held).

A blocked unit has two ways out, resolved by re-running `run-plan` with one
of two flags (`docs/plans/07-contract-gate.md` PR 4):

- **`--accept-plan-change <INDEX>`** — makes the held text PR `<INDEX>`'s
  authoritative contract for this run: Items, `files:`, `depends_on`,
  acceptance criteria and profile all read from the accepted text, not the
  plan this run started with. The unit is reviewed again, and this run
  executes ONLY the named unit(s) — every other unit that has not already
  shipped settles `stopped`, naming the fresh re-run that picks the merged
  plan up once the accepted unit(s) merge. At the merge, the acceptance
  covers the exact delta read: a later edit to the same location, or a
  further Item/criterion added or withdrawn after the acceptance, holds
  the unit again with the fresh list.
- **`--reject-plan-change <INDEX>`** — restores the plan document in PR
  `<INDEX>`'s own worktree from the merge base, commits it, clears the
  hold, and reviews the unit again before resuming it. Unlike accepting,
  this does not restrict the rest of the run.

Neither flag writes a standing acceptance: a plain re-run of a unit still
held is held again. Both take a comma list (`INDEX[,INDEX...]`, like
`--until-pr`), refuse combining with `--restart` (restart discards the
worktree and ledger state a resolution reads), and refuse at startup —
before any dispatch — when the named unit is not actually held, appears
under both flags, does not match any PR unit in the plan, or falls
outside this run's scope (`--until-pr`/`--skip-pr`). `--reject-plan-change` also refuses
when the unit's worktree is gone (nothing left to restore in);
`--accept-plan-change` also refuses when the held blob cannot be read, its
text does not parse or validate, or carries no unit at that index.

The two ways out PR 3 originally documented still work by hand, as the
manual equivalent of each flag:

- merge the PR on GitHub directly. The held head is the PR's own head, so
  the merge carries the change that was read; a re-run finds the unit
  already merged and continues with its dependents — pulling the base
  branch into the top-level checkout first, since a dependent is otherwise
  scheduled from the plan version the accepted merge just replaced.
- in the unit's worktree, restore the plan document from the base, commit,
  and re-run. The restore clears the hold; whether it also orders a new
  review depends on where the edit was (Background,
  `_manifest_fingerprint()`), so read the PR before letting it merge —
  `--reject-plan-change` makes that review unconditional instead.
