---
plan: model-spec-parser
index_family: arabic
pr_units:
  - index: 1
    title: "Add the shared model-spec parser and config reader"
    type: feat
    depends_on: []
    files:
      - reasona/model_spec.py
      - reasona/config_file.py
      - tests/test_model_spec.py
      - tests/test_config_file.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/test_model_spec.py tests/test_config_file.py -q"
        expect: exit0
  - index: 2
    title: "Move dev-side model resolution onto the parser"
    type: refactor
    depends_on: [1]
    files:
      - reasona/model_config.py
      - tests/test_model_config.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/test_model_config.py -q"
        expect: exit0
      - id: AC-2-2
        cmd: "grep -n 'review_ocr_requested\\|ocr: bool' reasona/model_config.py"
        expect: exit_nonzero
  - index: 3
    title: "Move plan-side model resolution onto the parser"
    type: refactor
    depends_on: [1]
    files:
      - reasona/plan/model_config.py
      - tests/plan/test_model_config.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/plan/test_model_config.py -q"
        expect: exit0
      - id: AC-3-2
        cmd: "grep -n '_split_composite' reasona/plan/model_config.py"
        expect: exit_nonzero
  - index: 4
    title: "Detect model unavailability at the dispatch boundary"
    type: feat
    depends_on: []
    files:
      - reasona/agent/dispatch.py
      - tests/agent/test_dispatch.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/agent/test_dispatch.py -q"
        expect: exit0
  - index: 5
    title: "Retire the OCR path and dispatch reviewer lists"
    type: refactor
    depends_on: [2, 4]
    files:
      - reasona/pr_cycle.py
      - tests/test_pr_cycle.py
      - tests/test_multi_reviewer.py
      - tests/test_bounded_recheck.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run pytest tests/test_pr_cycle.py tests/test_multi_reviewer.py tests/test_bounded_recheck.py -q"
        expect: exit0
      - id: AC-5-2
        cmd: "grep -n 'review_ocr_requested' reasona/pr_cycle.py"
        expect: exit_nonzero
  - index: 6
    title: "Bring the plan half to dev-ralf's failure contract"
    type: fix
    depends_on: [4]
    files:
      - reasona/plan/roles.py
      - reasona/plan/orchestrate.py
      - tests/plan/test_roles.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-6-1
        cmd: "uv run pytest tests/plan/test_roles.py tests/plan/test_orchestrate.py -q"
        expect: exit0
      - id: AC-6-2
        cmd: "grep -n 'INCONCLUSIVE' reasona/plan/roles.py"
        expect: exit0
  - index: 7
    title: "Document the model-spec grammar and failure contract"
    type: docs
    depends_on: [2, 3, 5, 6, 8]
    files:
      - README.md
      - docs/INSTALL.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-7-1
        cmd: "uv run pytest tests/ -q"
        expect: exit0
  - index: 10
    title: "Bring the worktree guard to its step-scoped contract"
    type: fix
    depends_on: [5]
    files:
      - reasona/agent/worktree_guard.py
      - reasona/pr_cycle.py
      - tests/agent/test_worktree_guard.py
    acceptance:
      - id: AC-10-1
        cmd: "uv run pytest tests/agent/test_worktree_guard.py tests/test_pr_cycle.py -q"
        expect: exit0
  - index: 9
    title: "Dispatch the reviewer and recheck fan-outs concurrently"
    type: refactor
    depends_on: [10]
    files:
      - reasona/pr_cycle.py
      - tests/test_multi_reviewer.py
      - tests/test_bounded_recheck.py
    acceptance:
      - id: AC-9-1
        cmd: "uv run pytest tests/test_multi_reviewer.py tests/test_bounded_recheck.py tests/test_pr_cycle.py -q"
        expect: exit0
  - index: 8
    title: "Drop the turn budget and keep the wall-clock limit"
    type: refactor
    depends_on: [4]
    files:
      - reasona/agent/budget.py
      - reasona/agent/dispatch.py
      - reasona/agent/providers/claude.py
      - tests/agent/test_budget.py
      - tests/agent/test_dispatch.py
      - tests/agent/test_providers.py
    acceptance:
      - id: AC-8-1
        cmd: "uv run pytest tests/agent -q"
        expect: exit0
      - id: AC-8-2
        cmd: "grep -rn 'turn_budget\\|\\-\\-max-turns' reasona/"
        expect: exit_nonzero
---

# Model-spec parsing and the failure contract brought back to specification

## Background -- why this plan holds

A `make-plan` run on the target repository's plan 50 ended with one open decision that was not a
plan defect at all: `[key: plan-level|block-missing-or-result-unparseable]`. Tracing it found two
separate ports that lost their specification -- the `agent:model:effort` grammar, and the contract
for what happens when a role dispatch fails. Both specifications are stated plainly in the port
source. Neither is implemented here as stated.

### The grammar, from the port source

`dev-ralf`'s `reference/dispatch.md` states it in one sentence: "`$reviewers[]` = ordered
`(tool, model, effort)` triples from all `--review` flags in declaration order. Each
`<tool[:model[:effort]]>` parses to tool / model / effort. **Effort flag (and accepted value) is
per-tool** -- claude `--effort` · codex `-c model_reasoning_effort` · opencode `--variant` · agy
`--effort` · omp `--thinking` · `internal` Agent `effort:` · cursor/ocr none (segment ignored)."

Three properties follow, and the source enforces all three **by construction** because its
invocations are shell strings using `${var:+word}` expansion:

```
claude -p ... ${model:+--model "$model"} ${effort:+--effort "$effort"} "$prompt"
ocr review ... ${model:+--model "$model"} ${background:+--background "$background"}
```

1. **The first segment is the tool**, always. `codex` alone selects the codex invocation.
2. **An omitted or empty segment drops its flag entirely**, so the tool's own default applies.
   `claude`, `claude:sonnet`, `claude:sonnet:medium`, and `claude::medium` are all valid, and the
   last one means "claude, its default model, effort medium".
3. **`,` separates a list.** The flag is repeatable and the env var is documented
   "comma-separated for multiple". `ocr` is one of the accepted tools for `--review`/`--recheck`,
   so `claude:opus:high,ocr` is two reviewers: `claude:opus:high`, and `ocr` with model and effort
   omitted. `grep -rn ",ocr"` over the whole port source returns nothing -- there is no such marker
   anywhere in it. The operator's live environment confirms the reading:
   `DEV_RALF_REVIEW_MODEL='claude:opus:high,ocr'` and
   `DEV_RALF_RECHECK_MODEL='claude:sonnet:high,ocr'` both name `ocr` as a list entry.

`plan-ralf`'s `reference/dispatch.md` uses the same `${var:+…}` shape for every tool, so both
sources behave identically here.

`ocr`'s own CLI was checked directly rather than assumed. `ocr review --help` offers `--model` and
`--provider`; there is no effort, reasoning, thinking, or variant flag. So for `ocr` the model is
settable and the effort segment genuinely has nothing to bind to, exactly as the source's table
says.

### The failure contract, from the port source

`dev-ralf`'s `reference/worker.md` does not have one rule for a failed dispatch. It has three, split
by the *kind* of failure, and the split is the whole point.

| Kind | Detection | Disposition |
|---|---|---|
| output missing or unparseable **after an otherwise-healthy dispatch**; a reviewer timeout; ocr `failed[]` non-empty | absence of an exhaustion marker | `role_status: INCONCLUSIVE` -- **not a finding, never sent to dev**; retry the SAME role on the SAME diff, **up to 3 attempts total**, short backoff between; exhausted → `ABORT` with `role_status: INCONCLUSIVE` and `error="<role> INCONCLUSIVE after 3 attempts: <last failure>"` |
| credit / quota / auth exhaustion | scan the raw log for `out_of_credits`, `"overageStatus":"rejected"`, `overageDisabledReason`, `usage limit` / `rate limit` / `quota`, auth `401`/`403`, or an essentially-empty (~0-byte) log | **HARD BLOCKER**: stop at once, `verdict=ABORT`, surface `role / tool:model` + the verbatim marker, **never swap models** |
| the same role **empty or garbled** on 2 consecutive dispatches -- the signature of a dead model, not of an unparseable report | a per-role counter | the same hard blocker; `worker.md:129` item 3 forbids reclassifying it as ordinary `INCONCLUSIVE` |
| a missing RESULT block from a scanner role | parse failure | cycle FAIL, retried within the stage budget |

**The two retry-shaped rows have different triggers and must not be collapsed.** `worker.md:129`
bounds the healthy-dispatch case at three attempts and then aborts *as inconclusive*;
`worker.md:63`/`:113` treat an empty-or-garbled stream twice in a row as the model being gone and
abort *as CREDIT-BURN*, a path that "never routes through the escalation/retry paths". An earlier
draft of this plan read the second rule as the bound on the first and wrote "retry once, then halt";
that was wrong, and the sentences below are the source's own.

