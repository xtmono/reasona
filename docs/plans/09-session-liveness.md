---
plan: session-liveness
index_family: arabic
pr_units:
  - index: 1
    title: "Record a session entry only once its conversation exists"
    type: fix
    depends_on: []
    files:
      - reasona/agent/dispatch.py
      - reasona/session_store.py
      - reasona/pr_cycle.py
      - reasona/plan/orchestrate.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - tests/agent/test_dispatch.py
      - tests/test_session_store.py
      - tests/test_pr_cycle.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/agent/test_dispatch.py tests/test_session_store.py tests/test_pr_cycle.py tests/plan/test_orchestrate.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -n 'def confirm_session' reasona/session_store.py"
        expect: exit0
  - index: 2
    title: "Ask the provider whether a stored conversation exists"
    type: feat
    depends_on: [1]
    files:
      - reasona/agent/providers/base.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/codex.py
      - reasona/agent/dispatch.py
      - reasona/session_store.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - tests/agent/test_providers.py
      - tests/agent/test_dispatch.py
      - tests/test_session_store.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_dispatch.py tests/test_session_store.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "grep -n 'def session_exists' reasona/agent/providers/base.py"
        expect: exit0
  - index: 3
    title: "Tell a lost conversation apart from an unavailable model"
    type: fix
    depends_on: [2]
    files:
      - reasona/finding_adapter.py
      - reasona/pr_cycle.py
      - reasona/cycle_gate.py
      - reasona/plan/orchestrate.py
      - reasona/agent/dispatch.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - docs/plans/09-session-liveness.md
      - tests/test_finding_adapter.py
      - tests/test_pr_cycle.py
      - tests/test_cycle_gate.py
      - tests/plan/test_orchestrate.py
      - tests/agent/test_dispatch.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/test_finding_adapter.py tests/test_pr_cycle.py tests/test_cycle_gate.py tests/plan/test_orchestrate.py tests/agent/test_dispatch.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "grep -n 'SESSION_LOST' reasona/finding_adapter.py reasona/pr_cycle.py reasona/cycle_gate.py"
        expect: exit0
  - index: 4
    title: "Drop a session entry written before this plan"
    type: fix
    depends_on: [2, 3]
    files:
      - reasona/agent/dispatch.py
      - reasona/session_store.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - tests/agent/test_dispatch.py
      - tests/test_session_store.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q tests/agent/test_dispatch.py tests/test_session_store.py"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-4-3
        cmd: "grep -n '_pre_plan_entry' reasona/agent/dispatch.py"
        expect: exit0
---

# Session liveness

A stored session id is trusted without ever being checked. When the conversation it names does not
exist, every later dispatch of that role resumes it, fails the same way, and there is no path back
short of deleting the file by hand. One dispatch that died at the wrong moment turns into a unit that
is permanently blocked, reported to the operator as a model that is unavailable.

This plan makes the stored id answerable. PR 1 stops writing an entry before the conversation it names
has been created. PR 2 lets the provider say whether a conversation is still there, so an entry that
went stale for any other reason is discarded rather than resumed. PR 4 discards the entries this plan
found already on disk, which PR 2's probe on its own cannot judge. PR 3 stops calling this a model
outage: a lost conversation is retried with a new one (`[key: session-retry-budget]`) instead of
aborting the run.

Each PR's `depends_on` states what it needs from the ones before it. PR 2's probe needs the directory
the conversation was created in, which is what PR 1 puts in the entry. PR 4 reads that same field's
ABSENCE as evidence about when the entry was written, so it needs PR 1's write rule and PR 2's drop path
both; its edge to PR 3 is not a prerequisite but the explicit ordering for the one document they
share. PR 3's classification asks PR 2's probe rather than reading an error message, so it needs the
probe to exist.

## Background

### What was observed

A `run-plan` on `target-repo` plan 59, on `reasona 0.1.68` (`8ebf62a`), ended as
`plan run: 7 shipped, 0 failed, 1 blocked, 9 skipped`. The one blocked unit, `pr-7`, failed its scan
stage three times on the `compliance` role.

The sizes below are one run's own figures, quoted for scale sense; variance is not a defect.

| Dispatch | Log size | Content |
|---|---|---|
| 1 | 32 B | the done marker, no output |
| 2 | 32 B | the done marker, no output |
| 3 | 808 B | `{"subtype":"error_during_execution","is_error":true,"errors":["No conversation found with session ID: 7308f6c4-..."]}` |

In the same cycle, `bugbot` completed normally on the same `claude:opus:high` and returned
`VERDICT: PASS`. The model was available. Nine units were skipped for a dependency that failed for a
reason unrelated to the model, to the plan, or to the code.

`sessions/compliance-compliance-1.json` held `warmed_at: 2026-09-16T01:39:09Z`, matching the first
dispatch exactly. That dispatch was killed from outside the run (`pkill -f "reasona run-plan"`). The
unit came back only after the entry file was deleted by hand.

### Why the entry outlives the conversation

`dispatch.resolve_session()` saves the entry immediately after `warmup.warm()` returns:

```python
outcome = warm(...)
if not outcome.ok:
    return outcome
warmed_at = (now_fn or _default_now)()
session_store.save_session(...)
return SessionResolution(session_id=outcome.session_id, new_session=not provider.warmup_required)
```

For a provider declaring `warmup_required = True`, that ordering is right: the warmup dispatch is what
created the conversation, and it has already succeeded. For `claude` and `muse`, which declare
`warmup_required = False`, `warm()` mints an id locally and contacts nothing. The conversation is
created by the next real dispatch, under `build_command`'s session-creating flag — `--session-id` for
`claude`, where `new_session` picks it over `--resume`. The entry is therefore on disk before anything
exists to point at, and if that dispatch dies the entry names nothing.

Every later call then takes the reuse branch, because the entry is present and its `tool` matches, and
resolves `new_session=False`. `claude` gets `--resume` against an id it never created, which is the
failure the third log above records.

### Why nothing recovers from it

`session_store.clear()` is reached only from `--restart`, once in each half: `orchestrate.py`'s dev-half
reset, which wipes a list of units' session directories alongside `ledger.clear()` and
`remove_worktree_fn()`, and `plan/orchestrate.py`'s equivalent for the plan half's own run directory.
Both take a list of units and neither discards a single entry, and nothing else calls it. `--restart`
was not usable on the observed run — seven units had already shipped — so the only remaining move was
removing the file directly.

### What the code already knew

`resolve_session()`'s own docstring names this exact failure, for a different cause:

> asks that tool to resume a conversation it never created — observed directly as three straight
> `No conversation found with session ID: ...` failures and an `INCONCLUSIVE` abort.

