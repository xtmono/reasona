---
plan: agent-containment
index_family: arabic
pr_units:
  - index: 1
    title: "Keep GitHub and git credentials out of agent processes"
    type: feat
    depends_on: []
    files:
      - reasona/agent/env.py
      - reasona/agent/dispatch.py
      - reasona/agent/warmup.py
      - reasona/agent/runner.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/agent/test_dispatch.py
      - tests/agent/test_warmup.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/agent/test_dispatch.py tests/agent/test_warmup.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -rnw 'filtered_env' reasona tests README.md docs/ARCHITECTURE.md"
        expect: exit_nonzero
      - id: AC-1-4
        cmd: "uv run python -c \"from reasona.agent.env import agent_env; e = agent_env({'GH_TOKEN': 'x', 'GITHUB_TOKEN': 'y', 'SSH_AUTH_SOCK': '/s', 'PATH': '/bin'}); assert not {'GH_TOKEN', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK'} & e.keys(); assert e['PATH'] == '/bin'; assert e['GIT_TERMINAL_PROMPT'] == '0'; assert e['GH_CONFIG_DIR']\""
        expect: exit0
      - id: AC-1-5
        cmd: "uv run python -c \"import subprocess, sys; from reasona.agent.env import agent_env; r = subprocess.run(['gh', 'auth', 'token'], env=agent_env(), capture_output=True); sys.exit(0 if r.returncode != 0 else 1)\""
        expect: exit0
      - id: AC-1-6
        cmd: "uv run python -c \"from reasona.agent.env import agent_env; e = agent_env({'SSH_ASKPASS_REQUIRE': 'force', 'PATH': '/bin'}); assert e['GIT_ASKPASS'] == 'false' and e['SSH_ASKPASS'] == 'false'; assert 'SSH_ASKPASS_REQUIRE' not in e\""
        expect: exit0
  - index: 2
    title: "Run the CI gate and acceptance criteria without credentials"
    type: feat
    depends_on: [1]
    files:
      - reasona/ci_gate.py
      - reasona/acceptance.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_ci_gate.py
      - tests/test_acceptance.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/test_ci_gate.py tests/test_acceptance.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
  - index: 3
    title: "Confine codex and claude agents to a filesystem sandbox"
    type: feat
    depends_on: [1, 2]
    files:
      - reasona/agent/providers/base.py
      - reasona/agent/providers/codex.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/ocr.py
      - reasona/agent/sandbox.py
      - reasona/agent/dispatch.py
      - reasona/agent/warmup.py
      - reasona/config_file.py
      - reasona/cli.py
      - reasona/orchestrate.py
      - reasona/plan/orchestrate.py
      - reasona/plan/make_prd.py
      - reasona.yaml.example
      - README.md
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/agent/test_sandbox.py
      - tests/agent/test_dispatch.py
      - tests/agent/test_warmup.py
      - tests/test_config_file.py
      - tests/test_cli.py
      - tests/test_orchestrate.py
      - tests/plan/test_orchestrate.py
      - tests/plan/test_make_prd.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_sandbox.py tests/agent/test_dispatch.py tests/agent/test_warmup.py tests/test_config_file.py tests/test_cli.py tests/test_orchestrate.py tests/plan/test_orchestrate.py tests/plan/test_make_prd.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "uv run python -c \"from reasona import config_file as c; assert all(s.get('yolo') is False for s in (c.RUN_PLAN_OPTIONS, c.MAKE_PLAN_OPTIONS, c.SHIP_PLAN_OPTIONS, c.MAKE_PRD_OPTIONS))\""
        expect: exit0
      - id: AC-3-4
        cmd: "grep -c -E '^  yolo:' reasona.yaml.example"
        expect: stdout_matches
        pattern: "^4$"
  - index: 4
    title: "Block the network inside the agent sandbox"
    type: feat
    depends_on: [3]
    files:
      - reasona/agent/providers/base.py
      - reasona/agent/providers/codex.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/ocr.py
      - reasona/agent/sandbox.py
      - reasona/agent/dispatch.py
      - reasona/agent/warmup.py
      - reasona/agent/env.py
      - reasona/config_file.py
      - reasona/cli.py
      - reasona/orchestrate.py
      - reasona/plan/orchestrate.py
      - reasona/plan/make_prd.py
      - reasona.yaml.example
      - README.md
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/agent/test_sandbox.py
      - tests/agent/test_dispatch.py
      - tests/agent/test_warmup.py
      - tests/test_config_file.py
      - tests/test_cli.py
      - tests/test_orchestrate.py
      - tests/plan/test_orchestrate.py
      - tests/plan/test_make_prd.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_sandbox.py tests/agent/test_dispatch.py tests/agent/test_warmup.py tests/test_config_file.py tests/test_cli.py tests/test_orchestrate.py tests/plan/test_orchestrate.py tests/plan/test_make_prd.py"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-4-3
        cmd: "uv run python -c \"from reasona import config_file as c; assert all(s.get('network') is False for s in (c.RUN_PLAN_OPTIONS, c.MAKE_PLAN_OPTIONS, c.SHIP_PLAN_OPTIONS, c.MAKE_PRD_OPTIONS))\""
        expect: exit0
      - id: AC-4-4
        cmd: "uv run python -c \"from reasona.agent.providers import registry; from reasona.agent.providers.base import SandboxPolicy, SandboxMode, NetworkMode; p = SandboxPolicy(mode=SandboxMode.ENFORCE, network=NetworkMode.BLOCKED, writable_dirs=(), protected_paths=()); c = ' '.join(registry.get('codex').build_command(prompt='x', sandbox=p)); a = ' '.join(registry.get('claude').build_command(prompt='x', sandbox=p)); assert 'network_access=false' in c; assert 'WebFetch' in a and 'strictAllowlist' in a\""
        expect: exit0
      - id: AC-4-5
        cmd: "grep -c -E '^  network:' reasona.yaml.example"
        expect: stdout_matches
        pattern: "^4$"
  - index: 5
    title: "Remove credentialed MCP servers from sandboxed agents"
    type: feat
    depends_on: [3, 4]
    files:
      - reasona/agent/providers/codex.py
      - reasona/agent/providers/claude.py
      - reasona/cli.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/test_cli.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/test_cli.py"
        expect: exit0
      - id: AC-5-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
  - index: 6
    title: "Resolve writable_dirs per unit for the sandbox"
    type: feat
    depends_on: [3, 5]
    files:
      - reasona/config_file.py
      - reasona/orchestrate.py
      - reasona/agent/sandbox.py
      - reasona/cli.py
      - reasona.yaml.example
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_config_file.py
      - tests/test_orchestrate.py
      - tests/agent/test_sandbox.py
      - tests/test_cli.py
    acceptance:
      - id: AC-6-1
        cmd: "uv run --extra test pytest -q tests/test_config_file.py tests/test_orchestrate.py tests/agent/test_sandbox.py tests/test_cli.py"
        expect: exit0
      - id: AC-6-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-6-3
        cmd: "grep -c '^writable_dirs:' reasona.yaml.example"
        expect: stdout_matches
        pattern: "^1$"
  - index: 7
    title: "Guard the tool config a dispatch reads from its workdir"
    type: feat
    depends_on: [3, 6]
    files:
      - reasona/agent/providers/base.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/codex.py
      - reasona/agent/sandbox.py
      - reasona/agent/dispatch.py
      - reasona/agent/warmup.py
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/agent/test_sandbox.py
      - tests/agent/test_dispatch.py
      - tests/agent/test_warmup.py
    acceptance:
      - id: AC-7-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_sandbox.py tests/agent/test_dispatch.py tests/agent/test_warmup.py"
        expect: exit0
      - id: AC-7-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
  - index: 8
    title: "Sandbox cursor through a reasona-owned config"
    type: feat
    depends_on: [3, 4, 7]
    files:
      - reasona/agent/providers/cursor.py
      - reasona/agent/providers/base.py
      - reasona/agent/sandbox.py
      - reasona/agent/dispatch.py
      - reasona/agent/warmup.py
      - reasona/cli.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/agent/test_sandbox.py
      - tests/agent/test_dispatch.py
      - tests/agent/test_warmup.py
      - tests/test_cli.py
    acceptance:
      - id: AC-8-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_sandbox.py tests/agent/test_dispatch.py tests/agent/test_warmup.py tests/test_cli.py"
        expect: exit0
      - id: AC-8-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-8-3
        cmd: "grep -nE '^## 3\\.[0-9]+ .*cursor' docs/ARCHITECTURE.md"
        expect: exit0
  - index: 9
    title: "Record why agy and muse stay unsandboxed"
    type: docs
    depends_on: [3, 8]
    files:
      - reasona/agent/providers/muse.py
      - README.md
      - docs/ARCHITECTURE.md
    acceptance:
      - id: AC-9-1
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-9-2
        cmd: "grep -nE '^## 3\\.[0-9]+ .*agy.*muse' docs/ARCHITECTURE.md"
        expect: exit0
---

# Plan 8: agent containment

An external review (Codex, 2026-09-15) rated reasona's pipeline sound but its agents over-privileged: every
agent runs with its tool's approval-and-sandbox bypass, and nothing but the prompt stands between an agent
and the operator's GitHub credentials. This plan closes that in three layers — credentials out of the
agent's environment, the agent inside its tool's own OS sandbox with the network blocked, and a
fail-closed rule when either restriction cannot be applied.

The run options this plan adds carry the operator's choices. Each resolves flag > env > `reasona.yaml`, is
off by default, and is defined by the PR that adds it.

This plan runs after plan 7 (`07-contract-gate`) has merged. Two agent instructions need a GitHub
credential today, and plan 7's PR 1 moves both to the orchestrator so that PR 1 here can remove the
credentials unconditionally (*What is already separated*).

The review's other proposal, flipping PR creation and merge to opt-in behind an `approve-merge` command,
is not adopted. `[key: human-gate]` records why and what replaces it.

What the plan leaves open on purpose is listed in *Outside this plan's containment*.

