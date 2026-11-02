# Installation and configuration

Which files to touch when setting up reasona, and which are
auto-generated (don't hand-edit those — they get overwritten).

## 0. Prerequisites

| Item | Requirement | Check |
|---|---|---|
| Python | >= 3.12 | `python3 --version` |
| Agent CLI(s) | whichever tool each role's model resolves to (`claude`, `codex`, `agy`, `cursor`, `opencode`, `omp`, `ocr`), installed and authenticated | run that CLI directly once |
| `gh` CLI | needed by `run-plan` unless run with `--no-ship` | `gh auth status` |

```bash
uv pip install -e .        # or the published reasona
```

## 1. Execution model

`run-plan` dispatches each role directly, in-process
(`reasona/agent/dispatch.py`): build that tool's own argv, run it with
a wall-clock timeout, read back the file the prompt told it to write. No
server, no seed file, nothing torn down between dispatches -- each is
independent.

```
run-plan  |- per-unit worktree -> cycle-0
          |- review -> scan -> ship (-> merge tail)
```

### 1.1 Failure contract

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

## 2. Global config — `~/.reasona/`

```bash
mkdir -p ~/.reasona
cp    <reasona-repo>/reasona.yml.example ~/.reasona/reasona.yml
```
No prompts copy step -- `python-dev`, `rust-dev` and `go-dev` ship packaged with the
install. Put a `<profile>/<role>.md` here only to override the packaged
default globally.

### 2.1 `reasona.yml` — per-role models

```yaml
dev-models:
  dev: claude:sonnet:high
  review: claude:opus:high
  recheck: claude:sonnet:high
  bugbot: claude:opus:high
  compliance: claude:sonnet:high
  final_audit: claude:opus:high
  dev_escalation: claude:opus:high
```

Format is `agent[:model[:effort]]` (flag, env var, and this file all accept
it identically, via the shared parser `reasona/model_spec.py`). `agent`
is required and must be one of the providers
`reasona/agent/providers/registry.py` knows:
`claude`/`codex`/`agy`/`cursor`/`opencode`/`omp`/`ocr`; a value of `sonnet`
or `opus` alone is rejected — the model always goes in the second segment,
never the first. `model` and `effort` are optional and may be dropped from
the right; an empty middle segment asks for the tool's own default model
while still setting an effort. Worked forms:

| Spec | Parses to |
|---|---|
| `claude` | agent `claude`, tool's own default model and effort |
| `claude:sonnet` | agent `claude`, model `sonnet`, tool's own default effort |
| `claude:sonnet:medium` | agent `claude`, model `sonnet`, effort `medium` |
| `claude::medium` | agent `claude`, tool's own default model, effort `medium` |
| `claude:opus:high,ocr` | two specs — `claude:opus:high` and a bare `ocr` (its own default model/effort) |
| `ocr:claude-opus-4-6` | agent `ocr`, model `claude-opus-4-6`, no effort (see below) |

A comma separates a list of specs, but only `review` and `recheck` resolve
to more than one `ResolvedModel` — every other role (`dev`, `bugbot`,
`compliance`, `final_audit`, `dev_escalation`) rejects a raw value
containing a comma as a malformed spec, naming the role and the offending
string in the error.

**Per-tool effort mapping.** The `effort` segment is passed straight
through as whichever flag that tool's own provider module maps it to; two
tools have no effort parameter at all, and giving one a third segment is
rejected at parse time rather than silently dropped:

| Agent | Effort maps to | Notes |
|---|---|---|
| `claude` | `--effort <value>` | |
| `codex` | `-c model_reasoning_effort=<value>` | |
| `agy` | `--effort <value>` | |
| `opencode` | `--variant <value>` | |
| `omp` | `--thinking <value>` | |
| `cursor` | — | no effort parameter; `cursor::<anything>` is rejected |
| `ocr` | — | no effort parameter; `ocr:<model>:<anything>` is rejected |

The accepted **values** for a given flag (e.g. which strings `--effort`
takes) are that tool's own business and are not validated by this project
— check the tool's own documentation for its vocabulary, not this table.
Verified directly against a live binary in this environment: `ocr review
--help` lists `--model` and `--provider` but no effort/thinking/reasoning
flag, confirming the `ocr` row above.

Runs without this file, but not recommended — defaults if absent:

| Role | Default | Note |
|---|---|---|
| `dev` | `claude:sonnet:high` | |
| `review` | `claude:opus:high` | |
| `recheck` | `claude:sonnet:high` | its own default -- does not fall back to `review`'s resolved value |
| `compliance` | `claude:sonnet:high` | |
| `bugbot` | `claude:opus:high` | |
| `final_audit` | `claude:opus:high` | |
| `dev_escalation` | `claude:opus:high` | |

This project applies no turn budget on top of the effort segment (see the
per-tool table above). The one limit a dispatch runs under is the wall
clock -- for `run-plan` (this table's roles): a dev-shaped role gets 3600
seconds and every other role gets 900 seconds. `refine-plan`'s own roles
(`dev`/`review`/`final_audit`, the resolution keys `reasona/plan/model_config.py`
uses -- `dispatch_role()` itself is called with only two literal `role=`
strings, `"dev"` and `"plan_reviewer"`, the latter shared by `review` and
`final_audit` under different `label`s) use a single flat 1800-second
timeout for all of them instead (`reasona/plan/orchestrate.py`'s
`ROLE_TIMEOUT`) -- a timeout reports exit 124 either way.

### 2.1.1 Session reuse — per-tool table

A role's conversation persists across cycles instead of starting fresh each time: a warmup dispatch
runs once before a role's first cycle to mint a session (`reasona/agent/warmup.py`), and every
later cycle resumes that same session (`reasona/agent/dispatch.py`'s `resolve_session()`, and
each provider's own `build_command`).

| Tool | Warmed | Session id comes from | Resumed on a later cycle via | Liveness probe before that resume |
|---|---|---|---|---|
| `claude` | No — generated locally | `uuid.uuid4()`, generated by this project itself, no warmup dispatch | `--session-id <id>` on the role's first dispatch, `--resume <id>` after | Yes — `<config root>/projects/<encoded created_in>/<id>.jsonl` must exist |
| `muse` | No — generated locally | `uuid.uuid4()`, generated by this project itself, no warmup dispatch | `--session-id <id>` on every dispatch — the same flag creates and resumes | No — always "not known", resumes unchecked |
| `codex` | Yes | `thread_id` from the warmup dispatch's `{"type":"thread.started","thread_id":"..."}` line | `exec resume <id> ...` — a subcommand, not a flag | Yes — a search for `rollout-*-<id>.jsonl` under `<config root>/sessions` |
| `agy` | Yes | `conversation_id` from the warmup dispatch's `{"event":"init","conversation_id":"..."}` line (`--output-format stream-json`) | `--conversation <id>` | No — always "not known", resumes unchecked |
| `cursor` | Yes — a plain command, not a prompt dispatch | the entire stdout of `agent create-chat` | `--resume <id>` | No — always "not known", resumes unchecked |
| `opencode` | Yes | `session.id=ses_...` parsed out of the warmup dispatch's merged `--print-logs` stderr | `--session <id>` | No — always "not known", resumes unchecked |
| `omp` | Yes | the `id` field of the warmup dispatch's leading `{"type":"session",...}` event (`--mode json`) | `--resume <id>` | No — always "not known", resumes unchecked |
| `ocr` | No — no session concept | none — `ocr` re-diffs `origin/main..HEAD` fresh on every dispatch | none — a `session_id` handed to this provider raises `SessionNotSupportedError` | N/A — never resolves a session at all |

**The liveness probe** (`Provider.session_exists()`, called from `resolve_session()`'s reuse branch via
`agent.dispatch.probe_and_drop_session()`) is what tells a stored id apart from a tombstone once the tool
and model already match — a conversation whose file was removed by hand, whose config root moved, or
that the tool itself pruned, independently of anything this project did. It answers three ways
(`providers.base.SessionExistence`: `PRESENT`/`ABSENT`/`NOT_KNOWN`), never a bool — "the provider cannot
tell" and "it is gone" call for opposite responses, and only `ABSENT` ever changes anything:
`session_store.drop()` removes the stale entry and the resolution warms fresh, exactly as a missing entry
would. `PRESENT` and `NOT_KNOWN` both resume unchanged, so a provider with no probe of its own (every
session-supporting tool but `claude`/`codex`) keeps today's behavior exactly. Both an `ABSENT` and a
`NOT_KNOWN` answer are reported once, on the driver's own progress channel (`reasona/console.py`), naming
the entry file's path — the operator's remaining way to act on a conversation the probe still calls
present but that has gone useless in some way the probe cannot detect. A `NOT_KNOWN` line also names the
provider and the reason that provider itself gives (`Provider.session_gap()`, asked only after a
`NOT_KNOWN` answer): no probe for this tool, no `created_in` on a `claude` entry, a config root, project
directory or `codex` sessions tree that is not there, or one that could not be read or moved during the
probe.

**A pre-plan entry is dropped before the probe is even asked.** `claude`/`muse` (`Provider.warmup_required
= False`) write `created_in` unconditionally once a session is confirmed; an entry on that route with no
`created_in` at all can only have been written before this table's own PR 1
(docs/plans/09-session-liveness.md), so `resolve_session()` drops it and warms fresh without ever
consulting the liveness probe above -- the entry names a write the current contract cannot have produced,
not a question about whether a conversation is still there. A `codex`/`agy`/`cursor`/`opencode`/`omp`
entry with no `created_in` is unaffected: that route never writes the field at any age, so its absence
proves nothing and the entry resumes exactly as the table above says.

Three exemptions, called out explicitly because they are easy to mistake for bugs:

- **`claude`** (and `muse`) never goes through a warmup *dispatch* (`Provider.warmup_required =
  False`) — its session id is generated by this project itself, and the FIRST cycle's dispatch both
  creates it AND uses it (`--session-id`), so no throwaway warmup call is needed. `resolve_session()`
  writes no store entry for either of these two tools by itself: doing so immediately, before that
  first dispatch has actually used the id, left a tombstone behind whenever that dispatch then died —
  every later cycle resumed an id the tool had never seen. The dispatch that carries `new_session=True`
  now confirms the entry itself (`agent.dispatch.confirm_session()`), once it returns successfully; a
  dispatch that never returns, or returns having failed, confirms nothing, and the next cycle mints a
  fresh id and tries again.
- **`ocr`** has no session concept at all (`Provider.supports_session = False`). It is never warmed
  and never resumed; asking it to resume a session is a caller error
  (`providers.base.SessionNotSupportedError`), not a silent no-op.
- **`final_audit`** is always a fresh session, regardless of which tool it resolves to. This is a
  role-level exemption in `agent.dispatch.resolve_session()`, independent of the per-tool table
  above — an audit role never reads from or writes to the session store.

**Changing the model mid-plan.** A stored session is reused when its recorded **tool** matches the
one now resolving. Switching tools (`--review claude:...` after a `codex` run) always warms a fresh
session: the stored id names a conversation the new tool never created, and resuming it fails with
`No conversation found with session ID: ...`.

Changing only the **model** on the same tool is different, and depends on `Provider.session_model_swappable`:

| | model change on the same tool |
|---|---|
| `claude` (`session_model_swappable = True`) | resumes the same conversation; the stored entry is re-pointed at the new spec |
| every other provider (the default, `False`) | warms a fresh session, exactly as a tool change does |

This is what makes an escalation continuous: `dev_escalation` picks up the conversation `dev` already
built rather than re-deriving the PR from a blank turn. The flag is opt-in per provider because argv
carrying `--model` on a resume does not prove the tool honors it instead of replaying the model its
conversation was created with — that has been checked only for `claude`.

**Failure disposition.** A warmup failure is a hard abort — the same disposition as an unusable
worktree — once `agent.warmup.warm()`'s own retries are spent: a warmup killed at its 60-second
timeout is tried three times, 10 seconds apart, and an exhausted account is waited out. `reasona/pr_cycle.py`'s `warm_unit_sessions()` warms every role this unit
will dispatch that actually needs a warmup dispatch (see the exemptions above — `claude`/`ocr` never
enter this batch, `final_audit` is never in the target list at all), concurrently, before that unit's
cycle-0; the first target (in declaration order) whose warmup fails aborts the whole unit with
`status="blocked"` and a reason of the shape
`session warmup: warmup failed for role '<role>' index <index> (<agent>:<model>:<effort>): <reason>`
(`reasona/orchestrate.py`, around `_process_unit()`). An operator who sees a `blocked` unit before
any review ever ran should read that reason line first — it names the role and the exact
`agent:model:effort` spec that failed to warm, which is where to look. A provider at capacity is not
such a failure: the batch passes it on to the role's first dispatch (see *At capacity* in §1.1). A
warmup still timed out after its three tries is passed on the same way, with the console line
`warmup: <role> index <index> (<spec>) timed out -- left for its first dispatch`; that dispatch warms
the role again and blocks the unit with the reason above if it still times out.

`refine-plan`'s own `dispatch_role()` (`reasona/plan/orchestrate.py`, around line 328) resolves a
session per dispatch rather than through a separate pre-batch, and raises `AbortRun` on a warmup
failure with the shape `"{role}[{index}] warmup failed at {spec}: {detail}"` instead of a `blocked`
unit outcome — the same hard-abort, never-retried disposition, just a different message shape to
match what an operator running `refine-plan` actually sees.

**Where session ids live.** An entry records the session id, the tool, the resolved model, when it was
warmed and, for `claude`/`muse` only, `created_in` — the directory the dispatch that created the
conversation ran in (the dev half's own unit worktree, or the plan half's reviewer worktree for that
call). No other tool's entry carries `created_in`: a `warmup_required` provider's entry is saved right
after its warmup dispatch, which runs in the unit (or reviewer) worktree rather than under the store's
`<workdir>`, and the save path cannot recover that directory -- `warmup.WarmupOutcome` carries no cwd
field -- so the field is omitted rather than filled with the wrong path. No probe reads it for those
tools either. Each `(phase, role, index)` gets its own file:
`<workdir>/.reasona/log/<half>/<plan_name>/<stage_name>/sessions/<phase>-<role>-<index>.json`
(`<half>` is `dev` for `run-plan`, `plan` for `refine-plan`; `refine-plan` has no PR-unit sublevel, so
for it the path is one level shallower:
`<workdir>/.reasona/log/plan/<plan_name>/sessions/<phase>-<role>-<index>.json` --
`reasona/plan/orchestrate.py`'s `SESSION_STAGE = ""`; `reasona/session_store.py`). `<phase>`
is the same naming-scheme phase a dispatch's own run-log carries (`main`/`bugbot`/`compliance` for
`run-plan`; `main`/`final` for `refine-plan`) -- a `main`-phase review fix and the scan stage's
`bugbot`-phase fix on the same unit now warm two independent conversations rather than sharing one,
so resuming a `dev` session no longer mixes findings from unrelated phases into one conversation's
context. `compliance` names a scanner's own session (`compliance-compliance-1.json`), never a dev
fix's: the scan stage files its merged bugbot+compliance fix under `bugbot`. That is one extra warmup
dispatch per additional phase a unit's fixes touch, over what a single shared `dev` session used to
cost -- accepted, not a bug (`docs/ARCHITECTURE.md` §3.96).
`--restart` clears this directory (`session_store.clear()`) alongside the ledger, for every unit it
resets — a plain re-run WITHOUT `--restart` resumes conversations that still remember the OLD plan
revision, so restart when the plan document itself changed, not for an ordinary retry. It is no longer
the only way a stored entry disappears: the liveness probe above drops a single entry on its own,
without a restart, the moment it can show that entry's conversation is actually gone.

### 2.2 `prompts/<profile>/*.md` — role prompts

`python-dev` (the default), `rust-dev` and `go-dev` ship packaged; any
other name missing from all three layers means `resolve_prompt` returns
`None` and the cycle aborts. A profile of your own needs 5 files: `review.md`, `recheck.md`,
`bugbot.md`, `compliance.md`, `final_audit.md`.

```bash
reasona prompts --workdir <repo>                                # which profiles/roles resolve
reasona prompts --workdir <repo> --show review --profile rust-dev   # the prompt that role is given
```

A packaged prompt is a shared template filled per profile, so there is no
file to copy: redirect `--show` into `prompts/<profile>/<role>.md` to start
an override from the text in force.

Don't change a prompt's item notation without checking the parser — a
mismatch drops findings as a silent false PASS (`docs/ARCHITECTURE.md`
§3.8.2).

`refine-plan` and `make-prd` read their own profile, `default-plan` unless
`plan-profile:` (or `--profile`, `REASONA_PLAN_PROFILE`) names another.

## 3. Per-repo config (optional) — `<repo>/.reasona/`

Overrides the global layer **per file**.

| Path | Purpose |
|---|---|
| `<repo>/.reasona/reasona.yml` | model / profile / profile mapping |
| `<repo>/.reasona/prompts/<profile>/*.md` | repo-specific prompts (overrides the global layer, which overrides the packaged default) |
| `<repo>/.reasona/prompts/<profile>/fragments.yaml` | rules ADDED to a packaged prompt, which otherwise stays the packaged one: `review_rules`, `bugbot_rules`, `compliance_rules`, `final_audit_rules` |

### 3.1 Mixed-language repos — per-unit profiles

```yaml
# <repo>/.reasona/reasona.yml
dev-profile: rust-dev
dev-profile-map:
  "crates/**": rust
  "services/**/*.py": python
```

Resolved per PR unit from its `files:`; explicit `profile:` on a unit
wins. Files matching nothing are ignored. **A unit whose files match two
profiles is refused at compile time** — split it or set `profile:`.

## 4. Auto-generated — do not touch

| Path | Generated by | Nature |
|---|---|---|
| `<repo>/.reasona/acceptance-<stage>.json` | `compile-plan` | the manifest's `acceptance:` |
| `<repo>/.worktrees/<plan>/<stage>/` | `run-plan` | this PR unit's own git worktree (dev-0 through squash-merge/cleanup) |
| `<repo>/.reasona/log/dev/<plan>/<stage>/main-c0-dev-prompt_<model>.txt` | `run-plan` (unless `--skip-dev`) | the exact prompt text dispatched for this unit's cycle-0 |
| `<repo>/.reasona/log/dev/<plan>/<stage>/main-c0-dev-out_<model>.txt` | `run-plan` (unless `--skip-dev`) | this unit's cycle-0 answer, extracted from its log the same way every other dispatch's answer is |
| `<repo>/.reasona/log/dev/<plan>/<stage>/main-c0-dev-log_<model>.log` | `run-plan` (unless `--skip-dev`) | the raw process stream from that dispatch |
| `<repo>/.reasona/log/dev/<plan>/<stage>/ledger.json` | `run-plan` | this PR unit's dev-dispatched flag, review/scan progress, terminal outcome, and PR-url/issue-number hints (resume state) |
| `<repo>/.reasona/log/dev/<plan>/<stage>/<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-prompt_<model>.txt` | `run-plan` | the exact prompt text dispatched for this role — written for every provider, `ocr` included |
| `<repo>/.reasona/log/dev/<plan>/<stage>/<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-out_<model>.txt` | `run-plan` | raw per-role output — see README.md "Run-log naming" for the full grammar |
| `<repo>/.reasona/log/dev/<plan>/<stage>/<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-log_<model>.log` | `run-plan` | raw per-role process stream |
| `<repo>/.reasona/cycles.jsonl` | `run-plan` | instrumentation |
| `<repo>/.reasona/memory/*.md` | `run-plan` | generated from `cycles.jsonl` |

## 5. Priority chain

```
flag  >  env var  >  <repo>/.reasona/reasona.yml  >  ~/.reasona/reasona.yml  >  default
```

| Env var | Target |
|---|---|
| `REASONA_DEV_DEV_MODEL` | dev |
| `REASONA_DEV_REVIEW_MODEL` | review |
| `REASONA_DEV_RECHECK_MODEL` | recheck |
| `REASONA_DEV_BUGBOT_MODEL` | bugbot |
| `REASONA_DEV_COMPLIANCE_MODEL` | compliance |
| `REASONA_DEV_FINAL_AUDIT_MODEL` | final_audit |
| `REASONA_DEV_DEV_ESCALATION_MODEL` | dev_escalation |
| `REASONA_DEV_PROFILE` | prompt profile name |

Prompt files use only two layers (project, global), separate from this
chain.

## 6. Verifying the install

Run from the repo root.

```bash
reasona prompts --workdir <repo>     # 1. prompts visible? (aborts if not)
reasona compile-plan docs/plans/<plan>.md --workdir <repo>  # 2. plan parses and validates
```

## 7. Running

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
`gh_pr.py` (issue creation, structural title/body
validation and repair) then `gh_review.py` (CI/compliance/bugbot watching
with an auto-fix loop) -- ports of dev-ralf's `/gh-pr`/`/gh-review`, see
docs/ARCHITECTURE.md §3.12/§3.13. `--gh-review-max-wait SECONDS` (default
1200) bounds how long the gh-review watch loop can go with NO progress --
it is a stall budget, reset by any changed CI/compliance/bugbot signal or
a pushed fix, not a cumulative total, so a PR needing several genuinely
converging fix cycles is never charged for its own progress.

**A plan's own `acceptance:` criteria are the only build/test gate
anywhere in this pipeline** (docs/ARCHITECTURE.md §3.7.3) -- unlike
dev-ralf's unconditional `make ci`/`cargo test` step, reasona runs
nothing if the plan declares nothing. Every PR unit whose `files:` touch
source should declare an acceptance criterion running this repo's own
build/test command to get equivalent behavior.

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
applies the same pattern to the GitHub issue it creates); the ledger's
recorded PR url/issue number is consulted only as a fallback when that
live check finds nothing (e.g. the push succeeded but the process died
before the URL was read back). `sync_main()` uses no ledger at all -- git's
own merge is already idempotent, so re-running it is always safe on its
own.

Where to resume needs no manual override -- the checks above (ledger, then
GitHub) already answer it, ledger or not. `--until-pr <index>[,<index>...]`
answers a different question -- where THIS invocation should stop: every
unit outside the named unit(s)' own `depends_on` closure is dropped from
the run entirely. A plan whose units fork into independent branches needs
one index per branch; naming only part of a branch that shares a
`depends_on` path with a named unit is an error, not a guess.
`--skip-dev` manually overrides the ledger when cycle-0 was run by hand
(the worktree is still created either way). `--restart` develops every unit
that has not already shipped again from scratch: for each of those it closes
its open PR (deleting that branch), removes its worktree and local branch,
and clears its ledger and warmed sessions. A shipped unit is left whole, and
the run that follows still skips anything GitHub shows as merged. Use it
only when the plan document itself changed, not for a plain retry.

To parse and validate a plan without dispatching anything, `compile-plan`
(§6) still works standalone.

### 7.1 Authoring a plan (`refine-plan`) -- worktree, delivery, and the guard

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
`reasona.agent.worktree_guard` (§1.1's own dev-half description)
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

## 8. Measurement

```bash
reasona cycles-report --workdir <repo>
```

Per-role first/duplicate/unique attribution, budget exhaustion/termination
reasons, AC coverage, gate-vs-acceptance breakdown — the basis for which
review role to cut and whether AC-undeclared should become a rejection.
`--effective` adds an approximate file-re-touch metric, off by default
(measured ~base-rate noise).
