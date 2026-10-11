---
plan: run-log-naming
index_family: arabic
pr_units:
  - index: 1
    title: "Make run_artifacts the authority on dispatch file names"
    type: refactor
    depends_on: []
    files:
      - reasona/run_artifacts.py
      - reasona/pr_cycle.py
      - reasona/ship_plan.py
      - reasona/orchestrate.py
      - reasona/final_phase.py
      - reasona/plan/orchestrate.py
      - reasona/agent/dispatch.py
      - tests/test_run_artifacts.py
      - tests/test_pr_cycle.py
      - tests/test_bounded_recheck.py
      - tests/test_ship_plan.py
      - tests/test_orchestrate.py
      - tests/test_final_phase.py
      - tests/test_multi_reviewer.py
      - tests/agent/test_dispatch.py
      - tests/plan/test_orchestrate.py
      - tests/plan/test_report.py
      - tests/test_cli.py
      - docs/ARCHITECTURE.md
      - docs/plans/03-run-log-naming.md
    acceptance:
      - id: AC-1-1
        cmd: "uv run pytest -q"
        expect: exit0
      - id: AC-1-2
        cmd: "grep -rn 'c{cycle}\\.raw\\.txt\\|c{cycle}\\.log\\|c{cycle}\\.result\\.txt' reasona/pr_cycle.py reasona/ship_plan.py reasona/plan/orchestrate.py"
        expect: exit_nonzero
      - id: AC-1-3
        cmd: "grep -rn 'warmup-' reasona/pr_cycle.py reasona/final_phase.py reasona/plan/orchestrate.py"
        expect: exit_nonzero
      - id: AC-1-4
        cmd: "grep -n 'log_dir / .cycle0' reasona/orchestrate.py"
        expect: exit_nonzero
  - index: 2
    title: "Adopt the phase-first run-log naming scheme"
    type: refactor
    depends_on: [1]
    files:
      - reasona/run_artifacts.py
      - reasona/pr_cycle.py
      - reasona/final_phase.py
      - reasona/gh_pr.py
      - reasona/gh_review.py
      - reasona/ship_plan.py
      - reasona/orchestrate.py
      - reasona/plan/orchestrate.py
      - reasona/agent/dispatch.py
      - reasona/ledger.py
      - reasona/session_store.py
      - tests/test_run_artifacts.py
      - tests/conftest.py
      - tests/test_pr_cycle.py
      - tests/test_bounded_recheck.py
      - tests/test_final_phase.py
      - tests/test_ship_plan.py
      - tests/test_gh_pr.py
      - tests/test_gh_review.py
      - tests/test_multi_reviewer.py
      - tests/test_orchestrate.py
      - tests/agent/test_dispatch.py
      - tests/plan/test_orchestrate.py
      - README.md
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - docs/plans/03-run-log-naming.md
    acceptance:
      - id: AC-2-1
        cmd: "uv run pytest -q"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run python -c \"from reasona import run_artifacts as r; print(r.sanitize_model('ocr:opencode-go/muse-spark-1.2-contributor:high'))\""
        expect: stdout_matches
        pattern: "^ocr_opencode-go_muse-spark-1\\.2-contributor_high$"
  - index: 3
    title: "Give cycle 0 the artifacts every other dispatch has"
    type: fix
    depends_on: [2]
    files:
      - reasona/orchestrate.py
      - reasona/pr_cycle.py
      - tests/test_orchestrate.py
      - tests/test_pr_cycle.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
    acceptance:
      - id: AC-3-1
        cmd: "uv run pytest -q tests/test_orchestrate.py tests/test_pr_cycle.py"
        expect: exit0
  - index: 4
    title: "Write a prompt file for every dispatch, ocr included"
    type: fix
    depends_on: [3]
    files:
      - reasona/agent/dispatch.py
      - reasona/pr_cycle.py
      - reasona/run_artifacts.py
      - tests/agent/test_dispatch.py
      - tests/test_pr_cycle.py
      - tests/test_orchestrate.py
      - tests/test_run_artifacts.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - docs/plans/03-run-log-naming.md
    acceptance:
      - id: AC-4-1
        cmd: "uv run pytest -q tests/agent/test_dispatch.py tests/test_pr_cycle.py tests/test_orchestrate.py tests/test_run_artifacts.py"
        expect: exit0
  - index: 5
    title: "Key a session by the phase that owns its conversation"
    type: feat
    depends_on: [4]
    files:
      - reasona/session_store.py
      - reasona/agent/dispatch.py
      - reasona/pr_cycle.py
      - reasona/orchestrate.py
      - reasona/plan/orchestrate.py
      - tests/test_session_store.py
      - tests/agent/test_dispatch.py
      - tests/test_pr_cycle.py
      - tests/test_orchestrate.py
      - tests/plan/test_orchestrate.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
    acceptance:
      - id: AC-5-1
        cmd: "uv run pytest -q"
        expect: exit0