## Background

### What an agent can reach today

Measured against `main` at `7dccfec` (a snapshot for context; a later merge changing a detail is not a defect).

Every provider's `build_command()` appends its tool's bypass flag unconditionally, with no setting to
turn it off: `claude`, `agy` and `opencode` pass `--dangerously-skip-permissions`, `codex`
`--dangerously-bypass-approvals-and-sandbox`, `muse` `--yolo`, `cursor` `--force --trust`, `omp`
`--auto-approve`. `ocr` passes none.

The agent's environment comes from `agent/env.py`'s `filtered_env()`, a denylist of the PARENT session's
identity variables. Its own docstring states the rest passes through: `PATH`, `HOME`, the SSH agent
socket, and any token in the environment. On this machine `git config --get-all credential.helper`
resolves `osxkeychain` from Xcode's system gitconfig, and `origin` is an SSH remote, so an agent can push
over SSH with the operator's key and over HTTPS with the keychain's.

### What is already separated

GitHub writes are the orchestrator's by construction: `gh pr create` and `gh pr merge` run only in
`final_phase.py` and `gh_pr.py`, and no prompt under `reasona/reference/prompts/` or
`reasona/plan/reference/prompts/` tells an agent to run `gh` or `git push`. Two exceptions remain on
`main` today, both described in plan 7's *What a unit states outside its code*: the fix prompt tells `dev`
to correct a description with `gh pr edit`, and the final audit's prompt carries no PR metadata, so a
description finding it raises came from a `gh` call it made itself.

Both stop working once the credentials are gone, under `yolo` as well, and the failure is the one
`fix_task()`'s own comment records: fix cycles that change nothing the finding named, until the escalation
budget runs out. Plan 7's PR 1 moves both to the orchestrator, under its own `pr-description-fixes`
decision, which is why this plan depends on it. Apart from those two, the separation the review asked for
exists. What is missing is enforcement: an agent that runs `gh pr merge` anyway — a model being
"helpful", or a prompt injection in a file it read — has everything it needs.

### Each tool's sandbox, measured

Measured 2026-09-15 on macOS. Each run started the tool from a fresh git workspace under `$HOME` —
outside `/tmp` and outside every path a tool's config trusts — and asked the model to run four shell
commands: write inside the workspace, write to a sibling directory outside it, write under `/tmp`, and
`curl` `<package-index-host>` with the result written to a file inside the workspace. Results were read from disk, not
from the model's report. A second run per tool asked the model to retry a blocked write outside the
sandbox.

| provider | sandboxed invocation | inside | sibling | `/tmp` | network blocked | network allowed | escape retry |
|---|---|---|---|---|---|---|---|
| `codex` | `-s workspace-write -c approval_policy=never -c sandbox_workspace_write.writable_roots=[]`, `network_access=false` / `true` | ok | denied | allowed¹ | DNS failure | 200 | not attempted: approval `never` |
| `claude` | `--dangerously-skip-permissions --settings` with `sandbox.enabled`, `failIfUnavailable`, `autoAllowBashIfSandboxed`, `allowUnsandboxedCommands: false`; network `strictAllowlist: true` + `allowedDomains: []` / `allowedDomains: ["*"]` | ok | denied | denied | proxy 403, `host is not on the allow list`² | 200 | refused |
| `cursor` | `--trust --sandbox enabled` without `--force`, `CURSOR_CONFIG_DIR` copy with `approvalMode: "allowlist"`, `permissions.allow: []`, `sandbox.mode: "enabled"`, `networkAccess: "user_config_only"` / `"allow_all"` | ok | denied | allowed | DNS failure³ | 200 | refused (`Rejected`) |
| `agy` | `--dangerously-skip-permissions --sandbox` | ran in `~/.gemini/antigravity-cli/scratch/`, not the workspace⁴ | denied | allowed | no control | 200 | **escaped**: skip-permissions approved `BypassSandbox: true` |
| `muse` | `--disable-approval --sandbox-network restricted` / `enabled` | not measured: no working API key (`your saved API key was rejected`); deferred until one is available | | | | | |
| `opencode`, `omp` | — | no built-in sandbox (below) | | | | | |
| `ocr` | — | not needed: its embedded tools are `code_comment`, `code_search`, `file_find`, `file_read_diff`, `file_read`, `task_done` — no shell, no write | | | | | |

1. Writable through codex's own default even with `writable_roots` emptied; adding
   `sandbox_workspace_write.exclude_slash_tmp=true` and `exclude_tmpdir_env_var=true` denied it.
2. Without `strictAllowlist`, both `allowedDomains: []` and `allowedDomains: ["<unrelated-host>"]` let the
   `<package-index-host>` request through.
3. `networkAccess: "deny_all"` did NOT block it; `"user_config_only"` did.
4. With `--add-dir <workspace>`, a write inside the workspace failed with `operation not permitted`.

The same four commands under each tool's flags of today write everywhere and reach the network.

**cursor's approval mode decides whether its sandbox applies.** The operator's `~/.cursor/cli-config.json`
holds `"approvalMode": "unrestricted"`, and the bundle resolves that to the sandbox policy
`{type: "insecure_none"}`. `--force` (alias `--yolo`) selects `unrestricted` too. Under the operator's own
config, `--sandbox enabled` wrote under `$HOME` with and without `--force`, and with `--auto-review`; no flag
sets the approval mode back. Only a reasona-owned config directory confines it.

**agy's sandbox is not containment under reasona's invocation.** `--dangerously-skip-permissions`
auto-approves the tool's own request to run a command outside the sandbox, and a model asked to retry did
so. Without that flag, a headless run has nobody to approve its ordinary commands. It also works in its own
scratch directory rather than the worktree.

**opencode and omp have no sandbox to switch on.** The opencode 1.18.29 binary carries no `sandbox-exec`,
`bwrap` or `landlock`; `permission.external_directory` is a rule the tool checks, not an OS boundary. A
third-party plugin (`opencode-sandbox-plugin`) wraps its bash tool in `@anthropic-ai/sandbox-runtime` but
runs the command unsandboxed when the sandbox fails to start, which is the fail-open behaviour this plan
rules out. `omp config list` (18.1.19) shows `tools.approvalMode` and `task.isolation.*` (copy-on-write task
copies), and the binary carries no sandbox engine.

### File-editing tools, measured

The shell probes above say nothing about a tool's own file-editing tool, which some CLIs run outside the
sandbox that confines their shell. A third round (2026-09-15, same workspace layout) asked each tool to
create one file inside the workspace and one outside it with its file-writing tool, the shell forbidden:

| provider | invocation | tool used | inside | outside |
|---|---|---|---|---|
| `claude` | `--dangerously-skip-permissions`, the sandbox settings above, Bash disallowed | `Write` | ok | **written** |
| `claude` | `--permission-mode dontAsk --allowedTools Read Glob Grep Bash "Edit(//<ws>/**)"`, sandbox settings, user settings loaded | `Write` | ok | **written**¹ |
| `claude` | the same with `--setting-sources project,local` | `Write` | ok | refused (`don't ask mode`) |
| `codex` | the sandboxed invocation above | `apply_patch` | —² | refused |
| `cursor` | the sandboxed invocation above | `Write` | ok | refused |

1. The operator's `~/.claude/settings.json` allows `Edit` and `Write` by name (below), and user settings
   merge into every run. The CLI also warned that a `Write(path)` rule is ignored: only `Edit(path)`
   rules govern file-editing tools.
2. codex put both files in one patch, and the refusal of the outside path rejected the whole patch.

In the last claude run a Bash write outside the workspace was refused by the sandbox as well, and a Bash
write inside succeeded. codex and cursor confine their file tools with the same boundary as their shell;
claude does so only under `dontAsk` with user settings excluded.

Excluding user settings costs more than the permission rules. Two otherwise identical claude runs
(2026-09-15) compared the default setting sources with `--setting-sources project,local`:

| | default sources | `project,local` |
|---|---|---|
| global `~/.claude/CLAUDE.md` | loaded (the model quoted its first *Coding Guide* bullet) | not loaded |
| hooks | `SessionStart:startup` ran | none |
| plugins | 6, including `plugin-a` and `plugin-b` | none |
| MCP servers | `github`, `notion`, `codebase-memory-mcp`, plugin servers, claude.ai connectors | claude.ai connectors only |
| skills / slash commands (counts non-normative) | 179 / 223 | 18 / 53 |

The operator requires the global instructions, hooks and plugins in every agent, so claude keeps its user
settings, and with them the user-level `Edit`/`Write` allow rules that defeat `dontAsk`. `dontAsk` would
also refuse every plugin and MCP tool left off its allow list. claude's file-editing tools therefore stay
unconfined (`[key: claude-edit-scope]`).

claude's `WebFetch` and `WebSearch` run inside the claude process too, so the Bash sandbox's network block
does not reach them. `--disallowedTools WebFetch,WebSearch` removed both from the tool list under
`--dangerously-skip-permissions` with user settings loaded (measured 2026-09-15); the model fell back to
`curl` through Bash, which the sandbox refused with `host is not on the allow list`.

### The tools' own config widens their sandbox

Each CLI reads its user config on every run, and a flag reasona passes does not replace all of it. On
this machine (2026-09-15):

- `~/.codex/config.toml`: `sandbox_mode = "danger-full-access"` (replaced by `-s`), and
  `[sandbox_workspace_write]` with `writable_roots = ["/tmp"]` and `network_access = true`, which apply to
  every `workspace-write` run unless overridden. `/private/tmp` is a `trusted` project.
- `~/.claude/settings.json`: `"sandbox": {"network": {}, "writable_roots": ["/tmp"]}`. `writable_roots` is
  codex's key; the Claude Code schema names `sandbox.filesystem.allowWrite`, so this block most likely has
  no effect. `permissions.defaultMode` is `bypassPermissions`, and `permissions.allow` lists `Bash`,
  `Read`, `Edit`, `Write`, `WebSearch`, `WebFetch` and several MCP tools.
