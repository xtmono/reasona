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
    title: "Retire the OCR path and dispatch reviewer lists"
    type: refactor
    depends_on: [2]
    files:
      - reasona/pr_cycle.py
      - tests/test_pr_cycle.py
      - tests/test_multi_reviewer.py
      - tests/test_bounded_recheck.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/test_pr_cycle.py tests/test_multi_reviewer.py tests/test_bounded_recheck.py -q"
        expect: exit0
      - id: AC-4-2
        cmd: "grep -n 'review_ocr_requested' reasona/pr_cycle.py"
        expect: exit_nonzero
  - index: 5
    title: "Separate a dispatch failure from a review FAIL"
    type: fix
    depends_on: []
    files:
      - reasona/plan/roles.py
      - reasona/plan/orchestrate.py
      - tests/plan/test_roles.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run pytest tests/plan/test_roles.py tests/plan/test_orchestrate.py -q"
        expect: exit0
  - index: 6
    title: "Document the model-spec grammar and per-tool effort"
    type: docs
    depends_on: [2, 3, 4, 5]
    files:
      - README.md
      - docs/INSTALL.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-6-1
        cmd: "uv run pytest tests/ -q"
        expect: exit0
---

# Model-spec parsing brought back to its specification

## Background -- why this plan holds

A `make-plan` run on the target repository's plan 50 ended with one open decision that was not a
plan defect at all: `[key: plan-level|block-missing-or-result-unparseable]`. Tracing it found a
chain of five layers, and the root is that this project's port of the `agent:model:effort` grammar
does not implement the grammar.

### The specification, from the port source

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
   anywhere in it.

`plan-ralf`'s `reference/dispatch.md` uses the same `${var:+…}` shape for every tool, so both
sources behave identically here.

`ocr`'s own CLI was checked directly rather than assumed. `ocr review --help` offers `--model` and
`--provider`; there is no effort, reasoning, thinking, or variant flag. So for `ocr` the model is
settable and the effort segment genuinely has nothing to bind to, exactly as the source's table
says.

### What this repository does instead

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
The defects are all above it, in resolution.

### The incident, layer by layer

The target repository's `.reasona/reasona.yaml` carries, under `plan-models:`, a line written by
analogy with the `dev-models:` line directly above it:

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

A tool failure arrived at the human as a plan defect to decide. The field that exists to prevent
exactly that, `ReviewResult.parsed`, is set in two places and **read nowhere in the package** --
only in three test assertions. The source's own contract is the opposite: `dev-ralf`'s SKILL.md
lists "Configured role model error/unavailability" among its hard blockers -- "Surface the exact
`role / tool:model` + verbatim error, then halt. NEVER work around it by swapping models."

### Everything nothing was checking

The failure was only discoverable at the remote API because no layer validates a spec:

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
  comma written in one of them becomes a rejected spec rather than a silently dropped entry.
  `recheck` goes one step past the sources, which mark only `--review` repeatable -- justified
  because both sources call recheck a reviewer and accept `ocr` as one of its tools, and because the
  target repository's config already carries `recheck: claude:sonnet:high,ocr` on that reading.
- No per-tool effort **value** table is built. Which literals a tool accepts is the tool's own
  business (`effort-validation`, decided (iii)); a transcribed copy here would become a gate that
  rejects a legal value as soon as a tool adds one. What this project does hold is the structural
  fact of whether an agent has an effort parameter at all, because an effort written for an agent
  with no such parameter is an operator error worth naming rather than ignoring.
- The dev side's sequential reviewer dispatch is not changed to parallel. Plan 01 PR 5 deferred that
  deliberately, and mixing it with a parsing change would hide the cause of a regression.

### Execution order

PR 1 is the join for the parser work; PR 2 and PR 3 convert the two resolvers independently, and
PR 4 follows PR 2 because it consumes the shape PR 2 settles. PR 5 touches neither -- it is the
failure-classification fix and can run alongside from the start, which matters because it is the fix
that turns the next occurrence of any dispatch error into a halt instead of a laundered finding.
PR 6 documents the settled grammar last.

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
- [ ] Reject an unknown agent name against the known set (`internal`, `claude`, `codex`, `agy`,
      `cursor`, `opencode`, `omp`, `ocr`). The error says which role the spec came from, so the
      operator does not have to guess which line of the config file is wrong.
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
agent rejected with the role name in the message; `ocr:claude-opus-4-6:high` and `cursor::high`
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
- [ ] Delete `review_ocr_requested` from `resolve_all()`'s result. PR 4 removes its only consumer;
      this PR removes the producer and PR 4 the consumer, in that order, which `depends_on` enforces.
- [ ] Make `resolve_review_list()` produce the full list from whichever layer wins, config file
      included -- `model_specs_for()` on the project layer, then the global layer, then the default.
      Today the config-file branch returns one element regardless of what the file says.
