---
plan: native-agent-provider
index_family: arabic
pr_units:
  - index: 1
    title: "Add the agent process runner"
    type: feat
    depends_on: []
    files:
      - reasona/agent/__init__.py
      - reasona/agent/runner.py
      - tests/agent/__init__.py
      - tests/agent/test_runner.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest tests/agent/test_runner.py -q"
        expect: exit0
  - index: 2
    title: "Add the CLI provider registry and argv builders"
    type: feat
    depends_on: []
    files:
      - reasona/agent/providers/__init__.py
      - reasona/agent/providers/base.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/codex.py
      - reasona/agent/providers/agy.py
      - reasona/agent/providers/cursor.py
      - reasona/agent/providers/opencode.py
      - reasona/agent/providers/omp.py
      - reasona/agent/providers/ocr.py
      - reasona/agent/providers/registry.py
      - tests/agent/test_providers.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest tests/agent/test_providers.py -q"
        expect: exit0
  - index: 3
    title: "Implement the role prompt scaffolding here"
    type: feat
    depends_on: []
    files:
      - reasona/agent/role_prompt.py
      - tests/agent/test_role_prompt.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest tests/agent/test_role_prompt.py -q"
        expect: exit0
  - index: 4
    title: "Add the role dispatcher and turn-budget policy"
    type: feat
    depends_on: [1, 2]
    files:
      - reasona/agent/dispatch.py
      - reasona/agent/env.py
      - reasona/agent/budget.py
      - tests/agent/test_dispatch.py
      - tests/agent/test_budget.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest tests/agent/test_dispatch.py tests/agent/test_budget.py -q"
        expect: exit0
  - index: 5
    title: "Move the PR cycle's role dispatch to the provider"
    type: refactor
    depends_on: [3, 4]
    files:
      - reasona/pr_cycle.py
      - reasona/final_phase.py
      - reasona/gh_pr.py
      - reasona/gh_review.py
      - tests/test_pr_cycle.py
      - tests/test_final_phase.py
      - tests/test_gh_pr.py
      - tests/test_gh_review.py
      - tests/test_multi_reviewer.py
      - tests/test_bounded_recheck.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run pytest tests/test_pr_cycle.py tests/test_multi_reviewer.py tests/test_bounded_recheck.py tests/test_final_phase.py tests/test_gh_pr.py tests/test_gh_review.py -q"
        expect: exit0
      - id: AC-5-2
        cmd: "grep -rn 'legacy_dispatch' reasona/pr_cycle.py reasona/final_phase.py reasona/gh_pr.py reasona/gh_review.py"
        expect: exit_nonzero
  - index: 6
    title: "Convert cycle-0 dispatch and the plan compiler"
    type: refactor
    depends_on: [3, 4]
    files:
      - reasona/orchestrate.py
      - reasona/plan_compile.py
      - reasona/cli.py
      - tests/test_orchestrate.py
      - tests/test_plan_compile.py
      - tests/test_cli.py
    acceptance:
      - id: AC-6-1
        cmd: "uv run pytest tests/test_orchestrate.py tests/test_plan_compile.py tests/test_cli.py -q"
        expect: exit0
      - id: AC-6-2
        cmd: "grep -rn 'compile_to_legacy_plan\\|write_plan_yaml' reasona/orchestrate.py"
        expect: exit_nonzero
  - index: 7
    title: "Move make-plan's role dispatch to the provider"
    type: refactor
    depends_on: [3, 4]
    files:
      - reasona/plan/orchestrate.py
      - tests/plan/test_orchestrate.py
    acceptance:
      - id: AC-7-1
        cmd: "uv run pytest tests/plan -q"
        expect: exit0
      - id: AC-7-2
        cmd: "grep -rn 'legacy' reasona/plan/orchestrate.py"
        expect: exit_nonzero
  - index: 8
    title: "Add a worktree mutation guard for read-only roles"
    type: feat
    depends_on: [5]
    files:
      - reasona/agent/worktree_guard.py
      - reasona/pr_cycle.py
      - tests/agent/test_worktree_guard.py
      - tests/test_pr_cycle.py
    acceptance:
      - id: AC-8-1
        cmd: "uv run pytest tests/agent/test_worktree_guard.py tests/test_pr_cycle.py -q"
        expect: exit0
  - index: 9
    title: "Remove the the former framework dependency and config layer"
    type: chore
    depends_on: [5, 6, 7, 8]
    files:
      - pyproject.toml
      - uv.lock
      - reasona/legacy_dispatch.py
      - reasona/legacy_config.py
      - reasona/plugin.py
      - reasona/adapters/__init__.py
      - reasona/adapters/ocr.py
      - reasona/adapters/omp.py
      - reasona/cli.py
      - reasona/orchestrate.py
      - reasona/plan/orchestrate.py
      - .reasona/legacy-template.yaml
      - .gitignore
      - README.md
      - docs/INSTALL.md
      - docs/ARCHITECTURE.md
      - tests/test_legacy_config.py
      - tests/test_legacy_dispatch.py
      - tests/test_legacy_yaml_consistency.py
      - tests/test_plugin.py
      - tests/test_ocr_adapter.py
      - tests/test_omp_adapter.py
    acceptance:
      - id: AC-9-1
        cmd: "uv run pytest -q"
        expect: exit0
      - id: AC-9-2
        cmd: "grep -rn 'import legacy\\|from legacy' reasona/"
        expect: exit_nonzero
      - id: AC-9-3
        cmd: "grep -n 'legacy' pyproject.toml"
        expect: exit_nonzero