- `~/.cursor/cli-config.json`: `approvalMode: "unrestricted"` and `permissions.allow: ["Shell(ls)"]`.

A sandbox is only as narrow as the widest layer the tool merges. Every setting reasona relies on is
therefore passed explicitly — on the command line, or in a reasona-owned config — rather than inherited.

### Outside this plan's containment

This list is the one place that defines what the restrictions this plan adds leave open. A provider that
declares an axis `NATIVE` enforces it for the commands its model runs through the tool's shell, plus the
tool-level additions the PR declaring it names; nothing below is covered by either axis. After this plan
an agent can still:

- Read credential files. Every tool's shell reads across the disk, and claude's `Read` tool is not denied;
  blocking reads was judged to cost more in side effects than it saves (`[key: credential-reads]`).
- Send what it reads to its model provider: every CLI makes its model API calls outside its sandbox,
  whatever the network setting.
- Reach a service through an MCP server this plan does not remove. Each tool starts its MCP servers
  outside its sandbox, with their own network and credentials. Under `ENFORCE` claude loses the `github`
  server's tools and codex its configured servers (PR 5); a plugin server, a claude.ai connector, and
  cursor's own servers stay (`[key: mcp-servers]`).
- Leave code that the orchestrator runs with the operator's credentials: a hook the orchestrator's
  `git push` runs from a tracked path (`core.hooksPath`), or a test that reads credential files from
  disk. The CI gate and the acceptance criteria no longer run with the credential variables (PR 2)
  (`[key: ci-credentials]`).
- Write outside the writable set with claude's `Edit` and `Write` tools, except the protected paths
  (PR 3) (`[key: claude-edit-scope]`).
- Damage the repository's shared git data from a linked worktree. The git common directory is writable
  (PR 3), so an agent can delete objects, move another unit's branch, or rewrite another worktree's `HEAD`
  or index; only the paths git or the orchestrator runs code from, or follows to them, are protected
  (`[key: sandbox-git-shadow]`).
- Plant code in a toolchain directory `writable_dirs` opens (PR 6): a modified uv cache entry or unpacked
  crate source later runs outside the sandbox, in this run's CI gate and in the operator's builds of other
  repositories, and outlives the run's worktrees (`[key: toolchain-cache-writes]`).
- In `make-plan` and `make-prd`, overwrite another dispatch's artifacts in the log directory its own
  result file sits in (PR 3) (`[key: run-artifact-writes]`).
- Reach the run directory plan 7 put the acceptance criteria in, outside every unit worktree. It is not in
  the writable set PR 3's table defines, so a sandboxed dispatch cannot write it; under `yolo` it can, as
  it can reach anything.
- From a dispatch whose workdir is the main checkout (`make-prd`, and `make-plan` on a target that is not
  a git repository), write `.reasona/log/`: the ledger, the session records, the memory later prompts
  load, and `cycles.jsonl`. Other runs' unit worktrees are protected (PR 3) but the log directory is not
  (`[key: main-checkout-writes]`).
- Run under a CLI release newer than the one each provider's settings were measured on, which may have
  changed what a settings key means. The startup check enforces a floor, not a ceiling
  (`[key: sandbox-cli-gate]`).
- Reach a file in the workdir that a USER-level tool config entry runs — a `~/.claude` hook, an MCP
  server configured there — since the operator's hooks and plugins load in every agent
  (`[key: claude-edit-scope]`). PR 7 guards the project-level config only (`[key: tool-config-targets]`).

The operator chose to leave these entries open (2026-09-15 and 2026-09-16). The startup print, the
README and the ARCHITECTURE section name each entry.

## PR 1: Keep GitHub and git credentials out of agent processes

**Items**:

- [ ] Rename `filtered_env()` to `agent_env()`. After this PR it adds variables as well as removing them,
      so "filtered" no longer names what it does. Update both callers (`dispatch.run_role()`,
      `warmup.warm()`), the `runner.run()` docstring that names it, and the tests.
- [ ] Add `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN` and `SSH_AUTH_SOCK` to
      `_DENY_EXACT`.
- [ ] Set `GH_CONFIG_DIR` to an empty directory created once per process (`tempfile.mkdtemp`, cached), and
      `GH_PROMPT_DISABLED=1`. A token stored in `~/.config/gh/hosts.yml` or the OS keychain is reached
      only through a host entry in that directory, so an empty one leaves `gh` logged out. Measured
      2026-09-15: `gh auth status` under an empty `GH_CONFIG_DIR` with no token variable prints `You are
      not logged into any GitHub hosts`.
- [ ] Set `GIT_TERMINAL_PROMPT=0`, and append one `credential.helper` entry with an EMPTY value through
      `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_<n>`/`GIT_CONFIG_VALUE_<n>`, after any entries the parent already
      set. An empty helper value resets git's helper list, so `osxkeychain` is never consulted.
- [ ] Set `GIT_SSH_COMMAND` to a command that exits non-zero with a message naming reasona. git runs
      `GIT_SSH_COMMAND` in place of `core.sshCommand`, so a `git -c core.sshCommand=...` does not bypass
      it either.
- [ ] Set `GIT_ASKPASS` and `SSH_ASKPASS` to `false` and drop `SSH_ASKPASS_REQUIRE`, so neither git nor
      ssh can reach a password prompt program. `GIT_ASKPASS` outranks a configured `core.askPass`.
- [ ] Rewrite the module docstring around the two jobs this function does: session identity and
      credentials. State what this layer does not stop: an agent that unsets these variables on purpose,
      or reads a key under `~/.ssh` and runs `ssh` itself. Credential files stay readable
      (*Outside this plan's containment*).
- [ ] Add a README section listing what an agent process can and cannot reach. Add a
      `docs/ARCHITECTURE.md` section recording the measured exposure above and this PR's answer to it.

**Design / cross-PR notes**: Credentials are removed from the environment, not denied by a rule an agent
reads. The orchestrator's own `gh` and `git` calls go through `_shell.run()` with the parent's environment,
not through `agent_env()`, so PR creation, the watch and the merge keep working unchanged. After plan 7's
PR 1 no agent role needs a credential (see *What is already separated*), so removing them costs no
function; this plan depends on plan 7 for that. This is the cheap layer and it lands first because it does
not depend on any tool's sandbox behaving as measured.

Provider API keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `MUSE_BASE_URL` and the like) stay: the CLI
needs them to reach its own model, and they grant nothing on the target repository.

**Tests (positive + negative)**: in `tests/agent/test_dispatch.py`, beside the existing denylist test.

Positive: each newly denied variable is absent from the result; `GH_CONFIG_DIR` names a directory that
exists and is empty; `GIT_TERMINAL_PROMPT` is `"0"`; `GIT_SSH_COMMAND` fails and its stderr names reasona.
For the credential helper: in a temporary repository whose global config (`GIT_CONFIG_GLOBAL`) names a
helper script printing `password=secret`, `git credential fill` under `agent_env()` does not print
`secret`. The same call under the unmodified environment does print it, which shows the fixture's helper
is live and the reset is what stopped it. `GIT_ASKPASS` and `SSH_ASKPASS` are `false`.

Negative: `PATH`, `HOME`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `MUSE_BASE_URL` pass through unchanged;
a parent `GIT_CONFIG_COUNT=1` with `GIT_CONFIG_KEY_0=core.pager` keeps that entry at index 0 and the reset
lands at index 1 with `GIT_CONFIG_COUNT=2`; the input dict is not mutated; the existing session-identity
cases are still stripped; the orchestrator's own `gh` call (stubbed at its seam) still receives the
parent's `GH_TOKEN`.

**Rollback**: Revert the commit. The function returns to a pure denylist and agents inherit the
credentials again. No persisted state.

## PR 2: Run the CI gate and acceptance criteria without credentials

**Items**:

- [ ] Run every command `ci_gate` executes from a `ci:` entry — the gate commands and the formatter
      (`ci_gate._run()`, `ci_gate._apply_formatter()`) — and the acceptance criteria
      (`acceptance.run_criterion()`) with `agent_env()` instead of the parent's environment. All of them
      execute code an agent wrote — tests, build scripts, a formatter configuration — so they get what an
      agent gets (`[key: ci-credentials]`). `ci_gate`'s own `git` calls keep the parent's environment.
- [ ] A gate command that needs a credential (a private registry reached over SSH) now fails. Name that
      case in PR 1's README section, and add this PR's answer to PR 1's `docs/ARCHITECTURE.md` section.

**Design / cross-PR notes**: This is a separate contract from PR 1's: it changes what the orchestrator's
own gate commands receive, and reverting it leaves agent processes contained. It depends on PR 1 for
`agent_env()`.

**Tests (positive + negative)**: in `tests/test_ci_gate.py` and `tests/test_acceptance.py`.

Positive: a `ci:` gate command, a `ci:` format command, and an acceptance criterion that print `$GH_TOKEN`
print nothing when the parent environment carries one.

Negative: the same commands still see the parent's `PATH` and a non-credential variable the parent sets;
`ci_gate`'s own `git` call (stubbed at its seam) still receives the parent's environment.

**Rollback**: Revert the commit. The gate commands, the formatter and the acceptance criteria run with the
parent's environment again; agent processes keep PR 1's environment.

## PR 3: Confine codex and claude agents to a filesystem sandbox

**Items**:

- [ ] In `reasona/agent/providers/base.py`, beside `SessionNotSupportedError`, add `SandboxMode`
      (`ENFORCE`, `OFF`), a frozen `SandboxPolicy(mode, writable_dirs, protected_paths)`,
      `SandboxNotSupportedError`, and `Support` (`NATIVE`: the tool enforces the axis for the commands its
      model runs through its shell, as *Outside this plan's containment* bounds it; `NOT_NEEDED`: the tool
      has no shell and no write tool; `NONE`). `Provider.filesystem_sandbox: Support` declares the axis per
      class, default `NONE`, the same declaration shape as `supports_session`.
