# reasona Architecture

How reasona is built. This page is the overview. Each design decision, with its
measured evidence, is a record under [`decisions/`](decisions/README.md).

## What reasona does

reasona turns a plan document into merged pull requests. A deterministic Python driver
takes each PR unit of the plan through develop → review → scan → ship. The driver
starts every role (`dev`, `review`, `recheck`, `bugbot`, `compliance`, `final_audit`)
as a direct CLI process of an agent tool (`claude`, `codex`, `agy`, `cursor`,
`opencode`, `omp`, `ocr`). No model sits in the judgment loop: the driver decides
whether a unit ships from the findings the roles return.

What reasona adds on top of the agent CLIs is the **finding contract**:

- A finding's *disposition* (what to do) is separate from its *severity* (how bad).
- An `INCONCLUSIVE` result is a channel of its own, distinct from a code finding.
- A `MUST_FIX` finding carries evidence, or the driver does not count it.
- A recheck routes deterministically: only the narrowed scope is reviewed again.
- A defect that survives a fix gets one bounded escalation to a stronger model before
  the PR fails.

## Layers

```
[0] PRD/plan authoring — reasona/plan/ (make-prd, refine-plan)
        │  Human + LLM collaboration; the Open Decisions Gate settles undecided items
        ▼
[1] Plan compiler — reasona/plan_compile.py
        │  PR units + depends_on + files + profile + acceptance criteria
        ▼
[2] Role dispatch — reasona/agent/
        │  one CLI process per role call · providers: claude/codex/cursor/agy/opencode/omp/ocr/muse
        ▼
[3] reasona driver and contract layer — orchestrate.py, pr_cycle.py, final_phase.py
        │  one git worktree per unit · K units at once (--job) · develop → review → scan → ship
        │  finding adapter + cycle_gate + ship_gate + squash — no model in the judgment loop
        │  disposition/severity split · INCONCLUSIVE · evidence contract · dev escalation
        ▼
merged to origin/main
```

## One unit, start to finish

```
worktree ─▶ cycle-0 (dev) ─▶ review ─▶ scan (bugbot + compliance)
                                  ▲            │ findings
                                  └── fix (dev) ◀┘  until cycle_gate passes or the budget ends
        ─▶ final phase: sync with main ─▶ final_audit ─▶ ship_gate (review AND acceptance)
        ─▶ PR (title/body; an issue too with `pr.issue`) ─▶ CI and bot watch with auto-fix ─▶ squash-merge
```

| Stage | Module | Decision records |
|---|---|---|
| Plan document → PR units | `plan_compile.py` | §3.11.2 |
| Worktree per unit, dependency order | `orchestrate.py`, `worktree.py` | §3.11, §3.11.1 |
| Review and scan cycles | `pr_cycle.py`, `cycle_gate.py` | §3.5.4, §3.14 |
| Pre-merge verdict | `ship_gate.py`, `acceptance.py` | §3.7.3, §3.7.8 |
| Final phase | `final_phase.py` | §3.9 |
| PR creation, CI and bot watch | `gh_pr.py`, `pr_template.py`, `gh_review.py`, `gh_review_watch.py` | §3.12, §3.13, §3.397, §3.398, §3.399 |
| Role dispatch | `agent/` | §3.37 |
| Plan authoring | `plan/` | Appendix A |

## State lives in the target repository

reasona is installed as a package (`uv tool install`, or a library dependency) and
always operates on **a target repository the caller names** (`--workdir`). Every state
file is anchored to that repository, never to reasona's install location and never to a
unit's worktree.

| State | Location |
|---|---|
| Run logs, ledgers, sessions, `cycles.jsonl` | `<workdir>/.reasona/log/` |
| Per-repo configuration | `<workdir>/.reasona/reasona.yml` |
| Per-unit worktrees | `<workdir>/.worktrees/<plan>/<stage>/` |
| Global configuration | `~/.reasona/reasona.yml` |

