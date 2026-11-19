---
plan: session-reuse
index_family: arabic
pr_units:
  - index: 1
    title: "Add per-tool session flags to the providers"
    type: feat
    depends_on: []
    files:
      - reasona/agent/providers/base.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/codex.py
      - reasona/agent/providers/agy.py
      - reasona/agent/providers/cursor.py
      - reasona/agent/providers/opencode.py
      - reasona/agent/providers/omp.py
      - tests/agent/test_providers.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/agent/test_providers.py -q"
        expect: exit0
  - index: 2
    title: "Add the warmup dispatch and session-id extraction"
    type: feat
    depends_on: [1]
    files:
      - reasona/agent/warmup.py
      - tests/agent/test_warmup.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/agent/test_warmup.py -q"
        expect: exit0
  - index: 3
    title: "Persist a session id per unit, role and reviewer index"
    type: feat
    depends_on: []
    files:
      - reasona/session_store.py
      - tests/test_session_store.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/test_session_store.py -q"
        expect: exit0
  - index: 4
    title: "Thread the session through the role dispatcher"
    type: refactor
    depends_on: [1, 2, 3]
    files:
      - reasona/agent/dispatch.py
      - tests/agent/test_dispatch.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/agent/test_dispatch.py -q"
        expect: exit0
  - index: 5
    title: "Warm and resume every role in the dev half"
    type: feat
    depends_on: [4]
    files:
      - reasona/pr_cycle.py
      - reasona/orchestrate.py
      - tests/test_pr_cycle.py
      - tests/test_multi_reviewer.py
      - tests/test_orchestrate.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run pytest tests/test_pr_cycle.py tests/test_multi_reviewer.py tests/test_orchestrate.py -q"
        expect: exit0
  - index: 6
    title: "Warm and resume every role in the plan half"
    type: feat
    depends_on: [4]
    files:
      - reasona/plan/orchestrate.py
      - reasona/plan/state.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-6-1
        cmd: "uv run pytest tests/plan -q"
        expect: exit0
  - index: 7
    title: "Document session reuse and its per-tool exemptions"
    type: docs
    depends_on: [5, 6]
    files:
      - README.md
      - docs/INSTALL.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-7-1
        cmd: "uv run pytest tests/ -q"
        expect: exit0
---

# Session reuse restored, per the port sources

## Background -- why this plan holds

Both port sources warm one CLI session per role before cycle 0 and then resume it on every later
cycle. This project does neither: every dispatch is a fresh process with no conversation behind it.
That was plan 01's `session-reuse`, answered (i) -- "leave it out of this scope and keep single-shot".
That answer is now superseded in favour of its own option (iii), and this plan is the implementation.

**This plan is numbered `01-2` because it supplements plan 01 rather than standing beside it.** It
exists to answer one entry plan 01 left open, on the code plan 01 delivered; its sibling `01-1`
carries the other two revised answers and the parsing work.

