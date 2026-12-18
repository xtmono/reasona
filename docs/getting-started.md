# Getting started

Install reasona, check the setup, and run a one-unit plan end to end.

## Requirements

| Item | Requirement | Check |
|---|---|---|
| Python | 3.12 or newer | `python3 --version` |
| `git` | any recent version | `git --version` |
| Agent CLI | at least one of `claude`, `codex`, `agy`, `cursor`, `opencode`, `omp`, `ocr`, installed and logged in. reasona runs it exactly as you would by hand | run the CLI once yourself |
| `gh` CLI | needed to open and merge PRs. Not needed with `--no-ship` | `gh auth status` |

## Install

With [uv](https://docs.astral.sh/uv/):

```bash
uv tool install git+https://github.com/xtmono/reasona
reasona --version
```

From a local clone:

```bash
git clone https://github.com/xtmono/reasona
cd reasona
uv tool install .        # or: pip install .
```

For development, `uv pip install -e ".[test]"` installs the checkout in editable mode with the test tools.

## Configure (optional)

reasona runs without a config file. To choose the model of each role, copy the template:

```bash
mkdir -p ~/.reasona
cp reasona.yml.example ~/.reasona/reasona.yml
```

The template lists every setting with its default. Edit the `dev-models:` block to
change which agent and model plays `dev`, `review` and the other roles. A repository can
override the global file with its own `.reasona/reasona.yml`. See
[configuration](configuration.md).

## Check the setup

Run from any git repository (the target):

```bash
reasona prompts --workdir .                                # lists the prompt profiles
reasona compile-plan docs/plans/<plan>.md --workdir .      # parses and validates a plan
```

`compile-plan` dispatches nothing. It prints `plan valid: N unit(s)` or the first error.

## Run a first plan

A plan is a Markdown file with a YAML manifest of PR units and one prose section per
unit. [`examples/hello-plan.md`](examples/hello-plan.md) is a complete one-unit plan.

1. Copy it into the target repository: `cp docs/examples/hello-plan.md <target>/docs/plans/hello.md`.
2. Validate it: `reasona compile-plan docs/plans/hello.md --workdir <target>`.
3. Run it without opening a PR: `reasona run-plan docs/plans/hello.md --workdir <target> --no-ship`.

`run-plan` creates a git worktree for the unit under `<target>/.worktrees/`, lets the
`dev` role write the code, reviews and scans it, and stops at the verdict.
Logs are in `<target>/.reasona/log/`.

To open the PR and merge it after CI passes, drop `--no-ship`. Opening a PR and
squash-merging it change the repository's real GitHub state, so use `--no-merge` to
stop at an open PR.

If a run stops (network failure, killed process), run the same command again. It resumes
where it stopped.

## Teach your coding agent the plan format

reasona reads the plan format from its own package. A coding agent you draft plans with does not. Point
the agent at the same file, so a plan it writes passes `compile-plan` the first time. Find the file in
your install:

```bash
PKG=$("$(head -1 "$(command -v reasona)" | cut -c3-)" -c \
  'import reasona.plan, os; print(os.path.dirname(reasona.plan.__file__))')
echo "$PKG/reference/plan-format.md"
```

Link the file into the agent's rules directory, then import it from the agent's global instructions
file. A file in the rules directory is not read until that file imports it.

**Claude Code.** Link the file, then add `@rules/plan-format.md` as a line of `~/.claude/CLAUDE.md`:

```bash
mkdir -p ~/.claude/rules
ln -sfn "$PKG/reference/plan-format.md" ~/.claude/rules/plan-format.md
grep -qx '@rules/plan-format.md' ~/.claude/CLAUDE.md 2>/dev/null \
  || echo '@rules/plan-format.md' >> ~/.claude/CLAUDE.md
```

**Codex.** The same, with `~/.codex/AGENTS.md`:

```bash
mkdir -p ~/.codex/rules
ln -sfn "$PKG/reference/plan-format.md" ~/.codex/rules/plan-format.md
grep -qx '@rules/plan-format.md' ~/.codex/AGENTS.md 2>/dev/null \
  || echo '@rules/plan-format.md' >> ~/.codex/AGENTS.md
```

Link the file; do not copy it. The format changes with reasona, and a copy keeps the old rules.

## Use from Claude Code or Codex (optional)

`skills/reasona/` is an agent skill. It drives the pipeline from a chat session: it launches each
stage in `tmux`, triages a stalled run, and reports when a run ends or needs you. Link it into your
agent's skills directory:

```bash
git clone https://github.com/xtmono/reasona
ln -s "$PWD/reasona/skills/reasona" ~/.claude/skills/reasona   # Claude Code
ln -s "$PWD/reasona/skills/reasona" ~/.codex/skills/reasona    # Codex
```

A few steps name Claude Code tools (`ScheduleWakeup`, `PushNotification`). Under Codex, use its own
equivalent or skip the step.

Then ask the agent to run a plan, or type `/reasona run-plan docs/plans/<plan>.md` in Claude Code. The
skill reads the plan format through `~/.claude/rules/plan-format.md`, the link made in the section
above.

## Next steps

- Write your own plans: [usage](usage.md#authoring-a-plan-refine-plan) and
  `reasona/plan/reference/plan-format.md` (the plan format).
- Stop, resume and bound a run: [usage](usage.md).
- Tune models, caps and gates: [configuration](configuration.md),
  [caps and timeouts](caps-and-timeouts.md), [gates and hooks](gates-and-hooks.md).
- All commands: [CLI reference](cli.md).