`worker.md:105`: "A reviewer transient timeout/empty (one-off, no exhaustion marker) is
`role_status: INCONCLUSIVE` for that dispatch, **not a finding**." `worker.md:113`:
"`gate=INCONCLUSIVE` → do **NOT** dispatch dev; retry the inconclusive role(s). **EXCEPTION:**
exhaustion marker or 2nd-consecutive empty on any role → HARD BLOCKER: STOP, `verdict=ABORT`, no
further cycles (CREDIT-BURN -- this is NOT the same signal as `role_status: INCONCLUSIVE` and never
routes through the escalation/retry paths below)." `worker.md:129`: "Retry the SAME role on the SAME
diff, up to **3 attempts total**, short backoff between. Exhausted after 3 → PR `ABORT` with
`role_status: INCONCLUSIVE`. Existing credit/quota/auth/exhaustion-marker rules stay HARD BLOCKERS
and are never reclassified as ordinary INCONCLUSIVE."

### What this repository does instead -- the grammar

Two copies of the parser exist -- `reasona/model_config.py` and
`reasona/plan/model_config.py` -- and they diverge from the grammar in different ways. Measured
by running them:

| Input | Specification | `reasona` result |
|---|---|---|
| `claude` | claude / default model / default effort | claude / model `'claude'` / high |
| `codex` | codex / default / default | **claude** / model `'codex'` / high |
| `ocr` | ocr / omitted / omitted | claude / model `'ocr'` / high |
| `claude:sonnet` | claude / sonnet / default | correct |
| `claude:sonnet:medium` | claude / sonnet / medium | correct |
| `claude::medium` | claude / default model / medium | correct |
| `claude:opus:high,ocr` | two reviewers | one reviewer, plus a synthesized OCR co-reviewer |
| `claude:opus:high,codex:gpt-5.6-sol:max` | two reviewers | one reviewer, plus a synthesized **OCR** co-reviewer |
| `codex:gpt-5.6-sol:high,omp:…:max` (plan side) | two reviewers | one reviewer, effort `'high,omp'` |

The empty-middle form is the one thing the port got right, and it got it right for the source's own
reason: every provider guards its flag (`if model: cmd += ["--model", model]`), which is
`${model:+--model "$model"}` written in Python. The provider layer is a faithful port throughout --
its per-tool effort mapping matches the source's table, and `cursor`/`ocr` ignore the effort segment.
The grammar defects are all above it, in resolution.

### What this repository does instead -- the failure contract

The three-way split survived on one half of this project and not the other.

| Source rule | dev half | plan half |
|---|---|---|
| transient → `INCONCLUSIVE`, never a finding | **present** -- `RoleStatus.INCONCLUSIVE`, and `parse_ocr_result` maps a non-empty `failed[]` to it with the comment "never a synthetic finding" | **absent** -- `grep -rn INCONCLUSIVE reasona/plan/` returns nothing |
| exhaustion marker → hard blocker | **absent** -- no scan for any marker exists in the package | **absent** |
| 2nd consecutive empty on a role → hard blocker | **absent** -- no per-role counter exists | **absent** |
| missing RESULT block → retryable cycle | present -- `RoleStatus.ERROR`, "so the caller retries the dispatch" | partial |

The absent exhaustion scan is worth stating separately, because this document's own §3.6 records
CREDIT-BURN as one of the reasons the native provider was built. That reasoning is intact as far as
it goes -- a dispatcher written here has no model-escalation path, so it cannot commit dev-ralf's
original sin of silently upgrading the model on a retry. But it also cannot **notice** an exhausted
model, so instead of halting it spends the whole stage budget re-dispatching against a credential
that will not answer. The migration removed one half of CREDIT-BURN and did not port the other.

### Where else this project diverges from the port sources

Auditing plan 01's own decisions and the choices `docs/ARCHITECTURE.md` records against the two
sources turned up four more divergences. Two of them this plan closes; two it records and leaves.

| Divergence | Source | Here | Disposition |
|---|---|---|---|
| a turn budget is passed | **none** -- `dispatch.md:96` names only `run.py --timeout <T>` (dev 3600s, other roles 900s, warmup 120s), and `exit 124` is the cycle failure | `--max-turns` derived from the effort, on the `claude` provider only | **PR 8 removes it** |
| `internal` is an available tool | listed first in both sources' tool sets -- dispatch type 0, a nested subagent via the `Agent` tool | no such provider exists, and a Python driver has no `Agent` tool to build one on | **PR 1 rejects it by name** |
| reviewers and rechecks run concurrently | "dispatch ALL concurrently in one batch" (`worker.md`, *Multi-reviewer*), and since 0.24.1 a `bounded` recheck fans out "the same" way | the dev half dispatches them sequentially; the plan half already uses a `ThreadPoolExecutor` | **PR 9 closes it** |
| a role's session is warmed and resumed | warmup once before cycle 0, then `--resume`/`--conversation` per cycle | single-shot everywhere, no warmup | **decided to restore; `docs/plans/01-2-session-reuse.md` implements it** |

**The turn budget is a the former framework inheritance, not a dev-ralf one.** `agent/budget.py`'s own docstring
says so: "the former framework never let a role declare a turn budget directly. What actually computed one …
was the claude adapter's own formula: `max_turns = effort_base_turns[effort] * scope_multipliers[scope]`."
The 23-turn review death that formula produced is a the former framework incident. Plan 01's `turn-budget` chose
option (i), "pass an explicit per-role value", because at the time the conservative move was to
preserve the effective values while removing the multiplication -- not to match dev-ralf, whose own
option was (ii), "pass nothing and use the wall-clock limit only". PR 8 takes (ii).

**`internal` is not merely missing; it is unbuildable here.** dev-ralf's dispatch type 0 runs the
role as a nested subagent through the `Agent` tool, which exists because its orchestrator is an LLM
session. A Python driver has no such tool. This matters for the parser: `internal` is a value an
operator can legitimately copy out of a dev-ralf configuration -- dev-ralf's own CONDUCTOR-COLLAPSE
failure is about a role flag silently becoming `internal` -- so it has to be rejected with a sentence
that says why, not accepted and then failed at provider lookup with "unknown agent provider".

**The `claude` provider running on PIPE where the source uses `--pty` is not on this list, because it
is a decision and not a drift.** Preferring PIPE and turning PTY on only where a tool requires it was
chosen deliberately, on the former framework's own precedent -- not one of its adapters opens a PTY -- and plan
01 PR 1 carries the measurement behind it: the source's reason for PTY is that `claude -p` buffers to
the end without one and a human needs `tail -f`, and this driver reads the artifact after the process
exits, so the reason does not transfer. `agy` and `cursor` still declare PTY here, so the mode stays
a per-provider fact exactly as the source treats it.

### Plan 01's decisions: what this plan changes, and what stands

**This plan is numbered `01-1` because it supplements plan 01 rather than standing beside it.** Its
whole subject is code plan 01 delivered, and its two revised answers are answers plan 01 asked. The
sibling `01-2` carries the third.

`docs/plans/01-native-agent-provider.md` is a completed plan -- all nine of its PR units are merged --
so it is an archive and **nothing in it is edited by this plan.** Its `## Open decisions (human)`
section stays exactly as written, including the entries whose answers are settled below. This section
is the record: where an answer now differs, it differs here, and plan 01 is read as the state at the
time it was written.

Five of plan 01's six entries were implemented on their stated default and are unchanged by this
plan. Verified against the code:

| Entry | Answer that shipped | Evidence |
|---|---|---|
| `guard-action` | (i) revert, then classify the dispatch `ERROR` | `worktree_guard.py`: "names three options; this module picks the first" |
| `provider-scope` | (i) all seven | seven modules under `agent/providers/` |
| `session-reuse` | (i) single-shot, no warmup -- **now superseded, see below** | no session flag in any provider; four docstrings say "single-shot" |
| `compile-plan-command` | **(iii)**, not the default (i) -- the name and surface stayed, only the internals became validation | `compile_to_legacy_plan` → `compile_plan_units`, `write_plan_yaml` deleted, command still `compile-plan` |
| `turn-budget` | (i) explicit per-effort literals | `agent/budget.py`'s five-key table |

Three of them are revised. Two are revised and implemented here; the third is revised here and
implemented by the plan that follows this one.

**`session-reuse`: (i) → (iii).** Plan 01 left session reuse out and kept single-shot, on the grounds
that this project reassembles the whole context into the prompt every cycle so there is no live
session to resume. The port sources do warm a session once before cycle 0 and then resume it every
cycle, and doing the same is now decided -- for every tool that has a session concept, with `ocr`
exempt because it genuinely has none (it re-diffs `origin/main..HEAD` fresh each cycle and there is no
conversation to resume). One thing that made this look larger than it is: dev-ralf keeps the
`ONE-SHOT. This session cannot be woken again.` clause in its COMMON block **while** resuming
sessions -- the clause bounds a single dispatch, not the conversation -- so `role_preamble` does not
change. The work is provider session flags, a warmup stage, and somewhere to persist the ids, and it
lands in `docs/plans/01-2-session-reuse.md` rather than here.