The cause it guards is a **tool** mismatch, caught by `existing.get("tool") == model.adapter`. A
creating dispatch that died is the same end state reached by a different route, and nothing checks for
it.

`pr_cycle._warmup_targets()` names it too, and is why the pre-warm batch filters to
`warmup_required` providers:

> the REAL first dispatch of that role would then incorrectly `--resume` a `claude` conversation that
> was never actually created.

That filter stops the pre-warm batch from consuming the one-time create decision. It does not help
when the dispatch that holds that decision is the one that fails.

### Whether a conversation can be checked for

Both session-backed providers that matter here keep the conversation on disk, under a path derivable
from the id.

```
claude: <config root>/projects/<project key>/<session-id>.jsonl
codex:  <config root>/sessions/<YYYY>/<MM>/<DD>/rollout-<timestamp>-<thread-id>.jsonl
```

**`<config root>` is defined once, here.** It is `$CLAUDE_CONFIG_DIR` for `claude` and `$CODEX_HOME`
for `codex` when the variable is set, and `~/.claude` / `~/.codex` otherwise. PR 2 implements this
rule and states none of its own.

Verified directly: the `thread_id` a failed `codex` warmup emitted resolved to exactly one
`rollout-<timestamp>-<thread-id>.jsonl` file under that day's directory, and this repository's own
`claude` config root holds one directory per cwd a conversation was started in (several hundred at
the time of the check — for scale sense; variance is not a defect).

#### The `claude` project key

**`claude`'s directory name is derived from the cwd of the dispatch that created the conversation**,
which is why PR 1 has to record it. The two halves create their conversations in different places, and
neither is the `workdir` that anchors the store. **This subsection is the ONE place the derivation is
defined**; PR 2 implements it and restates none of it.

**The project key is the absolute cwd with every character outside `A-Za-z0-9-` replaced by `-`, one
replacement per source character.** It is not a slash-only transform. A path component that begins
with a dot, and one that carries an underscore, are both rewritten the same way, and an implementation
that replaced `/` alone would look in a directory `claude` never wrote to — on a run whose worktree
sits under `.worktrees`, which is every dev-half unit this project creates. Three observed pairs, each
carrying a different character:

| cwd | project key |
|---|---|
| `/Users/<user>/repository/reasona/.worktrees/04-ship-plan/worktree/pr-1` | `-Users-<user>-repository-reasona--worktrees-04-ship-plan-worktree-pr-1` |
| `/Users/<user>/repository/reasona/.reasona/log/plan/07-contract-gate/review-worktrees/review-1` | `-Users-<user>-repository-reasona--reasona-log-plan-07-contract-gate-review-worktrees-review-1` |
| `/Users/<user>/repository/reasona/.worktrees/09-session-liveness/_run` | `-Users-<user>-repository-reasona--worktrees-09-session-liveness--run` |

`<user>` stands for the account name in both columns; the rule applies to the real path, not to the
placeholder. The leading `-` is the leading `/`, and `/.` and `/_` alike become `--`. The first row is a dev-half
unit worktree. The second is a plan-half reviewer's throwaway worktree, which is removed once its
dispatch finishes — the conversation directory survives it, so the probe still works, but only if the
path was recorded while it was known. The third is this plan's own dev-half worktree.

**A project key that names no directory is not evidence of absence.** The key is DERIVED, so a
derivation that is wrong for some character and a conversation that was never created are
indistinguishable from outside — both leave no directory. "Absent" is therefore reserved for the one
case that cannot be explained by a bad key: the project directory EXISTS and `<session-id>.jsonl`
inside it does not. A missing config root and a missing project directory both answer "not known" and
resume.

This replaces matching the CLI's error text. The coupling does not disappear; it moves from an
undocumented message to an undocumented layout, which is the more stable of the two and can be checked
before a dispatch is spent rather than after.

### What is not affected

`final_phase.py`'s audit session is warmed by `_warm_audit_session()` into a local variable and, in its
own words, is "never promoted to `session_store`'s plan-wide persistence". It cannot go stale across
runs, and it runs the tool/model comparison locally already.

Leaving it alone is a contract PR 3 has to keep rather than a file nobody opens. The audit dispatches
through the same `pr_cycle.run_role()` every other role does, passing `session_id=audit_session_id`
itself, and its loop branches on `cycle_gate.evaluate()`'s action with `pass`, `fail`/`abort` and
`inconclusive_retry` named and everything else falling through to `_run_dev_fix()`. PR 3's
classification is therefore scoped to a dispatch whose session this call resolved FROM THE STORE, which
the audit never is — see PR 3's Items, where that scope is stated and tested.

`ocr` declares `supports_session = False` and resolves to no session at all. Providers other than
`claude`/`codex` get PR 2's default answer — "not known", which resumes
(`[key: probe-unknown-default]`). PR 4 is the one exception, and it is not a probe answer: a provider
whose id is minted locally (`muse`, alongside `claude`) has its pre-plan entries dropped there by the
same route contract, because after PR 1 those are the entries that cannot have been written under it.

## PR 1: Record a session entry only once its conversation exists

**Items**:

- [ ] Split the entry write in `dispatch.resolve_session()` by who created the conversation. When
      `provider.warmup_required` is `True`, the warmup dispatch already created it and the entry is
      saved exactly as it is today. When it is `False` (`claude`, `muse`), return the resolution without
      saving, so no entry exists until a dispatch has used the id successfully.
- [ ] Add `session_store.confirm_session()`, which writes the entry for a locally minted id. It takes
      the same key as `save_session()` plus `created_in`, the directory the dispatch that created the
      conversation ran in. A confirm for a key that already holds an entry for the SAME `session_id`
      is a no-op, so a confirm on a later dispatch cannot move `warmed_at` off the creating dispatch —
      which is the whole property the no-op exists for. A confirm carrying a DIFFERENT `session_id`
      replaces the entry. Without that qualification an entry this resolution has already superseded
      would outlive it: a tool swap onto `claude`/`muse`, or a model change on `muse` (which does not
      declare `session_model_swappable`), fails the reuse branch's tool/model comparison and falls
      through to the warm path, where today's terminal `save_session()` overwrites the stale entry —
      the write the first Item above removes for these providers. A blanket no-op would then leave the
      superseded entry on disk forever, resuming into the wrong tool and confirming nothing on every
      later cycle.
