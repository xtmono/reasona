# CLI reference

Commands and flags.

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
