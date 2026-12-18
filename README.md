# reasona

A deterministic pipeline that turns a plan document into merged pull requests, using
the AI coding agents you already have (`claude`, `codex`, `agy`, `cursor`, `opencode`,
`omp`, `ocr`).

You write a plan: a list of PR units with dependencies, files and acceptance
criteria. reasona takes each unit through its own git worktree: **develop → review →
scan → ship**. Every step is a plain CLI process. No model decides whether a unit
ships. A Python driver decides, from the findings the reviewers return.

## Why reasona

- **A finding contract.** Disposition and severity are separate. `INCONCLUSIVE` is
  its own channel, not a code finding. A `MUST_FIX` carries evidence or is not counted.
- **Bounded fixes.** A recheck reviews only the narrowed scope. A defect that survives
  a fix gets one escalation to a stronger model, then the PR fails.
- **Resumable.** Run the same command again after a crash. A ledger skips finished
  work and resumes the interrupted review cycle.
- **Any agent, any mix.** Each role (`dev`, `review`, `bugbot`, ...) names its own
  `agent:model:effort`. Several reviewers can run side by side.
- **Plan authoring included.** `refine-plan` converges a draft into a plan that
  `run-plan` can parse.

## Install

Requires Python 3.12+, `git`, one logged-in agent CLI, and `gh` to open PRs.

```bash
uv tool install git+https://github.com/xtmono/reasona
reasona --version
```

## Quick start

```bash
cd your-repo
reasona compile-plan docs/plans/my-plan.md --workdir .            # validate the plan
reasona run-plan docs/plans/my-plan.md --workdir . --no-ship      # develop, review, scan; no PR
reasona run-plan docs/plans/my-plan.md --workdir .                # the same, then PR and merge
```

A complete example plan is in [`docs/examples/hello-plan.md`](docs/examples/hello-plan.md).
Step by step: [Getting started](docs/getting-started.md).

## Commands

| Command | Purpose |
|---|---|
| `run-plan` | Run every PR unit of a plan through develop, review, scan and ship |
| `refine-plan` | Author and converge a plan document (dev ↔ reviewers ↔ final audit) |
| `ship-plan` | Ship a converged plan document itself as a PR |
| `make-prd` | Rewrite a free-form PRD into the strict plan format |
| `compile-plan` | Validate a plan; dispatches nothing |
| `stop` | Ask a running `run-plan` or `refine-plan` to stop at its next boundary |
| `dashboard` | Local read-only graph of a run's units |
| `cycles-report` | Attribution and budget statistics from past runs |

Flags and examples: [CLI reference](docs/cli.md).

## Documentation

| Read | For |
|---|---|
| [Getting started](docs/getting-started.md) | Install, setup check, first run |
| [Usage](docs/usage.md) | Running, resuming, stopping, authoring and shipping plans |
| [Configuration](docs/configuration.md) | Config files, models, environment |
| [CLI reference](docs/cli.md) | Commands and flags |
| [Agent skill](docs/getting-started.md#use-from-claude-code-or-codex-optional) | Driving the pipeline from Claude Code or Codex |
| [Architecture](docs/ARCHITECTURE.md) | How reasona is built |
| [Decision records](docs/decisions/README.md) | Why each behavior is the way it is |
| [Contributing](CONTRIBUTING.md) | Issues, commits, pull requests |

More configuration pages: [prompt profiles](docs/prompts.md),
[caps and timeouts](docs/caps-and-timeouts.md),
[gates and hooks](docs/gates-and-hooks.md),
[session reuse](docs/session-reuse.md),
[failure contract](docs/failure-contract.md),
[run-log naming](docs/run-log-naming.md).

## Development

```bash
uv pip install -e ".[test]"
python -m pytest -q -n auto
```

## License

BSD 3-Clause. See [LICENSE](LICENSE).