**`turn-budget`: (i) → (ii).** Plan 01's own option (ii) is "pass nothing and use the wall-clock limit
only", with the stated reason that dev-ralf does that. Neither source passes a turn budget -- a search
of both `dispatch.md` files for `max-turns`, `max_turns`, and `turn budget` returns nothing, and the
only limit either applies is `run.py --timeout <T>`. Option (i) was the conservative choice at the
time, preserving the former framework's effective values while deleting its multiplication; it was not a parity
choice. **PR 8 takes (ii).** Note also that the entry's prose says "per-role" while the implementation
keys on effort, and taking (ii) retires that mismatch along with the table.

**`retry-policy`: still defaulted in code, and none of its three options is the source's rule.** The
entry is the one plan 01 left genuinely open -- `DEFAULT_MAX_RETRIES = 0`, which
`docs/ARCHITECTURE.md` labels "defaulted to no retry pending that decision". Reading `worker.md:129`
shows why no option fits: dev-ralf **does** retry, three attempts total with a short backoff, bounded
per role and ending in an `INCONCLUSIVE` abort. Option (i) reads "no retry -- the same as dev-ralf",
and that attribution is simply wrong; options (ii) and (iii) each allow one retry, which is also not
three. **The answer adopted here is a fourth shape**, and it is what PR 4 and PR 6 implement:

- the global default stays `0` -- there is no project-wide retry constant in either source either,
  and the mechanism is a call-site opt-in
- a call site that has classified a dispatch `INCONCLUSIVE` retries the same role on the same input
  up to **three attempts total**, with a short backoff between
- exhausting them aborts with `role_status: INCONCLUSIVE` and the last failure named
- an exhaustion marker, or a second consecutive empty-or-garbled stream on one role, never enters
  that path at all -- it is the hard blocker, immediately

**`internal` is outside `provider-scope`'s answer rather than a violation of it.** Plan 01's entry
enumerated seven providers and `internal` was not among them, so shipping seven satisfies it. But
both sources list `internal` first in their tool sets, and an operator can copy it out of a dev-ralf
configuration, so this plan records why it can never exist here -- a Python driver has no `Agent`
tool -- and PR 1 rejects it with that sentence rather than as an unknown name.

### The incident, layer by layer

The target repository's `.reasona/reasona.yaml` carries, under `plan-models:`, a line written by
analogy with the `dev-models:` line directly above it -- and both are transcriptions of the
operator's live environment variables:

```yaml
dev-models:
  review: claude:opus:high,ocr                                        # dispatches two reviewers
plan-models:
  review: codex:gpt-5.6-sol:high,omp:opencode-zen/x-preview-f-free:max  # intended: two reviewers
```

The analogy is sound; the implementation breaks it. On the plan side the string splits on `:` into
five segments, the parser keeps three and discards the rest, and the third becomes the effort:

```
('codex', 'gpt-5.6-sol', 'high,omp')
  -> codex exec ... -c model_reasoning_effort=high,omp --json <prompt>
  -> 400, the value is not in the enum
  -> no artifact file
  -> dispatch_role() returns "[dispatch failed] exit=… stderr_tail=…"
  -> parse_review_result() finds no block
  -> ReviewResult(verdict="FAIL", blocking=["result block missing or unparseable"], parsed=False)
  -> make_key(...) -> 'plan-level|block-missing-or-result-unparseable'
  -> escalation drop writes it into `## Open decisions (human)`
