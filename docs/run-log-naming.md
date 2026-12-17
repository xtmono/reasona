# Run-log naming

Where each dispatch writes its prompt, output and log.

## Run-log naming

Every dispatch under `<repo>/.reasona/log/dev/<plan>/<stage>/` (`run-plan`) or
`<repo>/.reasona/log/plan/<plan>/logs/` (`refine-plan`) names its prompt, its answer, and its raw
process log the same way. The plan directory itself (`.reasona/log/dev/<plan>/`, or `--rundir`;
`.reasona/log/plan/<plan>/`) also holds `run.log`: every progress line the run printed, `--quiet` or
not, each stamped with local time and UTC offset (`2026-10-02T14:03:11+09:00 [pr-3] worktree ready`).
The end-of-run summary lands there too, each block under a `[summary]` stamp, and as one JSON line
per run in `summary.jsonl` beside it; a rerun appends below the earlier one.

`<repo>/.reasona/log/plan-history/<plan>/` keeps every version of the plan document that `refine-plan`,
`ship-plan` and `run-plan` read or produced, marked `operator` or `reasona`, and `authorized.md`: the
plan the operator authorized -- the original, the plan `refine-plan` delivered once the operator's next
command reads it, and the operator's own edits and accepted plan changes. Each command's summary
ends by comparing the plan's decisions against it (`decisions: ...`, and `decisions` in
`summary.jsonl`); `<stamp>-<event>.drift.md` beside them holds both wordings of whatever changed.

```
<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-<artifact>_<model><ext>
```

| field | values |
| --- | --- |
| `phase` | `main` · `bugbot` · `compliance` · `pr` · `gh` · `final` · `final-preship` · `ship` |
| `scope` | `r<round>` in `final` · `w<pass>` in `ship` · absent in every other phase |
| `cycle` | `c<N>`, this dispatch's own cycle number (`c0` is real) — or the literal `warmup` |
| `kind` | `dev` · `review` |
| `index` | the reviewer's position in the fan-out, from 1 — present on `review`, absent on `dev` |
| `suffix` | zero or more of, in this order: `consolidate` · `escalate` · `sync` · `conflict` · `ci` · `ship_fix` · `recheck` · `evidence_correction<n>` |
| `artifact` | `prompt` · `out` · `log` |
| `model` | the resolved `agent:model:effort`, with `/` and `:` replaced by `_` |
| `ext` | `.log` for `log`; `.txt` for `prompt` and `out` |

Examples: a plain review-cycle fix is `main-c1-dev-out_claude_sonnet_high.txt`; the second reviewer in a
cycle is `main-c1-review2-out_claude_opus_high.txt`; a final-phase round 1 sync's CI fix is
`final-r1-c1-dev-sync-ci-log_claude_sonnet_high.log`; a ship-plan doc fix on watch pass 2 is
`ship-w2-c1-dev-out_claude_sonnet_high.txt`.

`reasona/run_artifacts.py`'s `DispatchDescriptor`/`build_group()` is the one place this grammar is
implemented — every call site supplies the fields above and never spells a file name by hand. See
`docs/ARCHITECTURE.md` §3.93 for the full design rationale.
