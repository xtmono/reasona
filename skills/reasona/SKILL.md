---
name: reasona
description: >-
  /reasona <make-prd|compile-plan|refine-plan|ship-plan|run-plan|stop> <plan_file> [flags]
  Drive reasona's plan pipeline (chat draft -> compile-plan -> refine-plan -> ship-plan -> run-plan)
  end to end, auto-advancing to the next stage on a clean success: launch in
  tmux, decide autonomously vs. stop-and-report when a run stalls, and report
  to the operator when a run stops or needs them. Use whenever the user asks to author,
  converge, ship, or execute a reasona plan, or asks what to do about a
  stuck/failed reasona run. Not for editing plan documents by hand (edit the
  .md directly).
---

# /reasona — run the plan pipeline without re-deriving the rules each time

`reasona`'s CLI is large (every knob has a `--help` line), and a stuck run has no single fix — the
right move depends on WHY it stopped. This skill exists so that lookup and that judgment call don't
have to happen from scratch every time.

## 0. Pipeline position and auto-chaining

```
plan drafted in chat, written        existing free-form PRD from
directly in strict format            elsewhere, already split into PRs
(§5 "Plan drafted in chat")                          |
            |                                reasona make-prd
            |                                        |
            +--------------------+-------------------+
                                 v
                       reasona compile-plan
             (plan valid + every ADVISORY: reviewed with the user)
                                 |
                                 v
                         reasona refine-plan
                                            (dev <-> review <-> final-audit loop)
                                                                |
                                     converged, no open operator decision left?
                                                                | yes
                                                                v
                                                      reasona ship-plan
                                       (lands the plan DOCUMENT itself on main
                                        as one PR -- no code yet)
                                                                |
                                                          merge succeeded?
                                                                | yes
                                                                v
                                                       reasona run-plan
                                    (codes every PR unit the merged plan describes,
                                     shipping each as it lands)
```

`compile-plan` is not its own pipeline stage — it is the parser/validator both `refine-plan` and
`run-plan` call internally, and the tool to run by hand when you only want to check a plan document
parses (`reasona compile-plan <file> --workdir <repo-root>` -> `plan valid: <n> unit(s)`).

**Auto-advance rule:** when asked to run the pipeline (not just one named stage), move to the next
stage automatically the moment the current one ends cleanly:
- into `refine-plan`: only after its required advisory review (§5 `refine-plan`). An advisory waiting on
  the user's decision is a stop, not a pass.
  - **Before every `refine-plan`, chained or not:** `git pull --ff-only` the trunk, then check the draft
    against the current `main`. Check the symbols, file paths and config keys it assumes, and the PR
    numbers it cites from other plans.
    - Why: a draft often runs well after it was written, and plans merged in between change what it
      assumes. Measured: a decision a draft relied on was removed by a plan merged in between, and a
      series of plans cited PR numbers that another plan's split had renumbered.
    - On a mismatch: fix the draft before `refine-plan`, or report it when the fix needs a decision.
    - This is a content check. `compile-plan` checks the format and is a separate step. It does flag
      one content case on its own: a `plan N §PR M` citation that plan N cannot back (an advisory, and
      a `run-plan` start-up warning). The symbols, paths and keys are still yours to check.