```

A tool failure arrived at the human as a plan defect to decide. Two things had to be missing for
that to happen. `ReviewResult.parsed` exists to distinguish "no answer" from "a FAIL answer" and is
**read nowhere in the package** -- only in three test assertions. And the plan half has no
`INCONCLUSIVE` state to route the failure into, so `FAIL` plus a synthetic blocking line was the
only shape available to it.

### Everything nothing was checking

The bad effort value was only discoverable at the remote API because no layer validates a spec:

- An unknown effort reaches argv unchecked. The one place that knows the effort vocabulary,
  `agent/budget.py`'s `turn_budget()`, deliberately swallows an unrecognized value -- its own
  comment says "an operator typo in `.reasona/reasona.yaml` should get a usable, middling budget,
  not a crash" -- and returns 50 turns.
- Segments past the third are dropped without an error.
- `config_file.model_for()` returns `None` for any value that is not a `str`, so writing the list as
  a YAML list is read as "not configured" and resolution falls to the hardcoded default. Measured:
  a two-element YAML list yields one reviewer, `claude/opus/high`, `source='default'`. A codex
  reviewer was requested and claude ran, silently.
- `recheck: claude:sonnet:high,ocr` in the same file parses to `ocr=True`, and no code on the
  recheck path reads that field. The second reviewer is dropped in silence.

### Two consequences worth stating separately

**Multiple reviewers are unreachable from the config file.** Repeated `--review` flags work
(verified: two reviewers, `codex/gpt-5.6-sol/high` and `omp/opencode-zen/x-preview-f-free/max`), and
the env var comma-splits and works. Only the config-file path -- the one an operator actually
edits -- cannot express it.

**The OCR reviewer's model cannot be set.** `pr_cycle.py` synthesizes
`ResolvedModel(model="default", adapter="ocr", effort="high")` and the provider emits `--model` only
when the model is neither empty nor `"default"`. The source passes `${model:+--model "$model"}`, so
`ocr:claude-opus-4-6` is a legal spec there. Here there is no path for that value to arrive.

### What this plan does not adopt

- Multiplicity stops at `review` and `recheck` (`multi-roles`, decided (ii)). `bugbot`,
  `compliance`, `dev_escalation`, and `final_audit` stay single, as they are in both sources, and a
  comma written in one of them becomes a rejected spec rather than a silently dropped entry. Both
  list-shaped roles match `dev-ralf` 0.24.1 exactly, which marks `--review` and `--recheck`
  repeatable, comma-splits both env vars, and carries `executors.reviews[]` and
  `executors.rechecks[]` as sibling lists.
- No per-tool effort **value** table is built. Which literals a tool accepts is the tool's own
  business (`effort-validation`, decided (iii)); a transcribed copy here would become a gate that
  rejects a legal value as soon as a tool adds one. What this project does hold is the structural
  fact of whether an agent has an effort parameter at all, because an effort written for an agent
  with no such parameter is an operator error worth naming rather than ignoring.
- Session reuse is **decided to be restored** -- plan 01's `session-reuse` is superseded, its option
  (iii) taken, so the source's warmup and `--resume` machinery comes back for every tool that has a
  session concept, with `ocr` exempt because it has none. It is not implemented here:
  `docs/plans/01-2-session-reuse.md` owns it. Parity in *this* plan is about **how a spec is read and
  how a dispatch's outcome is classified**, and folding a third axis in would blur the rollback unit
  of all eight units below.
- The concurrency change is not folded into the unit that rewrites the dispatch loop. Plan 01 PR 5
  deferred it because "doing the conversion and a concurrency change together would hide the cause of
  a regression", and that objection is honoured by making it PR 9 -- a separate unit on top of PR 5 --
  rather than by leaving it undone.
- The PIPE-first execution mode is not revisited. It is a standing decision with the former framework's own
  adapters as precedent and plan 01 PR 1's measurement behind it, not an artifact.

### Execution order

PR 1 and PR 4 are the two roots and carry no dependencies -- one is the grammar, the other is the
dispatch-boundary classification. PR 2 and PR 3 convert the two resolvers off PR 1 independently.
PR 5 needs both PR 2's resolved shape and PR 4's classification; PR 6 and PR 8 need only PR 4. PR 7
documents what the seven settle.

## PR 1: Add the shared model-spec parser and config reader

**Items**:
- [ ] Create `reasona/model_spec.py` as the single authority for the
      `agent[:model[:effort]]` grammar. Both resolvers consume it; neither keeps a copy. Two copies
      is what let the two halves diverge into different defects on the same string.
- [ ] `parse_spec(raw)` returns the three fields with the **first segment as the agent**. An omitted
      or empty segment comes back empty, not defaulted -- filling defaults is the caller's job,
      because the fallback differs per role and per half.
- [ ] Reject a fourth segment. `a:b:c:d` is an error naming the offending string, not three fields
      and a silent discard.
- [ ] Reject an unknown agent name against the set this driver can actually dispatch (`claude`,
      `codex`, `agy`, `cursor`, `opencode`, `omp`, `ocr`). The error says which role the spec came
      from, so the operator does not have to guess which line of the config file is wrong.
- [ ] Reject `internal` with its own sentence, not as an unknown name. It is a legitimate value in
      both port sources -- dispatch type 0, a nested subagent through the `Agent` tool -- and an
      operator can copy it straight out of a dev-ralf configuration. This driver has no `Agent` tool,
      so the message says the executor does not exist here rather than that the name is unrecognized.
- [ ] `split_specs(raw)` splits a comma-separated list into specs, trimming whitespace and dropping
      empty entries. This is the only place the comma is interpreted, for flags, env vars, and
      config files alike.
- [ ] Declare, per agent, **whether it has an effort parameter at all** -- a seven-entry boolean, not
      a vocabulary. `cursor` and `ocr` have none; the other five do. This is the only per-tool fact
      this module holds.
- [ ] Reject an effort segment written for an agent that has no effort parameter, naming the agent
      and the role (`effort-validation` decided (iii) with this addition). The port source silently
      ignores that segment; this project does not, because a configured value that changes nothing is
      the same silence this plan exists to remove.
- [ ] Do **not** validate the effort *value* against any list. The tool owns its own vocabulary
      (`effort-validation`, decided (iii)) and a transcribed copy of it here would become a gate that
      rejects a legal value the moment a tool adds one upstream -- the same second-implementation
      drift `gh-plan`'s byte-counting `T2` already demonstrated once.
- [ ] Leave the effort empty, rather than filling a role default, when the agent has no effort
      parameter. A default filled in here would be indistinguishable from an operator-written segment
      at the point the rejection above is decided.
- [ ] Add `config_file.model_specs_for(role, cfg, *, models_key)` returning a list of raw spec
      strings. A `str` value is comma-split; a `list` value is taken element-wise; any other type is
      an error naming the role and the type found.
- [ ] Leave `config_file.model_for()` in place and unchanged. PR 2 and PR 3 move their call sites
      over; removing it in the same PR would put this unit on the critical path of both.

**Design / cross-PR notes**: the new module sits at the package top level, next to
`role_preamble.py`, for the same reason that one does -- `reasona/plan/` uses it, and `plan/`
importing something under a dev-only subpackage would invert the layering.

`parse_spec` returning empty fields rather than defaults is the property that makes `claude::medium`
work end to end. The providers already drop a flag whose value is empty, which is
`${model:+--model "$model"}` expressed in Python; the resolver must therefore be able to hand them an
empty model rather than substituting a fallback that the operator explicitly declined to give.

The error type is one exception class for every rejection here. A caller that wants to report "which
config line" needs the role name and the raw string, and both are in the message; splitting this into
an exception per rejection kind would give call sites a taxonomy none of them branch on.

**The has-effort table is pinned by a test, not by trust.** It duplicates a fact the providers
already encode in their `build_command()`, and this module cannot import them -- `reasona/plan/`
consumes this module, so a dependency on `reasona/agent/providers/` would stand the layering on
its head, the same reason `role_preamble.py` does not move under `agent/`. A boolean per agent is
small enough to restate; the test that drives every provider with a non-empty effort and asserts the
table agrees with whether the value reached the argv is what keeps the two from drifting.

`split_specs` does not split inside a list element. A list element is one spec, so `["a", "b,c"]` is
two entries and the second is a malformed spec, not two specs (`config-list-form`, decided (i)). A
nested separator has no unambiguous reading and nothing needs one.

**Tests (positive + negative)**: every documented form parsing to the right triple -- `claude`,
`claude:sonnet`, `claude:sonnet:medium`, `claude::medium`, `ocr`, `ocr:claude-opus-4-6`, and a model
id containing a slash (`omp:opencode-zen/x-preview-f-free:max`); `split_specs` returning two specs
for `claude:opus:high,ocr` and one for a single spec; whitespace around a comma tolerated;
`model_specs_for` returning the same list for the comma string and for the equivalent YAML list; the
has-effort table agreeing with every provider's actual argv, driven from the provider registry so a
new agent cannot be added without a row. On the negative path: a fourth segment rejected; an unknown
agent rejected with the role name in the message; `internal` rejected with a message naming the
missing nested-subagent executor rather than an unknown-name message;
`ocr:claude-opus-4-6:high` and `cursor::high`
rejected for carrying an effort segment the agent has no parameter for, while bare `ocr` and
`ocr:claude-opus-4-6` pass; an effort value no tool recognizes (`high,omp`) parsing without
complaint, because the value is the tool's business; `model_specs_for` rejecting an int, a dict, and
a list containing a non-string; a list element containing a comma rejected as a malformed spec rather
than split; an empty string and a bare `,` yielding an empty list rather than a spec with empty
fields.

**Rollback**: one new file plus one additive function on an existing module, with no call sites yet,
so reverting is one commit.

## PR 2: Move dev-side model resolution onto the parser

**Items**:
- [ ] Replace `_split_composite()` in `reasona/model_config.py` with `model_spec.parse_spec()`.
      Delete the local copy.
- [ ] Fill each field's fallback from the role defaults **only where the parsed field is empty**, and
      apply that to the agent and the effort. Do not substitute a fallback model for an empty model
      segment -- an empty model is the operator asking for the tool's own default.
- [ ] Delete `ResolvedModel.ocr` and the `,ocr` interpretation. Under the grammar, `ocr` is an agent
      name and a comma-separated entry is another reviewer, so there is no marker left to carry.
- [ ] Delete `review_ocr_requested` from `resolve_all()`'s result. PR 5 removes its only consumer;
      this PR removes the producer and PR 5 the consumer, in that order, which `depends_on` enforces.
- [ ] Make `resolve_review_list()` produce the full list from whichever layer wins, config file
      included -- `model_specs_for()` on the project layer, then the global layer, then the default.
      Today the config-file branch returns one element regardless of what the file says.
- [ ] Give `recheck` the same list resolution as `review` (`multi-roles`, decided (ii)) --
      `resolve_all()` gains a `"recheck_all"` alongside the existing `"recheck"`, mirroring
      `"review"`/`"review_all"` exactly.
- [ ] Reject a comma in every other role -- `dev`, `bugbot`, `compliance`, `dev_escalation`,
      `final_audit` -- naming the role. Those are single in both sources, and a comma there is an
      operator writing a list where none is read.
- [ ] Keep `resolve_all()`'s `"review"` key as the first resolved reviewer and `"review_all"` as the
      full list. Every other call site reads `"review"`, and changing that here would widen this PR
      into all of them.
- [ ] Report a rejected spec with the role name, the raw string, and which layer it came from
      (flag / env var / project config / global config). The layer is the half of the message that
      tells an operator which file to open.

**Design / cross-PR notes**: this is where the incident's silent wrong-agent dispatch is closed.
`claude:opus:high,codex:gpt-5.6-sol:max` currently resolves to one claude reviewer plus a synthesized
OCR reviewer, with the codex spec never read; afterwards it resolves to the two reviewers written.

`ResolvedModel.ocr` cannot be deprecated in place rather than deleted. Its meaning was "a comma is
present", and under the grammar a comma no longer says anything about OCR, so a field kept for
compatibility would carry a value no caller could interpret correctly.

**Tests (positive + negative)**: a bare `codex` resolving to the codex agent with an empty model,
not to claude with the model `'codex'`; `claude::medium` resolving to an empty model and effort
medium; `claude:opus:high,ocr` resolving to two reviewers whose second is the `ocr` agent;
`claude:opus:high,codex:gpt-5.6-sol:max` resolving to claude and codex; the same list arriving
identically from a repeated flag, from the env var, and from the config file, as a comma string and
as a YAML list; the priority chain unchanged (flag beats env beats project beats global beats
default); `recheck: claude:sonnet:high,ocr` resolving to two specs and appearing as `recheck_all`. On
the negative path: a four-segment spec rejected with the layer named; an unknown agent rejected;
`ResolvedModel` no longer carrying an `ocr` attribute; `resolve_all()` no longer returning
`review_ocr_requested`; a comma in `dev`, `bugbot`, `compliance`, `dev_escalation`, or `final_audit`
rejected with the role named; an effort segment on `ocr` or `cursor` rejected while the same spec
without it resolves.

**Rollback**: one module and its tests. Reverting restores the previous resolution, and PR 5 is not
yet merged, so nothing downstream depends on the removed keys.

## PR 3: Move plan-side model resolution onto the parser

**Items**:
- [ ] Replace `_split_composite()` in `reasona/plan/model_config.py` with
      `model_spec.parse_spec()`. Delete the local copy. This is the copy that produced the effort
      `'high,omp'`.
- [ ] Apply the same empty-field fallback rule as PR 2: agent and effort fall back, an empty model
      stays empty.
- [ ] Make `resolve_review_list()` read the config-file layer through `model_specs_for()` so a
      comma-separated string or a YAML list under `plan-models: review:` produces one reviewer per
      entry. Today only the flag list and the env var do.
- [ ] Reject a comma in `dev` and `final_audit`, naming the role. `review` is the only plan-side role
      that takes a list (`multi-roles`, decided (ii); this half has no `recheck`).
- [ ] Report a rejected spec with the role, the raw string, and the layer, matching PR 2's message
      shape. The two halves share one config file, so an operator reading an error should not have
      to tell which half produced it from the wording.
- [ ] Leave `independence_warning()`'s logic alone. It compares resolved adapters, and it keeps
      working once the list is resolved correctly -- in fact it starts working, because until now a
      two-reviewer config resolved to one reviewer and there was nothing to compare.

**Design / cross-PR notes**: this unit and PR 2 are deliberately separate despite making the same
change, because the two modules have disjoint role vocabularies, different env-var namespaces, and
different defaults. A single shared resolver was considered and rejected in Appendix A of
`docs/ARCHITECTURE.md` for those reasons; nothing here revisits that. What is shared is the grammar,
and PR 1 is where it now lives.

The plan half has no OCR concept at all, so it has nothing corresponding to PR 5's first half. Its
comma bug was pure loss: the segments after the first comma were never interpreted by anything.

**Tests (positive + negative)**: the exact incident string
`codex:gpt-5.6-sol:high,omp:opencode-zen/x-preview-f-free:max` in the config file resolving to two
reviewers with efforts `high` and `max`, and no effort containing a comma; the same list from the env
var and from repeated flags giving an identical result; a YAML list form giving the same; a bare
`codex` resolving to the codex agent; `claude::medium` keeping an empty model. On the negative path:
the four-segment form rejected instead of truncated; an unknown agent rejected; a non-string,
non-list config value rejected rather than read as absent, so a codex reviewer never silently
becomes the default claude one; a comma in `dev` or `final_audit` rejected with the role named;
`_split_composite` no longer present in the module.

**Rollback**: one module and its tests, no other unit's files. Reverting restores the previous
resolution.

## PR 4: Detect model unavailability at the dispatch boundary

**Items**:
- [ ] Classify every dispatch's outcome in `reasona/agent/dispatch.py` into one of the source's
      three kinds instead of returning only an exit code and an stderr tail. The caller currently has
      to infer the kind from an exit code and the absence of a file, and both halves infer it
      differently.
- [ ] Scan the raw log for the exhaustion and auth markers `worker.md` names, verbatim:
      `out_of_credits`, `"overageStatus":"rejected"`, `overageDisabledReason`, `usage limit`,
      `rate limit`, `quota`, auth `401`, auth `403`. Treat an essentially-empty log (a size floor,
      not zero, since a done-marker line is always written) as the same signal.
- [ ] Count consecutive empty or unparseable dispatches **per role**, keyed the way the run's own
      ledger already keys a role, and surface the count with the classification. Two in a row on one
      role is the source's own second trigger for model unavailability.
- [ ] Return the classification as data. This module decides **what happened**, never what the run
      should do about it -- the disposition belongs to PR 5 and PR 6, which have the cycle budgets
      and the reviewer sets in hand.
- [ ] Never change the model on any path, retry included. `run_role_with_retry()` already passes the
      resolved string through unchanged on every attempt; this unit adds nothing that could.
- [ ] Carry the matched marker text verbatim in the classification. `worker.md` requires the surfaced
      error to be the tool's own words, and a paraphrase is what makes an operator re-run the
      dispatch to see what really happened.
- [ ] Keep `DEFAULT_MAX_RETRIES` at 0 -- neither source has a project-wide retry constant, and a
      retry is something a caller opts into once it has classified the failure.
- [ ] Add a short backoff between attempts in `run_role_with_retry()`. It currently re-runs
      immediately, which meets a rate limit with the same rate limit; `worker.md:129` specifies
      "short backoff between". The delay is a module constant, not a per-call argument -- no caller
      has a reason to tune it.

**Design / cross-PR notes**: this is the unit that closes the half of CREDIT-BURN the native-provider
migration left open. `docs/ARCHITECTURE.md` §3.6 cites CREDIT-BURN as a reason to build a dispatcher
here, and the reasoning holds for the half it addressed -- there is no model-escalation path in this
code, so the original defect cannot recur. But nothing here notices an exhausted credential either,
so a run spends its whole stage budget re-dispatching against a model that will not answer, and the
operator sees a budget exhaustion rather than an auth failure. The marker scan is what turns the
second into itself.

The classification lives at the dispatch boundary rather than in each half's parser because the
evidence lives there. The markers are in the raw log, which only this module has a path to; by the
time either half's RESULT parser runs, all it has is an absent block.

Both halves consume this in their own unit (PR 5, PR 6) rather than here, so this unit adds no call
sites and can be reverted alone.

**Tests (positive + negative)**: a normal dispatch classified as a normal completion; a log carrying
each of the named markers classified as model-unavailable with that marker's text returned verbatim;
an essentially-empty log classified the same; a first empty dispatch on a role classified transient
with a count of 1, and a second consecutive one classified model-unavailable with a count of 2; the
counter keyed per role, so an empty on one role does not advance another's; a role that answers
resetting its own count; a backoff observed between two attempts of `run_role_with_retry()` rather
than an immediate re-run. On the negative path: a marker appearing inside a role's own report text
rather than as a tool error not classified as unavailability (the scan reads the raw stream, not the
artifact); the model string identical across a retry; `DEFAULT_MAX_RETRIES` still 0 so an
un-opted-in caller runs exactly once; a non-zero exit with a well-formed artifact still classified a
completion, preserving `run_role()`'s existing behaviour; no disposition decided in this module --
the classification is returned and nothing in it halts a run.

**Rollback**: one module and its tests, no consumers. Reverting is one commit and returns both halves
to inferring the kind themselves.

## PR 5: Retire the OCR path and dispatch reviewer lists

**Items**:
- [ ] Remove the synthesized `ResolvedModel(role="ocr_reviewer", model="default", adapter="ocr",
      effort="high", source="review:,ocr")` from `pr_cycle.py` and the `review_ocr_requested` branch
      that guards it.
- [ ] Dispatch every element of `review_all` through the one existing loop. An `ocr` reviewer becomes
      an ordinary element carrying whatever model the operator wrote, which is what makes
      `ocr:claude-opus-4-6` take effect.
- [ ] Keep the label scheme stable for the roles that already have one. A reviewer whose agent is
      `ocr` keeps the `ocr_reviewer` label and the `ocr_reviewer` role name, because
      `finding_adapter` branches on that role when it reads ocr's JSON output rather than a
      `VERDICT:` block, and `cycles.jsonl` rows recorded under the old name have to stay comparable.
- [ ] Record the resolved model in `cycles.jsonl` for an ocr reviewer instead of the literal
      `"default"`. The existing rows say `model: "default"`, which is the hardcode's fingerprint and
      tells a later reader nothing about what actually ran.
- [ ] Dispatch the bounded recheck from `recheck_all` the same way (`multi-roles`, decided (ii)).
      `pr_cycle.py:839` reads `resolved["recheck"]` and dispatches one; it becomes the same loop the
      review cycle uses, with the same `merge(...)` over the results, and a single configured
      recheck reviewer degenerates to the one-dispatch case automatically. The recheck cycle already
      has its own budget and gate, and neither changes -- only the number of dispatches feeding one
      merged verdict.
- [ ] Consume PR 4's classification. A model-unavailable classification -- marker matched, or the
      second consecutive empty on that role -- aborts the unit at once with the role, the resolved
      `agent:model:effort`, and the verbatim marker, and never re-dispatches. A transient
      classification keeps its existing route: `RoleStatus.ERROR` through `cycle_gate`, retried
      within the stage budget.
- [ ] Leave the merge unchanged for the completion path. Every dispatched reviewer's result already
      flows into one `merge(...)` call and then into the single dev fix prompt; an ocr reviewer
      joining the same fan-out is what it was already doing, minus the special case.
- [ ] Record the dispatched reviewer set per cycle in `cycles.jsonl`, and record when it is smaller
      than the resolved set. A merged verdict over two reviewers and the same verdict over one are
      not the same evidence, and today nothing distinguishes them after the fact.

**Design / cross-PR notes**: the OCR special path was never in the port source -- it is an artifact
of reading `,ocr` as a marker. Removing it deletes a branch rather than adding one, and the behaviour
an operator sees for the existing `claude:opus:high,ocr` config is unchanged: two reviewers
dispatched, both results merged. What changes is that the second reviewer's model becomes settable
and a second reviewer that is not ocr stops being replaced by one.

`role="ocr_reviewer"` staying a distinct role name is not a leftover of the special case. ocr returns
a JSON object rather than a RESULT block, so something downstream has to know which parser to use,
and the role name is where that is already keyed.

**Both fan-outs stay sequential in this unit, and PR 9 makes them concurrent.** `dev-ralf` dispatches
a reviewer set concurrently, and since 0.24.1 it says a `bounded` recheck fans out "the same" way.
This unit gives both roles a list and one merged verdict over the existing sequential loop; PR 9
changes how that loop runs. They are split because plan 01 PR 5's reason for deferring concurrency --
"doing the conversion and a concurrency change together would hide the cause of a regression" --
applies to a parsing change just as it did to the provider conversion, and a split keeps each
revertible on its own.

This half already has the transient half of the source's contract -- `RoleStatus.ERROR` for a
dispatch with no artifact, and `RoleStatus.INCONCLUSIVE` for a verification failure, with
`parse_ocr_result` mapping a non-empty `failed[]` to the latter. What it lacks is the hard blocker,
and that is the only disposition this unit adds.

**Tests (positive + negative)**: `claude:opus:high,ocr` dispatching two reviewers and merging both,
with the ocr one labelled `ocr_reviewer`; `ocr:claude-opus-4-6` reaching the provider with
`--model claude-opus-4-6` in its argv; a two-reviewer config with no ocr entry dispatching no ocr
reviewer; `cycles.jsonl` recording the resolved model for the ocr row; `recheck_all` with two specs
dispatching two rechecks and merging them; a transient classification still routing through
`cycle_gate` and consuming stage budget as before. On the negative path: no reference to
`review_ocr_requested` left in the module; a reviewer list containing only `ocr` dispatching exactly
one reviewer; the merged verdict for an ocr-plus-claude cycle identical to what the special path
produced for the same inputs, so this is a refactor and not a behaviour change; a model-unavailable
classification aborting the unit with the marker in the reason and no further dispatch of that role;
the model never swapped on that path; a cycle whose dispatched set is smaller than its resolved set
recorded as such rather than logged as a complete cycle.

**Rollback**: one module plus its tests. Reverting reinstates the special path, which requires PR 2's
removed keys, so PR 2 and PR 5 revert together.

## PR 6: Bring the plan half to dev-ralf's failure contract

**Items**:
- [ ] Introduce `INCONCLUSIVE` to the plan half. It has no such state today --
      `grep -rn INCONCLUSIVE reasona/plan/` returns nothing -- which is why a dispatch failure
      had only `verdict=FAIL` plus a synthetic blocking line available to it. The dev half's
      `RoleStatus` is the shape to follow; the two halves should name the same state the same way.
- [ ] Consume `ReviewResult.parsed` and `DevResult.parsed`. A missing or unparseable block is not a
      verdict; it is the absence of one, and the two must not arrive at the caller in the same shape.
- [ ] Never turn a dispatch failure into a `Finding`. Today `parse_review_result()` emits
      `blocking=["result block missing or unparseable"]`, `make_key()` turns it into
      `plan-level|block-missing-or-result-unparseable`, and the escalation drop writes it into the
      plan's `## Open decisions (human)` as something for a human to decide. That path has to be
      closed at its head, and `worker.md:105`'s rule -- "not a finding" -- is the standard.