Plan 01 is the native-agent-provider migration `docs/ARCHITECTURE.md` §3.37 records. The record of
the change lives in `docs/plans/01-1-model-spec-parser.md` (§*Plan 01's decisions*) and here.

### What the sources actually do

`dev-ralf`'s `reference/dispatch.md` splits it into a warmup stage and a per-cycle invocation, and
`plan-ralf`'s uses the same shape for the tools it runs. The session id's origin differs per tool, and
that is the part that cannot be generalized away.

| Tool | Session id | Warmup |
|---|---|---|
| `claude` | pre-generated locally (`uuidgen`) | **none** -- the session is created on cycle 0 by passing `--session-id`, then `--resume` on cycle 1+, and the two are never mixed |
| `codex` | `thread_id` from `{"type":"thread.started","thread_id":"…"}` on stdout | one `codex exec … --json` dispatch |
| `cursor` | `agent create-chat` output | a single command, not a prompt dispatch |
| `agy` | `conversation_id` from `{"event":"init","conversation_id":"…"}` | one `agy -p … --output-format stream-json` dispatch |
| `opencode` | `session.id=ses_…` from the `--print-logs` stderr | one `opencode run … --print-logs --log-level INFO` dispatch; **never** `--session` at warmup -- ids are server-assigned and a pre-generated one fails `Error: Session not found` |
| `omp` | `id` from the leading `{"type":"session",…}` event | one `omp -p --mode json` dispatch |
| `ocr` | **none** | **none** -- it re-diffs `origin/main..HEAD` fresh every cycle and has no conversation to resume |

The stage's own rules, from the same section: warmup runs in the unit's worktree with a 120s timeout;
each external reviewer is warmed independently and concurrently; `final_audit` gets **no** warmup
because it is always a fresh session; and **any warmup failure aborts the worker**. Per-cycle
invocation then carries `--resume`/`--conversation`/`--session`/`exec resume` per the table in
*Cycle invocation*, and multiple reviewers each get "its own session id and tmpfile namespace".

### What this does and does not change here

**It does not change `role_preamble`.** The obvious worry is that the invariant block opens with
`ONE-SHOT. This session cannot be woken again.` and that resuming a session makes it false. It does
not: `dev-ralf`'s own COMMON block carries that exact clause **while** resuming sessions across
cycles. The clause bounds one dispatch -- work left unfinished in this turn gets no second turn in
this turn -- not the conversation behind it. The wording stays as ported.

**It does not change the prompt-assembly convention.** `dev-ralf` resumes the session *and* still
sends the full fix-cycle prompt with the findings quoted verbatim. So the file-handoff rule -- a
role's real output is the file its prompt names -- is untouched, and so is the rule that a fix prompt
carries `contract`/`scenario`/`fix` unedited. Plan 01's concern that reuse "would mean changing the
prompt assembly convention itself" turns out not to bind: the session is additive context, not a
replacement for the prompt.

**What it buys is the thing Appendix A.1.1 recorded as lost.** That section measured the cost of
batch dispatch on the plan half specifically: `plan-ralf`'s confirm+regression mode depends on a
reviewer remembering its own prior findings, and a fresh final review timed out where the same review
**resumed** returned PASS in 213s. The compensation was to restate prior findings as prompt text,
which works but pays the tokens every cycle. With sessions back, the reviewer has its own history and
the restatement becomes redundant rather than load-bearing.

**`ocr` stays stateless, and that is not a gap.** It takes no prompt and no session in the sources
either; it diffs the repository itself on every dispatch. `cursor` is the other special case -- its id
comes from a plain `agent create-chat` rather than from parsing a warmup dispatch's output.

### What this plan does not adopt

- `internal` is not given a session. It does not exist as a provider here and cannot
  (`docs/plans/01-1-model-spec-parser.md` PR 1 rejects the name), so the sources' `internal` row has
  nothing to map onto.
- Warmup is not made optional per role beyond the sources' own exemptions (`claude`, `ocr`, and
  `final_audit`). A configuration surface for "skip warmup here" would be a setting whose only use is
  working around a warmup that fails, and a failing warmup is an abort by design.
- Session reuse across *units* is not introduced. A session belongs to one PR unit's worktree, as it
  does in the sources; a resumed run reuses the id for the same unit, never across units.
- The dev half's sequential reviewer dispatch is still not made concurrent. The sources warm
  reviewers concurrently, and this plan does warm them concurrently, but the review dispatch itself
  keeps the order plan 01 PR 5 deliberately left alone.

### Execution order

PR 1 and PR 3 are independent roots -- the argv surface and the store. PR 2 needs PR 1's warmup argv.
PR 4 is the join that puts a session id into a dispatch. PR 5 and PR 6 then convert the two halves
independently, and PR 7 documents the result.

## PR 1: Add per-tool session flags to the providers

**Items**:
- [ ] Extend the provider interface with a session parameter and a declaration of how each tool takes
      one. A provider that has no session concept declares that, rather than the caller having to know
      which ones those are.
- [ ] `claude`: `--session-id <sid>` when the session is being created, `--resume <sid>` when it is
      being continued. The two must never both appear -- the sources call that out explicitly, and it
      is the one tool whose id this project generates itself.
- [ ] `codex`: `codex exec resume … <sid> "<prompt>"` for a continuation, keeping the existing
      `codex exec …` shape for a first dispatch. The subcommand changes, not just a flag.