- `refine-plan` -> `ship-plan`: only when `refine-plan` converged AND `## Open decisions (human)` has
  no entry still waiting on the operator. A fresh, still-undecided Open Decision is §3's "stop and
  report" row below — do not advance past it, and do not decide it yourself. Then, for every plan,
  three more checks:
  1. **Decisions intact.** Read the `decisions:` line of the summary and every `.drift.md` it links.
     Compare the converged plan with `.reasona/log/plan-history/<plan>/authorized.md` (no history:
     the run's `draft.orig.md`). No decided entry may be reworded or dropped.
     - Measured: across one series of six plans, refine-plan's dev changed decision details without
       asking 6 times, and 3 reached `main`.
  2. **Mid-run decisions reached the body.** For each decision the operator gave during the run
     (`refine-plan: operator decisions [key: …]` commits), confirm that the Items, Tests and `files` of
     the PRs carrying it out changed to match.
     - Why: the `decided:` line enters the run, but the body edit is dev's. Measured: one plan
       re-merged 8 split units, and the provider schema in one of its PRs missed the decision.
     - Every "dev changed body text citing the decided [key: …]" warning names
       `decided-body-changes.md` in the run's log directory. Read its diffs.
  3. **Trunk current.** `git pull --ff-only` the trunk checkout. Then check
     `git log --since=<refine-plan start> origin/main -- <plan file>` for plan edits merged after the
     run started.
     - Why: `ship-plan` uploads the whole file and would silently revert them. Measured: one plan
       lost a `verified` gate that a separate PR had added to it.
     - If there are any: carry them into the converged plan, or stop and report.
     - `refine-plan` now merges such an edit into the plan it delivers and warns "merged the revision …".
       If the two conflict, it aborts and leaves the finished plan in the run worktree. Either way,
       read the result before `ship-plan`.

  A failed check is a stop-and-report, not a pass.
- `ship-plan` -> `run-plan`: only once `ship-plan` actually merged the plan document (not merely
  opened the PR — an explicit `--no-merge` run stops here and hands back to the operator).
  - **Re-check against `main`:** do it when any other plan merged into `main` after this plan
    converged or shipped, in the same terms as before `refine-plan`.
    - Why: a converged plan can lose an assumption to parallel work, as in the removed decision
      above.
    - On a mismatch: do not start `run-plan`; report it.

Any stage that fails, stalls, or hits a "stop and report" row in §3 breaks the chain right there —
report instead of forcing the next stage.

## 1. Always launch in tmux

`refine-plan`, `run-plan`, and `ship-plan` are long-running (minutes to hours). Launching them
attached to this chat session means the run dies the moment the session ends. Launch detached:

```
tmux new-session -d -s reasona-<plan-name> \
  'mkdir -p <repo-root>/.reasona/log/console && reasona run-plan docs/plans/<plan>.md --workdir <repo-root> 2>&1 | tee -a <repo-root>/.reasona/log/console/<plan>-run-plan.log'
```

Name the copy `<plan>-<command>.log` for `refine-plan` and `ship-plan` too. Keep it under the repository,
never `/tmp`: a reboot clears `/tmp`.

Launch one stage per tmux command. A pipeline's exit status is `tee`'s, so `ship-plan … | tee … &&
run-plan …` starts `run-plan` even when `ship-plan` failed; if you must chain stages, begin the command
with `set -o pipefail;`.

Poll with `tmux capture-pane -pt reasona-<plan-name>` or
`tail -f <repo-root>/.reasona/log/console/<plan>-<command>.log` — never block this chat session waiting on
the tmux session directly.

The console copy is a convenience. The record is reasona's own: `run.log` in the plan's log directory
(`.reasona/log/dev/<plan>/` for `run-plan`, `.reasona/log/plan/<plan>/` for `refine-plan`,
`.reasona/log/dev/<plan>/ship-plan/` for `ship-plan`) holds every progress line and each run's end-of-run
summary under a `[summary]` stamp, and `summary.jsonl` beside it holds one JSON line per run.

## 2. Duplicate-run protection is enforced by the tool itself

`refine-plan`, `ship-plan`, and `run-plan` each take a per-plan lock (`reasona/run_lock.py`,
`.reasona/log/lock/<plan_name>.json`) before doing any real work, shared across all three commands.
A second invocation on the SAME plan while one is already live fails immediately with `reasona:
another reasona process (pid <N>, \`<command>\`, started <time>) is already running against plan
<name> -- ...` and a non-zero exit — it never gets far enough to corrupt shared state.

- **You hit that error** -> do not force past it and do not delete the lock file by hand. Join the
  existing tmux session (`tmux attach -t <name>` or poll its log) instead, or wait for it to finish.
- **You believe the reported pid is actually dead** (crashed process, killed session) -> verify with
  `ps -p <pid>` before touching anything; a genuinely dead holder's lock is taken over automatically
  on the next attempt, so a plain re-run of the same command is normally enough. If `ps` shows it
  alive and you still think it's wrong, stop and report rather than removing the lock file yourself.

### 2.1 Processes — clean up your own, never stop another session's

- **Never stop a process another session started**: another reasona run, the dev or review agents of a
  run, another chat session's tests or monitors. A lock holder that looks dead is the case above: check
  with `ps -p`, then re-run rather than kill.
- **Clean up what this session started** once it is no longer needed: test runs, background pollers,
  `tail -F` monitor pipelines, servers started for a check. A leftover holds locks and CPU — an orphaned
  fix process once held a repository's CI lock after its session had moved on. Start a background
  pipeline with a `trap` that kills its own process group on exit. Before a stage ends, list the
  processes this session launched (by the command you ran, or `ps -o pid,ppid,etime,command`) and
  terminate the stuck and orphaned ones.
- **A reasona run is never cleanup**, even one this session launched in tmux. A run that looks stuck is
  triaged under §3 — it may be waiting on an account (§3.1.1) — and is ended only with `reasona stop`
  or by the operator.
- A process whose owner you cannot establish is reported, not killed.

## 3. Blocked-run triage — direct fix vs. stop and report

| Situation | How it shows up | Action |
|---|---|---|
| GitHub itself is unresponsive | See §3.1's exact trigger text | **Auto-retry loop** — §3.1, not a one-shot retry and not an immediate report |
| The dispatch agent's account is exhausted (credit, usage limit, rate limit, quota) | Console `unavailable for now (<marker>) -- checking again in 2 min`, then `unavailable for now (<marker>) -- retry <n>/<max> in <m> min`, while reasona waits; `MODEL_UNAVAILABLE` with one of those markers once it gives up | **Leave the waiting run alone** — §3.1.1. Once `MODEL_UNAVAILABLE` surfaces, reasona's own wait is spent: **stop and report** |
| The dispatch agent's credential is rejected (HTTP `401`/`403`) | `MODEL_UNAVAILABLE` naming `401`/`403` | **Stop and report** — waiting never fixes a credential, and reasona does not wait on it |
| The host failed a local CI run twice | Console `<gate> failed on the host (<line>) -- running it again in 30s, no round spent`, then `failed on the host again`; the unit blocks with `the host failed it again after 30s (<line>) -- fix the host, then resume`, or a final-stage fix's `failed on the host (<line>), fix the host, then resume -- the fix commit is kept, ...` (a review or scan fix the host failed is kept unverified and the run goes on) (a full disk, a process killed by SIGKILL, Xcode's developer directory not accessible) | **Check the named condition, then decide** — `df -h`, memory pressure, `xcode-select -p`. Already cleared → re-run. Still there → **stop and report**; never free disk by deleting files yourself |
| Final-check "no new commit" block | `run_final_stage` re-checks the same commit as last cycle and stalls | **Fix directly** — re-run to force a new cycle |
| Out-of-scope edit discarded and stuck | Plan-contract HOLD (or similar) reverted an out-of-scope change and the run did not resume on its own | **Fix directly** — re-run |
| A plan-contract HOLD that only brings the plan's wording in line with code a fix had to change | The held change rewords a plan sentence the unit's fix contradicted; the plan's scope, contract, and decisions stay as they were | **Fix directly** — `--accept-plan-change <index>`, then re-run the same command without it for the remaining units |
| A prerequisite PR is needed to fix an out-of-scope reference | A dependency reference is wrong and blocks a later unit | **Fix directly** — land the prerequisite PR, then resume |
| Re-running the same command resumes from the ledger | Process was interrupted; a plain re-run of the same command picks up where the ledger left off | **Fix directly** |
| `refine-plan` ends `BLOCKED` | Every remaining BLOCKING finding is a decision or already escalated, and the last fix changed nothing in the plan | **Stop and report** — it asks for the operator's decision; it is not a defect, and re-running only repeats it |
| A new Open Decision appeared | `[key: ...]` + `escalated:` entry appears under `## Open decisions (human)` | **Stop and report** — only the operator writes `decided:`. `refine-plan`'s own dev role cannot decide this for you even provisionally; if it tries, the plan text reverts the `decided:` line automatically, but the choice itself is still not made |
| A judgment call would change the plan's scope, contract, or design | Plan-contract tier above `REPORTED`, or the fix on the table isn't what the plan actually asked for | **Stop and report** |
| A unit's fix budget ran out (`fix budget exhausted (<stage> n/cap, total n/cap)` — either cap can be the spent one — or cycle-0's `still failing after N fix round(s), budget exhausted`) | The unit settles `blocked`, and every unit depending on it is `skipped` | **Diagnose first — §3.2.** A single mechanical fix → fix directly in the unit's worktree, verify, commit, re-run. Anything else → stop and report |
| An action that cannot be undone | `--restart`, deleting a branch, PR, or worktree, a force-push | **Stop and report** — ask first, whatever the block was |
| Root cause is unclear and more than one fix is plausible **after the §3.2 investigation** | The failure logs, the unit's worktree diff, and the repo's own rules still don't point at a single cause | **Stop and report** |
| Same plan document is already running elsewhere | §2's lock rejects the new invocation outright (`already running against plan ...`) | **Fix directly** — do not fight the lock: join the existing tmux session or wait, per §2. Only stop and report if you cannot tell whether the reported holder is genuinely dead |