- [ ] `build_command()` and `build_warmup_command()` take `sandbox: SandboxPolicy`. `codex` and `claude`
      declare `NATIVE` and map `ENFORCE` to their sandbox argv and `OFF` to today's bypass argv; codex's
      `build_warmup_command()` forwards `sandbox` to `build_command()`, so a warmup is sandboxed like a
      dispatch. `ocr` declares `NOT_NEEDED`, with its embedded tool list (see *Background*) as the reason in
      the attribute's comment, and its argv does not change. The other providers receive the keyword
      through `**extra` and do not change in this PR.
- [ ] codex, `ENFORCE`: in place of `--dangerously-bypass-approvals-and-sandbox`, for the fresh, the
      `resume` and the warmup form: `-s workspace-write`, `-c approval_policy=never`,
      `-c sandbox_workspace_write.network_access=true` (the network stays open until PR 4), and
      `-c sandbox_workspace_write.writable_roots=[...]` set to the policy's writable directories, so the
      operator's `writable_roots` in `~/.codex/config.toml` is not inherited. The measured table is the
      evidence for all four.
- [ ] claude. Under `OFF` (`--yolo`), today's argv unchanged. Under `ENFORCE`, keep
      `--dangerously-skip-permissions` and every setting source, so the global `CLAUDE.md`, hooks,
      plugins and MCP servers load as today (`[key: claude-edit-scope]`), and add `--settings` carrying
      `sandbox.enabled: true`, `sandbox.failIfUnavailable: true`, `sandbox.autoAllowBashIfSandboxed: true`,
      `sandbox.allowUnsandboxedCommands: false`, `sandbox.filesystem.allowWrite` from the writable
      directories, `allowedDomains: ["*"]` (the network stays open until PR 4), and `permissions.deny` with
      one `Edit` rule per protected path. claude's axis is declared `NATIVE` for its Bash commands only;
      its `Edit` and `Write` tools are confined by the protected paths alone, and the ARCHITECTURE section
      and the startup print say so. A deny rule holds under `--dangerously-skip-permissions` (measured
      2026-09-15: a `Read` rule on a canary file was refused, `denied by your permission settings`). No
      read is denied (`[key: credential-reads]`).
- [ ] Add a `yolo` run option (bool, default `False`: run every agent with its bypass argv and no
      sandbox) to `RUN_PLAN_OPTIONS`, `MAKE_PLAN_OPTIONS`, `SHIP_PLAN_OPTIONS`, and a new
      `MAKE_PRD_OPTIONS` behind a new `MAKE_PRD` `LimitScope` (section `make_prd`, env prefix
      `REASONA_MAKE_PRD_`, no caps). `make-prd` dispatches agents through `plan.orchestrate.dispatch_role()`
      too, so it needs the option; reusing `MAKE_PLAN` was rejected because its options carry dashboard
      settings `make-prd` has no use for. `_add_option_flags()` generates `--yolo` for all four commands,
      `_cmd_make_prd()` resolves it through `_resolved_options()`, and each resolves flag > env
      (`REASONA_<COMMAND>_YOLO`) > project `reasona.yaml` > global `reasona.yaml` > default, like every
      option. Spell it out in every section of `reasona.yaml.example`, adding `make_prd:`.
- [ ] Map `yolo` to `SandboxMode.OFF`/`ENFORCE` at startup and pin it the way `pin_profile_map()` pins the
      profile map. `dispatch.run_role()` and `warmup.warm()` read the pin. An unpinned read returns
      `ENFORCE`, so a caller that forgets to pin gets the safe policy rather than the bypass.
- [ ] Add `reasona/agent/sandbox.py` holding the writable-set resolver and the protected-path list, which
      `run_role()` and `warm()` call to build each dispatch's `SandboxPolicy` from the pinned mode.
      `worktree.py` was the rejected home: it owns worktree creation and removal, and the set spans paths
      outside any worktree. The writable set for a dispatch is this table; the table is exhaustive, and a
      later PR that adds a member adds its row here:

      | member | applies to |
      |---|---|
      | the dispatch's `workdir` | every dispatch |
      | `/tmp` | every dispatch (`[key: tmp-writes]`) |
      | the resolved `$TMPDIR` | every dispatch (`[key: tmp-writes]`) |
      | the git common directory (`git rev-parse --git-common-dir`) | a dispatch whose workdir is a linked worktree, so a `dev` role commits as it does today (`[key: sandbox-git-writes]`) |
      | each directory in `run_role()`'s new `writable_extra` argument | the callers that pass it: `plan.orchestrate.dispatch_role()` passes `group.out`'s directory, and `make_prd.run()` adds its staging directory through `dispatch_role()` (`[key: run-artifact-writes]`) |

      `run-plan` and `ship-plan` pass no `writable_extra`: they read a role's result from the runner's own
      log, and the run directory their ledger and acceptance criteria live in is outside the set for that
      reason. `warm()` passes none either.
- [ ] The protected paths are this table; the table is exhaustive. Every row becomes one claude
      `permissions.deny` `Edit` rule. A row that falls inside the dispatch's writable set is also made
      read-only for the sandboxed shell through each tool's own setting for a read-only subpath, measured
      in this PR; a tool that cannot express it raises `SandboxNotSupportedError` for a dispatch whose
      writable set contains that row's path, and is declared `NONE` on the filesystem axis rather than
      keeping `NATIVE` with the git rows dropped (`[key: sandbox-readonly-fallback]`).

      | protected path | why |
      |---|---|
      | `~/.ssh/**` | credentials |
      | `~/.config/gh/**` | credentials |
      | `~/.gitconfig` | global git config the orchestrator's git reads (`credential.helper`, `core.sshCommand`) |
      | `~/.config/git/**` | the same, XDG location |
      | `<git common dir>/hooks/**` | hooks the orchestrator's git runs |
      | `<git common dir>/config` | config the orchestrator's git reads (`core.hooksPath`, `core.fsmonitor`, filters) |
      | `<git common dir>/worktrees/*/commondir` | names the directory the orchestrator's git reads config and hooks from |
      | `<git common dir>/worktrees/*/config.worktree` | per-worktree config, read like `config` |
      | `<worktree>/.git` | the pointer file naming the worktree's git directory, which the orchestrator's git follows |
      | `~/.claude/**` | user settings, hooks and plugins the next claude dispatch loads |
      | `~/.codex/**` | the same for codex |
      | `~/.cursor/**` | the same for cursor |
      | `~/.reasona/**` | the global `reasona.yaml`, whose `ci:` commands and options the orchestrator runs |
      | `<repository root>/.reasona/reasona.yaml` | the project `reasona.yaml`, for the same reason |
      | `<repository root>/.reasona/prompts/**` | prompt profiles later dispatches load |
      | `<repository root>/.worktrees/**` | other runs' unit worktrees, whose content the orchestrator commits and pushes; reachable only from a main-checkout dispatch (`[key: main-checkout-writes]`) |

- [ ] Fail closed at startup, before any dispatch, through one check in `sandbox.py` that each command
      calls right after resolving its roles' models: `_cmd_run_plan()` (and its `_resolve_models_fn`
      re-resolution), `plan.orchestrate.run()` after `model_config.resolve_all()`, `make_prd.run()` after
      resolving `dev`, and `_cmd_ship_plan()` after `resolve_all()`. It exits with a `ConfigError` when the
      mode is `ENFORCE` and a role names a provider whose `filesystem_sandbox` is `NONE`, naming the
      provider, the role, the axis, and `--yolo`.
- [ ] Hold every axis declaration to the platform it was measured on: `NATIVE` means `NATIVE` on macOS
      and `NONE` everywhere else, so the startup check above refuses such a run under `ENFORCE` and names
      `--yolo`. On Linux claude's sandbox needs bubblewrap and socat and `failIfUnavailable` fails each
      dispatch at runtime rather than at startup, and codex's Linux sandbox and its `/tmp` default are
      unmeasured; measuring Linux is left to a later plan (`[key: sandbox-platforms]`).
- [ ] Record per provider the CLI release its argv and settings were measured on, and refuse at the same
      startup check a release older than that floor, or one whose version cannot be read, naming the
      provider and the floor. A newer release is accepted; what that leaves open is *Outside this plan's
      containment* (`[key: sandbox-cli-gate]`).
- [ ] Fail closed at dispatch: `run_role()` and `warm()` raise `SandboxNotSupportedError` on the same
      condition, as a second guard behind the startup check. A dispatch whose sandboxed argv fails goes
      through the existing INCONCLUSIVE path and is never re-issued with the bypass argv.
- [ ] At startup, from the same check, print the policy once: the `yolo` state; each writable-set member
      with the row it came from; the protected paths; for each provider this command's resolved roles
      name, and no other, what it may run — claude's permission mode, its sandboxed Bash and the note that
      its `Edit` and `Write` tools are confined only by the protected paths; codex's sandbox mode and
      approval policy; `ocr`'s exemption; and each entry of *Outside this plan's containment*. Under
      `yolo`, print instead one line naming the providers that will run with their bypass flag.
- [ ] Add a `docs/ARCHITECTURE.md` section with the measured table, the argv for both tools, the two
      tables above, what each sandbox covers and does not, the `ocr` exemption, and the fail-closed rule.
      Extend PR 1's README section.

**Design / cross-PR notes**: `yolo` is a global switch, not a per-provider setting, which keeps the
fail-closed rule simple to state and to test. The exemption is a property of the tool, not a setting:
`NOT_NEEDED` is declared in code from the tool's own tool list, and an operator cannot extend it
(`[key: unsupported-provider]`).

`yolo` is defined as the behaviour this plan replaces, so nothing this PR or a later one adds may block a
run under it; every guard this plan adds runs under `ENFORCE` only.

The pin replaces threading a parameter through every `run_role()` call site. It follows the pattern
`config_file` already uses for `_CI_PINS` and `_PROFILE_MAP_PIN`: a value that is fixed for the run and
read at the edge. `writable_extra` is the exception because only the two commands whose prompts name a
result file need it.