---

# Run-log naming

A unit's run directory is the only durable record of what each agent was asked and what it answered.
Today its file names are a side effect of `file_key = label or role` in `pr_cycle.run_role()`, and that
one string is simultaneously the file name, the `DispatchTracker` streak key, the `role` written to
`cycles.jsonl`, and `RoleRunResult.role`. The names that fall out are legible only to someone who
already knows the pipeline: `backend-c1`, `backend-escalated-c2`, `final-audit-r1-c1`,
`backend-final-r1-c1`, `ocr_reviewer-c3`, `pr_body-c1`, `cycle0`.

This plan replaces them with names that say which phase, which cycle, which role, which artifact and
which model produced the file, and closes three gaps the original scheme left: cycle 0 wrote no
answer file (closed by PR 3), `ocr` wrote no prompt file (closed by PR 4), and every store-backed
phase's fix dispatches share one conversation (open until PR 5).

## The target scheme

```
<phase>[-<scope>]-<cycle>-<kind>[<index>][-<suffix>]...-<artifact>_<model><ext>
```

One grammar covers every dispatch this repository makes; the table below is the whole vocabulary, and
a value not in it is not producible. Square brackets mark an optional segment, `...` marks a segment
that may repeat, and every segment present is joined to its neighbour by a single `-` except the model,
which is joined by `_`, and the extension, which carries its own dot.

| field | values |
| --- | --- |
| `phase` | `main` · `bugbot` · `compliance` · `pr` · `gh` · `final` · `final-preship` · `ship` |
| `scope` | `r<round>` in `final` · `w<pass>` in `ship` · absent in every other phase |
| `cycle` | `c<N>`, this dispatch's own cycle number — `c0` is real and is kept — or the literal `warmup` |
| `kind` | `dev` · `review` |
| `index` | the reviewer's index within the cycle, from 1; present on `review`, absent on `dev` |
| `suffix` | zero or more of, and concatenated in, this order: `consolidate` · `escalate` · `sync` · `conflict` · `ci` · `ship_fix` · `recheck` · `recurrence` · `evidence_correction<n>` |
| `artifact` | `prompt` · `out` · `log` |
| `model` | the resolved `agent:model:effort`, sanitized |
| `ext` | `.log` for `log`; `.txt` for `prompt` and `out` |

Three of those values need their own sentence.

`warmup` stands where `c<N>` does, for the one dispatch that precedes every cycle. It only ever
produces a log — there is no answer to extract, and its prompt is the provider's own warmup text — so
`main-warmup-dev-log_<model>.log` is the whole shape. It still carries the suffix slot: a `review`
warmup and a `recheck` warmup are two independently resolved models warmed at the same index
(`pr_cycle._warmup_targets()`), and without `recheck` the two would name one file.

`<scope>` is the coordinate a phase nests its cycles inside. The dev half's `final` nests them in
rounds and `ship_plan` nests them in watch passes, so both occupy this one slot rather than each
inventing a segment; every other phase counts cycles directly and leaves it out. `final-preship` runs
after the last round has finished and has no round of its own, which is why it is a phase value rather
than a `final` scope.