Anything resolved via the "fix directly" rows or §3.1's auto-retry is recorded for the end-of-stage
report (§4.1), not sent as a message of its own — the operator is paged only for the "stop and report"
rows, or for §3.1 once its own cap is spent.

### 3.1 Auto-retry on GitHub being unresponsive

This failure is never a code problem and never something re-running immediately fixes either — it
needs TIME to clear, and the only wrong move is either paging the operator on the first occurrence or
busy-retrying with no wait at all. `run-plan`'s own reason string says so directly: `"CI on <checks>
stayed unjudged after <n> re-dispatches or unanswered log reads -- the job kept crashing, or GitHub
kept failing to answer, and no code defect was reported. Re-run once GitHub is healthy, ..."` —
reasona is already telling you the remedy, verbatim.

It should not reach the operator on first sight. Instead:

1. Do **not** report yet, and do **not** immediately re-run.
2. Schedule a recheck in **15 minutes** (`ScheduleWakeup` if this chat session supports it; otherwise
   a backgrounded `sleep 900` poll) — never block this chat session synchronously for 15 minutes.
3. On wake, re-run the **exact same command** that was running — it resumes from the ledger (§3's own
   "re-running resumes" row), so nothing already done is repeated.
4. If the same block recurs, go back to step 2. If it clears, the run has resumed normally — record it
   for the end-of-stage report (§4.1) rather than a separate message.