- [ ] `agy`: `--conversation <sid>`. `cursor`: `--resume <sid>`. `opencode`: `--session <sid>`.
      `omp`: `--resume <sid>`.
- [ ] `ocr`: declares no session support and ignores the parameter, the same way it already ignores
      the effort segment. Passing one is a caller error, not a silently dropped argument.
- [ ] Keep every existing flag exactly as it is. This unit adds arguments to an argv; it changes no
      model, effort, approval-bypass, or output-format flag.
- [ ] Add the warmup argv for each tool that needs one, as a separate builder from the cycle argv.
      The two differ by more than a flag -- warmup uses a trivial prompt, `codex` warmup must not use
      `-o`, and `opencode` warmup must not receive `--session`.

**Design / cross-PR notes**: the session shape is per-tool data, which is why it belongs in the
providers rather than in the dispatcher. Four tools take a flag with three different names, one takes
a different subcommand, one is created by a separate command, and one takes nothing; a dispatcher
holding that table would be the same second-authority problem `docs/plans/01-1-model-spec-parser.md`
PR 1 exists to avoid.

`opencode`'s warmup restriction is a recorded upstream behaviour, not a preference: ids are
server-assigned, and passing a pre-generated one returns `Error: Session not found`. It joins the
existing `--format json` prohibition on the same provider as a second thing that provider must not be
handed.

**Tests (positive + negative)**: each provider's cycle argv carrying the session in the right form
for a continuation -- `--resume`, `--conversation`, `--session`, and `codex exec resume` respectively;
`claude` emitting `--session-id` on creation and `--resume` on continuation; each provider's warmup
argv built from its own shape; `ocr` declaring no session support. On the negative path: `claude`
never emitting both `--session-id` and `--resume` in one argv; `opencode`'s warmup argv containing
neither `--session` nor `--format json`; `codex`'s warmup argv containing no `-o`; a session passed to
`ocr` rejected rather than dropped; every non-session flag byte-identical to what the provider built
before this unit.

**Rollback**: additive on seven provider modules and their shared base, with no caller passing a
session yet, so reverting is one commit and every argv returns to its current shape.

## PR 2: Add the warmup dispatch and session-id extraction

**Items**:
- [ ] Create `reasona/agent/warmup.py`. It warms one role's session and returns the id, or the
      reason it could not.
- [ ] Use a 120s timeout, the sources' own warmup budget, independent of the role dispatch timeouts.
- [ ] Extract the id with the per-tool rule: `codex` from `thread_id` in the JSONL, `agy` from
      `conversation_id` in the stream-json, `opencode` from `session.id=ses_…` in the merged stderr,
      `omp` from the leading `{"type":"session",…}` event.
- [ ] Generate the id locally for `claude` instead of warming it, and obtain it from
      `agent create-chat` for `cursor`. Neither goes through a prompt dispatch.
- [ ] Return no session for `ocr` without attempting anything, and treat a request to warm it as a
      caller error rather than a no-op.
- [ ] Report a warmup failure as a distinct outcome carrying the tool, the resolved
      `agent:model:effort`, and the raw tail. The disposition is the caller's -- PR 5 and PR 6 abort
      on it, which is the sources' rule, but this module does not decide that.
- [ ] Do not retry a warmup. `docs/plans/01-1-model-spec-parser.md` gives a retry only to an
      `INCONCLUSIVE` role dispatch; a warmup that cannot produce an id is a setup failure, and the
      sources abort on it directly.

**Design / cross-PR notes**: extraction is parsing, so it is a pure function per tool, testable
against a captured sample without the CLI present -- the same boundary the providers keep for
`extract_result`. The dispatch itself reuses `runner.py` unchanged; nothing about warmup needs a
second process runner.

Keeping warmup out of `dispatch.py` matters for the failure taxonomy. A warmup failure is not one of
the three kinds `docs/plans/01-1-model-spec-parser.md` PR 4 classifies -- it is not an inconclusive
report, not an exhausted model, and not a missing RESULT block -- and folding it into that
classification would make one of those three mean two things.

