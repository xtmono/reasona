## 3. Investigation complete — confirmed conclusions

### 3.4 `agy`/`ocr` adapters — investigation complete

**`agy`** ("Antigravity CLI") — the binary name `agy` and the
`-p`/`--dangerously-skip-permissions`/`--conversation <id>` flags match dev-ralf's `dispatch.md`
invocation contract for agy exactly. It is the same tool, and its provider is
`reasona/agent/providers/agy.py`.

**`ocr`** is a stateless diff-scanning reviewer. Its provider, `reasona/agent/providers/ocr.py`,
builds the command as a pure function with no process spawn, so tests cover it without running
`ocr`.

Key invariants preserved (verbatim from dispatch.md's original contract): stateless (a fresh
`origin/main..HEAD` diff every cycle, no session; the review prompt goes to `-b/--background` as
context only), `--timeout` given in seconds is
**converted to minutes** when passed along (this keeps ocr's own per-file timeout aligned with the
outer wrapper's timeout — without it, a large file can hit ocr's internal 10-minute default and be
silently skipped as `"classification":"timeout"` even while still within the outer budget), and
`--model` is omitted when it is the `default` sentinel.

### 3.5 Per-role model configuration — `reasona/model_config.py`

**Something has to explicitly set the model somewhere for this to run on exactly the same model,
the way dev-ralf did.** This module is that place.

Each layer's value accepts not just a bare model name but dev-ralf's own
`tool:model:effort[,extra]` composite form (e.g. `claude:sonnet:high`) — see §3.5.0.

**Every role resolves through the exact same flat chain — no cross-role fallback anywhere**
(§3.14.9 corrects an earlier version of this module that implemented two now-superseded
`dev-ralf-renewal-*.md` designs which DID chain across roles; dev-ralf's current `SKILL.md` states
plainly: "each row is self-contained ... there is no cross-role fallback anywhere in this table"):

```
dev:            --dev            → REASONA_DEV_DEV_MODEL            → project cfg → global cfg → claude:sonnet:high
review:         --review         → REASONA_DEV_REVIEW_MODEL         → project cfg → global cfg → claude:opus:high
recheck:        --recheck        → REASONA_DEV_RECHECK_MODEL        → project cfg → global cfg → claude:sonnet:high
bugbot:         --bugbot         → REASONA_DEV_BUGBOT_MODEL         → project cfg → global cfg → claude:opus:high
compliance:     --compliance     → REASONA_DEV_COMPLIANCE_MODEL     → project cfg → global cfg → claude:sonnet:high
final audit:    --final-audit    → REASONA_DEV_FINAL_AUDIT_MODEL    → project cfg → global cfg → claude:opus:high
dev_escalation: (no CLI flag)     → REASONA_DEV_DEV_ESCALATION_MODEL → project cfg → global cfg → claude:opus:high
```

`dev_escalation` has no CLI flag. Its env-var/config-file layers behave the same as any other
role's.

**Historical note — a real bug was caught while implementing an EARLIER version of this module,
which is worth keeping for what it teaches, even though the design it was fixing is itself gone
(§3.14.9).** That draft had `bugbot`/`final_audit` fall back onto the `compliance` role's fully
resolved outcome, when the design doc it was following said they should fall back only onto
compliance's OWN env var/config slot — a bare `--compliance` flag with nothing else set must not
leak through to `bugbot`. The bug was real and the fix was correct FOR that design. What §3.14.9
found later is that the design itself — ANY cross-role fallback, including this corrected version
of it and `recheck`'s fallback to `review`'s resolved value — was superseded by dev-ralf's own
`SKILL.md` before this module was ever ported, and the port had followed the superseded document
instead. The lesson generalizes: fixing a bug against a design doc does not confirm the doc is
still the target; re-check the doc is current before trusting a fix pins the right behavior.

**Guarding against CONDUCTOR-COLLAPSE**: every value `resolve_all()` returns carries not just
`value` but also `source` (`flag`/`env:<VAR>`/`config:project:<role>`/`config:global:<role>`/
`fallback:<role>`/`default`) directly on the `ResolvedModel` itself, so it is always possible to
trace which layer produced a given run's model choice from the object already in hand -- no
separate persisted snapshot needed (§3.17 removed the one that used to exist,
`.reasona/model_config.json`, once `cycles.jsonl` was found to already cover the same ground with
plan/PR/cycle tagging this file never had).