5. **Cap it.** After **4 hours** (16 attempts at 15-minute intervals) of the identical block recurring,
   stop looping and **stop and report** — a GitHub outage that has not cleared in 4 hours is no longer "wait a little longer," and a silent infinite retry loop is worse than a
   late page.

A DIFFERENT block appearing on a later attempt (a real code MUST_FIX, an Open Decision, anything from
§3's other rows) ends the loop immediately and is triaged on its own terms — this loop exists only for
the GitHub pattern above recurring unchanged.

#### 3.1.1 An exhausted agent account — reasona waits on its own

reasona waits out an exhausted agent account, or a model at capacity, itself, for every dispatch and
every session warmup. It first prints `<agent:model:effort>: unavailable for now (<marker>) -- checking
again in 2 min` and re-checks once; a refusal still there prints `unavailable for now (<marker>) --
retry <n>/<max> in <m> min`, sleeps, and re-runs the same dispatch — by default every 20 minutes, 15
times (5 hours; `exhausted_retry_wait_s`
and `exhausted_retries` under `run_plan:`/`refine_plan:`/`ship_plan:` in `.reasona/reasona.yml`). The markers are
`out_of_credits`, `usage limit`, `rate limit`, `quota`, and each provider's own rejected-limit field.

1. While those lines are appearing, the run is **waiting, not stalled**. Do not stop, kill or re-run it —
   that throws the wait away. Record it for the end-of-stage report (§4.1).
2. `MODEL_UNAVAILABLE` naming one of those markers means reasona's own wait is spent: the limit did not
   clear in 5 hours. **Stop and report**; do not add a second retry loop on top.
3. `401`/`403` is a rejected credential, not an exhausted one. reasona never waits on it, and neither
   do you: **stop and report** at once.

### 3.2 Diagnose before you classify

A failure log shows the symptom, not the cause. Never pick a §3 row from the log alone. Before
deciding between "fix directly" and "stop and report", investigate:

1. **Open the unit's worktree** (`.worktrees/<plan>/pr-<N>`) and read `git log main..HEAD` and
   `git diff main --stat`. Check what the dev role actually changed — and what it said it would
   change but did not.
2. **Read the dev role's own summary** (`.reasona/log/dev/<plan>/pr-<N>/main-c0-dev-out_*.txt`).
   Its follow-up and limitations notes often name the missing step outright; check
   any fix it proposes against the repository rules in step 4 before applying it.
3. **Read the failing test's source**, not only its panic message. Establish what it actually
   compares. A guard whose message sounds like a design conflict is often a plain equality check.
4. **Check the repository's own rules** (its agent or contributor guide, the plan's Design notes for
   that unit) for the documented procedure. The fix is frequently already prescribed.