- [ ] Keep `resolve_all()`'s `"review"` key as the first resolved reviewer and `"review_all"` as the
      full list. Every other call site reads `"review"`, and changing that here would widen this PR
      into all of them.
- [ ] Give `recheck` the same list resolution as `review` (`multi-roles`, decided (ii)) -- the source
      calls recheck a reviewer and accepts `ocr` as one of its tools, and the target repository's
      config already carries `recheck: claude:sonnet:high,ocr`. `resolve_all()` gains a
      `"recheck_all"` alongside the existing `"recheck"`, mirroring `"review"`/`"review_all"` exactly.
- [ ] Reject a comma in every other role -- `dev`, `bugbot`, `compliance`, `dev_escalation`,
      `final_audit` -- naming the role. Those are single in both sources, and a comma there is an
      operator writing a list where none is read.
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

**Rollback**: one module and its tests. Reverting restores the previous resolution, and PR 4 is not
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

The plan half has no OCR concept at all, so it has nothing corresponding to PR 4. Its comma bug was
pure loss: the segments after the first comma were never interpreted by anything.

**Tests (positive + negative)**: the exact incident string
`codex:gpt-5.6-sol:high,omp:opencode-zen/x-preview-f-free:max` in the config file resolving to two
reviewers with efforts `high` and `max`, and no effort containing a comma; the same list from the env
var and from repeated flags giving an identical result; a YAML list form giving the same; a bare
`codex` resolving to the codex agent; `claude::medium` keeping an empty model. On the negative path:
the four-segment form rejected instead of truncated; an unknown agent rejected; a non-string,
non-list config value rejected rather than read as absent, so a codex reviewer never silently
becomes the default claude one; `_split_composite` no longer present in the module.

**Rollback**: one module and its tests, no other unit's files. Reverting restores the previous
resolution.

## PR 4: Retire the OCR path and dispatch reviewer lists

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
- [ ] Leave the merge unchanged. Every dispatched reviewer's result already flows into one
      `merge(...)` call and then into the single dev fix prompt; an ocr reviewer joining the same
      fan-out is what it was already doing, minus the special case.
- [ ] Dispatch the bounded recheck from `recheck_all` the same way (`multi-roles`, decided (ii)).
      `pr_cycle.py:839` reads `resolved["recheck"]` and dispatches one; it becomes the same loop the
      review cycle uses, with the same `merge(...)` over the results. The recheck cycle already has
      its own budget and gate, and neither changes -- only the number of dispatches feeding one
      merged verdict.
- [ ] Record the dispatched reviewer set per cycle in `cycles.jsonl`, and record when it is smaller
      than the resolved set. A merged verdict over two reviewers and the same verdict over one are
      not the same evidence, and today nothing distinguishes them after the fact. PR 5 makes the same
      distinction visible in the plan half's report; this is the dev half's record of it.

**Design / cross-PR notes**: the OCR special path was never in the port source -- it is an artifact
of reading `,ocr` as a marker. Removing it deletes a branch rather than adding one, and the behaviour
an operator sees for the existing `claude:opus:high,ocr` config is unchanged: two reviewers
dispatched, both results merged. What changes is that the second reviewer's model becomes settable
and a second reviewer that is not ocr stops being replaced by one.

`role="ocr_reviewer"` staying a distinct role name is not a leftover of the special case. ocr returns
a JSON object rather than a RESULT block, so something downstream has to know which parser to use,
and the role name is where that is already keyed.

**Tests (positive + negative)**: `claude:opus:high,ocr` dispatching two reviewers and merging both,
with the ocr one labelled `ocr_reviewer`; `ocr:claude-opus-4-6` reaching the provider with
`--model claude-opus-4-6` in its argv; a two-reviewer config with no ocr entry dispatching no ocr
reviewer; `cycles.jsonl` recording the resolved model for the ocr row; `recheck_all` with two specs
dispatching two rechecks and merging them; the recheck budget and gate unchanged by the number of
dispatches. On the negative path: no reference to `review_ocr_requested` left in the module; a
reviewer list containing only `ocr` dispatching exactly one reviewer; the merged verdict for an
ocr-plus-claude cycle identical to what the special path produced for the same inputs, so this is a
refactor and not a behaviour change; a cycle whose dispatched set is smaller than its resolved set
recorded as such rather than logged as a complete cycle.

**Rollback**: one module plus its tests. Reverting reinstates the special path, which requires PR 2's
removed keys, so PR 2 and PR 4 revert together.

## PR 5: Separate a dispatch failure from a review FAIL

