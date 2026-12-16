# reasona

Deterministic plan-to-PR pipeline. Agent dispatch runs on a self-implemented
provider layer (`reasona/agent/`) that shells out to each CLI tool
(`claude`/`codex`/`agy`/`cursor`/`opencode`/`omp`/`ocr`) directly -- see
`docs/ARCHITECTURE.md` for the full design and its history. The
differentiated layer built here is the finding contract:
disposition/severity separation, an INCONCLUSIVE channel distinct from code
findings, evidence-carrying MUST_FIX findings, deterministic recheck
routing, and one bounded model-escalation attempt before a PR fails on a
recurring defect.

`reasona refine-plan` is the upstream PRD/plan-authoring layer `run-plan`
consumes: it turns a human-authored DRAFT plan document into a finished,
`reference/plan-format.md`-compliant PRD via a dev↔review(s)↔final-audit
loop, before `run-plan` ever touches it.

## Quick start (use reasona on a new target repo)

**Setup, once per machine:**
```bash
uv pip install -e .                                # this repo
mkdir -p ~/.reasona
cp    reasona.yml.example ~/.reasona/reasona.yml
```
Prompts need no copying step -- `python-dev`, `rust-dev` and `go-dev` ship packaged with
the install; see *Prompt profiles* below for how to override one.

