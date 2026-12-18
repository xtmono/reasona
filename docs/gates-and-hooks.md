# Local CI gate and lifecycle commands

Commands of your own that run inside a `run-plan`. Both are opt-in.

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
  - It runs only when every unit the run was asked for (`--until-pr` and `--skip-pr` included) has shipped, and before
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
