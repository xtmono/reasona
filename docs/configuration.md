# Configuration

Where reasona reads its settings, and how to set the model of each role.

## Global config — `~/.reasona/`

```bash
mkdir -p ~/.reasona
curl -fsSL https://raw.githubusercontent.com/xtmono/reasona/main/examples/reasona.yml.example \
  -o ~/.reasona/reasona.yml      # or: cp <reasona-clone>/examples/reasona.yml.example ~/.reasona/reasona.yml
```
No prompts copy step -- one profile per supported language ships packaged with the install
([list](prompts.md)). Put a `<profile>/<role>.md` here only to override the packaged
default globally.

### `reasona.yml` — per-role models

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

## Per-repo config (optional) — `<repo>/.reasona/`

Overrides the global layer **per file**.

| Path | Purpose |
|---|---|
| `<repo>/.reasona/reasona.yml` | model / profile / profile mapping |
| `<repo>/.reasona/prompts/<profile>/*.md` | repo-specific prompts (overrides the global layer, which overrides the packaged default) |
| `<repo>/.reasona/prompts/<profile>/fragments.yaml` | rules ADDED to a packaged prompt, which otherwise stays the packaged one: `review_rules`, `bugbot_rules`, `compliance_rules`, `final_audit_rules` |

### Mixed-language repos — per-unit profiles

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

## Auto-generated — do not touch

| Path | Generated by | Nature |
|---|---|---|
| `<repo>/.reasona/acceptance-<stage>.json` | `compile-plan` | the manifest's `acceptance:` |
| `<repo>/.worktrees/<plan>/<stage>/` | `run-plan` | this PR unit's own git worktree (dev-0 through squash-merge/cleanup) |
| `<repo>/.reasona/log/dev/<plan>/<stage>/main-c0-dev-prompt_<model>.txt` | `run-plan` (unless `--skip-dev`) | the exact prompt text dispatched for this unit's cycle-0 |
| `<repo>/.reasona/log/dev/<plan>/<stage>/main-c0-dev-out_<model>.txt` | `run-plan` (unless `--skip-dev`) | this unit's cycle-0 answer, extracted from its log the same way every other dispatch's answer is |
| `<repo>/.reasona/log/dev/<plan>/<stage>/main-c0-dev-log_<model>.log` | `run-plan` (unless `--skip-dev`) | the raw process stream from that dispatch |
| `<repo>/.reasona/log/dev/<plan>/<stage>/ledger.json` | `run-plan` | this PR unit's dev-dispatched flag, review/scan progress, terminal outcome, and PR-url/issue-number hints (resume state) |
| `<repo>/.reasona/log/dev/<plan>/<stage>/<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-prompt_<model>.txt` | `run-plan` | the exact prompt text dispatched for this role — written for every provider, `ocr` included |
| `<repo>/.reasona/log/dev/<plan>/<stage>/<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-out_<model>.txt` | `run-plan` | raw per-role output — see [run-log naming](run-log-naming.md) for the full grammar |
| `<repo>/.reasona/log/dev/<plan>/<stage>/<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-log_<model>.log` | `run-plan` | raw per-role process stream |
| `<repo>/.reasona/cycles.jsonl` | `run-plan` | instrumentation |
| `<repo>/.reasona/memory/*.md` | `run-plan` | generated from `cycles.jsonl` |

## Priority chain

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
| `ship-plan` | `REASONA_DEV_DEV_MODEL` -- same namespace as `run-plan`/`compile-plan` (`_cmd_ship_plan()` resolves through the same `model_config.resolve_all()`), but only the `dev` role: the one role `ship-plan` ever dispatches (see "Shipping a plan document" in [usage](usage.md)) |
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

### An issue per PR (`pr: issue:`)

By default `run-plan` and `ship-plan` open a PR from the branch the work was built on, and the PR body
closes no issue. A repository whose CI requires every PR to name an issue turns the issue path on:

```yaml
# <repo>/.reasona/reasona.yml, or ~/.reasona/reasona.yml
pr:
  issue: true
```

With it on, each PR first gets a GitHub issue (an open one with the same title is reused), its branch is
renamed `issue/<N>-<slug>` before the first push, and its body ends with `Closes #N`. `ship-plan` does
the same for the plan document's PR.

- The project file wins over the global one. Absent from both, the path is off.
- The value is `true` or `false`. Any other value, `"true"` and `1` included, stops the command with an
  error naming the file.
- Read from the files only: no flag or environment variable sets it.
- The setting decides, not the ledger: a unit resumed with the path off ignores an issue an earlier run
  recorded and opens its PR from the branch it stands on, with a body that closes nothing. A PR the
  earlier run already opened is reused with its body as it is.

See docs/ARCHITECTURE.md §3.395.

### PR and issue format (`pr: template:`, `pr: language:`, `pr: title:`)