`evidence_correction<n>` carries an ordinal because a reviewer can dispatch several corrections in one
cycle — `pr_cycle._correct_incomplete_evidence()` numbers them from 1 in finding order today
(`reviewer-evidence-correction-2-c1.raw.txt`), and dropping that ordinal would put two corrections for
one reviewer, one cycle and one model on one prompt/out/log group.

Worked examples against a real run (project-e `52-decision-reason-and-streaming-traceability-plan/pr-9`):

| today | under this plan |
| --- | --- |
| `cycle0.log` | `main-c0-dev-log_claude_sonnet_high.log` |
| `reviewer-c1.raw.txt` | `main-c1-review1-out_claude_opus_high.txt` |
| `ocr_reviewer-c1.log` | `main-c1-review2-log_ocr_opencode-go_muse-spark-1.2-contributor_high.log` |
| `backend-c1.prompt.txt` | `main-c1-dev-prompt_claude_sonnet_high.txt` |
| `backend-escalated-c2.raw.txt` | `main-c2-dev-escalate-out_claude_opus_high.txt` |
| `bugbot-c1.log` | `bugbot-c1-review1-log_claude_opus_high.log` |
| `compliance-c1.raw.txt` | `compliance-c1-review1-out_claude_sonnet_high.txt` |
| `reviewer-evidence-correction-2-c1.raw.txt` | `main-c1-review1-evidence_correction2-out_claude_opus_high.txt` |
| `backend-c1.raw.txt` (the gh-review fix) | `gh-c1-dev-out_claude_sonnet_high.txt` |
| `pr_body-c1.prompt.txt` | `pr-c1-dev-prompt_claude_sonnet_high.txt` |
| `final-audit-r1-c1.raw.txt` | `final-r1-c1-review1-out_claude_opus_high.txt` |
| `backend-final-r1-c1.log` | `final-r1-c1-dev-log_claude_sonnet_high.log` |
| `sync-r1-conflict-c1.log` | `final-r1-c1-dev-sync-conflict-log_claude_sonnet_high.log` |
| `sync-preship-ci-c1.log` | `final-preship-c1-dev-sync-ci-log_claude_sonnet_high.log` |
| `ship-fix-r1-c1.raw.txt` | `final-r1-c1-dev-ship_fix-out_claude_sonnet_high.txt` |
| `doc-fix-w1-c1.raw.txt` | `ship-w1-c1-dev-out_claude_sonnet_high.txt` |
| `warmup-review-1.log` | `main-warmup-review1-log_claude_opus_high.log` |
| `warmup-recheck-1.log` | `main-warmup-review1-recheck-log_claude_opus_high.log` |
| `warmup-final_audit.log` | `final-r1-warmup-review1-log_claude_opus_high.log` |

`make-plan` shares the dispatch layer and therefore the scheme. Its phases are the same two the dev
half has a `main` for — the consolidate pass and the dev/review convergence loop — and a `final` for
the audit passes and the fixes they drive:

| today | under this plan |
| --- | --- |
| `consolidate-c0.log` | `main-c0-dev-consolidate-log_claude_sonnet_high.log` |
| `consolidate.result.txt` | `main-c0-dev-consolidate-out_claude_sonnet_high.txt` |
| `dev-c3.result.txt` | `main-c3-dev-out_claude_sonnet_high.txt` |
| `review-1-c3.log` | `main-c3-review1-log_claude_opus_high.log` |
| `review-2-c3.result.txt` | `main-c3-review2-out_claude_opus_high.txt` |
| `final-p1.result.txt` | `final-c1-review1-out_claude_opus_high.txt` |
| `dev-c7.result.txt` (dispatched BY a final pass) | `final-c1-dev-out_claude_sonnet_high.txt` |
| `warmup-dev-1.log` | `main-warmup-dev-log_claude_sonnet_high.log` |

The two tables above are together exhaustive for the name shapes this repository produces today; PR 1's
inventory post-condition is what keeps them so.