- [ ] Expose it to both halves as `agent_dispatch.confirm_session()`, so no half builds a store key of
      its own. The single owner is of the ENTRY OPERATIONS — warm, reuse, confirm — not of the module:
      `resolve_session()` is the only place that decides warm-or-reuse, in its own words "the one place
      that decides warm-or-reuse for one role's session, so neither half can drift on it", and the key
      is subtle enough to reward that, since the store's role field is `model.role` rather than the
      caller's dispatch role or label, which is why `pr_cycle.resolve_unit_session()` exists at all.
      Both halves keep their own `session_store.clear()` call for `--restart` exactly as it is — that
      is a whole-unit reset keyed by stage name, not an entry operation, and this PR neither moves nor
      touches it.
- [ ] Give `save_session()` an optional `created_in` and have `resolve_session()`'s
      `session_model_swappable` re-point branch pass the stored value back through it. That branch
      rewrites the whole entry from `existing`, forwarding only `tool`, `model` and `warmed_at` today;
      leaving it as it is would erase `created_in` on the first `dev` -> `dev_escalation` escalation.
      `claude` is both the only provider declaring `session_model_swappable` and the only one whose
      probe reads `created_in`, so that erasure would silently disable PR 2's probe for exactly the
      role it was written for. An entry that never had the field re-points without it, unchanged.
- [ ] Write no `created_in` on the warmup route, and say so where the field is documented. The value
      is not recoverable there: `resolve_unit_session()`'s `_warm_in_unit_worktree` closure discards
      the `workdir` it is handed (`del workdir`) and runs the dispatch against its own captured
      directory, and `warmup.WarmupOutcome` carries no cwd field to return one on. Nothing needs it
      either — `codex` is the only `warmup_required` provider PR 2 gives a probe, and that probe finds
      its file by id under a date-partitioned tree rather than by cwd. An entry with no `created_in`
      reads back without it, and every reader treats that as "not known" rather than as a value.
- [ ] Call `agent_dispatch.confirm_session()` from the dev half, in `pr_cycle`, after a dispatch that
      carried `new_session=True` returned successfully. One `run_role()` call makes one dispatch, so
      that condition is the whole of "this call created the conversation" there. The cwd recorded is
      the unit worktree the dispatch ran in, which `resolve_unit_session()` already holds as
      `dispatch_workdir`.
- [ ] Call it from the plan half, in `plan/orchestrate.py`, on an IMMUTABLE fact about the call rather
      than on the retry loop's own argv state. `dispatch_role()` resolves the session once and then
      retries in a loop that demotes `new_session` to `False` mid-loop, so the flag at loop exit no
      longer says what the call STARTED as. Capture `resolution.new_session` into a separate
      `created_locally` local before the loop, never write to it again, and confirm when that local is
      set and the loop takes its success exit — the attempt `_parsed_ok()` accepts. The demotion guard
      itself is untouched by this PR: what it decides is the next attempt's argv, not whether an entry
      is written, and those are now two independent facts rather than one flag serving both.
- [ ] Do NOT key the confirm on that demotion evidence. The echoed id is `claude --output-format
      stream-json`'s own init event, and this route serves `muse` too: `MuseProvider.build_command()`
      passes one `--session-id` for create and resume alike, and `extract_result()` reads a
      `run.terminal.completed` payload — nothing in that contract promises the id appears in the log at
      all. Keyed on the echo, a successful `muse` call would confirm nothing and every later cycle
      would mint a fresh id for a conversation that exists, which is the defect this PR removes,
      reintroduced for the other locally-minted provider. Keyed on the immutable local, both providers
      confirm on one condition, and the case the retry loop exists for (attempt 1 creates and is
      unparseable, attempt 2 succeeds on a resume) still confirms exactly once. The cwd recorded is the
      reviewer's own worktree, the `warm_cwd` that call already passes.
- [ ] A call that established no conversation, and one that established one and then failed outright,
      both confirm nothing, so the next call resolves the same role to a fresh id and creates the
      conversation again.
- [ ] Update `resolve_session()`'s docstring paragraph on when an entry is saved, `session_store`'s
      module docstring on what an entry records, and `_warmup_targets()`'s paragraph describing the
      failure this removes. Add a `docs/ARCHITECTURE.md` section, and correct `docs/INSTALL.md` §2.1.1
      — its `claude` exemption states that "the FIRST cycle's dispatch both creates and uses it", which
      is now that dispatch creating it AND confirming the entry, and its "Where session ids live"
      paragraph names what an entry file holds.

**Design / cross-PR notes**: This is the direct cause, and it is the narrower of the two changes: the
save ordering is only wrong for the providers whose id is minted locally, so the condition is
`provider.warmup_required` and nothing else. A provider that goes through a warmup dispatch keeps
today's TIMING and today's create-or-resume decision exactly: its entry is still written the moment
the warmup succeeds, with the same fields it has today. The entry schema is the one thing that moves
for everyone, and it moves in one direction — `created_in` is added, written on the confirm route,
preserved across a model re-point, and absent everywhere else.

Confirming rather than saving also settles where `created_in` comes from. At `resolve_session()` time
the creating cwd is not knowable — the dev half's `warm_fn` closure overrides the `workdir` argument
with the unit worktree, so the value `resolve_session()` holds is the repository root, not the place
the dispatch will run. The dispatch site knows it, and the dispatch site is what confirms.

PR 2 depends on this: without `created_in` the `claude` probe has no directory to look in, and without
the confirm step a fresh tombstone can be written between one run and the next.

This PR alone stops new tombstones. It does not clear one that already exists: an entry already on
disk keeps resuming until something judges it, which is PR 2 for an entry this plan's own contract
wrote and PR 4 for one written before it.

**Tests (positive + negative)**: `warm_fn` and the dispatch seam stubbed, as the existing
`resolve_session` tests already do.

Positive: a `claude` resolution writes no entry; a dispatch carrying `new_session=True` that returns
successfully writes one, holding the dispatch's own cwd as `created_in`; a confirmed entry is resumed
on the next resolution with `new_session=False`; both halves record their own worktree, and the
recorded plan-half path is the reviewer worktree rather than the run root; a plan-half call whose first
attempt establishes the conversation but leaves no parseable result, and whose second attempt succeeds
on a resume, confirms the entry once and records the cwd that call ran in; a plan-half `muse` call that
succeeds without its log ever carrying the session id confirms the entry all the same, so no provider's
confirm depends on an id echo; a model re-point on a `session_model_swappable` provider leaves
`created_in` exactly as the confirm wrote it.