**Items**:
- [ ] Make `dispatch_role()` in `reasona/plan/orchestrate.py` report a dispatch that produced no
      artifact as a distinct outcome rather than returning a `"[dispatch failed] …"` string for the
      RESULT parser to fail on. The exit code and the stderr tail are the payload; the caller decides
      what to do with them.
- [ ] Consume `ReviewResult.parsed` and `DevResult.parsed`. A missing or unparseable block is not a
      verdict; it is the absence of one, and the two must not arrive at the caller in the same shape.
- [ ] Never turn a dispatch failure into a `Finding`. Today `parse_review_result()` emits
      `blocking=["result block missing or unparseable"]`, `make_key()` turns it into
      `plan-level|block-missing-or-result-unparseable`, and the escalation drop writes it into the
      plan's `## Open decisions (human)` as something for a human to decide. That path has to be
      closed at its head.
- [ ] Retry a failed dispatch **once, with the model string untouched**
      (`dispatch-failure-disposition`, decided). `dispatch_role()` passes `max_retries=1` at its own
      call site; `agent/dispatch.py`'s default stays 0, so nothing else in the project changes its
      retry behaviour. `run_role_with_retry()` already guarantees the model is passed through
      unchanged on every attempt.
- [ ] If the retry also fails, **proceed on the reviewers that did answer** and carry the failure
      into the report. Halt only when no reviewer in the cycle answered -- there is nothing to
      proceed on, and continuing would mean a cycle with no review at all.
- [ ] Name the failure in the report with the role, the resolved `agent:model:effort`, and the
      verbatim error. This is the report line an operator reads first, and the current report can say
      a role failed but not what it was configured as.
- [ ] Mark the cycle's own record with the reviewer set that actually answered, so a `CONVERGED`
      outcome reached on a reduced set is never indistinguishable from one reached on the full set.
      The report's outcome line carries the same mark.
- [ ] Add the resolved spec to the run's own diagnostics so every one of the above can name it.

**Design / cross-PR notes**: this unit is independent of PR 1 through PR 4 on purpose. Those fix the
parser so this particular bad spec cannot be produced; this one fixes what happens to **any** future
dispatch failure -- an expired credential, a rate limit, a missing binary, a model retired upstream.
The parser fix removes one cause; this removes the laundering.

`parsed` already exists on both result types and is already set correctly at both call sites. Nothing
new has to be computed -- the field simply has no reader. That is the whole defect, and it is why
this unit is small despite being the one that mattered most operationally.

The dev half is not touched. Its `cycle_gate` already classifies a dispatch with no artifact as
`ERROR` and routes it away from the finding path, which is the behaviour this unit brings to the plan
half. PR 4 adds the dev half's record of a reduced reviewer set, which is the other half of the same
decision.

**Proceeding on survivors is a deliberate divergence from the port source, and it is bounded here.**
`dev-ralf`'s SKILL.md names "Configured role model error/unavailability" a hard blocker: surface the
role and model with the verbatim error, then halt, and never work around it by swapping models. This
plan keeps the "never swap models" half absolutely -- the retry reuses the resolved string -- and
relaxes the "then halt" half to "halt only when nothing answered". The cost is real and is why the
marking items above are not optional: `plan-models` puts the reviewer on a different vendor from the
author on purpose, so losing that reviewer and keeping the author's own vendor is exactly the case
where a convergence means less than it reads. The mitigation is that it can no longer happen
*silently* -- the cycle record and the report both carry the reduced set, so a `CONVERGED` reached
that way is legible after the fact. That is what this unit buys in exchange for not halting: the
incident that started this plan had an empty reviewer verdict and the author self-checking in its
place, with nothing in the run saying so.

`retry-policy` in `docs/plans/01-native-agent-provider.md` is still open, and its own default is "a
single retry only when no artifact was produced at all and the failure was process-level" -- the same
case decided here. Answering it with that default keeps the two plans consistent; answering it with
"no retry" would contradict this unit, so the two should be closed together.

**Tests (positive + negative)**: a reviewer whose dispatch produced no artifact reported as a
dispatch failure carrying the exit code and stderr tail, not as a verdict; the dispatch retried
exactly once with the identical model string; a reviewer that returned a well-formed `VERDICT: FAIL`
still producing findings exactly as before; `parsed` true for a parseable block and false for a
missing one, and the caller branching on it; two reviewers configured and one failing after its retry
leaving the cycle proceeding on the other, with the failure and the reduced set in the report and the
cycle record. On the negative path: no `Finding` created with the text
`result block missing or unparseable`; `make_key` never invoked for a dispatch failure; the plan file
gaining no `## Open decisions (human)` entry as a result of a dispatch failure; every reviewer failing
halting the run with the role and the resolved spec in the reason rather than converging on nothing; a
retry never changing the model even when the first attempt failed on the model itself; a `CONVERGED`
outcome reached on a reduced set never rendering identically to one reached on the full set; a dev
dispatch that wrote nothing not counted as a failed fix attempt against the cycle budget.