- [ ] Do not dispatch dev on an inconclusive cycle. `worker.md:113`: "`gate=INCONCLUSIVE` → do NOT
      dispatch dev; retry the inconclusive role(s)." A fix cycle spent on a finding that came from a
      broken dispatch is a fix cycle spent on nothing.
- [ ] Retry an inconclusive role on the same input up to **three attempts total** with the model
      string untouched, by passing `max_retries=2` at `dispatch_role()`'s own call site. That is
      `worker.md:129`'s bound; `agent/dispatch.py`'s default stays 0, so nothing else in the project
      changes its retry behaviour.
- [ ] Abort with `role_status: INCONCLUSIVE` when the three attempts are spent, naming the role and
      the last failure -- the source's own `error="<role> INCONCLUSIVE after 3 attempts: <last
      failure>"` shape. This is an inconclusive abort, distinct from the hard blocker below.
- [ ] Escalate to a hard blocker on PR 4's model-unavailable classification -- an exhaustion or auth
      marker, or the second consecutive empty-or-garbled stream on that role. Stop the run, name the
      role, the resolved `agent:model:effort`, and the verbatim marker, and never swap the model.
      This path never routes through the retry above, per `worker.md:129` item 3.
- [ ] Mark the cycle's own record with the reviewer set that actually answered, so a `CONVERGED`
      outcome reached on a reduced set is never indistinguishable from one reached on the full set.
      The report's outcome line carries the same mark.