Negative: a dispatch that carried `new_session=True` and failed leaves no entry behind, and the next
resolution mints a new id and resolves `new_session=True` again; a plan-half call that establishes
the conversation and then fails every attempt confirms nothing; a plan-half `muse` call whose every
attempt fails confirms nothing either, so the absent id echo is never read as evidence in either
direction; a confirm for a key that already holds an entry for the SAME `session_id` leaves
`warmed_at` untouched; a confirm for a key holding an entry from a different tool REPLACES it, so a
resolution that superseded an entry on the tool-mismatch path is not followed by a cycle that
re-reads the entry it replaced; a dispatch that carried `new_session=False` confirms nothing; a
`codex` resolution writes its entry at warmup time exactly as before and carries no `created_in`; a
model re-point on an entry that never had `created_in` writes none and leaves the rest unchanged; a
failed warmup on a `warmup_required` provider still returns the `WarmupOutcome` unchanged and writes
nothing; an entry written without `created_in` still loads, and its other fields are unchanged.

**Rollback**: Revert the commit. Entries return to being written at resolution time, and a creating
dispatch that dies leaves a tombstone again.

## PR 2: Ask the provider whether a stored conversation exists

**Items**:

- [ ] Add `Provider.session_exists(session_id, *, created_in)` to `providers/base.py`, returning a
      three-valued result — present, absent, or not known. It is an enum, not a bool: "the provider
      cannot tell" is a distinct answer from "it is gone", and collapsing them is what would make the
      probe destroy live conversations. The base implementation returns "not known" and never raises,
      following `extract_result`/`diagnostic_text` rather than `build_command`/`build_warmup_command`:
      the first pair treats bad input as a missing answer, the second raises `NotImplementedError`
      because reaching it at all is a caller error. A provider that cannot judge its own storage is the
      first case, not the second.
- [ ] Implement it for `claude` against the key **The `claude` project key** defines: the entry's
      `created_in` encoded by that rule, under `<config root>/projects/`, holding `<id>.jsonl`. This
      Item adds no encoding rule of its own and no config-root rule of its own; both are stated there
      and implemented here. Carry the encoding as one named helper next to the probe, so the rule has a
      single implementation as well as a single definition.
- [ ] Follow that subsection's absent-vs-not-known split exactly: "absent" only when the project
      directory EXISTS and `<id>.jsonl` inside it does not; "not known" for an entry with no
      `created_in`, a config root that is not there, and a project directory that is not there. A
      derivation that is wrong for some character therefore degrades to a resume, which is today's
      behaviour, instead of discarding a live conversation on every cycle.
- [ ] Implement it for `codex`: a search for `rollout-*-<id>.jsonl` under `<config root>/sessions` (the
      same subsection defines the config root). The layout is date-partitioned, so the search is bounded
      to that tree and returns "not known" when the tree is missing. `session_index.jsonl` sits beside
      it and would answer in one read, but its format is undocumented; the file search depends on less
      and is the one implemented, with the index noted here as the faster route if the walk is ever
      measured to be slow.
- [ ] Add ONE dispatcher-owned operation that performs the whole probe step,
      `dispatch.probe_and_drop_session()`. It takes the store key `session_store` is keyed by (`workdir`,
      `plan_name`, `stage_name`, `phase`, `role`, `index`, `half`) plus the `ResolvedModel`, loads the
      entry itself, asks that provider `session_exists()` with the entry's own `created_in`, reports the
      answer, drops the entry on "absent", and returns the three-valued answer. NO ENTRY AT ALL for the
      key returns "not known" and reports nothing: nothing was checked and there is no entry file to
      name, which is the ordinary state of a locally minted id's first dispatch after PR 1. Nothing
      outside this operation builds a store key, reads `created_in`, or decides what an answer means —
      which is what lets PR 3 ask the same question after a failed dispatch without a second copy of any
      of it, and is why `created_in` never has to ride on `SessionResolution`.
- [ ] Call it from `resolve_session()`'s reuse branch, after the tool and model comparisons already
      there. An "absent" answer is treated exactly as a missing entry is: the operation has already
      dropped the stale entry, a fresh id is resolved, and `new_session` comes back `True`. "Present"
      and "not known" both resume, as today. Where the probe runs is `[key: probe-scope]`.
- [ ] Report the probe's answer through `console.report()` (`reasona/console.py`, the driver's own
      progress channel, which `dispatch.py` already imports), once per call of that operation, on an
      "absent" answer and on a "not known" one alike. The report belongs INSIDE the operation, so every
      caller of it reports identically and PR 3's post-failure call needs no reporting of its own.
      `resolve_session()` reports nothing today, so this is a new line rather than a field added to an
      existing one. An "absent" line says the entry was discarded and that the next dispatch creates a
      conversation; a "not known" line names the provider and which of the reasons above it was (no
      implementation for this tool, no `created_in` on the entry, a config root that is not there, a
      project directory that is not there). Both name the entry file's path — that is the
      operator's remaining way to act on a conversation the probe calls present but that has become
      useless, and it removes the search the observed recovery required before anything could be
      deleted. A "present" answer changes nothing and is reported as nothing. The run keeps going in
      every case; the lines exist so the gap is visible rather than silent
      (`[key: probe-unknown-default]`, `[key: session-drop-flag]`). Without them, a provider whose
      probe is a stub is indistinguishable from one that checked and found the conversation alive.
- [ ] Add `session_store.drop()`, removing one entry by its key. This is what the operation above calls
      on an "absent" answer. `clear()` stays as it is — it removes whole units for `--restart`, which is a
      different operation with its own callers. `drop()` stays internal — no CLI flag exposes it
      (`[key: session-drop-flag]`).
- [ ] Extend `resolve_session()`'s docstring paragraph about resuming a conversation the tool never
      created — the tool-mismatch guard it describes is now one of two checks, not the only one. Add a
      `docs/ARCHITECTURE.md` section, and extend `docs/INSTALL.md` §2.1.1: its per-tool table gains the
      probe as a per-tool capability, and its closing line, which names `--restart` as what clears an
      entry, is no longer the only way one disappears.

**Design / cross-PR notes**: The probe only ever downgrades resume to create, and only on positive
evidence of absence. A provider that has no local store, an unknown layout, a relocated config root, an
entry from before PR 1 — all of them answer "not known" and keep today's behaviour. The failure the
conservative default avoids is the worse one: creating a second conversation while the first is alive
throws away every turn it holds, silently, and the run reads as working.

This recovers a conversation that goes missing under this plan's own contract — an entry PR 1 confirmed,
whose file is then removed, whose config root moves, whose conversation the tool prunes. It does NOT
recover the entry the observed run left behind, and neither does PR 1: an entry written before PR 1
carries no `created_in`, so the `claude` probe answers "not known" and the entry resumes, which is what
`[key: probe-unknown-default]`'s decided (iii) asks for on every "not known". PR 4 is the one that
judges those entries, and it judges them without asking the probe at all.