A PR that `run-plan` or `ship-plan` opens follows the target repository's own PR template. Without
one, the body has four sections: `## Changes`, `## Why we need this`, `## Test`, `## Plan reference`.

```yaml
# <repo>/.reasona/reasona.yml, or ~/.reasona/reasona.yml
pr:
  language: ko                                    # default: en
  template: .github/PULL_REQUEST_TEMPLATE/reasona.md   # default: discovered, see below
  title: plain                                    # default: conventional
```

The PR template is read from the repository's base checkout, in this order:

1. `pr.template`, a path relative to the repository. A path that names no file stops the command with
   an error naming the setting's file.
2. `pull_request_template.md` in `.github/`, then the repository root, then `docs/`. The file name
   is matched case-insensitively, so `.github/PULL_REQUEST_TEMPLATE.md` counts.
3. The one `*.md` file in `.github/PULL_REQUEST_TEMPLATE/`, when the directory holds exactly one.
   With two or more, none is chosen.
4. The built-in four sections.

reasona reads a template as its `## ` sections:

- Each `## ` heading is a required section. The body carries every one, in the template's order.
  `validate_pr_meta()` checks that as `P5`.
- Text above the first `## ` heading (a `# Pull Request` title, an intro) is dropped.
- An HTML comment is guidance. The model that writes the body reads it; the body never carries it.
- A checklist line (`- [ ] …`) is guidance too. No body reasona writes carries a task-list box: an
  unticked box reads as a check nobody ran, and reasona ticks nothing on a reader's behalf. A box in
  the model's text or in a dev-corrected body is dropped, and the item stays as a plain bullet.
- A `Closes #` placeholder is dropped. With `pr.issue` on, reasona writes its own `Closes #N` last.
- Without a `## Plan reference` section, reasona appends one at the end, before `Closes #N`. It holds
  the unit's identity line, ``plan `<stem>` -- PR <n>``, which reasona uses to find the PR again.
- A template without any `## ` heading is not used; the built-in sections are.

With `pr.issue` on, the issue body follows a Markdown issue template from `.github/ISSUE_TEMPLATE/`
(`*.md` with YAML front matter). A `fix` unit takes the first template, by file name, whose `name`
or `labels` mention "bug". Any other unit type takes the first that mentions "feature" or
"enhancement". Failing both, the first template is used. The front matter's `labels` and `title`
are not applied. Issue forms (`*.yml`, `*.yaml`) are not supported. Without a Markdown template, the
issue body has `## Why we need this`, `## Changes` and `## Test`.

One model dispatch writes every section of the PR and its issue from the actual diff. Example: with a
template of `## Summary`, `## Risk` and `## Checklist`, the model writes text for the three sections.
reasona appends `## Plan reference`. A section the model leaves out falls back on its own:

| Section | Text without the model's |
|---|---|
| Named `Changes`, or the template's first section when none is | The unit's plan section |
| Named `Why we need this` | `Implements <unit title>.` |
| Named `Test` | The gates the unit passed |
| `Plan reference` | The identity line (never the model's) |
| Any other | `(none)` |

Headings are matched to these names case-insensitively. The section describing the change is also the
squash commit body.

`pr.language` is the language the model writes in: the PR title's subject, every PR and issue
section, and so the squash commit body. It is free text handed to the model (`en`, `ko`, `Korean`,
`ja`). The default is `en`. An empty or non-text value stops the command with an error. Headings
always come from the template. The fallback text in the table above stays English. Commit messages
the dev roles write are not covered: the target repository's own guide governs them. `ship-plan`
dispatches no model for its document PR, so its text is the deterministic fallback in any language
setting.

`pr.title` is the shape of the PR title, which is also the squash commit subject and the issue title:

| Value | Title | Example |
|---|---|---|
| `conventional` (default) | `<type>: <subject>`, the type from the plan unit's `type:` | `feat: add rayon workspace dependency` |
| `plain` | The subject alone, its first letter upper-cased, in the imperative | `Add rayon workspace dependency` |

Both shapes carry no `#N` prefix, end in no period and fit in 100 display columns. `validate_pr_meta()`
checks the shape as `P2`, `validate_issue_meta()` as `I1`, and the squash guard as `T1`. Under `plain`,
a title opening with a lowercase letter or a type prefix (`feat:`) fails those checks; a `type:` the
model writes anyway is dropped before the PR opens. The document PR of `ship-plan` follows the same
setting (`docs: <subject>`, or the subject alone). Any other value stops the command with an error
naming the file.

All three keys are read from the files only. The project file wins over the global one.

See docs/ARCHITECTURE.md §3.397 and §3.399.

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
uses — `--restart`, `--skip-dev`, `--until-pr`, `--skip-pr`, `--accept-plan-change`,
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
