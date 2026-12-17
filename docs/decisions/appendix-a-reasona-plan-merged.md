## Appendix A: reasona-plan merged into this package (`reasona/plan/`)

`reasona-plan` (the `plan-ralf` successor, the upstream PRD/plan-authoring layer this project
consumes) started as a separate installable package/repository because it could not import this
one. Both projects' own `config_file.py` was designed from day one to share
`~/.reasona/reasona.yml` (`dev-models:`/`plan-models:` namespaced siblings, same file) and
`.reasona/log/{dev,plan}/` (same top-level boundary, tool-name-segmented). Merged into this package
so `reasona run-plan` and `reasona refine-plan` (the former `reasona-plan run`) are one
installed CLI, one test suite, one architecture doc.

**What changed mechanically**: `reasona_plan/`'s 17 modules moved under `reasona/plan/`
(import paths rewritten `reasona_plan.*` → `reasona.plan.*`). `config_file.py` and the
role-dispatch modules were genuinely unified (deleted from `reasona/plan/`, not duplicated) rather
than moved, since reading them side by side confirmed they were functionally identical modulo one
role-name mapping:

- `config_file.model_for(role, cfg, *, models_key="dev-models")` gained the `models_key` parameter;
  `reasona.plan.model_config` passes `models_key="plan-models"` explicitly, every dev call site
  keeps the default and is unaffected.
- **`reasona-plan`'s own review role was renamed `reviewer` → `plan_reviewer`.** reasona's own
  `review` role already used the dispatch role name `reviewer`, and the dispatch engine reasona
  used at the time keyed its per-role provider policy by that name. Sharing it between two tools
  that could resolve to different adapters would make each tool's own sync silently clobber the
  other's the moment they ever diverged (they happened to already agree, `claude` both places,
  which is exactly the kind of coincidence that hides a real design bug until it doesn't).
  `plan_reviewer` is a new, disjoint role name — `reasona.plan.orchestrate`'s dispatch calls use
  `role="plan_reviewer"` instead of `role="reviewer"`.
- `model_config.py` (7 dev roles vs. 3 plan roles, different env-var namespaces) and
  `prompt_profile.py` (different default profile, `rust-dev` vs. `default-plan`) stayed genuinely
  separate — different role vocabularies, no shared behavior to unify.
- The `omp` adapter unified the same way `config_file.py` did — the two `OmpAdapter` classes were
  byte-identical except docstring project-name text (`reasona/agent/providers/omp.py` today).
- `cli.py` was NOT moved. `reasona/cli.py` gained a `refine-plan` subparser
  (`_cmd_refine_plan()`) mirroring the former standalone `reasona-plan run` subcommand's arguments
  one-for-one; the standalone `reasona_plan.cli` module (and its own `main()`/`build_parser()`)
  no longer exists.

**What stayed exactly as designed**: `reasona.plan.orchestrate.paths_for()` still roots runtime
state at `<workdir>/.reasona/log/plan/<plan_name>/`, disjoint from `reasona.ledger`'s own
`.reasona/log/dev/<plan>/<pr>/` — nothing about the merge changed where either tool's state lives,
only that both now ship from the same package.

The sections below are reasona-plan's own architecture history, preserved as written (module paths
in that history still read `reasona_plan/...` — historical record of what was true when each
decision was made, not a claim about where the code lives today; see the directory tree above for
the current layout).

### A.0 What this document is

A record of the design decisions made while porting the `plan-ralf` Claude Code skill
(`target-dev-plugins/plugins/dev/skills/plan-ralf/`) into this deterministic Python CLI,
and why. It follows the same shape this document's own §0-§4 use: a numbered log of confirmed
decisions/findings. Several decisions are "reuse X, because reasona already proved it" rather
than independent design.

### A.1 Bootstrap: reuse reasona's simplifications, don't re-derive them

`reasona` had already replaced `dev-ralf`'s raw external-CLI dispatch (`run.py` + Monitor + PTY +
session `--resume`) with a batch call into the dispatch engine it used at the time. This project
reused that same dispatch module structure near-verbatim rather than re-evaluating raw-CLI dispatch
from scratch — the tradeoff already proved out for one product in this family, and plan-ralf's
roles (dev/review/final_audit) are the same shape of "one role, one prompt, one artifact" as
dev-ralf's. Both halves now dispatch through `reasona/agent/` (§3.37).

#### A.1.1 What batch dispatch costs plan-ralf specifically: session reuse