**Rollback**: two modules and their tests. Reverting restores the previous behaviour, in which a
dispatch failure becomes a finding -- so this unit is the one to revert last if the run has to be
restored to a known state.

## PR 6: Document the model-spec grammar and per-tool effort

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
- [ ] Document the failure behaviour an operator will actually see: one retry with the same model,
      then the run proceeds on whichever reviewers answered and says so in the report, and halts only
      when none did. An operator reading `CONVERGED` needs to know that line can carry a reduced
      reviewer set.
- [ ] Add a section to `docs/ARCHITECTURE.md` recording this incident: the specification, the two
      divergent copies of the parser, the exact string and the 400 it produced, and the laundering of
      a dispatch failure into an open decision. Note that the OCR special path was an artifact of
      misreading `,ocr`, so a later reader does not reintroduce it.
- [ ] Record what was verified against a real CLI rather than assumed -- `ocr review --help` offers
      `--model` and `--provider` and no effort flag -- and that the rest of the per-tool table is
      transcribed from the port source.

**Design / cross-PR notes**: the documentation lands last because the grammar it describes is not
settled until PR 2 and PR 3 agree on it and the open decisions are answered. Writing it earlier would
put a second, drifting statement of the rules next to the code, which is the shape of the original
defect one level up.

`.reasona/reasona.yaml` in this repository needs no change -- its `plan-models: review` is a single
spec with no comma, which is why this repository's own `make-plan` runs never hit the defect. The
target repository's file is the one to correct, and that is an operator action on that repository,
not a change here.

**Tests (positive + negative)**: the full suite passing, since this unit changes documentation only.
For the documentation itself the check is correspondence: every form listed in `docs/INSTALL.md`
appears as a case in PR 1's parser tests, and every agent in the effort table appears in the
provider tests with the flag named there. On the negative path: no form documented that the parser
rejects, and no agent documented as accepting an effort segment that its provider drops.

**Rollback**: documentation only, and no code path reads any of these files at runtime, so reverting
is one commit with no behavioural effect. The `docs/ARCHITECTURE.md` section is the one part worth
keeping even if the rest is reverted -- it is the record of why the OCR special path existed and why
it was removed, and losing it invites its return.

## Open decisions (human)

- [key: multi-roles] Which roles accept a comma-separated list of specs.
  - Background: both port sources mark only `--review` repeatable; `bugbot`, `compliance`,
    `dev_escalation`, and `final_audit` are single, and only `$*_REVIEW_MODEL` is documented
    comma-separated. But `--recheck` accepts `ocr` as a tool ("it is a reviewer"), and the target
    repository's config already carries `recheck: claude:sonnet:high,ocr`, which parses today and is
    then dropped in silence.
  - Options: (i) `review` only, and a comma in any other role is a rejected spec naming the role --
    exact source parity; (ii) `review` and `recheck`, since the source calls recheck a reviewer and
    the existing config assumes it; (iii) every non-dev role, going beyond the sources
  - decided: (ii) -- `review` and `recheck` take a list; every other role rejects a comma. One step
    past the sources, taken because both of them call recheck a reviewer and accept `ocr` as one of
    its tools. PR 2 adds `recheck_all`, PR 4 dispatches it, and PR 3 is unaffected (the plan half has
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
    changes nothing is the silence this plan exists to remove. PR 5 is what makes the pass-through
    half safe: a value the tool rejects now halts with the verbatim error instead of becoming an open
    decision.
- [key: dispatch-failure-disposition] What a run does when a reviewer's dispatch fails outright.
  - Background: the port source's contract is a hard blocker -- surface the role, the model, and the
    verbatim error, then halt, and never swap models. With several reviewers configured, though, one
    failing while others returned usable findings is a different situation from all of them failing.
  - Options: (i) halt the run on any dispatch failure -- strict source parity; (ii) halt only if
    every reviewer in the cycle failed, otherwise proceed on the survivors and record the failure
    prominently in the report; (iii) retry the failed dispatch once without changing the model, then
    halt
  - decided: (iii) then (ii) -- retry once with the model string untouched; if it still fails,
    proceed on whichever reviewers answered and carry the failure prominently into the report,
    halting only when none answered. The "never swap models" half of the source contract is kept
    absolutely; the "then halt" half is relaxed. Because a lost reviewer can be the
    different-vendor critic `plan-models` exists to provide, PR 5's marking of the reduced reviewer
    set in both the cycle record and the report is part of this decision, not an optional extra.
    `retry-policy` in plan 01 covers the same case and should be closed with its own default (ii) so
    the two plans do not state different retry rules.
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