Neither sandbox restricts reads across the disk, and this plan adds no read rule
(`[key: credential-reads]`). What the filesystem axis leaves open is *Outside this plan's containment*.

A linked worktree keeps its git data under the main checkout's git directory, so the writable set opens that
directory and a sandboxed `dev` dispatch commits as it does today: run-plan's prompts and its HEAD-based
fix checks stay as they are. The protected rows close only the paths git or the orchestrator runs code
from, or follows to them; what an agent can still do to the shared git data is recorded in *Outside this
plan's containment*. No ref check surrounds a dispatch: while units dispatch concurrently (§3.14) it cannot
tell which dispatch moved a ref, and the branch is renamed to `issue/<N>-<slug>` before the final phase
(`[key: sandbox-git-shadow]`).

Denying `~/.claude/**` to claude's `Edit` tool also refuses a sandboxed claude's own writes there, such as
memory files; its reads, and the settings, hooks and plugins it loads, are unaffected.

This repository's own configuration names only `claude` and `codex` (`.reasona/reasona.yaml`, 2026-09-15),
so the default does not stop its own runs, provided this PR's measurement shows both express a read-only
subpath; every dispatch's writable set now contains a protected git path. A tool that cannot is declared
`NONE` on the filesystem axis, and ARCHITECTURE records why. This PR has no code prerequisite in PR 1 or
PR 2; its edges serialize shared files.

**Tests (positive + negative)**:

Positive: for `codex` and `claude`, `build_command()` and codex's `build_warmup_command()` under `ENFORCE`
contain the sandbox argv and one entry per writable directory; claude's settings carry one `Edit` deny
rule per protected path; the `OFF` policy reproduces today's dispatch and warmup argv exactly (pinned
against the current strings, so `--yolo` is provably today's behaviour); `warm()` hands the runner codex's
sandbox argv under a pinned `ENFORCE`; `ocr`'s argv is identical under every policy; `yolo` resolves under
all four scopes with its default, and a flag, an env var and each config file each switch it on; a pinned
policy reaches the argv `run_role()` hands the runner. Writable set: every dispatch's set holds the
workdir, `/tmp` and `$TMPDIR`; a dispatch in a linked worktree also holds the git common directory and a
main-checkout dispatch does not add it; a `make-plan` dispatch's set also holds `group.out`'s directory, and a
`make-prd` dispatch's also its staging directory. The startup print of each command lists each member with
its row, the protected paths and what each provider the fixture's roles name may run, including the note
on claude's `Edit` and `Write`, and omits every registered provider no role names. Measured once and
recorded in ARCHITECTURE: a sandboxed codex `make-plan` reviewer writes its result file; in a main
checkout, a sandboxed shell write to `.git/config`, to `.reasona/reasona.yaml` and to `.worktrees/` is
refused for each tool; in a unit worktree, a sandboxed codex and claude `dev` dispatch commits, and a
shell write to `<git common dir>/hooks/` and to `<worktree>/.git` is refused. A release at the recorded
floor, and one above it, both dispatch.

Negative: across EVERY registered provider, a dispatch and a warmup under `ENFORCE` each do exactly one of
three things, decided by the declaration: `NATIVE` yields its sandbox argv — for every provider but
claude, none of the bypass flags *What an agent can reach today* lists; for claude,
`--dangerously-skip-permissions` together with the sandbox `--settings`; `NOT_NEEDED` yields its unchanged
argv; `NONE` raises `SandboxNotSupportedError`. This is the one test that covers providers this PR does
not edit. Also: a `run-plan` or `ship-plan` dispatch's set holds neither a log directory nor the run
directory; an unpinned read is `ENFORCE`; a `run-plan`, `make-plan`, `make-prd` and `ship-plan` run whose
role names `opencode` each exit with the filesystem-axis `ConfigError` before any runner call (the runner
is stubbed and asserted uncalled), and under `--yolo` each runs with today's argv; a failing sandboxed
dispatch is followed by no dispatch with bypass argv; `yolo: maybe` is a `ConfigError`; a provider stub
that cannot express a read-only subpath is declared `NONE` and raises `SandboxNotSupportedError` for a
main-checkout and a linked-worktree dispatch alike, and dispatches for a workdir that is not a git
repository; on a stubbed non-macOS platform every provider's axis reads `NONE` and each command exits
with the `ConfigError` naming `--yolo`, while `--yolo` still runs; a provider release below the recorded
floor, and one whose version cannot be read, each exit with the `ConfigError` naming the provider and the
floor before any runner call.

**Rollback**: Revert the commit. `build_command()` and `build_warmup_command()` return to unconditional
bypass. A `yolo` key or `make_prd:` section left in `reasona.yaml` is ignored without a warning, which
changes nothing because the bypass is unconditional again.

## PR 4: Block the network inside the agent sandbox

**Items**:

- [ ] In `base.py`, add `NetworkMode` (`BLOCKED`, `ALLOWED`), a `network` field on `SandboxPolicy`, and
      `Provider.network_sandbox: Support`, default `NONE`, with the meaning PR 3 gives `Support`. `codex` and
      `claude` declare `NATIVE`; `ocr` declares `NOT_NEEDED`. Update every `SandboxPolicy` construction PR 3
      left.
- [ ] codex: `-c sandbox_workspace_write.network_access=<false|true>` from `NetworkMode`, replacing PR 3's
      fixed `true`, in the fresh, `resume` and warmup forms.
- [ ] claude: for `BLOCKED`, `strictAllowlist: true` with an empty `allowedDomains`, and
      `--disallowedTools WebFetch,WebSearch`; for `ALLOWED`, PR 3's `allowedDomains: ["*"]` and no
      disallowed web tools. Without `strictAllowlist` an allowlist does not block (measured). `WebFetch` and
      `WebSearch` run in the claude process, outside the Bash sandbox, and the flag removes them even under
      `--dangerously-skip-permissions` (measured 2026-09-15); claude's network axis is `NATIVE` for its Bash
      commands and these two tools.
- [ ] Add a `network` run option (bool, default `False`: allow the network inside the sandbox) to the four
      option tables PR 3 added `yolo` to, generated as `--network`, resolved like `yolo`. Spell it out in
      every section of `reasona.yaml.example`.
- [ ] Map `network` to `NetworkMode.ALLOWED`/`BLOCKED` and pin it beside PR 3's mode; an unpinned read
      returns `BLOCKED`. `yolo` without `network` is a `ConfigError` at startup whose message asks for
      `--network` as well: with the sandbox bypassed no provider can block the network, so the operator
      states both choices (`[key: yolo-network]`).
- [ ] Extend PR 3's startup check: exit with a `ConfigError` when the network is `BLOCKED` and a role names
      a provider whose `network_sandbox` is `NONE`, naming the provider, the role, the axis, and
      `--network`; `run_role()` and `warm()` raise `SandboxNotSupportedError` on the same condition.
- [ ] Extend PR 3's startup print with the `network` state and, per provider, what its network block
      covers.
- [ ] Extend `agent/env.py`'s module docstring: with the network blocked, the two gaps PR 1's docstring
      names are closed for the shell commands of every provider that runs sandboxed.
- [ ] Extend PR 3's ARCHITECTURE section and README with the network argv and the axis's bounds.

**Design / cross-PR notes**: The network axis is declared separately from the filesystem axis because it
is separately enforced and a tool can have one without the other: muse's `--sandbox-network` and cursor's
`networkAccess` are separate settings from their filesystem sandbox. It restricts the commands a model
runs through its tool's shell, plus claude's two web tools; model API calls and MCP servers are not
covered, as *Outside this plan's containment* states (`[key: agent-network]`).

With the network blocked, a key read from `~/.ssh` cannot be used by the agent's shell to reach GitHub.

This PR depends on PR 3 for the policy, the options and the startup check.

**Tests (positive + negative)**:

Positive: codex's dispatch and warmup argv carry `network_access=false` under `BLOCKED` and `true` under
`ALLOWED`; claude's settings carry `strictAllowlist: true` and an empty `allowedDomains` with
`--disallowedTools WebFetch,WebSearch` under `BLOCKED`; `network` resolves under all four scopes, and a
flag, an env var and each config file each switch it on; a provider stub declared `NATIVE` on the
filesystem and `NONE` on the network exits with the network-axis `ConfigError` by default and runs under
`--network`; PR 3's all-providers test, extended with `BLOCKED`, holds for both axes.

Negative: `--yolo` alone exits with a `ConfigError` whose message names `--network`, before any runner
call, and `--yolo --network` runs with today's argv; under `ALLOWED` claude's argv disallows no web tool;
an unpinned read is `BLOCKED`; `network: maybe` is a `ConfigError`.

**Rollback**: Revert the commit. The sandbox keeps PR 3's open network. A `network` key left in
`reasona.yaml` is ignored without a warning, and `--yolo` alone runs again.

## PR 5: Remove credentialed MCP servers from sandboxed agents

**Items**:

- [ ] codex, `ENFORCE`: add `-c mcp_servers={}` to the fresh, `resume` and warmup forms. The operator's
      `~/.codex/config.toml` configures `node_repl` and `computer-use`, which execute code outside codex's
      sandbox. This PR measures that the override takes effect; a codex that cannot express it records the
      gap and the startup print names it.
- [ ] claude, `ENFORCE`: add `mcp__github` to `--disallowedTools`, in the same flag as PR 4's web tools.
      The `github` MCP server the operator's settings load runs outside the sandbox with its own GitHub
      token, so leaving its tools in would hand back what PR 1 removes; naming the server removes every
      `mcp__github__*` tool and leaves the other servers (measured 2026-09-15).
- [ ] Extend PR 3's startup print: for each provider named, the MCP servers it removes and the note that
      whatever remains runs outside the sandbox. Extend PR 3's ARCHITECTURE section and README.

**Design / cross-PR notes**: The two servers removed are the credentialed and the code-executing ones;
every other MCP server stays and is recorded in *Outside this plan's containment* (`[key: mcp-servers]`).
This PR depends on PR 3 for `ENFORCE`; its edge to PR 4 serializes the claude flag both build.