dev-ralf/plan-ralf's own dispatch design relies on `--resume`/session ids so a role can be
re-dispatched cheaply on a later cycle, remembering its own prior turns. The batch dispatch had no
session to resume — every dispatch was a fresh process (same as reasona's own role dispatch at the
time; §3.39 records the later session reuse).
This matters more for plan-ralf than for dev-ralf, because plan-ralf's **confirm+regression mode**
(roles.md) explicitly depends on a reviewer/final-audit role "remembering" its own prior findings so
it does not re-scan a whole plan from scratch every cycle (measured in plan-ralf's own
`reference/rationale.md`: a fresh final review timed out; the same final **resumed** returned PASS
in 213s).

The fix carries no runtime cost: roles.md's own templates already state the confirm+regression rule
to the role **in words**, handing it "your own prior findings + the dev's last CHANGES" as prompt
text rather than relying on the model recalling its own history. `reasona_plan/roles.py`'s prompt
builders (`review_prompt`, `final_review_prompt`) do exactly this — `state.py` persists each
reviewer's last VERDICT+BLOCKING (and the dev's last CHANGES) across cycles, and the next cycle's
prompt embeds that text explicitly. A fresh dispatch with the right context in the prompt behaves
the same as a resumed session for this purpose; the only thing genuinely lost is the token cost of
restating that context every cycle, which the same tradeoff reasona already made for dev-ralf's
own roles.

### A.2 The artifact-file handoff convention, extended to RESULT blocks

reasona's `pr_cycle.py` convention: "the role's actual output is the artifact file, never the
dispatch return value" — for a dev-ralf role, that artifact is a code diff on disk. plan-ralf's
`dev`/`consolidate` roles have the same shape (the plan file, edited in place, is the artifact). Its
`review`/`final_audit` roles have **no file edit at all** — their entire output is the
machine-parseable RESULT block (`VERDICT: PASS|FAIL` + BLOCKING/NON_BLOCKING). Trusting the batch
dispatch's own summarised return text for that block is not safe (nothing guaranteed the summary
preserves an exact multi-line block verbatim), so every prompt in `roles.py` explicitly
instructs the role to **write its RESULT to a named file**, and `orchestrate.dispatch_role()` reads
that file back after the dispatch returns — the same "artifact is truth, not the return value"
principle, just applied to a text block instead of a diff. **Superseded by §3.386: the role gives the
RESULT block as its final answer, which `dispatch_role()` extracts from the dispatch log.**

### A.3 `config_file.py` shares reasona's `reasona.yml`, not a new file

`reasona/config_file.py`'s own docstring already reserved a `plan-models:` top-level key in the
shared `~/.reasona/reasona.yml` / `<workdir>/.reasona/reasona.yml` file, next to its own
`dev-models:` key, explicitly for this project. `reasona_plan/config_file.py` was the first real
consumer of that reservation: same `GLOBAL_CONFIG_PATH`, same project-config path convention,
different top-level key. (Post-merge: this is now literally the same FILE, `config_file.py`
itself — see the merge summary above.)

### A.4 Escalation overflow counts `escalated`, never `entries`

plan-ralf's `reference/rationale.md` records a measured false-positive: a well-authored, cleanly
converged plan can legitimately carry several open decisions (external gates, promotions, config
choices) with **zero** escalations — a healthy plan surfaces decisions, it does not necessarily get
mechanically/semantically stuck on any of them. An escalation specifically marks a place where the
convergence loop got stuck (recurring finding, reviewer conflict, final<->reviewer oscillation, or
the code-detail treadmill boundary) — a fundamentally different signal from "the plan has open
questions for a human". `report.py`'s escalation-overflow warning is gated on `check_plan`'s
`open_decisions.escalated` count specifically (`report.render()`), never `open_decisions.entries` —
counting raw entries would tell a clean, well-decomposed plan with six ordinary open decisions and
zero escalations that it "needs re-work", which is exactly the false alarm plan-ralf's own
rationale.md warns against.

### A.5 Convergence & escalation policy — implementation notes

SKILL.md's four non-convergence modes and where `orchestrate.py` detects each (see that module's own
docstring table for the summary — this section adds the "why" for two non-obvious choices):

- **Recurrence and final<->reviewer oscillation share one detector.** `finding_key.recur()` does not
  filter by `phase` when scanning `cycles.jsonl` — it matches by scope + Jaccard similarity across
  every record regardless of whether it came from a `review` or `final` phase entry. That means a
  key that FAILed in a review cycle and then FAILed again in the final audit scores the same
  "recurrence" as a key that FAILed twice in the review phase. This is not an approximation of two
  separate mechanisms — plan-ralf's own SKILL.md table lists them as distinct *modes* (different
  narrative), but the *mechanical signal* is the same edit-invariant key re-appearing, so one
  detector legitimately covers both. The one record it skips is the finding's own: `review_all()`
  and `final_review()` log a cycle before `_tag_recurrence()` looks it up, so `recur()` takes the
  `(cycle, phase)` being judged and ignores that record. Without the skip every finding matched
  itself and escalated on first sight — measured on plan 07 (2026-09-15), 40 of 41 findings, each
  turned into an undecided Open decision.