5. **Reproduce locally** with the narrowest command (one test file or one test, not the whole
   suite) before and after the fix.

Then classify:

- **Fix directly** when the investigation yields exactly one correct fix, it stays inside the plan's
  decided scope and contract, and it can be verified mechanically. Apply it in the unit's worktree,
  run the project's fast CI gate, commit with the cause in the body, and re-run the same reasona
  command. Record it for the end-of-stage report (§4.1) — no separate message.
- **Stop and report** when the fix would change a test's contract, a plan decision, the unit's scope,
  or the architecture, or when more than one fix remains plausible. Page the operator immediately (§4).

## 4. Reporting cadence

Report only when a run stops or needs the operator. No hourly progress update, and no message per PR,
issue, or ship.

- **Immediately** when a long-running command ends — success, failure, or `blocked` — in §4.1's form.
- **Immediately** when a "stop and report" row in §3 is hit (a new Open Decision, a plan-contract HOLD
  you may not accept, an unresolved root cause after §3.2), or once §3.1's cap is spent.
- **Immediately** when the run goes quiet: the process is alive but its console has not advanced for far
  longer than the phase in flight normally takes.
- Everything handled along the way — "fix directly" rows, §3.1's waits, §3.2 fixes, resumes — goes into
  §4.1's interventions section, not into a message of its own. Watching the run (restarting a monitor, a
  recheck that found it healthy) is not reported at all.
- **Watch without polling the chat**: a background monitor on the console that wakes this session only
  on those events — the process exiting, `blocked`, `failed`, a plan-contract HOLD, an Open Decision
  escalation, `MODEL_UNAVAILABLE`, or prolonged silence. Give its pipeline a `trap` (§2.1). Schedule a
  long fallback check (`ScheduleWakeup`, 3600 seconds) only so the watch survives a monitor that died.
- **Every report goes out on two channels**: the chat reply, and a mobile push through the
  `PushNotification` tool (load it with `ToolSearch` if deferred). Keep the push under 200 characters
  and lead with what the operator would act on. A result of "not sent — this terminal is active" is
  expected when the operator is watching the session. State that outcome honestly and do not retry.
- Stop watching after a "stop and report" page, or once the last stage the operator asked for has
  finished. A stage that ends cleanly and auto-advances under §0 keeps the watch running.
- A project whose operator wants another cadence records it in that project's memory, and that wins
  over this default.

### 4.1 End-of-stage result report — fixed form

The report sent when `refine-plan` or `run-plan` ends uses the form below, every time. A §3 "stop and
report" page is not this report; it stays short.

**Rules for both forms**

- Keep the section order. A section with nothing to report stays in place and says `none`.
- Write the report in the operator's language. Translate the section titles below; keep their order
  and meaning.
- Open with section 0, the conclusion, before any heading: one to three sentences on the outcome and
  on what the operator has to act on.
- Do not paste the `[summary]` blocks. Restate each line as a sentence, keep identifiers in
  backticks, and name the source of every figure and verdict: the `run.log` path with the block's
  timestamp, `summary.jsonl`, a commit sha, or a PR number.
- Separate measured facts from judgment. A verdict you reached by reading code (a false positive, a
  pre-existing dangling reference) states what you read; anything not checked is marked `estimated`
  or `unverified`.
- A list longer than about five entries gives the count, up to five representative entries, and the
  path holding the full list.
- Follow the operator's own writing rules, if they have any, and keep one register per report.
- The push under §4 carries only the conclusion, under 200 characters.
- A `ship-plan` that ran between the two stages gets one line in the `run-plan` report's section 1:
  its PR, merge commit, and unit count, and its issue when `pr: issue: true` opened one.