A relative path resolved against the process's current directory writes to the wrong
place whenever the command runs from outside the target repository. Decision records
§3.17 and §3.18 describe the bug that fixed this convention.

## Source layout

```
reasona/
├── docs/ARCHITECTURE.md      the overview
├── docs/                     user and design documentation
├── examples/reasona.yml.example   config template with every setting at its default
├── reasona/
│   ├── cli.py                the actual `reasona` executable entry point ([project.scripts]) — the only place flags are actually entered
│   ├── plan_compile.py       parses and validates a plan document into PR units (`only_index` for a single unit) (§3.11.2)
│   ├── orchestrate.py        plan-unit execution — worktree creation, per-unit cycle-0 dispatch, dependency order, per-unit profiles (§3.11, §3.11.1)
│   ├── worktree.py           one git worktree per PR unit, from before cycle-0 through squash-merge/cleanup (§3.11.1)
│   ├── pr_cycle.py           deterministic develop → review → bug+compliance scan driver (§3.5.4)
│   ├── acceptance.py         executable acceptance criteria — runs the manifest's acceptance: deterministically right before merge (§3.7.3)
│   ├── ship_gate.py          the single pre-merge verdict — review AND acceptance, logical AND; called FROM final_phase, with its own bounded dev-fix loop (§3.7.8, §3.9.4, §3.9.5)
│   ├── final_phase.py        gh check → final phase (sync ↔ conflict-fix → final_audit passes → ship_gate ↔ acceptance-fix, re-verified as a round) → gh-pr → gh-review → squash-merge (§3.9, §3.12, §3.13)
│   ├── gh_pr.py              issue → branch rename (both only with `pr.issue`, §3.395) → push+create PR → structural validate/repair (§3.12)
│   ├── pr_template.py        PR/issue body skeleton from the repository's own templates, the built-in sections without them (§3.397)
│   ├── gh_review_watch.py    CI/compliance/bugbot GraphQL snapshot + classify (§3.13)
│   ├── gh_review.py          the PR review auto-fix loop — dispatch dev against actionable signals, one push per cycle, budget-bounded (§3.13)
│   ├── cycles_log.py         per-cycle finding measurement (.reasona/log/cycles.jsonl) — the basis for attribution measurement (§3.7.6)
│   ├── cycles_query.py       attribution/budget/AC-coverage queries — turns the log into judgment (§3.7.9)
│   ├── memory.py             per-repo prior-observation notes generated from cycles.jsonl, file-scoped retrieval (§3.7.7)
│   ├── prompt_profile.py     per-unit profile resolution + three-layer prompt lookup (§3.5.4, §3.7.10)
│   ├── model_config.py       the per-role model priority chain (flag > env > project cfg > global cfg > fallback > default), CONDUCTOR-COLLAPSE audit trail
│   ├── model_spec.py         the single authority for the `agent[:model[:effort]]` grammar (§3.38)
│   ├── config_file.py        reasona's own two-layer cfg (~/.reasona → <workdir>/.reasona, reasona.yml)
│   ├── ci_gate.py            local CI gate (ci.fast after every dev fix, ci.full before the PR is created, ci.doc replaces either for markdown-only units) — B-5, §3.14.10, §3.40
│   ├── ci_fix.py             bounded CI-fix rounds — hand dev a failing gate's output, re-run the gate
│   ├── base_ci.py            whether a CI failure is the base's own rather than the unit's
│   ├── merge_ci.py           post-merge CI verdicts for a finished `run-plan`
│   ├── open_decisions.py     the Open Decisions Gate — refuses an undecided plan entry before dispatch — B-1, §3.14.10
│   ├── finding_adapter.py    parser for the `||` text contract + the external-skill KV contract (`parse_kv_contract`)
│   ├── fix_account.py        reads dev's own `fixed:` / `not fixed:` account of a fix cycle
│   ├── cycle_gate.py         result-invariant verification
│   ├── recurrence_judge.py   prompt and answer parsing for pairing restated MUST_FIX with the previous cycle's (§3.275)
│   ├── role_preamble.py      the invariant preamble every dispatched role prompt opens with (§3.36)
│   ├── session_store.py      per-plan, per-unit, per-role session-id store for resumed provider sessions (§3.39)
│   ├── squash.py             squash-message builder + guard
│   ├── ledger.py             per-plan, per-unit resume state (§3.11.3)
│   ├── run_artifacts.py      moves a dispatch's previous artifacts aside; phase-first artifact names (§3.93)
│   ├── run_lock.py           cross-process guard against two invocations racing on the same plan document
│   ├── plan_doc.py / plan_doc_body.py / ship_plan.py   `reasona ship-plan` — plan-document preflight, PR/issue text, the ship path
│   ├── plan_contract.py      the plan-contract check that holds a unit's merge when its branch rewrote a human decision
│   ├── plan_history.py       every version of one plan document its stages saw, by who wrote it
│   ├── plan_report.py        plan-level teardown reporting
│   ├── plan_complete.py      `run_plan.plan_complete` — the operator's command once a plan has landed
│   ├── report_calibration.py `reasona calibrate-report`
│   ├── lifecycle.py          the operator's own commands at five points of a `run-plan`
│   ├── env_section.py        `reasona.yml`'s `env:`
│   ├── live_setting.py       a `reasona.yml` value read at start and again at each use
│   ├── file_kind.py          what kind of file a path names, read from its extension
│   ├── console.py            console progress reporting
│   ├── build_info.py         which build of reasona is running
│   ├── dashboard_server.py / dashboard_state.py / dashboard/index.html   `reasona dashboard` — local read-only snapshot server
│   ├── _shell.py             the one subprocess-run helper every git/gh-calling module shares
│   ├── agent/                role dispatch — one CLI process per role call (§3.37)
│   │   ├── dispatch.py       the single entry point for one role dispatch
│   │   ├── runner.py         runs one external CLI process with a wall-clock timeout
│   │   ├── role_prompt.py    task bodies for the dev role — cycle-0 and fix cycles
│   │   ├── warmup.py         warms one role's session on its resolved tool (§3.39)
│   │   ├── env.py            environment-variable filtering for a spawned CLI process
│   │   ├── exhaustion.py     waits out a dispatch that failed on something time clears
│   │   ├── worktree_guard.py detects and reverts a change a read-only role left in its worktree
│   │   └── providers/        one module per CLI (agy, claude, codex, cursor, muse, ocr, omp, opencode), base.py, registry.py
│   ├── reference/            packaged prompts/<profile>/ (one per language) + templates/<role>.md
│   └── plan/                 the former standalone reasona-plan, merged in whole (Appendix A) — `reasona refine-plan`, `reasona make-prd`
│       ├── orchestrate.py    dev↔review(s)↔final-audit convergence loop over ONE plan document (no PR units, no worktrees per unit)
│       ├── roles.py          prompt builders (file-based templates) + RESULT-block parsers
│       ├── make_prd.py       `reasona make-prd`
│       ├── report.py / state.py / parse_plan.py / check_plan.py / finding_key.py / format_gate.py / doc_move_check.py
│       ├── prompt_profile.py plan's own three-layer prompt lookup
│       ├── model_config.py   plan's own 3-role resolver (dev/review/final_audit), separate defaults/env namespace from reasona/model_config.py
│       └── reference/        packaged plan-format.md + prompts/default-plan/*.md (force-included in the wheel)
├── pyproject.toml
└── tests/
    ├── agent/                tests for reasona/agent/
    └── plan/                 tests for reasona/plan/ — mirrors its module layout 1:1
```

## Decision records

[`decisions/`](decisions/README.md) holds one record per behavior change, numbered
`§3.N`. Source comments and tests cite them by that number. A record describes the code
at the time of the decision and is not rewritten; this page and the code describe the
current behavior.

[`decisions/lineage.md`](decisions/lineage.md) explains the skill names that still appear
in older records (`dev-ralf`, `plan-ralf`, `/gh-pr`, `/gh-review`).