The report line is what `[key: probe-unknown-default]` and `[key: session-drop-flag]` buy in place of
behaviour changes. It alters nothing the run does; it removes two blind spots. Naming the reason keeps an
unimplemented probe from reading as a successful check. Naming the entry file gives the operator the path
they had to go looking for, without adding a flag for a case nothing has measured yet.

`muse` gets the base answer, as one of the providers **Session layouts for the remaining providers**
lists; that section is where the set of providers with no probe is enumerated, and this paragraph names
no other member. `muse` is worth the sentence because it is affected by the same defect as `claude` —
`warmup_required = False`, so its id is minted locally — and PR 1 already stops it from producing new
tombstones, which is the whole of what this plan does for it.

**Tests (positive + negative)**: the config root pointed at a `tmp_path` through the environment
variables, with session files created and removed directly; no CLI is spawned.

Positive: `claude` reports present for an id whose file exists under the encoded `created_in`, and
absent for one whose project directory exists but whose file does not; the encoding is exercised on the
dot-carrying dev-half and plan-half paths **The `claude` project key** tabulates and on the
underscore-carrying one, each asserted against the project key printed there, so a slash-only transform
fails the test rather than reading as a missing conversation; `codex` reports present for a
`rollout-<ts>-<id>.jsonl` at any depth under `sessions/`, and absent when the tree exists without it; an
absent answer in `resolve_session()` drops the entry, warms fresh and returns `new_session=True`; a
present answer resumes with `new_session=False` and leaves the entry alone; `drop()` removes one entry
and leaves its siblings in the same unit untouched.

Negative: an entry with no `created_in` answers "not known", resumes, and is reported once with the
reason; a reported "not known" changes no resolution and drops no entry; the entry file's path appears
in the report for an absent answer as well; no CLI flag reaches `drop()`; a missing config root answers
"not known" and resumes; a `claude` entry whose project directory does not exist answers "not known" and
resumes, so a bad encoding can never present as absence; the set of SESSION-SUPPORTING providers
`registry.names()` returns other than `claude` and `codex` equals exactly the names **Session layouts for
the remaining providers** enumerates, and every member of it then answers "not known" — the equality
asserted first, so a provider registered later fails until that paragraph names it, and `ocr` stays out
of the set because `supports_session = False` takes it out one step earlier; an encoded path is never
interpreted as a directory to create, and the probe writes nothing anywhere; the probe raises nothing
on an unreadable directory and answers "not known"; a tool mismatch still warms fresh without the probe
being consulted at all.

**Rollback**: Revert the commit, together with PR 4 if that has landed — PR 4's drop goes through
`session_store.drop()`, which this PR adds. Stored ids are resumed unchecked again. PR 1 still stands,
so no new tombstone is written, but an existing one is once more only removable by hand.

## PR 3: Tell a lost conversation apart from an unavailable model

**Items**:

- [ ] Add `RoleStatus.SESSION_LOST` to `finding_adapter`, give `ReviewResult.gate()` its own branch
      for it beside the `INCONCLUSIVE` and `ERROR` branches already there, and give `merge()` the
      matching branch. `merge()` collapses several reviewers into one result and checks `INCONCLUSIVE`
      then `ERROR` today; `SESSION_LOST` is checked LAST, after both, so a batch carries it only when
      no reviewer in it holds a status that outranks it. The precedence follows from what a decision
      costs: a retry re-dispatches the WHOLE reviewer set (`_dispatch_reviewer_set()` runs every
      resolved reviewer each cycle and `merge()` reduces them to one result), so a batch holding one
      lost conversation and one genuinely unavailable provider must still take the hard abort rather
      than re-dispatch the blocked role. The same precedence decides who pays for a mixed batch: a
      session loss alongside an inconclusive reviewer is billed to `inconclusive_attempts`, because
      that retry re-dispatches the whole set including the lost role, and the session allowance is
      spent only when `SESSION_LOST` is the batch's own merged status. That is precedence, not the
      folding `[key: session-retry-budget]` rejected — the two bounds stay separate counters.
      `cycles_log.record_dispatch()` writes `role_status.value` through without branching on it, so a
      new member costs it nothing.
- [ ] Ask the question through PR 2's `dispatch.probe_and_drop_session()`, never by re-deriving any
      part of it here. Neither half can answer it from what it holds after a dispatch: `SessionResolution`
      carries `session_id` and `new_session` and nothing else, `_status_for_failed_dispatch()` receives
      only the dispatch, and `created_in` lives in the entry rather than in either. That operation takes
      the store key and reads the entry itself, so the whole of this PR's addition on both halves is one
      call with the key that half already has, plus the session id that dispatch actually used
      (`expected_session_id`), plus the answer threaded to the classifier. `expected_session_id` guards
      against a provider switch: without it, this probe would ask the NEW tool's provider about the OLD
      tool's entry still stored under the same key, misreading a still-live old conversation as this
      dispatch's conversation being gone. The drop is
      the operation's, so the absent entry is gone before any retry re-resolves the role.
- [ ] Wire the dev half in `pr_cycle.run_role()`. Record, at the resolution site, whether THIS call
      resolved the session from the store: the `plan_name and stage_name` branch that calls
      `resolve_unit_session()` sets it, and the caller-supplied-`session_id` branch above it leaves it
      unset — which is what keeps `final_phase`'s audit out, on `run_role()`'s own stated ground that
      "the CALLER owns this conversation and the store has nothing to say about it". When that flag is
      set and the dispatch produced no usable result, call `probe_and_drop_session()` with exactly the
      key `resolve_unit_session()` resolved under — `repo_workdir`, `plan_name`, `stage_name`, this
      call's `phase`, `model.role`, `session_index`, and the dev half's default `half` — and carry the
      answer into the classification below. `model.role` and `session_index` are the store's key fields
      rather than the dispatch `role`/`label`/`naming_index`, for the reasons
      `resolve_unit_session()`'s own docstring gives.
- [ ] Add the `SESSION_LOST` case to `pr_cycle._status_for_failed_dispatch()`, taken as a keyword the
      caller supplies from that answer rather than re-derived from the dispatch. Its four call sites
      are `_collect_stdout_result()`, `_collect_extracted_text_result()`, `run_role()`'s own
      provider-is-None path, and the markerless-`MODEL_UNAVAILABLE` classification's own probe (asked
      before `run_role()` raises `ModelUnavailableAbort` on a second consecutive empty/unparseable
      dispatch, so a conversation that disappears between that role's first empty dispatch and its
      retry reports `SESSION_LOST` rather than a model outage) — so the answer is threaded from
      `run_role()` into both collectors as a parameter alongside the `session_id` they already take.
      Its own docstring already sets out the tolerance this function balances — a timeout used to
      abort the unit and report the model as unavailable — and this is the same inversion one step
      further out. A dispatch whose session the caller supplied never gets the flag set, so the audit
      classifies exactly as it does today and its own `evaluate()` branch list needs no new arm.