---

# reasona's native agent provider

## Background -- why this plan holds

reasona uses the former framework as an **agent execution substrate** and nothing else. That judgement is
already stated in `docs/ARCHITECTURE.md` §3.10.3: "the former framework's role is not orchestrator but agent
execution substrate (spawn, worktree, merge-back, supervision, observability), and the attempt to
use it as an orchestrator is what produced the missing hooks, the static DAG, and the signal
visibility problem."

Setting what that substrate actually provides against what this project actually needs gives the
table below. That table is the whole basis of this plan, and nothing further in this document
re-counts or re-summarizes the list.

| What the former framework provides | Does reasona use it | Confirmed state |
|---|---|---|
| starting a CLI agent process | yes | everything that is needed |
| agent-scoped nested worktree + merge-back | no | the unit worktree (`worktree.py`) already owns isolation. The nested layer was the cause of the §3.20/§3.21 lost-commit incident |
| adapter registry | partially | `ocr` and `omp` were written by this project and registered as entry points |
| turn-budget derivation (effort x scope) | yes | `complexity` is dead code, so `scope: large` is used to route around it |
| retry with model escalation | not wanted | §3.6 CREDIT-BURN -- no configuration surface can block it |
| role prompt template | not wanted | see "Prompt pollution" below |
| pluggy hooks | detection only | `plugin.py` detects a model escalation but cannot block it |
| task server, watchdog, ports | no | `legacy stop` reaping, port allocation, and 401 collision avoidance are pure cost |
| cost ceiling | unusable | `spent_usd` is always 0, so `--hard-budget` never fires (§3.10.2) |

### Prompt pollution -- a newly confirmed fact

While writing this plan the prompt assembly path of the installed the former framework was traced
directly. `core/agents/spawner_core.py` composes the final prompt in this order: `role_prompt` ->
specialist block -> `## Assigned tasks` -> lessons -> persistent memory -> RAG context -> file-scope
context. Of these, only `## Assigned tasks` is text reasona wrote, and **the first section
ahead of it** is `_default_templates/roles/backend/system_prompt.md`. That file says:

- "You are a Backend Engineer ... Python (FastAPI, SQLAlchemy, Pydantic)"
- "Test runner: `uv run python scripts/run_tests.py -x` (NEVER `uv run pytest tests/` directly)"
- "Only modify files listed in your task's `owned_files`"
- `_includes/completion_contract.md` -- an instruction to report completion by
  `curl -X POST http://127.0.0.1:8052/tasks/<id>/complete`, and to post to a bulletin board with
  `curl`

reasona never redefines the role template (this repository has no `roles/` directory), so that
text reaches every dev and review agent verbatim. This project's actual target profile is
`rust-dev`, the driver never reads the task server's completion report, and the `owned_files`
restriction was never intended here. In other words, **the prompt an agent actually receives is not
the prompt reasona wrote.**

The fact that the only value `plan_compile.py` passes as a dev step's `description` is the plan
document's `## PR <N>:` section verbatim points the same way. Structural constraints such as "do
not touch anything outside the worktree", "make local commits only", and "do not use push or `gh`"
were never written by this project; the former framework's template is filling that in. dev-ralf states the
same constraints itself, in the `$DEV_PROMPT` skeleton of `reference/dispatch.md`.

### Completion detection -- observation, not a report

This is where the two sources diverge, and which side the native implementation takes is one of this
plan's premises.

the former framework starts a process and **returns at once** (`SpawnResult(pid, log_path, proc)`), then waits
for the agent to report completion itself by calling `POST /tasks/<id>/complete`. If the agent dies
without reporting, `handle_orphaned_task()` cleans up after the fact. dev-ralf **waits for the
process to finish** and reads the exit code.

This project already chose the latter. `legacy_dispatch.py`'s docstring records why -- the former framework's
orphan-completion path raised on a non-serializable field and **left finished work standing in
`claimed` forever**, which is why the completion decision moved back from task state to whether the
artifact file exists.

Reporting means one more channel that can break. Observation has no such channel -- a process must
exit, and an exit code must exist. There is a side cost too. Reporting requires the task server to be
alive, which is why `curl` usage, retry rules, and four kinds of rejection ride along in the prompt
(the `completion_contract` under the background section, *Prompt pollution*). This project never
reads that response, so all of it is waste, and the agent spends turns following the instruction.

Process reaping points the same way. the former framework's watchdog sends `SIGTERM` -> 30s -> `SIGKILL` **to a
single PID**, while dev-ralf reaps the whole process group with `killpg`. A grandchild such as a
server a test started survives the former.

### After this plan was written, the port source and this repository both widened