## Cross-cutting notes

**Model in the name is deliberate.** A mid-run model change — an escalation, or a `reasona.yaml` edit
that `resolve_models_fn()` picks up between rounds — becomes visible in the directory listing instead
of being buried in `cycles.jsonl`. It also means two models never overwrite each other's output.

**Sanitization is not cosmetic.** `ocr:opencode-go/muse-spark-1.2-contributor:high` contains a path
separator, so it cannot appear in a file name at all. `:` is legal on POSIX but is displayed as `/` by
macOS Finder and is parsed as a host separator by `scp`/`rsync`. Both become `_`.

**Every PR depends on the one before it, and two of those four edges are ordering rather than
prerequisite.** The contract edges are PR 2 on PR 1 (it extends the descriptor PR 1 introduces) and
PR 5 on PR 2 (it keys a session by the phase vocabulary PR 2 defines). PR 3 on PR 2 and PR 4 on PR 3
are ordering: either could stand alone, but every PR here edits `reasona/pr_cycle.py` and appends
its own section to `docs/ARCHITECTURE.md`, so reasona serializes them on shared `files` whatever
`depends_on` says. The edge is spelled out anyway, so the order is the author's choice rather than a
scheduling accident. PR 3 sits after PR 2 for a reason of its own: cycle 0's artifacts are then
renamed once, by PR 2, instead of once by PR 2 and again when PR 3 collapses the bespoke path.

**The `gh` phase closes a collision that exists today.** `gh_review._dispatch_fix_and_push()` calls
`pr_cycle.run_role(role="backend", ...)` with no label, into the SAME `rundir` the review loop already
wrote to (`final_phase.run_final_stage()` passes one `rundir` to `run_gh_pr()`, `run_gh_review()` and
its own dispatches alike), and its cycle counter starts at 1 like every other. `file_key = label or
role` therefore resolves to `backend` for both, so a gh-review fix at cycle 1 lands on the very name
the main phase's cycle-1 fix already used. Nothing is lost — `run_artifacts.rotate()` moves the
occupant to `.prev1` — but the two dispatches read as one dispatch's history rather than as two
dispatches, which is precisely what a phase segment fixes. `gh` is its own phase value rather than a
`pr` variant: `pr` is one dispatch that writes a PR body before review starts, and `gh` is a bounded
fix loop against a live PR afterwards.

**Rotation already covers name reuse.** `run_artifacts.rotate()` (shipped in 0.1.59) frees a name by
moving its occupant to `.prev<N>` rather than deleting it. It takes an explicit group today, which is
what makes PR 2's rename safe: the three artifacts of one dispatch no longer share a filename stem, so
a stem-derived group would have silently stopped rotating the prompt and the log.

## PR 1: Make run_artifacts the authority on dispatch file names

**Items**:

- [ ] Add a descriptor to `run_artifacts` carrying what identifies one dispatch's artifacts, and a
      builder returning the `(prompt, out, log)` group for it.
- [ ] Route `pr_cycle.run_role()`, `ship_plan._dispatch_doc_fix()`, `plan.orchestrate.dispatch_role()` and
      `orchestrate.dispatch_unit_cycle0()` through the builder; delete the inline name construction in
      each. `plan.orchestrate`'s `result_path` is the `out` artifact and comes from the builder too —
      its callers (`consolidate()`, `dev_fix()`, `review_all()`, `final_review()`) stop spelling it.
- [ ] Route the warmup log through the builder as well — `pr_cycle.resolve_unit_session()`,
      `final_phase._warm_audit_session()` and `plan.orchestrate.dispatch_role()` each spell
      `warmup-...` inline today, and a warmup is a dispatch like any other.
- [ ] Retire `agent.dispatch.prompt_path_for()`: the builder returns the prompt path, so deriving it
      from the log path a second time is the drift the builder exists to remove.
- [ ] Keep `file_key` as the identity key it already is — `DispatchTracker`, `cycles_log`'s `role`,
      `RoleRunResult.role` — and stop using it to spell file names.