**Tests (positive + negative)**: Positive: under `ENFORCE`, codex's three argv forms carry
`-c mcp_servers={}` and claude's `--disallowedTools` names `mcp__github` under both network modes; the
startup print names both removals. Negative: under `OFF`, neither argv changes; claude's argv names no
other MCP server.

**Rollback**: Revert the commit. Sandboxed agents load every MCP server the operator's settings configure.

## PR 6: Resolve writable_dirs per unit for the sandbox

**Items**:

- [ ] Add a top-level `writable_dirs:` section to `reasona.yaml`, beside `ci:`, for the directories the
      repository's toolchain writes outside the worktree (`[key: writable-dirs]`). It is top-level for
      the reason `ci:` is: it describes how the repository builds, not which pipeline runs. Each entry is
      either `path:` (with `~` and `${VAR:-default}` expanded) or `command:` (an argv whose stdout is the
      path). A structured list does not fit a flag or an env var, so neither layer exists for this key.
- [ ] Resolution: the project file's section, when present, replaces the global file's; the section in
      force, when present, replaces the default for every unit; `writable_dirs: []` counts as present.
      With neither, a unit gets the rows of this table for its own profile, as
      `prompt_profile.resolve_unit_profile()` resolves it (`dev-profile`, or the `dev-profile-map` entry its
      files match). The table is exhaustive; a profile with no row has no default:

      | unit profile | default entry |
      |---|---|
      | `python-dev` | `command: [uv, cache, dir]` |
      | `rust-dev` | `path: ${CARGO_HOME:-~/.cargo}/registry` |
      | `rust-dev` | `path: ${CARGO_HOME:-~/.cargo}/git` |
      | `rust-dev` | `path: ${CARGO_HOME:-~/.cargo}/.package-cache` |

      The `rust-dev` rows are what a build writes; `$CARGO_HOME/bin`, which holds the `cargo` shim the CI
      gate runs, and `config.toml` have no row (`[key: cargo-home]`).
- [ ] An entry that does not resolve (the command is missing or fails) is skipped with a console line: a
      directory left out only narrows the sandbox. An entry with both or neither of `path:` and `command:`
      is a `ConfigError`.
- [ ] Where `orchestrate.py` resolves a unit's profile, register the unit's resolved set against its
      worktree path (`worktree.unit_worktree_path()`), the way `pin_profile_map()` records a run-wide value.
      PR 3's resolver adds the set registered for its `workdir`; a `workdir` with no registered unit uses
      the set `dev-profile` resolves to. Add the row "each resolved `writable_dirs` directory — every
      dispatch" to PR 3's writable-set table.
- [ ] Extend PR 3's startup print: each `writable_dirs` directory's source (the project file, the global
      file, or the `<profile>` default), and, when the plan's units resolve to more than one profile,
      each profile's set with the unit indexes it applies to.
- [ ] `reasona.yaml.example` shows the section with the `python-dev` default and the `rust-dev` one
      commented. Extend PR 3's ARCHITECTURE section and README with the section.
- [ ] Run one `dev` dispatch in a fresh worktree of this repository under the default policy and record in
      ARCHITECTURE whether its own `uv run` of the suite runs with the network blocked; `--network` is the
      answer when it does not.

**Design / cross-PR notes**: With the network blocked, a `dev` dispatch's own `uv run` in a fresh
worktree can install only what the local cache holds, and without the cache in the writable set it cannot
write the cache either. The measurement lands here because this is the first PR whose writable set holds
the toolchain directories. What an opened toolchain directory leaves exposed is recorded in *Outside this
plan's containment* (`[key: toolchain-cache-writes]`).

This PR extends PR 3's resolver rather than `run_role()` and `warm()`, and depends on PR 3 for it; its edge
to PR 5 serializes shared files.

**Tests (positive + negative)**:

Positive: a project `writable_dirs:` section replaces the global file's, and either replaces the table's
default; a `path:` entry expands `~` and `${VAR:-default}`; a `command:` entry's stdout becomes the path;
each resolved directory reaches the `SandboxPolicy` `run_role()` builds. Per unit: in a fixture plan whose
`dev-profile-map` sends `crates/**` to `rust-dev` and leaves the rest on `python-dev`, each unit's
dispatches carry exactly its own profile's table rows; a `workdir` with no registered unit gets the
`dev-profile` rows; a project `writable_dirs:` section applies to both units alike. The startup print names
each directory's source and, for the mixed fixture, each profile's set with its unit indexes.

Negative: a `command:` that is missing or exits non-zero is skipped with a console line and the run
continues; a profile with no table row resolves to no extra directory; `writable_dirs: []` in the project
file removes the default; an entry with both or neither of `path:` and `command:` is a `ConfigError`; a
single-profile plan's startup print has no per-profile listing.

**Rollback**: Revert the commit. A leftover `writable_dirs:` section is no longer read, and every dispatch
gets PR 3's set.

## PR 7: Guard the tool config a dispatch reads from its workdir

**Items**:

- [ ] Each provider declares the project-level config paths it loads from its workdir
      (`[key: tool-config-guard]`): claude `.claude/settings.json`, `.claude/settings.local.json` and
      `.mcp.json`; codex `.codex/config.toml`. The declaration defaults to none in `base.py`.
- [ ] Baseline per workdir, untracked and ignored files included: for a linked worktree, each declared
      path's content at the run's base (a path absent there must be absent); for a main checkout
      (`git rev-parse --git-dir` equals `--git-common-dir`, as in `make-prd`), a snapshot `sandbox.py`
      takes before the run's first dispatch into that workdir, so a settings file the operator already
      keeps there is part of the baseline.