The dev plugin's 0.22.0 added a commit-body contract to `$DEV_PROMPT`; in the same round this
repository gained `B3` (measuring a body line in display columns) and `B8` (a bullet's noun ending)
in `reasona.squash`, and `gh_pr` came to assemble the PR and issue body skeletons
deterministically. The plan's structure is unchanged, but what PR 3 has to transcribe grew -- that
section's §Design defines the detail.

Then the role invariants landed too. `reasona/role_preamble.py` owns the `dev`, `review`, and
`doc` blocks, and all three entry points -- `pr_cycle`, `plan_compile`, and `plan/roles` -- pass
through it. Wiring that up confirmed one thing: cycle-0 alone did not take that path, so **the only
role that writes code and commits it was running without hearing anything about delegation, waiting,
or scope**, and that was closed at the same time.

Only the direction needs noting here. Those contracts are **already in force without anything
implemented here**, so they are not a premise of this plan but a condition this plan has to satisfy.
PR 3's scope therefore shrank -- the invariants are already there, and what is left is the **task
description** the former framework's role template is still filling in.

### Defect classes that disappear with the removal

Implementing this here is not a feature addition but the structural removal of a class of defects.
Each item below is a real incident `docs/ARCHITECTURE.md` already recorded, and every cause lies in
the nested execution layer.

- §3.6 CREDIT-BURN -- the model is escalated on the second retry. There is no configuration surface,
  so it cannot be blocked. A dispatcher implemented here has no retry-escalation path at all.
- §3.20 / §3.21 -- the janitor attributed no work to the task, skipped merge-back, and the worktree
  cleanup that followed deleted the only branch, leaving the commit an unreachable object. With
  merge-back gone, that whole path goes with it.
- §3.27 -- `auto_decompose` defaults to `True` and the seed parser's `internal_llm_provider`
  defaults to `openrouter_free`, so a dispatch terminated demanding an API key this project never
  configured.
- §3.28 -- `--auto-approve` alone does not turn the approval gate off, so every dispatch created a
  throwaway PR and branch on the remote.
- §3.8.4 / §3.15 / §3.30 -- the seed file's location, its symlink, and whether it was tracked were
  three separate failure paths that each ended in "not one agent started".

### What this plan does not adopt

dev-ralf's session reuse (warmup, then `--resume`) is out of scope here. The reason is the one
`reasona/adapters/omp.py` already records: every role handoff in this project is file-based and
each cycle reassembles the whole context into the prompt, so there is no live session to reuse.
Single-shot is what happens today, so nothing regresses in this conversion. Revisiting it on cost
grounds is left as the `session-reuse` entry under `## Open decisions (human)`.

### Execution order

The order `depends_on` decides is the order followed. PR 1, 2, and 3 create unrelated new files
only and can run at the same time; PR 4 is the join; PR 5, 6, and 7 each convert a call site that
does not overlap the others; PR 8 lays a guard over the call site PR 5 made; and PR 9 removes the
substrate. File overlap and the parallelizable combinations are decided by the manifest, so they
are not transcribed into a table here.

## PR 1: Add the agent process runner

**Items**:
- [ ] Write a function in `reasona/agent/runner.py` that runs one external CLI under a
      wall-clock limit. It is a port of dev-ralf's `tools/run.py`, but as an in-process library
      function rather than a subprocess script. reasona's driver is already Python, so there is
      no reason for one more wrapper process.
- [ ] **Accumulate bytes and decode only at a line boundary.** Do not call `decode` on every chunk
      read. Both source implementations share this defect, and since most of this repository's
      artifacts are Korean, porting it as-is inherits the corruption -- the measurement is defined in
      §Design.
- [ ] **Make PIPE the default mode and turn PTY on only when a tool requires it.** Which mode to use
      is declared by the provider (PR 2); the runner follows the value it is given and never chooses
      for itself.
- [ ] PTY mode strips ANSI control characters and carriage returns before writing to the output file.
      The ANSI stripping is done per line as well, for the same reason as the decoding.
- [ ] **Set the window size explicitly when opening a PTY.** `openpty()` defaults to 0x0, and a tool
      that asks for the width falls back to that or to 80 and folds its log. A folded log cannot be
      undone by whatever parses it downstream.
- [ ] Start the child with `start_new_session=True` so it leads its own process group, and reap
      grandchildren with `killpg` on timeout. Fall back to a direct `SIGKILL` only when the group
      kill fails.
- [ ] For the case where the child has exited but the pipe has not closed (an fd inherited by a
      grandchild), drain for at most 2 more seconds after exit detection and return.
- [ ] Support a merged mode that interleaves stderr into stdout as `{"type":"log","text":...}` JSON
      lines. Buffer each file descriptor by line, so a long stdout JSON line is never split by an
      stderr line.
- [ ] Write one completion marker line at the end of the output file on exit. A timeout is recorded
      the same way, reporting exit code 124 to match the coreutils convention.
- [ ] Let nothing through to standard output. The raw output lands only in the output file.

**Design / cross-PR notes**: dev-ralf keeps `run.py` as a separate executable because its
orchestrator is an LLM that can only handle processes through Bash. That does not apply to
reasona, so the port is a function calling `subprocess.Popen` plus a `select` loop directly.
The completion marker does not reuse dev-ralf's `=== DEV-RALF DONE <rc> ===`; this project defines
its own. dev-ralf logs and reasona logs can sit in the same repository, and an identical marker
would make it impossible to tell which tool wrote a line. The output path convention is settled by
PR 4.

**The basis for line-boundary decoding is a measurement.** 340,000 Korean characters were streamed
through the three paths of dev-ralf's `run.py` and the `U+FFFD` replacement characters counted.

| Path | Corruption |
|---|---|
| PTY | **1642 characters** (about one in every 207) |
| PIPE, default | 0 |
| PIPE, `--merge-logs` | 0 |

The cause is not PTY itself but calling `decode(errors="replace")` on **every chunk** read by
`os.read(fd, 65536)`. A Korean character is 3 bytes, so one straddling a read boundary becomes a
replacement character. PIPE reads 0 not because it is free of the defect but because it has fewer
read boundaries (a pipe buffer is tens of KB, a PTY a few KB), and only the `--merge-logs` path
buffers by line and is structurally safe. So this runner buffers by line regardless of mode.

**The basis for making PIPE the default.** **Not one** the former framework adapter uses PTY (zero occurrences
of `openpty` or `import pty` across the installed `adapters/`). They all use
`stdout=log_file, stderr=STDOUT`. dev-ralf uses PTY because a human has to watch progress with
`tail -f` and because `claude -p` buffers to the end without one -- but reasona's driver is not a
human. Running roles that need no live rendering through a PTY only takes on the corruption above.
PTY is turned on only for a tool that yields no output without it.

The equivalent of `--live` is not ported. In dev-ralf that option exists to keep the default off so
the LLM orchestrator cannot route around the jq extraction. A Python driver has nothing to route
around, and one more option only widens the test matrix.

**Tests (positive + negative)**: a normally exiting command's output landing in the file verbatim
with its exit code passed through; ANSI sequences stripped in PTY mode; in merged mode, an stderr
line wrapped as one JSON line while a long stdout line stays intact; **`U+FFFD` at zero in both modes
even when a large volume of Korean text is streamed so multi-byte characters straddle read
boundaries** (without this test the corruption is silent); a terminal opened as a PTY reporting the
width that was set. On the negative path: a command past its limit reported as 124; a grandchild the child started not surviving the timeout; the
function returning within the drain grace period even when the child exits leaving an fd open; a
missing executable reported as an exit code rather than an exception.

**Rollback**: only new files are added and nothing on an existing path calls them, so reverting is
one commit.

## PR 2: Add the CLI provider registry and argv builders

**Items**:
- [ ] Put one module per tool under `reasona/agent/providers/`. The targets are `claude`,
      `codex`, `agy`, `cursor`, `opencode`, `omp`, and `ocr`.
- [ ] Each provider builds its argv in a pure `build_command()`. No process is started, so all of
      them can be tested without the real CLI present.
- [ ] Each provider declares its execution mode (PTY or not, stderr merged or not) and its result
      extraction. `claude` takes the `result` field of `type == "result"` out of stream-json,
      `opencode` strips merged log lines, `omp` strips transient-state lines, and for `ocr`
      everything left after removing the completion marker line is one JSON blob.
- [ ] Do `claude`'s stream-json extraction **inside Python**. dev-ralf uses `render_claude.jq` and
      the former framework a separate wrapper process (`claude_wrapper_script.py`), both detours that exist
      because the orchestrator cannot handle JSON directly. That does not apply to this project, so
      neither is ported.
- [ ] Let each provider absorb the fact that the effort argument's name and accepted values differ
      per tool. `claude` takes `--effort`, `codex` takes `-c model_reasoning_effort=`, `opencode`
      takes `--variant`, `agy` takes `--effort`, and `omp` takes `--thinking`; `cursor` and `ocr`
      have no notion of effort and ignore the value.
- [ ] Have every provider always include the approval-bypass arguments unattended execution needs.
- [ ] Move `ocr`'s and `omp`'s command construction over from the existing modules under
      `reasona/adapters/` verbatim. Do not rewrite them. The existing modules are untouched by
      this PR and deleted in PR 9.
- [ ] Preserve the property that `ocr`'s `--timeout` is its own per-file budget in minutes,
      unrelated to the outer process limit in seconds. Without deriving it from the outer limit, a
      large file hits ocr's 10-minute default and is silently reaped as
      `"classification":"timeout"`.
- [ ] Put a name-to-provider lookup in `registry.py`. An unknown name is reported at once as a
      configuration error.

**Design / cross-PR notes**: what a provider has to know is argv construction and result
extraction, nothing more; process lifetime, timeouts, and log paths belong to PR 1 and PR 4. That
boundary is what keeps this entire PR pure functions with no side effects.

`--format json` is never passed to `opencode`. dev-ralf's `reference/dispatch.md` records this
along with the upstream defect number: with that argument the answer is stored only in SQLite and
never reaches standard output, so the call waits out its limit. `kilo` was confirmed to be a fork
carrying the same defect and is excluded from the target set.

Session arguments (`--session-id`, `--resume`, `--conversation`) are not constructed. Every
dispatch in this project is single-shot (see the background section).

**Tests (positive + negative)**: each provider building a different argv with and without a model
and effort; the result extraction function pulling only the body out of a real output sample per
tool; `ocr`'s minute budget derived from the outer limit in seconds. On the negative path: an
unknown provider name reported as an error; effort not appearing in the argv of a tool that does not
support it; `--format json` absent from `opencode`'s argv under any input; result extraction
returning an empty string rather than raising on empty output or broken JSON.

**Rollback**: only new files are added and the existing adapters are left in place, so reverting is
one commit.

## PR 3: Implement the role prompt scaffolding here

**Items**:
- [ ] The common preamble **already exists, so do not build it again.**
      `reasona/role_preamble.py` owns the `dev`, `review`, and `doc` invariant blocks, and
      `pr_cycle`, `plan_compile`, and `plan/roles` already use it.
      `reasona/agent/role_prompt.py` **consumes** that module and builds only the task-body
      generator below.
- [ ] Do not move `role_preamble.py` under `agent/`. `reasona/plan/` uses it, and `plan/`
      importing `agent/` (the provider layer) stands the layering on its head. The package top level
      is the right place for something both halves share.
- [ ] Write the cycle-0 dev prompt builder. Base it on the `$DEV_PROMPT` skeleton of dev-ralf's
      `reference/dispatch.md`, but take everything specific to the target repository as arguments:
      the plan file path, the worktree relative path, the PR title, and that PR section's checklist.
- [ ] Do not rewrite the local-only rules or the commit subject and body contracts either.
      `role_preamble`'s `dev` block already carries them as `LOCAL COMMITS ONLY`, `COMMIT SHAPE`,
      and `GREEN BEFORE COMMIT`, and the body limit quotes `squash._BODY_LINE_LIMIT` with a test
      binding the two values.
- [ ] Take the CI gate instruction from the configured value `reasona.ci_gate` already handles.
      Do not hardcode `make ci` as a string the way dev-ralf does. With nothing configured,
      substitute a generic sentence telling the role to run the project's own CI gate.
- [ ] Write the fix-cycle prompt builder. Keep the finding list the existing
      `pr_cycle._build_fix_prompt()` produces exactly as it is, and attach the structural
      constraints above around it. The `contract`, `scenario`, and `fix` fields of a finding are
      passed through without a character changed, as they are today.
- [ ] Allow an optional addendum file for cases needing per-profile extra instructions. With no
      file present, nothing is attached.

**Design / cross-PR notes**: **this PR's scope shrank after the plan was written.** The invariant
blocks and their wiring already landed -- `role_preamble.py` owns the three kinds, and all three
entry points, `pr_cycle`, `plan_compile`, and `plan/roles`, pass through it. What is left is the
**task body** alone. Today cycle-0's task body is one verbatim plan section, and the task
description -- what to implement, which PR of which plan this is, which CI gate to make pass -- is
still being filled in by the former framework's role template. PR 9 strips that out, so this PR fills the slot.

The structural constraints live in code rather than in a profile prompt file for compatibility.
Prompt resolution today has only two layers, project and global, with no packaged default, so one
more required prompt file would stop every existing installation at `ABORT` until the file is
copied. Worktree confinement and the local-only rules are not the sort of thing a
profile chooses; they are this pipeline's invariants, so code holds the single authority.

The slot this PR fills is the slot the former framework's role template is filling today (see the background
section, *Prompt pollution*). PR 5 and PR 6 use this builder when they convert their call sites.