**Where the summary lives.** Every run appends its end-of-run summary to `run.log` under stamped
`[summary]` headers, and one JSON line to `summary.jsonl` beside it:
`run-plan` → `.reasona/log/dev/<plan>/`, `refine-plan` → `.reasona/log/plan/<plan>/`. A rerun's
blocks land below the earlier ones. When `run-plan` was resumed, read every invocation's blocks since
the plan's run started, merge them per unit, and say that you merged them.

#### A. run-plan end report

`run-plan` prints up to five `[summary]` blocks, in this order. Each one maps to a section below.

| `[summary]` block | Report section |
|---|---|
| `plan run: N shipped, …` with one line per unit, and `PR N rewrote the plan contract` | 1, 2 |
| `plan report`: `completeness`, `removed`, `scope`, `conflict`, `for human review`, `dangling doc references` | 2, 3 |
| `decisions: …` (only when a plan-history record exists) | 4 |
| the CI events line (only when a check went green without taking part, or a role re-ran or was skipped) | 5 |
| `post-merge CI` | 5 |

0. **Conclusion** — shipped count out of the total, whether any decision changed, whether the code
   implements the decisions as chosen, and any exception or pending decision.
1. **Run result**
   - shipped / failed / blocked / skipped counts, and the order units shipped in (`17 → 31 → 2 …`).
   - Every unit that did not ship: its cause after §3.2, and the next action (re-run, fix in reasona,
     operator decision).
   - Interventions during the run, with time: resumes, restarts, a kill and the units it left
     `blocked`, live config changes (`job`, limits).
2. **Plan contract changes**
   - Units that rewrote their own manifest entry (`PR N rewrote the plan contract`): the unit list and
     what changed (`files:` added or removed, other fields).
   - The plan document's line delta over the run, and whether any body or decision section changed.
   - `for human review`: the judgments an agent made alone; name any you would not have accepted.
3. **Plan report check**
   - `completeness`: each promised name not found, with its verdict — a false positive (an
     unchosen option, a name a later plan creates, a manifest key) or a real gap — and why.
   - `removed`: the count and representative names; flag any removal the plan did not intend.
   - `scope`: undeclared source or workflow files, by unit.
   - `conflict`: files two or more PRs touched without declaring them, with the PRs.
   - `dangling doc references`: the count, how many this plan created versus how many were already
     dangling, and representative entries.