- [ ] Wire the plan half in `plan/orchestrate.py` through the SAME operation, called only when this
      call resolved a session at all (non-empty `session_role`, the branch that already resolved one)
      and the attempt returned non-zero, with the key that branch already passes to `resolve_session()`:
      `paths.workdir`, `paths.plan_name`, `SESSION_STAGE`, this call's `phase`, `session_role`,
      `session_index`, `half=SESSION_HALF`. An "absent" answer makes that attempt's `cycles_log` row
      carry `SESSION_LOST` in place of the `ERROR` the row's `_DispatchRoleStatus` branch writes today,
      and nothing more.
- [ ] Record it on that row and stop there. The plan half writes `finding_adapter.RoleStatus` into the
      row and has no other consumer for it: it never calls `cycle_gate.evaluate()`, and it reacts to a
      failed dispatch inside `dispatch_role()`'s own retry loop or by raising `AbortRun`. So this makes
      a lost conversation legible in the run's history instead of recording it as `ERROR`; it buys the
      plan half no retry. This call's own remaining attempts are unaffected: `dispatch_role()` resolves
      the session once, before the loop, so they carry the id resolved then and fail exactly as they do
      today. The recovery lands on the NEXT dispatch that resolves this role, which now finds no entry
      because this call dropped it, rather than finding one and having to probe it again. `plan/roles.py`
      has a `RoleStatus` of its own and is deliberately untouched — that enum is the verdict-parsing
      status of a role's OUTPUT, not the outcome of a dispatch.
- [ ] Split `cycle_gate.evaluate()`'s `ERROR` branch. A provider genuinely unavailable keeps today's
      immediate abort and its wording. `SESSION_LOST` returns a retry decision instead, with a reason
      that names the session rather than the model.
- [ ] Bound that retry the way `discard_retry_used` is already bounded, since
      `[key: session-retry-budget]`'s decided (i) is the same shape: `evaluate()` is stateless and
      takes a `session_retry_used` flag from the caller, and the caller owns the count. The caller's
      state is a per-stage set of the role keys that have already spent it — role granularity has to
      live there because `merge()` hands `evaluate()` one result for the whole stage with the
      reviewers' identities already collapsed. Each key is a `(session-store role, dispatched role)`
      pair — `model.role` (e.g. `"review"`/`"recheck"`/`"bugbot"`) paired with the dispatched
      `RoleRunResult.role` (e.g. `"reviewer_2"`) — because a full review cycle's first reviewer and a
      later bounded recheck cycle's first reviewer both dispatch under the bare label `"reviewer"` even
      though `resolve_unit_session()` resolves them under two independent session-store roles. The flag
      passed in is an INTERSECTION, never a subset check: it is true when ANY role this cycle lost its
      session has already spent its retry, so a mixed batch where one role already retried and a
      different role loses its session for the first time in the same cycle still aborts on the first
      role's second loss, rather than reading the mix as "not every lost role has retried yet" and
      granting the whole batch a fresh retry. On a granted retry the caller adds this cycle's lost roles
      to the set.
      The set is per stage and in-process, exactly like `review_discard_retry_used`, which
      `_checkpoint()` does not persist either: a driver resume refills the allowance, which is the
      established behaviour for a bound of this shape and needs no `ledger.py` invocation allowance and
      no `config_file` limit key.
- [ ] The retry resolves the role's session again. The `probe_and_drop_session()` call above has already
      dropped the entry by then, so the retry creates a conversation rather than resuming the one that
      is gone.
- [ ] Correct the abort wording that remains. `"role/model unavailable -- hard blocker, never swap"` is
      accurate for the branch it stays on and misleading for the one being split out; the observed run
      is the case in point, with the same model passing `bugbot` in the same cycle.
- [ ] Update `_status_for_failed_dispatch()`'s docstring, the `evaluate()` paragraph describing the
      `ERROR` gate, and `docs/ARCHITECTURE.md`.

**Design / cross-PR notes**: This PR adds no probe, no encoding and no drop of its own — it calls
the one operation PR 2 owns, which is why `reasona/agent/dispatch.py` and
`tests/agent/test_dispatch.py` appear in this PR's `files` while the probe itself does not appear in
its Items. The classification asks that probe rather than reading the CLI's error text. Nothing in
this repository parses `No conversation found with session ID:` today, and nothing should start: the
wording belongs to the tool, and a role quoting it in a review would read as this dispatch failing.
The probe answers the same question from the filesystem, which is also why this PR depends on PR 2
rather than standing alone.

The retry is the only place in this plan that spends a dispatch. It is bounded and separate from the fix
budget, because a lost conversation is an environment fault and not a failed attempt at the code — the
same argument `inconclusive_attempts` already rests on.

This second probe does not reopen `[key: probe-scope]`. Decided (i) fixes where the RESUME decision is
made — before every resume, and that stays — and this call asks the same question at a point (i) does not
cover: after a dispatch that already failed. What it catches is the conversation that went away between
those two moments, or that was never probed at all because the entry was written by the confirm this
same run performed. PR 1, PR 2 and PR 4 remove the causes; this PR is what the run does when one gets
through them anyway, and its value is the decision it changes — a bounded retry instead of a hard abort
that reports a working model as unavailable — rather than how often it fires.

Two boundaries are drawn deliberately rather than left to be inferred, and each is tested. A dispatch
whose session id the CALLER supplied — `final_phase`'s audit is the one in this repository — is outside
the classification, so no `evaluate()` action the audit's own loop does not handle can reach it; without
that boundary a lost audit conversation would fall past `pass`/`abort`/`inconclusive_retry` into a dev
fix dispatched for zero findings. And the plan half gets the classification without the retry, because
it has no gate to return a decision to. Both are why this PR touches neither `final_phase.py` nor
`plan/roles.py`.

What this changes at the run level: the observed run would have retried `compliance` once with a new
conversation and, on success, shipped `pr-7` and the nine units behind it, instead of ending with one
blocked and nine skipped.

**Tests (positive + negative)**: two seams, and the first one is not a stub. The end-to-end case writes
a REAL `claude` entry into a store under `tmp_path` — the shape `confirm_session()` leaves behind, with
a `created_in` whose project key is a real directory under a config root pointed at `tmp_path` — and runs
the production provider probe against it, so nothing about the `claude` path is taken on a stub's word.
The gate-level cases stub the probe at the provider seam and call `cycle_gate.evaluate()` directly, as
its existing tests do.