- **A finding about an open decision is keyed by the decision, not by its wording.** A reviewer that
  asks for an operator choice restates the ask every cycle, against a document that has meanwhile
  grown another escalation entry, and the `[key: ...]` names it cites are inline code, which
  `tokens()` strips. Measured on plan 07 (2026-09-16): one such ask ran for six cycles, its
  rewordings scoring 0.14 to 0.52 Jaccard, so escalation drop — exact key equality — missed every
  re-raise and the run ended at `max_cycles` with five duplicate Open-decision entries the dev had
  added, one per cycle. A finding whose plan line falls inside `## Open decisions (human)` and which
  names entries therefore gets scope `decision` and the key `decision|<key>+<key>`
  (`open_decisions.decision_keys_cited()`), and `finding_key.covered_by_escalated()` treats a
  re-raise naming a SUBSET of an escalated entry's keys as already escalated. Naming a key outside
  that set is not covered: it carries something the human has not seen. Replayed over that run's
  `cycles.jsonl`, five of the six re-raises drop.
- **Code-scope demotion runs on every finding, not just cycle >= 1 obviously code-scoped ones**,
  because a finding's scope (`repo`/`pr`/`plan-level`) is only knowable AFTER
  `finding_key.make_key()` resolves it — the reviewer's own BLOCKING line does not self-report
  scope. `_tag_recurrence()` therefore recomputes the key for every finding it touches rather than
  trusting a scope decided earlier in the pipeline, so it behaves correctly regardless of which
  phase produced the finding list.

### A.6 What was deliberately NOT ported

- `tools/run.py`'s PTY/pgid/process-tree/leaked-fd-drain machinery — pure dispatch plumbing that
  the batch dispatch call already subsumed at the time. §3.37 later ported `run.py` as
  `reasona/agent/runner.py`.
- `tools/render_claude.jq` — live stream-json rendering for a Monitor watching a raw CLI's stdout.
  There was no raw per-event stream to render under the batch dispatch; the role's result was read
  back from the artifact file after the dispatch completed, not observed live.
- Per-role CREDIT-BURN / rate-limit-object detection (dispatch.md's `"status":"allowed"` vs.
  `overageStatus` telemetry parsing) — that detection reads raw stream-json events a specific CLI
  tool emits, which the batch dispatch did not surface at this layer. A dispatch failure surfaced as
  a non-zero exit code or a missing/unparseable result artifact, handled generically rather than
  classified into "real exhaustion" vs. "healthy telemetry". §3.38 records the exhaustion
  classification added later (`DispatchKind.MODEL_UNAVAILABLE`).

### A.8 Source-level review — confirmed gaps closed