4. **Decision check**
   - Baseline: `.reasona/log/plan-history/<plan>/authorized.md`; for a plan converged before plan
     history existed, the first refine-plan's `draft.orig.md`. Compare it with the shipped plan and with
     the current `main` copy.
   - Quote the `decisions:` line as printed, and link the `.drift.md` detail when it exists.
   - Table `Decision key | Choice | Changed | Implemented`. A changed choice is bold and names its approval
     (an operator decision commit, a chat instruction with its date).
   - State the changes by period: what refine-plan changed before ship (the plan history's
     `refine-plan-start` record, `make-plan-start` in a history recorded before the rename → shipped
     plan), and what changed during run-plan (shipped plan → current
     `main`). Say `none` for a period with none. The operator's first record after refine-plan delivers
     authorizes the delivered plan whole (its console line `authorizes the plan refine-plan delivered`, and
     `authorized_whole` in `index.jsonl`), so from then on `authorized.md` is the shipped plan, not the
     original.
   - Implemented compares the decision with the code: old names left in the tree and each PR's commits.
   - Exceptions: a decision detail the implementation or merge method did not keep (e.g. "separate
     commits" lost to a squash merge), with a recommendation for future plans.
5. **CI**
   - The CI events line, when printed, and what it means for trusting the greens.
   - `post-merge CI`: green count; each `FAILED` unit with its failing check; each `cancelled` unit
     with the superseding commit's result; anything `still running` or `no run found`.
6. **Follow-ups and pending operator decisions** — items needing the operator, each with options and
   your recommendation; follow-ups you will do or propose; otherwise `none`.

#### B. refine-plan convergence report

`refine-plan` prints one `[summary]` block: `outcome`, `total cycles`, `final-review verdict`,
`WARNING`, `per-reviewer final verdicts`, `PR count`, `diff vs draft`, the `decisions:` line,
`consolidation`, `PR execution order`, `advisory`, `Human decisions`, `Already decided`, the decisions
dev judged moot or asks to revisit, `Unaddressed NON_BLOCKING`, and — when it did not converge —
`remaining BLOCKING` with the resume command. Per-cycle verdicts come from the `run.log` lines above
the block.

0. **Conclusion** — outcome and cycle count, the final-audit verdict, whether any decision changed, and
   whether the pipeline stopped for the operator or auto-advanced to `ship-plan`.
1. **Progress**
   - Table `Stage | Verdict | BLOCKING | NON_BLOCKING | Notes` with one row per review cycle and
     final-audit pass. Notes holds a substantive fix sending final-audit back to review, a checkpoint,
     or a reduced reviewer set.
   - Every `WARNING` line and `per-reviewer final verdicts`.
2. **Structure changes**
   - PR count before and after, `diff vs draft`, and `consolidation`.
   - Units added, split, merged, or narrowed, each with the reviewer finding behind it.
   - `PR execution order` as waves.
3. **Decision check**
   - Quote the `decisions:` line, and link the `.drift.md` detail when it exists.
   - The same table and baseline as A.4, against plan history's `authorized.md`.
   - Whether each operator decision given in chat reached the plan text.
   - Decisions dev judged moot and decisions dev asks to revisit, with your view on each.
4. **Format check**
   - `compile-plan` / format gate verdict and unit count.
   - Advisories grouped by kind (shared-file serial span, multi-crate unit, edge over a shared doc
     alone), with counts and what each costs `run-plan`.
5. **Remaining NON_BLOCKING** — the count, the ones the operator should read before shipping with your
   verdict on each, and the ones the run itself closed.
6. **Pending operator decisions** — every open decision from `Human decisions`: background, an options table
   with each option's consequence, the default if unresolved, and your recommendation. A run that
   did not converge also gives `remaining BLOCKING` and the resume command. Otherwise `none`.

## 5. Subcommand quick reference

Full flag list: `reasona <subcommand> --help`. Below is only what changes routine behavior.

### Plan drafted in chat — write it in strict format, no `make-prd`
A plan drafted in chat is written straight into the strict format; it never goes through
`make-prd`. The chat already has the repository and the format spec, so a reformat pass would only
add a dispatch and a chance to alter agreed content that nothing checks (`make-prd` verifies format
and PR count, not wording).
1. **Read the format spec first:** `$PKG/reference/plan-format.md` (setup below). Claude Code links it
   as `~/.claude/rules/plan-format.md`; Codex's `AGENTS.md` names its path. Never write a machine's
   absolute path into this skill.
   Optionally, to meet `refine-plan`'s reviewers before they run, read their `review.md` and
   `final_review.md` from the first directory that has them: `<repo>/.reasona/prompts/<profile>/`,
   `~/.reasona/prompts/<profile>/`, then `$PKG/reference/prompts/<profile>/`. `<profile>` is the
   project's `plan-profile:` in `.reasona/reasona.yml` (default `default-plan`). Ignore their `$`
   placeholders and RESULT-block instructions — those address the reviewer, not the author.
2. **Write everything down.** Every decision agreed in chat goes into the plan file; what the file
   omits never reaches `refine-plan` or `run-plan`. Write it on the trunk checkout under the plans
   directory, not in a worktree. A fresh worktree carries only tracked files, so the gitignored
   `.reasona/` config is absent and `refine-plan` falls back to its default reviewers. A worktree also
   stays at the commit it was branched from, so the plan is checked against a stale tree.
3. **Validate:** `reasona compile-plan <plan> --workdir <repo>` until it prints `plan valid`. Fix
   parse/format errors in the file directly and re-run — it dispatches nothing.
4. **Review the advisories** — `refine-plan`'s required pre-launch step (below).

A skeleton not yet split into PRs goes straight to `refine-plan` instead, which owns decomposition.

**Per-machine setup (once per PC, and again if reasona moves):** `$PKG` is the installed
`reasona/plan` directory, located through the Python that runs the `reasona` command:
```sh
PKG=$("$(head -1 "$(command -v reasona)" | cut -c3-)" -I -c \
  'import reasona.plan, os; print(os.path.dirname(reasona.plan.__file__))')
ln -sfn "$PKG/reference/plan-format.md" ~/.claude/rules/plan-format.md
grep -qx '@rules/plan-format.md' ~/.claude/CLAUDE.md 2>/dev/null \
  || echo '@rules/plan-format.md' >> ~/.claude/CLAUDE.md
```
The link alone is not read: `~/.claude/CLAUDE.md` must import it. Codex's `AGENTS.md` has no import
line, so it carries a sentence naming `$PKG/reference/plan-format.md` instead; the full setup for both
agents is in the README's "Use it from a coding agent".

### `make-prd <source-prd> --out <dir>`
Only for an EXISTING free-form PRD written elsewhere (already split into PRs, any heading style):
rewrites it into the strict format. Preserves every PR faithfully — never decomposes or invents.
Not for a plan drafted in chat (above).
1. **Run it** (tmux, per the launch rule): `reasona make-prd <source> --out <plans-dir> --workdir <repo>`.
2. **Review the advisories** — `refine-plan`'s required pre-launch step (below). `make-prd` prints the
   `ADVISORY:` lines under each file it wrote.

### `compile-plan <plan_file> --workdir <repo>`
Parse + validate only — no dispatch — then the plan's `ADVISORY:` lines on stderr after `plan valid`.
It never checks `## Open decisions (human)`; only `run-plan` refuses a plan with an undecided entry.
The validation step for a chat-drafted plan and for a `make-prd` output, before `refine-plan`.

### `refine-plan <plan_file> --workdir <repo>`
Converges a DRAFT plan (dev <-> review <-> final-audit loop) until it's ready to ship (`ship-plan`).

**Before launching — required, whether or not `make-prd` ran:** run `compile-plan` and review every
`ADVISORY:` line with the user. They are the same list `refine-plan`'s consolidate and reviewers receive:
an edge whose ends share only non-source files, a unit spanning many crates, a moved document something
still points at. Show every one and let the user decide each. Apply only what they decide — to the source
and re-run `make-prd` when the plan came from it, otherwise to the plan file itself — and check again. With no
advisory, launch straight away. Each one settled here saves a `refine-plan` review cycle.

- `--restart` — clears `state.json`/`cycles.jsonl`/`draft.orig.md` and starts over. Only use this
  when the plan itself changed since the last attempt, or the recorded `draft_orig` is confirmed
  stale (e.g. left over from before §2's lock existed) — never as a routine retry.
- `--max-cycles N` — raise only if a run that IS converging keeps hitting the cap; a run that
  isn't converging needs a different fix, not more cycles.

### `run-plan <plan_file> --workdir <repo>`
Codes every PR unit through review -> scan -> ship, in dependency order, on an already-converged
plan.
- `--restart` — irreversibly discards every not-yet-shipped unit's open PR, worktree, branch, and
  ledger. Use only when the plan changed since the last run; a plain re-run already resumes from
  the ledger automatically.
- `--until-pr INDEX[,...]` — stop after specific units ship; everything else in this run is
  dropped entirely (not merely deferred).
- `--skip-pr INDEX[,...]` — leave these units and everything depending on them out of this run.
  Resolved before `--until-pr`, so `--until-pr 10 --skip-pr 13` runs PR 10's branch while PR 13's
  sibling branch waits.
- `--accept-plan-change` / `--reject-plan-change INDEX` — resolves a plan-contract HOLD. Accept on your
  own only under §3's "wording in line with code" row; a HOLD that changes scope, contract, or a decision
  is the operator's (§3's "changes scope/contract" row) — do not pick a side yourself.
- `--no-ship` — stops at the review/scan verdict, never opens a real PR. Use to preview.
- `reasona stop <plan_file> [--after-pr INDEX[,...] | --drain] [--reason ...]` — request a graceful
  stop at the next cycle/unit boundary; `--drain` lets every unit already started finish (ship
  included) and starts no other; `--clear` cancels a pending stop.

### `ship-plan <plan_file> --workdir <repo>`
Ships an already-converged plan document as ONE PR (no per-unit coding — that's `run-plan`'s job).
- `--restart` — drops the ship ledger and starts a fresh branch/PR (and issue, with `pr: issue:
  true`); also tears down and deletes the local ship worktree/branch unconditionally. Use only when
  the recorded PR no longer exists or was closed.
- `--no-merge` — stop at an open PR instead of squash-merging once it's mergeable.