**Setup, once per target repo:** nothing -- no seed file, no config, is
required before the first dispatch. Each CLI tool a role's `.reasona/
reasona.yml` (or `~/.reasona/reasona.yml`) resolves to must itself be
installed and authenticated (`claude`, `codex`, etc.), the same as running
it by hand. To override a value for one repo only, copy the same template
into it instead:
```bash
mkdir -p .reasona
cp    <reasona-repo>/reasona.yml.example .reasona/reasona.yml
```
`.reasona/reasona.yml` is per-repo and gitignored by default (see
`~/.gitignore_global`) -- track it in a target repo's own git history only
if that repo wants its tuned values committed.

**Run a plan** (per unit: its own worktree → cycle-0 → review → scan →
ship_gate verdict → PR → CI/bot watch → squash-merge):
```bash
reasona run-plan docs/plans/<plan>.md --workdir .
```

**PR creation and merge run by default.** Shipping a passing plan the whole
way to a merged PR is run-plan's own point: it opens a real PR (issue
creation, structural title/body validation+repair, then CI/bot watching
with an auto-fix loop -- see `docs/ARCHITECTURE.md` §3.12/§3.13) and
squash-merges it once that settles
-- both outward-facing, hard-to-undo actions on the target repo's real
GitHub state, so opt OUT explicitly when that is not what you want:
```bash
reasona run-plan docs/plans/<plan>.md --workdir . --no-merge  # open the PR, stop before merging
reasona run-plan docs/plans/<plan>.md --workdir . --no-ship   # stop at the review/scan verdict, no PR
```

**Interrupted partway (network failure, killed process)? Just run the exact
same command again:**
```bash
reasona run-plan docs/plans/<plan>.md --workdir .
```
A progress ledger (`.reasona/log/dev/<plan>/`) skips cycle-0 per unit if it
already ran (reusing that unit's own worktree), resumes any PR unit's
review/scan cycle from where it stopped (not from cycle 1), and skips any
PR unit that already shipped -- all automatically, no flags needed, even
when the ledger itself is empty or missing: each not-yet-known unit is also
checked against GitHub's own merged PRs before it is re-run. A unit whose
ledger AND worktree are both empty but whose PR is already OPEN on GitHub is
never auto-resumed into -- there is no way to verify from a title/body match
alone that the branch is still safe to push to or merge, so it is reported
`blocked` and left for a human to resolve. `--until-pr
<index>[,<index>...]` stops the run after those units ship (inclusive), for
bounding one invocation's blast radius -- a plan whose units fork into
independent branches needs one index per branch, and naming only some of
a touched branch is an error rather than a guess; `--skip-dev` is a manual
override for the rare
case cycle-0 ran by hand; `--restart` develops every not-yet-shipped unit
again from scratch -- closing its open PR, removing its worktree, clearing
its ledger and sessions -- while leaving shipped units whole (use only when
the plan itself changed).

Ctrl-C, or a `kill` of reasona itself, stops every command at once and
takes the agents it started down with it -- each runs in a session of its
own, which no signal to reasona reaches, so they used to keep running.

To stop a running (or future) `run-plan` or `refine-plan` gracefully -- instead of watching
its logs and killing the process, which can cut a dispatch off mid-turn --
run `reasona stop docs/plans/<plan>.md --workdir .` from another
terminal. It only leaves a marker every cycle/unit boundary already checks
(the same points that re-read `reasona.yml` live), so the in-flight
dispatch always finishes and checkpoints normally; nothing is killed. A
plain re-run of `run-plan` afterward resumes exactly where it stopped, the
same as any other interruption. refine-plan honors a plain stop between two
review cycles, ends `STOPPED`, removes the marker, and a plain re-run of
`refine-plan` resumes from that cycle; `--after-pr` and `--drain` act at
run-plan's unit boundary only, so refine-plan ignores them. `--clear` cancels a pending request instead
of making one. With no `--after-pr`, the stop is unconditional -- the next
cycle/unit boundary anywhere honors it. `stop --after-pr <index>[,...]`
scopes it instead: the named unit(s) and everything they depend on are left
to finish normally, and only units outside that closure are stopped from
starting -- validated against the plan document the moment `stop` runs, the
same branch-completeness check `--until-pr` applies. Unlike `--until-pr`,
which is decided inside `run-plan`'s own process before its first unit even
dispatches (so it can safely bound a run from before it starts), `stop
--after-pr` is a live signal for a run already going (or not yet told) --
keep `--until-pr` for pre-declaring a run's scope up front, and use `stop
--after-pr` to bound one already in flight.
`stop --drain` names no unit: every unit already started runs to the end,
ship stage included, and no other unit starts -- the way to wind down a run
whose in-flight units sit on several branches of a fork.

Details, global vs. per-repo config, and everything else: `docs/INSTALL.md`.
Design rationale for every decision below: `docs/ARCHITECTURE.md`.

## Status

Working V0, live end-to-end verified (per-unit worktree → cycle-0 → review
→ scan → ship → gh-pr → gh-review → squash-merge, real agents and cost).

A role's conversation now persists across cycles: a warmup dispatch runs
once before that role's first cycle to mint a session
(`reasona/agent/warmup.py`), and every later cycle resumes it instead
of starting fresh (`reasona/session_store.py` persists the id). See
`docs/INSTALL.md` for the per-tool table and `docs/ARCHITECTURE.md` for
the decision history.

```bash
uv run --extra test pytest -q -n auto
```

## Layout

```
docs/ARCHITECTURE.md       design rationale, incl. the self-provider migration and its history
docs/INSTALL.md             setup, configuration, running
reasona.yml.example        tracked template for `.reasona/reasona.yml` (gitignored, per-repo)
reasona/reference/templates/           packaged role prompts, one body per role
reasona/reference/prompts/<profile>/   what a packaged profile fills them with (python-dev, rust-dev, go-dev)
reasona/
  agent/                     self-implemented agent dispatch
    runner.py                    external CLI process runner, wall-clock timeout, boundary-safe decode
    providers/                   one module per CLI tool -- pure argv construction + result extraction
    dispatch.py                  single entry point: build argv, run, return exit code + diagnostics
    warmup.py                    one-time per-role dispatch that mints a resumable session before its first cycle
    role_prompt.py               cycle-0 / fix-cycle task-body generators for the dev role
    env.py                       env-var filtering for a spawned agent process
    worktree_guard.py            reverts a step's worktree mutation (reset --hard + clean -fd), classifies the whole step INCONCLUSIVE
  plan_compile.py             plan document -> validated PR units (dev's cycle-0 step, `only_index` for one unit)
  orchestrate.py              runs a whole plan: per-unit worktree + cycle-0 dispatch, dependency order, per-unit profile
  worktree.py                  one git worktree per PR unit, dev-0 through squash-merge/cleanup
  pr_cycle.py                 develop -> review -> bug+compliance scan driver
  acceptance.py                 executable acceptance criteria
  ship_gate.py                    pre-merge verdict: review AND acceptance, called from final_phase, own bounded dev-fix loop
  final_phase.py                   gh check -> final phase (sync<->conflict-fix -> final_audit -> ship_gate<->acceptance-fix, re-verified as a round) -> gh-pr -> gh-review -> squash-merge
  gh_pr.py                          /gh-pr port -- issue, branch rename, PR create, structural validate/repair
  gh_review_watch.py                /gh-review's watcher, ported near-verbatim -- CI/compliance/bugbot GraphQL snapshot + classify
  gh_review.py                      /gh-review's auto-fix loop -- dispatch dev, one push per cycle, budget-bounded
  cycles_log.py / cycles_query.py    per-cycle measurement log + queries
  fix_account.py                   parses dev's own fixed:/not fixed: account -- measured, never gated
  plan_report.py               plan-level teardown: promised-but-absent names + undeclared file scope (reports, never blocks)
  memory.py                        repo-scoped priors generated from cycles.jsonl
  prompt_profile.py            per-unit profile resolution, two-layer prompt lookup
  model_config.py / config_file.py   per-role model priority chain + 2-layer config cascade
  finding_adapter.py           text + KV contract parsers; cross-reviewer and cross-cycle location matching
  cycle_gate.py                  recheck routing, escalation, budget, convergence
  ci_gate.py                       local CI gate -- ci.fast after every dev fix (revert on failure), ci.full before /gh-pr, ci.doc replaces either for markdown-only units
  open_decisions.py                the Open Decisions Gate -- refuses an undecided plan entry before any dispatch
  squash.py                        squash message builder + guard
  ledger.py                         per-plan, per-unit resume state
  session_store.py                per-plan, per-unit, per-role, per-index warmed session ids, resumed across cycles
  run_artifacts.py                names a dispatch's (prompt, out, log) files (see "Run-log naming" below) and frees them by rotating the previous occupant to .prev<N>
  _shell.py                       the one subprocess helper; decides once whether a gh/git failure was the network (retryable) or the repository (not)
  plan/                       the plan-authoring layer -- `reasona refine-plan`
    orchestrate.py                    dev<->review(s)<->final-audit convergence loop over ONE plan document
    roles.py / report.py / state.py / parse_plan.py / check_plan.py / finding_key.py / format_gate.py
    model_config.py                   plan's own dev/review[]/final_audit resolver, separate defaults/env namespace
    reference/                        packaged plan-format.md + prompts/default-plan/*.md
tests/                      pytest, ~4000 cases (tests/plan/ mirrors reasona/plan/)
```

## Run-log naming

Every dispatch under `<repo>/.reasona/log/dev/<plan>/<stage>/` (`run-plan`) or
`<repo>/.reasona/log/plan/<plan>/logs/` (`refine-plan`) names its prompt, its answer, and its raw
process log the same way. The plan directory itself (`.reasona/log/dev/<plan>/`, or `--rundir`;
`.reasona/log/plan/<plan>/`) also holds `run.log`: every progress line the run printed, `--quiet` or
not, each stamped with local time and UTC offset (`2026-10-02T14:03:11+09:00 [pr-3] worktree ready`).
The end-of-run summary lands there too, each block under a `[summary]` stamp, and as one JSON line
per run in `summary.jsonl` beside it; a rerun appends below the earlier one.

`<repo>/.reasona/log/plan-history/<plan>/` keeps every version of the plan document that `refine-plan`,
`ship-plan` and `run-plan` read or produced, marked `operator` or `reasona`, and `authorized.md`: the
plan the operator authorized -- the original, the plan `refine-plan` delivered once the operator's next
command reads it, and the operator's own edits and accepted plan changes. Each command's summary
ends by comparing the plan's decisions against it (`decisions: ...`, and `decisions` in
`summary.jsonl`); `<stamp>-<event>.drift.md` beside them holds both wordings of whatever changed.

```
<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-<artifact>_<model><ext>
```

| field | values |
| --- | --- |
| `phase` | `main` · `bugbot` · `compliance` · `pr` · `gh` · `final` · `final-preship` · `ship` |
| `scope` | `r<round>` in `final` · `w<pass>` in `ship` · absent in every other phase |
| `cycle` | `c<N>`, this dispatch's own cycle number (`c0` is real) — or the literal `warmup` |
| `kind` | `dev` · `review` |
| `index` | the reviewer's position in the fan-out, from 1 — present on `review`, absent on `dev` |
| `suffix` | zero or more of, in this order: `consolidate` · `escalate` · `sync` · `conflict` · `ci` · `ship_fix` · `recheck` · `evidence_correction<n>` |
| `artifact` | `prompt` · `out` · `log` |
| `model` | the resolved `agent:model:effort`, with `/` and `:` replaced by `_` |
| `ext` | `.log` for `log`; `.txt` for `prompt` and `out` |

Examples: a plain review-cycle fix is `main-c1-dev-out_claude_sonnet_high.txt`; the second reviewer in a
cycle is `main-c1-review2-out_claude_opus_high.txt`; a final-phase round 1 sync's CI fix is
`final-r1-c1-dev-sync-ci-log_claude_sonnet_high.log`; a ship-plan doc fix on watch pass 2 is
`ship-w2-c1-dev-out_claude_sonnet_high.txt`.

`reasona/run_artifacts.py`'s `DispatchDescriptor`/`build_group()` is the one place this grammar is
implemented — every call site supplies the fields above and never spells a file name by hand. See
`docs/ARCHITECTURE.md` §3.93 for the full design rationale.

## Model spec grammar

Every place a model is configured -- a `--dev`/`--review`/`--recheck`/...
flag, a `REASONA_DEV_*_MODEL` env var (or `REASONA_PLAN_*_MODEL` for the
`refine-plan` half), or a `.reasona/reasona.yml` entry -- shares one grammar
(`reasona/model_spec.py`, the single parser both the `run-plan` half
and the `refine-plan` half consume):

```
agent[:model[:effort]]
```

`agent` is required and must be one of the seven registered providers
(`claude`/`codex`/`agy`/`cursor`/`opencode`/`omp`/`ocr`); `model` and
`effort` are optional and may be dropped from the right (`claude`,
`claude:sonnet`, `claude:sonnet:medium`). An empty middle segment
(`claude::medium`) is not an error -- it means "the tool's own default
model, with this effort". A comma separates a list of specs, but only
`review`, `recheck` and `bugbot` interpret a raw string that way -- each
dispatches one agent per spec; every other role, `compliance` included,
rejects a comma as a malformed spec.

### Environment variables

Every role-model env var this project reads, by half -- also printed by
`reasona --help`'s own epilog:

| half | env var |
|---|---|
| `run-plan` / `compile-plan` | `REASONA_DEV_DEV_MODEL`, `REASONA_DEV_REVIEW_MODEL`, `REASONA_DEV_RECHECK_MODEL`, `REASONA_DEV_BUGBOT_MODEL`, `REASONA_DEV_COMPLIANCE_MODEL`, `REASONA_DEV_FINAL_AUDIT_MODEL`, `REASONA_DEV_DEV_ESCALATION_MODEL` |
| `ship-plan` | `REASONA_DEV_DEV_MODEL` -- same namespace as `run-plan`/`compile-plan` (`_cmd_ship_plan()` resolves through the same `model_config.resolve_all()`), but only the `dev` role: the one role `ship-plan` ever dispatches (see "Shipping a plan document" below) |
| `refine-plan` | `REASONA_PLAN_DEV_MODEL`, `REASONA_PLAN_REVIEW_MODEL` (comma-separated -- one entry per reviewer), `REASONA_PLAN_FINAL_AUDIT_MODEL` |

Each value is the same `agent[:model[:effort]]` grammar above. Priority is
`--flag > env var > project .reasona/reasona.yml > global
~/.reasona/reasona.yml > hardcoded default`, resolved independently per
role -- `reasona/model_config.py` for the `run-plan` half,
`reasona/plan/model_config.py` for `refine-plan` (two separate env
namespaces on purpose, `REASONA_DEV_*` vs `REASONA_PLAN_*`, so the same-
named `review` role on both halves never collides).

### Credentials for `claude`

`claude -p` runs on `ANTHROPIC_API_KEY` when it is set, else on `CLAUDE_CODE_OAUTH_TOKEN` (from
`claude setup-token`), else on the account `claude auth login` signed in. reasona passes both variables
through as its environment holds them; set them under `env:` below. A key or token the API refuses stops
the dispatch: nothing moves it to the next credential. An edit to either reaches the next dispatch of a
run already going. See docs/ARCHITECTURE.md §3.379 and §3.380.

```yaml
# ~/.reasona/reasona.yml, or <repo>/.reasona/reasona.yml
env:
  ANTHROPIC_API_KEY: <key>
  CLAUDE_CODE_OAUTH_TOKEN: <token>
```

### Variables the pipeline commands run with (`env:`)

`env:` in `reasona.yml` sets variables in reasona's own environment when a command starts, so every agent,
CI gate and `git`/`gh` call inherits them. A value of `null` removes the variable. It applies to the
commands that start processes: `run-plan`, `refine-plan`, `ship-plan`, `make-prd`, `acceptance` and
`ship-gate`.

```yaml
# <repo>/.reasona/reasona.yml
env:
  UV_CACHE_DIR: /cache/uv
  ANTHROPIC_API_KEY: null
```

- The global and project files merge by name; the project's value wins, and its `null` removes a global one.
- A value is used as written: `${HOME}` is not expanded. A number becomes its text.
- The run's `run.log` starts with the names it changed, never the values:
  `env: set UV_CACHE_DIR; unset ANTHROPIC_API_KEY`.
- A name or value reasona cannot set stops one of those commands before it starts. `stop` and the other
  commands do not read `env:`, so a running plan can be stopped while the section is being fixed.
- Each agent dispatch reads the section again, so an edit reaches the next agent of a run already going.
  A name the section no longer lists goes back to the shell's value. CI gates, lifecycle commands,
  `git`, `gh` and reasona's own `REASONA_*` variables keep the values the command started with.
- A file that does not parse mid-edit, or a value that cannot be set, keeps the values in force; `run.log`
  says so once. A change is logged by name: `env changed: set CLAUDE_CODE_OAUTH_TOKEN`.

See docs/ARCHITECTURE.md §3.367 and §3.380.

### Paths every role may read outside its worktree (`read_only_paths:`)

Every role prompt tells the agent to read and write only under its worktree. `read_only_paths:` names
absolute paths it may also read, such as a data store the repository's Makefile reads through a path
variable from `env:`. Writing stays inside the worktree. It applies to the same six commands as `env:`.

```yaml
# <repo>/.reasona/reasona.yml
read_only_paths: [/Volumes/store/data]
```

- Each listed path is added to the worktree rule of every role prompt the command sends: dev, review,
  bugbot, compliance, final_audit, recheck, refine-plan's document roles and ship-plan's plan edit. Without
  the key, every prompt is unchanged.
- The project list replaces the global one. An empty project list turns the global one off.
- The main checkout stays off limits. An entry that is the checkout, lies under it or holds it stops the
  command before it starts. Both the path as written and its symlink target are checked:
  `<checkout>/.data` is refused even when it links to the store. List the store's own path instead.
- A relative path or a value that is not a list also stops the command. `stop` does not read the key.
- The run's `run.log` names the paths, after the `env:` line: `read_only_paths: /Volumes/store/data`.
- Each role prompt reads the key again, so an edit reaches the next role of a run already going. An edit
  that does not parse or names a refused path keeps the paths in force; `run.log` says so once.
- The rule is prompt text, not a sandbox: the agents already run with full file access.

See docs/ARCHITECTURE.md §3.369 and §3.380.

## CLI

```bash
reasona --version   # e.g. reasona 0.1.68 (commit 1a2b3c4d5e6f)
reasona compile-plan plan.md --workdir <target-repo>
```

`--version` names the commit the installed build came from (`-dirty` when
built from uncommitted edits); `run-plan`, `refine-plan`, `make-prd` and
`ship-plan` print the same line first.

Parses and validates the plan (manifest structure, profile conflicts,
acceptance criteria) and writes each PR unit's acceptance-criteria file --
`-o <path>` additionally dumps the parsed units as YAML for manual
inspection. That file goes to the unit's run directory
(`.reasona/log/dev/<plan>/<stage>/acceptance.json`), outside every unit
worktree, so an agent's own worktree does not hold the criteria its merge is
gated on. Running the gate by hand therefore names the plan:
`reasona ship-gate pr-1 --plan <plan> --workdir <target-repo>`; without
`--plan` there is no run directory to read and the gate reports no criteria. Role flags (`--dev`, `--review`, `--recheck`, `--bugbot`,
`--compliance`, `--final-audit`) are accepted for a stable CLI surface but
no longer change anything here; the real model resolution happens per
dispatch, in `run-plan`.

`--review` is repeatable (`--review claude:opus:high --review codex:o1:max`)
to run multiple independent reviewers, merged via `finding_adapter.merge()`;
a comma inside one of them (e.g. `--review claude:opus:high,ocr`) splits
into a second reviewer spec the same way -- `ocr` here is an ordinary
agent name, ordered second in the list, not a special marker. `run-plan
--job K` (default 12) runs up to `K` independent PR units concurrently;
`--job 1` runs them one at a time, in dependency order. Of those, at most
`run_plan: shared_source_job` (default 3) edit one declared source file at
once; 1 runs units sharing a source file one at a time. A path or glob listed
in `run_plan: shared_source_exempt` is shared freely: it counts toward that
limit nowhere, and the plan check reports no PRs for sharing it. It suits a
source file every unit appends one independent line to, such as a test
binary's `mod` list (`shared_source_exempt: ["*/tests/it/main.rs"]`). The
project list replaces the global one; `[]` turns it off.

## Prompt profiles

review/recheck/bugbot/compliance/final_audit prompts are project- and
language-specific `.md` files under a named **profile**, resolved through
three layers:

```
<workdir>/.reasona/prompts/<profile>/<role>.md          project-local
~/.reasona/prompts/<profile>/<role>.md                   global
reasona/reference/templates/<role>.md                packaged default, one body per role,
  + reference/prompts/<profile>/fragments.yaml       filled with what the profile supplies
```

Precedence is per file, not per profile directory. Only `python-dev`,
`rust-dev` and `go-dev` ship packaged; a repo naming any other profile with neither
layer configured gets `None` for that role and the cycle aborts rather
than silently sliding onto a packaged default it never asked for. Drop a
file at `<workdir>/.reasona/prompts/rust-dev/<role>.md` (or the global
path) to override one role of a packaged profile without touching the
rest. `reasona prompts --show <role> --profile <name>` prints the prompt in
force, to start that file from.

A `<role>.md` replaces that role's prompt whole, so later changes to the
packaged one no longer reach the repository. To only ADD to a packaged
prompt, give the text in a `fragments.yaml` beside where that file would
go:

```yaml
# <workdir>/.reasona/prompts/go-dev/fragments.yaml   (or the global path)
bugbot_rules: |
  In this repository, also report a write that a second replica can make
  stale between its read and its write.
compliance_rules: |
  Every exported handler is listed in docs/api.md.
```

A repository may give `review_rules`, `bugbot_rules`, `compliance_rules`
and `final_audit_rules`. Each is added to that role's packaged prompt as a
paragraph of its own, ahead of the output format; the rest of the prompt
still comes from the package. `recheck` takes none: it confirms named
findings and is told to report nothing else. A name reasona does not read,
rules for a role the repository also replaces with a `<role>.md`, or a file
under a profile that is not packaged, stops `run-plan` at startup instead
of being ignored.

**Mixed-language repos** resolve the profile per PR unit, from the `files:`
it declares:

```yaml
# <repo>/.reasona/reasona.yml
dev-profile: rust-dev
dev-profile-map:
  "crates/**": rust
  "services/**/*.py": python
```

Resolution order: unit's own `profile:` > `dev-profile-map:` glob match >
`dev-profile:` > `"python-dev"`. A unit whose files match two profiles is
refused at compile time — split it or set `profile:` explicitly.

## Local CI gate (opt-in)

```yaml
# <repo>/.reasona/reasona.yml
ci:
  fast: "cargo check --workspace --all-targets"   # after every dev fix -- revert on failure
  full: "make ci"                                  # once, right before /gh-pr creates anything
```

Unconfigured (no `ci:` key, the default) is a no-op on both — nothing changes for a repo that
doesn't set this. `fast` catches a broken fix locally, in seconds, instead of only via GitHub's
own CI after the PR is already public; `full` refuses to open a PR at all when it fails. With
`fast` set and no `full`, `fast` runs in its place before the PR, so the whole branch is checked
once on this machine either way.

`ci.checks` chooses which local gates run; the PR's GitHub CI and the merge wait run under every
value. Omitted, it is `all`.

| `ci.checks` | Local gates | When it fits |
|---|---|---|
| `all` | every one | no GitHub CI, or one weaker than `ci.full` |
| `pr` | `ci.full` before the PR opens, then a final-round sync and final-audit/ship fixes | many fix rounds before the PR; `ci.full` re-checks the branch |
| `gh` | none | the PR's GitHub CI runs what `ci.full` would |

`run-plan --ci-checks <value>` overrides it for one run. A skipped gate is reported as
`skipped by ci.checks=<value>`.

## Lifecycle commands (opt-in)

Five `run_plan:` keys run a command of the operator's at fixed points of a `run-plan`, for example to copy a
build cache into each new unit worktree:

```yaml
# <repo>/.reasona/reasona.yml
run_plan:
  setup: |                       # once, before the first unit; cwd: --workdir
    git fetch -q origin
    ./scripts/refresh-build-seed
  worktree_setup: |              # after a unit's worktree is cut; cwd: the worktree
    [ -e target ] || cp -c -R "$SEED/target" target
  worktree_teardown: make clean  # before a merged unit's worktree is removed; cwd: the worktree
  plan_complete: |               # once, when every unit the run was asked for shipped; cwd: --workdir
    make security-audit BASE="$REASONA_PLAN_BASE_SHA" HEAD="$REASONA_PLAN_HEAD_SHA"
  plan_complete_timeout_s: 3600
  teardown: ""                   # once, as the run ends; cwd: --workdir
  setup_timeout_s: 1800          # each key has `<key>_timeout_s`, 600 by default
```

- Each command runs under `sh -c`, in a process group of its own, like a `ci:` command.
- It gets `REASONA_PLAN` and `REASONA_WORKDIR`. The two worktree commands also get `REASONA_UNIT` (the
  unit's index) and `REASONA_WORKTREE`.
- `run.log` gets one line as each starts and one as it ends, with the exit code and the time it took. The
  command's output is appended to `<log dir>/lifecycle/<key>.log`, or `<key>-<stage>.log` for a worktree
  command (`worktree_setup-pr-3.log`).
- The commands other than `plan_complete` are for efficiency, not correctness. A failure, a time limit (the
  process group is killed), a command that cannot start, or a value reasona cannot use is one `run.log` line,
  and the unit or run goes on.
- `teardown` runs also when the run ends on an exception or a stop signal. A stop signal that arrives while
  it runs kills it.
- No `worktree_setup` for a worktree a resumed unit reuses, and no `worktree_teardown` for a blocked or failed
  unit's worktree, which is kept. Reviewer and run worktrees get neither.
- The commands are read from `reasona.yml` only, the project file before the global one; an empty project
  value turns a global command off. Each is read again when it runs, so an edit reaches the next unit.
  The time limits are caps, with a flag and an env var each (`--setup-timeout-s`,
  `REASONA_RUN_PLAN_SETUP_TIMEOUT_S`).
- `plan_complete` checks what the whole plan merged:
  - It runs only when every unit the run was asked for (`--until-pr` included) has shipped, and before
    `teardown`. A run that stops or fails short of that gets one `not run -- pr-4 not shipped` summary line.
  - It also gets `REASONA_PLAN_BASE_SHA` (the base branch's commit just before the plan's first squash merge,
    kept in the plan's ledger for later runs), `REASONA_PLAN_HEAD_SHA` (the plan's last squash merge) and
    `REASONA_SHIPPED_UNITS` (the shipped units' indexes, `1,2,3`).
  - `--workdir` is fast-forwarded first and must hold the plan's last merge. It may hold later commits, so
    scan `$REASONA_PLAN_BASE_SHA..$REASONA_PLAN_HEAD_SHA`, not `..HEAD`.
  - The end-of-run summary and `summary.jsonl` (`plan_complete`) carry its exit code, time and log path. A
    failure, a time limit, or a plan whose merge commits cannot be read is a `plan_complete: FAILED` line,
    and `run-plan` exits 1. Merged units stay merged.
- When `plan_complete` exits non-zero on a run that merges, the run resolves it in one remediation unit,
  `complete-<n>` (`## Plan reference`: ``plan `<plan>` -- PR complete-1``, stage `pr-complete-1`):
  - Its section is the command's output, with the rules: fix the cause; reshaping a value so a rule stops
    matching it, a suppression comment or an ignore entry is no fix; a finding no code change can resolve
    is declined as `not fixed: plan_complete -- <why>`. It declares no `files:`.
  - It goes the way a plan unit goes. In its scan stage `plan_complete` runs in the unit's worktree beside
    bugbot and compliance, with `REASONA_PLAN_HEAD_SHA` the worktree's own commit, inside `scan_cycles`
    and `total_fix_cycles`. A failure is a MUST_FIX carrying the output. dev declining it, or a fix that
    leaves the output as it was, ends that loop; the unit then ships what it fixed.
  - A unit with no commit is `blocked` and opens no PR. Whatever the unit's outcome, `plan_complete` then
    runs again in `--workdir`; that run's result is the summary line, with `remediation pr-complete-1
    <status>` appended.
  - A timeout, a run with `--no-ship` or `--no-merge`, a stopped run, or an unreadable plan makes no
    remediation unit. A later run resumes an unfinished unit under its index, or takes the next one.

See docs/ARCHITECTURE.md §3.368, §3.378 and §3.381.

## Caps and timeouts

Every stage cap, retry ceiling and timeout the pipeline runs under is a key
under a section named after the command it belongs to:

```yaml
# <repo>/.reasona/reasona.yml
run_plan:
  review_cycles: 10
  ci_full_timeout_s: 1200
  dev_dispatch_timeout_s: 3600   # a 46-file type migration needs the hour
refine_plan:
  cycles: 8                      # the dev <-> review convergence loop
  format_fixes: 3
  dev_dispatch_timeout_s: 3600   # one markdown document, its own number
ship_plan:
  gh_review_max_wait_s: 1200     # the CI/bot watch's stall budget
  final_phase_rounds: 16
```

**One section per command, not per half.** The three are different
pipelines that share code, and a key name they share does not mean the same
thing in each: `run_plan.dev_dispatch_timeout_s` bounds a code dev on a
46-file migration, `refine_plan`'s bounds a dev editing one markdown file,
and `inconclusive_attempts` is a 4-dispatched-cycle budget in `run-plan`
against a 3-attempt retry loop in `refine-plan`. One number for two of those
fits neither.

`reasona/config_file.py`'s `RUN_PLAN_DEFAULTS` / `REFINE_PLAN_DEFAULTS` /
`SHIP_PLAN_DEFAULTS` are the full key lists and each one's default.

### When a GitHub check never answers

A check can fail without ever judging the PR — an action that crashed on
GitHub's own infrastructure, or one hung by an upstream bug. Those are
re-dispatched rather than handed to a dev agent, and two keys say how far
that goes:

```yaml
run_plan:
  gh_rerun_attempts: 2      # re-dispatches per check before it is unresolved
  gh_rerun_interval_s: 300  # how long to let one run before re-dispatching again
  gh_unresolved: stop       # stop | skip -- skip proceeds only past a check
                            # the merge does not require (docs/ARCHITECTURE.md §3.109)
ship_plan:
  gh_rerun_attempts: 2
  gh_rerun_interval_s: 300
  gh_unresolved: stop
```

### Which GitHub gates a run waits on

A workflow this tool gates on declares itself by starting its `name:` with
`Reasona -`:

```yaml
# .github/workflows/bugbot.yaml
name: Reasona - Bugbot Analysis
# .github/workflows/review.yaml
name: Reasona - Compliance Review
```

Before its first poll, `gh-review` asks GitHub
(`gh api repos/<owner>/<repo>/actions/workflows`) which of those are
`active`, and reports the answer:

```text
gh-review: GitHub gates active -- compliance, bugbot
```

A gate absent from that list, or disabled, is not waited on — an operator
who disabled a workflow is telling the run not to. The repository's own
`.github/workflows/` is never read for this: `gh workflow disable` leaves
the file exactly where it was, so only GitHub can say. If the query itself
cannot be answered the run stops rather than proceeding with no gates.

`stop` (the default) ends the watch and names the unresolved checks. `skip`
proceeds without them and names them in the result — unless the merge
requires one of them, which blocks the unit instead
(`docs/ARCHITECTURE.md` §3.109). Unlike every other option, this one is
re-read at every poll, so flipping it in `reasona.yml` reaches a watch
already stalled rather than only the next run.

### Putting a person before the merge

Turn on required approving reviews in the base branch's protection rule or
ruleset. reasona then opens the PR, waits out its own gates, and blocks the
unit at the merge with the review decision named, instead of retrying a
refusal no round can clear. Approving the PR and re-running the same command
resumes that unit and merges it — the ledger keeps a blocked unit's
progress, and a head that already passed the final audit is not re-audited.

This needs a second account: GitHub does not let a PR's author approve their
own PR, and reasona opens the PR under the operator's token. With a single
maintainer, use `--no-merge` and merge by hand.

The `gh_` prefix is load-bearing: `gh_*` settings are about GitHub, `ci_*`
about this repository's own `ci:` commands. `ci_fast_timeout_s` bounds a
local `ci.fast` run; `gh_rerun_attempts` bounds re-dispatches of a GitHub
Actions check. Reach for `skip` only
when a check is broken by something outside this repository, where no rerun
and no fix can change the outcome — the alternative in that situation is a
human merging past every gate at once, which skips strictly more.

Each key resolves through the same five layers every role model uses:

```text
--flag > REASONA_<COMMAND>_<KEY> > project .reasona/reasona.yml
       > global ~/.reasona/reasona.yml > hardcoded default
```

The env layer is named after the command too, so the two spellings
correspond exactly — `refine_plan: cycles` is `REASONA_REFINE_PLAN_CYCLES`,
`run_plan: review_cycles` is `REASONA_RUN_PLAN_REVIEW_CYCLES`. A value that
is not a positive integer is an error naming the layer it came from, never
a silent fall-through to the next one.

**The two file layers are read live.** Every key is re-resolved at the
judgment it bounds — each cycle, each poll, each dispatch — so editing
`reasona.yml` changes the very next decision of a run already in flight,
not just the next launch. Raising `refine_plan: cycles` on a run that is
converging but about to run out keeps it going; raising
`ship_plan: gh_review_max_wait_s` rescues a watch already stalled against a
slow CI queue.

A flag or env var cannot do that: both are fixed the moment the process
starts. That is what they are for — pinning ONE run against a file the
other runs are tracking.

Every key has a flag, spelled like the key:

```bash
reasona run-plan docs/plans/x.md --review-cycles 12 --ci-full-timeout-s 2400
reasona refine-plan docs/plans/x.md --inconclusive-attempts 5
reasona ship-plan docs/plans/x.md --final-phase-rounds 4
```

Two caps keep an older flag name instead of gaining a second one:
`refine_plan: cycles` is `refine-plan --max-cycles`, and
`gh_review_max_wait_s` is `--gh-review-max-wait` on both commands that
have it. Every flag means *pin*, not *default* — omit it to track the
config.

### Holding a merge that rewrote the plan

A unit's own worktree carries the plan document too, and a fix commit can
edit any part of it — another unit's section, an Open decisions entry, the
plan's own background. The squash merge would carry that edit to the trunk
unread. Before merging, reasona compares the plan document as committed at
the merge base against the unit's own `HEAD` and splits every difference
into two tiers: a change that **blocks** the merge, and one that is only
**reported** while the merge proceeds. Which change falls on which side is
the tier table in PR 3 of
[`docs/plans/07-contract-gate.md`](docs/plans/07-contract-gate.md); a plan
document that does not parse, or cannot be read, blocks. With either list
non-empty, reasona posts one PR
comment listing both — posted once per head, so a re-run at the same head
adds nothing a second time; the head sha could not be verified, or listing
the PR's existing comments failed, skips the comment instead (a
reported-only delta still merges either way; a blocking one is still held).
Under each entry the comment shows the text that changed. For prose (an
Item, a section body, an Open decisions entry, a heading) that is the base
and head text around the first and last differing words, with a few words
of context on each side; for a structured value (`files:`, an acceptance
criterion, a manifest field, a frontmatter key) it is the two canonical
values around the first and last differing characters. Each side is capped
at 400 characters (`plan_contract.EXCERPT_LIMIT`), counted on the plan text
before it is escaped, so a rendered line can be longer; the bound below
applies to the rendered body. Shared context is given up first, and cut
text is marked with `…`. A differing span that alone
exceeds the cap keeps its beginning and its end, with a marker such as
`[… 412 characters not shown …]` between them. An entry that names a
failure rather than a place — a plan document that does not parse or
cannot be read, or one added or removed whole — shows no excerpt. The
excerpt is rendered inertly: backticks, `<!--`, emphasis, link and math
delimiters and the like are escaped,
so plan text cannot hide the entries or the ways out below it. A hold
record carries the same excerpt, so a still-held re-run and a stale
acceptance's withdrawn list show it too; a record written before excerpts
existed shows its descriptions alone.
Each entry also names its commit, on the line under its description: the
commit's short sha and subject (`commit: 1a2b3c4 Fix the parser Item`).
The commits are those on the unit's own line of history that changed the
plan document between the merge base and the head compared, each judged
against its own parent, so a `sync_main()` merge commit is named only for a
plan change it made itself (a conflict resolution), never for what main
brought in. One commit that inserts an Item and edits a later one is named
for both. An entry the walk cannot tie to one commit reads
`commit: unattributed`: an Item edited by a commit after an earlier commit
of the unit had moved its position, two Items changed to the same text by
different commits after main inserted an Item before them, and any
fine-grained change made by a commit whose plan text does not parse. The
document-level `unparseable` entry is the exception: it is named for the
commit that broke the plan. Every entry also reads `commit: unattributed`
when the walk is skipped: more than 20 commits changed the plan document
(`final_phase.PLAN_STEP_LIMIT`), listing them failed, or the document is
absent or unreadable at one of them. A console line names the cause; what
is held never depends on it. An Item that main's insertion moved is still
named for the unit's own commit, never for the merge. The subject is capped at 80 characters
(`plan_contract.SUBJECT_LIMIT`) and escaped like an excerpt. A hold record
carries the line beside the excerpt, so a still-held re-run and a stale
acceptance's withdrawn list show it; a record written before it existed
shows no such line.
When that commit was made during a final-audit fix, a second line names the
fix: its round and cycle, that the commit was made during it, by its
dispatch or by one of the CI-fix rounds its own CI gate earned, and the
plan-document MUST_FIX locations the fix was dispatched for, each one the
fix declined marked `(declined)`. A location is marked only when dev's
account names that finding: a `not fixed:` line at its exact `path:line`, or
at any line of its path when it is the only MUST_FIX there. Several
MUST_FIX at one path with an account that does not tell them apart, such as
a bare path or a shifted line, mark none of them. The label states what the
unit's ledger records and no more: a fix is dispatched with the whole MUST_FIX list and
may fix several in one commit or decline some, so the label never says a
commit answered a finding. It lists at most three locations
(`plan_contract.FIX_LOCATION_LIMIT`) and counts the rest; the
`contract_listing` record carries all of them. The ledger records a fix when
its head moved and both heads were read. The record lasts until a review or
scan checkpoint saved after the fix replaces the unit's `progress`, or
`--restart` clears the ledger; from then on a change attributed afterwards
shows its sha and subject alone. An entry already saved in a hold or
listing record keeps the label it was saved with, and a stale acceptance's
withdrawn list still shows it. Commits made by the other stages' fixes are named, never
labelled.
The comment is bounded as a whole, marker included, at 60000 bytes
(`plan_contract.BODY_LIMIT`), below GitHub's 65536-character limit; the
reasons a unit returns (held, stale acceptance, still held, the
`--no-merge` summary) are bounded the same way. Its fixed text — the
header, the explanation, the ways out — is always kept whole, and the
entry lists share what remains. Excerpts are given up first, from the
last entry of the body backwards, so a stale acceptance's withdrawn list
loses its excerpts before the fresh delta does. An entry's commit line and
its fix label stay with its description line. Only when the descriptions alone do not
fit, the last line gives how many blocking, reported and
withdrawn entries were not listed and names where the full lists are
kept: the `contract_listing` record of the unit's ledger file,
`.reasona/log/dev/<plan>/<stage>/ledger.json` under the log workdir.
Every comment that lists entries writes that record — an acceptance's and
a reported-only delta's too, and it survives the merge. It is information
only: it is not the hold, and neither flag below reads it.
There is no switch to turn this off; `--no-merge`
already stops every unit at an open PR for review by hand, and the check
still runs there too (both lists reach the run summary, no comment is
posted, and nothing is held).

A blocked unit has two ways out, resolved by re-running `run-plan` with one
of two flags (`docs/plans/07-contract-gate.md` PR 4):

- **`--accept-plan-change <INDEX>`** — makes the held text PR `<INDEX>`'s
  authoritative contract for this run: Items, `files:`, `depends_on`,
  acceptance criteria and profile all read from the accepted text, not the
  plan this run started with. The unit is reviewed again, and this run
  executes ONLY the named unit(s) — every other unit that has not already
  shipped settles `stopped`, naming the fresh re-run that picks the merged
  plan up once the accepted unit(s) merge. At the merge, the acceptance
  covers the exact delta read: a later edit to the same location, or a
  further Item/criterion added or withdrawn after the acceptance, holds
  the unit again with the fresh list.
- **`--reject-plan-change <INDEX>`** — restores the plan document in PR
  `<INDEX>`'s own worktree from the merge base, commits it, clears the
  hold, and reviews the unit again before resuming it. Unlike accepting,
  this does not restrict the rest of the run.

Neither flag writes a standing acceptance: a plain re-run of a unit still
held is held again. Both take a comma list (`INDEX[,INDEX...]`, like
`--until-pr`), refuse combining with `--restart` (restart discards the
worktree and ledger state a resolution reads), and refuse at startup —
before any dispatch — when the named unit is not actually held, appears
under both flags, does not match any PR unit in the plan, or falls
outside a named `--until-pr` closure. `--reject-plan-change` also refuses
when the unit's worktree is gone (nothing left to restore in);
`--accept-plan-change` also refuses when the held blob cannot be read, its
text does not parse or validate, or carries no unit at that index.

The two ways out PR 3 originally documented still work by hand, as the
manual equivalent of each flag:

- merge the PR on GitHub directly. The held head is the PR's own head, so
  the merge carries the change that was read; a re-run finds the unit
  already merged and continues with its dependents — pulling the base
  branch into the top-level checkout first, since a dependent is otherwise
  scheduled from the plan version the accepted merge just replaced.
- in the unit's worktree, restore the plan document from the base, commit,
  and re-run. The restore clears the hold; whether it also orders a new
  review depends on where the edit was (Background,
  `_manifest_fingerprint()`), so read the PR before letting it merge —
  `--reject-plan-change` makes that review unconditional instead.

## Run options

The same section, the same env prefix, the same five layers — for the
values that are not caps:

```yaml
# <repo>/.reasona/reasona.yml
run_plan:
  base: origin/main
  job: 12               # max PR units at once
  shared_source_job: 3  # of those, units editing one source file
  shared_source_exempt: []  # source paths/globs units share freely
  quiet: false
  dashboard_port: 8765
ship_plan:
  base: origin/main
```

`run_plan: base` is `REASONA_RUN_PLAN_BASE` and `run-plan --base`, exactly
as `run_plan: review_cycles` is `REASONA_RUN_PLAN_REVIEW_CYCLES` and
`--review-cycles`. Caps and options share one section so everything about
one command is in one place.

They differ in one way: an option is **resolved a single time, at
startup**, a cap at every decision. `base` naming a different branch
halfway through a run would not be a tuning change, it would be a
different run.

Two options are the exception, listed in `config_file.LIVE_OPTIONS` and
re-read while the run is under way: `gh_unresolved`, so a watch already
stalled on a broken check can be told to proceed past it, unless the
merge requires that check (`docs/ARCHITECTURE.md` §3.109), and `job`, so concurrency can be
retuned without killing the run.

Flags that select what *this invocation does* rather than what value it
uses — `--restart`, `--skip-dev`, `--until-pr`, `--accept-plan-change`,
`--reject-plan-change` — are deliberately not options. A standing
`restart: true` in a config file is a footgun with no use case, and an
acceptance that outlives the run that granted it (a standing
`accept_plan_change:` an operator forgot was set) is exactly the standing
permission `docs/plans/07-contract-gate.md` PR 4's design refuses.
`no_ship` and `no_merge` are options by that same test: how far a
repository's runs go is a standing property of the repository, not a choice
about one invocation. Both are generated as `store_true` flags, so a
`no_merge: true` in `reasona.yml` is switched off for a single run through
the env layer (`REASONA_RUN_PLAN_NO_MERGE=off`), which outranks the file.

## Everything else in the chain

`ci:` and `dev-profile-map` resolve through the same five layers:

```bash
reasona run-plan docs/plans/x.md \
  --ci-fast "cargo check --workspace" \
  --profile-map "crates/**=rust-dev" --profile-map "services/**/*.py=python-dev"
```

```bash
REASONA_DEV_CI_FAST="cargo check --workspace"
REASONA_DEV_PROFILE_MAP="crates/**=rust-dev,services/**/*.py=python-dev"
```

Both stay **top-level** sections rather than moving under a command:
how to build this repository, and which prompt profile its paths belong
to, are properties of the repository, not of which pipeline is running.
That is why their env vars are `REASONA_DEV_*` — the tool's namespace —
while caps and options are `REASONA_<COMMAND>_*`.

`dev-profile-map` resolves **whole-block**: the first layer with any entry
supplies all of them. Half a mapping from one layer and half from another
is a map nobody wrote.

## Open decisions

A plan's `## Open decisions (human)` section must have every entry
marked `decided: <choice>` before `run-plan` dispatches a single agent — even choosing the printed
default is a decision that must be recorded. `run-plan` refuses to start, listing every undecided
entry, otherwise.

## Running a plan

```bash
reasona run-plan docs/plans/<plan>.md --workdir .
```

`run-plan` validates the plan and dispatches cycle-0 for the first unit
itself before `orchestrate.py` takes over: resolves each unit's profile,
orders by `depends_on`, skips a unit whose dependency didn't ship (rather
than attempting it), and gives every unit its own git worktree from before
cycle-0 even runs. Progress is recorded in a ledger (`reasona/
ledger.py`) as each unit ships, so a re-run after an interruption resumes
at the first not-yet-shipped unit automatically -- no flags needed for the
common case. `--no-ship`/`--no-merge` -- or `no_ship`/`no_merge` under
`run_plan:` in `reasona.yml` -- opt OUT of PR creation and squash-merge
(both on by default -- see the PR caveat above); `--until-pr`/`--skip-dev`
manually override the ledger, and `--restart` discards it for the units
that have not shipped. Design rationale
for each of these choices, plus how a role is dispatched
(`reasona/agent/dispatch.py`), the quality-budget shape, and the
generated-memory design: all in `docs/ARCHITECTURE.md` (§3.37, §3.7,
§3.11, §3.7.7).

## Authoring a plan (`refine-plan`)

`run-plan` above consumes a *finished* plan document. `refine-plan` is how you
get one: a human writes the ideation + skeleton DRAFT (the PRs, their intent,
rough decomposition), and `refine-plan` does the mechanical assurance part --
a one-time pass merges overlapping PRs and maximizes inter-PR parallelism,
then it loops **dev** (revise the plan) ↔ **review** (one or more independent
critics) until every reviewer PASSes, then a **final holistic full-plan
review** catches anything the incremental cycles missed. It enforces the
bundled plan-format rule every cycle and reports the finished plan's PR
execution order (parallel waves) and its open human decisions ranked by
importance.

```bash
reasona refine-plan docs/plans/<plan>.md --workdir <target-repo> \
  --dev claude:opus:high \
  --review claude:opus:high --review codex:gpt-5.6-sol \
  --final-audit claude:opus:high
```

The convergence loop's cap comes from `refine_plan: cycles` (see "Caps and
timeouts" above) and is re-read every cycle, so it can be raised on a
run already going. `--max-cycles N` pins it instead, for operators who want
one run bounded regardless of what the config says.

**Interrupted partway? Run the exact same command again** -- a progress
state (`<target-repo>/.reasona/log/plan/<plan-name>/state.json`) resumes at
the exact `(cycle, phase)` it stopped at, never restarting from the draft.
When `--workdir` is a git repository, the revision itself happens in a
dedicated worktree (`<target-repo>/.worktrees/<plan-name>/_run`). Every
role -- dev and reviewer(s) alike -- dispatches under that worktree (a
single reviewer directly inside it; two or more, each in its own
throwaway worktree branched from it -- see below), never against your
checkout directly, so your own checked-out copy of the plan is not written
to during a run: only a fully converged run copies the finished document
back onto your file, and an interrupted run leaves it exactly as you last
edited it, with the in-progress revision recoverable from the worktree
instead. `--restart` sets that state aside under
`.reasona/log/plan/<plan-name>/restarted/<time>/`, removes the worktree and
reruns everything from scratch (use it when the draft itself changed, or to
review a finished plan again).

A decision you reach while a run is interrupted goes into your own file:
add `decided: <choice>` to the entry, or -- for an entry only the run's copy
has, one it escalated -- add `- [key: <its slug>] decided: <choice>` to your
file's `## Open decisions (human)`, copying the entry's `[key: ...]` NAME
(never its `[sig: ...]` matcher, which only the orchestrator reads), then
re-run. The resume carries the decision into the revision. Any other edit to your file stops the resume
instead of being overwritten on convergence: undo it, or `--restart`. On a
target that is not a git repository, or a git repository where the run
worktree itself failed to create and the run fell back to running in
place, there is no worktree at all -- `dev`'s edits land directly on your
file from the very first cycle, and `docs/INSTALL.md` §7.1 describes the
narrower protection that applies there instead. The finalized plan is
**not staged/committed** -- authoring
the plan is the deliverable; the human (or a later `run-plan`) owns
committing it.

`--review` is repeatable -- each adds one independent reviewer, merged by
`orchestrate.review_all()`. When more than one reviewer is given AND
`--workdir` is a git repository, each reviewer dispatches inside its own
throwaway git worktree (removed after the dispatch completes). Role flags
follow `flag > env var (REASONA_PLAN_*) > project config > global config >
default`, the same priority chain `run-plan` uses, resolved against
`plan-models:` in `.reasona/reasona.yml` (`run-plan`'s own roles use
`dev-models:` -- see Config file below). **Independence matters**: keep at
least one reviewer on a different vendor than `--dev`; a same-vendor run
prints a one-line WARNING rather than failing.

Role prompts (`review`/`consolidate`/`dev_fix`/`final_review`) resolve
through the same two-layer-then-packaged chain `run-plan`'s own prompts use,
under a separate default profile (`default-plan`, not `run-plan`'s own
`python-dev`) so the two tools' same-named `review` role never collide:

```
<workdir>/.reasona/prompts/<profile>/<role>.md         project-local
~/.reasona/prompts/<profile>/<role>.md                 global
reasona/plan/reference/prompts/<profile>/<role>.md packaged default
```

The profile is `--profile NAME` > `REASONA_PLAN_PROFILE` > `plan-profile:`
in `.reasona/reasona.yml` > the global file > `default-plan`, for
`refine-plan` and `make-prd` alike. `default-plan` is the only one packaged
and assumes no language. A profile of your own is a directory in either
writable layer holding all six `refine-plan` prompts (the four above plus
`confirm_regression` and `final_confirm_regression`), and `reformat` for
`make-prd`: a role it lacks is never taken from `default-plan`, so the run
aborts at startup naming the paths it searched.

`refine-plan`'s internal role labels are `dev` and `plan_reviewer` (NOT
`reviewer` -- that name is `run-plan`'s own review role; see
`docs/ARCHITECTURE.md` Appendix A for why sharing it would be unsafe).
Config file:

```yaml
# <target-repo>/.reasona/reasona.yml
plan-models:
  dev: claude:opus:high
  review: claude:opus:high
  final_audit: claude:opus:high
```

`plan-models:` is read again at the top of every cycle, so an edit moves a role to another model from the
next cycle of a run already going (docs/ARCHITECTURE.md §3.380).

## Calibrating the teardown reports (`calibrate-report`)

`run-plan` ends with two advisory reports (`reasona/plan_report.py`): names a
plan promised that the repository does not contain, and source or CI workflow
files a unit changed without declaring them. `calibrate-report` measures how noisy both
are on a repository's finished plans, and only reads:

```bash
reasona calibrate-report --workdir <target-repo> [--plans docs/plans]
```

It checks every plan against today's tree and splits each absent name by
history -- present but unsearched, gone since, only its last segment, never
written -- then replays every shipped unit under `.reasona/log/dev/` against
the files its PR changed (`gh` must be logged in). `docs/ARCHITECTURE.md`
§3.127 records what one target repository measured.

## Reformatting an existing PRD (`make-prd`)

`refine-plan` authors a plan. When one already exists -- decomposed into PRs,
but in a free-form shape `run-plan` cannot parse -- `make-prd` rewrites it
into the strict format and keeps every PR as it is: nothing merged, split or
invented.

```bash
reasona make-prd <free-form-prd.md> --workdir <target-repo> --out docs/plans
```

One dispatch of `refine-plan`'s dev model (`--dev`, `REASONA_PLAN_DEV_MODEL`,
`plan-models.dev`) writes the result into a staging directory under
`.reasona/log/prd/<source>/` and reports how many PRs the source has. The
file must then parse, pass `refine-plan`'s format gate, and carry exactly that
many PRs; a failure goes back to the dev, up to `refine_plan: format_fixes`
times. Only a file that passes lands in `--out` (default: cwd), never over an
existing one. The source is never edited, and a dispatch that changes
anything else in the repository fails the run without being reverted.
`--scope <focus>` reformats one slice of the source.