**Tests (positive + negative)**: each tool's id extracted from a captured real warmup output;
`claude` returning a locally generated id with no process started; `cursor` returning the
`create-chat` id; the 120s timeout applied rather than a role timeout. On the negative path: warmup
output with no id reported as a failure carrying the raw tail, not an empty string; a truncated or
malformed warmup output reported the same way; asking to warm `ocr` rejected; no retry attempted on
any failure path; a warmup timeout reported as a failure with the timeout named.

**Rollback**: one new module and its tests, no callers. Reverting is one commit.

## PR 3: Persist a session id per unit, role and reviewer index

**Items**:
- [ ] Create `reasona/session_store.py`, keyed by plan, unit, role, and reviewer index. The
      sources give each of several reviewers "its own session id and tmpfile namespace", so the index
      is part of the key and not an afterthought.
- [ ] Anchor the store under the target repository, alongside the existing run state, so it survives
      a driver restart the same way the ledger does. Nothing about it may be anchored to the
      installed package's own location.
- [ ] Make a resumed run reuse an existing id for the same key rather than warming a second session.
      A re-run of the same command is this project's resume mechanism, and warming again would leave
      the first conversation orphaned.
- [ ] Provide an explicit clear, used by the same paths that already clear a unit's state, so
      `--restart` does not resume into a stale conversation.
- [ ] Store nothing but the id and enough provenance to read the file by hand -- the tool, the
      resolved model, and when it was warmed. Not the prompt, not the output.
- [ ] Treat an unreadable or corrupt store as absent rather than fatal, and warm fresh. A lost
      session costs a warmup; a crash costs the run.

**Design / cross-PR notes**: this is a separate module rather than more fields on the ledger because
the two have different lifetimes and different owners. The ledger is per-unit progress the scheduler
writes at terminal transitions; a session id is written once at warmup, read on every cycle, and
belongs to a role rather than to the unit's progress. The plan half has its own `state.py` and no
ledger at all, and both halves need this, which settles it.

`--restart` clearing the store is the case worth stating: without it, a restarted run would resume
conversations that remember a plan revision the restart exists to discard.

**Tests (positive + negative)**: an id written and read back for the same key; two reviewer indices on
one role keeping separate ids; two roles on one unit keeping separate ids; two units keeping separate
ids; the store path resolved under the target repository regardless of the process's working
directory; a clear removing exactly one unit's entries. On the negative path: a missing store read as
absent rather than raising; a corrupt store read as absent; a read for an unknown key returning
nothing rather than a default; no prompt or role output present anywhere in the file.

**Rollback**: one new module and its tests, no callers. Reverting is one commit.

## PR 4: Thread the session through the role dispatcher

**Items**:
- [ ] Give `run_role()` the session id and whether this dispatch creates or continues the session,
      and pass both to the provider. The dispatcher does not decide either -- it is told.
- [ ] Resolve the id through PR 3's store, warming through PR 2 when the store has none for this key.
      One place decides warm-or-reuse, so neither half can drift on it.
- [ ] Skip warmup for the tools and roles the sources exempt: `claude` (a locally generated id),
      `ocr` (no session), and `final_audit` (always a fresh session, so it never reads or writes the
      store).
- [ ] Mark a `claude` dispatch as creating on the unit's first dispatch of that role and continuing
      afterwards, so `--session-id` and `--resume` are never both emitted.
- [ ] Surface a warmup failure to the caller unchanged, without classifying it as one of the three
      dispatch outcomes `docs/plans/01-1-model-spec-parser.md` PR 4 defines.
- [ ] Leave the model-unavailability classification, the retry policy, and the wall-clock timeouts
      exactly as that plan leaves them. This unit adds a session to a dispatch; it changes no
      failure handling.

**Design / cross-PR notes**: the create-or-continue decision is the one piece of state a session
needs and the reason it is threaded rather than derived. A dispatcher cannot infer it -- "is this the
first dispatch of this role for this unit" is a question only the run's own state answers, and after
a resume the answer is no even though the process just started.

This unit is where `docs/plans/01-1-model-spec-parser.md` and this plan meet. That plan's PR 4 gave the
dispatcher a failure classification; this one gives it a session. They touch the same module and the
same tests, so this plan is authored to land after it.