Positive: a failed dev-half dispatch whose store-resolved `claude` entry names a project directory that
exists without its `<id>.jsonl` classifies as `SESSION_LOST` through the production provider, and the
entry is gone from the store afterwards, so the retry that follows resolves a fresh id; the same real
entry on the plan half lands `SESSION_LOST` on its `cycles_log` row and is likewise dropped; `gate()`
maps that status to its own value rather than to `ERROR`; `merge()` returns `SESSION_LOST` when one
reviewer carries it and every other reviewer's result is clean; `evaluate()` returns a bounded retry for
it, with a reason naming the session; the retry resolves a new conversation; the run continues to
the next cycle instead of aborting; a second role losing its conversation in the same stage gets its own
retry, because the allowance is per role.

Negative: a failed dispatch with no session id, and one whose session probes present or not known, both
classify exactly as they do today and leave the entry in place; a failed dispatch whose session id came
from the caller rather than from the store — the audit's shape — is never probed at all and classifies
exactly as it does today, whatever the probe would say; a failed dispatch on a key with no stored entry
yet — a locally minted id's first dispatch after PR 1 — classifies exactly as it does today;
`gate()` still returns `ERROR` for the unavailable-provider status and `INCONCLUSIVE` for the
inconclusive one; `merge()` on a batch holding one `SESSION_LOST` and one `ERROR` returns `ERROR`, and
on one holding `SESSION_LOST` and `INCONCLUSIVE` returns `INCONCLUSIVE`, so neither mixed batch
re-dispatches a hard-blocked role; a genuine provider outage still aborts immediately with the
unchanged wording; the
same role losing its conversation a second time in one stage aborts with a reason naming the session
rather than retrying again; an ordinary timeout whose probe is not `ABSENT` (no session resolved from
the store, or the probe answers `PRESENT`/`NOT_KNOWN`) still takes the `INCONCLUSIVE` path unchanged,
while a timeout whose probe confirms `ABSENT` remains `SESSION_LOST` — checked first and
unconditionally, ahead of every other branch including the wall-clock kill itself, since a
probe-confirmed loss is a positive, established fact about the environment rather than the ambiguous
"nothing was learned" an ordinary timeout is; the fix budget is untouched by a session retry.

**Rollback**: Revert the commit. A lost conversation aborts the run again and is reported as a model
outage. PR 1 and PR 2 still stand, so the next run recovers on its own — this PR is what saves the
current one.

## PR 4: Drop a session entry written before this plan

**Items**:

- [ ] In `resolve_session()`'s reuse branch, ahead of the call to PR 2's
      `probe_and_drop_session()`, treat an entry as absent when its
      provider declares `warmup_required = False` and the entry carries no `created_in`. After PR 1
      such an entry can only have been written by `confirm_session()`, which always records
      `created_in`, and the model re-point carries the value through — so its absence on this route is
      proof the entry predates this plan, which is the resolve-time write the observed tombstone came
      from. Drop it through `session_store.drop()` and resolve a fresh id. The predicate is its own
      named helper, `_pre_plan_entry()`, so the rule is one testable thing rather than a condition
      spelled inline in the reuse branch.
- [ ] Leave a `warmup_required = True` provider's entry alone. PR 1 writes no `created_in` on that
      route at all, so its absence there says nothing about when the entry was written, and `codex`'s
      probe never reads the field — it finds its file by id under a date-partitioned tree. `ocr` never
      reaches this branch: `supports_session = False` exempts it one step earlier.
- [ ] Report the drop in the same shape PR 2's line reports one, with a reason naming the entry as a
      pre-upgrade write rather than a probe answer, and with the entry file's path that line already
      carries. The line PR 2 adds lives INSIDE `probe_and_drop_session()`, and this rule never reaches
      that operation — it fires ahead of it and returns — so the shared part is the message's wording
      and the `console.report()` call it goes through, factored to whichever side keeps one spelling of
      it, not a call into the probe.
- [ ] Document the rule where the field itself is documented: `session_store`'s module docstring on
      what an absent `created_in` means on each route, a `docs/ARCHITECTURE.md` section, and
      `docs/INSTALL.md` §2.1.1 beside the probe PR 2 adds there.

**Design / cross-PR notes**: This does not reopen `[key: probe-unknown-default]`. That decision governs
what a PROBE ANSWER of "not known" does, and under it such an answer still resumes. This rule never asks
the probe: it reads the entry's own contents and finds a write the current contract cannot have
produced. The two questions are decidable separately, which is why they are separate PRs.

The cost is stated rather than settled here. A pre-upgrade entry may name a conversation that is alive,
and dropping it throws that conversation's turns away — the failure `[key: probe-unknown-default]`
exists to avoid. What makes this case arguably different is that it is bounded in a way the general one
is not: only an entry written before PR 1 can lack `created_in` on this route, so each key is judged at
most once and the confirm that follows leaves a conforming entry behind. Whether that difference is
enough to depart from the decided policy is the operator's call, recorded as
`[key: plan-level|accepted-already-as-at-attributes-automatic-avoid-bypasses-case-conform]`; this PR is
written against that entry's default.

Without this PR the plan ships no recovery for the run it was written for. The observed
`sessions/compliance-compliance-1.json` has no `created_in`, PR 2's probe answers "not known", and the
entry resumes into the same failure — PR 1 and PR 2 together would only keep the NEXT one from being
written.

What this PR needs is PR 2's drop path and PR 1's write rule, both reached through the `2` edge. The `3`
edge is not a prerequisite: it serializes the one file the two share, `docs/ARCHITECTURE.md`, which
`run-plan` would otherwise order implicitly and silently. They have no source file in common, so the
edge states in writing an ordering the shared document imposes either way.

**Tests (positive + negative)**: the same seam PR 2's tests use — entries written directly into a store
under `tmp_path`, with the probe stubbed so it is visible whether it was consulted at all.

Positive: a `claude` entry with no `created_in` is dropped without the probe being consulted, and the
resolution warms fresh and returns `new_session=True`; the drop is reported once, naming the entry file;
an entry WITH `created_in` reaches PR 2's probe untouched by this rule; the confirm that follows the
drop writes `created_in`, so the same key is never judged by this rule a second time.

Negative: a `codex` entry with no `created_in` is not dropped and resumes; a `muse` entry with no
`created_in` IS dropped, because the rule is the route's contract rather than a `claude` special case; a
tool mismatch still warms fresh ahead of both this rule and the probe; a provider with
`supports_session = False` never reaches the branch; the branch writes nothing anywhere beyond removing
the entry.

**Rollback**: Revert the commit. An entry written before PR 1 resumes unchecked again and is once more
removable only by hand. PR 1 and PR 2 still stand, so every entry written after PR 1 is unaffected.