## Shipping a plan document (`ship-plan`)

`refine-plan` converges a document; it does not put it on `main`. Once a
plan's reviewers agree (any `## Open decisions (human)` a person still owns
notwithstanding), `ship-plan` is the step that opens the issue, the PR, and
squash-merges it -- `run-plan`'s own ship path (`gh-pr` -> `gh-review` ->
squash-merge), reassembled for a document instead of a code unit:

```bash
reasona ship-plan docs/plans/<plan>.md --workdir <target-repo>
reasona ship-plan docs/plans/<plan>.md --workdir <target-repo> --no-merge  # open the PR, stop before merging
```

Merging runs by default, matching `run-plan`'s own convention -- `--no-merge`,
or `ship_plan: no_merge: true` in `reasona.yml`, opts out and stops at the
open PR. The CI/bot-watch stall budget comes from
`ship_plan: gh_review_max_wait_s` and is re-read on every poll, so it can
be raised on a watch already stalled; `--gh-review-max-wait` pins it for the
run instead, the same meaning `run-plan --gh-review-max-wait` has. `--dev` selects the model for
the one role `ship-plan` ever dispatches: fixing a CI/bot finding
`gh-review`'s watch loop picks up, run as the `doc` kind (edit exactly the
one named document, commit nothing itself outside it). Omitting `--dev`
falls through the same priority chain as every other role -- env var
(`REASONA_DEV_DEV_MODEL`, see "Environment variables" above) > project
`.reasona/reasona.yml` > global `~/.reasona/reasona.yml` > hardcoded
default.