- [ ] `rotate()` takes the built group rather than a hand-assembled argument list at each site.
- [ ] Record the full inventory of name shapes the repository produces, as a test over the builder.

**Design / cross-PR notes**: The names this PR produces are byte-identical to today's. That is the
point: it separates "which string identifies this dispatch" from "what its files are called", so PR 2
changes only the second. Doing both at once would make every failing test ambiguous between a rename
bug and an identity bug.

`file_key = label or role` is not a reliable identity on its own — `pr_cycle.run_role()`'s own
docstring explains why `tracker_key` already overrides it for the reviewer fan-out — which is the
second reason the two concepts must not keep sharing a variable.

`run_artifacts` is extended rather than joined by a new module: it already owns a dispatch's files and
their lifecycle, and the group it rotates is exactly the group being named.

`ship_plan._dispatch_doc_fix()` currently derives its log path by string surgery on `raw_output_path`'s
name, guarded by an explicit `ValueError`. Both the surgery and the guard are replaced by the builder;
the guard's invariant (a collapsed log path would let the dispatch write over the answer file) is
carried by the builder returning three distinct paths, and is pinned as a test.

**Tests (positive + negative)**: Positive — the builder reproduces every name shape in the inventory
above, one case per shape; each call site's artifacts land where the existing tests already assert.
Negative — the builder never returns two equal paths for one dispatch; a descriptor missing a field
the shape requires raises rather than producing a name with an empty segment.

**Rollback**: Revert the commit. No on-disk format changes, so a run in progress resumes unaffected —
`ledger.json` and `session_store` never reference these names, and nothing globs the run directory.

## PR 2: Adopt the phase-first run-log naming scheme

**Items**:

- [ ] Extend the descriptor with `phase`, `scope`, `kind`, `index`, `suffix` and the resolved model —
      one field per column of the field table above, and no value outside it.
- [ ] Supply them at each call site: `run_pr_cycle()` knows its phase and reviewer index,
      `final_phase` knows its round, `gh_pr` its `pr` phase, `ship_plan` its watch pass, and
      `gh_review._dispatch_fix_and_push()` the `gh` phase — the last of these takes it from
      `final_phase.run_final_stage()`, the caller that already owns the rundir it writes into.
- [ ] Carry the correction ordinal `pr_cycle._correct_incomplete_evidence()` already assigns into the
      `evidence_correction<n>` suffix, so two corrections for one reviewer in one cycle are two groups.
- [ ] Emit the target shape, including `.log` for logs and `.txt` for prompts and answers.
- [ ] Add `sanitize_model()` — `/` and `:` become `_` — and apply it to every name.
- [ ] Number reviewers from 1 within a cycle, replacing the `reviewer` / `reviewer_2` /
      `ocr_reviewer` labels as a NAMING input; the labels stay as identity keys.
