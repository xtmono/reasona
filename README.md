# reasona

A deterministic pipeline that turns a plan document into merged pull requests, using
the AI coding agents you already have (`claude`, `codex`, `agy`, `cursor`, `opencode`,
`omp`, `ocr`).

You write a plan: a list of PR units with dependencies, files and acceptance
criteria. reasona takes each unit through its own git worktree: **develop → review →
scan → ship**. Every step is a plain CLI process. No model decides whether a unit
ships. A Python driver decides, from the findings the reviewers return.

## Quick start

Needs Python 3.12+, `git`, `gh` (logged in), and one agent CLI you have logged in to.

```bash
uv tool install git+https://github.com/xtmono/reasona

git clone https://github.com/xtmono/reasona
cp -R reasona/examples/python ~/reasona-demo && cd ~/reasona-demo
git init -b main && git add -A && git commit -m "Initial commit"
gh repo create reasona-demo --private --source . --push
reasona run-plan docs/plans/hello-plan.md --workdir . --no-ship
```

The sample plan has two PR units: a `slugify` function, then a command that uses it. reasona
writes, reviews and scans each one, and `--no-ship` stops before opening PRs. Samples for
[twelve languages](examples/README.md) work the same way: Python, Node.js, Java,
Kotlin, C#, C/C++, Go, Rust, PHP, Ruby, Swift and Elixir.

Next: [Getting started](docs/getting-started.md) puts reasona on your own repository in four steps.

## How it works

```
plan ──▶ compile-plan ──▶ run-plan, per unit:  develop → review → scan → PR → CI → merge
          (validate)          ▲
draft ──▶ refine-plan ──▶ ship-plan (merges the plan document)
```

- **A finding contract.** Disposition and severity are separate. A `MUST_FIX` carries evidence or
  is not counted.
- **Bounded fixes.** A recheck reviews only the narrowed scope. A defect that survives a fix gets
  one escalation to a stronger model, then the unit fails.
- **Resumable.** Run the same command again after a crash. Finished work is skipped.
- **Any agent, any mix.** Each role (`dev`, `review`, `bugbot`, ...) names its own
  `agent:model:effort`. Several reviewers can run side by side.

## Operating a run

| Task | Command |
|---|---|
| Watch | `tail -f .reasona/log/dev/<plan>/run.log` or `reasona dashboard <plan> --workdir .` |
| Resume after a crash | the same `run-plan` command again |
| Stop gracefully | `reasona stop <plan> --workdir .` |
| Open PRs but do not merge | `run-plan ... --no-merge` |

## Documentation

| Read | For |
|---|---|
| [Getting started](docs/getting-started.md) | Install, a sample run, your own repository |
| [Examples](examples/README.md) | Samples in twelve languages; the config template |
| [Usage](docs/usage.md) | Authoring, shipping, stopping and bounding runs |
| [Configuration](docs/configuration.md) | Models per role, profiles, settings |
| [CLI reference](docs/cli.md) | Commands and flags |
| [Architecture](docs/ARCHITECTURE.md) and [decision records](docs/decisions/README.md) | How and why it is built this way |
| [Contributing](CONTRIBUTING.md) | Issues, commits, pull requests |

## Development

```bash
uv pip install -e ".[test]"
python -m pytest -q -n auto
```

## License

BSD 3-Clause. See [LICENSE](LICENSE).
