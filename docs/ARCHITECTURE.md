# reasona Architecture

Written: 2026-08-16
Status: **Initial implementation underway** — the mapping below was verified by directly
cross-checking the actually installed the former framework source (`site-packages/legacy`).
It is measured, not guessed.

> **2026-08-24 — self-provider migration (§3.37).** Everything below through §3.36
> describes the period when `reasona` ran its agent dispatch on
> the former orchestration framework, an external orchestration
> substrate, as §0 originally states. `docs/plans/01-native-agent-provider.md` replaced
> that dependency with a self-implemented provider layer
> (`reasona/agent/`) across nine PRs; PR 9 removed the `legacy` package
> dependency and every module that called into it. **§3.37 is the current, single
> authority for how a role is actually dispatched today.** Sections before it are kept
> as-is, unedited, because they are the recorded reasoning behind THAT decision --
> §3.6, §3.20, §3.21, §3.27, and §3.28 in particular are the measured incidents
> §3.37 (and the plan document itself) cite as why a self-implemented dispatcher was
> worth building. Read them as history: a reference to `legacy_dispatch.py`,
> `legacy_config.py`, `reasona/plugin.py`, `reasona/adapters/`, a
> `legacy.yaml`/`.legacy/` file, or a `--port` flag describes a module or file
> that no longer exists in this repository.
>
> **2026-09-10 — the skill names this package grew out of are history, not interface.**
> `dev-ralf`, `plan-ralf`, `/gh-plan`, `/gh-pr` and `/gh-review` were Claude Code skills.
> They are retired; nothing invokes them and nothing in reasona depends on one. They still
> appear throughout this document and in module docstrings, in **provenance** notes
> recording where a behaviour was ported from, and those are worth keeping — they are the
> measured reasoning behind decisions this codebase still runs on. This table is the single
> authority for reading them:
>
> | retired skill | what does it now |
> | --- | --- |
> | `/plan-ralf` | `reasona make-plan` |
> | `/dev-ralf` | `reasona run-plan` |
> | `/gh-plan` | `reasona ship-plan` |
> | `/gh-pr` | the PR-creation stage inside `run-plan` / `ship-plan` (`reasona/gh_pr.py`) |
> | `/gh-review` | the CI + review watch inside `run-plan` / `ship-plan` (`reasona/gh_review.py`) |
>
> **`gh-pr` and `gh-review` without the slash are NOT retired.** They are live stage names
> — the `stage` field in `cycles.jsonl`, and the label on the console lines those stages
> print. Only the slash-command form named a skill.
>
> The text a model or an operator reads as describing the CURRENT system was renamed
> (issue #28): `plan/reference/plan-format.md`, the `rust-plan` prompts and both halves of
> their output contract (`=== reasona-plan-dev RESULT ===` and
> `=== reasona-plan-review RESULT ===`), `config_file.py` and `open_decisions.py`.
> A plan authored under the old rule inherited the name into a project deliverable, which
> is the cost this closes. Provenance notes were deliberately left alone: a per-site
> disclaimer on 400-plus occurrences would be worse than one table, and a blanket
> search-and-replace would have destroyed the history it is worth keeping.

## 0. What this document is

`reasona` is the successor to the existing `dev-ralf` (a Claude Code skill, LLM-scheduler
based). The orchestration layer uses the former orchestration framework as-is, as an opaque execution engine, and layers our own code on top of it for the
assets `dev-ralf` proved out through measured operation — plan-authoring discipline
(`reasona-plan`, successor to `plan-ralf`), multi-lens adversarial verification, and a deterministic
finding contract.

The use of the former framework is not hidden. It is stated explicitly in the architecture document and README.

### 0.1 After deployment there is no "reasona repository" as such

Right now, during development, there is a source checkout at `~/repository/reasona`, but
**once deployed this directory will not exist.** `reasona` becomes an installed package just
like `legacy` (`uv tool install`, or a library dependency) — the same way the `legacy`
binary itself is installed at `~/.local/share/uv/tools/legacy/` while always operating against
**a target repository the caller specifies.**

**So every state file must be anchored to the target repository (`workdir`), not to reasona's
own install location.** Missing this produces a real bug — the draft `compile_to_legacy_plan()`
wrote `.reasona/model_config.json` as a path relative to **the current working directory (CWD) of
the process running the compile script.** Running the compile from the target repo's root happened
to work by accident, but running it from anywhere else put the file in the wrong place.

**Convention after the fix:**

| File | Anchor | Timing |
|---|---|---|
| `.reasona/model_config.json` (removed later -- §3.17, kept here as the historical example) | `workdir` (explicit argument, default `Path.cwd()`) | at `compile_to_legacy_plan()` call time (compile time) |
| `.reasona/review-<stage>.json` | `orch._workdir` (the former framework orchestrator's fixed project root) | when the janitor evaluates `completion_signals` (runtime) |

**The key point is that these two must point at the same directory.** Like
`compile_to_legacy_plan(..., workdir=<target repo>)`, **the caller must guarantee that the
`workdir` at compile time and the directory from which `legacy run` is later executed always
point to the same path** — the same convention as the former framework itself, which uses the invocation-time
CWD as the project root when run without `--workdir`. It was confirmed from source that
`orch._workdir` is **a single fixed path per orchestrator**, not a per-task worktree
(`core/tasks/task_lifecycle.py`'s `_verify_via_janitor` runs every task's `test_passes` with
`cwd=orch._workdir`).

`write_audit_trail=False` can turn off audit-trail recording entirely (for tests).

## 1. Four-layer structure

```
[0] PRD/plan authoring — reasona-plan (Claude Code skill, separate repo / successor to plan-ralf)
        │  Human + LLM collaboration; the Open Decisions Gate settles undecided items
        ▼
[1] Plan compiler — reasona/plan_compile.py (this repo)
        │  PR units + depends_on + files → legacy plan.yaml (stages/steps)
        ▼
[2] the former framework core — opaque execution engine (installed via pip, source unmodified)
        │  worktree isolation · K-way parallelism (max_agents) · CLI adapters (claude/codex/cursor/kilo, etc.)
        │  review --pipeline (multiple lenses expressed via strategy: all)
        │  model_fallback (deliberately constrained/empty — CREDIT-BURN compliance)
        ▼
[3] reasona contract layer — reasona/*.py (this repo, the core new code)
        │  completion_signals(test_passes → gate_check.py) — merge/no-merge decision
        │  pluggy hookimpl(on_pre_task_create) — decides only whether to create the next fix task
        │  finding adapter + cycle_gate + squash
        │  disposition/severity split · INCONCLUSIVE · evidence contract · dev escalation
        ▼
merged to origin/main
```

## 2. Mapping verified by measurement

| Needed capability | dev-ralf's equivalent | the former framework's actual capability (verified) |
|---|---|---|
| "must merge only if everything PASSes" | `worker.md` merge rule | `review_pipeline/schema.py`'s `AggregatorStrategy: any\|all\|majority\|weighted` — **uses `all`** |
| plan → PR DAG | `parse_plan.py` | `legacy run plan.yaml` — stages/steps, LLM decomposition can be skipped |
| worktree isolation | *Provision worktree* | native, configurable via `worktree_setup` (symlink/copy/setup_command) |
| merge/no-merge decision | `cycle_gate.py` | **`completion_signals`'s `test_passes`** — confirmed there is no dedicated pre-merge hook (§3.3). `gate_check.py` fills that role |
| whether to create the next fix task | *Loop control* | `plugins/hookspecs.py`'s `on_pre_task_create` — "hooks may block by raising" (confirmed, a separate responsibility from the merge decision) |
| forbid silent model switching on exhaustion (CREDIT-BURN) | a hard blocker in *RESULT parsing* | confirmed disabled via `model_fallback.fallback_chain: []` (§3.2). `strike_limit` is left unset (the value is moot) |
| escalation during initial model selection | (not applicable — no such concept in dev-ralf) | `cascade_router.py` is **dead code** (§3.1); the real path is `bandit_router.py` — can be bypassed by setting `model:` explicitly on a step, no action needed |
| CLI adapters | `run.py` (471 lines) + `dispatch.md` | `claude`/`codex`/`cursor`/`kilo`/**`agy` (native, §3.4)** all ship by default. Only `ocr` needed a new custom adapter (§3.4, `reasona/adapters/ocr.py`) |

## 3. Investigation complete — confirmed conclusions

All four items left unresolved at the previous starting point (§3.1–§3.4) have now been resolved
by direct source cross-checking. The only remaining unstarted work is an actual end-to-end run of
one real PR through this pipeline, start to finish.

### 3.1 `cascade_router.py` is dead code (confirmed)

Grepping the entire installed package for uses of `cascade_router.` / `CascadeRouter` finds
**no call site outside the module's own file.** In other words this module remains in the
codebase but is not wired into any live execution path.

**The initial model-selection path that is actually live is `core/routing/bandit_router.py`
(`BanditRouter`)**, called from `core/orchestration/orchestrator.py`,
`core/tasks/task_lifecycle.py`, and `core/agents/spawner_warm_pool.py`. This is a different kind
of thing from what CREDIT-BURN was worried about ("silently switching on exhaustion") — it picks
the model **at task start** based on past reward data (a static heuristic for cold start, a LinUCB
bandit thereafter), not switching in response to an in-flight failure.

**Two additional facts were re-confirmed from source (follow-up investigation).**

1. **`LEGACY_ROUTING` defaults to `"static"` — the bandit is off by default.**
   `core/orchestration/orchestrator.py`:
   ```python
   _routing_mode = os.environ.get("LEGACY_ROUTING", "static").lower()
   self._bandit_router = (
       BanditRouter(policy_dir=...) if _routing_mode in {"bandit", "bandit-shadow"} else None
   )
   ```
   Unless this env var is explicitly set to `bandit`/`bandit-shadow`, the `BanditRouter` object
   itself is never constructed. **`reasona` does not set this env var, so under the current
   configuration the bandit never gets involved.**
2. **The tier system (`_MODEL_TIER = {"haiku": 0, "sonnet": 1, "opus": 2}`) is Anthropic-only and
   never fires for other provider adapters.** `router_applicable()` docstring: "The bandit
   router's arms (haiku/sonnet/opus) are Claude-specific model names. For non-Claude adapters
   (qwen, gemini, codex, etc.) the router cannot produce a meaningful model selection **and should
   be skipped**." This guard is not dead code — it is confirmed to be consumed at real call sites
   (`task_lifecycle.py:1026`, `spawner_warm_pool.py:62,94`) — unlike `model_fallback`'s
   `strike_limit`, this one really is wired in.

**Conclusion: unless `LEGACY_ROUTING=bandit` is turned on (and this repository does not turn it
on), every step's model is whatever value was set on the step (or the static default, if unset).**
The same guarantee holds as in the dev-ralf era: "it runs on exactly the model you specified."
§3.5 covers where that setting is actually made (including the current gap).

### 3.2 `model_fallback.strike_limit: 0` was a bug (fixed)

Measured from `core/routing/model_fallback.py`:

```python
should_fallback = (not state.is_fallback) and (state.consecutive_529_errors >= self._strike_limit)
```

`consecutive_529_errors` starts at 0. With `strike_limit: 0`, even with **zero** actual errors,
`0 >= 0` is true and a fallback fires immediately — the setting put in at the previous starting
point was the exact opposite of what was intended. **What actually prevents fallback is not
`strike_limit` but an empty `fallback_chain`** — `activate_fallback()` is gated by
`if state.fallback_chain and ...`, so with an empty chain there is nowhere to switch to in the
first place. `legacy.yaml` was fixed to leave `strike_limit` unset entirely (moot with an empty
chain) and keep only `fallback_chain: []`.

### 3.3 There is no dedicated hook that blocks a merge — `completion_signals` fills that role (confirmed)

Across all of `plugins/hookspecs.py`, the only hooks documented as able to block by raising are
**`on_pre_task_create` and `on_pre_tool_use`.** There is no dedicated hook such as
`on_pre_merge` or `on_pre_task_complete`. `on_task_hook_rejection` is a hook that is notified
**after** a block has already happened, not one that performs the block itself.

In other words, the judgment of "is this task's result good enough to move toward a PR/merge" is,
by the former framework's actual design, expressed not through a pluggy hook but through
`completion_signals`'s **`test_passes`** (a shell command's exit code) — exactly the same slot
dev-ralf currently fills with `make ci-fast`/`make lint-md` as gates. `reasona/gate_check.py`
was written as this entry point, and it is automatically attached to every step
`plan_compile.py` generates:

```yaml
completion_signals:
  - type: test_passes
    command: "python3 -m reasona.gate_check .reasona/review-<stage>.json"
```

`on_pre_task_create` (the hook the plugin actually uses) plays a different role — it decides
**whether to create the next fix task** (budget exhaustion, recurrence escalation), not whether
the result of an already-created task is mergeable. The two mechanisms' responsibilities are kept
separate.

### 3.4 `agy`/`ocr` adapters — investigation complete

The judgment made at the previous starting point ("not in the former framework's default list, both need to
be custom") was based only on skimming the README's prose list and was inaccurate. It was
re-confirmed by opening `adapters/registry.py` directly.

**`agy` is already a native adapter.** `AgyAdapter` ("Antigravity CLI") — the binary name `agy` and
the `-p`/`--dangerously-skip-permissions`/`--conversation <id>` flags match dev-ralf's
`dispatch.md` invocation contract for agy exactly. Judged to be the same tool and used
**with no changes.** However, the adapter's own docstring states that "native resume is not wired
yet... orchestrator falls back to fresh sessions with scratchpad reinjection" — instead of reusing
the same session across cycles the way dev-ralf currently does (`--resume` reuse, continuing with a
short prompt), it is a fresh session plus prior-context reinjection on every cycle. This does not
affect the decision logic, but the per-cycle cost of the agy role may come out differently from
dev-ralf's measured figures.

**`ocr`'s absence was re-confirmed as real** (the string `ocr` does not appear anywhere in the
adapter tree or registry.py) — `OcrAdapter` was newly written in `reasona/adapters/ocr.py`. It
implements the `CLIAdapter` abstract interface (`spawn()`/`name()`), with command assembly split
out into `build_ocr_command()` so it is testable as a pure function with no process spawn
(`tests/test_ocr_adapter.py`, 6 cases). It was registered via
`[project.entry-points."legacy.adapters"]` and verified in practice.

```
$ python3 -c "from legacy.adapters.registry import get_adapter; \
  print(get_adapter('ocr').name())"
OCR (diff-scanning reviewer)

$ legacy doctor   # "Adapter version: 1 tracked adapter(s), 0 below"
```

Key invariants preserved (verbatim from dispatch.md's original contract): stateless (a fresh
`origin/main..HEAD` diff every cycle, no `$prompt`/session), `--timeout` given in seconds is
**converted to minutes** when passed along (this keeps ocr's own per-file timeout aligned with the
outer wrapper's timeout — without it, a large file can hit ocr's internal 10-minute default and be
silently skipped as `"classification":"timeout"` even while still within the outer budget), and
`--model` is omitted when it is the `default` sentinel.

### 3.5 Per-role model configuration — `reasona/model_config.py`

Since `LEGACY_ROUTING` is off by default (§3.1), the bandit does not pick anything for us. In
other words, **something has to explicitly set the model somewhere for this to run on exactly the
same model, the way dev-ralf did.** This module is that place.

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

`dev_escalation` is referenced only at runtime, while `plugin.py`'s `on_pre_task_create` hook is
alive, not at `plan.yaml`/`review.yaml` generation time, so it has no natural slot in either the
`reasona compile-plan` or `render-review` subcommand — its env-var/config-file layers behave
the same as any other role's, but the flag layer is not yet wired into the CLI.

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

Both `plan_compile.py` (the dev role) and `review_pipeline.py` (review/recheck/bugbot/compliance)
determine their model only through this module — measured: with no environment variables set, both
`legacy plan validate` and `legacy review --pipeline ... --validate-only` were confirmed to
pass with output that correctly reflects `model: sonnet` (dev) and `bugbot(deepseek-v4-pro)`.

#### 3.5.0 Adapter and effort now also follow the same chain (fixed — previously hardcoded)

This module originally followed the priority chain **for the model value only** — the adapter
(`claude`/`kilo`) and `effort` were hardcoded literals in `review_pipeline.py`
(`"adapter": "claude"`, `"effort": "high"`), and `plan_compile.py`'s dev step did not fill in
`effort` at all. This gap surfaced while porting dev-ralf's actual env var
(`DEV_RALF_DEV_MODEL=claude:sonnet:high`) verbatim — dev-ralf treated the **tool:model:effort**
triple as one value from the start, while reasona only ran the model through the chain and
hardcoded the other two.

**Fix**: `_split_composite()` parses the same `tool:model:effort[,extra]` form dev-ralf uses,
identically regardless of which layer it comes from (flag/env var/config file).
`ResolvedModel` carries `model`/`adapter`/`effort`/`source` together (the field that used to be
`.value` was renamed to `.model` — keeping all three values under one field name only invites
confusion), and `review_pipeline.py`/`plan_compile.py` no longer contain any literals, reading only
`resolved[role].{model,adapter,effort}`. However, the `plan.yaml` step schema has `model`/`effort`
but **no adapter field** (confirmed against `core/planning/plan_schema.py`'s `_STEP_SCHEMA` —
only a plan-wide `cli:` key exists) — since this project compiles only a single dev role into
plan.yaml, it is enough to put `resolved_dev.adapter` into the plan-level `cli:`.

`dev_escalation` (the `escalation_model` argument to `cycle_gate.evaluate()`, previously a
hardcoded `"opus"` default in the function signature) was added as the same kind of role, and
`plugin.py` explicitly passes `resolve_all()["dev_escalation"].model`.

**Actual rollout**: the user's real 7 dev-ralf environment variables (`DEV_RALF_*_MODEL`) were
carried over verbatim into `~/.reasona/reasona.yaml` (the global config). In the process it was
confirmed that `bugbot`'s measured dev-ralf value is `claude:opus:high` (not reasona's existing
hardcoded default of the kilo adapter/`deepseek-v4-pro`), and `legacy.yaml`'s
`role_model_policy.bugbot.provider` was corrected from `kilo` to `claude` to match.
`role_model_policy` is still a static file maintained by hand, so this kind of drift can recur —
`tests/test_legacy_yaml_consistency.py` cross-checks `legacy.yaml`'s `provider` values
against `resolve_all()`'s actual resolved results and catches drift automatically.

#### 3.5.1 `reasona/config_file.py` — a two-layer cfg mirroring the former framework's own pattern

Separate from the former framework's own six-layer cascade (§0.1), this is a **two-layer** cfg for
reasona's own configuration (exactly two layers as requested — not a full copy of the former framework's
six):

```
~/.reasona/reasona.yaml           global (per-user default)
<workdir>/.reasona/reasona.yaml   project/local (overrides global)
```

Format (the file is named `reasona.yaml`, not `config.yaml` — `.reasona/` is a namespace shared by
this whole product family, and this one file is shared as well. `run-plan` reads `dev-models:`;
`make-plan` — the former standalone `reasona-plan`, merged in, Appendix A — reads `plan-models:`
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
`reasona.yaml` for as long as the merge had been in, and the effect was silent: `make-plan` fell
straight through to `reasona/plan/model_config.py`'s hardcoded `claude:opus:high` for all three
roles — the unpinned alias §3.5.0's own pinning decision exists to avoid, on every role at once. A
missing key here does not fail; it just quietly stops being the layer that decides.

The user's 7 measured dev-ralf settings were actually placed under the `dev-models:` key in
`~/.reasona/reasona.yaml` (see the bottom of §3.5.0) — this example is an abbreviated version of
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

Measured: in a temporary repository under `/tmp` unrelated to the reasona source tree,
`bugbot: kilo-custom-model` was set via `.reasona/reasona.yaml`, and running
`legacy review --pipeline ... --validate-only` was confirmed to produce `Pipeline OK` with
`bugbot(kilo-custom-model)` actually reflected.

#### 3.5.2 Relationship with the former framework's own `--model`/`LEGACY_MODEL` — investigation complete

the former framework has its own native model override too: `legacy run --model TEXT` (help text: "Force
specific model... overrides config file"), falling back to the `LEGACY_MODEL` environment
variable (`orchestrator.py`: "Falls back to LEGACY_MODEL env var"). `--cli`/`LEGACY_ADAPTER`
exist as the same kind of pair.

**However this is a single run-wide value, not per-role, and its applicability condition is
narrow.** Cross-checked against its actual consumer (`spawner_core.py`):

```python
_model_unpinned = not pinned_model_flag and (not tasks[0].model or tasks[0].model in _CLAUDE_TIER_MODELS)
```

`run_model` (i.e. `--model` or `LEGACY_MODEL`) only steps in when either ① a task has no
`model:` at all, or ② `model:` is a bare Claude tier name (`opus`/`sonnet`/`haiku`) being run on a
non-Claude adapter (in which case it is force-converted to a name that adapter understands). Its
own comment: "Claude-compatible adapters and non-tier models pass through byte-identical."

**None of the steps `reasona` generates hit either condition** — `plan_compile.py`/
`review_pipeline.py` always fill in an explicit `model:` on every step (ruling out condition ①),
`dev`/`review`/`compliance`/`recheck` use the `adapter: claude` + tier-name combination and pass
through byte-identical (ruling out condition ②, since it's the Claude adapter), and `bugbot` uses
the non-tier name `deepseek-v4-pro`, which was never a match target to begin with (ruling out
condition ② too). **No action needed — though should any future step end up with a bare tier name
like `model: opus` on `adapter: codex` or `adapter: gemini`, this path becomes relevant again and
should be revisited then.**

#### 3.5.3 `reasona/legacy_config.py` — automatic placement and sync of `legacy.yaml`

There was a deployment gap where `legacy.yaml` itself had to be hand-prepared for every target
repository (first flagged in §4's deployment checklist). Investigation confirmed the former framework really
has no global-config concept at all:

- The function `legacy run`/`legacy doctor`/bare `legacy` actually use to find their
  config is `cli/helpers.py`'s `find_seed_file()`, and its search list is just two entries, **both
  cwd-relative**: `<cwd>/.legacy/legacy.yaml` → `<cwd>/legacy.yaml` (including `.yml`).
  There is no `Path.home()` call anywhere in this function.
- Only `legacy run` can point at a different file via `--seed PATH`; `legacy doctor`/bare
  `legacy` have no such option at all — meaning that however you run it, a real file has to
  exist at the repo root (or `.legacy/`).
- There is separate code that does look at `~/.legacy/legacy.yaml` (`core/agents/
  warm_pool.py`, `core/routes/embedding.py`, `core/protocols/mcp/mcp_composition.py`, a few TUI
  settings) — but every one of them reads **only its own narrow section** (e.g. the `warm_pool:`
  key), which has nothing to do with the whole configuration `legacy run` actually needs, such
  as `role_model_policy`/`model_fallback`/`approval`/`worktree_setup`.

**Conclusion: there is no "real global legacy.yaml" on the former framework's side.** So reasona built
its own "reasona-only global" — in exactly the same shape as
`reasona.config_file`'s `reasona.yaml` two-layer cascade:

```
<workdir>/.legacy/legacy.yaml   the spot the former framework checks first -- left alone if it already exists; the real target of a fresh bootstrap
<workdir>/legacy.yaml              on a fresh bootstrap, created as a relative symlink pointing at .legacy/legacy.yaml (see below); left alone if a real file already exists
<workdir>/.reasona/legacy-template.yaml     project-local template (checked first at bootstrap time)
~/.reasona/legacy-template.yaml             global template (GLOBAL_LEGACY_YAML, checked next at bootstrap time)
```

**Why a symlink was used instead of making both spots real files (correction, confirmed by an
actual paid run plus a free re-verification on 2026-08-18) —** the former framework itself is split between
two paths on where the seed file lives. `find_seed_file()` (used by `legacy doctor`/bare
`legacy`/`run`'s top-level CLI parsing) checks `.legacy/legacy.yaml` first. But the
background orchestrator subprocess that `legacy run` launches
(`core/server/server_launch.py::_start_spawner`) **does not use `find_seed_file()` at all** —
when no seed_path is passed explicitly (exactly the case for the call shape `pr_cycle.py` actually
uses, `legacy run <plan> --auto-approve`, no `--from-plan`), it independently re-derives only
`workdir/legacy.yaml` (root only, no `.legacy/` check).

Building an actual target repository with only `.legacy/legacy.yaml` present and running it
for real produced **not a single agent spawned** — the cause was confirmed in
`.sdd/runtime/spawner.log`:

```
resolved seed_path=<workdir>/legacy.yaml (from --seed-path=None, exists=False)
FATAL: no adapter configured...
```

`_start_spawner()`'s own docstring had already warned of exactly this bug ("passing seed_path as
None causes role_model_policy to silently vanish and spawns with the default model with no
error"). The watchdog attempted 5 restarts and gave up, leaving the task stuck `open` forever.

Moving the same file to the root made it work immediately — a real haiku agent was spawned, created
and committed a file, merged into main, and `GET /tasks/{id}`'s `result_summary` was confirmed to
correctly reflect `"Auto-completed: agent ... made git commits"`. But fixing the bootstrap target
to the root alone means simply giving up on `find_seed_file()`'s preference for `.legacy/` —
there was no reason to pick one path and break the other.

Making `root_target.symlink_to(".legacy/legacy.yaml")` a relative symlink means
`Path.exists()`/`.read_text()` transparently follow the symlink, so the orchestrator subprocess's
hardcoded root lookup resolves the link to the same real file — confirmed with a zero-cost
re-verification (running the former framework's own orchestrator module directly, with no agent spawn:
`python3 -m legacy.core.orchestration.orchestrator --seed-path None`):

```
resolved seed_path=<workdir>/.legacy/legacy.yaml (from --seed-path=None, exists=True)
constructing AgentSpawner with ... adapter=<ClaudeCodeAdapter>
```

Confirmed to proceed normally through adapter construction with no more `FATAL`. So
`ensure_legacy_yaml()`'s bootstrap target was set back to `.legacy/` (the real file), with
only a symlink at the root pointing to it — both `find_seed_file()` and the orchestrator subprocess
now read the same real file identically.

**`sync_role_model_policy()`** solves a separate, ongoing problem — the `role_model_policy` value
from §3.5 is a static file that has to be kept in sync by hand, and it really did drift once
(bugbot changed to `claude:opus:high` in `~/.reasona/reasona.yaml` while `legacy.yaml` stayed
at `kilo`). This function patches only the `provider:` value, textually, every time `compile-plan`
runs (a regex substitution rather than a YAML re-serialization, so the extensive comments — e.g.
the CREDIT-BURN explanation — are all preserved intact) — extending what
`tests/test_legacy_yaml_consistency.py` used to only "detect" into now "auto-fix."

This sync also has to follow the exact `flag > env var > project cfg > global cfg` chain, and the
draft had a bug calling `resolve_all(workdir=workdir)` with no `flags=` at all — `dev` was handled
through a separate path (`resolved_dev`) so its flag was reflected, but `review`/`recheck`/
`bugbot`/`compliance`/`final_audit` had their whole flag layer silently ignored. Fixed by adding a
`policy_flags` parameter to `compile_to_legacy_plan()` and extending the `compile-plan` CLI to
accept and pass through the full set of role flags, not just `--dev`. Re-measured layer by layer
using `bugbot` alone, stacking all four levels (global → local config → env var → flag) via the
actual CLI, confirming at each step that the lower layer's value correctly overrode the one above.

**The reasona repository itself also keeps using the `.legacy/legacy.yaml` placement** —
it was committed at the time this section was written, which was exactly the "already exists, so
leave it alone" case in the cascade above (no template copy actually ran). It is untracked now, so
that is no longer the case here: `.reasona/legacy-template.yaml` is the only committed half and
the cascade regenerates `.legacy/legacy.yaml` from it on every call — see §3.15, and §4's
directory listing. `legacy doctor`/bare `legacy` have
no `--seed` alternative, so as long as those commands are run directly against this repository
(the mode used throughout this session's verification), a real file has to exist at either
`.legacy/` or the root, and `.legacy/` — the one `find_seed_file()` checks first — was
chosen. `.reasona/reasona.yaml`, on the other hand, is not read by the former framework at all but by
`reasona.config_file`'s pure reasona-own configuration (the `dev-models:` key), so it has
no such constraint, and it is committed as this repository's own project-local layer (so this
repository's tests/tooling always behave the same regardless of what's in the operator's personal
machine's `~/.reasona/reasona.yaml`).

#### 3.5.4 `legacy review --pipeline` cannot be used for review/bugbot/compliance (confirmed, `review_pipeline.py` retired)

Opening the runner's execution code directly confirmed that the original design decision to
implement review/bugbot/compliance via `review_pipeline.py` was itself wrong. The actual
`_run_one_agent()` in `core/quality/review_pipeline/runner.py`:

```python
async def _run_one_agent(agent: AgentSpec, ...):
    model = agent.model or select_reviewer_model("any", override=None)
    prompt = _build_agent_prompt(diff_src, prior_stages)   # does not take agent
    raw = await llm_caller(prompt=prompt, model=model, ...)  # a pure LLM API call
```

`_build_agent_prompt` → `cross_model_verifier._build_prompt` is a fixed template that fills in
only `{title}`/`{description}`/`{diff}` and does not take `role` at all. `_run_one_agent` never
reads `agent.adapter`/`agent.prompt_template` anywhere either. In other words:

- **There is no way to give different roles different prompts** — `reviewer`/`bugbot`/`compliance`
  all receive the byte-identical prompt, differing only in `model:`.
- **There is no tool access whatsoever** — it is a single one-shot LLM API call that throws a
  chunk of diff text and gets an answer back, with no CLI process spawned. There is no way at all
  to run an agentic skill like `ext-bugbot --dir ...` that needs bash / file reading.
- The `--pr` mode also just fetches a diff via `gh pr diff` and goes through the exact same path
  (`run_pipeline` → `_run_stage` → `_run_one_agent`) — there is no separate agentic path.

The same kind of trap as `cascade_router`/`strike_limit` — this one went unnoticed for a while
because it was judged "done" from `--validate-only` (YAML schema validation) alone, without reading
the runner body — `--validate-only` never looks at whether fields are actually used.

**Replacement design — reproduce dev-ralf's `worker.md` verbatim.** `review_pipeline.py` and the
`render-review` CLI subcommand, `samples/review.yaml`, and related tests it used were all deleted
and replaced with two modules:

- **`reasona/prompt_profile.py`** — makes review/recheck/bugbot/compliance/final_audit prompts
  swappable per language/project. The profile name is decided through the chain
  `flag > REASONA_DEV_PROFILE env var > the project reasona.yaml's dev-profile: > global >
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
  verbatim. It was also confirmed that the former framework itself has no hook that can express this loop
  (already surfaced during the §3.6 CREDIT-BURN investigation: `fire_task_completed` is called
  **synchronously** in the same process as the task server — a re-entrant HTTP call back into that
  same server from inside it carries event-loop deadlock risk that cannot be trusted without
  verification). So this driver runs **outside** the former framework, one layer up — it initially built a
  1-step `plan.yaml` per role and ran `legacy run <that plan> --auto-approve` as a subprocess
  (the same CLI surface a human would type by hand), but since a single call to `run_pr_cycle()`
  can dispatch review/bugbot/compliance/dev-fix repeatedly, up to 8 cycles each, spinning up a
  fresh server/orchestrator/worktree on every single role call was pure overhead. Noting that
  `legacy start`/`run` actually "detaches the task server into a background process and returns
  immediately" (confirmed both from `legacy start --help`'s own description and from
  `server_launch.py`'s actual behavior), `reasona/legacy_server.py` was newly written to
  launch a server **only once** per `run_pr_cycle()` call, after which every role dispatch is sent
  to that server via `POST /tasks` and polled via `GET /tasks/{id}` — the `plan.yaml` file itself
  is no longer needed at all (`model`/`effort`/`cli`/`completion_signals` were confirmed, directly
  from the installed the former framework package, to be first-class fields in the `TaskCreate` request body).
  The result-handoff approach of instructing the agent by prompt to "write your full output to
  file X on completion" and then reading that file is kept as-is — `POST /tasks`'s
  `result_summary` is just the former framework's own one-line auto-completion note (measured:
  `"Auto-completed: agent backend-<id> made git commits on branch (no signals to verify)"`), and
  does not carry the actual free-form report (markdown + a `RESULT:` line) `finding_adapter.py`
  needs to parse. `review`/`final_audit` are parsed with `finding_adapter.parse_text_contract`, and
  `bugbot`/`compliance` with the newly written `parse_kv_contract`, and the next action (keep
  reviewing / dispatch a dev fix / proceed to bugbot+compliance / FAIL / ABORT) is decided by
  `cycle_gate.evaluate()`/`FixBudget`/`RecurrenceTracker` (already existing). When dispatching a
  dev fix, the `must_fix` list's `contract`/`scenario`/`fix` fields are passed through **verbatim**
  (identical to `worker.md`'s *Loop control*).

  **A real bug was caught during implementation**: the call to
  `RecurrenceTracker.record_post_fix()` was initially missed, so even when a MUST_FIX finding
  survived a fix, recurrence judgment (`ESCALATE_ONCE`/`FAIL`) never fired and it kept returning
  `PROCEED` every time — caught by writing and running a regression test
  (`test_review_budget_exhausted_fails`) first.

  **The individual HTTP primitives have been verified live, but this particular combination has
  not.** `POST /tasks`/`GET /tasks/{id}`/`GET /health` were each confirmed with an actual paid run
  (2026-08-18 — a hand-written task was confirmed to spawn a real haiku agent, get committed and
  merged, and have completion correctly reflected in `GET /tasks/{id}`'s `result_summary`).
  However, this driver's own particular combination — one call to `run_pr_cycle()` launching a
  single server and sequentially dispatching multiple roles on top of it — has never been run all
  the way through against a real server, since doing so spends real agent budget and was
  deliberately deferred (README "Next"). Everything above `run_role()` (the loop decisions driven
  by `FixBudget`/`RecurrenceTracker`/`evaluate()`) is pure Python and covered by tests.

  **What is explicitly not yet done**: deterministic recheck routing (`cycle_gate.
  recheck_route()`'s BOUNDED/FULL distinction — needs pre-fix-head/finding-file tracking, which
  this driver does not yet do, so it always does a FULL re-review after every fix), `final_audit`
  (requires gh-pr/gh-review integration first), and the remaining tail up through squash-merge are
  all out of scope for this implementation.

### 3.6 CREDIT-BURN unresolved — the model auto-escalates on retry (confirmed, cannot be blocked by configuration)

There is a fourth path, **completely separate** from `core/routing/*` (§3.1's initial selection,
§3.2's switch-on-exhaustion). And this path is not one but **two independent** ones — implemented
as two different functions in the same file, each with its own escalation logic.

| Path | Entry function | When called | Escalation logic |
|---|---|---|---|
| reap path | `retry_or_fail_task()` (`task_lifecycle.py:834`) | the instant a specific failure is detected, called synchronously | inline in the function body |
| tick-loop path | `maybe_retry_task()` (`task_lifecycle.py:483`) | every orchestrator tick, sweeping all `status=="failed"` tasks | calls `_choose_retry_escalation()` (`task_lifecycle.py:374`) |

`_choose_retry_escalation` is used **only in the tick-loop path** — the reap path,
`retry_or_fail_task`, never calls it at all. Each path's escalation rule:

```python
# reap path (retry_or_fail_task, inline)
# scope==LARGE or role in (architect, security): opus / max
# retry_count >= 1 (2nd or later retry):          opus / high
# otherwise (first retry):                         keep current model / keep current effort

# tick-loop path (_choose_retry_escalation)
_MODEL_LADDER = ["haiku", "sonnet", "opus"]
# terminal_reason == "error_max_turns"/"error_max_budget_usd"/"model_error"/
#   "blocking_limit": 4 special-case branches -- all confirmed unreachable below
# scope==LARGE or role in (architect, security), or deadline exceeded: opus / max
# next_retry == 1: keep the model, raise only effort
# next_retry >= 2: escalate the model up the ladder (sonnet→opus), reset effort to high
```

**Both paths converge on the same rule in practice: from the 2nd retry (= the 3rd attempt)
onward, the model escalates to opus.** The 4 `terminal_reason`-based special-case branches are
dead code — nowhere in the entire package does any code **assign**
`"error_max_turns"`/`"error_max_budget_usd"`/`"model_error"`/`"blocking_limit"` to
`task.terminal_reason` (the string appears only in this `match` statement itself and in comments).
the former framework's own `core/quality/retrospective.py` comment concedes this too — "`Task.terminal_reason`
is only ever set by a small number of agent self-reported outcomes, and is never populated by
orchestrator-forced terminations such as watchdog/timeout/janitor."

Every actual trigger for a retry, exhaustively, via the reap path (9+2 sites) — regardless of
cause, the instant the same task hits its 2nd retry, it escalates to opus with no exceptions:

| Trigger | Location |
|---|---|
| context compaction retries exhausted | `agent_lifecycle.py` |
| an exception in the compaction pipeline itself | `agent_lifecycle.py` |
| HTTP 413 (payload too large) | `agent_lifecycle.py` |
| gate rejection by guardrails | `agent_lifecycle.py` |
| a fast-fail log pattern detected | `agent_lifecycle.py` |
| suspicious result-free normal exit (exit 0, no artifacts) | `agent_lifecycle.py` |
| agent died with no artifacts | `agent_lifecycle.py` |
| agent died and janitor verification failed | `agent_lifecycle.py` |
| heartbeat timeout | `agent_lifecycle.py` |
| `max_cost_per_agent` exceeded | `orchestrator.py:4041` |
| a retry delegated from manager-queue review | `orchestrator.py:4476` (`_retry_or_fail_task`) |

`_dynamic_retry_limit` adjusts the retry **ceiling** (0/3) based on whether the reason string
contains a `rate limit/timeout/503/429/...` marker, but whether the model **escalates** is decided
purely by `retry_count` and has nothing to do with that marker.

**`role_model_policy` tracing results (correction made).** It was initially judged that, of the
reap path's 9 sites, all 9 in `agent_lifecycle.py` fail to pass `role_model_policy`/
`default_adapter_name` through — re-checking found this was an error. All 9 actually spread a
helper called `_retry_escalation_context(orch)` (`agent_lifecycle.py:50`) via `**`, which passes
along the spawner's live `role_model_policy`/`default_adapter_name` exactly as-is. The 2 sites in
`orchestrator.py` do the same. In other words **the entire reap path (all 9+2 sites) genuinely
does have `role_model_policy` alive.**

However this protection is conditional — if the relevant role has no `role_model_policy` entry,
`adapter_for_role` falls back from `role_policy_entry.get("provider")` (missing) to the spawner's
`default_adapter_name` (= `legacy.yaml`'s `cli:`, which is `"claude"` for this project). In
other words, **switching some role's adapter to non-Claude without declaring `role_model_policy`
means the reap path has no way to know this and still mis-stamps a Claude tier name onto it** —
exactly the pattern the former framework's own comments flag as a "run-9 attempt-8" defect.

**Fix applied: `role_model_policy` is now explicitly declared in `legacy.yaml`**
(`provider` only — `model` is deliberately left blank. Statically pinning a model value here would
create a second source of truth alongside the value `model_config.py` computes on every run,
self-inflicting a CONDUCTOR-COLLAPSE. `provider` alone is enough for the Claude-compatibility
check, and leaving `model` blank means a non-Claude role's retry falls through from
`pinned_model or task.model` to `task.model` — i.e. whatever value model_config actually injected
at that point is preserved):

```yaml
role_model_policy:
  backend: {provider: claude}      # dev
  reviewer: {provider: claude}     # review / recheck
  bugbot: {provider: kilo}
  compliance: {provider: claude}
```

Side effect: this declaration also makes the former framework's task-creation route
(`core/routes/task_crud.py`) behave as a `role` whitelist — creating a task with a role not on the
list returns HTTP 400. Currently reasona only ever creates these 4 roles
(`plan_compile.py` → `backend`, `pr_cycle.py` → `reviewer`/`bugbot`/`compliance`), and since
auto-spawn features like evolution/watchdog are not turned on either, no other role can appear.
Turning any of those on in the future means the corresponding auto-spawn role must be added here
too, or task creation will be blocked.

**The tick-loop path (`maybe_retry_task`) is still unconditionally exposed** — this function's
signature has no `role_model_policy` parameter at all. Nothing declared in `legacy.yaml` affects
this path.

**Every defensible line was checked.**

| Defense attempted | Result |
|---|---|
| `role_model_policy` (legacy.yaml) | genuinely effective on the reap path (9+2 sites) — **declared (see above)**. Still ineffective on the tick-loop path (`maybe_retry_task`), which has no such parameter at all |
| `terminal_reason == "model_error"` special case (keeps the model) | no code anywhere **in the entire package** actually assigns this string to `task.terminal_reason` — an effectively unreachable branch. So even genuine quota/auth exhaustion never hits this special case and falls through to the ordinary escalation path |
| lowering `max_retries` to 1 to avoid the escalation branch (2nd retry+) entirely | **there is no configuration surface for this.** Neither `plan_schema.py` (the step schema) nor `seed_config.py` (the legacy.yaml schema) has a `max_retries` field at all — `Task.max_retries=3` is a pure code default and cannot be overridden declaratively |
| `metadata["pinned_model"]` (pinning directly via task metadata) | this really is the kill switch, but the `plan.yaml` step schema has no `metadata:` field at all, so it cannot be expressed through plan.yaml |

**Conclusion: the reap path is now blocked via `role_model_policy`, but the tick-loop path still
has no declarative way to block it.** This is different from the cascade_router dead code,
model_fallback's unconsumed setting, and the bandit's default-off state — those turned out, on
inspection, to "never have been involved in the first place," while this one turned out to be
"genuinely involved, and only half-blocked" — a **partially resolved** state.

**Fix applied: `on_agent_spawned` post-hoc monitoring.** `on_pre_task_create` was originally the
candidate, but investigation confirmed this hook cannot do it — its signature
`(task_id, role, title, description)` does not carry `model` at all. At the point where
`task_crud.py` calls `pm.fire_pre_task_create()`, `effective_body.model` (the value the retry path
has already computed) exists as a local variable but is not passed as a hook argument. Instead,
`on_agent_spawned(session_id, role, model)` (`hookspecs.py:174`, confirmed actually called from
`spawner_core.py:4648`) is the only hook that receives the actual `model` at spawn time, so it was
implemented there — `reasona/plugin.py`'s `ReasonaGatePlugin.on_agent_spawned` compares the
spawned `model` against `model_config.resolve_all()`'s expected value, and if they differ, records
it to `.reasona/model_divergence.jsonl` and logs a `logging.warning`. This is non-blocking (the
agent has already spawned by this point, so it cannot be prevented), but it preserves the "does not
pass silently" half of CREDIT-BURN.

**Candidate next steps (not yet started):**

1. Propose to the former framework upstream that the `plan.yaml` step schema expose `metadata.pinned_model`
   (or expose a step-level `max_retries`, or a patch that also passes `role_model_policy` into
   `maybe_retry_task`) — the same pattern as the earlier `provider_availability` case: contribute a
   minimal change rather than forking.
2. Measure (needs production data) how often a 2nd-or-later retry actually happens in practice, and
   how many of those go through the tick-loop path rather than the reap path — if the tick-loop
   path is rarely hit, `on_agent_spawned` monitoring alone may be sufficient; if it is frequent,
   item 1 becomes more urgent.

## 3.7 Reshaping the quality budget — reflecting dev-ralf's measured analysis

A zero-base analysis of dev-ralf's 3.5 months of production operation (329,721 lines of Rust,
292 planned PR units) concluded that the architecture is sound but the quality budget's allocation
is off. The evidence is a 30% follow-up-correction plan rate and a 27% cumulative deletion rate,
both observed under a per-PR budget of 8 review cycles + 8 scan cycles with 5 role types attached —
meaning the marginal return on adding yet another reviewer was already near zero.

Since reasona inherited this same budget shape (`MAX_REVIEW_CYCLES=8`/`MAX_SCAN_CYCLES=8`/
`MAX_TOTAL_FIX_CYCLES=16`) from dev-ralf, the diagnosis carries over too. But with no production
history of its own yet, the numbers themselves do not carry over — what carries over is the
structural cause behind them.

### 3.7.1 Decomposing budget inefficiency into three axes

The ceiling numbers themselves are not the cost. The actual spend happens along three axes.

| Axis | Owning module | Status |
|---|---|---|
| cost per cycle | `cycle_gate.recheck_route()` | already implemented but not yet wired in — now wired into `pr_cycle` |
| number of cycles | `cycle_gate.ConvergenceTracker` | new |
| which rule terminated it | `cycles_log` | new |

**The number-of-cycles axis was the unresolved point.** `RecurrenceTracker`'s termination
condition only fires when the same finding key survives a fix. A PR where a different set of
MUST_FIX findings shows up every cycle keeps getting `PROCEED` from `recurrence.decide()`, only
FAILing after burning through the entire 8-cycle stage ceiling. `recheck_route()` only lowers
cost per cycle and does not touch this axis at all.

`ConvergenceTracker` judges not the sameness of findings but the **downward trend in their count**.
Where dev-ralf's escalation trigger was `cross_reviewer_convergence` (agreement across reviewers),
this is its time-axis dual — it looks at agreement across cycles rather than agreement across
reviewers. Where the two rules overlap on the same key, the check order was arranged so that the
more specific recurrence-side reason is the one recorded.

### 3.7.2 Three mechanisms adopted, then withdrawn — the structure gate, the plan-size cap, and the approval gate

These were derived from the original analysis, implemented, and then removed. The reasons for
removal are recorded here so that anyone re-reading the same analysis and reaching the same
conclusion does not have to retrace the same steps back out.

**The structure gate.** It deterministically judged file size, single-PR growth, cross-file
duplication, dependency direction, and public-API growth. **The judgment itself is real** — a
reviewer reading a diff cannot, in principle, see an 11,288-line file growing by 200 lines at a
time. The reason for removal lies elsewhere.

The checks differ in how well they fit as hard gates. A refactor that splits a file up improves
`max_file_lines` while violating `max_added_lines_per_file`. But a waiver goes into `reasona.yaml`
per `(check, path)` and is **permanent and repo-scoped**, whereas the exemption a refactor needs is
**temporary and PR-scoped**. Editing the repo's settings and then reverting them for a single
refactor is the wrong tool, and in practice waivers pile up reflexively — exactly the failure this
gate was meant to prevent.

Reviving it would need a unit-scoped, plan-recorded waiver and `type: refactor` awareness, and
`structure_gate` had no concept of a PR unit at all (`ship_gate` calls it against the whole
repository).

**The plan-size cap (5 units).** Its basis was a correlation where the two largest plans on record
caused a second round of correction — and it was **N=2**. More decisively, the claimed mechanism
is not fixed by splitting — if the problem is "PR 1's learnings can't reach PR 12's spec," writing
plan B before executing plan A has exactly the same issue, since nothing enforced sequential
authoring. In exchange, dependency relationships get scattered across multiple documents and the
DAG fragments. It was a trade that worsened the real structure in exchange for a proxy metric. The
actual fix — in-plan revision — is blocked by the former framework's up-front declarative stage DAG (§3.7.4).

**The first-unit approval gate.** Its intent was "a human approves the contract shape the first PR
sets," but all three parts of the implementation were off.

- `approval_required` was passed only into the `_run_dev_fix` path, so it only ever fired **when
  review found a MUST_FIX.** If the first PR passed cleanly, approval never happened at all — a
  structure that claims to approve the contract but only calls in a human when it failed.
- There was no production call site for the `on_awaiting_approval` callback. Once a task enters
  `pending_approval`, the driver silently polls for up to 24 hours and the human has no idea they
  were even supposed to be called.
- the former framework's `PENDING_APPROVAL` means "complete, but not yet in effect," so what is being approved
  is the effect of a dev-fix task, not a PR merge.

The one thing that actually acted as a human gate was simply the fact that `--merge` defaults to
off — and that is a default, not an approval.

**What remains.** `poll_task`'s handling of `pending_approval` is kept. Since we never set
`approval_required`, our own tasks never enter that state, but this is a defense against a state
machine we do not own, and it is covered by tests — it is a guard against external state, not a
defunct feature of our own.

### 3.7.3 Executable acceptance criteria — `acceptance.py`

plan-format already requires "Tests (positive + negative)" on every PR, but only as **prose**. A
reviewer confirms the item exists, not that it runs. The observed consequence is an
INCOMPLETE-MERGE case (a merge landing with the named test symbol never actually written) — added
review does not catch this, because every reviewer reads the same diff, and an absence does not
show up in a diff.

**Run this from the driver, not from the former framework's `completion_signals`.** Two facts were confirmed
from the installed 3.15.1 source, and together they rule out that placement.

1. Signals are evaluated against `orch._workdir` (a single fixed project root) —
   `task_lifecycle.py:3916`'s `executor.submit(verify_task_completion, task, orch._workdir)`. Not
   the per-task worktree the agent actually worked in.
2. **That evaluation happens before the agent's branch is merged.** The janitor future is resolved
   in `task_lifecycle.py:4055`'s `_resolve_janitor_result()`, and the merge happens afterward,
   inside `_reap_and_cleanup_session()` at :3061's `orch._spawner.reap_completed_agent()`.
   Moreover, task completion after the merge is itself conditioned on the janitor having passed
   (:3076's `if janitor_passed and not skip_merge and merge_ok`).

So at the moment a `test_passes` command runs, the PR's code is not, with certainty, present in the
tree that command targets — it still exists only on the `agent/<id>` branch. Placing AC there is
not merely risky; it either always fails, or vacuously passes by checking pre-existing code. This
is the same structure `gate_check.py` uses to get around the same constraint, by reading a file the
driver wrote at the root.

Side note confirmed: `skip_merge` is decided by `_evaluate_approval_gate()`, so approval mode
affects whether the merge happens but does not change this ordering itself.

`expect` is restricted to exactly three values: `exit0`/`exit_nonzero`/`stdout_matches`. Without
`exit_nonzero` there is no way to express "this input must be rejected," and a negative test
silently degenerates into just another positive test. A timeout is treated as a failure, not as
undetermined — leaving it undetermined would read a hung command as "cannot judge, proceed," which
is precisely the silent pass this gate exists to stop.

Partial passes are not defined. "7 of 9 passed" reintroduces exactly the judgment call this gate
was built to remove.

**Explicitly out of scope**: whether a criterion is *correct* is not verified. A badly defined AC
deterministically approves a bad state. That layer belongs to plan authoring and its multi-reviewer
convergence. Blurring that boundary turns AC back into prose.

**Unlike dev-ralf's `make ci`/language-specific build+test gate, `acceptance:` is opt-in per plan
unit, not unconditional.** dev-ralf's `/gh-pr` §4 runs `make ci` (or `cargo test`, or the
repo-appropriate equivalent) automatically for any source-touching change, with no way for a plan
author to omit it. reasona has no such automatic step anywhere in its pipeline — not in
cycle-0, not in review/scan, not in `gh_pr.py` (deliberately not ported, §3.12: re-running a
build/test gate there would duplicate what `acceptance:` already covers, IF the plan declared it),
not in `gh_review.py` (which only watches the target repo's own external CI, §3.13). `ship_gate`'s
own acceptance axis passes WITH A WARNING, not a failure, when a unit declares no criteria at all
(`ship_gate._acceptance_outcome()`) — so a plan that never writes an `acceptance:` block gets zero
build/test verification anywhere in this pipeline, silently.

**Consequence: plan authors must declare a build/test acceptance criterion for every source-touching
PR unit to get behavior equivalent to dev-ralf's unconditional gate.** This is a requirement on the
plan document itself, written by whoever authors it — reasona has no plan-generation step of
its own to enforce this at (plans are consumed as already-written input, from a human or from the
separate `reasona-plan`/`plan-ralf`-successor repo; see `README.md`'s own note on that boundary).
Concretely, every PR unit whose `files:` touch source should include something in the shape:

    acceptance:
      - id: AC-<index>-1
        cmd: "cargo test -p mycrate"        # or `make ci`, `pytest`, etc. -- whatever this repo's own build/test entry point is
        expect: exit0

Omitting it is not an error reasona currently surfaces loudly (a warning, not a block) --
readers of a plan should treat a source-touching unit with no `acceptance:` block as under-specified
relative to what dev-ralf would have guaranteed for the same change.

### 3.7.4 The manifest parser and the plan-size cap

`parse_plan_units()` had only its prose-fallback path implemented, even though plan-format
specifies the manifest as authoritative. `acceptance:` is structured data with no home in the
prose fallback, so introducing a manifest parser was a precondition for AC — this was original
design rather than a migration, which made it cheaper than it might otherwise have been.

The plan-size cap was introduced and then removed (§3.7.2).

**In-plan revision (the latter half of proposal 2) was not adopted.** the former framework's plan.yaml
declares its entire stage DAG up front, with no surface for adding or editing a stage mid-run.
dev-ralf, being its own scheduler, could recompute the ready-set every wave, but handing that
scheduling over to the former framework was this project's design decision (§3.5.3). This is the price of
moving to that substrate, and the alternative (compiling and running each PR unit separately, in
sequence) gives up some of the parallel-DAG benefit. This will be judged once §3.7.6's measurements
are in.

**The runtime feedback loop (the source analysis's other deferred proposal) was also examined and
not built.** It is product-specific — what "the runtime told us this was wrong" means depends on
the target product's own observability, which this project cannot assume. Its general form already
exists here in a substrate-agnostic shape: post-merge acceptance (§3.7.3's `acceptance.py`, run as
a pre-merge gate today, extendable to a scheduled post-merge check) is the same idea — verify a
claim by running it — without requiring a product-specific feedback channel.

### 3.7.5 `poll_task`'s handling of the approval wait

The approval gate itself was removed (§3.7.2), but the polling fix that surfaced alongside it while
implementing it is kept. `_TERMINAL_STATUSES` did not include `pending_approval` and there was no
separate handling either, so a task entering that state was polled all the way to the ordinary
timeout and then failed **as if the agent had hung.** A human's response time and an agent's work
time are different timescales, so they are split into a separate deadline with a one-time
notification. This is a defense against a state machine we do not own, and it is pinned by tests.

### 3.7.6 Measurement — `cycles_log.py`

The original analysis ranked attribution measurement 5th in priority; for reasona it is 1st.
dev-ralf has to retrofit measurement after the fact, but reasona has zero execution history, so
this is the one and only moment measurement can be built into the design from the start. The
original analysis itself noted in its final reservation that "running proposal 5 first could
replace this analysis's own conclusions with actual measurement."

One row per role dispatch and one row per gate decision are appended to `.reasona/log/cycles.jsonl` (renamed from `.reasona/cycles.jsonl`, §3.18).
The join key is `Finding.key()`, which excludes the line number, so a fix that shifts line numbers
does not cause the same finding to be mistaken for a new one. Since instrumentation must never be
able to fail a PR cycle, it swallows every exception — a missed measurement is a cost, but a cycle
aborted by its own logger is a defect.

Once this record is populated, the following table becomes computable, and only then does a real
basis exist for deciding which role to cut.

| Category | Judgment |
|---|---|
| caught by both gate and AC | that role's marginal return is low |
| caught by gate only | review's unique value — keep it |
| caught by AC only | a review blind spot — expand AC |
| caught by neither | a post-merge defect — a gap in AC's design itself |

### 3.7.7 Memory — a generated artifact, not authored content

`.reasona/log/memory/*.md` (renamed from `.reasona/memory/`, §3.18) is **generated** from `cycles.jsonl`. The constraint that it must never be
hand-written is itself the design. The memory directory is the same kind of surface as skill
documentation, and skill documentation bloats not because of its format but because adding an entry
is easy while nobody is ever responsible for removing one — dev-ralf's own `SKILL.md` reached 472
lines, much of it explaining why superseded revisions were wrong, all of it loaded into every
agent's context on every run. Moving that habit into `memory/` would just reproduce it.

Generation gives three properties for free, with no discipline required — drift is impossible
because it is computed from what actually happened, patterns that have stopped recurring
automatically disappear because only the most recent `window_units` units are read, and a
recurrence threshold plus an injection cap bound its size.

Clustering uses exact matching only (the same `(path, symbol)`, or the same normalized contract
text, across different PR units). Paraphrases are deliberately not clustered — memory shapes what
the next reviewer sees, so a wrong cluster actively misdirects attention. The cost of missing a
pattern is smaller than the cost of manufacturing a false one.

Retrieval is scoped to the intersection of a PR unit's already-declared `files:` and a memory
entry's `scope_files:`. Both search keys already exist on either side, so there is no added cost.
An unrelated PR sees no change to its prompt.

Anything the program can enforce is not put into memory. That belongs to `structure_gate` or an
acceptance criterion; what goes into memory is a deliberate choice to remind the model of something
the pipeline itself can guarantee.

### 3.7.8 The composite gate — `ship_gate.py`

Having each gate built separately with its own CLI attached is exactly the state the analysis this
work started from was pointing at. The checks are merely *available*; running them still depends
on operator discipline. "The reviewer asserts completeness" and "the operator remembers to run the
completeness checks" are the same defect wearing a different actor. A gate that must be remembered
is not a gate.

`ship_gate.evaluate()` is the single point that decides a PR unit's merge/no-merge outcome, and the
judgment is a logical AND.

| Axis | Source | What it measures |
|---|---|---|
| review | `pr_cycle`'s `CycleResult.verdict` | whether the cycle converged |
| acceptance | `acceptance.py` | execution results of the claims the plan declared |
| structure | `structure_gate.py` | structural violations |

**No weighting and no override path.** A composite gate invites the idea that an excellent result
on one axis excuses a shortfall on another ("the review was thorough, so a missing test can be a
follow-up"). The three axes measure different things and none substitutes for another — review
cannot execute a test, a test cannot see a 10,000-line file, and a line count cannot judge whether
a contract holds.

All three checks run even if one fails. All three are cheap relative to a review cycle, and this is
what separates an author fixing things one round at a time from fixing everything in one pass — the
same reasoning as `acceptance.run_all()` not stopping at the first failure.

A call that does not pass a `cycle_verdict` (e.g. from CI) **explicitly reports the review axis as
skipped.** Silently treating "made no claim" as "passed" is exactly how a gate loses its meaning.

**It does not perform the merge.** It only returns a verdict. The merge tail
(`sync-main → /gh-pr → /gh-review → up-to-date gate → final_audit → squash-merge`) is not yet built
— and because verdict and action are kept separate, this can be used unchanged from a CI step, a
pre-merge hook, or a driver call.

### 3.7.9 Querying — `cycles_query.py`

`cycles_log` only records. Without querying, the record is inert, and every question it was built
to answer stays answerable only as opinion. This project's deferred decisions explicitly condition
themselves on "once measurement results are in" — which of review/bugbot/compliance to cut, when
an undeclared AC should be promoted to a rejection, how far the 8/8/16 ceilings sit from the
observed distribution — and a log with no query resolves none of them. In other words the deferral
becomes permanent **by structure**, not by evidence. This module removes that structural
permanence.

Every query is a count, a group-by, or a set operation, and none of it estimates. The output is a
table for a human to judge, not a recommendation.

```
role attribution (exact)
  role          first  dup  uniq  total
  reviewer         4    1     3      4
  bugbot           1    0     1      1
  compliance       0    1     0      1
```

**`unique` matters more than `first_catch`.** first-catch is decided by append order — i.e. the
driver's actual dispatch order — so a role that runs later within the same cycle is structurally
disadvantaged (in scan, bugbot dispatches before compliance). A role with high `duplicate` and
`unique` near zero is a drop candidate, and the table supports that conclusion directly, with no
interpretation needed.

```
acceptance coverage: 2/3 units declare criteria (67%), 1 passed, 1 failed
gate vs acceptance (units with declared criteria only)
  gate_only=1  acceptance_only=1  both=0  neither=0
```

`gate_vs_acceptance()` produces the four-way split above. It counts only units that **declare** an AC —
a unit that does not declare one cannot testify to "what would AC have caught," and counting it as
"AC caught nothing" would misread plan coverage as AC's value.

**The one approximation is isolated and labeled.** `effective_findings()` uses "did a later commit
touch the same file" as a proxy for effectiveness. The original analysis measured this same proxy
at 84% at this exact point, found the control-group base rate to be 77%, and wrote "excluded from
the judgment basis." It is disabled by default (`--effective`), reported in a separate section, and
never mixed with the exact counts.

### 3.7.10 Aligning the prompt layer and per-unit profiles

Prompts were the only thing in this project still on three layers (project → global → package).
`config_file.py`'s `reasona.yaml`, and `legacy_config.py`'s template, are both global+project —
two layers, nothing beneath. The package layer was removed to bring prompts into line.

Consistency alone is not the reason for removal. The copy inside site-packages is a layer the
**operator can neither edit, nor see in the repository, nor know is even the one answering.** A
repository that believes it has customized its review prompts may, for a role file it forgot to
add, be silently reviewed against the package's copy instead. If neither layer exists, it returns
`None` and the cycle ABORTs — a consistent extension of the same rejection already applied to a
profile name that does not exist.

Priority is resolved **per file.** If a project overrides only `review.md`, `bugbot.md` still uses
the global one. It is not a wholesale swap of the entire profile directory.

This repository commits its own `.reasona/prompts/rust-dev/`. It is the file this repository
actually uses, while also serving as a checked-in example of what an operator would copy to
`~/.reasona/prompts/rust-dev/` to build the global layer — the same structure as
`.reasona/legacy-template.yaml`.

**Per-unit profiles.** Once a single repository mixes language modules, a single repo-wide
`dev-profile:` cannot express it. A Rust crate and a Python service need different review policies,
and reviewing a Python service against a Rust-aware prompt is worse than having no profile at all —
it produces confident findings drawn from the wrong rulebook.

So a profile is resolved per PR unit, keyed on the `files:` that unit already declares in the
manifest (the same key `memory.select()` uses, so there is no added cost).

| Priority | Source |
|---|---|
| 1 | the pr_unit's own `profile:` — the author's explicit statement |
| 2 | a `dev-profile-map:` glob match — declared once per repo |
| 3 | `dev-profile:` — the repo's default |
| 4 | `"rust-dev"` |

A file that matches nothing in the mapping is **ignored**, not counted toward the default profile.
A PR that touches both `crates/x/lib.rs` and `README.md` is a Rust PR; counting the README toward
rust-dev would cause a conflict on every documentation change.

**If a unit's files map to two profiles, it is rejected rather than resolved.** Picking the most
specific glob, or a majority vote, would also be deterministic, but it would **silently** paper
over the fact that a unit spanning two languages gets reviewed against only one language's policy
while the other half is checked against no rulebook at all. This is the same class of fallback
failure this module already rejects for a nonexistent profile name. The author either states
`profile:` explicitly or splits the unit — and splitting is a direction the 5-unit cap already
nudges toward anyway.

Validation happens at compile time, inside `compile_to_legacy_plan()`. A plan defect should
surface while the author still has the plan open, not an hour into execution when `pr_cycle`
happens to reach that stage.

**The package layer this section removed was reinstated, per an explicit operator decision.**
`reasona.plan.prompt_profile` (make-plan's own role-prompt resolver) kept its packaged
`rust-plan` default the whole time, on the grounds that plan-ralf's roles are the same
plan-document assurance policy dev-ralf itself ships, not something a target repo authors per its
own language — a packaged default there is "the policy nobody customized," not "a policy nobody
chose." That asymmetry between the two resolvers stood until an operator judged it not worth
keeping run-plan's prompts two-layer-only just for internal consistency with `config_file.py`;
`rust-dev` and `python-dev` (this repository's own two profiles, unchanged in content) are now
packaged the same way `rust-plan` is, at `reasona/reference/prompts/<profile>/<role>.md`. The
`.reasona/prompts/rust-dev/` and `.reasona/prompts/python-dev/` directories this repository used to
commit are gone -- their content is the packaged copy now, and `.reasona/prompts/` in a target
repository (this one included) is reserved for an operator's own override, exactly as it already
was for `.reasona/prompts/rust-plan/` on the make-plan side. `resolve_prompt()`'s per-file, per-role
None-on-total-miss behavior is otherwise unchanged: a profile name that is neither `rust-dev` nor
`python-dev`, and is not defined in either writable layer, still returns `None`.

### 3.7.11 Plan orchestration — `orchestrate.py`

`plan_compile` knows units, `files:`, `depends_on:`, and profiles; `pr_cycle` reviews one unit
under one profile; `ship_gate` decides one unit's merge/no-merge. Nothing connected these three, so
per-unit profile computation had no caller, and executing a plan meant an operator invoking all
three modules by hand per unit, hand-deriving the arguments each time — one layer up from the
"available but must be remembered" state `ship_gate` removed.

**The dev stage IS here now, per unit — this reverses an earlier design decision.** An earlier
version of this section said the opposite ("the dev stage is not here... owning it here would mean
reimplementing a DAG scheduler"), when `cli.py` compiled every unit's cycle-0 into one multi-stage
the former framework plan.yaml and dispatched it as a single `legacy run`, entirely before this module ran.
That turned out to be the wrong call: the former framework's own merge-back landed every unit's commits on the
SAME shared `workdir` checkout before any unit could have its own isolated branch, which is exactly
backwards for opening a per-unit PR (§3.11 has the full account). Fixed by moving cycle-0 dispatch
in here, per unit, into that unit's own fresh worktree, immediately before that unit's own
review/scan — no DAG scheduler is being reimplemented, since this module's own unit scheduler
(already enforcing `depends_on` via `_blocking_dependency`) is sufficient once cycle-0 no longer
needs the former framework's stage-DAG to sequence units at all.

**On a dependency failure, downstream units are skipped, not attempted.** Since the precondition is
an unmerged contract, a review of that unit would target a shape that does not exist, and any
finding produced would just be noise the author has to re-triage after the upstream is fixed.
`skipped` is a distinct outcome from `failed` — reporting "1 unit broken, 4 not run" as "5 failed"
misstates what happened.

A dependency index not present in this plan is **ignored.** Depending on a unit already merged from
a previous plan is legitimate, and rejecting it would make the plan-splitting the 5-unit cap
encourages impossible in the first place. A cycle is fatal — there is no satisfying order, and
falling back to declared order would silently review at least one unit against an unbuilt
dependency.

**Approval applies only to the first unit.** `pr_cycle` left this decision to its caller because it
only ever sees one unit at a time (§3.7.5), and this layer, which sees the whole plan, is that
caller.

**One server per plan.** Spinning up a fresh server/orchestrator for every unit is the same kind of
arbitrary cost as doing it per role (§3.5.4). A `server=` argument was added to `run_pr_cycle` to
reuse an external handle, but **a server this layer did not start is not stopped by it either.**

**Profile conflicts surface before execution.** Because every unit's profile is resolved up front,
a plan with a unit spanning two languages is rejected before the first agent is even spawned — not
after four units have already merged. Conflicting units are reported **all at once**, not just the
first one found.

### 3.7.11.1 `blocked` is a distinct outcome from `failed`

`UnitOutcome.status` used to be one of `shipped` / `failed` / `skipped` only. Every non-passing
final-phase outcome (`gh` unavailable, a sync conflict whose fix budget ran out, `final_audit`
failing, a ship-gate fix budget exhausted, the final phase not settling within
`MAX_FINAL_PHASE_ROUNDS`) collapsed into `failed` — the same label as "review/scan actually
evaluated this code and it does not meet the bar." That conflated two operationally different
situations: a `failed` unit's code was judged and found wanting, so the right response is editing
the plan or the code; a unit stopped by, say, `gh` not being authenticated was never judged at all,
so the right response is fixing the environment and re-running the exact same command.

**Fix: `status` gained a fourth value, `blocked`.** `pr_cycle.py`'s review/scan loop already
produces two different terminal verdicts from `cycle_gate.evaluate()`'s own `action` field — `FAIL`
(the `"fail"` action: budget exhausted against real MUST_FIX findings, `RecurrenceTracker`'s
stop-the-world, or non-convergence) and `ABORT` (the `"abort"` action: `ERROR` — role/model
unavailable — or an INCONCLUSIVE role's retry budget exhausted, which `cycle_gate.evaluate()`'s own
comment already called "an environment problem, not a code one"). `orchestrate.py` used to map both
to `verdict="FAIL"` and both to `status="failed"`; it now preserves `ABORT` as its own
`CycleResult.verdict` and maps it to `status="blocked"`. Everything final_phase.py itself reports as
`BLOCKED` (§3.9) is mapped to `status="blocked"` the same way, replacing the old blanket `"failed"`.

Nothing about `_blocking_dependency`'s own logic needed to change — it already treats any
`status != "shipped"` as blocking a dependent, so `blocked` and `failed` behave identically there,
and the ledger stores whichever string is passed without validating it, so a `blocked` unit is
retried on the next run exactly like a `failed` one.

## 3.8 Live end-to-end verification (2026-08-18) — 11 defects

The full path `compile-plan → legacy run (dev cycle-0) → run-plan
(review → scan → ship)` was run against a real repository, at real cost. The final result:

```
plan run: 1 shipped, 0 failed, 0 skipped
  [shipped] pr-1 (generic): review + acceptance + structure all clean

  dispatch review c1 reviewer    gate=PASS
  dispatch scan   c1 bugbot      gate=PASS
  dispatch scan   c1 compliance  gate=FIX_REQUIRED  mf=1
  decision   spawn_fix           1 MUST_FIX finding(s)
  dispatch scan   c2 bugbot      gate=PASS
  dispatch scan   c2 compliance  gate=PASS
  decision   pass
  acceptance declared=True passed=True ['AC-1-1']
  ship       passed=True  gates={'review': True, 'acceptance': True, 'structure': True}
```

The whole designed path was confirmed live — compliance catching a MUST_FIX → `cycle_gate`
deciding `spawn_fix` → dev fixing it → the finding disappearing on rescan → AC execution → the
triple-gate composite verdict.

**11 defects were fixed along the way. 10 were this project's own, and all of them were the kind
no unit test could ever have caught** — contract mismatches, process lifetimes, path resolution.
They only surface when a real agent, in a real worktree, produces real output.

### 3.8.1 the former framework's three execution modes, and a mode-selection mistake

The single largest error produced three separate defects from one root cause. the former framework offers
three execution modes, and only one of them is a resident daemon.

| Mode | Invocation | Lifetime |
|---|---|---|
| batch | `legacy run <plan>` | spawn → execute → merge → **exit** |
| batch engine's claim loop | `python -m ...orchestration.orchestrator` | **self-stops** when the queue empties (by design) |
| cluster-resident | `legacy serve` + `legacy worker` | **blocks until SIGINT/SIGTERM** |

`legacy_server.start_server()` originally used `legacy start`, which is a **bootstrap** that
decomposes and executes the seed's `goal:` — not a server that accepts external POSTs. The observed
symptoms matched exactly — the server came up and `POST /tasks` returned 201, but `/health`
reported `spawner: {pid: null}`, and every dispatch sat queued until the poll timeout.

Switching to launching the orchestrator module directly got tasks running, but exposed the next
layer of the same problem — `Quiescence confirmed after 2.0s settle window - self-stopping`. The
moment the review stage's queue emptied, it self-terminated, leaving nothing to claim the scan-stage
tasks queued afterward. This is not a the former framework limitation but the result of **misusing the batch
engine as a daemon.**

`legacy worker` is the mode actually designed for this shape (`worker_cmd.py:636` — "Main worker
loop. Blocks until SIGINT/SIGTERM"). After switching to it, the pipeline ran to completion.

**A side effect: this also opens up a remote-execution path.** `worker` accepts `--server URL
--token`, so the executor no longer has to live on the same machine that submits tasks. A central
node binds every interface with `LEGACY_BIND_HOST=0.0.0.0` + `LEGACY_CLUSTER_ENABLED=1`, and
`serve` is documented as a container's PID-1 resident node. Had the batch mode been kept, this path
would have been foreclosed entirely.

### 3.8.2 Contract mismatches — the prompt and the parser assumed different shapes

Both cases had the parser fail to handle a shape the prompt itself instructs. Neither raised an
exception, so neither was visible statically.

**ADVISORY's `-- description` tail.** `review.md` instructs
`- [MEDIUM|LOW] path[:line] [symbol] -- <description>`, but `_ITEM_RE` had no slot for that tail,
so every advisory written exactly as instructed was dropped entirely. Since advisories do not
affect the gate (PASS vs PASS_WITH_NOTES), nothing failed loudly — it simply never reached
`cycles.jsonl` or memory, which is a worse outcome for a measurement-based system.

**bugbot/compliance's wire shape.** `pr_cycle` selected its parser by role name
(`_KV_ROLES = {bugbot, compliance}` → KV parser). This assumed dev-ralf's Rust-monorepo profile,
which delegates those roles to an external skill, but this project's own `rust-dev` profile
requires all three roles to use the same `||` text contract. As a result, perfectly well-formed
text output was judged "no BLOCKING_JSON → ERROR," and **the entire scan stage aborted.**

Correction: **the wire shape is a property of the prompt, not the role.**
`finding_adapter.parse_role_output()` now judges by the presence of a literal marker
(`BLOCKING_JSON=` / `=== <skill> RESULT ===`). If the marker is present, it is KV; if not, text.
Since this is an exact match rather than an inference, a body with the marker present but broken KV
still correctly fails as KV parsing (ERROR) — preserving worker.md's "missing block → cycle FAIL."

### 3.8.3 Path resolution — anything not absolute gets written into the worktree

Because `--workdir .` was relative, `raw_output_path` also ended up relative, and the agent
resolved it **against its own worktree** and wrote the file there. The agent's own log shows this
exactly.

```
[Write] .sdd/worktrees/reviewer-<id>/.reasona/runs/pr-1/reviewer-c1.raw.txt
[RESULT] subtype=error_max_turns cost=$0.2035 turns=23
```

The driver looks in the project root, so it finds nothing. The agent burned its remaining turns
searching for the file and died with `error_max_turns`. `run_role()` now absolutizes `rundir` via
`.resolve()`.

### 3.8.4 Seed placement — the symlink is required, but must never be tracked

The symlink design in §3.5.3 was only half right. The link itself is required and works (re-
confirmed that without a root file, the orchestrator dies with `FATAL: no adapter configured`).
But **if it is committed**, git materializes it into every agent worktree, and the former framework's
isolation check rejects it.

```
Worktree isolation violation: Symlink 'legacy.yaml' points into
parent repo mutable state
Cannot create workspace for agent backend-<id>
```

Zero agents again. the former framework's own worktree exclusion list already listing `/legacy.yaml`
alongside `/.sdd/`·`/.env`·`/CLAUDE.md` confirms the intent — the root file is not meant to enter a
worktree at all.

So `ensure_legacy_yaml()` now creates the link and adds `legacy.yaml` to the target
repository's `.gitignore`. Being untracked means it does not exist in a fresh clone —
**the link is guaranteed on every call**, and it no longer early-returns just because
`.legacy/` already exists. An early return there means a freshly cloned repository is
guaranteed to hit a FATAL on its first run.

### 3.8.5 Removing the dev step's completion_signal

The generated dev step was carrying `gate_check .reasona/review-<stage>.json` as its signal.
Review runs **after** it in `pr_cycle`, so the file does not exist yet, and the janitor exits
non-zero, so **every first attempt failed.** That failure entered the former framework's retry path, respawned
the agent, and escalated its model on the 2nd attempt — a configuration that deterministically
triggered the credit burn §3.6 covers, on every single PR unit.

Moreover a signal cannot even hold for the dev step's own output here. The signal is evaluated
against `orch._workdir` (a fixed project root) and **before** the merge (§3.7.3). The code under
test is not in the tree the command runs against.

The conclusion is that gating belongs entirely to `ship_gate`, and a signal-free dev step is
auto-completed by the former framework via the agent's git commits — that is the honest amount of verification
available at that point.

### 3.8.6 An upstream defect — `AgentLogSummary` serialization

The one item that cannot be fixed on our side. When an agent finishes and exits,
`handle_orphaned_task` builds the completion payload from `collect_completion_data()`'s result, and
the `AgentLogSummary` inside it is not JSON-serializable, so `POST /tasks/{id}/complete` dies with
an exception.

```
TypeError: Object of type AgentLogSummary is not JSON serializable
```

The task gets permanently stuck at `claimed`. Confirmed live — a review agent wrote its full report
normally and exited, while the dispatch side waited out the entire 30-minute timeout.

The defense is to **treat the output artifact, not task status, as the completion signal.** This is
not a workaround bolted on afterward but the original contract — file handoff was already adopted
precisely because `result_summary` does not carry the agent's report (§3.5.4), so the file's
appearance was already the definition of "the role is done." Status is a secondary signal, and
when the two disagree, whichever side has an actual artifact wins. Two consecutive polls with an
unchanged file size are treated as recording-complete.

### 3.8.7 The remaining three

- **`final_audit` missing from the role whitelist.** The `role_model_policy` block also acts as
  the task server's role whitelist (measured: a role not on the list gets a 400). This was a
  latent defect that would have failed the instant the merge tail dispatched `final_audit`, so it
  was declared in the template.
- **`gate_check`'s traceback.** When the file is missing, it now returns a diagnostic containing
  the path plus exit code 1, instead of a traceback. "Nobody ever wrote a verdict" and "the verdict
  was FAIL" need to be distinguishable.
- **An invalid `approval:` key.** The seed parser had been silently ignoring it
  (`Ignoring unknown top-level key 'approval'`). the former framework's `approvals:` is a tool-call approval
  gate, an unrelated concept. The actual mechanism for merge approval is
  `TaskCreate.approval_required`, which `orchestrate` sets on a plan's first unit.

## 3.9 The final phase — `final_phase.py`

Renamed from `merge_tail.py`: that name described only the last step (a squash-merge), but the
module now also owns the sync-conflict fix loop, the conditional final audit, and ship_gate's
verdict itself (§3.9.4) — a squash-merge is just where it ends, not what it is.

Implements the final third of `worker.md`: `sync → final_audit → ship_gate` runs as one
self-verifying loop (§3.9.4) — the design in this section predates `gh-pr`/`gh-review` (§3.12/
§3.13) even existing in this project, and describes that loop's INTERNAL structure only.
**Where this loop sits relative to `gh-pr`/`gh-review` is covered in §3.14.5, not here** — it moved
once, incorrectly (appended after them instead of worker.md's real position), and was corrected.
`ship_gate`'s verdict used to be computed by `orchestrate.py` before the tail ran at all; it moved
inside the tail, and behind sync and the audit, for the reason in §3.9.4.

**Merging is opt-in.** `merge=False` is the default, stopping at PR creation. A squash-merge is a
hard-to-reverse external action that rewrites the real repository's default branch, so the caller
must ask for it explicitly, and it must never be something discovered only after the fact. The
earlier steps (sync, audit, message construction, PR creation) are safe to run repeatedly.

**What still fails with a name rather than being retried.** `gh` missing, `gh` not authenticated, a
non-conflict sync failure (fetch failed, nothing to point dev at), a rejected squash title, a PR
that has fallen behind base at the final pre-merge check: each returns a `blocked` naming its exact
condition, immediately, because none of these are something dev editing files can fix. A conflict
is the one sync failure that IS handled by a fix loop instead (§3.9.2) — everything else here still
degrades to "blocked," never "merged anyway" or "silently skipped," because a merge tail that
occasionally does nothing is worse than one that refuses outright.

### 3.9.1 Why `final_audit` is conditional

A unit that passed both review and scan on its first cycle is one that **three independent roles
already read and found nothing in.** A full-PR audit at that point would largely just re-derive
the same result.

Where an audit earns its cost is when **fixes have accumulated.** Each fix is a change no reviewer
has ever seen in its final combined form, and interaction between fixes is exactly what per-cycle
review structurally cannot see. So the trigger is `budget.total_used > 0`.

The audit runs in the `"final"` phase of the **same `FixBudget`** review and scan already consumed
(`MAX_FINAL_CYCLES` = 3, matching dev-ralf's own `final` cap — §3.14.8). Giving it a
separate budget would let a PR spend 8+8+3+3 cycles (review +
scan + final + sync, §3.9.2) while every stage still reports itself within its own ceiling, and
giving it a fresh `RecurrenceTracker` would let it forget that a finding the audit raises already
survived one fix earlier. So `pr_cycle` exports budget and recurrence via `CycleResult`.

The audit dispatches under the `compliance` role. What makes an audit an audit is the prompt, and
the former framework's role whitelist and per-role worktree conventions are shared with it — this keeps the
tail from depending on a target repository's `role_model_policy` necessarily having a
`final_audit` entry. **The model** comes from `resolved["final_audit"]`, so the audit runs under
whatever model that resolves to.

### 3.9.2 sync is a merge, not a rebase — and a conflict is now a fix loop, not a block

The branch may already have been pushed, and rebasing published history turns every subsequent push
into a force-push, at which point the final pre-merge check can no longer tell it apart from someone
overwriting another person's work.

**A merge conflict used to be an immediate terminal block**, on the same footing as `gh` being
missing. That was wrong: unlike a missing `gh` binary, a conflict is a defect dev can resolve by
editing files, exactly like a review MUST_FIX — and reasona's own completion contract is that a
run reaches a shipped PR unless something genuinely outside its control stops it (network, `gh`,
`git` itself). `sync_main()` now leaves a real conflict in place (conflict markers on disk,
`MERGE_HEAD` still set) instead of auto-aborting it, and `run_sync_cycle()` dispatches dev with the
conflicting paths, instructing it to resolve the markers and run `git commit --no-edit` to conclude
the merge, then retries. Bounded by the `"sync"` stage of the same `FixBudget` (`MAX_SYNC_CYCLES` =
3) — the same shape as every other stage in this pipeline. Every retry starts by aborting any merge
left over from a previous attempt where dev edited files but never committed, so a cycle that fails
never leaves the tree stuck mid-merge; a non-conflict sync failure (fetch failed, no conflicting
paths to name) still blocks immediately, since there is nothing there for dev to fix.

**Up-to-date is still re-checked right before the actual merge call**, separately from the final
phase loop below — `create_pr()`'s own push/`gh pr create` round trip is more time for base to move
in. Unlike a conflict found during sync, a failure here is not looped back into the final phase; it
still blocks immediately (§3.9's "what still fails with a name").

### 3.9.3 The squash message

`squash.build` is the single generator, and `squash.guard` independently re-derives validity rather
than referring back to it. A mismatch between the two means they disagree, not "go fix the message
by hand." A `T#` (title) violation blocks the merge; a `B#` (body-only) violation still allows a
merge with just the title — `squash.classify`'s TITLE_ONLY judgment. GitHub appends
` (#<pr>)` to the squash title itself, so `build` never appends it.

### 3.9.4 `run_final_phase()` — why ship_gate moved behind sync and the audit, and why the tail is a round-bounded loop

`ship_gate.evaluate()` runs `acceptance.run_all()` against whatever is on disk when it is called.
The original pipeline called it BEFORE the merge tail (`orchestrate.py`, computed once, passed into
`run_final_stage()` as an already-decided `ship_decision`), then ran sync and the audit afterward.
Both of those change what is on disk — a sync conflict resolved by dev (§3.9.2), a fix from the
audit (§3.9.1). So the original order stamped a PASS on code that was not what actually ended up in
the PR: neither a sync-conflict fix nor an audit fix was ever re-verified by acceptance before the
squash-merge that shipped it.

**Fix: `ship_gate` now runs inside `final_phase.run_final_phase()`, after sync and the audit have
both already run in the same pass.** This closes the gap for a single pass, but reopens a smaller
version of the same problem: if EITHER sync or the audit changed something in this pass, that
pass's own ship_gate verdict already ran on a tree the OTHER step never saw operating on the
pre-change version of. `run_final_phase()` tracks whether a pass changed anything (a sync conflict
resolved this pass, or `run_final_audit()` dispatching more than one role call meaning a fix
happened) and only accepts a pass's `ship_gate` verdict once a pass changes nothing:

```
for round in 1..MAX_FINAL_PHASE_ROUNDS:
    sync_status, sync_changed    = run_sync_cycle(...)        # may block, may resolve a conflict
    audit_changed                = run_final_audit(...) if should_run_final_audit(budget) else False
    decision, ship_changed       = run_ship_cycle(...)         # may block, may fix a failing criterion (§3.9.5)
    if not decision.passed: return blocked
    if not sync_changed and not audit_changed and not ship_changed: return decision  # settled
    # else: something changed this round -- loop, re-verify from sync
```

Bounded by `MAX_FINAL_PHASE_ROUNDS`, but that bound is a pure backstop as of target-repo, not the actual stall detector: `origin/main` moving faster than this pipeline can settle
is still not something retrying forever would fix, but round COUNT alone used to also fail a large
PR whose `final_audit` raised a genuinely different, real finding every round -- each fixed and
PASSed cleanly within its own round, nothing actually stuck. The round loop now tracks every
MUST_FIX key `final_audit` has EVER reported across every round it ran; a key resurfacing after an
earlier round already marked it fixed blocks immediately, on that recurrence itself (the same
identity `observed_recurrence` already trusts elsewhere, applied at the round boundary). This is
why the default is raised to match `MAX_TOTAL_FIX_CYCLES` (16) -- it can never bind before that
shared budget does, since a round that changes anything spends at least one cycle from it.

**`orchestrate.py`'s non-`--ship` path is unaffected.** Without `--ship`, none of sync,
`final_audit`, or the authoritative `ship_gate` run at all — the unit is provisionally reported
`shipped`/`failed` on the review/scan verdict alone, using a direct `ship_gate_fn(...)` call as a
preview only (no side effects either way, since nothing merges without `--ship`). This is the same
"default stops at the review/scan verdict" behaviour documented in `README.md`/`docs/INSTALL.md`;
only the `--ship` path's INTERNAL ordering changed.

**Bonus fix found while moving this call.** The original `orchestrate.py` call site was
`ship_gate_fn(workdir, stage_name, cycle_verdict=cycle.verdict, base=base, head=head)`, but
`ship_gate.evaluate()` has never accepted `base`/`head` — every test exercising this path injected a
`ship_gate_fn` stub accepting `**kwargs`, which silently absorbed the mismatch, so the bug reached
this refactor undetected. The real default `ship_gate_fn=ship_gate.evaluate` would have raised
`TypeError` on the very first unit whose review/scan cycle passed in any run that did not override
it. Fixed as part of relocating the call; a regression test now runs `orchestrate.run_plan()`
without overriding `ship_gate_fn`.

### 3.9.5 `run_ship_cycle()` — a failing acceptance criterion earns a fix, not an immediate stop

`ship_gate`'s acceptance axis used to have no fix loop at all: the moment `decision.passed` was
False, the unit was done. Every OTHER check in this pipeline dispatches a bounded dev-fix before
giving up — review, scan, `final_audit`, sync's own conflict handling (§3.9.2) — so a ship-gate
failure was the one place a genuinely fixable problem (a failing executable acceptance criterion)
got zero attempts at a fix. This directly contradicted this project's own completion contract:
reasona runs to a shipped PR unless something outside its control stops it, and an acceptance
criterion is not outside dev's control the way `gh` being unauthenticated is.

**Fix: `run_ship_cycle()` re-checks `ship_gate_fn` in a loop, dispatching dev against the failing
criteria (`ShipDecision.failures`, each `GateOutcome`'s `name`/`detail`) between checks, bounded by
the `"ship"` stage of the same `FixBudget` (`MAX_SHIP_CYCLES`).** The review axis is already
guaranteed to pass by the time this runs — `orchestrate.py` only enters the final phase when the
review/scan cycle itself passed — so a ship-gate failure reaching this loop is always the
acceptance axis. A fix here is exactly the kind of code change `run_final_phase()`'s round loop
already exists to catch: it sets the same `changed` signal `sync_changed`/`audit_changed` use, so a
ship-gate fix forces the whole round to re-verify from sync rather than being accepted on its own.

**Exhausting `MAX_SHIP_CYCLES` is still a `blocked` outcome, not `failed`** (§3.7.11.1) — by the
point ship_gate runs, review, scan, and (conditionally) `final_audit` have all already vetted this
code; a stall specifically here, after three-to-four independent checks already passed it, is
treated as an anomaly needing investigation rather than an ordinary review-found defect. This
mirrors `MAX_INCONCLUSIVE_ATTEMPTS`'s own framing in `cycle_gate.py` — budget exhaustion this deep
in the pipeline is closer to "verification could not complete" than "the code is bad."

## 3.10 Reverting to batch — withdrawing the HTTP approach

`run_role` was reverted from `legacy serve` + `legacy worker` + `POST /tasks` back to
`legacy run <1-step plan>`. Belatedly measuring the "bootstrap cost" that had originally
justified the switch overturned that justification.

| Item | Measured |
|---|---|
| `legacy run` bootstrap | **1.0–1.1 s** |
| `serve` + `worker` startup | 1.6 s + registration |
| **one agent run** | **86–119 s** |

Bootstrap is about **1%** of an agent's runtime. Across 24 dispatches that is 25 seconds, against a
30-minute execution budget — meaningless. **This was optimized without measuring, and the price
paid was three self-inflicted defects** — every one of them from using the former framework in an unsupported
shape (§3.8.1).

What reverting to batch removes:

| Item | Result |
|---|---|
| server lifetime management | unnecessary — a run finishes itself |
| completion-verdict defenses (defect 8) | unnecessary — a run's exit is completion |
| spawner liveness (defects 6·9) | unnecessary — the former framework's watchdog supervises |
| worktree salvage/retry | recovered by the former framework |

### 3.10.1 Turn budget moves to `complexity`

`Task.max_turns` is reachable only through the HTTP `TaskCreate`, and the plan-step schema has no
such field. But the former framework does derive a turn budget from a step's `complexity`
(`core/agents/claude_max_turns.py` — low=20 / medium=40 / **high=80** / critical=120, with model-
tier adjustment). The claude adapter receives that result as `explicit_max_turns` and passes it
through as the CLI's `--max-turns`.

In the live run where a reviewer died at turn 23, the analysis was finished but the report never
got written — since the review prompt places writing the report as the **last** action, exhausting
the budget mid-exploration does not truncate the result, it erases it entirely. `high` (80 turns)
was kept as the default to preserve that control.

**Side note confirmed**: the live log's `max_turns resolution ... source=skipped
(adapter does not enforce the openai_agents turn-cap resolver)` did not mean the value was ignored
— it meant the openai_agents-specific resolver was being skipped. The claude adapter does actually
use `Task.max_turns`.

### 3.10.2 No attempt at a cost ceiling

One of the justifications for reverting to batch was `--hard-budget`, but **measurement showed it
cannot fire on this path at all.**

| Source | Value |
|---|---|
| the agent's own runner log | `[RESULT] subtype=success **cost=$0.1736**` |
| `runtime/costs/*.json`'s `spent_usd` | **0.0** |
| `metrics/tasks.jsonl`'s `cost_usd` | **0.0** |
| summary / retrospective | **$0.0000** |

the former framework logs this itself — `cost_aggregation: agent_metrics total was
$0.0000, falling back to source=task`. The aggregation wiring is broken on the claude adapter path.
With `spent_usd` always 0, no threshold can ever be reached, so `--hard-budget` blocks nothing.

Parsing the agent log's `[RESULT] cost=` line is the only reliable source available, but a control
that depends on an adapter's log format was deliberately not adopted. **Resource control is limited
to turn budget alone.**

### 3.10.3 What remains coupled

`legacy_dispatch.py` is the entirety of the coupling to the former framework. The judgment layer
(`finding_adapter`·`cycle_gate`·`acceptance`·`cycles_log`·`memory`·`ship_gate`) never references
the former framework at all, which leaves the backend swappable. the former framework's role is **an agent execution
substrate, not an orchestrator** (spawning, worktrees, merge-back, supervision, observability), and
trying to use it as the latter is what produced the missing hooks, the static DAG, and the signal-
visibility problems.

## 3.11 `run-plan` drives every unit through its own worktree, cycle-0 included

The CLI used to require two separate manual commands to run a plan: `compile-plan` (write
`plan.yaml`), then a raw `legacy run plan.yaml --auto-approve` typed by hand, then `run-plan`
(review → scan → ship). An earlier fix collapsed that into one command by having `cli.py` compile
**the whole plan** into one multi-stage `plan.yaml` (one stage per PR unit, wired with `depends_on`)
and dispatch it as a single `legacy run`, entirely before `orchestrate.run_plan()` ever started.

**That fix was itself wrong, discovered while porting gh-pr/gh-review (§3.12/§3.13).** the former framework's
own merge-back lands each stage's work on `workdir`'s single checked-out branch, sequentially, in
dependency order. By the time unit 2's review started, unit 1's (and unit 3's) commits were already
mixed into that one branch's history — there was no way to open a unit-scoped PR, or even reason
about "this branch belongs to this unit," without commit surgery. The batching that made one
`legacy run` call convenient is exactly what made per-unit isolation structurally impossible.

**Fix: cycle-0 moved into `orchestrate.py`'s own per-unit loop, and every unit gets its own git
worktree before cycle-0 ever runs** (`reasona/worktree.py`, §3.11.1). `cli._cmd_run_plan()` no
longer compiles or dispatches anything itself — it only threads flags through to
`orchestrate.run_plan()`. For each unit, in dependency order, `run_plan()` now:

1. `worktree.ensure_unit_worktree()` — create (or, on resume, reuse) this unit's own worktree,
   branched from `base`.
2. `dispatch_unit_cycle0()` — compile a **single-stage** plan.yaml for just this unit
   (`plan_compile.compile_to_legacy_plan(..., only_index=...)`, §3.11.2) and dispatch it into
   that worktree. Skipped if the unit's own ledger already says cycle-0 ran (or `--skip-dev`).
3. `pr_cycle.run_pr_cycle()` — review/scan, now against the worktree, not the shared `workdir`.
4. (`--ship` only) `final_phase.run_final_stage()` — sync/final_audit/ship_gate, then gh-pr
   (§3.12), gh-review (§3.13), squash-merge — same worktree throughout.
5. On an actual `MERGED` outcome, `worktree.remove_unit_worktree()` cleans it up. A failed/blocked
   unit's worktree is left in place deliberately, as evidence for the operator to inspect.

Dependency ordering no longer needs to be expressed as a the former framework DAG at all — `orchestrate.py`'s
own unit scheduler (already enforcing `depends_on` via `_blocking_dependency`) is sufficient once
cycle-0 is dispatched per unit instead of all at once; `plan_compile.compile_to_legacy_plan()`'s
`only_index` filter drops `depends_on` from the compiled stage for exactly this reason (referencing
a dependency's stage would be unresolvable — that stage is not in a single-unit plan.yaml at all).

**The default still stops at the review/scan `ship_gate` verdict -- no PR, no merge.** `--ship`
opts IN to the final stage (sync/final_audit/ship_gate/gh-pr/gh-review, stops at an open PR);
`--merge` opts IN further to squash-merging it. Both default to off, unlike cycle-0 (which now runs
unconditionally per unit unless `--skip-dev`/that unit's own ledger says otherwise): opening a real
PR and squash-merging it are outward-facing, hard-to-undo actions on the target repo's real GitHub
state, not something to run unattended by default. `compile-plan` remains a standalone subcommand
for inspecting a compiled `plan.yaml` without dispatching anything.

### 3.11.1 Per-unit worktrees -- `reasona/worktree.py`

`ensure_unit_worktree(workdir, plan_name, stage_name, base=...)` runs `git worktree add -b <branch>
<path> <base>` at `<workdir>/.worktrees/<plan_name>/<stage_name>/`, and returns that path unchanged
on a second call if the directory already exists (a resumed run reuses whatever cycle-0/review/fix
work already landed there, rather than recreating and losing it). `remove_unit_worktree()` is
best-effort cleanup (`git worktree remove --force` + delete whatever branch the worktree is
CURRENTLY on — not necessarily its original name, see below — never raising on a worktree that was
never created).

**The branch is named by the PR unit, not by an eventual GitHub issue.** dev-ralf's own `/gh-pr`
creates `issue/<N>-<slug>` because it can be invoked standalone, against whatever a human already
has checked out — it has no choice but to mint its own branch from scratch at that point.
reasona's gh-pr port is never invoked standalone: by the time it runs, this unit's worktree has
already existed since before cycle-0, and there is no issue number yet at worktree-creation time (the
issue is a gh-pr-stage artifact, §3.12). So the worktree/branch starts out named
`reasona/<plan_name>/<stage_name>`, and `gh_pr.rename_branch_for_pr()` renames it in place
(`git branch -m`) once the issue exists — always the "on a feature/temp branch" path `/gh-pr` itself
documents, never `checkout -b` (the worktree's branch can never literally be `base`).

**`.reasona/log/dev/<plan_name>/<stage_name>/` (the ledger/raw-output layout, §3.11.3) is unaffected by
any of this** — only the actual git checkout moved to a per-unit worktree; logs and the ledger stay
anchored to the top-level `workdir` exactly as before, so they remain readable/browsable after a
unit's worktree is cleaned up. (§3.18 later found and closed a real gap in that "exactly as before"
claim for `cycles.jsonl`/`.reasona/log/memory/` specifically — the ledger itself was never affected,
only two OTHER files this section does not cover.)

### 3.11.2 Compiling one unit's cycle-0 -- `plan_compile.compile_to_legacy_plan(only_index=...)`

`only_index`, when given, filters the parsed plan down to exactly one PR unit's stage before
building `stages: [...]`, and — since a single-stage plan.yaml has nothing else in it for a
`depends_on` to reference — drops that unit's `depends_on` entirely, on the documented assumption
that the caller (`orchestrate.py`) already enforces the order. Every other side effect of this
function (the acceptance file, the audit trail, the `legacy.yaml` bootstrap/sync via
`legacy_config.ensure_legacy_yaml()`) still runs exactly as before, just anchored at
`workdir=<this unit's worktree>` instead of the top-level repo — which is also how a fresh
worktree, which never inherits a target repo's gitignored `legacy.yaml` through a plain `git
worktree add` checkout, ends up with one anyway: `dispatch_unit_cycle0()` calling this function
with the worktree as `workdir` is what (re-)bootstraps it there.

### 3.11.3 Resuming after an interruption -- `reasona/ledger.py`

A single command that runs a whole plan through squash-merge is also a single command that can be
killed partway through by exactly the same class of failure the split-command design was trying to
avoid in the first place -- a network drop, a killed process. Re-running the same `run-plan`
command needs to pick up where it left off, not redo units that already shipped, re-create a
worktree that already exists, or re-dispatch cycle-0 against code that already exists.

**Layout: `<workdir>/.reasona/log/dev/<plan_name>/<stage_name>/`, namespaced by plan first, then PR
unit** -- not a flat `<workdir>/.reasona/`. (`dev/` is the tool-name disambiguator: a repo that runs
both reasona and reasona-plan against the same `--workdir` (e.g. `target-repo`, once
both tools' `legacy.yaml` regeneration started sharing `.reasona/`, §3.15) needs the two tools'
runtime state to never collide even though they share the same `.reasona/log/` root; reasona-plan
keeps its own under `.reasona/log/plan/<plan_name>/`, never `.reasona/log/dev/`. The `log/` segment
itself was added later, §3.18, as the single named boundary for everything anchored to the
top-level repo and never copied into a unit's worktree.) Two plans that both exist under the same
workdir (or two different plans that both happen to name a unit `pr-1`, the common case since
`plan_compile._stage_name()` is just `f"pr-{index}"`) must not share a ledger file or a compiled
`plan.yaml`; the flat layout silently collided on both before this. `reasona/ledger.py` is the
single module owning this layout:

    <workdir>/.reasona/log/dev/<plan_name>/<stage_name>/plan.yaml     this unit's compiled cycle-0 plan
    <workdir>/.reasona/log/dev/<plan_name>/<stage_name>/ledger.json   dev-dispatched flag + progress + terminal outcome + PR-url/issue-number hints
    <workdir>/.reasona/log/dev/<plan_name>/<stage_name>/sessions/<phase>-<role>-<index>.json   one warmed session id per (phase, role, index), reused across cycles (§3.96)
    <workdir>/.reasona/log/dev/<plan_name>/<stage_name>/<role>-c<cycle>.raw.txt  raw per-role output, same as before

**Cycle-0 dispatch is tracked per unit, not once for the whole plan.** `dev_already_dispatched()`/
`mark_dev_dispatched()` used to be keyed by `plan_name` alone (one flag covering every unit, from
when cycle-0 was one batched dispatch); now that cycle-0 is dispatched per unit (§3.11), both take
`(plan_name, stage_name)` and live in that unit's own `ledger.json`, alongside its terminal outcome
-- there is no more plan-wide `ledger-plan.json`.

**Per-unit progress is checkpointed inside the review/scan loop itself, not only at the unit's
terminal outcome.** `pr_cycle.run_pr_cycle()` takes `plan_name`, and after every cycle
(including an `inconclusive_retry`) it snapshots `FixBudget`, `RecurrenceTracker`,
`ConvergenceTracker`, the pending `must_fix` findings, and the current phase/cycle/route via
`ledger.save_progress()` -- all three trackers gained `to_dict()`/`from_dict()` for exactly this. A
resumed run reloads that snapshot and continues from the same cycle with the same budget already
spent, instead of re-entering at zero. `ledger.mark_unit_terminal()` clears the progress snapshot
once a unit reaches `shipped`/`failed`/`blocked` -- nothing is left to resume past that point.

**`create_pr()` and `sync_main()` still ask gh/git first -- the ledger is a fallback, never a
replacement.** `create_pr()` calls `existing_pr_url()` (`gh pr view`) exactly as before; only when
that live check finds nothing does it fall back to `ledger.known_pr_url()`, a PR URL this same unit
recorded on an earlier, interrupted run (`git push` can succeed and the process still die before the
URL is read back, which is exactly the case the live check alone cannot recover from). A successful
`create_pr()` records the URL via `ledger.mark_pr_created()` for the next run's fallback; `gh_pr.py`
applies the identical pattern to the GitHub issue it creates (`known_issue_number()`/
`mark_issue_created()` -- never a second throwaway issue for the same unit on resume).
`sync_main()` gained no ledger integration at all -- git's own merge is already fully idempotent
(re-running `git merge origin/main` on an already-merged tree is a no-op), so a ledger check there
would duplicate what `git status` already answers for free.

**Where to resume needs no manual override -- where to STOP does.** An earlier `from_pr` flag let a
caller force a starting unit regardless of ledger state; it was removed. `_shipped_on_github()`
(B-4, above) already covers the case it existed for -- a lost or unavailable ledger -- and does it
more safely: it verifies each unit's actual GitHub state (title + `plan_unit_reference()` identity)
rather than trusting a caller-given index, which could silently treat a dependency that never
actually shipped as done. `until_pr`, by contrast, names something no ledger or GitHub check could
ever answer on its own -- where THIS invocation should stop -- so it stays a manual flag: `until_pr`'s
own transitive `depends_on` closure (the named unit(s) included) is what runs; everything else is
dropped from the run entirely, never attempted, never reported. It takes more than one index because
a plan's `depends_on` graph can fork into independent branches with no path between them -- naming
one branch's endpoint while leaving a unit that shares a `depends_on` path with it un-named is
rejected (`orchestrate._weakly_connected_components()`/`_descendants_of()`), not silently guessed at;
see `run_plan()`'s own docstring for the exact rule (touched-but-not-fully-accounted component -> error). `--skip-dev` force-skips cycle-0 dispatch for every unit regardless
of the ledger (the worktree is still created either way -- `--skip-dev` exists for "cycle-0 already
ran/was set up by hand," not "skip the worktree too"). `--restart` (`orchestrate.restart_units()`, §3.111) discards
every not-yet-shipped unit -- its open PR, its worktree, its ledger, its sessions -- and develops it
again from scratch, leaving shipped units whole; the right tool when the plan document itself changed
since the last run, not for a plain retry.

## 3.12 Porting `/gh-pr` -- `reasona/gh_pr.py`

Read in full from `~/repository/target-dev-plugins/plugins/dev/skills/gh-pr/SKILL.md` before porting.
Runs inside `final_phase.run_final_stage()`, right after the pre-ship sync -- BEFORE
`run_final_phase()`'s sync/audit/ship_gate round loop, which now runs after `gh-review` instead
(§3.14.5 has the corrected ordering; this section originally said the opposite, from before that
fix) — in place of what used to be a direct `create_pr()` call.

**Not ported: §4's `make ci`/`make lint-md` re-validation gate — and this is a real gap, not a
clean substitution.** The original skill runs this UNCONDITIONALLY for any source-touching change.
reasona's nearest equivalent, `ship_gate`'s acceptance axis, only runs commands the PLAN
ITSELF declared via `acceptance:` (§3.7.3) — a plan that declares nothing gets a passing-with-warning
verdict, not a failure, and no build/test command runs anywhere in this pipeline for that unit. So
this module does not duplicate a check reasona is GUARANTEED to have already made; it relies on
the plan having declared one. See §3.7.3's own note on this gap and the requirement it places on
plan authors.

**Branch handling is the one deliberate divergence, and it follows from §3.11.1.** `/gh-pr` §6
creates its own branch because it can be invoked standalone against whatever a human already has
checked out (`checkout -b` on base, or `branch -m` on a feature branch). This module is never
invoked standalone — the unit already has its own dedicated worktree, on a unit-named branch, since
before cycle-0 even started — so it always takes the "rename in place" path
(`gh_pr.rename_branch_for_pr()`); the `checkout -b`-on-base case never applies here.

**Title/body are built deterministically, then independently re-checked — the same `build()`/
`guard()` split `reasona.squash` already uses for the squash commit message (§3.9.3), applied
here to a different artifact.** `build_pr_title()` sanitizes the plan's own freeform `## PR
<index>: <title>` heading text (strips a stray `#N` prefix, a trailing period, coerces an
unrecognized type to `feat`) the same way `squash.build()` sanitizes commit body lines.
`build_pr_body()` fills the three required sections (`## Changes`, `## Why we need this`,
`## Test`) from what this pipeline actually knows — the unit's own plan section as the change
description, and "review/scan/ship_gate's acceptance axis already passed" as the only test evidence
that genuinely exists at this point — rather than fabricating detail an LLM would normally supply.
`validate_pr_meta()` re-derives `/gh-pr` §8's P1-P7 checks independently of the builder (never
consults it), so a violation on a fresh build should be vanishingly rare; `repair_pr()` still exists
as insurance, pushing a corrected version via `gh pr edit` (never `gh pr create` again) up to
`MAX_PR_REPAIR_ATTEMPTS` (3) times. Exhausting that budget reports the unit `blocked`, not
`failed` — a PR-metadata violation is not a judgment about the code's quality.

**Idempotency reuses `final_phase.create_pr()`/`existing_pr_url()` rather than duplicating it.**
`create_pr()` gained `head`/`base`/keyword-only `title`/`body` parameters so `gh_pr.py` could pass
`--head <branch> --base <base_branch>` explicitly to `gh pr create` — `/gh-pr` §8's own rule
("never rely on `gh` detecting the current branch from CWD"), which matters here specifically
because every dispatch already runs against a per-unit worktree whose CWD is never the caller's own.
The live-`gh`-first, ledger-fallback pattern (§3.11.3) is otherwise unchanged. The equivalent
pattern is applied to issue creation too: `ledger.known_issue_number()`/`mark_issue_created()`
avoid opening a second throwaway issue for the same unit on a resumed run.

## 3.13 Porting `/gh-review` -- `reasona/gh_review_watch.py` + `reasona/gh_review.py`

Read in full from `~/repository/target-dev-plugins/plugins/dev/skills/gh-review/SKILL.md` and its
`tools/watch.py` before porting. Runs immediately after `gh_pr.py` succeeds, inside the same
`run_final_stage()` call, before the final `is_up_to_date()`/`squash_merge()` pair.

**This is not a second review pass, and not a duplicate of `pr_cycle`'s local scan cycle.**
`pr_cycle.py`'s bugbot/compliance dispatch is a LOCAL the former framework run, before a PR exists. The three
signals this module watches — `statusCheckRollup`, a `claude[bot]`-family PR comment, a
`github-actions[bot]`-family PR review — are produced by the TARGET REPO'S OWN GitHub Actions,
against the pushed commit, on GitHub's own infrastructure. Confirmed directly with the user: these
are genuinely separate, independent checks, not a re-run of the local one.

**`gh_review_watch.py` is a near-verbatim port of `watch.py`.** The original is already pure Python
+ `gh api graphql` subprocess calls with zero LLM involvement — a deterministic classifier over
GraphQL JSON — so it needed no redesign to fit this project's "no model in the judgment loop" rule.
Only the subprocess helper (swapped for `reasona._shell.run()`) and the CLI entry point
(`main()`'s `argparse` + its own polling `while True` loop) changed; `gh_review.py` calls
`take_snapshot()`/`classify()` as a library and owns the polling loop itself. (An earlier revision
of this section claimed a transcription bug in the original's `parse_bugbot_analysis()` --
`submittedAt` stored but `submitted_at` read back. Re-verified directly against
`~/repository/target-dev-plugins/plugins/dev/skills/gh-review/tools/watch.py`: the original already
reads `latest.get("submittedAt")` correctly. That claim came from a research fork's summary that
mis-transcribed the line, trusted without re-checking the primary source before writing it into
this document -- corrected here.)

`classify()`'s decision tree is unchanged: `ci.failing → actionable`; `ci != passing → continue`
(CI gates the bot signals — a stale artefact from a prior head SHA could otherwise mis-classify
while CI is still in flight); once `ci == passing`: `compliance.fail OR bugbot.found → actionable`;
either `missing → continue` (replication lag); else `terminal`.

**`gh_review.py` owns the auto-fix loop, using this pipeline's own dispatch/budget primitives
instead of the original skill's "runs in the dispatching agent" model.** Each actionable cycle
gathers every actionable signal (CI failing / compliance fail / bugbot found) into ONE dev-fix
prompt, dispatches `pr_cycle.run_role`'s `backend` role, then pushes deterministically itself
(`git push`, not trusted to an instruction inside the prompt) — the same split
`final_phase.py`'s sync-conflict/ship-gate fix loops already use (§3.9.2, §3.9.5). One push per
cycle re-triggers every workflow at once, per `/gh-review` §3.3's own rule. Reply bullets to the
compliance/bugbot comment threads are NOT fabricated from a summary this deterministic layer does
not actually have — the posted reply names only the fixing commit.

**Two budgets, tracked separately, mirroring dev-ralf's own pooling rule.** Waiting for CI/bot
workflows to finish is wall-clock time (`max_wait_seconds`, `time.monotonic()`), independent of
`FixBudget`. Actually dispatching a fix spends `budget`'s `"gh_review"` stage
(`cycle_gate.MAX_GH_REVIEW_CYCLES` = 3, `/gh-review`'s own default `--max-cycle`), pooled into the
same `MAX_TOTAL_FIX_CYCLES` every other stage shares:
`min(MAX_GH_REVIEW_CYCLES, MAX_TOTAL_FIX_CYCLES - budget.total_used)`. Exhausting either is
`blocked`, not `failed` -- by this point review, scan, and ship_gate have already passed, so a
CI/compliance/bugbot failure this deep is either a defect those local checks could not see (not a
re-derivable local judgment) or an external stall, matching the same reasoning
`cycle_gate.MAX_SHIP_CYCLES` already documents for ship_gate's own bounded fix loop.

`--gh-review-max-wait` exposes only the wall-clock budget as a `run-plan` flag (default 900s,
matching `/gh-review`'s own default) — the cycle-count budget stays a fixed pipeline constant, like
every other stage's cap, not something exposed per invocation.

## 3.14 Multi-reviewer, the OCR co-reviewer, and K-concurrent unit dispatch

Three remaining dev-ralf parity gaps, closed together because the first two share one mechanism
and the third is independent but reuses the same per-unit worktree isolation §3.11 already built.

### 3.14.1 Multiple independent reviewers and the OCR co-reviewer

`finding_adapter.merge(*results: ReviewResult)` was already variadic, and the scan cycle already
dispatches bugbot and compliance sequentially and merges their two results — the same shape
applies to review directly. `--review` (only this role flag, matching dev-ralf's own convention)
now accepts `action="append"`; `model_config.resolve_review_list()` resolves each occurrence
independently and `resolve_all()` returns them as `resolved["review_all"]` (always ≥ 1 element,
`resolved["review"]` stays the first as the single-value representative every pre-existing call
site already reads). `pr_cycle.py`'s `_dispatch_reviewer_set()` dispatches every model in
`review_all` CONCURRENTLY (role `"reviewer"` for all of them — the former framework's task-server role
whitelist is per-ROLE, not per-model, so this needs no new whitelist entry) through one
`ThreadPoolExecutor` batch, waits for the whole batch (`wait()`/`shutdown(wait=True)`) before
reading any result, and merges their `ReviewResult`s via `merge()` before evaluating, exactly like
the scan cycle (PR 9). The BOUNDED recheck route DOES fan out — added by PR 5, `recheck_all`
(usually shorter than `review_all`) dispatches through the SAME `_dispatch_reviewer_set()`
concurrent batch, not a separate mechanism.

`,ocr` (dev-ralf's suffix marking "also run the OCR reviewer beside the primary one", §3.4) used to
be parsed off and discarded (`model_config._split_composite()`). It is now captured on
`ResolvedModel.ocr`; `resolve_all()["review_ocr_requested"]` is True when ANY resolved reviewer
carries it. The review cycle dispatches the OCR co-reviewer (role `"ocr_reviewer"`, adapter
`"ocr"`) once per cycle when set — never once per marked reviewer — and folds its result into the
same `merge()` call, exactly matching `adapters/ocr.py`'s own docstring
("run OCR as an ADDITIONAL reviewer beside the primary one, merging both verdicts through
`finding_adapter.merge()`"). `ocr_reviewer` is a NEW entry in `role_model_policy` (both
`.legacy/legacy.yaml` and `.reasona/legacy-template.yaml`, `provider: ocr`) — added by
hand, matching `sync_role_model_policy()`'s own rule that it never invents a role entry, only
rewrites an existing one's provider. It is deliberately NOT in
`model_config.LEGACY_ROLE_TO_PRIMARY_CONFIG_ROLE` (same reason `final_audit` isn't: OCR has no
model slot to track — it is a stateless diff scanner, not an LLM role — so
`tests/test_legacy_yaml_consistency.py` never checks its provider against a resolved adapter).

Two reviewer dispatches made under the same role (`"reviewer"`) at the same cycle would otherwise
collide on `run_role()`'s output filename (`<role>-c<cycle>.raw.txt`) — `run_role()` gained a
`label` parameter that distinguishes the FILENAME and `RoleRunResult.role` (so `cycles_log` records
each reviewer separately) without changing what goes out on the wire.

### 3.14.2 A pre-existing bug found while wiring `--job`: `port` was accepted and silently dropped

`orchestrate.run_plan(port=...)` only ever reached `dispatch_unit_cycle0()`. `run_pr_cycle_fn` and
`final_stage_fn` were called with no `port=` at all — and inside `pr_cycle.run_pr_cycle()` itself,
`port` was already a parameter, accepted, and never once passed to any of its own `run_role_fn()`
calls (review, scan, dev-fix). `final_phase.py`'s `run_sync_cycle`/`run_final_audit`/
`run_ship_cycle`/`run_final_phase`/`run_final_stage` had no `port` parameter at all, and neither did
`gh_review.run_gh_review()`. Every dispatch downstream of cycle-0 silently used `run_role`'s own
hardcoded default (8052) regardless of what `--port` was given. This worked by pure coincidence —
sequential execution, one unit at a time, always the same port — and would have caused a genuine
TCP bind collision the moment two units needed to run at once. Fixed by threading `port` as an
explicit parameter through every one of these functions down to their `run_role_fn()` calls,
verified by tests that assert the actual port VALUE reaching the dispatch, not just that the
keyword is accepted (`test_port_reaches_every_run_role_fn_dispatch`,
`test_port_reaches_run_pr_cycle_fn`, `test_port_reaches_final_stage_fn`,
`test_port_reaches_the_ship_fix_dispatch`, `test_port_reaches_the_fix_dispatch`).

### 3.14.3 K-concurrent unit dispatch — `orchestrate.run_plan(job=...)`

`run_plan`'s per-unit loop body (worktree → cycle-0 → review/scan → final stage) was extracted
into `_process_unit()`, unchanged in content. At the time, `job=1` (the default) kept calling it from a
second, sequential loop — literally the same code as before this existed — while a new
`_run_units_concurrently()`, used only when `job > 1`, called it from a bounded-concurrency topological
scheduler (`concurrent.futures.ThreadPoolExecutor(max_workers=job)`) that dispatches a unit the moment its
dependencies have actually finished shipping — not in synchronized rounds — each on its own port
(`port` through `port + job - 1`, round-robin as units complete). **That split no longer exists** —
§3.108 removed the sequential loop, and `_run_units_concurrently()` below is now the only caller of
`_process_unit()`, for every `job` value.

**A unit's dependency being merely absent from the in-flight results dict is NOT the same as "not
blocking".** `_blocking_dependency()` treats a dependency missing from `outcomes` as clear — correct
where topological order already guarantees every earlier unit finished before a later one is even
considered, wrong under concurrency, where a known dependency may simply still be running. The
concurrent scheduler adds `_deps_resolved()`, which requires every known dependency to actually be
present in the shared results dict before a unit is even considered ready, and calls it FIRST —
`_blocking_dependency()` (§3.108: still reused, unmodified, inside `_resolve_immediately()`) only ever
runs once `_deps_resolved()` has already cleared every known dependency, which is what makes its own
weaker "absent means clear" reading safe to reuse here. Found and fixed via a `threading.Barrier`-based test
(`test_job_greater_than_one_still_respects_dependency_order`) that failed before this guard existed
(dependents were dispatched before their dependency's own cycle had returned).

**`ledger.json` needs no file lock** — namespaced by `stage_name` under the shared log dir
(`ledger.unit_dir()`), so two concurrently running units never write the same path.
**`cycles.jsonl`/`.reasona/log/memory/` are a different story, corrected by §3.18: they were
originally (wrongly) unit-worktree-scoped, and are now deliberately a single repo-wide file/directory
instead** — under `job>1`, multiple units' threads genuinely append to the SAME `cycles.jsonl`
concurrently. Still safe without a lock: every `cycles_log.record_*()` call writes its row as ONE
`f.write()` in append mode, which POSIX guarantees is atomic for a normal-sized line, so concurrent
writers interleave whole lines, never partial ones. `memory.regenerate()` racing across threads is
an accepted, self-correcting staleness (a full recomputation from `cycles.jsonl`, not a merge) — see
§3.18's own full argument. The only OTHER state genuinely shared between threads is the scheduler's
own in-memory `by_index`/port pool, guarded by a plain `threading.Lock`.

**Port-collision safety at the the former framework layer, re-verified against the currently installed
3.16.0 (this note originally flagged it as not live-verified against 3.15.1 -- since resolved).**
Traced end to end through the ACTUAL installed source, not just `_start_server()` in isolation:
`cli/run_bootstrap.py`'s `run()` (the real `legacy run` CLI command) receives `--port` and
passes it as `bootstrap_from_seed(port=port)` -> `_start_spawner(workdir, port, ...)` /
`_start_server(workdir, port, ...)` -> the actual `uvicorn legacy.core.server:app --port <port>`
subprocess bind. `legacy_dispatch.py`'s own `stop_leftovers()` docstring used to claim `--port`
gets silently dropped in favor of a hardcoded 8052 -- true of 3.15.1, confirmed NOT true of 3.16.0,
and corrected there. PID files (`.sdd/runtime/server.pid`/`spawner.pid`) are workdir-relative, and
`legacy stop` (`cli/commands/stop_cmd.py`) explicitly filters candidates by `process_cwd(pid) ==
workdir` before touching anything -- a unit's own cleanup cannot reach a sibling's still-running
server. This is a source-level trace, not a live concurrent dispatch (a real agent spawn is still
out of scope for this kind of change; see the test suite's own "never let a test trigger a real
`legacy run`" rule, §3.8.7's leftover-process incident) -- run the smallest real case (`--job 2`
against a two-independent-unit plan) once before trusting a larger `--job` on a repo that matters,
same as any newly-adopted default.

`--job K` (default 4, matching dev-ralf's own default -- see `cli.py`'s own `--job` help) is the
`run-plan` flag; `result.outcomes`' order always matches the plan's topological order regardless of
which unit's `legacy run` actually finishes first. `--job 1` still runs one unit at a time (§3.108: on
the same scheduler as any other `--job` value, since PR 2 of `docs/plans/05-scheduler-and-merge-readiness.md`).

### 3.14.4 Mechanical vs. substantive sync-conflict resolution

The remaining dev-ralf parity gap: worker.md distinguishes a MECHANICAL conflict resolution
(import order, formatting, a line moved -- no semantic change; re-verified with `$CI_FAST` only)
from a SUBSTANTIVE one (overlapping logic, the same function edited on both sides; re-enters the
full review+scan loop, since the resolution is a real code change review/scan never saw).
`run_sync_cycle()` used to treat every conflict resolution identically -- no distinction existed at
all.

**The distinction is a runtime fact about how a git merge was resolved, not something a plan
document can declare.** A plan unit's own content (what it changes, its `files:`, its
acceptance criteria) says nothing about whether ITS branch will conflict with `base` when synced,
let alone whether that conflict's resolution turns out to touch overlapping logic. This is why item
5 could not be closed the way item 1 was (an acceptance-criteria authoring requirement) -- it has
to be decided at the moment the conflict is actually resolved.

**Self-report, not a second judgment pass.** `_build_conflict_fix_prompt()` now asks the SAME dev
role already resolving the conflict to append one line, `CONFLICT_KIND: mechanical` or
`CONFLICT_KIND: substantive`, once it is done -- no second dispatch, no separate classifier role.
`final_phase.parse_conflict_kind()` reads it back from the dispatch's own raw output file and
defaults to `"substantive"` when the marker is missing or unparseable -- the same "an unanswerable
routing question never narrows scope" rule `_safe_recheck_route()` already follows (§3.9.2):
guessing MECHANICAL on missing evidence could let a real conflicting change skip re-review
entirely, the one direction this decision must never guess in. `run_sync_cycle()` now returns a
5th value, `substantive: bool` -- True if ANY conflict resolution made during that call was
self-reported as substantive (multiple conflict-fix cycles can happen in one `run_sync_cycle()`
call; one substantive resolution among them taints the whole call).

**Propagation stops the tail cold, rather than letting it run ahead on unreviewed code.**
`run_final_phase()` checks `substantive` immediately after `run_sync_cycle()` returns -- BEFORE
dispatching `final_audit` or `ship_gate` for that round -- and returns a new status,
`"needs_review"`, if set. `run_final_stage()` propagates this as `TailResult(status=NEEDS_REVIEW)`
and returns immediately, without calling `gh_pr.run_gh_pr()`, `gh_review.run_gh_review()`, or
`squash_merge()`. This ordering matters: by the time `final_phase.py` could otherwise detect a
substantive resolution, `run_final_stage()` may already be past `final_audit`/`ship_gate` for that
round -- stopping at `run_final_phase()`'s own boundary, before either runs, is what keeps
`NEEDS_REVIEW` a decision `orchestrate.py` can still act on before anything externally visible
(a PR, a push, a merge) happens.

**`orchestrate.py`'s `_process_unit()` is what actually re-enters review+scan** -- `final_phase.py`
cannot call back into `pr_cycle.run_pr_cycle()` itself without inverting this project's import
direction (`final_phase.py` already depends on `pr_cycle.py`, never the reverse). Seeing
`tail.status == NEEDS_REVIEW`, `_process_unit()` clears the unit's ledger checkpoint
(`ledger.clear_progress()` -- without this, a resumed `run_pr_cycle_fn` could see the OLD run's
"review already passed" checkpoint and skip the very re-review this exists to force), dispatches a
completely fresh `run_pr_cycle_fn()`, and on a fresh PASS retries `final_stage_fn()` -- this time
against code that HAS been reviewed. Bounded by `cycle_gate.MAX_SUBSTANTIVE_RESYNC_ROUNDS` (2, same
reasoning as `MAX_FINAL_PHASE_ROUNDS`: a target repo whose base keeps moving faster than this
pipeline can settle is not something retrying indefinitely would fix) -- exhausting it reports
`blocked` (an anomaly to investigate, not an ordinary review-found defect), while a genuine defect
the forced re-review actually finds reports `failed`, same as any other review-found failure.

### 3.14.5 A gh-review fix commit was never re-verified — `run_final_stage()`'s ordering bug

Found by a `target-dev-plugins` session agent re-checking this project's `final_phase.py` against
worker.md directly, and confirmed by re-reading worker.md itself
(`~/repository/target-dev-plugins/plugins/dev/skills/dev-ralf/reference/worker.md` -- *Ship via
/gh-pr* / *Final phase*).

**The defect.** `run_final_stage()` used to run the WHOLE `sync -> final_audit -> ship_gate` round
loop (`run_final_phase()`) BEFORE `gh_pr.run_gh_pr()`/`gh_review_mod.run_gh_review()` — the module's
own docstring said so explicitly ("`sync -> final_audit -> ship_gate` as one self-verifying loop,
then `gh-pr -> gh-review -> squash-merge`"). After `gh_review.run_gh_review()` returned, only
`review_result.passed` was checked before going straight to `build_squash_message()` /
`squash_merge()` — `run_final_phase()`, `run_final_audit()`, and `ship_gate_fn` never ran again. A
fix commit `gh_review.py`'s own auto-fix loop makes (CI failure / compliance fail / bugbot found —
`GhReviewResult.fix_commits`) reached squash-merge with **nothing re-verifying it**: not
`final_audit`, not `ship_gate`'s acceptance axis.

**Why it happened.** `run_final_phase()`'s round-loop design (§3.9.4, "why ship_gate moved behind
sync and the audit") was finished in commit `7f906d4`, BEFORE `gh_pr.py`/`gh_review.py` even
existed. When they were ported later (commit `b182e6d`, §3.12/§3.13), they were appended AFTER the
already-settled round loop rather than inserted at worker.md's actual position for them — an
integration-time ordering mistake that neither `run_final_stage()`'s own callers nor its test suite
caught, since every existing test exercised sync/audit/ship_gate and gh-pr/gh-review as separate,
independently-mocked concerns and none asserted their RELATIVE order.

**worker.md's real pipeline, confirmed by direct re-read:** `develop -> review -> scan -> sync-main
-> /gh-pr -> /gh-review -> Final phase (sync -> conditional final_audit -> ship_gate,
round-bounded) -> squash-merge`. Two DISTINCT sync points, not one:
1. **Pre-ship sync** ("Ship via /gh-pr" -- "sync to main FIRST, before any CI runs"), so `/gh-pr`'s
   own `make ci` and `/gh-review`'s GitHub CI run once, against an already-current base, instead of
   running, finding main moved, and re-running.
2. **Final-phase sync** (inside the round loop, positioned AFTER `/gh-review`) -- catches "main
   moving DURING this PR's gh-pr+gh-review CI window", the residual race the pre-ship sync cannot
   prevent. This is the position where `final_audit`/`ship_gate` re-verify whatever `/gh-review`'s
   fix commits changed.

reasona only ever had ONE `run_sync_cycle()` call site, positioned where worker.md's PRE-ship
sync belongs (this is also where item 5's mechanical/substantive self-report logic, §3.14.4, was
originally implemented — a placement that turned out to already be correct for the pre-ship sync).
The final-phase round loop's OWN internal sync (worker.md's residual-race catcher) was simply
missing from the pipeline entirely, folded into the single misplaced call.

**Fix: `run_final_stage()` recomposed to match worker.md's real order.**
```
gh_available check
run_sync_cycle()                      -- pre-ship sync (worker.md's "sync FIRST")
    substantive -> NEEDS_REVIEW, stop (nothing below has run yet)
gh_pr.run_gh_pr()
gh_review_mod.run_gh_review()         -- may spend budget on a fix commit
run_final_phase()                     -- sync -> final_audit -> ship_gate, round-bounded
    (this call's OWN internal run_sync_cycle() is worker.md's residual-race catcher)
    "needs_review" -> NEEDS_REVIEW, stop (gh-pr/gh-review already ran -- pr_url is set)
    "blocked"      -> BLOCKED
is_up_to_date() -> squash_merge()      -- unchanged, already ran last
```
`should_run_final_audit(budget) -> budget.total_used > 0` already implements worker.md's audit-skip
condition correctly once positioned here: `gh_review.py` spends the SAME shared `budget` object on
its own fix dispatches (`budget.spend("gh_review")`), so a gh-review fix commit now legitimately
earns an audit the same way a review/scan fix does. No new skip-condition logic was needed — only
the reorder.

**`NEEDS_REVIEW` (§3.14.4) now covers BOTH sync points, symmetrically**, and composes with
`orchestrate.py`'s existing resync loop without any change there: whether the substantive conflict
is found at the pre-ship sync (before gh-pr/gh-review ever ran) or inside the final phase's own
sync (after they did), `_process_unit()` re-reviews and retries the WHOLE `final_stage_fn()` call
from the top — which naturally redoes `gh_pr.run_gh_pr()` (idempotent, reuses the existing PR) and
`gh_review.run_gh_review()` too. This happens to match worker.md's own substantive-conflict branch
for the final-phase sync exactly ("re-enter review+scan on the resolved diff first ... commit ->
push -> re-run /gh-review -> loop back to retry the merge") even though `orchestrate.py`'s resync
loop was not designed with that specific branch in mind — the general "retry the whole stage"
mechanism already built for item 5 turned out to be sufficient.

**A regression test proves the actual defect is fixed**
(`test_a_gh_review_fix_commit_is_re_verified_by_the_final_audit`): a `gh_review.run_gh_review()`
stub that spends the `"gh_review"` budget stage (simulating a real `FIX_COMMITS > 0` return) now
causes `final_audit` to actually dispatch before the squash-merge — under the old ordering this
never happened.

## 3.14.6 Source-level parity re-check — seven confirmed gaps closed

After §3.14.5's fix, `~/repository/target-dev-plugins/plugins/dev/skills/dev-ralf/reference/
worker.md` was re-read in full (401 lines) and compared against reasona's current source,
module by module, to confirm the pipeline now behaves identically. Most of it already matched
(finding contract v2, INCONCLUSIVE handling, recheck routing, all budget caps but one, gh-review's
budget pooling, PR title sanitization, both mechanical/substantive sync points). Seven real,
previously-undiscovered gaps were found and closed:

**1. `MAX_FINAL_CYCLES` was 3, worker.md said `max_final_cycles=2` at the time.** Set to 2 here,
and every other cap pinned against dev-ralf's own numbers by
`test_every_stage_cap_matches_dev_ralfs_budget_py`. **Both projects were raised back to 3
shortly afterwards — see §3.14.8 for what actually happened to this number.**

**2. Incomplete-evidence re-query was missing entirely.** worker.md: a MUST_FIX reported without a
complete contract/scenario/fix earns ONE re-query before ever reaching a dev-fix or recheck prompt
— never a silent downgrade to ADVISORY. reasona only recorded `contract_incomplete=True` and
sent the finding to dev as-is. `pr_cycle._correct_incomplete_evidence()` now dispatches a narrow
follow-up prompt per incomplete MUST_FIX, mutating `contract`/`scenario`/`fix` in place if the
reply supplies them — the disposition never changes either way, matching worker.md exactly.
worker.md scopes this to the review stage only (its own bugbot/compliance are external skills with
a KV shape that never carries evidence fields at all); reasona's own `rust-dev` profile
asks bugbot/compliance for the SAME `||` text contract as review, so it CAN produce an incomplete
MUST_FIX there too — the correction round applies to the scan stage as well, the faithful
adaptation rather than an extension beyond worker.md's intent. Since this project's dispatch layer
has no session-continuation concept at all (`legacy_dispatch.py` — every `run_role()` call is an
independent one-shot `legacy run`), the re-query is a FRESH dispatch on the same model, not a
literal same-session resume dev-ralf's own wording implies.

**3. Two of the three escalation triggers were missing.** worker.md's `RecurrenceTracker`-equivalent
decides escalation from THREE independent signals: `observed_recurrence` (a key survived a prior
completed fix — the only one reasona had), `cross_reviewer_convergence` (≥2 independently
dispatched reviewers flagged the SAME key in the SAME cycle — impossible to observe before item 2's
multi-reviewer support existed this session), and `scope_exceeded` (this cycle's `recheck_route()`
came back `FULL` because the prior fix's diff spilled outside the files its findings named).
`finding_adapter.convergent_keys()` computes the first; `RecurrenceTracker.decide()` gained a
`converged: bool` parameter that folds BOTH new triggers into the same one-time-per-key escalation
mechanic `observed_recurrence` already used — `evaluate()`'s new `converged_keys` parameter is the
union the caller builds. `pr_cycle.py`'s FULL-route review loop computes it every cycle from the
dispatched reviewers' own results plus `cycle > 1 and route == "FULL"`.

**4. A squash-merge race did not re-enter the final phase.** worker.md's own classification (§
*Squash merge*, "gh pr merge non-zero — classify"): a not-up-to-date / merge-conflict race is the
SAME class the final phase's own sync already handles, so it "re-enters the Final phase round loop
at round+1 rather than hand-rolling a one-off retry here." reasona's `is_up_to_date()`/
`squash_merge()` failures used to block immediately, with a comment explicitly declaring the
opposite of worker.md's rule. `run_final_stage()` now wraps `run_final_phase()` through the
squash-merge attempt in one outer loop bounded by the SAME `MAX_FINAL_PHASE_ROUNDS`, classifying a
race by matching `gh`'s own failure text (`_is_merge_race_failure()`) — any OTHER merge failure
(auth/permission, PR state) still blocks on the first attempt, unchanged.

**5. bugbot always ran, even on docs-only units.** worker.md: "`target-bugbot` only when the PR
changes code — no source path in `pr_files` (docs/config-only: `.md`/`.toml`/`.yaml`/`.json`) →
skip it, `bug_verdict = SKIPPED`." `pr_cycle._is_docs_only()` checks the unit's OWN declared
`files:` (never the actual diff — matching worker.md's use of `pr_files`, not `changed_files`) —
every file must match the exact four extensions worker.md names; no declared files at all is NOT
treated as docs-only (the safe default). `compliance` always runs regardless, unchanged.

**6. Two gh-pr duplicate-prevention guards.** worker.md names two: a pre-`/gh-pr` guard (this
unit's temp branch already exists on the remote — evidence some other role overstepped) and the
DUP-WORKER guard (an open PR with this unit's exact title already exists — a sibling shipped it,
do not create a second one). Only the second was ported (`gh_pr.find_duplicate_pr()`, searched
before issue creation) — the first protects against dev-ralf's independently-scheduled subagents
racing each other, a race that cannot occur in this project's single-process architecture, where
`final_phase.create_pr()` is the ONLY code path that ever runs `git push`/`gh pr create` for a
unit, called exactly once per unit per run. worker.md's own resolution for a duplicate ("the
scheduler reconciles it as `SHIPPED`") was deliberately NOT replicated as-is: reasona has no
separate scheduler process tracking a sibling PR's eventual real outcome, so reporting the unit
`shipped` here would be an unverified claim this project's own completion contract exists to
prevent. `GhPrResult.duplicate=True` instead reports `blocked` with the sibling's `pr_url`, leaving
reconciliation to the operator.

**7. The `escalation_from == escalation_to` optimization was missing.** worker.md: when `--dev`
and `--dev-escalation` resolve to the SAME `tool:model:effort` string (an operator misconfiguration
— under defaults `dev_escalation` is always a genuine tier jump), an "escalated" dispatch would be
an identical re-run at the same tier — no capability increase, one wasted fix-budget cycle to prove
what the comparison already showed. `evaluate()`'s new `dev_model` parameter, compared against
`escalation_model` at the `ESCALATE_ONCE` branch, skips the dispatch entirely and returns `fail`
directly (the outcome a non-escalated fix reaching this key again would produce) without spending
the stage budget — `RecurrenceTracker.decide()` still records the key as escalated (a side effect
of returning `ESCALATE_ONCE` in the first place), matching worker.md's "still record `escalated:
true`... but skip the redundant dispatch."

38 new tests across `tests/test_cycle_gate.py`, `tests/test_finding_adapter.py`,
`tests/test_pr_cycle.py`, `tests/test_final_phase.py`, `tests/test_gh_pr.py`, and two new files
(`tests/test_evidence_correction.py`, `tests/test_escalation_triggers.py`) — 509 total.

## 3.14.7 Second source-level parity re-check — escalation semantics, budget stages, teardown

`~/repository/target-dev-plugins` had moved on since §3.14.6 (commit `6ff5103`, "move fix-budget
arithmetic into `tools/budget.py`", which also rewrote 46 lines of worker.md). Re-reading worker.md
in full at that revision, and comparing it against reasona module by module, found six more
divergences. The pipeline STAGE ORDER matched (worker.md's own pipeline line is unchanged, and
§3.14.5 had already corrected reasona to it) — everything below is semantics inside those
stages.

**1. `observed_recurrence` over-triggered.** dev-ralf's `finding_merge.escalation_decision`
computes `recurring = set(current_must_fix_keys) & set(prior_must_fix_keys)` — a key only counts
as having survived a fix when the PREVIOUS cycle raised it too. `RecurrenceTracker.record_post_fix()`
instead incremented `survived` for EVERY MUST_FIX present from cycle 2 on, so a finding discovered
for the first time on cycle 2 was treated as one that had survived a fix it was never subject to,
and escalated immediately. Replaced by `record_cycle()`, which keeps the previous cycle's key set
(`previous_keys`) and increments only the intersection. It is now called on EVERY cycle rather than
only from cycle 2 — that is what keeps `previous_keys` correct across a stage boundary (review
exits with an empty MUST_FIX list, so the scan stage's first cycle cannot inherit a review finding
as a spurious recurrence).

**2. The escalation cap was per-key, not per-PR.** worker.md is emphatic — "ONE escalation per PR,
and it is capped ... not an uncapped ladder", and, for the scan stage, "one per PR total, not one
per stage" — and dev-ralf enforces it with a single `already_escalated` boolean. reasona's
`escalated` was a `set[str]` of escalated KEYS, so a PR with three distinct recurring findings
escalated three times. Now a plain `bool`. `from_dict` still accepts the older list shape (a
non-empty one means the single escalation was already spent), so a ledger written by the previous
build still resumes.

**3. Which trigger fired was not recorded.** dev-ralf's result block requires `escalation_trigger ∈
{cross_reviewer_convergence, observed_recurrence, scope_exceeded}` and validates it in `check_v2`.
reasona unioned the three signals into one `converged_keys` set and lost the distinction — the
names existed only in comments. `RecurrenceTracker.escalation_decision()` now mirrors dev-ralf's
function exactly, including its PRIORITY ORDER (convergence > recurrence > scope_exceeded) and its
refusal to escalate twice; `GateDecision.escalation_trigger` carries the name and
`cycles_log.record_decision()` persists it. `evaluate()` takes `convergent_keys` and `route_full`
separately rather than pre-unioned, which is what makes the priority order expressible at all.

The scan stage gained the convergence signal it never had: worker.md runs "the SAME
`finding_merge.py merge` call as reviewers, with `bugbot`/`compliance` as the reviewer ids", so the
two scanners agreeing on one key IS `cross_reviewer_convergence` there. It is skipped when bugbot
did not run (docs-only, §3.14.6 item 5) — a single scanner cannot converge with anything.

**4. `scope_exceeded` was read off the wrong thing** — a defect introduced by §3.14.6 item 3
itself. It tested "we are in the FULL dispatch branch" (`cycle > 1`) rather than `route == "FULL"`.
Those are not the same: `bounded = route == "BOUNDED" and recheck_profile_prompt is not None`, so a
profile that ships no `recheck.md` (a supported configuration — "absent `recheck.md` is not fatal,
it only means every cycle stays FULL") takes the FULL branch even on a genuinely BOUNDED route.
Every such profile reported `scope_exceeded` from cycle 2 on, spending the PR's one escalation on a
signal that never fired — and, because the allowance is one-shot, turning the NEXT genuine
recurrence into a FAIL. The `rust-dev` profile does ship `recheck.md`, so the default
configuration was unaffected, which is why no test caught it.

**5. gh-review had a budget stage dev-ralf does not have.** `budget.py`'s `STAGE_CAPS` is exactly
`review 8 / scan 8 / final 2 / sync 3 / ship 3`, and worker.md charges gh-review's fixes to the
`review` stage ("After `/gh-review` returns, call `spend --stage review` once per reported
`FIX_COMMITS`"). reasona had a sixth `gh_review` stage with its own cap of 3, which handed
gh-review three cycles ON TOP of review's eight instead of out of them. The stage is gone;
`MAX_GH_REVIEW_CYCLES` became `GH_REVIEW_MAX_CYCLE`, a ceiling beside the caps rather than one of
them, and `FixBudget.gh_review_cap()` reproduces dev-ralf's `max(0, min(ceiling, pool - used))`.
The charge also moved to where dev-ralf makes it: once per fix COMMIT, after the push has landed
one, not on merely entering an actionable cycle ("a watcher call that produced no fix commit spends
nothing"). `FixBudget.spend()` now raises on an unknown stage instead of silently incrementing only
the total.

**6. There was no plan-level teardown at all.** dev-ralf runs two reporters once after a plan's
last PR merges — `completeness.py` (names a plan promised that the repo never got) and
`scope_report.py` (source files a PR touched beyond its declared `pr_files`). Both report and never
block. reasona had neither: `run_plan()` returned straight out of its per-unit loop and the CLI
printed a status tally. `reasona/plan_report.py` adds both, invoked from `_cmd_run_plan` after
`run_plan()` returns, and cannot change the exit code.

Two design points carried over rather than re-derived. The completeness check is **plan-level, not
per-PR**: dev-ralf measured the per-PR variant at 19.7% of names flagged with zero real findings,
because a plan legitimately names things a LATER unit builds, and deferring it to the whole plan
against the whole repo took that to a 0% noise floor. And `changed_files` is captured **before** the
squash-merge (`final_phase.capture_changed_files()`, carried on `TailResult.changed_files`), because
`orchestrate.py` removes a merged unit's worktree immediately afterwards — the same ordering
constraint worker.md states as "Capture `changed_files` FIRST".

One reasona-specific difference was needed: dev-ralf excludes `docs/plans/` from its search
corpus because that is where its plans live, but `run-plan` takes a plan file from anywhere, so
the plan file being reported on is excluded BY PATH as well. Without that a plan kept anywhere else
is its own evidence and the report is silently always clean — found by running the reporter against
a real repository, not by the fixtures, which had used the conventional directory.

**Deliberately not ported.** dev-ralf's `budget.py` is a stateful CLI whose purpose is to stop
worker.md's PROSE from re-deriving the arithmetic at five separate dispatch sites; reasona's
`FixBudget` has always been one class computing it in one place, so the refactor has no analogue
here. `calibrate_completeness.py` measures `completeness.py`'s noise floor on a repo's plan history
— an out-of-band tool, run manually before trusting the probe on a new repo, not part of any
pipeline.

531 tests passing.

## 3.14.8 `MAX_FINAL_CYCLES` — 3 → 2 → 3, and why the record matters

`MAX_FINAL_CYCLES` bounds how many dev fix dispatches the **final audit** stage may make: the
`"final"` stage of `FixBudget`, spent by `final_phase.run_final_audit()`'s loop, `verdict=FAIL`
when exhausted while the audit still reports `FIX_REQUIRED`. dev-ralf's counterpart is
`budget.py`'s `STAGE_CAPS["final"]`, driving the *Conditional final audit* section of worker.md.

The number moved twice in two days, and reading the three states in isolation is misleading:

1. reasona ran **3** while dev-ralf ran **2**. This was unnoticed drift, not a decision — found
   only by reading dev-ralf's source directly (§3.14.6 item 1).
2. reasona was aligned **down to 2** to match.
3. The operator then raised **both projects to 3** — dev-ralf in commit `5ff9641`
   ("raise the final-audit fix-budget stage cap to 3"), reasona here. They are consistent at 3.

**Why this is written down at all.** Between (2) and (3) this project briefly recorded the 3 as an
*intentional divergence from dev-ralf*, complete with a code comment saying "do not change it back"
and a test deliberately exempting the cap from the drift check. That was wrong: dev-ralf had
already moved to 3 hours earlier, and the parity verification that produced the "divergence"
framing had simply read an older revision. The correction matters more than the number — a cap
exempted from the drift check on a false premise is a cap that can never be caught drifting again,
which is the exact failure the check exists to prevent. `MAX_FINAL_CYCLES` is therefore pinned
alongside every other cap in `test_every_stage_cap_matches_dev_ralfs_budget_py`, not exempted from
it.

**The binding constraint never changed** — as a STATEMENT about what `budget.py`/`cycle_gate.py`
declare the cap to be, this is still correct: `MAX_TOTAL_FIX_CYCLES` (16) is what the stage caps
are documented to sum against (8+8+2+3+3 = 24, or 8+8+3+3+3 = 25 — dev-ralf's `budget.py` says the
same of its own). **§3.14.9 (A-2) found that at the time this sentence was written, the CODE did
not actually enforce it**: `pr_cycle.run_pr_cycle()` held review's spending in a separate
`FixBudget()` instance that was never merged into the one scan/final/sync/ship shared, so the real
ceiling was review's 8 PLUS whatever the other four stages' shared 16-cycle pool spent — up to 24,
regardless of what this sentence says the declared cap enforces. Fixed in §3.14.9; the two
instances are now one.

**A standing caveat for the next parity pass.** `~/repository/target-dev-plugins` is under active
development and moved twice during this one — once mid-verification. Re-check `git log` on it
before treating any conclusion here as current, and prefer `budget.py`'s `STAGE_CAPS` over
worker.md's prose when the two could disagree: since commit `6ff5103` the prose mirrors the tool
rather than declaring the numbers itself.

## 3.14.9 Third source-level parity re-check — Grade A gaps closed

A source-level review against dev-ralf's `SKILL.md` / `worker.md` / `execution-plan.md` /
`dispatch.md` / `squash.md` / its 12 tools found six real defects, graded A (the review's own
grading; a B grade — scheduler-layer gates entirely unported, e.g. the Open Decisions Gate,
preflight, the implicit DAG edge, a GitHub-state sweep — was reported alongside but is deliberately
out of scope for this pass, tracked separately). All six are fixed here.

**A-1. Reviewers never received the plan's own `## PR <N>:` section.** `prompt_profile.resolve_prompt()`
returns the packaged prompt file verbatim; nothing substituted its `<N>`/`<worktree_path>`/`<path>`/
`<title>` placeholders, and `pr_cycle.run_pr_cycle()` passed neither a plan file path nor the unit's
own section text to any dispatched role. `review.md` item 4 (COMPLETENESS) instructs the role to
"enumerate EVERY checklist item ... named in the plan's `## PR <N>:` section" — a mandate no
dispatched agent could execute, since it never received that section and (unlike dev-ralf's worker,
spawned with a plan file path it `sed -n '<section_lines>p'`s itself) has no path to read it from
either. This is dev-ralf's own INCOMPLETE-MERGE failure catalog entry (`rationale.md`) with its
stated countermeasure structurally disabled. **Fixed**: `run_pr_cycle()` gained `pr_index`/
`pr_section` parameters (threaded from `orchestrate._process_unit()`'s `up.index`/`up.unit.section`
— the same `PRUnit.section` text `plan_compile.py` already embeds directly into the dev role's own
cycle-0 step description, `"description": u.section` — this fix applies the identical, already-
established choice to the review/recheck/bugbot/compliance dispatches too). A new
`_pr_unit_context_block()` appends the unit's index, title, worktree path, and (for review/recheck)
the actual section prose to the prompt, the same way `memory_block` is already appended — not a
placeholder substitution into the template text, so it works identically against an operator's own
customized profile. `final_audit.md` (dispatched separately, from `final_phase.run_final_audit()`)
carries no plan-section-dependent instruction at all — it is a pure code-diff re-audit — so it was
left unchanged; only its cosmetic unsubstituted `<worktree_path>` literal remains, tracked but not
fixed in this pass.

**A-2. The 16-cycle shared fix-budget pool was actually two pools.** `run_pr_cycle()` constructed
`review_budget = FixBudget()` and `scan_budget = FixBudget()` as two separate instances — the
review loop spent against one, the scan/final/sync/ship stages against the other, and nothing ever
merged them. worker.md: "review, scan, /gh-pr retries, final-audit, sync, ship fixes are ALL drawn
from the same pool" — `FixBudget` already models this correctly as ONE object with five per-stage
counters and one shared `total_used`; the bug was instantiating it twice. Real consequence: the
documented ceiling (`MAX_TOTAL_FIX_CYCLES` = 16, see §3.14.8's own now-corrected claim above) never
actually bound a PR — the true ceiling was review's 8 cycles PLUS whatever the other pool's 16
spent, up to 24. **Fixed**: one `budget = FixBudget()`, checkpointed under a single `progress["budget"]`
ledger key (was two: `review_budget`/`scan_budget`), shared by both loops and returned as
`CycleResult.budget`.

**A-3. `should_run_final_audit()` never saw a review-only fix.** A direct consequence of A-2:
`final_phase.should_run_final_audit(budget)` reads `budget.total_used > 0`, and the `budget` it
receives is `CycleResult.budget` — which, before A-2, was `scan_budget` alone. A PR needing fixes
ONLY in review (a clean scan) presented `scan_budget.total_used == 0` to this check, identical to a
PR needing zero fixes anywhere in the entire cycle, so its mandatory final audit (dev-ralf: a fix
anywhere on a PR earns a fresh whole-diff audit) was silently skipped. **Fixed automatically by
A-2** — `CycleResult.budget` is now the one shared instance, so a review-only fix correctly shows
`total_used > 0`. A regression test (`test_review_and_scan_fix_cycles_share_one_budget_pool`)
exercises this exact shape: one review fix, a clean scan, and asserts `should_run_final_audit()`
now returns `True`.

**A-4. Role model resolution implemented a design dev-ralf's own `SKILL.md` supersedes.** `rationale.md`
→ *Role resolution* records that dev-ralf tried cross-role fallback TWICE (an early draft chaining
`bugbot`/`dev-escalation`/`final-audit` onto `compliance`'s env var, and separately `recheck` onto
`review`'s resolved value — "first-pass reviewers") and abandoned both: "every role gets its own
flag AND its own fully independent three-step chain... there is no cross-role fallback anywhere in
this table." `model_config.py` implemented exactly the abandoned design, citing a superseded
`dev-ralf-renewal-claude.md §3.7` as its authority rather than the live `SKILL.md`. Two observable
effects: `recheck` (default `claude:sonnet:high`) silently became `claude:opus:high` whenever
`review` resolved to something else, contradicting `pr_cycle.py`'s own module-docstring claim ("the
cheaper `recheck` model" — now true again); and `bugbot`/`final_audit` read `compliance`'s env var/
config slot as a fallback that dev-ralf's table never specifies. **Fixed**: `resolve()` collapsed
to one flat chain for every role (flag → own env var → project cfg → global cfg → own default);
`recheck` gained its own `_DEFAULTS` entry (`sonnet`/`claude`/`high`) instead of borrowing
`review`'s adapter/effort as a fallback shape; the `review_resolved`/compliance-fallback parameters
and branches were deleted outright, not merely bypassed.

**A-5. `cross_reviewer_convergence` grouped by the wrong identity.** dev-ralf's own
`finding_merge.merge_findings()` groups by `path::symbol` LOCATION for convergence, entirely
separate from the `key` used for cross-cycle recurrence dedup (which folds the description text
in). `finding_adapter.convergent_keys()` grouped by `Finding.key()` for both purposes — meaning two
independent reviewers had to describe one real defect in near-identical wording to trigger
convergence, which two different models essentially never produce, leaving the trigger dead in
practice (the docstring's own claim, "the same `path::symbol` location," was already describing
the intended behavior the code did not implement). **Fixed**: added `Finding.location()` (path +
symbol only); `convergent_keys()` now groups by location while still returning the actual `key()`
identities found at each convergent location — matching dev-ralf's `convergent_locations` /
`convergent_keys` split exactly.

**A-6. The escalation_from==escalation_to guard FAILed on every trigger, not just `observed_recurrence`.**
worker.md, precisely: when the escalated dispatch would run at the same tier as the normal one
(no capability increase), skip it and "go straight to the outcome a NON-escalated fix would have
reached" — for `observed_recurrence` that outcome is the key's second unresolved occurrence, i.e.
immediate FAIL; for `cross_reviewer_convergence`/`scope_exceeded`, a non-escalated fix was never a
stop-the-world signal on its own, so the correct non-escalated outcome is an ordinary `spawn_fix`.
`cycle_gate.evaluate()`'s guard returned `"fail"` unconditionally, regardless of which trigger fired
— a PR could be failed outright on its FIRST cross-reviewer agreement or its first `scope_exceeded`,
never given the chance a real dispatch would have had. **Fixed**: the guard now branches on
`trigger`; only `observed_recurrence` returns `fail` (unchanged), the other two fall through to a
normal `spawn_fix` (budget spent, no escalated dispatch) — matching "the outcome a non-escalated
fix would have reached" literally, per trigger.

## 3.14.10 Fourth source-level parity re-check — the Grade-A remainder + Grade-B gates

A follow-up review, after §3.14.9's six Grade-A fixes landed, found a small remainder in A-1 and
graded a set of previously-unported dev-ralf scheduler/gates B. This section closes the remainder
and the subset of B graded worth porting; the rest (worker/anti-stop layer, result-block schema
validation, DUP-WORKER/SCHEDULER-OVERSTEP/CONDUCTOR-COLLAPSE spawn guards) are structurally moot in
a synchronous single-process driver with no LLM scheduler and no subagent lifecycle -- see §3.14.9's
own "what was deliberately not ported" reasoning, which applies identically here.

**R-1 / R-2 (A-1's remainder).** `final_phase.run_final_audit()` was the one role dispatch carrying NO
PR-unit/worktree identity at all (review/recheck/bugbot/compliance all got
`pr_cycle._pr_unit_context_block()` in §3.14.9's A-1 fix). Fixed with a minimal trailer (`[Current PR
unit]:`/`[Worktree]:`) -- `final_audit.md` never references the plan's `## PR <N>:` section (it audits
the diff, not plan completeness), so unlike review/recheck it does not also need the full section text.
(That trailer has since grown: §3.147 adds `_PR_META_LOCATION_LINE`, §3.148 the PR's `[PR title]`/`[PR
body]` and `_PR_META_AUDITABLE_LINE`.) Separately, `final_audit.md`'s own prompt text claimed "Findings
here are ADVISORY only -- a final audit never blocks merge on its own" -- false: `run_final_audit()`
spends the shared fix budget's `"final"` stage on a MUST_FIX and returns `blocked` for the whole unit
if that bounded fix loop does not resolve it (`run_final_stage()`'s `if not passed: return None,
"blocked", ...`). A model told its own findings are harmless could soften a real MUST_FIX to ADVISORY.
Corrected the prompt text to state the true consequence.

**B-7.** A profile shipping no `final_audit.md` silently PASSED (`return True, "... skipped", []`)
-- a different consequence from review/compliance's identical condition (`_missing_prompt_reason()`
-> ABORT/blocked). Since this stage only runs AFTER a fix already happened, a profile that never
configured `final_audit.md` was silently skipping its own last-line audit on every fixed PR, every
run, with no trace. Now returns `(False, _missing_prompt_reason(...), [])`, same treatment as
review/compliance.

**B-6 (③, process reap).** `worktree.remove_unit_worktree()` now runs `pkill -9 -f "<path>/"`
(`_reap_worktree_processes()`) before `git worktree remove --force` -- worker.md's own post-merge
cleanup, needed once a local CI command (B-5, below) can leave a build/test child process behind.
The trailing `/` is deliberate: a bare path also matches a SIBLING worktree sharing it as a prefix
(`.worktrees/pr-1` vs `.worktrees/pr-10`), a real risk under `--job>1`, not a hypothetical one.
worker.md's other four cleanup steps were graded not worth porting: main-sync is moot
(`ensure_unit_worktree()` always cuts from `origin/main`, never local main); remote-branch deletion
is redundant with GitHub's own auto-delete-on-merge; local-branch deletion was already implemented;
verification was unornamented in dev-ralf itself.

**B-2 (preflight P2, downgraded to a warning).** `orchestrate.plan_upstream_warning()`: when
`--plan` is not yet visible on `base` (default `origin/main`), print a warning, never abort. dev-ralf
hard-blocks on this because its worker reads the plan FILE from a worktree cut from `origin/main` --
A-1 (§3.14.9) removed that dependency for reasona (`_pr_unit_context_block()` passes each unit's
PR-section text by value), so the remaining risk is narrower (something else the plan implicitly
relies on) and a hard ABORT would also wrongly refuse a legitimate case dev-ralf's own worker never
has to handle: `--workdir` pointing at a repo with no pushed `origin/main` state for this plan yet.
dev-ralf's other three preflight checks (plan-file-exists, anti-stop hooks, sibling-tool presence)
are moot here: the CLI already fails reading a missing `--plan` file, and there is no subagent
lifecycle or sibling-skill dependency to check.

**B-3 (the implicit DAG edge, `--job>1` only).** `_run_units_concurrently()`'s scheduler dispatched
purely by `depends_on` readiness -- for `job=1` this is harmless, since the cap itself never allows a
second unit in flight for it to conflict with (§3.108). Under `job>1`, two units sharing a declared
SOURCE file (`plan_compile.is_source()`/`overlap()`, shared with `check_plan.py` so
the plan review and this scheduling guard never disagree; §3.209) but no explicit `depends_on`
edge between them could run concurrently in two worktrees, silently. `_shares_source_files()` now
blocks a unit from being dispatched while a source-file-sharing unit is still in flight -- it waits
its turn on the next scheduling round, never fails or is skipped. dev-ralf's OWN conservative
fallback (an empty `pr_files` serializes against every prior PR) was deliberately NOT ported: it
would silently defeat `--job>1` for any plan that omits `files:` on a unit, which is exactly the
"available, if you remember" failure mode this project exists to avoid elsewhere.

**B-4 (a scoped-down GitHub-state sweep).** A local `ledger.json` lost or cleared by `--restart`
used to mean the SAME unit gets re-developed from scratch even if GitHub already shows it merged
-- not a wrong merge (worst case: `create_pr()`'s own "no commits between main and branch" failure
ends the unit `blocked`), but wasted review/scan cycles. `gh_pr.list_merged_pr_titles()` fetches
every merged PR's title in ONE `gh pr list --state merged` call per `run_plan()` invocation (never
per unit -- an N-unit plan making N separate searches, on every single run including a fresh one
with nothing to find, was rejected as the wrong shape for what is meant to be a rare-path safety
net); `orchestrate._shipped_on_github()` looks up each unit's expected title
(`gh_pr.build_pr_title()`) against that one fetched map -- exact-key lookup
always, plus a prefix scan for any longer key starting with it when
`gh_pr.title_identity()` is `TRUNCATED` (a word-boundary truncation is always a
prefix of the untruncated original, same fallback `gh_pr.find_duplicate_pr()`
uses for open PRs); every title candidate is still gated on body identity
(`plan_unit_reference()` -- the exact `plan_name -- PR <index>` or the
`none -- PR <index>` fallback, plus the referenceless-title-only fallback gated
on `UNIQUE`), so widening the title key never widens what counts as shipped.
The fetch degrades to an empty map (proceed as if unknown) on any `gh`
failure. Deliberately NOT ported:
dev-ralf's own title-normalization + body-scoring fuzzy-match heuristic
(execution-plan.md) -- an exact-title (and, when truncated, prefix) match plus
body-identity checks are enough for the local-ledger-lost case this closes, and
the fuzzy heuristic's own fragility is not worth importing for it.

**B-4.1 (an untracked OPEN PR is reported, never resumed).** The gap B-4 leaves is the mirror
case: a unit whose ledger AND local worktree both know nothing, but whose PR is already open
(un-merged) on GitHub -- a `--restart`-cleared machine, a deleted worktree, or a different tool's
earlier work. `gh_pr.list_open_pr_titles()` (same one-fetch-per-run shape as `list_merged_pr_titles()`,
a second `gh pr list --state open` call, since `gh` has no single flag for "merged or open") feeds
`orchestrate._open_pr_for_unit()`, which reuses `_match_unit_pr()` -- the identical matching core
`_shipped_on_github()` calls, factored out for this. Unlike a MERGED match, whose only sane action is
"skip it, it's done," an open match has none that is safe unconditionally: fetching and pushing to an
unverified branch, or letting it reach squash-merge, are exactly the class of hard-to-reverse actions
on shared state this project does not take without a human's own judgment -- the branch could be a
lost run's own resumable work, a stale/abandoned attempt, or a person's in-progress review, and a
title/body match cannot distinguish those. So `orchestrate._open_pr_blocker()` marks the unit
`blocked` and names the PR, rather than fetching/checking it out (`ship_plan.py`'s planned "take over
by moving onto the PR's head, never by pushing at it" design, docs/plans/02-plan-document-ship.md, is
a DIFFERENT command taking that on deliberately) or silently redeveloping it (which would open a
second, competing version of the same PR's content). This check is skipped entirely when a local
worktree already exists for the unit (`worktree.unit_worktree_path().is_dir()`) -- that is THIS
machine's own trusted evidence of in-progress work, resumed the ordinary way regardless of what
GitHub separately shows.

An `--until-pr`-style manual override was considered and rejected for the same reason `--from-pr`
was removed (§ above): trusting a caller's "yes, resume this" would skip the identity verification
this check already does for free, for a class of action whose actual safety this project cannot
verify from `gh` alone anyway -- a human resolving it by hand (merge, close, or delete the stray PR)
remains the correct next step either way.

**B-1 (the Open Decisions Gate).** plan-ralf's own Report already tells the human "reasona
refuses to start while [an Open-decisions] entry lacks an explicit `decided: <choice>` tag" -- a
contract stated on the producer side that had nothing enforcing it on the consumer side.
`reasona/open_decisions.py` ports the entry-parsing dev-ralf's own worker.md rule needs
(column-0 `-` bullets own their indented continuation; a markdown table row is not an entry, same
rejection reasona-plan's `check_plan._open_decisions()` applies, for the same reason: a decision
written as a table row is invisible to the parser and goes uncounted by both sides). Wired into
`orchestrate.resolve_plan_units()`, raising `PlanError` listing EVERY undecided entry (not just the
first -- the same "collect all conflicts" convention `ProfileConflict` already uses) before a single
unit's profile is even resolved, let alone dispatched.

**B-5 (a local CI gate).** `acceptance.py`'s own module docstring already named the gap: "a plan
that never writes an `acceptance:` block gets zero build/test verification anywhere in
reasona's pipeline, silently." dev-ralf runs `$CI_FAST` after every dev fix (reverting on
failure) and a full `make ci` once before `/gh-pr`; reasona had neither, relying entirely on
GitHub's own CI as the sole backstop -- after the PR is already public, paying a full CI round trip
for what a local `cargo check` would catch in seconds. Ported as `reasona/ci_gate.py`
(`run_fast()`/`run_full()`), configured via the SAME two-layer `reasona.yaml` cascade every other
setting uses (`config_file.resolve_ci_command()`):

```yaml
ci:
  fast: "cargo check --workspace --all-targets"   # after every dev fix -- pr_cycle._run_dev_fix()
  full: "make ci"                                  # once before /gh-pr -- gh_pr.run_gh_pr()
```

Unconfigured (no `ci:` key -- the default) is a no-op on both gates: this is opt-in, and upgrading
reasona with no config change leaves every existing repo's behavior byte-for-byte unchanged.

**`ci.format` is a fourth key and NOT a gate.** It runs before `fast`, and whatever it changes is
folded into the fix commit with `--amend` rather than becoming a commit of its own. The reason is
arithmetic: a CI command is normally a fail-fast chain (`fmt-check -> clippy -> check-test-groups ->
test` in the repository this was measured against), so a formatting break hides every layer behind
it and N independent problems cost N fix rounds. Across target-repo plan `55`, `fmt-check`
caused **6 of 17 reverts** -- the single largest cause of discarded work in that tree, and the only
one a command rather than judgment can clear. Telling the role to run the formatter itself does not
work: that repository's own agent guide already instructs it to, in the role's context, and
dispatches still ended unformatted (issue #36).

Three properties bound it. It runs only when the fix actually committed something -- `--amend`
rewrites whatever HEAD happens to be, and reformatting somebody else's commit is not this gate's
business. It is best-effort throughout: a formatter that is missing, broken or slow leaves the run
exactly as it would have been without one, never a failure of its own. And `CiRun.formatted` reports
whether it changed anything, so an operator can see a round that was saved rather than spent.

**Every CI-fix prompt now says the gate is fail-fast.** The output a fix dispatch receives is the
FIRST gate that failed, not the only one that would have, and a role handed one error reasonably
reads it as THE problem -- clears it, returns, and the next round reveals the next. plan `55`'s
`pr-8` cycle-0 hit three layers with a budget of two and blocked one round short of the only real
defect. One sentence stops a clean round from reading as a finished job.
`run_fast()` reverts (`git reset --hard <pre_fix_head>`) on failure so a fix that does not even
compile never survives into the next cycle's recheck-route diff. Only on a FAILURE: a run that timed
out or never launched (`CiOutcome.UNKNOWN`) establishes nothing about the code, and reverting on it
destroys a fix on no evidence -- 54-2 pr-1, where `make ci-fast` ran past a 300s budget on a Rust
workspace and a commit dev had verified was thrown away, then reported as "no new commit reached the
remote". The unverified commit is kept instead; the pre-PR `run_full()` gate still stands between it
and a PR. A commit that IS discarded is pinned to `refs/discarded/<sha>` first, since `reset --hard`
leaves it reachable from nothing and `git gc` would eventually collect it. Wired into
`pr_cycle._run_dev_fix()`,
which is the single function ALL of review's, scan's, and the final audit's dev-fix dispatches
already share, so one change covers all three fix loops. `run_full()` never reverts (there is no
single "pre" commit a whole PR's accumulated history could correctly revert to) -- it only refuses
to open the PR. NOT wired into `final_phase.py`'s sync-conflict-resolution or ship-gate-acceptance-fix
dispatches (`_run_conflict_fix()`/`_run_ship_fix()`) in this pass -- those are separate dispatch
shapes from `_run_dev_fix()` with their own bookkeeping, scoped out to keep this change to the three
highest-frequency fix loops the review's own cost argument was about.

## 3.14.11 Fifth source-level parity re-check — the cycle-0 CI gate, sync-fix CI, and record corrections

A follow-up review, after §3.14.10's B-item fixes landed, found B-5's local CI gate (`ci_gate.py`)
still had two dispatch shapes it never reached, plus a docstring inaccuracy and a stale comment left
over from earlier passes. This section closes all of them.

**N-A (the largest remaining B-5 gap).** worker.md's *Develop & review*, Cycle 0: "① dispatch the
skeleton ② verify `$CI_FAST` is green, else PR ABORT" — dev-ralf's own one hard-abort CI checkpoint.
§3.14.10's B-5 wired `ci_gate.run_fast()` into `pr_cycle._run_dev_fix()` (review/scan/final-audit fix
loops) and `gh_pr.run_gh_pr()` (the pre-`/gh-pr` full gate), but never into cycle-0 itself — a
skeleton that does not even compile used to sail straight into review. **Fixed**:
`orchestrate._process_unit()` now runs `ci_gate.run_fast(unit_workdir, ci_fast_command,
pre_fix_head=None)` immediately after a successful `dispatch_cycle0_fn()`, before review/scan ever
starts; a failure produces `status="blocked"` (an environment/build problem, not a code-quality
judgment — the same failed/blocked split §3.7.11.1 already documents) and the unit never reaches
review. `pre_fix_head=None` deliberately disables `run_fast()`'s revert — cycle-0 is the first commit
on the unit's branch, there is no prior state to revert to, and worker.md itself aborts here rather
than reverting. `ledger.mark_dev_dispatched()` is called only AFTER this gate passes, not right after
`dispatch_cycle0_fn()` — marking it earlier would make a resumed run see `dev_already_dispatched() ==
True` and skip cycle-0 (and this gate) entirely on retry, sending the still-broken skeleton straight
into review on the next run.

**N-B (the sync-conflict-fix gate — a different shape from every other gate).** The review flagged
that reusing `ci_gate.run_fast()`'s revert-on-failure semantics for `final_phase._run_conflict_fix()`
would be wrong: reverting a failed sync-conflict-resolution commit would destroy the merge conflict
resolution itself, not just a bad fix, and there is no "pre" state to revert to that is not also the
unresolved conflict. worker.md's own *Sync* section already gives the right shape instead:
"Mechanical → `$CI_FAST` → commit → retry merge." **Fixed**: after `run_sync_cycle()`'s conflict-fix
dispatch commits, it now runs `ci_gate.run_fast(workdir, ci_fast_command, pre_fix_head=None)`
(never reverting). On failure, the loop does not fall through to `sync_main()` (which would report
"up to date" and silently accept the CI-red commit as resolved, since the merge already landed) —
instead it dispatches a further fix against the CI failure output (`ci_fix.run_rounds()`), re-checking
`$CI_FAST` after each, spending from the same `"sync"` stage budget as the conflict-resolution
dispatches, until it passes or the budget is exhausted (`status="blocked"`). The review separately
ranked the ship-fix gate gap as low priority (`acceptance.run_all()` gives natural re-verification
the next round) and the gh-review-fix gate gap as lowest (GitHub's own CI is the immediate backstop
there) — neither is closed in this pass.

**N-C.** `open_decisions.py`'s module docstring claimed a markdown table row "is rejected" as an Open
Decisions entry. The actual parser has no explicit rejection/violation check for table rows — they
are simply invisible to `_OD_ENTRY` (a table row is not a column-0 `-` bullet, so it is never matched
as an entry at all, silently, not flagged). The existing test
(`test_a_markdown_table_is_invisible_to_this_parser_same_as_reasona_plans`) already asserted the
correct silent behavior; only the docstring's wording was wrong. **Fixed**: reworded to say
"invisible to this parser," matching what the code (and the test) actually does.

**N-D (informational — no code change).** B-7 (§3.14.10) means any custom profile lacking
`final_audit.md` now blocks every unit that undergoes ANY fix, not only unfixed units — because
`should_run_final_audit()` gates on `budget.total_used > 0`. This is the intended consequence of
treating a missing `final_audit.md` the same as review/compliance's identical condition, but it is a
breaking change for an existing custom-profile operator who never shipped that file: a profile that
previously fixed PRs cleanly will now block on the first one that needed any fix at all. Worth a
release note for anyone running a custom profile; not a defect to fix in code.

**N-E (a record correction, not a history rewrite).** §3.14.10's commit message states "571 tests
passing (was 542)." Independently re-running the suite at the prior commit (`4cfc83e`, the tip
§3.14.10 started from) gives **536** passing, not 542 — the real delta from that pass was +35, not
+29. Per the standing rule this project follows for a factual error found in an already-pushed
record (§3.14.8's own precedent — commit history is never rewritten to fix a stated number after the
fact): this paragraph is the correction, not a `git commit --amend`.

**R-3 (packaged prompt text vs. the trailer block — lowest priority, cosmetic).** A-1 (§3.14.9) added
`_pr_unit_context_block()`'s trailer (real `[Current PR unit]`/`[Worktree]` values) without removing
the packaged prompts' own raw, never-substituted `<N>`/`<worktree_path>`/`<path>`/`<title>` markers —
so a dispatched agent saw an unfilled placeholder early in the prompt and the real value again at the
end, in the same text. Functionally harmless (nothing parses the placeholder occurrences), but
confusing to read. **Fixed**: `review.md`, `recheck.md`, `bugbot.md`, `compliance.md`, and
`final_audit.md` now point at "the worktree/PR unit named in `[Worktree]`/`[Current PR unit]` at the
end of this prompt" instead of an unfilled `<worktree_path>`/`<N>` marker, and the packaged prompts'
own trailing `[Worktree]: <worktree_path> ...` templates (the parts that would have needed literal
substitution dev-ralf's own worker did with `sed`, which this project never does) were removed in
favor of the one already-substituted trailer each dispatch appends. `review.md`'s reference to the
plan's own `## PR <N>:` HEADING FORMAT (item 4, COMPLETENESS) is untouched — that is not a
per-dispatch placeholder, it documents the plan file's literal markdown syntax.

**R-4.** `pr_cycle.run_pr_cycle()`'s docstring claimed cycle-0 was "gated by `$CI_FAST`-equivalent
`completion_signals`" — a mechanism that was never ported and was removed for good from
`plan_compile.py` in an earlier parity pass (§3.14.6). Doubly stale now that N-A gives cycle-0 a REAL
CI-fast gate, just via a different mechanism (`ci_gate.run_fast()`, called from
`orchestrate._process_unit()`, not from this module at all). **Fixed**: reworded to point at the
actual gate and its actual location.

## 3.15 `legacy.yaml` became a derived artifact, regenerated from its template every run

A real incident on a target repo (`target-repo`, plan 49's PR1 pilot) traced back to
`legacy_config.ensure_legacy_yaml()`'s original design: it copied a template into
`.legacy/legacy.yaml` only the FIRST time a repo had neither file, then left whatever existed
there untouched forever afterward. That repo's file was bootstrapped before this project's `,ocr`
co-reviewer support existed; the template later gained a `role_model_policy.ocr_reviewer` entry
(§3.14, the OCR co-reviewer section), but the already-materialized file never did. `role_model_policy`
doubles as the former framework's task-create ROLE ALLOWLIST (`POST /tasks` returns HTTP 400 for a role absent
from it) -- so every `review: ...,ocr` run against that repo hard-blocked with "role/model unavailable
-- hard blocker, never swap" (`cycle_gate.py:448`), even though the primary reviewer PASSed, because
`finding_adapter.merge()` makes any one reviewer's ERROR poison the whole merged verdict. Nothing told
the operator to go hand-diff the repo's `legacy.yaml` against the current template; the gap was
invisible until it hard-blocked a real run.

**Fixed**: `ensure_legacy_yaml()` now treats `.legacy/legacy.yaml` as a DERIVED artifact,
the same way `legacy_dispatch.write_role_plan()` already regenerates `plan.yaml` fresh on every
role dispatch -- not a one-time seed. Whenever a template resolves (project-local `<workdir>/.reasona/
legacy-template.yaml`, then global), the file is (re)written from it on EVERY call, whether or not
one already sits there. `sync_role_model_policy()` (unchanged) then layers the current run's resolved
adapters on top, so a freshly-regenerated file is never a step behind either the template's role list
or `model_config`'s resolved providers. The one case still left alone on purpose: a real (non-symlink)
root `legacy.yaml` with no `.legacy/legacy.yaml` yet -- a repo predating the `.legacy/`
convention already satisfies the orchestrator, and letting a template silently spawn a NEW
`.legacy/legacy.yaml` next to it would supersede that file without telling anyone
(`find_seed_file()` checks `.legacy/` first).

**Per-repo customization now has to live in the template, not in a hand-edit of the materialized
file.** `worktree_setup.setup_command` (this project's own template comments already say "override
per repo") would be silently discarded on the next regeneration if hand-edited directly in
`.legacy/legacy.yaml` -- the fix is to give that repo its own `.reasona/legacy-template.yaml`
(project-local beats global, same cascade `reasona.config_file` already uses for `reasona.yaml`),
not to edit the derived file. A repo that runs more than one reasona-* tool against it (e.g. both
reasona and reasona-plan, as `target-repo` does) needs ONE project-local template
declaring the UNION of every role either tool creates -- each tool's own template only lists its own
roles, and regeneration replaces the role list outright rather than attempting to merge it with
whatever the other tool last wrote (deciding which of two possibly-different `cli:`/`model_fallback:`
sections should win isn't this function's call to make; the repo's own combined template is where
that decision belongs). `reasona_plan.legacy_config` ports the identical function for reasona-plan's
own role set (`dev`, `reviewer`) -- see reasona-plan's own `docs/ARCHITECTURE.md`.

## 3.16 Per-unit worktrees need their own copy of the project-local `.reasona/` config

§3.15 made `.legacy/legacy.yaml` regenerate from a project-local template on every run --
but that template still has to be FOUND relative to whatever `workdir` `ensure_legacy_yaml()` is
called with, and `orchestrate._process_unit()` calls it with `workdir=<unit's own worktree>`, not
the top-level repo (cycle-0 and every dispatch after it -- review, scan, final-audit, sync-fix --
all run inside that worktree, `worktree.py` §3.11.1). `config_file.load_project()` and
`prompt_profile.resolve_prompt()` have the identical shape: both resolve their project-local layer
relative to whatever `workdir` they are handed, never automatically against the top-level repo.

A real incident (`target-repo`, plan 49) found this the hard way: an operator's global
`~/.reasona/` fallback (which happened to be visible identically from any worktree, since it lives
outside any repo) was retired in favor of project-local config. The very next resumed PR unit's
review dispatch ran inside a worktree with `.reasona/` gitignored and nothing to fall back to --
`.reasona/legacy-template.yaml` existed only in the top-level checkout's untracked working tree,
and a plain `git worktree add` (`ensure_unit_worktree()`'s own implementation, confirmed -- no
custom copy step existed) only ever checks out git-TRACKED content. `legacy run` FATALs with "no
adapter configured" the same way an entirely unbootstrapped repo does.

**Fixed**: `worktree.ensure_unit_worktree()` now copies `.reasona/legacy-template.yaml`,
`.reasona/reasona.yaml`, and `.reasona/prompts/` from the top-level `workdir` into the unit's own
worktree (`_sync_reasona_config()`) -- on first creation AND on every resumed reuse of an
already-existing worktree, so a config change at the top level (a new role added to the template,
say) reaches an in-flight unit's worktree too, the same "derived, not hand-maintained" treatment
§3.15 already gives `.legacy/legacy.yaml` itself. Silently skips any entry missing at the
source -- an operator who still relies on the global `~/.reasona/` layer alone has nothing
project-local to copy, and every one of `ensure_legacy_yaml()`/`config_file`/`prompt_profile`
already falls back to that same global path regardless of which worktree it runs in, so nothing
breaks for that configuration either.

**Follow-up correction, same day: copying the template alone was not enough.** The first cut of
`_sync_reasona_config()` copied `.reasona/legacy-template.yaml` into the worktree but stopped
there, on the assumption that `ensure_legacy_yaml()` -- which actually regenerates `.legacy/
legacy.yaml`, the file `legacy run` reads -- would get called from somewhere else. It does
not: that call only happens from `plan_compile.write_plan_yaml()`, at cycle-0 dispatch, and a unit
resuming past cycle-0 (`dev_already_dispatched()` already `True` -- true for review/scan/
final-audit on every call after the first) never reaches it again. Caught immediately on the SAME
`target-repo` PR units this section's fix was written for: their `.legacy/
legacy.yaml` had been deleted by hand after cycle-0 already completed, and nothing in the resume
path would have put it back. `_sync_reasona_config()` now also calls `ensure_legacy_yaml(path)`
itself, right after copying the template, so the derived file is regenerated every call too --
not only when cycle-0 happens to run again.

## 3.17 `.reasona/model_config.json` removed -- `cycles.jsonl` already covered its ground, better

Found while an operator (via a peer session working on `target-repo`) actually read this
file's contents and asked what plan/PR/cycle it corresponded to -- there was no way to tell.
`write_resolved_config()`'s own docstring claimed it "persists model + adapter + effort + source
for every role," but its one real call site (`plan_compile.write_plan_yaml()`) only ever passed
`{"dev": resolved_dev}` -- a single role, never the multi-role picture the docstring described.
Worse, `compile_to_legacy_plan()` runs once per cycle-0 dispatch and overwrote the file whole
each time, with no `plan_name`/`stage_name`/`cycle` tag anywhere in it -- a moment after any second
unit's cycle-0 ran, the file no longer reflected the first unit at all, and there was never a way
to tell which unit/cycle a given snapshot even belonged to. Grepped the entire package: nothing
ever reads it back either -- a pure write-only artifact.

`cycles_log.py`'s `cycles.jsonl` (§3.7.6) already does the job this file was trying to do, and does
it correctly: `record_dispatch()` appends one row per role dispatch (`dev`, `review`, `bugbot`,
whichever), each carrying `stage_name`/`stage`/`cycle`/`role`/`model`/`adapter`/`head_sha`/`gate` --
genuinely traceable to a plan/PR/cycle, and append-only so history survives instead of being
clobbered by the next compile. The CONDUCTOR-COLLAPSE guard this file was FOR (tracing which
config layer produced a given model choice) lives on `ResolvedModel.source` itself regardless of
whether anything persists it to disk -- removing the file loses no actual guard.

**Fixed**: `model_config.write_resolved_config()` deleted outright (not deprecated -- nothing called
it besides the one site being removed in the same change). `plan_compile.compile_to_legacy_plan()`
lost its `write_audit_trail`/`audit_trail_path` parameters and the write call between them; every
test that passed `write_audit_trail=False` to suppress the old default had that argument dropped
(the parameter no longer exists at all, not merely defaulted off).

## 3.18 `cycles.jsonl` and `.reasona/memory/` moved off unit-scoped paths -- they were being deleted

Found via a peer session relaying an operator's own observation on `target-repo`: reading
`cycles.jsonl` on the target repo's TOP LEVEL found it either missing or reflecting only the
in-flight unit, never a growing cross-PR history -- exactly backwards from what §3.7.6/`memory.py`'s
own design promises ("patterns that have recurred across DISTINCT PR units").

**Root cause.** `orchestrate._process_unit()` calls `pr_cycle.run_pr_cycle(workdir=unit_workdir,
...)` -- the unit's OWN git worktree, correct for everything that has to run against that unit's
actual code (role dispatch, `resolve_prompt()`, `config_file.load_project()`). But `run_pr_cycle()`
also used that SAME `workdir` for `cycles_log.record_dispatch()`/`record_decision()` and
`memory.select()`/`memory.regenerate()` -- so `cycles.jsonl` and `.reasona/memory/*.md` were written
INSIDE the unit's own worktree. `worktree.remove_unit_worktree()` (§3.11.1) deletes that worktree
outright, with `git worktree remove --force`, the moment a unit ships (`orchestrate.py`'s `MERGED`
branch) -- no export step existed anywhere in that path. The exact case the design cares about most
(learning from a SUCCESSFUL unit) was the one silently destroyed every time; a failed/blocked unit's
worktree is deliberately left in place (its own docstring: "the evidence of what happened"), so
those units' records happened to survive by accident, inverting the design's own intent. The same
bug reached `ship_gate.evaluate()`'s `record_acceptance()`/`record_ship()` (both called with the
unit's own `workdir` from `final_phase.py`'s tail) and `pr_cycle.py`'s own `ledger.load_progress()`/
`save_progress()` mid-cycle checkpoint -- a THIRD, independent `ledger.json` living inside the
worktree, disagreeing with the one `orchestrate.py` itself writes at the top level (§3.11.3).

**Fixed.** Every function in this chain (`cycles_log.record_dispatch/record_decision/
record_acceptance/record_ship`, `pr_cycle.run_pr_cycle`, `ship_gate.evaluate`,
`final_phase.run_final_audit/run_ship_cycle/run_final_phase/run_final_stage`) now takes a SECOND,
independent path parameter -- `log_workdir` on the `cycles_log` functions themselves, `repo_workdir`
on everything upstream of them -- defaulting to the existing `workdir` when not given (so every
caller that does not care about the distinction, mostly the existing test suite, keeps working
unchanged), but `orchestrate._process_unit()` now passes the TOP-LEVEL `workdir` explicitly at
every one of these call sites. `pr_cycle.py`'s own `ledger.load_progress()`/`save_progress()` calls
were switched to the same top-level anchor too, so a unit's mid-cycle checkpoint and its
dev-dispatched/terminal-status flags (`orchestrate.py`'s own direct ledger calls) are finally the
SAME `ledger.json`, not two files that happened to share a relative path.

**Renamed at the same time: `.reasona/dev/` -> `.reasona/log/dev/`, `.reasona/cycles.jsonl` ->
`.reasona/log/cycles.jsonl`, `.reasona/memory/` -> `.reasona/log/memory/`** (reasona-plan's own
`.reasona/plan/` -> `.reasona/log/plan/` the same way, see that project's own `docs/ARCHITECTURE.md`).
`.reasona/log/` is now the single, named boundary for "everything that must be anchored to the
top-level repo and must NEVER be copied into a unit's worktree" -- `worktree._sync_reasona_config()`
(§3.16) already only ever copied `legacy-template.yaml`/`reasona.yaml`/`prompts/` (an allowlist,
never this directory), so the rename does not change what gets copied; it makes the boundary a name
a reader can recognize on sight instead of a fact they have to already know.

**Concurrency under `--job>1` (§3.14.3's own docstring corrected alongside this).** `cycles.jsonl`
is now a genuinely shared file across concurrently-dispatched units' threads, not a per-worktree one
-- still safe without a lock, because `record_*()` writes each row as one `f.write()` call in
append mode, and POSIX guarantees that is atomic for a normal-sized line. `memory.regenerate()`
racing across threads is an accepted, self-correcting staleness (a full recomputation, not a merge)
-- see `orchestrate._run_units_concurrently()`'s own docstring for the full argument.

## 3.19 Three gaps found running the real project-e plan 49 PR1 pilot: static PR/issue bodies, no poc-scope check, and a lost compliance FAIL verdict

Found and reported by a peer session that ran `reasona` against a real target repo
(`target-repo`, plan 49 PR1, a PR) rather than the test suite's injected fakes —
independently re-verified against the actual repo/PR state before any fix here.

**1. `gh_pr.build_pr_body()`/`create_issue()` dumped the plan's own prose verbatim, unconditionally.**
`unit.section.strip()` (the plan's `## PR <N>:` text, written BEFORE development) went straight into
`## Changes`, and "Why"/"Test" were fixed boilerplate — regardless of whether the unit's actual diff
matched that original intent. dev-ralf's own worker used an agent to write this summary from the real
diff/commits at PR-creation time; the static-template replacement never restored that. Fixed by
`gh_pr.generate_pr_summary()` — dispatches the existing `"backend"` the former framework role (never a new role
name: that would require every target repo's `legacy-template.yaml`, including a consumer's own
hand-authored union template, to add an entry before task creation would even succeed) with a prompt
asking it to read `git log`/`git diff` against base and write `CHANGES:`/`WHY:`/`TEST:` sections
describing what actually happened. `_parse_pr_summary()` splits on those labels (any order, tolerant
of prose around them); `build_pr_body()` takes the parsed result as an optional `summary` argument and
falls back to the old deterministic dump on any dispatch/parse failure — a flaky or exhausted model
never blocks PR creation. `run_gh_pr()` generates the summary once (after the duplicate check, before
issue creation) and reuses it for both the issue body and the PR body, since both are created in the
same call, after review/scan/dev cycles already produced the real diff this describes.

**2. Internal `bugbot`/`compliance` had no check that the diff stays inside the unit's own manifest
`files:` list.** A real MUST_FIX fix (the OCR reviewer asked for an error-type change) touched
`crates/target-plan/src/error.rs` — a file PR 1's manifest never declared, and PR 8's manifest DOES
declare (`files:` is the only thing that keeps concurrent units from editing the same file). Neither
internal review nor scan flagged it; project-e's own separate GitHub Actions bot (`/target-review`, an external
CI check, not this pipeline) caught it after the PR was already open. Fixed two ways: (a)
`pr_cycle._pr_unit_context_block()` now takes a `files` argument and prints
`[Manifest files for this PR unit]` explicitly and separately from `section`'s prose — the manifest
entry lives in the plan's YAML frontmatter, not necessarily repeated in the prose body a role reads,
so a role re-deriving scope from prose alone can miss it exactly like this incident did; (b)
`.reasona/prompts/rust-dev/compliance.md` gained a `poc-scope` check item instructing the role to
cross-check every diff file against that list and report anything outside it as MUST_FIX [CRITICAL].

**3. `gh_review_watch.parse_compliance_review()` picked the literal LATEST marker-matching comment,
which could be a re-review placeholder with no verdict of its own — silently discarding a real,
still-unaddressed FAIL.** project-e's `review.yaml` workflow posts a `## project-e PR Compliance Review -- round N
in progress` comment (matches `COMPLIANCE_MARKER_RE`) before that round's own result exists. Sorting
matched comments by `createdAt` and taking the last one meant: the instant a new round starts, the
prior round's real verdict — e.g. `VERDICT: FAIL`, exactly what happened on a PR (round 1 posted
`FAIL` at 02:08:01Z; round 2's placeholder posted at 02:45:25Z with no verdict) — became
`state: "missing"` in this function's output for as long as the new round takes, or forever if it
stalls (the workflow's own 8-round cap, a rate limit, an infra failure). `classify()`'s `"missing" ->
"continue"` branch meant this was not silently treated as PASS, but it did mean a live FAIL could sit
unseen indefinitely rather than driving the actionable fix loop `gh_review.run_gh_review()` exists to
run. Fixed by walking matched comments newest-first and taking the first one that actually parses a
verdict, skipping placeholders — `parse_compliance_review()` now returns an added `round_in_progress`
key (True when a marker-matching comment newer than the resolved verdict exists but hasn't posted its
own verdict yet) so a caller can distinguish "no compliance signal has ever posted" from "a re-review
is already running; the verdict below is still the most current one" — `classify()` itself is
unchanged (it only reads `state`), so the immediate fix is minimal; `round_in_progress` is there for a
future caller that wants to avoid double-dispatching a fix while a round it triggered is still running.

## 3.20 `recheck_route()`'s empty-set-is-a-subset gap — a dev-fix commit that never landed still routed BOUNDED

Found and reported by a peer session running the real project-e plan 49 PR2 pilot, independently
re-verified against the actual repo/PR state on this same machine before fixing (`git fsck
--unreachable`, `git branch --all --contains`, the reflog — the fix commit really was dangling,
with no ref reaching it, its parent the unit branch's HEAD from before the dev-fix dispatch).

`cycle_gate.recheck_route(repo, pre_fix_head, finding_files)` decides BOUNDED (confirm a narrow
fix landed, cheap re-check) vs FULL (something changed outside the finding set, full re-review)
from `fix_files <= finding_files` — `fix_files` being `git diff --name-only pre_fix_head..HEAD`.
The empty set is trivially a subset of any set, so when the diff came back completely empty —
because the dev-fix dispatch's own agent committed inside its the former framework-managed SUB-worktree, but
the former framework's own "spawn, execute, merge" sequence (`legacy_dispatch.run_plan_file()`'s own
docstring) never merged that commit back onto the unit branch this diff runs against — the
function still said BOUNDED, exactly as if a real, correctly-scoped fix had landed. The next
dispatch was a bounded recheck confirming a fix that was never actually applied: the reviewer
would re-find the same MUST_FIX on genuinely unchanged code, misreadable as a recurrence (an
agent that keeps failing to fix the same thing) rather than what it actually was (an infra
failure with literally nothing to route on, narrow or broad). Fixed by requiring `fix_files` to
be non-empty before BOUNDED is even considered — `_safe_recheck_route()` already returns FULL for
an empty `finding_files`; this closes the exact same class of gap for an empty `fix_files`.

**A second, independently-found gap in the same incident, one layer up.** `pr_cycle.run_role()`
only ever inspected `legacy run`'s own exit code (`DispatchResult.returncode`) when the
dispatched role's output file was MISSING — when the file existed (as it did here: the agent's
own turn genuinely wrote `STATUS: DONE, COMMIT: <sha>`), a non-zero exit from the SAME `legacy
run` invocation (plausibly its own merge-back step failing, a step that runs AFTER the agent's
turn per the "spawn, execute, merge" sequence) was silently discarded — the exact failure this
incident hit left no trace anywhere reasona logs. Fixed by threading `dispatch.returncode`
into `RoleRunResult.error_detail` whenever it is non-zero, regardless of whether the output file
exists — diagnostic only, never reclassifying `role_status` or discarding the parsed
`review_result`, since a merge-back failure does not necessarily mean the agent's own output text
is untrustworthy.

**Not (yet) fixed here: why the former framework's own merge-back step didn't run.** That sequence is
entirely internal to the `legacy run` subprocess reasona shells out to (`DispatchResult`'s
own docstring: "The role's actual output is the artifact file, never this") — outside this
repo's code, and the peer session's own local reproduction evidence (the dangling commit, the
agent's raw output, the now-empty `.sdd/worktrees/` since the former framework's own cleanup already ran)
was the basis for confirming the SYMPTOM here, not for diagnosing the former framework's own internal cause.

## 3.21 The §3.20 incident's actual root cause -- the former framework's own janitor attributed zero work to the task and skipped the merge entirely

§3.20 fixed `recheck_route()`'s symptom (an empty diff misrouted as BOUNDED) without explaining WHY
`pre_fix_head..HEAD` came back empty in the first place. Traced to ground in the installed the former framework
3.16.0 source (`core/quality/janitor.py`, `core/tasks/task_lifecycle.py`, `core/agents/
spawner_merge.py`) against the real project-e repo's on-disk evidence (`.sdd/metrics/merge_result_*.jsonl`,
`.sdd/runtime` -- no such directory in this version, `.sdd/runs/*/journal.jsonl`, the dangling commit
`d2c0669` itself), not guessed.

**The mechanism.** `task_lifecycle._evaluate_approval_gate()` returns `skip_merge=True` the instant
`janitor_passed` is `False`, before ever consulting an approval-gate config (project-e's `legacy.yaml`
has none). `skip_merge=True` means `spawner_merge._do_merge()` is never even called -- confirmed by
the TOTAL ABSENCE of any entry for this session in both `.sdd/metrics/merge_result_2026-08-22.jsonl`
(written unconditionally whenever a merge is actually attempted) and `.sdd/runtime/refused_merges.jsonl`
(written by the three NAMED refusal gates -- protected-branch, blast-radius, signed-file-scope; none
of those fired here). The merge was not refused, it was never attempted.

`janitor_passed` came from the former framework's own "empty-diff guard" (`run_janitor()`,
`_attribute_task_work()`), which tries to attribute the task's work to real changed files two ways:

1. `git log --grep=<task_id>` (`--fixed-strings`) -- ANY commit whose message contains the former framework's
   own task id, regardless of which files it touched.
2. Fallback: `git diff HEAD~1 -- <owned_files>` -- but ONLY if the task declared `owned_files`
   (the former framework's `Task.owned_files`, populated from a plan.yaml step's `files:` field). With no
   `owned_files` at all, this fallback attributes nothing, by design (an unscoped last-commit diff
   would misattribute a DIFFERENT task's landing commit to this one).

`reasona.legacy_dispatch.write_role_plan()` set neither: no `completion_signals` (deliberate,
its own docstring already explained why -- the driver checks the output artifact file itself) and no
`files:` (never populated at all, until this fix). Attribution 1 failed because reasona's dev-fix
commits use plain Conventional-Commits messages, this project's own convention, with no the former framework task
id anywhere in them (confirmed: `git log -1 --format=%B d2c0669 | grep -c 8ef8580cabf1` -> `0`).
Attribution 2 failed because `owned_files` was empty. With zero attributed files and zero
`completion_signals` to fall back on as "nontrivial passing evidence" either
(`_has_nontrivial_passing_signal()`), the guard could not downgrade to a warning -- it hard-rejected:
`janitor REJECT (empty diff)`, `janitor_passed = False`.

The agent's own commit was completely real (`STATUS: DONE`, `COMMIT: d2c0669` in its raw output,
verified test/clippy runs) -- the former framework's janitor was not wrong to demand SOME evidence before
merging an agent's worktree onto the unit branch; reasona simply never gave it any evidence in a
form the janitor's attribution logic recognizes. And separately, `spawner_merge.
merge_and_cleanup_worktree()`'s own cleanup step runs unconditionally once `skip_merge=True` short-
circuits the merge (`_do_cleanup()`, not gated on `merge_result.success` at all unless the caller sets
`defer_cleanup=True`, which the plain single-role dispatch path does not) -- so the agent's own
worktree AND its branch were deleted regardless, and the one commit that held the real fix became a
dangling, unreachable git object with no ref anywhere pointing at it. A legitimately-held "don't merge
yet" verdict and a permanently-destroyed one are not the same outcome, and the former framework's own cleanup
step does not distinguish them here.

**Two closing fixes, deliberately complementary, neither alone sufficient.**

1. **`write_role_plan(files=...)`** -- threaded from `run_pr_cycle(files=...)` (the unit's own
   manifest `files:` list, already available) through `run_role()`/`_run_dev_fix()` down to the
   plan.yaml step's `files:` field, landing on `Task.owned_files`. Closes attribution path 2 for any
   fix that stays within the unit's declared manifest -- the common case, and (very likely) what this
   specific incident's rayon-comment fix actually was.

   **Does not close the gap alone.** Attribution path 2 is ITSELF scoped to `owned_files` (`git diff
   -- owned_files`); an agent that edits a file OUTSIDE the unit's declared manifest -- exactly the
   poc-scope violation §3.19 already found and closed with a compliance-role check -- defeats this
   fallback the identical way the original incident happened, no matter how accurately `owned_files`
   was populated. `files` is threaded into `_run_dev_fix()`'s two `pr_cycle.py` call sites (review-fix,
   scan-fix -- where the incident actually happened) and `final_phase._run_conflict_fix()` (using the
   sync conflict's own `conflicted_files`, a strictly more precise list than the whole manifest for
   that dispatch). NOT threaded into `final_phase.py`'s other three dev-fix call sites
   (the sync CI fix, `run_final_audit`'s fix, `_run_ship_fix`) -- doing so would need `unit.files`
   plumbed through several more layers (`run_final_phase` -> `run_final_stage` -> `orchestrate.py`)
   for a benefit fix 2 below already provides those call sites regardless of `files`.

2. **`SINGLE_STEP_TASK_ID` commit-trailer stamp** (`legacy_dispatch.py`) -- every plan.yaml this
   project writes has exactly one stage and one step, and the former framework's task id is a plain 0-based
   `f"plan-{stage_index}-{step_index}"` (`core/planning/plan_loader.py`, verified against the
   installed 3.16.0 source) -- so it is ALWAYS the literal string `"plan-0-0"`, knowable before the
   run even starts, with no round trip to the former framework needed. `pr_cycle._build_role_description()` (the
   shared instruction wrapper every `run_role()` dispatch already goes through) now tells the agent:
   if this task involves a commit, add a `the former framework-Task: plan-0-0` trailer line to the commit
   message. This closes attribution path 1 -- the PRIMARY path, matched before path 2 is ever
   consulted -- and it works regardless of which files the agent actually touched, in or out of the
   declared manifest. This is the fix that actually closes the gap fix 1 cannot; fix 1 remains valuable
   because it does not depend on the agent correctly following a prompt instruction every time.

Neither fix can be verified end-to-end without a real `legacy run` against a real agent (out of
scope for this build's own test suite, same standing caveat as every other the former framework-integration
behavior this project has -- see README's "Status" section); both are unit-tested at the boundary
this project's own code controls: `write_role_plan()` emits the `files:` step field correctly, and
`_build_role_description()` emits the trailer instruction with the correct, hardcoded task id.

## 3.22 Timeout/cycle-cap parity survey against dev-ralf, and two closed gaps

Triggered by a real question during the project-e plan 49 PR2 live run: whether `gh_review.py`'s
900-second timeout (§3.20/§3.21's incident) matched dev-ralf's own design or was a reasona
port artifact. Surveyed every cycle-count cap and wall-clock timeout across both projects'
source (`reasona/cycle_gate.py`, `gh_review.py`, `legacy_dispatch.py`, `ci_gate.py` vs
dev-ralf's `worker.md`, `reference/dispatch.md`, `tools/budget.py`, `tools/cycle_gate.py`).

**Cycle-count caps -- confirmed identical.** `MAX_REVIEW_CYCLES`/`MAX_SCAN_CYCLES` (8/8),
`MAX_FINAL_CYCLES`/`MAX_SYNC_CYCLES`/`MAX_SHIP_CYCLES` (3/3/3), the shared total pool
`MAX_TOTAL_FIX_CYCLES`/`TOTAL_FIX_BUDGET` (16), `MAX_FINAL_PHASE_ROUNDS` (3),
`MAX_INCONCLUSIVE_ATTEMPTS` (3), `GH_REVIEW_MAX_CYCLE`/`--max-cycle` (3) -- all match
dev-ralf's `tools/budget.py`/`tools/cycle_gate.py` numbers exactly; reasona ported them
faithfully. `MAX_SUBSTANTIVE_RESYNC_ROUNDS = 2` (`orchestrate.py`) has no numbered dev-ralf
counterpart -- worker.md's own substantive-conflict re-entry (§228, §277: "re-enter the review
loop ... on PASS ... loop back to retry the merge") never states how many times that whole-unit
re-review may repeat; this project added an explicit bound where dev-ralf left the question
open.

**gh-review's 900s wall-clock budget -- confirmed identical, and confirmed to be the real
mechanism behind §3.20/§3.21's incident.** `gh-review/SKILL.md` §3.4: "Track cumulative
wall-clock across watcher calls + fix work; cap at `$max_wait`" -- ONE budget for the whole
watch-then-fix loop, not reset per CI round. `worker.md:22` calls `/gh-review` exactly once
per PR (`--max-wait 900 --max-cycle 3`), and `worker.md:240`: "Result is authoritative (no
second outer fix-loop)" -- a timeout there is terminal for that PR, no automatic re-invocation.
reasona's `gh_review.DEFAULT_MAX_WAIT_SECONDS = 900`/`POLL_INTERVAL_SECONDS = 30` match
byte-for-byte. project-e PR2's real timeout traced to exact minute: PR opened 16:25:40 KST, compliance
FAIL detected ~16:29:40, the auto-fix agent turn ran 16:29-16:35:45, the re-verification CI round
ran 16:36:47-16:42:42 -- ~17 minutes total against the shared 900s (15 min) budget. Not a
reasona bug and not a port divergence; dev-ralf's own design is tight the same way whenever
even one real fix-and-reverify cycle is needed inside gh-review.

**Two real divergences found and closed by this survey:**

1. **Per-role dispatch timeout was NOT split, unlike dev-ralf.** `dispatch.md`: "Timeouts: dev
   3600s (60 min, also applies to an escalated dev dispatch...); all other roles (review/
   recheck/bugbot/compliance/final_audit) 900s (15 min)". reasona's `run_role()` passed a
   single flat `timeout=3600` to `run_plan_file()` for every role, review/compliance/bugbot
   included -- a hung or slow review-shaped dispatch could run up to four times longer than
   dev-ralf ever allowed before this fix. Closed by `legacy_dispatch.role_dispatch_timeout(role)`
   (`DEV_SHAPED_ROLES = {"backend"}` -> 3600s, everything else -> 900s -- reasona's dev/fix
   dispatches, including `gh_pr.generate_pr_summary()`'s PR-body summary and `gh_review.py`'s own
   auto-fix, all go out under the the former framework role string `"backend"`), threaded into `run_role()`'s
   `run_plan_file()` call.

2. **CI fast/full gate timeouts had no dev-ralf-numbered equivalent at all -- and, once a shared
   number was agreed, both projects' defaults changed together.** dev-ralf's `$CI_FAST`/full
   `make ci` are plain Bash tool calls under worker.md's own GENERAL long-command guidance
   ("legitimately long commands... -> explicit longer per-call Bash timeout (default 120s, max
   600s)"), not a dedicated CI-gate constant -- `ci_gate.py`'s `DEFAULT_FAST_TIMEOUT`/
   `DEFAULT_FULL_TIMEOUT` are reasona's own invention (B-5, this project's module docstring),
   previously 600s/1800s with no cross-project number to match against. Agreed and set to
   **300s (fast) / 1200s (full)** on both sides of this survey -- `ci_gate.py`'s two constants
   updated to match; dev-ralf's own general-Bash-timeout prose is a separate, wider-scoped
   convention this project's own code does not own or edit.

## 3.23 A substantive-resync retry used to hand out a fresh 16-cycle budget instead of draining one

Found during a follow-up question to §3.22's timeout-parity survey: does `MAX_SUBSTANTIVE_RESYNC_ROUNDS`
(§3.20-era orchestrate.py: bounds how many times a unit's WHOLE final stage -- sync, gh-pr, gh-review,
final phase, squash-merge attempt -- restarts from a fresh review/scan pass when sync resolves a
SUBSTANTIVE merge conflict) count purely-local rounds, or does it include re-running gh-review (the
GitHub Actions compliance/bugbot watch-and-fix loop) each time?

**It includes gh-review, in full, every retry.** `_needs_review()` has two call sites in
`final_phase.py`: one BEFORE `gh-pr`/`gh-review` ever run (the pre-ship sync), and one INSIDE the
final-phase round loop -- AFTER `gh-pr`/`gh-review` already ran (`pr_url=url` is passed at that call
site, proof a PR already exists). A retry re-enters `final_stage_fn` from its own top regardless of
which site triggered it: sync again -> gh-pr again (idempotent, reuses the existing PR) -> **gh-review
again, from a fresh 900s wall-clock budget, with its own up-to-`GH_REVIEW_MAX_CYCLE=3` compliance/bugbot
auto-fix cycles** -> final phase again. So a unit that hits this path twice (the old cap) could spend
up to `3 x 2 = 6` compliance/bugbot fix cycles across its lifetime through gh-review alone -- not
counting each round's own fresh review/scan fix cycles.

**Checked against dev-ralf, and found a real, unintended divergence.** dev-ralf's own `worker.md`
states its `BUDGET_STATE` file (`tools/budget.py`'s single JSON state, one per PR) "is never reset
mid-PR" -- `sync_cycles`/`ship_cycles`/`final_phase_rounds` are explicitly "cumulative, never reset
per round." `gh_review_cap() = min(GH_REVIEW_MAX_CYCLE, MAX_TOTAL_FIX_CYCLES - total_used)`
(`cycle_gate.py`) means dev-ralf's own design makes a repeated `3 x N` blowout structurally
impossible: the SAME 16-cycle pool, never refilled, is what every stage (including gh-review) draws
down for the unit's entire life. reasona's own `orchestrate.py` broke this by accident: the
resync path called `ledger.clear_progress()` -- a generic "wipe the whole checkpoint" utility whose
ONLY other real use is a genuinely terminal unit -- to force review/scan to restart on the resolved
diff. That checkpoint dict happens to ALSO carry the unit's `FixBudget`, so wiping it for "force a
fresh review" had the side effect of "also refill the fix-cycle pool to 16" -- something dev-ralf's
design never permits, and something reasona never intended (there is no comment or test anywhere
arguing FOR a per-resync-round budget refill; it was purely a side effect of reusing the wrong
primitive).

**Two changes, matching dev-ralf's actual design exactly (its own numbers, not new ones):**

1. **The budget now carries across every substantive-resync retry.** `pr_cycle.run_pr_cycle()` gained
   a `carried_budget: FixBudget | None` parameter, used only when there is no ledger checkpoint to
   resume from (a genuinely fresh review/scan pass): `budget = ... if progress else (carried_budget or
   FixBudget())`. `orchestrate.py`'s resync path now calls `_dispatch_cycle(carried_budget=cycle.budget)`
   -- the just-finished cycle's own budget, already reflecting everything spent so far this
   invocation -- instead of letting the cleared checkpoint silently produce a fresh `FixBudget()`.
   `recurrence`/`review_convergence`/`scan_convergence`/the phase/cycle bookkeeping are NOT carried
   forward -- that state describes the OLD (pre-conflict-resolution) diff, and carrying it into a
   review of a genuinely different diff would misattribute findings across two different code states;
   only `budget` (a pure resource-spend counter, not diff-specific) is dev-ralf's own explicit
   "never reset" invariant.

   **What that invariant does NOT cover: re-running the command.** Every sentence above is about one
   invocation — "never reset **mid-PR**", "cumulative, never reset **per round**". Re-running is
   neither. It is a person deciding to try again, and `ledger.reset_allowances()` now gives every unit
   its allowances back at the top of each run for that reason. Measured on target-repo plan
   `56`: PR-5 failed with review 5 of 8 spent and PR-7 blocked with final 6 of 6, so a re-run handed the
   first three cycles and the second none at all — the operator's only recourse was to raise a cap or
   delete the ledger by hand, neither of which is what re-running means. Treating a spent budget as
   "this unit has had its chance, forever" also makes the machine's tally outrank the judgment of the
   person who knows the plan was wrong and has since fixed it.

   It resets exactly what a substantive resync already resets — `recurrence`, both convergence windows,
   the inconclusive counters — **plus** `budget`, which a resync deliberately carries. That one
   difference is the whole line between mid-run and a new run. It keeps the phase, the cycle counts,
   the route, the findings awaiting confirmation, and the facts later checks compare against
   (`manifest_fingerprint`, `final_audit_clean_sha`, `final_audit_fixes`), so a resumed unit still picks up where it was
   rather than re-reviewing from cycle 1 — the gap §3.24 closed.

   The earlier reading was the opposite, and `_persist_budget()` exists because of it: a
   final-stage spend that never reached the ledger made `MAX_FINAL_CYCLES` per-invocation *by accident*
   (01-4-review-ship-hardening / project-e `51-identity-attribute-model-plan`, 2026-08-27). The accident is
   now the rule, on purpose — but only for the budget, and only across invocations. That function still
   earns its place: the ledger's record of what a run spent has to be true for a reader, the dashboard
   and a later query, whatever the next run is allowed to do.

2. **`MAX_SUBSTANTIVE_RESYNC_ROUNDS` is gone -- retries are unconditional now, matching dev-ralf
   exactly.** dev-ralf's `worker.md` §228/§277 never state a numbered bound on how many times a
   substantive conflict may force a re-review; the design's actual backstop against a target repo
   whose base keeps moving faster than this pipeline can settle is the shared budget itself running
   dry. With fix (1) in place, that backstop is real here too: `run_sync_cycle()` refuses a further
   conflict-resolution dispatch once `can_spend("sync")` is `False` (`MAX_SYNC_CYCLES=3`, now a true
   per-invocation cap, not per-round) and returns `blocked`, never another `needs_review` -- so
   orchestrate.py's own retry loop naturally exits without needing a round counter of its own. The
   now-dead "resync bound exhausted" fallback branch in `orchestrate.py` (unreachable once retries are
   unconditional -- `tail.status == NEEDS_REVIEW` is always retried, never falls through to it) was
   removed along with it.

## 3.24 A `blocked` resume redid a full review from scratch -- dev-ralf's own resume state never does that

Found live, watching the real project-e plan 49 PR2 pilot resume after a gh-review wall-clock timeout
(§3.20-§3.23): review/scan/gh-pr/CI had all already passed -- the unit was `blocked` purely on
gh-review's own 900s budget (§3.22) -- yet resuming the exact same command redid review from
cycle 1. Traced to two independent gaps, both closed here; checked against dev-ralf's own design
for each before writing a fix, not guessed.

**Gap 1: `ledger.mark_unit_terminal()` cleared `progress` for EVERY status, not just the one that
is actually final.** `run_plan()`'s own resume-skip check is `unit_status(...) == "shipped"` --
the ONLY status that causes a unit to be skipped outright on the next resume. `"blocked"` and
`"failed"` are NOT skipped; both get fully reprocessed. Clearing `progress` (review/scan cycle
counts, route, budget, recurrence -- everything `pr_cycle.run_pr_cycle()` needs to resume mid-flight)
for a status that WILL be revisited discards real, already-paid-for work for no reason.
Ironically, a raw `kill -9` mid-run resumes correctly (no terminal write ever happens, the last
`_snapshot()` checkpoint survives untouched) -- it was specifically the unit's OWN clean
"I'm done, for now" conclusion that threw the checkpoint away. Checked against dev-ralf: its own
`BUDGET_STATE`/`state.json` files are explicitly "never reset mid-PR" (§3.23) -- the same
invariant this closes. Fixed: `mark_unit_terminal()` now only clears `progress` when
`status == "shipped"`; `"blocked"`/`"failed"` preserve it, so a resumed `run_pr_cycle()` picks up
review/scan from wherever it actually left off instead of cycle 1.

**Gap 2: no equivalent of dev-ralf's own RESUME-MERGE MODE.** dev-ralf's `worker.md` states it in
one line: *"this PR already passed all pre-ship gates -- that's why an open PR exists. SKIP
develop/review/scan/gh-pr entirely; START at /gh-review."* reasona's `orchestrate.py` had no
equivalent shortcut at all -- ANY non-`"shipped"` resume, including a unit whose PR was already
successfully opened (`gh_pr.run_gh_pr()` already succeeded; `ledger.known_pr_url()` is non-`None`)
and only failed to merge because of something entirely downstream (gh-review's wall clock, an
unrelated infra hiccup), still ran a full fresh `_dispatch_cycle()` -- review AND scan from
scratch -- on a diff that had not changed at all since it already passed. Fixed:
`_process_unit()` now checks `ledger.known_pr_url()` before dispatching (`resume and ship` only --
matches dev-ralf's own trigger, an already-open PR is the ENTIRE signal); when present, it
synthesizes a `CycleResult(verdict="PASS", ...)` in place of `_dispatch_cycle()` and proceeds
straight to `final_stage_fn` (gh-pr re-verify -> gh-review -> final phase -> merge attempt) --
exactly dev-ralf's own "SKIP ... START at /gh-review." This is safe even if the diff's context DID
change since the PR opened (main moved): `final_stage_fn`'s own pre-ship sync independently
re-verifies mergeability every time regardless of how it was entered, and still routes a genuinely
substantive conflict through the normal re-review path (§3.23) -- resume-merge only skips the
REDUNDANT full pass when nothing downstream will find anything new to say.

Both fixes are orthogonal and compose: gap 1 helps a `blocked` unit that never got as far as
opening a PR (still redoes review/scan, but at least resumes mid-cycle instead of from scratch);
gap 2 skips review/scan entirely once a PR genuinely already exists, regardless of which prior
attempt's `progress` gap-1 did or didn't preserve.

## 3.25 PR title and the squash-merge commit title are LLM-generated too, matching the body

§3.19 made the PR/issue BODY describe the unit's actual diff instead of a static plan-section
dump. Asked directly after noticing an awkward commit message: title generation was still fully
split -- the PR body was LLM-generated, but the PR title, the issue title, AND the final
squash-merge commit title that actually lands on the default branch were all still
`build_pr_title()`'s deterministic construction from the plan's own `## PR <N>: <title>` heading
and `type:` line, unrelated to what the diff ended up being (the same class of staleness §3.19
closed for the body).

**One extra labeled section, not a second dispatch.** `generate_pr_summary()`'s existing prompt
(one `"backend"` dispatch per unit, already reused for the issue+PR body) now also asks for a
`TITLE:` line -- a Conventional Commits `type: subject` reflecting what the diff actually did,
type constrained to this project's own known set (`_CC_TYPES`). `_parse_pr_summary()` treats it as
OPTIONAL: `changes`/`why`/`test` still gate whether the summary is usable at all (unchanged from
§3.19), so a missing or malformed `TITLE:` line degrades gracefully to the deterministic title
rather than discarding an otherwise-good body summary.

**The LLM title still goes through the SAME structural safety net every other title source in
this module already does.** `gh_pr._title_from_summary()` splits `TITLE:`'s `type: subject` and
re-sanitizes it through `build_pr_title()` itself (strip a stray `#N` prefix, a trailing period,
fall back to `feat` for an unrecognized type) -- no separate sanitization logic to drift from the
deterministic path's. `run_gh_pr()`'s existing `validate_pr_meta()`/`repair_pr()` P1-P3 checks
still re-verify the FINAL title independently after the fact, same as always -- an LLM producing a
malformed title is caught exactly like a human-authored plan heading producing one always was.
The duplicate-PR search (`find_duplicate_pr()`) still runs on the deterministic title, BEFORE the
summary dispatch -- an early-exit duplicate never pays for an LLM call that would have been
thrown away.

**The squash-merge title is not a third independent source -- it reuses the SAME title the PR
itself carries.** `GhPrResult` gained a `title` field (the actual title used, LLM or fallback);
`final_phase.py`'s `run_ship_and_merge_tail()` splits `gh_pr_result.title` back into type+subject
(`build_squash_message()`'s own `title` parameter is actually just the subject half --
`squash.build()` re-prepends the type itself) instead of the plan's own `unit_type`/`pr_title`
pair it used before. This closes a gap that existed independent of whether the PR title was
LLM-generated or not: the squash commit landing on the default branch could ALREADY diverge from
the PR's own title in either case, since they were built from two separate deterministic sources
that happened to usually agree -- reusing one value for both makes them provably the same PR ID.

**Follow-up found while checking three already-shipped commits against this fix.** The title
reuse above closed only half the gap: `build_squash_message()` was (and, in the version above,
still was) always called with no `body_lines` at all. `squash.build()` then returns an empty
body, `squash_merge()`'s `if msg.body:` guard omits `--body` from the `gh pr merge --squash`
call entirely, and `gh pr merge` falls back to ITS OWN default squash body -- every squashed
commit's subject line concatenated verbatim, dev-fix/bugbot-review noise included. This is what
three real project-e commits (checked directly against this section) actually looked like on the
default branch, independent of whether their titles were LLM-generated. `GhPrResult` gained a
`body_lines` field (`summary["changes"].splitlines()` when a summary was generated, `None`
otherwise -- same "no summary, no invented content" fallback the title path already uses), and
`run_ship_and_merge_tail()` now passes `gh_pr_result.body_lines` into `build_squash_message()`.
The squash commit body is now the same LLM-written `CHANGES` section the PR body itself carries,
run through `squash.build()`'s own trailer-stripping/line-wrap exactly like any other body_lines
caller.

## 3.26 The compliance/bugbot reply comment's bullets are LLM-written too

§3.25 closed the title/body/squash-body gaps for issues, PRs, and the squash-merge commit. One
LLM-authorship gap remained: `gh_review.py`'s `_post_reply()` (the comment `/gh-review` posts back
to a compliance-FAIL or bugbot-FOUND comment thread after pushing a fix, `gh-review/SKILL.md`
§3.3.2/§3.3.3's own template) posted a bare `"Re: [<label>](<url>) -- fixed in <sha>"` line with no
description of what the fix actually did -- the module's own docstring used to say so explicitly
("Reply bullets are not fabricated from a summary this deterministic layer does not actually
have").

**No second dispatch -- the same fixing agent writes its own reply bullets.** The combined fix
prompt (`_ci_fix_prompt`/`_compliance_fix_prompt`/`_bugbot_fix_prompt`, joined once per cycle, see
the module's own "one push per cycle" rule) now carries `_FIXED_BULLETS_INSTRUCTION`: end the
output with one `FIXED: <what changed and why>` line per distinct fix. `_parse_fixed_bullets()`
lifts these straight out of the SAME raw-output file `pr_cycle`'s file-handoff convention already
writes (`_build_role_description()`) -- no new role, no new dispatch, matching §3.19/§3.25's own
"reuse the existing dispatch" pattern. `_post_reply()` folds them into the comment body as a
bulleted list; no `FIXED:` line survives parsing (a flaky/truncated dispatch), it falls back to the
original bare "fixed in `<sha>`" line, same as before this existed. Both the compliance and bugbot
replies in the same cycle share the same bullet list -- this pipeline dispatches one fix covering
every actionable signal in a cycle, not one per bot, so there is only one set of bullets to draw
from.

## 3.27 A role dispatch died on an OpenRouter key this project has never used -- the former framework's own auto-decompose, silently on

Live incident, project-e plan 49 PR2: a "reviewer" role dispatch failed outright, `legacy run exit=1
stderr="preflight: internal_llm_provider is set to 'openrouter_free' but neither
OPENROUTER_API_KEY_FREE nor OPENROUTER_API_KEY_PAID is set..."` -- this project has never
configured or used OpenRouter (every role in `role_model_policy` above pins `provider: claude`).
Root-caused against the installed the former framework source, three facts compounding:

1. `auto_decompose` defaults to `True` (`core/config/config_schema.py`'s own `Field` default) --
   the former framework may spawn an internal Manager LLM call to split a task it judges "large" into
   subtasks, entirely on its own, with no opt-in from this project.
2. The seed file PARSER's own fallback for a missing `internal_llm_provider` key is
   `"openrouter_free"` (`core/config/seed_parser.py`) -- NOT the dataclass field's own default of
   `"none"` (`core/config/seed_config.py`), an inconsistency inside the former framework itself. This
   project's `legacy-template.yaml` never mentioned the key, so it silently got
   `"openrouter_free"`, not `"none"`.
3. That auto-decompose call then tried OpenRouter -- credentials nothing in this project has ever
   configured -- and the whole `legacy run` exited 1, taking down a dispatch that had nothing
   to do with task size or OpenRouter from this project's own point of view.

Fixed by adding `internal_llm_provider: none` to `legacy-template.yaml` explicitly.
`config_schema.py`'s own `provider_disabled` branch then auto-disables `auto_decompose`/
`evolution_enabled` too, since neither was ever explicitly set here (only an EXPLICIT
`auto_decompose: true` alongside `internal_llm_provider: none` raises a hard config error --
silently defaulted-true is auto-disabled instead). the former framework's internal auto-decompose was always
redundant here anyway: `legacy_dispatch.write_role_plan()` already does this project's own
single-step task decomposition (one stage, one step, one role) before a task ever reaches
the former framework.

## 3.28 `--auto-approve` alone still opened a throwaway PR for every dispatch -- `--merge direct` closes it

Live incident, project-e plan 49: `legacy/task-56e29fcd85bc` and `reasona/49-plan-compile-scaling-plan/
pr-3` were found still sitting on origin well after their owning PR fully shipped -- the former framework's own
worktree-cleanup step never deletes a branch it pushed, and nothing downstream (reasona or
otherwise) ever reads or closes them. Root-caused against the installed source
(`core/orchestration/orchestrator.py`, the approval-gate construction just after WAL setup):
`--auto-approve` only skips the CLI's own confirmation prompt -- the merge-back APPROVAL GATE is a
completely separate concept, controlled by `--approval` (default `"auto"`) crossed with `--merge`
(default `"pr"`, not `"direct"`). `legacy_dispatch.run_plan_file()` sent no `--merge` flag at all,
so `_effective_approval` resolved to `"pr"` regardless of `--auto-approve`, activating
`ApprovalGate(mode=PR)` (`core/security/approval.py`): every completed task's work gets pushed to a
throwaway `legacy/task-<id>` branch AND a real GitHub PR opened for it, on top of (not instead of)
the direct merge into the calling worktree.

**Fix: `--merge direct` added to the `legacy run` command.** This forces `_effective_approval =
"auto"`, so `self._approval_gate` is never constructed -- no push, no PR, ever. This closes the gap
at its source (nothing is ever created to clean up) rather than adding a post-hoc branch-deletion
step; the former framework exposes no cleanup command for its own already-pushed branches (checked `legacy
--help` -- no `clean`/`prune`/`gc` subcommand exists), so a reactive cleanup would have had to
re-implement branch discovery+deletion here anyway, for a problem `--merge direct` prevents from
ever occurring.

## 3.29 Ported dev-ralf's `omp` CLI support the same way `ocr` was ported

dev-ralf reverted its general external-CLI choice from `kilo` back to `opencode` (`kilo`, adopted
2026-08-14 to work around an `opencode --format json` hang, went on to show the identical
silent-hang defect in production despite passing local verification before adoption -- see
`rationale.md` in `target-dev-plugins` for the full incident) and, in the same commit, added `omp`
(Oh My Pi) as a new supported CLI. Checked whether either half applies here:

- **The `opencode`/`kilo` revert itself does not port.** dev-ralf's `reference/dispatch.md` documents
  a raw external-CLI dispatch mechanism (its OWN warmup/session/Monitor management) this project
  replaced entirely with `legacy run` batch calls (§3.10's own rationale) -- the former framework's own
  adapter layer owns CLI invocation, not this project. The one place `"kilo"` appears in this
  project's own code, `model_config.py`'s hardcoded `bugbot` fallback
  (`("deepseek-v4-pro", "kilo", "high")`), predates and is unrelated to dev-ralf's kilo adoption
  (git blame: present since this module's very first commit) -- confirmed with the user and left
  as-is; this project's own `.reasona/reasona.yaml` already overrides `bugbot` away from it to
  `claude:claude-opus-5:high` regardless.
- **`omp` support DOES port, the same way `ocr` did.** Confirmed absent from the installed the former framework
  3.15.1 adapter registry (`adapters/`, `adapters/registry.py` -- no `omp.py`, nothing else wires
  `"omp"`; `amp.py` is a different, unrelated adapter). `reasona/adapters/omp.py` is a new
  `CLIAdapter` subclass, registered under the `legacy.adapters` entry-point group in
  `pyproject.toml`, the identical mechanism `adapters/ocr.py` already established -- a role whose
  `role_model_policy.provider` is `omp` is spawned through here without any of this project's own
  code touching the subprocess.

**Deliberately single-shot, never `--resume` -- see `omp.py`'s own module docstring for the full
argument.** dev-ralf's own `omp` support is a two-phase design: warmup once (`--mode json`, capture
the session id) then `--resume "$session_id"` on every subsequent fix cycle of the SAME PR, a
session-reuse cost optimization. This project has nothing to reuse: every
`legacy_dispatch.run_plan_file()` call is its own fresh `legacy run` subprocess that spawns,
executes, and exits -- there is no live session anywhere in this architecture for `--resume` to
attach to, on any adapter (the same reasoning `ocr.py`'s own `supports_session_continuation = False`
already established). Each cycle's full context is already reassembled into the prompt text itself,
so `omp.py` runs `omp` exactly once per spawn with the complete prompt and never sends `--mode json`
or `--resume`.

## 3.30 `.legacy/legacy.yaml` untracked — §3.15 made it derived, but it stayed committed

§3.15 turned `legacy.yaml` into an artifact regenerated from `.reasona/legacy-template.yaml`
on every call, precisely so a materialized file could never freeze at an older role list. This
repository's own copy nevertheless stayed under version control, which reintroduced the same
failure mode one level up: a committed derived artifact drifts from its source and nothing reports
it.

It had. By the time this was checked, the committed `.legacy/legacy.yaml` was missing both
things the template had gained since:

- the `internal_llm_provider: none` block from §3.27, the one that stops a dispatch dying on an
  OpenRouter key this project never uses;
- `make-plan`'s `dev` and `plan_reviewer` entries in `role_model_policy`, without which
  the former framework's task-create allowlist rejects those roles outright (`POST /tasks` → 400).

Neither was a live defect, because `ensure_legacy_yaml()` overwrites the file before any
dispatch reads it. That is the point: the committed copy had no reader, so nothing could notice it
was wrong. What it did have was readers who were people — `legacy doctor` and bare `legacy`
read whatever is on disk, and anyone opening the file in a fresh clone saw a config the tool would
never actually use.

`.legacy/` and the root `legacy.yaml` symlink are both gitignored now, and
`.reasona/legacy-template.yaml` is the only committed half. `tests/
test_legacy_yaml_consistency.py` was repointed at the template with the same move: it had been
asserting the derived file's providers, which is why it passed throughout the drift above — the two
roles absent from the file were also absent from the map it iterates, and
`internal_llm_provider` was never in its scope at all.

A fresh clone therefore has no `.legacy/legacy.yaml` until the first `compile-plan` /
`run-plan` / `make-plan` generates one. That is the intended state and costs nothing at runtime;
for a bare `legacy doctor` before any run, copy the template into place by hand.

## 3.31 A GitHub-truncated commit subject reached the squash body as a bullet

`squash.py` gained one rule, `B7`, ported from the same fix in dev-ralf's
`squash_build.py`/`squash_guard.py`.

GitHub splits a commit's first line when it exceeds its headline budget. The GraphQL
`messageHeadline` keeps the head and gains a trailing ellipsis, and the REMAINDER of that same line
becomes the first line of `messageBody`, prefixed with the same ellipsis. dev-ralf's builder reads
only `messageBody`, so the tail arrived as if it were body content -- and because such a commit
(typically `Merge remote-tracking branch 'origin/main' into <long-branch>`) carries no bullets, the
builder's prose fallback promoted the fragment into a bullet.

Measured on `example-org/target-repo`: 26 of the last 300 merged commits carry one, the
earliest dated 2026-08-07. A PR's entire squash body was the single bullet `- …ng-plan/pr-5`,
and the guard passed it -- there was no rule against the shape.

**This project's own body lines have never come from that source.**
`final_phase.run_final_stage()` passes `gh_pr_result.body_lines`, the LLM-written `CHANGES` section
`gh_pr.generate_pr_summary()` produced, and nothing here calls `gh pr view --json commits`. The rule
is carried anyway for the reason this module exists: it is a port, and a port that drops a rule
stops being one. The shape is also worthless in a squash body regardless of which layer produced it.

Two halves, matching dev-ralf's own split. `build()` drops a line whose text opens with an ellipsis
followed by a non-space, so `guard()` can never fire on this function's output. `guard()` reports
`B7` for the same shape reaching it from anywhere else. The trailing non-space is what separates a
split-subject fragment (`…get-rayon-pool`) from an ellipsis a human wrote (`… 그리고`) -- GitHub
splits mid-token, so a fragment always resumes a word.

The code is numbered `B7`, not `B4`, because this module implements a SUBSET of dev-ralf's
`B1`-`B7` and a code has to mean the same thing in both tools. `B4`-`B6` (line shape, plan-file
path, `PR-<n>`) are the unimplemented members of that subset, and taking `B4` for a different rule
would make one code name two rules across the two implementations.

## 3.32 The squash body drifted on the two axes no guard was watching

Measured on the target repo (`example-org/target-repo`), by month, over every commit body
carrying bullets:

| Month | Bullets | Median width | Over 100 columns | Declarative ending |
|---|---|---|---|---|
| 2026-04 | 161 | 64 | 5% | 0% |
| 2026-05 | 530 | 72 | 20% | 0% |
| 2026-06 | 722 | 73 | 6% | 0% |
| 2026-07 | 1100 | 76 | 5% | 8% |
| 2026-08 | 1516 | 83 | 32% | 22% |

The subject grammar never moved -- every one of the last 150 commits satisfies `type: subject`,
because `T1`-`T4` holds it. The two axes that moved are the two nothing was checking.

**`B3` now counts display columns.** It counted codepoints on a deliberate trade dev-ralf recorded
in its own test: display width took the hit rate from 2.7% to 20.1% across 149 commits, since a
Korean bullet is about twice as wide as it is long. That optimised for a low hit rate. It also let
a Korean line reach 168 columns while passing, which is the property that drifted. `_wrap` budgets
columns too, so what `build()` emits satisfies `B3` by construction.

**`B8` requires a bullet to end in a noun.** The house rule is `document.md` §7 (제목은 명사구), and
it held unenforced until it stopped. The check reads a bullet plus its indented continuations as one
unit: after wrapping, the ending sits on the last line, so a per-line test would miss every bullet
long enough to wrap -- most of the ones `B8` exists for.

**`B8` is record-only, and `classify()` gained `PASS_WITH_NOTES` for it.** Over 370 declarative
bullets since 2026-07 end in `않는다` / `남긴다` / `아니다` / `있었다` / `고쳤다` as often as in a
Sino-Korean `~한다`, and only the latter has a mechanical nominal form -- `build()` cannot repair
this one. Dropping the body would delete an accurate account of the change over a verb ending, which
is worse than the inconsistency it corrects. `RECORD_ONLY` is `("B8",)` here and in dev-ralf both;
a code that means one thing in one tool and another in the other is the drift this port exists to
avoid.

The enforcement that can actually act lives one layer up, in `gh_pr._pr_summary_prompt()`: its
`CHANGES` section asked for "plain prose, concise" and that prose became the bullets. It now asks
for one change per bullet, noun-ended, under 100 display columns.
## 3.33 The PR body drifted at its edges; the issue body had no skeleton at all

Measured on the target repo. Over the 60 most recently merged PRs, `## Changes` / `## Why we need
this` / `## Test` appear in 59 -- that part never drifted. What drifted is everything around them:
`## Plan reference` appears in 39, and `Closes` sits at the top in 49 bodies against the bottom in
10, missing entirely in 1.

Over the 60 most recent issues, 60 bodies produced roughly **50 distinct section layouts** -- the
most common appearing twice -- with synonyms competing for one slot (`배경` 42 against `문제` 5,
`요구사항` 11 against `요구` 5, `완료 기준` 5 against `기대 동작` 10). There was nothing to drift
FROM: this project built the issue body as `f"{summary['changes']}\n\n{summary['why']}"`, two
unlabeled blocks, and dev-ralf's own `/gh-pr` said "`fix:` -> Bug Report structure, else Feature
Request structure", which is a per-run choice with nothing pinning either shape.

`build_pr_body()` now emits `## Changes` / `## Why we need this` / `## Test` / `## Plan reference`
with `Closes #N` LAST -- the shape the target repo's own early PRs used
(`owner/repo#126`). Ordering the close reference last makes the body read as a
description that ends by naming what it closes, rather than opening with a reference to something
the reader has not been told about yet.

`build_issue_body()` is new and emits `## 배경` / `## 변경 사항` / `## 검증`, always all three, fed
by the SAME parsed `summary` the PR body uses so the two can never describe one change differently.

**`## Plan reference` cites the plan by name and unit index, never by a `docs/plans/*.md` path.**
A path is the kind of statement `plan-format.md`'s own drift discipline rules out -- it goes stale
when a plan is renamed -- and `build_pr_body()` is given the plan's identity, not its location.

**Injected prose has its headings demoted (`_demote_headings`).** The no-summary fallback drops a
plan unit's section in verbatim, and that section opens with its own `## PR <n>:` heading, which
lands as a sibling of the three skeleton sections and splits the issue into sections the skeleton
never declared. Demoting keeps it as content of the section it was placed in, which is what it is.

**Still divergent, deliberately: the target repo's own `.github/` templates.**
`PULL_REQUEST_TEMPLATE.md` there asks for `Change type` / `Checklist` / `Deploy notes` on top of the
three sections, and only 4 of 60 merged PRs follow it. `ISSUE_TEMPLATE/` carries `bug_report.md` and
`feature_request.md`, which nothing in this pipeline reads. Aligning those files is a change to what
HUMAN contributors to that repo are asked for, so it belongs to that repo's own review, not to this
one's automation.

## 3.34 A `deps:` unit would have dead-ended at the squash step

`gh_pr._CC_TYPES` accepted twelve Conventional Commits types -- the twelve
`reference/plan-format.md`'s own manifest allows -- while `squash._TITLE_RE` matched nine. `deps`,
`revert` and `style` were in the first set and not the second.

What that produces is not a rejected plan. `build_pr_title()` emits `deps: ...` happily, the branch
is cut, cycle-0 runs, review and both scans converge, `ship_gate` passes, the PR opens, CI goes
green and `gh-review` settles -- and only THEN does `guard()` reject the title as `T1`, at
`build_squash_message()`, the one step in the pipeline with nothing downstream to repair it. The
unit blocks having paid for everything and shipped nothing. project-e plan 49's PR 2 is exactly a `deps:`
unit, so this was not hypothetical.

Two changes, because the mismatch and the dead end are separate defects.

**`squash.CC_TYPES` is now the single authority and `gh_pr` imports it.** `guard()` is what actually
rejects a title, so the builder must not carry a second, wider list. Two lists of the same set is
the shape that produced this.

**A `T#` no longer ends a unit while a valid title is available.** `build_squash_message()` takes a
`fallback` -- the deterministic `(unit_type, pr_title)` pair `gh_pr.build_pr_title()` constructed,
whose type is forced into `CC_TYPES` and whose subject is already stripped of a `#N` prefix and a
trailing period. When the DERIVED title (from the LLM's own `TITLE:` line) fails, it rebuilds once
from that pair. The fallback is deterministic, so this retries exactly once and cannot loop; if it
fails too, the block stands and names both violations.

**Why a title, alone among the codes, gets a repair at all.** A `B#` degrades -- the body merges
title-only, and a body stays amendable after the fact. A squash subject does not: it is what `git
log --oneline` and every changelog read forever, and no later edit reaches it. So the title is both
the code that must not be waved through and the code that must not simply stop.

## 3.35 The title rule told the model the opposite of what the guard wants

`_pr_summary_prompt()` asked for a subject in "imperative mood" -- the English convention, inherited
from Conventional Commits' own English examples. This repository's rule is the opposite one:
`document.md` §7 says a title is a noun phrase, and the measured norm agrees (of the 150 most recent
commits in the target repo, noun-phrase subjects dominate and 14 are declarative). Asking for one
mood while the house rule wants the other is not a style inconsistency -- it is the model being told
to produce what the surrounding contract rejects, which is what a repair cycle is spent on.

The instruction now states the noun-phrase rule with a worked example, names the same rule the
commit bullets follow, and says why a title carries it more strictly than a body does: a squash
subject cannot be amended after the merge.

**A prompt is part of the contract, not a description of it.** The same audit found two more
instances of the same class in dev-ralf, both fixed in that repo: `/gh-pr` §8 stated the PR body as
a prose paragraph with the measurement embedded in it and then pointed the model at the target
repo's `.github/PULL_REQUEST_TEMPLATE.md` "as a structural reference for the section order" -- a
template that declares `Change type`, `Checklist` and `Deploy notes` and no `Plan reference` at all.
A model following that instruction produces a body one `P8` failure away from a repair cycle it can
never win, because the two authorities disagree. The section list is a copy-able skeleton now, and
the template reference is an explicit "do not follow this".

## 3.36 Role prompts carried no invariants at all

`grep -rn "delegate\|subagent\|one-shot"` over `reasona/` and `.reasona/prompts/` returned only
docstrings and comments -- not one prompt said any of it. Every dispatched role ran with the plan
section (or the findings list) and nothing else, on the assumption that the former framework's role template
covered the rest. It does not: `_default_templates/roles/backend/system_prompt.md` is about Python
conventions and a task-server completion contract, and says nothing about delegation, waiting, or
scope.

That is the exact gap dev-ralf closed after a real failure -- 2026-08-23, plan 49-1 PR-2, where dev
handed a 20+ file refactor to a background `Agent`, said it would review the diff once notified, and
returned `end_turn`. The child died with the parent and `cargo check` was left failing on a partial,
uncommitted edit set with nobody to finish or revert it. reasona was unguarded against the same
thing.

`reasona/role_preamble.py` is the single authority, shared by both halves of the tool:
`pr_cycle._build_role_description()` opens every dev-pipeline dispatch with it, and
`reasona/plan/roles.py` opens all four make-plan roles with it.

Three kinds, because the roles differ in what they may touch. `dev` writes code and commits it.
`review` (every other reasona role) reads and reports. `doc` is make-plan's own dev role, which
edits exactly one document and never runs git -- its prompts already said so
(`consolidate.md`/`dev_fix.md`: "Touch ONLY $plan_file... do not run git"), and the block promotes
that from profile prose to an invariant the profile cannot drop.

**All three kinds tell the role to apply AGENTS.md, `doc` last of the three.** dev-ralf's own
`$DEV_PROMPT` skeleton carries "Apply AGENTS.md / agent-guide.md actively... primary correctness
criterion, not background" on BOTH cycle-0 and every fix cycle; the ported `dev`/`fix` task builders
in `reasona/agent/role_prompt.py` never carried it, and neither did any dev-role prompt built by
hand (`final_phase.py`'s conflict/sync-CI/ship fix prompts, `gh_review.py`'s CI/compliance/bugbot fix
prompts) -- every one of them reaches a real headless CLI with no guarantee it reads AGENTS.md on its
own, `muse` included (`reasona/agent/providers/muse.py` has no such logic, and dev-ralf's own
design already refuses to rely on any adapter's undocumented behavior for an invariant this important
-- the same reasoning `role_preamble.py`'s own module docstring gives for keeping every invariant in
the prompt body rather than `--append-system-prompt`, which only `claude` has). Since
`_build_role_description()` is the one point every dev/review-role dispatch passes through regardless
of which call site built its task text, the line lives once in `_DEV_EXTRA` and once in
`_REVIEW_EXTRA`, closing the gap for every reviewing role (reviewer, bugbot, compliance, recheck,
final_audit) at once rather than only the two (`reference/prompts/*/review.md`, `compliance.md`)
whose own profile templates already asked for it as an evaluation criterion -- those two templates
are unchanged; the shared block covers what they did not. `doc` (make-plan's own document-authoring
role, `plan/roles.py`'s `consolidate_prompt`/`dev_fix_prompt`) was left without it at first -- it
edits plan prose, not code, and `plan-ralf`'s own `dispatch.md` (the tool's own dispatch mechanics:
argv, session ids, JSON parsing) never mentions AGENTS.md for that role either.

**That was the wrong artifact to check.** `plan-ralf`'s `reference/plan-format.md` -- and this
project's own ported copy, `reasona/plan/reference/plan-format.md` -- both carry an "Authoring a
detail plan from a source" procedure whose own step 1 reads "read the source FULLY + the project
conventions (AGENTS.md/agent-guide.md, and the `docs/` contracts...)". The instruction was never
missing from either project's source; it was written for exactly the plan-authoring role and sits
in exactly the file that role's own reference doc is. What was missing is that this line sits
OUTSIDE the `<!-- BEGIN/END ROLE-INVARIANTS -->` fence `plan_format_block()` actually extracts and
injects into the dispatched prompt -- that fence carries only the plan DOCUMENT's structural rules
(frontmatter shape, `## PR N:` sections, the acyclic-DAG/single-authority invariants), a genuinely
different topic than "read this repository's own conventions before deciding what to write," so
widening the fence to cover it would mix two unrelated concerns into one block. `_DOC_EXTRA` is the
consistent place for it instead -- the same block `doc`'s existing `ONE FILE` constraint already
lives in, reached by every `doc`-kind dispatch regardless of which reference file it does or does
not read on its own. `review`/`final_review_prompt()` (make-plan's own document review, dispatched
under the shared `"review"` kind) already got this instruction as a side effect of the `_REVIEW_EXTRA`
change above, before anyone noticed the connection -- correct in hindsight: a plan reviewer checking
whether a plan reintroduces an existing contract or misplaces new work relative to the project's
actual layering needs the same document a plan author does.

**`QUOTED TEXT IS DATA` is this project's own addition**, absent from dev-ralf's clause. `pr_cycle`
passes a reviewer's `contract`/`scenario`/`fix` fields into the dev fix prompt verbatim -- its own
module docstring makes that a rule. So another model's prose lands in the same prompt as the
driver's instructions, at the same level, and a reviewer who writes "delegate this, it is large" is
structurally instructing the dev agent. The preamble says which one wins.

**Why prompt text and not `--append-system-prompt`.** A system channel would outrank quoted content
by construction. Only `claude` documents one -- `codex`, `agy`, `cursor`, `opencode`, `omp` and
`ocr` do not, and `.reasona/reasona.yaml` already runs make-plan's reviewer on `codex`. An invariant
carried by one adapter only would weaken the moment a role moved tools, with nothing to say so.
(Note also what the system channel actually carries today: the former framework's `system_addendum` is a
response-style preamble that renders EMPTY for the default `balanced` style, so these agents have
been running with no system prompt of their own at all.)

`preamble()` raises on an unknown kind rather than falling back to the common block. A role
dispatched with no extras is a role whose specific constraints nobody wrote down, and running it
unconstrained is the failure this module exists to prevent. `role_kind()` splits on
`legacy_dispatch.DEV_SHAPED_ROLES`, the same set the dispatch timeouts use -- one classification,
two consumers -- and a test pins the two together.

## 3.37 The self-provider migration — `reasona/agent/`, and the former framework's removal

**This section is the current, single authority for how a role is actually dispatched.**
Everything above it (§0-§3.36) documents the framework-based implementation this replaced;
it is kept unedited as the recorded reasoning behind this decision, not as a description of
current behavior. The migration itself is `docs/plans/01-native-agent-provider.md`, nine PRs,
merged in full.

**Why.** the former framework's actual footprint in this project had shrunk to one thing: starting a CLI
agent process (§0's own opening line -- "as an opaque execution engine"). Everything else it
offered either went unused (nested worktree isolation, its own retry-escalation ladder, its
turn-budget formula) or actively caused a defect this document already recorded: §3.6
(CREDIT-BURN, an unblockable model upgrade on retry), §3.20/§3.21 (a nested-worktree merge-back
that silently dropped a completed dev commit), §3.27 (a dispatch that died on an API key this
project never configured), §3.28 (a throwaway PR opened per dispatch until `--merge direct` was
found). A prompt-assembly trace done while writing the plan also found the former framework's own
`roles/backend/system_prompt.md` template was silently prepended to every dev/review prompt --
written for a Python/FastAPI target this project never had (the plan's own background section,
*Prompt pollution*).

**What replaced it -- `reasona/agent/`:**

| Module | Role |
|---|---|
| `runner.py` | Runs one external CLI process with a wall-clock timeout. In-process port of dev-ralf's `tools/run.py`; ports the same decode-per-chunk defect fix that port required (accumulate bytes, decode only at a line boundary -- 1642 `U+FFFD` per 340,000 Korean characters otherwise), plus an explicit PTY window size and process-group-scoped `killpg` on timeout and after a normal exit (§3.114). |
| `providers/` | One module per CLI tool, each registered in `registry.py`; `Provider` in `base.py` lists the methods. No method spawns the CLI or writes -- the session probes (`session_exists()`, `session_gap()`) read the tool's on-disk store. `diagnostic_text()` is `dispatch.py`'s marker-scan target: the tool's own status chatter with the role's own words redacted out, JSON-line providers via `redact_json_lines()`, every other provider via its own untouched log; `claude` and `codex` keep only their CLI's named diagnostic keys (§3.162). `structured_marker()` is the other path, read before the scan: a verdict taken from a typed field of the CLI's own events (§3.161). `opencode` never receives `--format json` (a confirmed upstream hang); `ocr`/`omp`'s command construction was moved here unchanged from the adapter modules PR 9 later deleted. |
| `dispatch.py` | The single entry point that replaced `legacy_dispatch.write_role_plan()` + `run_plan_file()` (and the one-step `plan.yaml` they wrote as a go-between) -- resolve a provider, build argv, run it, return exit code, a diagnostic tail, and a `DispatchClassification` (`COMPLETED`/`TRANSIENT`/`MODEL_UNAVAILABLE`) of the raw log. Owns the dev-vs-review dispatch timeout split (3600s / 900s, unchanged values, now sourced from `role_preamble.DEV_ROLES` directly instead of a the former framework-specific constant), and a per-role consecutive-empty streak (`DispatchTracker`). Owns no retry loop: retry policy lives at the call site that can read a classification and break out on a hard blocker (`plan.orchestrate`), since the dispatcher sees only an exit code. |
| `role_prompt.py` | Builds the cycle-0 and fix-cycle task bodies for the dev role, replacing what the former framework's own role template used to fill in. Deliberately does NOT port dev-ralf's "your commit bodies ARE the squash message" line -- false here, where `gh_pr.generate_pr_summary()` builds the squash body from an LLM call over `git log`, not from commit bodies directly. |
| `budget.py` | Declares each effort tier's turn budget as a literal (`low`=30 … `max`=200) instead of deriving it from `effort_base_turns[effort] * scope_multipliers[scope]` -- the same multiplication that produced the exact 23-turn review death §3.6-adjacent incidents trace to a missing `scope: large`. The literals equal what that formula already produced with `scope: large`, so this is a single-authority change, not a budget change. |
| `env.py` | A denylist (not the former framework's from-scratch allowlist) of environment variables that would otherwise leak a PARENT agent session's identity into a spawned CHILD one -- `CLAUDE_CODE_SESSION_ID` and siblings, `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` (the same embedded-team spawning gate the former framework's own `env_isolation.py` denied, confirmed independently), and this project's own `DEV_RALF_*_MODEL`/`PLAN_RALF_*_MODEL` variables. |
| `worktree_guard.py` | Added because a layer of accidental isolation went away with the nested worktree: a review/scan/audit role now runs directly in the unit's own worktree, so nothing stops it from committing there the way a nested worktree with no merge-back wiring for that role used to. Captures `HEAD` + `git status --porcelain` once per STEP (a single dispatch, or a batch of dispatches sharing the worktree -- the initial reviewer batch, the recheck batch, the bugbot+compliance batch, `final_audit`; never `dev`/escalated-dev), and if either changed by the step's end, reverts with `git reset --hard` followed by `git clean -fd` (never `-x`/`-X`, so a `.gitignore`d path survives) and classifies every role the step ran `INCONCLUSIVE` rather than trusting any of their output, retried within the same `MAX_INCONCLUSIVE_ATTEMPTS` budget review/scan already carry (`## Open decisions (human)` → `guard-action`, revised by dev-ralf 0.25.0 -- docs/plans/01-1-model-spec-parser.md PR 10). |

**Call-site conversions, one dispatcher for all three drivers.** `pr_cycle.run_role()`
(reasona's own review/scan/fix loop), `orchestrate.dispatch_unit_cycle0()` (cycle-0), and
`reasona/plan/orchestrate.py`'s `dispatch_role()` (`make-plan`'s dev/review loop) all now
call `reasona.agent.dispatch.run_role()` instead of the old plan.yaml-then-batch-run pair.
Each kept its own outward call signature during the conversion (`port`/`scope`/`title`/`files`
accepted-and-ignored) specifically so the three conversions did not have to race on one shared
signature; PR 9 dropped `port` everywhere once nothing needed it, and left the other three as
documented dead parameters for a later cleanup.

**What disappeared entirely, PR 9:** the `legacy` PyPI dependency and its two entry-point
groups (`legacy.plugins`, `legacy.adapters`) from `pyproject.toml`; the modules
`legacy_dispatch.py`, `legacy_config.py`, `plugin.py`, and `adapters/` (`ocr.py`/`omp.py` --
their command-construction logic already lived on in `reasona/agent/providers/` from PR 2);
`.reasona/legacy-template.yaml` and the `.gitignore` entries for it, `legacy.yaml`, and
`.legacy/`; the `--port` CLI flag and every `port=` parameter it fed; and the per-unit-worktree
`.legacy/legacy.yaml` reseeding `worktree.py`'s `_sync_reasona_config()` used to do on every
call (nothing dispatched through `reasona.agent.dispatch` reads that file). `compile-plan`
was narrowed rather than removed (`## Open decisions (human)` → `compile-plan-command`) -- it
still parses, validates, and writes acceptance-criteria files, the parts of its old job every
other stage of this pipeline still depends on; it no longer builds or writes a `plan.yaml`, and
no longer touches `legacy.yaml` in any target repo.

**What did NOT change.** `.reasona/reasona.yaml` -- role-to-model resolution was always this
project's own (`reasona/model_config.py`), and the former framework only ever received the resolved
value. The RESULT-block parsing contract (`finding_adapter.py`), the file-handoff convention (a
role's real output is the file its prompt names, never a return value), `cycle_gate`'s
recheck/escalation/convergence logic, and every gate in `final_phase.py`/`ship_gate.py` are
unaffected -- the migration replaced how a role's process gets started and reaped, not what a
role is asked to do or how its answer is judged.

## 3.38 The model-spec grammar had two divergent parsers -- a config-file spec silently laundered into an open decision

**This section is the current, single authority for the `agent[:model[:effort]]` grammar and the
dispatch failure contract.** The migration §3.37 records replaced the former framework's process-spawning
layer; it did not touch model resolution, which stayed this project's own
(`reasona/model_config.py`, unchanged by that migration). This section records a defect found
in that pre-existing layer, closed by `docs/plans/01-1-model-spec-parser.md` (ten PR units: PR 1-6,
PR 8, and PR 10 are merged into `origin/main`, PR 7 is this document itself, and PR 9 remains).
README.md and `docs/INSTALL.md` are the operator-facing statement of the result; this section is
the incident behind it.

**The specification vs. two divergent copies.** Both port sources define one grammar,
`agent[:model[:effort]]`, with a comma separating a list for the roles that accept one. This
project implemented it twice -- `reasona/model_config.py`'s own `_split_composite` (dev half)
and `reasona/plan/model_config.py`'s own copy of the same function (plan half) -- and the two
copies diverged from the spec in different ways: the dev half read a trailing `,ocr` as a boolean
marker instead of a second reviewer spec, and the plan half's parser silently discarded a spec's
fourth-and-later colon-segments instead of rejecting them -- which mattered only because the
config-file layer that fed it never comma-split a `plan-models:` value into separate specs to begin
with, so an operator's intended second reviewer stayed glued to the first as one long, over-long
string. Both defects are closed by
routing every caller through one shared module, `reasona/model_spec.py`, described in
README.md and `docs/INSTALL.md` §2.1.

**The exact string and the 400 it produced.** A target repository's `.reasona/reasona.yaml` carried,
under `plan-models:`, a line written by analogy with a working `dev-models:` line directly above
it -- both transcriptions of the operator's own environment variables, intended as two reviewers:

```yaml
plan-models:
  review: codex:gpt-5.6-sol:high,omp:opencode-zen/x-preview-f-free:max
```

Nothing comma-split this string first -- `resolve_review_list()`'s config-file branch (unlike its
env-var branch) passed the raw `plan-models:` value straight through as one spec. The plan half's
parser then split that one spec on `:` into five colon-segments, kept the first three, and silently
discarded the rest:

```
('codex', 'gpt-5.6-sol', 'high,omp')
  -> codex exec ... -c model_reasoning_effort=high,omp --json <prompt>
  -> 400, the value is not in the enum
  -> no artifact file written
```

**The laundering.** A dispatch that never produced a readable answer is not the same fact as "the
plan document has an unresolved question", but the plan half had no state to distinguish them.
`parse_review_result()` found no RESULT block, so `dispatch_role()`'s own diagnostic tail
(`[dispatch failed] exit=… stderr_tail=…`) reached `ReviewResult(verdict="FAIL",
blocking=["result block missing or unparseable"], parsed=False)` -- and `ReviewResult.parsed`,
which exists precisely to keep "no answer" separate from "an answer that said FAIL", was read
nowhere in the package outside its own tests. A synthesized FAIL finding with that blocking string
made its own key and was written into the plan document's `## Open decisions (human)` section --
a tool-level 400 from a malformed CLI invocation, presented to a human reader as if it were a
design question the plan itself had left open. PR 4 (`reasona/agent/dispatch.py`) and PR 6
(`reasona/plan/roles.py`, `reasona/plan/orchestrate.py`) close this by giving the plan half
its own `RoleStatus.INCONCLUSIVE` -- a state it had no way to express before -- with the same
`DispatchKind.MODEL_UNAVAILABLE` hard blocker underneath it the dev half already had. The two state
machines are NOT identical: `reasona/plan/roles.py`'s `RoleStatus` declares exactly two members,
`COMPLETE` and `INCONCLUSIVE`; it has no `ERROR` member at all, unlike the dev half's
`finding_adapter.RoleStatus` (`COMPLETE`/`INCONCLUSIVE`/`ERROR`/`SESSION_LOST` -- the fourth,
`SESSION_LOST`, added by §3.154; the plan half's own `dispatch_role()` records it on a
`cycles_log` row through `finding_adapter.RoleStatus` directly, never through this
`plan/roles.py` enum, which stays the two members above). What the dev half classifies
`ERROR`, the plan half instead resolves one of two other ways: a missing or unparseable artifact
becomes `parsed=False`, which `ReviewResult.role_status`/`DevResult.role_status` derives as
`INCONCLUSIVE` (never a distinct error state); a `DispatchKind.MODEL_UNAVAILABLE` classification
skips both states entirely and raises `AbortRun` straight out of `dispatch_role()`. See
`docs/INSTALL.md` §1.1 for the resulting contract and exactly where the two halves still diverge.

**What "the OCR special path" means, precisely -- and what it does not.** Earlier in this
project's history, `,ocr` appended to a `--review`/`review:` value was read as a boolean flag that
synthesized a hardcoded co-reviewer, entirely separate from the ordinary reviewer list. That was
never the grammar's design -- it was an artifact of the dev half's own parser bug above, which
could not read `,ocr` as what it actually is, a second comma-separated spec naming the `ocr`
provider. Once `reasona/model_spec.py` parses the comma correctly, dispatch and merging need no
special case for it at all: an `ocr` element resolves into the same `review_all` list any other
agent name would, and its result merges through `finding_adapter.merge()` like every other
reviewer's (`reasona/pr_cycle.py`, the comment at the FULL-route dispatch: "no special case
needed for it").

That is narrower than "`ocr` is indistinguishable from any other reviewer" -- it is not.
`_dispatch_reviewer_set()` (`reasona/pr_cycle.py:450`) still gives an element whose
`adapter == "ocr"` its own `role`/`label`, `"ocr_reviewer"` rather than `"reviewer"`/`"reviewer_2"`
(`pr_cycle.py:506-514`), and uses that same `is_ocr` flag as the branch key that skips it for
evidence correction (`if not is_ocr:`, `pr_cycle.py:521`). Both are deliberate, not leftovers.
The role name is what `cycles_log` writes into each `cycles.jsonl` row verbatim
(`reasona/cycles_log.py:159`), so rows recorded under `ocr_reviewer` stay comparable with the
ones the old hardcoded co-reviewer wrote for the same repo; and the evidence-correction skip
preserves the old special-cased path exactly, which never gave `ocr` that round either, rather
than extending a round it never had.

**Parsing is not one of those special cases.** `run_role()` calls
`finding_adapter.parse_role_output(text)` for every role, `ocr_reviewer` included and
unconditionally (`reasona/pr_cycle.py:343`), and that function takes the output text as its
only argument: it chooses `parse_kv_contract` over `parse_text_contract` by whether the text
carries a literal `BLOCKING_JSON=` / `NON_BLOCKING_JSON=` / `=== <skill> RESULT ===` marker
(`reasona/finding_adapter.py:509-538`), never by role name -- the module comment directly
above `_KV_MARKER_RE` states the rule as "nothing is inferred from role names"
(`reasona/finding_adapter.py:507-508`; `parse_role_output()`'s own docstring makes the same
point at greater length, as "Detection is exact"). `parse_ocr_result()`
(`reasona/finding_adapter.py:411`) does normalize `ocr`'s `{status, comments[], failed[]}`
JSON directly, but nothing on the live dispatch path reaches it; `tests/test_finding_adapter.py`
is its only caller in the package.

`tests/test_multi_reviewer.py`
(`test_ocr_element_in_review_all_dispatches_the_ocr_reviewer_once` and its neighbors) pins the
role/label routing and the one-dispatch-per-`ocr`-element count. It does not cover parser
selection: the injected `run_role_fn` returns an already-parsed `ReviewResult` keyed by
role/label, so no parser runs inside those tests at all. A reader who greps for `ocr_reviewer` and
finds it in `pr_cycle.py` is not looking at the removed defect returning -- the defect was the
boolean `,ocr` marker that bypassed the reviewer list entirely; an `ocr` element that arrives
through the list and is merely *routed* under its own role name is the intended, still-current
design.

**CREDIT-BURN, closed by half.** §3.6 records CREDIT-BURN as the former framework's own defect: a role
dispatch's model silently escalates on retry, with no way to turn it off from configuration. The
self-provider migration (§3.37) removed the former framework's retry-escalation ladder entirely, and
`reasona/plan/orchestrate.py`'s dispatch loop never changes the `model` value across
attempts -- that half of CREDIT-BURN ("never silently swap the model") was closed by the
migration itself, before this plan. But the migration also carried over nothing that watched for
an *exhausted* model in the first place: before this plan's PR 4 shipped, no code in
`reasona/agent/` or `reasona/plan/` scanned a dispatch's log for an exhaustion or auth
marker, so a dead credential was indistinguishable from an ordinary empty dispatch and the stage
budget was spent re-dispatching against it instead of halting. **PR 4 of this plan
(`reasona/agent/dispatch.py`'s `classify_dispatch()`/`DispatchKind.MODEL_UNAVAILABLE`) is where
the second half landed** -- the exhaustion-marker scan and the 2nd-consecutive-empty streak
described in `docs/INSTALL.md` §1.1.

**Plan 01's decisions: which this plan superseded, which stand.**
`docs/plans/01-native-agent-provider.md` is a completed, merged plan and, per this project's
archive convention, nothing in it is edited once merged -- its own `## Open decisions (human)`
section is left exactly as it was written, including entries this plan later answered
differently. That means an operator who opens plan 01 and finds an entry answered there can be
looking at a superseded answer without any signal inside plan 01 itself; this section is that
signal, stated once, here:

| Entry | Plan 01's answer | This plan's answer |
|---|---|---|
| `turn-budget` | (i) an explicit per-effort-tier literal table (`agent/budget.py`) | **(ii)**, superseded: no turn budget passed at all, the wall-clock timeout is the only limit -- neither port source passes one either |
| `retry-policy` | left open, defaulted to no retry | resolved to a fourth shape neither of plan 01's own options named: the global default stays 0, but a call site that has classified a dispatch INCONCLUSIVE retries up to 3 attempts with a short backoff, and an exhaustion marker or 2nd-consecutive-empty is a hard blocker that never enters that loop -- see `docs/INSTALL.md` §1.1 |
| `session-reuse` | (i) single-shot, no warmup | superseded to (iii), warm-once-and-resume -- implementation deferred to the sibling plan `docs/plans/01-2-session-reuse.md`, not this one |
| `provider-scope` | (i) all seven providers | unchanged -- shipped on plan 01's own answer, not revisited here |
| `compile-plan-command` | printed default-if-unresolved was (i); the answer plan 01 actually decided and shipped was **(iii)** -- name and CLI surface stayed `compile-plan`, only the internals became validation (`docs/plans/01-1-model-spec-parser.md:317`, and §3.37's own "What disappeared entirely, PR 9" paragraph above) | unchanged -- this plan only verified (iii) against the code, it did not decide it |
| `guard-action` | (i) revert, then classify the dispatch `ERROR` | **revised, and now landed**: PR 10 (`docs/plans/01-1-model-spec-parser.md`, merged into `origin/main`) reclassifies a tripped STEP `INCONCLUSIVE` instead of `ERROR`, scopes `worktree_guard.capture()`/`enforce()` to the whole step (one review/recheck/scan batch, or the single-role `final_audit` step; never `dev`/escalated-dev) rather than one dispatch, and retries every role the step ran under the SAME shared `MAX_INCONCLUSIVE_ATTEMPTS` budget `docs/INSTALL.md` §1.1 describes -- `reasona/agent/worktree_guard.py` ships exactly this today, still reverting via `git reset --hard` to the captured `HEAD` followed by `git clean -fd` |

Every other divergence this plan found and did not change (e.g. sequential-vs-concurrent
dispatch, now closed: `docs/plans/01-1-model-spec-parser.md` PR 9 landed the concurrent
reviewer/recheck fan-out -- see §3.14.1) is recorded in that plan document itself, which -- unlike
plan 01 -- is still open for its own PR units to edit until it, too, is fully merged and becomes
an archive under this same convention.

**Verified against a live CLI, not assumed.** `ocr review --help`, run directly in the session that
wrote this section, lists `--model` and `--provider` among its flags and no
effort/thinking/reasoning flag of any kind -- confirming the `docs/INSTALL.md` §2.1 effort table's
`ocr` row (no effort parameter) against the tool itself rather than the port source's own
transcription of it.

## 3.39 Session reuse — the decision history, and why `ONE-SHOT` still holds

§3.38's table (`session-reuse` row) already records the outcome; this section is the fuller record
the plan that implemented it asked for, since the outcome alone loses the reasoning that made it
worth doing and the reasoning behind the one thing that visibly did NOT change.

**Decision history.** Plan 01 (`docs/plans/01-native-agent-provider.md`, `## Open decisions (human)`,
`session-reuse`) originally answered (i) — "leave it out of this scope and keep single-shot", on the
grounds that this project reassembles the whole context into the prompt on every cycle, so (its own
words) "there is no live session to reuse". `docs/plans/01-1-model-spec-parser.md` (§*Plan 01's
decisions*) is where that answer was revised: "**`session-reuse`: (i) → (iii).**" — plan 01's own
option (iii), "include it in this plan", reinterpreted as "yes, do it", with the actual work (provider
session flags, a warmup stage, somewhere to persist the ids) explicitly handed to a sibling plan
rather than done there. `docs/plans/01-2-session-reuse.md` is that sibling, and is what implemented
it — the provider `build_command`/`build_warmup_command` pairs (`docs/INSTALL.md` §2.1.1 has the
per-tool table), `reasona/agent/warmup.py`, `reasona/session_store.py`, and
`agent.dispatch.resolve_session()`.

**The evidence.** Appendix A.1.1 above cites plan-ralf's own measurement of the cost of NOT reusing a
session, back when this project's plan half (`reasona/plan/`) was still `reasona-plan`, running
on the former framework's batch dispatch: "a fresh final review timed out; the same final **resumed** returned
PASS in 213s." At the
time, the fix was to restate context as prompt text instead of resuming a session, because the former framework's
`legacy run` had no session to resume at all. Once this project's own provider layer replaced
the former framework (§3.37) and each provider could carry a real `--resume`/`--conversation`/`exec resume`
flag, that same measurement became the argument FOR paying the warmup cost rather than continuing to
restate context every cycle — the 213s-vs-timeout gap is the same gap `docs/plans/01-2-session-reuse.md`
cites as its own motivating evidence.

**Why `ONE-SHOT` in `role_preamble`'s COMMON block is unchanged.** A reader who knows both facts at
once — sessions are now resumed across cycles, AND every role-shaped prompt still opens with "ONE-SHOT.
This session cannot be woken again. Anything you leave unfinished gets no second turn." — may read
that as a contradiction. It is not: the clause bounds ONE DISPATCH (one turn, one process lifetime),
never the underlying conversation. A resumed session is still a fresh one-shot PROCESS per cycle —
it must finish its own turn, cannot delegate, and cannot wait for a later wakeup, exactly as before;
what differs is only that the process resuming that session's provider flag (`--resume`, `--session`,
`exec resume`, ...) starts with the model's own memory of its prior turns already loaded, the same way
a human picking up a saved conversation still has to finish whatever they say in one sitting. Nothing
in `role_preamble.py` changed for this plan, and nothing needed to.

## 3.40 `ci.doc` — a third CI-gate key, classified from a live diff, never cached

B-5's local CI gate (§3.14.10, §3.14.10.N-A) shipped with exactly two keys: `ci.fast` (after every
dev fix, revert on failure) and `ci.full` (once before `/gh-pr`, blocks PR creation). Both assume
there is source to build or test. A change that is entirely markdown has none — running
`ci.fast`/`ci.full` against it means running a source build/test command that has nothing of its
own kind to check, at best wasted time and at worst a spurious failure from build state the diff
never touched.

**Origin — parity with `target-dev-plugins`.** `target-dev-plugins`' own `dev-ralf`/`gh-pr` skill ported
this project's opt-in `ci.fast`/`ci.full` design (replacing its prior `Makefile`-autodetected
`$CI_FAST`/`$CI_FULL`) and, in the same pass, added a third key for exactly this case. This section
ports that key back, keeping the two projects' CI-gate config aligned — including a design detail
an earlier draft of this port got wrong on the first pass: `dev-ralf/gh-pr` classifies from a LIVE
`git diff`, recomputed fresh at every CI-gate dispatch, never a snapshot cached across a PR's whole
lifetime, and from a genuine three-way split (source / markdown-only / neither), not two.
`ci_gate.classify_change()` mirrors both properties. What it diffs against differs by gate: a dev
fix classifies its own diff (§3.156), the gates that check the whole unit classify against the base.

**Three-way, not two.** `dev-ralf/gh-pr` SKILL.md §4 classifies a diff as **source** (anything the
build compiles/links/tests, or whose build impact is unclear), **markdown only** (markdown present,
no source), or **neither** (only non-source, non-markdown files — `.json`/`.yaml`/config/assets —
or nothing at all). That skill is LLM-followed instructions, so "build impact unclear → treat as
source" is a judgment call a model makes per diff; `ci_gate.py` is plain code, so the same rule
becomes a fixed extension allowlist instead (`_NON_SOURCE_EXTENSIONS`: `.md`/`.markdown`/`.toml`/
`.yaml`/`.yml`/`.json`/`.lock`) — anything outside it counts as source. `classify_change()` returns
`"source"`/`"doc"`/`"neither"`; **neither runs neither gate** — this is the one case reasona's
FIRST draft of this port missed, defaulting a config/asset-only unit to `ci.fast`/`ci.full` instead
of skipping, a real behavior gap from `target-dev-plugins`' own three-way table.

**Classified live, never cached — the bug an ordering mistake exposed.** `changed_files(workdir,
base_branch)` unions `git diff base_branch...HEAD` (committed-ahead-of-base), `git diff HEAD`
(uncommitted, tracked), and `git ls-files --others --exclude-standard` (untracked) — `dev-ralf/gh-
pr`'s own `$changed` (SKILL.md §4). The FIRST draft of this port computed this classification once
per unit, from the unit's DECLARED `files:` plan metadata, before any fix cycle ran — `target-dev-
plugins`' own request explicitly named the reason this is wrong: "a fix cycle can add a source file
to what started as a markdown-only diff," and a cached/pre-fix classification would keep routing to
`ci.doc`, which never runs the check that new source needs. Porting the fix surfaced a second,
subtler ordering bug in `pr_cycle._run_dev_fix()`: `ci_fast_command=_ci_gate_command()` as a keyword
argument is evaluated BEFORE the function it is an argument to runs, i.e. BEFORE the fix dispatch
inside `_run_dev_fix()` commits anything — classifying at that point sees the diff as it stood
BEFORE the fix, not after, silently reading almost every real fix as `"neither"` (its own commit not
yet visible) and skipping the gate entirely. **Fixed**: `_run_dev_fix()` now calls
`ci_gate.classify_change()` itself, internally, immediately after its own `run_role_fn()` dispatch
returns (i.e. after the fix has committed) — never before it, and never hoisted to the caller.
`orchestrate.py`'s cycle-0 gate and `gh_pr.run_gh_pr()`'s pre-ship gate were already correctly
ordered (both classify strictly after the state they are gating already exists), so only
`pr_cycle.py` needed this restructuring.

**A resolvable `base_branch` is required to tell "neither" from "can't tell".** A git failure on
any one of the three diff commands above (not a repo, `base_branch` unreachable) contributes an
empty set rather than raising, and an empty `changed` set is exactly what a genuine "nothing
changed" diff also produces — indistinguishable without a separate check.
`_base_ref_resolvable(workdir, base_branch)` (`git rev-parse --verify --quiet`) answers "can this
question even be asked here" before `classify_change()` trusts an empty diff as `"neither"`; when it
cannot (no `base_branch`, not a real repo, or a ref that does not resolve — the shape of several of
this project's own orchestrate.py test doubles, which reuse a bare, non-git `tmp_path` for speed),
`classify_change()` falls back to `"source"`, the same safe default an absent `base_branch` uses:
an unnecessary `ci.fast`/`ci.full` run costs time, a silently skipped one risks a broken commit
surviving. Getting this wrong first regressed two existing cycle-0 CI tests (`ci.fast: "false"`
configured, expected to block, silently no-opped instead) before `_base_ref_resolvable()` was added.

**This repo's own `ci.doc`.** `.reasona/reasona.yaml` sets `ci.doc` to
`npx --yes markdownlint-cli2 '**/*.md'`, config governed by the new `.markdownlint-cli2.jsonc` at
the repo root. That config turns off `MD004`/`MD012`/`MD013`/`MD022`/`MD025`/`MD031`/`MD032`/
`MD033`/`MD038`/`MD040`/`MD041`/`MD046`/`MD060` — not because those rules are wrong, but because
this repo's existing docs (long prose lines, unlabeled code fences, mixed list markers) already
violate every one of them; leaving them on would fail `ci.doc` on pre-existing content the moment
any markdown-only PR touched a file near one, rather than on anything the PR itself introduced.

## 4. Directory structure

```
reasona/
├── docs/ARCHITECTURE.md      this document
├── .legacy/legacy.yaml project config (model_fallback deliberately constrained, role_model_policy) — UNTRACKED, generated from
│                             .reasona/legacy-template.yaml on every run (§3.15); placed here because it's the spot
│                             find_seed_file() checks first (§3.5.3)
├── .reasona/legacy-template.yaml  the committed half of the pair above — hand-maintained source, and the example an operator
│                             copies to ~/.reasona/legacy-template.yaml
├── .reasona/reasona.yaml     model_config layer, `dev-models:` key -- `reasona/plan/` uses the SAME file's `plan-models:` key (Appendix A)
├── reasona/
│   ├── cli.py                the actual `reasona` executable entry point ([project.scripts]) — the only place flags are actually entered
│   ├── plan_compile.py       plan document → legacy plan.yaml compiler (dev's cycle-0 step, `only_index` for a single unit, workdir anchoring) (§3.11.2)
│   ├── orchestrate.py        plan-unit execution — worktree creation, per-unit cycle-0 dispatch, dependency order, per-unit profiles (§3.11, §3.11.1)
│   ├── worktree.py           one git worktree per PR unit, from before cycle-0 through squash-merge/cleanup (§3.11.1)
│   ├── pr_cycle.py           reproduces worker.md — deterministic develop → review → bug+compliance scan driver (§3.5.4)
│   ├── legacy_dispatch.py 1-step plan.yaml + `legacy run` — one synchronous role dispatch (§3.10)
│   ├── acceptance.py         executable acceptance criteria — runs the manifest's acceptance: deterministically right before merge (§3.7.3)
│   ├── structure_gate.py     structural judgment — file size, duplication, dependency direction, public-API growth (§3.7.2)
│   ├── ship_gate.py          the single pre-merge verdict — review AND acceptance, logical AND; called FROM final_phase, with its own bounded dev-fix loop (§3.7.8, §3.9.4, §3.9.5)
│   ├── final_phase.py        gh check → final phase (sync ↔ conflict-fix → conditional final_audit → ship_gate ↔ acceptance-fix, re-verified as a round) → gh-pr → gh-review → squash-merge (§3.9, §3.12, §3.13)
│   ├── gh_pr.py               `/gh-pr` port — issue → branch rename → push+create PR → structural validate/repair (§3.12)
│   ├── gh_review_watch.py     `/gh-review`'s watcher ported near-verbatim — CI/compliance/bugbot GraphQL snapshot + classify (§3.13)
│   ├── gh_review.py           `/gh-review`'s auto-fix loop — dispatch dev against actionable signals, one push per cycle, budget-bounded (§3.13)
│   ├── cycles_log.py         per-cycle finding measurement (.reasona/log/cycles.jsonl) — the basis for attribution measurement (§3.7.6)
│   ├── cycles_query.py       attribution/budget/AC-coverage queries — turns the log into judgment (§3.7.9)
│   ├── memory.py             per-repo prior-observation notes generated from cycles.jsonl, file-scoped retrieval (§3.7.7)
│   ├── prompt_profile.py     per-unit profile resolution + three-layer prompt lookup (§3.5.4, §3.7.10)
│   ├── model_config.py       the per-role model priority chain (flag > env > project cfg > global cfg > fallback > default), CONDUCTOR-COLLAPSE audit trail
│   ├── config_file.py        reasona's own two-layer cfg (~/.reasona → <workdir>/.reasona, reasona.yaml)
│   ├── ci_gate.py             local CI gate (ci.fast after every dev fix, ci.full before /gh-pr, ci.doc replaces either for markdown-only units) — B-5, §3.14.10, §3.40
│   ├── open_decisions.py      the Open Decisions Gate — refuses an undecided plan entry before dispatch — B-1, §3.14.10
│   ├── legacy_config.py   regenerates the target repo's .legacy/legacy.yaml from its template every run + role_model_policy sync (§3.5.3, §3.15)
│   ├── finding_adapter.py    parser for the `||` text contract + the external-skill KV contract (`parse_kv_contract`)
│   ├── cycle_gate.py         result-invariant verification (inherited from dev-ralf's cycle_gate.py)
│   ├── gate_check.py         the completion_signals(test_passes) entry point — merge/no-merge decision
│   ├── squash.py             squash-message builder + guard
│   ├── ledger.py             per-plan, per-unit resume state (§3.11.3)
│   ├── _shell.py             the one subprocess-run helper every git/gh-calling module shares
│   ├── plugin.py             pluggy hookimpl (on_pre_task_create, on_agent_spawned)
│   ├── adapters/
│   │   ├── ocr.py            OcrAdapter — registered via the legacy.adapters entry point
│   │   └── omp.py            OmpAdapter — registered via the legacy.adapters entry point (shared by run-plan AND make-plan)
│   └── plan/                 the former standalone reasona-plan, merged in whole (Appendix A) — `reasona make-plan`
│       ├── orchestrate.py    dev↔review(s)↔final-audit convergence loop over ONE plan document (no PR units, no worktrees per unit)
│       ├── roles.py          prompt builders (file-based templates) + RESULT-block parsers
│       ├── report.py / state.py / parse_plan.py / check_plan.py / finding_key.py / format_gate.py
│       ├── model_config.py   plan's own 3-role resolver (dev/review/final_audit), separate defaults/env namespace from reasona/model_config.py
│       └── reference/        packaged plan-format.md + prompts/rust-plan/*.md (force-included in the wheel)
├── pyproject.toml
└── tests/
    └── plan/                 tests for reasona/plan/ — mirrors its module layout 1:1
```

## Appendix A: reasona-plan merged into this package (`reasona/plan/`)

`reasona-plan` (the `plan-ralf` successor, the upstream PRD/plan-authoring layer this project
consumes) started as a separate installable package/repository because it could not import this
one. Both projects' own `config_file.py`/`legacy_config.py` were designed from day one to share
`~/.reasona/reasona.yaml` (`dev-models:`/`plan-models:` namespaced siblings, same file) and
`.reasona/log/{dev,plan}/` (same top-level boundary, tool-name-segmented). Merged into this package
so `reasona run-plan` and `reasona make-plan` (the former `reasona-plan run`) are one
installed CLI, one test suite, one architecture doc.

**What changed mechanically**: `reasona_plan/`'s 17 modules moved under `reasona/plan/`
(import paths rewritten `reasona_plan.*` → `reasona.plan.*`). `config_file.py`,
`legacy_dispatch.py`, and `legacy_config.py` were genuinely unified (deleted from
`reasona/plan/`, not duplicated) rather than moved, since reading them side by side confirmed
they were functionally identical modulo one role-name mapping:

- `config_file.model_for(role, cfg, *, models_key="dev-models")` gained the `models_key` parameter;
  `reasona.plan.model_config` passes `models_key="plan-models"` explicitly, every dev call site
  keeps the default and is unaffected.
- `legacy_config.sync_role_model_policy(legacy_yaml_path, resolved, *, role_map=
  LEGACY_ROLE_TO_PRIMARY_CONFIG_ROLE)` gained the `role_map` parameter for the same reason:
  it previously hardcoded dev's own the former framework-role→config-role translation internally, which could
  not represent plan's disjoint role set. `reasona.plan.orchestrate` now passes its own
  `PLAN_LEGACY_ROLE_TO_CONFIG_ROLE = {"dev": "dev", "plan_reviewer": "review"}`.
- **`reasona-plan`'s own the former framework review role was renamed `reviewer` → `plan_reviewer`.**
  `role_model_policy` maps ONE the former framework role name to ONE YAML block; reasona's own `review`
  role already occupies the `reviewer` key. Sharing it between two tools that could resolve to
  different adapters would make each tool's own sync silently clobber the other's the moment they
  ever diverged (they happened to already agree, `claude` both places, which is exactly the kind of
  coincidence that hides a real design bug until it doesn't). `plan_reviewer` is a new, disjoint
  the former framework role name — reasona-plan's own `orchestrate.dispatch_role()` calls now dispatch
  `role="plan_reviewer"` instead of `role="reviewer"`, and the committed `.reasona/
  legacy-template.yaml`'s `role_model_policy` carries both `reviewer:` (reasona's own) and
  `plan_reviewer:` (this) as separate blocks.
- `model_config.py` (7 dev roles vs. 3 plan roles, different env-var namespaces,
  `LEGACY_ROLE_TO_PRIMARY_CONFIG_ROLE` vs. `PLAN_LEGACY_ROLE_TO_CONFIG_ROLE`) and
  `prompt_profile.py` (different default profile, `rust-dev` vs. `rust-plan`) stayed genuinely
  separate — different role vocabularies, no shared behavior to unify.
- `adapters/omp.py` unified the same way `config_file.py` did — the two `OmpAdapter` classes were
  byte-identical except docstring project-name text.
- `cli.py` was NOT moved. `reasona/cli.py` gained a `make-plan` subparser
  (`_cmd_make_plan()`) mirroring the former standalone `reasona-plan run` subcommand's arguments
  one-for-one; the standalone `reasona_plan.cli` module (and its own `main()`/`build_parser()`)
  no longer exists.

**What stayed exactly as designed**: `reasona.plan.orchestrate.paths_for()` still roots runtime
state at `<workdir>/.reasona/log/plan/<plan_name>/`, disjoint from `reasona.ledger`'s own
`.reasona/log/dev/<plan>/<pr>/` — nothing about the merge changed where either tool's state lives,
only that both now ship from the same package.

The sections below are reasona-plan's own architecture history, preserved as written (module paths
in that history still read `reasona_plan/...` — historical record of what was true when each
decision was made, not a claim about where the code lives today; see the directory tree above for
the current layout).

### A.0 What this document is

A record of the design decisions made while porting the `plan-ralf` Claude Code skill
(`~/repository/target-dev-plugins/plugins/dev/skills/plan-ralf/`) into this deterministic Python CLI,
and why. It follows the same shape this document's own §0-§4 use: a numbered log of confirmed
decisions/findings. Several decisions are "reuse X, because reasona already proved it" rather
than independent design.

### A.1 Bootstrap: reuse reasona's simplifications, don't re-derive them

`reasona` already ported `dev-ralf`'s raw external-CLI dispatch (`run.py` + Monitor + PTY +
session `--resume`) into a batch `legacy run <one-step-plan.yaml>` call
(`reasona/legacy_dispatch.py`). That module's own docstring documents the measurement that
justified it: bootstrap is ~1% of a role's runtime, and the raw-CLI machinery it replaced carried
three real defects (a spawner that never came up, an orchestrator that self-stopped on quiescence, a
completion-detection path that raised on a non-serializable field). This project reused that same
module structure near-verbatim (`reasona_plan/legacy_dispatch.py`) rather than re-evaluating
raw-CLI dispatch from scratch — the tradeoff already proved out for one product in this family, and
plan-ralf's roles (dev/review/final_audit) are the same shape of "one role, one prompt, one
artifact" as dev-ralf's.

#### A.1.1 What batch dispatch costs plan-ralf specifically: session reuse

dev-ralf/plan-ralf's own dispatch design relies on `--resume`/session ids so a role can be
re-dispatched cheaply on a later cycle, remembering its own prior turns. `legacy run` has no
session to resume — every dispatch is a fresh process (same as reasona's own role dispatch).
This matters more for plan-ralf than for dev-ralf, because plan-ralf's **confirm+regression mode**
(roles.md) explicitly depends on a reviewer/final-audit role "remembering" its own prior findings so
it does not re-scan a whole plan from scratch every cycle (measured in plan-ralf's own
`reference/rationale.md`: a fresh final review timed out; the same final **resumed** returned PASS
in 213s).

The fix carries no runtime cost: roles.md's own templates already state the confirm+regression rule
to the role **in words**, handing it "your own prior findings + the dev's last CHANGES" as prompt
text rather than relying on the model recalling its own history. `reasona_plan/roles.py`'s prompt
builders (`review_prompt`, `final_review_prompt`) do exactly this — `state.py` persists each
reviewer's last VERDICT+BLOCKING (and the dev's last CHANGES) across cycles, and the next cycle's
prompt embeds that text explicitly. A fresh dispatch with the right context in the prompt behaves
the same as a resumed session for this purpose; the only thing genuinely lost is the token cost of
restating that context every cycle, which the same tradeoff reasona already made for dev-ralf's
own roles.

### A.2 The artifact-file handoff convention, extended to RESULT blocks

reasona's `pr_cycle.py` convention: "the role's actual output is the artifact file, never the
dispatch return value" — for a dev-ralf role, that artifact is a code diff on disk. plan-ralf's
`dev`/`consolidate` roles have the same shape (the plan file, edited in place, is the artifact). Its
`review`/`final_audit` roles have **no file edit at all** — their entire output is the
machine-parseable RESULT block (`VERDICT: PASS|FAIL` + BLOCKING/NON_BLOCKING). Trusting `legacy
run`'s own summarised return text for that block is not safe (the former framework's own summarisation is not
guaranteed to preserve an exact multi-line block verbatim), so every prompt in `roles.py` explicitly
instructs the role to **write its RESULT to a named file**, and `orchestrate.dispatch_role()` reads
that file back after the dispatch returns — the same "artifact is truth, not the return value"
principle, just applied to a text block instead of a diff.

### A.3 `config_file.py` shares reasona's `reasona.yaml`, not a new file

`reasona/config_file.py`'s own docstring already reserved a `plan-models:` top-level key in the
shared `~/.reasona/reasona.yaml` / `<workdir>/.reasona/reasona.yaml` file, next to its own
`dev-models:` key, explicitly for this project. `reasona_plan/config_file.py` was the first real
consumer of that reservation: same `GLOBAL_CONFIG_PATH`, same project-config path convention,
different top-level key. (Post-merge: this is now literally the same FILE, `config_file.py`
itself — see the merge summary above.)

### A.4 Escalation overflow counts `escalated`, never `entries`

plan-ralf's `reference/rationale.md` records a measured false-positive: a well-authored, cleanly
converged plan can legitimately carry several open decisions (external gates, promotions, config
choices) with **zero** escalations — a healthy plan surfaces decisions, it does not necessarily get
mechanically/semantically stuck on any of them. An escalation specifically marks a place where the
convergence loop got stuck (recurring finding, reviewer conflict, final<->reviewer oscillation, or
the code-detail treadmill boundary) — a fundamentally different signal from "the plan has open
questions for a human". `report.py`'s escalation-overflow warning is gated on `check_plan`'s
`open_decisions.escalated` count specifically (`report.render()`), never `open_decisions.entries` —
counting raw entries would tell a clean, well-decomposed plan with six ordinary open decisions and
zero escalations that it "needs re-work", which is exactly the false alarm plan-ralf's own
rationale.md warns against.

### A.5 Convergence & escalation policy — implementation notes

SKILL.md's four non-convergence modes and where `orchestrate.py` detects each (see that module's own
docstring table for the summary — this section adds the "why" for two non-obvious choices):

- **Recurrence and final<->reviewer oscillation share one detector.** `finding_key.recur()` does not
  filter by `phase` when scanning `cycles.jsonl` — it matches by scope + Jaccard similarity across
  every record regardless of whether it came from a `review` or `final` phase entry. That means a
  key that FAILed in a review cycle and then FAILed again in the final audit scores the same
  "recurrence" as a key that FAILed twice in the review phase. This is not an approximation of two
  separate mechanisms — plan-ralf's own SKILL.md table lists them as distinct *modes* (different
  narrative), but the *mechanical signal* is the same edit-invariant key re-appearing, so one
  detector legitimately covers both. The one record it skips is the finding's own: `review_all()`
  and `final_review()` log a cycle before `_tag_recurrence()` looks it up, so `recur()` takes the
  `(cycle, phase)` being judged and ignores that record. Without the skip every finding matched
  itself and escalated on first sight — measured on plan 07 (2026-09-15), 40 of 41 findings, each
  turned into an undecided Open decision.
- **A finding about an open decision is keyed by the decision, not by its wording.** A reviewer that
  asks for an operator choice restates the ask every cycle, against a document that has meanwhile
  grown another escalation entry, and the `[key: ...]` names it cites are inline code, which
  `tokens()` strips. Measured on plan 07 (2026-09-16): one such ask ran for six cycles, its
  rewordings scoring 0.14 to 0.52 Jaccard, so escalation drop — exact key equality — missed every
  re-raise and the run ended at `max_cycles` with five duplicate Open-decision entries the dev had
  added, one per cycle. A finding whose plan line falls inside `## Open decisions (human)` and which
  names entries therefore gets scope `decision` and the key `decision|<key>+<key>`
  (`open_decisions.decision_keys_cited()`), and `finding_key.covered_by_escalated()` treats a
  re-raise naming a SUBSET of an escalated entry's keys as already escalated. Naming a key outside
  that set is not covered: it carries something the human has not seen. Replayed over that run's
  `cycles.jsonl`, five of the six re-raises drop.
- **Code-scope demotion runs on every finding, not just cycle >= 1 obviously code-scoped ones**,
  because a finding's scope (`repo`/`pr`/`plan-level`) is only knowable AFTER
  `finding_key.make_key()` resolves it — the reviewer's own BLOCKING line does not self-report
  scope. `_tag_recurrence()` therefore recomputes the key for every finding it touches rather than
  trusting a scope decided earlier in the pipeline, so it behaves correctly regardless of which
  phase produced the finding list.

### A.6 What was deliberately NOT ported

- `tools/run.py`'s PTY/pgid/process-tree/leaked-fd-drain machinery — pure dispatch plumbing that
  `legacy_dispatch.py`'s `subprocess.run(..., timeout=...)` call already subsumes (a `legacy
  run` invocation is not a long-lived TUI process the way a raw `claude -p --output-format
  stream-json` session is).
- `tools/render_claude.jq` — live stream-json rendering for a Monitor watching a raw CLI's stdout.
  There is no raw per-event stream to render once `legacy run` owns the dispatch; the role's
  result is read back from the artifact file after the dispatch completes, not observed live.
- Per-role CREDIT-BURN / rate-limit-object detection (dispatch.md's `"status":"allowed"` vs.
  `overageStatus` telemetry parsing) — that detection reads raw stream-json events a specific CLI
  tool emits, which `legacy run` does not surface at this layer. reasona's own
  `legacy_dispatch.py` does not replicate this either; a dispatch failure here surfaces as a
  non-zero `legacy run` exit code or a missing/unparseable result artifact, handled generically
  rather than classified into "real exhaustion" vs. "healthy telemetry".

### A.8 Source-level review — confirmed gaps closed

A source-level review (against plan-ralf's SKILL.md/roles.md/rationale.md directly, not against this
project's own tests) found several places where the initial port's implementation diverged from the
policy it claimed to implement. Recorded here in the reasona style: what was wrong, why it
mattered, and what changed. Grades follow the review's own severity split.

#### A.8.1 Grade A — policies that were implemented but structurally could not fire

**A-1. Final<->reviewer oscillation could never be detected (key mismatch).** `final_review()`
originally logged findings to `cycles.jsonl` as `[{"desc": b} for b in r.blocking]` -- no `ref`.
`finding_key.make_key()` resolves scope from `ref`; without one, a repo-scoped finding
(`crates/target-core/src/verdict.rs:88 — ...`) got logged as `plan-level` instead of `repo`.
`review_all()`, by contrast, already extracted `ref` via `_parse_finding()` before logging. The SAME
finding therefore got two different scopes depending on which phase raised it, and
`finding_key.recur()` skips a candidate the instant its scope disagrees with a logged record's -- so
a key that FAILed in review and then FAILed again in the final audit could never match its own
earlier record. **Fixed:** `final_review()` now runs every BLOCKING line through the same
`_parse_finding()` review_all() uses before logging, so both phases key identically.

**A-2. The code-detail treadmill boundary could never be reached.** `review_all()` demoted cycle>=1
repo-scoped findings to NON_BLOCKING (policy P) BEFORE calling `finding_key.append_cycle()`, so only
the surviving (non-repo, or REGRESSION-tagged) findings were ever written to `cycles.jsonl`.
`finding_key.codedepth()` detects the treadmill by reading that same log for >=2 consecutive cycles
dominated by NEW repo-scoped BLOCKING -- a signal that, by construction, could never appear once
demoted findings stopped being logged at all. **Fixed:** `review_all()` now logs the
post-escalation-drop, PRE-demotion set (`after_drop`); demotion still governs the verdict/dev-fix set
(`kept`) but no longer hides the signal from the detector whose entire job is to watch for exactly
this pattern.

**A-3. Escalation drop trusted only the run's own self-report.** `_effective_escalated_keys()`
(formerly the escalation-drop check) read only `state.escalated_keys`, populated exclusively by
parsing the dev's own `ESCALATED:` RESULT field. SKILL.md's "State & recovery" names the PLAN FILE's
`## Open decisions (human)` `[key: ...]` tags as the durable truth, not the run's ledger. Two real
failure modes followed: a lost/corrupt `state.json` resurrected an already-escalated finding on
resume, and a dev that wrote the Open-decisions entry correctly but omitted the `ESCALATED:` field
(nothing enforces that field matches what was actually written to the plan) left the same finding
re-raised as BLOCKING every subsequent cycle -- the exact failure mode `finding_key.py`'s own module
docstring names as what "let the tool derive it" is meant to prevent, recurring one layer up.
**Fixed:** `_plan_escalated_keys()` re-parses the plan file's own `open_decisions.keys` (via
`check_plan.check()`) every cycle and unions it with `state.escalated_keys` before any
escalation-drop or recurrence check.

#### A.8.2 Grade B — control-flow gaps against SKILL.md's own error table

- **B-1 (advisories dropped).** SKILL.md: a format-gate advisory is "a candidate for the next
  DEV_FIX", not merely something to print in the Report. `_advisory_findings()` now appends each
  advisory to the dev-fix blocking list, tagged `ADVISORY` (never counted toward the verdict, never
  logged to `cycles.jsonl` -- it is context, not a finding).
- **B-2/B-3 (dev RESULT FAIL wasn't retried before ABORT in two paths).** SKILL.md's error table
  applies "re-dispatch once; still FAIL -> ABORT" to EVERY dev dispatch. The consolidation pass and
  `_drive_format_gate()`'s format-only fixes both skipped straight to ABORT (or, for
  `_drive_format_gate`, didn't check `dr.result` at all and just kept re-running the gate against an
  unfixed plan). Both now retry once before raising `AbortRun`, same as the main blocking-fix path
  already did.
- **B-4 (concurrent reviewers could race each other's teardown).** See
  `orchestrate._make_reviewer_worktree()`'s own docstring for the full mechanism -- summary:
  `legacy run` doesn't propagate `--port` to its own subprocess and leaves its server detached, so
  `legacy stop` in one reviewer's `finally` clause could reap a still-running sibling's server
  when N>1 reviewers shared one `cwd`. Concurrent `review_all()` dispatch now gives each reviewer its
  own throwaway `git worktree` (git repos only; a non-git `--workdir` falls back to sequential
  dispatch rather than trusting an unisolated race).
- **B-5 (a dispatch failure was indistinguishable from "wrote nothing").** `dispatch_role()`
  discarded `run_plan_file()`'s `DispatchResult` entirely. It now retries once on a non-zero exit
  with no artifact, and if the artifact still doesn't exist, returns `[dispatch failed] exit=<n>
  stderr_tail=<...>` instead of an empty string -- `parse_review_result`'s unparseable fallback still
  fires (correctly), but the reason is now visible in logs/reports instead of silently absent.
- **B-6 (NON_BLOCKING was overwritten every cycle, not accumulated).**
  `state.unaddressed_non_blocking` is now a running union across the whole run (`orchestrate.run()`),
  not a per-cycle snapshot -- and also folds in code-scope-demoted findings (SKILL.md item F's other
  half), which previously had nowhere to surface at all once demoted.
- **B-7 (`append_cycle`'s `unkeyable` warning was silently dropped).** `review_all()`/
  `final_review()` now propagate that warning into `RunResult.warnings` when a finding's description
  tokenizes to nothing.

#### A.8.3 Grade C — reporting and error-handling gaps

`report.py` now prints per-reviewer final verdicts and the consolidation before/after summary (both
were computed and stored but never rendered); renders each Open-decisions entry's
`Options`/`Default if unresolved`/`decided` lines plus a note when `decided:` is absent (reasona
refuses to start on an undecided entry); measures escalation overflow against
`state.total_blocking_raised` -- ALL BLOCKING raised across the run, not `open_decisions.entries`
(§A.4 already covered why the denominator must not be the raw entry count; this closes the same gap
for the OTHER operand, which was also wrong); reads `INCOMPLETE`'s remaining BLOCKING from
`state.last_blocking` (whichever phase most recently produced it) instead of `final_last_blocking`
alone, which stayed empty for a run that exhausted `max_cycles` inside the review phase; and echoes
the run's actual `--dev`/`--review`/`--final-audit`/`--max-cycles` flags in the re-run command.
`orchestrate.run()` also now checks the plan file exists before touching it, aborting cleanly
(SKILL.md: "File missing -> abort") instead of letting `shutil.copy()`'s `FileNotFoundError`
propagate as a traceback.

#### A.8.4 Prompt fidelity and the move to file-based templates

The initial port compressed roles.md's prompt templates into short Python f-strings, dropping detail
roles.md carries for a REASON (measured false-positive/infinite-loop prevention, not padding) -- the
omission-hunt's five subtypes, the four in-scope reconcile checks' individual evidence requirements,
the `MEASUREMENTS ARE NEVER BLOCKING` paragraph, the Open-decisions "section is EXPECTED, not a
stub" clarification, the security-sensitive-info detection patterns and non-destructive-fix guidance,
confirm+regression's "restate once, then escalate" rule and its explicit ban on drilling into
adjacent code, the consolidate merge procedure's edge-reassignment detail, the dev-fix
drift-discipline (i)-(iv) rules, and (the most consequential loss -- not a compression but a missing
POLICY half) the dev-fix prompt's own escalation-avoidance-audit warning: "NEVER escalate a real
format/completeness/reconcile defect to dodge fixing it -- the final review audits this." That line
is the dev-side half of policy J; without it in the prompt, nothing tells the dev the final review
will check for exactly this dodge.

**Fixed two ways.** First, every prompt was rewritten back to full fidelity against roles.md,
restoring all of the above. Second, and independently of the fidelity fix, the prompt TEXT was moved
out of Python string literals entirely into `reference/prompts/<profile>/*.md` (`string.Template`
placeholders, filled by `roles.py`), resolved through the same project-then-global-then-packaged
chain `prompt_profile.py` implements -- mirroring reasona's own prompt-profile pattern, so a
target repo (or an operator) can override any role's prompt without editing this project's source.
See `prompt_profile.py`'s own module docstring for why the DEFAULT profile is named `rust-plan`, not
`generic` (reasona's own default profile name): both projects share one `.reasona/prompts/` tree
and both ship a role called `review`; had this project's default profile also been named `generic`,
resolution would have silently found `~/.reasona/prompts/generic/review.md` on any machine that
already ran reasona's own setup instructions -- which is dev-ralf's *code*-review prompt, not
plan-ralf's *plan*-review prompt. That collision was caught before shipping, not after, by checking
this exact machine's `~/.reasona/prompts/generic/` during development and finding the file already
there.

**A first fix used a `reasona-plan/` product-namespace directory segment instead of a distinct
default profile name** (`.reasona/prompts/reasona-plan/<profile>/<role>.md`); that was replaced with
the current, simpler shape (`.reasona/prompts/<profile>/<role>.md`, `DEFAULT_PROFILE = "rust-plan"`)
on request, since a single well-chosen default profile name achieves the same disjointness without
an extra directory level. One consequence worth naming: resolution now navigates the packaged tree
via `Traversable.joinpath(profile, ...)` rather than importing `reasona_plan.reference.prompts.
<profile>` as a dotted submodule, because `rust-plan` (like any profile name containing `-`) is not a
legal Python identifier and could never be part of an import path.

#### A.8.5 A second-round review found A-2's detection fix was only half the policy

A follow-up source-level review confirmed §A.8.1's A-2 fix closed the DETECTION half of the
code-detail treadmill policy (`boundary_reached` could now actually turn `true`) but found the ACTION
half never fired.

**A-2 continued. `boundary_reached` was detected but never dispatched.** `orchestrate.run()` called
`_collapse_codedepth(blocking)`, where `blocking` is `review.blocking` (`kept` -- the POST-demotion
set). By the cycle `boundary_reached` can turn true (cycle >= 1), every repo-scoped finding has
already been demoted out of `kept`, so `_collapse_codedepth()` always found zero repo-scoped findings
to collapse and returned its input unchanged -- SKILL.md's "collapse ALL remaining repo-scoped
BLOCKING into ONE `## Open decisions (human)` entry" never produced that entry. The human never saw
the deferral, the dev never received it, and nothing recorded that residual code-level concerns had
been handed off to `/dev-ralf`'s per-PR review. **Fixed:** the boundary check now collapses `blocking
+ review.demoted` (the CURRENT cycle's demoted repo-scoped findings, restored), not `blocking` alone.

**N-2 (new). No "fires once per run" guard.** SKILL.md's own boundary-policy sentence ends "Fires
once per run" -- once fixed, a run that keeps drilling past the boundary would otherwise re-collapse
and re-append a fresh deferral entry every remaining cycle. **Fixed:** `state.State.
codedepth_deferred` (a new field) gates the collapse to the first cycle it fires; every subsequent
cycle with `boundary_reached: true` skips the collapse instead of repeating it.

**N-1 (new). Escalation drop's key set was wider than SKILL.md scopes it.**
`_plan_escalated_keys()` read `open_decisions.keys` -- every `[key: ...]` tag in the plan's `##
Open decisions (human)` section, regardless of whether that entry carries an `escalated:` tag.
SKILL.md scopes escalation drop to `escalated: ... [key: ...]` entries specifically; a plain human
decision that happens to carry its own `[key: ...]` (e.g. a repo-scoped path with no line number,
which collides with a possible `recur()` key) would have been silently treated as already-escalated.
Real-world collision risk was low (a human-written slug rarely takes the literal
`plan-level|...`/`PR-<n>|...`/`path[:line]` key shape), but the gap was real. **Fixed:**
`check_plan._open_decisions()` now returns a separate `escalated_keys` list (only blocks where
`escalated:` matched), and `_plan_escalated_keys()` reads that field instead of the unfiltered
`keys`.

### A.10 `legacy_config.py` — a new port, not present in the initial build

The initial build had no `legacy.yaml` handling at all: `orchestrate.run()` dispatched straight
into `legacy_dispatch`, silently depending on whatever `legacy.yaml` already sat in `--workdir`
(placed there by reasona, or by an operator) already declaring `role_model_policy` entries for
reasona-plan's own two the former framework roles (`dev`, `reviewer` at the time -- renamed `plan_reviewer`
during the reasona merge, see the merge summary above). `role_model_policy` doubles as
the former framework's task-create ROLE ALLOWLIST (`POST /tasks` returns HTTP 400 for any role absent from it)
-- a repo that only ever ran reasona before (roles `backend`/`reviewer`/`bugbot`/`compliance`/
`final_audit`/`ocr_reviewer`) already covers `reviewer` but NOT `dev`, so the first reasona-plan run
against such a repo would hard-block on `dev`'s very first dispatch (the consolidation pass), with no
clearer signal than a generic role-unavailable error.

This was found while tracing the real incident that produced `reasona.legacy_config`'s own
regeneration fix (this document's own §3.15): the SAME class of staleness applies here, just crossing
between the two sibling tools instead of across a version boundary of one of them. **Fixed** by
porting `reasona.legacy_config` near-verbatim as `reasona_plan/legacy_config.py` (later
unified back into the single `reasona/legacy_config.py` during the merge): `ensure_legacy_
yaml()` regenerates a target repo's `.legacy/legacy.yaml` from its resolved template
(project-local `<workdir>/.reasona/legacy-template.yaml`, then global) on every `run()` call, and
`sync_role_model_policy()` then patches the `dev`/`reviewer` `provider:` values to match what
`model_config.resolve_all()` just resolved. Wired at the top of `orchestrate.run()`, right after
model resolution, before any role is dispatched.

**Role-set difference from reasona's port.** `--review` allows more than one independent
reviewer with potentially different adapters (cross-vendor independence, §A.4); `role_model_policy.
reviewer.provider` can only hold one value, so `sync_role_model_policy()` here takes a `resolved`
dict keyed directly by the former framework role name (`"dev"`, `"reviewer"`) rather than by a config-role
indirection, and `orchestrate.run()` passes `resolved["review_all"][0]` (the first resolved
reviewer) as the `"reviewer"` entry -- correct for the allowlist-membership purpose this incident
depended on (the role's mere presence, not its declared provider), secondary for the
retry-escalation purpose the field otherwise serves. (Post-merge: `sync_role_model_policy()` now
takes an explicit `role_map` parameter instead of a hardcoded translation, and this project's own
`resolved` dict is keyed by CONFIG role name — `"dev"`/`"review"` — same as reasona's own,
translated to `"dev"`/`"plan_reviewer"` via `PLAN_LEGACY_ROLE_TO_CONFIG_ROLE`. See the merge
summary at the top of this appendix.)

**A repo running both reasona and reasona-plan needs ONE project-local `.reasona/
legacy-template.yaml` declaring the union of both role sets** -- each tool's own template only
lists its own roles, and regeneration replaces the file's role list outright rather than merging it
with whatever the other tool last wrote. Post-merge, this is no longer two separate templates an
operator has to reconcile by hand — `reasona`'s own committed `.reasona/legacy-template.yaml`
already carries the union (§4's directory tree above).

### A.11 Runtime state moved from `.tmp/plan-ralf/` to `.reasona/plan/`

`orchestrate.paths_for()` used to root every runtime artifact (`state.json`, `cycles.jsonl`,
`draft.orig.md`, per-role logs) at `<workdir>/.tmp/plan-ralf/<plan_name>/`. Once §A.10's
`legacy_config` port made this project share `<workdir>/.reasona/` with reasona (both tools
now regenerate the SAME `.legacy/legacy.yaml` from a project-local `.reasona/
legacy-template.yaml`), keeping runtime state under a completely different root (`.tmp/` here,
`.reasona/log/` -- now `.reasona/dev/`, see this document's own §3.11.3 -- there) was an unnecessary
second convention for an operator working across both tools to keep straight, on a repo
(`target-repo`) that runs both against the same `--workdir`.

**Fixed**: `paths_for()` now roots at `<workdir>/.reasona/plan/<plan_name>/` (later renamed again to
`.reasona/log/plan/<plan_name>/`, §A.14) -- the tool-name segment (`plan` here, `dev` in
reasona) is what keeps the two tools' state from ever colliding, not a different top-level
directory. This project's own state has no PR-unit sublevel to begin with (the whole plan document is
one dev<->review unit, not decomposed per PR the way reasona's execution is), so it stops one
level shallower than reasona's own layout.

### A.12 Per-reviewer worktrees need their own copy of the the former framework template too

`_make_reviewer_worktree()` (§A.5, B-4) creates a throwaway `git worktree` per
concurrently-dispatched reviewer purely for `legacy run`/`legacy stop` isolation.
`dispatch_role()` runs `legacy run` with `cwd=wt`, not `paths.repo_root` -- the former framework's own
seed-file lookup resolves relative to THAT directory. `.reasona/` is gitignored in every target
repo, so the plain `git worktree add` that creates `wt` never carries `paths.repo_root`'s
`.legacy/legacy.yaml` (or the `.reasona/legacy-template.yaml` it was regenerated from)
across on its own -- the identical class of gap `reasona.worktree._sync_reasona_config()` closes
for reasona's own per-PR-unit worktrees (this document's own §3.16, found via a real incident on
`target-repo`).

**Fixed**: `_make_reviewer_worktree()` now copies `.reasona/legacy-template.yaml` from
`paths.repo_root` into `wt` and calls `legacy_config.ensure_legacy_yaml(wt)` to regenerate
`.legacy/legacy.yaml` + the root symlink there, right after the worktree is created. Narrower
than reasona's fix -- only the template needs copying, not `reasona.yaml`/`prompts/` -- because
`review_prompt()`'s own `prompt_profile.resolve()` call always resolves against `paths.workdir`,
never `wt`; prompt/model config resolution never touches the throwaway directory, only the actual
`legacy run` dispatch does. `final_review()` needs none of this: it never passes `cwd=`, so its
dispatch always runs against `paths.repo_root` directly, which already carries its own regenerated
`.legacy/legacy.yaml` from `orchestrate.run()`'s own top-of-function call.

### A.13 `model_config.write_resolved_config()` removed -- dead code, no caller ever existed

Found while auditing reasona's own equivalent (this document's own §3.17): reasona's version
at least had one real call site, just a poorly-scoped one (single role, overwritten each compile, no
plan/PR/cycle tag). This project's own `write_resolved_config()` had none at all -- grepped the whole
package and test suite, zero callers, zero tests. Removed outright.

### A.14 `.reasona/plan/` renamed to `.reasona/log/plan/`, matching reasona's own `.reasona/log/`

reasona found a real data-loss bug (this document's own §3.18): a PR unit's `cycles.jsonl`/
`.reasona/memory/` were being written inside that unit's own git worktree instead of the top-level
repo, and lost outright when the worktree was deleted on a successful merge. The fix there settled
on `.reasona/log/` as the single named boundary for "anchored to the top-level repo, never copied
into a worktree" -- `.reasona/dev/` became `.reasona/log/dev/`.

This project has no per-PR-unit worktrees and no `cycles.jsonl`/memory equivalent, so the data-loss
bug itself does not apply here -- `_make_reviewer_worktree()`'s throwaway per-reviewer worktrees
(§A.12) are removed right after each dispatch, never holding anything of this project's own that
needs to survive past that. Renamed `.reasona/plan/` to `.reasona/log/plan/` anyway, purely so the
two sibling tools share the same boundary NAME on a repo that runs both (`target-repo`) --
an operator reading this document for what `.reasona/log/` means gets the same answer regardless of
which section they opened first.

### A.15 Ported dev-ralf's `omp` CLI support the same way reasona ported `ocr`

dev-ralf reverted its general external-CLI choice from `kilo` back to `opencode` (`kilo`, adopted to
work around an `opencode --format json` hang, went on to show the identical silent-hang defect in
production despite passing local verification before adoption) and, in the same commit, added `omp`
(Oh My Pi) as a new supported CLI, in both `dev-ralf` and `plan-ralf`'s own `reference/dispatch.md`.

The `opencode`/`kilo` revert itself does not port -- dev-ralf's `reference/dispatch.md` documents a
raw external-CLI dispatch mechanism (its own warmup/session/Monitor management) `legacy_dispatch.
py` replaces entirely with `legacy run` batch calls; the former framework's own adapter layer owns CLI
invocation, not this project. Neither `opencode` nor `kilo` appears anywhere in this project's own
code.

`omp` support DOES port, the same mechanism reasona's own `adapters/ocr.py` already established
(this document's own §3.29 for the full rationale): confirmed absent from the installed the former framework
3.15.1 adapter registry, `reasona_plan/adapters/omp.py` was a new `CLIAdapter` subclass registered
under the `legacy.adapters` entry-point group (unified into `reasona/adapters/omp.py` during
the merge, since the two classes were byte-identical). Deliberately single-shot, never `--resume` --
this project's own dispatch design already establishes that no cross-call session exists here for
ANY adapter to reuse (§A.1.1), so `omp.py` runs `omp` exactly once per spawn with the complete
prompt and never sends `--mode json` or `--resume`.

### A.16 The plan half gets a worktree and a guard -- the reviewer-worktree docstring's retired premise

`make-plan` had neither of the two protections `run-plan`'s own dev half carries -- a disposable
worktree per run, and a guard that reverts a read-only role's stray write (§3.37's table row,
`reasona/agent/worktree_guard.py`). Every role, including the single-reviewer default
configuration, ran directly in the operator's own checkout, and nothing checked what a role left
behind.

**Why: `_make_reviewer_worktree()`'s own docstring.** The one worktree the plan half already had was
per-reviewer, created only when `len(reviewers) > 1 and paths.is_git_repo` -- concurrent reviewers
needed separate directories to dispatch into, not content protection, and the function's own
docstring says so directly: "Reviewers here are read-only, so a worktree is not needed for content
safety -- only to give each concurrent dispatch its own directory to run in." That was a stated
premise, not a derived property, and the dev half had already retired the identical premise for its
own roles: `role_preamble`'s review block tells a reviewer `READ-ONLY. Do not edit, create, or
delete any file in the worktree, and do not commit`, and `worktree_guard.py` exists precisely
because a role told not to write can still write. The plan half's exposure was sharper than the dev
half's, because the artifact under review IS the file being edited -- a reviewer that "helpfully"
fixes a sentence it flags as self-contradictory changes the document it is judging, the next dev
cycle sees a document it did not write, and the change is attributed to nobody.

**Fix, in the order it had to land.** A guard that reverts with `git reset --hard` is only safe
against a disposable tree holding nothing but this run's own work -- pointing it at the operator's
own checkout, which can carry unrelated local work, would make a guard trip destructive rather than
protective. So the worktree had to exist before the guard could be added:

- PR 1 (`reasona/worktree.py`) added `ensure_run_worktree()`/`remove_run_worktree()` as a
  sibling pair to `ensure_unit_worktree()` over the same shared internals
  (`_create_worktree_or_raise()`, `_remove_worktree()`), keyed by plan name plus a
  `RunSegment` member the caller names explicitly (`RunSegment.MAKE` here) -- `make-plan`
  has no PR units to key a stage on, and that segment keeps a run worktree's path/branch
  from colliding with a unit worktree that happens to share the plan's name (this module's
  own top-of-file docstring, and `ensure_run_worktree()`'s own). §3.57 has the account of
  why a `RunSegment` member, not a hardcoded path -- `ship-plan`'s own `RunSegment.SHIP` is
  what the enum was generalized for.
- PR 2 (`reasona/plan/orchestrate.py`) made `setup()` create or reuse that worktree and
  redirect `RunPaths.plan_file`/`dispatch_role()`'s default `cwd` into it, branched the per-reviewer
  throwaway worktrees off it instead of off the checkout, and settled `plan-delivery` (i): copy the
  finished document back over the operator's file on `CONVERGED` only (`_finish_converged()`), never
  on `INCOMPLETE`/`ABORT` -- leaving the operator's file untouched on an unfinished run is half of
  what the worktree buys, and the worktree is kept (with its path reported) exactly then, so a
  resumed run continues the in-progress revision instead of restarting.
- PR 3 applied `worktree_guard` -- unmodified -- to the plan half's read-only roles, `plan_reviewer`
  and `final_audit`. `capture()`/`enforce()` take no role parameter at all
  (`reasona/agent/worktree_guard.py`), so `dev` is exempt structurally, not by passing a
  write-allowed set into the module the way `role_may_write()` gates the dev half's own callers: PR 3
  wraps only the `review_all()`/`final_review()` steps in the guard's snapshot/check pair and never
  wraps `dev_fix()`/`consolidate()` at all, so `dev`'s own edits are never inside the guarded window
  to begin with (`tests/plan/test_orchestrate.py`'s
  `test_dev_role_edits_and_commits_are_never_guarded` covers exactly this). It wraps a STEP, not a
  dispatch -- one snapshot before the whole concurrent reviewer batch and
  one check after every reviewer has returned, `final_audit` getting its own pair as a single-role
  step -- for the same reason §3.37's table row and `reasona/agent/worktree_guard.py`'s own
  docstring already state: with N roles sharing one worktree there is no way to attribute a
  mid-batch write to one of them. A trip reverts with `git reset
  --hard <captured HEAD>` then `git clean -fd` (never `-x`/`-X`) and produces no Finding: unlike the
  dev half's `_mark_guard_tripped()`, which overwrites every role result with a bare
  `RoleStatus.INCONCLUSIVE`, the plan half assigns no `RoleStatus` to a trip at all -- it discards
  whatever the whole step's roles reported and retries the step within the same three-attempt budget
  an ordinary unparseable RESULT block already gets (`MAX_GUARD_RETRIES == MAX_INCONCLUSIVE_RETRIES`),
  aborting the run on exhaustion.
- On a non-git target there is no worktree and no `reset --hard` to revert with, so the guard
  narrows instead of disappearing (`nongit-fallback`, decided (i)): it hashes the plan document's own
  bytes before and after each read-only step and restores it from a copy captured at dispatch
  time on a mismatch (`_PlanHashState`, `_guard_capture()`/`_guard_enforce()`), reverting nothing
  else. The same narrower path also covers two git-target cases where a `git status` comparison
  cannot be trusted: the run worktree already dirty before the step (an uncommitted dev edit a
  reviewer's stray edit on top of would not change the porcelain output for), and `setup()`'s own
  worktree-creation-failure fallback, where `paths.worktree` aliases the operator's checkout and
  there is no disposable tree to reset. `docs/INSTALL.md` §7.1 has the operator-facing version of all
  of this.

**Divergence from `plan-ralf`, and why it closed.** `plan-ralf`'s SKILL.md stated "No hooks, no
worktrees" at the time this plan (`docs/plans/01-3-make-plan-worktree.md`) was authored -- the same
gap, not a divergence this project introduced. A request went to `target-dev-plugins` for `plan-ralf` to
get worktrees and a guard scoped to them, shaped as two stages matching `make-plan`'s own two
open-decision answers: a plan-file-scoped content-hash check while it had no worktrees yet (the same
shape `nongit-fallback` (i) settled on here), and the full worktree-based guard once it gained them.
That request landed upstream before this PR was written: `08084cc` ("feat(dev-ralf,plan-ralf): add a
deterministic worktree guard for read-only roles, bump to 0.25.0") gave `plan-ralf` both a worktree
(`$worktree_path`, cut from `HEAD`, every role dispatching inside it) and `tools/worktree_guard.py`
wrapping every `review[N]`/`final` step -- byte-identical to `dev-ralf`'s own copy; `5e82c5a`
("fix(plan-ralf): copy out only on CONVERGED, add a non-git fallback guard, bump to 0.25.2") added the
file-hash fallback for a `plan_src` outside a git repository. A later reader comparing the two tools
should find this as two independent implementations of the same design landing around the same time,
not a gap one tool closed while the other was left open.

### The fourth dispatch point this section did not name

The gate is dispatched wherever a fix commits, and this section originally enumerated three:
`pr_cycle._run_dev_fix()`'s review and scan loops, and `orchestrate`'s cycle-0. It missed
`final_phase.run_final_audit()`'s own fix loop, which passed `ci_fast_command` alone and neither
`ci_doc_command` nor a base to classify against.

The omission was invisible because it fails safe. `classify_change()` given no base returns `"source"`
(§3.41's `_base_ref_resolvable()` guard, correct there and load-bearing here for the wrong reason), so
the audit always picked `ci.fast`. Nothing broke; a markdown-only unit simply had its LAST fix run the
source build command that its earlier fixes were spared — the one case this whole key exists to
prevent, in the one stage that runs after everything else has already passed.

Found by reading the call site while answering a question about something else, which is the same way
§3.41's missing convergence exit surfaced. Both are one stage of four omitted from an otherwise
complete wiring, and neither was reachable by any test that did not already know to look: an omitted
optional argument produces a working pipeline with one quiet behaviour difference. The tests added
here assert the doc branch is taken and the caller's base is what gets classified, so the argument
cannot go missing again without a failure.

## 3.41 The reviewer's remedy is bound by the same rules as its verdict, and a gate decision records what it compared

Two changes with one origin: a cross-project review of why reviewer findings get rejected at the fix
step (`target-dev-plugins`, 2026-08-29). Neither is a behaviour change to the gate itself. The first
narrows what a reviewer is allowed to propose; the second makes an escalation decision auditable
after the fact.

### The constraint bound the defect but not the remedy

`review.md`'s evaluation criterion (1) has always been "project rules (AGENTS.md / agent-guide.md, or
this project's equivalent contributor conventions doc)" -- a reviewer judges the diff against them.
What it never said is that the reviewer's own `fix:` line is bound by the same rules. It is not a
theoretical gap: in a measured run, the largest single category of rejected findings was remedies
that violated the target repository's own conventions (compatibility aliases and deprecated shims in
a repository that bans both). Every one of those spends a full review-fix cycle to arrive at a
rejection the reviewer could have reached before writing the finding.

The added paragraph states the binding directly and repeats it at the point of use, on the `fix:`
line of the MUST_FIX item shape. It names no project's rules -- the actual policy lives in the target
repository's conventions doc, which criterion (1) already points at, and hard-coding one project's
bans into a prompt shipped to many would misdirect every other one. `rust-dev` and `python-dev` carry
identical text; the two profiles still differ only in their example paths.

### A quiet trigger and a dead one produced identical rows

`cycles_log.record_decision()` recorded WHICH of the three escalation triggers fired
(`escalation_trigger`, §3.38's neighbour in the same schema) but nothing about what it fired on. That
is enough to attribute an escalation and not enough to audit one that never happened.

The gap has a concrete cost here. Across this repository's own recorded history --
240 decisions -- `observed_recurrence` has fired exactly zero times. Two readings fit that record
equally well: no MUST_FIX finding ever survived a fix, or the trigger compares keys that structurally
cannot match. The rows cannot tell them apart, because the compared keys were never written down. A
measurement from the log settles it (recurrence at `Finding.key()` granularity: 2 hits across 102
consecutive cycle pairs; at `path::symbol`: 39) -- but only because `record_dispatch` happens to log
per-finding `key`/`path`/`symbol`, and only for the input side. The decision side was reconstructible
from nothing.

`GateDecision.evidence` therefore carries the escalation decision's inputs -- the MUST_FIX key count,
the recurring keys, the convergent keys, the recheck route, and the escalations already spent -- and
`record_decision()` writes them to the row. It is `None` outside a FIX_REQUIRED cycle, where no
comparison happens at all; an empty dict there would read as "compared nothing" rather than "never
compared", which is the same ambiguity one level down.

`target-dev-plugins` reached the identical conclusion from a worse position: its own trigger turned out
to compare LLM-authored key files that never matched the schema its merge step produced, and with no
decision record on disk it could not establish, after the fact, whether the tool or the record was
wrong. This project's `RecurrenceTracker` holds its state in code and has no such provenance gap --
but "the judgment is sound" and "the judgment is auditable" are separate properties, and only the
first was ever true here.

### What is deliberately not done

Relaxing the recurrence key to `path::symbol` is not part of this. The measurement above shows the
trigger under-fires at `key()` granularity, and inspection of the 39 location matches shows that
relaxing it would over-fire: roughly half are the same defect restated in different words (one unit
restated the same contract three cycles running, once in Korean), and the rest are unrelated defects
that happen to share a symbol. With `MAX_ESCALATIONS` at 2, firing on 29% of consecutive cycle pairs
would convert converging units into stop-the-world failures. Neither granularity is right, so neither
is adopted until the evidence rows above can show which findings a relaxed rule would actually catch.

### The final stage had neither of the two exits

The measurement above was taken per stage, and the split is where the second change came from.

| Stage | `convergence` passed to `evaluate()` | consecutive cycle pairs | `path::symbol` repeats | longest run |
|---|---|---|---|---|
| review | yes (`pr_cycle.py`) | 9 | 7 | c5 |
| scan | yes (`pr_cycle.py`) | 22 | 9 | c6 |
| final | **no** | 47 | 23 | c6 |

The stage carrying the majority of cross-cycle repeat findings was the only one running without the
time-axis exit. Its termination rules were the cycle cap and `observed_recurrence` -- and
`observed_recurrence` is the trigger measured above at zero firings. In practice the final audit
either passed or ran to `MAX_FINAL_CYCLES`, with nothing in between.

`run_final_audit()`'s own comment shows how the gap survived review. It enumerates, correctly, which
of the three ESCALATION triggers the audit can produce ("a single role, so it has no cross-reviewer
convergence signal, and it runs no recheck routing, so no `scope_exceeded` either: its only available
trigger is `observed_recurrence`") -- and stops there. §3.7.1 defines non-convergence as a separate
axis from escalation, the number-of-cycles axis rather than the which-finding axis, so an enumeration
of escalation triggers was never going to reach it.

Two things follow from wiring it in. `FINAL_CONVERGENCE_WINDOW` is 3, not `CONVERGENCE_WINDOW`'s 5:
that 5 was sized against a stage cap of 8, and against `MAX_FINAL_CYCLES` (5) a 5-cycle window can
only ever be evaluated on the cycle the budget check already terminates -- wiring the default would
have been indistinguishable from leaving the stage as it was. And `run_final_audit()` builds a
tracker when a caller omits one rather than skipping the check, because `evaluate()`'s
`convergence=None` default is precisely what let this stage lose the exit without a trace; a safety
rule that switches itself off when an argument is forgotten is not one. `run_final_phase()` still
passes a shared tracker, since the `"final"` budget spans its rounds and a per-round window would
restart while the cycles it counts keep accumulating.

## 3.42 Cross-cycle recurrence reaches the fix prompt, never the gate

§3.41 measured `observed_recurrence` at zero firings and left the reason open: the trigger's key folds
the finding's description text in, so a defect restated in different words is a different key. The
obvious repair is to loosen it to `path::symbol`, the granularity `cross_reviewer_convergence` already
uses. That was measured and rejected. What this section adds is the thing the measurement pointed at
instead.

### Why the gate does not move

Over the same 102 consecutive cycle pairs, `Finding.location()` matches 39 times where `key()` matches
twice. Counting stops there; reading does not. About half of the 39 are the same defect recurring --
one unit restated the same contract on `_sync_with_origin_main` for three consecutive cycles, once in
English, once in Korean, once quoting the docstring, with no two keys alike. The other half are a
genuinely new defect at a location that was already busy: `_record_non_blocking_closed` was flagged in
one cycle for its sentinel constant and in the next for its once-only recording rule -- same symbol,
unrelated contracts.

Excluding locations that carried more than one finding still leaves 23 matches in 78 pairs. At
`MAX_ESCALATIONS` 2, firing on 29% of consecutive pairs spends the escalation budget of any unit
running three or more cycles -- and all 20 units in that log terminated `pass`, with MUST_FIX trending
down (one ran 14 → 11 → 6 → 5 → 3). A looser gate would have converted converging PRs into
stop-the-world failures, which is worse than the under-firing it fixes. Neither granularity is right,
so the threshold does not move.

All 39 matches were symbol-level, none file-level, which is what makes the 29% a strong number rather
than a weak one: the false matches are a second defect inside the same function, not two files
colliding, and no threshold on this axis separates them.

### The axis moves instead

The three-cycle case did not need a stronger model. It needed the dev to know the location had been
flagged before and what was claimed then -- it never knew, and re-fixed the same spot blind each
cycle. `finding_adapter.prior_location_context()` supplies exactly that, and `role_prompt.fix_task()`
attaches it to the finding it belongs to as a `[Prior cycle at this location]` note.

Where a wrong match costs the whole PR as an escalation input, it costs one paragraph the dev reads
and dismisses as prompt context. That difference is the entire design, and it only holds if the note
stops short of claiming the two findings are the same problem -- so it says outright that they may not
be. Told "this recurred", a dev either re-fixes something already correct or waves the current finding
through as already handled; told what was claimed there and left to judge, it can do neither by
accident.

`match` separates a real symbol hit from a file-level one, since an empty `symbol` makes the location
the whole file. This repo has 15 symbol-less findings out of 208, so the weaker form is reachable
here; in `target-dev-plugins`' corpus it was every observed match, which is why both projects pass the
distinction through rather than flattening it. The same field is near-dead weight in one project and
load-bearing in the other.

### The note is a guess, so the dev's verdict on it is recorded

A prompt change has no natural way to say whether it helped. The accounting line closes that: on a
finding carrying a note, the dev ends its `fixed:`/`not fixed:` line with `-- also satisfies prior
contract` or `-- prior contract unrelated`. If the "about half" figure above is right, that ratio
should land near even; if the notes are mostly noise, it will not, and the wording or the matching
rule is what changes.

Nothing parses those lines yet -- the same gap `dispatch.md` has on `target-dev-plugins`' side, and the
reason neither project can yet report a fix-step rejection rate from its own logs. This section is
where a parser would attach when one is written.

### Threading

`_run_dev_fix()` takes `prior_must_fix` and derives the context itself, so the call sites stay a
pass-through. The review loop reads `pending_confirm` immediately BEFORE overwriting it with this
cycle's findings, which also makes the context survive a resume for free: `_snapshot()` already
checkpoints that list, and the restored value is the last completed cycle's MUST_FIX. The scan loop
keeps its own list rather than borrowing review's -- the two stages run independent loops over
different reviewer sets, so a review finding compared here would be measured against a cycle this
stage never ran. Scan's list is not checkpointed, so a resumed scan starts with no prior context, the
same as a first cycle.

## 3.43 The cross-tool identity line matched on everything but the dash

`## Plan reference` is the per-unit identity a PR body carries that its title cannot: `build_pr_title()`
truncates an overlong subject, so two units can build the same title, and `plan_unit_reference()` --
`plan `<name>` -- PR <index>` -- is what tells them apart. `orchestrate._shipped_on_github()` uses it to
skip a unit GitHub already shows merged; `gh_pr.find_duplicate_pr()` uses it to avoid opening a second
PR for one that exists.

`target-dev-plugins`' `gh-pr` specifies the same line with an EM DASH (`plan `<name>` — PR <index>`, its
SKILL.md:191). Both tools ship PRs for the same plans into the same repositories, under the same
`issue/<N>-<slug>` branch rule. Matched byte-exactly, that line was not a reference at all.

### What reading it as absent actually cost

Both call sites treat a body with no reference as a legacy body and fall back to the title, gated on
`title_identity()` being `UNIQUE`. So the two tools interoperated -- by accident, through a path meant
for PRs written before the reference existed. Two failures follow directly, and both were reachable:

- A unit whose subject runs past `_TITLE_WIDTH_LIMIT` reads `TRUNCATED`, the fallback refuses, and a
  unit whose PR is already merged looks un-shipped. It is developed again and shipped a second time.
- Worse in the other direction: a sibling tool's PR for a DIFFERENT unit, under a title that happens to
  match and an identity of `UNIQUE`, has no visible reference to disqualify it -- so it is claimed as
  this unit's own. The line that exists precisely to catch that was the line being ignored.

### The fix folds the dash, and only the dash

`_fold_dashes()` normalizes an em or en dash to `--` on both sides of every identity comparison.
`plan_unit_reference()` still EMITS `--`; nothing about what this project writes changes, and no other
part of the line is relaxed. A sibling tool's reference for another unit still fails the comparison and
still counts as a reference, which is what disqualifies its PR rather than letting the fallback accept
it. What is left to the referenceless fallback is the bodies it was written for.

The two projects could instead have agreed on one dash. They did not, and a shared spec both sides must
remember to honour is a weaker guarantee than one side reading both forms -- especially for a line whose
whole purpose is to be found in a body written by something else.

## 3.44 The `fixed:`/`not fixed:` account had no reader

`role_prompt.fix_task()` has always ended with an instruction: for each finding, state in one line
whether you fixed it or could not. §3.42 added a second clause to that same line, asking dev to judge
the prior-cycle note it now receives. Both were fully specified, and dev produces them. Nothing read
either.

That is the third instance of one shape, and the third is what made it a pattern worth naming.
`target-dev-plugins` hit the other two: an escalation key file its worker hand-built in a format the tool
comparing it could not match, and a `## Plan reference` line every PR body carried while the only code
touching it -- a gate -- checked that the HEADING existed (§3.43). All three looked healthy from
outside. The artifact was produced, on time, in the right place. What was missing in each case was a
consumer whose behaviour visibly differs when the artifact is wrong or absent. A gate that confirms an
artifact is PRESENT is not that consumer, which is why P8 could keep proving the reference line existed
while nothing read it.

The cost here was not hypothetical. The entire review-rejection investigation ran on "27% of findings
are rejected at the fix step" -- a number counted by hand off one session's transcript, reproducible by
nobody, that four separate decisions then rested on. And the fix for it repeated the mistake: §3.42's
prior-note verdict was added to the very line nothing parses, so the plan to "measure the unrelated
rate next run" was itself another manual read waiting to happen.

`fix_account.py` parses those lines; `cycles_log.record_dispatch()` carries the summary on the dev
dispatch row; `cycles_query.fix_accounts()` reports the rejection rate, the never-mentioned findings,
and the prior-note verdicts.

**It measures and never gates.** A dev's own report of its work is exactly the evidence this pipeline
was built not to trust -- the next cycle's reviewer re-runs against the diff and reports what still
holds, which is the only thing that judges a fix. Logging that report costs nothing and answers
questions the log could not; acting on it would hand the builder a way to declare its own work done.
Silent omission is now identifiable (`unaccounted`, carrying `Finding.key()` so a dropped finding can
be followed into the next cycle's rows) and still does not block: making a model's formatting
compliance a gate on a real fix is a trade with no evidence behind it yet.

**A count where a location belongs is not an account.** Run against this repo's own 31 recorded dev
dispatches, the first version of this parser reported 55 `fixed:` lines and zero rejections -- for a
pipeline whose whole investigation began at 27%. Both halves of that were the same artifact: a RESULT
summary block the model writes unprompted, which no prompt here asks for.

    RESULT: PASS          RESULT:
    FIXED: 1              - status: PASS
    NOT_FIXED: 0          - fixed: 1/1
                          - not_fixed: 0/1

The habit is easy to explain -- every other role in this pipeline ends on a RESULT block (a reviewer's
`VERDICT:`, the plan half's `=== reasona-plan-dev RESULT ===`), so a model told to state in one line
whether it fixed each finding reaches for a structured summary and names its fields after the words the
instruction used. The parser's keyword-and-colon match could not tell that from the real thing, and
`re.IGNORECASE` guaranteed the collision.

It corrupted the measurement in both directions at once. The `fixed` counter inflated the numerator,
while the `not_fixed` counter -- underscored, where the keyword pattern required a space -- matched
nothing and vanished. An inflated numerator over a silent zero is exactly the shape that produces a
confident 0%.

Two changes follow. The separator between `not` and `fixed` is the model's choice, not the contract's,
so `not_fixed`/`not-fixed` are recognized; and a value matching `_COUNTER_RE` is recorded as a
`counters` tally rather than an account line, because a count cannot say WHICH finding, which is the
only thing `reconcile()` needs. Keeping the tally rather than dropping it is what lets `unaccounted` be
read: findings left unaccounted beside a non-zero `counters` is a dispatch that summarized instead of
itemizing, which a sharper instruction can move; the same `unaccounted` beside zero is a dispatch that
said nothing, which it cannot.

### A reader accepts every shape either project has observed, not just its own

Two shapes reached this parser from `target-dev-plugins`' corpus rather than from any log here. One line
naming several files (`fixed: a.rs, b.rs:94 -- ...`) occurs 19 times there and never here; a bold
marker (`**fixed:**`) occurs here and never there. Both projects took the other's shape anyway.

The reason is the whole lesson of this sequence in one sentence: the writer is a model, so a format is
a preference rather than a contract, and what a model emits varies by project and by run. A reader
calibrated to the corpus in front of it is calibrated to an accident. Neither adoption changed either
project's measured numbers, which is the check that they cost nothing.

Splitting is on COMMAS only. `/` is a path separator, and the `a.rs / :524` shorthand -- one file, a
second location in it -- would split into a file that does not exist; the bare-line fragment is not
path-shaped, so it drops and the leading path stands.

Widening the reader this way reopens the failure opposite to the counters above, so the same change
closes it: a fragment counts as a path only if it carries a `.` or a `/`. Without that guard `fixed:
everything looks good` is an accounted finding -- a shape this parser accepted until the exchange
surfaced both directions at once. Too narrow loses what is there; too wide swallows what is not.

### The declines were prose because the demand was prose

With the parser no longer inflating or blinding itself, what it reported was still lopsided: across
those 31 dispatches, 51 `fixed:` lines and not one `not fixed:` line -- while the declines were plainly
in the text, as closing sections (`## 범위 밖으로 남긴 것`, `## 남는 위험(수정하지 않음)`).

Parsing those sections was the obvious move and is the wrong one: it turns a measurement into an
interpretation, which is what `target-dev-plugins` concluded when it found the original 27% could not be
reproduced from its own logs. Its reader had to be widened three times, and every widening moved the
answer by whole percentage points on lines whose shape was unambiguous. Prose has strictly more of that
uncertainty, and an honest 0 with a known boundary beats a confident number without one.

The cause was upstream. The findings ABOVE the instruction are a rendered block, and dev mirrors that
shape back without being asked twice; the instruction itself was a prose paragraph, and got answered in
prose. `target-dev-plugins` reached the same reading from the other side -- its accounting demand was one
prose line next to a pipe-aligned commit-format block, and only the block was obeyed.

So `fix_task()` now prints the two shapes the way every other contract in that prompt is printed, and
names the specific substitution to refuse: a closing section about what was left alone is not an
account, because nothing downstream can read one. Four tests hold the loop closed -- the shapes the
prompt prints are parsed back by the parser that consumes them, including the prior-verdict variants,
so the writer and reader of this contract can no longer drift apart silently the way §3.43's identity
line did.

Whether it worked is the next run's `not_fixed` and `unaccounted`, which is the point: this is the
first change in this sequence that can be checked rather than argued.

`unaccounted` has a mirror. `extra_paths` records an account line naming a path no dispatched finding
sits in -- ordinary when a fix swept a sibling occurrence, and the one failure a report of one's own
work can have that counting the reported items cannot see when it is not: dev accounting for work
nothing asked for. The two are separable only by reading them, so the paths are recorded rather than a
count.

The roll-up separates how each dispatch answered: `dispatches_with_items`, `dispatches_summary_only`,
`dispatches_silent`. `unaccounted` flattens the last two, and only one of them is a formatting habit a
sharper instruction can move. The distinction was argued for, recorded per row as `counters`, and then
lost again in the layer that actually reports it -- the same shape as everything else here, one level
up: the information existed and was correct, and the consumer could not see it.

Both rates are `None` rather than `0.0` when nothing was measured. "No fix dispatch has reported a
line" and "every reported line was a fix" are different facts, as are "no prior-cycle note was judged"
and "every judged note was related" -- the same distinction `GateDecision.evidence` makes by being
`None` outside a FIX_REQUIRED cycle rather than an empty dict. `target-dev-plugins` built its own roll-up
concurrently and drew the same line, independently.

## 3.45 Two readers that accept the same input can still report different things

A final cross-check against `target-dev-plugins` compared ten input shapes -- plain, `-`, `*`, bold,
bold-plus-bullet, underscored keyword, em-dash reason, counter, multi-file -- and found one difference
(`•`, in neither project's logs, adopted anyway on the rule §3.44 records). On that axis the two
readers are equivalent.

That comparison cannot see the axis that matters more. Both readers accepting the same lines says
nothing about whether their OUTPUTS mean the same thing, and two of them did not:

- `rejection_rate` was a percentage here (`21.2`) and a fraction there (`0.212`). A field named `rate`
  carries no unit, so the unit lives in a reader's head and two readers that disagree are wrong by
  100x in silence. Now a fraction on both sides; `render()` multiplies for display and nothing else
  does.
- The denominators count different populations. `fix_task()` dispatches MUST_FIX only, so every
  account line here answers for a blocking finding; `target-dev-plugins` asks its dev to account for
  advisory items too. Matching that would mean handing advisory findings to dev -- a change to what
  gets FIXED, not to what gets measured, and this sequence's own rule is not to move behaviour without
  evidence. So the population is named in the row (`population: "must_fix"`) instead, and the
  cross-project comparison is the job of the side that can decompose: `target-dev-plugins`' merged results
  carry a disposition per finding, and this project's rows do not.

The pattern is the one this whole sequence keeps producing. A gate that confirms an artifact is present
does not confirm anything reads it (§3.43, §3.44); a comparison that confirms two readers accept the
same input does not confirm they report the same thing. Both check the half that is easy to check.

The same review widened the identity-line reader (§3.43) to every dash form either project writes,
single `-` included -- safe because the backticks delimit the plan name, so a name like `51-1-audit`
cannot be split by one. `plan`/`PR` fold for case, the plan NAME does not: it is an identifier from a
file stem, and folding an identifier buys nothing while risking a collision between two plans that
differ only in case. `target-dev-plugins` casefolds the whole line; this is the one place the two readers
deliberately differ, narrower here on purpose.

### A case-only difference is not somebody else's identity

Making the plan name case-sensitive (above) closes one hole and opens its mirror. The identity line is
not only how a PR is claimed; it is also how a PR is DISQUALIFIED. Every caller that falls back to a
title match refuses to when the body carries a reference, on the reasoning that a body naming some
other unit is real evidence against the title. Compared case-sensitively, `plan `MyPlan` -- PR 1` fails
to match `myplan` and then counts as exactly that evidence -- so one capital letter disqualifies a
correct PR, the unit reads un-shipped, and an already-merged unit is developed and shipped a second
time. That is the failure the line exists to prevent, produced by the line itself.

The two claims are different and only one of them justifies the refusal:

    exact match        this IS the unit          -> claim it
    case-only          this line cannot decide   -> let the title fallback try
    another plan/index this is someone else's    -> refuse

`body_names_a_different_unit()` is the third row, and the three fallback sites that know the reference
now ask it instead of `body_has_any_reference()`. The two that know only a unit index are unchanged:
what they compare is the index, and the index is not folded.

The index is deliberately NOT folded, which is the second place these two readers diverge on purpose.
`target-dev-plugins` folds it, reasoning that `PR IV` and `PR iv` are one unit. That holds for `roman`,
and `arabic`/`dotted` have no case to fold -- but a `latin` plan indexes units `A`, `B`, `C`, and
`plan-format.md` requires only that indices be unique, not that they avoid differing in case alone.
Folding buys one rare family and risks collapsing two real units in another, which is the same trade
refused for the plan name.

`target-dev-plugins` reached the identical split from its own side, where a three-way verdict states it
literally: `MATCH`, `ABSENT` for case-only, `MISMATCH` for another plan.

The rule then had to be applied twice, because the first pass left the index half open on a bad reason.
Two call sites know a unit index and no plan name, and they kept the shape-only disqualifier on the
argument that an unfolded index leaves no ambiguity to relax. The opposite follows: BECAUSE the index
is compared exactly, `PR iv` fails to match unit `IV`, and the shape-only check reads that failure as
evidence of a different unit -- claim refused, fallback refused, duplicate PR opened. Not folding an
identifier is not the same as having no ambiguity about it, and the argument that skipped these two
sites was one this project supplied to `target-dev-plugins`, which then confirmed it. Both were wrong on
the same sentence.

`body_names_a_different_index()` closes it, and `_reference_parts()` now returns the two halves
separately: comparing a single canonical string is what made the index invisible as its own field.

## 3.46 Every stage cap and timeout moved into `dev-limits:`, resolved fresh at every judgment

`cycle_gate.py`'s `MAX_REVIEW_CYCLES`, `MAX_SCAN_CYCLES`, `MAX_FINAL_CYCLES`, `MAX_SYNC_CYCLES`,
`MAX_SHIP_CYCLES`, `MAX_TOTAL_FIX_CYCLES`, `MAX_ESCALATIONS`, `CONVERGENCE_WINDOW`,
`FINAL_CONVERGENCE_WINDOW`, `MAX_FINAL_PHASE_ROUNDS`, `MAX_INCONCLUSIVE_ATTEMPTS`,
`GH_REVIEW_MAX_CYCLE`; `gh_pr.MAX_PR_REPAIR_ATTEMPTS`; `ci_gate.DEFAULT_FAST_TIMEOUT`/
`DEFAULT_FULL_TIMEOUT`; `acceptance.DEFAULT_TIMEOUT_S`; `gh_review_watch.GH_TIMEOUT` -- sixteen
values, every one a bare module constant, reachable only by editing the installed package. An
operator who watched a real PR sit two escalated fixes deep, about to hit `MAX_ESCALATIONS` and
stop-the-world on a defect that was plausibly still fixable, had no way to buy it more room without
restarting the run from its last checkpoint.

**The two-part fix.** `config_file.DEFAULT_LIMITS` is now the single source of truth for all sixteen
defaults; the modules that used to define them each import their default FROM there instead
(`cycle_gate.MAX_REVIEW_CYCLES = DEFAULT_LIMITS["review_cycles"]`, and so on), so every existing
caller that never passes a `limits=`/`timeout=` override keeps today's behavior exactly.
`config_file.resolve_dev_limit(name, project_cfg, global_cfg)` reads project yaml, then global yaml,
then falls back to `DEFAULT_LIMITS[name]` -- a new `dev-limits:` top-level key, sibling to
`dev-models:`. `resolve_dev_limits()` resolves every key at once, the shape `FixBudget.can_spend()`/
`gh_review_cap()`, `RecurrenceTracker.escalation_decision()` and `cycle_gate.evaluate()` all now
accept as an optional `limits=` argument.

**Deliberately no CLI-flag or env-var layer**, unlike `dev-models:`'s four-layer cascade
(`model_config.resolve()`). None of these sixteen values ever had one, and a CLI flag or env var is
fixed for the life of the process -- adding one would only add a layer live-editing could never
reach, working against the entire point of this change. `resolve_dev_limit()`'s own docstring makes
the same argument in the source.

**Why "resolved as a parameter default" is not enough on its own -- the re-reading has to happen at
every judgment, not once and cached.** `config_file.load_project()`/`load_global()` already read
their yaml file uncached on every call (§3.40 relies on the identical property for `ci:`), so the
mechanism to make an edit visible mid-run already existed; what had to change was WHERE each caller
calls it. `pr_cycle.run_pr_cycle()`'s review and scan loops, `final_phase.py`'s sync/final-audit/
ship-cycle loops and its two `MAX_FINAL_PHASE_ROUNDS`-bounded outer loops (converted from a fixed
`range()` to a `while` that re-resolves its own bound every round -- a `for` loop cannot change how
many iterations it has after it starts), and `gh_review.py`'s poll loop all now resolve
`dev_limits`/`ci_fast_command`/`ci_doc_command` fresh at the top of every single iteration, not once
before the loop starts. `test_pr_cycle.py::test_dev_limits_edited_mid_run_take_effect_on_the_very_
next_cycle` proves the property end-to-end: a stub role dispatch writes a lowered `review_cycles: 2`
to `.reasona/reasona.yaml` DURING cycle 1's own review call (after cycle 1's own `dev_limits` was
already captured), and the run fails on the lowered cap starting cycle 3 -- one cycle after the
edit, inside the same still-running process, no restart.

`gh_review.run_gh_review()` did not have a `repo_workdir` parameter at all (unlike
`run_pr_cycle()`/`final_phase.py`'s other functions), so its fresh-every-poll resolution first read
`config_file.load_project(workdir)` -- this unit's own worktree, i.e. whatever `.reasona/reasona.
yaml` `worktree._sync_reasona_config()` last copied there ONCE, at worktree creation, not the
top-level repo directly. A `reasona.yaml` edit made mid-run would never have reached this function's
own poll loop. Given a `repo_workdir: str | Path | None = None` parameter (defaulting to `workdir`,
so every one of the 38 pre-existing test call sites needed no change) and its one real caller
(`run_final_stage()`, which already had `log_workdir` in scope) passing it through, the same
fresh-every-poll resolution now reads from the top-level repo like everywhere else.

**Two more joined the list later (target-repo plan 52 PR 1): `dev_dispatch_timeout_s`/
`review_dispatch_timeout_s`.** These bound one agent role DISPATCH itself -- how long the actual
LLM process may run before it is killed -- not a downstream CI/verification command, which is what
every other entry in this section's own opening list already covered. They had stayed genuine
module constants (`agent.dispatch.ROLE_DISPATCH_TIMEOUT_SECONDS`/`DEV_ROLE_DISPATCH_TIMEOUT_SECONDS`,
and `plan.orchestrate.py`'s own separate `DEV_ROLE_TIMEOUT`/`REVIEW_ROLE_TIMEOUT` for the `make-plan`
path) with no `dev-limits:` key at all, because no PR had ever needed more room than the stock
30/60 minutes -- until an atomic type-migration PR (46 files, 3291 net lines, five crates) ran the
dev role's dispatch out its full hardcoded hour with the compile clean and every test green,
purely for lack of time, not a stuck loop. `agent.dispatch.role_dispatch_timeout(role, limits=None)`
now takes the same `limits` shape `FixBudget.can_spend()` does; `run-plan`'s two real dispatch call
sites (`pr_cycle.run_role()`, keyed on `repo_workdir`; `orchestrate.dispatch_unit_cycle0()`, keyed on
its own top-level `workdir`) resolve `dev_limits` fresh and pass it through, same discipline as
everything else in this section. `make-plan`'s `plan.orchestrate.dispatch_role()` resolves the two
keys directly (its own roles, `"dev"`/`"plan_reviewer"`, are outside `role_preamble.DEV_ROLES`, so it
was never going to share `role_dispatch_timeout()`'s dev/review split) -- fresh every retry attempt,
not once before the loop, so a `reasona.yaml` edit mid-run reaches the very next attempt. Deliberately
NOT extended to `agent.warmup.WARMUP_TIMEOUT_SECONDS`/`gh_review.POLL_INTERVAL_SECONDS`/
`POST_PUSH_SETTLE_SECONDS`: a warmup dispatch mints a session from a trivial prompt, and the other two
are GitHub's own infrastructure cadence/latency -- none of the three scales with a project's PR size
the way a real dev/review dispatch does, so none of the three needed a project-tunable knob.

## 3.47 `dev-models:` gets the same live-tuning property `dev-limits:` has -- with one deliberate exception

§3.46 made every stage cap and timeout re-readable mid-run. `dev-models:` -- which role dispatches
under which model -- did not have that property at all: `resolved: dict[str, ResolvedModel]` is
built exactly once, by `model_config.resolve_all()`, in `cli.py::_cmd_run_plan()`, then threaded by
VALUE through `orchestrate.run_plan()` -> `_process_unit()` -> `pr_cycle.run_pr_cycle()` /
`final_phase.py`'s whole call chain -> `gh_pr.py` / `gh_review.py`, for the entire life of a
potentially many-hour `run-plan` invocation. An operator who wanted to raise a role to a stronger
model partway through -- the same PR-7 situation that motivated §3.46, minus the count -- had no
lever at all; only a restart re-reads `reasona.yaml`.

**Two objections were raised before this was built, both settled by reading the code rather than
guessing.**

1. *"If yaml is re-read every cycle, doesn't the flag/env-var layer become pointless?"* No --
   `model_config.resolve()` (`reasona/model_config.py:139-176`) is a pure function: `flag > env >
   project cfg > global cfg > default`, computed fresh from whatever is passed in, no caching inside
   it. Calling it again every cycle does not change what wins -- a CLI flag or env var, fixed for the
   life of the process, keeps winning outright every single time it is re-checked; only the yaml
   layer's OUTCOME can actually differ cycle to cycle, because only yaml is the thing an operator can
   edit while the process is still running. Re-resolving does not make the flag/env layer
   meaningless; it is the layer a live edit was never going to reach in the first place, by
   construction -- an explicit flag says "pin this for the whole run", yaml says "the tunable one".

2. *"Does changing the model mid-run lose the prior cycles' work, or break session resumption?"*
   Neither, and for a reason already built and already tested, not something this change had to
   invent: `agent_dispatch.resolve_session()` already compares a stored session entry's `tool`/`model`
   against the CURRENTLY resolved model before deciding to resume it --

       existing = session_store.load_session(workdir, plan_name, stage_name, phase, role, index, half=half)
       if existing is not None and existing.get("tool") == model.adapter and existing.get("model") == _spec(model):
           return SessionResolution(session_id=existing["session_id"], new_session=False)

   -- a mismatch is treated exactly like no entry at all: warmed fresh, the stale entry overwritten.
   This already fires today whenever an operator restarts with a different `--review`/etc. flag
   (`tests/agent/test_dispatch.py::test_resolve_session_warms_fresh_when_the_stored_entry_is_a_
   different_tool` / `..._different_model`); making `resolve()` re-run mid-cycle just means the SAME
   existing path can now fire without a restart. What is lost is that provider's own conversational
   memory of earlier cycles, never the code -- every cycle's actual work is a git commit in the
   worktree, not session state, and the pipeline already re-injects prior-cycle findings/context into
   every cycle's PROMPT TEXT regardless of session reuse (`role_prompt._prior_cycle_lines()`), so a
   fresh session under a new model is not starting blind.

**The mechanism: `resolve_models_fn`, threaded exactly like `resolve_dev_limits()` was.** An
optional callable, `None` by default (every pre-existing caller's exact behavior, unchanged) --
`cli.py` builds one closure over the process's own fixed `flags`/`review_flags`/`workdir` and hands
it to `orchestrate.run_plan(..., resolve_models_fn=...)`, which threads it down through
`_process_unit()`/`_run_units_concurrently()` into `pr_cycle.run_pr_cycle()` and `final_phase.
run_final_stage()`, and from there into every loop already re-resolving `dev-limits:`
(`run_final_phase()`'s round loop, `run_sync_cycle()`, `run_ship_cycle()`, `gh_review.
run_gh_review()`'s poll loop). Each calls `models = resolve_models_fn() if resolve_models_fn is not
None else resolved` at the same place it already reads `dev_limits`, and dispatches read `models[
role]` instead of the stale `resolved[role]` from then on.

**One deliberate exception: `run_final_audit()` never refreshes its own `final_audit` role.**
`_warm_audit_session()` warms ONE session id, local to a single call (explicitly never
`session_store`-backed -- its own docstring: "this conversation lives in a local for the length of
this call and nowhere else"), for `resolved["final_audit"]`, before that function's loop even
starts. If a LATER cycle inside that SAME call dispatched under a different `final_audit` model, the
warmed id would name a conversation that model never created -- and unlike the `session_store` path
above, this local id has no mismatch-detection fallback to catch it. So `resolve_models_fn` inside
`run_final_audit()` refreshes `dev`/`dev_escalation` only (both dispatched session-less here, per
`pr_cycle.run_role()`'s own docstring: "`final_phase.py`'s own callers ... never pass
[`plan_name`/`stage_name`] ... every dispatch keeps today's exact behavior"), never `final_audit`
itself. `run_final_phase()`'s own round loop still refreshes `final_audit` -- once per ROUND, which
is once per fresh `run_final_audit()` call, exactly the granularity `_warm_audit_session()`'s own
one-session-per-call design requires. `tests/test_final_phase.py::test_audit_role_stays_pinned_
across_cycles_even_when_resolve_models_fn_changes_it` locks this in directly: a `resolve_models_fn`
that would swap `final_audit` to a sentinel model is proven to never reach the audit's own dispatch
across three cycles, while the SAME switch does reach the dev-fix dispatches inside those same
cycles.

**Deliberately out of scope: `gh_pr.py`.** `gh_pr.run_gh_pr()` dispatches once per unit, not inside a
long-running loop the way every function above is -- there is no cycle boundary for a live edit to
land on mid-call, so the value of re-resolving there is materially lower than everywhere this change
actually touched. Left on its one-time `resolved` snapshot, same as before.

## 3.48 ADVISORY findings vanished after review; ported `make-plan`'s existing fix

`ReviewResult.advisory` -- the findings a reviewer placed under `ADVISORY:` (or, for `ocr`, whatever
`_OCR_SEVERITY_TO_DISPOSITION` mapped `medium`/`low` onto) -- had exactly two consumers in the whole
codebase before this section: `gate()`, which reads only whether the list is non-empty (to distinguish
`PASS` from `PASS_WITH_NOTES`), and `cycles_log.record_dispatch()`'s `advisory_count`, a bare integer.
Nothing rendered the CONTENT of an advisory finding anywhere dev-reachable -- not the fix prompt, not
the PR summary, not the cross-cycle memory notes. A defect real enough for a reviewer to name, once
labeled non-blocking, left no trace an operator could later reconstruct beyond a count in
`cycles.jsonl`.

**This was already solved once, for the other pipeline.** `reasona/plan/` (`make-plan`, the
plan-authoring dev<->review loop) folds its own non-blocking findings into the SAME dispatch as the
blocking ones, an optional ask (`274e17d`, "feat: fold non-blocking findings into dev-fix, sync
base"): `plan/roles.py`'s `dev_fix_prompt()` renders a `non_blocking_block` --

    This cycle's reviewers also raised these NON_BLOCKING items -- close as many as fit at
    the same low risk as the BLOCKING findings above, in this same pass. Closing none of
    them is never a failure and never gates RESULT:

-- and a `NON_BLOCKING_CLOSED` self-report field records dev's own claim about which of them it
closed, which `plan/report.py` then surfaces as an explicitly UNVERIFIED claim under "Unaddressed
NON_BLOCKING" rather than trusting it outright.

**Ported to `pr_cycle.py`'s `fix_task()` (`role_prompt.py`) with one deliberate deviation: no
self-report field.** The framing carries over close to verbatim -- an ADVISORY block, printed AFTER
the MUST_FIX accounting instructions (never interleaved, so "write ONE line per finding ABOVE" stays
scoped to MUST_FIX only), with the same "closing none of them is never a failure" wording. What did
NOT carry over is `NON_BLOCKING_CLOSED`: `fix_task()`'s own docstring already states this pipeline's
governing rule -- "there is no RESULT block parsed here ... the next cycle's reviewer/scanner simply
re-runs against the resulting diff and reports what still holds" -- trusting nothing dev SAYS it did.
Adding a self-report field here would be the one part of `make-plan`'s design this pipeline has
specifically rejected elsewhere; the verification `NON_BLOCKING_CLOSED` exists to approximate (did
dev actually address it?) is already produced for free by the next review cycle simply re-flagging
(or not) the same advisory item, no new field required.

**Also deliberately NOT folded into `fix_account.py`'s accounting.** `fixed:`/`not fixed:` exists
specifically to catch a SILENTLY dropped MUST_FIX (§3.44) -- a real defect, since nothing else would
notice. Silently dropping an advisory item is the expected, unremarkable outcome of an OPTIONAL ask;
demanding the same accounting for it would misrepresent what changed as a regression in the very
measurement §3.44 built to be trustworthy.

**What this does and does not close from §3.46/§3.47's earlier discussion (OCR's severity->disposition
mapping).** It closes the half where a real defect simply vanished with no trace once mapped to
ADVISORY -- `ocr`'s `medium`/`low` findings, and any reviewer's own judged ADVISORY calls, now at
least reach dev as an optional ask instead of disappearing. It does NOT close the other half: a
`Finding` still carries no field recording HOW its disposition was decided (a reviewer's own judged
section placement vs. `ocr`'s mechanical severity mapping), so a MUST_FIX item dev is required to fix
still renders identically regardless of which produced it -- that provenance gap is unaddressed here,
left as a separate, not-yet-started piece of work.

## 3.49 `disposition_basis` -- closing §3.48's other half, and making the threshold itself measurable

§3.48 closed the half where an ADVISORY finding's content simply vanished. The other half named
there -- a MUST_FIX item renders identically to dev whether a reviewer read the surrounding code and
judged it blocking, or `ocr` read a fixed severity->disposition table off its own self-reported
severity with no judgment of THIS finding at all -- is closed here.

**`Finding.disposition_basis: DispositionBasis`, two values, `JUDGED` the default.** `JUDGED` covers
both `parse_text_contract()` and `parse_kv_contract()` -- both already authoritative on SECTION/JSON-
array membership, never the severity tag alone (§3.4's own rule), so both already represent a
reasoning step, whatever the specific rubric behind it happened to be for that role/profile.
`SEVERITY_MAPPED` is set only by `parse_ocr_result()`, the sole caller of
`_OCR_SEVERITY_TO_DISPOSITION`. `to_dict()`/`from_dict()` round-trip it the same way `disposition`/
`severity` already do (str-subclassed `Enum`, backfilling `JUDGED` when the key is absent -- a ledger
written before this field existed never held a `SEVERITY_MAPPED` finding, so that backfill is exactly
correct, not a lossy default).

**Why the note names no internal tool.** An early draft of this note said "generated by ocr" --
caught before landing: dev has no other context anywhere in its own prompt about what `ocr` is, how
many reviewers ran, or what any internal tool name means. `_render_findings()`'s note is deliberately
self-contained instead -- "an automated severity scan, not a reviewer that read the surrounding code
and reasoned about it" -- describing the SITUATION functionally rather than naming the tool, so it
reads the same regardless of which mechanically-classifying tool (today only `ocr`, potentially others
later) produced it.

**Why the accounting mechanism is left alone, and why the threshold (critical/high -> MUST_FIX,
medium/low -> ADVISORY) is left alone too.** Neither `fix_account.py`'s `fixed:`/`not fixed:` shape
nor `cycle_gate.py`'s gate logic changed -- the note only shifts how confidently dev should trust the
classification it is looking at, using the SAME "not fixed: `<path>` -- `<why>`" escape hatch every
MUST_FIX already has. A considered alternative -- moving `ocr`'s threshold itself, either to "every
severity is MUST_FIX" or "every severity is ADVISORY" -- was rejected on the same reasoning `_render_
findings()`'s note now encodes explicitly: "every severity MUST_FIX" forces engagement on `ocr`'s
noisiest, least-confident tier too, spending fix-budget on findings this project has no measured
reason to trust (directly the PR-7 non-convergence pattern this whole investigation started from);
"every severity ADVISORY" reopens §3.48's own problem for `ocr`'s HIGH/CRITICAL tier, the one place
`ocr` might be catching something real. The current threshold is a reasoned DEFAULT, not a measured
one, and admitted as such rather than dressed up as more certain than it is.

**What `disposition_basis` in `cycles_log.py`'s per-finding rows is actually for.** Not a report --
no query reads it yet. It is the raw material a later measurement pass needs to revisit the threshold
with actual numbers instead of the reasoning above alone: once enough `SEVERITY_MAPPED` MUST_FIX rows
accumulate, they can be joined against `fix_account`'s own `not_fixed`/`reason_missing` outcomes and
`RecurrenceTracker`'s survival counts (the same join `fix_account.py`, §3.44's own measurement, was
built to make possible) to ask, with evidence: how often does `ocr`'s critical/high actually get
declined, and how often does a declined one turn out to matter (recur, or get raised again by a
JUDGED reviewer later)? Until that measurement exists, the threshold documented in `finding_adapter.
py`'s own `_OCR_SEVERITY_TO_DISPOSITION` comment stays as-is by deliberate decision, not by default.

## 3.50 `run_final_audit()`'s own local mismatch check -- live-tuning `final_audit` without `session_store`

§3.47 left `final_audit` pinned for the length of one `run_final_audit()` call, deliberately, because
`_warm_audit_session()`'s session is never `session_store`-backed and so has no mismatch-detection
fallback: handing a later cycle's dispatch a different model than the one that warmed the id would
resume a conversation that model never created. A real question followed from that: why not simply
put `final_audit` on `session_store`, the same mechanism every other role already uses, instead of
leaving it excluded?

**Because `session_store`'s whole purpose is persistence BEYOND one call -- exactly the property
`final_audit` cannot have.** Its own module docstring: it "lets a resumed run reuse the session a
killed or restarted process already paid for." That is correct and wanted for review/dev -- and
precisely what `docs/plans/01-2-session-reuse.md` explicitly rejected for `final_audit`: "Give
`final_audit` a fresh session every time and never warm it, which is what makes it an independent
last look rather than a continuation of the reviewer that already passed the unit." Putting it on
`session_store` would mean either accepting that a later ROUND (`run_final_phase()`'s own loop calls
`run_final_audit()` fresh once per round) or a resumed run could pick the SAME audit conversation back
up -- reopening exactly the bias this design rejects -- or fighting that by calling `session_store.
clear()` before every single call, a discipline the mechanism does not enforce and a missed call would
break silently, no error. `session_store`'s key also needs `plan_name`, which `run_final_audit()`
never receives at all today and which is `None` outside `--resume` even where it is threaded (`_process
_unit()`'s own `plan_name=plan_name if resume else None`) -- wiring it in would need new plumbing three
functions deep for a narrower need than the mechanism it reuses.

**What was built instead: the identical comparison `agent_dispatch.resolve_session()` already makes,
run locally, scoped to exactly one call.** `audit_model` is tracked alongside `audit_session_id`
(both plain local variables, same as before -- nothing promoted to disk). Every cycle, after
`resolve_models_fn()` refreshes `models["final_audit"]`, it is compared against `audit_model`:

    if new_model != audit_model:
        audit_model = new_model
        audit_session_id = _warm_audit_session(model=audit_model, workdir=workdir, rundir=rundir)
        is_new_session_this_cycle = True

A mismatch re-warms a genuinely NEW local session -- never the stale id under a model that never
created it. `is_new_session_this_cycle` (true on cycle 1, and true again on whichever cycle a switch
lands on, never tied to `cycle == 1` alone) drives two things a stale value would get wrong:
`new_session` on the dispatch itself, and `resumed` in `_audit_cycle_prompt()` -- a freshly re-warmed
session has no memory of earlier cycles' findings, so its first prompt needs the FULL audit text
(`_audit_cycle_prompt()`'s own long form), not the short follow-up-only form a genuinely resumed
session gets. Getting `resumed` wrong here would silently ask a blank-memory model to "verify only"
what a PRIOR conversation supposedly already found, with nothing in front of it that actually did.

`tests/test_final_phase.py::test_audit_role_picks_up_a_mid_call_model_switch_via_a_fresh_local_session`
proves the whole shape end to end: cycle 1 dispatches under the original model with a new session;
cycle 2, after the switch, dispatches under the NEW model with a GENUINELY DIFFERENT session id and
`new_session=True` (not silently reusing cycle 1's id, and not withholding `new_session` just because
`cycle != 1`); cycle 3, with no further switch, resumes cycle 2's own session normally.

## 3.51 ADVISORY joins the accounting demand, negotiated cross-project

§3.48 folded ADVISORY findings into the fix prompt as a soft, optional ask, and deliberately kept
them OUT of `fix_account.py`'s `- fixed:`/`- not fixed:` accounting -- the reasoning at the time: a
silently-dropped MUST_FIX is a real defect worth measuring, a silently-dropped ADVISORY item is the
expected, unremarkable outcome of an optional ask. `target-dev-plugins` had, from the start, asked its
own dev to account for both dispositions the same way. §3.48's own text named this open cross-project
question and left it there.

**What closed it was checking, not guessing.** Neither project had -- or has, after checking --
direct evidence that accounting for ADVISORY changes what dev actually fixes; the peer message that
opened this section said so explicitly. What both projects DID agree on, once compared side by side,
is the risk §3.48 accepted without ever measuring it: a block presented with no accounting demand at
all can silently go unread exactly the way the ORIGINAL MUST_FIX list did before `fix_account.py`
existed (§3.44's own PR 2 incident: "dev fixed the single most severe item and never so much as
mentioned the other two"). Framed only as "optional, never gates," ADVISORY had no equivalent
forcing function -- and no way to tell, after the fact, whether a quiet block went unread or was
genuinely triaged and declined.

**The negotiated shape, distinct from a straight adoption of either side.** Two costs were named as
pulling in different directions: `- fixed:`/`- not fixed:` on every ADVISORY item forces dev to
actually look at each one (closing the silently-unread risk), but the `-- <why>` reason MUST_FIX
demands would add real per-cycle prompt/output cost for items that never gate anything. The two costs
turned out to be separable -- "did dev look at this" and "must dev justify not acting on this" are
different questions, and only the reviewer-target alignment target-dev-plugins had already rejected
(rationale.md: "aligning the reviewer target doesn't just change counts, it changes what actually
gets fixed") forced them together. So: ADVISORY gets the identical per-item `- fixed: <path>` /
`- not fixed: <path>` shape MUST_FIX already has (`role_prompt.fix_task()`), but `not fixed:` on an
ADVISORY item needs no `-- <why>` -- an unexplained decline there is not a formatting miss, it is
exactly what "closing none of them is never a failure" already promised.

**`fix_account.reconcile()`/`summarize()` gained an optional `advisory` parameter and a
`by_disposition` field, backward-compatible with every existing caller.** Omitted (`advisory=None`),
the return shape is byte-identical to pre-§3.51 -- `population: "must_fix"`, no ADVISORY bucket
contribution. Given, the top level becomes `population: "mixed"` (spanning both dispositions, the
shape `target-dev-plugins` already reports at its own top level) while `by_disposition.must_fix`/
`by_disposition.advisory` (`_bucket()`) carry the decomposed subsets -- `_bucket()`'s own
`require_reason` flag is what keeps `reason_missing` MUST_FIX-only, omitted from the ADVISORY bucket
entirely rather than reported as a miss against a rule ADVISORY was never held to.

**Why this is the pair of numbers that actually closes the original cross-project gap (§3.44/§3.48's
own "population mismatch" finding).** `by_disposition.must_fix.rejection_rate` on both projects now
means the identical thing -- the same population, the same accounting shape, the same reason
requirement -- regardless of what either project's ADVISORY wording says or how it changes later.
`cycles_query.FixAccountReport.by_disposition` (`_DispositionTotals`, its own `rejection_rate`
property) aggregates it the same fraction-not-percentage way `FixAccountReport.rejection_rate`
already does, reading a pre-§3.51 log row's absent `by_disposition` key as an all-zero contribution
rather than raising.

**Correction, found by direct source comparison rather than by either side's own commit message.**
§3.51's first landing split a shared path (a MUST_FIX and an ADVISORY finding both sitting in one
file) across BOTH buckets -- a line naming that path counted as `fixed`/`not_fixed` evidence for
each independently. `target-dev-plugins`' own `by_disposition()` (`102f844`) never did this: it
classifies each account line into EXACTLY ONE of `must_fix`/`advisory`/`unclassified`, MUST_FIX
winning a collision -- its own reasoning, quoted directly: "blocking dominates, and the alternative
would let an advisory in the same file mask a declined blocking finding." Read the other way: this
project's original double-counting could let a `fixed:` line that only ever addressed the ADVISORY
nit at a shared path also credit the MUST_FIX finding sitting in the same file as resolved, which it
was never shown to be. Concretely worse than the mild double-counting this looks like at a glance --
it can manufacture a false MUST_FIX "fixed" credit, not just inflate a count.

`_classify_lines()` now performs the identical exclusive classification `target-dev-plugins` already
had, MUST_FIX-priority included; `_bucket()` takes the already-classified line list instead of
re-deriving membership from `findings` directly. `by_disposition` gained a third `"unclassified"`
bucket for the same reason `target-dev-plugins`'s does -- a path naming neither population is
`extra_paths`' own per-line mirror (that field already named the paths; this bucket carries their
`fixed`/`not_fixed` counts, no `unaccounted`/`reason_missing` since no finding list backs it).
`cycles_query.FixAccountReport.by_disposition` picked up the same third key.

This is also the closing half of the answer to "does fixing only the priority rule make the two
projects consistent" -- it does not, on its own: `target-dev-plugins` also carries the third
`unclassified` bucket this project's `extra_paths`-only shape lacked, and both had to move together
for `by_disposition`'s actual field shape, not just its counting rule, to match end to end.

## 3.52 Escalation widens the dev-fix sweep from this PR's files to the whole repo

`role_prompt.fix_task()`'s sibling-occurrence sweep instruction -- "for each finding's contract
also sweep `<scope>` for sibling occurrences of the same pattern and fix them in this same pass"
-- named `<scope>` as "every file this PR has already touched (git diff --name-only
origin/main...HEAD)" unconditionally. That scope is structurally unable to reach a sibling
occurrence living in a file this PR's own commits never touched: a real PR
(`target-repo`) sat non-convergent through several `final_audit` rounds because
the actual remaining defects were duplicate validation logic and stale doc references in files
outside the PR's own diff -- no number of additional cycles under the narrow scope could ever
have found them, since the instruction itself excluded the files that held them.

Widening the scope to the whole repository on EVERY cycle would fix that, but at the cost of
every ordinary, converging PR now asking dev to search and potentially edit files well outside
the unit's own declared scope on every single fix dispatch -- raising the risk `_pr_unit_context_block()`'s
own manifest-files scope note exists to bound. Instead, `fix_task()` gained a `broaden_sweep: bool
= False` parameter: `False` keeps today's narrow, per-PR-touched-files scope; `True` swaps the
sweep sentence to name "every file in this repository" instead.

`_run_dev_fix()` sets `broaden_sweep=escalated_model is not None` -- the exact same signal that
already selects the escalated model and the `"backend-escalated"` label, `cycle_gate.
RecurrenceTracker.escalation_decision()`'s own one-time, logged, bounded escalation. No new
tracking was needed: escalation already means "the narrow-scope cycles are not converging,"
which is precisely the condition under which a wider search is worth its extra blast radius. A
routine, non-escalated cycle is unaffected -- `broaden_sweep` only ever flips to `True` on the
cycle `cycle_gate.evaluate()` already decided needed a stronger model, never as a separate
independent trigger a caller could pass out of step with that decision.

`final_phase.run_final_audit()`'s own `_run_dev_fix()` call site needed no change -- it already
threads `escalated_model=decision.escalated_model` through the same shared function, so its fix
dispatches widen exactly the same way on its own escalated cycles.

**A wider search is not, on its own, a license for a wider edit.** The sibling-occurrence
instruction already restricts the FIX to "the same pattern," but that phrase read differently
once the SEARCH scope stopped being the unit's own files -- an unrestricted repo-wide search
finds plenty that is not a sibling occurrence, and nothing in the sentence stopped an escalated
dev from treating everything it noticed along the way as fair game. `broaden_sweep=True` now
adds one further line, present only on the broadened cycle: fix an occurrence only when it
matches a finding's contract exactly: same pattern, same failure mode; anything else noticed in
passing -- an unrelated bug, a style nit, a refactor opportunity -- stays untouched, exactly as
it would on a narrow-scope cycle. The narrow-scope cycle needed no equivalent line: its own
scope note (`_pr_unit_context_block()`'s manifest-files block) already does this work for it.

## 3.53 `diverging` becomes a fourth escalation trigger, not a bypass around all three

§3.52's `broaden_sweep` is keyed on `escalated_model is not None` -- the exact PR-7 cycle it was
built to fix, though, turned out never to have been escalated at all. `cycles.jsonl` for
`target-repo`'s `final` stage shows `escalated_model=None` on every one of its
recorded rows, including the last `final_audit` cycle right before the run's own "not converging"
fail. Cross-checked against `cycle_gate.evaluate()`: `ConvergenceTracker.diverging()` reaching its
window used to route straight to `GateDecision("fail", ...)`, entirely bypassing
`RecurrenceTracker.escalation_decision()` and its three triggers -- `diverging` was never itself
one of them. §3.52 alone therefore could not have prevented the exact incident it names: three
rounds each raising a DIFFERENT MUST_FIX key never gives `observed_recurrence` a repeated key to
fire on, a single-role stage never gives `cross_reviewer_convergence` a second reviewer to agree
with it, and a stage running no recheck routing never gives `scope_exceeded` a FULL route to
observe -- `diverging` was this pattern's only possible signal, and it had no escalation step of
its own.

`RecurrenceTracker.escalation_decision()` gained a fourth, lowest-priority trigger, `diverging`,
computed by `evaluate()` from its own `convergence` argument (`convergence.diverging(
convergence_window)`) rather than taken as a new caller-supplied parameter -- every existing
caller that already passes `convergence` gets the trigger for free. Priority order stays
`cross_reviewer_convergence` > `observed_recurrence` > `scope_exceeded` > `diverging`: the first
three are each a positive, specific observation (two independent parties agreeing, or one
survived symptom); `diverging` is the weakest and most general of the four -- "nothing else fired,
but the count still isn't dropping" -- and is checked last for exactly that reason. Once
`MAX_ESCALATIONS` escalations are already spent, a `diverging` window with no `recurring` key to
explain it (checked first, matching `evaluate()`'s existing "more specific reason wins" rule) is
what finally fails the PR -- the standalone unconditional fail block `evaluate()` used to run
right after `escalation_decision()` is gone; that fail path now lives entirely inside
`escalation_decision()`'s own exhausted-budget branch.

Net effect: a PR in the PR-7 pattern (a fresh MUST_FIX key every cycle, count never shrinking) now
gets `MAX_ESCALATIONS` escalated, `broaden_sweep=True` attempts -- stronger model AND repo-wide
sibling search -- before the stage gives up on it, instead of failing at the very cycle a wider
search might have found the actual remaining defects. `FINAL_CONVERGENCE_WINDOW` (3) plus
`MAX_ESCALATIONS` (2) lands the eventual `diverging` fail on cycle 5, still one cycle short of
`MAX_FINAL_CYCLES` (5) rather than past it -- confirmed by
`tests/test_final_phase.py::test_an_audit_naming_a_fresh_finding_every_cycle_exits_on_non_convergence`,
which now runs 5 cycles (window + escalations) before failing, `budget.final_cycles` still below
the stage cap when it does. No cushion is left for a stage carrying a narrower window relative to
its own cap than `FINAL_CONVERGENCE_WINDOW`/`MAX_FINAL_CYCLES` already is -- a future limits change
that widens `convergence_window` or `escalations` without a matching stage-cap increase would let
the budget-exhausted exit fire first instead, silencing the more diagnostic "not converging"
reason. Not tightened here since no such gap exists at today's defaults; worth checking again the
next time `dev-limits:` changes either number.

**That gap materialized, and was closed, the next time `escalations` changed.** `docs/plans/02-
plan-document-ship.md` PR 1 (2026-08-31) hit `MAX_ESCALATIONS`'s per-PR (not per-key) budget after
two EARLIER, unrelated findings had already spent both escalations before a third, genuinely
distinct one ever got a shot -- the same headroom argument that first raised `MAX_ESCALATIONS`
from 1 to 2 (`cycle_gate.py`'s own comment above that constant), one level up: a PR whose units
raise several distinct findings across their lifetime can exhaust a two-slot pool on early,
unrelated ones. `escalations` moved 2 -> 3 (`config_file.DEFAULT_LIMITS`), and this section's own
warning fired exactly as predicted: `test_an_audit_naming_a_fresh_finding_every_cycle_exits_on_
non_convergence` started failing with `final budget exhausted (5/16)` instead of the diagnostic
"not converging" reason, because `FINAL_CONVERGENCE_WINDOW`(3) + the new `MAX_ESCALATIONS`(3) = 6
now exceeded `MAX_FINAL_CYCLES`(5). `final_cycles` moved 5 -> 6 alongside it, restoring the same
"exactly at the cap, not past it" relationship this section originally sized (3 + 2 = 5 then;
3 + 3 = 6 now) -- `review_cycles`/`scan_cycles`(8) needed no matching change, since
`convergence_window`(5) + the new `MAX_ESCALATIONS`(3) = 8 lands exactly on that cap too, the same
zero-cushion fit the final stage already had at the old numbers, confirmed by
`tests/test_convergence.py`'s existing real-defaults case rather than a new one. `sync_cycles`/
`ship_cycles` needed no check at all: `run_sync_cycle()`/`run_ship_cycle()` never call
`evaluate()`/`RecurrenceTracker`/`ConvergenceTracker` in the first place, so `MAX_ESCALATIONS`
does not reach them. This is still the same invitation this section closed with the first time --
worth checking again, the next time either number moves.

## 3.54 `reasona stop` -- a checked marker, never a `kill`

**The alternative this replaces.** Stopping a `run-plan` mid-way used to mean watching its own
logs and `kill`-ing the process once it looked far enough along. That can cut a dispatch off
mid-turn -- wasting whatever fix-budget cycle it spent -- and leaves no record of WHY the run
ended where it did, only that it did.

**The mechanism: a marker checked at every point already safe to stop at.** Every loop that
re-resolves `dev-limits:` fresh at the top of each cycle -- `orchestrate.run_plan()`'s per-unit
scheduler (`_run_units_concurrently()`, for every `job` value, §3.108),
`pr_cycle.run_pr_cycle()`'s review and scan loops, and `final_phase.py`'s `run_sync_cycle()`/
`run_final_audit()`/`run_ship_cycle()` loops -- checks `ledger.stop_requested(workdir, plan_name)`
at that same point, right before what would otherwise be its next dispatch. Nothing new to build
for resumability: the unit's existing per-cycle checkpoint (already written for interruption
recovery) is exactly where a graceful stop leaves it, so a plain re-run of `run-plan` afterward
resumes precisely where it stopped, the same as any other interruption -- `reasona stop` needed no
new resume logic of its own. `request_stop()`/`stop_requested()`/`clear_stop()` live under
`.reasona/log/dev/<plan_name>/stop.json`, one level up from any single unit's own ledger -- a
plan-wide concept, not a per-PR one. The marker is NOT one-shot at the check sites:
`orchestrate.run_plan()` clears it once, after every unit in the run has settled, so it stays
visible to any other in-flight or not-yet-ready unit that still needs to see it this run.

**Cycle boundaries alone were not enough, and the reason is worth stating.** Every check listed
above sits before a *fix* cycle -- a sync conflict just confirmed, a `final_audit` about to
dispatch, a ship gate that just failed. A unit that is CLEAN at every gate meets none of them. It
runs from its last review/scan cycle through the ship stage, `gh-pr`, `gh-review`, a final phase
whose audit is skipped (already clean at this head) and whose ship gate passes first try, and
straight into `gh pr merge`. Measured on plan 06: a stop requested at 23:16 was honored at 00:00,
two units later, because both were clean throughout -- and by then the thing the stop existed to
prevent had already merged twice. Three checks close that path, and none of them is a fix-cycle
boundary:

| Where | Why there |
| --- | --- |
| `orchestrate._process_unit()`, before `entering ship stage` | The boundary between "this unit's code is done and clean" and "this unit starts creating things on GitHub". Honored here, no issue and no PR exist yet. |
| `run_final_phase()`'s round-loop entry | Covers a round whose audit is skipped and whose ship gate passes first try -- the shape that meets no inner check at all. |
| `run_final_stage()`, before `squash_merge()` | The merge is the only irreversible step in a unit. Placed BEFORE the readiness wait so a unit about to stop never pays `merge_readiness_wait_s` first. Leaves an open, green PR -- the state `run_plan()` resumes cheapest from, since its `known_pr_url` branch skips review/scan outright. |

A stop request and a check are still inherently racy: more check points narrow the window, they
never close it. Plan 06's own scan cycle 1 landed inside that window (marker written 23:16:44, the
cycle's prompt written the same second). That is a property of a polled marker, not a defect.

**Granularity: bounded by the next check point, never mid-dispatch.** An in-flight LLM turn cannot
be interrupted safely, so every check sits at a point already safe to stop at -- before a role
dispatch or an irreversible step, never during one. Two different return shapes carry that signal depending on what the
function already returns: `pr_cycle`'s `CycleResult`/`orchestrate`'s `UnitOutcome` already carry a
`verdict`/`status` string, so `"STOPPED"`/`"stopped"` is just one more value alongside `PASS`/
`FAIL`/`blocked`. `run_sync_cycle()`'s first return element is already a bare status string too
(`"ok"`/`"blocked"`), so `"stopped"` slots in the same way. `run_final_audit()`/`run_ship_cycle()`
return a plain `bool`/`ShipDecision` with no room for a third state, and ~15 existing test call
sites already unpack their 3-tuple shape positionally -- changing that shape for every one of them
was rejected as needless churn for a rare path. `FinalPhaseStopped` (a module-level exception,
carrying the dispatches already made) unwinds straight out to `run_final_phase()`, the one caller
that knows how to report `"stopped"` distinctly from `"blocked"`/`"failed"`, without touching
either function's return contract -- the identical idiom `pr_cycle.ModelUnavailableAbort` already
uses for a structurally identical problem (a deep-loop condition that has to skip past an
intermediate caller's own return shape).

**Whatever `job` is, only NOT-YET-SUBMITTED units are suppressed by the scheduler itself (§3.108)** --
`_run_units_concurrently()`'s `_resolve_immediately()` never touches a `Future` already handed to
the executor. An already in-flight unit stops itself, independently, at its own next check
point inside `pr_cycle`/`final_phase`'s own loops above -- the same check, the same marker, just
reached from a different call site. So the wait after `reasona stop` is bounded by whichever
in-flight unit takes longest to reach one, never by how many units happen to still be running.

**Not yet covered: `gh_review.run_gh_review()`'s own poll-and-fix loop.** It can dispatch CI/bot
fix cycles across a real wall-clock wait (`DEFAULT_MAX_WAIT_SECONDS`), the same shape as the loops
above, but was left out of this pass -- a known gap, not an oversight, should it turn out to matter
in practice.

**Where each stop is honored is reported to the console**, not left implicit -- every check site
above calls `console.report()` right before honoring the marker, naming the unit/cycle it stopped
at and echoing the request's own reason (if any). The `reasona stop` command itself also prints
where the request will be honored, since with no PR/cycle targeting the answer is "wherever a
running (or future) `run-plan` happens to be" -- not a fixed point the command itself can name.

## 3.55 `stop --after-pr` -- scoping a stop to a closure, without duplicating `--until-pr`

**The gap this closes.** `reasona stop`, as shipped in §3.54, only had one granularity:
unconditional -- honored at the very next cycle/unit boundary any loop happens to reach, with no
way to say "let PR 2 finish, just don't start PR 3." That is a real gap: `--until-pr` can pre-declare
a run's scope before it starts, but nothing let an already-running (or not-yet-launched) run be
bounded the same way from outside.

**The design: reuse `--until-pr`'s own closure logic, don't reimplement it.** `--until-pr`'s
validation -- resolving an ancestor closure over the named indices, rejecting an unknown index or a
branch left half-named -- was already exactly the right rule for `--after-pr`: "let these units (and
everything they depend on) finish; stop everything else from starting." The inline block that used
to live inside `run_plan()`'s own `until_pr` handling was extracted into a shared
`orchestrate.resolve_named_pr_closure(units, targets, *, flag_name)`, parameterized only on the
error message's flag name so it reports `--until-pr` or `--after-pr` accurately. `run_plan()`'s
`until_pr` handling and `cli._cmd_stop()`'s new `--after-pr` handling both call this one function --
no behavior changed for `--until-pr` itself (its existing tests pass unmodified), and `--after-pr`
gets the same branch-completeness guarantee for free.

**Validated at `stop` time, not at consumption time.** `cli._cmd_stop()` parses the plan document
and calls `resolve_named_pr_closure()` itself, BEFORE writing the marker -- an unknown index or a
half-named branch is rejected right there, with nothing written to `stop.json`. The marker itself
just carries the raw `targets: list[str]`; the unit-boundary loop that later consumes it recomputes
the closure locally via the same pre-existing `_ancestor_closure()` primitive, trusting the CLI's
validation rather than re-validating (the marker is written by this project's own CLI, not by an
untrusted caller).

**Only the unit-boundary layer understands a scoped request -- the deep cycle loops ignore it.**
`orchestrate.py`'s unit-boundary check (`_run_units_concurrently()`'s `_resolve_immediately()`, the
only one since §3.108) is the only place that knows the full
unit DAG, so it is the only one that computes the closure and filters units outside it to
`status="stopped"` while units inside it proceed untouched. The deeper loops -- `pr_cycle.py`'s
review/scan loops and `final_phase.py`'s `run_sync_cycle()`/`run_final_audit()`/`run_ship_cycle()`
-- have no notion of "which unit is this" beyond the one they are already running, so a scoped
request is meaningless to them: they explicitly skip it (`... and not _stop.get("targets")`),
leaving it untouched for the unit-boundary layer to consume. A unit that reaches one of these deep
loops is, by construction, already inside a valid closure (or no targeting is in effect at all), so
there is nothing for them to filter.

**Why `--until-pr` was kept, not replaced.** The two look interchangeable in the trivial case --
`stop --after-pr 2` issued at the very start of a run and `--until-pr 2` passed to that same
invocation produce the same final outcome -- but they differ in timing model, not just spelling.
`--until-pr` is resolved synchronously inside `run_plan()`'s own process, before its first unit is
even dispatched: there is no window in which a unit could start before the bound takes effect.
`stop --after-pr` is an external signal, written by a second, independent process, to a `run-plan`
that may already be running (or may not have started at all yet) -- using it to try to pre-bind a
run from before its very first unit has a real race window (the run could dispatch that first unit
before the second process's `stop` call lands). `--until-pr` remains the only race-free way to
pre-declare a run's scope from the start; `stop --after-pr` is its live counterpart, for bounding a
run already in flight from outside.

## 3.56 `sync_main()` discards a UNIT WORKTREE's synced config before merging, never lets it block one

**Superseded by §3.58.** The workaround this section describes (`worktree.discard_synced_config()`,
`sync_main()`'s `discard_config` parameter) was reverted once the sync it protected was found to be
unnecessary at the root -- kept below for the incident record, not as current behavior.

**The incident.** `docs/plans/02-plan-document-ship.md` PR 2's `run_sync_cycle()` hit `blocked --
merge with origin/main failed: error: Your local changes to the following files would be
overwritten by merge: .reasona/reasona.yaml` -- not a real merge conflict, `git` refusing to even
attempt the merge. This repository tracks its own `.reasona/reasona.yaml` in git, as a live example
(§3.46), rather than leaving `.reasona/` gitignored the way `worktree.py`'s own module docstring
otherwise assumes every target repository does. `worktree._sync_reasona_config()` copies the
top-level's CURRENT `.reasona/reasona.yaml` into every unit worktree on every dispatch -- a plain
file write, never a commit (`config_file.load_project()`/`prompt_profile.resolve_prompt()` both need
it to exist relative to `workdir=<worktree>`, not just at the top level). The moment that top-level
file changes -- here, `escalations: 2 -> 3` (§3.53's own follow-up) merged into `main` while a unit's
worktree was already sitting there with the OLDER synced copy -- the next resync leaves that copy as
an uncommitted change to a TRACKED path, and `git merge` refuses to touch any tracked path a local
edit has not committed, full stop, regardless of whether the incoming content actually agrees with
it.

**The fix: discard it right before the merge, by default.** `worktree.discard_synced_config()` runs
`git checkout -- .reasona/<entry>` for each entry `_sync_reasona_config()` ever writes, called from
`final_phase.sync_main()` before its own `git fetch`/`git merge` whenever `sync_main()`'s
`discard_config` parameter is left at its default of `True` -- `ship_plan.run_ship_plan()` (§3.57)
is the one caller that opts out, since its `workdir` is the target repository's own primary
checkout, not a unit worktree `_sync_reasona_config()` ever wrote into, and discarding there would
silently drop an operator's own uncommitted edit rather than a stale synced copy. For the default
path, this costs nothing: the entry is
rewritten fresh by `_sync_reasona_config()` before this unit's very next dispatch regardless of what
this restores it to -- the merge is the only caller that needs the tracked path clean for one
moment, not a state anything else depends on holding. An entry this repository leaves gitignored
(`.reasona/prompts/`, even though `.reasona/reasona.yaml` is tracked) makes `git checkout` fail with
nothing to discard; that failure is swallowed, since an untracked entry was never what could have
blocked the merge in the first place.

**Why not rename the file instead.** Renaming this repository's own `.reasona/reasona.yaml` to
something `config_file.load_project()`/`_sync_reasona_config()` do not look for (`reasona.yaml.
example`, considered first) would also have closed this instance, since the file was already a
no-op mirror of `config_file.DEFAULT_LIMITS` and nothing would have actually stopped reading it. It
does nothing for the general case, though: any target repository that deliberately commits its own
`.reasona/reasona.yaml` -- a legitimate choice `worktree.py`'s docstring does not forbid, just does
not anticipate -- hits the identical failure the moment that file changes mid-run, independent of
what this repository names its own copy. `sync_main()` discarding its own synced config before every
unit-worktree merge closes the failure at its actual source instead of at one instance of it.

**This repository was renamed to `reasona.yaml.example` later anyway** (`0.1.66`), once
`worktree.py`'s own docstring confirmed no live call site ever reads config relative to
`workdir=<worktree>` -- the copy-into-worktree mechanism this section's incident depended on was
removed at the root, not merely worked around, so the rename carries no risk of reopening it. The
motivation that time was unrelated to this incident: separating a tracked template from a
gitignored, per-repo config so a target repository's own tuned values (model choices, caps) never
collide with this repository's example when both are cloned side by side -- the same shape project-e
(`target-repo`) already used for its own untracked `.reasona/reasona.yaml`.

## 3.57 `ship-plan` -- why `run_gh_pr()` is not reused whole, the branch-rename hazard, and its own ship worktree

**Why this is a new driver, not `gh_pr.run_gh_pr()` called with a different unit.**
`run_gh_pr()` takes one `PRUnit` and runs every step -- duplicate check, title/body
derivation, branch securing, PR creation, meta repair -- against it in a single call.
A plan document has no `PRUnit`, and even if it did, that would be the unit the
document *describes*, not the document itself. Two of `run_gh_pr()`'s own steps make
it uncallable whole for this path regardless: the branch step and the PR body (see
below). `reasona/ship_plan.py` assembles the primitives underneath it directly
instead, and keeps a `NOT_ON_DOCUMENT_PATH` mapping naming every OTHER primitive
`run_gh_pr()` calls that this path deliberately skips, with the reason -- a test
walks `run_gh_pr()`'s own source and asserts every primitive it finds is either
called by `ship_plan.py` or named in that mapping, so a step added to `run_gh_pr()`
later fails the test until someone decides where it belongs, instead of quietly
falling out of a prose list nobody re-reads.

**The branch-rename hazard.** `gh_pr.rename_branch_for_pr()` renames whichever
branch is CURRENTLY CHECKED OUT (`git branch -m`) -- safe under `run-plan`, which
calls it from a unit's own dedicated worktree, always on a unit-named branch it
just created, never on `main`. `ship-plan` now starts inside its own ship
worktree (`RunSegment.SHIP`, cut from `origin/<base>` the same way `run-plan`'s
unit worktrees and `make-plan`'s own run worktree are) and never touches the
target repository's own checkout at all, so a rename there can at most rename
the `_ship` scaffold branch that worktree was created on -- never `main`. This
driver renames only when it is standing on the working name it created
itself inside the worktree (`ship-plan/<plan-name>`) -- never on an existing
PR's head branch it took over (`gh pr view --json headRefName`, fetch,
checkout -- moving the WORKTREE's own checkout, not pushing at it), since
renaming a PR's head branch is exactly what would close that PR on GitHub.
Staging anything only starts once the worktree is standing on one of the
two branches, working name or taken-over head, either way.

**Three reused functions act on the current checkout, not on a PR you name.**
`gh_review.run_gh_review()` pushes `HEAD`, `final_phase.create_pr()` pushes `HEAD`,
and `final_phase.squash_merge()` runs `gh pr merge` with no PR selector. Under
`run-plan` that is safe because each unit owns a worktree whose only branch is
that unit's own. `ship-plan` can legitimately end up on a branch that is not the
PR's head -- it takes PRs over, and a takeover starts from the `RunSegment.SHIP`
scaffold branch inside the ship worktree, never from the operator's own checkout
-- so it asserts the checked-out branch equals the PR's head branch immediately
before each of the three, and fails out on a mismatch rather than risk pushing
to, or merging, the wrong PR.

**Why a `RunSegment`, not a hardcoded path.** `ensure_run_worktree()`/
`run_worktree_path()`/`run_branch_name()` (`reasona/worktree.py`) are shared
between `make-plan` and `ship-plan` -- neither has PR units to key a stage on,
so both need a worktree+branch pair keyed by plan name alone, sibling to a
unit's own `pr-<index>` stage. `make-plan` was the only caller until this PR,
so its own `_run` segment could have stayed a hardcoded literal inside
`worktree.py`; giving it instead as one member of a `RunSegment` enum
(`MAKE`/`SHIP`) is what lets `ship-plan` add its own `_ship` segment as a
SIBLING rather than forcing every future non-unit command through the same
literal path. `_segment_value()` rejects anything that is not a `RunSegment`
member, which is the property that matters: a bare string would let `"pr-1"`,
a `/`-bearing value, or `".."` reach the same interpolation a unit's own
`stage_name` never gets checked against, and two commands sharing one plan
name would otherwise be free to collide on the very same worktree path.
`make-plan`'s own call sites name `segment=RunSegment.MAKE` explicitly;
`ship-plan`'s `ensure_run_worktree(repo_root, plan_name, base=base,
segment=RunSegment.SHIP)` is the first call this enum was actually added for.

**The `.reasona/` state-root carve-out.** `ship-plan` writes its own ledger
(`ledger.json`) and every fix-role dispatch's raw output/log under
`.reasona/log/dev/<plan-name>/ship-plan/`, inside the operator's own checkout
(`repo_root`) -- config and durable history stay there even though the
document itself is edited inside the ship worktree. `_delta()` has three
readers and they do not all inspect the same tree: the START-UP scope check
runs against `repo_root`, before the worktree even exists; the POST-COMMIT
scope check and the fix-role adapter's own POST-DISPATCH check both run
against the ship worktree, where the commit and the edit actually land. A
target repository with no `.gitignore` entry for `.reasona/` would otherwise
leave this driver's own writes `??` in whichever tree's `git status` a given
check reads, and the baseline fingerprint snapshot for that tree is taken
before `ledger.save_progress()`/the fix-role dispatch ever writes anything --
so every one of this driver's own writes would show up as a brand-new
untracked, non-markdown path in the ship-set delta and trip the scope guard's
non-markdown rule on every single run. `ship_plan._delta()`, the one function
every one of these three checks reads through, excludes any path starting
with `.reasona/` before any of them ever sees it -- correct regardless of
which tree a given call reads, since `repo_root`'s own `.reasona/` writes
never appear inside the worktree's `git status` (a separate checkout) and
vice versa.

**The BACKLOG-ONLY carve-out on the fix-role halt.** The fix-role adapter
halts with `FixHalted("fix-role dispatch changed nothing")` when a dispatch
leaves the ship-set file byte-for-byte unchanged -- normally a legitimate halt
condition alongside "produced no output" and "wrote outside the ship-set".
`gh_review.run_gh_review()`'s own BACKLOG-ONLY cycle (`status == "terminal"`,
dispatched only once CI/compliance/bugbot have all already passed, to try
closing a standing `deferred_notes` backlog) is different: "nothing fit at
this low risk" is an expected outcome there, not a failure. The adapter
recognizes that cycle by matching `gh_review.py`'s own prompt wording verbatim
(`ship_plan._BACKLOG_ONLY_PROMPT_PREFIX`) -- there is no shared flag or
constant between the two modules -- and returns a productive result instead of
halting when that prefix matches and nothing changed.

**The pre-merge push.** `squash_merge()` runs `gh pr merge`, which squashes
what ORIGIN's PR head holds -- never the local checkout. Every push before
that point is conditional on the path that reached it: `gh_review.run_gh_review()`
pushes only when its own fix-role adapter had something actionable to dispatch,
and its backlog-cleanup branch treats a failed push as non-fatal and returns
green regardless. Every role this pipeline dispatches is told LOCAL COMMITS
ONLY (`role_preamble.py`), so a fix commit made after that last conditional
push -- `ship-plan`'s own fix-role adapter commits the edit itself -- sits
local while the up-to-date gate reads perfectly fresh on it. Merging there
ships the remote's stale head and silently drops the fix. So `ship-plan`
pushes unconditionally as the last step before the merge (`ship_plan._push_branch()`)
and fails out when that push does not land: an "Everything up-to-date" no-op
whenever the earlier push already covered it, and the only thing that closes
the gap when it did not.

**The merged path's own delivery step.** `_cleanup_after_merge()` copies the
worktree's own final bytes over `repo_root`'s copy of the document -- the one
exception to "`repo_root`'s own checkout is never moved by this driver at
all", and the only place this command writes repository content outside
`_STATE_ROOT`. It backs the superseded bytes up to `operator.pre-copyback.md`
under `ledger.unit_dir(repo_root, ...)` first, so an operator edit made while
the watch ran, or a fix-role revision committed inside the worktree, is
recoverable rather than merely overwritten -- `make-plan`'s own
`_finish_converged()` carried over verbatim, copy-back and all. A delivery
failure (the operator's own file made read-only, say) is a `cleanup_warning`,
never a failed result: the merge has already landed by the time this runs,
so there is nothing left to withhold, and the worktree is kept (with its
path reported) rather than torn down over content it could not deliver.

**What the ledger keeps once the merge lands.** The post-merge wipe is
`ledger.clear()` -- the whole `ledger.json` for this stage -- and not
`clear_progress()`, which drops the `progress` row alone. A merged document's
`ship_branch` is not the only marker that goes stale with it: `mark_issue_created()`
and `mark_pr_created()` would still name the now-merged PR and its now-deleted head
branch, and a LATER `ship-plan` run on the same document (state `update`) reads that
`pr_url` as a takeover target it can never reach. So all three go together, and the
wipe runs after a successful merge and at no other time -- on every failure the
recorded branch, issue and PR are the resume surface. What a shipped run leaves an
operator is the `ShipPlanResult` and its rendered summary, which name the issue
number, the PR number and URL, and the squash commit SHA (`gh pr view --json
mergeCommit`, read back from the PR after the merge) -- the ledger is resume state,
not a shipping record.

**What this buys, together.** A resumed run (the ledger's own `ship_branch` marker)
reads the document's state against that branch -- tracked, changed, committed --
entirely through git plumbing on `repo_root` (`git ls-tree`, `git log`, `git
hash-object` against the named ref), without ever checking anything out there;
only once `preflight()` has passed and the start-up scope check has cleared does
the command create its own ship worktree and check that branch out INSIDE it. A
takeover moves the worktree onto a PR's head to do its work, and the worktree is
torn down once the merge lands, or kept (with its path reported) on every other
terminal path (`[key: ship-worktree-lifetime]`); the two never compete, because
the identity invariant only constrains where the command stands for a
push/watch/merge, inside the worktree, and `repo_root`'s own checkout is never
moved by this driver at all.

## 3.58 §3.56's workaround reverted -- the sync it protected never needed to exist

**§3.56's own diagnosis carried the seed of this fix.** `worktree._sync_reasona_config()` existed
because `worktree.py`'s module docstring assumed `config_file.load_project()`/
`prompt_profile.resolve_prompt()` resolve their project-local layer relative to
`workdir=<unit's own worktree>`. §3.46 and its own follow-up already established the opposite is
true: every live call site in this project passes `log_workdir`/`repo_workdir` -- the top-level
repo -- to both functions, precisely so a `dev-limits:`/`dev-models:` edit reaches the very next
dispatch regardless of worktree sync timing. An in-session audit confirmed this holds
for every remaining call site project-wide, `reasona/plan/orchestrate.py`'s own `make-plan`
driver included (its `paths.workdir` field is commented, in the source, as "the target repo
`--workdir` pointed at -- config_file/prompt_profile resolution root"). No dispatched role's own
prompt reads `.reasona/reasona.yaml`/`.reasona/prompts/` from its cwd either -- the two prompt
files that mention either path (`compliance.md`, `bugbot.md`) only document how an operator adds a
project-local override, which `prompt_profile.resolve_prompt()` already resolves against the
top-level repo.

**So the physical copy `_sync_reasona_config()` made was never load-bearing for a config VALUE --
only for the tracked-path collision §3.56 worked around.** Once that was confirmed, the operator's
own architectural objection (raised the same day) applied directly: a live-tunable `main`-branch
config edit flowing into an unrelated, already in-flight PR branch's own commit history the moment
`sync_main()` merges `origin/main` in is a design smell independent of whether the merge itself
succeeds -- "the operator edited `main`'s file planning to merge it themselves later, and it got
pulled into someone else's in-flight PR without their say-so." §3.56's fix made the merge succeed;
it did nothing about that.

**The fix: stop writing the synced copy at all.** `worktree._sync_reasona_config()`,
`_REASONA_CONFIG_ENTRIES`, and `worktree.discard_synced_config()` are gone; `_create_worktree_or_raise()`,
`ensure_unit_worktree()`, and `ensure_run_worktree()` no longer call any of them.
`final_phase.sync_main()` lost its `discard_config` parameter along with the call it guarded --
there is no synced copy left to discard before a merge, so nothing needs discarding, and a unit
worktree's own `.reasona/reasona.yaml` (tracked or not) is now whatever that worktree's own branch
actually committed, exactly like every other file in it. This closes both halves of §3.56's incident
at once: the tracked-path collision cannot occur (nothing writes an uncommitted copy over a tracked
path anymore), and a `main`-branch config edit no longer has a path into an unrelated in-flight PR's
history at all -- only that unit's OWN commits ever land on its OWN branch now.

**Nothing downstream regresses.** Every config/prompt read already went through `repo_workdir`
before this change (confirmed above), so removing the worktree-local fallback removes a write
nothing ever read. `tests/test_worktree.py`'s old copy-in/resync/discard tests (pinning the removed
behavior) are replaced by tests asserting the OPPOSITE -- that `ensure_unit_worktree()`/
`ensure_run_worktree()` never put `.reasona/` in the worktree at all.

## 3.59 `cycles.jsonl` rows carry `plan_name` -- the dashboard no longer reads another plan's event as this one's

**The incident.** `run-plan`'s dashboard Events panel showed a timestamp that did not match the
run being watched -- sometimes off by days. `dashboard_state._last_event_ts_by_stage()` reads
`.reasona/log/cycles.jsonl` (repository-wide, append-only, kept forever -- `cycles_log.py`'s own
docstring) and takes the most recent record per `stage_name` alone. Most plans in this repo use the
same generic per-unit stage names (`pr-1`/`pr-2`/`pr-3`, `plan-format.md`'s own default), so a
freshly started run's `pr-1` collided with every earlier, already-shipped plan's own `pr-1` in that
shared log -- confirmed live running `docs/plans/02-plan-document-ship.md`, where the file already
carried 117/131/161 pre-existing records for `pr-1`/`pr-2`/`pr-3` from earlier merged plans.

**The fix.** Every `cycles_log.record_*()` function (`record_dispatch`, `record_decision`,
`record_acceptance`, `record_ship`) gained a `plan_name: str | None = None` parameter, written onto
the row next to `stage_name`. Every production call site already had `plan_name` in scope --
`pr_cycle.run_pr_cycle()`, `final_phase.run_final_audit()`/`run_final_stage()`, and
`ship_gate.evaluate()` (which gained the parameter itself, threaded to its own
`_acceptance_outcome()`/`record_ship()` calls) -- so this is a pure plumbing change, no new state to
track. `dashboard_state._last_event_ts_by_stage()` now takes `plan_name` and filters every record to
it before taking the per-`stage_name` max; `collect_state()` already had `plan_name` to pass.

**Why no schema-version bump.** A record written before this fix has no `plan_name` key at all --
`record.get("plan_name")` returns `None`, which never equals a real (non-empty) `plan_name` string,
so a pre-fix row is correctly excluded from every post-fix query rather than needing a migration.
`SCHEMA_VERSION` stays at 1: nothing reads it to branch on row shape, and the filter degrades
exactly the way an absent record already does -- "no event yet" for that plan, same tolerance
`_last_event_ts_by_stage()`'s own docstring already documents for a unit never dispatched.

**Scope.** Display-only, same as the incident itself -- `run-plan`'s own execution, ledger and
resume behavior read from `ledger.json`, never from `cycles.jsonl`, and are unaffected.

## 3.60 `run_final_audit()`'s ordinary INCONCLUSIVE now retries -- the counter it never carried

**The incident.** Reported by a peer session dogfooding `run-plan` against `target-repo`
(plan 52, PR 4): `final_audit` blocked with `"final audit inconclusive -- verification did not
run"` after exactly ONE dispatch. `compliance-c1.raw.txt` never landed -- the underlying agent's
own stream showed a clean `exit=0` with the verdict text ("VERDICT: PAS...") cut off mid-write, no
timeout, no rate limit -- a transient write truncation, not a code defect in the audit itself.

**Root cause.** `cycle_gate.evaluate()`'s own `INCONCLUSIVE` branch already carries a bounded retry
budget (`inconclusive_attempts`/`max_inconclusive`, the same shape `pr_cycle.py`'s review/scan
loops use for `review_inconclusive`/`scan_inconclusive` -- see that function's own comment: "It
used to be passed as a literal 0 ... which made this branch return `inconclusive_retry` forever").
`run_final_audit()` passed a literal `0` for `inconclusive_attempts` on every cycle and, on
`decision.action == "inconclusive_retry"`, returned `False` immediately instead of looping -- the
counter this stage needed to retry like review/scan simply never existed here, even though the
worktree-GUARD-trip branch two cases above it (`guard_inconclusive`) already had the identical
pattern for a DIFFERENT inconclusive cause.

**The fix.** Added `final_inconclusive`, a local counter mirroring `guard_inconclusive` exactly:
passed as `inconclusive_attempts=final_inconclusive` to `evaluate()`, incremented and `continue`d
on `inconclusive_retry`, reset to 0 on any conclusive decision. `evaluate()`'s own cap still governs
termination -- once exhausted it returns `"abort"`, handled by the existing `fail`/`abort` branch,
so a genuinely stuck INCONCLUSIVE still blocks the unit, just after the same configured
`inconclusive_attempts` budget every other role gets, not on the first transient glitch.

## 3.61 A unit's own manifest `files:` now re-reads live per cycle -- its own fix could never widen it before (GitHub peer report, plan 52 PR 5)

**The incident.** Reported live by a peer session dogfooding `run-plan` (`target-repo`,
plan 52 PR 5): `compliance` flagged three CRITICAL poc-scope MUST_FIX findings -- files this PR
unit's own commits touched but never declared in its manifest `files:` -- and offered the standard
remedy its own prompt states: "add the file to THIS unit's manifest entry ... or revert". A dev fix
cycle correctly took the FIRST option, editing the plan document itself to widen PR 5's own `files:`
list, self-reported `MUST_FIX_FIXED: 3/3`, and committed. The very next `compliance` dispatch flagged
the identical three files as undeclared anyway -- and kept doing so through both of the stage's
escalations, ending in `stop-the-world`.

**Root cause.** `_pr_unit_context_block()`'s `[Manifest files for this PR unit]` trailer is built
from `files`/`pr_section`, both of which `run_pr_cycle()` receives as a one-time snapshot --
`orchestrate.run_plan()` parses the WHOLE plan document exactly ONCE, at process start
(`resolve_plan_units(plan_text, workdir)`), into every unit's `UnitPlan.files`/`.section`, and that
snapshot is threaded unchanged through every dispatch for the unit's entire life. Diffing the two
scan cycles' actual prompt files confirmed it directly: `compliance-c2.prompt.txt` and
`compliance-c3.prompt.txt`'s trailers were byte-identical, even though the fix commit BETWEEN them
had genuinely widened the plan document's own `files:` entry. The one documented way to close this
exact finding was structurally unable to ever take effect within the same run.

**The fix.** `_current_unit_manifest()` (`pr_cycle.py`) re-reads the plan document's CURRENT content
from `workdir` -- this unit's own worktree, the exact checkout a fix commit to it lands in -- and
re-parses just this unit's own manifest entry (`plan_compile.parse_manifest_units()`, falling back to
`parse_plan_units()`), returning fresh `files`/`section`. Falls back to the original snapshot on
anything that keeps a live re-read from being trusted (no `plan_path` threaded through, e.g. a test
or `make-plan`'s own driver; the plan file unreadable; a re-parse that no longer finds this unit's
entry at all) -- never raises into the middle of a cycle. Called at the top of EVERY review and scan
cycle (same place `dev_limits`/`models` already re-resolve fresh each cycle), rebuilding
`pr_context_block` and the cycle's own `review_profile_prompt`/`recheck_profile_prompt`/
`bugbot_prompt`/`compliance_prompt` from it -- not concatenated once before the loop the way it
used to be. `docs_only` (whether bugbot dispatches at all) is re-classified from the same fresh list
each scan cycle for the identical reason. `run_pr_cycle()` gained a `plan_path` parameter (the plan
document's real filesystem path, the same value `orchestrate.py` already threads to
`dispatch_unit_cycle0()`'s prompt) so it can resolve the live file's location relative to
`repo_workdir`, then read it from `workdir`; `orchestrate._process_unit()`'s own `_dispatch_cycle()`
now passes it through.

**A side effect, and why it is correct rather than a scope creep.** `files` is also what
`_run_dev_fix()` treats as this unit's allowed edit scope for its OWN next fix dispatch -- refreshing
it live means a widened manifest reaches dev's own scope too, not only compliance's read of it. This
is the same value by construction: the manifest a fix legitimately widened is exactly the scope a
LATER fix on the same unit should also be allowed to touch, not a narrower or different one.

## 3.62 §3.61's own follow-up: memory freshness, a per-unit error-scoping bug, and a widening guardrail

**Raised by the operator directly, right after §3.61 shipped, asking specifically what side effects
the live re-read could have.** Three concrete answers, not general reassurance:

**1. `memory_block` was left frozen on purpose in §3.61 -- now refreshed too.** The original fix
deliberately kept `memory.select(log_workdir, files)` computed once, reasoning that memory retrieval
is "a prioritization heuristic, not a correctness gate." True, but it meant a file a fix newly
declared (exactly the case §3.61 exists to unblock) never surfaced ITS OWN prior-recurrence history to
the very next cycle's reviewer -- an asymmetry with no real justification once named. `memory_block` is
now recomputed alongside `files` at the top of every cycle in both loops, from the same live list.

**2. A real bug in §3.61's own fallback logic, not a hypothetical.** `_current_unit_manifest()`
fell back to the prose-only parser (`parse_plan_units()`, no manifest data at all) whenever
`parse_manifest_units()` returned ANY `errors` -- but that function validates the WHOLE plan
document and returns one SHARED error list; a defect in a completely different PR unit's
`acceptance:` block (or a missing `## PR <M>:` section for unit `M`) set `errors` non-empty
globally while THIS unit's own `index`/`files`/`section` had already parsed cleanly. The fix
discards a perfectly good manifest read over a sibling's unrelated defect. Corrected to trust
`units` (which `parse_manifest_units()` always returns per-entry, error or not) directly, falling
to the prose parser only when `units` itself comes back empty -- no frontmatter manifest at all.
This also closes most of the operator's own worry about the ship-stage propagation case (a sibling
unit's `sync_main()` merging THIS unit's now-merged manifest edit in): as long as a merge (or
conflict resolution) leaves the SYNCING unit's own entry intact, an unrelated defect elsewhere in
the document no longer degrades its scope-check quality. A conflict that corrupts the syncing
unit's OWN entry specifically is not something a parser can recover from either way; `console.report()`
now logs whenever `errors` is non-empty but this unit's own entry still resolved, so that case is at
least visible rather than silently absorbed.

**3. Guardrail against unbounded self-widening.** Nothing previously stopped a fix dispatch from
declaring a file it never even touched, pre-emptively growing its own future scope with no
corresponding work. `_current_unit_manifest()` now diffs a newly-added file (one not already in the
CARRIED-FORWARD snapshot) against `ci_gate.changed_files(workdir, base_branch)` -- the same live,
never-cached diff `_run_dev_fix()`'s own CI classification already reads -- and drops (with a
`console.report()`) any addition this unit's own commits did not actually make. A file already
trusted from an earlier cycle, or declared by the plan author from the start, is never re-checked
this way. This keeps "add the file to THIS unit's manifest entry" (compliance's own sanctioned
remedy) tied to work the unit actually did, rather than a free pass to grow scope declaratively.

Not addressed: cross-unit ownership collision (two units, on separate branches, each independently
widening their own manifest to claim the same file without seeing each other's edit). Compliance's
own prompt already reasons about this via LLM judgment when it evaluates a widening (the peer
session's own incident showed exactly this reasoning, checking for `depends_on`/parallelism
conflicts before accepting a widening) -- a hard, code-level cross-branch check would need every
unit's live worktree state, which is neither available nor reliably fresh across concurrent
worktrees, and was judged not worth the complexity for now.

## 3.63 A `not fixed:` line lost its own `-- <why>` across a same-dispatch multi-write (GitHub peer report, plan 52 PR 6)

**Root-caused by §3.66.** The mitigation this section describes (the "write it once" prompt warning)
stayed useful advice but stopped being the actual fix once §3.66 removed the file-write step this
incident depended on entirely -- kept below for the incident record.

**The incident.** Reported live by a peer session (`target-repo` plan 52 PR 6): an escalated
dev-fix dispatch's final `backend-c4.raw.txt` carried `- not fixed: crates/target-audit/src/lib.rs` with
no `-- <why>` -- a MUST_FIX contract violation (`fix_account.py`'s own `require_reason=True` for
MUST_FIX). The dispatch's own stream-json log showed the SAME output file `Write`-tool'd three times
within one dispatch: the first write had no reason either, the SECOND had a correct, specific one
("line 213 targets ... not `should_record`; the truncated note gives no concrete claim ... I could
verify"), and the THIRD (final) write recomposed the account from scratch and dropped it again.
Dev's underlying judgment was right (the finding's cited location was stale and unverifiable, a
legitimate decline) -- the bug was purely a later full-file write clobbering an earlier one's content.

**Two contributing gaps, both closed.**

1. **No live signal.** `fix_account.summarize()` already computes `reason_missing` on every dev-fix
   dispatch (§3.51) -- but nothing reads it except `cycles-report`'s OFFLINE analytics, long after a
   run finishes. `_run_dev_fix()` now calls `console.report()` the moment a MUST_FIX `not fixed:`
   line comes back with no reason, at zero cost and without gating anything (the module's own
   docstring: "Recorded, never acted on... a builder's own report of its work is worth logging and
   not worth trusting" -- this is still true; the account is not more trustworthy for being reported
   live, only more VISIBLE while a run is still in progress).

2. **No warning against the actual root cause.** `_build_role_description()` -- the single point
   every role dispatch's prompt passes through -- told a role to write its output "as your final
   action, then stop," but never said the file should be written EXACTLY once. A role composing its
   account iteratively (writing a draft, revising, writing again) has no signal that a later write
   can silently drop content only an earlier one had. The instruction now says so explicitly, with
   this exact incident as the example.

**Why not a re-verification gate instead.** The peer session's own first proposal was a shape-only
parser gate (no LLM call, same pattern as `cycle_gate.py`'s/`squash.guard()`'s existing shape checks)
that would force an extra cycle whenever `reason_missing > 0`. Not adopted: `fix_account`'s findings
are never what decides convergence -- the NEXT review/scan cycle re-inspects the actual code
independently regardless of what dev's account says, so a missing reason costs nothing but audit-trail
quality, and spending a whole fix cycle to recover a lost STRING would burn real budget (§3.53's own
incident) on a problem the live console warning + the sharper instruction already address at the root,
for free.

## 3.64 A recurring finding now tells dev to self-verify, not just re-try (GitHub peer follow-up, plan 52 PR 6)

**§3.63 fixed the wrong half.** The peer session that reported §3.63's incident (a lost `-- <why>`)
followed up pointing out that fix addressed a cosmetic account defect, not what actually killed the
PR: a HIGH finding (`filter_allow_rows`) survived 5 review cycles and 2 escalations. Dev's own
account claimed `fixed:` every round -- each time by adding a new negative test -- but the test never
actually exercised the code path the finding named (the `reason_volume_metrics`-instrumented
pipeline), so nothing the next reviewer could re-verify ever changed. Cycle budget was never the
constraint; dev repeatedly believing its own fix worked, with nothing forcing it to check, was.

**The fix: a stronger, targeted instruction, not a gate.** `cycle_gate.GateDecision.evidence[
"recurring_keys"]` already existed (§3.42/§3.45) -- the set of THIS cycle's MUST_FIX keys that
survived an earlier fix, computed on every `spawn_fix`/`spawn_fix_escalated` decision regardless of
whether escalation itself fired this round. It reached nothing before this: `_prior_cycle_lines()`'s
existing `[Prior cycle at this location]` note is intentionally soft (LOCATION-based, roughly half a
false positive per §3.42's own measurement) and only ever hints that a repeat MIGHT be the same
problem. `recurring_keys` is a different, stronger signal -- the identical `Finding.key()`
(path+symbol+contract), not just location -- so it earns a separate, directive note:
`_RECURRING_KEY_LINES` in `role_prompt.py`, attached only to the specific finding(s) actually named
in `recurring_keys`, telling dev to `git diff` the exact location to confirm it really changed, and
-- if the fix relies on a new or changed test -- to confirm that test actually exercises the
mechanism the finding names, not just that a test exists.

**Threaded through both `_run_dev_fix()` call sites** (`pr_cycle.py`'s review and scan loops) and
`final_phase.run_final_audit()`'s own fix dispatch, all three already having `decision.evidence` in
scope from their own `evaluate()` call. Never gates -- same reasoning as §3.63: this is an
instruction improving what dev is asked to DO before claiming a fix, not a check the pipeline enforces
after the fact; the actual gate on whether the finding is really gone stays exactly what it always
was, the next cycle's independent re-review of the code.

## 3.65 The dispatch prompt is now always logged to disk, short or long

**The incident.** Debugging `backend-c4`'s own escalated fix cycle (the incident behind §3.63/§3.64),
the operator went to read exactly what follow-up instruction that dispatch had actually been given --
and found nothing. `_prompt_for_argv()` only wrote a `.prompt.txt` sidecar when the prompt exceeded
`PROMPT_ARGV_THRESHOLD` (8,000 chars); a SHORT follow-up prompt (a `--resume` cycle's own "keep fixing
these MUST_FIX findings" text) went straight into argv and left no trace anywhere once the process
exited. `log_path` only ever captures the CLI's own system/assistant/user stream events -- never the
command line it was invoked with -- so that prompt was genuinely unrecoverable after the fact.

**The fix.** `prompt_path.write_text(prompt, ...)` now runs unconditionally in `_write_prompt_file()`,
before the threshold check (in the separate `_prompt_for_argv()`) that decides ONLY what argv itself
carries (the prompt inline when short, a pointer at the file when long -- that split exists purely to
avoid an OS argv-length limit, unrelated to logging). The `.prompt.txt` sidecar is now always there to
read, whether or not argv also carried the prompt inline. At the time this section was written, the
write was still scoped to `reads_paths = True` providers only -- `ocr` never called it at all
(`run_role()`'s own `if provider.reads_paths` branch also guarded the write, not just argv). **Superseded
by §3.95: `ocr` is now written too; only the argv pointer stays conditional on `reads_paths`.**

## 3.66 Every role's output now comes from the dispatch log, never a role-written handoff file

**Root-caused, not just mitigated.** §3.63 warned dev off rewriting its own output file more than
once; §3.64/§3.65 kept chasing consequences of the same underlying design (a role's account living
in a separate, re-writable artifact). Asked directly what the actual fix would look like, tracing
the file-handoff convention's own history settled it: `2f804b5` (this project's founding commit)
introduced it explicitly to work around `legacy run`'s own subprocess boundary -- "the agent is
made to write its result to a file, and that file is read back as the result" -- because the former framework,
a third-party task runner, gave the caller no other way to retrieve an agent's final answer.
`docs/plans/01-native-agent-provider.md` (the plan that later replaced the former framework with this project's
own direct CLI dispatch) inherited the convention as a given premise rather than re-examining it --
even though native dispatch, unlike the former framework, captures the agent's own log directly and already had
`provider.extract_result()` implemented for every provider, proven working end-to-end for `ocr`
(a tool with no write access at all) since the day that path was added. The file-write was never
reconsidered once its original reason (the former framework) was gone.

**Verified empirically before touching anything.** Two live `claude -p --output-format stream-json`
dispatches, run directly against the real CLI: a 60-item (~12KB) and a 240-item (~100KB) synthetic
reply, each asked back byte-for-byte verbatim. Both came back through the `type: "result"` event
with zero truncation, well past any real review report's realistic size -- the one concrete risk
worth checking before relying on the mechanism `ocr` already trusted.

**The fix.** `_build_role_description()` (`pr_cycle.py`, the single point every role dispatch's
prompt passes through) no longer asks a role to write its output to `raw_output_path` as an explicit
action -- it asks for the complete output directly as the final answer. `run_role()` extracts that
answer itself, via `provider.extract_result()` on the dispatch's own log, and writes it to
`raw_output_path` -- the SAME artifact shape (and path) every downstream reader (`cycles_log`,
`fix_account`, `parse_role_output()`) already expected, so nothing downstream changed at all; only
who produces the artifact differs. `_collect_extracted_text_result()` generalizes `ocr`'s own
`_collect_stdout_result()` extraction pattern to the plain MUST_FIX/ADVISORY/VERDICT text contract
every other role's output already is (`_collect_stdout_result()`'s JSON-parsing tail stays
`ocr`-specific, untouched). `ship_plan.py`'s `_dispatch_doc_fix()` -- a SEPARATE dispatch path that
calls `agent_dispatch.run_role()` directly, bypassing `pr_cycle.run_role()` entirely, and whose own
handoff file `gh_review.py` reads for `DEFERRED:` bullets -- carried an identical, independent
file-write instruction; fixed the same way, in the same commit.

**This closes the whole incident class at the root, not just the one shape of it §3.63 patched.**
There is no longer a separate, re-writable artifact for a role's own multiple `Write` calls to
clobber -- the account is whatever the CLI's own terminal answer event says, captured once, by the
CLI itself, not assembled by the role across turns. `provider is None` (an adapter nobody registered
-- a test double, since a real misconfiguration already fails loudly one frame up in
`agent_dispatch.run_role()`) falls back to the pre-existing file-wait behavior unchanged, the only
way that path is reachable at all today. Verified end-to-end against the real CLI for both dispatch
paths (a plain review-shaped prompt through `pr_cycle.run_role()`, and a doc-fix-shaped prompt
through `ship_plan._dispatch_doc_fix()`) before merging, not only unit-tested against fakes.

## 3.67 A resumed final phase no longer re-audits code it already cleanly audited

**Raised directly by the operator**, walking through a real cost: `52-dev`'s dev process stopped
mid-final-phase and, on resume, took a long time re-verifying a unit whose final phase had already
converged. Two things were worth separating.

**First, whether this contradicts §3.61-style "independent look" design.** It does not, and the
operator's own reasoning got there first: `_warm_audit_session()`'s "never promoted to
`session_store`'s plan-wide persistence... undermining the very independence it exists for" is a
rule about the SESSION (whether the model remembers a prior look at code that has since changed),
not about whether the audit dispatch happens at all. Skipping a second independent look at CODE THAT
DID NOT CHANGE since the first one already looked at it and passed is not "trusting a stale record
over a fresh one" -- there is nothing fresher to look at than the identical bytes.

**Second, whether a concurrent sibling merge is the same failure mode as stop-then-resume.** Also
not quite: `run_final_phase()`'s own round loop already tracks `sync_changed`/`audit_changed`/
`ship_changed` per round and returns "passed" the moment nothing changed (§3.14 onward) -- a
sibling's merge landing mid-run is only re-audited when `sync_changed` fires, i.e. it actually pulled
something new in. Continuous execution already knows what changed; a process restart does not, and
that asymmetry -- not the sibling-merge scenario -- is the actual gap.

**The actual gap, confirmed in-session.** `orchestrate._persist_budget()` already exists
and is already wired in, closing the SAFETY half of this (a resumed unit no longer gets a free
`final_cycles`/`sync_cycles`/`ship_cycles` budget). But nothing persisted the SPEED half: every
resume still restarts `run_final_phase()`'s round loop at `round_ = 0` and, since `should_run_
final_audit(budget)` is a coarse "was any fix ever spent" check with no notion of "since when", it
re-dispatches round 1's `final_audit` from a fresh session even when the code has not moved a single
byte since an earlier (since-stopped) run's own clean PASS.

**The fix.** `_load_final_audit_clean_sha()`/`_save_final_audit_clean_sha()` checkpoint the `head_sha`
a `final_audit` round last got a clean PASS at, into the same unit-ledger `progress` dict
`_persist_budget()` already merges into (load-set-one-key-save, never a wholesale overwrite). Every
round, right where `should_run_final_audit()` would otherwise unconditionally proceed, `run_
final_phase()` first re-reads `head_sha` (AFTER that round's own `sync` already ran -- main may have
moved) and compares it to the checkpoint; a match skips the `run_final_audit()` dispatch entirely for
that round, exactly as if `should_run_final_audit()` itself had returned `False`. A mismatch (the
ordinary case: first run, or genuine code movement since the last clean audit) dispatches a real,
fully independent audit as before, and a PASS re-checkpoints the new `head_sha` afterward. Nothing
here weakens the recurring-MUST_FIX-key cross-round check, the round cap, or the escalation/
convergence machinery -- they only ever run when an audit actually dispatched.

## 3.68 `is_up_to_date()` compared against a local ref it never refreshed itself

**Raised by `52-dev`**, investigating a merge-race concern on a repo with no branch protection: does
`run_final_phase()`'s proactive sync leave a window between drift detection and the actual
squash-merge for another PR to land unnoticed? `run_final_stage()` already re-checks `is_up_to_date()`
immediately before `squash_merge()` (not only after the round's own `sync_main()`), and already retries
the whole final phase at round+1 on a `gh pr merge` failure classified as a race (`_is_merge_race_
failure()`) -- so the reported design was sound. Verifying it surfaced a narrower, real bug in the
"immediately before" half of that claim.

**The bug.** `is_up_to_date()` never fetched. It only ran `git merge-base --is-ancestor <base> HEAD`
against whatever the local `origin/main` ref already pointed to -- and the only thing that ever moved
that ref was the SAME round's earlier `run_sync_cycle()` call, which runs before `final_audit`/
`ship_gate`, not after. A commit landing on the real remote during those two steps' own runtime
(minutes, `final_audit` in particular runs a bounded cycle loop of its own) was invisible to this
check: the local ref was already stale by the time `is_up_to_date()` ran, and it never asked git to
refresh it. The check's own docstring ("re-checked immediately before merging... base can advance
between the two") described exactly the case it did not actually cover.

Without GitHub branch-protection's "require branches to be up to date" (strict status checks), this
was the ONLY local safety net for that window -- `gh pr merge --squash` itself does not require the
PR branch to contain the current base absent that setting, so a drifted-but-textually-clean merge goes
through with no error to classify. Nothing in this repo's own code could catch it.

**The fix.** `is_up_to_date()` now runs `git fetch <remote>` first, same remote-derivation and
fetch-then-compare shape `sync_main()` already uses, before comparing. A fetch failure returns
`(False, "git fetch ... failed: ...")` rather than silently comparing against a stale ref. Confirmed
with a real three-clone fixture (`test_up_to_date_fetches_base_before_comparing`): a commit pushed to
`origin` from a THIRD clone, invisible to `work`'s local `origin/main` ref until this call's own fetch,
is now detected (`ok=False`) where it previously read as `ok=True`.

**What this does not fix.** The window between this call's `git fetch` and the actual `gh pr merge`
API call is still open -- git's local state and GitHub's server-side state are two different systems,
and only branch-protection strict mode closes that gap atomically at merge time. This narrows the
window from "however long `final_audit`/`ship_gate` take" to "network round-trip latency," it does not
close it; enabling strict mode on any repo this pipeline ships to remains the operator's own decision,
outside this repository's code.

## 3.69 The ship stage was silent for hours, and PR-6's own size was never flagged upstream

**Raised by `52-dev`**, after a real 10+ hour ship stage on a genuinely cross-cutting PR unit (plan 52
PR 6, `ReasonVolumeAxis` repartitioned across four crates) forced a `kill -9` of the operator's
`run-plan` process. `recurrence.survived` confirmed this was NOT a stuck non-convergence loop -- 5-6
rounds, each finding a genuinely NEW defect `final_audit` had not seen before, each fixed and passed
within its own round. Two separate gaps, one on each side of the pipeline.

**Gap one: `run-plan`'s only progress channel, silent exactly where it mattered most.**
`reasona.console`'s own module docstring says it plainly -- `run-plan` prints nothing to the
terminal by design, and `console.report()` is the deliberate exception, "the DRIVER's own voice."
Before this, every call site in `final_phase.py`/`pr_cycle.py` used it for exactly two things: a
`reasona stop` being honored, and a manifest-widening/defect notice. Nothing reported the ordinary
case -- a round, a cycle, a fix dispatch actually happening. An operator watching a live run had no way
to tell "still working, slowly" from "stuck" without going around the driver's own channel entirely and
reading `.reasona/log/dev/<plan>/pr-N/` file mtimes by hand. `run_sync_cycle()`, `run_final_audit()`,
`run_final_phase()`, and `run_ship_cycle()` each now report at their own dispatch points -- a sync
conflict-fix cycle, a `final_audit` cycle starting, a MUST_FIX found and a fix dispatched, a `final_audit`
skipped via §3.67's checkpoint, a round starting, a ship-gate fix cycle -- so a long-running unit now
narrates itself the same way a `--job`-concurrent run's per-unit prefix already lets an operator follow
several units at once (this module's own docstring).

**Gap two: nothing upstream, at plan-authoring time, ever flagged that PR 6 was this wide to begin
with.** The root cause was not an execution-stage defect -- it was blast radius, decided when the plan
was written, not when it ran. `plan-ralf`'s consolidate pass (now ported into `make-plan`,
`reasona/plan/reference/prompts/rust-plan/consolidate.md`) already checks ONE direction --
"MERGE OVERLAPPING PRs" -- but nothing checked the opposite: a single, legitimately-coherent PR unit
spanning enough distinct crates that its OWN size, not any defect in it, is what will make the ship
stage expensive. `check_plan.py`'s deterministic `advisories` (never blocking, `orchestrate.py`'s
`_advisory_findings()` already feeds them straight into the plan-authoring dev-fix dispatch as
`ADVISORY` findings -- the exact "candidate list, human judgment" shape `52-dev` asked for) is where
this belongs: `_CRATE_OF`/`_BLAST_RADIUS_CRATE_THRESHOLD` (3) now flag a PR unit whose `files` span 3+
`crates/<name>` directories. A repo not laid out under `crates/` never sees the advisory; a plan that
crosses the threshold gets it fed to the SAME dev role already authoring/revising the plan during
`make-plan`'s own loop, to accept or reject by judgment -- never a hard split, matching `52-dev`'s own
"crate count alone can false-positive on a shallow rename" caveat.

Two smaller proposals from the same report -- a wall-clock cap on `final_audit`'s round loop, and
narrowing `ci_fast_command`'s re-verification scope to only the crates a round actually touched -- were
deliberately left out of this change: both trade real safety (a genuinely converging long tail vs. a
stuck loop; cross-crate regressions `ci.fast`'s current whole-workspace run would catch) for speed, and
neither has a clearly-right default yet. Observability was the one everyone actually needed first --
`52-dev`'s own framing: "실제 결함 때문이든 다른 이유든, 사용자 입장에서 '몇 시간 동안 아무 신호 없음'이
가장 큰 불안 요인이었다."

## 3.70 The 8-hour ship stage's own evidence had been destroyed by a filename collision

**Follow-up to §3.69.** `52-dev`'s forensic read of a real 8-hour ship stage (target-repo
plan 52 PR 6, the same incident §3.69 responds to) initially concluded `compliance-c2.log`'s own
dispatch took 7h48m to produce its first byte -- prompt.txt written at 08:46:26 UTC, the log's own
first `stream-json` event at 16:34:44 UTC, everything after that normal-speed (`duration_ms` 22.3
minutes). Several hypotheses were checked and rejected in turn (macOS sleep -- ruled out, the operator
was actively using the machine remotely; `--job` thread contention -- ruled out, no other PR unit had
any file activity in that window; a container/VM pausing independently of the host -- ruled out, `uname`
confirmed bare macOS with `launchd` as PID 1) before the operator directed a DIRECT read of the actual
`~/repository/target-repo` logs rather than continuing to relay hypotheses through a peer
session.

**What the direct read found.** The real `timestamp` fields INSIDE `compliance-c1.log`/`-c2.log`/
`-c3.log`'s own JSON events tell a different story than their file mtimes: `c2` ran 16:34-16:56 (normal),
`c3` ran 17:08-17:12 (normal), and `c1` -- the file everyone assumed was the FIRST cycle -- actually ran
17:26-17:36, the LATEST of the three. The reason: `pr_cycle.py`'s SCAN-stage compliance dispatch and
`final_phase.py`'s `final_audit` compliance dispatch both used `role="compliance"` with no distinguishing
label, so both write `compliance-c{cycle}.log` -- and `run_final_audit()`'s own `cycle` counter resets to
1 on every ROUND, so a later round's cycle 1 silently overwrites an earlier round's. The genuine cycle-1
audit that actually triggered `backend-c1`'s fix was never recoverable -- its own log had already been
overwritten by a subsequent round before anyone looked. `gh pr checks`/`gh run list` against the real PR
Independently ruled out a slow-CI-wait explanation too: CI ran twice, both times in under 8
minutes, nothing pending in between.

**The same collision, three more places.** `role="backend"`, also unlabeled, is shared by THREE
independent fix dispatchers: `_run_conflict_fix()` (sync), `_run_dev_fix()`'s own call inside
`run_final_audit()`'s fix loop, and `_run_ship_fix()` (`ship_gate`) -- each with its own `cycle` counter
starting at 1, so any two of them landing on the same cycle number overwrite each other's
`backend-c{cycle}.log` too. The true dispatch history of an incident like this one is, in general,
unrecoverable after the fact without a fix -- not just inconvenient to read.

**The fix.** Every one of these four dispatchers now takes a scope-specific label, threaded from the
caller that actually knows which stage/round it is:
- `run_final_audit()` takes `round_num`, labels its own compliance dispatch `final-audit-r{round_num}`,
  and passes `label_suffix=f"final-r{round_num}"` into its `_run_dev_fix()` call
  (`backend-final-r{round_num}`/`backend-escalated-final-r{round_num}`).
- `run_sync_cycle()` takes `label` (default `"sync"`, unchanged for a caller that never distinguishes
  scope), prefixing its own conflict-fix/CI-fix dispatches (`{label}-conflict`/`{label}-ci`).
  `run_final_stage()`'s pre-ship sync passes `"sync-preship"`; `run_final_phase()`'s round loop passes
  `f"sync-r{round_}"`.
- `run_ship_cycle()` takes `round_num`, labels its fix dispatches `ship-fix-r{round_num}`.

`_run_dev_fix()`'s own docstring already explained why `escalated_model is not None` needs a distinct
label from the plain case (a shared `DispatchTracker` streak key would misattribute an escalated
model's failure to whichever ran second) -- `label_suffix` is appended to BOTH forms identically, so
that distinction survives unchanged; only a caller that opts in by passing it gets the extra scoping.

**Why `RoleRunResult.is_final_audit`, not `.role` matching, identifies the audit dispatch.**
`_round_final_audit_keys()` (the recurring-MUST_FIX-key-across-rounds check, §3.14 onward) and
`run_final_stage()`'s own `TailResult.final_audit` picker both used to match `dispatch.role ==
"compliance"` to find `final_audit`'s own dispatch among a round's mixed list. Once that dispatch
carries a round-scoped LABEL, `RoleRunResult.role` becomes that label (`pr_cycle.run_role()`'s `file_key
= label or role`) in production -- but several existing unit tests' hand-rolled `run_role_fn` doubles
build `RoleRunResult(role=role, ...)` directly from the bare `role` KWARG, never replicating that
`file_key` substitution. Matching on `.role` would therefore have silently broken in every one of those
tests while continuing to work in production -- exactly the kind of test/production divergence that
should never be papered over by chasing test failures with more test-specific logic. `run_final_audit()`
instead sets a new `RoleRunResult.is_final_audit = True` directly on its own dispatch (mirroring how
`guard_tripped` is already set the same way, in the same place) -- immune to whether a caller's stub
replicates `file_key` logic, and unambiguous regardless of what `.role`/label happens to say.

## 3.71 Observability extended to review/scan, ci-fast, gh-review, and gh-pr

**Follow-up to §3.69/§3.70.** Asked directly whether more of this pipeline deserved the same
`console.report()` treatment §3.69 gave `final_audit`/`ship_gate`/sync, the answer was yes -- the SAME
blind-spot class existed in four more places, three of them busier than final_audit itself:

**1. `pr_cycle.py`'s review and scan loops.** Before this, `console.report()` in this file carried only
"stop honored" and the dev-fix `reason_missing` notice -- exactly the gap `final_audit`'s own cycle loop
had until 0.1.35, never applied to the stage that usually runs the MOST cycles of the whole pipeline
(review/recheck, then bugbot+compliance scan, BEFORE final phase even starts). Both loops now report at
the same three points `final_audit` does: dispatching a cycle (route/reviewer-count for review,
bugbot+compliance-vs-compliance-only for scan), a clean pass, and a MUST_FIX triggering a fix dispatch.

**2. `ci_gate.run_fast()`.** `_run_dev_fix()` (shared by review, scan, `final_audit`, and indirectly
`ship_gate`'s own fix loop) and `run_sync_cycle()`'s post-conflict-resolution check both call this as a
plain blocking subprocess with no dispatch log of its own -- the exact class of invisible block §3.70's
`ship_gate` fix closed, except THIS one runs after every single fix dispatch across the whole pipeline,
far more often than `ship_gate`'s acceptance check. Both call sites now report which command is about to
run before blocking on it.

**3. `gh_review.run_gh_review()`.** Its own poll loop -- bounded by `max_wait_seconds`, potentially the
single longest wait in the whole pipeline -- had ZERO `console.report()` calls. §3.70's own investigation
independently confirmed this loop was NOT what filled the 7.5-hour gap that time (`gh pr checks`/`gh run
list` showed nothing pending), but a future incident could easily be a genuine slow-CI or slow-bot wait,
and the loop would say nothing about it either. Now reports once at entry, once per observed state change
(`_progress_signature()` already tracks this -- reused instead of reporting every raw poll, which would
spam a `poll_interval_seconds`-paced log with near-duplicate lines), and once before each fix dispatch
(ordinary or backlog-only).

**4. `gh_pr.run_gh_pr()`.** PR creation itself was silent -- no confirmation that a PR was even opened
until the caller's own eventual result. Reports the PR url on success.

None of these four change any decision logic -- every addition is a `console.report()` call at an
existing branch point, never a new branch. Six regression tests (one per addition, plus review+scan
combined) confirm the message text and, via the same before/after check every fix in this dogfooding
session has used, that each one is absent without its own fix.

## 3.72 A killed dispatch's log read identically to an ordinary failure

**Follow-up to §3.70/§3.71, raised by `52-dev`.** Two things followed from the same 8-hour ship-stage
investigation: `runner.py`'s three run modes kill the child and set `rc = 124` on a wall-clock timeout,
but the `.log` file itself just stops -- the redirected child stdout ends where the kill happened, with
no marker naming WHY. `DispatchResult.returncode` does carry `124` up to `agent_dispatch.run_role()` and
into `RoleRunResult.error_detail` ("dispatch exit=124 ..."), but nothing downstream treats that
differently from any other nonzero exit -- a reader has to already know 124 is this module's own
timeout convention (coreutils-style, not a real child exit code from anywhere else in this pipeline) to
recognize it as one. The user's own follow-up hypothesis -- that PR-6's dev-fix dispatches (a genuine
four-crate rewrite) may have simply exceeded `dev_dispatch_timeout_s` (3600s) repeatedly, each kill
restarting the same work from scratch -- could not be checked either way: the evidence needed to tell
"killed for time" apart from "failed for some other reason" never existed in the first place.

**The fix.** `runner.py`'s three run modes (`_run_pipe`/`_run_pipe_merged`/`_run_pty`) each gained a
local `timed_out` flag, set ONLY on the branch that actually kills the child for running past `timeout`
-- never derived from `rc == 124` after the fact, since a child's OWN exit code can coincidentally BE
124 (`exit(124)`, nothing to do with a timeout) and reading rc alone cannot tell the two apart (caught by
a dedicated negative test before this landed). When `timed_out`, `[TIMED OUT after {timeout}s]` is
written to the log right before the existing DONE marker, and `run()` returns it to its caller as
`RunResult.timed_out`. `agent_dispatch.run_role()` and `warmup.warm()`
-- the two places a `DispatchResult`/`WarmupOutcome` return with `rc == 124` -- now also call
`console.report()` with that same message, live, distinct from an ordinary failure's report.

**The log marker is punctuation for a reader; it is never data for a caller.** This is the invariant
the fix above has to be read with, and it was learned the expensive way. `run_role()`/`warm()`
originally recovered `timed_out` by SEARCHING the log for the marker -- and a dispatch log carries
whatever files the role read. This document documents the marker verbatim, so every role that opened
this file quoted it into its own stream and was then reported killed while exiting 0 well inside its
budget. Downstream that is not cosmetic: `pr_cycle`'s dev-fix loop re-dispatches a timed-out fix with a
notice telling it to resume work it had in fact finished, up to `inconclusive_attempts` times. Measured
on plan 06, whose every unit declared this file. The general rule, which any new marker must follow:

> **reasona never learns a fact about its OWN actions by reading text an agent can write.** The runner
> performed the kill, so the runner states it. A marker in the child's stream may punctuate that record
> for a person reading the file; nothing may parse it back.

`was_timed_out()` -- the tail-anchored parser that was the first attempt at a fix -- was deleted with
its three tests once `RunResult` left it with no callers. Hardening a parse that should not exist is
not the same as removing the parse. Nine
regression tests (three run modes' positive case, the merge_logs and PTY variants, the coincidental
exit-124 negative case, `run_role()`'s positive/negative console cases, and `warmup.warm()`'s) confirm
each, verified absent without its own fix first.

**What this does not answer.** The user's own dev-fix-timeout-loop hypothesis for PR-6 specifically
remains unconfirmed -- that incident's own logs were already overwritten (§3.70) before this fix existed
to mark them. Only a FUTURE recurrence can be diagnosed with it.

## 3.74 A dispatch that never ran is INCONCLUSIVE, not a verdict on the model

**Asked directly**, after the `ci_gate` timeout fix: agent dispatch is an external process too — what
happens when it fails? The same defect was there, one layer up.

`pr_cycle`'s classification of a dispatch that produced no usable result was a single test on the exit
code: `RoleStatus.INCONCLUSIVE if dispatch.returncode == 0 else RoleStatus.ERROR`. `ERROR` earns
`cycle_gate.evaluate()`'s immediate "role/model unavailable — hard blocker, never swap" abort with zero
retries. A timeout exits 124, so a dispatch killed for wall clock aborted the unit and reported the
model as unavailable, having established nothing about it either way. That inverted the tolerance: a
process that ran and wrote garbage got three attempts (`inconclusive_attempts`), one that never ran at
all got none — even though "verification did not run" is `INCONCLUSIVE`'s own definition.

`_status_for_failed_dispatch()` now decides it in one place, and transience is
`_shell.TRANSIENT_EXIT_CODES` — the same authority the `gh`/`git` calls already use, so "which failures
are worth another attempt" is settled once. Only its exit-code half applies here: `_shell.is_transient()`
also matches text, but only on a separate failure channel, and an agent dispatch has none — its log is
one merged stream of the role's own words, so matching them would read a review that happens to discuss
a timeout as this dispatch timing out.

Nothing is destroyed by the old behavior — a blocked unit keeps its commits — so the cost was a
misattributed abort and a lost retry, not lost work.

**Which roles this reaches.** Only the read-only ones. `evaluate()` is fed a reviewer's, a scanner's, or
the audit's result, never a dev fix's — every use of a fix dispatch's `review_result` is
`cycles_log.record_dispatch()`, i.e. the record, not a gate. And those roles are bracketed by
`worktree_guard` in a `try/finally`, so a dispatch killed for time still has its partial writes reverted
(`reset --hard` + `clean -fd`) before anything retries. The retried role therefore starts from a clean
tree, which is what makes retrying it safe at all.

**A dev dispatch is the case that IS unsafe to retry blindly, and it is handled separately.** Its
half-finished edits are deliberately KEPT — they are what a later investigation reads to find out why it
stalled — so the tree is neither the base nor a finished fix. Advancing to a review cycle over that
state would have a reviewer report findings about work nobody finished, and dev would then be dispatched
against its own interrupted state described back to it as defects. `_run_dev_fix()` therefore resumes
the dispatch in place, bounded by `inconclusive_attempts`, prepending `RESUME_NOTICE` so the resumed
dispatch is told what it is looking at. The role that was cut off is the role that resumes.

## 3.73 A dispatch's own return (exit code, duration, timed out) now persists structurally

**Asked directly**, after §3.72: "각 에이전트 도구등 외부 호출시 리턴 결과를 저장하는게 좋겟다" -- save
the return of each external dispatch, not just narrate it live. `cycles_log.record_dispatch()`
(`.reasona/log/dev/<plan>/pr-N/cycles.jsonl`, kept forever, the durable substrate every forensic read in
this dogfooding session has reached for) already recorded `error_detail`, but only as FREE TEXT --
`"dispatch exit=124 despite producing output; stderr=..."` -- never as a field a later measurement pass
could group or filter on without re-parsing that string and knowing 124 means timeout by convention.

**The fix.** `agent_dispatch.DispatchResult` gains `duration_seconds` (real `time.monotonic()` elapsed
around the `run()` call -- a DIFFERENT measurement than the child's own self-reported `duration_ms`
inside its stream-json, which does not exist for a killed or empty dispatch) and `timed_out` (carried straight through from
`runner.RunResult.timed_out`, computed once by the runner rather than left for every caller to
re-derive — this field said `rc == 124` until it was corrected, since only the runner can separate a
kill from a child's own `exit(124)`; `warmup.warm()` read the raw code the same way and now reads the
runner's answer too. It briefly read the log's own marker instead, which §3.72's invariant records as
the wrong source). `pr_cycle.RoleRunResult` gains the same three fields
(`returncode`/`duration_seconds`/`timed_out`), set at every point a `DispatchResult` becomes a
`RoleRunResult` -- both text-extraction paths (`_collect_stdout_result()`/`_collect_extracted_text_
result()`), the `ModelUnavailableAbort` path, and the `provider is None` test-double file-wait fallback
(which, checked directly, DOES still see a real `DispatchResult` -- only the extraction METHOD differs
for that path, not whether one exists). `cycles_log.record_dispatch()` takes the same three as new
optional parameters (defaulting to `None`/`False` for the many existing call sites, mostly tests, that
build its arguments directly rather than through `pr_cycle.run_role()`) and writes them as their own
JSON fields. Both live callers -- `pr_cycle.py`'s `_log()` helper (review/scan/dev-fix dispatches) and
`final_phase.py`'s own `run_final_audit()` call -- now pass them through.

**Left out of scope at the time.** `final_phase.py`'s `_run_dev_fix()`-family calls (sync's
conflict-fix, `final_audit`'s own fix loop, `ship_gate`'s fix loop) were never logged to `cycles_log` at
all -- a PRE-EXISTING gap, not one this change introduced; only their raw per-dispatch log files existed.
Closed immediately after, in §3.74.

## 3.74 The final phase's own fix dispatches now reach `cycles_log` too

**Asked directly**, right after §3.73 named this as a pre-existing gap rather than closing it: make
`_run_dev_fix()`-family calls inside `final_phase.py` log to `cycles_log` "동일하게" -- the same way
`pr_cycle.py`'s review/scan loops already do for their own fix dispatches, now that the fields to carry
(`returncode`/`duration_seconds`/`timed_out`) exist.

**Three call sites, three gaps.** `run_sync_cycle()`'s conflict-fix and CI-fix dispatches, `run_final_
audit()`'s `_run_dev_fix()` call, and `run_ship_cycle()`'s `_run_ship_fix()` call each dispatched and
moved on -- `dispatches.append(...)`, nothing more. `run_final_audit()`'s OWN compliance dispatch (the
audit itself) was already logged (§3.69); only the FIX it triggers was not. `run_ship_cycle()` never
logged anything at all.

**The fix.** `run_sync_cycle()` gains a `stage_name: str | None = None` parameter -- omitted, this
function behaves exactly as before (no `cycles_log` write, matching every test call site that does not
care); given (both production callers, `run_final_phase()`'s round loop and `run_final_stage()`'s
pre-ship sync, already have their own `stage_name` in scope to pass through), both its conflict-fix and
CI-fix dispatches are recorded with `stage="sync"`. `run_final_audit()`'s fix dispatch is recorded with
`stage="final"` (it already had `stage_name` as a required parameter). `run_ship_cycle()`'s fix dispatch
is recorded with `stage="ship"`. All three log `model=models["dev"].model` regardless of escalation --
the same convention `pr_cycle.py`'s own `_log()` helper already uses for review/scan's fix dispatches
(the `role` field, `"backend"` vs `"backend-escalated"`, already distinguishes escalation; `cycles_log`
was never meant to re-resolve which model an escalated cycle actually used).

Three regression tests (one per call site) confirm a fix dispatch now reaches `cycles_log.read_records()`
under the right `stage`, verified absent without their own fix first.

## 3.75 A full-pipeline audit: six more dispatch points never reached `cycles_log`

**Asked directly**, after §3.74: "reasona의 전체 파이프라인(ship-plan/make-plan 포함) 전체에 모두
빠짐없이 로그가 남게 되어 있나 다시 한번 확인해라" -- cross-reference every `run_role_fn(`/
`agent_dispatch.run_role(` call site against every `cycles_log.record_dispatch(` call site across the
whole codebase, not just `final_phase.py`. Six more gaps turned up.

**In run-plan's own pipeline (four):**
1. `_correct_incomplete_evidence()` -- review's own reviewer evidence-correction dispatches AND scan's
   bugbot/compliance ones. Reached `role_results` (the in-memory list feeding the final report) but
   never `cycles_log` -- the function has no `stage`/`stage_name`/`log_workdir`/`plan_name` of its own
   to build a `record_dispatch()` call with.
2. `orchestrate.dispatch_unit_cycle0()` -- a PR unit's own FIRST dispatch, before review even starts.
   Dispatches via `agent_dispatch.run_role()` directly, never through `pr_cycle.run_role()`'s own
   logging path.
3. `gh_pr.generate_pr_summary()` -- the PR body/title generation dispatch. Its own docstring claimed
   `label="pr_body"` "keeps this dispatch's ... `cycles_log` entry distinct" -- true of the label's
   effect on `pr_cycle.run_role()`'s file-naming, but no `cycles_log.record_dispatch()` call existed
   anywhere in the file; the docstring's claim was accidentally false until now.
4. `gh_review._dispatch_fix_and_push()` -- both the ordinary actionable fix cycle and the backlog-only
   cleanup cycle. `run_gh_review()` itself had no `stage_name`/`plan_name` parameters at all to record
   under.

**A fifth closed for free.** `ship_plan.py`'s own doc-fix dispatches (`_dispatch_doc_fix()`) run THROUGH
`gh_review.run_gh_review(run_role_fn=<the doc-fix adapter>)` -- `_build_fix_role_adapter()`'s own
docstring already explains why (`run_gh_review()`'s own `_dispatch_fix_and_push()` calls the adapter with
a fixed `role="backend"` and pushes unconditionally after). Once #4's fix threaded `stage_name`/
`plan_name` through `run_gh_review()`, `run_ship_plan()`'s own two call sites only needed to SUPPLY them
(`STAGE_NAME = "ship-plan"`, mirroring the constant's own existing convention) -- no separate dispatch
logic to instrument.

**A different logging system entirely (the sixth, and the one asked about by name).** make-plan
(`reasona/plan/orchestrate.py`) never used `cycles_log.py` at all. It has its own, unrelated
`cycles.jsonl` (`paths.cycles_path`, written by `finding_key.append_cycle()`) that records PARSED review
findings for convergence tracking (`codedepth()`/`recur()`'s own substrate) -- not the raw dispatch's own
outcome. `dispatch_role()`, the ONE dispatch chokepoint every make-plan role goes through, now also calls
`cycles_log.record_dispatch()` on every attempt (inside its own retry loop, so a killed/failed attempt is
recorded too, not only the one that eventually succeeds) under a new `CYCLES_LOG_STAGE_NAME = "make-plan"`
constant (mirroring `ship_plan.STAGE_NAME`'s convention: make-plan has no per-PR-unit sublevel either, so
there is no `"pr-1"`-shaped identity to key under). `reasona.plan.roles.ReviewResult` is its own,
unrelated class (a plan-review verdict shape) -- never interchangeable with `finding_adapter.ReviewResult`,
which `cycles_log.record_dispatch()` actually expects, so the two are imported side by side under distinct
aliases and the logged `result` carries only the dispatch's own COMPLETE/ERROR outcome (the same filler
shape `dispatch_unit_cycle0()`'s own row already uses) -- not an attempt to translate make-plan's own
finding data into `finding_adapter.Finding` objects, a separate, larger change this one does not make.

Six regression tests (one per gap) confirm each dispatch now reaches `cycles_log`, verified absent
without its own fix first.

## 3.76 Every findings-then-format prompt now states the format twice: before AND after

**Raised by `52-dev`**, from a real dispatch (`target-repo` plan 52 PR-9,
`backend-c1.raw.txt`): a review-cycle fix dispatch wrote six `not fixed:` lines, all six missing their
required `-- <why>` reason, with no exception across the whole file -- not a late-response degradation,
every line the same shape from first to last. `role_prompt.fix_task()`'s own structure explained why: the
findings list is rendered first, and the `- fixed: <path>` / `- not fixed: <path> -- <why>` format
instruction is stated only AFTER it, so a dev that has already started forming its answer while reading
the findings never re-reads the format before writing.

**Asked directly** whether this was unique to `fix_task()` or a project-wide pattern: a full survey of
every prompt this project builds -- `role_prompt.py`'s two dev-shaped prompts, the five review-shaped
`reference/prompts/{rust,python}-dev/*.md` templates, `gh_review.py`'s CI/compliance/bugbot fix prompts
and its backlog-only cycle, `final_phase.py`'s conflict-fix prompt, `gh_pr.py`'s PR-summary prompt, and
make-plan's own `review.md`/`consolidate.md`/`dev_fix.md`/`final_review.md` -- found the SAME shape
everywhere a structured self-report is demanded: content (findings, a file list, a plan section) first,
the output format stated exactly once, at the very end. `fix_task()` was not an outlier; it was the
convention. `dev_fix.md` was worst of all -- over 60 lines of standing rules sit between its
`$findings_block` and its `RESULT` format at the very end.

**Fix, asked for uniformly across every one of them**: state the format shape once near the top, before
the content, in addition to the existing full statement at the end -- never REPLACING the back statement,
since a reviewer/dev that reads straight through still needs the exact wording immediately before writing
its answer. Applied to:
- `role_prompt.fix_task()` -- a front `account_notice` naming the `- fixed:`/`- not fixed:` shape, plus
  the ADVISORY variant of it when `advisory` is given (never claiming ADVISORY exists when it does not
  -- the two existing tests pinning "ADVISORY" absence/presence still hold).
- The five `reference/prompts/{rust,python-dev}/*.md` templates (`review`/`compliance`/`bugbot`/
  `recheck`/`final_audit`) -- one added sentence each, right after the worktree-scope preamble.
- `gh_review.py`'s combined fix prompt (`_FIXED_BULLETS_FRONT_NOTICE`, prepended as the first joined
  block) and its backlog-only cycle prompt.
- `final_phase._build_conflict_fix_prompt()` -- a front line naming the `CONFLICT_KIND:` shape.
- `gh_pr._pr_summary_prompt()` -- a front line naming the four-section (`TITLE`/`CHANGES`/`WHY`/`TEST`)
  shape.
- make-plan's `review.md`/`consolidate.md`/`dev_fix.md`/`final_review.md` -- one added sentence each,
  naming the `=== plan-ralf-{review,dev} RESULT ===` block's own field names.

**One real collision, found and worked around.** `ship_plan.py`'s `_BACKLOG_ONLY_PROMPT_PREFIX` classifies
a gh-review cycle as backlog-only purely by `prompt.startswith(...)` against `gh_review.py`'s own leading
sentence ("Every gating signal on this PR ... has already passed.") -- there is no shared constant or flag
between the two modules, by design (`_build_fix_role_adapter()`'s own docstring). Prepending the new front
notice to the WHOLE prompt string would have moved that sentence off position zero and silently
misclassified every backlog-only cycle as actionable. Fixed by defining "front" as "before the content,
not necessarily before every other leading sentence": the front notice is inserted immediately AFTER that
byte-exact prefix sentence, never before it, preserving `test_backlog_only_prompt_prefix_pinned_to_gh_
review_source`'s own AST-level pin unchanged.

**What did NOT need a front notice.** `role_prompt.dev_task()`, `final_phase._build_sync_ci_fix_prompt()`,
and `final_phase._build_ship_fix_prompt()` demand no structured self-report at all -- nothing to restate.
`ship_plan.py`'s own doc-fix wrapper adds one further instruction on top of `gh_review.py`'s own
(already front+back) FIXED:/DEFERRED: prompt -- "give your entire output as the final answer, not a file
write" -- but that is a delivery-channel instruction, not a second definition of the output SHAPE, so it
stays a single statement.

New tests pin the front-before-content-before-back ordering at every one of these sites (`tests/agent/
test_role_prompt.py`, `tests/test_prompt_profile.py`, `tests/test_gh_review.py`, `tests/test_final_phase.
py`, `tests/test_gh_pr.py`, `tests/plan/test_prompt_profile.py`), each verified absent without its own fix
first.

## 3.77 make-plan's PR-size rule moved from file count to deliverable count

**Raised by `53-plan`**, with measured evidence: `target-repo`'s own `.reasona/log/cycles.jsonl`
(660 events, 08-29 through 09-02) cross-referenced against 33 merged PRs. File count did not predict cost
-- a 46-file type migration took 3 commits; an 18-file PR took 17. What DID predict cost was the number of
independent DELIVERABLES a PR landed, where a deliverable is a contract revertible on its own (a
type/trait/schema, a config axis, a metric family plus its dashboard panels, a mapping-table entry set, a
default-value change). The worst PRs measured (plan 51-1 PR7: 9 fix cycles, 58 unique MUST_FIX; plan 52
PR6: 9 of 15 findings on one axis) had their findings split cleanly along deliverable boundaries the whole
time -- a signal file count never carried. The reverse held too: single-deliverable PRs stayed cheap
however wide (plan 52 PR1: 46 files, 3 commits; plan 50 PR3: 266 files).

**Two boundary cases came from the same data.** "Introduce X" + "retire what X replaces" measured as ONE
deliverable and stayed cheap even with a conjunctive title (plan 50 PR2, PR6); "introduce X" + "introduce
Y" measured as TWO and was expensive every time it was tried (plan 50 PR5, 51 PR2, 51-1 PR7, 52 PR3, 52
PR6). A third shape does not resolve by splitting at all: a foundation schema, a mapping-table authoring
pass, or a default-value flip is expensive even at ONE deliverable, because the reviewer diffs it against
an external spec/deployment doc/runbook rather than against another PR's scope -- the fix there is pinning
every field/row explicitly in Items, not splitting.

Applied to the four places make-plan states its PR-size rule, replacing "one focused unit; split
mega-changes" (a file-count/diff-size heuristic in all but name) with the deliverable definition and its
two boundary cases:
- `plan-format.md`'s own **Decompose into PRs** checklist -- the "Right-sized" line, plus a new line
  budgeting the three expensive-but-unsplittable shapes instead of splitting them.
- `review.md`'s PR-COUNT item -- now BLOCKING at >= 2 deliverables (was: BLOCKING only on a bundled,
  unrelated-work PR with no size test at all), explicitly NOT flagging a wide single-deliverable PR.
- `consolidate.md` -- a genuine structural gap this closed: the pass had two goals, MERGE and
  MAXIMIZE-PARALLELISM, and no SPLIT direction at all, despite the measured data showing over-bundling,
  not under-merging, as the actual cost driver. A new goal 2 (SPLIT MULTI-DELIVERABLE PRs) sits between
  the two existing ones, goal 2 renumbers to 3, and `CHANGES` now also reports what was split and along
  which boundary.
- `final_review.md`'s PR-COUNT & COHERENCE item -- same deliverable definition, same "wide is not itself a
  defect" carve-out.

**Deliberately left out: a mechanical gate.** Candidate mechanical proxies (`check_plan.py`-computable)
were checked against the same dataset and each broke on a real case -- deliverable-*kind* count fails on
plan 50 PR3 (five kinds, seven commits, cheap); manifest-vs-actual file-count ratio gives opposite
readings on plan 52 PR1 (2.1x, 3 commits) and plan 52 PR3 (1.3x, 17 commits). The judgment stays in the
reviewer prompt; `check_plan.py`/`format_gate.py` are untouched.

**Follow-up, same source: two sites the original `Right-sized|PR-COUNT|MERGE OVERLAPPING` grep missed.**
`dev_fix.md`'s own standing rules opened with "PREFER FEWER PRs ... merge PRs only when they are genuinely
one unit", splitting only as a named exception -- the opposite bias from what the measurement shows
(over-bundling costs more than over-splitting), and the one prompt that actually applies a review finding
to the plan. Replaced with "ONE DELIVERABLE PER PR is the standing bias -- not 'fewer PRs'", merge
conditioned on landing the SAME deliverable, split triggered directly by a two-deliverable finding.
Separately, `review.md` item 4 still named `right-sized` as if it were a defined checklist item; the name
retired with `plan-format.md`'s bullet rename, leaving item 4's cross-reference pointing at nothing --
retargeted to name item 6 explicitly.

## 3.78 The make-plan rules a role must obey now live only inside the injected fence

`reference/plan-format.md` has two audiences and only one of them reads the whole file. As a **skill**
(`paths: docs/plans/**`) it loads entire for a human or agent editing a plan. As the **source of the
dispatched prompts** only its `<!-- BEGIN/END ROLE-INVARIANTS -->` fence travels: `roles.plan_format_block()`
extracts it and every one of the four make-plan role prompts pastes it in via `$plan_format_block`.
Anything written outside the fence therefore reaches a human and no role at all.

`tests/test_role_preamble.py` already records the first time that split bit -- plan-format's own
"read the source FULLY + AGENTS.md" step sat outside the fence, so the roles never got it. **3.77 hit it a
second time.** The deliverable definition landed in the §Authoring decompose step, outside the fence, and
the only way to put it in front of the roles was to hand-copy it into all four prompts. `grep -c deliverable`
across the packaged markdown then read 6/6/4/4/2 -- one fact with five definitions, which is precisely the
defect the fence's own `SINGLE AUTHORITY` clause names ("if this fact changes, how many places must I edit?
>1 is a defect. Consolidation is the fix, not synchronisation").

Two rules moved into the fence, and the file's existing idiom -- visible in `## Single authority`, which
opens "The rule is stated once, in the ROLE-INVARIANTS block above ... What follows is the evidence" --
now governs both:

- `PR SIZE = DELIVERABLE COUNT` (3.77's definition, its two boundary cases, and the three
  stay-whole shapes). §Authoring's decompose step keeps a one-line pointer; the four role prompts keep only
  their role-specific behaviour (BLOCKING threshold, split mechanics, standing bias).
- `DRIFT DISCIPLINE` (post-conditions over baselines, symbol over `path:line`, no hand-copied
  manifest-derived matrices, non-normative sizing figures, and the "what still blocks" boundary). This copy
  predates 3.77: `dev_fix.md` carried a hand-written `(i)`-`(iv)` restatement of §Drift discipline, down to
  the identical `Before exclusion 249 lines` example. §Drift discipline is now written the way
  §Single authority is, and `dev_fix.md` points at the fence.

**The regression test asserts on the copy marker, not the fence's phrasing.** `_FENCED_RULES` in
`tests/plan/test_roles.py` carries a third element per rule for exactly this: the drift copies had already
drifted (`POST-CONDITIONS, not baselines` in `dev_fix.md` vs `never baselines` in the fence), so a
no-restate check written against the current wording passes over the duplication it exists to catch. The
markers are what the copies actually shared -- `revertible on`, `249 lines`. This is the invariants block's
own "verify by CONCEPT, not by the sentence you just edited", applied to the test rather than to a plan.

**Also corrected, from the same review:** `dev_fix.md` listed `split-vs-merge a PR` as the first example of
a reviewer conflict to escalate. Since 3.77 that is decided by deliverable count, so the example gave a dev
a standing licence to park a decidable finding in `## Open decisions` and pass review's BLOCKING item --
replaced with genuinely undecidable pairs, plus an explicit "split-vs-merge is NOT such a conflict". And
four tool paths inherited from the old dev-ralf plugin layout were repaired against the actual tree:
`parse_plan.py <file>` (not runnable -- no `__main__`) to `reasona compile-plan <file>`,
`tools/check_plan.py` to `reasona/plan/check_plan.py`, `dev-ralf/tools/acceptance.py` to
`reasona/acceptance.py`, and a citation of dev-ralf's `reference/rationale.md`, which does not exist in
this repository, dropped. The `.py` docstrings that say "port of `dev-ralf/tools/...`" are provenance, not
paths to run, and stay.

**Deliberately kept separate:** `rust-dev` and `python-dev` are, today, twins -- five prompt pairs whose
entire difference is two example paths per file (`src/session.rs:142 rotate_token` vs
`reasona/squash.py:142 guard`), with no language-specific content in either. That similarity is a
snapshot, not the design. `prompt_profile.py`'s own docstring gives the reason profiles are pluggable at
all: "a Rust monorepo's are Rust-aware (`agent/rust-rules.md`, cargo-specific bug classes) ... a Python
monorepo, a Go service needs different prompts". The two packaged defaults simply have not diverged yet.
Collapsing them to one profile plus example substitution would remove the seam that divergence needs, so
the duplication is accepted here and each profile is edited on its own. What this leaves open is filling in
each profile's real language-specific content -- not consolidating them.

## 3.79 The reviewer RESULT template and `_parse_finding` are one contract

**Partially superseded by §3.151.** The reasoning and the `_LINE_REF` fix below stay current; the RESULT
template shape they restore (`file:line`) does not -- §3.151's follow-on re-splits the same prefix into
`<plan file:line | repo file:symbol>`.

3.78 also changed both reviewer RESULT templates from `<plan-or-repo file:line>` to
`<plan-or-repo path + symbol (line optional)>`, on the reasoning that `plan-format.md`'s drift discipline
bans `path:line`. **That reasoning was wrong, and the change was live for one release.**

Drift discipline governs what the PLAN pins, not how a reviewer points at a location. `finding_key.py`'s
own docstring draws that boundary: "Compute the key at MERGE time, before DEV_FIX edits the plan -- a plan
`:line` is resolved against the file as it is on disk NOW." A reviewer's coordinate is consumed in the same
cycle it is written, so it never survives to be falsified by somebody else's merge.

The cost was not merely a stylistic mismatch. `orchestrate._LINE_REF` reads the ref as one whitespace-free
token, and with `\s*` around the separator its `\S+` **backtracks onto a hyphen inside the path**:

```
crates/target-audit/src/lib.rs:142 — X — fix           ->  ref='crates/target-audit/src/lib.rs:142'
crates/target-audit/src/lib.rs ReasonVolumeAxis — X    ->  ref='crates/project-e'          <- fabricated
```

The failure is not `ref=None`; it is a truncated path that still looks like one. Every finding under
`crates/target-*` collapses onto the single key `crates/project-e`, so `finding_key.make_key()` reports unrelated
findings as the same finding, convergence policy A reads that as recurrence and escalates early, the
escalation-drop string-matches a key nothing owns, and no `PR-<n>|signature` bucket is built because there
is no line.

Two fixes, one root cause each. The templates were restored to `file:line`; §3.151's follow-on re-splits
the prefix into a plan line and a repo symbol. And `_LINE_REF` now requires
whitespace on BOTH sides of the separator (`\s+[—-]\s+`), so a ref it cannot read falls through to
`ref=None` -- plan-level, which is correct and harmless -- instead of to a fabricated path. The one input
this gives up is an unspaced separator (`foo.py:1—desc`), which no template shows and which is genuinely
ambiguous against a path containing a dash.

**Why 1952 tests passed over it:** nothing bound the prompt templates to the parser that reads their
output. `tests/plan/test_roles.py` now asserts both halves -- that each RESULT template asks for the
plan-line/repo-symbol prefix (`test_result_template_asks_for_the_ref_shape_the_parser_reads`), and that a
ref carrying an internal space yields `ref is None` rather than a truncated one; a third test,
`test_reconcile_rules_still_demand_a_line_plus_symbol_citation`, pins the evidence-citation half of
`[key: repo-key-anchor]` -- that a reviewer must still cite the line, in prose, alongside the symbol.

## 3.80 `_LINE_REF` accepts every separator a reviewer plausibly writes

3.79's tightening of `_LINE_REF` from `\s*[—-]\s*` to `\s+[—-]\s+` closed the fabricated-ref hole and gave
up one input knowingly (an unspaced separator, ambiguous against a path containing a dash). It gave up a
second one **unknowingly**: a plain ASCII `--`.

```
crates/target-audit/src/lib.rs:142 -- X -- fix
  \s*[—-]\s*   ->  ref='crates/...lib.rs:142'   (rest='- X -- fix', a stray leading hyphen)
  \s+[—-]\s+   ->  NO MATCH
```

`[—-]` matches ONE character, so the first `-` of `--` is consumed as the separator and the required
trailing `\s+` then hits the second `-`. This matters because `--` is this system's convention, not a
deviation: all ten dev-side prompts say "separate an ADVISORY description with a **plain ASCII `--`**", the
repository's own prose uses it, and a model that does not emit em dashes writes it by default. The failure
is the silent one -- `ref=None`, plan-level, no repo/PR bucket -- which is the class 3.79 exists to close.

`(?:—|--?)` takes all three (`—`, `--`, `-`) and still rejects `---`, an unspaced separator, and a ref with
an internal space. Hyphenated paths stay safe for the same reason the tightening bought: a `-` inside a
path has no whitespace on either side. The regression test is parametrized over the three separators, so
narrowing the class again fails a named case rather than passing quietly.

## 3.81 consolidate's merge goal could undo its own split goal

3.77 added `consolidate.md`'s goal 2 (SPLIT MULTI-DELIVERABLE PRs) between the existing MERGE and
MAXIMIZE-PARALLELISM goals, and nobody re-read goal 1 against it. All three run **in one pass with no
stated order**, and goal 1's third merge trigger read:

```
... or both editing the same files for the same purpose — MERGE into ONE PR
```

That is the measured worst case stated as a merge instruction. Plan 52 PR6 landed two deliverables --
a default + selector, and a volume metric -- precisely because both edited `crates/target-audit/src/lib.rs`
and `services/engine/src/pipeline.rs`; the shared `files` is what made it look like one PR in the first
place. Goal 2 splits it, goal 1 merges it back, and the prompt says nothing about which wins.

The trigger is now conditioned (`... for the same purpose AND landing one deliverable between them`) and a
standing rule states the precedence: goal 2 wins, a shared file is goal 3's question rather than a
reason to merge (§3.204 took `depends_on` out of goal 3's answer). `tests/plan/test_roles.py` pins both halves.

**Three adjacency defects from the same source, all textual:**

- `review.md` item 5 ends "**What stays blocking is (d) only**", which was written when the drift text
  lived outside the fence and never reached a reviewer. Since 3.78 the fence puts its own five-item
  blocking list in the same prompt. The two are not logically inconsistent -- item 5's sentence scopes to
  the measurement paragraph above it -- but they had never been adjacent before, so the scope is now stated
  ("Among the measurement findings above, ...") instead of inferred.
- `dev_fix.md` and `plan-format.md` both said "its **four** substitutions". The `DRIFT DISCIPLINE` bullet
  carries six sub-bullets, and any count in prose is a copy of the list it summarises -- the defect the
  fence's own `SINGLE AUTHORITY` clause names ("It survives the row added later"). The number is gone from
  both.
- `§Decompose` places **Vertical when possible** next to **One deliverable per PR** without saying how they
  relate. They do not conflict -- a vertical slice reverts as one unit, so it is one deliverable -- but a
  reviewer holding ">= 2 is BLOCKING" next to "prefer end-to-end" has to derive that. The fence's PR SIZE
  bullet now says it.

**Accounting, for future edits to the fence.** Measured on the two trees: the fence body went 39 lines at
0.1.44 to 66 at 0.1.48, and `plan_format_block()` injects it into all four make-plan role prompts. The
rendered prompts today are review 220, consolidate 166, dev_fix 179, final_review 185 lines. Consolidation
bought a single edit site, not fewer tokens -- the trade was worth making because the copies had already
drifted apart before it -- but every future line added to the fence is paid four times.

## 3.82 A reviewer that names one of four locations costs three cycles

Plan 52 PR-9 (`target-repo`) took five final-audit cycles. Reading the recorded decisions rather
than the prompts explains why:

```
cycle 1  spawn_fix            diverging: false   escalations_spent: 1
cycle 2  spawn_fix            diverging: false   escalations_spent: 1
cycle 3  spawn_fix            diverging: false   escalations_spent: 1
cycle 4  spawn_fix_escalated  diverging: TRUE    trigger=diverging  model=opus
cycle 5  pass  PASS
```

Cycle 1 was a real code defect in a shutdown budget calculation. Fixing it narrowed a safety inequality
(`drain_grace_ms < terminationGracePeriodSeconds` became `< 0.75x`), which falsified that inequality
wherever the repository states it -- seven docs, config field docs, a YAML comment, a runbook, and
`docs/glossary.md`. Cycles 2, 3 and 4 each raised ONE of those as a fresh MEDIUM.

**The escalation ladder worked.** `diverging` fired at cycle 4 (not cycle 3: the window is 3 and the
preceding round had gone 2 -> 1, so `recent[-1] >= recent[0]` was false until the counts flattened),
escalation turned on `role_prompt.fix_task(broaden_sweep=True)`, and the repo-wide sweep closed the class
in one pass. What cost three cycles was reaching it.

**Widening the dev's sweep by default was the obvious fix and is wrong.** `pr_cycle._finding_files()` is
`{f.path for f in findings if f.path}`, and `cycle_gate.recheck_route()` returns FULL for any fix path
outside that set. A doc the findings never named is outside it by construction -- so a dev that
successfully swept those seven files would route FULL *because it worked*, re-running the whole reviewer
set and feeding `scope_exceeded`, escalation trigger 3. PR-9 had already spent 1 of 2 escalations; the
"improvement" could have exhausted the budget and failed the unit.

**So the widening belongs on the reviewer, not the dev.** A finding carries one path, and the fix reaches
exactly the paths findings name -- therefore the reviewer naming all seven locations is what makes them
fixable in one pass, with the recheck route still BOUNDED and no escalation spent. All five reviewer-shaped
prompts (both profiles) now carry `ONE FINDING PER LOCATION` immediately after the item-shape paragraph:
when a contract is an invariant stated in more than one place, every location is its own item with its own
path, and "and related docs" is named as costing a cycle per unnamed location.

This is the same principle `plan-format.md`'s fence states for plans -- "A completeness table ENUMERATES;
it never groups ... Group notation cannot be diffed against the set it claims to cover" -- applied to a
reviewer's finding list, where the set it must be diffable against is `finding_files`.

## 3.83 The two halves' caps, live, under one key

`dev-limits:` had held every stage cap and timeout the dev half runs under since it replaced the module
constants, and `make-plan` had read two of its keys (`dev_dispatch_timeout_s`, `review_dispatch_timeout_s`)
since those existed. Everything else bounding `make-plan` and `ship-plan` was still unreachable without
editing the installed package:

| bound | was | now |
|---|---|---|
| `make-plan` convergence loop | `--max-cycles`, default 8, read once | `plan_cycles`, re-read every cycle |
| `make-plan` FORMAT_GATE fixes | `MAX_FORMAT_ONLY_FIXES = 3` | `plan_format_fixes`, re-read at each gate |
| `make-plan` dispatch/guard retries | `MAX_INCONCLUSIVE_RETRIES = 2` | `inconclusive_attempts`, re-read at each loop entry |
| `ship-plan` CI/bot-watch stall budget | `--gh-review-max-wait`, default 1200, read once | `gh_review_max_wait_s`, re-read every poll |
| `ship-plan` up-to-date gate rounds | `final_phase_rounds`, resolved *before* the watch | resolved after it |

**One key, not two.** A parallel `plan-limits:` would mirror the `dev-models:`/`plan-models:` split, but
that split exists because a role name means different things per half (`dev` resolves to different models),
whereas a cap means exactly the same thing. `make-plan` already read `dev-limits:`, so a second key would
have it reading both, and would give `resolve_dev_limit()` a byte-identical twin. The `dev-` prefix names
the CLI, not the half.

**Live means re-read at the judgment, not at entry.** The reason `resolve_dev_limit()` deliberately has no
flag or env-var layer is that both are fixed for the life of a process and so cannot participate in the
liveness that is the whole point. That makes the two pre-existing flags a design question rather than a
precedence one: `--max-cycles` and `--gh-review-max-wait` now default to `None` and mean *pin this run*.
Given, they win for the whole run; omitted, the config is tracked. The flag can only ever be the pin,
never the live value.

Two consequences worth stating. `RunResult.max_cycles` is `None` for an unpinned run, and `report.py`'s
re-run hint omits `--max-cycles` in that case -- echoing the value the run ended on would hand the operator
a command that pins the resumed run to it, turning the one INCOMPLETE outcome where raising the cap is the
obvious next move into the one that silently stops tracking it. And `ship-plan`'s up-to-date gate resolves
`final_phase_rounds` after `run_gh_review()` rather than before: that watch can hold the driver for its
whole stall budget, so a value read before it is a value from before the operator was even watching.

Five module constants went with the change -- `DEV_ROLE_TIMEOUT`, `REVIEW_ROLE_TIMEOUT`,
`MAX_FORMAT_ONLY_FIXES`, `MAX_INCONCLUSIVE_RETRIES`, `MAX_GUARD_RETRIES` in `plan/orchestrate.py`. Each
restated a `DEFAULT_LIMITS` value, and once every call site resolved the key instead, each was a second
place to edit when one of them changes with nothing left reading it.

## 3.84 One section per command, five layers each

§3.83 put `make-plan`'s and `ship-plan`'s caps under `dev-limits:` and argued that a cap means the same
thing in both halves. That was wrong on the facts. Three keys ended up shared across two pipelines:

| key | `run-plan` | `make-plan` / `ship-plan` |
|---|---|---|
| `dev_dispatch_timeout_s` | a code dev on a 46-file type migration | a dev editing one markdown document |
| `review_dispatch_timeout_s` | review/recheck/bugbot/compliance/final_audit | one `plan_reviewer` |
| `inconclusive_attempts` | an Inconclusive budget checked before it increments -- up to 4 dispatched cycles | a 3-attempt retry loop inside one dispatch |

The third is the clearest: `docs/INSTALL.md` already documented the two as *different retry shapes*, and
they were nonetheless tied to one number. The `plan_`-prefixed keys §3.83 introduced were themselves the
admission -- if a cap meant the same thing in both halves, `plan_cycles` would have been `review_cycles`.

**The namespace is now the COMMAND.** `run_plan:`, `make_plan:`, `ship_plan:`, each with its own key set,
its own env prefix and its own defaults (`RUN_PLAN_DEFAULTS`/`MAKE_PLAN_DEFAULTS`/`SHIP_PLAN_DEFAULTS`).
`ship-plan` is executed almost entirely by `run-plan`'s own shipping modules, so `run_gh_review()` takes an
explicit `scope` rather than reading one section by assumption -- a document PR's CI is not a code PR's CI,
and the module that watches both must be told which it is watching.

Naming by command rather than by half is what makes the env layer line up: `make_plan: cycles` is
`REASONA_MAKE_PLAN_CYCLES`, with no third vocabulary in between. Under the previous split
(`dev-limits:` + per-command env prefixes) `REASONA_RUN_PLAN_REVIEW_CYCLES` would have overridden
`dev-limits: review_cycles`, two names an operator reading either one could not guess the other from.

**Five layers, for these as for every model slot**: `--flag > REASONA_<COMMAND>_<KEY> > project
reasona.yaml > global reasona.yaml > default`. The two file layers are what carry liveness -- re-read at
every cycle, poll and dispatch -- and the two above them are what cannot: a flag and an env var are both
fixed the moment the process starts. That is not a defect in them, it is their role here. `--max-cycles`
and `--gh-review-max-wait` pin ONE run against a file the other runs keep tracking.

An unusable value is now an error naming the layer it came from, not a silent skip to the next one. Same
reasoning as `model_specs_for()` raising on a bad list: a value read as "not configured" is a setting the
operator believes is in force and is not. `check_retired_sections()` applies that to the whole file at
`_load_yaml()`, the one place every layer of every setting passes through -- a config still carrying
`dev-limits:` would otherwise revert every cap in it to a default and report success.

**Two keys were inert.** The audit that produced this split found `acceptance_timeout_s` and `gh_timeout_s`
in `DEFAULT_LIMITS`, in this repository's own `.reasona/reasona.yaml`, and in no resolution path at all --
`acceptance.DEFAULT_TIMEOUT_S` and `gh_review_watch.GH_TIMEOUT` were read as module constants and nothing
ever passed a resolved value. Setting either in `reasona.yaml` did nothing. Both are timeouts an operator
has reason to tune, so they are wired rather than deleted: `load_criteria_file()` takes the resolved
default (applied at ship-gate time, not compile time, so the current file decides), and `take_snapshot()`
threads `gh_timeout` into every `gh` call it makes.

## 3.85 The flag layer, generated rather than listed

§3.84 gave every cap a five-layer chain but left the top layer reachable by only two flags. Filling it in
by hand would have meant 35 `add_argument` calls across three subparsers, and a 36th cap added later would
ship with no flag and nothing to notice it.

`_add_limit_flags(parser, scope)` generates them FROM the scope instead, so the flag set and the key set
cannot drift: a key added to `RUN_PLAN_DEFAULTS` gets `--its-name` with no CLI edit, and no flag can name a
cap its command does not read. `tests/test_cli.py::test_every_cap_a_command_reads_has_exactly_one_flag`
asserts the two sets are equal for all three commands.

**Two caps keep an older flag name.** `make_plan: cycles` was `--max-cycles` and `gh_review_max_wait_s` was
`--gh-review-max-wait` before either had a config key, and those spellings are what operators know.
`_LIMIT_FLAG_ALIASES` records them and the generator skips those keys, so no cap ends up with two flags --
which would be the same one-fact-two-places defect the per-command split existed to remove.

**The pins are process-global, deliberately.** `config_file.pin_flags()` records them once, right after
parsing, and `resolve_limit()` reads them as its top layer. The alternative is threading a flags dict
through every judgment site in `pr_cycle`, `final_phase`, `gh_review` and `cycle_gate` -- modules that have
no business knowing a CLI exists -- and a command line genuinely IS a property of the process, the same
shape `console.set_enabled()` already uses. A library caller wanting a one-off override passes
`resolve_limit(..., flag=N)` and touches nothing global.

Two consequences follow, and both are tested. `_pin_limit_flags()` writes the WHOLE scope every call, so an
unflagged run clears what a flagged one set rather than inheriting it. And because process state outlives
the call that set it, an autouse fixture clears pins around every test -- one test's command line must not
cap the next one's.

Values are validated at pin time, not at first use: `--review-cycles 0` fails at startup naming the flag,
rather than thirty minutes into a run at whichever judgment happened to read it first.

## 3.86 ship-plan's branch name, and the ledger that outlives its PR

`ship-plan` opened every PR on `docs/<plan-name>`. `target-repo`'s own `check-branch-name`
workflow rejects that outright — its allow-list is `^issue/[0-9]+(-[a-z0-9-]+)?$` — so plan 53's ship run
failed CI on the first poll and then halted with `fix-role dispatch changed nothing`. **The halt was
correct**: the fix role `gh-review` dispatches is the `doc` kind, allowed to edit exactly one markdown file,
and no edit to a document can change the branch it sits on. The defect was upstream of it — a name that
could not be repaired should never have been created.

The code path never had this problem. `gh_pr.rename_branch_for_pr()` has always produced
`issue/<N>-<slug>`, which is `/gh-pr` SKILL.md §6's own rule. Two definitions of one name, and only one of
them legal.

**Why the document path diverged.** `/gh-pr` orders its steps issue (§5) → branch (§6) → commit (§7),
because the branch name contains the issue number. `ship_plan.py` inverted that — branch, commit, issue —
so at the moment it named the branch there was no number to put in one.

Restoring the skill's literal order is the obvious fix and is wrong here.
`test_a_commit_carrying_a_second_path_fails_before_the_issue_and_the_pr` pins a guarantee this driver has
that `/gh-pr` does not: **nothing is created on GitHub until the local commit has passed the scope guard.**
Creating the issue first trades that away, so a run that aborts on a local violation would leave a real
issue behind.

§6 has a second arm, and it is the one `gh_pr` itself uses: *on a feature/temp branch, rename in place*.
So the order stays, and the branch is created under a working name (`WORKING_BRANCH_PREFIX`), committed
onto, and renamed once the issue exists. Nothing is pushed until the PR is created, after the rename, so
the working name never reaches the remote and never faces a branch-name check. Both call sites now derive
the real name from one function, `gh_pr.branch_name()`.

Two guards on that rename, each with a failure it prevents:

- **Never when a PR already exists.** Renaming a PR's head branch closes that PR on GitHub. This is how
  plan 53's `#1391` was lost — a manual rename after the halt.
- **Judged on the `issue/<N>-` prefix, not the whole name.** `context.subject` carries a document-state
  suffix (`PRD author` on a new document, `PRD update` once one exists), so comparing whole names would
  rename an already-legal branch onto a differently-suffixed legal one on every resume.

A resumed run whose ledger names a legacy `docs/...` branch is renamed onto the legal name, which repairs
an existing stuck run rather than only preventing new ones — as long as no PR was opened on it.

**The ledger can outlive what it points at.** A PR someone closed, a branch someone renamed: the recorded
URL still resolves, the watch reads `pr not open: CLOSED`, and re-running finds the same dead PR forever.
`make-plan` and `run-plan` both have `--restart`; `ship-plan` had no equivalent, leaving hand-editing the
ledger JSON as the only way out. It has one now, and the failure names it rather than leaving it to be
found in `--help`. `--restart` drops the ledger and tears the ship worktree down, deleting both the
branch that worktree stood on and the `RunSegment.SHIP` scaffold branch unconditionally, which discards
any unpushed commit sitting there; nothing on GitHub is touched, so the issue and PR it pointed at stay
exactly where they are for a human to close or reopen.

Finally, `fix-role dispatch changed nothing` now says what a human can act on: that this role may only edit
the one document, so a failing check about anything else cannot be repaired from here.

## 3.87 --restart re-adopted the PR and duplicated the issue

`--restart` (§3.86) drops the ledger so a run stops resuming into a dead PR. The ledger is also the only
record that an ISSUE was created, and nothing re-derived that the way `find_duplicate_pr()` re-derives the
PR. So a restart did exactly half the right thing: the PR guard correctly re-adopted the existing PR, and
the issue was created a second time — after which the re-adopted PR's body was rewritten to `Closes` the
new issue, orphaning the first.

Both halves had it. `gh_pr.run_gh_pr()` (run-plan's ship stage) and `ship_plan.run_ship_plan()` create the
issue under the identical `if known_issue is not None: ... else: create_issue(...)` shape, with no search
between. Fixing only the command that surfaced it would have left the same defect one code path away.

`find_duplicate_issue()` mirrors `find_duplicate_pr()` — open issues, exact-or-prefix title match, the
prefix arm for the same reason (an issue opened before this subject grew past `_TITLE_WIDTH_LIMIT` still
carries the full text, which is always a prefix of the title now built).

**Identity is the title and nothing else, which makes `identity` load-bearing rather than advisory.** A PR
body carries `plan_unit_reference()` to disambiguate a title match; an issue body does not.
`build_issue_body()` writes `Implements PR <index> of plan <name>` only in its no-summary FALLBACK, so the
ordinary summarised issue has no fingerprint at all. A `TRUNCATED` title is shared by every unit of a plan
whose subjects differ only past the width limit, so adopting one would have this unit's PR close a
DIFFERENT unit's issue. Refused outright: a duplicate issue is untidy, closing the wrong one is a defect.

The run-plan call site derives `identity` from the plan's own `(unit_type, subject)` rather than from
`issue_title`, which by then may be an LLM-generated title this module never truncated. The question the
gate asks is whether THIS unit's subject is long enough that a sibling could share its built title, and a
subject that fails that test fails it whichever string ends up on the issue.

A failed search reads as no match, so the fallback is to create. An extra issue is recoverable; silently
skipping issue creation because `gh` was unreachable is not.

## 3.88 --restart cleared the ledger after consuming it

`--restart` (§3.86) exists so a run resolves its branch, issue and PR from scratch. It cleared the ledger
seventy lines below the code that reads it: `ledger.load_progress()` and the checkout of the recorded
`ship_branch` both ran first, so a restart still moved onto the branch the flag was supposed to discard —
and failed outright when that checkout could not proceed, reporting a *recorded ship branch* the operator
had just asked it to forget.

Observed live on `target-repo` plan 53: an untracked copy of the plan document on `main`, the same
document committed on the recorded branch, so `git checkout <recorded>` refused to overwrite it and the
restart died on a branch it had no business touching. Harmless there only because that branch happened to
hold the wanted content.

The clear now runs above the first read of the ledger. Nothing it drops can have been consumed already,
which is the property the flag was always supposed to have.

The general shape is worth naming, because it is easy to reintroduce: a flag that invalidates state must
run before every read of that state, not merely before the reads that are *about* what it invalidates. The
branch read sits under a different heading than the issue/PR reads it was placed next to, and that was the
whole distance the defect needed.

## 3.89 The rest of the chain

§3.84 and §3.85 gave the caps all five layers. An audit of every other setting the tool reads found three
surfaces still short of it, and this closes them.

| surface | had | now |
|---|---|---|
| run options (`job`, `base`, `head`, `rundir`, `dashboard_host`, `dashboard_port`, `quiet`) | flag + default | all five |
| `ci: fast/full/doc` | project + global + unset | all five |
| `dev-profile-map` | project + global + empty | all five |

**Options live in their command's own section, beside its caps.** `run_plan: base` is
`REASONA_RUN_PLAN_BASE` and `--base`, exactly as `run_plan: review_cycles` is
`REASONA_RUN_PLAN_REVIEW_CYCLES` and `--review-cycles`. Each resolver reads only the names it declares, so
the two kinds share a section without colliding, and an operator sets everything about one command in one
place.

They differ in when they are read. A cap is re-resolved at every judgment, which is what makes it tunable
mid-run; an option is resolved a single time, at startup, because `base` naming a different branch halfway
through a run would not be a tuning change but a different run — except for `config_file.LIVE_OPTIONS` (§3.100),
the two whose right value is not knowable until the run is under way. `_coerce_option()` types each value from
the type its default declares, `bool` before `int` because `isinstance(True, int)` is `True` in Python.

**`ci:` and `dev-profile-map` stay top-level, and their env vars stay `REASONA_DEV_*`.** How to build this
repository, and which profile its paths belong to, are properties of the REPOSITORY — the same fact
whichever pipeline is asking. Splitting them per command would have invented three answers to a
one-answer question, which is the mirror image of the mistake §3.84 corrected: there, one number was
serving three questions.

**Flags that instruct rather than configure are deliberately absent.** `--restart`, `--skip-dev`,
`--until-pr` say what this invocation does, not what value it uses. A standing `restart: true` in a config
file is a footgun with no use case. `no_ship` and `no_merge` failed that test and were moved to
`RUN_PLAN_OPTIONS`/`SHIP_PLAN_OPTIONS`: how far a repository's runs go is a standing property of the
repository — a maintainer who cannot approve their own PR (§3.144) merges by hand on every run — not a
choice about one invocation. Their hand-written `add_argument` calls are gone; `_add_option_flags()`
generates the same `--no-ship`/`--no-merge` spelling from the option table. A generated bool flag is
`store_true`, so it switches a setting on and never off: a `no_merge: true` in `reasona.yaml` is lifted for
one run through the env layer (`REASONA_RUN_PLAN_NO_MERGE=off`), which outranks the file. That is the
existing contract for every bool option (`quiet`), not a new rule for these two. `ship_plan` takes
`no_merge` only — shipping the document is what the command is.

Two mechanical notes. Every generated flag defaults to `None` rather than to its value — without that, an
unpassed flag is indistinguishable from one passed at the default, and the env-var and file layers below
could never be reached; `tests/test_cli_dashboard_autostart.py` now asserts that shape rather than the old
`args.dashboard_host == "0.0.0.0"`. And `ci:` and `dev-profile-map` reach their deep consumers through the
same process-global pins the caps use (§3.85), for the same reason: `pr_cycle`, `final_phase` and
`plan_compile` have no business knowing a CLI exists.

`--profile-map GLOB=PROFILE` is repeatable and its env var is comma-separated — the two shapes `--review`
and `REASONA_*_REVIEW_MODEL` already use for a repeatable setting, rather than a third syntax for the same
idea. It splits on the FIRST `=` (a profile name never contains one; a glob plausibly could) and raises on
a malformed entry rather than dropping it, because a mapping silently missing one entry sends that unit's
files to the default profile — the silent substitution this module refuses everywhere else.

## 3.90 A session outlives a model change

`resolve_session()` reused a stored session only when the entry's `tool` AND its full `agent:model:effort`
spec both matched the dispatch resolving against it. The tool half is load-bearing — a `claude` id names a
conversation `omp` never created, and handing it over produced three straight `No conversation found with
session ID: ...` failures. The model half was inherited from that same guard without the same evidence
behind it, and it cost more than it protected.

**What it cost, observed.** In project-e `pr-9`, `dev` is `claude:sonnet:high` and `dev_escalation` is
`claude:opus:high`. `sessions/dev-1.json` (the pre-§3.96 entry name; the same key is
`sessions/main-dev-1.json` today) was re-warmed at 08:24 — the exact minute `backend-escalated-c2`
dispatched. The escalation threw away two cycles of context and re-derived the PR from a blank turn,
which is the opposite of what escalating is for: the stronger model should inherit everything the weaker
one already tried and failed at.

**The fix is a provider declaration, not a global relaxation.** `Provider.session_model_swappable` defaults
to `False`; only `claude` sets it, where `--resume <id>` and `--model <m>` are independent entries in
`build_command` and nothing binds a model to the conversation. Every other provider's `build_command` also
emits its model flag alongside its resume flag — argv shape alone would have admitted all eight — but argv
carrying the new model is not proof the tool honors it rather than replaying the model the conversation was
created with. Unverified keeps the conservative behavior. `tests/agent/test_providers.py` pins the set to
`{"claude"}` so a new provider cannot drift in by inheritance.

On a swap the entry is re-pointed at the new spec. Leaving it at the old one would read as a warmup that
never happened, and the mismatch check would keep firing against a model no dispatch is using. `session_id`
and `warmed_at` stay put: the conversation was re-pointed, not re-created.

The tool check is untouched in both directions, and `tests/agent/test_dispatch.py` now pins that
explicitly — `claude` -> `omp` still warms fresh even though `claude` is swappable, because the flag relaxes
the model half of the match and nothing else.

## 3.91 A superseded dispatch moves aside instead of being deleted

Three sites deleted the artifact standing where a dispatch was about to write: `pr_cycle.run_role()`
(`raw_output_path.unlink()`), `ship_plan._run_doc_fix()`, and `plan.orchestrate.dispatch_role()`'s retry
loop. The reason was real — `run_role()`'s no-provider fallback reads `raw_output_path` if it is there, so a
leftover file would be reported as THIS dispatch's answer — but the price landed in the wrong place.

**When a name is actually reused.** Never on a run going forward: `cycle += 1` sits at the top of each
loop, so even an `INCONCLUSIVE` retry (`continue`) takes a fresh number. Only two things reuse one.
`--restart` clears `ledger.json` and the session store but not the run directory, so cycle numbering begins
at 1 again on top of the previous run's files. And a run interrupted mid-cycle resumes from the last
CHECKPOINTED cycle — `_snapshot()` runs after the dispatch — so the interrupted cycle is dispatched again.
A restart and a crash: the two moments the previous attempt's prompt and log are worth most, and the two
the delete was throwing away.

`run_artifacts.rotate()` frees the name by renaming rather than unlinking. The invariant is unchanged —
after it returns, nothing occupies the name about to be written — and the evidence survives.

**Generations ascend, and a group shares one number.** `.prev1` is the first superseded run and the highest
number is the most recent; numbering the newest `.prev1` would mean renaming every older generation on
every rotation to no benefit, since nothing reads a generation by number. All three files of a dispatch
rotate under ONE number, computed across the whole group: the prompt, the log it produced, and the answer
extracted from it are read together, and per-file numbering would drift them out of step the first time the
group is incomplete — a dispatch that times out, or whose log holds nothing `provider.extract_result()` can
read, leaves a prompt and a log but no answer — leaving `.prev2` of one file belonging to a different
dispatch than `.prev2` of another. The number goes in front of the LAST suffix (`x.log` -> `x.prev1.log`,
`x.raw.txt` -> `x.raw.prev1.txt`) so editors, `less` syntax modes and `*.log` globs keep working.

`agent.dispatch.prompt_path_for()` is new for the same reason: the prompt path was derived inside
`_prompt_for_argv()`, and each rotation site needs it too. One definition, three callers, rather than the
same `with_suffix(".prompt.txt")` spelled out in four places waiting to drift. **Superseded by §3.92:
`prompt_path_for()` itself is gone, replaced by `run_artifacts.build_group()`.**

## 3.92 `run_artifacts` becomes the authority on dispatch file names

§3.91's `agent.dispatch.prompt_path_for()` was itself one derivation too many: `run_role()` built
`raw_output_path`/`log_path` from `file_key = label or role`, and the rotation call re-derived the prompt
path from `log_path` a second time. `ship_plan._dispatch_doc_fix()` went further — it derived `log_path` by
string surgery on `raw_output_path`'s own name, guarded by a hand-written `ValueError` in case the name
didn't end in `.raw.txt`. Three independent spellings of "what does one dispatch's own files look like",
each free to drift from the others the moment a naming scheme changes (docs/plans/03-run-log-naming.md
PR 2 is exactly such a change).

`run_artifacts.DispatchDescriptor` now carries what identifies one dispatch — the directory it writes
under and the stem its three artifacts share — and `run_artifacts.build_group()` is the one function that
turns a descriptor into the real `(prompt, out, log)` paths. `_dispatch_doc_fix()`'s surgery and its guard
are both gone: the builder returns three distinct paths up front, and `tests/test_run_artifacts.py` pins
that it never returns two equal ones (an `out_suffix` colliding with `.log`) or a name with an empty
segment (an empty `stem`) — the exact invariant the retired guard checked by hand, now enforced once for
every caller instead of one. The group is also all `_dispatch_doc_fix()` takes to place its files now: its
`rundir` and `cycle` parameters are gone, the run directory being `group.log.parent` by construction and
the cycle number already spelled in the stem the caller built the group from.

Two callers need `out_stem`, an override for the answer file alone: `plan.orchestrate.consolidate()`,
whose result path has never carried the cycle number its log/prompt do (it always dispatches at cycle 0,
and its own RESULT-FAIL retry deliberately reuses one result path across both attempts), and
`final_review()`, whose result path counts by pass number (`final-p<n>`) while its log/prompt carry the
bare cycle number in the same stem (`final-c<n>`) — `final_review()` builds both from one descriptor and
hands `dispatch_role()` the finished group. Both asymmetries
predate this PR; the builder reproduces them rather than resolving them, since PR 2 — not this one — is
where the naming scheme itself changes.

A warmup is a dispatch too, just one that only ever writes a log — `run_artifacts.warmup_log_path()`
wraps `build_group()` for that one-artifact case, used by `pr_cycle.resolve_unit_session()`,
`final_phase._warm_audit_session()`, and `plan.orchestrate.dispatch_role()` alike, so the literal string
`"warmup-"` now lives in exactly one module.

`agent.dispatch.prompt_path_for()` itself is gone: `run_role()` takes a required `prompt_path` keyword
now (no fallback), sourced from the same `build_group()` call that already named `log_path`, rather than
re-deriving it from `log_path` a second time inside `_prompt_for_argv()`. `file_key` keeps its job as the identity
`DispatchTracker`, `cycles_log`'s `role`, and `RoleRunResult.role` key against — it feeds a descriptor's
`stem` now, but no call site spells an extension (`.raw.txt`/`.log`/`.prompt.txt`) by hand anymore.

The names this PR produces are byte-identical to before it: it separates "which string identifies this
dispatch" from "what its files are called" without changing either answer, so PR 2 changes only the
second and a failing test there is unambiguous — a rename, never an identity regression.

## 3.93 The phase-first run-log naming scheme

§3.92 gave `run_artifacts` the naming authority; PR 2 (docs/plans/03-run-log-naming.md) is what actually
changes the shapes it produces. `DispatchDescriptor` drops `stem`/`out_stem`/`out_suffix` entirely and
gains `phase`, `scope`, `cycle`, `kind`, `index`, `suffix` and `model` — one field per column of the
plan's own field table — and `build_group()` joins them into
`<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-<artifact>_<model><ext>`, with a fixed `.log`
for the log and `.txt` for the prompt and the answer. Every one of the three artifacts now carries the
model in its own name — a mid-run escalation or a `reasona.yaml` model edit is visible in the directory
listing instead of buried in `cycles.jsonl`, and two models never overwrite each other's output.

`kind` is not a caller-supplied field: `run_role()` derives it from `role` via `role_preamble.role_kind()`
— the same dev-vs-review split the timeout/preamble selection already makes — so `"backend"` is always
`dev` and `"reviewer"`/`"ocr_reviewer"`/`"bugbot"`/`"compliance"` are always `review`. `index` is required
by the descriptor whenever `kind == "review"` and forbidden when `kind == "dev"`; `bugbot`/`compliance`
never fan out, so their dispatches always carry `index=1`. `_dispatch_reviewer_set()` numbers its own
fan-out from 1 by POSITION — `enumerate(entries, start=1)` — a naming index independent of
`_number_reviewer_elements()`'s own per-adapter-type counter (`review_idx`/`ocr_idx`), which still drives
the `reviewer`/`reviewer_2`/`ocr_reviewer` LABELS that stay the `DispatchTracker`/`cycles_log` identity
key. Naming and identity read two different numbers from the same fan-out on purpose.

`phase` is an explicit parameter at every call site, not derived from `role`: `bugbot`/`compliance`
dispatch under their OWN phase value (`run_pr_cycle()`'s scan stage), and the fix that stage's own
`_run_dev_fix()` call drives carries `phase="bugbot"` too, rather than falling back to `main` and
reading as review's fix history. `gh_pr.generate_pr_summary()` and
`gh_review._dispatch_fix_and_push()` hardcode `"pr"`/`"gh"` (fixed values, no threading needed), and
`final_phase.py`'s functions compute `phase`/`scope` from the `round_num` they already carry —
`run_sync_cycle(round_num=None)` picks `"final-preship"` (no scope) for the pre-ship sync and
`("final", f"r{round_num}")` for a round's own sync; `run_final_audit()`/`run_ship_cycle()` already had
`round_num` and use it directly. `final-preship` is a phase value in its own right rather than a `final`
scope, since it runs after the last round has finished and has no round of its own.

`_run_dev_fix()` gains `phase`/`name_scope` parameters (`name_scope` to avoid colliding with `run_role()`'s
own dead earlier-architecture `scope` parameter, still accepted and still immediately discarded) and computes its
own escalation suffix — `("escalate",)` when `escalated_model is not None` — rather than encoding it in the
identity `label` alone, which already distinguished `"backend"`/`"backend-escalated"` before this PR.
`_correct_incomplete_evidence()` carries the correction ordinal `idx` it already assigned into an
`evidence_correction<n>` suffix, and takes the parent reviewer's own naming `index` as a required
parameter — the two numbers (`idx`, the correction's own ordinal; `index`, the reviewer's fan-out
position) are unrelated and both needed. It also takes the parent's own `parent_suffix`, so a correction
raised during a BOUNDED recheck names as `main-c3-review1-recheck-evidence_correction1-…` rather than
dropping the `recheck` its parent dispatched under; `SUFFIX_ORDER` puts the two in order, so neither
call site spells the compound by hand.

`SUFFIX_ORDER` is the one place the fixed concatenation order lives: `consolidate`, `escalate`, `sync`,
`conflict`, `ci`, `ship_fix`, `recheck`, then `evidence_correction<n>` last (sorted by its own ordinal). A
call site hands `build_group()` which suffixes apply, in any order it likes — `run_sync_cycle()`'s own CI
fix passes `suffix=("sync", "ci")` — and `DispatchDescriptor.__post_init__` sorts them, so no call site
has ever had to spell a compound suffix in the right order by hand.

`make-plan` (`plan.orchestrate`) shares the scheme. `consolidate()`/`dev_fix()`/`review_all()` all use
`phase="main"`; `final_review()` uses `phase="final"` with NO scope, since make-plan's own `final` has no
round coordinate — one audit per pass, and one fix after it, so the pass number IS the cycle
(`docs/plans/03-run-log-naming.md`'s own note). `dev_fix(from_final_review=True)` takes a `pass_number`
parameter for exactly this reason: the fix a pass dispatches now carries THAT pass's own number rather
than the run-wide `st.cycle` it is called with, so an audit and the fix it drove sit adjacent in a
directory listing — before this PR both were `dev-c<n>.result.txt`, indistinguishable from a review-driven
fix.

Warmups follow the same scheme through `warmup_log_path()`, which now takes `phase`/`scope`/`kind`/
`index`/`suffix`/`model` instead of a bare `role` string. `pr_cycle._WARMUP_NAMING` and
`plan.orchestrate._WARMUP_NAMING` are the two small closed maps from a session-store role to its own
naming fields — but not the identical shape: `pr_cycle`'s own map is keyed by
`dev`/`review`/`recheck`/`bugbot`/`compliance`/`final_audit` to `(phase, kind, suffix)`, since `recheck`
shares `review`'s phase/kind and adds the `recheck` suffix (the first point in a run where a bounded
recheck is visibly different from a full review, before either has dispatched anything), and no
session-store role on the dev half ever carries a `scope`. `plan.orchestrate`'s own map is keyed by
`dev`/`review`/`final_audit` to `(phase, kind, scope)` instead — make-plan's `final` legitimately has no
scope of its own, so its entry carries `None`, and none of its three roles ever needs a suffix.

A warmup carries the fan-out position too, and it is NOT the number its session is keyed by.
`pr_cycle._warmup_targets()` returns `(naming_index, session_index, model)` per target, and
`resolve_unit_session()` takes both: `index` (the session index, still `_session_index_for()`'s reading of
the `reviewer`/`reviewer_2`/`ocr_reviewer` identity label) goes to the store, while `naming_index` (a
positional `enumerate(..., start=1)` over the whole fan-out, `ocr` counted) goes to
`_warmup_log_path_for()`. The two genuinely differ: with `--review ocr:… --review codex:… --review
opencode:…`, `codex` warms under naming index 2 and session index 1. Feeding the session number to the
file name — what this did before — put `codex`'s `main-warmup-review1-log_…` beside `ocr`'s own
`main-c1-review1-log_…`, one `index` field naming two different models in one run directory; feeding the
naming number to the STORE instead is the older and worse incident `_number_reviewer_elements()`'s own
docstring records. `run_role()` passes its own `index` straight through as `naming_index`, so a warmup it
has to run itself lands beside that dispatch's own three artifacts. `plan.orchestrate` needs no such
split: `review_all()` numbers naming and session identically from one `i + 1`, having no `ocr` counter of
its own.

`sanitize_model()` replaces `/` and `:` with `_` — `ocr:opencode-go/muse-spark-1.2-contributor:high`
contains a path separator, so it cannot appear in a file name at all, and `:` is legal on POSIX but reads
as `/` under macOS Finder and as a host separator to `scp`/`rsync`. Applied once, inside `build_group()`/
`warmup_log_path()`, never at a call site — a call site that assembled its own model string can no longer
forget it.

## 3.94 Cycle-0 gets the same artifacts every other dispatch has

Every dispatch downstream of cycle-0 — a review/scan fix cycle, a `gh` fix, a `final` audit — goes through
`pr_cycle.run_role()`, and since §3.66 its answer is extracted from the dispatch log rather than waited
for as a role-written handoff file. `orchestrate.dispatch_unit_cycle0()`
never made that switch: it called `agent.dispatch.run_role()` directly, wrote its own prompt file by hand,
and returned ok/fail from the dispatch's bare exit code — so a unit's own FIRST dispatch, the largest
single piece of work in it, was the one dispatch whose answer never reached disk.

`dispatch_unit_cycle0()` now calls `pr_cycle.run_role(role="backend", ..., phase="main", cycle=0,
plan_name=..., stage_name=..., repo_workdir=workdir)` — the same call shape `gh_pr.generate_pr_summary()`
already makes for its own single, label-less dispatch. The bespoke prompt-file write is gone: `run_role()`
passes `prompt_path` down to `agent.dispatch.run_role()`, whose `_write_prompt_file()` already writes it
unconditionally. The manual `resolve_unit_session()` call and the manual `dev_limits` resolution are gone
too — both are things `run_role()` already does internally once `plan_name`/`stage_name`/`repo_workdir` are
given, and duplicating them here was the second copy of "how does a dev dispatch resolve its session and
its timeout" this project had.

Cycle-0's own prompt switches from `role_prompt.build_dev_prompt()` (task body + preamble) to
`role_prompt.dev_task()` (task body alone) — `run_role()`'s `_build_role_description()` applies the
preamble itself, on every dispatch it makes, and calling the wrapped builder here would have applied it
twice.

Cycle-0 still has no findings to fix and no prior cycle to compare against, so it does not gain a
`cycle_gate.evaluate()` call — `run_role()` runs exactly once here, with no retry budget and no verdict of
its own to record. `dispatch_unit_cycle0()` is the only gate its result passes through, and it gates on
whether `RoleRunResult.raw_output_path` holds a non-blank answer, not on `review_result.role_status`:
an answer was extracted, whatever it says, is the only passing outcome, so a dispatch that produced no
extractable answer — the exit code was clean but the log held nothing `provider.extract_result()` could
read — is reported as a failure here exactly as `cycle_gate` would treat it anywhere else, never as a
silent success. Gating on `role_status` instead would route dev's free-form prose through
`finding_adapter.parse_role_output()` — a review-contract parser — and fail cycle-0 whenever that prose
happens to carry a KV marker (`=== <name> RESULT ===`) without the JSON lines a review dispatch would
supply, on content that has nothing wrong with it. A `ModelUnavailableAbort` (a marker match, or the session warmup itself failing) is caught
and its own `reason` returned unchanged — the same message `dispatch_unit_cycle0()` built by hand before
this PR, now built once, in `run_role()`, for every dev dispatch alike.

`cycles_log.record_dispatch()` now runs on the `RoleRunResult` `run_role()` returns instead of a
hand-assembled `ReviewResult`, so cycle-0's row carries the same `error_detail`/`session_id`/
`duration_seconds`/`timed_out` fields every other stage's row already does. Both exit paths record:
`run_pr_cycle()`'s own `except ModelUnavailableAbort` handler states the reason verbatim — "every raising site skipped its own `_log()`
call on the way out" — so `dispatch_unit_cycle0()`'s `except` block records `exc.result`/`exc.model` the
same way its ordinary success path records `result`/`resolved_dev`, rather than returning straight out of
the `except` and leaving the unit's own first dispatch with no row at all on a hard blocker.

Cycle-0's answer file (`main-c0-dev-out_<model>.txt`) is documented in `docs/INSTALL.md`'s
auto-generated-artifact table alongside its prompt and log — an operator reading that table is the reason
the file is worth writing at all.

## 3.95 The prompt file is written for `ocr` too

§3.65 scoped `agent.dispatch`'s prompt-file write to `reads_paths = True` providers — `run_role()`'s own
`if provider.reads_paths` branch guarded both the write and the argv decision together, so `ocr`
(`reads_paths = False`) never got a `.prompt.txt` at all. `ocr` cannot open a path the driver names, so it
is given its prompt inline in argv and — until this section — no prompt file on disk either. That left
exactly one provider in the state §3.65's own incident describes: a dispatch whose actual prompt was
unrecoverable once its process exited, `log_path` capturing only the CLI's stream events, never the
command line.

**The two decisions are independent.** The file exists for a human reading the run afterwards; the argv
pointer exists for the agent, to read a prompt too large for one argv entry. `_write_prompt_file()` now
writes `prompt_path` unconditionally, for every provider, before `run_role()` ever asks `provider.
reads_paths`. `_prompt_for_argv()` still asks that question, but only to decide what argv itself carries —
never whether the file gets written. The pointer stays conditional: handing `ocr` a filename it cannot
open would silently collapse the whole assignment into a path a diff scanner has no way to follow, the
same dead end `--background-file` hit in `1b08b61`, reached from a different direction. `ocr`'s argv
therefore still carries the whole prompt inline, at any length — the pointer offload never fires for it,
long prompt or short.

## 3.96 A session is keyed by phase, not just role

`session_store`'s key was `(plan_name, stage_name, role, index)`. Every fix dispatch `pr_cycle.
run_pr_cycle()` makes resolves `ResolvedModel.role == "dev"` at index 1 regardless of which phase asked for
it — a plain fix and an escalated fix both do (escalation changes the model string, never the role), and so
do the fix dispatches the bugbot and compliance scans trigger. One conversation therefore served all of
them: cycle 0's own implementation dispatch, every `main`-phase review fix, and every `bugbot` fix, all
sharing `sessions/dev-1.json`. A compliance finding is not a continuation of a review finding, and a
bugbot finding is not a continuation of either — one conversation carrying all of them made each phase's
context an accident of what ran before it, not a deliberate choice.

**The fix widens the key to `(plan_name, stage_name, phase, role, index)`** and the entry file name to
`<phase>-<role>-<index>.json`, matching the phase-first run-log naming scheme (§3.93) the entry sits beside.
`agent.dispatch.resolve_session()` takes `phase` as a required keyword argument now — the caller names it,
the function never derives one, so a call site cannot forget to and silently fall back to a shared
conversation. Neither half's real dispatch reads `_WARMUP_NAMING` for this anymore, because a lookup keyed
by `model.role`/`session_role` is constant per role and cannot vary by phase — the exact shape of the bug
this section fixes. `pr_cycle.run_role()` forwards its own `phase` argument (`main`/`bugbot`/`compliance`)
straight through `resolve_unit_session()`, and `plan.orchestrate.dev_fix()` forwards its own `main`/`final`
value straight through `dispatch_role()`. `_WARMUP_NAMING` still supplies a phase, but only for the
PRE-CYCLE-0 warmup batch (`pr_cycle.warm_unit_sessions()`), which warms every role ahead of any real
dispatch and so has no dispatch phase of its own to forward -- there, `_WARMUP_NAMING[model.role][0]` is
the one available answer, and it is the only place either half still reads that field for this. The same
`phase` value always feeds both `_warmup_log_path_for()`/`warmup_log_path()` and the session-store key
together, one call each, so the warmup log and the session-store entry can never name two different phases
for the same dispatch.

**`review` and `recheck` needed no new separation.** They already share one phase (`main`) and one naming
`kind` (`review`) under the OLD scheme too, and stayed apart because they are two different session-store
`role` strings — `phase` joins `role` in the key, it does not replace what `role` already did.

**The final phase is deliberately untouched.** `final_phase.py` dispatches its fixes through
`pr_cycle.run_role()` but passes no `(plan_name, stage_name)` pair, which `run_role()` requires before it
consults the store at all — a final-phase fix, a conflict fix, a sync-CI fix, and a ship fix resolve no
stored session before this change and still resolve none after it. `run_final_audit()`'s own session
(`_warm_audit_session()`, held in a local and handed to `run_role()` as an explicit `session_id`) bypasses
the store the same way it always has — `resolve_session()`'s `FINAL_AUDIT_ROLE` exemption returns before
`phase` is ever read.

**The cost is accepted, not overlooked.** Warmups now multiply by the number of store-backed phases that
dispatch a fix (`main` and `bugbot`) — the scan stage files its merged bugbot+compliance fix under
`bugbot` (`pr_cycle.py`'s own call-site comment), so `compliance` backs a scanner session but never a
dev-fix conversation. An in-flight run does not find its old `sessions/<role>-<index>.json` entries after
this ships, because the key changed shape — `--restart`'s `session_store.clear()` (unchanged: it still
removes the whole `sessions/` directory per stage, whatever the key shape inside it is) is also what clears
any leftover old-shape entry. `session_store.load_session()` already treats a missing entry as "warm
fresh", so a repository upgraded mid-plan simply re-warms once per phase rather than failing.

## 3.95 A transient external failure is not a verdict about the code

Every `gh` and network `git` call this package makes can fail for two unrelated reasons: the repository said
no (a rejected push, a PR that does not exist, a missing binary), or the network did (a 502 from
`api.github.com`, a reset connection, a secondary rate limit). Nothing distinguished them. Two consequences,
one of them expensive.

**The expensive one.** `parse_ci()` collapsed every failing conclusion into `state="failing"`,
and every failing check became a fix prompt carrying `gh run view --log-failed` verbatim. In project-e, a `bugbot`
action took a 502 from `api.github.com` while posting its first comment and crashed. Its octokit stack trace
reached the dev agent as "CI is failing, apply the smallest targeted fix". There was no code to fix, so
three cycles changed nothing and the run stopped on `fix budget exhausted` — while a plain
`gh run rerun --failed` made the same job pass immediately.

**`_shell.is_transient()` is the one place that judgment lives.** Putting it in each of the ~30 call sites
is how they drift apart. It reads the FAILURE channel and the exit code, never `stdout` — a suite whose own
output mentions a 502, or a `gh api` response body quoting one, is not this process failing to reach GitHub,
and matching the payload would retry a perfectly conclusive failure.

**Retrying is opt-in.** `run(retries=N)` defaults to 0, which is exactly the single-shot behaviour every
caller had. Half of them mutate: a `gh pr create` that timed out may well have created the PR, and a
retried `gh api -X POST .../comments` double-posts. Reads and the idempotent fetch/push/pull calls opt in;
`create`, `edit`, `merge`, the comment POST and `git push --delete` deliberately do not. The three
duplicate-detection reads in `gh_pr` (`gh pr list` ×2, `gh issue list`) are worth calling out — their
failure mode is `return None, None`, meaning "no duplicate", which CREATES a second issue.

**`classify_ci_failure()` decides who is asked to do something.** The conclusion is consulted first and can
settle it alone: `STARTUP_FAILURE` and `CANCELLED` mean the job never judged the code, so reading its log
would only invite a false `CODE` from whatever the runner printed on its way down. `TIMED_OUT` stays `CODE`
— a suite that outgrew its limit is a real finding — and so does `ACTION_REQUIRED`, which needs a human and
which no rerun resolves. Only then is the log consulted, against a pattern narrow enough not to fire on a
suite testing its own HTTP handling. An unreadable or unrecognised log resolves to `CODE`: that is the
deliberately expensive default, because a wrong `INFRA` reruns forever and tells nobody while a wrong `CODE`
costs one cycle and surfaces immediately.

**`plan_ci_response()` decides per check, and the three outcomes are not alternatives.** One cycle can rerun
a crashed job, dispatch a fix for a genuinely failing one, and report a third that has crashed past
`MAX_GH_RERUNS` — which ends the watch as a report rather than as a fix cycle or a silently expiring stall
budget. The rerun tally is one dict for the whole watch, because a cap that resets every cycle is not a cap.
A rerun counts as progress, so `last_progress` restarts rather than the stall budget counting the wait for
the re-dispatched job.

`_failing_details()` exists for one reason worth stating: reading only the new `failing_details` field would
turn a snapshot that predates it — a stored one, a hand-built double — into a SILENT SKIP of the whole fix
path. That is worse than the misdiagnosis this change is about, so a missing field falls back to the bare
names with no conclusion, which classify as `CODE` — exactly the behaviour that existed before.

One mechanical note. `_INFRA_LOG_RE` is `re.VERBOSE`, where `#` starts a comment: an alternative written
`| ##[error]...` silently became an empty branch that matched every string, classifying real test failures
as infrastructure. `tests/test_ci_infra_failure.py::test_a_test_that_actually_failed_is_code` caught it, and
is the regression guard.

## 3.96 An external check that never answers, and who decides what that means

§3.95 stopped a crashed CI job from reaching a dev agent as a code defect. It did not answer the next
question: what happens when re-dispatching stops helping. Issue #84 is that case, and it is not
hypothetical — `anthropics/claude-code-action#1386` hangs the action after init on GitHub-hosted runners
under OAuth, so `bugbot` and `claude-review` died identically on every rerun and on every key. No number of
reruns and no fix could change the outcome, and the run could not converge. What actually happened was a
human running `gh pr merge --squash` by hand, which skips every gate at once.

**Two settings, both on the five-layer chain.** `gh_rerun_attempts` is a cap (int, re-resolved at every
poll, so raising it reaches a watch already stalled). `gh_unresolved` is an option (`stop` | `skip`) and one
of the two in `config_file.LIVE_OPTIONS`, so it too is re-resolved at every poll rather than threaded from
the CLI the way `base` is — see §3.100. Both exist for `run_plan:` and `ship_plan:` and for neither
`make_plan:`, which opens no PR.

**`stop` is the default, and that is the whole design.** A check that silently stops counting is how a gate
stops being a gate. `skip` is the escape hatch for a check broken outside this repository, and it is
narrower than what it replaces: skipping one named check is strictly less than a human merging past all of
them. Narrower still when the named check is one the merge REQUIRES — §3.109 is the single definition of
what `skip` means in that case, and it is not restated here.

**`OPTION_CHOICES` is checked inside `_coerce_option()`, not after the layers are walked.** A flag, an env
var and either config file are equally capable of carrying `Skip` instead of `skip`, and validating at one
of them leaves the rest silently defaulting — which for this setting means either blocking a run that
should proceed or proceeding past a gate that should have blocked it. A blank env var still reads as unset,
the way every other setting reads it: exporting an empty variable is how a shell clears one.

**`apply_skips()` is what makes `skip` terminate, and it was a real bug before it existed.** Recording the
skip and continuing is not enough: the same check fails on the next poll, gets skipped again, and resets the
stall clock — a loop with no exit, which is exactly what the first implementation did until the test hung.
Skipping has to REMOVE the check from the gate. That means overriding `rollup.state`, which `parse_ci()`
documents as authoritative precisely because GitHub aggregates ALL contexts. The snapshot itself walks
that whole connection now, so the override masks a failing check only when it sits past that walk's page
cap -- the residue `ci["contexts_truncated"]` marks. The override is therefore bounded: it applies only
when every failing check the snapshot DOES see was explicitly named and skipped, never on a bare rollup
failure with no visible context.

**The threading was pinned by a test, at the time.** `gh_unresolved` passed through five signatures for
run-plan (`cli` -> `run_plan` -> `_run_units_concurrently` -> `_process_unit` -> `run_final_stage` ->
`run_gh_review`) and two for ship-plan. A hop that forgot it did not fail — the parameter defaulted to
`"stop"` and the operator's `skip` silently never arrived. That happened twice while writing this: once at
`_run_units_concurrently`, whose `job>1` path had its own call site, and once at the sequential path's
identical-looking call. A test asserting the chain by signature caught the next missed hop as a failing
test rather than a setting that quietly did nothing. The threading itself, and that test with it, are gone
now — §3.100 covers the later fix: `gh_review` resolves the value live, beside the caps, from the same
config read every other live option uses.

## 3.97 A gate declares itself, and GitHub says whether it will run

`detect_configured_gates()` read `.github/workflows/` and matched `(?i)bugbot` / `(?i)compliance` against
each file's name and body. It could not answer either half of the question it was asked.

**It could not tell installed from disabled.** `gh workflow disable` leaves the file exactly where it was,
and 60 days of inactivity moves a scheduled workflow to `disabled_inactivity` on its own. A file on disk
never meant GitHub would run it, so reasona waited out its whole stall budget for an artefact that was
never coming.

**And it guessed at the gate's identity.** Measured on project-e: its compliance workflow is named
`Claude Code Review`, which `(?i)compliance` matches only if the word happens to appear somewhere in the
body. The match was an accident, not a contract.

Both are replaced by one source and one contract. A workflow this project gates on declares itself by
STARTING its `name:` with `Reasona -`; `active_gates()` asks
`gh api repos/{owner}/{name}/actions/workflows` which of those GitHub will actually run. The target repo's
`.github/workflows/` is never read: "will GitHub produce this artefact" is a question about the REMOTE, and
only the remote can answer it. Keeping a local proxy beside the real answer is the same
two-definitions-of-one-fact this repository's own SINGLE AUTHORITY rule forbids.

`gate_for_workflow()` is tolerant about case and the spacing around the dash — those are typing accidents —
and strict about everything else. A workflow merely called `Compliance Review` names no gate: the old
scan's willingness to claim those is exactly what made detection guesswork.

**A query that cannot be answered raises.** `run_gh` already retries a transient failure (§3.95), so one
that survives that means GitHub is unreachable — and every poll of this watch goes through the same
`gh api`, so there is no version of this run that works. Reading the failure as "no gates configured" would
pass a PR by claiming that checks nobody could ask about do not apply, which is the one outcome worse than
stopping. Asked once per watch, not per poll: enabling a workflow is an action taken between runs.

**The resolved gate set is reported to the console.** A gate silently absent — a workflow never renamed to
the contract, or disabled — is otherwise invisible until the PR merges without it.

One thing deliberately NOT done: matching a FAILING CI check to a disabled workflow. A check run's name is
its JOB's name, which the workflow list does not give, so any mapping would be a guess. It costs little —
a disabled workflow produces no new check at all, so the only case is a stale failure from before it was
disabled, and that already resolves through the same unresolved path as everything else, just
`gh_rerun_attempts` polls later.

## 3.98 A rerun needs time to run

`gh_rerun_attempts` bounded how many times a check may be re-dispatched; nothing bounded how FAST. The
watch polls on its own interval, so all of the budget could be spent inside a minute, each attempt reading
the same crash from a job that had not finished starting.

`gh_rerun_interval_s` (default 300) is the minimum gap between two re-dispatches of the SAME check, tracked
in a per-check timestamp map that lives for the whole watch — measuring it within one call would make it
meaningless. A check inside its interval is neither `rerun` nor `unresolved`: waiting is not a verdict, it
costs no budget, and it never becomes a fix prompt, because nothing about the code changed while waiting.

## 3.99 `gh_` is GitHub, `ci_` is this repository

`ci_` was doing two unrelated jobs. `ci_fast_timeout_s` and `ci_full_timeout_s` bound a LOCAL command run
(`ci_gate.run_fast`/`run_full`, timing whatever `ci:` declares). `ci_rerun_attempts`, `ci_rerun_interval_s`
and `ci_unresolved` were about GitHub Actions check runs. Reading a key called `ci_*` told you nothing about
which, and a settings table that grouped them was wrong in a way nobody could catch by reading it.

`gh_` was already the prefix for the remote — `gh_timeout_s`, `gh_review_max_cycle`, `gh_review_max_wait_s` —
so the three GitHub ones joined it: `gh_rerun_attempts`, `gh_rerun_interval_s`, `gh_unresolved`. The two
local ones keep their name, because they really are about `ci:`.

`RETIRED_KEYS` reports a config still carrying an old spelling, at `_load_yaml()`, beside
`RETIRED_SECTIONS`. Renaming without it would leave a key silently unread — a setting the operator believes
is in force and is not, which is the failure this module refuses everywhere else.

## 3.100 The options that are read live, and what that costs

Almost every option is resolved a single time, at startup, which is right for almost all of them: `base`
naming a different branch halfway through a run would not be a tuning change, it would be a different run.
`config_file.LIVE_OPTIONS` names the two that are not, and a test asserts against that set rather than
against any sentence here — `job` joined `gh_unresolved` in `0.1.68` (`ad7fa0e`) and five separate
passages, this one included, went on calling `gh_unresolved` the only exception for a day.

`gh_unresolved` was the first. It answers the judgment `GH_UNRESOLVED_ACTIONS` defines — §3.109
qualifies it further for a required check — and that is exactly the judgment an operator wants to change on
a run that is ALREADY stuck, without discarding an hour of work to restart it.

Making it live meant deleting how it used to arrive. It was threaded by hand through five signatures for
run-plan (`cli` -> `run_plan` -> `_run_units_concurrently` -> `_process_unit` -> `run_final_stage` ->
`run_gh_review`) and two for ship-plan, and a hop that forgot it did not fail — the parameter defaulted to
`"stop"` and the operator's `skip` silently never arrived, which happened twice while writing 0.1.61. All
seven parameters are gone; `gh_review` resolves the value beside the caps, from the same live config read.

`job` is the second, and it is the same shape of judgment: too low wastes wall clock, too high floods the
machine, and neither is knowable until units are actually in flight — but, unlike `gh_unresolved`, it is
live on only ONE of `run_plan(job=...)`'s two branches, corrected in §3.108 alongside the fork that used
to make `job` a caller-given int always. On that branch (`job=None`, what `cli.py` passes),
`_run_units_concurrently()` re-resolves it at the top of every scheduling round, compares it against the
in-flight count rather than consuming slot tokens — which is what lets a LOWERED value take effect on the
next dispatch with no bookkeeping for capacity already handed out — and backs it with a pool sized to the
plan, since a `ThreadPoolExecutor`'s `max_workers` is fixed at construction and a pool sized to the
starting `job` would cap what a raised one could reach. On the other branch (a caller-given `int`, `run_plan`'s
own bare-call default), nothing is re-read: the cap is whatever the caller passed, for the run's whole
lifetime.

The cost of a live option is the same either way it applies: the value the CLI resolved is no longer the
value in force, so every statement that an option is resolved a single time at startup has to name the
exceptions or become false. That is why the exceptions live in a set the code reads and a test asserts,
rather than in prose that has to be found and edited in five places.

The flag needed somewhere else to live. `config_file._OPTION_PINS` mirrors `_FLAG_PINS` exactly, for the
identical reason (§3.85): a flag IS a property of the process, and the module doing the resolving has no
business knowing a CLI exists. `resolve_option()` falls back to `option_pin()` when no `flag` is passed, so
`--gh-unresolved` still outranks both files and the env var — and is validated at startup by
`pin_options()`, naming the flag, rather than thirty minutes into a run.

`test_the_policy_is_read_fresh_on_every_poll_not_once_at_startup` replaces the test that pinned the old
chain. It asserts the parameter is ABSENT from all seven signatures — the chain cannot rot back into
existence — and that both entry points still set the pin.

## 3.101 The default prompt profile is the language this tool is written in

`prompt_profile.DEFAULT_PROFILE` was `rust-dev` for the reason every early default here was what it
was: reasona's first target repository was a Rust monorepo, and the profile that existed was the one
that got picked. Two profiles ship now, `rust-dev` and `python-dev`, identical in structure and
differing only in the language their rulebooks assume. Neither is more correct in the abstract, so
the tie goes to the language of the repository an operator is most likely to point this at first —
reasona itself.

The constant is the only place the name lives. `resolve_profile_name()` and `resolve_unit_profile()`
both end at it, so the five-layer chain above it is untouched: a flag, `REASONA_DEV_PROFILE`, the
project `dev-profile:`, the global one, and only then this. A Rust repository states
`dev-profile: rust-dev` and is where it was.

Both tests that named the old value now name the new one, spelled out as a literal rather than
compared against `DEFAULT_PROFILE` — reading the constant back would assert nothing, and the constant
is exactly what is being pinned. `plan/prompt_profile.py` keeps `rust-plan`: it is the only plan
profile that ships, so changing it would name a directory that does not exist.

## 3.102 A merged PR's title is not this unit's identity

`orchestrate._match_unit_pr()` used to require a title match before it would even look at a merged
PR's body: `pr_titles` is keyed by each PR's own recorded title, and every candidate came from that
key lookup. That broke on a live incident (target-repo plan 53 PR 4): `gh_pr.
generate_pr_summary()` rewrites a PR's title from the actual diff, not from the plan's own `title:`,
so a mid-review scope change can leave the merged PR's real title sharing no words at all with what
`build_pr_title()` recomputes today. The PR carried an exact `plan_unit_reference()` line the whole
time; the matching function never reached it, because the title-keyed lookup never produced the PR
as a candidate to check the body of.

A measured sweep of every plan in that repository (70 plans, 378 PR units, 681 merged PRs) found 24
more units in the same shape — matched on GitHub, invisible to `_shipped_on_github()` — and, for
every one of them, the plan unit's own `files:` overlapped what the merged PR actually touched. Zero
false positives in that same sweep would have followed from trusting a reference match alone: this is
what motivated corroborating with something other than title agreement, rather than only widening the
title-keyed lookup itself.

`_match_unit_pr()` gained a last-resort pass: after every title-gated path fails, it scans every
remaining merged-PR entry (title irrelevant) for the exact `plan_unit_reference(plan_name,
unit.index)` line, and trusts a hit only when `gh_pr.pr_changed_files()` shows this unit's own
`files:` overlapping what that PR touched. The reference line alone names a POSITION
(`plan_name`, `unit.index`), not this unit's CONTENT — a plan revised in place can repoint one index
at different work between merges, which is exactly the failure title agreement used to rule out
everywhere else in this function. Files overlap is the independent signal this last-resort path needs
in title's place. `workdir=None` (any caller not yet threading it) skips this pass entirely, so the
one live `gh pr view` call it costs only happens on the rare path every other check already missed.

## 3.103 `bugbot`'s hardcoded default named a provider this project never registered

§3.5.0's "Actual rollout" account already found, once, that `bugbot`'s measured dev-ralf value is
`claude:opus:high`, not `model_config.py`'s own hardcoded `("deepseek-v4-pro", "kilo", "high")` --
and corrected `legacy.yaml`'s static `role_model_policy.bugbot.provider` to match. That fix
targeted the wrong file: `legacy.yaml` was a generated artifact of a dependency this project has
since removed outright (PR 9, `docs/plans/01-native-agent-provider.md`); `model_config._DEFAULTS`
itself, the actual source `resolve()` reads a role's fallback from, kept the old value the whole
time. `docs/INSTALL.md`'s own defaults table said as much in plain language: `bugbot |
kilo:deepseek-v4-pro:high | kilo is not a registered provider -- set this explicitly` --
`reasona/agent/providers/` never shipped a `kilo` module (only `claude`/`codex`/`cursor`/`agy`/
`muse`/`ocr`/`omp`/`opencode` do), so a project that dispatched `bugbot` on nothing but this
hardcoded default hit `UnknownProviderError` on the very first scan cycle, not a wrong-but-working
model choice.

`_DEFAULTS["bugbot"]` now reads `("opus", "claude", "high")`, matching every other caller of this
value (`config_file.py`'s own docstring example, `docs/INSTALL.md`'s table, this section's own table
above) and — coincidentally — the value `.reasona/reasona.yaml.example` already carried, which made
that file's own "every value below is the default" header claim actually true for `bugbot` for the
first time.

## 3.104 One base, and one way back to it, for all three drivers

`run-plan`, `make-plan` and `ship-plan` each take a base, cut a branch from it, and put something on
`main`. They disagreed about both halves of that.

**Where a worktree comes from.** `run-plan`'s unit worktrees and `ship-plan`'s branch were already
defined against `origin/<base>`; `make-plan`'s run worktree was cut from local `HEAD`
(`RUN_WORKTREE_BASE`). Two reasons were recorded for that and only one held. Authoring against the
operator's unpushed commits is real — but those commits are not in the base `run-plan` gives the
units, so the plan was reviewed against a tree its own execution would never see. The other, "this
repo may have no `origin` remote at all", does not survive contact: `run-plan` and `ship-plan` both
fetch `origin` unconditionally (a `base` with no `/` still resolves the remote to `origin`) and both
call `gh`, so a plan authored in an origin-less repo can never be shipped or run from it. That reason
was protecting a dead end. `RUN_WORKTREE_BASE` is `origin/main`; an origin-less repo still runs in
place through `setup()`'s existing fallback.

**How the operator's own checkout gets back to it.** Nothing in a run reads the repo root — every
worktree is cut from `origin/<base>` — which is exactly why it went unnoticed that the checkout an
operator (or an agent) actually reads sat wherever it was when the run started. Two units merged in
this project's own dogfooding and neither appeared in `git log` in the repo root; separately, a
session reading that stale tree concluded a delivered plan item was still future work.

`final_phase.fast_forward_base()` is the one answer, and all three drivers call it rather than
spelling it three ways. Two paths inside it, because only one involves a working tree: off the base
branch, `git fetch origin <b>:<b>` moves the ref alone and a dirty repo is irrelevant; on it, a dirty
tree is refused, because a fast-forward there leaves uncommitted work sitting on a base it was never
written against, silently. `--ff-only` both times — a local base carrying its own unpushed commits has
diverged, and that is the operator's state to resolve.

It is best-effort everywhere: the reason is reported and the run carries on. `run-plan` serializes its
call under a lock, since `job>1` lands units concurrently and they would otherwise race on the repo
root's `index.lock`.

**`make-plan` merges nothing, and still needs it.** It delivers by copying the finished document into
the operator's checkout, so without this the operator is left reading a plan written against
`origin/main` in a tree that may be behind it — the same mismatch, arrived at from the other
direction. The call sits BEFORE the copy-back in `_finish_converged()`, and that order is load-bearing:
the copy is what makes the tree dirty, and a dirty checked-out base is exactly what the
fast-forward refuses. A refusal never withholds the document — the finished plan is the deliverable
and the base sync is a convenience — so the copy runs either way and the refusal becomes a warning on
the `RunResult`.

## 3.105 A FAIL nobody substantiated is a re-review, not a pass

Section membership decides a review's gate and the role's own `VERDICT` line never does (§3.4). That
rule is right, and it left one case unanswered: a role that writes `VERDICT: FAIL` and then lists
nothing under MUST_FIX. `contract_mismatch` recorded the disagreement in `cycles.jsonl` and gated
nothing, so the run passed on a review that said it had rejected the code.

The output cannot tell the two readings apart. Either the role found something and failed to write it
into the section — a lost MUST_FIX, which is a pass on code the reviewer rejected, the direction this
module must never fail in — or its VERDICT line is simply wrong. That is the "verification did not
produce a readable result" condition, and `INCONCLUSIVE` already carries it: re-dispatch the SAME
role, bounded by `inconclusive_attempts`, and abort on that budget as an environment problem rather
than a code one. Sending it to dev instead would dispatch a fix against nothing.

**Only that direction.** The reverse — `VERDICT: PASS` over sections that DO carry MUST_FIX — stays
`FIX_REQUIRED` and goes to dev: findings the role listed are real work whatever it claimed, and
re-reviewing would discard them. A single boolean could not express that asymmetry, so
`contract_mismatch` became `VerdictMismatch` (`NONE` / `UNSUBSTANTIATED_FAIL` /
`UNDECLARED_FINDINGS`), and `cycles.jsonl` records the direction rather than the bare fact.

A missing `VERDICT` line is no claim rather than agreement — a clean review must not be re-run for
staying silent.

`merge()` carries the judgement rather than recomputing it: `verdict_tail` is per-role and does not
survive a merge, so without this one scanner's unsubstantiated FAIL would vanish into a clean merged
pass at the scan stage.

## 3.106 Cycle-0 gets fix rounds before it hands the unit back

worker.md's *Develop & review* Cycle 0 reads "① dispatch the skeleton ② verify `$CI_FAST` is green,
else PR ABORT", and `orchestrate.py` implemented it literally: any non-pass returned straight out of
the unit, so `_dispatch_cycle()` was never reached and no review cycle ran at all.

That rule is too wide. It collapses two states a reviewer treats very differently — a tree that does
not build is not reviewable, but a tree that builds with one assertion red is the sharpest review
input there is. Aborting on the second threw away the cheapest signal in the pipeline and handed a
person work that one dev round closes (project-e plan `54-2` §PR 4: 13 of 14 tests green, the fourteenth
catching a marker the skeleton never pushed; a reviewer comparing the two adapters would have named
it in one cycle).

**The two actors were split so neither could act.** Cycle-0's prompt tells `dev` NOT to run the CI
command — the gate runs it afterwards — so the only actor that saw the failure was the one that could
not act on it, and the only one that could act never learned of it. Either half alone is reasonable;
together they produce a unit that cannot make progress.

Cycle-0 now spends fix dispatches from the unit's own shared `FixBudget` before blocking, and each
carries the CI output through `ci_fix.build_ci_fix_prompt()` — the same helper the sync stage's
own CI fix uses, generalized rather than copied, since a role re-dispatched without the output
reproduces whatever it did the first time.

**The rounds are the operator's, because a private counter is not a budget.** They were
`CYCLE0_CI_FIX_ROUNDS = 2`, a module constant, and the loop never called `budget.spend()`. So a unit
blocked here left every configured cap at **0% used** — `review_cycles`, `scan_cycles`,
`final_cycles`, `total_fix_cycles`, `escalations`, none of them reachable, because the block happens
before the stage that would spend them. An operator who had deliberately widened all of them could
not widen the one that actually bound. Measured on target-repo plan `55` §PR 7 (issue #21):
two rounds spent, each closing a REAL defect and surfacing the next, cut off one round short of the
last one — a converging loop stopped by a number nobody could raise. Two dependent units were skipped
for want of it, and a plain re-run closed it with a fresh pair of rounds.

The stage is `cycle0`, its cap is `run_plan: cycle0_cycles` (default 6 since §3.112 — 2, the
constant's own value, was measurably short), and the spend counts toward `total_fix_cycles` like
every other stage's. The
budget is loaded from the ledger the way `run_pr_cycle()` loads it, so cycle-0's spend joins
whatever this run has already recorded for the unit rather than opening a second pool beside it, and
it is handed on as that call's `carried_budget` so one ceiling bounds the unit rather than each loop
separately. Across invocations it starts at 0 like every other stage's, since
`ledger.reset_allowances()` wipes the record first — which is what the measured incident wanted, and
is no longer specific to cycle-0.

**The pre-PR full-CI gate got the same treatment, and it needed it more.** `gh_pr.run_gh_pr()`'s
`run_full()` call had no fix round *at all* — one red run returned `refusing to open a PR` and
`run_final_stage()` turned that straight into `blocked`. This is the harshest gate in the pipeline
and it guards the tree in its **best** state: review clean, scan clean, sync merged, final audit
converged. Whatever budget the unit had not needed earlier sat unreachable. And unlike
`pr_cycle._run_dev_fix()`'s own `ci.fast` check, there is nothing here to revert — so the only
recovery was an operator re-running the whole thing.

It also converted **any** non-deterministic failure into a terminal one. The pipeline does not
assume determinism elsewhere: `gh_review_watch.classify_ci_failure()` splits GitHub-side failures
into `CODE` and `INFRA` and re-dispatches the latter up to `gh_rerun_attempts`. Local gates had no
equivalent, and this one's failure mode was the worst of the four, because a local flake got no
rerun **and** no fix round. Where a flake lands decided the unit's fate rather than anything about
the unit:

| where it fails | cost |
|---|---|
| post-merge base CI | reporting only — nothing blocks |
| review / scan dev fix | the fix commit is reverted; the next cycle continues |
| cycle-0 | one round of `cycle0_cycles` |
| pre-PR full CI | **the unit ended** |

Unlike cycle-0 this one has **no measured block**: 67 `stage=gh-pr` records across three
target-repo plans are all `gate=PASS`. What is measured is one step removed — a
wall-clock-dependent test in that tree passed 65/65 locally and failed GitHub CI after a merge.
That landed on post-merge CI, which is reporting-only, so it cost nothing. On this gate the same
flake would have ended the unit, with no revert to undo and no rerun to try. Three more flaky tests
were found in the same tree; one reproduced 5 times in 15 runs under 3× CPU load. A loaded runner
executing the full suite is exactly where those surface, and exactly where this gate runs.

The loop spends `ship_cycles` — this **is** the ship gate's CI — and is opt-in with the budget that
pays for it: `budget=None`, which is every caller but `run_final_stage()`, keeps the old
block-on-first-failure behaviour byte for byte. `PRESHIP_CI_FIX_LEAD` differs from cycle-0's and
sync's on purpose: by the time it runs the unit has passed review, scan, sync and final audit, so
the instruction is "the accumulated work does not build or test clean, and what failed is something
none of those look at", not "the thing you just committed does not".

**A failure that does not change is not one more round's work.** All three budgeted CI loops --
cycle-0's, sync's, and the pre-PR gate's — stop when the gate re-runs and prints the byte-identical
output it printed last round (`ci_gate.is_repeat_failure()`). The fix changed nothing the check can
see, so the rounds after it are the same round again. A loop whose failures keep CHANGING keeps
earning rounds, because each one closed something and revealed the next — that is what plan 55's
cycle-0 was doing when its private counter cut it off.

Byte identity is deliberate and makes the rule conservative. A tail carrying a duration, a temp path
or a run id never compares equal even when the underlying failure is the same, so this UNDER-reports:
it can fail to notice a repeat and can never invent one. The cost of a false positive is ending a
unit that one more round would have closed, which is the exact failure this whole section exists to
stop, so the asymmetry points the right way. Anything looser — normalizing numbers, fuzzy matching —
buys a little detection for the risk of that.

**A discarded cycle is not a survived escalation.** `cycle_gate.evaluate()` has told those two
apart since the final-audit loop hit the problem: an `unchanged_since_last_fix` cycle is one whose
verdict re-checks a surface the previous fix never moved, and `last_fix_discarded` says why — the CI
gate reverted it — which turns an immediate `fail` into one informed retry carrying that CI output.
The review and scan loops passed neither fact, so `evaluate()` counted five reverted cycles as five
survived escalated fixes and ended the unit `MUST_FIX key survived 5 escalated fix(es) --
stop-the-world` (target-repo plan 55 §PR 7, issue #33). Nothing had survived anything: the
reviewers read one HEAD, `39f5b503`, in every cycle.

The two facts are one mechanism, not two — the discard branch sits INSIDE the unchanged branch, so
passing `last_fix_discarded` alone would have done nothing. Wiring them together also reaches the
no-commit case: a fix that commits nothing leaves HEAD equally unmoved but rescues no commit and
produces no CI output. What happens next depends on whether it left work behind — see below. `evaluate()`'s own comment states the distinction — *"dev
produced nothing"* and *"dev produced a fix the CI gate threw away"* are indistinguishable from HEAD
and call for opposite responses.

**"Nothing committed" is two states, not one.** A role that did nothing and a role that did the work
and skipped `git commit` look identical from HEAD, and they call for opposite responses. The first
has nothing an informed retry could carry, so it still fails at once. The second is not a no-op at
all — the work is sitting in the worktree. target-repo plan 56 §PR 2 was the second:
final-audit cycle 5 edited `docs/deployment.md`, its dispatch log holds no `git commit` attempt at
all, and cycle 6 blocked the unit as a no-op with PRs 3 through 12 skipped behind it. One commit
recovered it.

`_run_dev_fix()` now records what a fix left modified without committing
(`RoleRunResult.uncommitted_paths`, measured after the CI gate so it names only what still exists),
and `evaluate()`'s `last_fix_uncommitted` turns that state into one retry whose prompt names the
files. A second omission blocks with a reason that says where the work is — *still in the worktree,
uncommitted* — instead of *no-op*. The retry is bounded exactly as a discard's is, so a role that
keeps editing and never committing cannot burn the stage's budget. Each loop reports the state the
moment it happens (`fix c5 left HEAD unchanged -- 1 file(s) modified but never committed:
docs/deployment.md`), from the loop rather than from `_run_dev_fix()`, because only the loop knows
whether a PR-description fix landed with HEAD unmoved.

The plain no-op's reason used to add *(no new commit reached the remote)*. The check has always
compared LOCAL HEAD — this audit reads the worktree and needs no push — and that phrase sent the
operator of plan 56 to the push step, where a push-and-rerun would have dropped the uncommitted edit
while looking like a recovery. It now says what was checked.

Two things this deliberately does not do. It never commits for the role: the listed paths are what
is modified NOW, which can include a leftover the role never meant to keep, so the retry is asked to
review them and commit what belongs to its fix — the judgment stays with the role. And it does not
change what counts as landed.

**A failing gate no longer destroys uncommitted work.** `ci_gate.run_fast()` resets to the pre-fix
HEAD on a failure whether or not the fix committed anything, and `reset --hard` destroys an
uncommitted edit exactly as outright as a commit — reproduced on a scratch repository: the edit
gone, no rescue ref, no preserved log. The old code called that correct ("a failure over an
uncommitted tree drops edits `reset --hard` was always going to drop"), and a test pinned it. Now
everything the reset is about to destroy is snapshotted first — tracked edits and new untracked
files, through a scratch `GIT_INDEX_FILE` so neither the real index nor the stash stack (shared by
every worktree of the repository) is touched — into one commit object whose parent is HEAD, pinned
under `DISCARDED_REF_PREFIX` beside discarded commits, with its CI output preserved beside the
dispatch log. It is reported as a discard (`CiRun.discarded_uncommitted` tells the two apart for the
console), so it earns the discard branch's informed retry carrying that CI output. The discard
wording no longer claims "the previous fix cycle committed a fix" — that stopped being true of every
discard.

The revert itself is unchanged: the tree still goes back to the pre-fix HEAD, and `reset --hard`
still leaves untracked files where they are. That means a discard and uncommitted leftovers can be
set in one cycle — the earlier claim here that the two were mutually exclusive was wrong. When both
are set the discard wins, in `evaluate()` and in both loops' addenda, and the uncommitted retry
stays unspent because it was never granted.

**The revert is now said out loud.** It used to reach `error_detail` inside `cycles.jsonl` and
nothing else, so an operator watching a run saw five ordinary cycles while five fixes were being
thrown away. `_run_dev_fix()` reports the CI outcome, what became of the commit, and the rescue ref
it was pinned to — the log alone is enough to go read it. A passing check still says nothing; a line
per green fix would bury the one that matters.

**Order mattered, and it is why this landed after the reverted-fix fix.** Until a discarded fix's CI
output reached the next dispatch, a repeating tail meant only that `dev` was never told what
happened. target-repo plan 55 §PR 7 repeated one clippy failure across five review cycles
for exactly that reason, and it was fixable — a human added one type alias and the next run converged
9 → 1 → 0. Reading that as "unfixable" would have abandoned it. With the discard notice in place, an
unchanged tail means the role saw the failure and could not fix it.

**Not split on build-vs-test.** `ci_gate` sees an exit code, and telling a compile error from a
failing assertion means parsing a target repository's own build output. A fix round serves both — dev
gets the compiler error or the failing test and acts on either — so the gate never needs to know which
it has. The abort survives, after the budget: a skeleton that cannot be brought green in a couple of
rounds is an environment or plan problem, and the block reason now says the rounds were spent.

The dispatch carries the `ci` suffix in the `main` phase, which separates it from sync's own CI fix
(`sync` + `ci`, `final-preship` phase) without adding to the suffix vocabulary
`docs/plans/03-run-log-naming.md` pins.

## 3.107 Two separate questions before a merge — what the checks say, and whether GitHub will merge

`run_gh_review()`'s watch and `gh pr merge` read two DIFFERENT things, and this project used to ask
only the first before calling the second.

**What the checks say.** `run_gh_review()` classifies the checks present on the PR — its own
vocabulary says so: a gate with no integration installed reads `missing`, and the watch passes on
`ci=passing compliance=missing bugbot=missing`. It answers "of the checks I can SEE, do they pass".

**Whether GitHub will merge.** GitHub's merge rule reasons about the checks a ruleset REQUIRES,
whether or not their record exists yet. `gh pr view --json mergeStateStatus` is GitHub's own answer
to that question, on the PR's current head.

A required check that has not yet been CREATED is `missing` to the first question and `BLOCKED` to
the second, and both readings were correct about their own question — nothing was broken, the phase
simply never asked the second one. §3.109 removes that split as a standing property of the watch: once
the watch also knows what is required (§3.109's own reads), a `passing` this section's first question
answers is no longer accepted on its own — it is held, bounded, against the second question too. §3.109's
own extension states what the watch now does with that answer; this section keeps the two questions and
the incident that first separated them. Measured on target-repo PR #1522: review, scan,
`final_audit` and `ship_gate` all passed, the pre-merge push landed, the post-push watch passed, and
`gh pr merge` was refused with

```
GraphQL: Repository rule violations found
Required status check "changes" is expected.
```

That check reported SUCCESS minutes later — the push had created a commit and the merge ran before
the required check's record for it existed. `722c93c` closed the SYMPTOM: it taught
`is_merge_race_failure()` to recognize this exact refusal text and retry, re-entering `final_phase.
run_final_stage()`'s round loop (or, on `ship_plan.py`'s then single-shot tail, a bounded retry of the
merge call itself — a round re-entry there too since §3.124). That backstop stays — a merge attempted after
ANY wait can still race, since GitHub can create a required check between the last poll and the merge
call — but it only ever fires after `gh pr merge` has already been refused once.

**`final_phase.merge_state()` / `await_merge_readiness()` ask the second question before the merge is
attempted at all**, narrowing the window `722c93c` widened the retry for rather than replacing it.
`merge_state()` is `gh pr view <n> --json mergeStateStatus`, returning the status string or `None`
when `gh` cannot answer (a non-zero exit, unparsable output, an empty body, or a well-formed object
missing the key) — an unreadable state is "cannot tell", never "ready". `await_merge_readiness()`
polls that state, on a fixed `_MERGE_READINESS_POLL_SECONDS` (10s) interval, until it reads a settled
state or its budget (`merge_readiness_wait_s`, default 120s) runs out, returning the last state
observed and whether the wait ended on exhaustion.

`_PENDING_MERGE_STATES` names the two states that mean "GitHub has not settled this yet": `BLOCKED`,
a required check that has not reported, and `UNKNOWN`, GitHub still recomputing mergeability — which
is precisely what the pre-merge push just provoked. Every other value is a settled answer that time
does not improve: `DIRTY` is a real conflict, `UNSTABLE` is already mergeable with a non-required
check red, `BEHIND` needs a push rather than a wait.

**A pending state is waited on, never treated as a failure.** GitHub uses `BLOCKED` for both a
required check that has not reported yet (which resolves on its own, usually within seconds) and a
permanent condition such as an unfulfilled required review (which never will) — `mergeStateStatus`
alone cannot tell the two apart. So the wait always ends by attempting the merge regardless of which
one it was, with `is_merge_race_failure()` behind it as the backstop that already exists for a wait
that guessed wrong.

That backstop is what makes waiting safe; it is not a reason to skip the wait. It stands behind both
pending states equally, so it cannot be the thing that distinguishes them — the distinction is cost.
`UNKNOWN` resolves in seconds, so waiting spends two polls where returning immediately spends a whole
final-phase round (sync, ship gate, another bounded `gh-review` poll) out of a finite
`final_phase_rounds`.
A budget exhaustion is reported through `console.report()` (the unit path) or folded into the returned
reason (the document path) and the merge is attempted anyway — the wait narrows a race,
it must never become a second gate able to block a mergeable PR.

Both merge paths ask it: `run_final_stage()` calls it immediately before `squash_merge()`, on every
path rather than only when this round pushed a commit — a required check can be pending on a head an
EARLIER round pushed, or one `run_gh_review()`'s own fix committed. `ship_plan.
_merge_when_ready()` calls it too, before each `squash_merge()` attempt, with the PR
number threaded in from `run_ship_plan()`. The two call sites resolve `merge_readiness_wait_s` under
different scopes for a reason: the unit path reads `run_plan.merge_readiness_wait_s`, the document
path `ship_plan.merge_readiness_wait_s`, each re-resolved fresh at the call like every other cap. The
ship path resolves it against `repo_root` — the operator's own checkout — never against the ship
worktree `_merge_when_ready()` runs its `gh` calls in; a worktree carries no
`.reasona/reasona.yaml`, so resolving there would silently return the default whatever the operator
configured in `repo_root`.

## 3.108 One scheduler for every `job` value — fixed-int vs. live-resolver

§3.14.3 documents the fork this section removes: `run_plan()`'s `if job > 1:` sent a bare `job=1` call
down a second, sequential per-unit loop and reserved `_run_units_concurrently()` for `job > 1`. That
fork was itself the defect — the sequential loop carried its own copy of every per-unit decision
`_resolve_immediately()` already made (skip on an unshipped dependency, resume a shipped unit, report an
untracked open PR), so the two loops could silently drift apart the moment one of them gained a check the
other did not. `_process_unit()` was already shared (§3.14.3); only the scheduling shell around it was
not.

**The fix is deletion, not a merge.** `run_plan()` now calls `_run_units_concurrently()` unconditionally,
for every `job` value including `1` — the sequential loop, and the fork that chose between it and the
concurrent scheduler, are gone. `_shares_source_files()`'s B-3 guard (§ above) and every other
`_resolve_immediately()` check needed no new case for `job=1`: with the cap compared against the in-flight
count, a cap of 1 already keeps at most one unit in flight, so a source-file-sharing pair simply never has
a second candidate to conflict with — the "harmless because declaration order serializes" reasoning §
above states for `job=1` is superseded by this, the same cap doing double duty rather than a second
mechanism.

**Fixed argument, live resolver — the rule that replaces the fork.** Deleting the fork with no rule in its
place would have made every bare call site load-bearing on whatever `_run_units_concurrently()` happened
to do with the `job` it was handed. The rule: `run_plan(job=...)` takes `int | None`, and which one a
caller passes selects one of two branches inside `_run_units_concurrently()`.

- **Fixed-int branch.** `job=N` (an `int`) is a cap the scheduler uses verbatim and re-resolves nothing
  (a value below `1` is floored to `1` — the deleted fork gave `job<=1` that for free by routing it to the
  sequential loop). `run_plan`'s own bare-call default is `1`, so `run_plan(job=1)` — the shape every
  pre-existing test and library caller uses — keeps its promise: one unit at a time, whatever a
  `reasona.yaml`, an env var or a pin says.
- **Live-resolver branch.** `job=None` re-resolves the cap from `config_file.resolve_option()` at the top
  of every scheduling round — what `_run_units_concurrently()` did unconditionally before this section,
  and now does only here. `cli.py` passes `None`, not the `job` value `_resolved_options()` already
  resolved at startup: that startup resolution still runs, and still rejects a bad `--job` at launch
  rather than thirty minutes into a run, but its result is used only for validation and for the `--job`
  pin `_pin_option_flags()` sets — the pin, not the resolved value, is what reaches the live read through
  `config_file.option_pin()` (§3.100's `resolve_option()` account of that fallback).

An `int` is a caller who has decided; `None` is a caller who wants the operator to keep deciding. §3.100's
own `job` paragraph is corrected alongside this: `job` is one of `config_file.LIVE_OPTIONS`, but that no
longer means every `run_plan()` call re-reads it — only a call on the live-resolver branch does.

**One behaviour changes for a Python caller, deliberately.** An explicit `job=N` (`N > 1`) now becomes the
cap the run actually uses, where the deleted fork discarded it and ran `_run_units_concurrently()`'s own
live-read value instead. Nothing else about a run changes: `result.outcomes` still settles into a
pre-sized list indexed by the plan's own topological order (§3.14.3), so a `job=1` run's outcome order is
unchanged, cap-of-1 or not.

**A `job=1` unit now runs on a `ThreadPoolExecutor` worker, not the main thread.** Every `job>1` run
already had this property, including every CLI run that leaves `--job` at its default of 4 — a `job=1`
library call and a `run-plan --job 1` CLI run are the cases this section changes it for. An interrupt is
deferred to the pool's `shutdown(wait=True)` on the way out of `_run_units_concurrently()`'s `with`
block, same as any other worker-thread dispatch in this project.

## 3.109 What checks GitHub actually requires, asked once per watch

§3.107 narrowed the window between a required check reporting and a merge being attempted; it never asked
what "required" means for this branch — only `parse_ci()`'s own rollup, which can only say what checks are
PRESENT, never what the merge itself will enforce. `run_gh_review()` now asks the second question too,
once per call, beside the `active_gates()` read it sits next to: `watch.fetch_required_checks(owner, name,
branch, ...)` returns which context NAMES the merge requires and at what MULTIPLICITY — how many distinct
producers must each report one, for a name required through more than one mechanism or rule.

**Two sources, because a repository can configure either.** The rulesets source —
`GET repos/{owner}/{name}/rules/branches/{branch}`, PAGINATED and read to exhaustion with `gh api ...
--paginate --slurp` rather than `active_gates()`'s own per-page `--jq` shape, which cannot survive more
than one page intact — and the classic source, the `protection.required_status_checks` body of the
branch document `GET repos/{owner}/{name}/branches/{branch}`, one document with nothing to paginate
(§3.143). Reading only one would
silently restore the bug this section exists to close, for whichever repositories use the mechanism not
read; reading both costs one more remote call, made once per `run_gh_review()` call rather than once per
poll — a ruleset does not change mid-watch, the same reasoning `active_gates()` already applies to the
workflow list.

**How a response becomes a name and a multiplicity is normative in the plan, not restated here.**
`docs/plans/06-required-checks.md`'s "Classification and aggregation" table is the only definition: which
response shapes contribute an identity, how the two sources' identities combine (a union, never a sum or a
per-source maximum), and how a producer-less identity is absorbed into a same-named pinned one rather than
counted beside it. `fetch_required_checks()` is that table's executable form.

**`None` is a value, not a failure.** Unlike `active_gates()`, which raises when it cannot ask about a
gate, `fetch_required_checks()` returns `None` for a source it could not read — a genuine outage, a
body matching no known shape — and the caller falls back to today's behaviour: the
watch classifies exactly as it did before this section existed. The one exception is the rulesets
source's `403` naming the feature itself unavailable (a private, free-plan repository), which settles the
repository at an empty mapping and wins over a `None` from the classic source, because nothing can be
required where neither mechanism is even purchasable.

**The report.** `run_gh_review()` prints exactly one line about this per watch, beside `GitHub gates
active`: `gh-review: required checks -- ` followed by the required context names (a multiplicity above 1
spelled `name xN`), or `none` for a definite empty mapping. A `None` answer prints a different line
instead, never beside it — one watch emits exactly one of the two, so a run that merged without ever
knowing what its base branch required is not a silent gap in the log.

**This section asked the question and nothing more.** The mapping `fetch_required_checks()` returns had
no reader when this section was written — `classify()` and the merge path were exactly what they were
before it, and no verdict moved because of it. The extension below is that reader. What an operator's
`gh_unresolved: skip` means when it names a required check is a later section still.

### What the watch does with the answer, and the hold that closes §3.107's split

§3.107 named the split this removes: `run_gh_review()`'s watch answered what checks are PRESENT,
`gh pr merge` answered what the ruleset REQUIRES, and a `passing` from the first question reached
`classify()` without ever being checked against the second. `gh_review_watch.apply_required(snap,
required)` is that check — a post-processor `run_gh_review()` calls immediately after `apply_skips()`,
in the same pure-snapshot-transform shape, on every poll, with the mapping this section's own fetch
already resolved once per call.

**The synthetic `pending`.** `apply_required()` decides satisfaction by `docs/plans/06-required-checks.md`'s
"The satisfaction test" and by nothing beside it — a required NAME at multiplicity `k` is met when the
snapshot's `ci["contexts"]` carries at least `k` entries of that name whose `isRequired` answer is `true`,
whose outcome satisfies the merge, and whose PRODUCER identities are distinct — an unidentified producer
collapses every such entry to one, and that one contributes ONLY when no concrete producer identity exists
for the name at all; beside even a single concrete identity, it can never count as a second one. When a
required name is not met, an otherwise-`passing` rollup is
rewritten to `pending`, the unmet names are recorded in `ci["required_missing"]`, and `ci["required_hold"]`
is set — the marker that this `pending` is SYNTHETIC, never present on a rollup that already read `pending`
or `failing` on its own. Three cases leave the rollup untouched regardless: `ci["contexts_truncated"]` true
(a walk that could not be exhausted — §3.107's sibling sections' own page-cap residue, not every full
page), no `ci["contexts"]` key at all (presence cannot be evaluated), and any context entry with no
`required` key (a snapshot taken before the per-record `isRequired` field this project added).

**The hold's exits, and the bound that is `[key: required-wait]`'s own.** `docs/plans/06-required-checks.md`
PR 4 names three ways the hold itself ends; two more follow from the snapshot moving underneath it, because
`apply_required()` is a pure per-poll transform and the marker it synthesises is gone the moment the snapshot
stops being the shape that produced one. Five ways in total, and an end line names which of them it was —
the stall-budget exit being the one that prints none:

- **Record appearance.** A record now exists for every context that was missing one, so there is nothing
  left to synthesise. This is NOT a release: the snapshot keeps whatever it says on its own — `pending`
  from the real unfinished record, or `passing` once the satisfaction test is met — and the ordinary
  pending path takes over under the watch's stall budget, the same as any other unfinished check.
- **The hold's own bound is spent.** `REQUIRED_HOLD_SECONDS` (`gh_review.py`, 300s, a plain module
  constant beside `POST_PUSH_SETTLE_SECONDS` rather than a `config_file.py` key — `[key: required-wait]`'s
  decided (ii)) is measured from `head_first_seen_at`, the same clock the post-push settle window
  (§3.96 / the module docstring's "Matching the SHA is necessary but not sufficient" section) uses —
  re-seeded on an observed `head_sha` change, and again wherever a landed push zeroed it, because the
  required evidence this bound waits for cannot exist before the current head itself does. **It is paid
  once per observed HEAD, not once per re-seed:** a latch records that the head standing now has already
  spent it, so a push that landed no commit — which re-pins `last_pushed_sha` and restarts that shared
  clock without moving the head — leaves the hold spent rather than charging the same SHA a second full
  wait and a second start/end pair. Once spent, the state is rewritten back to `passing` on every poll
  for as long as the record stays absent, `classify()` proceeds, and the merge is attempted — once. GitHub
  refuses it while a required check has no record, and `final_phase.unmergeable_reason()` blocks the unit on
  that first refusal, naming the check, instead of re-entering on a refusal no round can change (§3.144). A
  record that exists but has not settled keeps the `MERGE_RACE_MARKERS` retry.
- **The watch's stall budget is spent first.** `run_gh_review()`'s existing stall branch, unchanged by
  this section: `passed=False` when `reached_terminal` is `False`, which `run_final_stage()` turns into
  `_blocked()` before any merge is attempted. This exit emits no end line of the hold's own — the watch's
  own stall report already says what happened.
- **The rollup stops being otherwise-passing.** `apply_required()` rewrites a `passing` rollup and no other,
  and none of the three untouched cases above, so an unrelated check turning the rollup `failing` mid-hold —
  or `ci["contexts_truncated"]` flipping true, which withdraws the "this record is absent" reading the hold
  rested on — leaves `ci["required_hold"]` unset while the awaited record is still missing.
  Nothing is released and no state is rewritten: the snapshot's own verdict stands and `classify()` takes it,
  ordinarily straight into a fix cycle for the check that went red. The end line therefore names the SNAPSHOT
  rather than an exit the hold chose — `ci=<state>`, `(contexts truncated)` when that is what withdrew the
  reading, and the names that still have no record — because reporting record appearance here would claim a
  confirmed record for a run that never had one, which is exactly what the runbook below reads the log for.
- **A new head is observed.** The bound is paid per observed HEAD (above), so a head arriving mid-hold — an
  external push to the PR branch, since this loop cannot push while a hold holds it — ends the hold on the
  head that is being replaced rather than letting the new head inherit its start line and its already-part-paid
  bound. What happens to the replacement head next depends on whether `last_pushed_sha` — the head THIS run's
  own push last confirmed, via `matching_polls > 0` — was ever actually observed before the replacement landed:
  if it was not (the pushed head had not yet been confirmed at all), the replacement is not yet distinguishable
  from ordinary propagation lag on the pushed head — the SHA pin is resolved before the hold machinery is ever
  allowed to run, so this head opens no hold of its own and reports no end line: it is held on the stale-head
  path (`_awaiting_verdict_for_push()`'s case 1) like any other non-matching poll, bounded by the watch's
  ordinary stall budget the same as any other unresolved poll. If it WAS — the pushed head had already been
  confirmed and a DIFFERENT head then displaced it — `run_gh_review()` detects the mismatch before any hold on
  the replacement head can open or release and returns a blocked/revalidation outcome immediately instead:
  simply repinning `last_pushed_sha` to
  the externally pushed head and continuing would risk carrying the merge past code this run's own local review
  and final audit never examined, and a required-check hold released on that head would announce a merge
  attempt that could never actually proceed, since nothing repins `last_pushed_sha` to an external push and
  every verdict stays pinned against the head this run pushed. The caller must revalidate the replacement head
  as a fresh run rather than have this one carry it forward.

**Reads `ci["required_hold"]` alone, never a proxy for it.** The release step — its own step in
`run_gh_review()`'s poll loop, reading `ci["required_hold"]` before `classify()` runs — never triggers on
`ci["required_missing"]` alone or on a bare `ci["state"] == "pending"`, both of which a genuine unfinished
required check also produces; reading either would turn a real pending or a real red required check into
`passing`; the false green the whole marker exists to prevent. `apply_required()` itself is never where
the release happens — it takes no clock and stays a pure snapshot transform.

**The operator lines.** `console.report()` prints exactly one start line when a hold begins —
`gh-review: required check hold -- waiting on ` followed by `ci["required_missing"]` — and at most one
end line when it ends, naming which of the exits above ended it, however many polls the hold
spanned. The stall-budget exit prints none of its own, since the watch's own stall report already
covers it. Without these lines the only operator-visible trace would be the generic
`gh-review: state changed -- ci=pending`, which does not say WHY the watch is not moving.

Per HOLD, not per watch: a watch that observes more than one head can pay more than one bound and
therefore print more than one pair, each start line closed by its own end line before the next start
line appears — the one exception being a final start line the stall-budget exit leaves open, above.
An operator reading a log that carries two pairs is reading two holds, not a repeated report of one:
`gh-review: required check hold ended -- head changed to <sha>` is the line that separates them.

**Record appearance counts as progress.** `gh_review._progress_signature()` fingerprints
`ci.get("required_hold")` and the identity of `ci["required_missing"]` beside `ci["state"]`/`head_sha`:
a synthetic required-missing `pending` becoming a REAL check record that is also `pending`, on an
unchanged head, would otherwise fingerprint identically across two polls and never reset
`last_progress` — a check that appears late would then be timed against a stall interval that started
before it existed.

**What this does not take.** `strict_required_status_checks_policy: true` (the measured ruleset) and
every other rule that refuses a merge without producing a check record — a required review, a required
deployment, a merge queue — stay owned by `await_merge_readiness()`/`is_merge_race_failure()` exactly as
before; this consults required STATUS CHECKS only. No `config_file.py` kill-switch was added either: the
failure mode a switch would insure against — a required check that never reports holding the unit
forever — is already closed by the bounded-release exit above, which degrades to today's behaviour
without an operator having to intervene.

### `gh_unresolved: skip` cannot force a required check green

§3.96 ("An external check that never answers, and who decides what that means") named `skip` the escape
hatch for a check broken outside this repository, and left one case unanswered: what happens when the
check `skip` is asked to forgive is one the merge REQUIRES. GitHub still refuses to merge a PR whose
required check is red, whatever this codebase decides, so `skip` rewriting the rollup to `passing` would
only buy a guaranteed refusal at the merge step — `apply_skips()` (§3.96, "An external check that never
answers, and who decides what that means") has no way to know that, since
it reads only what the snapshot's contexts show, never what the branch requires.

**`gh_review.required_among(ci, names)` is the check.** A plain membership test against `ci["required"]`
— the mapping this section's own fetch already records on every snapshot — over the names `skip` is
about to forgive, in the order given. Multiplicity never enters here: one required producer is enough to
make a check unskippable, so this asks only whether the NAME is required at all. An absent key, a `None`
answer (`[key: unreadable-required]`'s fallback), and an empty mapping all return no names — none of the
three is positive evidence that a check is required, and only positive evidence may block a run. This is
source-neutral by construction: `ci["required"]` already merged the rulesets and classic sources before
this function ever sees it, so a repository on either one reaches the same wall.

**Consulted before a name is ever appended to `skipped_checks`.** `run_gh_review()`'s `gh_unresolved ==
"skip"` branch calls it first: a required name among the ones about to be skipped ends the unit right
there, `GhReviewResult(passed=False, reason=...)` naming the check and saying no merge is possible while
it stays red — on this FIRST observation, not after `final_phase_rounds` more refusals that would
otherwise be misread as a merge race. No name reaches `skipped_checks` on this path, so `apply_skips()`
never runs on a required check and needs no change of its own.

**Shaped as a `blocked` unit outcome, never a raised exception**, the same shape every other refusal in
this watch takes (`unit_crash_outcome()` documents why an exception escaping a unit's future is the one
outcome this design avoids). `final_phase`'s existing `_blocked()` path is what turns the `passed=False`
result into that outcome — nothing in `orchestrate.py` or `final_phase.py` changed for this. Units that
do not depend on the blocked one still reach `shipped`; units that do are `skipped`, the existing
contract for a dependency that did not ship. That whole sentence is one assertion in
`tests/test_orchestrate.py`, driven through the real `run_final_stage()` rather than an injected tail:
`blocked` is also what `unit_crash_outcome()` reports for a unit that RAISED, so the status alone cannot
tell a returned refusal from an escaped exception — the refusal's own reason arriving intact is what
does.

**Re-decided per unit, never propagated.** The condition is read as TRANSIENT — a required check stuck
this way is nearly always a GitHub-side outage, which resolves with time on its own — so a later unit
reaching its own merge evaluates the same question fresh rather than inheriting an earlier unit's
verdict. `cycles_log.record_ci_event()` is deliberately not called for this: its ledger answers whether a
PR's green was a real green, and a refusal produces no green to explain — the blocked reason the run
report already carries is where this fact lives.

`ship_plan.run_ship_plan()` inherits this unchanged at each of its `run_gh_review()` call sites: the same
`passed=False` folds into the reason its own tail already reports, and no ship-path branch needs to know
why the watch refused.

### The external-validation runbook

Every acceptance test in `docs/plans/06-required-checks.md` runs against a stub — `<reasona-owner>/reasona`
cannot require a check at all, so nothing in this repository's own test suite can observe the behaviour
this section exists to produce. This runbook closes that gap on a real repository whose default branch
requires a status check. `target-repo`, the repository §Measured inputs was measured against,
dropped its `changes` requirement on 2026-09-09 and can no longer serve; the 2026-09-15 observation
(§3.143, §3.144) ran on a scratch public repository set up as step 2 describes.

1. **Prove the run about to be observed executes THIS revision.** reasona is an installed package
   operating against a target repository (§0.1), so a run can be driven by an older build and observe
   nothing while looking like a clean result. Reinstall from a checkout synced to the merged trunk
   (`docs/INSTALL.md` §0's `uv pip install -e .`), then confirm the module the interpreter actually loads
   carries this section's code:
   `python -c "from reasona import gh_review_watch as w; print(w.__file__); assert hasattr(w, 'apply_required')"`.
   That assertion is a post-condition, not a version pin — it fails on any build predating this change and
   needs no edit when the version number moves.
2. **The target requires a status check nothing else posts.** A public repository (rulesets need no paid
   plan there) with no workflows, and a default-branch ruleset whose only rule is `required_status_checks`
   naming one context — `changes` below — with no bypass actor. Confirm the read `fetch_required_checks()`
   itself makes:

   ```
   gh api repos/<owner>/<repo>/rules/branches/main --paginate --slurp
   ```

   It must name that context. A `200 []` means no ruleset targets the branch, and the observation is void
   rather than negative — the run about to be watched requires nothing, so it can show nothing.
3. **The classic source reads, and contributes nothing:**

   ```
   gh api repos/<owner>/<repo>/branches/main --jq .protection.required_status_checks
   ```

   The expected answer carries empty `checks` and `contexts` — the branch has no classic protection, so
   the rulesets source's `changes` stands on its own. Any failure here is the unreadable row, and an
   unreadable source makes the whole answer `None`. The branch document answers any reader, so this step
   does not depend on the token's admin right (§3.143).
4. **A record that appears late.** Ship a scratch plan (`reasona ship-plan docs/plans/<plan>.md`). The run
   log carries `gh-review: required checks -- changes`, the hold's start line naming the context, and
   `ci=pending` on the empty rollup instead of a terminal verdict. Post the status on the PR head
   (`gh api -X POST repos/<owner>/<repo>/statuses/<sha> -f state=success -f context=changes`): the hold's
   end line reads `record appearance for changes`, and the PR merges.
5. **A record that never appears.** Ship a second plan and post nothing. The hold ends on its 300s bound,
   the one merge attempt that follows is refused, and the run ends on that refusal with a reason naming
   `changes` (§3.144) — no re-entered rounds.
6. `[key: external-validation]` decides who runs this, when, and what happens if it fails: the operator
   who runs it records the result as a comment on the tracking issue this PR's own `/gh-pr` run opened
   (`gh issue comment <N> --repo <reasona-owner>/reasona --body-file -`); a contradicted observation opens
   a new plan against the same cause rather than reverting a green tree.

## 3.110 A resumed unit now meets the current base before review, not at ship

**Raised by the operator**, from a scenario the pipeline reproduces exactly: `run-plan` starts on
main's plan, a PR unit fails, the operator revises the plan and pushes it, re-runs `run-plan` -- and
the unit fails the same way, because nothing in the dev→review loop ever went back to `origin` for
what had changed since.

The general shape is broader than the plan document. A fresh unit meets `base` for free: its
worktree is cut from `origin/main` at that moment. A resumed one never does --
`worktree.ensure_unit_worktree()` returns an existing directory untouched (deliberately: recreating
it would discard the cycle-0/review work already there), and a failed unit's worktree is kept on
purpose. So the tree is frozen at whatever `base` pointed at when the run that created it started,
and every hour the operator spent fixing what stopped that run is an hour `base` moved without it.

**Where the conflict used to surface.** At the ship stage's own pre-ship sync -- the first fetch in
the unit's life. A substantive resolution there costs `ledger.clear_progress()` and a full
re-review (§3.14.4), because review never saw the code the resolution wrote.

**The fix.** `_process_unit()` runs `final_phase.run_sync_cycle()` once, before cycle-0, for a unit
that is resuming into a worktree it did not cut this run (the directory already existed). Same function, same conflict-fix loop, same budget -- what changes is only when it runs.
At this point a substantive resolution costs nothing: a review is about to run over the merged tree
anyway, so there is no `clear_progress()` and no forced re-review.

Three properties are load-bearing:

- **Never a block.** The operator is re-running BECAUSE the unit stopped; refusing it a second time
  over a conflict leaves nowhere to go. A non-`ok` sync is reported and the unit proceeds exactly as
  it does today, with the ship stage's own sync as the backstop. The one exception is `stopped` --
  a `reasona stop` honored inside the sync's own fix loop, which is not a failure at all.
- **One budget.** The sync spends `unit_budget`, the same `FixBudget` cycle-0 and review/scan share,
  loaded once from the ledger at the top of the unit and written back through `_persist_budget()`
  right after the sync -- `run_pr_cycle()` prefers the ledger's `progress` over a carried budget for
  a resumed unit, so an unpersisted spend would vanish the moment review started.
- **Not on `--restart`, not in resume-merge mode.** A restart starts every unit over from cycle-0
  and has no interrupted state to reconcile; a resume-merge unit (§3.24) runs no review this could
  inform and syncs in its final stage regardless.

The dispatches name under `phase="main"` rather than `run_sync_cycle()`'s default `final-preship` --
the new `phase` parameter exists for exactly that, since naming a conflict fix `final-preship` would
claim a stage the unit has not reached (docs/plans/03-run-log-naming.md's field table).

## 3.111 --restart became a preparation step, not a run mode

**Raised by the operator**, from the shape of the flag rather than an incident: "restart 의 목적이
이미 완료된 pr 은 건너뛰고 남은 pr 들을 처음부터 하는 건데, 그런 거면 그냥 모든 워크트리를 모두
삭제하고 처음부터 출발하면 origin 에 이미 병합된 pr 은 건너뛰고 그다음부터 자동으로 개발을
시작하지 않나."

That is exactly right, and exactly what the flag could not do. `--restart` cleared the ledger and
then ran with `resume=False` — and BOTH sources of "this unit already merged" were read only when
that flag was on: the ledger's own `shipped` record (just cleared) and the one-per-run
`gh pr list --state merged` sweep (`merged_pr_titles = ... if resume else {}`). So the flag blinded
itself to the very fact it needed. Traced on a plan with PR 1–3 merged and PR 4 stopped, `--restart`
would re-cut PR 1's worktree from a `main` that already contained PR 1, hand cycle-0 a tree where its
own work was already done, and — since a merged PR is not an open one — miss it in
`find_duplicate_pr()` and open a second PR for it. PR 4, the only unit the operator wanted, is reached
only if all three of those re-runs happen to pass; `_blocking_dependency()` settles a dependent as
`skipped` the moment one does not.

**The fix is a change of category.** `--restart` is no longer a mode the run is in; it is a step that
happens before the run, and the run itself then takes the ordinary resume path.

`orchestrate.restart_units()` discards every unit of the plan that has not shipped, in all three
places a unit's state lives — the open PR on GitHub (closed, its branch deleted), the local worktree
and branch, and the ledger plus the warmed sessions beside it. `cli.py` then calls `run_plan(resume=
True)` like any other invocation, and the merged-PR skip the operator was counting on simply works.

Four properties are deliberate:

- **A shipped unit is not touched at all.** Its ledger record is the cheap half of "already merged"
  and costs nothing to keep; clearing it, as the flag used to, leaves an unreachable `gh` as a single
  point of failure for that judgment.
- **All three places, or none of them.** A unit whose PR cannot be closed is left entirely alone.
  Wiping the local half while the PR stays open produces exactly the state `_open_pr_blocker()`
  refuses to guess about, and takes away the worktree that was the operator's way back. One unit
  failing that way does not abandon the others.
- **The branch goes with the PR.** The re-run develops the same unit under the same branch name from
  a fresh cut; a surviving remote branch still carrying the discarded commits would make that unit's
  first push a non-fast-forward, and this project never force-pushes a unit branch.
- **Scoped by `--until-pr`.** That flag names the closure the run will execute. Discarding a worktree
  or closing a PR outside it is destroying work the operator did not ask about. (`ledger.
  reset_allowances()` stays plan-wide: an allowance is not work a unit can lose.)

Logs are not part of this. `run_artifacts.rotate()` already moves each superseded dispatch file to
`.prev<N>` as the re-run reaches it — that module's own docstring names `--restart` as one of the two
cases it exists for.

**`resume=False` is gone.** It was the last thing that made "does this run use the ledger" a
question, and with `--restart` no longer asking it, nothing did. The parameter and every branch it
gated are removed from `run_plan()`, `_run_units_concurrently()`, `_process_unit()`,
`_persist_budget()` and `pr_cycle.run_pr_cycle()` (where the `plan_name` it was always paired with
now decides alone). Three defects went with it rather than being fixed: a `--restart` run recorded
nothing in the ledger, so an interruption inside one left no way to resume it; the final phase was
handed `plan_name=None`, which silently disabled every `reasona stop` seam below the scheduler; and
every PR it opened carried a `plan `none` -- PR <n>` body reference instead of a real one. The
readers of that last one stay (`body_has_reference_for_index()`, the `none` arm of
`_match_unit_pr()`) -- PRs written while it was live are still on GitHub, and identity matching has
to keep reading them.

## 3.112 A fail-fast CI chain costs one fix round per layer, and cycle-0 had two

**Reported by the operator's `56-dev` session, with the dispatch prompts counted.** Plan 56 PR-10's
cycle-0 spent both of its fix rounds and blocked. What was still failing at that point was a clippy
`type_complexity` and a test fixture error — and neither had ever been put in front of dev. Round 1's
prompt carried a rustfmt failure (a line length); round 2's carried another rustfmt failure (import
ordering). Each was fixed correctly. `make ci-fast` runs fmt → clippy → test and stops at the first
failure, so until fmt was clean, nothing behind it could be seen. Four rounds were needed; the
allowance was two. The report reads as "dev could not fix it"; what happened is that dev was never
shown it.

dev itself said so, in round 1's own output: *"CI가 첫 실패 지점에서 멈추는 방식이므로, fmt 뒤에
clippy/test 등 다른 게이트가 대기하고 있을 수 있다"* — which is `build_ci_fix_prompt()`'s
`_FAIL_FAST_NOTE` being read back. The informational half of this was already in place (§3.65's own
measurement, issue #36). The mechanical half was not.

**Two independent things were wrong, and both already had their fix written.**

### The formatter was switched off at two of three call sites

`ci_gate._apply_formatter()` exists for exactly this failure (plan 55: `fmt-check` caused 6 of 17
reverts, the single largest cause of discarded work and the only one a COMMAND rather than judgment
can clear). It runs only `if format_command and pre_fix_head` — and `pre_fix_head` answers two
questions at once: what a failure reverts to, and whether this dispatch committed something of its
own to amend. Two of the three `run_fast()` call sites have nothing they could revert to (cycle-0 IS
a unit's first commit; a sync's only earlier state is the unresolved conflict itself), so both passed
`None` — and silently lost the formatter with it.

`ci_gate.Revert` separates them. `pre_fix_head` stays the sha the dispatch started from, and
`revert=Revert.NEVER` says only that a failure keeps the work. Cycle-0 and the sync gate now pass a
real baseline plus the configured `ci: format:` command, so a formatting break is absorbed before
the gate ever reports it, rather than costing a round and hiding the layer behind it.

§3.115 went one step further: `run_fast()` no longer reverts at all, `Revert` went with it, and
throwing work away is the caller's explicit `ci_gate.discard()`.

### The cap counted rounds, when the cost is layers

`cycle0_cycles: 2` was inherited from a module constant, with the reasoning that a skeleton which
cannot be brought green in a couple of rounds is an environment or plan problem. Its own comment
already recorded the doubt: *"on a workspace where one compile error hides the next, two is
measurably short."* Raised to 6 — the deepest chain measured in that repository (fmt → clippy →
check-test-groups → test), with the formatter now absorbing the first and the remainder leaving
headroom for a fix that reveals a second problem inside one layer.

Deliberately NOT raised to `total_fix_cycles`, which is how `final_phase_rounds` was handled (§3.14.8's
neighbour). That cap runs when the shared pool is nearly spent, so it can never bind first. Cycle-0
runs when the pool is untouched, and a cap equal to it would let one unbuildable skeleton consume
every fix round review and scan were going to need. `ci_gate.is_repeat_failure()` is what ends an
unproductive loop here; this number is the backstop for the case it cannot see — a failure whose
output changes every round.

### The other two budgeted CI loops had it too

Raised in the same session, once the shape was named: cycle-0 is not the only stage that pays for a
CI-fix loop out of a stage allowance. §3.71's own summary already groups them — *"all three budgeted
CI loops — cycle-0's, sync's, and the pre-PR gate's"*. `sync_cycles` and `ship_cycles` were both 3,
and both pay for TWO things out of that one number:

| stage | the other consumer | the CI loop | chain |
|---|---|---|---|
| `sync` | a merge-conflict resolution | the gate over that resolution | `ci: fast:` |
| `ship` | a ship-gate acceptance fix | the pre-PR full gate | `ci: full:` — the deepest of the three |

So one conflict resolution left two rounds for a four-layer chain, which is the measured cycle-0
arithmetic exactly. Both raised to 6 alongside it, so the widening leaves room for the CI half rather
than making the two consumers compete for it. Neither was raised on a measurement of its own — the
mechanism is identical and the arithmetic is not a matter of opinion, but if one of them is ever seen
binding, that observation is what should set its number.

`total_fix_cycles` (16) is what keeps this safe. Raising a stage cap does not raise what a unit can
spend; it changes which stage is allowed to spend the shared pool. Every stage cap is a shape hint,
and that one is the ceiling.

**The measurement deferred to the run log, which was not printing it.** Asked whether to revert the
`sync`/`ship` widening or run it and watch, the operator chose to watch — and that observation was
blind for exactly those two stages. Of the five loops that spend a stage allowance, cycle-0's and the
pre-PR gate's each built `(<stage> n/cap, total n/cap)` inline; the sync conflict loop, the sync CI
loop and the ship-gate acceptance loop printed a bare cycle number. `FixBudget.position()` is now the
one spelling, on the type that holds the counters, and all five print it. A cap nobody can see reached
is a cap nobody can judge. (`can_spend()`'s own six-pair cap map collapsed onto the same
`_STAGE_DEFAULTS` table in the process, rather than `position()` becoming a seventh copy of it.)

**This diverges `sync`/`ship` from dev-ralf's `budget.py`**, which `tests/test_cycle_gate.py` pins
precisely so a drift cannot happen quietly (§3.14.6 records the one that did). The divergence is on
the merits: the caps no longer mean the same thing in the two projects. Read from that project's own
source, `worker.md` spends `sync` once per conflict dispatch and `ship` once per failing acceptance
criterion — neither of reasona's two budgeted CI-fix loops exists there, and `gh_pr.run_gh_pr()`'s own
`budget=None` default IS dev-ralf's behaviour (block on the first pre-PR CI failure). The test now
pins 6 with that reasoning written beside it rather than exempting the two keys, so if dev-ralf adds
either loop, this is where the conversation starts.

### The fourth dispatch point

Asked immediately afterwards, by the operator: does this mean the failure cannot recur? Auditing every
gate that follows a dev fix found one more site, missed by the sweep above the same way §3.40's own
`ci.doc` sweep missed this exact stage — `run_final_audit()`'s fix gate passed no `format_command`.
Its allowance (`final_cycles`) is shared with the audit rounds themselves, so a formatting break there
cost a round twice over. Fixed with the rest.

The five gates that follow a dev fix now all format first: review, scan, cycle-0, sync, and the final
audit. Two paths deliberately do not, and neither can hide a layer:

- `run_full()`, the pre-PR gate. Every fix that reached the tree by then came through one of the five.
- `run_ship_cycle()`'s acceptance fix, which runs no CI gate at all — it re-evaluates the acceptance
  criteria. A formatting break it introduces surfaces at `run_full()` immediately after.

And `/gh-review`'s own fix commits are verified by GitHub's CI, not a local gate, so nothing here
applies to them.

### What was declined

Running the gates separately and collecting every failure into one round (the reporting session's own
first proposal) would need reasona to know the target repository's gate decomposition — a new config
surface, and a guess about a project's build graph. The fixes above cover the measured case: the
formatter removes the layer that accounted for both wasted rounds, and the caps cover the rest.
Worth revisiting only if a run is measured hitting 6.

## 3.113 Recurrence keys under-report in theory and not in practice (investigation closed, negative)

**Opened on a counting mismatch, closed on the finding text.** The operator's `56-dev` session,
watching plan 56 PR-10's review loop go 8 → 2 → 2 → 4 → 2 → clean, pulled the MUST_FIX headers out of
the raw reviewer output and laid them out by symbol. Four locations recurred across cycles; the
ledger's `RecurrenceTracker.survived` held two keys. The hypothesis was that `Finding.key()` carries
`file:line`, so a fix shifting lines would make the same finding read as new — biased exactly against
detecting recurrence, since a fix always shifts lines.

That hypothesis is wrong, and the source says so: `key()` is
`sha256(path ‖ symbol ‖ normalized(contract or note))`, and its own docstring records that line
numbers are excluded *"on purpose -- a fix commit shifts them, and doing otherwise makes recurrence
detection spuriously blind."*

**The replacement hypothesis was mine, and it was also wrong.** `key()` folds in the contract TEXT,
normalized only for whitespace and case. Reviewers are nondeterministic, so a reviewer re-finding one
defect next cycle rarely writes a byte-identical contract line — and this repository has already met
that exact failure once and fixed it elsewhere: `convergent_keys()` groups by `Finding.location()`
(`path::symbol`) precisely because *"grouping by `key()` would demand near-verbatim wording agreement
between models that essentially never produce it."* Cross-REVIEWER agreement moved to `location()`;
cross-CYCLE recurrence still uses `key()`. The mechanism is real.

The evidence is not. Reading the contract text of all four rows closed every one of them:

| rows | why the keys differ |
|---|---|
| `LegChainPrefix::advance` c6/c7 | two different defects — a replayed `window_ordinal` vs. a skipped-ordinal gap. The c7 reviewer confirms c6's fix landed, in the same output |
| `dispatch_scanner` c5/c7 | two different defects — a live-entry snapshot missing from a rejection callback vs. a `NoSeed` bypass label misclassifying `(Some(seed), None)` |
| `handle_effect_windowed_with_prompt` c5/c8 | the c8 defect could not exist until c5's fix created the argument a trait's default implementation then silently drops |
| `part_completion_order_…` c5/c6 | genuinely the same — counted, as designed |

**Not one instance of under-reporting.** Every split key was a correct discrimination. A function with
several defect surfaces yields one per cycle as each fix exposes the next, and that is convergence,
not recurrence — `key()` including the description is what tells the two apart.

**So nothing changed.** Three options were weighed and all declined:

- Moving recurrence to `location()` would turn the `advance` sequence into a false recurrence and
  escalate — or fail — a unit that was converging. The cross-reviewer argument does not transfer:
  two reviewers in ONE cycle read the same code, while between cycles the code has actually changed.
- Splitting the two levels (location repetition escalates, key survival fails) is safer but would
  still have spent an escalation here for nothing.
- Reporting location-level repetition in the fix prompt only, changing no gate, was the last
  candidate. It carries a cost of its own: telling dev a function has been flagged before invites a
  diff outside the findings' own files, and `recheck_route()` promotes exactly that to a FULL
  re-review.

Recorded rather than dropped, because the mechanism outlives the negative result: if an instance is
ever measured — the same defect, same words, missed — the fix is one of the three above and this is
the evidence it has to beat.

**Two axes the model has no representation for**, both surfaced by the same investigation, both left
alone:

- **Same failure mode, different mechanism.** The `handle_effect_windowed_with_prompt` findings state
  nearly identical consequences ("each window restarts from `H(0)` and can hit another stream's
  same-window entry") from unrelated causes. Neither key nor location expresses it, and expressing it
  would need a structured "consequence" field reviewers do not emit.
- **Severity reversal at an unchanged site.** `lib.rs:432` was LOW and record-only at c7, HIGH at c8,
  with the code at that line untouched between them (c5 had a MEDIUM on the same subject at
  `lib.rs:414`). An ADVISORY finding never enters `must_fix`, so `record_cycle()` never sees it and
  the later MUST_FIX starts at `survived = 0`. That is not obviously wrong — c5's fix changed what
  that default implementation dropped, so the raised severity may be the code's context changing
  rather than a reviewer changing its mind. Telling those two apart is a reviewer-quality question,
  which `disposition_basis` (§3.49) is the existing instrument for, not a gate question.

## 3.114 A dispatch that exits on its own takes its process group with it

project-e plan 56 PR-7's bugbot agent started 22 load-test loops and exited normally. The loops held the host
at 100% CPU until an operator killed them by hand. `runner.run()` already started every agent in its
own session so that `killpg(child.pid)` could reach grandchildren — but only the timeout branch ever
called it. A child that finished inside its budget left everything it started running.

**Every path now ends with the group reaped.** After a normal exit, `_kill_tree(pid, _Leader.REAPED)`
sends SIGTERM to the group, waits up to `_KILL_GRACE` for it to empty, then sends SIGKILL. An empty
group — the ordinary case — costs one failed `killpg` and nothing else.

**The reaped pid is never signalled.** The timeout path falls back to `os.kill(pid)` when the group
cannot be signalled, which is safe there because the child is still running. After the child has been
waited, its pid is free for the OS to hand to an unrelated process, so a `REAPED` leader skips that
fallback. The group id carries no such risk: it stays reserved while any member still carries it.

**What this does not reach.** A descendant that leaves the group — `setsid`, a daemonizing double
fork — is outside `killpg`'s reach, and finding it would need per-dispatch process accounting (a
cgroup), which macOS does not offer. The trade in the other direction is deliberate: a helper started
to outlive the dispatch, such as a build daemon, is killed too and starts again on its next use. The
dispatch is the unit of cleanup.

## 3.115 A fix that fails CI is repaired on top, not thrown away

project-e plan 56 PR-10's review fix c4 failed one test assertion. The fix gate reverted the whole fix,
`cycle_gate.evaluate()` granted its one informed retry, that retry was discarded too, and the unit
failed with eight MUST_FIX findings open. An operator cherry-picked c4 back from the rescue ref,
corrected the one assertion, and the findings fell from eight to two. PR-7 had the same shape: a
single clippy lint discarded a whole fix, and the next review re-read the pre-fix code and repeated
its findings.

Cycle-0 and the sync gate already did the opposite — keep the work, hand dev the CI output, re-run
(§3.112) — because their earlier state was worse than the failure. The review, scan and final-audit
fix gate was the one place with an earlier state to fall back to, and it fell back on the first red
run. But a fix that fails one assertion is nearly all of a correct one; the pre-fix tree is further
from done than the failing fix is.

**The gate judges; the caller decides.** `ci_gate.run_fast()` no longer reverts anything — it returns
the verdict and leaves the tree alone. `ci_gate.discard()` is the revert, carrying every guard it
used to have: a FAIL only, never an UNKNOWN; the work pinned under `refs/discarded/` first; the full
output written beside the dispatch log. `ci_gate.Revert` is gone — with no revert inside the gate
there is no policy left for it to carry, and cycle-0 and the sync gate simply never call `discard()`.

**Repair rounds come first.** `pr_cycle._run_dev_fix()` hands a FAIL to `ci_fix.run_rounds()`, the
loop cycle-0, sync and the pre-PR gate already share. It dispatches dev with `DEV_FIX_CI_LEAD` and
the CI output, on top of the fix, and re-runs the gate. The rounds were paid by the stage whose
findings the fix answered (`review`, `scan`, `final`); §3.118 moved them to `total_fix_cycles` alone,
capped per fix by `ci_repair_rounds`. Only a fix
still failing when they stop — the allowance is spent, or the failure came back byte-identical
(`ci_gate.is_repeat_failure()`) — is discarded, and `evaluate()`'s existing discard branch then
grants its one retry from the pre-fix tree.

**Each round is its own dispatch.** Rounds share the fix's cycle number, so they carry an ordinal
suffix, `ci<n>` (`main-c3-dev-ci1-…`), distinct from cycle-0's bare `ci`, whose round IS its cycle.
They come back on `RoleRunResult.ci_fix_rounds`, and each loop logs them to `cycles_log` beside the
fix.

**What it costs.** A cycle that used to end in one revert can now spend several rounds of its
stage's cap before the next review. A failure whose output changes on every run — a duration or a
temp path in the tail — never reads as a repeat and runs until the cap, the same under-report
`is_repeat_failure()` documents for every other loop. A timeout earns no round, exactly as it
earned no revert.

## 3.116 What a fix leaves uncommitted goes into its commit

project-e plan 56 PR 2: a fix committed part of its work and left an edit in the worktree. The CI gate
reads the working tree, so it judged the edit; a push carries only commits, so the remote never got
it, and an operator committed it by hand. The named retry (`cycle_gate.evaluate()`'s
`last_fix_uncommitted`) covered only a fix that committed nothing at all — a fix that committed some
of its work and left the rest was never checked.

**Folded before anything reads the tree.** `ci_gate.fold_uncommitted()` amends everything git does
not ignore into the commit the dispatch made. It is the add-and-amend `_apply_formatter()` already
performed — which had been folding a fix's leftovers too, silently and only where a formatter was
configured — now its own step. `run_fast()` runs it first, so every gate (the fix gate, its repair
rounds, cycle-0, sync) judges the tree that ships. `_run_dev_fix()` runs it as well, before it
classifies the change and reporting which files it folded, because a unit with no CI gate configured
still pushes only commits. The pre-PR repair rounds run it after each dispatch, since `run_full()`
has none.

**Everything not ignored, not only the manifest's files.** A new file the plan never named is more
often part of the fix than scratch. Scratch that gets folded meets compliance and a FULL re-review
before any merge; a needed file left out surfaces only on the remote, where nothing reasona runs can
reach it. The two errors are not equally priced, so the fold takes the cheaper one.

**Only onto a commit the fix made.** A fix that committed nothing keeps its named retry, where the
role decides what belongs to its fix; committing on its behalf would take that decision away.

**One refusal before the push.** `run_gh_pr()` refuses to open a PR while the worktree still holds
uncommitted work, naming the files. With every gate folding, this fires only for work that reached
no commit at all — a fix that committed nothing, followed by a review that passed.

**The gh-review fix too.** `gh_review`'s fix dispatches push straight to the open PR's branch with
no gate of their own, so `_dispatch_fix_and_push()` folds right before the push. A fix there that
committed nothing gets the same treatment as above, and the files it left out of the push are
reported by name.

## 3.117 Every CI round leaves a trace

Asked to measure the three CI-fix loops after target-repo plan 56, the operator's session
could answer one question of three. Two gaps, both in what the loops wrote down:

- **An absorbed formatting failure was invisible.** `CiRun.formatted` was set on every gate and read
  by nothing, though its own comment said it existed so an operator could see a round saved.
  Formatting failures fell to zero across 30 dispatches, and no log could say which gate took them.
  `ci_fix.note_formatted()` now prints one line when the formatter amended the commit — on each loop's
  first gate, and inside `ci_fix.run_rounds()` for every rerun.
- **Two loops never wrote to `cycles_log`.** Cycle-0's CI-fix rounds and the pre-PR full-CI rounds
  dispatched dev and recorded nothing, so `cycle0_cycles` and `ship_cycles` spend could not be read
  back from a run. Each round is now recorded under its own stage (`cycle0`, `ship`) and round
  number, the way the sync loop's rounds already were.

## 3.118 CI repair rounds get their own cap

§3.115 charged a fix gate's repair rounds to the stage whose findings the fix answered. That made one
number mean two things: `review_cycles` counted review cycles and CI repairs together, so a unit
whose fixes kept failing CI could spend its review allowance on repairs and then fail the next
finding for budget. A repair round is not another attempt at a finding — it is the same fix, made
to pass CI, and it is still a dev dispatch that costs a model call.

**Charged to the total alone, capped per fix.** `ci_repair_rounds` (default 4) bounds the repair
rounds one fix may spend, and each is paid from `total_fix_cycles` and from no stage.
`ci_fix.run_rounds(stage=None, max_rounds=…)` is that mode. Cycle-0, sync and the pre-PR gate keep
paying their own stage caps, which were sized for exactly their CI loops (§3.112). The console reads
`(ci repair n/4, total n/20)`.

**Why 4.** Once `ci.format` absorbs the mechanical layers — rustfmt, and where configured
`clippy --fix` — a repair faces the rest of a fail-fast chain: a lint no formatter fixes, then a
test. Two layers, plus headroom for a round that exposes a second problem inside one.

**The total moved with it.** `total_fix_cycles` 16 → 20, and `final_phase_rounds` with it, since that
backstop is pinned equal to the total so it can never bind first. Across 68 target-repo
units (plans 53–56) the total's median was 4, p90 9 and maximum 14 — the heaviest carrying seven CI
discards, each of which now becomes repair rounds. dev-ralf's `TOTAL_FIX_BUDGET` stays 16; the
parity test records the divergence rather than exempting it.

**Three stage defaults moved on the same data**, none of them because of repair rounds, which no
longer touch a stage cap:

| Key | Was | Now | Measured (median / p90 / max) |
|---|---|---|---|
| `review_cycles` | 8 | 10 | 1 / 3 / 8 — two units reached the cap |
| `final_cycles` | 6 | 10 | 2 / 5 / 6 — two units reached the default; project-e already ran 10 by hand |
| `escalations` | 3 | 5 | — project-e already ran 5 by hand |

`scan_cycles` stays 8 (1 / 4 / 4). Review keeps the old "window plus escalations lands exactly on the
cap" worst case (5 + 5 = 10); scan, at 8, now binds two cycles before the last escalations could,
which the per-PR escalation pool tolerates. dev-ralf's `STAGE_CAPS` stay 8/8/6, and the parity test
records the review and final divergence.

## 3.119 A resumed unit is judged against the plan as it reads now

Resuming compared nothing about a unit with the plan it resumed under, so a plan edited between two
runs reached a unit only through whatever happened to re-read it. Three places did not:

- **Resume-merge trusted a PR opened under the old contract.** A known `pr_url` skips review and scan
  (§3.24) because they passed. After the plan rewrote the unit's section they had passed a different
  contract, and nothing on the ship path reads the section — `final_audit` audits the diff.
  `_process_unit()` now compares the checkpoint's `manifest_fingerprint` with the unit as the plan
  states it. On a mismatch the unit is reviewed again, and `gh_pr` reuses the open PR through the
  ledger.
- **Review and scan resumed where they stood.** A unit stopped inside scan resumed into scan, past a
  review of the old section. `run_pr_cycle()` now restarts review, FULL, when the fingerprint
  differs. The spend and the cycle numbering carry over. `_manifest_changed()` is the one predicate
  behind this, the check above, and the recurrence reset that already keyed on the fingerprint.
- **`ship_gate` ran the criteria the unit started with.** Cycle-0 wrote
  `.reasona/acceptance-<stage>.json`, and a resumed unit never runs cycle-0 again. `_process_unit()`
  now writes it on every run from the plan as it reads now, so a criterion removed from the plan
  stops gating and one added starts.

A checkpoint written before fingerprinting reads as unchanged, as the recurrence reset already
treats it. The fingerprint covers `files:` and the section prose, not `acceptance:`: a criteria
change reaches the gate through the rewritten file and needs no re-review.

## 3.120 The final audit is owed on a fix an earlier run paid for

`should_run_final_audit()` read "this unit needed a fix" off `budget.total_used`. Two things empty
that budget without undoing the fix. `ledger.reset_allowances()` returns it at the top of every
re-run, and a resume-merge unit's ship stage starts on a fresh one (§3.24). The ship stage opens the
PR before the final phase runs, so an open PR says nothing about the audit: a unit that took review
fixes, stopped in gh-review and was resumed reached the merge unaudited. Found reading the code for
the run-plan flow chart, not in a run.

`reset_allowances()` now leaves `needed_fix` behind when the budget it drops had spent a fix, and
the trigger reads it through `ledger.needed_fix()` beside this run's own budget. The budget still
bounds one invocation; only the fact that a fix happened outlives it. `final_audit_clean_sha` still
skips an audit already passed at the same HEAD.

## 3.121 reasona's own state is never part of a fix

`ci_gate.fold_uncommitted()` amends everything git does not ignore (§3.116), and reasona writes its
own state into every unit worktree: the synced `.reasona/reasona.yaml` copy, and at the time also
`acceptance-<stage>.json` (which §3.146 later moved out of the worktree). Nothing in reasona makes sure `.reasona/` is ignored; that was left to
the target repository's `.gitignore`. In a repository that does not ignore it, the fold put those
files into a fix commit, and `run_gh_pr()` refused a PR over them. Both now leave `.reasona/` out by
pathspec (`ci_gate._OWN_STATE_EXCLUDE`), in `fold_uncommitted()` and in `pr_cycle._uncommitted_paths()`,
which the PR refusal and the named retry read.

**ship-plan's fix role commits its own work.** Its doc adapter commits exactly the ship-set and checks
that the commit carries nothing else. The gh-review fold (§3.116) ran after that check and could
amend the commit it had passed. `run_gh_review(fix_commit=FixCommit.ROLE)` turns the fold off, and
ship-plan passes it on every watch (this section named two of three; §3.124 closes the third).

**The tests hide the machine's git config.** A global excludes file can ignore `.reasona/` — the one
on the machine this was written on does — and let a test about a repository that does not ignore it
pass without the fix. The `no_global_gitignore` fixture points `GIT_CONFIG_GLOBAL` and
`XDG_CONFIG_HOME` at an empty temp directory for those tests.

**Not changed:** `ci_gate.changed_files()`, which picks `ci.fast` over `ci.doc`, still counts an
unignored `.reasona/` file as a change. That costs a heavier CI run on a documentation-only unit,
never a wrong commit.

## 3.122 The pre-PR CI fix round crashed on its own name

`run_gh_pr()`'s full-CI fix round (§3.106) named its dispatch `suffix=("ship", "ci")`. `ship` is a
phase of the run-log naming scheme, not a suffix, and `DispatchDescriptor` rejects a suffix outside
`run_artifacts.SUFFIX_ORDER` before any path exists. The round first fired in target-repo
plan 57 `pr-2`: one load-dependent `route_e2e` failure raised `ValueError: unknown suffix 'ship'` and
crashed the unit, with no fix and no rerun. It now carries `("ci",)` -- `final-preship-c<N>-dev-ci`,
beside the pre-ship sync's own `final-preship-c<N>-dev-sync-ci`.

**Why the suite missed it.** The tests' `run_role_fn` double picked the dispatch by
`suffix == ("ship", "ci")`, pinning the wrong value, and never built a descriptor. The budgeted-round
test now builds one from its arguments the way `pr_cycle.run_role()` does, and picks the dispatch by
its title.

## 3.123 gh-review finds a failing check's run through the check

`plan_ci_response()` (§3.95) found the run to read and rerun with `gh run list`, filtered on the
check's name. A check is a job; `gh run list` names workflows. The two differ for most jobs --
target-repo's `labeler` runs in `Label PRs`, `rust-ci` and `test (engine)` in `CI` -- so the
lookup came back empty, and a check with no run reached the dev agent as "could not resolve a run
id": no log, no rerun, and no INFRA/CODE split at all. On PR #1594 a GitHub outage failed `labeler`,
and the dev agent, handed that one line, pushed an unrelated trigger change to the labeler workflow.

The snapshot now asks each `CheckRun` for `checkSuite { workflowRun { databaseId } }`, in both context
queries, and `parse_ci()` carries it as `failing_details[].run_id`, which `plan_ci_response()` reads.
**Deleted:** `gh_review._resolve_run_id()` and `gh_review._current_branch()`, whose only caller it
was. A check with no Actions run behind it -- a `StatusContext`, another app's check run -- still
resolves to CODE, and now says why.

**A bare `HttpError` is infra.** The outage reached `actions/labeler` as `##[error]HttpError` with no
status text, and `_INFRA_LOG_RE` matched only `HttpError: Server Error|Bad Gateway|Service
Unavailable` -- a resolved run would still have gone to a fix. A bare `##[error]HttpError` ending its
line now classifies INFRA. `HttpError: Not Found` stays CODE: that is an answer about the repository.

With both in place the rest already existed: an INFRA check is rerun up to `gh_rerun_attempts`, and
one still failing ends the unit under `gh_unresolved: stop`, the default, without reaching a dev
agent.

**A log GitHub will not serve is retried, then fails the unit.** A `gh run view` that itself failed
read as an empty log, which §3.95 resolves to CODE -- so an outage reached a dev agent there too. A
failed read says nothing about the code: it is now retried on later polls under the same cap and
interval as a rerun (`CiResponse.unread`), and past the cap the check is unresolved like a job that
keeps crashing. An empty log GitHub did serve still resolves to CODE.

## 3.124 ship-plan's merge tail, set against run-plan's

A parity check of `ship_plan.run_ship_plan()` against `final_phase.run_final_stage()` found two
places where the document path behaved differently from the unit path with no reason to.

**The watch after the pre-merge push folded.** §3.121 turned gh-review's fold off for ship-plan
(`FixCommit.ROLE`) on what it counted as both watches. The driver runs three: the one after the
pre-merge push (`b0f771d`) kept the default `FOLD`, so there the fold could amend the commit the doc
adapter had just checked. Every watch now goes through one `_watch()` closure that always passes
`ROLE`. The test had merged every call's arguments into one dict, so the first watch's `ROLE`
answered for the third; it now records each call.

**A merge race was retried as is.** `run_final_stage()` answers an `is_merge_race_failure()` refusal by
re-entering its round: sync, re-verify, merge again. ship-plan retried the same `gh pr merge` three
times, 20s apart, on the grounds that it had no round loop to re-enter -- though its up-to-date gate is
one. A `not up to date` or `base branch was modified` refusal, base having moved after the gate last
looked, met the same refusal three times and failed the run. The gate (now `_sync_until_fresh()`), the
squash message, the pre-merge push and its watch, and the merge now form one round, and a race
re-enters it, bounded by `final_phase_rounds` read live; any other refusal ends the run at once, as
before. **Deleted:** the retry loop, `_MERGE_RACE_RETRY_ATTEMPTS` and
`_MERGE_RACE_RETRY_DELAY_SECONDS`; what is left of `_squash_merge_with_race_retry()` is
`_merge_when_ready()`, the readiness wait and one merge. The 20s delay has no successor: the readiness
wait in front of every attempt is what paces a required check GitHub has yet to create.

**What stays different, on purpose.** ship-plan runs no local CI and no pre-PR fix round: a document
PR's local gate is the markdown lint `plan_doc.preflight()` already runs (`NOT_ON_DOCUMENT_PATH`). It
runs no `final_audit` or `ship_gate`: `make-plan`'s review and final review already converged the
document. A sync conflict fails rather than dispatching a fix: the one file it ships is reconciled with
`base` at preflight (`_absorb_base_revision()`), and a conflict after that is the one preflight refuses
too, for the same reason -- this driver ships without a person reading the merge. It checks no
`reasona stop`, a `run-plan` marker. Its `total_fix_cycles` and `final_phase_rounds` stay 16 where
`run-plan`'s went to 20 in `a92eb6c`, a raise that paid for CI repair rounds this path never runs.

## 3.125 A fix the last watch leaves unpushed is watched before the merge

`run_gh_review()`'s backlog-cleanup branch treats its own push failure as non-fatal and returns green
with the fix commit still local. After the watch that follows the pre-merge push, `run_ship_plan()`
pushed that commit and merged: the head `gh pr merge` squashed had woken the bots, and no watch read
their verdict -- the gap that watch (`b0f771d`) exists to close, reopened one step later.
`run_final_stage()` answers a head its post-push watch moved by re-entering its round, and ship-plan
now does the same when `origin` no longer holds the local head after that watch: the next round's
pre-merge push carries the fix and its watch reads it. The trigger is `origin`, not the head moving:
a fix gh-review pushed itself was read by that same watch, and ship-plan has no audit to re-run on it.
Bounded by `final_phase_rounds`, now read once at the top of each round, as `run_final_stage()` reads
it; a round spent with the fix still off `origin` ends the run unmerged, since merging would drop it
and pushing it would ship a head no watch read. **Deleted:** the unwatched re-push after that watch.

`run_ship_plan()`'s comment on its `FixBudget()` still set it against a `run-plan` that carried a
unit's budget across runs, and read a fresh allowance on a re-run as ship-plan's own exception.
`ledger.reset_allowances()` made that the rule for both: a budget bounds one invocation, and within
one run it never refills. The comment now says so.

## 3.126 `make-prd` — an existing PRD reformatted, not re-authored

target-dev-plugins' `/make-prd` was the one plan-side skill with no reasona counterpart, and reasona's own
`plan-format.md` still sent readers to it. `reasona make-prd` (`reasona/plan/make_prd.py`) ports it: an
existing free-form PRD, already decomposed into PRs, rewritten into the strict format with every PR
preserved.

The skill was one agent doing everything, its checks included. The port leaves the rewrite with the
agent -- absorbing a free-form source's shape is what the model is for -- and moves every check the
driver can make to the driver. The dev reports how many PRs the source has (`BASELINE:`) and which files
it wrote (`FILES:`); each file must parse (`parse_plan`) and pass `format_gate`, and the unit total must
equal the baseline. The count is the only source-to-output check a free-form source allows, and the
skill ran the same one. A failure goes back to the dev with its violations, up to
`make_plan.format_fixes` passes. The faithfulness read -- nothing dropped, altered or invented -- stays
in the prompt, where the skill had it.

Built from `make-plan`'s parts, adding no setting: its dev model, its `format_fixes` and dispatch
timeouts, and `dispatch_role()`, which gained a `stage_name` so these dispatches are not logged as
`make-plan`'s. The dispatch runs in the operator's own checkout, since it reads the repository's
conventions, and writes only a staging directory under `.reasona/log/prd/<source>/`. A change anywhere
else fails the run and is NOT reverted: `worktree_guard.enforce()` reverts with `git reset --hard`,
which in an operator's checkout would take their uncommitted work with it. Only a file that passed
every check is copied to `--out`, never over an existing one.

## 3.127 `calibrate-report` — how noisy the teardown reports are

dev-ralf ships `calibrate_completeness.py` to measure its completeness probe's noise on a repository's
finished plans. reasona ported the probe (`plan_report.completeness()`, the teardown in §3.14.7) with
extraction and matching rules of its own, and not the calibrator, so its noise had never been measured.
`reasona calibrate-report` (`reasona/report_calibration.py`) measures it, and the scope report beside it.
It only reads.

**Completeness.** Every plan with a manifest or `## PR` headings (`plan_compile.parse_plan_units()`) is
checked against today's tree with one read of the repository (`plan_report.completeness_many()`).
`resolve_plan_units()` is not used: what it refuses, an undecided open decision, is about running a plan,
not about the names it wrote. Today's tree is not the tree a plan landed on, so each absent name is looked
up in history too. A path matches at any depth, first in today's tree (UNSEARCHED: present, but where the
report does not search) and then in any commit's paths (EXISTED); an identifier among the lines commits
added outside the plans directory (EXISTED), or only its last segment (LAST_SEGMENT); anything else is
NEVER.

**Scope.** Every shipped unit a reasona ledger records is replayed through `scope_divergence()` with the
files its PR changed (`gh_pr.pr_changed_files()`). Touched and undeclared is a fact, so the check can only
be wrong where a declared directory or glob covers the file; those are counted apart.

**Measured on target-repo, 2026-09-14** — 62 plans; 16 documents from before the plan format
(neither a manifest nor a `## PR` heading) skipped:

| Completeness | names | of checked |
|---|---|---|
| checked | 20,173 | |
| absent against today's tree | 1,150 | 5.7% |
| — existed, gone since | 986 | 4.9% |
| — in the tree, unsearched | 10 | 0.05% |
| — last segment only | 30 | 0.1% |
| — never existed | 124 | 0.6% |

dev-ralf's own rules, over its own 61 plans of the same repository, flag 612 of 10,272 (6.0%). The
EXISTED share is drift: later plans renamed or deleted those names, and the report run at each plan's own
teardown would not have flagged them. What that report does flag is the other 0.8%. Of those, the
UNSEARCHED ten are the report's own misses — five cross-plan references (it never searches the plans
directory, not even for paths), three `../` relative citations, two files of a type it skips — and so
are 44 of the 109 distinct NEVER names: 12 commit ids, a version, 18 external API, specification or tool
names (Istio kinds, Gemini fields, MITRE ids, rustc lints) and 13 documents that were never in the
repository. The remaining 65 are names a plan promised that no commit ever wrote as spelled; whether each
is a rename or a real incomplete merge takes a person. At teardown, then, about a third of what the
report flags is its own error, roughly 0.3% of the names it checks.

**Scope:** 20 of 77 shipped units (26%) touched 82 source files they did not declare, and none was
covered by a declared directory or glob — no detection error. `plan-format.md` defines `files` as a
superset of every file a PR touches, tests included, so each is a real under-declaration. By their
patches, the first 80 were 35 test files, 33 substantive changes, 10 changes of five lines or fewer and
2 module registrations; none was formatting alone. 34 files were touched by two or more units while
fewer than two declared them.

Not changed here: the completeness misses have fixes this section only names — every tracked path,
plans included, as path evidence; `../` citations resolved; hex commit ids and version numbers dropped
at extraction.

**Against dev-ralf, on equal terms.** Both rules over the 60 plans both parse (58, still in progress,
left out), every absent name classified the same way — identifiers also looked up in today's tracked
tree, and a name spelled differently today counted as the report's miss, since dev-ralf's matching
ignores `_`, `-` and case:

| At teardown | dev-ralf | reasona |
|---|---|---|
| names checked | 10,090 | 13,919 |
| flagged (absent, drift excluded) | 56 (0.56%) | 145 (1.04%) |
| definite false positives | 27 (0.27%, 0.45 per plan) | 64 (0.46%, 1.07 per plan) |
| — share of what it flags | 48% | 44% |
| promised, never written | 23 | 56 |

reasona was the noisier of the two per plan and per name, about as precise per flag, and found more
than twice the promised-but-unwritten names, largely because it checks paths. Its extra noise was the
paths (24), the spellings dev-ralf's loose match absorbs (10) and more external names. It also had a
blind spot dev-ralf does not: its corpus read untracked files, so 44 names in 15 plans counted as
present only through `.reasona/log/plan/*/state.json`, `.tmp/` demos and `target/`.

## 3.128 The completeness report reads only what git tracks, and every tracked path

§3.127's comparison left reasona's completeness report noisier than dev-ralf's per plan, and blind where
dev-ralf is not. `plan_report` now:

- reads tracked files only (`git ls-files`; outside a git repository, the directory as before).
  Untracked files quote plans without implementing them — make-plan's `.reasona/log/plan/*/state.json`,
  `.tmp/` demos, `target/` — and had hidden 44 absent names in 15 plans;
- takes every tracked path as evidence of a promised file, the plans directory's and unread types'
  included, so citing another plan or a `.txt` fixture is no longer an absence;
- matches a `../` citation below its `../`;
- drops commit ids and versions at extraction; a hex word with no digit stays a name;
- matches a plain identifier once more ignoring `_`, `-` and case — dev-ralf's allowance for naming
  drift.

`calibrate-report`'s UNSEARCHED changes meaning with it. A tracked path can no longer be one, so it now
names an identifier the tree holds only in a tracked file the report does not read (`Cargo.lock`, a
`Makefile`).

Re-measured on target-repo with §3.127's classification:

| At teardown, 60 plans | dev-ralf | reasona before | reasona now |
|---|---|---|---|
| names checked | 10,090 | 13,919 | 13,885 |
| flagged | 56 (0.56%) | 145 (1.04%) | 120 (0.86%) |
| definite false positives | 27 (0.27%) | 64 (0.46%) | 38 (0.27%) |
| — per plan | 0.45 | 1.07 | 0.63 |
| — share of what it flags | 48% | 44% | 32% |
| promised, never written | 23 | 56 | 57 |

Per name checked the two are now level. Per plan reasona still flags more false positives, and for the
reason it finds more: it checks paths. Of its 38, 15 are documents that were never in the repository
and 19 are external names (dev-ralf: 12), which no rule tells apart from a real promise. In exchange it
finds 57 promised-but-unwritten names to dev-ralf's 23, and a third of what it flags is noise rather
than half. Over the whole history: 20,128 names checked, 1,130 absent (5.6%), 5 plans clean (10
before); UNSEARCHED 3, EXISTED 984, LAST_SEGMENT 30, NEVER 113.

## 3.129 A gh-review fix stays inside the PR it fixes

The session that ran target-repo plan 57 reported a labeler workflow edit that reached a PR as
the unit's own work: a fix for a failing `labeler` check had rewritten `.github/workflows/labeler.yaml`,
a file the PR never changed and its unit never declared. Its reading -- that a gh-review fix is pushed
unexamined -- was half right. `run_final_stage()` runs `final_audit` and `ship_gate` after gh-review, so
the fix is examined before the merge (§3.14.5); nothing examines where it lands.

**Scope, checked before the push.** `run_gh_review(declared_files=...)` builds a `FixScope` once, before
any fix: the files the PR changes then (`ci_gate.changed_files()`) and the unit's `files`, read through
`plan_compile.covers()` so a declared directory or glob covers what is below it. A fix whose commits touch
anything else is pinned under `refs/discarded/` (`ci_gate.pin_and_reset()`, extracted from
`discard()`) and not pushed. On a content fix the watch fails with the paths named; a backlog cleanup,
which runs only once every gate is green, is dropped and the watch passes. ship-plan passes no files:
its fix role already checks its own commit.

**The last round no longer merges an unexamined fix.** A fix the post-push watch commits re-enters the
round so `final_audit` and `ship_gate` read it -- except on the last round, which cannot re-enter and fell
through to the merge. It now blocks there.

## 3.130 `gh pr create` asked again, and asked first

Plan 57's `gh pr create` answered 502 after GitHub had created the PR. `create_pr()` tried once, the unit
blocked, and every PR after it was skipped; the next run found the PR. It now tries up to three times,
10s apart, and before each retry asks `existing_pr_url(head=...)` whether the failed attempt created the
PR anyway -- a retry would only fail on the duplicate.

## 3.131 A dirty file the fast-forward would only rewrite

`fast_forward_base()` refused any dirty checked-out base. `make-plan` delivers its plan into the
operator's checkout and `ship-plan` merges and delivers those same bytes, so the refusal fell on a tree
that differed from the base in nothing. When every dirty path is a plain edit or an untracked file whose
bytes are exactly the base's (`git hash-object` against `<base>:<path>`), those paths are cleared and the
fast-forward runs. Anything else -- one differing file, a staged or deleted path -- refuses as before,
touching nothing.

## 3.132 gh-review keeps a failing check's whole log

A CODE failure's prompt carried the first 300 lines of `gh run view --log-failed`; a test runner prints
which tests failed at the end, and the log was kept nowhere. Plan 57 never found which e2e scenario
failed. `plan_ci_response(log_dir=...)` now writes the whole log to `<rundir>/gh-ci-<run id>.log` and the
prompt carries the last 300 lines with that path.

## 3.133 A stop signal takes the agents down

`runner` starts every agent with `start_new_session=True` so a timeout can kill its whole group. That
also puts it beyond any signal sent to reasona: Ctrl-C reaches the terminal's foreground group, `kill`
reaches reasona alone, and plan 57's `claude -p` children kept running after both. `runner` now tracks
every live group; `cli.main()` installs `reap_on_stop()`, whose handler for SIGINT, SIGTERM and SIGHUP
terminates them (SIGTERM, then SIGKILL after the grace) and stops as the signal would have. Unit threads
outlive the handler long enough to reach another dispatch, so `run()` starts nothing afterwards
(`STOPPED_RC`). SIGKILL cannot be caught; a `kill -9` still leaves the agents. `reasona stop` stays the
way to stop without cutting a dispatch off, and remains `run-plan`'s alone.

## 3.134 `reasona --version` names the commit

A reinstall kept the version at 0.1.68, so which code a run had used could not be told. `hatch_build.py`
writes the commit a wheel is built from (`-dirty` with uncommitted edits) into it as
`reasona/_build_commit.txt`; `build_info.describe()` reads it, or git when running from a checkout.
`reasona --version` prints it, and `run-plan`, `make-plan`, `make-prd` and `ship-plan` open with it.

## 3.135 The scope report counts workflows and reads declared directories

`scope_divergence()` read `.rs`/`.py`-style sources only, so plan 57's undeclared workflow edit was
invisible to it, and matched declared paths exactly, so a file under a declared directory read as
undeclared. It now counts `.github/workflows/` too and matches through `plan_compile.covers()`. It stays a
report: it runs after the merges, and blocking belongs to §3.129's check before the push.
`calibrate-report` loses its count of flagged files a declared directory covered -- the report no longer
flags them. **Deleted:** `report_calibration._covered()` (now `plan_compile.covers()`) and
`UnitScope.covered`.

## 3.136 make-plan's reviewers: one key rule, and the current revision

**Open-decision keys.** `dev_fix.md` told the dev to copy the orchestrator's key verbatim
(`PR-3|retry-budget-cap`); `plan-format.md` told every reviewer `[key: <slug>]`, and `review.md` made a
form violation BLOCKING. Plan 57 spent cycles 1-5 rewriting keys back and forth. The deterministic gate
never cared (`check_plan._KEY_TAG` takes any text). The format now says an escalated entry carries the
orchestrator's key and that a key's spelling is never a defect; `review.md` says not to flag it.

**A resumed reviewer judged the revision it remembered.** Reviewers keep their session across cycles
(`01-2-session-reuse`), and from cycle 1 the confirm+regression block told them not to re-scan, never
that the file had changed. One raised as BLOCKING what the current text had closed. Both confirm blocks
now say the file was revised and must be read again. A fresh session per revision would end session
reuse outright: the dev revises the file every cycle.

## 3.137 make-plan's report counts only what is still open

The overflow warning ("N items ESCALATED ... needs RE-WORK") took `check_plan`'s escalated count, which
includes decided entries, and "Human decisions, ranked" listed decided entries among the open ones. Both
now take undecided entries only; decided ones are listed apart under "Already decided". **Deleted:**
`check_plan`'s escalated count, which nothing reads now; `escalated_keys` stays.

## 3.138 A restart sets the run aside; a resume takes decisions

**`--restart` deleted the record it replaced.** Checking a finished plan again takes `--restart`, which
unlinked `state.json`, `cycles.jsonl`, `draft.orig.md` and `non-blocking-closed.json`. `clear_run()`
moves them to `restarted/<UTC time>/` under the run directory instead. **Deleted:** `state.clear()`, its
last caller gone.

**A decision reached mid-run had no way in.** The operator's file was read only when a run first
started, a hand edit on resume drew a warning and was overwritten on convergence, and the guard reverts
an edit to the run's copy. On a resume whose operator file differs from the baseline,
`open_decisions.take_decisions()` carries its decisions into the run's revision: a `decided:` added to an
entry the baseline has, or a new `- [key: <key>] decided: <choice>` entry for one only the revision has.
The operator's file becomes the new baseline. Any other edit ends the resume with `ABORT` before
anything is dispatched: text outside the section, an entry reworded or removed, a changed entry without
a key or decision, or a key the revision lacks. An edit made while a run goes is still overwritten on
convergence, and backed up first as before.

ship-plan's resume follows the same rule. It compares the operator's copy with its own `draft.orig.md`
once the ship branch carries a revision (`worktree_commits_ahead`), where it used to warn and ship the
branch's revision over the edit: decisions are carried into the ship worktree's copy and committed onto
the branch, any other edit fails the run with the copy untouched. `ShipPlanResult.baseline_warning` is
now `baseline_note`, naming the decisions taken.

## 3.139 A CI gate's output in the order it was printed

`ci_gate._run()` captured stdout and stderr apart and joined them stdout-first. cargo prints each test
binary's `Running` line to stderr and its failing assertion to stdout, so every `Running` line landed
after the assertion: target-repo plan 56's discarded test failures (459-603KB) carried no
`panicked at` in the 2KB tail that a fix prompt, `CiRun.summary()` and a discard notice read. Both streams
now share one pipe. cargo stops at the first failing binary, so the tail ends on its `failures:` block and
the `error: test failed` line after it; measured on those logs, the assertion sits inside the last 1.9KB
of that binary's output. A binary killed by a signal ends on the signal instead.

## 3.140 The failure a repair round answers is kept

Only `ci_gate.discard()` wrote a failing gate's full output. Repair rounds (§3.118) now stand before the
discard, so a failure a round repairs, or one that passes on the rerun, is never discarded and left only
the round's prompt: plan 55's `audit_target_selection` failed once and passed 180 reruns.
`ci_fix.run_rounds(preserve_dir=...)` keeps each failure it dispatches on as `ci-fail-<content hash>.log`
beside the dispatch logs, names it in the prompt, and hands it to the dispatch callback, which records it
as `ci_fail_log` in `cycles.jsonl` -- the fix gate's rounds, cycle-0, sync and the pre-PR full gate. The
discard-retry prompt names the discard log the same way. `ci_gate.keep_log()` writes all three kinds of
log. **Deleted:** `gh_review._keep_ci_log()`, now `keep_log()`.

## 3.141 The final audit's fix records its discard log

`run_final_audit()` wrote its fix dispatches to `cycles.jsonl` without `ci_discard_log`, which the review
and scan fixes record, so where a final-phase discard's full output was kept could be found only by
listing the run directory. It is recorded now.

## 3.142 The failure a unit blocks on is kept

§3.140 keeps each failure a repair round answers. The last one, which ends a unit when no round is
left, was kept only where `discard()` follows the rounds -- the fix gates. cycle-0, sync and the pre-PR
full gate block on it with nothing after them, leaving a reason that carries its last 500 bytes: plan 55's
PR-7 and PR-8 cycle-0 blocks, whose last failures no dev was shown. Their reasons now come from
`ci_fix.block_summary()`, which keeps a FAIL whole as `ci-fail-<content hash>.log` under the run
directory and names it through `CiRun.summary(full_log=...)`. The pre-PR gate without a budget runs no
rounds at all and is covered the same way. The fix gates are left to `discard()`, so a discarded failure
is still one file.

## 3.143 The classic required-check source is read without admin rights

§3.109 read the classic source from `branches/{branch}/protection/required_status_checks`. That
sub-resource is admin-gated: a pull- or push-only token gets `Not Found (HTTP 404)`, which matches no
classification row, so `fetch_required_checks()` answered `None` and the watch fell back to accepting an
empty rollup as `passing` -- target-repo PR #1522's refused merge, with one log line added.
Measured 2026-09-14: every repository of the organization the operator is not an admin of answered `None` while
its rulesets named the checks, and shared-repo #728 -- an empty rollup, four required checks -- read
`passing`. The plan accepted this as a trade (`[key: required-source]`); measured, it is every non-admin
run rather than an edge.

The branch document `GET repos/{owner}/{name}/branches/{branch}` carries the same `required_status_checks`
body under `protection` for any reader: empty lists where the branch has no classic protection
(ruleset-only and unprotected branches, and a private free-plan repository), the full list where it
does (cli/cli, microsoft/vscode, kubernetes/kubernetes, read without admin). `_classic_identities()`
reads it there. The document answers neither `Branch not protected` nor the feature `403`, so both
classic rows are gone and only the rulesets source can settle a repository. Not measured: a private
repository with classic protection, read without admin.

## 3.144 A merge refused on a required check that never reported blocks at once

§3.109 let the required-check hold release after its bound and attempt the merge, and left GitHub's refusal
to `MERGE_RACE_MARKERS`, which re-enters the round. Measured 2026-09-15 on the test repository PR #4, a
ruleset requiring a `changes` status nothing ever posted: the hold released after 306s, `gh pr merge` was
refused (`not mergeable: the base branch policy prohibits the merge`), and ship-plan re-entered on it for
all 16 `final_phase_rounds`, each paying the 120s readiness wait -- 37 minutes with no log line -- before
failing anyway. run-plan's `run_final_stage()` re-enters the same way, re-running the final phase each
round.

A refusal only a retry can clear is one whose cause can still change. A required check with a record that
has not settled can (target-repo PR #1522); one with no record at all after the hold and the
readiness wait cannot, since no round makes it report. After a race-classified refusal both merge loops
now ask `final_phase.unmergeable_reason()`, which reads the required list and the PR head afresh
(`gh_review.required_never_reported()`, `watch.unreported_required()`). Required names with no record
block the unit on that refusal, and the reason names them. A pending record, an unreadable answer, or a
snapshot that cannot show absence keeps the retry. The judgement keys off the check's absence, not
GitHub's refusal text, which reads the same for a missing required review.

That second cause is now judged the same way, ahead of the check read: `unmergeable_reason()` asks
`gh_review.review_pending()` for the PR's own `reviewDecision`, and `REVIEW_REQUIRED` or
`CHANGES_REQUESTED` blocks the unit on the first refusal with a reason naming the decision. A review
cannot arrive through a retry -- only a person supplies it -- so spending `final_phase_rounds` on one buys
nothing. `APPROVED`, an empty decision (no review rule applies to the base branch) and any answer that
cannot be read fall through to the required-check logic above with today's retry. Resuming needs no new
code: `ledger.mark_unit_terminal()` keeps a blocked unit's progress and §3.67 skips re-auditing a head that
already passed, so the same command re-run after the approval goes straight back to the merge. A
repository with one maintainer cannot use this gate -- GitHub does not let a PR's author approve their own
PR, and reasona opens the PR under the operator's token -- and uses `--no-merge` instead.

## 3.145 A name the plan's own tree held is a citation, not a promise

Measured 2026-09-15 on target-repo plan 58: PR 7 deleted `disposition_tag` and `skip_source_tag`
as its Items asked, and the teardown listed both as promised names the repo lacks. `_candidate_names()`
takes every backticked name in a unit's section, so a name cited for deletion read as one promised.

The tree the plan file was first committed against tells them apart. For the names still missing,
`completeness()` reads that commit (`git log --follow`, the oldest) with the same matching as the working
tree. A name it holds existed before any unit ran; the run or later work removed it, and nothing owed it.
It leaves `absent` and `checked` for `removed`, printed on its own line. A name built after that commit and
lost again stays missing, as does every name of an uncommitted plan.

Not taken: delete verbs in the Items (지운다, remove) -- prose in two languages, and the Design notes name
the same symbol without one; `exit_nonzero` acceptance -- plan 58's held `disposition_tag` but not
`skip_source_tag`.

`completeness_many()` makes the same split per plan, so `calibrate-report` measures the report run-plan
prints: it counts removed names apart, and its `Origin` split covers only what is left. EXISTED there now
means a name some commit added that neither the plan's own tree nor today's holds. On
target-repo's 62 plans:

| | before | now |
|---|---|---|
| names checked | 20,128 | 19,240 |
| absent | 1,122 | 234 |
| removed after their plan's commit | - | 888 |
| existed, gone since | 986 | 123 |
| last segment only | 30 | 13 |
| never existed | 103 | 95 |
| in the tree, unsearched | 3 | 3 |
| plans clean | 5 | 19 |

The 8 NEVER and 17 LAST_SEGMENT names that left matched the plan's own tree under the report's matching,
which the history lookup does not share.

## 3.146 The criteria the ship gate runs live outside the unit worktree

`plan_compile.acceptance_path()` wrote `<unit worktree>/.reasona/acceptance-<stage>.json`, and
`ship_gate._acceptance_outcome()` read it back from there. `.reasona/` is gitignored (§3.121), so an
edit to that file appeared in no diff: an agent working in the unit's own worktree could rewrite,
weaken or delete the criteria its merge is gated on, and review, the audit and the PR all saw a tree
that had not changed.

The file now lives in the unit's run directory, `ledger.unit_dir(<repository workdir>, <plan>,
<stage>)/acceptance.json`, beside that unit's `ledger.json` -- the same reason `cycles.jsonl` records
go to the top-level repository rather than the worktree, which is deleted on merge. `acceptance_path()`
takes the plan name and is the one definition of the location; `_write_acceptance_file()`
(`orchestrate._process_unit()` on every run, and `compile-plan`'s own `write_acceptance`) and the gate
all go through it. The criteria still RUN in the unit's worktree, against that unit's code; only where
they are read from changed.

A caller with no plan name has no run directory. `reasona ship-gate` therefore gains `--plan`
(`python3 -m reasona.ship_gate` takes it as a third positional), and without it the gate reports "no
criteria declared" with its warning -- the path an absent file already took. `compile-plan` passes the
plan document's stem, the same name the ledger uses.

This is containment against an agent, not against the operator: under `--yolo`, and until the sandbox
work lands, an agent can still reach the run directory. What it buys today is that the gate's contract
is no longer stored in the one place a unit's own dispatches are expected to write.

## 3.147 A PR description fix is written by the orchestrator, not by dev

`role_prompt.fix_task()` used to tell dev, when its prompt carried a PR URL, to correct a finding about
the PR's own title or body with `gh pr edit` -- the one instruction in this pipeline that named `gh`,
contradicting `role_preamble._DEV_EXTRA`'s ban on every `gh` command for the same dispatch. It also
depended on dev holding a GitHub credential, which plan 100 (`100-agent-containment`) removes from every
agent process, `yolo` included.

The write now happens outside the agent. When `pr_url` is given, `fix_task()` carries the PR's current
title and body and asks dev to end its final message with a `PR-DESCRIPTION-FIX` block naming a corrected
pair, only for a finding genuinely about the description. `gh_pr.parse_description_fix()` reads that block
back out of the dispatch's raw output and `run_final_audit()` applies it with `gh_pr.repair_pr()`. This is
a narrow exception to the fix loop's "trust nothing dev says" rule, not a retreat from it: no claim in the
block is believed, only its title/body are read, and the next cycle's reviewer re-runs against the
resulting PR regardless of what the block claimed.

**The metadata is read as JSON, not as `@tsv`.** `pr_meta()` runs `gh pr view --json title,body` and
decodes it; `pr_meta_fingerprint()` is a pure derivation from that pair, so one `gh` read still serves
the audit's own prompt trailer, the fix prompt, and the landed-fix comparison (§3.148 adds the first of
those three). (The cycle makes further reads of its own -- the re-read before a write, and the post-fix
comparison -- which is a different question from how many reads those three consumers cost.) The earlier
read went through `jq`'s `@tsv`, which escapes every LF, CR, TAB and backslash inside a field and joins
the two on a real tab: right for one
comparable line, wrong for the body itself, which arrived as a single line with its `## Changes` structure
spelled `\n`. Dev was then asked to correct a body it had never seen, and a body rebuilt from that escaped
line fails the very checks below.

**The block is validated before it is written, not only after.** `repair_pr()` edits first and validates
the result second, so a block missing a heading or its `Closes #N` line would already BE the PR's
description by the time the violation was reported -- and nothing revalidates PR metadata between the
final audit and the merge, so it would ride to the trunk while the phase reported "NOT applied".
`run_final_audit()` therefore runs the same `gh_pr.validate_pr_meta()` on the parsed pair BEFORE handing it
to `repair_pr()`, and a block that fails is never written at all. `fix_task()`'s prompt states those
conditions -- the title's `type: subject` shape, the four headings, the closing `Closes #N` line -- so the
role can satisfy a gate it is judged by, rather than failing it every cycle until the escalation budget is
gone, and a refusal names the same conditions in the same words (`gh_pr.describe_pr_meta()`) rather than
the `P<n>` codes, which are the validator's vocabulary and not the role's.

**Nothing is written without a known, still-current baseline.** The pair dev is shown is read before the
dispatch, and it is what a write that has to be undone is restored to, so `_apply_description_fix()`
refuses outright when this cycle could not read the PR at all -- the prompt already told dev the
description was unreadable, but a prompt is an instruction, not a guarantee -- and re-reads the PR
immediately before calling `repair_pr()`, refusing again when it no longer matches. Dev cannot touch the
PR, but a person can: without that second read a correction written against a description an operator
replaced mid-dispatch would drop their edit silently, and a failed write would then have the restore step
read their version as its own and put back the one they replaced.

That caller-side check alone leaves one gap open: nothing separates its own read from `repair_pr()`'s
first `gh pr edit` except the handful of Python statements in between, and an edit landing in that window
is invisible to a check that already returned. So `repair_pr()` takes the baseline as its own `expected`
parameter and re-reads the PR ITSELF, once more, as the very last thing before that first write -- a
mismatch there means nothing is written at all, reported back as `None` rather than `False` so
`_apply_description_fix()` can tell "never touched the PR" apart from "wrote, then had to be judged," and
route the first case straight to *rejected* without invoking the restore step at all. This does not make
the write atomic against GitHub itself -- `gh`/the REST and GraphQL APIs it wraps offer no conditional PR
edit to build one on -- it narrows the check-then-act window to the smallest gap a client-side check can
occupy, and is honest about not claiming more than that. Both refusals, the caller's and `repair_pr()`'s
own, leave the live metadata untouched and go into the bounded retry like any other reason.

Refusing the stale write is only half of that: the retry that follows reads the operator's pair as its own
baseline, so a block resent unchanged would overwrite the edit one cycle later, with every guard
satisfied. The retry addendum therefore asks for the block to be BUILT AGAIN from the `Current title:`/
`Current body:` the same prompt prints -- re-applying the finding and keeping everything else as it now
reads -- rather than for the previous answer to be resent.

**A write that is rejected after it lands is put back.** The pre-write check cannot cover what
`repair_pr()` itself does once the mutation is invoked: `None` is reserved for a guard that refuses BEFORE
any `gh pr edit` of this call ever runs -- the `expected`-baseline check above, or a confirmation read that
fails before the first landed edit. Once that first `gh pr edit` has been invoked, nothing is `None` again,
landed or not: a nonzero exit does not prove the edit never reached GitHub, so a failed `gh pr edit`, an
unconfirmed read, or a confirmed pair that still violates all settle to `False` alike -- an uncertain or
rejected outcome that reaches `_settle_failed_repair()` below, rather than being reported as untouched when
a write may in fact be sitting on the PR. So the outcome is
three-state, not two (`_apply_description_fix()`): *applied*, *rejected* -- the PR carries what it carried
before, either untouched or restored and verified through `gh_pr.restore_pr_meta()`, which checks identity
rather than format because the pair being put back is one the PR already had -- and *unsafe*, where the
PR's state cannot be established or cannot be put back. Only the first two continue; *unsafe* stops the
phase with the unit blocked and the reason on it, because every later step of the phase leads to a merge
and no further fix cycle improves an unknown description. That last claim is only true if the read behind
it is allowed to fail transiently, so `pr_meta()` carries `retries=2` like every other read this pipeline
decides on: a single 502 is exactly the kind of failure another attempt improves, and letting one block a
unit is the opposite of what the state means.

Restoring is a write like any other, so it earns the same treatment: `restore_pr_meta()` takes the pair it
is undoing as its own `rejected` parameter -- `_settle_failed_repair()`'s own fresh read of what the PR
holds right now, taken immediately beforehand -- and re-reads the PR once more before writing `current`
back. A mismatch there means an operator's edit landed in the gap between that read and this write, so
nothing is put back and the result is *unsafe* rather than a restore that overwrites an edit it was never
told about. Before this, the retry loop inside `restore_pr_meta()` re-issued the SAME write on every
attempt with no such check, so a transient failure on attempt 1 could see an operator's edit land before
attempt 2 and silently replace it with the old baseline.

That pre-attempt read alone does not cover every retry state it needs to: a `gh pr edit` can fail its own
exit code, or succeed and still have its confirmation read fail on a transient error, and either way the
next attempt's `rejected` reappearing is no longer proof that nothing has changed -- an operator can
restore that exact pair deliberately once an edit may already have landed, which the read alone cannot
tell apart from "still hasn't been restored" -- the identical ABA hazard `repair_pr()`'s own read guards
against, one level down. So `restore_pr_meta()` marks itself uncertain the moment it INVOKES an edit,
before the exit code is even checked, not once one has returned success: after any such invocation, only
the confirmed target pair still means success; any other live pair on a later attempt, `rejected` included,
stops the loop as *unsafe* rather than writing the old baseline over what may be a deliberate second
decision.

`repair_pr()` needs the issue number the PR was opened for, both to validate what dev returns and, since
this PR, to tell dev what it is BEFORE the dispatch: it is resolved live, the same way `pr_url` itself
already is (`existing_pr_url(workdir)`, called fresh every cycle rather than threaded down from
`run_final_stage()`), via `gh_pr.issue_num_from_branch()`, which parses it from the branch currently
checked out in the unit's worktree -- `rename_branch_for_pr()` already put it on `issue/<N>-<slug>` by the
time this stage runs. `fix_task()`'s block instruction states the number CONCRETELY (`Closes #7`, not
`Closes #<N>`) rather than asking dev to "keep whatever number the body currently carries": the body's own
number can already be wrong -- an operator's edit to it, or a description no cycle has validated -- and a
dev that faithfully copies it produces a block `_apply_description_fix()`'s own validation, against this
SAME live number, then refuses every cycle until the escalation budget is gone. When the branch was never
renamed onto `issue/<N>-<slug>` and the number cannot be resolved, the prompt tells dev not to emit a block
at all rather than ask for a number nothing here can check.

**An unapplied block earns one bounded retry.** When the pre-write check refuses the pair, no issue number
resolves, or `repair_pr()` fails and `_settle_failed_repair()` settles the result as *rejected* -- the PR
confirmed still carrying its previous pair, either because nothing landed or because a landed write was
restored and the restore itself confirmed -- `HEAD` has not moved and the PR's metadata has not either,
which is exactly the shape `cycle_gate.evaluate()`'s `unchanged_since_last_fix` fast-fail ends a stage on.
(An *unsafe* settlement is a different case, covered on its own below: the PR's state could not be
established or put back, and the phase stops rather than retries.) That verdict is wrong here -- dev wrote
a correction and the orchestrator is the half that could not land it -- and it fires one cycle BEFORE any
prompt could carry the reason. `run_final_audit()`
therefore grants an allowance for as long as the reason is pending and undelivered, and spends it once, on
the fix dispatch that carries the reason as an addendum (`desc_fix_retry_used`, the bound
`discard_retry_used` already is for a discarded fix). If that attempt fails the same way, the generic
fast-fail applies as it always did. The finding itself stays open
for the reviewer to re-report either way.

Suppressing `unchanged_since_last_fix` alone is not enough: the SAME finding surviving to a second cycle is
also what `RecurrenceTracker.escalation_decision()`'s `observed_recurrence` looks for, and that path returns
`fail` on its own -- once every escalation is spent, or immediately when `dev`/`dev_escalation` resolve to
the same model (`evaluate()`'s "escalation_from == escalation_to" short-circuit) -- from a branch that never
consults `unchanged_since_last_fix` at all. A retry that only cleared the no-op check still ran into this
second, independent fail path, ending the stage exactly one cycle before any prompt could carry the reason
-- the identical bug this whole mechanism exists to close, reached from the other trigger. `evaluate()`
therefore takes `desc_fix_retry` as its own parameter and checks it BEFORE either exit, immediately after
the shared stage-budget check: true, it returns `spawn_fix` unconditionally, spending that budget like any
other fix but bypassing the no-op fast-fail and `observed_recurrence`'s own fail/skip branches -- and with
them the convergence record and the escalation evidence -- on every cycle it is passed. `run_final_audit()`
passes it while `last_desc_fix_reason` is pending and `desc_fix_retry_used` unspent, and NOT on
`last_fix_landed`: a cycle that could not carry the reason may still land a separate code fix, which says
nothing about the block still waiting. The bypass therefore lasts until the reason is delivered, bounded by
the stage's fix budget, which it still spends; with both metadata reads retried, a run of such cycles means
a real GitHub outage.

The bound is spent where the reason is handed to a dispatch, not where `evaluate()` is asked: an audit
cycle that comes back INCONCLUSIVE dispatches no fix at all, and an entitlement consumed by a cycle that
carried the reason nowhere is an entitlement lost -- the next MUST_FIX cycle would then meet the generic
fast-fail with the addendum never delivered. The same holds for a fix dispatch whose prompt cannot use the
note: `desc_prompt_usable` requires `pr_url`, `pr_issue_num` AND `pr_current_title` all resolved, so when
that cycle's metadata read fails the note is withheld even though `fix_task()` still prints the block
instruction -- with the `Current title:`/`Current body:` pair replaced by its own "could not be read"
line telling dev not to guess -- so the reason and the bound both wait for the next dispatch whose
metadata read succeeds. Only a failed PR URL read (below) drops the block instruction entirely, since
there is then no PR to correct at all. `existing_pr_url()` and `pr_meta()` both carry `retries=2`, which
keeps such cycles to real outages. A prompt that cannot resolve the issue number is the exception: it
FORBIDS a block, the branch it reads from does not change within the stage, and waiting would hold the
allowance open for every remaining cycle -- so that prompt receives the reason once, in words that agree
with the prohibition, and the bound is spent there.

The same "only what this call wrote" rule guards every retry of the two writers, not only their first
attempt. `repair_pr(expected=...)` re-reads the PR before each `gh pr edit`. Before its first write lands,
the baseline means write and anything else is a stale baseline. Once one has landed, only the EXACT
requested pair is attributable to this call: an operator can edit the PR in the window between this call's
own `gh pr edit` and its confirmation read, so a read that differs from what was just requested -- the
baseline reappearing, or any other pair -- cannot be told apart from that edit landing in the window, and
counts as third-party and ambiguous regardless of whether GitHub might instead be reformatting this call's
own write. That `gh pr edit` just succeeded, so the call cannot end as `None` -- that result is reserved for
a path that never wrote -- it ends as `False` instead: the differing pair is never counted as its own, but a
write may in fact be sitting on the PR, so the outcome reaches `_settle_failed_repair()` below rather than
being read as an untouched rejection.
`restore_pr_meta(rejected=...)` re-reads before each attempt too: the target already present is a confirmed
restore, and the rejected pair still present is the one state it may write over -- but only until this
call has once ATTEMPTED an edit, which was invoked and may have landed regardless of its exit code. A
`rejected` pair reappearing after that point is the same ABA hazard one level down (an operator putting
that exact pair back deliberately, indistinguishable from "still hasn't been restored"), so once an edit
was attempted and may have landed, anything other than the confirmed target -- `rejected` included --
stops the loop as unsafe rather than writing over it again.

**Settlement uses the same record of ownership.** `repair_pr()` fills the caller's `owned` list with the
pairs it counted as its own, and `_settle_failed_repair()` restores only when the PR carries one of them;
any other pair is `_DESC_UNSAFE`. The ordinary failure is exactly such a pair: the block passed
`validate_pr_meta()` before the write, so a violation that persists means GitHub stored something other than
what was sent -- a pair only `repair_pr()` saw as its own, which settlement must not read as a stranger's.

**A block is written only when a finding asked for one.** A `PR-DESCRIPTION-FIX` block is dev's answer to a
finding, not a finding of its own, so `_pr_meta_fix_authorized()` requires a MUST_FIX finding filed under a
documented location: `PR title`, `PR body` or `PR description` (case-insensitive), or this PR's own URL --
compared with the live `pr_url`, allowing only a trailing slash and letter case -- with one of those three
subjects. A finding filed under another PR's URL, or another page of this one (`.../pull/<N>/checks`),
authorizes nothing. The audit is told that location in its own prompt trailer (`_PR_META_LOCATION_LINE`,
appended by `run_final_audit()`, so an operator's override of `final_audit.md` receives it too), written as
plain text: the item parser reads a backticked or emphasized marker as a different path. Inferring the location instead failed in both
directions over successive cycles: a vocabulary check refused real description findings (`PR summary`), and
"any location that is not repository content" authorized a missing test file a review asked to be added.
A marker the audit is given has neither problem. A block no finding asked for is `_DESC_IGNORED`: reported
on the console and named once in the next fix prompt, and otherwise treated as no block, so it earns neither
`evaluate()`'s retry allowance nor a "build the block again" note.

Applied BEFORE the post-fix `pr_meta_fingerprint()` read (`run_final_audit()`'s own `meta_moved` check --
see that function's docstring), so a landed description fix is still counted as landed: `gh pr edit`
(inside `repair_pr()`) makes no commit, and judging a fix by `HEAD` alone would fail the very fix the
finding asked for. That post-fix read is its OWN `gh` call, independent of the one `repair_pr()` already
made to confirm the edit landed, so its own transient failure must not erase evidence `repair_pr()` already
established: `meta_moved` therefore ORs in a confirmed `_DESC_APPLIED` outcome directly, rather than relying
solely on comparing this read's fingerprint against the pre-fix one, both of which have to succeed for that
comparison to mean anything at all.

**A description finding is accounted for like any other.** Its location is not a repository path (`PR
description`), and `fix_account._paths()` drops an account location carrying neither `.` nor `/` -- so dev
writing exactly the `- fixed: PR description` line this prompt asks for left the finding permanently
`unaccounted`, which is the pipeline's own silent-omission signal. `_paths()` now also accepts a location
this dispatch itself handed out (`summarize()` passes its findings' own locations), which closes that
without reopening what the path-shape test exists to keep out: `fixed: everything looks good` still names
no dispatched finding, and is still dropped.

A finding filed under this PR's own URL is the same shape with a sharper trap: rendered back it reads
`https://github.com/o/r/pull/41 description`, and `_paths()`'s ordinary cut -- at the first `:`, then the
first space -- lands on the URL's own scheme colon and reduces the fragment to `https`, which names no
dispatched finding and drops out regardless of what was handed out. So every dispatched location is tried
as a literal PREFIX of the fragment first, longest match first so a short dispatched location never wins
over a longer one it is also a prefix of; only a fragment matching none of them falls through to the
`:`/space cut. A dispatched file path is unaffected -- `reasona/gh_pr.py` still matches its own prefix in
`reasona/gh_pr.py:1422 repair_pr` the same way -- so this widens what a colon-bearing location can mean
without changing what an ordinary `path:line` one already did.

## 3.148 The final audit is given the PR's own title and body, and told they are auditable

§3.147 moved the WRITE side of a description fix off `dev` and onto the orchestrator. The READ side had
the matching gap: `final_audit.md` scopes the audit to the worktree's diff and names no PR metadata, and
`run_final_audit()`'s own trailer carried only `[Current PR unit]`/`[Worktree]` (§3.14.10's R-1/R-2). A
finding about the PR's own description could therefore only have come from a `gh` call the audit agent
made itself, under its bypass flags -- exactly the credential plan 100 (`100-agent-containment`) removes
from every agent process, `yolo` included.

**The pair is read once per cycle, before the dispatch, and appended to the same trailer.**
`existing_pr_url()`/`pr_meta()` now run at the top of `run_final_audit()`'s own loop -- the same two `gh`
calls the description-fix path already made, moved earlier rather than duplicated -- and
`_pr_meta_trailer()` renders the result into `[PR title]`/`[PR body]` lines appended after
`[Current PR unit]`/`[Worktree]`/`_PR_META_LOCATION_LINE`. The rest of that cycle -- `pre_fix_pair` for
the fix prompt and its fingerprint, `pr_url` for the description-fix eligibility check -- reuses that
read rather than asking `gh` again, so every cycle makes one pre-dispatch `existing_pr_url()` call and,
when a PR is resolvable, one pre-dispatch `pr_meta()` call. A cycle that dispatches a fix still makes the
separate post-fix `pr_meta()` read that verifies what the fix moved (and `_apply_description_fix()`
re-reads before a write). Taking the pre-fix pair before the audit rather than after it widens one
window: a person's edit to the description while the audit runs also counts as moved metadata for that
cycle's fix. A cycle that
passes clean on its first read is no longer one where the audit went without the pair entirely, which is
what happened before this PR: `pre_fix_pair`/`pr_url` used to be resolved only inside the branch that runs
after a MUST_FIX is found, so a clean PASS never reached them and the audit that cycle judged the diff
with no idea what the PR itself currently said.

**Having the pair is not the same as being told it may be judged.** `final_audit.md` still names no PR
metadata, so a model handed the pair with no further instruction has no reason to treat it as part of its
own scope rather than incidental context. `_PR_META_AUDITABLE_LINE`, appended right after the pair, states
plainly that an inaccurate summary, a reference to something that does not exist, or a change the
description never mentions is a finding like any other, reported under the same `PR title`/`PR body`/
`PR description` location `_PR_META_LOCATION_LINE` already documents. Withheld in the two cases with
nothing to license: no PR resolvable yet (`pr_url` is `None`) prints neither the pair nor the sentence, and
a PR that exists but whose `pr_meta()` read failed prints `[PR title/body]: could not be read` instead of
the pair -- a transient `gh` failure is worth surfacing, but there is still no pair for the sentence to
sanction judging.

**The sanction lives in the trailer `run_final_audit()` builds, not in `final_audit.md` itself.**
`prompt_profile.resolve_prompt()` resolves that file from the project `.reasona/prompts/<profile>/` layer
first, then the global layer, then the packaged copy -- of which there are two, `python-dev` and
`rust-dev`, kept in step by hand. An edit to either packaged file never reaches an operator's own project-
layer override. The trailer is appended by `run_final_audit()` itself, after `resolve_prompt()` returns
whichever layer won, so every profile gets both the pair and the sanction regardless of whether its own
`final_audit.md` was ever touched.

**Every cycle receives the pair it read, a resumed one included.** On a resumed session (cycle 2+, no
model switch), `_audit_cycle_prompt()` still omits the static whole-PR prompt -- the session holds it from
cycle 1 -- but appends that cycle's `_pr_meta_trailer()` output (the `[PR title]`/`[PR body]` lines with
`_PR_META_AUDITABLE_LINE`, or the "could not be read" line) after the short follow-up. The pair the
session remembers is cycle 1's, which is the description BEFORE any fix; a confirmation cycle right after
a description fix has to see the corrected pair to judge whether the previous MUST_FIX is resolved, and
without it the audit either runs `gh` itself -- impossible once plan 100 removes the credential -- or
re-reports the same finding until the `"final"` budget is gone. A non-resumed cycle -- fresh session, or
cycle 1 -- receives the base prompt and the trailer together, as before.

**A follow-up cycle with no pair of its own raises nothing new about the description, and a re-report no
longer settles anything by itself.** When `existing_pr_url()` returns `None` or `pr_meta()` fails, every
follow-up -- resumed or not -- carries `_PR_META_STALE_LINE` (chosen by an explicit `_PrMetaState`, not by
inspecting the trailer text). No new finding may rest on the pair a resumed session still holds from an
earlier cycle, which may predate a description fix. A previous MUST_FIX filed under `PR title`/`PR body`/
`PR description` still cannot be confirmed fixed without the current text, so the line still asks for it to
be reported again where the audit believes it is open -- a write still failing for a known reason needs
that MUST_FIX to carry its retry. But repeating it no longer confirms or reopens anything by itself:
`run_final_audit()` decides that from its own record. If the previous cycle's fix never landed a metadata
correction, a re-report is read the ordinary way, matched one to one against `prev_must`
(`_unconfirmed_meta_findings()`, unchanged from before this section): an identical finding
(`Finding.key()`) pairs first, then the rest pair by subject, where `PR` and this PR's URL are one location
and `body` and `description` one subject; only a finding silently dropped -- a PASS with no pair to have
earned it -- holds the cycle. But if the previous fix DID land one (`last_meta_landed`, the same signal
`evaluate()`'s own `meta_landed` reads), nothing this cycle read could confirm or reopen it, so a re-report
counts for no more than a drop would: every pending PR-metadata finding in `prev_must` holds the cycle
regardless of what the audit reported that cycle (`_pending_meta_findings()`). Either way, the cycle's own
findings stay on its result -- a new regression the same audit reported is listed on every later follow-up
instead of vanishing with the verdict -- and `prev_must` becomes the union of the whole previous list and
this cycle's findings (deduplicated by `Finding.key()`), so nothing pending is lost across cycles. The held
cycle's pending PR-metadata findings are withheld from `recurrence.record_cycle()` for that cycle, though --
not the cycle's findings as a whole, only the metadata ones a hold without a pair could not confirm --
since a hold that confirmed nothing must not count as the same finding surviving towards
`observed_recurrence`; a new finding reported the same cycle is still recorded normally, and `cycles_log`
still logs this cycle's full result either way. `evaluate()`'s bounded inconclusive retry and then its
abort decide the unit for a held cycle, so a pending metadata finding whose fix already landed never
reaches the ordinary fix budget or recurrence rules on a re-report alone -- only a cycle that reads a
current pair can pass, fail, or fix it from there. The reason is the audit's own invariant: a confirmation
cycle passes only once every previous MUST_FIX is confirmed, and a finding that silently leaves the list
lets the gate pass a description nobody checked. The line prints no pair and no sanction, so the no-URL and
failed-read cases still license no new judgment; cycle 1 has no previous finding and gets no such line.
Tests cover both transitions -- a readable pair followed by no URL, and by a failed read -- with a
previous `PR description` MUST_FIX: a PASS that drops it never passes the unit, a re-report reaches the
fix loop when no fix has landed yet, a re-report after a landed fix holds the cycle instead even though the
audit repeats it, and a new code finding reported in that same cycle stays listed beside it either way.

The follow-up also lists the previous MUST_FIX in the shape the audit reported them: a line-less location
such as `PR description` gets no `:<line>`, since `PR:None description` repeated back by the audit would no
longer be the location `_pr_meta_fix_authorized()` accepts.

## 3.149 A unit's merge is held when it rewrote the plan contract

A unit's own worktree carries the plan document too (§3.146 settled the acceptance criteria's own case of
this, by moving them out of the worktree entirely; this section is the rest of the document). A fix
commit -- final-audit's or gh-review's -- can edit any part of it: another unit's `## PR <N>:` section, the
`## Open decisions (human)` entries, the background prose, this unit's own manifest fields. Nothing before
this section stopped that edit from reaching the trunk on the squash merge. `reasona/plan_contract.py`'s
`diff_contract(base_text, head_text, unit_index)` is the check: it compares the plan document as committed
at the unit's merge base against its own `HEAD`, and splits every difference into `blocking` and `reported`
lists, per the tier table in `docs/plans/07-contract-gate.md` PR 3's own Item -- reproduced nowhere else but
in this module's row-by-row functions, so there is exactly one place to update either.

**Every entry carries an identity, not just a description.** `ContractChange.identity` is
`(category, location, base_digest, head_digest)` -- the table row, where in the document it changed, and a
content digest of the location's value on each side, with `_TOMBSTONE` (a sentinel no sha256 hexdigest can
equal) standing in for an absent side. A description alone cannot tell two edits of the same location
apart -- "this unit's Items: an entry's text changed" reads the same however many times that Item is
rewritten -- so PR 4 (`--accept-plan-change`) binds an operator's acceptance to the identity SET a delta
produced, not to its prose. Items are aligned positionally (`difflib.SequenceMatcher` on
whitespace-normalized bullets with the checkbox state dropped) because they carry no stable id, unlike
acceptance criteria. Each row normalizes its own value before `_digest()` hashes it exactly: prose is
whitespace-collapsed, a structured value is its canonical JSON with nothing inside it collapsed again, so
`a  b` and `a b` in a criterion's command are two identities. A whole document -- one added on the unit's
branch, or the last-guard entry below -- is identified by its frontmatter exactly as written and its body
whitespace-collapsed with Item checkbox state dropped (`_document_value()`), so whitespace inside a
frontmatter value still counts. A side that does not parse is digested from its exact text -- no
normalization can be trusted to leave a scalar alone there -- so two different broken heads never share an
identity; `_TOMBSTONE` stands only for an absent location or document.

**Only an Item's checkbox state is ignored.** A `- [ ]`/`- [x]` bullet under a unit's `**Items**:` label is
compared with its state dropped, in this unit's rows and in another unit's row 9 alike. A checkbox anywhere
else -- the Background, the intro, a unit's Rollback prose -- is ordinary text, and ticking it is a change
in that region's own tier.

**Row 15 is emitted, not assumed.** Every region of the document is compared by some row: acceptance
criteria as their raw manifest mappings (a key `AcceptanceCriterion` does not model still changes the
criterion), this unit's manifest keys no row names as their own blocking `unattributed` entries, and a
reordering of `pr_units`, `## PR` headings, this unit's `files:` or its criteria as one more -- `files:`
membership is row 1's, its order is not. Order is compared over occurrences, so a repeated entry keeps its
own position and a reorder among duplicates still blocks beside a reported addition. The body is
partitioned by the rows in full; the frontmatter is compared as parsed values, so its text is checked on
its own (`_frontmatter_text_changes()`), from PyYAML's scanner and composed node tree rather than a line
scan. A comment is the non-blank text between two scanner tokens, so a `#` inside a quoted or block
scalar is a value, never a comment. A comment trailing a token on that token's own line is anchored to the
YAML path of the node it follows (the last to end before it, the innermost on a tie), so appending an item
after `- a.py  # keep` leaves it where it was; a comment on a line of its own is anchored to the first node
after it. A comment anchored elsewhere than before is a change. Nodes pair by path -- mapping keys by
constructed value, sequence items by their `index`/`id` read as the owning row reads it
(`str(value).strip()`, so `02`/`2` and `"1"`/`1` name one item), this unit's `depends_on`/`files` items by
their stripped string, other items by value plus occurrence -- so an insert before an item never shifts
its path. Whether a paired node is unchanged is judged as its owning row judges it: row 7 reads this
unit's scalar fields as stripped strings and rows 1/7 read its lists as stripped strings, row 5/6 reads
`acceptance` as `entry.get("acceptance") or []`, everything else is compared as typed constructed values.
This owner reading is computed from `_construct()` on WHATEVER shape the node has, before comparing node
types at all -- `files: null` (a ScalarNode) and `files: []` (a SequenceNode) both read as `[]` to
`_strs()`, so `_respellings()` computes `_semantic_key()` first and only then asks whether the two sides
share a node type; the earlier order returned out of the comparison on the type mismatch before the
owning row's reading was ever taken, which is exactly how `files: null` next to `files: []` (or
`acceptance: null` next to `acceptance: []`) went unseen. A paired node unchanged in that sense whose
spelling (a quote style, `01` for `1`, this unit's `index: "1"` for `index: 1`) or SHAPE (`null` for `[]`)
differs is a respelling, and so is a mapping whose shared keys changed order; a node whose value changed
belongs to a row above, and only its unchanged descendants are looked at -- a genuine type change with a
different owner-normalized value (`files: null` next to `files: [a.py]`) is left to that row alone, since
recursing into a mismatched shape's children has nothing to pair against. Sequence order is not recorded
here, since every sequence's order already belongs to a row.

**A mapping key present once on each side is the ordinary case; a count that differs is its own check.**
Every row that reads a manifest key does so through the constructed dict (`_construct()`, and every raw
`entry`/`base.manifest` a row reads), which -- like `yaml.safe_load()` -- silently keeps only the LAST
occurrence of a repeated key. A duplicate whose kept value is unchanged, or an addition/removal that
collapses to that row's own missing-key default (`profile: null` next to an absent `profile`, `acceptance:
null` next to an absent `acceptance` -- row 5/6 reads `entry.get("acceptance") or []`), is therefore
invisible however carefully that row is written. `_duplicate_or_absent_residuals()` groups a mapping's raw
`(key, value)` pairs by the key's own value -- every occurrence, not collapsed -- and for each key whose
occurrence count differs between base and head (added, removed, or duplicated) compares what the owning
row would read from the LAST occurrence on each side (`_absent_semantic()` standing in for a side with
none): if that reading is unchanged despite the raw occurrences differing, the row above cannot see it, so
this is one more blocking `unattributed` entry. A key whose duplicate genuinely carries a different value
is left alone here -- the owning row already reports THAT, and this check does not repeat it. Reached at
every mapping level the walk visits, not only this unit's own fields, so another unit's duplicated key
(row 9's `_unit_blob()` reads the same collapsed dict) is caught the same way.

**A `files:`/`depends_on:` item `_strs()` drops is the sequence counterpart.** Row 1 and row 7 build their
comparison list through `_strs()`, which strips each item and then filters out any that go empty --
`_strs(["a.py", "", "c.py"])` is `["a.py", "c.py"]`. Such an item's own presence, absence or respelling
never changes what `_strs()` returns, so it is invisible to those rows regardless of what else changed in
the same list. `_dropped_item_residuals()` collects every scalar item that test drops, on each side, and
compares them as an unordered set: if that set differs -- an empty or whitespace-only item added, removed
or reworded -- while `_strs()`'s own output is unaffected, this is one more blocking `unattributed` entry,
added whether or not a real item was also added in the same `files:`/`depends_on:` list. Scoped to `_LIST`
only (this unit's own `files:`/`depends_on:`): another unit's dropped item is already inside row 9's whole-
entry blob, which serializes the raw list unfiltered, so no second entry is needed there.

Any comment difference, respelling, key reorder or occurrence residual -- mapping-key or sequence-item -- is
one blocking `unattributed` entry. These row-15 entries are added whatever else the delta holds -- a moved
comment, a respelling, a key reorder, a duplicate/absent key or a dropped list item that arrives with a
reported `files:` addition, or with another value change in the same frontmatter, still holds the unit. As
a last guard, a document that still differs with only Item checkbox state dropped while no row produced
anything gets one more.

**Fail-closed on a document that does not parse.** `_parse_side()` returns a reason, not a `_ParsedPlan`,
when `plan_compile._parse_manifest()` returns `None` on either side, `parse_manifest_units()` reports any
defect (a manifest index with no matching `## PR <N>:` heading among them), a manifest index repeats, or a
heading has no matching manifest entry (checked here independently, since `parse_manifest_units()` only
checks the other direction). Also when `parse_manifest_units()` itself raises: that function reads a
unit's `files:`/`depends_on:` as `(raw.get(field) or [])`, unguarded, so a non-list, non-string, non-`None`
value there (`files: 5`) is a `TypeError` -- plan text an agent can edit, not a shape `plan_compile` itself
validates. `_parse_side()` calls it inside `try/except (TypeError, AttributeError, ValueError)` and turns
the exception into the same `(None, reason)` this whole check already returns for every other manifest
defect, `plan_compile` itself untouched.
`diff_contract()` then returns ONE blocking entry naming the parse failure and compares nothing else --
never a skip, never an exception out of `run_final_stage()`. Uncaught, that exception would have
propagated past `final_phase._plan_contract_diff()` into `orchestrate._process_unit()`, whose own
`except ModelUnavailableAbort` does not catch it -- the unit would end with no blocking list at all rather
than held. An unparseable BASE is held deliberately, not as a side effect: nothing can be attributed to the
unit when the baseline itself does not parse.
`## PR <index>: <title>` heading LINES are walked independently of `plan_compile._sections_by_index()`
too (`_parse_side()`'s own `heading_pairs`) -- that helper starts each section at `m.end()` and keeps one
value per index, discarding every heading's title and the earlier of a repeated index, so neither a
retitled heading nor a duplicated index would be visible through it. The same walk bounds every unit's
section at the next `## ` heading of ANY kind: `_sections_by_index()` ends a section only at the next PR
heading, which would hand the last unit the whole `## Open decisions (human)` section and count an entry
edit twice, once blocking and once as that unit's reported body. The text before the first `##` is row
11's in full -- the H1 is searched only there, so prose above it is compared and a `# ` line in a later
code block is never taken for it. Under `## Open decisions (human)`, `open_decisions._entries()` collects
the entries (row 10), a repeated key kept as `<key>#2`; whatever else that section holds is compared as
row 12. Manifest structure and Open decisions entries still come from
`plan_compile.parse_manifest_units()` and `open_decisions._entries()` as they are (private helpers both, the same cross-module practice `orchestrate` and `gh_review` already use
on `pr_cycle._manifest_changed`/`_head_sha`) -- `plan_contract.py` is in neither module's `files:`.

**Placement inside `run_final_stage()` is load-bearing, not incidental.** The check runs after the
pre-merge push gate (the `remote_head()` comparison and the `git push origin HEAD` it guards) and after the
post-push `gh_review.run_gh_review()` watch -- which re-enters the whole round rather than falling through
when it commits a fix of its own, so the check never reads a head that watch has since replaced -- and
before the `ledger.stop_requested()` check and `await_merge_readiness()`. Every earlier step in the phase
only MIRRORS its commits with `push_backup()`; the push gate is the first point where a final-audit or
gh-review fix that edited the plan is anything but local-only. Held any earlier, the PR on GitHub would not
yet carry the change the hold's comment asks a human to read, and the accept path -- merging that PR --
would drop exactly the edit it was meant to accept. After the gate, the held `HEAD` is the PR's own remote
head, so the comment's marker (`<!-- reasona:plan-contract:<head sha> -->`) names a sha the PR actually
carries. The document is read via `git merge-base HEAD <base>`, `git ls-tree` and `git show
<rev>:<path>` inside the unit's own worktree -- git objects, never the working tree, so an uncommitted edit neither triggers nor
escapes the check -- and `orchestrate._process_unit()` resolves `plan_path` once, relative to the
repository root, the same way `dispatch_unit_cycle0()` already resolves it for the cycle-0 prompt (valid
identically in the top-level checkout and any unit's own worktree, since both are cut from the same
tracked tree).

**The squash merge itself is pinned to the verified head, not just the comment.** Naming `local_sha` in
the comment's marker is not enough on its own: the gap between this check reading `local_sha` and
`squash_merge()`'s later `gh pr merge` call still spans `await_merge_readiness()`'s own wait, during
which another actor could push a further commit -- including one that rewrites the very contract this
check just cleared -- and an unpinned `gh pr merge` would squash whatever GitHub's PR head happens to
hold by then, never re-reading it. `squash_merge()` is called with `match_head_commit=local_sha`, which
`gh pr merge` sends on as `--match-head-commit`; GitHub refuses the merge with
`Head branch was modified. Review and try the merge again.` if the PR's actual head no longer
matches. `is_head_mismatch_failure()` recognizes that text and re-enters the round loop (bounded by
`outer_rounds_cap`, the same cap every other re-entry here uses) rather than treating it as an
ordinary merge failure -- so the round reverifies every gate, this check included, against whatever
the new head actually is, instead of merging code no gate in this round has seen.

**Present, absent and unreadable are three states.** `_read_plan_blob()` tells a path missing at a
revision (`git ls-tree` succeeds with no output) apart from a read that failed; a failed `git merge-base`,
`git ls-tree` or `git show` is one blocking `unreadable` entry, never a skip, so a git failure cannot turn
the gate off. Its identity names each side's revision and what reading it found, so the same failure at a
different merge base or `HEAD` is a different identity. The check reads, and the comment's marker names,
the head the push gate verified against `origin` (`local_sha`). With no such sha there is no marker to
name, and an unmarked comment would repeat on every re-run, so no comment is posted; the unit is held with
that reason only when the blocking list is non-empty, and a reported-only delta still merges.

**Two absence cases, handled separately.** Absent at BOTH the merge base and `HEAD` is the ordinary shape
of a plan still local to the operator's checkout (`orchestrate.plan_upstream_warning()` already warns about
this and does not block) -- nothing to compare, the check is skipped with a console line, and the unit
still merges. Absent at the merge base but present at `HEAD` means the unit added the plan document on its
own branch, the largest contract change there is: `plan_contract.whole_document_change()` returns the whole
document as one blocking entry, with the same reason, comment and ways out as any other blocking list. (The
reverse -- present at the base, absent at `HEAD` -- is not one of PR 3's own enumerated cases; this
implementation treats a removed plan document the same way, blocking, for the same fail-closed reason,
rather than merging a unit whose branch deleted the plan entirely.)

**The push gate is a precondition for the COMMENT, not for the check.** Under `--no-merge`,
`run_final_stage()` returns at its open PR BEFORE the push gate ever runs (`if not merge: return
TailResult(status=PR_OPEN, ...)`) -- so the check runs there too, at that earlier point, reading whatever
is committed in the worktree regardless of whether it has been pushed. Both lists are folded into the
`PR_OPEN` reason (and so into `orchestrate.PlanRunResult.render()`'s line for the unit, via
`UnitOutcome.reason = tail.reason`) for an operator inspecting before merging by hand -- exactly who the
lists are for -- but no PR comment is posted (the head is still local-only; a comment would name a sha the
PR does not carry) and nothing is held, since the run is already stopping at the open PR that `no_merge`
(`[key: gate-switch]`) rests on regardless of what the check found. A `reported`-only change past the push
gate merges normally, and its entries are listed, one per line, in the squash-merge `TailResult.reason`, so
`PlanRunResult.render()` prints them under the unit's own line -- `orchestrate.py` needed no change beyond
threading `plan_path` through, since `UnitOutcome.reason` already carries `tail.reason` verbatim for every
status this check can produce. A `plan_path` outside the repository is reported on the console and skips
the check.

**The comment helper is `gh_review.post_comment()`, `_post_reply()`'s own `gh api .../comments` call
extracted** with the marker-and-dedupe behaviour added as a PARAMETER rather than built into the function:
given a marker, it lists the PR's existing comments first (`gh api .../comments --paginate -q .[].body`)
and posts nothing when the marker string already appears in one of them, or when that listing itself fails
-- posting blind after a failed listing would add a second once-per-head comment on the next re-run whose
listing succeeds; given `None`, it posts blind and
best-effort exactly as `_post_reply()` always has. `_post_reply()` itself now calls `post_comment()` with no
marker, so gh-review's own fix replies -- keyed by review anchor and short sha, meant to post once per fix
rather than once per head -- gained no marker line and are not suppressed by this check's own comment (or
by each other). This check passes a marker naming the head sha it just read, so a re-run that lands on the
same head posts no second comment; the dedupe state lives on the PR itself, not in the ledger, so this PR
adds no ledger field.

**Why `ship-plan`'s own merge path does not run this check.** `run_final_stage()` is `run-plan`'s ship tail
for a PR UNIT -- code that implements what a `## PR <N>:` section describes. `ship-plan` ships the plan
DOCUMENT itself (authored through `make-plan`), and builds its own equivalent merge tail directly from
`final_phase.py`'s lower-level helpers (`sync_main()`, `is_up_to_date()`, `squash_merge()`, ...) rather than
calling `run_final_stage()` -- see that module's own docstring, "Why this is not `gh_pr.run_gh_pr()` called
with a different unit." There is no `unit_index` to diff a plan document's own contract against when the
document being shipped IS the artifact, not a unit that implements one described elsewhere; the two merge
paths diverged for exactly that reason before this check existed, and this check does not reach across it.

## 3.150 Resolving a held unit from `run-plan`: `--accept-plan-change`/`--reject-plan-change`

§3.149 holds a unit at the merge; this section is how an operator releases it without leaving GitHub or
hand-editing a worktree. `docs/plans/07-contract-gate.md` PR 4 adds two run-plan flags, `reasona.ledger`'s
own record of a hold, and the run-scope/merge-check changes both flags need.

**The hold record.** Every time §3.149's check is about to `_blocked()`, `final_phase._save_contract_hold()`
writes `reasona.ledger.save_contract_hold()` a record built by `plan_contract.build_hold_record()`: both
plan blobs (`base_blob`/`head_blob`, read with `git rev-parse <rev>:<path>` via the new
`_plan_blob_sha()`) and every entry `diff_contract()` returned, blocking AND reported, as
`plan_contract.change_entry()` dicts (`category`, `tier`, `location`, `description`, `base_digest`,
`head_digest` -- everything `ContractChange.identity` needs to be read back). The `reported` entries are
recorded even though §3.149 never holds a unit on them alone: an acceptance makes the held text the unit's
contract, so anything the delta does not carry is text no acceptance covers -- see *identity equality*
below. A later hold overwrites the record (`ledger.save_contract_hold()` replaces `data["contract_hold"]`
wholesale); a merge clears it (`ledger.clear_contract_hold()`, called once, right after `squash_merge()`
succeeds -- never inside the ACCEPT-matches branch itself, since a later step in the same round -- the
readiness wait, `squash_merge()`'s own race classification -- can still fail and re-enter, and the record
must survive that). The record lives in the unit's own `ledger.json`, the same file `known_pr_url`/
`progress` already share, keyed the same way every other unit-scoped fact is (`plan_name`, `stage_name`).

**Both flags are per-run instructions, resolved once, before any dispatch.** `cli.py`'s
`--accept-plan-change`/`--reject-plan-change` (`INDEX[,INDEX...]`, parsed the same way `--until-pr` is)
reach `orchestrate.run_plan()` as two `list[str] | None` parameters; `run_plan()` calls
`_resolve_plan_change_flags()` immediately after computing `units` (before `ledger.reset_allowances()`,
before any worktree is touched) and raises `PlanError` -- refusing the whole run, the same shape
`resolve_named_pr_closure()`'s own refusals already have -- for: a named unit not in the plan; a unit
appearing under both flags; a unit outside a named `--until-pr` closure (the STARTUP closure, used for this refusal only -- the
closure that filters the run is recomputed with `resolve_named_pr_closure()` on the list with accepted
`UnitPlan`s substituted and re-ordered by `order_units()`, before `_apply_reject_resolutions()` writes
anything, so a unit an accepted `depends_on` adds is part of the run, settles `stopped` outside the
accept scope, and blocks the accepted unit that depends on it); a unit with no hold
record (`ledger.read_contract_hold()` returns `None`); for `--reject-plan-change`, a unit with no worktree
left; for `--accept-plan-change`, a held blob that cannot be read (`git cat-file blob <sha>` in the unit's
own worktree), that does not parse (`plan_contract.parses_cleanly()`, PR 3's own fail-closed rules), that
does not validate (`orchestrate.resolve_plan_units()` on the held text -- manifest defects, profile
conflicts, the Open decisions gate), or that carries no unit at the named index. Every error names the unit
and the reason. `cli.py` separately refuses `--restart` combined with either flag, BEFORE
`orchestrate.restart_units()` ever runs -- restart discards the very worktree and ledger state a resolution
reads, so the same refusal raised inside `run_plan()`'s own startup would arrive too late.

**`--reject-plan-change` is a preparation step**, the same shape `restart_units()` already is for
`--restart`: `orchestrate._apply_reject_resolutions()` runs after resolution and after the accepted-unit
substitution, before `ledger.reset_allowances()` and before any dispatch. The CLI's absolute plan path is
made repository-relative first (`_repo_relative()`, the boundary `_process_unit()` already uses). For
every rejected unit, `git merge-base HEAD <base>` finds the base revision and the plan-contract check's
own three-state read (`final_phase._read_plan_blob()`) reads the document there -- all of them before any
worktree is written, so a read failure leaves every worktree and hold record as it was. PRESENT restores
the base blob's exact bytes into the worktree and index with `git checkout <merge-base> -- <path>` (never
a text read written back, which would turn a CRLF document into LF); ABSENT -- a plan document the unit added on its own
branch, which §3.149 holds -- restores that absence with `git rm`; only UNREADABLE is an error. The
restore is committed (`chore: restore plan document (--reject-plan-change <N>)`, limited to the plan
path so nothing else already staged is folded in) when it actually differs from `HEAD` (`git diff
--cached --quiet HEAD`, exit 1; a double-apply commits nothing and still clears the hold). Every failure
-- a path outside the repository, merge-base, an unreadable read, checkout/rm, diff, commit -- raises
`PlanError` naming the unit (and any unit this call already restored), so scheduling never starts on a
rejection that did not land. `ledger.clear_progress()` and `ledger.clear_pr_url()` run right after a
verified restore or a genuine no-op, and `ledger.clear_contract_hold()` only after both -- a process
killed between the restore and this unit's own dispatch (`_run_units_concurrently()` runs every
rejected unit's restore before ANY unit is dispatched) must not leave a stale `pr_url`/`progress`
behind once the hold that named this the forced-re-review path is gone; ordering the hold clear last
means an interruption before it lands still leaves the hold in place, so a retried
`--reject-plan-change` sees the same idempotent no-op restore described above. Nothing else about the
run changes for a `REJECT` unit -- no scope restriction, no special
merge-check path (§3.149's ordinary check runs again once the restore's own edit reaches `HEAD`, over what
is now an unchanged document, and finds nothing to hold).

**A plain re-run of a still-held unit is held again.** No acceptance is ever read back from the ledger.
On the unresolved path, a merge check whose fresh delta has nothing blocking still holds when the ledger
carries a hold recorded for the very head being checked -- nothing has changed since that hold was placed,
even when its own delta is empty (an acceptance gone stale by complete withdrawal records `entries: []`).
A later commit, such as a by-hand restore, moves the head and is judged afresh, which keeps the manual
reject path working. A stale-acceptance hold's comment carries its own marker,
`<!-- reasona:plan-contract-stale-acceptance:<base sha>:<head sha> -->`, since the original hold's
`plan-contract:<head sha>` marker would otherwise suppress it whenever only the merge base moved.

**`--accept-plan-change` replaces the unit's `UnitPlan` for this run.** `_resolve_plan_change_flags()`
returns, per accepted index, the validated `UnitPlan` `resolve_plan_units()` resolved the held text to;
`run_plan()` substitutes it into the scheduling list (`[plan_change.accepted_units.get(u.index, u) for u in
units]`) and re-runs `order_units()` over the result, since a substituted `depends_on` can change the
topological order the startup plan produced. Every later read of `up.unit` inside `_process_unit()` --
`_write_acceptance_file()` (so the ship gate's `acceptance.json` is compiled from the accepted criteria),
`_dispatch_cycle()`'s `files=`/`pr_section=` (so the scope check and what review/scan judge the diff
against are the accepted section), the profile already resolved onto the substituted `UnitPlan` -- sees
the accepted contract. `_shares_source_files()`/`order_units()` schedule on the accepted `depends_on`/
`files` the same way, since they read the same substituted list. Nothing is taken from the accepted text
for any OTHER unit -- only the named index's own `UnitPlan` is replaced.

**The run scope: an `ACCEPT` run executes only the units it names.** `_PlanChangeResolutions.scope` is
`accept_set | reject_set` when `accept_set` is non-empty, else `None` -- so `--reject-plan-change` alone
never restricts a run (REJECT restores the base text and changes no other unit's contract, so the rest of
the run proceeds exactly as it always did), but ANY `--accept-plan-change` does. `_run_units_concurrently()`
receives `scope` as `resolution_scope`; `_resolve_immediately()` settles every unit outside it `stopped`
(not `skipped` -- nothing about a dependency failed, the operator simply did not ask for it this run)
UNLESS that unit has already shipped (`ledger.unit_status(...) == "shipped"`, or a merged PR
`_shipped_on_github()` matches -- checked first -- there is
nothing left for the scope to protect a shipped unit from), naming the fresh re-run that will pick up the
merged plan once the accepted unit(s) land. This is why the accepted text's authority over units it never
named is closed by NOT RUNNING THEM, rather than by validating their entries too: the accepted text can
rewrite another unit's section or an Open decisions entry (both blocking rows in §3.149's table), and the
only way to guarantee nothing merges under a contract the operator just replaced is to not dispatch it at
all this run.

**Both resolutions force the unit back through review, unconditionally.** `_process_unit()` drops
`known_pr_url` whenever `plan_change_resolution is not None`, checked BEFORE the existing
`_manifest_changed()` fallback (so a resolved unit never falls through to that conditional at all): under
`ACCEPT` the diff has never been judged against the accepted section, full stop, and under `REJECT` the
cases `_manifest_changed()` misses by construction (a hold over ANOTHER unit's entry or an Open decisions
entry -- `_manifest_changed()` only fingerprints this unit's OWN `files:`/section -- and an edit landing
after the last review/scan snapshot, as a final-audit or gh-review fix commit does) are exactly the ones a
rejected change most needs re-reviewed. `_process_unit()` also clears the unit's review/scan checkpoint
(`ledger.clear_progress()`), keyed on the resolution alone (`known_pr_url` is always `None` under
`--no-ship`), because `run_pr_cycle()` otherwise reads a `phase="scan"` checkpoint straight off the ledger
(`resuming_into_scan`) and skips review.

**The merge check under `ACCEPT`: identity-set equality, or the blob fast path.** `run_final_stage()`
takes a new `plan_change_resolution` parameter; when it is `ACCEPT` (and a plan path is known), the
ordinary "any `blocking` entry holds" rule is replaced by `plan_contract.accepted_delta_matches()` on
EVERY merge check, whether §3.149's check found a delta or an empty one: `True` when BOTH recorded blobs
(`ledger.read_contract_hold()`, read fresh at the merge check, never threaded from startup) are known and
still equal the document's current blob at the merge base and at `HEAD` (`_plan_blob_sha()` again, on the
revisions `_plan_contract_diff()` itself just used) -- the fast path, both halves required because a
moved base with an unmoved head is a different delta, and never taken on a record whose blob read failed
-- OR when the FRESH delta's identity set (`{c.identity for c in blocking + reported}`, spanning BOTH
tiers) equals the recorded one. Equality, not containment: an identity the record does not carry is
contract the operator never read (whichever tier), and one the record carries but the fresh delta no
longer does is contract the operator read and the unit then withdrew -- a one-way containment test would
pass that second case vacuously, letting a reverted Item or a reverted new-`id` criterion merge with the
ship gate having already run criteria compiled from text `HEAD` no longer holds. A fresh delta that is
empty while the record is not -- the unit reverted the whole accepted change, or another unit's merge
absorbed it -- is a strict subset too, and holds the unit again. On a match, `contract_blocking`/
`contract_reported` are both cleared (the unit merges even over an entry that started life `blocking`,
since accepting IS what makes that entry not hold this run), and both the run's own reason/summary and a
PR comment (marker `<!-- reasona:plan-contract-accepted:<head sha> -->`, posted once per verified head,
none without one) state that the operator accepted the change via `--accept-plan-change <N>`. On a
mismatch, the unit is held again with the FRESH list: `_save_contract_hold()` REPLACES the stale record
with the fresh delta, an empty one included, since a later acceptance binds to the delta this hold asks a
human to read; the comment/reason lists every recorded entry the fresh delta no longer carries, says the
acceptance is stale and names both flags as the next step. As on the ordinary path, no verified head
(`local_sha is None`) means no marker and no comment. `REJECT` needs none of this special-casing at the
merge check -- by the time a rejected unit reaches it, the base text is already what `HEAD` carries, so
the check's own ordinary "no diff, no hold" path already handles it.

**Why blob equality alone is not the whole story.** The unit branch syncs with the trunk during the final
stage (`is_up_to_date()`/`run_final_stage()`'s own sync), which moves the merge base -- and the head blob
along with it -- whenever another unit's own plan edit merges in between. `diff_contract()`'s own baseline
moves with the merge base, so it returns the SAME entries, on the SAME locations, over the SAME text either
side of that sync; the identity set stays equal even though neither blob does. Blob equality is the cheap
fast path for the ordinary case (nothing else merged in the meantime); identity equality is what actually
preserves the "the operator saw this exact delta" property, and only because `ContractChange.identity` is
value-sensitive on both `base_digest` and `head_digest` (§3.149) -- a second, unread rewrite of an already-
accepted location produces a DIFFERENT identity at the same location, so it cannot merge under the first
rewrite's acceptance.

**Two ways out, PR 3's blocked reason and README now say.** `plan_contract._WAYS_OUT` and the README's own
"Putting a person before the merge" companion section both lead with `--accept-plan-change <INDEX>`/
`--reject-plan-change <INDEX>` and keep the GitHub-merge and by-hand-restore paths as documented manual
equivalents -- PR 3's own caveat on the by-hand restore (whether it also orders a new review depends on
where the edit was, so read the PR first) stays attached to that manual entry only, since
`--reject-plan-change` makes the review unconditional instead.

## 3.151 An escalated Open-decisions entry gets a readable name -- `[key: ...]` the slug, `[sig: ...]` the matcher

Before this change `## Open decisions (human)`'s `[key: ...]` tag carried two unrelated things at once on
an escalated entry: the NAME a human reads and cites from PR prose, and the exact token-signature string
`finding_key.make_key()` produces (`PR-14|bump를-b용-causal_part도-causal_part를-id를-items-layer-payload별-
pr-regression`, sorted tokens capped at ten, unreadable as a question). `check_plan._open_decisions()`,
`orchestrate._plan_escalated_keys()` and `orchestrate._record_escalations()` all matched on that one
string, so a human-readable name and a machine matcher were one field. Measured on
`target-repo` plan 59 (make-plan CONVERGED and shipped): 15 of 35 Open-decisions entries carried
a signature as their name; the `PR-14` entry decided whether three layers share one `schema_id`, and
nothing in the key above said so.

The two roles now live on two tags, both on the column-0 `- [key: <key>]` entry `check_plan.py` already
parses. `[key: <slug>]` is `dev`'s own short kebab-case slug for the question -- the same shape a
human-authored entry already used (`schema-id-reset`) -- whether or not the entry is escalated. `[sig:
<signature>]`, present only on an `escalated: <reason>` entry, carries `finding_key.make_key()`'s token
signature VERBATIM: rendered beside the finding by `roles.Finding.line()` (`[sig: ...]`, no longer `[key:
...]`) and copied by `dev` into the entry unchanged -- the "never re-derive one from prose" rule PR 1
already had, now attached to the signature instead of the name. A slug is `dev`-written rather than
orchestrator-derived because only `dev` holds the finding's prose; a derived slug would have to come
from the same token set the signature already collapses, reintroducing the defect above.

**Placement.** `[sig: ...]` sits on an INDENTED CONTINUATION line, never on the entry's first bullet
line, because `open_decisions.entry_summary()` and `report._open_decision_entries()` both build their
operator-facing label from the entry's first line only -- a signature written there would put the
unreadable string straight back in front of the human on the Open Decisions Gate and in the
converged-run report, which is the defect this change removes. `check_plan._open_decisions()` itself
joins the whole entry before searching it, so the placement costs that reader nothing.

**Anchoring.** `escalated: <reason>` and `[sig: ...]` are each required to OPEN their own continuation
line (indentation required, an optional `-` bullet marker, then the tag) in the two consumers that read them --
`check_plan._ESCALATED`/`_SIG_TAG` and `report._ESCALATED` -- reusing the shape
`open_decisions._DECIDED_LINE` already uses for `decided:` rather than inventing a second one. An entry
that merely QUOTES the word `escalated:` inside its prose (this plan's own `[key: legacy-signature-keys]`
entry does, twice, while deciding what happens to a legacy name) is therefore not classified as escalated
by either reader -- left unanchored, the missing-signature advisory below would have fired on an entry
that escalated nothing. `decided:` itself keeps its unanchored match in all three of its readers
(`check_plan`, `report`, `open_decisions`): anchoring it here would move run-plan's Open Decisions Gate
and `check_plan`'s `decided` count apart from each other unless all three changed together, a different
deliverable from this one.

**Which consumer reads which tag.** `open_decisions` (run-plan's Open Decisions Gate), `plan_doc` (the
shipped PR body's undecided-key list) and `report` all read `[key: ...]` as the entry's NAME, unchanged by
this PR since that is what it already was for a non-escalated entry and now is uniformly. Only the
MATCHER's readers change: `check_plan._open_decisions()` parses `[sig: ...]` beside `[key: ...]` and
reports both (a valid `[key: ...]` is still required for either); `orchestrate._plan_escalated_keys()`
reads the plan file's own `[sig: ...]` values into the durable half of `_effective_escalated_keys()`;
`orchestrate._record_escalations()` parses the run-state half out of the dev's `ESCALATED:` RESULT
field the same way, scanning for `[sig: ...]` instead of `[key: ...]`. What each of those two readers
does with the VALUE it finds -- `check_plan` keeps it framed and only judges it usable,
`_plan_escalated_keys()` unstamps it, `_record_escalations()` unstamps on the way in, and
`_effective_escalated_keys()` admits `state.escalated_keys` only under the current schema -- is the
follow-on schema stamp's own subject, defined once below rather than twice here.
`finding_key.covered_by_escalated()` and `review_all()`'s drop are unchanged by either PR: both still
compare bare signatures, which is what they always compared -- only where a signature lives, and what
frames it in that store, changed.

**A missing `[sig: ...]` warns, it never blocks.** An anchored-`escalated:` entry with no `[sig: ...]`
goes into `check_plan.check()`'s `advisories` list, delivered to `dev` as an `ADVISORY` finding
(`orchestrate._advisory_findings()`) and rendered as an `advisory:` line in the converged-run report --
`dev` is the right audience, since `dev` is the one that writes the entry. The reviewer never sees this
report (`roles.review_prompt()` passes it none); it learns both tags from the injected
`roles.plan_format_block()` fence instead, the ONE place they are defined -- `dev_fix.md` says only what
`dev` DOES with them (write `[key: ...]`, copy `[sig: ...]` verbatim), never restating the fence's
definition (the hand-copy `tests/plan/test_roles.py::test_no_role_prompt_restates_a_fenced_rule` forbids
elsewhere), and `review.md`'s Open-decisions check now names the `[sig: ...]` VALUE, not the entry's
`[key: ...]` spelling, as the one thing that must never be rewritten. The entry contributes no key to
`_plan_escalated_keys()` until a signature is added; the run continues, and the finding behind it is
simply raised again next cycle and re-escalated under both tags -- recoverable inside the run, unlike a
block that would stop a plan mid-flight until a human edited its document. There is no fallback to the
`[key: ...]` value for a missing signature: a legacy name is a signature the current tokenizer no longer
produces (`8ebf62a` changed what `signature()` outputs), so reading it back would match nothing while
looking as though the drop still worked -- `[key: legacy-signature-keys]` is the decision that rejected
the fallback on exactly this ground.

**Why the signature lives in the document at all, rather than only in `state.escalated_keys`.**
`_plan_escalated_keys()` reads the plan file fresh every cycle specifically so that a lost or corrupt
`state.json` cannot resurrect an already-escalated finding -- SKILL.md's "State & recovery" durability
guarantee (`[key: signature-home]`). A mapping held only in run state would take that guarantee with it:
an entry whose signature cannot be recovered from the document itself re-escalates a decision the human
has already made.

**A side effect: decision-scope keying now reaches an escalated entry too.** `open_decisions.
decision_keys_cited()`'s citation pattern accepts a lowercase kebab-case slug only, never uppercase
`PR-`, `|`, or Hangul, so a signature-named entry never matched it -- decision-scope keying reached only
human-authored entries, none of the escalated ones a reviewer actually re-raises. Once an escalated
entry's `[key: ...]` is a slug like every other entry's, a citation of it gets the `decision` scope and
its subset match (`finding_key.covered_by_escalated()`), rather than a `plan-level` token signature a
rewording moves.

**A follow-on PR anchors the `repo` scope on the same principle: a symbol, not a line.** A repo-scope key
used to be `<path>:<line>`, matched by equality -- stable within one run, but a line number is not a name:
every unrelated merge above it moves it, so the SAME defect re-cited next cycle produces a different key
and never recurs. `[key: repo-key-anchor]` replaces it with `<path>:<symbol>` when the reviewer's ref
carries one: `make_key()`'s `_REF` pattern reads `<path>:<line>` or `<path>:<symbol>` off the SAME ref
string, and the FIRST CHARACTER after the colon decides which -- a digit opens a line, whatever follows
it (`142`, the range `142-150`, a citation that kept its trailing `,` or `)`), and anything else opens a
symbol (`parse_header`, `Type::method`, `L142`). Requiring the whole remainder to be digits instead read
a range as a symbol and built a repo key out of line numbers with no substitution reported, which is the
defect this anchor exists to remove. §3.79 rejected a ref prefix of this same shape once already -- the
space-separated `<plan-or-repo path + symbol (line optional)>`, whose `_LINE_REF` `\S+` backtracked onto a
hyphen inside the path. This anchor differs where it matters: `<path>:<symbol>` is a single whitespace-free
token joined by the same colon `_LINE_REF` already reads for a line, never a space, so it never enters the
backtracking path §3.79 closed. A symbol keeps both properties the
line alone and a token signature each keep only one of: it survives an unrelated edit above it (a path
does too, a line does not), and the reviewer cannot reword it (a token signature can be). When the ref
carries a line instead, the key falls back to `<path>|<signature>` -- option (ii) from that decision,
never option (i)'s bare `<path>` alone, which would collapse every finding in one file onto the false
recurrence `_STOP`'s own comment warns about. The fallback is reported, once per finding, through the
`warnings` list `finding_key.append_cycle()` already returns for a finding that tokenizes to nothing --
`review_all()`/`final_review()` extend their own `warnings` with it, which `run()` already threads into
the converged-run report's `WARNING:` lines, so no new channel opens for it.

**The ref prefix names identity; the finding's own text still carries evidence.** `_parse_finding()`
reads only the FIRST token of a RESULT line as the ref, so a finding can be IDENTIFIED by `repo
file:symbol` while its own text still CITES an exact `repo file:line` for a human to jump to -- `review.md`
and `final_review.md`'s RESULT template spells this split directly: `<plan file:line | repo file:symbol>`.
A finding about the PLAN document is identified by the line it sits on, because the plan is the one
artifact this loop itself edits every cycle and a line inside it is meaningful for exactly this run. A
finding about the REPOSITORY is identified by the symbol the reviewer read, because the repository is
reconciled against a live tree several plans may be moving at once -- `review.md` already told the
reviewer this in prose ("a shifted line number is expected, not a defect"); the ref field now agrees with
the instruction above it. `tokens()`'s own `_PATH` pattern absorbs a `:<symbol>` suffix the same way it
already absorbed a `:<line>` one, so a reviewer who spells a repo citation out in prose
(`src/a.rs:parse_header`) does not leak the symbol into a `plan-level`/`PR-<n>` signature and shift it
there instead. That suffix is the SAME whitespace-bounded token `_REF` accepts, not a narrower character
class: a narrower one splits the citation mid-symbol and leaves the tail behind as a token, so a dotted
`Config.load` left `load` and a generic `foo::<Config>` left `config` -- and rewording one valid symbol
form into another then moved a signature that had already shipped in a plan.

**Every key this and the two related PRs (the tokenizer fix, the repo-scope change here) touch is
STAMPED with the schema that built it, because a stale one is silently PRESENT, not missing.**
`finding_key.KEY_SCHEMA` (`k1` as of this PR) names the current shape; `finding_key.stamp_key()`/
`unstamp_key()` are the one writer and the one reader of the frame `<KEY_SCHEMA> <key>` -- a single SPACE,
never a `|` (a key this project builds can contain one of those, in the very fallback two paragraphs up),
so the split is total rather than a guess. Three stores hold a key across this process's own lifetime, and
each answers "what happens to a stale one" differently, because each has a different way of finding out it
is stale:
- The plan document's `[sig: ...]` tag (durable, PR 1's own store) is unstamped exactly once, by
  `orchestrate._plan_escalated_keys()` -- `check_plan._open_decisions()` only DECIDES whether a value is
  usable (`unstamp_key()` returns something), keeping the framed value in its own `escalated_keys`
  output; a foreign or absent stamp is UNUSABLE and takes the same path `[key: legacy-signature-keys]`
  already decided for a missing signature -- an advisory naming the entry, never a violation, and the
  finding behind it simply raises again and re-escalates.
- `state.escalated_keys` carries the schema OUT of the key, on a new `state.State.key_schema` field
  beside it, because `state.json` has fields of its own to hold it in. `orchestrate._record_escalations()`
  is this store's one unstamper: every value `dev` reports goes through `unstamp_key()` on the way in, a
  list inherited under a foreign or absent schema is CLEARED before anything new is recorded (the gate
  runs before the recorder within one cycle, so without the clear the first post-upgrade escalation
  would re-stamp a state whose list still held pre-upgrade keys), and the field defaults to `""` rather
  than the current schema -- a value nothing this release writes can ever equal, so a `state.json` from
  before the field existed reads as unambiguously legacy rather than falsely current. `run()` passes the
  current schema explicitly on a genuinely NEW `State`, so "new run" is never spelled the same way as
  "snapshot from before this field". Either drop -- a foreign value from `dev`, or a whole inherited
  snapshot -- is `dev`-unfixable, so it is reported through `run()`'s own `WARNING:` channel, never a
  `check_plan` advisory (that channel reaches `dev`, who cannot repair run state). `escalated_keys` is
  not this snapshot's only stale key, and the other one cannot be dropped: `pending_dev_findings` is a
  checkpointed cycle's dev-fix INPUT, so `run()` RECOMPUTES each entry's `key` from the `ref`/`desc`
  it still carries (`_restamp_pending_findings()`) before either resumed branch renders it. Left alone
  it would reach `roles.Finding.line()`, which stamps what it is given as current -- certifying a
  string this release cannot produce for `dev` to copy verbatim into a `[sig: ...]` tag. Recomputing
  is what lets the rest of the checkpoint (phase, reviewer context, `ESCALATE` tag, fix text) survive,
  which is the whole reason the field is optional rather than required.
- `cycles.jsonl`, the recurrence substrate `finding_key.recur()`/`codedepth()` read, gets the schema on every LINE instead
  (`finding_key.append_cycle()` writes it unconditionally). `recur()` skips a record whose `key_schema`
  does not equal the current one, absent included -- skipping IS the reset there, because a stale repo
  key is a string this release can no longer build and comparing it by equality would silently match
  nothing while looking as though recurrence still worked. `codedepth()` cannot skip the same way: it
  measures a CONSECUTIVE streak across cycle numbers, so dropping a stale-schema record out of the
  sequence would let the current-schema cycles on either side of it look adjacent, falsely completing a
  streak the schema mismatch should have broken. It instead reads every review-phase record regardless
  of schema and treats a foreign-or-absent one as a STREAK BARRIER -- marked `stale_schema`, forced
  non-drilling, contributing nothing to `seen_repo` -- so it resets a straddling streak to zero rather
  than vanishing from the cycle sequence. The cost is bounded and stated rather than hidden either way:
  an in-place upgrade restarts both the recurrence and code-detail-treadmill histories at the upgrade
  cycle, and `finding_key.audit_cycles()` records the count for an operator who runs it -- nothing under
  `reasona/` calls it today; only the test suite does. Unlike the other two stores, this one does not
  self-reset on a REVERT -- its schema is additive per line, so a reverted `recur()`/`codedepth()` that
  has never heard of the field simply reads every record, stale schema and all, which is safe only
  because a `:symbol` repo key and a `:line` one can never collide.

**Why a line number cannot be part of a name that ships with the plan.** A `[sig: ...]` value is written
into the plan document and lives as long as the plan does -- often across several make-plan runs and the
per-PR implementation after it. A line number is stable only within the one run that computed it: the very
next cycle's edit, by this run or another plan sharing the tree, invalidates it. A key built from one would
therefore drift out from under the plan the moment it was written, which is exactly the defect `[key:
repo-key-anchor]` exists to close for the repo scope specifically -- the schema stamp closes the same
class of drift one level up, for the key SHAPE itself rather than any one key's content.

## 3.152 A session entry is confirmed by use, not saved by warmup -- closing the `claude`/`muse` tombstone

`dispatch.resolve_session()` used to save a session-store entry immediately after `warm_fn` returned, for
every provider alike:

```python
outcome = warm(...)
if not outcome.ok:
    return outcome
session_store.save_session(...)
return SessionResolution(session_id=outcome.session_id, new_session=not provider.warmup_required)
```

For a `provider.warmup_required = True` tool (`codex`, `agy`, `opencode`, `omp`, `cursor`), that ordering
is right: `warm_fn` just RAN the warmup dispatch, and a successful one already created the conversation
the entry is about to name. For `claude` and `muse` (`warmup_required = False`), `warm_fn` dispatches
nothing at all -- `warmup.warm()` returns immediately with a locally generated `uuid.uuid4()` and no
conversation exists under it yet. The conversation is created by the CALLER's own next dispatch, the one
that hands this id to `build_command` under `--session-id` (`claude`) or the identical flag `muse` uses
for both create and resume. Saving the entry here put it on disk before anything existed to point at it.

**Observed directly** (docs/plans/09-session-liveness.md's own incident section carries the full run
excerpts): a `compliance` unit's fix dispatch was killed from outside the run
(`pkill -f "reasona run-plan"`) immediately after `resolve_session()` had already saved its entry. Every
later cycle then took the reuse branch -- the entry was present and its `tool` still matched -- and
resolved `new_session=False`, sending `claude` a `--resume <id>` for a conversation it had never created.
The unit stayed stuck (`No conversation found with session ID: ...`, `INCONCLUSIVE`) until an operator
deleted the entry file by hand; `session_store.clear()` is reachable only from `--restart`, which a run
with units already shipped cannot safely use. `resolve_session()`'s own tool-mismatch guard and
`pr_cycle._warmup_targets()`'s own pre-warm exclusion both already named a version of this failure --
a tool that never created the conversation it is asked to resume -- but neither covers a CREATING
dispatch that dies mid-flight; nothing on the codepath had ever checked for that specific case before.

**The fix moves the write from warm time to confirm time, for these two providers only.**
`resolve_session()` now branches on `provider.warmup_required` after `warm_fn` succeeds: `True` saves
immediately, unchanged from before. `False` saves nothing and returns the `SessionResolution` bare
(`new_session=True`, the id, nothing on disk). The entry is written only by `session_store.
confirm_session()` (new in this PR, same key and fields as `save_session()` plus `created_in`), called
by `agent.dispatch.confirm_session()` -- the one facade both halves go through, so neither builds this
store's key by hand (the store's role field is `model.role`, not necessarily a caller's own dispatch
role/label; see `pr_cycle.resolve_unit_session()`'s own docstring for why that distinction is subtle
enough to be worth a shared owner) -- from the DISPATCH SITE, once that dispatch actually returns having
used the id. A dispatch that dies before returning, or returns having failed, confirms nothing: the next
resolution finds no entry, mints an unrelated fresh id, and tries again. That is the whole fix -- a
tombstone can no longer be written by a dispatch that never lived long enough to earn one.

`confirm_session()`'s own qualification is what keeps a SECOND confirm from corrupting the first one's
record: a call naming the SAME `session_id` the entry already holds is a no-op (so a plan-half retry that
confirms once per successful `dispatch_role()` call, or a dev-half caller confirming after every
subsequent cycle's dispatch of an already-established session, never moves `warmed_at`/`created_in` off
the dispatch that actually created the conversation), while a call naming a DIFFERENT `session_id`
replaces the entry outright -- the entry it replaces is necessarily stale, superseded by
`resolve_session()`'s own tool/model mismatch handling on the way to minting the id now being confirmed,
and a blanket no-op would leave that stale entry resuming into the wrong tool forever.

**Each half confirms on its own definition of "the dispatch that created this conversation," because
each half's dispatch shape differs.**

- `pr_cycle.run_role()` makes exactly one dispatch per call (`agent_dispatch.run_role()`, no retry loop
  of its own), so `new_session and dispatch.ok` alone is not enough: exit code 0 also covers an
  essentially-empty log (`DispatchKind.TRANSIENT`, the classification's own first-offense case) and an
  exhaustion/auth marker or repeated-empty streak (`DispatchKind.MODEL_UNAVAILABLE`), neither of which
  proves the dispatch actually used the id. `dispatch.classification` supplies the positive evidence
  `dispatch.ok` alone cannot: confirming also requires `classification is None` (a test double that never
  wires one up, unchanged from before) or `classification.kind is DispatchKind.COMPLETED`. Checked once,
  immediately after that one call, this is the whole of "this call created the conversation and used it
  successfully." The cwd recorded is `workdir`, the exact unit worktree that one dispatch ran in, anchored
  under `repo_workdir` (or `workdir` itself when the caller passes none) the same way
  `resolve_unit_session()` already anchors the resolution.
- `plan/orchestrate.dispatch_role()` makes UP TO THREE dispatches in a retry loop (worker.md:129), and the
  loop's own `new_session` local is deliberately mutable -- it demotes to `False` the moment an attempt
  leaves positive evidence its conversation was established (the id echoed in `claude`'s own
  `--output-format stream-json` init event), so a retry after an unparseable-but-real attempt 1 resumes
  rather than re-creates. That demotion evidence is `claude`-specific: `MuseProvider.build_command()`
  passes one `--session-id` for both create and resume, and `extract_result()` reads a
  `run.terminal.completed` payload that makes no promise the id appears anywhere in the log. Keying the
  confirm on the demotion would leave every successful `muse` call confirming nothing -- reintroducing
  this section's own defect for the other locally-minted provider. `dispatch_role()` instead captures
  `resolution.new_session` into `created_locally`, a local set once before the loop and never written to
  again, and confirms when that local is set and an attempt's answer parses (`_parsed_ok()`) -- one
  condition, both providers, and the retry case (attempt 1 creates and is unparseable, attempt 2 succeeds
  on a resume) still confirms exactly once: attempt 2 resumes under the same `session_id` (the loop
  demotes only `new_session`; `session_id` never changes within a call), and the confirm runs only on
  the loop's one success exit. The cwd recorded is `dispatch_cwd` -- the reviewer's own worktree under concurrent
  review, the same value `warm_cwd` already carried into `resolve_session()`.

**`created_in` is the one field this PR adds to the entry schema, and it moves in one direction only: it
did not exist before, `confirm_session()` writes it when given one, `resolve_session()`'s
`session_model_swappable` re-point branch (the swappable path -- today, `claude` alone) forwards whatever `existing` already held
rather than dropping it, and it is absent everywhere else.** Why it exists at all: at `resolve_session()`
time the creating cwd is not knowable in general -- the dev half's own `_warm_in_unit_worktree` closure
(`pr_cycle.resolve_unit_session()`) discards the `workdir` argument it is handed (`del workdir`) and runs
the real warmup against its own captured `dispatch_workdir` instead, so the value `resolve_session()`
itself holds is the storage anchor (`repo_workdir`), never the place a dispatch actually runs. The
dispatch SITE knows that place, which is why it is the dispatch site, not `resolve_session()`, that
supplies `created_in` on confirm. The warmup route never writes it at all, because there the value is
not recoverable: every dev-half warmup, `codex`'s included, goes through that same
`_warm_in_unit_worktree` closure (`warm_unit_sessions()` and `run_role()` both reach it via
`resolve_unit_session()`), which discards the forwarded `workdir` and dispatches in its captured unit
worktree, and `warmup.WarmupOutcome` carries no cwd field to return that directory on -- so the
`save_session()` call after a successful warmup holds only the storage anchor, which is not where the
conversation was created. Nothing needs the value there either: `codex` is the only `warmup_required`
provider PR 2 gives a probe, and that probe finds its file by id under a date-partitioned tree rather
than by cwd. An entry with no `created_in` reads back without one, and every reader treats
that as "not known" rather than as a value -- never a missing-field crash.

**What this PR does not do.** It stops a NEW tombstone from being written; it does not clear one that
already exists on disk from before this PR shipped. Judging whether an existing `claude`/`muse` entry
still names a live conversation is PR 2's own subject (asking the provider directly, by probing its local
conversation-log layout) and PR 4's (dropping a pre-plan entry this route's own contract says could never
have been written correctly). `final_phase.py`'s audit session is unaffected either way: it is warmed into
a local variable and never promoted to `session_store`'s plan-wide persistence at all (`resolve_session()`'s
own `FINAL_AUDIT_ROLE` exemption, unchanged by this PR), so it was never exposed to the failure this
section describes.

## 3.153 A stored session id is asked, not just matched -- the liveness probe

§3.152 stopped `resolve_session()` from writing a tombstone at the moment it is created. It did nothing
for one that goes stale AFTER a correct write: the entry's file removed by hand, its config root moved,
its conversation pruned by the tool itself. Every one of those leaves a `session_id` whose `tool` and
`model` still match exactly what a later resolution is looking for, so the reuse branch resumed it
unconditionally -- the same `No conversation found with session ID: ...` failure §3.152 fixed one cause
of, reachable by every other cause at once.

**`Provider.session_exists(session_id, *, created_in)` answers three ways, never two.** It returns a
`providers.base.SessionExistence` member directly -- `PRESENT`/`ABSENT`/`NOT_KNOWN`, not a bool. The
reason behind a `NOT_KNOWN` is a separate, provider-owned read-only method,
`Provider.session_gap(session_id, *, created_in)`, asked only after that answer; the return type of
`session_exists()` never carries it. "The provider cannot tell" and "it is gone" call for opposite
responses, and a provider that answers `NOT_KNOWN` for every
input it cannot resolve must never be read as `ABSENT` by a caller that only sees `True`/`False`. The
base implementation returns `NOT_KNOWN` (its `session_gap()`: "no session probe implemented for
'<tool>'") and never raises, matching `extract_result`/`diagnostic_text`'s
own convention: a provider with no established on-disk layout (`agy`, `cursor`, `muse`, `omp`,
`opencode` -- "Session layouts for the remaining providers" is the one place that set is enumerated) is
an ORDINARY case this gets called against on every resume, not a caller mistake the way an unimplemented
`build_warmup_command` would be.

**`claude`'s override reads the layout PR 1 made checkable.** `<config root>/projects/<key>/<id>.jsonl`,
where `<key>` is `created_in` (the cwd PR 1's `confirm_session()` recorded) with every character outside
`A-Za-z0-9-` rewritten to `-`, one replacement per source character (`claude._encode_project_key()`, the
one implementation of "The `claude` project key"'s own derivation). `<config root>` is
`$CLAUDE_CONFIG_DIR` when set, `~/.claude` otherwise (`claude._config_root()`). "Absent" is reserved for
exactly one shape: the project directory EXISTS, still at the configured path, and `<id>.jsonl` inside
it does not. No `created_in`, a missing config root, and a missing project directory all answer
`NOT_KNOWN` -- a project key deriving to no directory is not evidence a conversation never existed, since
a wrong derivation and a conversation that truly was never created both leave nothing to find. Checked
with `os.stat()`/`os.open()`, never `Path.is_dir()`/`Path.is_file()`: the latter two silently swallow
every `OSError` -- a permission error along the way included -- and return `False`, indistinguishable
from "genuinely missing". **The parent must stay stable for the child lookup to count as evidence.** The
project directory is opened once and `<id>.jsonl` is looked up relative to that descriptor, so a config
root renamed mid-probe cannot make a live file read as missing (the lookup follows the directory, and
finds it). A `FileNotFoundError` from that lookup becomes `ABSENT` only after the configured project path
is re-resolved and still names the same device and inode as the descriptor (`claude._same_dir()`); a
parent that moved or vanished during the probe answers `NOT_KNOWN` ("moved during the probe"), and every
other `OSError` (denied, unreadable) answers `NOT_KNOWN` too.

**`codex`'s override searches rather than derives a path.** A walk of `<config root>/sessions`
(`$CODEX_HOME` or `~/.codex`) for `rollout-*-<id>.jsonl` at any depth -- the layout is date-partitioned,
so the id alone narrows it, and `created_in` is accepted (the base signature requires it) but ignored.
`session_index.jsonl` sits beside that tree and would answer in one read, but its format is undocumented;
the walk depends on less. Built on `os.walk(..., onerror=...)` rather than `Path.rglob()`, for the same
reason `claude`'s override avoids `is_dir()`/`is_file()`: `rglob()` silently skips a directory it cannot
list and simply yields no match from that branch, which reads identically to a genuine absence unless the
walk's own error callback is what tells the two apart. `ABSENT` additionally requires the sessions tree
to be the same directory (device and inode, `codex._tree_identity()`) after the walk as before it, so a
tree relocated mid-walk answers `NOT_KNOWN` rather than a clean absence.

**`dispatch.probe_and_drop_session()` is the one place that turns an answer into an action.** It loads
the entry itself from the same key `session_store` is keyed by (never accepting one from a caller, so
another caller -- §3.154's post-failure retry -- asks the identical question without a second copy of the
load/report/drop sequence), asks that key's own provider with the entry's own `created_in`, and:
`ABSENT` calls `session_store.drop()` (new in this PR -- removes one entry by key, distinct from
`clear()`'s whole-unit `--restart` reset, and reachable from no CLI flag, `[key: session-drop-flag]`) and
reports once, naming the entry file's path, that the conversation is gone and the next dispatch creates a
new one. `NOT_KNOWN` reports once too, naming the provider and the reason its `session_gap()` gives,
asked only after the `NOT_KNOWN` answer -- the provider names its own cause, because only it knows its
own layout. `claude` and `codex` compute both methods from one private `_probe()`, so the answer and
the reason come from a single implementation; a re-check that no longer lands on `NOT_KNOWN` reports
`STORAGE_CHANGED_GAP` ("its session storage changed during the probe"). The base default: no
session probe implemented for this tool. `claude`: the entry has no `created_in`, the config root is not
there, the project directory is not there, or one of them could not be read or moved during the probe.
`codex`: the config root or the sessions tree is not there or could not be read, or part of the tree
could not be read or moved during the walk -- never `created_in`, which `codex` does not read and which its warmup-route
entries never carry. `PRESENT`
reports nothing: nothing changed, and a line on every ordinary resume would bury the two that need
attention (`[key: probe-unknown-default]`). No entry at all for the key answers `NOT_KNOWN` and reports
nothing -- nothing was checked, and there is no file to name; the ordinary state of a locally minted id's
first dispatch after PR 1. `expected_session_id`, when the caller supplies it, gates the load itself: an
entry whose `tool` disagrees with `model.adapter` or whose `session_id` disagrees with
`expected_session_id` names a DIFFERENT conversation than the one the caller is asking about (a provider
switch mints a fresh id locally without saving it, leaving the OLD tool's entry stored under the same key
until `confirm_session()` replaces it), so this answers `NOT_KNOWN` without probing or dropping it, same
as no entry at all. `resolve_session()`'s own reuse call below omits it -- it already loaded a
tool-matching `existing` entry before ever reaching here, so no mismatch is possible there.

**`resolve_session()` calls it once, inside the branch that was already about to reuse.** Tool matching
stays the first gate, unchanged from §3.152; model matching (or the provider's own
`session_model_swappable` re-point) is the second. Only once both agree does the probe run --
`[key: probe-scope]` decided this runs before every resume rather than only after a dispatch fails,
since both probes cost far less than the dispatch they guard. An `ABSENT` answer means
`probe_and_drop_session()` has already dropped the entry, so the function falls through to the exact
warm-fresh code path a missing or tool-mismatched entry already used -- no second drop, no special case.
`PRESENT` and `NOT_KNOWN` both return the reuse (or re-point) `SessionResolution` exactly as before this
PR: the probe only ever downgrades a resume to a create, and only on positive evidence of absence.

**What this probe alone does not recover.** An entry written before PR 1 carries no `created_in` at all,
so the `claude` probe answers `NOT_KNOWN` for it -- decided (iii) of `[key: probe-unknown-default]` on
purpose, since discarding a live conversation on a stub answer is the worse failure. §3.155 is what judges
that specific shape, by reading the entry's own absence of `created_in` rather than by asking this probe
at all.

## 3.154 A lost conversation aborts differently from an unavailable model -- the post-failure probe

§3.153's own probe runs BEFORE every resume, guarding the common case cheaply. It cannot catch the
conversation that goes away DURING the dispatch it just cleared to reuse, or one written by a confirm
this same run performed a moment earlier and never probed at all. Both used to reach `pr_cycle.
_status_for_failed_dispatch()`/`cycle_gate.evaluate()` exactly like a dispatch that failed for any other
reason -- a nonzero exit earns `RoleStatus.ERROR`, and `evaluate()`'s `ERROR` branch aborts the whole run
immediately, reporting "role/model unavailable -- hard blocker, never swap". Observed directly: a batch
holding `bugbot` (passed) and `compliance` (its stored `claude` conversation gone) aborted the run and
blamed the model, on a cycle where the SAME model answered fine one role over.

**The classification asks, rather than reads the CLI's error text.** Nothing in this repository parses
`No conversation found with session ID: ...`, and nothing should start -- that wording belongs to the
tool, and a reviewer quoting it in its own output would misread as this dispatch failing. Instead, a
dispatch that resolved its session from the store (never one whose `session_id` the CALLER supplied --
`final_phase.run_final_audit()`'s audit is the one case in this repository, and stays outside this
entirely, per its own "the CALLER owns this conversation" rule) and then produces no usable result is
checked once more, through the SAME `dispatch.probe_and_drop_session()` §3.153 already owns -- no second
probe, no second drop, no re-derivation of the key. `pr_cycle.run_role()` records, at its own resolution
site, whether THIS call resolved from the store, and builds a lazy, at-most-once closure over exactly the
key `resolve_unit_session()` used (`repo_workdir`/`plan_name`/`stage_name`/`phase`/`model.role`/
`session_index`, `half="dev"`), plus `expected_session_id=session_id` -- this dispatch's OWN resolved id,
so a provider switch that mints a fresh local id without saving it (§3.153's `expected_session_id`) does
not have this probe ask the NEW tool's provider about the OLD tool's still-stored entry and misread a
still-live old conversation as this one being gone; the closure is threaded into `_collect_stdout_result()`/
`_collect_extracted_text_result()` alongside `session_id`, and called only from the branch that already
decided "this dispatch produced no usable result" -- never on an ordinary success, since the probe's own
`ABSENT` answer drops the entry, a side effect with no business firing there. `pr_cycle._status_for_
failed_dispatch()` checks `session_lost` FIRST and unconditionally, ahead of every other branch --
INCLUDING a dispatch the runner killed for wall clock: a hang that was actually the CLI blocking on a
conversation that no longer exists reports `SESSION_LOST`, not the generic `INCONCLUSIVE` an ordinary
timeout gets, since `session_lost=True` is a positive, established fact about the environment rather than
the ambiguous "nothing was learned" a bare timeout is. An ordinary timeout -- `session_lost=False` because
no session was resolved from the store, or the probe found the conversation `PRESENT`/`NOT_KNOWN` -- still
takes the `INCONCLUSIVE` path unchanged. The same probe also runs before
`run_role()` raises `ModelUnavailableAbort` on a MARKERLESS `MODEL_UNAVAILABLE` classification: a
conversation that disappears between a role's first (TRANSIENT) empty dispatch and its retry makes the
retry the second consecutive empty dispatch on that tracker key, and without the probe that streak alone
reported a lost conversation as a model outage. `ABSENT` returns `SESSION_LOST` there too; a marker match
(the tool's own exhaustion/auth text) and a `PRESENT`/`NOT_KNOWN` answer keep the immediate abort.
`plan/orchestrate.py`'s
`dispatch_role()` asks the same question, with the same key and the same `expected_session_id=session_id`
guard, only on a failed attempt that resolved a `session_role` -- and only records the answer on that
attempt's `cycles_log` row; it has no gate of its own to grant a retry from (`RoleStatus` there feeds no
`cycle_gate.evaluate()` call).

**`RoleStatus.SESSION_LOST` is a third answer, not a variant of `ERROR`.** `finding_adapter.ReviewResult.
gate()` gives it its own branch, and `merge()` checks it LAST, after `INCONCLUSIVE` and `ERROR`: a batch
holding one lost conversation and one genuinely unavailable provider still takes the hard abort (a retry
re-dispatches the WHOLE reviewer set, so a role that cannot even start must still block it), and one
holding a lost conversation alongside an inconclusive reviewer bills the retry to `inconclusive_attempts`
rather than the narrower session allowance. `cycle_gate.evaluate()` splits its old `ERROR` branch on this:
a provider genuinely unavailable keeps the existing immediate abort and wording; `SESSION_LOST` returns a
bounded retry instead, worded around the session rather than the model. The bound is `session_retry_used`,
the same shape as `discard_retry_used` -- `evaluate()` stays stateless, and the caller (`pr_cycle.py`'s
review/scan loops) carries a per-stage, in-process set of the role keys (the session-store role,
`model.role`, e.g. `"review"`/`"recheck"`/`"bugbot"`, paired with the dispatched `RoleRunResult.role`,
e.g. `"reviewer_2"`) that already spent theirs, computed from the INDIVIDUAL results `merge()` is about
to collapse -- the session-store role is part of the key, not just the dispatched label, because a FULL
review cycle's first reviewer and a later bounded recheck cycle's first reviewer both dispatch under the
same bare label `"reviewer"` even though `resolve_unit_session()` resolves them under two independent
session-store roles (`"review"` vs `"recheck"`); the label alone would read the recheck's loss as that
same role losing its session a second time in the stage. `session_retry_used` itself is an
INTERSECTION of this cycle's lost role keys against the already-retried set, never a subset check: a
MIXED batch where one role already spent its retry and a DIFFERENT role loses its own session for the
first time in the SAME cycle still aborts on the first role's second loss, even though the second role
alone would earn a fresh retry -- a subset check would instead read the mix as "not every lost role has
retried yet" and grant the whole batch a retry, letting the first role ride the second's allowance to a
third dispatch in the stage. Role granularity has to live in the caller
because `evaluate()` only ever sees the one merged verdict. A granted retry
(`GateDecision.action == "session_retry"`) re-dispatches
the same reviewer(s) with no dev fix and no budget spend, exactly like `inconclusive_retry`, but leaves
the INCONCLUSIVE streak untouched -- the two are unrelated failure axes. The retry itself needs no new
resolution logic: `probe_and_drop_session()` already dropped the stale entry, so the very next
`resolve_session()` call for that role finds nothing stored and warms a fresh conversation, the same path
a missing entry already took before this PR existed.

**A `SESSION_LOST` classification also resets the dispatch's OWN consecutive-empty streak.** The lost
conversation's empty dispatches are what tripped the classification (the markerless-streak path) or sit
one dispatch short of tripping it (the ordinary first-offense path) -- either way, that streak belongs
to the conversation that is now gone, not to the fresh one the retry mints. Every point
`pr_cycle._status_for_failed_dispatch()`/the markerless-streak branch above returns `SESSION_LOST` resets
`DispatchTracker`'s entry for that call's own tracker key to 0, the same way an answering dispatch does
(`DispatchTracker.record(key, empty=False)`). Left unreset, the retry's fresh session inherits the old
streak: a single empty dispatch on it would read as a SECOND consecutive empty (the stale count plus
one), and by then the session-store entry the probe would otherwise consult is already dropped, so the
probe answers `NOT_KNOWN` rather than `ABSENT` and the run aborts as model-unavailable instead of taking
the ordinary bounded `INCONCLUSIVE` retry a truly fresh session earns.

**What this changes at the run level.** The observed run above would have retried `compliance` once with
a new conversation and, on success, shipped the PR that blocked and every unit behind it, instead of
ending the run with one blocked and the rest skipped.

## 3.155 A pre-plan entry is dropped on sight -- never asked of the probe

§3.153's own "what this still does not recover" names the gap directly: an entry written before PR 1
carries no `created_in`, so the `claude`/`muse` probe (`Provider.session_gap()`'s own reason string)
answers `NOT_KNOWN` for it, and `[key: probe-unknown-default]`'s decided (iii) keeps `NOT_KNOWN` resuming
-- on purpose, since discarding a live conversation on a stub answer is the worse of the two failures.
Observed directly: `sessions/compliance-compliance-1.json` had no `created_in`, the probe answered
`NOT_KNOWN`, and the entry resumed into the same failure PR 1/PR 2 exist to remove -- they only stop the
NEXT tombstone from being written, never clear the one already on disk.

**The rule reads the entry, never the probe.** `dispatch._pre_plan_entry(provider, entry)` returns
`True` exactly when `provider.warmup_required` is `False` (`claude`, `muse`) and `entry.get("created_in")`
is falsy. After PR 1, `confirm_session()` is the only writer on that route and it writes `created_in`
unconditionally; a `session_model_swappable` re-point (`resolve_session()`'s own branch) forwards
whatever the entry already held rather than dropping it. An entry on this route with no `created_in`
therefore cannot be a write the current contract produced -- its absence is proof of age, a fact read
from the entry's own contents, never a question put to `Provider.session_exists()`. `codex` and every
other `provider.warmup_required = True` tool is exempt: that route never writes `created_in` regardless
of when the entry was written (`session_store`'s own module docstring), so absence there says nothing,
and `_pre_plan_entry()` returns `False` for it unconditionally. `ocr` never reaches this check at all --
`supports_session = False` returns the empty `SessionResolution` one step earlier in `resolve_session()`.

**Where it runs, and what it does on a match.** `resolve_session()`'s reuse branch calls
`_pre_plan_entry()` immediately after the stored `tool` is confirmed to match `model.adapter`, ahead of
the `model_matches`/`session_model_swappable` check and ahead of the `probe_and_drop_session()` call that
check guards -- so a pre-plan entry is judged and, if it matches, disposed of before either the model
comparison or the liveness probe ever runs. On a match, `session_store.drop()` removes the entry (the
same removal `probe_and_drop_session()`'s own `ABSENT` branch performs, now with a second caller -- see
`session_store.drop()`'s own docstring) and the function falls through to the exact warm-fresh path a
missing or tool-mismatched entry already takes, returning `new_session=True` for a fresh id. No match
(an entry with `created_in`, or one on a `warmup_required = True` route) reaches `probe_and_drop_session()`
exactly as before this section existed.

**One report, sharing its closing phrase with the probe's own.** `_report_session_discarded()` is the one
`console.report()` call both `probe_and_drop_session()`'s `ABSENT` branch and this check go through --
"`<message>` -- discarded; the next dispatch creates a new one" -- so the outcome's wording is spelled
once between the two callers rather than copied. The two differ only in `<message>`: the probe's own says
the provider no longer has the conversation (a probe answer); this rule's says the entry predates the
plan (a fact about when it was written), naming the same entry file's path either way. This is not a call
into `probe_and_drop_session()` itself -- the rule never reaches the provider, so there is no probe
outcome to route through; only the report's closing phrase is shared.

**Why this departs from `[key: probe-unknown-default]`, and how far.** Both rules can reach the same
entry -- a pre-PR-1 `claude` entry with no `created_in` -- and point opposite ways: the probe's `NOT_KNOWN`
resumes an entry that may still name a live conversation, because discarding it would throw away every
turn silently; this rule drops the very same shape of entry outright. Decided (i) of
`[key: plan-level|accepted-already-as-at-attributes-automatic-avoid-bypasses-case-conform]` on the
operator's instruction of 2026-09-16: the difference that bounds the departure is what each rule reads,
not what it risks. The probe's `NOT_KNOWN` is an answer about a conversation that may well exist; this
rule instead reads a write shape the current contract cannot produce, one only an entry from before PR 1
can carry -- so each key is judged by this rule at most once, and the `confirm_session()` call that
follows a fresh warmup leaves a conforming entry (`created_in` present) behind, closing that key to this
rule for good. Waiting for that role's dispatch to fail once first (option iii there) was rejected: it
would pay, once per legacy entry, exactly the wasted dispatch this plan exists to remove.

**What this still does not recover.** A resumed session whose context has gone bad still answers, so the
probe (and this rule, which never asks the provider anything) both call it present and a run keeps
resuming it. `[key: session-drop-flag]` records the decision not to build a general-purpose drop for
that case without a measurement of it; this section's own drop is the bounded exception that measurement
already justified.

## 3.156 A fix cycle's CI is picked by what that fix changed

**What was measured.** `target-repo` plan 61 (a configuration-document split, 33 units run
serially) ran 75-190 minutes per unit, about 42% of it outside any model call. One unit ran
`make ci-fast` five times -- cycle-0, three review fixes and one final-audit fix -- and most of those
fixes changed only markdown. The unit's PR also changed `.rs` files, so every fix classified as
source: `_run_dev_fix()` passed `base_branch` to `ci_gate.classify_change()`, which diffs the whole
branch against the base.

**What changed.** `_run_dev_fix()` now classifies from `pre_fix_head`, so a fix's own diff picks the
check: `ci.doc` for a markdown-only fix, `ci.fast` for one that touches source, nothing for neither.
The review, scan and final-audit fix loops all go through this one function. With no `pre_fix_head` it still falls back to `base_branch`.

The sync CI after a conflict resolution (`final_phase.run_sync_cycle()`) ran `ci.fast`
unconditionally. It now classifies the unit's whole diff against the base it just merged: that check
guards the combination of this unit with the base's new code, so its scope is the unit, not the
resolution commit. A markdown-only unit gets `ci.doc`; a unit that changed source still gets
`ci.fast`.

**Why a fix's own diff is enough.** What the branch carried before the fix already passed a check:
a fix whose `ci.fast` fails is repaired or reverted (`ci_gate.discard()`), so the tree a later fix
starts from passed. The one exception is an `UNKNOWN` run (a timeout), whose commit is kept
unverified. Nothing tracks that across cycles: the whole branch is still checked by `ci.full` before
the PR opens (`gh_pr.py`, which classifies against the base), and after that by the PR's own CI,
which `gh-review` waits on before the merge. A defect a markdown-only fix introduces -- a test that
reads the document it edited -- is caught there, one round later than before.

**What stays source.** Classification is by file extension. A `.rs`/`.py` change that edits only a
comment is still source: Rust doc comments run as doctests and are linted by clippy, and telling a
comment from code needs a parser per language.


## 3.157 A ship fix passes the same CI gate as every other dev fix

Every other dev fix -- review, scan, final audit -- runs the check its own diff calls for right after
it returns (§3.156), repairs a failure in rounds, and reverts what the rounds could not save. A ship
fix did none of that: `run_ship_cycle()` dispatched it and went straight back to `ship_gate_fn`. That
re-check runs the plan's acceptance criteria, which name the criteria that failed, not the build --
in `target-repo` plan 61 they are `make lint-md` plus one or two test files. A ship fix that
broke anything else surfaced only at the PR's CI after the pre-merge push, a remote round trip later.

The gate `_run_dev_fix()` applied is now its own function, `pr_cycle._gate_fix()`, and
`run_ship_cycle()` calls it after each ship fix. The ship fix's CI repair rounds are recorded beside
it in `cycles.jsonl`, as the final audit's are. The fixes that answer a failing GitHub check
(`gh_review`) still get no local gate: the check that failed is the PR's own CI, which re-runs on
the push.

## 3.158 `ci.checks` -- which local CI gates run

A unit passes through up to eight local CI gates before it merges: cycle-0, each review and scan
fix, the pre-ship sync's merge commit, `ci.full` before the PR opens, a final-round sync's merge
commit, each final-audit fix and each ship fix (§3.156, §3.157). After them, the PR's own GitHub CI
runs twice -- once the PR opens, and after the pre-merge push -- and a third time when a merge is
refused over a head it did not push. `target-repo` plan 61 measured `ci.full` at 12-16
minutes a unit and each GitHub CI wait at about 7, running the same checks.

A gate is redundant when a later one re-checks everything it checked. Every gate before the PR is
re-checked by `ci.full`; every local gate is re-checked by the PR's GitHub CI, when that CI runs
what `ci.full` does. So `ci.checks` names how far back the local gates start:

- `all` (the default) -- every gate, as before.
- `pr` -- the gates from the PR on. `ci.full` re-checks what the skipped ones would have.
- `gh` -- none. The PR's GitHub CI is the only check.

Each gate carries a `ci_gate.CiScope` -- `BEFORE_PR` or `FROM_PR` -- and asks
`ci_gate.checks_skip()` whether its scope runs. A skipped gate reports
`skipped by ci.checks=<value>`. `run_sync_cycle()` takes the scope from its caller, because the
same function runs both the pre-ship sync (`BEFORE_PR`) and a final-round sync (`FROM_PR`).

What a skipped gate costs: a fix it would have reverted stays in the branch until the later check
fails, and that check is repaired in its own rounds -- a remote round trip for GitHub CI. `pr`
without `ci.full` leaves nothing local before the PR's GitHub CI; run-plan warns at startup. Whether
a repository's GitHub CI matches its `ci.full` is the operator's call; reasona cannot see it.
Nothing here touches the ship gate's acceptance criteria, which are the plan's own and not a CI
check.

## 3.159 An Item states what must hold, not how -- the plan-contract hold, seen from the author's side

The plan-contract gate (plan 07) holds a unit whose own branch changes the text of one of its Items, and
only reports edits to Design, Tests or Rollback. Over two days it held three merges, all for the same
reason: a correct fix for a review finding changed how the PR worked, and the Item had spelled out how.
Plan 08 PR 1's Item described the indentation its regex accepted; plan 09 PR 3's Items named "its three
call sites" and the shape of a retry key, and a reviewer found a fourth call site and a key collision.
Each fix had to rewrite the Item to stay true, and each rewrite waited for an operator.

The gate itself is issue #54's subject. This section covers the other half: `plan-format.md`'s
ROLE-INVARIANTS fence gains ITEMS ARE THE MERGE CONTRACT, so the make-plan dev writes an Item as the
requirement and puts the mechanism in Design, and every make-plan reviewer checks it. Its test is the
gate's own condition turned into a question: could a correct fix for a reviewer's finding force this
sentence to change while the requirement stays the same?

It is NON_BLOCKING. An Item that pins HOW is not a wrong plan -- it is one likely to stop an unattended
run -- and blocking on it would spend make-plan cycles on wording. `dev_fix` receives NON_BLOCKING
findings and may close them. The rule lives only in the fence, the single path into all four role
prompts (§3.78); `tests/plan/test_roles.py`'s `_FENCED_RULES` pins that no role prompt restates it.

## 3.160 An untracked file the base does not touch no longer stops the checkout's fast-forward

`fast_forward_base()` refused a checked-out base whenever `git status` listed anything, untracked files
included, unless every entry already held the base's bytes. In plan 09's run two draft plans sat
untracked in the operator's `docs/plans/`. Every merged unit's fast-forward was skipped over them, the
checkout fell three merges behind, and the next `run-plan` refused to start: the plan file on
`origin/main`, which PR 3 had changed, no longer matched the checkout's copy.

Every caller goes through this one function: `run-plan` after each merge, `ship-plan` after its merge,
and `make-plan` right before it copies the finished plan back. `make-plan` hit it nearly every time --
the draft it refines is itself a new, untracked file -- and five runs logged "this checkout was not
advanced to it". `sync_main()`, `sync_head_to_remote()` and `is_up_to_date()` run no dirty check of
their own and leave the decision to git, which refuses only an untracked file in the incoming path.

A fast-forward writes only the paths `HEAD..base` changes, so an untracked file anywhere else is not in
its way and is not work the new base could misplace. `_drop_untouched_untracked()` removes those entries
before the existing checks run. An untracked file at a path the incoming commits add, with other bytes,
still refuses -- the fast-forward would overwrite it -- and a tracked edit still refuses as before.

## 3.161 A provider's typed verdict is read as a field, not matched as text

`classify_dispatch()` decided that an account was exhausted by searching the dispatch log for literal
phrases. For `claude`, two of those phrases were the serialized text of a typed field:
`"overageStatus":"rejected"` and `overageDisabledReason`, both keys of `rate_limit_event`'s
`rate_limit_info`. They describe the account's overage setting, not the request's outcome, so an org with
paid overage disabled carried them on every dispatch, `status: "allowed"` included (`a2cc2cc`). The event's
own verdict is `rate_limit_info.status`. An exhaustion on an account with overage enabled carries a
different overage value and was not caught.

`Provider.structured_marker(raw_output)` returns the evidence for an exhausted or rejected account that a
provider reads from a field of the CLI's own events, or `None`; the base implementation returns `None`.
`_classify_log_text()` asks it before `_scan_markers()`, and a non-`None` answer classifies
`MODEL_UNAVAILABLE` with the answer as `marker`. Like a marker match, it neither advances nor resets the
empty streak. For `claude` the answer is `rate_limit_info.status=rejected`, returned when any
`rate_limit_event` in the log carries that status. `allowed`, `allowed_warning`, a line that does not
decode and an event without `rate_limit_info` are skipped. `claude`'s diagnostic text no longer holds a
`rate_limit_event` line, because nothing else in it is diagnostic.

Only `rate_limit_info.status` is read. `result.is_error` is also `true` for `API Error: 529 Overloaded`
and for the lost conversation §3.154 handles, so it cannot mean "unavailable" by itself. `api_error_status:
429` and `assistant.error: "rate_limit"` occurred only in the two logs that also carried a `rejected`
status, so they add no measured case. Both stay in the scan's view; nothing classifies on them.

**A departure from `worker.md`'s verbatim marker list.** `"overageStatus":"rejected"` and
`overageDisabledReason` are removed from `_MARKER_PATTERNS`, and `worker.md` still lists them. In a `claude`
log their measured occurrences sit only in `rate_limit_event`, which the scan no longer sees. Two shapes
lose the signal:

- A `claude` log that nests either string elsewhere, such as in a `system` event's `error`, still reaches
  the scan and no longer matches. A billing block reported that way is classified `COMPLETED`. The only such
  shape on record is a hand-built test fixture; reading it structurally would add a second structured field
  with no measured case, the reason `api_error_status` is not read either.
- Every provider that keeps the default `diagnostic_text()` is scanned over its whole log, and the two
  strings no longer match there. No occurrence has been measured. They are `claude` field names, so they
  reach such a log only when a role quotes them, which is the false positive the structured read exists to
  remove.

`codex` has one structured read as well, for a measured miss. Fifteen `codex` logs carry `Your workspace is out
of credits` and all were classified `COMPLETED`: the list's marker is `out_of_credits`, and none of `usage
limit`, `rate limit` or `quota` appears in the message. One reviewer role was re-dispatched six times in a row
against an exhausted workspace. `CodexProvider.structured_marker()` reads `out of credits`, case-insensitively,
from the CLI's own error fields in the raw log and returns the first in log order as `<field>=<text>`: an
`error` event's `message`, a `turn.failed` event's `error.message`, or an `error` item's `item.message` inside
one of `_ITEM_EVENTS`, the item-carrying event types of §3.162. An item event type absent from that table is
skipped, as are any other event or item type, a line that does not decode and a non-string field.

The phrase stays out of `_MARKER_PATTERNS`, which also scans the whole log of every provider without a
`diagnostic_text()` override, `muse` included, where a role quoting it would become a hard blocker. `out_of_credits`
stays in the list: it is `worker.md`'s own spelling, and `claude`'s failed results use it.

The marker scan stays for every provider. `codex` reports the rest of its failures as free text with no code,
and a plain-transcript provider has no structure to read.

## 3.162 `claude`'s and `codex`'s diagnostic text keep named keys, not everything but the role's words

`claude._redact_event()` decided what the marker scan may read by listing what to remove: the role's
`assistant` and `user` events, their content blocks' `text`, `input`, `content` and `thinking`, the
`system` events' payload keys, a successful `result`'s echo. Each entry was added after a healthy run
was classified `MODEL_UNAVAILABLE` on a phrase the role or the environment carried, and each named only the
field that incident used:

- A `result` event echoes the final answer a second time, so dropping the `assistant` copy left the same
  text in view.
- A compliance role that ended `VERDICT: PASS` was blocked because a mid-session `commands_changed` listed a
  skill whose description reads "rate limits". The `system` payload keys (the command and skill catalog, a
  task's text, a hook's output) came from this.
- A dev role's `Edit` on `tests/plan/test_orchestrate.py` finished with `RESULT: PASS` and was blocked
  anyway: the `user` event's top-level `tool_use_result.originalFile` held the whole prior file, including a
  fixture's `marker="out_of_credits"`.
- A dev role's `Edit` on `tests/test_gh_pr.py` writing a `"rate limited"` mock fixture was blocked through the
  `assistant` event's top-level `wire_tool_inputs`.

The blocklist's default for a field it had not seen was "scanned", so the next field to carry role text
would have blocked the next healthy run. `_DIAGNOSTIC_KEYS` inverts the default: it names, per event type,
the keys kept, and every other key is dropped.

| Event type | Keys kept |
|---|---|
| `system` | `type`, `subtype`, `error`, `error_status` |
| `assistant` | `type`, `error`, `is_api_error_message` |
| `user` | (dropped whole) |
| `result` | `type`, `subtype`, `is_error`, `api_error_status`, `terminal_reason`; plus `result` and `errors` only when `is_error` is true |
| `rate_limit_event` | (dropped whole, §3.161) |

The table is built from the keys every measured genuine signal used: `system.error` (an `error` or
`api_retry` event), `assistant.error`, and a failed `result`'s own text and `errors`. On a successful
`result`, `result` is the role's final answer and is not kept. An event type the table does not name keeps
`type`, `subtype` and any top-level `error` or `errors`, and drops the rest: that is the one key shape every
measured signal used, and the payload keys that caused every incident above are not in it. A line that does
not decode, the done marker included, is kept verbatim as before. The log file is the CLI's own output and
is never filtered; only the classifier's view of it is.

`usage` and every other unnamed numeric field are now dropped for `claude`, so a token count can no longer
reach the scan as a bare `401` or `403`. `dispatch._http_status_pattern()` still requires HTTP context,
for the plain-transcript providers, whose logs are scanned whole.

**The cost.** A diagnostic the CLI adds under a new key is not scanned until someone adds it to the table,
and that is found after a missed signal rather than after a blocked healthy run. The fix is one table entry
and a case in `test_claude_diagnostic_keys_*`, the same cost the blocklist paid. That test has one case per
row and one for an unnamed event type, so a row without a case, or a case without a row, fails.

### `codex`

`codex._redact_event()` had the same shape. `_ROLE_ITEM_TYPES` named the item types whose payload the role
authored, `_ROLE_AUTHORED_ITEM_KEYS` the payload keys removed from them, and every other event passed whole.
The `todo_list` `items` and `web_search` `query` keys were each added after a role's own todo text or search
query was read as a marker; before that, redacting those two item types removed no key at all. An item type
absent from `_ROLE_ITEM_TYPES` passed whole, so the next type to carry role text would have been scanned.

`codex` reports its own failures in three shapes, all written by the CLI: a top-level `error` event, a
`turn.failed` event's `error.message`, and an `error` item. `_DIAGNOSTIC_KEYS` names the keys kept per event
type and `_ITEM_DIAGNOSTIC_KEYS` the keys kept per item type; every other key is dropped.

| Event type | Keys kept |
|---|---|
| `error` | `type`, `message` |
| `turn.failed` | `type`, `error.message` |
| `thread.started`, `turn.started`, `turn.completed` | `type` |
| `item.started`, `item.updated`, `item.completed` | `type`, and `item` per the item table |

| Item type | Keys kept |
|---|---|
| `error` | `item.type`, `item.message` |
| `agent_message`, `reasoning`, `command_execution`, `file_change`, `patch_apply`, `mcp_tool_call`, `todo_list`, `web_search` | (event dropped whole) |

An event type the event table does not name keeps `type`, `subtype`, and any top-level `error` or `errors`,
as for `claude`. An item type the item table does not name drops its event whole, and that is stricter than
the event rule on purpose: a tool's error returned to the role also sits inside an item, so the `error` of an
item type nobody has measured is not the CLI's own. `mcp_tool_call` is the measured case. Its `item.error` is
what the tool returned to the role, and the key name reads like a diagnostic, so the table's comment names
it. `thread.started`'s `thread_id`, `turn.completed`'s `usage` and every other unnamed key are dropped, so
none of them can reach the scan as a bare number either.

An `error` item also carries benign warnings, such as the measured `Under-development features enabled`
notices. They match no marker and cost nothing. `codex` keeps its free-text marker scan, because its failures
carry no code to read (§3.161).

**The cost** is the one stated above. The test is `test_codex_diagnostic_keys_*`, with one case per row of
each table, one for an unnamed event type and one for an unnamed item type, so a row without a case, or a case
without a row, fails.

## 3.163 A plan-contract body is bounded as a whole -- the count line and the `contract_listing` record

`plan_contract.diff_contract()` returns one entry per changed location and a delta has no upper size.
`final_phase.run_final_stage()` renders that delta into a PR comment and into the reason it returns, and a
stale acceptance joins two entry lists and fixed text into one comment. GitHub refuses an issue comment past
65536 characters, and a comment it refuses is a hold nobody sees (`gh_review.post_comment()` is
best-effort). This section bounds every such body, and `docs/plans/11-plan-self-correction.md` PR 2 adds
the changed text under each entry within that bound. What neither PR changes is stated once, in that plan's
introduction: whether a unit is held, every tier, every identity and every hold record's comparison stay as
§3.149 and §3.150 left them.

**One composer.** `plan_contract.compose_body(parts, *, listing_location, marker="")` composes the hold
comment, the stale-acceptance comment, the acceptance comment, a reported-only comment and its run summary
line, the `PR_OPEN` reason under `no_merge`, the still-held reason, and the two reasons that name a head sha
that could not be read. A part is fixed text (a `str`), a `Reason` (`render_reason()`'s header, both tiers
and ways out) or a `Recorded` (`render_recorded()`'s list of ledger entries, the still-held reason's
`recorded:` and the stale acceptance's `withdrawn since the acceptance:`). `render_reason()` and
`render_recorded()` stay unbounded on their own; the composer is the only bound, and it applies to the whole
body, never to one rendering, because two renderings each under the limit can compose past it.

**The limit and how it is measured.** `BODY_LIMIT` is 60000 UTF-8 bytes, below GitHub's 65536 characters. A
byte count is never below the character count, so the bound holds under either, and one `gh api -f body=`
argument stays below the operating system's per-argument limit whatever the script of the entries. The
marker counts against it: `compose_body()` reserves room for `with_marker(marker, body)`, and the caller
posts exactly that.

Fixed parts are the one input the bound cannot shorten. When the marker, the fixed parts and the count line
alone exceed `BODY_LIMIT`, `compose_body()` raises `FixedPartsTooLarge` instead of returning a body past
the limit. The fixed parts a caller authors are short constants; the ones it does not author (the `gh`
reason under `no_merge`, `squash_merge()`'s reason) pass through `plan_contract.bounded_text()`, which clips
them to `FIXED_TEXT_LIMIT` (8000 UTF-8 bytes) and ends a clipped text in ` ... [clipped]`. Only that text is
clipped: the authored note after the `gh` reason (`merge not requested (pass merge=True ...)`) is appended
after the clip and stays whole. A `limit` below the clipping suffix raises `ValueError`, since the result
could not stay within it.

**Fixed parts first, entry lists share the rest.** The marker, the header line, the explanatory text, the
ways-out text and any closing note are never cut. They are measured first. Each entry list (fresh blocking,
fresh reported, withdrawn or recorded) then takes turns, one entry each, so a long first list cannot starve
the others. A list stops at its first entry that no longer fits, so what it shows is a prefix, and its label
line costs its first entry extra. The header's counts and the ways out always describe the whole delta:
`render_reason(..., kept=(blocking, reported))` shortens the listing, not the header.

**Excerpts are given up before descriptions.** An entry's excerpt (below) is the first part of a body to go.
`compose_body()` measures the body with every excerpt, then with none. When it does not fit with all of them
but fits without, it keeps the excerpts of the leading entries of the body in order until one no longer fits
(`_excerpt_counts()`), so the excerpts given up are those of the last entries first: a stale acceptance's
withdrawn list, last in the body, loses its excerpts before the fresh delta loses any. Every description line
is still there and no count line is added. Only when the descriptions alone do not fit does the count line
below apply, and by then every excerpt is gone. `render_reason(..., excerpted=n)` and
`render_recorded(..., excerpted=n)` are how the composer says how many of the listed entries keep theirs.

| Body | Fixed parts | Entry lists |
|---|---|---|
| hold, reported-only comment, `no_merge` reason | header, ways out (when blocking), a leading or closing note | blocking, reported |
| acceptance | header, the operator-accepted note | blocking, reported |
| stale acceptance | header or the empty-delta line, ways out, the explanation | blocking, reported, withdrawn |
| still held | the still-held line, ways out | recorded |

**The count line.** When every entry fits, the body is exactly its parts. When some do not, the body ends
with one line: `entries not listed: <n> blocking, <n> reported, <n> withdrawn; the full lists are in the
`contract_listing` record of <path>`, counting only the kinds that have entries left out. Recorded entries
count under the tier they carry. The path is the unit's ledger file relative to the log workdir
(`ledger.contract_listing_location()`, `.reasona/log/dev/<plan>/<stage>/ledger.json`): a PR comment is read
on GitHub while the ledger lives where reasona ran, but the ledger is the only durable store the
orchestrator owns, and the path is what an operator on that machine opens. A unit with no `plan_name` has no
ledger, so its count line names no location.

**The changed text.** `ContractChange` keeps the two normalized values its digests are computed from,
`base_value` and `head_value` (`None` for an absent side), outside `identity` and outside equality, so what
`--accept-plan-change` binds to does not change. They are kept on the change rather than re-read at render
time because `diff_contract()` is a pure function of two strings that already has them, and a second read
would need git access in `plan_contract`, which its module docstring keeps out on purpose.
`plan_contract.change_excerpt(change)` returns the lines a human reads for one entry, `base: ...` and
`head: ...`, or the one side present for an Item added or removed. Its kind comes from one table,
`_EXCERPT_KINDS`, keyed by category, with `unattributed` split by location:

| Kind | Categories | Read as |
|---|---|---|
| prose | `unit-item-changed`, `unit-item-added`, `unit-body`, `open-decision`, `h1`, `other-heading`, `pr-heading` | words |
| structured | `other-unit`, `unit-files`, `unit-acceptance-added`, `unit-acceptance-changed`, `unit-manifest`, `frontmatter-key`, `unattributed` at any location but `document` | characters of the canonical value |
| none | `unparseable`, `unreadable`, `document`, `unattributed` at `document` | no excerpt: the description names the failure, and the whole document does not fit in a comment |

A side shows its differing span with shared context around it: four words of context for prose, forty
characters for a structured value. Each side, label included, is at most `EXCERPT_LIMIT` (400) characters,
counted on the plan text before `_inert()` escapes it: a rendered line can be longer, and it is the rendered
lines that `compose_body()` measures against `BODY_LIMIT`.
Within the cap the shared context is given up first, one token at a time, and any cut shared text is marked
`…`, however long the shared prefix and suffix are, so two values that agree for hundreds of characters still
show where they differ. A differing span that alone exceeds the cap keeps its beginning and its end and puts
`[… 412 characters not shown …]` between them; a prose side counts words there, a structured side characters,
and a prose cut is moved to a word boundary when one exists. A prose marker counts only the words wholly
inside the omitted middle; when none is (a single over-long word cut in the middle), it counts characters.

Rendering is inert. Each excerpt line is emitted under its entry, indented, on one line, with backslash,
backtick, `~`, `*`, `_`, `[`, `]`, `$`, `&` and `<` escaped (`_inert()`), so no fence, no HTML comment and no
emphasis, link or math delimiter opens inside it, or pairs across the base and head lines of one entry, and
the entries and the ways out after it stay readable. Any agent-written text a later PR renders in an entry
passes through the same function. `change_entry()` carries the excerpt lines in the hold record's entries and
`render_recorded()` renders them, so a still-held re-run and a stale acceptance show the excerpt from the
ledger. `entry_identity()` reads only the identity fields: a record written before this section has no
`excerpt` key, still compares, and renders its description alone.

**The listing record.** `ledger.save_contract_listing()`/`read_contract_listing()` store the dict
`plan_contract.build_listing_record()` builds under their own top-level key of the unit's `ledger.json`,
beside `contract_hold`, shaped like `save_contract_hold()`/`read_contract_hold()` and storing the dict whole:
the verified head sha it was composed at (`null` when none could be verified, never the symbolic `HEAD`
the check read), which body it belongs to (`ListingBody`), and the fresh blocking, fresh
reported, withdrawn and recorded entries, each in `change_entry()`'s shape.

It is a separate key rather than more fields on `contract_hold` because a reported-only delta and an
acceptance have no hold record to carry it, and creating one would hold the unit: the still-held branch of
`run_final_stage()` and `orchestrate._resolve_plan_change_flags()` treat the mere presence of
`contract_hold` as a hold. Neither reads the listing, and neither does `accepted_delta_matches()`, so
`--accept-plan-change` and `--reject-plan-change` still refuse a unit that has no `contract_hold`, and a
reported-only delta stays reported-only.

Every body that carries entries writes it, whole, with every list the body composes, whether or not
anything was left out. A body with no entries writes nothing, so a still-held re-run over a withdrawal hold
does not replace the stale-acceptance listing that names what was withdrawn. A later body replaces the
record. The merge's `clear_contract_hold()` and `--reject-plan-change`'s restore leave it alone, so what an
acceptance comment or a reported-only comment left out stays recoverable after the merge; `--restart`'s
`ledger.clear()` removes it with the file.

**The merged reason.** The run summary line of a merged unit is `squash_merge()`'s own reason followed by
the reported-only or acceptance body. That body is composed a second time after the merge, with the merge's
line as its first fixed part, so the whole `TailResult.reason` -- not only what follows the merge line -- is
within `BODY_LIMIT`. The comment posted before the merge is composed separately, with the marker reserved.
A single entry longer than the room left is not shortened: it is counted as not listed, because the bound
replaces whole entries and does not edit one.

**Verification.** `tests/test_plan_contract.py` calls the composer directly (small bodies list everything
with no count line; a many-entry delta, a worst-case stale acceptance, an acceptance and a still-held list
each stay within the limit with their fixed parts whole; the lists share the room; the bound is in bytes;
an entry's identity is unchanged; fixed parts past the limit are rejected, and `bounded_text()` clips to
its limit; excerpts of both kinds, capped, elided and windowed, none for a none-kind entry, inert against an
unclosed fence and `<!--`, dropped from the last entry backwards before any description line and before any
count line; and a post-condition read from the module source: every `_change()` call passes its category as a
string literal, and those literals are exactly the keys of `_EXCERPT_KINDS`). `tests/test_ledger.py` covers the
pair on a temporary log workdir, and
`tests/test_final_phase.py` drives `run_final_stage()` with `gh` and git stubbed, including a merged reason
with no verified head, and an oversized reported-only delta whose merge fails: the re-run is not held, and
`--accept-plan-change` and `--reject-plan-change` still refuse it for want of a hold record.

**Rollback.** Revert the commit. Hold bodies are composed unbounded again, as §3.149 left them. A listing
record left in a ledger file is not read. Reverting the excerpts alone leaves holds rendering descriptions
under the bound above; a hold record written with excerpts still loads, because the reader ignores the extra
field.

## 3.164 A plan-contract entry names the commit that made it and the final-audit fix it lies inside

An entry's description says where the plan changed and, since §3.163, its excerpt says what changed. It did
not say which commit made the change, and the hold is decided on a delta between the merge base and the
head: the operator had to search `git log` for the commit before reading the text. `docs/plans/
11-plan-self-correction.md` PR 3 puts the commit's short sha and subject under each entry. What the plan
does not change is stated once, in its introduction: whether a unit is held, every tier, every identity and
every hold record's comparison stay as §3.149 and §3.150 left them. Provenance is information, not a gate
input: no tier, hold or acceptance reads it.

**A pure function over hand-built steps.** `plan_contract.attribute_changes(steps, changes, *, unit_index)`
reads no git object. A `PlanStep` is one commit that changed the plan document: `sha`, `subject`, its own
plan `text` and its predecessor's `parent_text`. For each change it returns the last step whose
`diff_contract(parent_text, text, unit_index)` carries an entry with the same category, location and head
digest, or `None`. The head digest says the step produced the value the delta ends with, so a location
changed twice goes to the commit that made its final value. `unit_index` is the argument `diff_contract()`
takes: the unit's own rows and every other unit's are different rows.

Items are aligned by position (`items#<n>`), so an Item whose position differs between the step's own diff
and the delta needs a second key. `ContractChange.shift`, set on Item entries only and outside identity and
equality like `provenance`, is what the entries before the Item netted in Items added (`j1 - i1` of its
opcode block). An Item matches a step's entry when category, head digest (the base digest for a removal,
whose head is empty) and `shift` agree, whatever the position; the exact category, location and head digest
key is tried first. An Item that main's insertion shifted between the step's own diff and the delta is still
attributed to the unit's own commit, never to the merge: the delta is read against main's tip, so the
insertion is in its base and head alike and adds nothing to `shift`, and the merge commit whose diff shows
only that insertion matches no entry. An Item that the unit's own earlier commit moved has a different
`shift` in the delta and stays unattributed. The position-free key is shared by every Item changed to the same
text, and main's shift cannot be told from the unit's own, so a change whose matching entries, across
more than one step, sit at more than one location is unattributed rather than named for a commit that may
have changed the other Item; matching entries at one location are one Item changed again and go to the last
step. Attributed and unattributed are decided per entry: a single commit that inserts an Item and edits a
later one keeps both. A step that does not parse diffs as the single `unparseable`
entry, so the changes it would have made match nothing; an unparseable head is attributed to the commit that
made it.

**The walk.** `final_phase._plan_steps()` lists `git rev-list --reverse --first-parent
<merge-base>..<head> -- <plan path>` and reads each commit's subject. Each step's predecessor is that
commit's own first parent (`<sha>^1`), not the previous listed step, and both texts are read with
`_read_plan_blob()`, so `PRESENT` is what "read as present" means. After a `sync_main()` the merge base is
the newer main tip while a unit commit made before the sync sits on the older branch point, so diffing it
against the merge-base text would reverse everything main changed in between. Its own parent isolates its own
edit. `--first-parent` keeps the merge commit as a step for the plan change it makes itself (a conflict
resolution) and leaves out main's commits. A merge commit's first parent is the unit's previous state, so
its diff also carries main's changes; those sit below the merge base and match no entry of the delta.

`_plan_contract_diff()` walks only for a delta that is already non-empty, so a unit that leaves the plan
alone runs no `git rev-list` at all. The walk is skipped, and every entry rendered unattributed, when more
than `PLAN_STEP_LIMIT` (20) commits changed the plan document, when listing them or reading a subject fails,
or when the document is not read as present at a step or its predecessor (absent at an intermediate commit,
as with a delete and re-add, or unreadable there). An exception raised anywhere in the walk, including
`attribute_changes()`, is caught in `_plan_contract_diff()` with the same result. Each skip reports one
console line, `plan contract: attribution skipped -- <cause>`, and nothing else changes: the tiers, the hold
decision, the identities and the record are what they were. The unreadable-side and whole-document deltas
`_plan_contract_diff()` already returns are rendered unattributed without a walk.

**The line.** `plan_contract.with_provenance()` puts `provenance_text()` on each `ContractChange`
(`ContractChange.provenance`, outside `identity` and equality like `base_value`): `commit: <short sha>
<subject>`, or `commit: unattributed`. The short sha is `SHORT_SHA_LENGTH` (7) characters and the subject,
whitespace-collapsed, is capped at `SUBJECT_LIMIT` (80) characters with a trailing `…`. A change nobody
attributed (`provenance` `None`, as a bare `ContractChange` is) renders no line; every entry
`_plan_contract_diff()` returns carries one. The line is rendered under the entry's description and above its
excerpt, indented as the excerpt is and through the same `_inert()`, so a subject holding a fence or `<!--`
cannot open anything. `change_entry()` carries the line in the hold record's entries beside the excerpt, and
`render_recorded()` renders it, so a still-held re-run and a stale acceptance show it from the ledger.
`entry_identity()` reads only the identity fields: a record written before this section has no `provenance`
key, still loads and compares, and renders without the line. The listing record of §3.163 carries it too,
since it stores `change_entry()` dicts.

**Under the bound.** The provenance line belongs to its entry's description line: `_entry_line()` returns
both, and `Reason.slots()` and `Recorded.slots()` measure them as one line. `compose_body()` gives up
excerpts first, so the provenance line survives that step; it goes only when the count line replaces the
entry itself.

**The fix record.** A commit's sha and subject say which commit made a change, not which dispatch made the
commit. PR 4 of the plan (`docs/plans/11-plan-self-correction.md`) adds that for the one dispatch whose head
range the orchestrator itself reads on both sides: the final-audit fix. `run_final_audit()`'s fix loop reads
`_head_sha()` into `pre_fix_head` before `_run_dev_fix()` and into `post_fix_head` right after it (and after
`_account_lines()`), and `_save_final_audit_fix()` appends one record to the unit ledger's `progress`, under the
key `final_audit_fixes` (a list, one element per fix): the `round` and `cycle`, both heads, and `must_fix`, the
`path` and `line` of every MUST_FIX the dispatch received, each with `declined` set when dev's account shows that
finding declined (`_declined_finding()`). `fix_account._matches()` matches on the path alone and counts accounts,
which cannot tell two findings at one path apart, so the record does not reuse it. Dev writes back the line number
after its own edit, which the fix has usually moved, so a line names a finding by identity only in two cases: the
finding is the one MUST_FIX at that path, and any line naming the path accounts for it, or several findings share
the path and the line names the exact `path:line` one of them was sent as, that number sent for no other. A
`not fixed:` line with a reason that names a finding this way marks it declined, unless a `fixed:` line names it too.
An account that names no finding this way, such as a bare `plan.md` or a shifted `plan.md:14` while `plan.md:12` and
`plan.md:30` were both sent, is ambiguous and marks none of them: a `not fixed: plan.md` for two findings says
nothing about which one was declined, so neither is marked, and a finding dev fixed is never marked declined. The head read and the write
come before the PR-description handling, so an early return there (`_DESC_UNSAFE`) cannot drop the record of a
fix that already committed. Every MUST_FIX is recorded, not only those at the plan document: `run_final_audit()`
has no plan path, and the filter happens in `run_final_stage()`. The record is written only when both heads were
read (neither is `None`) and they differ, and through the load, set one key, save whole shape of
`_save_final_audit_clean_sha()`, so `final_audit_clean_sha` and the review, scan and budget
checkpoints stay as they were. The ledger is the place because `cycles.jsonl` rows are written by
`record_dispatch()`, which swallows every error, and a commit message is written by the agent; the ledger is
the orchestrator's own durable state. A fix whose `_run_dev_fix()` unwinds after a commit, through
`FinalPhaseStopped` or a model-unavailable abort (between CI-fix rounds, for example), never reaches the
write, so its plan commits render with no label: the failure is a missing label, never a wrong one.

**The range.** `final_phase._fix_commits()` is the one place a fix's commits are defined: those that are an
ancestor of or equal to `post_fix_head` and not an ancestor of or equal to `pre_fix_head`, that is, `git
rev-list <pre_fix_head>..<post_fix_head>`. The range includes the CI-fix rounds the fix's own CI gate earned
(`fix.ci_fix_rounds`): `_run_dev_fix()` dispatches them between the two head reads, they repair the fix's own
gate failure, and they are part of the same fix. The head before the first round stays local to
`_run_dev_fix()`, so the record cannot tell a fix commit from a CI-repair commit, nor which finding a commit
addressed. That is why the label below says "made during" and "dispatched for".

**The label.** For each attributed commit `_plan_contract_diff()` finds the first recorded fix whose range holds
it (`_fix_labels()`), and `plan_contract.with_provenance()` puts on the entry a second provenance line,
`fix_label_text()`: the round and cycle, that the commit was made during the fix by its dispatch or one of its
CI-fix rounds, and the plan-document MUST_FIX locations the fix was dispatched for, each one it declined marked
`(declined)`. A location is a plan-document one when `Finding.path` and the plan path are equal after
`_repo_path()` (`posixpath.normpath`, which removes a leading `./`): `Finding.path` is agent-supplied. The label
never states that a commit answered a finding. An unattributed entry has no commit to place, so it gets none. The
label lists at most `FIX_LOCATION_LIMIT` (3) locations and gives the number of the rest, and it belongs to the
provenance line under the bound: `_entry_line()` returns the commit line and the label line with the
description, and `compose_body()` gives them up only with the entry the count line replaces. The uncapped label
is `ContractChange.fix_label`, outside `identity` and equality like `provenance`; `change_entry()` carries it as
`fix_label` in the hold record's entries, and the listing record of §3.163 stores those dicts, so it holds every
location. Only final-audit fixes get a dispatch label: a review or scan fix, a gh-review fix, the ship-gate fix,
the sync conflict-resolution fix and the CI fixes of the merge tail are named by sha and subject alone. Like
attribution, the label is information: a record that does not read as a fix, or a `git rev-list` that fails,
skips that fix's label with the console line `plan contract: fix label skipped -- <cause>` and nothing else
changes.

**The record's lifetime** is the unit's current final phase. `pr_cycle.run_pr_cycle()`'s `_checkpoint()` saves
`progress` whole through `ledger.save_progress()`, so a review or scan cycle run after the fix replaces the
record, as it replaces `final_audit_clean_sha`: the review re-entered after a substantive sync conflict, or the
full re-review an `--accept-plan-change` run orders. `ledger.reset_allowances()` keeps every key outside
`_ALLOWANCE_KEYS`, so a plain re-run keeps the record, and `--restart`'s `ledger.clear()` removes it with the
rest of the unit ledger. Once the record is gone, a change attributed afterwards renders with the sha and subject
alone. This fails in the quiet direction and says why: the entry renders without the label, never with a wrong one.
An entry already persisted is a historical record and keeps its label: `change_entry()` stores `fix_label` in the
`contract_hold` and `contract_listing` records, and a stale acceptance's withdrawn list or a still-held re-run
renders it from there, after the progress record expired. Nothing scrubs it, because it was true when written. Keeping the
record across a review cycle is not done, because it would also keep `final_audit_clean_sha` alive across a
review that may have changed what the audit read.

**Verification.** `tests/test_plan_contract.py` calls `attribute_changes()` on hand-built step lists (a
change in the second of three commits, a location changed twice or changed back, a change made before a
`sync_main()` merge, the merge's own conflict resolution, an Item changed, added or removed after main
inserted an Item before it, an Item shifted within a step, two Items changed to the same text in two commits or in one after main
inserted an Item, a step that does not parse, no steps), the line
and its cap, inert rendering, the identity and legacy records, and the bound with provenance; and the fix
label's wording, its location cap, its uncapped entry, its inert rendering and the bound with it.
`tests/test_final_phase.py` drives `run_final_stage()` over real git histories: the blocked reason, the hold
comment, a still-held re-run and a stale acceptance name the commits; a `sync_main()`-shaped merge names the
unit's own commit; and the commit limit, a failing listing, an absent and an unreadable intermediate commit,
and an exception each skip with a console line and leave the hold, its record and its identities as they
were. An empty delta runs no `git rev-list`. Its fix tests build a real history with a commit outside a
recorded fix and one or two inside (a dispatch, then a CI-fix round), and record the fix in the ledger as a
previous process would: the commit inside renders the label and the one outside does not; a `./` path matches
the plan path; a declined location is marked; more locations than the cap render a count while the listing
record keeps them all; a fix naming no plan-document path renders no location; a review checkpoint saved after
the fix removes the label; an unattributed entry and an unreadable record get none; no identity changes. The
fix loop's record is driven through `run_final_audit()` with a stub dev: a fix that moved the head is recorded
with its findings and declines, a path-only or shifted-line decline among several findings at one path marks none of
them, a decline at the exact line marks that finding and not the one dev fixed, one whose head did not move or whose head could not be read is not, and every
other `progress` key is intact. `tests/test_ledger.py` pins the lifetime: a later checkpoint and `--restart`
remove the record.

**Rollback.** Revert the commit. Holds show the excerpt without provenance. Provenance left in a hold record
is ignored, because the reader ignores the extra field. Reverting PR 4 alone leaves holds showing the sha and
subject without the fix label, and a fix record left in a ledger is not read.

## 3.165 A PR-summary prompt's own examples picked the output's language

`gh_pr._pr_summary_prompt()`'s TITLE/CHANGES illustrations were written in Korean (`rayon 워크스페이스
의존성 추가`, `추가한다`/`바꾸었다`), carried over from tuning this prompt against a target repository
whose own convention is Korean prose (`target-repo`'s `agent/agent-guide.md`: "Korean primary").
The prompt named a mood rule (noun phrase, not a declarative verb) but never a language, so on a repo with
no Korean convention of its own -- this project's history is the measured case, 7 of 8 recent squash
titles -- the model completed the pattern the example set rather than the rule it illustrated.

**The fix keeps reasona out of the choice, and out of the prompt.** The illustrations are now in English --
that alone stops a repo with no Korean convention of its own from inheriting one by example. The prompt
does NOT also tell the dispatched role to go read `AGENTS.md` for a stated language: every provider this
project dispatches already loads its own repo's `AGENTS.md` at the start of its own session, unprompted --
reasona repeating that instruction would be redundant at best and, if worded differently from what the role
already read, a second authority to disagree with the first. The actual fix for "this repo wants a language
other than the fallback" is to state it once, where every role already looks: `CONTRIBUTING.md` states the
English convention, and `AGENTS.md` points at it.

(2026-09-21 update: `CLAUDE.md` was a second, byte-identical copy of `AGENTS.md`, kept only because Claude
Code at the time did not read `AGENTS.md` on its own -- codex loaded `AGENTS.md`, Claude loaded `CLAUDE.md`,
and this project dispatches both, so the same text had to sit under both names. Claude Code now reads
`AGENTS.md` directly, so the duplicate entry point was removed rather than kept in sync by hand -- one file,
one authority, matching every other provider this project dispatches.)

**Verification.** `tests/test_gh_pr.py::test_pr_summary_prompt_examples_carry_no_korean_text` greps the
prompt for the Hangul block and requires no match.

## 3.166 `make-plan`'s own dev role could decide an Open decision itself

`open_decisions.py`'s own docstring already stated the rule from both sides: `run-plan` refuses to start
while an entry lacks `decided: <choice>`, and "`make-plan`, which PRODUCES that section, holds the
identical rule from the other side: it never adds the tag itself." Nothing enforced the second half.
`dev_fix_prompt`/`consolidate_prompt` tell the dev role to escalate a genuine judgment call by adding
`escalated: <reason>` + `[key: ...]` + `[sig: ...]` and stop -- never to add `decided:` -- but that
instruction is prose in a prompt, not a gate a model dispatch can be relied on to obey. Measured twice:
`target-repo` plan `57-unwired-cancel-seam-plan` cycle 5 (2026-09-13) shows dev adding
`decided: (i) -- ...` to four entries that carried only `escalated:` the cycle before, renaming their
auto-generated hash keys to clean slugs in the same edit -- the plan converged with them in place, no
operator ever asked. `reasona` plans `10-dispatch-signals`/`11-plan-self-correction` (2026-09-19) repeated
it: dev decided two entries outright, `make-plan` converged (`exit=0`) on both, and only a chance manual
inspection caught it -- by then the run's own `draft_orig`/cycle logs from the offending cycle had already
been superseded by a `--restart`, so neither run's exact dev turn survives to inspect today. Both times the
harm is the same: `run-plan`'s Open Decisions Gate reads `decided:` at face value, so a dev-authored
decision is indistinguishable there from an operator's and proceeds straight past the one checkpoint that
exists to give a human the choice.

**The fix reverts, it does not just detect.** `open_decisions.strip_self_decided(before, after)` compares
the plan text right before a dev dispatch (`before`) against right after (`after`): any entry `after`
shows `decided:` on, that `before`'s matching `[key: ...]` entry did NOT already show `decided:` on
(matched by key, so an entry dev escalated and decided in the very same turn is covered too, not just one
that already existed undecided) -- strips exactly that `decided:` line back out, leaving the rest of the
edit (the escalation text, the reworded key, everything else) intact. `orchestrate.dev_fix()` and
`orchestrate.consolidate()` (the only two call sites that ever dispatch the `dev` role against the plan
file) snapshot `paths.plan_file` before their own `dispatch_role()` call and run this check right after,
writing the cleaned text back before anything downstream -- `_drive_format_gate()`'s own format-only
retries included -- ever reads the file again. A run-plan resumed on the resulting document sees the entry
exactly as if dev had followed the rule: escalated, undecided, waiting on the operator.

**Reported, not just silently corrected.** Every call site threads the stripped keys into
`DevResult.self_decided_reverted` (never parsed from the model's own RESULT block -- set after the fact,
the one field on that dataclass that is not the dev's own claim), and `orchestrate.py` does two things with
it: `console.report()` prints it immediately, on this run's own real-time channel, the instant it happens;
`RunResult.warnings` also carries one line per key, so it survives into the run's final summary even for an
operator who was not watching live.

**Verification.** `tests/test_open_decisions.py`'s `strip_self_decided` block covers a dev-decided entry
that already existed undecided, one dev both escalated and decided in the same turn, an
already-operator-decided entry left untouched even when its prose is reworded, and the no-op case.
`tests/plan/test_orchestrate.py::test_dev_fix_reverts_a_decided_tag_dev_wrote_on_its_own` and
`::test_dev_fix_leaves_an_operator_made_decision_alone` drive `dev_fix()` end to end through a fake
dispatch that edits the plan file exactly as a real one would.

## 3.167 A review/scan MUST_FIX blocked a PR that does not exist yet

`run_pr_cycle()`'s review and scan stages dispatch BEFORE the unit's own PR exists -- `ship_plan.py`
creates it afterward, and `gh_pr.build_pr_body()` writes its body then. Measured on `target-repo`
plan 61: a `codex` reviewer read the target repo's own PR-body convention (a required `## Plan reference`
section) and filed a MUST_FIX about the PR's own body -- content that, at review time, is not written by
anyone yet. `dev` had no PR to fix, reported `not fixed: PR_BODY` with no commit, and the cycle read as a
no-op failure. The same diff re-reviewed passed: `claude` had filed the identical observation as ADVISORY,
`codex` as MUST_FIX -- disposition disagreement between reviewers on one real rule, not a defect in either
model's reading of it.

`final_phase.py`'s own final-audit gate already had this exact classification for its OWN PR-metadata
findings (`_pr_meta_fix_authorized()`, gated on `_PR_META_LOCATION_LINE`'s documented shape: path `PR` or
the PR's own URL, subject `title`/`body`/`description`) -- final audit runs once the PR exists, so a
finding there is legitimately about real content. Review/scan needed the identical shape, but demoting
instead of authorizing: a MUST_FIX under that same PR-metadata location is downgraded to ADVISORY, since
there is no PR yet for it to be about, and PR content already gets checked once it exists, at the final
audit, so nothing is silently dropped -- the check runs, exactly once, at the stage where the content it
judges actually has an author.

**Shared, not duplicated.** `pr_meta_fix_authorized()`/`pr_meta_subject()`/`same_pr_url()`/`PR_META_PATH`/
`PR_META_SUBJECTS` moved from `final_phase.py`'s own private names into `finding_adapter.py` (the one
module both `final_phase.py` and `pr_cycle.py` already import from -- `final_phase.py` imports FROM
`pr_cycle.py`, so the reverse direction is not available). `final_phase.py`'s private names are now thin
aliases onto the shared ones, so its own large existing test suite needed no changes. `finding_adapter.
demote_pr_meta_findings(result, *, pr_url)` is the new half: every `run_pr_cycle()` review/scan call site
passes `pr_url=""` (there is never a real PR to compare a finding's location against at this stage), which
makes `same_pr_url()` always `False` and leaves only the bare `PR_META_PATH` match reachable -- exactly the
shape a finding about a not-yet-existing PR is filed under.

**Reported, not silent.** `pr_cycle.py`'s `_demote_pr_meta()` (wrapping every `merge()` call in the review
FULL/recheck routes and the scan route) prints a `console.report()` line naming how many findings it
demoted, the same real-time channel §3.166's revert already uses.

**Verification.** `tests/test_finding_adapter.py`'s `demote_pr_meta_findings` block covers a PR-body
MUST_FIX with no PR yet (demoted, gate no longer FIX_REQUIRED), ordinary repository-content findings left
alone, an already-ADVISORY PR-body note left alone, and a demoted PR-metadata finding never masking an
unrelated MUST_FIX in the same batch. `tests/test_pr_cycle.py::test_a_pr_body_must_fix_never_blocks_review_no_pr_exists_yet`
drives `run_pr_cycle()` end to end and asserts no dev-fix dispatch happens at all for a PR-body-only
MUST_FIX.

## 3.168 A moved doc section's dangling pointer only surfaced once run-plan was already mid-execution

Measured on `target-repo` plan 60 PR 6: a unit moved a section out of `docs/deployment.md`.
`config/boot/engine_boot.yaml`'s own comment pointed at that section by path but was not in the unit's
`files:`. The dev agent had no way out -- fixing the comment was an out-of-scope edit for a unit declared
as a pure doc move, leaving it merged a dangling pointer -- so the unit deadlocked at the final check with
no new commit possible; a human had to read the logs, diagnose it as a plan defect rather than a reasona
one, and land a prerequisite PR to repoint the reference before the plan could proceed. Plan 61's author
avoided the same defect by grepping the target repo by hand, once per plan, for every moved section's path
before `run-plan` started -- 33 units checked against 40 section titles, entirely manual.

**Two detectors, one shared core, different severities.** `reasona/plan/doc_move_check.py`'s `check_unit()`
takes a PR unit's declared `files:` and, for each already-existing doc among them, greps the target repo
for that doc's own path matched at a token boundary (`(?<![A-Za-z0-9_./-])<path>(?![A-Za-z0-9_.-])`, so a
longer path that merely contains it -- `docs/deployment.md.bak`, `old/docs/deployment.md` -- is never
mistaken for a live pointer to it). Deliberately path-string level only: no attempt is made to identify
WHICH section a unit removes, since the path itself is what plan 60's own missed reference actually was
(a YAML comment naming `docs/deployment.md` verbatim).

- **Prevention, ADVISORY.** `plan.orchestrate._advisory_findings()` runs `doc_move_check.check()` (the
  whole-plan form, one call per `check_unit()` per PR unit) at `make-plan` time and feeds its output into
  the same dev-fix-prompt channel `check_plan.py`'s own structural advisories already use. The plan is
  still a draft here, so a false positive costs the author one line of judgment, and the fix -- add the
  referencing file to this unit's `files:`, or leave the doc alone -- is nearly free.
- **Safety net, BLOCKING.** `pr_cycle.run_pr_cycle()`'s own `_add_doc_move_findings()` wraps every
  review-cycle `merge()` call (both the recheck and FULL routes, alongside §3.167's `_demote_pr_meta()`)
  and re-runs `check_unit()` per unit, scoped by `only_docs=` to just the docs THIS unit's own diff
  (`ci_gate.changed_files(workdir, base_branch)`) actually touched -- not merely declared. A hit becomes a
  synthetic `Finding(disposition=MUST_FIX, ...)` appended straight onto the merged `ReviewResult`, so it
  drives the ordinary cycle-gate/dev-fix machinery exactly like a reviewer-authored finding would, with no
  separate escape path to wire.

**BLOCKING here is not a dead end.** The obvious worry -- a unit declared as a pure doc move now has to
either violate its own manifest scope or ship a dangling pointer, precisely plan 60's original bind -- does
not hold in this codebase: `plan_contract.py` classifies a unit widening its own `files:` entry as
`unit-files`, tier `REPORTED`, never `HOLD` (`docs/plans/11-plan-self-correction.md`'s own self-correction
mechanism). A dev fixing this finding can widen `files:` to include the referencing file and edit it in the
same commit, with no plan-contract block; landing a prerequisite PR that repoints the reference first
remains the other option, unchanged from what plan 60's own human remediation did by hand. Both are named
in the finding text (`doc_move_check._message()`) so the dev is never left to guess which one is available.

**Why BLOCKING is safe even though the detector itself is coarse.** The `make-plan`-time check runs
unconditionally against every declared existing doc, so oversized advisory noise there is expected and
cheap. The `run-plan`-time check narrows to `only_docs=` -- a doc only counts if this unit's OWN diff
against `base_branch` actually changed it -- which is exactly the evidence that separates "this unit is
plausibly moving/removing content out of this doc" from "this unit merely declared a doc it never
touched." A unit that declares a doc but never edits it in this diff never sees this finding at run-plan
time, regardless of what `make-plan`'s own broader ADVISORY pass already surfaced about it.

**Verification.** `tests/plan/test_doc_move_check.py` covers a flagged out-of-scope reference, a
declared-and-therefore-silent reference, a not-yet-created doc (skipped), the boundary-match negative case
(`docs/deployment.md.bak`, `old/docs/deployment.md`), no-manifest, and non-doc files never being checked.
`tests/plan/test_orchestrate.py::test_advisory_findings_includes_a_doc_move_check_hit` drives
`_advisory_findings()` end to end. `tests/test_pr_cycle.py::test_a_dangling_doc_reference_blocks_review_as_a_safety_net`
drives `run_pr_cycle()` through a real git history (a `base` branch with the pre-move doc content, a
further commit that moves the section out) and a dev-fix stub that performs an actual repointing commit,
proving the synthetic MUST_FIX blocks cycle 1 and clears once the real diff resolves it;
`::test_no_doc_move_finding_when_the_referencer_is_already_declared` is its negative twin.

## 3.169 A unit's own diff can touch a file none of its declarers agreed on

Measured on `target-repo` (the 61-dev report): `crates/target-config/tests/deploy_config_drift.rs`
was touched by six different PR units across one plan, and fewer than two of them declared it in their own
`files:`. `check_plan.py`'s own format gate only compares DECLARED file sets against each other -- an
implicit-overlap advisory fires when two units' `files:` share a path with no `depends_on` edge between
them -- so a file a unit's diff actually touches but never declared is invisible to that check entirely.
Nothing else in the pipeline reads a unit's real diff against its own manifest entry either, so this class
of under-declaration goes uncaught until it eventually causes a real merge conflict between two units that
never knew they shared a file.

**Where the fix lives.** `final_phase._report_undeclared_files(stage_name, unit, changed_files)` runs right
before `squash_merge()`, in `run_final_stage()` -- the one point in the pipeline where a unit's own REAL
diff (`capture_changed_files()`, already computed for the merge itself) and its own declared `files:` are
both in hand, with the unit's worktree not yet deleted. Any file in `changed_files` that `plan_compile.
covers()` (a directory prefix or glob counts) does not cover is named in a `console.report()` line -- "N
file(s) this PR's `files:` does not declare", each path listed, with the remedy stated inline: widen
`files:`, or check for a missed `depends_on` edge.

**Advisory, never blocking, deliberately.** A small legitimate ancillary edit (a shared test fixture, a
generated file) is common and must never block a merge on its own -- this is a report, not a gate, and it
runs after the unit has already passed everything that DOES gate it. A unit with `files: []` (nothing
declared at all) is not itself an omission worth reporting here; that reads the same "no files declared"
way `pr_cycle.py`'s `_is_docs_only()` already treats it elsewhere.

**Verification.** `tests/test_final_phase.py::test_a_file_outside_files_is_reported_not_blocked`,
`::test_a_directory_declaration_covers_a_file_beneath_it`, and `::test_no_files_declared_at_all_reports_nothing`
cover the check in isolation; `::test_run_final_stage_reports_undeclared_files_before_the_merge` drives the
full `run_final_stage()` path and confirms the report fires before a successful merge, never blocking it.

## 3.170 Two reasona processes racing the same plan corrupt each other's state

Measured on project-e (`62-dev`, plan 62, 2026-09-20): a stray second `make-plan` process was started against a
plan another `make-plan` was already converging. Both processes edited the same operator plan file; the
run that lost the race aborted with `... was edited since this run started (the plan was edited outside
"## Open decisions (human)")` against a `draft_orig` baseline neither process itself had actually produced
-- the other process's concurrent write had already moved the file out from under it. Nothing in the CLI
checked for a second invocation before starting; this had happened before in this project's own history
(a grep of `.reasona/log/plan/*/logs/main-c*-dev-log*.log` across every historical plan run turned up the
same shape earlier too), always requiring a human to notice the corrupted state and restart by hand.

**The fix is a lock, not a policy.** `reasona/run_lock.py`'s `acquire(workdir, plan_name, command)` is a
context manager that atomically creates (`os.open(..., O_CREAT | O_EXCL)`) a per-plan lock file at
`<workdir>/.reasona/log/lock/<plan_name>.json`, holding `{pid, command, started_at}` for the life of the
`with` block. `_cmd_make_plan`, `_cmd_ship_plan`, and `_cmd_run_plan` (`reasona/cli.py`) each acquire it
before doing any real work -- shared across all three commands, not just `make-plan`, since `ship-plan` and
`run-plan` mutate the same merged plan document's own worktree/branch just as `make-plan` mutates its
draft. A second invocation on the same plan while the lock is held raises `LockHeld` immediately, before
any dispatch, with a message naming the blocking command, its pid, and when it started; the CLI prints it
to stderr and exits 1 rather than proceeding into a race.

**Stale locks self-heal.** A lock file left behind by a process that is no longer running (`os.kill(pid,
0)` raises `ProcessLookupError`) is evidence of a crash, not a live claim -- `acquire()` takes it over
automatically rather than requiring a human to delete it by hand. Release only removes the lock if it still
names this process's own pid (`_read(path).get("pid") == mine["pid"]`), so a release racing a stale-lock
takeover by a different process never deletes that new owner's lock out from under it.

`_cmd_run_plan`'s own body is large and already has several early returns before this change, so the lock
is entered/exited via `lock.__enter__()`/`lock.__exit__(None, None, None)` directly rather than a `with`
block, avoiding a full re-indent of the pre-existing function; `_cmd_make_plan` and `_cmd_ship_plan`, both
smaller, use an ordinary `with run_lock.acquire(...):` block.

**Verification.** `tests/test_run_lock.py` covers normal acquire/release, a live holder blocking a second
acquire (with the blocking command and pid named in the error), a stale lock from a genuinely dead process
(a real `subprocess.Popen` waited to completion) being taken over, two different plans never contending,
and a release after being preempted never deleting the new owner's lock. `tests/test_cli.py` and
`tests/plan/test_cli.py` each add one integration test per command confirming the CLI itself returns exit
code 1 and prints the `already running against plan` message when the lock is already held.

## 3.171 make-plan re-dispatched a fix only a human could make

Measured on project-e (`61-dev`, plan 61, 2026-09-18): review cycles 4 through 8 all raised the same two
BLOCKING findings, and the dev role's own `CHANGES:` text said outright, cycle after cycle, that no plan
edit was possible -- both findings named an `## Open decisions (human)` entry that had no `decided:` tag
yet, which only the operator can write (`_revert_self_decided()` already undoes a `decided:` dev writes on
its own). `run()` had no way to notice this: it re-dispatched a full review + dev-fix round every time,
burning five cycles before a human read the log, added the missing `decided:` by hand, and let cycle 9
converge. `run-plan`'s `cycle_gate.py` already refuses to repeat a fix whose previous round left the tree
unmoved ("the previous fix cycle made no new commit ... dispatching another fix would repeat the same
no-op"); `make-plan` had no equivalent, even though its own "tree" is just the plan file's text.

**The fix compares two cycles, not one.** `DevResult.plan_unchanged` (`reasona/plan/roles.py`) is set in
`dev_fix()` by comparing the plan file's text before dispatch against its text after `_revert_self_decided()`
ran -- true only when the fix genuinely wrote nothing. `State.last_fix_plan_unchanged`/`last_fix_keys`
(`reasona/plan/state.py`) persist that flag and the `.key` set of the BLOCKING findings the last-dispatched
fix was actually asked to address, across the cycle boundary neither field otherwise survives. Before
checkpointing a fresh review verdict for another dev-fix dispatch, `run()` stops instead and returns outcome
`BLOCKED` when all three hold: the previous fix left the plan text unchanged, this cycle's BLOCKING keys are
a *subset* of what that fix was already asked to fix (a genuine recurrence, not a new finding dev has not
had a turn at yet), and every one of them is `decision`-scope (cites an Open-decisions entry) or already
escalated via `[sig: ...]` -- both are findings dev cannot resolve by editing the plan, no matter how many
more cycles run.

**Why the subset check, not just "is it decision-scope".** A finding's scope alone is not enough: dev CAN
act on a first-seen decision-scope finding by recording it as an escalation (`ESCALATED: [sig: ...]` in its
own RESULT block, no plan edit required) the moment it appears, and a genuinely new decision -- one this
BLOCKING set has never been asked to fix before -- deserves that first attempt. Comparing key sets is what
tells "the fix already tried and could do nothing" apart from "the fix has not been offered this one yet".

**Verification.**
`tests/plan/test_orchestrate.py::test_stops_dispatching_once_all_blocking_is_a_human_decision_and_the_last_fix_was_a_no_op`
reproduces the incident directly -- confirmed failing (looping to `max_cycles`) before the fix, then passing
with outcome `BLOCKED` and exactly one dev dispatch, never two. The existing
`::test_a_finding_about_another_decision_is_not_dropped` is the negative case already in the suite: a
second, previously-unseen decision surfacing at cycle 1 must still get its own fix cycle, and continues to
converge (`CONVERGED`) rather than being mistaken for the same stuck recurrence.

## 3.172 A Korean sentence naming PR numbers also feeds the extractor particles

Measured on project-e (`61-dev`, plan 61, 2026-09-18): the same final report's `reach:` line read `(reach: PR 23,
PR 27)과, PR 28, PR 28)은, PR 29, PR 로, PR 범위를, PR 을, PR 크기, PR 하나가, PR 하나로 -- gates this many
PRs)`. `report.py`'s `_PR_MENTION` was `\bPR\s+(\S+)\b` -- any non-whitespace run after `PR `, with no
requirement that it be a number. Running Korean prose puts a particle (`PR 을`, `PR 로`) or a closing
paren carried over from an adjacent number (`PR 27)과`) right after the literal word "PR" as often as it
puts a real PR number there, and `\S+` cannot tell the two apart. The inflated, duplicate-laden list feeds
two things directly: `non_escalated.sort(key=lambda e: -len(e["reach"]))` (the ranking a human reads a
decision's importance from) and the rendered "gates this many PRs" count itself -- both wrong on any entry
whose prose happened to phrase a PR reference in a way this pattern also matched.

**The fix is a narrower pattern, not a cleanup pass.** `_PR_MENTION` is now `\bPR\s*(\d+)\b` -- a digit run
is the only thing that can follow, so a particle or trailing punctuation simply does not match at all,
rather than matching and needing to be filtered back out afterward. `reach`'s dedup (`sorted({...})`) was
already there; its sort key changed from plain string order (which read a two-digit PR as coming before a
one-digit one, e.g. "10" < "9") to `key=int`, the ordering the ranking's reader actually expects.

**Verification.**
`tests/plan/test_report.py::test_reach_only_counts_actual_pr_numbers_not_trailing_korean_particles` feeds
`_open_decision_entries()` the exact sentence shape from the incident and asserts `reach == ["23", "27",
"28"]` -- confirmed failing against the old pattern (it also captured `"27)과"`, `"28)은"`, `"로"`, `"을"`,
and more) before the fix.

## 3.173 A decision's `[key: ...]` can be a dumped signature instead of a name

Measured on project-e (`61-dev`, plan 61, 2026-09-18): a dev-authored `## Open decisions (human)` entry carried
`[key: PR-28|deliverable-manifest-개수-검증-결과만-결함-계약-과제-나눈-남기]` -- a dozen prose tokens joined
with hyphens behind a `scope|` prefix, the exact shape `finding_key.signature()` builds for its OWN internal
recurrence-matching key, never a name a human wrote to be read. 61-dev could not tell from the key, or from
the entry's own title (independently truncated mid-sentence with an unclosed quote in the same run), what
the decision was even about, and had to re-open the plan's prose every time. `check_plan.py`'s own comment
had named the intended shape since `docs/plans/08-decision-names.md` decided it ("`[key: <slug>]` is the
entry's NAME -- a short kebab-case slug"), but nothing ever checked it: `_open_decisions()` recorded
whatever text sat inside `[key: ...]` and moved on.

**What is fixable here and what is not.** The entry's title truncation is the dev MODEL's own prose, written
once and already committed to the plan by the time anyone reads it -- there is no deterministic input
`check_plan.py` could re-derive a better title from, and no code path manufactures it. The `[key: ...]`
value is different: PLAN-FORMAT already specifies its shape in enough detail to check mechanically, so a
value that plainly is not that shape is a checkable format defect like any other this module already
reports, not a matter of prose quality.

**The check.** `_bad_key_shape(value)` (`reasona/plan/check_plan.py`) flags a value containing `|` (the
`scope|signature` frame `finding_key.make_key()` builds -- no slug a human names carries one) or matching
`_KEBAB_SLUG` but running past `_KEY_SEGMENT_CAP` (6) hyphen-joined segments -- generous against every real
slug already in this project's own plans (`legacy-signature-keys`, `observability-followup-owner`: 3
segments each) while still catching a dumped signature's dozen-token tail. `_open_decisions()` reports it as
an ADVISORY, not a violation: the entry already exists and already has SOME name, however unreadable: this
is not a missing tag `check_plan._KEY_TAG`'s existing violation branch already covers, only a poorly-shaped
one, and it flows through `orchestrate._advisory_findings()` into the next dev-fix cycle's prompt the same
way every other structural advisory already does -- the next cycle gets a chance to rename it, an operator
reading the plan directly is not blocked from doing so either.

**Verification.** `tests/plan/test_check_plan.py::test_a_key_shaped_like_a_dumped_signature_is_an_advisory`
reproduces the incident's key shape and asserts the advisory fires;
`::test_a_short_kebab_key_is_not_flagged` is the negative case, confirming an ordinary short slug
(`rejection-delta`) never trips it.

## 3.174 A dependency's own download failure was misread as a code defect

Measured on project-e (`61-dev`, plan 61, §PR 4): a build step's `curl` fetch of `protoc` from GitHub's release
CDN answered 504 -- a transient failure of a third party this PR's code has no control over. `classify_ci_
failure()`'s `_INFRA_LOG_RE` already exists for exactly this call (§`gh_review.plan_ci_response()`'s Issue
#79 rationale: a crashed job carries no verdict about the code), but it only recognized GitHub API's OWN
crashes (`HttpError: Server Error`, an action's `##[error]HttpError`) -- a build tool failing to fetch an
unrelated dependency was never in its shape. The failure reached `dev` as CODE, and `dev` edited the CI
workflow file it could find near the failure -- an out-of-scope change, discarded, that left the human
operator to merge two unrelated upstream PRs by hand before the run could resume.

**The fix.** `_INFRA_LOG_RE` gained three more alternatives, each pinned to the CALLING TOOL'S OWN error
line rather than the bare status code, for the same reason the existing GitHub-API alternatives already
avoid the bare digits: a suite asserting on its own 502/504 handling (`http::tests::retries_on_504`) prints
those digits too, and must stay CODE. `curl: (22) ... returned error: 504` (or `Failed to connect`/
`Connection timed out`/`Could not resolve host`/`Connection reset by peer`), `wget`'s own `ERROR 5\d\d:`
line, and `Temporary failure in name resolution` (a DNS resolver's own message) all name the FETCHING TOOL
crashing, never a test's output about one. Once classified `INFRA`, the existing rerun path (`gh run rerun
--failed`, capped and rate-limited) is what actually retries the job -- no new retry logic was needed, only
the classification gap that kept this failure from reaching it.

**Verification.** `tests/test_ci_infra_failure.py::test_a_download_step_hitting_a_transient_network_failure_
is_infra` reproduces the `protoc`/`curl` 504, a `wget` 502, and a DNS resolution failure, all now `INFRA`;
`::test_a_suite_asserting_on_a_504_response_body_is_still_code` is the negative case, confirming a test
whose own name and output mention "504" still classifies `CODE`.

## 3.175 A pre-PR MUST_FIX about the PR body was already fixed before this report arrived

61-dev also asked to look at plan 61 §PR 24: a reviewer filed a MUST_FIX citing the target repo's PR-body
convention, `dev` had no PR yet to fix it in, and the same diff re-reviewed later passed -- reported as two
separate defects (a hallucinated citation, and cross-run verdict non-determinism). Reading the actual logs
(`target-repo/.reasona/log/dev/61-config-doc-split-plan/pr-24/`, timestamped 2026-09-19 23:32)
found this is §3.167 verbatim: `codex` filed the PR-body observation as MUST_FIX, `claude` filed the
identical observation as ADVISORY, and a later `--restart` of the SAME cycle re-sent the identical prompt
(`main-c3-review1-prompt_codex_gpt-5.6-sol_high.prev1.txt` diffs byte-identical against the non-`.prev1`
retry) and got `FAIL` then `PASS` -- not two defects, but two symptoms of one: the finding was genuinely
undecidable at review time (there is no PR body yet to judge), so which side of MUST_FIX/ADVISORY a model
landed on varied by model and by run.

`finding_adapter.demote_pr_meta_findings()` (§3.167, commit `37c0f16`) already resolves this by removing
the undecidable judgment call itself -- a PR-metadata MUST_FIX with no PR yet is unconditionally demoted to
ADVISORY before disposition ever reaches a gate, so neither a reviewer's disposition choice nor a rerun's
sampling variance can produce a blocking verdict from it. That commit predates the plan-61 PR-24 run by
about 25 hours and is already an ancestor of the currently-installed CLI (`reasona 0.1.68`, `fd1c8435e243`).
No new code follows from this report; 61-dev was told the incident is already fixed upstream of the logs it
was read from, and to confirm on a fresh run rather than a re-read of the old one.

## 3.176 A final-audit MUST_FIX kept demanding a build dev's own gate forbade

61-dev's follow-up report on plan 60/61: `final_phase.py`'s final-audit review repeatedly demanded `make
ci` -- the project's configured `ci.full` -- as MUST_FIX evidence, while dev's own dispatch prompt states
"[CI gate]: make ci-fast. Do not run a project-wide build/test yourself before committing". Measured on
plan 61 PR 11: the identical demand repeated across three straight final-audit cycles (c1, c2, c3), each
declined by dev on exactly that ground. `_audit_cycle_prompt()`'s own follow-up text already asks the
reviewer to weigh a declined reason and not re-report a finding that reason still holds against -- a soft
nudge that did not hold across three independent dispatches of the same reviewer model.

Two other candidate fixes were weighed and set aside first. A general "reviewers disagree -> reconfirm
once" policy (61-dev's original ask) was checked against plan 60 PR 2-7's own logs: most "disagreement"
there was either two independent reviewers correctly flagging different things (already handled by the
existing any-MUST_FIX-blocks gate) or a genuinely unresolved finding recurring across real cycles (pr-5,
codex FAIL for four straight cycles until dev's actual fix landed at c5) -- a reconfirm dispatch would have
changed neither outcome, only added latency. It was not built. A pattern requiring RECURRENCE (this same
finding declined once already) before demoting was also considered, to guard against a naive keyword match
misfiring -- but the config already gives a fully structural anchor (the literal `ci.full` string), the
same kind of field `demote_pr_meta_findings()` already keys on rather than free text, so requiring a prior
cycle's decline first would only cost one extra round-trip for no added safety.

**The fix.** `finding_adapter.demote_forbidden_ci_findings(result, *, forbidden_command)` reclassifies a
MUST_FIX ADVISORY when its own `fix` field -- the concrete instructed action, never `contract`/`scenario`,
which may only NAME the command in passing -- asks dev to run `forbidden_command` as a whole word.
`forbidden_command` is `final_phase.run_final_audit()`'s own resolved `ci.full` (`config_file.
resolve_ci_command("full", ...)`), read fresh every cycle beside the existing `ci_fast_command` resolution,
never a guessed English phrase. Dropping no real check: the PR's own GitHub Actions CI runs `ci.full` on
every push regardless of what this stage's review demands (`gh_review.py`'s CI-watch path already covers a
real failure there), so demoting only removes a duplicate, locally-forbidden re-ask.

**Verification.** `tests/test_finding_adapter.py`'s `demote_forbidden_ci_findings` block covers the plan-61
shape (demoted), a finding that only names the command in `contract` without asking `fix` to run it (left
alone), a partial-word false match (`"ci"` must not fire on `cicd.sh`), an unconfigured `ci.full` (no-op),
and an unrelated MUST_FIX in the same batch staying blocking.
`tests/test_final_phase.py::test_a_must_fix_demanding_the_forbidden_ci_full_command_never_blocks_the_audit`
drives `run_final_audit()` end to end with a real `ci.full` config and asserts the audit passes clean.

## 3.177 A GitHub outage or a spent agent credit ends a run for a human to notice

61-dev's third item in the same report: a stalled `run-plan` waiting on GitHub, or one that hit a
dispatch agent's exhausted credit/quota, ends the run and waits for a human to notice and re-run it by
hand -- confirmed working once resumed, which is what made the gap visible: reasona was never wrong about
the cause, only silent about who acts on it. Splitting the rerun-vs-log-wait counter (61-dev's original
ask) was set aside: `gh_review.py`'s own reason string already says "Re-run once GitHub is healthy" when
this happens, and `agent/dispatch.py`'s `MODEL_UNAVAILABLE` classification (`out_of_credits`, `usage
limit`, `rate limit`, `quota`, `401`, `403`) is already a deliberate, never-retried hard blocker -- both
are ALREADY structurally distinct from a real code failure; no new reasona classification was missing.

The gap was operational, not a code defect in `reasona` itself: nothing between "reasona correctly stopped
and named the reason" and "a human happens to look" acts on the reason it already gave. That is the
`~/.claude/skills/reasona/SKILL.md` operator skill's job, not this repository's -- §3.1 of that skill now
recognizes both reason shapes verbatim and, instead of paging the operator on first sight, waits 15
minutes and re-runs the identical command (which resumes from the ledger, same as any interrupted run),
capped at 4 hours (16 attempts) before escalating to a real stop-and-report. No `reasona` source file
changed for this item.

## 3.178 The running plan document was its own unresolvable doc-move referencer

`project-d` reported (plan `01-heuristic-port-to-rust-plan`, PR 1): a unit that legitimately edited
`README.md` (a section the Item asked to update, not move out) kept receiving the same BLOCKING doc-move
MUST_FIX (`doc_move_check.py`, §3.168) across every cycle, with all three of `_message()`'s own remedies
structurally closed. The single referencer `_referencers()` found was `docs/plans/
01-heuristic-port-to-rust-plan.md` -- the plan document driving the very unit under review.

That referencer was unavoidable, not incidental: the plan document necessarily restates a declared doc's
path at least once per PR that declares it (`files:` manifest line) and again wherever an Item instructs
that doc be edited. None of that is a dangling pointer left behind by a move -- it is the plan's own
authoring text, not state this PR's diff ships. `_referencers()` excluded only `declared` (the checked
unit's own `files:`); the plan document itself was never excluded, so once `ship-plan` committed it
(making it visible to `git grep`), every unit that both declares an existing doc AND is actually touched
by that unit's diff receives a permanently unresolvable MUST_FIX.

Fix (`reasona/plan/doc_move_check.py`): `check_unit()`/`check()` gained `plan_path` (relative to
`workdir`) -- the running plan document is never counted as a referencer, full stop. Considered and
rejected: (a) excluding only the plan's manifest region, keeping prose BLOCKING -- the report's own
offending lines were Item prose (`README.md 의 「구조」 절이 ...`), not manifest lines, so this would not
have closed the incident; (b) demoting to ADVISORY (the `demote_pr_meta_findings()` §3.167 pattern) --
rejected because the plan document is never a legitimate referencer for THIS check's purpose (a stale
pointer left behind by a move), unlike a PR-body MUST_FIX which is sometimes legitimate once the PR
exists; excluding it outright loses no real signal. `pr_cycle.py`'s BLOCKING call site (`_add_doc_move_
findings`) now resolves its own `plan_path` relative to the unit's `workdir` the same way `_live_files_
and_section()` already does, and passes it through. `tests/plan/test_doc_move_check.py` adds the
regression (plan document committed, containing its own `files:` manifest line for the checked doc, is
never flagged) alongside a negative case (a genuinely different external file referencing the same doc is
still flagged even when the plan also mentions it).

## 3.179 A reviewer's stale MUST_FIX and dev's honest decline both blocked the unit

project-d reported (plan `01-heuristic-port-to-rust-plan`, PR 7, 2026-09-22): a reviewer's MUST_FIX
cited `crates/project-d/src/labels/label_rules.rs:416`'s `is_repeated`, `ascii_digits`, `is_mask` et al. as
duplicates of helpers already in two sibling files -- true of an EARLIER cycle's tree, but a prior cycle
had already moved every one of them into `boundary.rs` and deleted the copies. Dev correctly declined the
finding each cycle with a reason (`- not fixed: ... -- already deduplicated into boundary.rs`) and made no
new commit, since there was nothing left to fix. `cycle_gate.evaluate()`'s `unchanged_since_last_fix`
branch read that exactly like a lazy no-op: `_message()`'s escape hatches (widen `files:`, fix the
reference, land a prerequisite PR) all target a genuinely broken reference, none of which existed here, so
the unit was one `stop-the-world` fail away with nothing dev could do differently. A plain re-run of the
same reviewer prompt reproduced the SAME wrong verdict byte-for-byte (`main-c6-review2-out_claude_opus_
high.prev1.txt` matched the fresh output) -- so a bare retry could never have closed this on its own.

**Considered and rejected.** Trusting dev's own `not fixed: -- <why>` enough to PASS the unit outright was
never on the table -- `fix_account.py`'s own module docstring: "trusting it enough to ACT on it would hand
the builder a way to declare its own work done." The fix instead earns dev's account exactly one thing: a
bounded RE-VERIFICATION by the REVIEWER itself, against the CURRENT tree, with dev's stated reasons in
view -- the same "one bounded retry" shape `last_fix_discarded`/`last_fix_uncommitted` already use, applied
to a third cause of an unmoved `HEAD`.

**Fix.** `cycle_gate.evaluate()` gained `declined_all`/`declined_retry_used`. Checked inside
`unchanged_since_last_fix`, AFTER discard/uncommitted (both explain a real change attempt this does not)
and BEFORE the plain no-op fail: when every surviving MUST_FIX was declined with a reason
(`fix_account.all_declined()`, itself built from `declined_finding()`/`account_lines()`/`declined_lines()`
-- moved here from `final_phase.py`'s own private copies so `pr_cycle.py`'s review loop and
`run_final_audit()` share one definition of "dev declined this finding" instead of two), the gate returns
`recheck_declined` once (spending budget like any other cycle) rather than failing. `pr_cycle.py`'s review
loop treats it like `inconclusive_retry`/`session_retry` -- no dev dispatch, `continue` -- but first builds
`_build_declined_addendum()`: dev's stated reasons appended to the VERY NEXT cycle's review prompt, with an
explicit instruction to quote the current file's actual content at the cited location before repeating the
finding. That is the one thing a plain re-run could not supply, and it is what makes the reconfirmation a
real re-check rather than the same question asked twice. `declined_retry_used` bounds it exactly once per
unit, matching `discard_retry_used`/`uncommitted_retry_used`; a second unmoved cycle after the
reconfirmation falls through to the ordinary no-op fail.

**Scope.** Wired into `pr_cycle.py`'s REVIEW loop only, matching the reported incident -- the scan loop
(bugbot+compliance) shares `cycle_gate.evaluate()` and could in principle hit the identical shape, but its
two-scanner, docs-only-branching dispatch structure is different enough that threading the same addendum
through it is a separate change, not yet made; a scan-stage recurrence of this report would be the trigger
to do it. `tests/test_cycle_gate.py` adds the gate-level cases (reconfirmation earned once, not earned
twice, discard/uncommitted still take priority, no decline is still a plain no-op);
`tests/test_pr_cycle.py` adds the end-to-end review-loop case (a declined MUST_FIX earns one
reconfirmation whose prompt carries dev's reason, and a reviewer that reverses itself on that reconfirmation
lets the unit pass; a reviewer that holds its ground fails on the ordinary no-op reason, not a second
retry).

## 3.180 A "fixed" claim missed the reconfirmation, and dev never knew widening `files:` was sanctioned

project-d ran §3.179's fix and reported it did not help pr-7 -- the SAME blocking finding survived a
third time, and §3.179's `recheck_declined` branch never fired. Two separate gaps, both confirmed by
reading the actual dispatch:

**Gap 1 -- `all_declined()` only recognized a decline.** Dev's account for the blocking finding was `fixed:
crates/project-d/src/labels/label_rules.rs -- also satisfies prior contract`, not `not fixed:` -- an earlier
cycle's own commit had already done the consolidation, so this cycle made no new commit either way. To the
gate, "no commit, and dev believes nothing more is needed" is the identical fact regardless of which word
dev used, but `fix_account.all_declined()` treated a `fixed:` claim as unaccounted, never as a trigger.
Fix: `fix_account.py` gained `settled_finding()`/`all_settled()` (a `fixed:` claim OR a reasoned decline,
either counts), sharing `_named_lines()` with the now-narrower `declined_finding()`/`all_declined()` (kept,
unchanged, for `final_phase.py`'s own narrower "dev declined this with a reason" nudge, a different use
case that should NOT widen). `cycle_gate.evaluate()`'s `declined_all`/`declined_retry_used` params and its
`recheck_declined` action were renamed to `all_settled_by_account`/`settled_retry_used`/`recheck_settled`
to match -- one day old, used nowhere outside this repository yet, so the rename cost nothing and a stale
name would have misled every reader after this entry. `pr_cycle.py`'s review-loop variables and
`_build_declined_addendum()` (now `_build_settled_addendum()`) renamed the same way; the addendum now
renders whichever of `fixed:`/`not fixed:` dev actually wrote, with the reason when one exists.

**Gap 2 -- the actual root cause: dev's own fix prompt never said widening `files:` was allowed.**
project-d's own investigation found this: the consolidation the reviewer demanded genuinely required
touching two sibling label files (`frn_kr.rs`, `rrn_kr.rs`) this PR unit's manifest never declared. Dev
read that as scope it could not touch and reported it as `not fixed: ... out of scope` in earlier cycles --
correctly, by the ONLY instruction its prompt gave: `fix_task()`'s scope sentence tells dev "if a genuine
reason stops you from fixing one (out of this unit's declared scope, ...), that is exactly what the second
shape [not fixed:] is for" -- guidance toward declining, never toward the alternative. That alternative
already exists and already works: `pr_cycle._current_unit_manifest()` re-reads the plan document live every
cycle and trusts a newly-added `files:` entry exactly when this unit's own diff actually touches that file
(its own docstring, matching `compliance.md`'s poc-scope reviewer check: "add the file to THIS unit's
manifest entry [if] it genuinely belongs here"), and `plan_contract.py` tags a `unit-files` change
`REPORTED`, never `BLOCKING` -- no `--accept-plan-change` needed. dev simply never knew this path was
sanctioned; the target repository's own convention (its `agent/plan-rules.md §3`, treating the merged plan
document as frozen) is what dev fell back to instead. Fix: `role_prompt.fix_task()` gained one paragraph,
right after the existing scope-decline sentence, telling dev that widening THIS unit's own `files:` entry
in the plan document is a tracked, non-blocking remedy when the fix genuinely belongs here and its own
commit actually touches the file -- decline only when the change does not belong in this unit at all.

**Verification.** `tests/test_fix_account.py` adds direct `settled_finding()`/`all_settled()` coverage
(fixed-claim, reasoned-decline, mixed, unaccounted, empty); `tests/test_cycle_gate.py` adds the renamed
gate-level case plus a dedicated "fixed claim, no reason" case; `tests/test_pr_cycle.py` adds an
end-to-end case mirroring §3.179's but with a `fixed: ... -- also satisfies prior contract` account instead
of a decline; `tests/agent/test_role_prompt.py` asserts the new scope-widening sentence is present. Full
suite green.

## 3.181 §3.179's own reconfirmation cannot reach a synthetic, code-injected finding

62-dev ran plan 62 PR 8 with §3.180 already installed and hit stop-the-world anyway, cycles 9-17, on
`pr_cycle._add_doc_move_findings()`'s own synthetic MUST_FIX -- 19 docs this unit only appended to or
edited in place, each referenced by path from some file outside the unit's own `files:` (336 referencing
files repo-wide for the busiest ones: `docs/glossary.md`, `docs/architecture.md`). dev declined all 19
with a reason every single cycle (`not fixed: docs/glossary.md -- empty finding ... nothing actionable
without inventing an issue -- prior contract unrelated`), which is exactly the account §3.180's
`all_settled()` was built to recognize, and `recheck_settled` did fire once -- but the reviewer
reconfirmed the identical 19 findings right back, because they were never the reviewer's own judgment to
begin with. `_add_doc_move_findings()` RE-COMPUTES this MUST_FIX from the live diff every cycle,
independent of what the reviewer's own review text says; §3.180's reconfirmation addendum asks the
REVIEWER to re-read the cited file and only repeat a finding that still shows the defect, but there is no
reviewer judgment in the loop here to redirect -- the finding regenerates mechanically as long as the diff
that triggers it is unchanged, which it always will be, since nothing about it was ever wrong.

**Root cause.** `doc_move_check.check_unit()`'s own docstring already says "path-string level only,
deliberately: no attempt is made to identify WHICH section a unit removes" -- true of the check itself,
but `_add_doc_move_findings()` never separately asked whether this unit's diff to the doc removed anything
at all. An external file's reference names the doc's PATH; that reference only goes dangling when content
actually leaves the doc (moved elsewhere or deleted), never when the doc is edited in place. The
detector's own trigger condition ("unit touched a referenced doc") is broader than the incident it exists
to prevent ("unit moved/deleted a referenced doc's content"), and the gap scales with how often a doc gets
cited -- a popular doc like `glossary.md` cannot ever be edited by any unit without tripping this MUST_FIX,
regardless of what the edit actually did.

**Fix.** `doc_move_check.py` gained `diff_removes_content(workdir, base_branch, doc_path) -> bool`: `git
diff --unified=0 base...HEAD -- doc_path`, true iff at least one deleted line (`-`, not `---`) appears;
fails OPEN (`True`) on any git error, the same safe default `ci_gate.classify_change()` uses for an
unresolvable `base_branch` -- an unnecessary MUST_FIX costs one cycle of judgment, a suppressed real one
ships a dangling reference. `pr_cycle._add_doc_move_findings()` now filters `touched` down to `move_risk`
(`diff_removes_content()` true) before calling `check_unit()`, so a pure addition or in-place edit never
synthesizes the finding at all -- the fix is upstream of `recheck_settled`, not a second reconfirmation
mechanism layered on top of it. §3.179's original safety-net test (a section genuinely moved out of
`docs/deployment.md`, content removed) is unaffected, since removing a line is exactly what still trips
the check.

**Verification.** `tests/plan/test_doc_move_check.py` adds direct `diff_removes_content()` coverage
(deletion present, pure addition, unresolvable base fails open); `tests/test_pr_cycle.py` adds
`test_no_doc_move_finding_when_the_edit_only_adds_content` (an append-only edit to a doc referenced from
an undeclared file passes at review cycle 1, no synthetic finding). Full suite green (3969).

## 3.182 §3.180's widening sanction needed a boundary: the manifest line, not its prose

project-d's pr-8 (plan 01, `CARD` detector, 2026-09-22) showed §3.180's `fix_task()` sentence working
as designed -- dev read it and widened this unit's own `files:` entry to cover six touched files, in the
same commit as its fix -- but the widening did not survive to merge. `final_audit` cycle 1 raised 3
MUST_FIX against that commit, and dev's response (`6194bac`, "manifest and Rollback section restored to
origin/main text") reverted the entire plan-document edit, including the sanctioned manifest line, right
back out.

**Root cause, confirmed by pr-9's contrast (same plan, `IBAN` detector).** pr-9 widened `files:` by three
entries with no prose edit at all -- `plan_contract.py` recorded it as a `reported`-tier "PR 9 rewrote the
plan contract", no HOLD, no `final_audit` objection, and it shipped in the merge commit intact. The only
difference between the two units is what dev touched in the SAME commit as the widening: pr-8's own commit
body reads "이 unit 의 manifest files 에 ... 추가" AND, on the very next line, "이 unit 의 Rollback 서술을 ...
정정" -- dev edited the plan unit's own Rollback prose alongside the manifest line. That prose edit is what
`final_audit` correctly flagged (a target-repo convention treats a merged unit's descriptive prose as
settled, unlike its own `files:` line, which `plan_contract.py` already tracks as `REPORTED`, never
`BLOCKING`); the bug is that dev's own revert, in response, did not separate the two -- `restored to
origin/main text` reverted the plan document wholesale, the sanctioned manifest addition along with the
unsanctioned prose edit. An earlier version of this entry proposed teaching `final_audit.md` to recognize
a manifest-only widening as sanctioned; pr-9 already disproves the need for that -- the audit never
objected to a manifest-only widening in the first place, so nothing there needed fixing, and that change
was reverted before being committed.

**Fix.** `role_prompt.fix_task()`'s widening sentence (§3.180) gained one more clause: the sanction covers
the `files:` entry itself, and dev must not touch this unit's Rollback, Design, or other prose in the same
commit, even though the sentence's own wording ("add it to this unit's own `files:` entry ... as part of
the same commit") did not previously say the sanction stopped there.

**Verification.** `tests/agent/test_role_prompt.py` adds
`test_fix_prompt_scopes_the_widening_to_the_files_entry_only`. Full suite green (3970).

## 3.183 A replace-in-place reword still deletes a line -- settle it after two matching declines

§3.181's `diff_removes_content()` fix cleared 1 of 62-dev's 19 stuck findings (`docs/glossary.md`, a pure
addition) on plan 62 PR 8, but the other 18 (`docs/deployment.md`, `docs/observability/audit.md`,
`README.md`, ...) kept reproducing stop-the-world at cycles 17-20. Their own diffs (`docs/config/axes.md`
`+11 -9`, `docs/deployment.md` `+20 -13`) are replace-in-place rewords -- an old config-key name deleted,
a new one added on the same line -- which genuinely contain a deleted line, so `diff_removes_content()`
correctly reads them as move-risk. But the external reference these docs draw (a bare mention of the doc's
own path, per `doc_move_check.py`'s own "path-string level only" design) never depended on the exact
wording either, so this is still a false positive `diff_removes_content()` cannot distinguish from a real
move without parsing the doc's own heading/anchor structure -- a scope `check_unit()`'s own docstring
explicitly declines ("no attempt is made to identify WHICH section a unit removes").

Rather than chase detection precision further, the fix moves to the loop that re-raises the finding.
`_add_doc_move_findings()`'s own docstring already names the actual defect this closes: the finding is
RE-COMPUTED from the live diff every cycle, independent of reviewer judgment, so `cycle_gate.py`'s
`recheck_settled` (§3.180/§3.181) can never clear it -- there is no reviewer verdict in the loop to
reconfirm. `_add_doc_move_findings()` now tracks its own settling state per doc: once dev has
INDEPENDENTLY declined the identical diff (`doc_move_check.diff_fingerprint()`) with the SAME reason on
two SEPARATE dispatches, the finding stops re-raising as MUST_FIX and reports ADVISORY from then on. "Two
separate dispatches," not "observed twice," is the operative bound -- a `recheck_settled` reconfirmation
re-runs this function against the exact same stale `review_settled_account` object with no new dev
dispatch in between, and `id(review_settled_account)` (`_doc_move_account_seen`) is what tells that case
apart from a genuinely new dispatch that happens to repeat the same reason. Any later edit that changes
the doc's own diff resets the tracked state for that doc -- the exemption covers only the diff state dev
actually explained twice, never a blanket pass for the doc going forward.

This is deliberately more conservative than the single-decline settling §3.180/§3.181 already trust for a
REVIEWER-authored finding (`fix_account.all_settled()`'s one-time reconfirmation): a synthetic,
code-injected finding has no independent reviewer judgment behind it at all, so trusting a single dev
account for it would be pure self-report with nothing else in the loop to catch a wrong one. Two
independent declines, plus keeping the finding visible as ADVISORY rather than dropping it silently, is
the bound settled on by direct operator request after weighing the alternative (parsing doc anchors
precisely) as scope creep against this check's own "path-string level only, deliberately" design.

**Fix.** `doc_move_check.py` gained `diff_fingerprint(workdir, base_branch, doc_path) -> str` (the raw
diff text `diff_removes_content()` already computes, refactored into a shared `_diff_text()` helper;
empty string on any git failure, distinct from `diff_removes_content()`'s own fail-open `True` default,
since two unreadable calls should read as "still can't tell," not as a spurious change). `pr_cycle.
_add_doc_move_findings()` gained `_doc_move_pending`/`_doc_move_settled`/`_doc_move_account_seen`
(per-doc state living for the whole review stage) and `_doc_move_decline_reason()`, and now emits
`Disposition.ADVISORY` instead of `Disposition.MUST_FIX` for a doc whose state has settled.

**Verification.** `tests/plan/test_doc_move_check.py` adds `diff_fingerprint()` coverage (stable across
calls, changes on a further edit, empty on an unresolvable base). `tests/test_pr_cycle.py` adds
`test_doc_move_finding_downgrades_after_two_independent_matching_declines` (two genuinely separate dev
dispatches, both declining the same reworded doc with the same reason while a real unrelated MUST_FIX
keeps HEAD moving between them, settle it to ADVISORY and reach PASS) and `test_doc_move_finding_stays_
must_fix_when_declines_disagree` (two dispatches with two DIFFERENT reasons never settle it, and the
stage fails on review-budget exhaustion instead). Full suite green (3975).

## 3.184 §3.183's own streak lived only in memory -- lost on every process restart

62-dev retried PR 8 against §3.183 and hit stop-the-world again at cycle 22, with the ledger's
`pending_confirm` still showing every finding as MUST_FIX -- none downgraded. Diagnosed correctly by
62-dev, from the operational pattern rather than the code: each retry was a genuinely NEW `reasona
run-plan` process (their own interventions -- broad `files:` widening attempts, manual restarts -- had
already forced several), never a resume inside one long-lived run, so `_doc_move_pending`/
`_doc_move_settled` (plain local dicts in `run_pr_cycle()`) reset to empty every time. Two independent
declines across two SEPARATE processes could never accumulate; each process's own first decline was
permanently stuck at "first," never reaching "second."

**Fix.** Both dicts now round-trip through the SAME ledger checkpoint (`ledger.save_progress()`/
`load_progress()`) `budget`, `review_convergence`, and `manifest_fingerprint` already use for exactly this
reason -- `_snapshot()` gained `doc_move_pending`/`doc_move_settled` keys (JSON-safe: the pending value's
tuple serializes as a two-element list, restored back to a tuple on load), and their initial values are
now `resumed.get(...)` reads instead of bare `{}`. `_doc_move_account_seen` (the `id()`-based guard against
double-counting a `recheck_settled` reconfirmation) stays in-memory-only and unpersisted on purpose: it
exists to catch a stale account reused WITHIN one process, and a resumed process's very first
`_add_doc_move_findings()` call always sees a genuinely fresh, not-yet-dispatched `review_settled_account`
regardless of the restart, so there is no equivalent stale-account risk left for it to guard against
across one.

That fresh-account fact needed its own new guard, though: without one, this run's very first cycle
--`review_settled_account` still empty, no dispatch of its own has happened yet -- read as "a dispatch
happened and named nothing for this doc" and wiped the JUST-RESTORED `_doc_move_pending` entry before this
run's own first decline could ever reach it. `_doc_move_initial_account_id` (captured immediately after
`review_settled_account`'s own declaration) marks that pristine, pre-dispatch object so `_add_doc_move_
findings()` skips the observe-and-reset step entirely while it is still current, leaving a restored
pending/settled state untouched until a genuine dispatch of this run's own actually happens.

**Verification.** `tests/test_pr_cycle.py` adds `test_doc_move_decline_streak_survives_a_process_restart`:
seeds the ledger with one decline from a "prior process" (written directly, not produced by an earlier
`run_pr_cycle()` call, since the fact under test is what THIS run does with it), then runs a fresh
`run_pr_cycle()` that declines the same diff with the same reason exactly once and reaches PASS on that
one dispatch alone -- proving the streak actually resumed rather than restarted. Full suite green (3976).

## 3.185 §3.184's own account-seen guard used `id()` on an object CPython recycles

62-dev retried PR 8 against §3.184 (ledger persistence) and still hit stop-the-world at cycle 24 --
progress this time: `doc_move_pending` correctly survived every restart, but `doc_move_settled` stayed
empty even though 62-dev's own pasted raw dev output showed the identical reason string across FOUR
separate dispatches (c17, c18, c20, c22). A same-reason mismatch theory (LLM prose rarely repeats itself
verbatim) was the first suspect and was ruled out directly against 62-dev's own data before looking
further: the four reason strings were byte-identical.

**Root cause.** `_doc_move_account_seen[doc]` was keyed on `id(review_settled_account)` to tell a
`recheck_settled` reconfirmation (re-running `_add_doc_move_findings()` against the SAME stale account, no
new dispatch) apart from a genuinely new dispatch. `review_settled_account` is reassigned to a fresh,
small, short-lived list every real dispatch (`fix_account.account_lines(...)`), and the previous list
becomes unreferenced garbage the moment it is replaced -- CPython's allocator is free to hand the very
next similarly-sized object the SAME memory address a just-freed one held. A later, genuinely NEW
dispatch's account can therefore collide with an EARLIER cycle's `id()`, reading as "already observed" and
silently skipping the very comparison that would have settled it -- exactly the shape that explains four
consecutive identical declines never reaching `doc_move_settled`, and that a string-mismatch theory could
not.

**Fix.** Replaced `id(review_settled_account)` with `review_settled_account_seq`, a plain `int` incremented
by exactly 1 at the one call site `review_settled_account` itself is reassigned -- deterministic, immune to
address reuse, and (unlike `id()`) meaningful across a process restart's fresh `0` starting value, which is
what the existing "no dispatch yet this run" check (`_doc_move_initial_account_id`, now `account_seq > 0`)
already needed anyway.

**Verification.** No new test: the existing `test_doc_move_finding_downgrades_after_two_independent_
matching_declines` already exercises the exact contract this fixes (two genuinely separate dispatches
settling a decline), and an `id()`-reuse defect is a CPython allocator timing detail a unit test cannot
reliably force either way -- the counter is a strictly more correct mechanism for the same already-tested
behavior, not new behavior needing its own case. Full suite green (3976).

## 3.186 dev's own files: widening sanction never reached the roles that judge it

Three project-d reports (plan 01, pr-8/pr-11/pr-13, 2026-09-22/23) converged on the same gap. §3.180's
`fix_task()` sentence tells DEV that widening this unit's own `files:` manifest line is a sanctioned, non-
blocking scope correction -- but nothing tells the REVIEW side the same thing, and every review-shaped role
independently judges the diff against project convention (`review.md`'s own item (1), `final_audit.md`'s
"complete diff" sweep). pr-8: `final_audit` flagged the widening (alongside a genuine prose violation) and
dev's revert took both out together (§3.182 already fixed dev's OWN over-reach there, but not this). pr-11:
`review` AND `reviewer_2`, independently, both cited the SAME target-repo convention ("merged plan is
archive, plan edits are trunk-only") against the identical manifest line dev had just correctly widened,
and dev reverted its own valid fix in direct response. pr-13 is the sharpest case: `final_audit` itself
alternated between citing that convention (revert) and citing plan_contract's own "supported rescoping
procedure" (widen) across four straight cycles, each with a freshly-worded `contract` text and a new
`key` -- the recurrence/escalation guard tracks findings by key, so four genuinely different-looking
findings at the same location evaded it entirely, and the unit only settled by landing on "reverted" when
its final cycle happened to end there. A different final cycle would have shipped the widened state
instead -- purely a coin flip either way, not a resolved contradiction.

**Fix.** The same exception `fix_task()`'s dev-side sentence states now appears on every role that judges
the diff against project convention: `review.md`'s item-1 compliance paragraph, `recheck.md`'s CONFIRM
step (a re-confirmed finding must not read the fix's own manifest addition as a new violation), and
`final_audit.md`'s "second, independent pass" paragraph (reinstated from §3.182's own reverted attempt --
that revert was correct given pr-9's silence as the ONLY evidence available at the time, but pr-8/11/13
together now show `final_audit` genuinely does flag a manifest-only widening when the diff happens to
include one; pr-9/10's clean passes were the reviewer simply not reaching that line that cycle, not
evidence the check already knew to permit it). All four sentences name the concrete remedy project-d's
own pr-13 report asked for explicitly ("what is the supported rescoping procedure"): add the file to this
unit's own `files:` entry in the same commit -- never revert, never flag as a policy violation. `bugbot.md`
and `compliance.md` are unchanged: bugbot never judges project convention, and compliance's own poc-scope
paragraph already states this exact remedy (`agent/plan-rules.md §3`'s own text, quoted verbatim in an
earlier entry).

The second pr-13 observation (differently-worded MUST_FIX text at the same location evading key-based
convergence tracking) is a genuine, separate gap in `RecurrenceTracker`'s own design, deliberately NOT
addressed here -- it would touch the recurrence/escalation machinery broadly, not just this one contract
question, and deserves its own review rather than riding in on this fix.

**Verification.** `tests/test_prompt_profile.py` adds
`test_review_side_prompts_do_not_treat_files_widening_as_a_contract_violation`, parametrized over
`review`/`recheck`/`final_audit` × both profiles (6 cases). Full suite green (3982).

## 3.187 A settled doc-move finding read like an ordinary ADVISORY, and its own MUST_FIX was empty

62-dev's follow-up, after plan 62 PR 8 fully shipped: once §3.183's two-declines settling downgrades a
doc-move finding to ADVISORY, nothing distinguishes it from a routine completeness/scope note in whatever
surface reads it later -- exactly the one case that should stand out (dev's own account settled it, not a
reviewer's judgment) reads as the least remarkable item on the list. Investigating this surfaced a second,
more consequential defect in the same finding: `role_prompt._render_findings()` renders `Finding.note`,
never `Finding.raw`, and `_add_doc_move_findings()` has only ever set `raw=h`, `note` left `None` --
meaning every doc-move MUST_FIX has always reached dev as a bare `- [MEDIUM] docs/deployment.md`, no
contract, scenario, fix, or explanation at all. Several real dev declines across the project-d/62-dev
reports read exactly like a model reacting to that empty shape (`docs/glossary.md -- empty finding (no
contract/scenario/fix); nothing actionable without inventing an issue`) -- `check_unit()`'s own message,
the one real explanation of what is wrong, was computed and then never handed to dev.

**Fix.** `_add_doc_move_findings()` now sets `note=h` (keeping `raw=h` too, since nothing reads `raw` for
rendering but other code may still parse it) so dev actually sees the check_unit message. A settled finding's
`note` additionally gets an explicit flag appended: "dev independently declined this identical diff with
the same reason on two separate dispatches; verify manually, since this was never a reviewer's own
judgment call to reconfirm" -- visible wherever the finding is surfaced again (a later fix prompt's
ADVISORY section, `role_prompt.build_fix_prompt()`'s own `advisory=` parameter).

**Verification.** `tests/test_pr_cycle.py` adds `test_a_doc_move_finding_carries_its_message_into_the_
fix_prompt` (a raised MUST_FIX's message reaches the actual fix prompt dev receives) and
`test_a_settled_doc_move_finding_is_flagged_for_manual_review_when_surfaced` (the flag appears only once
settled, in a THIRD dev dispatch's prompt, riding along beside a still-open unrelated MUST_FIX -- absent
from the first two dispatches' prompts). Full suite green.

## 3.188 A `gh` PATH failure blocked silently, and 20 more minutes of silence followed it

Two project-d reports, same underlying cause. `mise` upgraded `gh` mid-run and deleted the old install
directory the run's own inherited `PATH` still pointed at.

**Symptom 1 -- the BLOCKED reason gave no recovery hint.** `final_phase.gh_available()` correctly blocked
pr-18 and cascaded 9 dependents to `skipped` (working as designed -- `_blocking_dependency()` reads any
non-`shipped` status the same way, and the ledger-based resume this cascade exists to protect DID work:
re-running the same command after fixing `PATH` resumed exactly at pr-18, pr-1..17 stayed shipped). But the
reason string alone (`"gh CLI is not on PATH"`) told the operator nothing about that resume path -- they
had to already know this pipeline's own recovery behavior to use it. Per the operator's own instruction, a
run-plan-startup preflight was NOT added (external tools like `gh` vary per project, and a fixed preflight
list is itself a maintenance burden with limited value); the reason string alone was extended instead.

**Symptom 2 -- the SAME cause looked like a hang, not a block.** After the plan's own summary and `plan
report` printed, the process appeared to sit for minutes with no output, CPU idle, holding the plan's own
run lock (rejecting a concurrent resume attempt as "already running") -- indistinguishable from a genuine
stall from the outside, since `ps` showed a live, non-zombie process. Root-caused directly by project-d
in the code before I could: `cli.py`'s teardown calls `merge_ci.build()`, whose `verdict()` polls `gh run
list` for up to `gh_review_max_wait_s` (1200s in the real incident) waiting for the LAST merge's post-merge
CI to conclude. `_shell.run()`'s own `FileNotFoundError` handling already returns a distinguishable
`(127, "", "gh: not found on PATH")` for a genuinely missing binary, but `_rows()` folded that into the
exact same `None` -> `UNKNOWN` bucket as "gh ran but had no answer yet" (a transient case the wait loop
exists to ride out), so the loop kept polling a fact that cannot change within the process's own lifetime
(the inherited `PATH` is fixed) for the entire window before returning the identical `UNKNOWN` it could
have returned on the very first attempt.

**Fix.** `merge_ci._rows()` now returns `(rows_or_None, gh_missing)`, `gh_missing` set by a new
`_gh_missing(code, err)` matching `_shell.run()`'s own exact missing-binary shape; `verdict()`'s wait loop
exits immediately when `gh_missing` is true, spending none of `wait_s`. `final_phase.gh_available()`'s two
reason strings ("gh CLI is not on PATH" / "gh is not authenticated (...)") both gained a shared suffix
naming the recovery: "fix this and re-run the same command; the ledger resumes from here". A separate
pre-wait console notice (so an operator watching live output sees the wait starting, not just its
eventual result) was considered and deliberately deferred -- `merge_ci.build()`'s own contract is "compute
the whole report, return it once," and printing something BEFORE that return needs its own print call
inside this module rather than the caller's existing `print(merge_ci.build(...))`, a real interface change
outside this fix's actual scope (the reported hang, not general UX polish).

**Verification.** `tests/test_merge_ci.py` adds `test_gh_missing_from_path_ends_the_wait_immediately`
(1200s `wait_s`, one `run_fn` call, zero seconds slept) and `tests/test_final_phase.py` adds
`test_gh_unavailable_reason_tells_the_operator_the_run_resumes`. Full suite green (3986).

## 3.189 The final audit re-judges every doc-move finding dev alone settled

§3.187's "verify manually" tag answered 62-dev's question -- a settled doc-move finding no longer reads
like an ordinary ADVISORY -- but not the real risk behind it. A tag in a long final report is one a person
skims past, and §3.183's settling still rests on dev's own account alone: the finding is synthesized from
the diff, no reviewer ever judged it, and two matching declines are two statements by the same party. The
operator's call: have an agent make that judgment instead of hoping a person does.

**Where.** `final_audit`, not the review loop. The audit runs once per unit (per round) against the final
diff, after the review stage's settling has already happened, and its cycle 1 is a full whole-PR pass
whose findings then flow through every existing fix path. The review loop would re-check on every cycle
and re-open the very oscillation the settling exists to end.

**What the audit gets.** A trailer on cycle 1 only (`final_phase._settled_doc_move_trailer()`), per
settled doc: the doc path, dev's recorded reason, the number of referencing files, and the referencing
lines themselves (`doc_move_check.reference_lines()`, capped at 10 per doc -- `docs/glossary.md` had 115
referencing files in the measured case). The instruction: check each quoted reference still points at
content the edited doc still has; if one does not, report a MUST_FIX at the REFERENCING file's path. That
turns a broken reference into an ordinary reviewer finding -- dev fixes it (widening `files:` as
§3.180/§3.186 sanction), the follow-up confirms it -- with no new gate machinery. Cycle 2+ does not carry
the trailer: follow-ups confirm the previous cycle's own MUST_FIX and must not hunt again.

**How it gets there.** `pr_cycle._add_doc_move_findings()` records, at the moment a doc settles, dev's
reason and `doc_move_check.referencers()` (renamed from `_referencers()`, now read from two modules) into
`_doc_move_settled_detail`, checkpointed under `pr_cycle.DOC_MOVE_SETTLED_DETAIL_KEY` with the rest of the
review state (§3.184) and pruned whenever a doc stops being settled, so the audit is never asked about a
diff state that no longer exists. `run_final_audit()` reads it back once per call. No extra skip guard
was needed: `should_run_final_audit()` always fires here (settling needs at least two fix dispatches), and
the "already clean at this head" skip only follows an audit that already carried the trailer.

**Verification.** `tests/plan/test_doc_move_check.py`: `reference_lines()` quotes path:line:text, skips a
longer path containing the doc's, stops at the limit. `tests/test_pr_cycle.py`: the two-declines case now
checks the ledger detail (reason + referencers); the disagreeing-declines case checks none is recorded.
`tests/test_final_phase.py`: trailer rendering, empty detail renders nothing, cycle-1-only placement, and
`run_final_audit()` reading the detail from the ledger into the actual audit prompt. Full suite green (3992).

## 3.190 Pushed commits are never rewritten, and a push failure names its cause

project-d pr-20 (2026-09-23) blocked at the pre-merge push as "refusing to merge a stale remote",
and the reason showed only `Warning: Permanently added 'github.com' ... known hosts`. Two defects
behind one line.

**The rewrite.** gh-pr pushed fix commit `6d4595d` when it opened the PR. `final_audit` then reported
that commit's message body as a LOW finding ("rewrite the commit in Korean"), and the fix dev ran
`git commit --amend -m`. The pre-merge push is a plain push by design (§ `run_final_stage()`), so the
rewritten history was refused. The batching invariant held -- no final-phase fix was pushed early.
Two prompt rules close it:

- `final_audit.md` (both profiles): individual commit messages are out of scope -- the PR is
  squash-merged with a message reasona builds, so none reaches the base branch.
- `role_preamble` `LOCAL COMMITS ONLY`: never rewrite a commit not made in this turn (`--amend`,
  rebase, reset); a finding asking to reword an existing commit's message is declined. reasona's own
  amends (`ci_gate.fold_uncommitted()`, the formatter) already touch only the dispatch's own commit.

A `--force-with-lease` pre-merge push was considered and not adopted: it fixes every rewrite
mechanically but makes an automatic remote-history overwrite the normal path.

**The message.** The reason's first line was the ssh warning a fresh `known_hosts` prints. (This
entry first said the 200-character cap cut `! [rejected] ... (non-fast-forward)`; it did not, see
§3.200.) `_shell.brief()` drops that warning and git's `hint:`
lines before capping. Applied to the network git call sites (fetch, ls-remote, push) in
`final_phase.py`, `gh_review.py`, `ship_plan.py`; `gh` and local git sites keep the plain cap, since
neither prints that noise.

**Verification.** `tests/test_shell.py`: the measured rejection survives `brief()`, a plain error is
unchanged, the cap holds. `tests/test_role_preamble.py`, `tests/test_prompt_profile.py`: the two
prompt rules. Full suite green (3998).

## 3.191 A finding dev never saw is dispatched before a no-op fail; doc-move settles on the diff alone

62-dev, project-e plan 62 PR 8, 2026-09-23: FAIL at review cycle 34, three causes stacked.

**No-op fail on unseen findings.** A restart forced a FULL re-review, which raised two MUST_FIX on the
tree cycle 33's fix left unmoved. `cycle_gate.evaluate()` failed at once as "another dispatch would repeat
the same no-op" -- false for findings that dispatch never received. New `unseen_findings`: inside the
unchanged branch, after discard/uncommitted and before `recheck_settled`, one `spawn_fix` is granted
when the verdict holds a MUST_FIX whose `Finding.key()` is not in the last dispatch (`pending_confirm`,
already checkpointed). `unseen_retry_used` bounds it once per stage, like the other unchanged-tree
retries, so a reviewer rewording one finding every cycle still ends on the plain no-op fail. Review loop
only; the scan loop has no dispatched-findings record of its own and was not changed.

**Doc-move settling no longer needs a byte-identical reason.** §3.183 settled a doc on two separate
declines of the same diff fingerprint with the SAME reason. c32 and c33 gave the same substance in
different words, so the four docs never settled. The reason match is dropped; the fingerprint match and
the two-separate-dispatches rule stay, and `final_audit` re-judges every settled doc against its
referencing lines (§3.189), which is the check the reason match stood in for. The recorded reason is
the settling decline's.

**Manifest judged by commit, not net diff.** One commit removed two authoring-time `files:` entries, a
reviewer asked for them back, a later commit restored them, and the cycle-34 reviewer read that commit
alone as declaring files PR 8 never edits. Against the base the two lines never changed. review,
recheck and final_audit (both profiles) now judge a `files:` entry by the net diff against the base.

**Verification.** `tests/test_cycle_gate.py`: unseen finding earns one `spawn_fix`, not twice, and no
unseen finding still fails. `tests/test_pr_cycle.py`: a new finding on an unmoved tree is dispatched and
the unit passes; reworded declines settle; a diff change between declines keeps MUST_FIX.
`tests/test_prompt_profile.py`: the net-diff rule in all six prompts. Full suite green (4009).

## 3.192 Every reviewer-side prompt leaves commit messages alone

§3.190 put "commit messages are out of scope" in `final_audit.md` only. project-d pr-23 (2026-09-23):
the review stage raised three MUST_FIX against local commits' subjects and bodies, read by the reviewer
from `CONTRIBUTING.md` §6 on its own; dev declined them under §3.190's no-rewrite rule, and the unit
failed as a no-op at cycle 3. The same asymmetry §3.186 fixed for `files:` widening: a rule on dev's
side with nothing on the reviewer's.

The paragraph now sits in review, recheck, compliance, bugbot and final_audit (both profiles), and
says why a contributor guide's commit rules do not apply: the squash message is reasona's own, and
dev never rewrites an existing commit, so the finding can only be declined. Scoping dev's rule to
"already pushed" instead was rejected: dev cannot tell which commits are pushed, and a reworded
commit message still never reaches the base branch.

**Verification.** `tests/test_prompt_profile.py`: all five reviewer roles in both profiles. Full suite
green (4017).

## 3.193 A gh-review fix may widen its own manifest; final_audit judges the widening

62-dev, project-e plan 62 PR 13 (2026-09-24): PR 13's extended test exposed a race in `crates/target-audit/src/
sink.rs`, a file the unit never declared. Every gh-review CI fix made the same correct change there,
and `gh_review.FixScope` discarded it twice, since its `declared` side is the run's startup snapshot
of the plan. The review stage already lets dev widen `files:` (§3.180) because it re-reads the
worktree's plan every cycle; gh-review read neither the live manifest nor told dev it could widen.

The scope guard exists for target-repo plan 57 -- a `labeler` fix rewrote the workflow file
and reached the PR as the unit's own work. Trusting dev alone brings that back; blocking outright
leaves a plan that missed one file stuck. The operator's call: allow the widening, and have a
reviewer judge it.

- **Allow.** `FixScope.live` (from `final_phase._live_manifest()`, wrapping `pr_cycle.
  _current_unit_manifest()`) re-reads this unit's `files:` from the worktree after each fix, plus the
  plan document path where the widening is written. `FixScope.split()` returns what stays out of scope
  and what is in only because the fix declared it. A file the fix touched but did not declare is still
  discarded. `_current_unit_manifest()`'s own guard already refuses a declared file the unit's diff
  never touched. The fix prompt carries `_WIDEN_NOTICE` when `live` is set.
- **Record.** A pushed widening lands in the unit ledger (`ledger.record_widened_files()`, its own
  top-level key, cleared by `--restart` with the rest of the unit ledger): path, fix commit, cycle.
- **Judge.** gh-review runs before the final phase's `final_audit`. Its cycle 1 gets
  `_widened_files_trailer()` beside the settled doc-move trailer (the shared parameter is now
  `cycle1_checks`): for each file, is the change needed for that fix, and within the unit's purpose?
  Either failing is a MUST_FIX at that path to revert the change and its `files:` entry, carried by
  the ordinary fix/confirm path. The plan 57 shape fails the first question and never reaches main.

A widening fix is already on the PR branch when the audit judges it -- gh-review pushes each fix -- so
a revert shows up as a follow-up commit on the PR, never on main.

**Verification.** `tests/test_gh_review.py`: a declared widening is pushed and recorded; an undeclared
file beside it is still discarded; the notice appears only when `live` is set.
`tests/test_final_phase.py`: trailer rendering and empty case, `run_final_audit()` reading the ledger
into the prompt, `_live_manifest()` reading the worktree plan. Full suite green (4025).

## 3.194 The audit reverts a widened file only when the fix does not need it

§3.193's trailer asked two questions per widened file -- does the fix need the change, and does it
belong to the unit's purpose -- and asked for a revert when either failed. 62-dev, project-e plan 62 PR 13
(2026-09-24): the gh-review fix for a race in `crates/target-audit/src/sink.rs` passed the first and
failed the second, since the race came from PR 8 (`8f045ded`), not PR 13. The audit had it reverted;
the flaky test then passed PR 13's own CI and failed on main right after the merge. Reverting a
needed fix returns a real defect to the base branch.

The revert now keys on the first question alone. A change the fix does not need (the plan 57 shape:
an unrelated rewrite riding along) is a MUST_FIX to revert. A needed change outside the unit's
purpose -- a defect the PR's own tests exposed in existing code -- is kept and reported ADVISORY as
an out-of-unit defect fix, so the final report still names the scope departure. The gh-review
`_WIDEN_NOTICE` says the same.

**Verification.** `tests/test_final_phase.py`: the trailer keeps a needed out-of-unit fix as
ADVISORY. Full suite green (4026).

## 3.195 Guarding the relaxations: weakened checks, every suspect reference, a closing review list

Most changes since §3.180 relaxed a rule to unblock a real run: `files:` widening sanctioned for review
(§3.186) and for gh-review fixes (§3.193/§3.194), doc-move findings settled by dev's own declines
(§3.183/§3.191), commit messages out of review (§3.192). The operator's concern: each relaxation is a
place dev's wrong work could now pass. Three guards, one per gap.

**A. A fix that weakens the check is no fix.** §3.194 reverts a widened file only when the fix does not
need it -- and "make the check pass" is met by weakening the check. `_widened_files_trailer()`,
compliance and bugbot (both profiles) name the shapes -- an assertion deleted or loosened, a test
`#[ignore]`d or skipped, a threshold relaxed, a CI job dropped or softened -- as a MUST_FIX; gh-review's
`_WIDEN_NOTICE` tells dev the same up front.

**B. Every reference that can break, uncapped.** §3.189 quoted a settled doc's first 10 referencing
lines; glossary had 115 referencing files. Lifting the cap alone would hand the audit hundreds of
lines to skim. `doc_move_check.suspect_references()` (replacing `reference_lines()`) checks every
referencing line mechanically: a path-only reference cannot dangle while the doc exists, so only a line
pointing INTO the doc is suspect -- a `#anchor` no current heading slug produces, a `§N` no current
heading carries, or a heading or backticked name the doc's own diff deleted and the doc no longer has.
All suspects go to the audit, no cap; the trailer states the total and suspect counts per doc.

**C. A closing list of agent-only judgments.** `plan_report.human_review()`, appended to the plan report
at the end of `run-plan`: per unit, each gh-review widening, each settled doc-move with dev's reason, and
each `files:` rewrite from the contract listing. Settled doc-move detail moved out of `progress` into its
own ledger key (`ledger.save_settled_doc_moves()`), since `clear_progress()` drops a shipped unit's
checkpoint before the report runs; `pr_cycle.DOC_MOVE_SETTLED_DETAIL_KEY` is gone with it. It is restored
only on a resume, so a fresh start never inherits a previous attempt's detail.

Rejected: re-allowing commit-message findings before the first push (reword is safe there) -- low value,
since main only keeps the reasona-built squash message.

**Verification.** `tests/test_prompt_profile.py`: compliance/bugbot reject a weakened check.
`tests/test_final_phase.py`: the widened trailer names weakening; the settled trailer runs on
`suspect_references()`. `tests/plan/test_doc_move_check.py`: anchor/section/removed-name suspects, no
cap at 40, a longer path skipped. `tests/test_plan_report.py`: `human_review()` lists all three kinds
and says "nothing" when empty. Full suite green (4034).

## 3.196 make-plan keeps every operator decision; dev may only mark one moot

62-1-dev, project-e plan 62-1 (2026-09-24), twice. First: consolidation split PR 3 into PR 4/5 and the run's
copy lost the operator's `decided: (ii)` for `[key: citation-scope]`. dev noticed and wrote it back;
`open_decisions.strip_self_decided()`, which judges only against the copy as it stood before the
dispatch -- already without the decision -- reverted that as dev deciding, two cycles running, and
the run BLOCKED. Second, on the next run: `[key: plan34-alert-routes]`'s `decided: (i)` vanished from
the delivered plan without any log line. The guard only ever stopped dev ADDING a decision; nothing
stopped one being taken away, and `_finish_converged()` copied the revision over the operator's file
whole.
(The second case's cause as first stated -- the copy-back overwriting the operator's file -- was
wrong; §3.201 has the measured one. (b) and (c) still stand for the first case.)

- **(a) Writing back the operator's choice is not deciding.** `strip_self_decided(..., operator=)`
  lets a `decided:` stand when the operator's own plan records the same choice for that key (the
  first token of the value, `(ii)`, not its justification).
- **(b) An operator decision cannot be taken away.** `restore_operator_decisions(operator, text)` puts
  back every `decided:` the operator's plan records that `text` dropped or changed, and a whole entry
  that was removed. `_revert_self_decided()` applies it after every consolidation and dev fix (the
  format gate's fixes are dev fixes), reading the operator's file BEFORE the dispatch, and reports what
  it restored. `_finish_converged()` applies it once more against the operator's CURRENT file before
  writing, so a decision the operator made while the run went survives delivery; the copy is now a
  read-restore-write rather than `shutil.copy()`.
- **(c) A decision dev thinks no longer applies is marked, not removed.** dev adds `moot: <why>` to the
  entry (and, when PRs were split or renumbered, retargets the entry's prose instead). `moot:` is not
  a decision, so neither guard touches it. `plan/report.py` lists every moot entry for the operator,
  who decides whether it goes; review and final_review are told not to ask for a moot entry's decision
  to be removed, restored or changed. consolidate.md and dev_fix.md carry the rule.

**Verification.** `tests/test_open_decisions.py`: an operator-matching write-back stands, a different
choice is stripped, a dropped/changed/removed decision is restored, an intact one is left, `moot:`
parsed. `tests/plan/test_orchestrate.py`: `dev_fix()` restores a dropped decision and keeps a written-back
one; `_finish_converged()` keeps a mid-run operator decision (the delivery-failure test now fails the
write, not the copy). `tests/plan/test_report.py`: moot entries listed. `tests/plan/test_roles.py`: the
four prompts. Full suite green (4049).

## 3.197 The run-plan doc-move finding names dangling lines, never a path mention

62-1-dev, project-e plan 62-1 PR 2 (2026-09-24). Both reviewers passed at review cycles 5 and 6. The
unit still failed at cycle 6 on the synthetic doc-move MUST_FIX (§3.168): `docs/observability/alert.md`'s
diff deleted lines, and nine undeclared files named its path. None pointed at a section the diff
removed. The PR only added sections, and every cited title existed. Three of the nine were merged plans
under `docs/plans/`, which the target repository forbids editing. `suspect_references()` (§3.195) run
on that tree finds 0 of 44 referencing lines. dev's decline could not settle it. The diff moved
between declines, and once reviewers were clean the gate reconfirmed with them instead of
dispatching dev a second time.

- **Blocking only on a line that can dangle.** `doc_move_check.check_diff()` replaces the run-plan
  hook's `check_unit(only_docs=)` call. It raises the lines `suspect_references()` flags: an anchor no
  heading produces, a `§N` no heading carries, a removed heading or backticked name. The lines are
  quoted in the finding. A path-only mention is not raised, because it cannot dangle while the doc
  exists; whether its meaning went stale is left to the reviewers and final_audit. `check_unit()` stays
  path-level for make-plan's ADVISORY pass, where no diff exists yet. `only_docs=` is removed; its only
  caller was the hook.
- **Plans beside the running plan are never referencers.** `referencers(..., plan_path=)` replaces
  `exclude=` and skips the running plan and every file in its directory (`_is_plan_doc()`). A plan at
  the repository root has no plan directory and excludes only itself. This applies to make-plan's
  check, the run-plan hook, and the settled detail's referencer list.

**Verification.** `tests/plan/test_doc_move_check.py`: `check_diff()` quotes only the dangling line and
is silent on a path-only mention; a sibling plan is skipped while a root plan excludes only itself.
`tests/test_pr_cycle.py`: a path-only reference to an edited doc passes in one cycle; the existing
doc-move tests now reference a removed section (`#boot-config`), and the fix prompt quotes the
dangling line. Full suite green (4054).

## 3.198 Reviewers shown the suspect lines can settle a declined doc move

§3.197's second defect. The two-decline settling (§3.183, §3.191) waits for dev to decline the same diff on
a second dispatch. That dispatch rarely comes: once dev declines and the reviewers are clean, the gate
takes `recheck_settled` and reconfirms with the reviewers instead of dispatching dev. On project-e plan 62-1
PR 2 that reconfirmation ran, and one reviewer explicitly confirmed dev's decline. The driver still
re-added the finding, and the unit failed.

Silence alone is not taken as confirmation, because the reviewers never raised the synthetic finding
and the settled addendum asks only about their own. Instead, `_doc_move_question()` appends to that
one-cycle addendum each open doc dev declined on its current diff, with dev's reason and every suspect
line. It asks reviewers to raise a MUST_FIX at any line that points at content the doc no longer has.
The doc settles when all of these hold:

- the reconfirmation's reviewers all completed (`RoleStatus.COMPLETE`);
- the doc's diff is still the one asked about;
- no reviewer MUST_FIX names the doc or a suspect line's file. A loosely parsed path keeps its
  `:line`, so the comparison strips it.

Settling records the same ledger detail as the two-decline path (`_settle_doc_move()`), so final_audit
re-judges the lines (§3.189, §3.195). Its trailer and the ADVISORY note now name either basis.
`doc_move_check.check_diff()` returns the suspect lines; `diff_message()` renders them and
`suspect_file()` names each one's file.

**Verification.** `tests/test_pr_cycle.py` covers three cases. A reconfirmation that quotes the line
and gets a clean, completed review settles the doc, with dev's reason in the ledger. A reviewer that
raises the line keeps the doc open through the reconfirmation cycle. An INCONCLUSIVE reconfirmation
settles nothing. Each negative test fails with its guard removed. Full suite green (4057).

## 3.199 An account line at a path both dispositions share goes by dev's heading, then by order

project-d, plan 01. The report covers pr-22 final c1 and pr-6 bugbot c1, and 30 cycles with
`reason_missing > 0` in all. `fix_account._classify_lines()` bucketed a line by its path alone, and a
path carrying both a MUST_FIX and an ADVISORY finding always went to MUST_FIX.
- **pr-22:** `PR title` (MUST_FIX) and `PR body` (ADVISORY) both cut to path `PR`. dev's reason-less
  `not fixed: PR body` became a MUST_FIX `reason_missing`, and the ADVISORY item was left
  `unaccounted`.
- **pr-6:** dev put ten reason-less ADVISORY lines under its own `## ADVISORY` heading for a file
  that also carried a MUST_FIX. All ten counted as MUST_FIX.

The console warned about missing reasons that no rule asked for, and `by_disposition` skewed both
ways. The gate-side reader `account_lines()` has the same flaw in the other direction: an ADVISORY
`not fixed: X -- <why>` made a MUST_FIX at X that dev never mentioned read as declined. That earns a
reviewer reconfirmation, never a pass.

- **The heading first.** `parse()` records the `MUST_FIX` / `ADVISORY` heading a line sits under
  (`AccountLine.section`, `_SECTION_RE`: `## MUST_FIX`, `ADVISORY:`, `**MUST_FIX**`).
- **Then the prompt's order.** `fix_task()` asks for the MUST_FIX account first. At a shared path,
  the first N lines are MUST_FIX, where N is the number of MUST_FIX findings there; the rest are
  ADVISORY. A line naming a path only MUST_FIX carries is still MUST_FIX.
- **The gate reads the same split.** `account_lines()` takes the dispatched ADVISORY list and
  returns only MUST_FIX-classified lines. `pr_cycle` and `final_phase` pass it.

Symbol matching was rejected: file-path accounts rarely carry one (pr-6 wrote bare paths). A
disposition marker on every line was also rejected: it is a new format demand on dev, and this very
account is already measured to be followed only in part. Past `cycles.jsonl` rows are left as
recorded. The raw dev outputs they came from are kept, so they can be recomputed for analysis.

**Verification.** `tests/test_fix_account.py` covers five cases:
- the pr-22 shape splits by order;
- the pr-6 shape follows the headings;
- an ADVISORY heading never accounts for a MUST_FIX at the same path;
- `account_lines()` drops an ADVISORY decline;
- a MUST_FIX decline beside an ADVISORY line still reaches the gate.

Full suite green (4062).

## 3.200 A fix that rewrites history is recommitted on top; a failure reason leads with its cause

project-d, following up pr-20 (§3.190), with a correction first. The pr-20 reason recorded in
`cycles.jsonl` did hold `! [rejected] ... (non-fast-forward)` within its 200 characters. The report
read the multi-line reason by its first line, which was the ssh warning. `brief()` stays: dropping the
warning is right. But the defect was the first line, not the cap.

- **The rewrite rule was prompt text only.** Nothing checked that a fix built on where it started, so
  an amend surfaced at the pre-merge push as a blocked unit and needed a manual force-push.
  `ci_gate.restore_history(workdir, pre_fix_head)` checks `merge-base --is-ancestor`.
  - When the check fails, it keeps the rewritten head under `refs/rewritten/<sha>` and does
    `reset --soft pre_fix_head`. It then commits the fix's tree as one new commit carrying the
    rewritten head's message (`commit -C`).
  - The fix's changes survive, and the history below it does not move. A message-only rewrite
    leaves nothing to commit, and the fix reads as having made none.
  - It runs before `fold_uncommitted()`, which would otherwise amend the rewritten commit. Call
    sites: `pr_cycle._gate_fix()` after the fix and after each CI round (review, scan, final audit
    and ship fixes), and `gh_review._dispatch_fix_and_push()` before the push. Each rewrite is
    reported on the console.
  - Discard-and-redispatch was rejected: it costs a dispatch and throws away a fix whose only
    defect was where it put its commit.
- **The first line names the cause.** `brief()` now puts lines naming the cause first (`! [rejected]`,
  `! [remote rejected]`, `error:`, `fatal:`), followed by the rest in their own order. Joining all
  lines with ` | ` was rejected: it would change the shape of every reason at 13 call sites.

**Verification.** `tests/test_ci_gate.py` covers four cases: an amended fix is recommitted with its
tree and message, and the rewritten head is kept; a message-only amend leaves HEAD at the start; a
fix built on its start is untouched; an unknown start is left alone. `tests/test_pr_cycle.py`: a fix
that amends an existing commit ends with that commit as HEAD's parent. `tests/test_gh_review.py`: an
amending gh-review fix still pushes as a fast-forward. `tests/test_shell.py`: the measured rejection's
first line is `! [rejected]`.
Full suite green (4069).

## 3.201 Reviewers know the operator's decisions; the run's copy takes none

62-1-dev, project-e plan 62-1 (2026-09-28), correcting §3.196's second case. The operator wrote
`decided: (i)` for `[key: plan34-alert-routes]` into the run worktree's copy, not their own file. The
final reviewer ran `git diff` in the worktree and saw that line as a change of this fix. The entry's
`escalated:` line still read as pending. The prompt named no operator decision. The reviewer called it
an unexplained decision, dev removed it, and `restore_operator_decisions()` could not put it back: it
restores only from the operator's file, which never had the key. The copy-back played no part.

- **(a) A resume refuses a decision only the run's copy holds.** `setup()` calls
  `_refuse_run_copy_decisions()` on every resume. `open_decisions.unbacked_decisions()` lists keys the
  copy decides with a choice neither the operator's file nor the worktree's `HEAD` records. Any such
  key raises `AbortRun`, naming the key and the operator's file to write it into. Adopting the copy's
  decision was rejected: it would open a second way in for decisions.
- **(b) A decision taken on resume is its own commit.** `_take_operator_decisions()` commits the plan
  file alone as `make-plan: operator decisions [key: ...]` (`_commit_worktree(..., only=)`). Left
  uncommitted, it showed in the next reviewer's `git diff` and then inside dev's commit.
- **(c) Reviewers are told who decided.** review.md and final_review.md carry `$operator_decided`: the
  keys the operator's file decides (`open_decisions.decided_keys()`), read at each dispatch. Their
  `decided:` is not to be removed or changed, and an `escalated:` line beside one records why the entry
  was escalated, not a pending decision.

**Verification.** `tests/test_open_decisions.py`: an unbacked decision listed, a backed one not,
`decided_keys()`. `tests/plan/test_orchestrate.py`: a resume refuses a decision typed into the copy and
accepts one the worktree committed; a taken decision is its own commit and a dev leftover stays
uncommitted; `review_all()` and `final_review()` name the operator's keys. `tests/plan/test_roles.py`: both
prompts render the keys, and `none` without them.
Full suite green (4078).

## 3.202 A doc-move referencer under a declared directory or glob is declared

62-1-dev, project-e plan 62-1 PR 2 (2026-09-28), re-checking §3.197 on the failed tree. PR 2's `files:`
declared `docs/runbook/`, and `doc_move_check.referencers()` still listed two files under it as
undeclared referencers. It matched only a declared path exactly. No removed content was pointed at, so
the result did not change. But a line under the directory that pointed at a removed section would have
raised a MUST_FIX to add an already declared file to `files:`. dev cannot fix that, only decline it.

`referencers()` now judges a file declared with `plan_compile.covers()`, the check final_phase and
gh_review already use: the path itself, a directory above it, or a glob matching it. It takes the
`files:` list rather than a set. `check_diff()`, `check_unit()` and `pr_cycle._settle_doc_move()` pass
it unchanged.

**Verification.** `tests/plan/test_doc_move_check.py`: a file under a declared directory or glob is not
a referencer; a directory or glob that does not reach the file leaves it one. Full suite green (4080).

## 3.203 gh-review hands a sync conflict to dev

64-plan, target-repo (2026-09-29). `run_gh_review()` merges `base` at the top of every
actionable cycle (`_sync_with_origin_main()`). A conflict there aborted the merge and failed the unit,
on the premise that the plan DAG prevents two PRs from overlapping. It does not: the DAG serializes
only units sharing a source file (`orchestrate._shares_source_files()`), and a doc or config two units
edit in parallel conflicts once one merges. The resume, pre-ship and final-round syncs already hand the
same conflict to dev (`final_phase.run_sync_cycle()`); gh-review was the one sync point that failed.

A conflict now goes to `run_sync_cycle()` too (`_resolve_sync_conflict()`), which reports
`CONFLICT_KIND`. Mechanical: the watch goes on, and the fix it was about to dispatch pushes the merge
with it. Substantive: the watch fails with `Failure.NEEDS_REVIEW`, and `run_final_stage()` returns
`needs_review` as it does for the pre-ship sync, so review and scan re-run. A stop honored before the
conflict fix is `Failure.STOPPED`; a spent `sync` budget or a non-conflict failure stays `BLOCKED`.
The three watches `run_final_stage()` runs route through `_watch_failed()`.

Skipping the sync on a conflict and leaving it to the final-round sync was rejected: GitHub runs no
`pull_request` workflow on a conflicting PR, so the watch's next push would wait for CI until its stall
budget ran out.

ship-plan keeps failing (`SyncConflict.FAIL`): it ships a document no person reads the merge of, and a
conflict after preflight is the one its preflight refuses (§3.124).

**Verification.** `tests/test_gh_review.py`: a conflict reaches `run_sync_cycle()` and the fix still
runs; substantive is `NEEDS_REVIEW` with no fix; a spent budget blocks; a stop stops; a clean merge never
calls it; `FAIL` keeps the old abort. `tests/test_final_phase.py`: each `Failure` routes to its status,
the resync watch included. `tests/test_ship_plan.py`: ship-plan passes `FAIL`. Full suite green (4090).

## 3.204 A shared file needs no `depends_on`

64-plan, target-repo (2026-09-29). plan-format.md told authors to serialize any two PRs that
might share a file with an explicit `depends_on`, whatever the file. `orchestrate._shares_source_files()`
already serializes a shared source file without one, and `check_plan.py` stopped advising on shared docs
for the same reason. Authors followed the prose. 64-plan measured plans 55-63: 94 of 167
explicit edges shared only docs or config, 41 of them over `docs/release.md`. The critical paths
summed to 112 steps, and dropping those edges leaves at least 57. Plan 61 has 33 doc-only units and no
shared source, yet at most 2 of them ran at once. Plans 60, 62 and 63 never ran more than one.

plan-format.md, consolidate.md and review.md now say it once: `depends_on` records a real ordering. A
shared source file is serialized by run-plan; a shared doc, config or lockfile runs in parallel and is
reconciled when the later PR merges `main`. consolidate.md no longer asks for an explicit edge over an
unavoidable overlap, and review.md no longer holds `files` to "disjoint or serialized by depends_on".
A conflict at that merge reaches dev at every sync point since §3.203, which this depends on.

**Verification.** Prose only; `tests/plan` green. Full suite green (4090).

## 3.205 An edge over a shared doc alone is an advisory; depends_on has a test

§3.204 changed the prose; a plan authored under the old rule still carries its edges, and run-plan
honors every declared `depends_on`. Only make-plan's consolidate pass removes one, and nothing pointed
it at the edges to remove.

- **(a) Advisory.** `check_plan.check()` flags a direct edge whose two ends share files, none of them
  source: `PR <b> depends_on <a> shares only non-source [...]`. An edge sharing no file is taken as a
  real ordering and a shared source file as run-plan's own serialization, so neither is flagged. The
  shared-source advisory no longer suggests an edge "to make the ordering explicit", only one where a PR
  must land first.
- **(b) consolidate sees the advisories.** They reached dev only through a dev fix, tagged ADVISORY
  after a blocking cycle. consolidate runs before any, once per make-plan, and goal 3 is where an edge is
  dropped. `consolidate()` now passes `_advisory_findings()` into `$advisories_block`.
- **(c) The depends_on test.** plan-format.md states it: B depends_on A iff B, merged to main without A,
  would not build, pass its own Tests, or read true -- judged by content, not by `files`. It lists what
  needs the edge (B uses a type, function, schema or config key A adds or changes; B's Tests or doc need
  A's behavior) and what does not (independent entries in one doc, changelog, config or lockfile; one
  source file edited for unrelated reasons). consolidate.md goal 3 and dev_fix.md's ADVISORY note point
  at it.

Which edges are real remains a judgment the check cannot make: it reads `files`, and a doc that
describes what another PR adds shares only that doc too. The advisory names the candidate; the test
decides.

**Verification.** `tests/plan/test_check_plan.py`: an edge over a shared doc is flagged; one with a
shared source file, one sharing nothing and a transitive path are not. `tests/plan/test_roles.py`:
consolidate renders the advisories, and nothing without them. `tests/plan/test_orchestrate.py`:
consolidate is dispatched with them. Full suite green (4096).

## 3.206 Plan reviewers block on an edge either way

After §3.205 the reviewers read the depends_on test through `$plan_format_block`, but neither prompt said
what to do with an edge that fails it. review.md asked for "REAL deps" with no severity; final_review.md
named a wrong depends_on as "missing a real dep, or a cycle" only. A superfluous edge could pass both.

Both now state it: a missing real dep is BLOCKING, and an edge that fails the depends_on test is
BLOCKING too, naming the edge and the clause it fails. The operator chose BLOCKING over NON_BLOCKING
for the second: a NON_BLOCKING item is closed at dev's discretion, and the edges §3.204 measured were
never dropped by discretion. The cost is a dev-fix cycle per such finding, and a reviewer that misjudges
a real ordering as superfluous now blocks on it.

**Verification.** `tests/plan/test_roles.py`: both prompts state both rules. Full suite green (4098).

## 3.207 Plan reviewers judge every edge, with the advisories in hand

§3.206 makes a failing edge BLOCKING, and each BLOCKING cycle costs a dev fix. A cycle already carries
every reviewer's findings to dev at once; what spreads edges over cycles is a reviewer finding a few per
pass. Neither review prompt asked for all of them, and neither reviewer saw the format gate's
advisories, which consolidate (§3.205) and a dev fix already get.

- review.md item 4 and final_review.md item 2 now ask to judge every `depends_on` edge in the pass and
  list every one that fails, so dev fixes them in one cycle.
- `review_all()` and `final_review()` pass `_advisory_findings()` into `$advisories_block`.
  `roles._advisories_block()` renders it for consolidate and both reviews alike.

**Verification.** `tests/plan/test_roles.py`: both prompts ask for every edge and list the advisories,
and list none without them. `tests/plan/test_orchestrate.py`: `review_all()` and `final_review()`
dispatch with them. Full suite green (4101).

## 3.208 A PR with no edge is no advisory

`check_plan` flagged every PR with no `depends_on` in either direction ("PRs with no depends_on in either
direction"), and dev_fix.md read it as a candidate for "an obviously-missing edge". Under the depends_on
test (§3.205) such a PR is the parallel wave the plan aims for; the advisory was the one standing nudge
toward adding an edge, and a missing real one is already BLOCKING in both reviews (§3.206).

**Deleted:** the orphan advisory in `check_plan.check()`, its mention in the module docstring and in
dev_fix.md's ADVISORY note, and its two tests. `tests/plan/test_check_plan.py` now checks that an
independent PR draws no advisory. Full suite green (4100).

## 3.209 A directory entry in `files` shares the source it covers

`files` accepts a directory (`crates/x/src/`) or a glob, and `plan_compile.covers()` already read them
that way for the undeclared-file report. The three checks that compare two units did not: `orchestrate.
_shares_source_files()` and `check_plan`'s two sharing advisories intersected the lists as strings and
judged source by extension. `crates/x/src/` and `crates/x/src/main.rs` shared nothing, and a directory,
having no extension, read as a doc. 64-plan measured 40 of the 94 edges in project-e plans 55-63 that read as
"shares only non-source" sharing a directory that holds source. Since §3.206 reviewers told dev to drop
them, and with the edge gone the scheduler would run both units at once.

- `plan_compile.overlap()` returns what two lists share: the same entry, or the narrower of two where one
  covers the other. `plan_compile.is_source()` counts a directory or a glob naming no extension as
  source, since the files under it are unknown when the plan is checked.
- `_shares_source_files()` and both `check_plan` advisories use the two. A `docs/` directory entry now
  serializes too; plan-format.md asks for files rather than directories.
- `_SOURCE_EXT` moves to `plan_compile`. **Deleted:** the copies in `check_plan.py` and `plan_report.py`,
  which now imports it.

**Verification.** `tests/test_plan_compile.py`: `overlap()` over a directory, nested directories and a
glob, and nothing over a sibling prefix; `is_source()` both ways. `tests/plan/test_check_plan.py`: an
edge over a source directory draws no "shares only" advisory, one over a doc glob does, and a directory
over a file with no edge shares source. `tests/test_orchestrate.py`: `_shares_source_files()` over a
directory, a glob, a doc glob and a disjoint pair. Full suite green (4121).

## 3.210 make-prd and compile-plan print the advisories

The format gate's advisories reached consolidate and both plan reviews (§3.207), but neither command an
author runs before `make-plan` showed them. `make-prd` ran the gate on each file and kept only its
violations; `compile-plan` did not run it. A shape the author could settle before `make-plan` first
surfaced as a BLOCKING review finding, one dev-fix cycle later (64-plan: plan 58 carried 12 edges over a
shared doc).

- `format_gate.advisories()` is the one list: `check_plan`'s advisories plus `doc_move_check`'s.
  `orchestrate._advisory_findings()` now builds on it.
- `make-prd` prints each delivered file's advisories under its line (`MakePrdResult.advisories`) and
  leaves the file as written. `compile-plan` prints them after `plan valid` or `wrote`, as `ADVISORY:`
  lines on stderr. Neither changes its exit code.

**Verification.** `tests/plan/test_format_gate.py`: an edge over a shared doc yields its advisory, a clean
plan none. `tests/plan/test_make_prd.py`: a delivered file reports its advisory unchanged, a clean one
none. `tests/test_cli.py`: `compile-plan` prints it with and without `-o`, and none for a clean plan.
Full suite green (4128).

## 3.211 The doc-move advisory needs the PR to say it moves or removes content

`doc_move_check.check()` flagged every existing doc a PR declared once any undeclared file named it. A doc
edited in place keeps every pointer to it valid, so most of those advisories had nothing to act on:
project-d plan 04 drew nine, all on in-place edits. With the advisory review now required before
`make-plan` (§3.210), each one is an operator decision.

- `check()` now reads the PR's own section and checks a declared doc only when one list item or paragraph
  names it and says content moves or goes (`_moves_out()`: English and Korean verbs, e.g. "move",
  "delete", "옮긴다", "삭제"). Rollback is skipped; it undoes the PR. Paths are dropped before the verb
  search, so `docs/retired-keys.md` is not a retirement.
- `check_unit()` takes the docs to check apart from the unit's `files`, which still decide what counts
  as declared.
- The diff-time BLOCKING check (`check_diff()`) is unchanged and still covers a move the prose never
  states.

Measured on project-e plans 50-63: 855 advisories fell to 178. Plan 60 PR 6, the incident this check exists
for, is still flagged on `docs/deployment.md`. project-d plan 04 drew none.

**Verification.** `tests/plan/test_doc_move_check.py`: no advisory for an in-place edit, a deletion named
only in Rollback, or a verb inside a path; a Korean move wrapped across lines is flagged. The existing
positive cases now state their move. Full suite green (4132).


## 3.212 An agent child's stderr leaves this process's stderr blocking

`make-prd` wrote its PASS summary and then died on `BlockingIOError: [Errno 35]` printing 148 advisories
(about 58KB) to a stderr piped into `tee`. The PIPE runner (`runner._run_pipe()`) lets the agent inherit
stderr, and a blocking flag belongs to the shared pipe, not to one process. Measured: after `claude -p`
exits, the stderr it inherited is non-blocking; after `codex exec` it is still blocking. A later write
larger than the free pipe buffer then fails with EAGAIN instead of waiting.

- `_run_pipe()` now sets fd 2 back to blocking once the child is done, whatever the outcome. It sets
  blocking outright rather than restoring a saved flag, since a concurrent unit's child may already have
  flipped it when this one looked.

**Verification.** `tests/agent/test_runner.py`: with fd 2 on a pipe, fd 2 is blocking after a child that
sets it non-blocking, and after one that leaves it alone. Full suite green (4134).

## 3.213 A landed fix's declined doc-move findings reach the reviewers before recurrence

project-e plan 63 PR 14 failed at review cycle 2 with both reviewers passing. The only MUST_FIX left were three
driver doc-move findings. Dev's cycle 1 fix had landed nine other findings and declined these three with a
reason. The reviewer reconfirmation that settles a declined doc move (§3.198) sat inside the unmoved-tree
branch of `cycle_gate.evaluate()`, so a landed fix skipped it. The three keys then counted as
`observed_recurrence`, dev and escalation were both `opus`, and the unit failed before any reviewer saw
the suspect lines.

- `evaluate()` takes `doc_moves_declined`: every MUST_FIX left is a driver doc-move finding dev declined
  with a reason on the current diff. It earns the one `recheck_settled` before recurrence is weighed,
  under the same `settled_retry_used` bound.
- `run_pr_cycle()` sets it only after a fix dispatched in this run landed. A reviewer's own MUST_FIX in the
  same cycle keeps it off, so reviewer findings follow the ordinary recurrence rules.

A re-run starts recurrence empty (`ledger.reset_allowances()`), so the failure did not come from resuming:
PR 14 ran cycles 0-2 in one process. It recurs whenever a landed fix declines a doc move.

**Verification.** `tests/test_cycle_gate.py`: the flag earns `recheck_settled`, not after the retry is
spent, and without it recurrence still fails. `tests/test_pr_cycle.py`: a landed fix that declines a
doc move, with dev and escalation on one model, now settles through the reviewers instead of failing.
Full suite green (4138).

## 3.214 An exhausted agent account is waited out

An agent dispatch that hit its account's limit -- out of credits, a usage limit, a rate limit -- was the
same immediate hard blocker as a rejected credential: `run-plan` blocked the unit, `make-plan` aborted the
run, and a person re-ran the command once the limit reset. Time fixes the first and never the second.

- `DispatchClassification.exhausted` separates them. Every `Provider.structured_marker()` answer (claude's
  rejected `rate_limit_event`, codex's `out_of_credits`) and the `out_of_credits`/`usage limit`/`rate
  limit`/`quota` text markers are exhaustion; HTTP 401/403 stay auth.
- `agent.dispatch.run_role()` re-runs an exhausted dispatch after `exhausted_retry_wait_s` (1200), up to
  `exhausted_retries` (15) times -- five hours, the span a subscription's usage limit resets on. Each wait
  is one console line. When the retries run out, the last result stands and callers see the hard blocker
  they always did.
- The wait is `runner.wait_unless_stopped()`, so `reasona stop` ends it at once.
- Both keys live in `run_plan:`, `make_plan:` and `ship_plan:`. `plan.orchestrate.dispatch_role()` now
  passes its `make_plan:` values; the other two callers already passed their limits.
- Warmup dispatches (`agent.warmup`) run outside `run_role()`; §3.215 covers them.

**Verification.** `tests/agent/test_dispatch.py`: an exhausted dispatch is re-run and completes; the
defaults give 15 waits of 1200s; `limits` sets both; a rejected `rate_limit_event` is waited out; an auth
failure and a healthy dispatch never wait; a stop during the wait ends the retries; each wait is reported.
`tests/plan/test_orchestrate.py`: make-plan hands its configured and default values to the dispatch.
Full suite green (4148).

## 3.215 A warmup on an exhausted account is waited out too

A warmup (`agent.warmup.warm()`) mints a session before a role's first dispatch and runs outside
`agent.dispatch.run_role()`, so §3.214 did not reach it: an exhausted codex account at warmup still blocked
the unit (`run-plan`) or aborted the run (`make-plan`). `claude` never dispatches a warmup (its id is
local), so this is codex and the other warmup-dispatching tools.

- `reasona/agent/exhaustion.py` holds the exhaustion markers, `marker()` and the `retry()` loop, shared by
  `run_role()` and `warm()`. It is its own module because `dispatch` imports `warmup`.
- `warm()` re-runs a failed warmup when `exhaustion.marker()` finds exhaustion in its log, with the same
  wait, count, report and stop as a dispatch. Any other warmup failure is still never retried.
- The limits reach every warmup: `dispatch.resolve_session(limits=)` for make-plan's `make_plan:` values,
  and the repo root's `run_plan:` values in `pr_cycle.resolve_unit_session()` and
  `final_phase.run_final_audit()` -- the unit worktree carries no `.reasona/` config.

**Verification.** `tests/agent/test_warmup.py`: an exhausted warmup is re-run and yields its session; it
fails once the retries run out; a warmup failing for another reason is never waited on.
`tests/plan/test_orchestrate.py`, `tests/test_pr_cycle.py`, `tests/test_final_phase.py`: each warmup
path receives its configured limits (all four failed before the plumbing). Full suite green (4155).

## 3.216 A declined doc-move finding never counts as a recurrence

§3.213 covered a cycle whose only MUST_FIX were declined driver doc-move findings. project-e plan 63 PR 15 failed
at review cycle 2 on the mixed case: a reviewer raised one NEW MUST_FIX beside the doc-move findings, and
the `docs/config/schema-plan.md` finding dev had declined in cycle 1 (key `f1f5297…`) counted as
`observed_recurrence`. Dev and escalation were both `opus`, so the unit failed instead of dispatching a fix
for the new finding.

- `run_pr_cycle()` now leaves a doc-move finding dev declined with a reason on the current diff out of
  `recurrence.record_cycle()`. No reviewer judged it, so surviving a fix is not a failed fix; its own
  settling (two declines, or the reviewers' reconfirmation, §3.198) decides it.
- A doc-move finding dev neither fixed nor declined still counts, as does every reviewer finding.
- §3.213's all-declined check reads the same key set.

**Verification.** `tests/test_pr_cycle.py`: a landed fix that declined a doc move, followed by a
reviewer's new MUST_FIX, on one model, now dispatches the fix and passes; before the change it failed with
the plan 63 PR 15 message. Full suite green (4156).

## 3.217 Escalation dispatches the configured `dev_escalation` whole

Two defects kept an escalation from being the one the operator configured. project-e plan 63 runs `dev` and
`dev_escalation` both on `opus`, at different efforts.

- `cycle_gate.evaluate()` compared the two by model name alone (`dev_model == escalation_model`) and, when
  they matched, skipped the escalated dispatch: `observed_recurrence` failed the unit at once, and the other
  triggers ran an ordinary fix while still spending an escalation. Which model escalation uses is the
  operator's choice, even one no stronger than `dev`, so the guard is deleted along with `evaluate()`'s
  `dev_model` parameter and the three callers that passed it. An escalation now always dispatches.
- `pr_cycle._run_dev_fix()` built the escalated model from `dev_escalation`'s model NAME and `dev`'s adapter
  and effort, so `opus`/`low` escalated to `opus`/`low`, and a cross-vendor `dev_escalation` ran on dev's
  tool. It now takes the resolved `dev_escalation` and dispatches it whole (only `role` is set to `dev`), from
  both `pr_cycle` stages and `final_phase`.

Deleted: `evaluate()`'s `dev_model` parameter and same-model branch, and the tests that pinned it
(`tests/test_cycle_gate.py`'s four `escalation_from == escalation_to`/`dev_model` tests and the
same-model `desc_fix_retry` test, `tests/test_escalation_triggers.py`'s convergence-trigger same-model test).

**Verification.** `tests/test_escalation_triggers.py`: with `dev_escalation` on dev's model at `xhigh`,
every escalated fix dispatches as `backend-escalated` at `xhigh` (before: `high`, dev's effort).
`tests/test_cycle_gate.py`: recurrence and convergence escalate with the configured model. Full suite
green (4153).

## 3.218 `cycles.jsonl` records each dispatch's effort

A dispatch row carried `model` and `adapter` only, so an escalation at a higher effort on the dev model (project-e
plan 63: `opus` both) read the same as the dispatch it escalated; only the raw log's file name told them
apart.

- `cycles_log.record_dispatch()` takes the resolved model (`model: ResolvedModel`) in place of the two
  strings and writes `model`, `adapter` and `effort`. Taking the whole model means no caller can drop the
  effort. All 13 production callers pass the model they already held.
- Rows written before this carry no `effort`; readers treat it as absent.

**Verification.** `tests/test_cycles_log.py`: a row records adapter, model and effort. The test call sites
of `record_dispatch()` pass a `ResolvedModel`. Full suite green (4153).