The branch is `issue/<N>-<slug>`, the same shape `run-plan` uses — a repo
that enforces a branch-name rule in CI accepts both paths identically. It
is created under a working name and renamed once the issue exists, always
before the first push, because this command creates nothing on GitHub
until the local commit has passed its scope guard.

`--restart` drops this document's ship ledger and starts over with a fresh
issue, branch and PR. Use it when the recorded PR no longer exists or was
closed — a plain re-run would otherwise find the same dead PR every time.
It also tears the ship worktree below down and deletes its local branch
unconditionally, discarding any unpushed commit sitting there. Nothing on
GitHub is touched: whatever the ledger pointed at stays where it is.

Only the ONE plan file named on the command line is ever staged or
committed -- every other untracked file in the target repository (an
ordinary state while another plan is mid-draft) is left alone, and the
command refuses outright if a NON-MARKDOWN path is modified, or a markdown
change outside `docs/plans/` is already COMMITTED, when it starts. The one
exception is its own `.reasona/` runtime-state root (ledger, fix-role raw
output/log, and its own `draft.orig.md`/`operator.pre-copyback.md`
baselines), excluded from that check so the command's own writes never
trip it. `ship-plan` commits, pushes and merges inside its own disposable
ship worktree (`.worktrees/<plan-name>/_ship`, the same mechanism
`refine-plan`'s own run worktree uses) rather than `--workdir`'s own checkout:
`HEAD` and the checked-out branch there never move, and the ONLY repository
content this command ever writes to it is the plan file itself, once, on
the merged path's own delivery step (below) -- and it interrupts cleanly: a
plain re-run of the same command resumes from wherever an earlier attempt
left off (the ledger under `.reasona/log/dev/<plan-name>/ship-plan/` names
the branch, the issue and the PR it already created). The finished document
is delivered back over your own copy once the merge lands, and the worktree
removed; on a `--no-merge` stop or any failure the worktree is kept instead,
with its path in the result, so you can inspect what shipped or resume it
with a plain re-run. See `docs/ARCHITECTURE.md`'s own section on `ship-plan`
for why it does not reuse `gh_pr.run_gh_pr()` whole and what it deliberately
leaves for a human (review/scan cycles, acceptance criteria -- `refine-plan`
and a person already own those).

A merged run also tries to fast-forward your own local base branch (`main`)
to what it just shipped, best-effort: it declines when that branch is
checked out with an uncommitted change, the same as it always does while
you have work of your own in progress -- unless every uncommitted file
already holds exactly what the branch is moving to (the document itself,
delivered into your checkout), which it clears first. If you see the merge succeed but
your local `main` stay behind, run `git pull --ff-only` once your own tree
is clean.

## License

BSD 3-Clause. See `LICENSE`.