- [ ] Add the resolved spec to the run's own diagnostics so every message above can name it.

**Design / cross-PR notes**: the dev half already has `INCONCLUSIVE`, and its docstring cites
`worker.md`'s rule by name -- "any non-empty `failed[]` is a verification failure (INCONCLUSIVE),
never a synthetic finding -- this was the actual bug in the pre-renewal contract". The plan half was
ported without it. So this unit is not a new design; it is the same port, done.

**The disposition after a failed dispatch went through two revisions, and the second one is the
source's.** `dispatch-failure-disposition` was first answered "retry once, then proceed on whichever
reviewers answered". Reading `worker.md:113` showed the source escalates rather than relaxes at that
point, so the answer became "retry once, then halt". Reading `worker.md:129` then showed that the
bound is not one retry at all: the healthy-but-unparseable case gets **three attempts with a short
backoff** and ends in an inconclusive abort, while the empty-or-garbled-twice case is a separate
trigger that aborts as CREDIT-BURN and never enters the retry path. This unit implements both, split
by trigger. The two earlier answers each collapsed the two rules into one.

The reduced-set marking items stay regardless of that, because a reviewer can be absent for reasons
short of either abort -- a resolved list of two where one returned a clean report with no findings,
for instance -- and that case should still be legible after the fact.

Retry belongs at this call site rather than in `agent/dispatch.py`'s default because a retry is only
correct once the failure has been classified, and the classification arrives here. Neither port
source has a project-wide retry constant either; dev-ralf's retry is a role-level rule in
`worker.md`, not a dispatcher setting.

**Tests (positive + negative)**: a reviewer whose dispatch produced no artifact classified
inconclusive, not as a verdict, and dev not dispatched for that cycle; the role retried on the same
input to a maximum of three attempts with the identical model string; a reviewer that returned a
well-formed `VERDICT: FAIL` still producing findings exactly as before; `parsed` true for a parseable
block and false for a missing one, and the caller branching on it; an inconclusive role that answers
on its second or third attempt continuing the cycle normally. On the negative path: no `Finding`
created with the text `result block missing or unparseable`; `make_key` never invoked for a dispatch
failure; the plan file gaining no `## Open decisions (human)` entry as a result of a dispatch
failure; three spent attempts aborting with `role_status: INCONCLUSIVE` and the last failure named,
not with a verdict; an exhaustion marker halting the run at the first dispatch with the role, the
resolved spec, and the verbatim marker in the reason and **no** retry attempted; a second consecutive
empty-or-garbled stream on one role halting the same way even with no marker present; the model never
swapped on any of those paths; a `CONVERGED` outcome reached on a reduced reviewer set never
rendering identically to one reached on the full set.

**Rollback**: two modules and their tests. Reverting restores the previous behaviour, in which a
dispatch failure becomes a finding -- so this unit is the one to revert last if the run has to be
restored to a known state.

## PR 7: Document the model-spec grammar and failure contract

**Items**:
- [ ] State the grammar in `README.md` where the config file is first introduced:
      `agent[:model[:effort]]`, trailing segments omittable, an empty middle segment allowed and
      meaning the tool's own default, and a comma separating a list.
- [ ] Give `docs/INSTALL.md` the worked forms rather than a grammar alone -- `claude`,
      `claude:sonnet`, `claude:sonnet:medium`, `claude::medium`, `claude:opus:high,ocr`,
      `ocr:claude-opus-4-6` -- and name the two roles that accept a list, `review` and `recheck`,
      with a note that a comma elsewhere is an error.
- [ ] Carry the per-tool effort table into `docs/INSTALL.md`: which flag each agent maps the effort
      segment to, and that `cursor` and `ocr` have none, so writing one for them is rejected. State
      that the accepted **values** are the tool's own and are not validated here, so an operator
      checks the tool's documentation for them rather than this table.
- [ ] Document the failure contract split by trigger, not as one rule: an inconclusive dispatch is
      retried on the same input to three attempts with a backoff and then aborts as inconclusive; an
      exhaustion or auth marker halts the run at once with the tool's own words; a second consecutive
      empty-or-garbled stream on one role is the same unavailability and also skips the retry. Say
      explicitly that the model is never swapped on any of them.
- [ ] Record which of plan 01's decisions this plan superseded and which stand, and that plan 01 is
      an archive that was not edited. A reader who finds `turn-budget` answered (i) there and (ii)
      here needs the ordering to be stated somewhere, and the archive is not the place to state it.
- [ ] Add a section to `docs/ARCHITECTURE.md` recording this incident: the specification, the two
      divergent copies of the parser, the exact string and the 400 it produced, and the laundering of
      a dispatch failure into an open decision. Note that the OCR special path was an artifact of
      misreading `,ocr`, so a later reader does not reintroduce it.
- [ ] Record in the same section that the native-provider migration closed one half of CREDIT-BURN
      and not the other -- no escalation path, but no exhaustion detection either -- and that PR 4 is
      where the second half landed. §3.6 cites CREDIT-BURN as a reason for the migration, and a
      reader who checks that claim should find the whole of it.
- [ ] Record what was verified against a real CLI rather than assumed -- `ocr review --help` offers
      `--model` and `--provider` and no effort flag -- and that the rest of the per-tool table is
      transcribed from the port source.

