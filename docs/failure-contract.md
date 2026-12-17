# Execution model and failure contract

How a role is dispatched and what happens when a dispatch fails.

## Execution model

`run-plan` dispatches each role directly, in-process
(`reasona/agent/dispatch.py`): build that tool's own argv, run it with
a wall-clock timeout, read back the file the prompt told it to write. No
server, no seed file, nothing torn down between dispatches -- each is
independent.

```
run-plan  |- per-unit worktree -> cycle-0
          |- review -> scan -> ship (-> merge tail)
```

### Failure contract

A dispatch's outcome is judged by two layers together.
`reasona/agent/dispatch.py`'s `DispatchKind` classifies the raw log
alone — a missing/essentially-empty log, or an exhaustion/auth verdict
found in it (a provider-structured verdict or a literal text marker) —
and, by its own docstring, never sees a role's parsed RESULT block. A log that IS present and non-empty but whose RESULT block
is garbled or absent is instead the parse layer's own call --
`RoleStatus.INCONCLUSIVE` on the plan half (`reasona/plan/roles.py`),
and on the dev half (`finding_adapter.py`) `RoleStatus.ERROR` for a
malformed KV block or `RoleStatus.INCONCLUSIVE` for a review, scan or
audit answer with no block at all -- see the closing paragraph below for
exactly which. Both layers feed the SAME three-way
contract below — an operator watching a run should not read it as one
rule with exceptions:

- **Inconclusive** (`DispatchKind`: a missing or essentially-empty log,
  the first time on a role; or the parse layer: a present-but-unreadable
  RESULT block): retried on the SAME role and the SAME input, up to **3
  attempts total**, with a short pause (2 seconds) between attempts —
  never before the first, never after the last. Exhausting all 3 aborts
  the PR unit as INCONCLUSIVE, naming the last attempt's own failure.
- **Exhaustion or auth**, a hard blocker with two separate triggers. The
  run halts at once on either, quoting the evidence — it never enters the
  retry loop above, no matter how many attempts are left.
  - A **provider-structured verdict**: a field of the CLI's own events
    that reports the account exhausted or rejected. For `claude` it is
    `rate_limit_info.status=rejected`, read from a `rate_limit_event`
    (`allowed` and `allowed_warning` are not verdicts). For `codex` it is
    the phrase `out of credits` in the CLI's own error report: an `error`
    event's `message`, a `turn.failed` event's `error.message`, or an
    `error` item's `message`, quoted as `message=...`, `error.message=...`
    or `item.message=...`. A role's own words that quote the phrase are not
    read. The run quotes the field and its value in that form. It is read
    before the text scan. A rejected credential has a typed verdict too,
    for `claude` alone: the last `result` event with `is_error` and
    `api_error_status: 401`, quoted as `api_error_status=401`. The CLI
    words a revoked token `API Error: 401`, which the text marker below
    does not read.
  - A **literal text marker** (`out_of_credits`, "usage limit",
    "rate limit", "quota", or an HTTP 401/403 in real auth context) found
    in the provider's diagnostic view of the log. The run quotes the
    tool's own matched text.
- **At capacity**: the provider could not serve the model, read from the
  CLI's own events -- `codex`'s `model is at capacity` in the error fields
  above, `claude`'s last `result` event with `is_error` and
  `api_error_status: 529`. No other provider has a measured report, so none
  is read for them. The dispatch is re-run after 5 minutes, up to 6 times.
  If the provider still has no capacity, what happens depends on who else
  was dispatched: a reviewer or a bugbot that ran beside another of its
  kind in one review, recheck or scan cycle is left out when at least one
  of them answered, and the cycle is judged on those; a role nobody stands
  in for (dev, the final audit, compliance, a lone reviewer or bugbot, and
  every reviewer or every bugbot at once) is the hard blocker above. Every
  role left out is one console line, a row in the unit's ledger, and a line
  of the closing report under `roles skipped at capacity`
  (`docs/ARCHITECTURE.md` §3.301, §3.307). `refine-plan`
  does the same for the reviewers of one review cycle, and reports each as
  `left out at capacity:` beside its `reduced reviewer set` mark (§3.305).
  The warmup batch ahead of a unit's cycle-0 does not wait on capacity and
  blocks on none: the role's first dispatch warms it again, and the wait
  and the outcome above belong to that dispatch (§3.306).
- **A second consecutive missing-or-essentially-empty log on the same
  role**: the same hard-blocker classification as the exhaustion/auth
  case above, and it also skips the retry loop. This streak counts log BYTES only
  (`<= 100` bytes after stripping counts as empty) — `DispatchKind` never
  reads a role's parsed output at all, so a longer log resets the streak
  even when its RESULT block is garbled or missing. The first
  missing/empty dispatch on a role is ordinary Inconclusive; a second one
  in a row on that same role reads as a dead model or credential, not as
  one more retryable attempt. One exception: when the dispatch resumed a
  conversation `run-plan` resolved from its session store, the
  post-failure probe (`agent_dispatch.probe_and_drop_session()`) is asked
  first, and an `ABSENT` answer classifies the dispatch as
  `RoleStatus.SESSION_LOST` -- one bounded fresh-session retry per role
  per stage -- instead of a model-unavailable abort. A structured verdict
  or a marker match (either trigger above) is never second-guessed this
  way.

