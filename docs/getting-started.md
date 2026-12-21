# Getting started

Install reasona, run a sample, then use it on your own repository.

## 1. Install

You need Python 3.12+, `git`, `gh` (logged in: `gh auth status`), and one agent CLI that you have
run and logged in to by hand: `claude`, `codex`, `agy`, `cursor`, `opencode`, `omp` or `ocr`.

```bash
uv tool install git+https://github.com/xtmono/reasona
reasona --version
```

Without [uv](https://docs.astral.sh/uv/): `pip install git+https://github.com/xtmono/reasona`.

## 2. Run a sample

Pick one of the twelve language directories in [`examples/`](../examples/README.md), such as `python`, `java` or `swift`.

```bash
git clone https://github.com/xtmono/reasona
cp -R reasona/examples/python ~/reasona-demo && cd ~/reasona-demo
git init -b main && git add -A && git commit -m "Initial commit"
gh repo create reasona-demo --private --source . --push
reasona run-plan docs/plans/hello-plan.md --workdir . --no-ship
```

reasona develops, reviews and scans the plan's two PR units, each in its own worktree under
`.worktrees/`. `--no-ship` stops before any PR is opened. Progress is in
`.reasona/log/dev/hello-plan/run.log`.

## 3. Use it on your repository

1. **Ignore reasona's directories:**

   ```bash
   printf '.reasona/\n.worktrees/\n' >> .gitignore
   ```

2. **Pick the profile and the local CI gate.** Copy a sample's config and edit it:

   ```yaml
   # .reasona/reasona.yml
   dev-profile: python-dev        # `reasona prompts` lists all twelve
   ci:
     fast: "make test"            # runs after every fix; a failure sends the fix back
   ```

   Every other setting, with its default, is in
   [`examples/reasona.yml.example`](../examples/reasona.yml.example).

3. **Write a plan** in `docs/plans/`. Start from a sample's `docs/plans/hello-plan.md`. Check it:

   ```bash
   reasona compile-plan docs/plans/my-plan.md --workdir .    # plan valid: N unit(s)
   ```

4. **Run it.** A run takes minutes to hours, so start it in `tmux`:

   ```bash
   tmux new-session -d -s my-plan 'reasona run-plan docs/plans/my-plan.md --workdir .'
   ```

   Without `--no-ship`, each unit becomes a PR that is squash-merged after its CI passes.
   `--no-merge` stops at the open PR.

## 4. Operate a run

| Task | Command |
|---|---|
| Watch | `tail -f .reasona/log/dev/<plan>/run.log` |
| Resume after a crash or a kill | the same `run-plan` command again |
| Stop at the next boundary | `reasona stop docs/plans/<plan>.md --workdir .` |
| Start over after changing the plan | `run-plan ... --restart` |

The end of `run.log` holds the result: one `[summary]` block per run.

## 5. Connect your coding agent

Steps 3 and 4 drive reasona from a shell. To drive it from Claude Code or Codex instead, give the
agent the plan format spec and the `reasona` skill:
[Use it from a coding agent](../README.md#use-it-from-a-coding-agent) has the setup for each agent.

## More

- [Usage](usage.md): refine-plan, ship-plan, stopping and bounding runs.
- [Configuration](configuration.md): models per role, global and per-repository settings.
- [CLI reference](cli.md): every command and flag.