**Tests (positive + negative)**: a first dispatch of a role warming once and storing the id; a later
dispatch of the same role reusing it with no warmup; a second reviewer index warming its own; a
`claude` role generating an id with no warmup dispatch and creating on the first cycle then continuing;
`ocr` dispatching with no session and no store access; `final_audit` never reading or writing the
store. On the negative path: a warmup failure surfaced as itself and not as an inconclusive dispatch;
`--session-id` and `--resume` never in one argv; a dispatch after a driver restart reusing the stored
id rather than warming again; the model string, effort, and wall-clock timeout identical to what they
were before this unit.

**Rollback**: one module and its tests. Reverting drops the session from every dispatch and returns
the dispatcher to single-shot; the store and warmup modules remain, unused.

## PR 5: Warm and resume every role in the dev half

**Items**:
- [ ] Warm each external role's session once per unit before cycle 0, in that unit's worktree, and
      warm the reviewers concurrently. Sequential warmups of N reviewers would serialize N times 120s
      of setup for no reason, and the sources warm them concurrently.
- [ ] Abort the unit on any warmup failure, naming the role and the resolved
      `agent:model:effort`. This is the sources' rule and it is deliberate: a role that cannot start
      a conversation cannot be trusted to have reviewed anything.
- [ ] Resume the session on every later dispatch of that role -- review cycles, scan cycles, recheck
      cycles, and dev fix cycles alike.
- [ ] Warm and key each **recheck** reviewer by index too, not just each review reviewer.
      `dev-ralf` 0.24.1 makes `--recheck` a list beside `--review` (`executors.rechecks[]`), and
      `dispatch.md` says `$rechecks[]` is "the same" as `$reviewers[]` -- which includes "each gets
      its own session id and tmpfile namespace".
- [ ] Give `final_audit` a fresh session every time and never warm it, which is what makes it an
      independent last look rather than a continuation of the reviewer that already passed the unit.
- [ ] Keep `ocr` exactly as it is: no warmup, no session, re-diffed every cycle.
- [ ] Clear the unit's session entries when the unit's own state is cleared, so a `--restart` does
      not resume into a conversation about a superseded plan revision.
- [ ] Record the session id in the cycle log next to the resolved model. Two dispatches of one role
      that shared a conversation and two that did not are different evidence, and a reader of
      `cycles.jsonl` has no way to tell them apart today.

**Design / cross-PR notes**: warming per unit rather than per run follows from the worktree. A session
warmed in one unit's worktree has that unit's tree as its context, and reusing it for another unit
would hand a role the wrong diff as background -- which is exactly the class of confusion the
per-unit worktree exists to prevent.

The reviewer fan-out this unit warms is the one
`docs/plans/01-1-model-spec-parser.md` PR 5 settles: `review_all` and `recheck_all`, with `ocr` as an
ordinary element. Each element gets its own session key by index, so a two-reviewer configuration
warms two sessions and resumes each with its own history.

**Tests (positive + negative)**: one warmup per external role per unit and none on later cycles; two
reviewers warming concurrently and resuming their own sessions; a dev fix cycle resuming the dev
role's session; `final_audit` dispatching with no session; `ocr` dispatching with no session;
`cycles.jsonl` carrying the session id per role; a unit's entries cleared with its state. On the
negative path: a warmup failure aborting the unit with the role and resolved spec in the reason and no
review dispatched; a second unit never reusing the first unit's session; a `--restart` warming fresh
rather than resuming; `final_audit` never appearing in the store.

**Rollback**: two modules and their tests. Reverting returns the dev half to single-shot dispatches
while leaving the plan half converted, which is a legal intermediate state -- the two halves share no
session state.

## PR 6: Warm and resume every role in the plan half

**Items**:
- [ ] Warm the `dev` and `review` roles' sessions once per run before the first cycle, and warm
      several reviewers concurrently. This half has no PR units, so the scope of a session is the run.
- [ ] Abort the run on any warmup failure, naming the role and the resolved spec, matching the dev
      half's disposition.