**Design / cross-PR notes**: the documentation lands last because the grammar and the contract it
describes are not settled until PR 2, PR 3, PR 5, and PR 6 agree on them. Writing it earlier would
put a second, drifting statement of the rules next to the code, which is the shape of the original
defect one level up.

`.reasona/reasona.yaml` in this repository needs no change -- its `plan-models: review` is a single
spec with no comma, which is why this repository's own `make-plan` runs never hit the defect. The
target repository's file is the one to correct, and that is an operator action on that repository,
not a change here.

**Tests (positive + negative)**: the full suite passing, since this unit changes documentation only.
For the documentation itself the check is correspondence: every form listed in `docs/INSTALL.md`
appears as a case in PR 1's parser tests, every agent in the effort table appears in the provider
tests with the flag named there, and every marker listed in the failure contract appears in PR 4's
tests. On the negative path: no form documented that the parser rejects, no agent documented as
accepting an effort segment that its provider drops, and no failure disposition documented that no
unit implements.

**Rollback**: documentation only, and no code path reads any of these files at runtime, so reverting
is one commit with no behavioural effect. The `docs/ARCHITECTURE.md` section is the one part worth
keeping even if the rest is reverted -- it is the record of why the OCR special path existed and why
it was removed, and losing it invites its return.

## PR 10: Bring the worktree guard to its step-scoped contract

**Items**:
- [ ] Move the guard from **per dispatch** to **per step**. `pr_cycle.py` captures and enforces
      around each individual `run_role()` call today; `dev-ralf` 0.25.0 makes one snapshot/check pair
      wrap a whole step -- one dispatch, or one concurrent batch sharing the worktree.
- [ ] Wrap these four steps, each with its own pair: the initial reviewer batch, the recheck batch
      whichever route it took, the bugbot+compliance batch, and `final_audit` as a single-role step.
- [ ] Treat a tripped step as untrusting **every** role in it, not one. The source's reason is that
      "there is no way to attribute a mid-batch write to one of N concurrently-running processes
      sharing the same worktree", so a violation makes the whole round's reports untrusted.
- [ ] Classify a tripped step `INCONCLUSIVE` rather than `ERROR`, and retry the same step under the
      three-attempt budget `docs/plans/01-1-model-spec-parser.md` PR 6 and PR 4 already establish.
      Exhausting it aborts the unit with the step named and the reason recorded.
- [ ] Extend the revert from `git reset --hard <captured HEAD>` to `reset --hard` followed by
      `git clean -fd`. Plain `-fd` without `-x`/`-X` never touches a `.gitignore`d path, so a
      per-worktree build directory survives -- and a read-only role that **created** a file is caught,
      which `reset --hard` alone leaves behind.
- [ ] Keep the role's own artifact out of scope, as it already is: `pr_cycle.run_role()` writes it to
      the top-level workdir's log directory by absolute path, outside the worktree, so neither
      `reset --hard` nor `clean -fd` can reach it.
- [ ] Keep `dev` and the escalated dev unwrapped. They are the roles that are supposed to write.

**Design / cross-PR notes**: this unit is a prerequisite for PR 9, not a companion to it. A
per-dispatch guard is correct only while the fan-out is sequential; the moment two read-only roles
share a worktree concurrently, one role's "after" snapshot contains the other's activity. The
consequences are not symmetric with an ordinary false positive: the first role to return triggers a
`reset --hard` **while the second is still running**, which deletes the working state of a role that
did nothing wrong. So the ordering is PR 5 → PR 10 → PR 9, and PR 9 is unsafe without this.

`INCONCLUSIVE` rather than `ERROR` revises plan 01's `guard-action`, which chose "classify the
dispatch `ERROR` and let `cycle_gate` handle it" at a time when the port source had no rule here at
all. 0.25.0 supplies one, and it reuses the state whose retry and abort semantics are already
written down. Plan 01 is an archive and is not edited; this is the record of the change.

**Tests (positive + negative)**: one snapshot/check pair per step rather than per dispatch, asserted
by counting captures across a two-reviewer cycle; a clean step passing through untouched; a step in
which any role wrote classified `INCONCLUSIVE` with every role in it untrusted; the same step retried
under the three-attempt budget and aborting on exhaustion; a created file removed by `clean -fd`; a
`.gitignore`d path surviving the revert; the role artifact surviving because it lives outside the
worktree; `dev` never wrapped. On the negative path: no `Finding` produced by a guard trip; a trip
never classified `ERROR`; `clean` never invoked with `-x` or `-X`; a single-role step still getting
its own pair rather than being skipped.

**Rollback**: two modules and their tests. Reverting restores the per-dispatch guard, which is
correct as long as PR 9 has not landed -- so PR 9 and PR 10 revert together.

## PR 9: Dispatch the reviewer and recheck fan-outs concurrently

**Items**:
- [ ] Dispatch every element of `review_all` at the same time rather than one after another. The
      order in which they start does not matter and nothing downstream depends on it.
- [ ] Dispatch every element of `recheck_all` the same way, which is what `dev-ralf` 0.24.1 specifies
      for a `bounded` recheck -- "the same fan-out as *Multi-reviewer (N ≥ 2)*".
- [ ] Wait for **all** dispatched roles to finish before merging. The merged verdict is the input to
      the dev fix prompt, and a merge over a subset is a different verdict; nothing may proceed on a
      partial fan-out.
- [ ] Keep `merge(...)` exactly as PR 5 leaves it, including the deterministic ordering of its
      inputs. Concurrency changes when a dispatch starts, not what the merged result contains -- the
      same reviewer set must produce the same merged verdict whether it ran in parallel or in
      sequence.
- [ ] Keep each dispatch's own log path and label. Two roles writing one path is the failure a
      concurrent fan-out invites, and the labels PR 5 settles already give each its own.
- [ ] Apply PR 4's model-unavailability classification per dispatch, and let PR 5's disposition
      handle it. A concurrent fan-out does not change what a failed dispatch means.
- [ ] Depend on PR 10's step-scoped guard rather than re-deriving it. Concurrency is only safe once
      one snapshot/check pair wraps the whole batch; a per-dispatch guard on a shared worktree
      misattributes one role's write to another and, worse, reverts the tree while a second role is
      still running.
- [ ] Leave the scan cycle (`bugbot` + `compliance`) as it is. Those are two distinct roles rather
      than a fan-out of one, and the source does not describe them as a concurrent batch.

**Design / cross-PR notes**: this is the unit plan 01 PR 5 deferred -- "doing the conversion and a
concurrency change together would hide the cause of a regression" -- and the deferral is honoured by
making it a separate unit rather than by not doing it. PR 5 builds the loop; this unit changes how
that loop runs, and reverting it leaves a working sequential fan-out.

The plan half already dispatches its reviewers concurrently, so this brings the dev half to the
behaviour the other half and both port sources already have. The dev half needs no per-reviewer
worktree for it: its reviewers share the unit's worktree by design, which is exactly why PR 10's
step-scoped guard has to land first.

Waiting for the whole fan-out is the property worth stating explicitly, because it is the one a
concurrent rewrite can lose by accident. The gate reads a merged verdict; a merge over whoever
answered first is a verdict about a smaller reviewer set, which is exactly the silent weakening
PR 5's reduced-set recording exists to make visible.

**Tests (positive + negative)**: two reviewers dispatched concurrently and both results present in
the merge; the merged verdict identical to what the same inputs produced sequentially; two recheck
reviewers dispatched concurrently and merged; each dispatch writing its own log path; a single
configured reviewer behaving exactly as before. On the negative path: the merge never running before
every dispatched role has finished; no shared log path between two concurrent dispatches; a failed
dispatch inside a concurrent fan-out classified and disposed of exactly as it is in a sequential one;
the scan cycle unchanged.

**Rollback**: one module and two test files. Reverting restores the sequential loop, which PR 5 built
and which stays correct on its own. PR 10's guard stays correct after this revert as well -- a
step-scoped pair around a single dispatch is the same check a per-dispatch pair was.

## PR 8: Drop the turn budget and keep the wall-clock limit

**Items**:
- [ ] Delete `reasona/agent/budget.py` and its test file. Neither port source passes a turn
      budget; the only limit either applies is `run.py --timeout <T>`, and this project already
      carries those exact values -- `ROLE_DISPATCH_TIMEOUT_SECONDS = 900`,
      `DEV_ROLE_DISPATCH_TIMEOUT_SECONDS = 3600`.
- [ ] Remove `max_turns=budget_mod.turn_budget(model.effort)` from `agent/dispatch.py` and the import
      that feeds it.
- [ ] Remove the `--max-turns` branch from the `claude` provider. It is the only provider that ever
      put the value in an argv; the other six accepted it and dropped it, so their behaviour does not
      change at all.
- [ ] Keep the wall-clock split exactly as it is. A dev-shaped role gets 3600s and every other role
      900s, and a timeout keeps reporting exit 124, which is the source's own cycle-failure signal.
- [ ] Leave `extra`'s pass-through mechanism in place. It carries `workdir`, `timeout_seconds`, and
      `background` for `ocr`; only the `max_turns` key goes.