A source-level review (against plan-ralf's SKILL.md/roles.md/rationale.md directly, not against this
project's own tests) found several places where the initial port's implementation diverged from the
policy it claimed to implement. Recorded here in the reasona style: what was wrong, why it
mattered, and what changed. Grades follow the review's own severity split.

#### A.8.1 Grade A — policies that were implemented but structurally could not fire

**A-1. Final<->reviewer oscillation could never be detected (key mismatch).** `final_review()`
originally logged findings to `cycles.jsonl` as `[{"desc": b} for b in r.blocking]` -- no `ref`.
`finding_key.make_key()` resolves scope from `ref`; without one, a repo-scoped finding
(`crates/target-core/src/verdict.rs:88 — ...`) got logged as `plan-level` instead of `repo`.
`review_all()`, by contrast, already extracted `ref` via `_parse_finding()` before logging. The SAME
finding therefore got two different scopes depending on which phase raised it, and
`finding_key.recur()` skips a candidate the instant its scope disagrees with a logged record's -- so
a key that FAILed in review and then FAILed again in the final audit could never match its own
earlier record. **Fixed:** `final_review()` now runs every BLOCKING line through the same
`_parse_finding()` review_all() uses before logging, so both phases key identically.

**A-2. The code-detail treadmill boundary could never be reached.** `review_all()` demoted cycle>=1
repo-scoped findings to NON_BLOCKING (policy P) BEFORE calling `finding_key.append_cycle()`, so only
the surviving (non-repo, or REGRESSION-tagged) findings were ever written to `cycles.jsonl`.
`finding_key.codedepth()` detects the treadmill by reading that same log for >=2 consecutive cycles
dominated by NEW repo-scoped BLOCKING -- a signal that, by construction, could never appear once
demoted findings stopped being logged at all. **Fixed:** `review_all()` now logs the
post-escalation-drop, PRE-demotion set (`after_drop`); demotion still governs the verdict/dev-fix set
(`kept`) but no longer hides the signal from the detector whose entire job is to watch for exactly
this pattern.

**A-3. Escalation drop trusted only the run's own self-report.** `_effective_escalated_keys()`
(formerly the escalation-drop check) read only `state.escalated_keys`, populated exclusively by
parsing the dev's own `ESCALATED:` RESULT field. SKILL.md's "State & recovery" names the PLAN FILE's
`## Open decisions (human)` `[key: ...]` tags as the durable truth, not the run's ledger. Two real
failure modes followed: a lost/corrupt `state.json` resurrected an already-escalated finding on
resume, and a dev that wrote the Open-decisions entry correctly but omitted the `ESCALATED:` field
(nothing enforces that field matches what was actually written to the plan) left the same finding
re-raised as BLOCKING every subsequent cycle -- the exact failure mode `finding_key.py`'s own module
docstring names as what "let the tool derive it" is meant to prevent, recurring one layer up.
**Fixed:** `_plan_escalated_keys()` re-parses the plan file's own `open_decisions.keys` (via
`check_plan.check()`) every cycle and unions it with `state.escalated_keys` before any
escalation-drop or recurrence check.

#### A.8.2 Grade B — control-flow gaps against SKILL.md's own error table

- **B-1 (advisories dropped).** SKILL.md: a format-gate advisory is "a candidate for the next
  DEV_FIX", not merely something to print in the Report. `_advisory_findings()` now appends each
  advisory to the dev-fix blocking list, tagged `ADVISORY` (never counted toward the verdict, never
  logged to `cycles.jsonl` -- it is context, not a finding).
- **B-2/B-3 (dev RESULT FAIL wasn't retried before ABORT in two paths).** SKILL.md's error table
  applies "re-dispatch once; still FAIL -> ABORT" to EVERY dev dispatch. The consolidation pass and
  `_drive_format_gate()`'s format-only fixes both skipped straight to ABORT (or, for
  `_drive_format_gate`, didn't check `dr.result` at all and just kept re-running the gate against an
  unfixed plan). Both now retry once before raising `AbortRun`, same as the main blocking-fix path
  already did.