**The model is never swapped on any of the three** — every attempt, and
the eventual abort message, name the identical `agent:model:effort` spec
the run started with. `reasona/plan/orchestrate.py`'s `dispatch_role()`
retries Inconclusive within one dispatch: its own loop runs
`refine_plan: inconclusive_attempts` attempts total (3 by default), with the
literal 2-second `time.sleep` between them, and it is what names the last
attempt's own failure in the abort message. `reasona/pr_cycle.py`
(via `cycle_gate.py`) carries a DIFFERENT retry shape in code — an
Inconclusive budget checked before it increments, so it spends up to 4
dispatched cycles, not 3, before aborting with a generic "verification
never ran" reason. What actually PRODUCES that `RoleStatus.INCONCLUSIVE`
on the dev half is never a parser's return value — no parse result on the
live dispatch path yields it: `parse_text_contract`/`parse_kv_contract`
(`finding_adapter.py`) only ever return `COMPLETE` or `ERROR`, and
`parse_ocr_result()`, the sole parser that CAN return `INCONCLUSIVE`, is
never reached by a live dispatch (see `docs/ARCHITECTURE.md` §3.38's
"Parsing is not one of those special cases"). The dev half has two live routes to
`INCONCLUSIVE`. The first bypasses parsing entirely: `reasona/agent/worktree_guard.py`
(step-scoped since PR 10, merged) brackets a whole review/recheck/scan
batch or the single-role `final_audit` step, and on a trip
`_mark_guard_tripped()` OVERWRITES every role result the step produced
with a bare `RoleStatus.INCONCLUSIVE` — discarding whatever each role
actually parsed — because a worktree one read-only role mutated cannot be
trusted for ANY role that ran inside it. That flows into
`cycle_gate.evaluate()` exactly like an ordinary Inconclusive, spending
the SAME shared budget, and the eventual abort names the guard's own
`detail` on top of the generic reason (`pr_cycle._with_guard_detail()`).
The second route reads what the parser saw without changing what it
returns: `parse_text_contract()` marks an answer with no section heading
and no `VERDICT` line (`ReviewResult.missing_block`), and
`pr_cycle._hold_missing_block()` turns that into `RoleStatus.INCONCLUSIVE`
for the dispatches a gate reads a verdict from -- review, recheck, bugbot,
compliance and the final audit. A turn cut short by a provider error or a
timeout leaves such an answer, and it used to pass as a review with
nothing to fix (`docs/ARCHITECTURE.md` §3.299). Its abort names that
cause instead of the generic reason. Before either parser runs, a turn the
CLI itself reports as failed (`Provider.failed_turn()`: `codex`'s
`turn.failed`, `claude`'s error `result`) hands over no answer at all,
whatever text it left, for every role including dev (§3.302). And a
`claude` dispatch that ended more than one turn answers with its last
turn's text only when that reads as an answer -- a review's block, or
dev's `fixed:` lines; otherwise with the most recent turn's that does
(§3.303).

A role's own dispatch/parse outcome, independent of any guard trip, still
splits three ways:

- An **exhaustion/auth verdict** (either trigger above) never even
  reaches the missing-artifact check below it -- `pr_cycle.run_role()`
  raises `ModelUnavailableAbort` as soon as `classify_dispatch()` reports
  it, before checking whether the role wrote an output artifact at all.
- A **missing artifact** (the role's process died, or wrote nothing)
  reads as `RoleStatus.ERROR`, and `cycle_gate.evaluate()` aborts the PR
  unit on that FIRST occurrence ("role/model unavailable -- hard blocker,
  never swap") -- unless a guard trip already overwrote it as described
  above, or unless the dispatch had resolved its session from the store
  and a post-failure probe (`agent_dispatch.probe_and_drop_session()`)
  confirms that stored conversation is gone: that reads as
  `RoleStatus.SESSION_LOST` instead, and `cycle_gate.evaluate()` grants one
  bounded retry per role per stage (a fresh session), aborting only on a
  SECOND loss for the same role (docs/plans/09-session-liveness.md PR 3).
- An **unreadable RESULT block** is the surprising one: `parse_text_contract`
  -- the default parser whenever the output carries no KV marker at all --
  has no failure path of its own and always returns `RoleStatus.COMPLETE`,
  so a garbled non-KV response parses as zero findings and GATES PASS, not
  a failure. Only under the KV contract, and only when neither a
  `BLOCKING_JSON=` nor a `NON_BLOCKING_JSON=` line is present at all, does
  an unreadable block become `RoleStatus.ERROR` -- a KV-marked block whose
  JSON payload is itself malformed still parses as COMPLETE with zero
  findings, the same silent pass.