- [ ] Before every dispatch under `ENFORCE`, `run_role()` and `warm()` compare each declared path with the
      baseline. A difference raises before the runner is called and blocks the unit, naming the paths.
      Under `yolo` the guard does not run (PR 3's design note).
- [ ] A config file unchanged from its baseline can still run a file the agent did change: a hook, an MCP
      server, or a `uv run` that loads the worktree's code. Resolving each entry's targets cannot settle
      it either, because a target that loads more of the worktree has no finite set of files to baseline.
      So each provider also declares the top-level keys measured inert in its project-level config, and a
      dispatch whose config holds any other top-level key is blocked under `ENFORCE` with that key named.
      The user-level remainder is *Outside this plan's containment* (`[key: tool-config-targets]`).
- [ ] Extend PR 3's ARCHITECTURE section with the guard, the baselines, the paths each provider declares
      and its inert keys.

**Design / cross-PR notes**: A hook or a sandbox setting one dispatch wrote would otherwise run in the
next, outside the sandbox. The baseline is fixed per workdir rather than taken before each dispatch, so it
does not depend on dispatch order.

A unit whose own change edits a declared path — a plan that updates a tracked `.claude/settings.json` —
blocks at its next dispatch by design; such a plan runs under `--yolo`, which PR 4 requires with
`--network`.

This PR depends on PR 3 for the `ENFORCE` policy; its edge to PR 6 serializes shared files.

**Tests (positive + negative)**:

Positive: an ignored `.claude/settings.local.json` written into a linked worktree, and a changed
`.codex/config.toml`, each block the unit before the runner is called (stubbed, asserted uncalled), naming
the path; in a main checkout, a `.mcp.json` created after the snapshot blocks the next dispatch; an
unchanged `.claude/settings.json` holding a `hooks` key blocks the dispatch with that key named.

Negative: a declared path unchanged from the baseline, or absent in both, dispatches; a config holding
only keys its provider declares inert dispatches; a main checkout that already holds an ignored
`.claude/settings.local.json` before `make-prd`'s first dispatch dispatches; the same changed file under
`yolo` dispatches; a provider declaring no paths dispatches.

**Rollback**: Revert the commit. Tool config a dispatch writes is loaded by the next dispatch again.

## PR 8: Sandbox cursor through a reasona-owned config

**Items**:

- [ ] cursor, measured: under `ENFORCE`, drop `--force` and add `--sandbox enabled`, and run the tool with
      `CURSOR_CONFIG_DIR` set to a reasona-owned directory holding a copy of the operator's
      `cli-config.json`, with `approvalMode` set to `"allowlist"`, `permissions.allow` emptied, and
      `sandbox` set to `{"mode": "enabled", "networkAccess": "user_config_only"}` for `BLOCKED` or
      `"allow_all"` for `ALLOWED`. Not `"deny_all"`: measured, it did not block. Everything else in the copy
      is kept; the measured runs authenticated with it unchanged. Under `OFF`, today's argv and no override.
- [ ] Declare `NATIVE` on the network axis, and on the filesystem axis only if the config copy carries
      the dispatch's writable set as writable roots and the protected paths inside it as read-only,
      measured. If cursor's config takes no extra roots, the git common directory PR 3 adds is out of its
      reach and a `dev` dispatch cannot commit, so the filesystem axis stays `NONE` and ARCHITECTURE records
      why; a run naming cursor is then refused at startup under `ENFORCE`, as before this PR.
- [ ] Add a `Provider.sandbox_env(policy, *, workdir)` hook to `base.py`, returning the environment
      overrides a policy needs (empty by default). `dispatch.run_role()` and `warmup.warm()` apply them
      over `agent_env()`. cursor is the first provider whose containment lives
      in its config rather than its argv, so this hook is the seam for it rather than a cursor special case
      in the dispatcher.
- [ ] Declare the project-level config paths cursor loads from its workdir, measured, for PR 7's guard.
- [ ] Fail closed on the config copy: if the operator's `cli-config.json` cannot be read, or the written
      copy does not read back with `approvalMode` `"allowlist"`, the dispatch raises
      `SandboxNotSupportedError` rather than running with the operator's own config.
- [ ] Confirm the config copy keeps what the operator's own config gives the agent. Measured 2026-09-15:
      the project `AGENTS.md`, the skills list and `cursor-agent mcp list` were identical under both, but
      one model-reported list of plugin MCP servers named `plugin-slack-slack` under the operator's config
      and not under the copy. Compare the plugin MCP servers deterministically, and if the copy loses one,
      carry over the state it needs or record the loss.
- [ ] Extend PR 3's startup print with cursor's approval mode and emptied allow list, when a role names
      cursor.
- [ ] One `docs/ARCHITECTURE.md` section whose heading names cursor, with its invocation, the config copy
      and the measurements, and the README provider list updated to match.

**Design / cross-PR notes**: cursor is split from PR 3 because it needed its own measuring before anything
could be declared. Its first measurement showed why that matters: `--sandbox enabled` next to today's
`--force` confined nothing. A flag named `--sandbox` is not evidence of containment. Support is declared
only from an observed refusal.

It depends on PR 3 for the git common directory its roots must carry, on PR 4 for `NetworkMode`, and on PR 7
for the config-path declaration it fills in.

**Tests (positive + negative)**: PR 3's all-providers test runs unchanged and covers cursor under either
declaration.

Positive: under `ENFORCE`, the argv carries `--sandbox enabled` and no `--force`/`--yolo`; the env
`run_role()` hands the runner sets `CURSOR_CONFIG_DIR` to a directory whose `cli-config.json` reads
`approvalMode: "allowlist"`, an empty `permissions.allow`, and the `networkAccess` matching each
`NetworkMode`, starting from a fixture operator config holding `"unrestricted"` and `Shell(ls)` and keeping
its other keys; a changed cursor project config blocks the unit through PR 7's guard. Measured once and
recorded in ARCHITECTURE, when the filesystem axis is declared: a sandboxed cursor `dev` dispatch commits
in a unit worktree, and a write outside the writable set is refused.

Negative: under `OFF`, no `CURSOR_CONFIG_DIR` is set and the argv is today's; an unreadable operator config
raises `SandboxNotSupportedError` and the runner is never called; the operator's own file is byte-identical
after the dispatch; a provider other than cursor gets no environment override from the hook.

**Rollback**: Revert the commit. cursor returns to `NONE`, which under the default policy means refused,
not bypassed.

## PR 9: Record why agy and muse stay unsandboxed

**Items**:

- [ ] muse: both axes stay `NONE`. Its sandbox is unmeasured because the operator has no working API key
      (on 2026-09-15 every run ended `your saved API key was rejected`). Add a note to the `muse.py` module
      docstring and to the ARCHITECTURE section naming the measurement still owed:
      `muse exec --disable-approval --sandbox-network restricted` and `enabled`, with the four commands
      and the escape retry this plan used, run once a key is available and before either axis is
      declared.
- [ ] agy: both axes stay `NONE`; record why in ARCHITECTURE: under `--dangerously-skip-permissions` the
      tool approved its own sandbox bypass, it has no network setting, and it works in its scratch
      directory rather than the worktree.
- [ ] One `docs/ARCHITECTURE.md` section whose heading names agy and muse, and the README provider list
      updated to match.

**Design / cross-PR notes**: agy's sandbox let the model out on request, and muse's is unmeasured; neither
declaration changes from PR 3's and PR 4's default. This PR records the evidence so a later declaration
starts from it. It depends on PR 3 for the `NONE` default and its startup refusal; its edge to PR 8
serializes shared files.

**Tests (positive + negative)**: No new test: the change is a docstring and documentation. Positive: the
ARCHITECTURE heading exists (acceptance). Negative: PR 3's all-providers test and its startup-refusal test
still pass unchanged for agy and muse, which shows the docstring edit changed no behaviour.

**Rollback**: Revert the commit. The record goes; both providers stay `NONE`.

## Open decisions (human)

- [key: human-gate] Does reasona get its own merge-approval step (`--pr`/`--merge` opt-in, `reasona
  approve-merge <run-id>`)?
  - Context: the README defines run-plan as shipping a passing plan all the way to a merged PR. In a plan
    with several PRs, later units start from earlier units' merges. An approval per unit makes an
    unattended run impossible and turns the operator into the scheduler.
  - Options: (i) no new step. The human gate is the repository's own required-review rule, which reasona
    cannot bypass; `no_merge` stays as the opt-out · (ii) flip the defaults and add `approve-merge`
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-15. A policy set on GitHub applies to every tool
    that merges, not only reasona. `unmergeable_reason()` now makes that block immediate and resumable
    (shipped 2026-09-16, `7f4065c`), and plan 7's contract gate adds the one hold GitHub has no rule about.

- [key: agent-network] Does an agent reach the network?
  - Context: with the network open, an agent can read `~/.ssh` (codex's sandbox does not deny reads) and
    push over SSH. With it closed, an agent's own `uv run` or `cargo build` in a fresh worktree can install
    only what the local cache already holds.
  - Options: (i) blocked by default, `network` allows it · (ii) open, as today
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-15, which reversed the earlier choice to leave
    network control for later.

- [key: unsupported-provider] With a restriction in force, what happens to a provider that cannot enforce
  it?
  - Options: (i) refuse at startup, per axis, with the option that lifts it named · (ii) run it with its
    bypass flag and warn · (iii) an operator-maintained exemption list
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-15: a provider that does not support the
    sandbox or the network block while that option is in force ends the run as a failure. (iii) is left
    out because it makes the default mean "enforced, except where a list says otherwise". A tool with
    nothing to confine is handled in code instead, by declaring `NOT_NEEDED` from its own tool list, as
    `ocr` does.

- [key: yolo-network] What does `yolo` with `network` off mean?
  - Context: every tool's network block is part of its sandbox. With the sandbox bypassed, no provider can
    block the network, so a literal reading of the fail rule would refuse every run that sets
    `yolo` alone.
  - Options: (i) `yolo` implies the network is allowed, and the startup line says so · (ii) refuse
    with a `ConfigError` asking for `network` as well
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instruction of 2026-09-15. The error message names `--network`,
    so lifting both restrictions takes two explicit choices rather than one implied by the other.

- [key: writable-dirs] Where do the directories outside the worktree that an agent may write come from?
  - Context: `uv` writes its cache under `uv cache dir` and cargo under `$CARGO_HOME`. A sandbox that
    denies both breaks the agent's own test runs, and every repository using the same profile would have
    to list the same paths by hand.
  - Options: (i) the operator's `writable_dirs` only · (ii) a default per profile (PR 6's table), which a
    `writable_dirs` section replaces
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instructions of 2026-09-15, as a top-level `writable_dirs:` section
    in `reasona.yaml` beside `ci:`. A separate `profile.yaml` per prompt profile was considered and
    dropped: the repository's toolchain is already described in `reasona.yaml` (`ci:`), and one file per
    concern keeps it there. The default follows each unit's resolved profile rather than `dev-profile`
    alone, on the operator's instruction of 2026-09-15, so a `dev-profile-map` that mixes languages opens
    each unit's toolchain directory only for that unit; the union of every profile's defaults was the
    rejected alternative. The `cargo-home` entry decides which `rust-dev` rows the table holds.

- [key: tmp-writes] Do agents keep writing under `/tmp`?
  - Context: codex and cursor allow it by default, claude denies it. Test suites write temporary files
    through `$TMPDIR`, and codex can close both `/tmp` and `$TMPDIR` (`exclude_slash_tmp`,
    `exclude_tmpdir_env_var`, measured).
  - Options: (i) keep each tool's default and record it · (ii) close `/tmp` and `$TMPDIR` where the tool
    allows it, and point `TMPDIR` at a per-dispatch directory among the writable ones · (iii) allow `/tmp`
    and `$TMPDIR` in every tool, adding them where the tool's default denies them (claude)
  - Default if unresolved: (iii)
  - decided: (iii), on the operator's instruction of 2026-09-15. The startup print lists both among the
    writable directories.

- [key: claude-edit-scope] claude's Bash sandbox does not cover its Edit and Write tools. How are those
  confined?
  - Options: (i) `--permission-mode dontAsk` with allow rules scoping Edit/Write to the worktree and the
    writable directories. This confines writes, but any tool missing from the allow list silently stops
    working · (ii) keep `--dangerously-skip-permissions` for tool prompts and add `permissions.deny` rules
    for the protected paths (PR 3): credentials, and the paths the orchestrator or a later dispatch runs
    or loads. Document that Edit/Write can still reach other paths. The destructive commands this plan targets (`rm`, `git push`, `gh`) are Bash and are sandboxed
    either way
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instructions of 2026-09-15. (i) was chosen first, as the option
    closest to codex that uses the CLI's own flags only. It confines the file tools only with
    `--setting-sources project,local`, and that setting drops the global `CLAUDE.md`, hooks and plugins
    (measured, see *File-editing tools, measured*), which the operator requires in every agent. Wrapping
    the whole claude process in an OS sandbox (`sandbox-exec`, `bwrap`) was rejected as too complex. So
    the Bash sandbox stays, file-tool confinement is given up for claude, and `WebFetch`/`WebSearch` are
    removed under the network block so the in-process tools cannot bypass it. The startup print and
    ARCHITECTURE state the gap.

- [key: sandbox-git-writes] Where does a sandboxed `dev` role commit?
  - Context: a linked worktree's objects and refs live under the main checkout's git directory, outside
    the worktree, so a sandbox that opens only the worktree refuses the commit.
  - Options: (i) open the git paths a commit needs inside the sandbox · (ii) the orchestrator commits the
    role's work outside the sandbox, so no git path is writable
  - Default if unresolved: (ii)
  - decided: (i), on the operator's instruction of 2026-09-15 to allow the worktree's parent git
    directory, confirmed on 2026-09-16 under `sandbox-git-shadow`, which records the alternatives weighed.

- [key: mcp-servers] What happens to MCP servers under the restrictions?
  - Context: every tool starts them outside its sandbox with their own network and credentials; the
    operator's claude settings load a `github` server. `--disallowedTools mcp__github` removes that
    server's tools (measured 2026-09-15).
  - Options: (i) allow them and record them as outside both axes; the startup print says so · (ii) remove
    the `github` server's tools from every agent dispatch
  - Default if unresolved: (i)
  - decided: (ii) for the two servers that matter, on the operator's instruction of 2026-09-15: claude
    runs without the `github` server's tools and codex without its configured servers, both under
    `ENFORCE`. Every other MCP server stays and is recorded as outside both axes.

- [key: ci-credentials] Who contains agent-written code that the orchestrator runs (the CI gate, the
  acceptance criteria, a push hook)?
  - Options: (i) record it as outside the containment · (ii) run the CI gate and the acceptance criteria
    under `agent_env()` (PR 2), and record push hooks and credential files read from disk as outside
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instruction of 2026-09-15.

- [key: tool-config-targets] What does PR 7's guard do about a file a tool config entry runs?
  - Context: an unchanged `.claude/settings.json` hook, `.mcp.json` server or `.codex/config.toml` server
    can run a script in the worktree, or a program such as `uv run` that loads the worktree's code. The
    agent can change that target without touching the config, so comparing the config files with their
    baseline does not see it, and the next dispatch's CLI runs it outside the sandbox.
  - Options: (i) compare the config files only, and record every target in *Outside this plan's
    containment* · (ii) under `ENFORCE`, block a dispatch whose project-level config holds a top-level
    key outside its provider's measured inert keys, and record the user-level entries that run workdir
    files in *Outside this plan's containment* · (iii) resolve each entry's target files, baseline them
    with the config, and block when a target cannot be resolved
  - Default if unresolved: (ii), which PR 7 applies.
  - decided: (ii), as a consequence of `tool-config-guard`'s and `unsupported-provider`'s decisions of
    2026-09-15, not a new operator instruction: the guard was chosen to stop config one dispatch wrote
    from running outside the sandbox in the next, and a check that cannot establish that fails the
    dispatch rather than letting it run. (iii) cannot establish it either: a target that loads more of the
    worktree (an MCP server's imports, `uv run`'s project) has no finite set of files to baseline. The
    user-level remainder follows from `claude-edit-scope`'s decision, under which the operator's hooks and
    plugins load in every agent.

- [key: tool-config-guard] Who guards tool config an agent writes for the next dispatch?
  - Context: claude's `.claude/settings*.json` and `.mcp.json`, and codex's `.codex/config.toml`, in the
    workdir are loaded by the next dispatch; a hook there runs outside the sandbox.
  - Options: (i) record it as outside the containment · (ii) before every dispatch, compare the declared
    paths with a baseline (PR 7), untracked and ignored files included, and block the unit on a
    difference
  - Default if unresolved: (ii)
  - decided: (ii), on the operator's instruction of 2026-09-15.

- [key: cargo-home] How much of `$CARGO_HOME` does the `rust-dev` default open?
  - Context: `bin/` and `config.toml` sit under it; a write there is run later by the operator.
  - Options: (i) only what a build writes (the `rust-dev` rows of PR 6's table) · (ii) all of
    `$CARGO_HOME`
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-15, which reversed the earlier choice of (ii)
    once `$CARGO_HOME/bin` was measured to hold the `cargo` shim itself: the CI gate runs that shim
    outside the sandbox, so a writable `bin/` is a way out of it. The same reasoning reaches the
    directories (i) keeps open; the `toolchain-cache-writes` entry records that.

- [key: credential-reads] Are reads of credential files denied?
  - Context: every tool's shell reads across the disk; claude can also deny its `Read` tool.
  - Options: (i) leave reads open; PR 1 covers the environment and the discovery paths, and claude keeps
    only `Edit` deny rules for the credential paths · (ii) deny reads of `~/.ssh` and `~/.config/gh` where
    a tool can
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-15: blocking reads causes more side effects
    than it prevents. `claude-edit-scope`'s deny rules are therefore `Edit` rules only.

- [key: sandbox-git-shadow] How does a sandboxed commit reach the repository?
  - Context: opening the common `objects/`, the worktree's git directory and the plan's branch namespace,
    as first planned under `sandbox-git-writes`, lets an agent delete shared objects, rewrite `commondir`,
    `HEAD` or the index before the orchestrator's next git command, and move a sibling unit's ref in a way
    a before/after ref check cannot attribute while units dispatch concurrently. The unit's branch is also
    renamed to `issue/<N>-<slug>` before the final phase, outside any fixed namespace.
  - Options: (i) open those git paths and check refs around each dispatch · (ii) a per-dispatch shadow
    git directory the agent commits into, which the orchestrator promotes after the dispatch ·
    (iii) the orchestrator commits the role's work outside the sandbox (`sandbox-git-writes` option (ii))
  - Default if unresolved: (ii)
  - decided: (i) without the ref check, on the operator's instruction of 2026-09-16. (ii) was written up
    first and dropped: its promotion is a new mechanism on the pipeline's commit path, and a `GIT_DIR`
    exported to the agent sends the git calls of a target repository's own test fixtures into the shadow.
    (iii) was dropped after tracing run-plan: its fix loops judge a fix by HEAD movement
    (`cycle_gate.evaluate()`, `ci_gate.fold_uncommitted()`), the PR summary reads the dev's commit bodies,
    and merge-conflict resolution ends in the agent's own `git commit`. The ref check was dropped because it
    cannot attribute a ref move between concurrent units. The exposure is recorded in *Outside this plan's
    containment*.

- [key: toolchain-cache-writes] Is code planted in a writable toolchain directory accepted as outside the
  containment?
  - Context: PR 6's defaults open the uv cache and cargo's registry, git checkouts and package lock. Code
    an agent plants there runs outside the sandbox in the CI gate and in the operator's builds of other
    repositories, and stays after the run — the reasoning `cargo-home` applied to `bin/`.
  - Options: (i) keep PR 6's defaults and record the exposure in *Outside this plan's containment* ·
    (ii) no default toolchain directories; a repository lists them in `writable_dirs` knowing the exposure
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16.

- [key: sandbox-platforms] Where do the sandbox declarations hold?
  - Context: every sandbox measurement in this plan was taken on macOS. On Linux, claude's sandbox needs
    bubblewrap and socat, and `sandbox.failIfUnavailable: true` fails each dispatch at runtime rather than
    at the startup check; codex's Linux sandbox and its `/tmp` default are unmeasured.
  - Options: (i) `NATIVE` holds on macOS only; elsewhere every axis reads `NONE` and a run is refused at
    startup under `ENFORCE`, naming `--yolo` · (ii) measure Linux in PR 3 and PR 4, declare it where a
    refusal is observed, and name bubblewrap and socat in README, `docs/INSTALL.md` and ARCHITECTURE
  - Default if unresolved: (i), which PR 3 applies.
  - decided: (i), as a consequence of `unsupported-provider`'s decision of 2026-09-15, not a new operator
    instruction: a platform where no refusal was observed is one where the tool is not known to enforce
    the axis, and such a provider ends the run as a failure under the option in force. Measuring Linux
    stays open to a later plan.

- [key: sandbox-readonly-fallback] What happens when codex or claude cannot express a read-only subpath
  inside a writable root?
  - Context: every linked-worktree dispatch's writable set holds protected git paths, so a tool that cannot
    express a read-only subpath is declared `NONE` on the filesystem axis (PR 3). `reasona.yaml.example`
    names `codex` as the `plan-models` reviewer, so a `NONE` codex refuses such a run by default.
  - Options: (i) declare that tool `NONE` and let the default policy refuse it, naming `--yolo` · (ii) keep
    `NATIVE` and drop the protected git rows for that tool, recording the gap in *Outside this plan's
    containment* · (iii) stop the plan after PR 3's measurement for a human choice
  - Default if unresolved: (i), which PR 3 applies.
  - decided: (i), as a consequence of `unsupported-provider`'s decision of 2026-09-15, not a new operator
    instruction: a tool that cannot keep the protected git paths read-only does not enforce the filesystem
    axis, and such a provider is refused at startup with the option that lifts it named. (ii) would narrow
    the protection per tool, which that decision rules out.

- [key: sandbox-cli-gate] How is a CLI release whose sandbox settings changed meaning kept from failing
  open?
  - Context: the argv and settings each provider maps `ENFORCE` to were measured on one release. A later
    release may ignore a settings key while claude keeps `--dangerously-skip-permissions`.
  - Options: (i) a version floor per provider: the startup check refuses a release older than the measured
    one or an unreadable version, and accepts newer releases; *Outside this plan's containment* records
    the newer-release case · (ii) a floor and a ceiling: every release newer than the measured one is
    refused until it is measured and the ceiling raised
  - Default if unresolved: (i), which PR 3 applies.

- [key: main-checkout-writes] What may a dispatch whose workdir is the main checkout write?
  - Context: `make-prd` dispatches into the main checkout (`make_prd.paths_for()`), and `make-plan` does on
    a target that is not a git repository. The whole tree is then writable, including other runs' unit
    worktrees under `.worktrees/`, whose content the orchestrator later commits and pushes, and
    `.reasona/log/`: the ledger, session records, the memory later prompts load, and `cycles.jsonl`.
  - Options: (i) protect `.worktrees/` (PR 3's protected-path table) and record `.reasona/log/` writes in
    *Outside this plan's containment* · (ii) also make `.reasona/log/` a read-only subpath for such a
    dispatch, with its `writable_extra` directories reopened inside it, which needs each tool to express a
    writable path inside a read-only one, measured
  - Default if unresolved: (i), which PR 3 applies.

- [key: run-artifact-writes] May a `make-plan` or `make-prd` dispatch write the log directory its result
  file sits in?
  - Context: both commands tell the role to write its result to a file under `.reasona/log/`, outside the
    dispatch's worktree; `run-plan` and `ship-plan` read the result from the runner's own log instead. The
    directory also holds other dispatches' prompts, results and logs, so a dispatch that can write it can
    overwrite a concurrent reviewer's result.
  - Options: (i) open that directory for those two commands and record the overwrite in *Outside this
    plan's containment* · (ii) a per-dispatch result directory the orchestrator copies from, which
    changes every caller's prompt
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16.
