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

## Use it from a coding agent

The commands above drive reasona from a shell. A coding agent can drive it from a chat session
instead, once it has two files:

| File | What the agent does with it |
|---|---|
| `plan-format.md`, the plan format spec | Writes a plan you describe in chat straight into the format `compile-plan` accepts |
| The `reasona` skill ([`skills/reasona/`](skills/reasona/SKILL.md)) | Runs `refine-plan`, `ship-plan` and `run-plan` in `tmux`, watches the run, and reports when it stops or needs you |

Each agent finds the two files in its own place:

| Agent | Skill directory | How it reads the spec | Calls the skill with |
|---|---|---|---|
| [Claude Code](#claude-code) | `~/.claude/skills/` | `@rules/plan-format.md` import in `~/.claude/CLAUDE.md` | `/reasona` |
| [Codex](#codex) | `~/.codex/skills/` | A sentence in `~/.codex/AGENTS.md` naming its path | `$reasona` |
| [OpenCode](#opencode) | `~/.config/opencode/skills/` (also reads `~/.claude/skills/`) | A sentence in `~/.config/opencode/AGENTS.md` naming its path | A request naming the skill |
| [oh-my-pi](#oh-my-pi) | `~/.omp/agent/skills/` | `@./plan-format.md` import in `~/.omp/agent/AGENTS.md` | `/skill:reasona` |
| [Antigravity CLI](#antigravity-cli) | `~/.gemini/config/skills/` | A sentence in `~/.gemini/GEMINI.md` naming its path | `/reasona` |

### Common setup

The skill needs `tmux`. It lives in the repository, not in the installed package, so link it from a
clone you keep; `git pull` in that clone updates it. `plan-format.md` ships with the package, and
`PKG` is where the installed package keeps it.

```bash
REASONA_SRC=~/src/reasona                 # any directory you keep
git clone https://github.com/xtmono/reasona "$REASONA_SRC"
PKG=$("$(head -1 "$(command -v reasona)" | cut -c3-)" -I -c \
  'import reasona.plan, os; print(os.path.dirname(reasona.plan.__file__))')
```

Then run the section for your agent in the same shell.

### Claude Code

`~/.claude/CLAUDE.md` imports the spec, and the skill goes in `~/.claude/skills/`:

```bash
mkdir -p ~/.claude/rules ~/.claude/skills
ln -sfn "$PKG/reference/plan-format.md" ~/.claude/rules/plan-format.md
grep -qx '@rules/plan-format.md' ~/.claude/CLAUDE.md 2>/dev/null \
  || echo '@rules/plan-format.md' >> ~/.claude/CLAUDE.md
ln -sfn "$REASONA_SRC/skills/reasona" ~/.claude/skills/reasona
```

In a new session, describe the plan you want, or run `/reasona run-plan docs/plans/<plan>.md`.

### Codex

`AGENTS.md` has no import line, so `~/.codex/AGENTS.md` gets a sentence naming the spec, and the
skill goes in `~/.codex/skills/`:

```bash
mkdir -p ~/.codex/skills
ln -sfn "$REASONA_SRC/skills/reasona" ~/.codex/skills/reasona
echo "Before you write or edit a plan under docs/plans/, read $PKG/reference/plan-format.md." \
  >> ~/.codex/AGENTS.md
```

In a new session, describe the plan you want, or ask `$reasona run-plan docs/plans/<plan>.md`.

### OpenCode

OpenCode also reads `~/.claude/skills/`, so skip the link if you set up Claude Code. Its
`AGENTS.md` has no import line, so it gets a sentence naming the spec:

```bash
mkdir -p ~/.config/opencode/skills
ln -sfn "$REASONA_SRC/skills/reasona" ~/.config/opencode/skills/reasona
echo "Before you write or edit a plan under docs/plans/, read $PKG/reference/plan-format.md." \
  >> ~/.config/opencode/AGENTS.md
```

OpenCode reads `~/.claude/CLAUDE.md` only when `~/.config/opencode/AGENTS.md` does not exist; the
command above creates it. `opencode debug skill` lists `reasona` once the link is in place. In a new
session, describe the plan you want, or ask it to use the reasona skill to run
`run-plan docs/plans/<plan>.md`.

### oh-my-pi

oh-my-pi does not read `~/.claude/`. Its `AGENTS.md` expands `@` imports relative to itself:

```bash
mkdir -p ~/.omp/agent/skills
ln -sfn "$REASONA_SRC/skills/reasona" ~/.omp/agent/skills/reasona
ln -sfn "$PKG/reference/plan-format.md" ~/.omp/agent/plan-format.md
grep -qx '@./plan-format.md' ~/.omp/agent/AGENTS.md 2>/dev/null \
  || echo '@./plan-format.md' >> ~/.omp/agent/AGENTS.md
```

In a new session, describe the plan you want, or run `/skill:reasona run-plan docs/plans/<plan>.md`.

### Antigravity CLI

The Antigravity CLI (`agy`) does not read `~/.claude/` either. Its global instruction file is
`~/.gemini/GEMINI.md`, which gets a sentence naming the spec:

```bash
mkdir -p ~/.gemini/config/skills
ln -sfn "$REASONA_SRC/skills/reasona" ~/.gemini/config/skills/reasona
echo "Before you write or edit a plan under docs/plans/, read $PKG/reference/plan-format.md." \
  >> ~/.gemini/GEMINI.md
```

In a new session, describe the plan you want, or run `/reasona run-plan docs/plans/<plan>.md`.
`/skills` lists the skills it found.

### Another agent

An agent that loads `SKILL.md` skills and reads a global instruction file takes the same two steps:
link `$REASONA_SRC/skills/reasona` into its skill directory, and make its instruction file name
`$PKG/reference/plan-format.md`. Documenting one adds a row to the table above and a section like
the ones above. The paths above were read from OpenCode 1.19.6, oh-my-pi 19.4.10 and Antigravity CLI
1.6.1.

If you reinstall reasona under a different Python, repeat the setup: the spec links and the
sentences name the old install's path. Delete the old sentences first.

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