## Outside this plan

**The conversation that exists but is useless.** A resumed session whose context has gone bad answers,
so the probe calls it present and the run keeps resuming it. `[key: session-drop-flag]` records the
decision not to build for this case without a measurement of it.

**Session layouts for the remaining providers.** This paragraph is the ONE place the providers that
answer from the base probe are enumerated; everywhere else in this plan refers to it. That set is the
SESSION-SUPPORTING providers other than `claude` and `codex` — `agy`, `cursor`, `muse`, `omp` and
`opencode`. It excludes `ocr`, which is in the registry but has no session at all: `supports_session
= False` returns an empty resolution in `resolve_session()` one step before any probe is reached, so
`ocr` is not a provider awaiting a session layout. Each of the five is a separate piece of work against
that tool's own storage, and none of them appears in the observed failure. The list is a post-condition
rather than a note: PR 2's negative tests FIRST assert that the set derived from the registry — every
`registry.names()` entry whose provider declares `supports_session`, less `claude` and `codex` — equals
exactly those five names, and THEN assert that each one answers "not known". A provider registered later
fails the first assertion until it is named here; a provider that gains a probe of its own fails the
second. Deriving without the equality assertion would let a new base-probe provider pass while this
paragraph went stale, which is the drift the post-condition exists to catch.

**`final_phase`'s audit session.** Local to one call and never persisted, so it has no stale state to
recover from. Left alone deliberately.

**Pre-warming.** `_warmup_targets()` keeps its `warmup_required` filter unchanged. That filter exists so
the pre-warm batch does not consume the one-time create decision, and PR 1 does not make it
unnecessary — it makes the decision recoverable, not free to spend twice.

## Open decisions (human)

- [key: probe-unknown-default] What does a provider that cannot judge its own session do?
  - Context: the providers with no established on-disk layout here are the ones **Session layouts for
    the remaining providers** enumerates — this entry names none of them itself, so the set has one
    location. A `claude` entry written before PR 1 is the other case: it has no `created_in` to build a
    path from.
  - Options: (i) "not known" resumes, as today — the probe only ever downgrades on positive evidence of
    absence · (ii) "not known" is treated as absent and a fresh conversation is created · (iii) "not
    known" resumes, but the run reports each one so the gap is visible
  - Default if unresolved: (i)
  - decided: (iii), on the operator's instruction of 2026-09-16. "Not known" keeps resuming, because
    treating it as absent would throw away a live conversation's every turn silently while the run still
    reads as working — the worse of the two failures. The report is what stops a provider whose probe is
    a stub from being indistinguishable from one that checked.

- [key: probe-scope] When does the probe run?
  - Context: `claude`'s probe is one `stat`. `codex`'s is a bounded walk of a date-partitioned tree.
    Both are cheap next to a dispatch, but they run on every resume of every role.
  - Options: (i) before every resume, so a dead conversation is never dispatched against · (ii) only
    after a dispatch has failed, as a recovery step, so the common path pays nothing · (iii) per
    provider, by a cost declared alongside the probe
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16. Both probes cost far less than the
    dispatch they guard, and checking only after a failure pays exactly the wasted dispatch this plan
    exists to remove.

- [key: session-drop-flag] Is dropping one entry reachable by the operator?
  - Context: PR 2 adds `session_store.drop()` because the probe needs it. Exposing it is a separate
    question. The observed recovery — deleting one entry by hand — is performed automatically once PR 4
    judges the entries written before this plan; PR 2's probe alone answers "not known" for them. What
    neither reaches is a conversation that exists but has become useless, and there is no measurement of
    that case.
  - Options: (i) internal only; add a flag if the second case is ever observed · (ii) a `run-plan` flag
    naming a unit and role, documented as the escape hatch · (iii) internal only, but the run's report
    names the entry file so an operator can still remove it deliberately
  - Default if unresolved: (i)
  - decided: (iii), on the operator's instruction of 2026-09-16. No flag: the measured recovery is what
    this plan now performs on its own, and the remaining case — a conversation that answers but has
    become useless — has no measurement behind it, the same ground `[key: gate-switch]` was settled on in
    `07-contract-gate`. Naming the entry file in the report removes the search the observed recovery
    required, without building for the unmeasured case.

- [key: session-retry-budget] How many times does a lost conversation retry?
  - Context: the retry costs one dispatch and creates a new conversation, so the role starts from a
    blank turn. Repeating it without bound would hide a provider that cannot create a session at all.
  - Options: (i) once per role per stage, counted separately from the fix budget · (ii) folded into the
    existing `inconclusive_attempts` budget, which is the nearest equivalent condition · (iii) once per
    dispatch, uncounted, since the probe guarantees the entry is gone before the retry runs
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16. Bounded and separate: an uncounted retry
    would loop forever against a provider that cannot create a session at all, and folding it into
    `inconclusive_attempts` would let one cause consume the other's attempts.

- [key: plan-level|accepted-already-as-at-attributes-automatic-avoid-bypasses-case-conform] Does the
  pre-plan entry migration follow `[key: probe-unknown-default]`, or is it a case of its own?
  - Context: `[key: probe-unknown-default]` decided (iii) — a probe answer of "not known" resumes,
    because discarding a live conversation loses every turn it holds. PR 4 never asks the probe: it
    reads an entry written before PR 1 and drops it on the ground that the current contract cannot
    have produced it. Both rules reach the same entry — a pre-PR-1 `claude` entry with no
    `created_in` — and point opposite ways.
  - Options: (i) PR 4 as written: such an entry is dropped once, accepting that it may have named a
    live conversation · (ii) PR 4 conforms to `[key: probe-unknown-default]`: the entry resumes, and
    the tombstone this plan was written for stays removable only by hand · (iii) the drop waits for
    that role's dispatch to fail once, so no live conversation is discarded and the recovery costs one
    dispatch instead of none
  - Default if unresolved: (i) — the text of PR 4 is written against it, and it is the only option
    that recovers the observed run without operator action.
  - decided: (i), on the operator's instruction of 2026-09-16. The departure from
    `[key: probe-unknown-default]` is deliberate, and what bounds it is the difference in what the two
    rules read: the probe's "not known" is an answer about a conversation that may well exist, while
    this rule reads a write the current contract cannot have produced, a shape only an entry written
    before PR 1 can carry. Waiting for that role's dispatch to fail first would pay, once per legacy
    entry, exactly the wasted dispatch this plan exists to remove. For scale sense at the time of the
    decision, and not as a figure to re-verify: the store held 89 entries, none with `created_in`, and
    all but the four under `log/dev/07-contract-gate/pr-1` belong to finished runs that are never
    resumed.