Every role dispatch determines its model only through this module.

#### 3.5.0 Adapter and effort now also follow the same chain (fixed — previously hardcoded)

This module originally followed the priority chain **for the model value only** — the adapter
(`claude`/`kilo`) and `effort` were hardcoded literals in the review dispatch
(`"adapter": "claude"`, `"effort": "high"`), and `plan_compile.py`'s dev step did not fill in
`effort` at all. This gap surfaced while porting dev-ralf's actual env var
(`DEV_RALF_DEV_MODEL=claude:sonnet:high`) verbatim — dev-ralf treated the **tool:model:effort**
triple as one value from the start, while reasona only ran the model through the chain and
hardcoded the other two.

**Fix**: `_split_composite()` parses the same `tool:model:effort[,extra]` form dev-ralf uses,
identically regardless of which layer it comes from (flag/env var/config file).
`ResolvedModel` carries `model`/`adapter`/`effort`/`source` together (the field that used to be
`.value` was renamed to `.model` — keeping all three values under one field name only invites
confusion), and every dispatch site reads only `resolved[role].{model,adapter,effort}`, with no
literals of its own.

`dev_escalation` (the `escalation_model` argument to `cycle_gate.evaluate()`, previously a
hardcoded `"opus"` default in the function signature) was added as the same kind of role, and its
callers pass `resolve_all()["dev_escalation"].model`.

**Actual rollout**: the user's real 7 dev-ralf environment variables (`DEV_RALF_*_MODEL`) were
carried over verbatim into `~/.reasona/reasona.yml` (the global config). In the process it was
confirmed that `bugbot`'s measured dev-ralf value is `claude:opus:high` (not reasona's existing
hardcoded default of the kilo adapter/`deepseek-v4-pro`).

#### 3.5.1 `reasona/config_file.py` — a two-layer cfg

This is a **two-layer** cfg for reasona's own configuration (exactly two layers as requested):

```
~/.reasona/reasona.yml           global (per-user default)
<workdir>/.reasona/reasona.yml   project/local (overrides global)
```