**The port source widened in the meantime.** The dev plugin's 0.22.0 added a commit-body contract to
`$DEV_PROMPT` -- bullet form, one change per bullet, a noun ending, 100 display columns. In the same
round `reasona.squash` gained the same contract as `B3` (display-column measurement) and `B8`
(noun ending). So the prompt this PR builds must not carry the subject contract alone; it has to
carry the body contract too, or it contradicts a contract this repository already enforces.

**One upstream sentence is not ported, though.** `$DEV_PROMPT` says "your commit bodies ARE the
squash message". In dev-ralf that is true -- its builder collects bullets from the bodies returned by
`gh pr view --json commits`. In this repository it is false. The squash body comes from the `CHANGES`
section `gh_pr.generate_pr_summary()` produces, and no path reads commit bodies. Porting that
sentence verbatim would plant a false causal claim in the agent. What is written instead is the real
reason to hold the contract: those commits are the material `_pr_summary_prompt` reads through
`git log <base>..HEAD`, and an orderly summary needs orderly material.

**With this PR missing, nowhere states the contract at all.** Today the former framework's role template fills
in the commit-related instructions (with the wrong content), and PR 9 strips it out. If this builder
does not carry the body contract in the meantime, `B8` only records a violation and cannot repair it
(the basis for that disposition is `classify()` in `squash.py`), so a contract nobody was told about
quietly collapses. There is a measured precedent -- declarative endings were 0% through 2026-06 and
22% in August, and at that point nothing anywhere stated the rule.

