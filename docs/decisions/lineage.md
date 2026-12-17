# Lineage — the skills reasona grew out of

Written: 2026-08-16

**Role dispatch — §3.37.** reasona starts every role as a direct CLI process through its own
provider layer, `reasona/agent/`. **§3.37 is the single authority for how a role is
dispatched.** The §3 sections are decision records. A module, file, or flag that one of them
names and that is absent from the tree describes the code at the time of that decision.

**2026-09-10 — the skill names this package grew out of are history, not interface.**
`dev-ralf`, `plan-ralf`, `/gh-plan`, `/gh-pr` and `/gh-review` were Claude Code skills.
They are retired; nothing invokes them and nothing in reasona depends on one. They still
appear throughout this document and in module docstrings, in **provenance** notes
recording where a behaviour was ported from, and those are worth keeping — they are the
measured reasoning behind decisions this codebase still runs on. This table is the single
authority for reading them:

| retired skill | what does it now |
| --- | --- |
| `/plan-ralf` | `reasona refine-plan` |
| `/dev-ralf` | `reasona run-plan` |
| `/gh-plan` | `reasona ship-plan` |
| `/gh-pr` | the PR-creation stage inside `run-plan` / `ship-plan` (`reasona/gh_pr.py`) |
| `/gh-review` | the CI + review watch inside `run-plan` / `ship-plan` (`reasona/gh_review.py`) |

**`gh-pr` and `gh-review` without the slash are NOT retired.** They are live stage names
— the `stage` field in `cycles.jsonl`, and the label on the console lines those stages
print. Only the slash-command form named a skill.

The text a model or an operator reads as describing the CURRENT system was renamed
(issue #28): `plan/reference/plan-format.md`, the `default-plan` prompts and both halves of
their output contract (`=== reasona-plan-dev RESULT ===` and
`=== reasona-plan-review RESULT ===`), `config_file.py` and `open_decisions.py`.
A plan authored under the old rule inherited the name into a project deliverable, which
is the cost this closes. Provenance notes were deliberately left alone: a per-site
disclaimer on 400-plus occurrences would be worse than one table, and a blanket
search-and-replace would have destroyed the history it is worth keeping.

## Mapping from dev-ralf

| Needed capability | dev-ralf's equivalent | reasona |
|---|---|---|
| "must merge only if everything PASSes" | `worker.md` merge rule | `ship_gate.evaluate()` — the review verdict AND the plan's acceptance criteria (§3.7.8) |
| plan → PR DAG | `parse_plan.py` | `plan_compile.compile_plan_units()` + `orchestrate.run_plan()`'s unit scheduler (§3.7.11) |
| worktree isolation | *Provision worktree* | `worktree.ensure_unit_worktree()` — one git worktree per PR unit (§3.11.1) |
| merge/no-merge decision | `cycle_gate.py` | `cycle_gate.evaluate()` per cycle, `ship_gate.evaluate()` per unit |
| whether to create the next fix task | *Loop control* | `pr_cycle.run_pr_cycle()`'s loop, decided by `cycle_gate.evaluate()`/`FixBudget`/`RecurrenceTracker` (§3.5.4) |
| forbid silent model switching on exhaustion (CREDIT-BURN) | a hard blocker in *RESULT parsing* | a re-dispatch keeps the resolved model; an exhaustion or auth marker is a hard blocker (`DispatchKind.MODEL_UNAVAILABLE`, §3.38) |
| CLI adapters | `run.py` (471 lines) + `dispatch.md` | `reasona/agent/runner.py` (a port of `run.py`) + one provider per CLI in `reasona/agent/providers/` (§3.37) |