Format (the file is named `reasona.yml`, not `config.yaml` — `.reasona/` is a namespace shared by
this whole product family, and this one file is shared as well. `run-plan` reads `dev-models:`;
`refine-plan` — the former standalone `reasona-plan`, merged in, Appendix A — reads `plan-models:`
from the same file. `config_file.model_for()` takes the key explicitly rather than hardcoding
either, so neither half can read the other's roles by accident):

```yaml
dev-models:
  dev: claude:sonnet:high
  bugbot: claude:opus:high
  # It is fine to fill in only some of these -- any role that is missing falls
  # through to the next layer (env var has already been passed, so next is
  # the hardcoded default, or recheck/bugbot/final_audit's own fallback).
  # A bare model name ("sonnet") is still valid -- adapter/effort keep that
  # role's default (§3.5.0).
plan-models:
  dev: claude:claude-opus-5:high
  review: codex:gpt-5.6-sol:high    # a different vendor from dev, on purpose
  final_audit: claude:claude-opus-5:high
```

`plan-models:` is not optional in practice. It was absent from this repo's own committed
`reasona.yml` for as long as the merge had been in, and the effect was silent: `refine-plan` fell
straight through to `reasona/plan/model_config.py`'s hardcoded `claude:opus:high` for all three
roles — the unpinned alias §3.5.0's own pinning decision exists to avoid, on every role at once. A
missing key here does not fail; it just quietly stops being the layer that decides.

The user's 7 measured dev-ralf settings were actually placed under the `dev-models:` key in
`~/.reasona/reasona.yml` (see the bottom of §3.5.0) — this example is an abbreviated version of
that file.

`<workdir>` is exactly the same anchor as in §0.1 — not reasona's own install location, but
**the target repository.** `resolve_all(workdir=...)` reads it fresh on every call with a default
of `Path.cwd()` (no caching — the file is small and call frequency is low, so there is no
performance concern). `load_config_files=False` can turn off filesystem access entirely (for
tests — every unit test in this repository is isolated this way).

Its priority sits **below env var, above the hardcoded default (or sibling fallback)** — following
the ordinary CLI-tool convention that a one-shot override (env var) beats a persistent setting
(config file), and a project cfg beats a global cfg. `bugbot`/`final_audit` keep the same §3.7
asymmetry at the config layer too — they reference `compliance`'s **cfg slot**, not `compliance`'s
fully resolved value.

#### 3.5.4 Review roles — `prompt_profile.py` and the `pr_cycle.py` driver

The first design ran review/bugbot/compliance as one-shot LLM API calls through the review
pipeline of the dispatch engine reasona used at the time. Reading that pipeline's runner showed the
design was wrong:

- **Every role received the byte-identical prompt.** The prompt template filled in only the PR
  title, description, and diff. Only `model:` differed between `reviewer`, `bugbot`, and
  `compliance`.
- **No role had tool access.** Each role was a single LLM API call over a chunk of diff text, with
  no CLI process. An agentic skill such as `ext-bugbot --dir ...`, which needs bash and file
  reading, could not run there.

The defect went unnoticed for a while because the pipeline was judged "done" from YAML schema
validation alone, without reading the runner body. Schema validation never checks whether a field
is used.

**Replacement design — reproduce dev-ralf's `worker.md` verbatim**, with two modules:

- **`reasona/prompt_profile.py`** — makes review/recheck/bugbot/compliance/final_audit prompts
  swappable per language/project. The profile name is decided through the chain
  `flag > REASONA_DEV_PROFILE env var > the project reasona.yml's dev-profile: > global >
  "rust-dev"`, and the actual `.md` files are looked up across **three layers**:
  `<workdir>/.reasona/prompts/<profile>/` → `~/.reasona/prompts/<profile>/` → a packaged
  `reasona/reference/prompts/<profile>/` (the package layer was removed in §3.7.10, then
  reinstated for `rust-dev`/`python-dev` only — see §3.7.10's own addendum). A profile that is
  neither packaged nor defined in either writable layer does not silently fall through to another
  profile — it returns `None` (reapplying the CONDUCTOR-COLLAPSE principle).
  The `review`/`recheck`/`bugbot`/`compliance`/`final_audit` prompts for `rust-dev`/`python-dev`
  ship packaged now (review/final_audit port `worker.md`'s actual prompts verbatim, already
  language-neutral to begin with, while bugbot/compliance are self-contained defaults with no
  dependency on any external skill). The target repository itself can put an `ext-bugbot --dir`-
  style delegating prompt at `.reasona/prompts/<profile>/bugbot.md` to override the packaged one
  (out of scope here — authored directly in the target repository).
  Per-unit profile resolution for mixed-language repositories is covered in §3.7.10.

- **`reasona/pr_cycle.py`** — a deterministic driver that reproduces `worker.md`'s "Pipeline
  you run: develop → review (up to 8 cycles) → bug+compliance scan in parallel (up to 8 cycles)"
  verbatim. The driver runs **outside** the agent, one layer up: it dispatches each role as its own
  process and decides the next action itself. `review`/`final_audit` are parsed with
  `finding_adapter.parse_text_contract`, and `bugbot`/`compliance` with the newly written
  `parse_kv_contract`, and the next action (keep reviewing / dispatch a dev fix / proceed to
  bugbot+compliance / FAIL / ABORT) is decided by `cycle_gate.evaluate()`/`FixBudget`/
  `RecurrenceTracker` (already existing). When dispatching a dev fix, the `must_fix` list's
  `contract`/`scenario`/`fix` fields are passed through **verbatim** (identical to `worker.md`'s
  *Loop control*).

  **A real bug was caught during implementation**: the call to
  `RecurrenceTracker.record_post_fix()` was initially missed, so even when a MUST_FIX finding
  survived a fix, recurrence judgment (`ESCALATE_ONCE`/`FAIL`) never fired and it kept returning
  `PROCEED` every time — caught by writing and running a regression test
  (`test_review_budget_exhausted_fails`) first.

  **Out of scope for this first implementation, and added later**: BOUNDED/FULL recheck routing
  (`cycle_gate.recheck_route()`, §3.20), `final_audit` (§3.9), and the tail up through
  squash-merge (§3.11, §3.13).