- [ ] Resume each role's session on every later cycle.
- [ ] Give `final_audit` a fresh session and no warmup. This half's `final_audit` is the holistic
      whole-plan reviewer, and its independence from the incremental reviewers is the reason it
      exists.
- [ ] Persist the ids through PR 3's store, keyed by run and role and reviewer index, and clear them
      on `--restart` alongside `state.json`, `cycles.jsonl`, and `draft.orig.md`.
- [ ] Keep the confirm+regression prompt text as it is. Restating a reviewer's prior findings in the
      prompt becomes redundant once the session carries them, but removing it is a separate change
      with its own risk, and a redundant restatement is correct where a missing one is not.
- [ ] Keep the per-reviewer worktree isolation that concurrent review already uses. A session and a
      worktree are independent; warming in the reviewer's own worktree is what makes the conversation
      see the right tree.

**Design / cross-PR notes**: this is the half Appendix A.1.1 measured the loss on -- a fresh final
review timed out where the same review resumed returned PASS in 213s -- so it is the half where reuse
was always going to pay most. The prompt-side compensation stays for now precisely because it worked;
this unit adds the session without removing the belt.

Session scope differs from the dev half by construction, not by choice. There are no PR units here, so
there is no per-unit worktree to anchor a session to, and the run is the natural boundary.

**Tests (positive + negative)**: one warmup per role per run and none on later cycles; two reviewers
warming concurrently in their own worktrees and resuming their own sessions; a dev cycle resuming the
dev session; `final_audit` dispatching with no session; ids persisted and reused across a driver
restart; `--restart` clearing them alongside the other run state. On the negative path: a warmup
failure aborting the run with the role and resolved spec named; a reviewer never resuming another
reviewer's session; the RESULT-block parsing contract unchanged; the confirm+regression prompt text
unchanged.

**Rollback**: two modules and their tests. Reverting returns the plan half to single-shot while the
dev half stays converted, the mirror of PR 5's rollback and equally legal.

## PR 7: Document session reuse and its per-tool exemptions

**Items**:
- [ ] State in `README.md` that a role's conversation now persists across cycles, and that a warmup
      runs once before the first cycle.
- [ ] Give `docs/INSTALL.md` the per-tool table: which tools are warmed, where each id comes from,
      which flag continues a session, and the three exemptions -- `claude` (locally generated id, no
      warmup), `ocr` (no session at all), `final_audit` (always fresh).
- [ ] Document the failure disposition: a warmup failure aborts, is not retried, and names the role
      and the resolved `agent:model:effort`. An operator who sees an abort before any review ran needs
      to know that is a warmup and where to look.
- [ ] Document where the session ids live and that `--restart` clears them, so an operator who
      changed the plan knows a plain re-run resumes conversations about the old one.
- [ ] Add a section to `docs/ARCHITECTURE.md` recording the decision and its history: plan 01
      answered `session-reuse` (i), plan 03 recorded the change to (iii), this plan implemented it,
      and Appendix A.1.1's measurement -- a fresh final review timing out where a resumed one returned
      PASS in 213s -- is the evidence that made it worth doing.
- [ ] Record in the same section that the `ONE-SHOT` clause in `role_preamble` is unchanged and why:
      the sources keep it while resuming, because it bounds a dispatch rather than a conversation. A
      later reader who spots the apparent contradiction should find it already answered.

**Design / cross-PR notes**: documentation lands last because the exemption list is only settled once
both halves are converted. The per-tool table is the part most likely to be read under pressure -- an
operator debugging an abort before the first review -- so it goes in `docs/INSTALL.md` beside the
model-spec table rather than into the architecture record alone.

**Tests (positive + negative)**: the full suite passing, since this unit changes documentation only.
For the documentation itself the check is correspondence: every tool in the per-tool table appears in
PR 1's provider tests with the flag named there, and every exemption appears in PR 4's tests. On the
negative path: no tool documented as warmed that PR 2 does not warm, and no exemption documented that
PR 4 does not implement.

**Rollback**: documentation only, no runtime effect. The `docs/ARCHITECTURE.md` section is the part
worth keeping even if the rest is reverted -- it is the record of a decision that was made once,
reversed, and made again, and losing it invites a third pass.