**Design / cross-PR notes**: this closes a divergence whose cost was silent and whose origin was not
dev-ralf. `agent/budget.py`'s own docstring records the origin -- "the former framework never let a role declare
a turn budget directly. What actually computed one … was the claude adapter's own formula:
`max_turns = effort_base_turns[effort] * scope_multipliers[scope]`" -- and the 23-turn review death
that formula produced is a the former framework incident, not a dev-ralf one. Plan 01's `turn-budget` picked
option (i), preserving the effective values while removing the multiplication, because at that moment
the conservative move was to change nothing observable. Option (ii) in that same entry is "pass
nothing and use the wall-clock limit only", and its stated reason is that dev-ralf does exactly that.
This unit takes (ii).

**The cost was silent, and `effort-validation` made it reachable.** `turn_budget()` maps five keys --
`low`, `normal`, `medium`, `high`, `max` -- and returns 50 for anything else, on purpose: its comment
says an operator typo "should get a usable, middling budget, not a crash". But the port source's own
per-tool table admits values outside those five. `omp --thinking` accepts
`off|minimal|low|medium|high|xhigh|max|auto`. So `omp:<model>:xhigh` is a legal spec that the tool
runs happily and that silently receives **50 turns where `high` receives 100 and `max` receives
200** -- the operator asked for more reasoning and got a tighter cap. Deciding `effort-validation` as
(iii) means such values now reach the tool rather than being rejected, which turns a latent gap into
a reachable one. Removing the budget removes the gap instead of instrumenting it.

**Removing the cap does not remove a bound.** The bound on a runaway role is the wall clock, and it
is unchanged and identical to the source's. What goes away is a second axis that cut *before* the
wall clock and did so without saying so -- which is the shape of both the 23-turn death and the
`xhigh` case above.

**Tests (positive + negative)**: every provider's argv unchanged for a dispatch that previously
carried a turn budget, except that `claude`'s no longer contains `--max-turns`; the dev/review
wall-clock split still 3600s/900s; a timeout still reported as exit 124. On the negative path: no
module under `reasona/` referencing `turn_budget` or `--max-turns`; `omp:<model>:xhigh` and
`omp:<model>:auto` dispatching with no turn cap rather than a 50-turn one; a role that previously
died on `error_max_turns` within its wall-clock budget now running to completion or to the timeout,
with the timeout path still classified by PR 4 rather than silently.

**Rollback**: one deletion and two call-site removals. Reverting restores the file and both call
sites; because no other unit reads `budget.py`, it reverts alone.

## Open decisions (human)

- [key: multi-roles] Which roles accept a comma-separated list of specs.
  - Background: `dev-ralf` 0.24.1 makes `--recheck` **repeatable** with
    `$DEV_RALF_RECHECK_MODEL` comma-separated, alongside `--review`; its ledger carries
    `executors.rechecks[]` as a list beside `executors.reviews[]`, and a `bounded` recheck
    "dispatches ALL configured recheck reviewers concurrently -- same fan-out as
    *Multi-reviewer (N ≥ 2)*" and merges them with `finding_merge.py`. Before that release the
    recheck row was singular, which the source's author has since recorded as a defect in it. The
    operator's live `DEV_RALF_RECHECK_MODEL` is `claude:sonnet:high,ocr` and the target
    repository's config carries the same line -- which parses here today and is then dropped in
    silence. `bugbot`, `compliance`, `dev_escalation`, and `final_audit` remain single in both
    sources.
  - Options: (i) `review` only, and a comma in any other role is a rejected spec naming the role;
    (ii) `review` and `recheck`, matching the source's own two list-shaped roles; (iii) every
    non-dev role, going beyond the sources
  - decided: (ii) -- `review` and `recheck` take a list; every other role rejects a comma. This is
    **exact parity with `dev-ralf` 0.24.1**, not an extension: that release marks both flags
    repeatable, both env vars comma-split, and both ledger fields lists. PR 2 adds `recheck_all`
    mirroring `executors.rechecks[]`, PR 5 dispatches it, and PR 3 is unaffected (the plan half has
    no recheck role).
- [key: config-list-form] Which config-file spellings express a list.
  - Background: the comma string is what the env var documents and what operators have already
    written. A YAML list is the idiomatic spelling for a list in this file and is currently discarded
    without an error.
  - Options: (i) both, treated identically; (ii) comma string only, with a YAML list rejected as an
    explicit error; (iii) YAML list only, with a comma in the config file rejected and the comma
    reserved for the env var
  - decided: (i) -- both spellings, read identically. A list element is one spec and is not split
    further on a comma, so `["a", "b,c"]` is two entries whose second is a malformed spec. No
    existing config line has to be rewritten, and the silent discard of a YAML list ends either way.
- [key: effort-validation] What to do with an effort value the target tool does not accept.
  - Background: nothing validates it today. `budget.turn_budget()` knows the vocabulary but
    deliberately falls back to 50 turns on an unknown value, and the providers pass the string into
    argv, so the value is first judged by the remote API -- which is how this incident surfaced as a
    400 with no artifact.
  - Options: (i) reject at resolve time against the per-tool table, naming the role, the value, and
    the accepted set; (ii) warn and drop the effort flag, letting the tool use its own default;
    (iii) pass it through and rely on the dispatch failing, keeping the table advisory
  - decided: (iii), with one addition -- the **value** is passed through and judged by the tool, so
    no vocabulary is copied into this project and cannot drift; but an effort segment written for an
    agent that has **no effort parameter** (`cursor`, `ocr`) is rejected at resolve time, naming the
    agent and the role. The port source ignores that segment; ignoring a configured value that
    changes nothing is the silence this plan exists to remove. PR 4 and PR 6 are what make the
    pass-through half safe: a value the tool rejects now surfaces as the tool's own error instead of
    becoming an open decision.
- [key: dispatch-failure-disposition] What a run does when a role's dispatch fails outright.
  - Background: the port source splits this three ways rather than one. A one-off transient is
    `INCONCLUSIVE` -- not a finding, dev is not dispatched, the role is retried. An exhaustion or
    auth marker, **or the same role empty on two consecutive dispatches**, is a hard blocker: stop,
    `verdict=ABORT`, surface `role / tool:model` and the verbatim marker, never swap models. A
    missing RESULT block from a scanner is a cycle FAIL retried within budget. There is no path in
    the source that continues a cycle without a reviewer that failed.
  - Options: (i) halt the run on any dispatch failure; (ii) halt only if every reviewer in the cycle
    failed, otherwise proceed on the survivors and record the failure prominently; (iii) retry the
    failed dispatch once without changing the model, then halt
  - decided: none of the three as written -- the source splits this by trigger and neither branch is
    "one retry". **Adopted:** an `INCONCLUSIVE` classification retries the same role on the same
    input to **three attempts total** with a short backoff and the model string untouched, then
    aborts with `role_status: INCONCLUSIVE` naming the last failure; an exhaustion or auth marker, or
    a second consecutive empty-or-garbled stream on one role, is a hard blocker that aborts at once
    and never enters the retry path. The global `DEFAULT_MAX_RETRIES` stays 0 and a call site opts in
    once it has classified the failure, which is also how the source works -- its retry is a
    role-level rule in `worker.md`, not a dispatcher setting. **This revises two earlier answers.**
    The first, "(iii) then (ii)", relaxed the source at the point where the source escalates. The
    second, "(iii), retry once then halt", collapsed `worker.md:129`'s three-attempt bound into
    `worker.md:113`'s two-consecutive-empty trigger; they are different rules with different
    triggers. The reduced-reviewer-set marking that (ii) required is kept regardless. This entry also
    supersedes plan 01's `retry-policy`, whose option (i) mis-attributes "no retry" to dev-ralf;
    plan 01 is an archive and is not edited -- see *Plan 01's decisions* above.
- [key: legacy-ocr-marker] Whether `,ocr` keeps its current meaning for one release.
  - Background: under the grammar, `claude:opus:high,ocr` means two reviewers, which happens to
    dispatch the same two roles the current marker does. So for that exact string the change is
    invisible. It is not invisible for `claude:opus:high,<anything-else>`, which today dispatches
    OCR and afterwards dispatches what is written.
  - Options: (i) no compatibility shim -- the grammar applies immediately, and the only configs whose
    behaviour changes are ones that were already dispatching the wrong agent; (ii) keep the marker
    interpretation when the entry after the comma is exactly `ocr`, and treat anything else as a
    spec; (iii) warn for one release whenever a comma is read from the config file, then switch
  - decided: (i) -- applied immediately, no shim. For `…,ocr` the grammar produces the same two
    dispatches the marker did, so (ii) would add a branch that changes nothing; the only configs
    whose behaviour changes are ones already dispatching an agent nobody asked for. One recorded
    side effect: an ocr row in `cycles.jsonl` stops reading `model: "default"` and carries the
    resolved model, so that field is not comparable across this change.