- [ ] Sweep the test suite for asserted names.
- [ ] Document the scheme in `README.md`.
- [ ] Update `docs/INSTALL.md`'s auto-generated-artifact table in the same commit: its `cycle0.prompt.
      txt`, `cycle0.log`, `*.raw.txt` and `*.log` rows all name shapes this PR retires.

**Design / cross-PR notes**: One deliverable — a rename whose call sites break with it. Splitting it
by phase would leave the tree in a state where two naming schemes coexist and the inventory test
cannot express either.

The dev half's `final` phase nests cycles inside rounds and `ship_plan` nests them in watch passes, so
both put that number in the one `<scope>` slot the field table defines, ahead of the cycle. Neither
gets a segment of its own: two coordinates spelled two ways is the shape a parser cannot keep up with.

`make-plan`'s `final` has no round coordinate — one audit per pass, and one fix after it — so its pass
number IS its cycle and no `r` segment appears. The fix a pass dispatches carries that pass number
rather than the run-wide `st.cycle` it is called with, so an audit and the fix it drove sit adjacent
in a listing. Today both are `dev-c<n>.result.txt`, indistinguishable from a review-driven fix; the
phase is what separates them for the first time.

In the make-plan half the answer file is not extracted from the log: its path is interpolated into
the role's own prompt (`plan.roles`'s builders all take `result_path`) and the role writes the file
itself. Renaming it therefore needs no change in `plan/roles.py` — the path reaches the template as a
string — but it does mean the new name is handed to an agent verbatim, which is the second reason
`sanitize_model()` cannot be optional.

`recheck` is worth calling out: today a bounded recheck dispatches under the same `role="reviewer"`,
`label="reviewer"` as a full review, so the two are distinguishable only by cycle number. The
`recheck` suffix makes the distinction visible for the first time.

The field table above is the single authority on which suffixes exist and in what order they
concatenate, and the builder is the single implementation of it — no call site spells a compound
suffix, even though a dispatch really can carry two (a sync's CI fix carries `sync` and `ci`).

**Tests (positive + negative)**: Positive — the worked-example table above becomes the builder's test
table, every row asserted. Negative — a model spec containing `/` or `:` never reaches a path (assert
on the built path, not on `sanitize_model()`'s return, so the assertion cannot pass while a call site
forgets to call it; AC-2-2 pins the mapping itself and is not a substitute for this); two reviewers in
one cycle never collide; a `final` dispatch in round 2 never collides with the same cycle in round 1;
two evidence corrections for ONE reviewer in one cycle and one model land on two distinct
prompt/out/log groups; a `gh` fix and a `main` fix at the same cycle number in one rundir do too — the
pair that overwrites today.

**Rollback**: Revert the commit. A run in progress resumes under the reverted names; the run directory
holds both schemes, which is untidy but breaks nothing, since no reader parses these names.

## PR 3: Give cycle 0 the artifacts every other dispatch has

**Items**:

- [ ] Route `orchestrate.dispatch_unit_cycle0()` through `pr_cycle.run_role()` instead of calling
      `agent_dispatch.run_role()` directly.
- [ ] Confirm cycle 0 gets the answer file every other dispatch has, extracted from its log the same
      way.
- [ ] Delete the bespoke prompt-file write the direct path needed.
- [ ] Add cycle 0's answer file to `docs/INSTALL.md`'s auto-generated-artifact table — an operator
      reading that table is the reason the file is worth writing at all.

**Design / cross-PR notes**: Cycle 0 is the initial implementation dispatch — the largest single piece
of work in a unit — and it is the one dispatch whose answer is not on disk. It bypasses
`pr_cycle.run_role()`, so it misses answer extraction, artifact rotation, and the session and tracker
handling that path performs.

Merging the paths is the fix rather than duplicating the extraction: two implementations of "what did
this role answer" is the shape this repository already removed once, when `_build_role_description()`
stopped asking roles to write their own handoff file.

Watch for what cycle 0 legitimately does differently — it has no findings to fix and no prior cycle to
compare against. Anything that turns out to be genuinely cycle-0-only stays a parameter of the shared
path, not a second path.

**Tests (positive + negative)**: Positive — a cycle-0 dispatch writes all three artifacts, and its
answer file carries what the log's result event carried. Negative — cycle 0 still consumes no review
budget and records no review verdict; a cycle-0 dispatch that produces no extractable answer is
reported the same way any other empty dispatch is, not as a silent success.

**Rollback**: Revert the commit. Cycle 0 returns to writing a prompt and a log only.

## PR 4: Write a prompt file for every dispatch, ocr included

**Items**:

- [ ] Separate "write the prompt file" from "decide what goes in argv" in
      `agent.dispatch._prompt_for_argv()`.
- [ ] Write the prompt file unconditionally; for a provider with `reads_paths = False`, put the whole
      prompt in argv as today rather than a pointer at the file.
- [ ] Remove the `reads_paths` condition from the file write only, never from the argv decision.

**Design / cross-PR notes**: `ocr` cannot open a path the driver names, so it is given its prompt
inline and — today — no prompt file at all. The two are independent: the file exists for a human
reading the run afterwards, and the pointer exists for the agent. `_prompt_for_argv()`'s own docstring
already records the incident that made the file unconditional for every other provider ("a short
follow-up prompt reached argv directly and left no trace on disk"); `ocr` is the one provider still in
exactly that state.

The pointer must stay conditional. Handing `ocr` a filename it cannot open would silently collapse the
whole assignment into a path — the dead end `--background-file` already hit from another direction.

**Tests (positive + negative)**: Positive — an `ocr` dispatch writes its prompt file, and the file
holds the whole prompt. Negative — the `ocr` dispatch's argv still carries the prompt itself and never
a pointer at that file, at any prompt length; a `reads_paths = True` provider's argv still switches to
the pointer above the threshold.

**Rollback**: Revert the commit. `ocr` stops writing a prompt file; nothing reads it.

## PR 5: Key a session by the phase that owns its conversation

**Items**:

- [ ] Add the phase to `session_store`'s key, beside `(plan_name, stage_name, role, index)`.
- [ ] Name entry files `<phase>-<role>-<index>.json` — the store's own `role`, not the run-log
      scheme's `kind`, since `review` and `recheck` are two keys that share one `kind` and would
      collide; the `sessions/` directory keeps its name.
- [ ] Pass each dispatch's phase through `agent.dispatch.resolve_session()`, in BOTH halves.
- [ ] Update `pr_cycle.warm_unit_sessions()` and the plan half's own warmup for the wider key.
- [ ] Update `docs/INSTALL.md`: its two `sessions/<role>-<index>.json` paths — one per half — carry
      the phase segment now, and the extra warmup per phase is the cost to record beside them.

**Design / cross-PR notes**: Every fix dispatch `run_pr_cycle()` makes resolves
`ResolvedModel.role == "dev"` at index 1 regardless of which phase asked for it — a plain and an
escalated fix both do (escalation changes the model string, never the role), and so do the fix
dispatches the bugbot and compliance scans trigger. One conversation therefore serves all of them
today, together with cycle 0's own implementation dispatch, and project-e `pr-9`'s `sessions/dev-1.json` is
that single entry.

**The final phase is a separate case, and this PR leaves it where it is.** `final_phase.py` dispatches
its fixes through the same `pr_cycle.run_role()` but passes no `(plan_name, stage_name)` pair, and
that pair is what `run_role()` requires before it consults the store at all — so a final-phase fix, a
conflict fix, a sync CI fix and a ship fix resolve no stored session today and still resolve none
after this PR. `run_final_audit()` is deliberate in the same direction: `_warm_audit_session()` holds
its id in a local and hands it over as an explicit `session_id`, which `run_role()` honours ahead of
the store. Giving the final phase a stored session would be a different deliverable and is not in this
plan.

**Both halves, because both have the defect.** `make-plan`'s final loop calls `_dev_fix_and_gate(...,
from_final_review=True)`, which reaches `dev_fix()` and dispatches under the same
`DEV_SESSION_ROLE` a review-driven fix uses — so on the plan side one `dev` conversation spans `main`
and `final`, where on the dev side it spans `main`, `bugbot` and `compliance`. Different phases, one
defect, and the two halves resolve through one `agent.dispatch.resolve_session()`; fixing one and not
the other would leave a single function with two contradictory contracts.

`make-plan`'s `review` sessions are already per-phase in effect (`review_all` is the only caller), and
its final audit resolves `FINAL_AUDIT_ROLE`, which `resolve_session()` exempts from the store
entirely. Neither changes behavior here; both gain the phase segment so one naming rule covers every
entry file.

**This PR deliberately splits the dev conversation, and the cost is accepted, not overlooked.**
Warmups multiply by the number of store-backed phases that dispatch a fix — `main`, `bugbot` and
`compliance` — and a compliance fix no longer remembers what the main phase's dev already tried. It is
recorded here so a later reader does not "optimize" it back: a phase's fixes answer a different
question — a compliance finding is not a continuation of a review finding, and a bugbot finding is not
a continuation of either — and one conversation carrying all of them makes each phase's context an
accident of what ran before it.

Interacts with 0.1.58's `session_model_swappable`: within a phase, a model change now keeps the
conversation, so escalation continuity is preserved at the level where it was the point. Across
phases, this PR is what ends it.

**`session_store.clear()` needs no change.** It removes the whole `sessions/` directory per stage
(`shutil.rmtree`), so it wipes every phase's entries whatever the key shape is. `--restart` is
therefore also what clears any entry left in the old key shape by an earlier version.

An in-flight run does not find its old entries after this ships, because the key changes. That costs
one warmup per role and is not a failure; it is called out so the extra warmups are not read as a bug.
`session_store.load_session()` already treats a missing entry as "warm fresh".

`ship-plan` is out of scope: it calls `agent_dispatch.run_role()` with no `session_id` at all, so it
has no session store and no `sessions/` directory to key.

**Tests (positive + negative)**: Positive — two phases dispatching the same role/index resolve two
distinct entries and two distinct ids, in each half; entries land under `sessions/` with the phase in
the name; within one phase a later cycle still resumes the entry the first cycle warmed. Negative —
one phase never reads another's entry; the two halves never read each other's, whatever the phase; a
`supports_session = False` provider and `FINAL_AUDIT_ROLE` still write no entry under any phase;
`clear()` removes every phase's entries for a unit (it already does — the test pins that the wider key
did not quietly narrow it).

**Rollback**: Revert the commit. Entries written under the wider key are ignored by the reverted code,
which warms fresh — the same benign cost as rolling forward.

## Open decisions (human)

- [key: escalate-suffix-position] Where does the escalation marker sit in the name?
  - Options: (i) a suffix in the suffix slot — `main-c2-dev-escalate-out_claude_opus_high.txt` ·
    (ii) appended to the model — `main-c2-dev-out_claude_opus_high_escalate.txt` · (iii) omitted,
    since the model already differs from the phase's default
  - Default if unresolved: (i)
  - Rationale for the default: the suffix slot already carries every other "this dispatch is a
    variant" marker (`conflict`, `ci`, `sync`), and (iii) is not equivalent — an escalation whose
    model happens to equal the plain dev model would become invisible.
  - decided: (i) — the suffix slot is where a variant marker already lives, and it stays readable
    when one dispatch carries two markers at once (a sync's CI fix carries `sync` and `ci`)
- [key: prev-retention] Does `.prev<N>` accumulate without bound?
  - Options: (i) unbounded — one generation per restart, kept · (ii) keep the newest N and delete
    older ones · (iii) unbounded, plus a `reasona` subcommand to prune a run directory
  - Default if unresolved: (i)
  - Rationale for the default: rotation only fires on a restart or an interrupted resume, so growth
    is bounded by how often an operator restarts, and the whole point of 0.1.59 was that those are the
    generations worth keeping.
  - decided: (i) — a generation exists only because a run was restarted or interrupted, so the count
    is already small, and deleting the oldest would discard the first failure, usually the one worth
    reading. (iii) is a new subcommand and belongs to its own plan if it is ever wanted.
- [key: stale-session-entries] What happens to entries an older version left in `sessions/`?
  - The directory keeps its name, so a repository upgraded mid-plan ends up with old-key entries
    (`dev-1.json`) beside new-key ones (`main-dev-1.json`) in one directory.
  - Options: (i) ignored — never read, and removed by the next `--restart`'s `clear()` ·
    (ii) deleted on the next run · (iii) migrated entry-by-entry into the `main` phase
  - Default if unresolved: (i)
  - Rationale for the default: (iii) cannot be done honestly for the one entry that matters —
    `dev-1.json` served several phases and records none of them, so placing it under `main` writes a
    guess down as a fact. (ii) removes a conversation id an operator may still be reading.
  - decided: (i) — and it does not arise for this plan at all, which runs against a repository that
    has never been through `run-plan`