**Tests (positive + negative)**: the generated cycle-0 prompt carrying the worktree absolute path,
the plan path, the PR title, and the checklist; `role_preamble`'s `dev` block attached ahead of it
and this PR not rewriting those sentences as its own copy (they must be identical to
`role_preamble`'s strings); the CI command filled from the configured value; the fix prompt carrying a finding's three fields verbatim; an addendum file appended when
present and changing nothing when absent. On the negative path: the string `None` not leaking into
the prompt when the CI command is unconfigured; the fix prompt not producing an empty finding list
when there are no findings; no task server URL and no `owned_files` restriction anywhere in the
prompt; the prompt not describing commit bodies as the squash message (false in this repository).

**Rollback**: only new files are added and there is no call site, so reverting is one commit.

## PR 4: Add the role dispatcher and turn-budget policy

**Items**:
- [ ] Build a single entry point in `reasona/agent/dispatch.py` that runs one role. Its
      arguments are the role name, the prompt, the resolved model (`ResolvedModel`), the working
      directory, the timeout, and the log path. It returns a result object carrying the exit code
      and an stderr tail; the role's real output is a file, as it is today.
- [ ] Keep the per-role timeouts. Dev-shaped roles get 3600 seconds and every other review-shaped
      role 900, the values `legacy_dispatch.role_dispatch_timeout()` already established.
- [ ] Declare per-role turn budgets explicitly in `reasona/agent/budget.py`. Until now the value
      was derived as the product of effort and scope, and `scope: large` was the value used to route
      around that derivation. Implemented here, the derivation goes away and each role's value is
      declared directly. The initial values preserve what is in effect today.
- [ ] Put an environment-variable filter for the child process in `reasona/agent/env.py`. The
      driver itself may be running inside an agent CLI, so variables that confuse nested execution
      are stripped. Which variables to remove is decided by surveying the real environment at
      implementation time, and the list and its reasoning are recorded in the module docstring.
- [ ] Pass the prompt as argv, but write it to a file and substitute a short prompt telling the role
      to read that file once it exceeds a threshold length. Set the threshold well below the
      platform's argument limit.
- [ ] Settle the log path convention. `<rundir>/<label>-c<cycle>.log` is the raw stream and
      `<rundir>/<label>-c<cycle>.raw.txt` is the artifact the role writes. The latter is an existing
      convention and does not change.
- [ ] Define the retry policy in one place. Under no circumstances is the model changed. Its scope
      is decided by the `retry-policy` entry under `## Open decisions (human)`.

**Design / cross-PR notes**: this module replaces the `legacy_dispatch.write_role_plan()` +
`run_plan_file()` pair. The one-step `plan.yaml` they produced as a go-between disappears. So does
the port argument -- but call sites still pass a `port` parameter, so this PR accepts and ignores
it, and PR 9 removes it together with the call sites and the CLI surface. Splitting it that way
keeps the shared signature stable while PR 5, 6, and 7 convert different call sites in parallel.

Making the turn budget an explicit value is not a reduction in capability but the establishment of
a single authority. The current value is decided by the product of an effort's base turn count and a
scope multiplier, and that pairing splits one concept -- how much work a role is allowed -- across
two settings. The incident that pairing actually produced was the 23-turn death.

**Tests (positive + negative)**: the per-role timeout splitting dev-shaped from review-shaped roles;
the per-role turn budget reaching the argv; the environment filter removing the named variables and
preserving the rest; a short prompt passed as argv and a long one through a file. On the negative
path: a run that produced no artifact reported as an error rather than a silent success; a non-zero
exit code with an artifact present still proceeding to parse while leaving a diagnostic string in
the result (preserving `run_role()`'s current behaviour); a retry not changing the model string; a
missing executable reported as a result object rather than an exception.

**Rollback**: only new files are added and there is no call site, so reverting is one commit.

## PR 5: Move the PR cycle's role dispatch to the provider

**Items**:
- [ ] Change `pr_cycle.run_role()` to call PR 4's dispatcher instead of
      `write_role_plan()`/`run_plan_file()`. Keep the function signature and the return type
      (`RoleRunResult`). This function is the point `final_phase`, `gh_pr`, and `gh_review` all
      receive by injection, so changing the signature would widen the conversion needlessly.
- [ ] Attach PR 3's common preamble to the role prompt. The artifact path instruction is still
      passed as an absolute path.
- [ ] Remove the instruction to stamp a task identifier into the commit message. That instruction
      existed for the the former framework janitor's attribution path, and with merge-back gone it has no
      consumer.
- [ ] Remove the `owned_files` handoff the `files` argument carried. Same reason. The plan's own
      `files` declaration stays, since it is still used as the basis for parallelism.
- [ ] Delegate `_build_fix_prompt()` to PR 3's fix prompt builder.
- [ ] Leave the `port` argument `final_phase`, `gh_pr`, and `gh_review` pass in place, but record
      that the value no longer changes any behaviour in exactly one place -- the dispatcher's
      docstring -- rather than in a comment at each call site.
- [ ] The existing tests double out `run_plan_file`, so move the doubling point to the new
      dispatcher.

**Design / cross-PR notes**: after this PR a review-role agent runs directly in the unit worktree.
With no nested worktree and no merge-back, a file a review role modifies lands in the unit branch's
working tree at once. PR 8 closes that exposure with a guard. PR 5 and PR 8 are separate so the
conversion and a new safety mechanism do not share a commit, and `depends_on` guarantees the order.

Running several reviewers sequentially within one cycle, which is what happens today, does not
change in this PR. Parallelizing becomes possible once the native dispatcher is in, but doing the
conversion and a concurrency change together would hide the cause of a regression.

**Tests (positive + negative)**: one role leaving an artifact file and it being parsed as before;
several reviewers each writing a different artifact path under their own label; a fix cycle passing
finding fields through verbatim; the injection points in `final_phase`, `gh_pr`, and `gh_review`
still working. On the negative path: a run with no artifact classified `ERROR` rather than passing
silently; a timeout distinguished by exit code and left in the diagnostics; no task-identifier stamp
instruction remaining in the generated prompt.

**Rollback**: only the inside of `run_role()` is replaced, so reverting is one commit and restores
the previous dispatch path as it was.

## PR 6: Convert cycle-0 dispatch and the plan compiler

**Items**:
- [ ] Change `orchestrate.dispatch_unit_cycle0()` so it produces no `plan.yaml`, builds its prompt
      with PR 3's cycle-0 dev prompt builder, and runs it through PR 4's dispatcher directly.
- [ ] Narrow `plan_compile.compile_to_legacy_plan()` to a plan parsing and validation function.
      What remains is manifest parsing, unit filtering, profile conflict validation, and acceptance
      file recording; what goes is stages/steps construction, the `cli:` designation, the
      `legacy.yaml` bootstrap, and the `role_model_policy` sync. Rename the function to match
      what remains.
- [ ] Remove `write_plan_yaml()`. Its only consumer, cycle-0 dispatch, no longer needs the file.
- [ ] In place of the `plan.yaml` left in each unit's log directory, record the prompt actually
      dispatched at the same location. What reproduction and post-mortem need is the text the agent
      received, not a compilation artifact.
- [ ] Adjust `cli.py`'s `compile-plan` command so it no longer touches `legacy.yaml`. Whether the
      command survives at all is decided in PR 9.

**Design / cross-PR notes**: this conversion removes the path that reseeds `legacy.yaml` into
each unit worktree. Today `git worktree add` does not carry ignored files over, so
`ensure_legacy_yaml()` had to be called again per unit worktree for any agent to start at all
(§3.11.2). The native dispatcher requires no seed file in the target repository, so that whole
recovery path becomes unnecessary.

Copying the `.reasona/` configuration (§3.16) is a different matter. Prompt profiles and model
settings are still needed, so that stays.

**Tests (positive + negative)**: cycle-0 dispatch running with a prompt carrying the plan's
corresponding PR section; the prompt recorded in the unit log directory; the narrowed plan parser
still catching manifest defects; the acceptance file still written. On the negative path: a
non-existent `only_index` reported as an error; a plan with a profile conflict rejected before
dispatch; no execution path reading or writing `plan.yaml` after the conversion.

**Rollback**: reverting one commit restores cycle-0 to the previous compilation path. It shares no
files with PR 5, so it can be reverted independently.

## PR 7: Move make-plan's role dispatch to the provider

**Items**:
- [ ] Change `dispatch_role()` in `reasona/plan/orchestrate.py` to call PR 4's dispatcher. Leave
      the role prompts and the RESULT-block parsing contract as they are.
- [ ] Remove the preparation step that copied the the former framework template into each reviewer's worktree.
- [ ] Remove the logic that allocated a port per dispatch.
- [ ] Unify the single retry this module carried on its own with PR 4's retry policy. Do not leave a
      state where two places hold different retry rules.

**Design / cross-PR notes**: make-plan uses only two roles, dev and review, and runs them on
different vendors (`plan-models:` in `.reasona/reasona.yaml`). On the native provider, vendor
separation is the provider choice itself, so the constraint that forced non-overlapping role names
in `role_model_policy` goes away. `plan_reviewer` was a separate role name invented to avoid a
the former framework role-block collision, so after the conversion it survives only as an internal label.

**Tests (positive + negative)**: dev and review each running on their own provider; reviewer
worktree preparation holding up without the the former framework template; RESULT-block parsing working as
before. On the negative path: a dispatch with no artifact handled by the retry policy rather than
passing silently; two reviewers' artifact paths not colliding under concurrent execution.

**Rollback**: reverting this module alone restores make-plan to its previous path. It shares no
files with PR 5 or PR 6.

## PR 8: Add a worktree mutation guard for read-only roles

**Items**:
- [ ] Put functions in `reasona/agent/worktree_guard.py` that record and compare worktree state
      before and after a dispatch. What is compared is the `HEAD` hash and the output of
      `git status --porcelain`.
- [ ] Split roles into write-allowed and read-only. Only dev-shaped roles may write; review, scan,
      and audit roles are read-only.
- [ ] When a read-only role has changed the working tree, revert the change and record the fact in
      that dispatch's diagnostic field. The revert covers modifications to tracked files and new
      commits. A role's artifact file is written to the log directory of the top-level `workdir` by
      absolute path, so it sits outside the worktree and is unaffected by the revert.
- [ ] How that role's result is treated after a revert is decided by the `guard-action` entry under
      `## Open decisions (human)`.

**Design / cross-PR notes**: this guard is needed because one layer of isolation went away.
Previously a review agent ran inside the nested worktree the former framework created, and merge-back covered
only the dev work, so a file a reviewer touched had some chance of never reaching the unit branch.
The native dispatcher runs it in the unit worktree directly, where there is none. The guard is added
instead of restoring the isolation because the nested worktree is the cause of the very incident
(§3.20/§3.21) that made it a removal target.

**Tests (positive + negative)**: the guard not intervening when a read-only role changes nothing; a
dev role's commit left alone by the guard; the state capture seeing both committed and uncommitted
changes. On the negative path: a read-only role's modification of a tracked file reverted and left
in the diagnostics; a read-only role that went as far as committing restored to the previous `HEAD`;
artifacts under `.reasona/` not deleted by the revert.

**Rollback**: removing the guard call returns to the state right after PR 5. Reverting is one commit.

## PR 9: Remove the the former framework dependency and config layer

**Items**:
- [ ] Remove the `legacy` dependency and the two entry-point group registrations
      (`legacy.plugins`, `legacy.adapters`) from `pyproject.toml`, and refresh `uv.lock`.
- [ ] Delete `reasona/legacy_dispatch.py`, `reasona/legacy_config.py`,
      `reasona/plugin.py`, and `reasona/adapters/`.
- [ ] Delete the corresponding test files. Tests for `ocr` and `omp` command construction were
      already moved to the provider side by PR 2, so coverage does not shrink.
- [ ] Remove the `--port` argument from the CLI and every call site. Keep `--job`. The number of
      concurrent units still means something; only the port loses its meaning.
- [ ] Tidy up the `compile-plan` command. `plan.yaml`, which was its output, has no consumer left,
      so either remove the command or narrow it to plan validation only.
- [ ] Delete `.reasona/legacy-template.yaml`, and remove its exception rule along with the
      `legacy.yaml` and `.legacy/` entries from `.gitignore`.
- [ ] Remove the the former framework installation and the per-target-repository seed file copy from the setup
      steps in `README.md` and `docs/INSTALL.md`.
- [ ] Add a new section to `docs/ARCHITECTURE.md` describing the native provider, and attach a
      heading to the existing the former framework sections marking them as history. Do not delete the existing
      sections.

**Design / cross-PR notes**: the architecture document is not deleted because it is the record of a
decision. §3.6, §3.20, §3.21, §3.27, and §3.28 are the basis of this plan itself, and erasing the
basis would force the next person to re-investigate why this went native. The new section is the
single authority for current behaviour, and the existing sections stay, marked "this far was the
record of the the former framework era".

This PR comes last because of the rollback unit. the former framework stays installed even after PR 5, 6, 7,
and 8 are all merged, so a problem found in the conversion can be rolled back to any point before
this PR. Merging this PR is the point where the cost of rolling back rises, and that point is
deliberately placed last.

`.reasona/reasona.yaml` does not change. Role-to-model resolution was always owned by this project,
and the former framework only ever received the resolved value.

**Tests (positive + negative)**: the whole suite passing; nothing in the package importing
`legacy`; no `legacy` left in `pyproject.toml`; the plan execution path holding up in a fresh
repository with no seed file. On the negative path: no code left importing a deleted module; the CLI
producing a clear error when `--port` is passed; no missing step when the setup documentation is
followed as written.

**Rollback**: this PR is the unit with the highest rollback cost, so it stays one commit. Reverting
restores the dependency and the deleted modules together, but PR 5 through 8 already use the native
dispatcher, so a revert alone does not restore the previous behaviour. A real retreat means
reverting PR 5 through 8 as well.

## Open decisions (human)

- [key: retry-policy] Whether to retry a failed dispatch, and how far that should extend.
  - Background: the former framework retried with `max_retries=3` and escalated the model from the second
    attempt (§3.6). dev-ralf has no retry and treats a timeout as an immediate cycle failure.
    `reasona/plan/orchestrate.py` carries a single retry of its own.
  - Options: (i) no retry -- the same as dev-ralf; (ii) a single retry only when no artifact was
    produced at all and the failure was process-level; (iii) a single retry for every role --
    make-plan's current behaviour extended to everything
  - Default if unresolved: (ii)
- [key: turn-budget] Whether to pass a turn budget explicitly, or leave it to the wall-clock limit
  alone.
  - Background: the current value is derived as the product of an effort's base turn count and a
    scope multiplier, and that derivation is why a review role died at 23 turns twice. dev-ralf
    passes no turn budget and uses the wall-clock limit only.
  - Options: (i) pass an explicit per-role value -- preserving what is in effect today while
    creating a configuration surface; (ii) pass nothing and use the wall-clock limit only;
    (iii) pass one only when the tool supports it
  - Default if unresolved: (i)
- [key: guard-action] How to treat a read-only role's result when it has changed the worktree.
  - Background: the revert itself is done by PR 8. What is left to decide is whether that role's
    verdict is still considered valid.
  - Options: (i) revert, then classify that dispatch `ERROR` and let `cycle_gate` handle it;
    (ii) revert but adopt the verdict as-is, leaving the fact in the diagnostics only; (iii) abort
    the whole unit at once
  - Default if unresolved: (i)
- [key: provider-scope] Which providers to include in the first round.
  - Background: the configuration string already parses all of `claude`, `codex`, `agy`, `cursor`,
    `opencode`, `omp`, and `ocr`. What is actually configured today is `claude` and `codex`, and
    `ocr` and `omp` have adapters this project wrote itself.
  - Options: (i) all seven -- an argv builder is a pure function so the cost is low, and cutting the
    set makes an already-parsed configuration fail silently; (ii) only what is actually configured
    (`claude`, `codex`, `ocr`, `omp`); (iii) build all seven but log a warning at run time for an
    unverified provider
  - Default if unresolved: (i)
- [key: session-reuse] Whether to leave session reuse as later work.
  - Background: dev-ralf reuses one session per role across a whole PR (warmup, then `--resume`).
    This project uses a file-handoff convention that reassembles the whole context into the prompt
    every cycle, so there is no session to reuse. Introducing reuse would mean changing the prompt
    assembly convention itself.
  - Options: (i) leave it out of this scope and keep single-shot -- the same as current behaviour;
    (ii) introduce it for review and audit roles only; (iii) include it in this plan
  - Default if unresolved: (i)
- [key: compile-plan-command] What to do with the `compile-plan` CLI command.
  - Background: this command's output is `plan.yaml`, and after PR 6 no code reads that file. Plan
    manifest validation and the profile conflict check remain useful, though.
  - Options: (i) narrow it to a `validate-plan`-shaped command; (ii) remove the command;
    (iii) keep the name and surface and turn only the internals into validation
  - Default if unresolved: (i)