- **B-4 (concurrent reviewers could race each other's teardown).** The batch dispatch at the time
  left a detached server per `cwd`, so one reviewer's teardown could stop a still-running sibling's
  server when N>1 reviewers shared one `cwd`. Concurrent `review_all()` dispatch now gives each reviewer its
  own throwaway `git worktree` (git repos only; a non-git `--workdir` falls back to sequential
  dispatch rather than trusting an unisolated race).
- **B-5 (a dispatch failure was indistinguishable from "wrote nothing").** `dispatch_role()`
  discarded the dispatch's `DispatchResult` entirely. It now retries once on a non-zero exit
  with no artifact, and if the artifact still doesn't exist, returns `[dispatch failed] exit=<n>
  stderr_tail=<...>` instead of an empty string -- `parse_review_result`'s unparseable fallback still
  fires (correctly), but the reason is now visible in logs/reports instead of silently absent.
- **B-6 (NON_BLOCKING was overwritten every cycle, not accumulated).**
  `state.unaddressed_non_blocking` is now a running union across the whole run (`orchestrate.run()`),
  not a per-cycle snapshot -- and also folds in code-scope-demoted findings (SKILL.md item F's other
  half), which previously had nowhere to surface at all once demoted.
- **B-7 (`append_cycle`'s `unkeyable` warning was silently dropped).** `review_all()`/
  `final_review()` now propagate that warning into `RunResult.warnings` when a finding's description
  tokenizes to nothing.

#### A.8.3 Grade C — reporting and error-handling gaps

`report.py` now prints per-reviewer final verdicts and the consolidation before/after summary (both
were computed and stored but never rendered); renders each Open-decisions entry's
`Options`/`Default if unresolved`/`decided` lines plus a note when `decided:` is absent (reasona
refuses to start on an undecided entry); measures escalation overflow against
`state.total_blocking_raised` -- ALL BLOCKING raised across the run, not `open_decisions.entries`
(§A.4 already covered why the denominator must not be the raw entry count; this closes the same gap
for the OTHER operand, which was also wrong); reads `INCOMPLETE`'s remaining BLOCKING from
`state.last_blocking` (whichever phase most recently produced it) instead of `final_last_blocking`
alone, which stayed empty for a run that exhausted `max_cycles` inside the review phase; and echoes
the run's actual `--dev`/`--review`/`--final-audit`/`--max-cycles` flags in the re-run command.
`orchestrate.run()` also now checks the plan file exists before touching it, aborting cleanly
(SKILL.md: "File missing -> abort") instead of letting `shutil.copy()`'s `FileNotFoundError`
propagate as a traceback.

#### A.8.4 Prompt fidelity and the move to file-based templates

The initial port compressed roles.md's prompt templates into short Python f-strings, dropping detail
roles.md carries for a REASON (measured false-positive/infinite-loop prevention, not padding) -- the
omission-hunt's five subtypes, the four in-scope reconcile checks' individual evidence requirements,
the `MEASUREMENTS ARE NEVER BLOCKING` paragraph, the Open-decisions "section is EXPECTED, not a
stub" clarification, the security-sensitive-info detection patterns and non-destructive-fix guidance,
confirm+regression's "restate once, then escalate" rule and its explicit ban on drilling into
adjacent code, the consolidate merge procedure's edge-reassignment detail, the dev-fix
drift-discipline (i)-(iv) rules, and (the most consequential loss -- not a compression but a missing
POLICY half) the dev-fix prompt's own escalation-avoidance-audit warning: "NEVER escalate a real
format/completeness/reconcile defect to dodge fixing it -- the final review audits this." That line
is the dev-side half of policy J; without it in the prompt, nothing tells the dev the final review
will check for exactly this dodge.

**Fixed two ways.** First, every prompt was rewritten back to full fidelity against roles.md,
restoring all of the above. Second, and independently of the fidelity fix, the prompt TEXT was moved
out of Python string literals entirely into `reference/prompts/<profile>/*.md` (`string.Template`
placeholders, filled by `roles.py`), resolved through the same project-then-global-then-packaged
chain `prompt_profile.py` implements -- mirroring reasona's own prompt-profile pattern, so a
target repo (or an operator) can override any role's prompt without editing this project's source.
See `prompt_profile.py`'s own module docstring for why the DEFAULT profile is named `default-plan`, not
`generic` (reasona's own default profile name): both projects share one `.reasona/prompts/` tree
and both ship a role called `review`; had this project's default profile also been named `generic`,
resolution would have silently found `~/.reasona/prompts/generic/review.md` on any machine that
already ran reasona's own setup instructions -- which is dev-ralf's *code*-review prompt, not
plan-ralf's *plan*-review prompt. That collision was caught before shipping, not after, by checking
this exact machine's `~/.reasona/prompts/generic/` during development and finding the file already
there.

**A first fix used a `reasona-plan/` product-namespace directory segment instead of a distinct
default profile name** (`.reasona/prompts/reasona-plan/<profile>/<role>.md`); that was replaced with
the current, simpler shape (`.reasona/prompts/<profile>/<role>.md`, `DEFAULT_PROFILE = "default-plan"`)
on request, since a single well-chosen default profile name achieves the same disjointness without
an extra directory level. One consequence worth naming: resolution now navigates the packaged tree
via `Traversable.joinpath(profile, ...)` rather than importing `reasona_plan.reference.prompts.
<profile>` as a dotted submodule, because `default-plan` (like any profile name containing `-`) is not a
legal Python identifier and could never be part of an import path.

#### A.8.5 A second-round review found A-2's detection fix was only half the policy

A follow-up source-level review confirmed §A.8.1's A-2 fix closed the DETECTION half of the
code-detail treadmill policy (`boundary_reached` could now actually turn `true`) but found the ACTION
half never fired.

**A-2 continued. `boundary_reached` was detected but never dispatched.** `orchestrate.run()` called
`_collapse_codedepth(blocking)`, where `blocking` is `review.blocking` (`kept` -- the POST-demotion
set). By the cycle `boundary_reached` can turn true (cycle >= 1), every repo-scoped finding has
already been demoted out of `kept`, so `_collapse_codedepth()` always found zero repo-scoped findings
to collapse and returned its input unchanged -- SKILL.md's "collapse ALL remaining repo-scoped
BLOCKING into ONE `## Open decisions (human)` entry" never produced that entry. The human never saw
the deferral, the dev never received it, and nothing recorded that residual code-level concerns had
been handed off to `/dev-ralf`'s per-PR review. **Fixed:** the boundary check now collapses `blocking
+ review.demoted` (the CURRENT cycle's demoted repo-scoped findings, restored), not `blocking` alone.

**N-2 (new). No "fires once per run" guard.** SKILL.md's own boundary-policy sentence ends "Fires
once per run" -- once fixed, a run that keeps drilling past the boundary would otherwise re-collapse
and re-append a fresh deferral entry every remaining cycle. **Fixed:** `state.State.
codedepth_deferred` (a new field) gates the collapse to the first cycle it fires; every subsequent
cycle with `boundary_reached: true` skips the collapse instead of repeating it.

**N-1 (new). Escalation drop's key set was wider than SKILL.md scopes it.**
`_plan_escalated_keys()` read `open_decisions.keys` -- every `[key: ...]` tag in the plan's `##
Open decisions (human)` section, regardless of whether that entry carries an `escalated:` tag.
SKILL.md scopes escalation drop to `escalated: ... [key: ...]` entries specifically; a plain human
decision that happens to carry its own `[key: ...]` (e.g. a repo-scoped path with no line number,
which collides with a possible `recur()` key) would have been silently treated as already-escalated.
Real-world collision risk was low (a human-written slug rarely takes the literal
`plan-level|...`/`PR-<n>|...`/`path[:line]` key shape), but the gap was real. **Fixed:**
`check_plan._open_decisions()` now returns a separate `escalated_keys` list (only blocks where
`escalated:` matched), and `_plan_escalated_keys()` reads that field instead of the unfiltered
`keys`.

### A.11 Runtime state moved from `.tmp/plan-ralf/` to `.reasona/plan/`

`orchestrate.paths_for()` used to root every runtime artifact (`state.json`, `cycles.jsonl`,
`draft.orig.md`, per-role logs) at `<workdir>/.tmp/plan-ralf/<plan_name>/`. Once this project
shared `<workdir>/.reasona/` with reasona (§A.3), keeping runtime state under a completely different root (`.tmp/` here,
`.reasona/log/` -- now `.reasona/dev/`, see this document's own §3.11.3 -- there) was an unnecessary
second convention for an operator working across both tools to keep straight, on a repo
(`target-repo`) that runs both against the same `--workdir`.

**Fixed**: `paths_for()` now roots at `<workdir>/.reasona/plan/<plan_name>/` (later renamed again to
`.reasona/log/plan/<plan_name>/`, §A.14) -- the tool-name segment (`plan` here, `dev` in
reasona) is what keeps the two tools' state from ever colliding, not a different top-level
directory. This project's own state has no PR-unit sublevel to begin with (the whole plan document is
one dev<->review unit, not decomposed per PR the way reasona's execution is), so it stops one
level shallower than reasona's own layout.

### A.13 `model_config.write_resolved_config()` removed -- dead code, no caller ever existed

Found while auditing reasona's own equivalent (this document's own §3.17): reasona's version
at least had one real call site, just a poorly-scoped one (single role, overwritten each compile, no
plan/PR/cycle tag). This project's own `write_resolved_config()` had none at all -- grepped the whole
package and test suite, zero callers, zero tests. Removed outright.

### A.14 `.reasona/plan/` renamed to `.reasona/log/plan/`, matching reasona's own `.reasona/log/`

reasona found a real data-loss bug (this document's own §3.18): a PR unit's `cycles.jsonl`/
`.reasona/memory/` were being written inside that unit's own git worktree instead of the top-level
repo, and lost outright when the worktree was deleted on a successful merge. The fix there settled
on `.reasona/log/` as the single named boundary for "anchored to the top-level repo, never copied
into a worktree" -- `.reasona/dev/` became `.reasona/log/dev/`.

This project has no per-PR-unit worktrees and no `cycles.jsonl`/memory equivalent, so the data-loss
bug itself does not apply here -- `_make_reviewer_worktree()`'s throwaway per-reviewer worktrees
(§A.8.2, B-4) are removed right after each dispatch, never holding anything of this project's own that
needs to survive past that. Renamed `.reasona/plan/` to `.reasona/log/plan/` anyway, purely so the
two sibling tools share the same boundary NAME on a repo that runs both (`target-repo`) --
an operator reading this document for what `.reasona/log/` means gets the same answer regardless of
which section they opened first.

### A.15 Ported dev-ralf's `omp` CLI support the same way reasona ported `ocr`

dev-ralf reverted its general external-CLI choice from `kilo` back to `opencode` (`kilo`, adopted to
work around an `opencode --format json` hang, went on to show the identical silent-hang defect in
production despite passing local verification before adoption) and, in the same commit, added `omp`
(Oh My Pi) as a new supported CLI, in both `dev-ralf` and `plan-ralf`'s own `reference/dispatch.md`.

The `opencode`/`kilo` revert itself does not port -- dev-ralf's `reference/dispatch.md` documents a
raw external-CLI dispatch mechanism (its own warmup/session/Monitor management). At the time, the
dispatch engine's own adapter layer owned CLI invocation, not this project. Neither `opencode` nor
`kilo` appeared anywhere in this project's own code.

`omp` support DOES port, the same way reasona's own `ocr` adapter did (§3.29 for the full
rationale): `reasona_plan`'s new `omp` adapter was byte-identical to reasona's and was unified into
one during the merge (`reasona/agent/providers/omp.py` today). It was deliberately single-shot,
never `--resume` -- no cross-call session existed then for ANY adapter to reuse (§A.1.1), so `omp`
ran exactly once per spawn with the complete prompt and never received `--mode json` or `--resume`.
§3.39 records the later session reuse.

### A.16 The plan half gets a worktree and a guard -- the reviewer-worktree docstring's retired premise

`refine-plan` had neither of the two protections `run-plan`'s own dev half carries -- a disposable
worktree per run, and a guard that reverts a read-only role's stray write (§3.37's table row,
`reasona/agent/worktree_guard.py`). Every role, including the single-reviewer default
configuration, ran directly in the operator's own checkout, and nothing checked what a role left
behind.

**Why: `_make_reviewer_worktree()`'s own docstring.** The one worktree the plan half already had was
per-reviewer, created only when `len(reviewers) > 1 and paths.is_git_repo` -- concurrent reviewers
needed separate directories to dispatch into, not content protection, and the function's own
docstring says so directly: "Reviewers here are read-only, so a worktree is not needed for content
safety -- only to give each concurrent dispatch its own directory to run in." That was a stated
premise, not a derived property, and the dev half had already retired the identical premise for its
own roles: `role_preamble`'s review block tells a reviewer `READ-ONLY. Do not edit, create, or
delete any file in the worktree, and do not commit`, and `worktree_guard.py` exists precisely
because a role told not to write can still write. The plan half's exposure was sharper than the dev
half's, because the artifact under review IS the file being edited -- a reviewer that "helpfully"
fixes a sentence it flags as self-contradictory changes the document it is judging, the next dev
cycle sees a document it did not write, and the change is attributed to nobody.

**Fix, in the order it had to land.** A guard that reverts with `git reset --hard` is only safe
against a disposable tree holding nothing but this run's own work -- pointing it at the operator's
own checkout, which can carry unrelated local work, would make a guard trip destructive rather than
protective. So the worktree had to exist before the guard could be added:

- PR 1 (`reasona/worktree.py`) added `ensure_run_worktree()`/`remove_run_worktree()` as a
  sibling pair to `ensure_unit_worktree()` over the same shared internals
  (`_create_worktree_or_raise()`, `_remove_worktree()`), keyed by plan name plus a
  `RunSegment` member the caller names explicitly (`RunSegment.REFINE` here) -- `refine-plan`
  has no PR units to key a stage on, and that segment keeps a run worktree's path/branch
  from colliding with a unit worktree that happens to share the plan's name (this module's
  own top-of-file docstring, and `ensure_run_worktree()`'s own). §3.57 has the account of
  why a `RunSegment` member, not a hardcoded path -- `ship-plan`'s own `RunSegment.SHIP` is
  what the enum was generalized for.
- PR 2 (`reasona/plan/orchestrate.py`) made `setup()` create or reuse that worktree and
  redirect `RunPaths.plan_file`/`dispatch_role()`'s default `cwd` into it, branched the per-reviewer
  throwaway worktrees off it instead of off the checkout, and settled `plan-delivery` (i): copy the
  finished document back over the operator's file on `CONVERGED` only (`_finish_converged()`), never
  on `INCOMPLETE`/`ABORT` -- leaving the operator's file untouched on an unfinished run is half of
  what the worktree buys, and the worktree is kept (with its path reported) exactly then, so a
  resumed run continues the in-progress revision instead of restarting.
- PR 3 applied `worktree_guard` -- unmodified -- to the plan half's read-only roles, `plan_reviewer`
  and `final_audit`. `capture()`/`enforce()` take no role parameter at all
  (`reasona/agent/worktree_guard.py`), so `dev` is exempt structurally, not by passing a
  write-allowed set into the module the way `role_may_write()` gates the dev half's own callers: PR 3
  wraps only the `review_all()`/`final_review()` steps in the guard's snapshot/check pair and never
  wraps `dev_fix()`/`consolidate()` at all, so `dev`'s own edits are never inside the guarded window
  to begin with (`tests/plan/test_orchestrate.py`'s
  `test_dev_role_edits_and_commits_are_never_guarded` covers exactly this). It wraps a STEP, not a
  dispatch -- one snapshot before the whole concurrent reviewer batch and
  one check after every reviewer has returned, `final_audit` getting its own pair as a single-role
  step -- for the same reason §3.37's table row and `reasona/agent/worktree_guard.py`'s own
  docstring already state: with N roles sharing one worktree there is no way to attribute a
  mid-batch write to one of them. A trip reverts with `git reset
  --hard <captured HEAD>` then `git clean -fd` (never `-x`/`-X`) and produces no Finding: unlike the
  dev half's `_mark_guard_tripped()`, which overwrites every role result with a bare
  `RoleStatus.INCONCLUSIVE`, the plan half assigns no `RoleStatus` to a trip at all -- it discards
  whatever the whole step's roles reported and retries the step within the same three-attempt budget
  an ordinary unparseable RESULT block already gets (`MAX_GUARD_RETRIES == MAX_INCONCLUSIVE_RETRIES`),
  aborting the run on exhaustion.
- On a non-git target there is no worktree and no `reset --hard` to revert with, so the guard
  narrows instead of disappearing (`nongit-fallback`, decided (i)): it hashes the plan document's own
  bytes before and after each read-only step and restores it from a copy captured at dispatch
  time on a mismatch (`_PlanHashState`, `_guard_capture()`/`_guard_enforce()`), reverting nothing
  else. The same narrower path also covers two git-target cases where a `git status` comparison
  cannot be trusted: the run worktree already dirty before the step (an uncommitted dev edit a
  reviewer's stray edit on top of would not change the porcelain output for), and `setup()`'s own
  worktree-creation-failure fallback, where `paths.worktree` aliases the operator's checkout and
  there is no disposable tree to reset. `docs/INSTALL.md` §7.1 has the operator-facing version of all
  of this.

**Divergence from `plan-ralf`, and why it closed.** `plan-ralf`'s SKILL.md stated "No hooks, no
worktrees" at the time this plan (`docs/plans/01-3-make-plan-worktree.md`) was authored -- the same
gap, not a divergence this project introduced. A request went to `target-dev-plugins` for `plan-ralf` to
get worktrees and a guard scoped to them, shaped as two stages matching `refine-plan`'s own two
open-decision answers: a plan-file-scoped content-hash check while it had no worktrees yet (the same
shape `nongit-fallback` (i) settled on here), and the full worktree-based guard once it gained them.
That request landed upstream before this PR was written: `08084cc` ("feat(dev-ralf,plan-ralf): add a
deterministic worktree guard for read-only roles, bump to 0.25.0") gave `plan-ralf` both a worktree
(`$worktree_path`, cut from `HEAD`, every role dispatching inside it) and `tools/worktree_guard.py`
wrapping every `review[N]`/`final` step -- byte-identical to `dev-ralf`'s own copy; `5e82c5a`
("fix(plan-ralf): copy out only on CONVERGED, add a non-git fallback guard, bump to 0.25.2") added the
file-hash fallback for a `plan_src` outside a git repository. A later reader comparing the two tools
should find this as two independent implementations of the same design landing around the same time,
not a gap one tool closed while the other was left open.

### The fourth dispatch point this section did not name

The gate is dispatched wherever a fix commits, and this section originally enumerated three:
`pr_cycle._run_dev_fix()`'s review and scan loops, and `orchestrate`'s cycle-0. It missed
`final_phase.run_final_audit()`'s own fix loop, which passed `ci_fast_command` alone and neither
`ci_doc_command` nor a base to classify against.

The omission was invisible because it fails safe. `classify_change()` given no base returns `"source"`
(§3.41's `_base_ref_resolvable()` guard, correct there and load-bearing here for the wrong reason), so
the audit always picked `ci.fast`. Nothing broke; a markdown-only unit simply had its LAST fix run the
source build command that its earlier fixes were spared — the one case this whole key exists to
prevent, in the one stage that runs after everything else has already passed.

Found by reading the call site while answering a question about something else, which is the same way
§3.41's missing convergence exit surfaced. Both are one stage of four omitted from an otherwise
complete wiring, and neither was reachable by any test that did not already know to look: an omitted
optional argument produces a working pipeline with one quiet behaviour difference. The tests added
here assert the doc branch is taken and the caller's base is what gets classified, so the argument
cannot go missing again without a failure.
