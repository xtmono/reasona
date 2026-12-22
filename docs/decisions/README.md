# Decision records

Every behavior change adds one record here: the problem, the change, and a `Tests:` line naming the tests. A record describes the code **at the time of the decision**. A module, file or flag it names may no longer exist; the current behavior is in [`../ARCHITECTURE.md`](../ARCHITECTURE.md) and the code. An earlier record is not rewritten.

Source comments and tests cite a record as `§3.N`. Find it below by that number.

Start with these:

- [§3.37](3.37-the-self-provider-migration-reasona-agent.md) — how a role is dispatched (the single authority)

- [lineage](lineage.md) — the skills reasona grew out of, and what replaced each

- [Appendix A](appendix-a-reasona-plan-merged.md) — the plan-authoring package merged into `reasona/plan/`

## Index

| § | Title |
|---|---|
| 3 | [Investigation complete — confirmed conclusions](3-investigation-complete-confirmed-conclusions.md) |
| 3.7 | [Reshaping the quality budget — reflecting dev-ralf's measured analysis](3.7-reshaping-the-quality-budget-reflecting-dev-ralf.md) |
| 3.8 | [Live end-to-end verification (2026-08-18) — 11 defects](3.8-live-end-to-end-verification-2026-08-18-11-defec.md) |
| 3.9 | [The final phase — `final_phase.py`](3.9-the-final-phase-final-phase-py.md) |
| 3.11 | [`run-plan` drives every unit through its own worktree, cycle-0 included](3.11-run-plan-drives-every-unit-through-its-own-workt.md) |
| 3.12 | [Porting `/gh-pr` -- `reasona/gh_pr.py`](3.12-porting-gh-pr-reasona-gh-pr-py.md) |
| 3.13 | [Porting `/gh-review` -- `reasona/gh_review_watch.py` + `reasona/gh_review.py`](3.13-porting-gh-review-reasona-gh-review-watch-py-rea.md) |
| 3.14 | [Multi-reviewer, the OCR co-reviewer, and K-concurrent unit dispatch](3.14-multi-reviewer-the-ocr-co-reviewer-and-k-concurr.md) |
| 3.14.6 | [Source-level parity re-check — seven confirmed gaps closed](3.14.6-source-level-parity-re-check-seven-confirmed-gap.md) |
| 3.14.7 | [Second source-level parity re-check — escalation semantics, budget stages, teardown](3.14.7-second-source-level-parity-re-check-escalation-s.md) |
| 3.14.8 | [`MAX_FINAL_CYCLES` — 3 → 2 → 3, and why the record matters](3.14.8-max-final-cycles-3-2-3-and-why-the-record-matter.md) |
| 3.14.9 | [Third source-level parity re-check — Grade A gaps closed](3.14.9-third-source-level-parity-re-check-grade-a-gaps.md) |
| 3.14.10 | [Fourth source-level parity re-check — the Grade-A remainder + Grade-B gates](3.14.10-fourth-source-level-parity-re-check-the-grade-a.md) |
| 3.14.11 | [Fifth source-level parity re-check — the cycle-0 CI gate, sync-fix CI, and record corrections](3.14.11-fifth-source-level-parity-re-check-the-cycle-0-c.md) |
| 3.16 | [Per-unit worktrees need their own copy of the project-local `.reasona/` config](3.16-per-unit-worktrees-need-their-own-copy-of-the-pr.md) |
| 3.17 | [`.reasona/model_config.json` removed -- `cycles.jsonl` already covered its ground, better](3.17-reasona-model-config-json-removed-cycles-jsonl-a.md) |
| 3.18 | [`cycles.jsonl` and `.reasona/memory/` moved off unit-scoped paths -- they were being deleted](3.18-cycles-jsonl-and-reasona-memory-moved-off-unit-s.md) |
| 3.19 | [Three gaps found running the real project-e plan 49 PR1 pilot: static PR/issue bodies, no poc-scope check, and a lost compliance FAIL verdict](3.19-three-gaps-found-running-the-real-project-e-plan.md) |
| 3.20 | [`recheck_route()`'s empty-set-is-a-subset gap — a dev-fix commit that never landed still routed BOUNDED](3.20-recheck-route-s-empty-set-is-a-subset-gap-a-dev.md) |
| 3.22 | [Timeout/cycle-cap parity survey against dev-ralf, and two closed gaps](3.22-timeout-cycle-cap-parity-survey-against-dev-ralf.md) |
| 3.23 | [A substantive-resync retry used to hand out a fresh 16-cycle budget instead of draining one](3.23-a-substantive-resync-retry-used-to-hand-out-a-fr.md) |
| 3.24 | [A `blocked` resume redid a full review from scratch -- dev-ralf's own resume state never does that](3.24-a-blocked-resume-redid-a-full-review-from-scratc.md) |
| 3.25 | [PR title and the squash-merge commit title are LLM-generated too, matching the body](3.25-pr-title-and-the-squash-merge-commit-title-are-l.md) |
| 3.26 | [The compliance/bugbot reply comment's bullets are LLM-written too](3.26-the-compliance-bugbot-reply-comment-s-bullets-ar.md) |
| 3.29 | [Ported dev-ralf's `omp` CLI support the same way `ocr` was ported](3.29-ported-dev-ralf-s-omp-cli-support-the-same-way-o.md) |
| 3.31 | [A GitHub-truncated commit subject reached the squash body as a bullet](3.31-a-github-truncated-commit-subject-reached-the-sq.md) |
| 3.32 | [The squash body drifted on the two axes no guard was watching](3.32-the-squash-body-drifted-on-the-two-axes-no-guard.md) |
| 3.33 | [The PR body drifted at its edges; the issue body had no skeleton at all](3.33-the-pr-body-drifted-at-its-edges-the-issue-body.md) |
| 3.34 | [A `deps:` unit would have dead-ended at the squash step](3.34-a-deps-unit-would-have-dead-ended-at-the-squash.md) |
| 3.35 | [The title rule told the model the opposite of what the guard wants](3.35-the-title-rule-told-the-model-the-opposite-of-wh.md) |
| 3.36 | [Role prompts carried no invariants at all](3.36-role-prompts-carried-no-invariants-at-all.md) |
| 3.37 | [The self-provider migration — `reasona/agent/`](3.37-the-self-provider-migration-reasona-agent.md) |
| 3.38 | [The model-spec grammar had two divergent parsers -- a config-file spec silently laundered into an open decision](3.38-the-model-spec-grammar-had-two-divergent-parsers.md) |
| 3.39 | [Session reuse — the decision history, and why `ONE-SHOT` still holds](3.39-session-reuse-the-decision-history-and-why-one-s.md) |
| 3.40 | [`ci.doc` — a third CI-gate key, classified from a live diff, never cached](3.40-ci-doc-a-third-ci-gate-key-classified-from-a-liv.md) |
| 3.41 | [The reviewer's remedy is bound by the same rules as its verdict, and a gate decision records what it compared](3.41-the-reviewer-s-remedy-is-bound-by-the-same-rules.md) |
| 3.42 | [Cross-cycle recurrence reaches the fix prompt, never the gate](3.42-cross-cycle-recurrence-reaches-the-fix-prompt-ne.md) |
| 3.43 | [The cross-tool identity line matched on everything but the dash](3.43-the-cross-tool-identity-line-matched-on-everythi.md) |
| 3.44 | [The `fixed:`/`not fixed:` account had no reader](3.44-the-fixed-not-fixed-account-had-no-reader.md) |
| 3.45 | [Two readers that accept the same input can still report different things](3.45-two-readers-that-accept-the-same-input-can-still.md) |
| 3.46 | [Every stage cap and timeout moved into `dev-limits:`, resolved fresh at every judgment](3.46-every-stage-cap-and-timeout-moved-into-dev-limit.md) |
| 3.47 | [`dev-models:` gets the same live-tuning property `dev-limits:` has -- with one deliberate exception](3.47-dev-models-gets-the-same-live-tuning-property-de.md) |
| 3.48 | [ADVISORY findings vanished after review; ported `refine-plan`'s existing fix](3.48-advisory-findings-vanished-after-review-ported-r.md) |
| 3.49 | [`disposition_basis` -- closing §3.48's other half, and making the threshold itself measurable](3.49-disposition-basis-closing-3-48-s-other-half-and.md) |
| 3.50 | [`run_final_audit()`'s own local mismatch check -- live-tuning `final_audit` without `session_store`](3.50-run-final-audit-s-own-local-mismatch-check-live.md) |
| 3.51 | [ADVISORY joins the accounting demand, negotiated cross-project](3.51-advisory-joins-the-accounting-demand-negotiated.md) |
| 3.52 | [Escalation widens the dev-fix sweep from this PR's files to the whole repo](3.52-escalation-widens-the-dev-fix-sweep-from-this-pr.md) |
| 3.53 | [`diverging` becomes a fourth escalation trigger, not a bypass around all three](3.53-diverging-becomes-a-fourth-escalation-trigger-no.md) |
| 3.54 | [`reasona stop` -- a checked marker, never a `kill`](3.54-reasona-stop-a-checked-marker-never-a-kill.md) |
| 3.55 | [`stop --after-pr` -- scoping a stop to a closure, without duplicating `--until-pr`](3.55-stop-after-pr-scoping-a-stop-to-a-closure-withou.md) |
| 3.56 | [`sync_main()` discards a UNIT WORKTREE's synced config before merging, never lets it block one](3.56-sync-main-discards-a-unit-worktree-s-synced-conf.md) |
| 3.57 | [`ship-plan` -- why `run_gh_pr()` is not reused whole, the branch-rename hazard, and its own ship worktree](3.57-ship-plan-why-run-gh-pr-is-not-reused-whole-the.md) |
| 3.58 | [§3.56's workaround reverted -- the sync it protected never needed to exist](3.58-3-56-s-workaround-reverted-the-sync-it-protected.md) |
| 3.59 | [`cycles.jsonl` rows carry `plan_name` -- the dashboard no longer reads another plan's event as this one's](3.59-cycles-jsonl-rows-carry-plan-name-the-dashboard.md) |
| 3.60 | [`run_final_audit()`'s ordinary INCONCLUSIVE now retries -- the counter it never carried](3.60-run-final-audit-s-ordinary-inconclusive-now-retr.md) |
| 3.61 | [A unit's own manifest `files:` now re-reads live per cycle -- its own fix could never widen it before (GitHub peer report, plan 52 PR 5)](3.61-a-unit-s-own-manifest-files-now-re-reads-live-pe.md) |
| 3.62 | [§3.61's own follow-up: memory freshness, a per-unit error-scoping bug, and a widening guardrail](3.62-3-61-s-own-follow-up-memory-freshness-a-per-unit.md) |
| 3.63 | [A `not fixed:` line lost its own `-- <why>` across a same-dispatch multi-write (GitHub peer report, plan 52 PR 6)](3.63-a-not-fixed-line-lost-its-own-why-across-a-same.md) |
| 3.64 | [A recurring finding now tells dev to self-verify, not just re-try (GitHub peer follow-up, plan 52 PR 6)](3.64-a-recurring-finding-now-tells-dev-to-self-verify.md) |
| 3.65 | [The dispatch prompt is now always logged to disk, short or long](3.65-the-dispatch-prompt-is-now-always-logged-to-disk.md) |
| 3.66 | [Every role's output now comes from the dispatch log, never a role-written handoff file](3.66-every-role-s-output-now-comes-from-the-dispatch.md) |
| 3.67 | [A resumed final phase no longer re-audits code it already cleanly audited](3.67-a-resumed-final-phase-no-longer-re-audits-code-i.md) |
| 3.68 | [`is_up_to_date()` compared against a local ref it never refreshed itself](3.68-is-up-to-date-compared-against-a-local-ref-it-ne.md) |
| 3.69 | [The ship stage was silent for hours, and PR-6's own size was never flagged upstream](3.69-the-ship-stage-was-silent-for-hours-and-pr-6-s-o.md) |
| 3.70 | [The 8-hour ship stage's own evidence had been destroyed by a filename collision](3.70-the-8-hour-ship-stage-s-own-evidence-had-been-de.md) |
| 3.71 | [Observability extended to review/scan, ci-fast, gh-review, and gh-pr](3.71-observability-extended-to-review-scan-ci-fast-gh.md) |
| 3.72 | [A killed dispatch's log read identically to an ordinary failure](3.72-a-killed-dispatch-s-log-read-identically-to-an-o.md) |
| 3.73 | [A dispatch's own return (exit code, duration, timed out) now persists structurally](3.73-a-dispatch-s-own-return-exit-code-duration-timed.md) |
| 3.74 | [A dispatch that never ran is INCONCLUSIVE, not a verdict on the model](3.74-a-dispatch-that-never-ran-is-inconclusive-not-a.md) |
| 3.74 | [The final phase's own fix dispatches now reach `cycles_log` too](3.74-the-final-phase-s-own-fix-dispatches-now-reach-c.md) |
| 3.75 | [A full-pipeline audit: six more dispatch points never reached `cycles_log`](3.75-a-full-pipeline-audit-six-more-dispatch-points-n.md) |
| 3.76 | [Every findings-then-format prompt now states the format twice: before AND after](3.76-every-findings-then-format-prompt-now-states-the.md) |
| 3.77 | [refine-plan's PR-size rule moved from file count to deliverable count](3.77-refine-plan-s-pr-size-rule-moved-from-file-count.md) |
| 3.78 | [The refine-plan rules a role must obey now live only inside the injected fence](3.78-the-refine-plan-rules-a-role-must-obey-now-live.md) |
| 3.79 | [The reviewer RESULT template and `_parse_finding` are one contract](3.79-the-reviewer-result-template-and-parse-finding-a.md) |
| 3.80 | [`_LINE_REF` accepts every separator a reviewer plausibly writes](3.80-line-ref-accepts-every-separator-a-reviewer-plau.md) |
| 3.81 | [consolidate's merge goal could undo its own split goal](3.81-consolidate-s-merge-goal-could-undo-its-own-spli.md) |
| 3.82 | [A reviewer that names one of four locations costs three cycles](3.82-a-reviewer-that-names-one-of-four-locations-cost.md) |
| 3.83 | [The two halves' caps, live, under one key](3.83-the-two-halves-caps-live-under-one-key.md) |
| 3.84 | [One section per command, five layers each](3.84-one-section-per-command-five-layers-each.md) |
| 3.85 | [The flag layer, generated rather than listed](3.85-the-flag-layer-generated-rather-than-listed.md) |
| 3.86 | [ship-plan's branch name, and the ledger that outlives its PR](3.86-ship-plan-s-branch-name-and-the-ledger-that-outl.md) |
| 3.87 | [--restart re-adopted the PR and duplicated the issue](3.87-restart-re-adopted-the-pr-and-duplicated-the-iss.md) |
| 3.88 | [--restart cleared the ledger after consuming it](3.88-restart-cleared-the-ledger-after-consuming-it.md) |
| 3.89 | [The rest of the chain](3.89-the-rest-of-the-chain.md) |
| 3.90 | [A session outlives a model change](3.90-a-session-outlives-a-model-change.md) |
| 3.91 | [A superseded dispatch moves aside instead of being deleted](3.91-a-superseded-dispatch-moves-aside-instead-of-bei.md) |
| 3.92 | [`run_artifacts` becomes the authority on dispatch file names](3.92-run-artifacts-becomes-the-authority-on-dispatch.md) |
| 3.93 | [The phase-first run-log naming scheme](3.93-the-phase-first-run-log-naming-scheme.md) |
| 3.94 | [Cycle-0 gets the same artifacts every other dispatch has](3.94-cycle-0-gets-the-same-artifacts-every-other-disp.md) |
| 3.95 | [The prompt file is written for `ocr` too](3.95-the-prompt-file-is-written-for-ocr-too.md) |
| 3.95 | [A transient external failure is not a verdict about the code](3.95-a-transient-external-failure-is-not-a-verdict-ab.md) |
| 3.96 | [A session is keyed by phase, not just role](3.96-a-session-is-keyed-by-phase-not-just-role.md) |
| 3.96 | [An external check that never answers, and who decides what that means](3.96-an-external-check-that-never-answers-and-who-dec.md) |
| 3.97 | [A gate declares itself, and GitHub says whether it will run](3.97-a-gate-declares-itself-and-github-says-whether-i.md) |
| 3.98 | [A rerun needs time to run](3.98-a-rerun-needs-time-to-run.md) |
| 3.99 | [`gh_` is GitHub, `ci_` is this repository](3.99-gh-is-github-ci-is-this-repository.md) |
| 3.100 | [The options that are read live, and what that costs](3.100-the-options-that-are-read-live-and-what-that-cos.md) |
| 3.101 | [The default prompt profile is the language this tool is written in](3.101-the-default-prompt-profile-is-the-language-this.md) |
| 3.102 | [A merged PR's title is not this unit's identity](3.102-a-merged-pr-s-title-is-not-this-unit-s-identity.md) |
| 3.103 | [`bugbot`'s hardcoded default named a provider this project never registered](3.103-bugbot-s-hardcoded-default-named-a-provider-this.md) |
| 3.104 | [One base, and one way back to it, for all three drivers](3.104-one-base-and-one-way-back-to-it-for-all-three-dr.md) |
| 3.105 | [A FAIL nobody substantiated is a re-review, not a pass](3.105-a-fail-nobody-substantiated-is-a-re-review-not-a.md) |
| 3.106 | [Cycle-0 gets fix rounds before it hands the unit back](3.106-cycle-0-gets-fix-rounds-before-it-hands-the-unit.md) |
| 3.107 | [Two separate questions before a merge — what the checks say, and whether GitHub will merge](3.107-two-separate-questions-before-a-merge-what-the-c.md) |
| 3.108 | [One scheduler for every `job` value — fixed-int vs. live-resolver](3.108-one-scheduler-for-every-job-value-fixed-int-vs-l.md) |
| 3.109 | [What checks GitHub actually requires, asked once per watch](3.109-what-checks-github-actually-requires-asked-once.md) |
| 3.110 | [A resumed unit now meets the current base before review, not at ship](3.110-a-resumed-unit-now-meets-the-current-base-before.md) |
| 3.111 | [--restart became a preparation step, not a run mode](3.111-restart-became-a-preparation-step-not-a-run-mode.md) |
| 3.112 | [A fail-fast CI chain costs one fix round per layer, and cycle-0 had two](3.112-a-fail-fast-ci-chain-costs-one-fix-round-per-lay.md) |
| 3.113 | [Recurrence keys under-report in theory and not in practice (investigation closed, negative)](3.113-recurrence-keys-under-report-in-theory-and-not-i.md) |
| 3.114 | [A dispatch that exits on its own takes its process group with it](3.114-a-dispatch-that-exits-on-its-own-takes-its-proce.md) |
| 3.115 | [A fix that fails CI is repaired on top, not thrown away](3.115-a-fix-that-fails-ci-is-repaired-on-top-not-throw.md) |
| 3.116 | [What a fix leaves uncommitted goes into its commit](3.116-what-a-fix-leaves-uncommitted-goes-into-its-comm.md) |
| 3.117 | [Every CI round leaves a trace](3.117-every-ci-round-leaves-a-trace.md) |
| 3.118 | [CI repair rounds get their own cap](3.118-ci-repair-rounds-get-their-own-cap.md) |
| 3.119 | [A resumed unit is judged against the plan as it reads now](3.119-a-resumed-unit-is-judged-against-the-plan-as-it.md) |
| 3.120 | [The final audit is owed on a fix an earlier run paid for](3.120-the-final-audit-is-owed-on-a-fix-an-earlier-run.md) |
| 3.121 | [reasona's own state is never part of a fix](3.121-reasona-s-own-state-is-never-part-of-a-fix.md) |
| 3.122 | [The pre-PR CI fix round crashed on its own name](3.122-the-pre-pr-ci-fix-round-crashed-on-its-own-name.md) |
| 3.123 | [gh-review finds a failing check's run through the check](3.123-gh-review-finds-a-failing-check-s-run-through-th.md) |
| 3.124 | [ship-plan's merge tail, set against run-plan's](3.124-ship-plan-s-merge-tail-set-against-run-plan-s.md) |
| 3.125 | [A fix the last watch leaves unpushed is watched before the merge](3.125-a-fix-the-last-watch-leaves-unpushed-is-watched.md) |
| 3.126 | [`make-prd` — an existing PRD reformatted, not re-authored](3.126-make-prd-an-existing-prd-reformatted-not-re-auth.md) |
| 3.127 | [`calibrate-report` — how noisy the teardown reports are](3.127-calibrate-report-how-noisy-the-teardown-reports.md) |
| 3.128 | [The completeness report reads only what git tracks, and every tracked path](3.128-the-completeness-report-reads-only-what-git-trac.md) |
| 3.129 | [A gh-review fix stays inside the PR it fixes](3.129-a-gh-review-fix-stays-inside-the-pr-it-fixes.md) |
| 3.130 | [`gh pr create` asked again, and asked first](3.130-gh-pr-create-asked-again-and-asked-first.md) |
| 3.131 | [A dirty file the fast-forward would only rewrite](3.131-a-dirty-file-the-fast-forward-would-only-rewrite.md) |
| 3.132 | [gh-review keeps a failing check's whole log](3.132-gh-review-keeps-a-failing-check-s-whole-log.md) |
| 3.133 | [A stop signal takes the agents down](3.133-a-stop-signal-takes-the-agents-down.md) |
| 3.134 | [`reasona --version` names the commit](3.134-reasona-version-names-the-commit.md) |
| 3.135 | [The scope report counts workflows and reads declared directories](3.135-the-scope-report-counts-workflows-and-reads-decl.md) |
| 3.136 | [refine-plan's reviewers: one key rule, and the current revision](3.136-refine-plan-s-reviewers-one-key-rule-and-the-cur.md) |
| 3.137 | [refine-plan's report counts only what is still open](3.137-refine-plan-s-report-counts-only-what-is-still-o.md) |
| 3.138 | [A restart sets the run aside; a resume takes decisions](3.138-a-restart-sets-the-run-aside-a-resume-takes-deci.md) |
| 3.139 | [A CI gate's output in the order it was printed](3.139-a-ci-gate-s-output-in-the-order-it-was-printed.md) |
| 3.140 | [The failure a repair round answers is kept](3.140-the-failure-a-repair-round-answers-is-kept.md) |
| 3.141 | [The final audit's fix records its discard log](3.141-the-final-audit-s-fix-records-its-discard-log.md) |
| 3.142 | [The failure a unit blocks on is kept](3.142-the-failure-a-unit-blocks-on-is-kept.md) |
| 3.143 | [The classic required-check source is read without admin rights](3.143-the-classic-required-check-source-is-read-withou.md) |
| 3.144 | [A merge refused on a required check that never reported blocks at once](3.144-a-merge-refused-on-a-required-check-that-never-r.md) |
| 3.145 | [A name the plan's own tree held is a citation, not a promise](3.145-a-name-the-plan-s-own-tree-held-is-a-citation-no.md) |
| 3.146 | [The criteria the ship gate runs live outside the unit worktree](3.146-the-criteria-the-ship-gate-runs-live-outside-the.md) |
| 3.147 | [A PR description fix is written by the orchestrator, not by dev](3.147-a-pr-description-fix-is-written-by-the-orchestra.md) |
| 3.148 | [The final audit is given the PR's own title and body, and told they are auditable](3.148-the-final-audit-is-given-the-pr-s-own-title-and.md) |
| 3.149 | [A unit's merge is held when it rewrote the plan contract](3.149-a-unit-s-merge-is-held-when-it-rewrote-the-plan.md) |
| 3.150 | [Resolving a held unit from `run-plan`: `--accept-plan-change`/`--reject-plan-change`](3.150-resolving-a-held-unit-from-run-plan-accept-plan.md) |
| 3.151 | [An escalated Open-decisions entry gets a readable name -- `[key: ...]` the slug, `[sig: ...]` the matcher](3.151-an-escalated-open-decisions-entry-gets-a-readabl.md) |
| 3.152 | [A session entry is confirmed by use, not saved by warmup -- closing the `claude`/`muse` tombstone](3.152-a-session-entry-is-confirmed-by-use-not-saved-by.md) |
| 3.153 | [A stored session id is asked, not just matched -- the liveness probe](3.153-a-stored-session-id-is-asked-not-just-matched-th.md) |
| 3.154 | [A lost conversation aborts differently from an unavailable model -- the post-failure probe](3.154-a-lost-conversation-aborts-differently-from-an-u.md) |
| 3.155 | [A pre-plan entry is dropped on sight -- never asked of the probe](3.155-a-pre-plan-entry-is-dropped-on-sight-never-asked.md) |
| 3.156 | [A fix cycle's CI is picked by what that fix changed](3.156-a-fix-cycle-s-ci-is-picked-by-what-that-fix-chan.md) |
| 3.157 | [A ship fix passes the same CI gate as every other dev fix](3.157-a-ship-fix-passes-the-same-ci-gate-as-every-othe.md) |
| 3.158 | [`ci.checks` -- which local CI gates run](3.158-ci-checks-which-local-ci-gates-run.md) |
| 3.159 | [An Item states what must hold, not how -- the plan-contract hold, seen from the author's side](3.159-an-item-states-what-must-hold-not-how-the-plan-c.md) |
| 3.160 | [An untracked file the base does not touch no longer stops the checkout's fast-forward](3.160-an-untracked-file-the-base-does-not-touch-no-lon.md) |
| 3.161 | [A provider's typed verdict is read as a field, not matched as text](3.161-a-provider-s-typed-verdict-is-read-as-a-field-no.md) |
| 3.162 | [`claude`'s and `codex`'s diagnostic text keep named keys, not everything but the role's words](3.162-claude-s-and-codex-s-diagnostic-text-keep-named.md) |
| 3.163 | [A plan-contract body is bounded as a whole -- the count line and the `contract_listing` record](3.163-a-plan-contract-body-is-bounded-as-a-whole-the-c.md) |
| 3.164 | [A plan-contract entry names the commit that made it and the final-audit fix it lies inside](3.164-a-plan-contract-entry-names-the-commit-that-made.md) |
| 3.165 | [A PR-summary prompt's own examples picked the output's language](3.165-a-pr-summary-prompt-s-own-examples-picked-the-ou.md) |
| 3.166 | [`refine-plan`'s own dev role could decide an Open decision itself](3.166-refine-plan-s-own-dev-role-could-decide-an-open.md) |
| 3.167 | [A review/scan MUST_FIX blocked a PR that does not exist yet](3.167-a-review-scan-must-fix-blocked-a-pr-that-does-no.md) |
| 3.168 | [A moved doc section's dangling pointer only surfaced once run-plan was already mid-execution](3.168-a-moved-doc-section-s-dangling-pointer-only-surf.md) |
| 3.169 | [A unit's own diff can touch a file none of its declarers agreed on](3.169-a-unit-s-own-diff-can-touch-a-file-none-of-its-d.md) |
| 3.170 | [Two reasona processes racing the same plan corrupt each other's state](3.170-two-reasona-processes-racing-the-same-plan-corru.md) |
| 3.171 | [refine-plan re-dispatched a fix only a human could make](3.171-refine-plan-re-dispatched-a-fix-only-a-human-cou.md) |
| 3.172 | [A Korean sentence naming PR numbers also feeds the extractor particles](3.172-a-korean-sentence-naming-pr-numbers-also-feeds-t.md) |
| 3.173 | [A decision's `[key: ...]` can be a dumped signature instead of a name](3.173-a-decision-s-key-can-be-a-dumped-signature-inste.md) |
| 3.174 | [A dependency's own download failure was misread as a code defect](3.174-a-dependency-s-own-download-failure-was-misread.md) |
| 3.175 | [A pre-PR MUST_FIX about the PR body was already fixed before this report arrived](3.175-a-pre-pr-must-fix-about-the-pr-body-was-already.md) |
| 3.176 | [A final-audit MUST_FIX kept demanding a build dev's own gate forbade](3.176-a-final-audit-must-fix-kept-demanding-a-build-de.md) |
| 3.177 | [A GitHub outage or a spent agent credit ends a run for a human to notice](3.177-a-github-outage-or-a-spent-agent-credit-ends-a-r.md) |
| 3.178 | [The running plan document was its own unresolvable doc-move referencer](3.178-the-running-plan-document-was-its-own-unresolvab.md) |
| 3.179 | [A reviewer's stale MUST_FIX and dev's honest decline both blocked the unit](3.179-a-reviewer-s-stale-must-fix-and-dev-s-honest-dec.md) |
| 3.180 | [A "fixed" claim missed the reconfirmation, and dev never knew widening `files:` was sanctioned](3.180-a-fixed-claim-missed-the-reconfirmation-and-dev.md) |
| 3.181 | [§3.179's own reconfirmation cannot reach a synthetic, code-injected finding](3.181-3-179-s-own-reconfirmation-cannot-reach-a-synthe.md) |
| 3.182 | [§3.180's widening sanction needed a boundary: the manifest line, not its prose](3.182-3-180-s-widening-sanction-needed-a-boundary-the.md) |
| 3.183 | [A replace-in-place reword still deletes a line -- settle it after two matching declines](3.183-a-replace-in-place-reword-still-deletes-a-line-s.md) |
| 3.184 | [§3.183's own streak lived only in memory -- lost on every process restart](3.184-3-183-s-own-streak-lived-only-in-memory-lost-on.md) |
| 3.185 | [§3.184's own account-seen guard used `id()` on an object CPython recycles](3.185-3-184-s-own-account-seen-guard-used-id-on-an-obj.md) |
| 3.186 | [dev's own files: widening sanction never reached the roles that judge it](3.186-dev-s-own-files-widening-sanction-never-reached.md) |
| 3.187 | [A settled doc-move finding read like an ordinary ADVISORY, and its own MUST_FIX was empty](3.187-a-settled-doc-move-finding-read-like-an-ordinary.md) |
| 3.188 | [A `gh` PATH failure blocked silently, and 20 more minutes of silence followed it](3.188-a-gh-path-failure-blocked-silently-and-20-more-m.md) |
| 3.189 | [The final audit re-judges every doc-move finding dev alone settled](3.189-the-final-audit-re-judges-every-doc-move-finding.md) |
| 3.190 | [Pushed commits are never rewritten, and a push failure names its cause](3.190-pushed-commits-are-never-rewritten-and-a-push-fa.md) |
| 3.191 | [A finding dev never saw is dispatched before a no-op fail; doc-move settles on the diff alone](3.191-a-finding-dev-never-saw-is-dispatched-before-a-n.md) |
| 3.192 | [Every reviewer-side prompt leaves commit messages alone](3.192-every-reviewer-side-prompt-leaves-commit-message.md) |
| 3.193 | [A gh-review fix may widen its own manifest; final_audit judges the widening](3.193-a-gh-review-fix-may-widen-its-own-manifest-final.md) |
| 3.194 | [The audit reverts a widened file only when the fix does not need it](3.194-the-audit-reverts-a-widened-file-only-when-the-f.md) |
| 3.195 | [Guarding the relaxations: weakened checks, every suspect reference, a closing review list](3.195-guarding-the-relaxations-weakened-checks-every-s.md) |
| 3.196 | [refine-plan keeps every operator decision; dev may only mark one moot](3.196-refine-plan-keeps-every-operator-decision-dev-ma.md) |
| 3.197 | [The run-plan doc-move finding names dangling lines, never a path mention](3.197-the-run-plan-doc-move-finding-names-dangling-lin.md) |
| 3.198 | [Reviewers shown the suspect lines can settle a declined doc move](3.198-reviewers-shown-the-suspect-lines-can-settle-a-d.md) |
| 3.199 | [An account line at a path both dispositions share goes by dev's heading, then by order](3.199-an-account-line-at-a-path-both-dispositions-shar.md) |
| 3.200 | [A fix that rewrites history is recommitted on top; a failure reason leads with its cause](3.200-a-fix-that-rewrites-history-is-recommitted-on-to.md) |
| 3.201 | [Reviewers know the operator's decisions; the run's copy takes none](3.201-reviewers-know-the-operator-s-decisions-the-run.md) |
| 3.202 | [A doc-move referencer under a declared directory or glob is declared](3.202-a-doc-move-referencer-under-a-declared-directory.md) |
| 3.203 | [gh-review hands a sync conflict to dev](3.203-gh-review-hands-a-sync-conflict-to-dev.md) |
| 3.204 | [A shared file needs no `depends_on`](3.204-a-shared-file-needs-no-depends-on.md) |
| 3.205 | [An edge over a shared doc alone is an advisory; depends_on has a test](3.205-an-edge-over-a-shared-doc-alone-is-an-advisory-d.md) |
| 3.206 | [Plan reviewers block on an edge either way](3.206-plan-reviewers-block-on-an-edge-either-way.md) |
| 3.207 | [Plan reviewers judge every edge, with the advisories in hand](3.207-plan-reviewers-judge-every-edge-with-the-advisor.md) |
| 3.208 | [A PR with no edge is no advisory](3.208-a-pr-with-no-edge-is-no-advisory.md) |
| 3.209 | [A directory entry in `files` shares the source it covers](3.209-a-directory-entry-in-files-shares-the-source-it.md) |
| 3.210 | [make-prd and compile-plan print the advisories](3.210-make-prd-and-compile-plan-print-the-advisories.md) |
| 3.211 | [The doc-move advisory needs the PR to say it moves or removes content](3.211-the-doc-move-advisory-needs-the-pr-to-say-it-mov.md) |
| 3.212 | [An agent child's stderr leaves this process's stderr blocking](3.212-an-agent-child-s-stderr-leaves-this-process-s-st.md) |
| 3.213 | [A landed fix's declined doc-move findings reach the reviewers before recurrence](3.213-a-landed-fix-s-declined-doc-move-findings-reach.md) |
| 3.214 | [An exhausted agent account is waited out](3.214-an-exhausted-agent-account-is-waited-out.md) |
| 3.215 | [A warmup on an exhausted account is waited out too](3.215-a-warmup-on-an-exhausted-account-is-waited-out-t.md) |
| 3.216 | [A declined doc-move finding never counts as a recurrence](3.216-a-declined-doc-move-finding-never-counts-as-a-re.md) |
| 3.217 | [Escalation dispatches the configured `dev_escalation` whole](3.217-escalation-dispatches-the-configured-dev-escalat.md) |
| 3.218 | [`cycles.jsonl` records each dispatch's effort](3.218-cycles-jsonl-records-each-dispatch-s-effort.md) |
| 3.219 | [An escalated fix is recorded under the model it ran on](3.219-an-escalated-fix-is-recorded-under-the-model-it.md) |
| 3.220 | [A doc-move finding dev calls fixed, still standing, counts as declined](3.220-a-doc-move-finding-dev-calls-fixed-still-standin.md) |
| 3.221 | [A claimed fix settles only through the reviewers, and a reconfirmation runs FULL](3.221-a-claimed-fix-settles-only-through-the-reviewers.md) |
| 3.222 | [The run-plan doc-move check reads references, and no longer needs settling](3.222-the-run-plan-doc-move-check-reads-references-and.md) |
| 3.223 | [The closing report lists doc references that were already dangling](3.223-the-closing-report-lists-doc-references-that-wer.md) |
| 3.224 | [A doc reference keeps its target past a link to itself, and names a section in backticks](3.224-a-doc-reference-keeps-its-target-past-a-link-to.md) |
| 3.225 | [A doc reference a later dependent unit declares is handed to it](3.225-a-doc-reference-a-later-dependent-unit-declares.md) |
| 3.226 | [An open PR whose diff changed after review is reviewed again on resume](3.226-an-open-pr-whose-diff-changed-after-review-is-re.md) |
| 3.227 | [Which unit takes a handed doc reference is read from the base's plan](3.227-which-unit-takes-a-handed-doc-reference-is-read.md) |
| 3.228 | [A doc reference the plan keeps as a record is not broken](3.228-a-doc-reference-the-plan-keeps-as-a-record-is-no.md) |
| 3.229 | [A unit's reviewers are told which later unit takes each handed file](3.229-a-unit-s-reviewers-are-told-which-later-unit-tak.md) |
| 3.230 | [A no-op fail on findings all outside a unit's files says the plan must assign them](3.230-a-no-op-fail-on-findings-all-outside-a-unit-s-fi.md) |
| 3.231 | [The refine-plan advisory lists where each section of a moved doc is named](3.231-the-refine-plan-advisory-lists-where-each-sectio.md) |
| 3.232 | [A move another PR makes is not this PR's move](3.232-a-move-another-pr-makes-is-not-this-pr-s-move.md) |
| 3.233 | [A doc reference no later unit takes is fixed by the unit that broke it](3.233-a-doc-reference-no-later-unit-takes-is-fixed-by.md) |
| 3.234 | [run-plan recounts the doc-move advisory on the tree it starts from](3.234-run-plan-recounts-the-doc-move-advisory-on-the-t.md) |
| 3.235 | [A broken line dev declines as a record is kept when no reviewer disputes it](3.235-a-broken-line-dev-declines-as-a-record-is-kept-w.md) |
| 3.236 | [A cancelled post-merge run a later green run superseded is not reported as a failure](3.236-a-cancelled-post-merge-run-a-later-green-run-sup.md) |
| 3.237 | [Cycle-0's CI-fix rounds see the skeleton dev's own report](3.237-cycle-0-s-ci-fix-rounds-see-the-skeleton-dev-s-o.md) |
| 3.238 | [A merge queue merges later -- `squash_merge()` waits for it](3.238-a-merge-queue-merges-later-squash-merge-waits-fo.md) |
| 3.239 | [Time records for a post-run audit](3.239-time-records-for-a-post-run-audit.md) |
| 3.240 | [An operator decision written over several lines survives whole](3.240-an-operator-decision-written-over-several-lines.md) |
| 3.241 | [A decided entry and the body implementing it stay the operator's](3.241-a-decided-entry-and-the-body-implementing-it-sta.md) |
| 3.242 | [An extensionless file in `files` is not source](3.242-an-extensionless-file-in-files-is-not-source.md) |
| 3.243 | [A project command's timeout takes its whole process tree](3.243-a-project-command-s-timeout-takes-its-whole-proc.md) |
| 3.244 | [What an agent started outside its group goes with it](3.244-what-an-agent-started-outside-its-group-goes-wit.md) |
| 3.245 | [A source file shared across independent PRs is a serial span](3.245-a-source-file-shared-across-independent-prs-is-a.md) |
| 3.246 | [The pre-PR CI gate keeps its whole output](3.246-the-pre-pr-ci-gate-keeps-its-whole-output.md) |
| 3.247 | [A CI failure names its make target and first error](3.247-a-ci-failure-names-its-make-target-and-first-err.md) |
| 3.248 | [Undeclared files are judged against what the unit widened `files:` to](3.248-undeclared-files-are-judged-against-what-the-uni.md) |
| 3.249 | [A plan's `files` enumerates the uses of what it changes](3.249-a-plan-s-files-enumerates-the-uses-of-what-it-ch.md) |
| 3.250 | [A turned-off workflow's checks do not gate](3.250-a-turned-off-workflow-s-checks-do-not-gate.md) |
| 3.251 | [The end-of-run summary is kept in the run's log](3.251-the-end-of-run-summary-is-kept-in-the-run-s-log.md) |
| 3.252 | [Branch renames are serialized and skipped when already done](3.252-branch-renames-are-serialized-and-skipped-when-a.md) |
| 3.253 | [A codex error its turn recovered from is no failure](3.253-a-codex-error-its-turn-recovered-from-is-no-fail.md) |
| 3.254 | [No post-merge CI wait without an active workflow](3.254-no-post-merge-ci-wait-without-an-active-workflow.md) |
| 3.255 | [The claude session probe follows a symlinked cwd](3.255-the-claude-session-probe-follows-a-symlinked-cwd.md) |
| 3.256 | [A plan's history, and its decisions audited against what the operator authorized](3.256-a-plan-s-history-and-its-decisions-audited-again.md) |
| 3.257 | [The final audit's fixes share one session per round](3.257-the-final-audit-s-fixes-share-one-session-per-ro.md) |
| 3.258 | [A unit listing one entry twice fails the format gate](3.258-a-unit-listing-one-entry-twice-fails-the-format.md) |
| 3.259 | [refine-plan's later final passes are told they start without memory](3.259-refine-plan-s-later-final-passes-are-told-they-s.md) |
| 3.260 | [A blank line belongs to no Open-decisions entry](3.260-a-blank-line-belongs-to-no-open-decisions-entry.md) |
| 3.261 | [What completeness counts as a unit's promise](3.261-what-completeness-counts-as-a-unit-s-promise.md) |
| 3.262 | [A `files:` change shows its paths, and the summary drops markdown escapes](3.262-a-files-change-shows-its-paths-and-the-summary-d.md) |
| 3.263 | [A dangling reference is listed once, cut around its target](3.263-a-dangling-reference-is-listed-once-cut-around-i.md) |
| 3.264 | [The decided-body warning says where the text changed](3.264-the-decided-body-warning-says-where-the-text-cha.md) |
| 3.265 | [A PR section ends at the next top-level heading](3.265-a-pr-section-ends-at-the-next-top-level-heading.md) |
| 3.266 | [refine-plan's copy-back keeps what main revised during the run](3.266-refine-plan-s-copy-back-keeps-what-main-revised.md) |
| 3.267 | [A citation of another plan's PR is checked against that plan](3.267-a-citation-of-another-plan-s-pr-is-checked-again.md) |
| 3.268 | [A fix asks for every case it splits, and sweeps documents by concept](3.268-a-fix-asks-for-every-case-it-splits-and-sweeps-d.md) |
| 3.269 | [Plan authoring: a large move first, multi-axis tables, a document inventory](3.269-plan-authoring-a-large-move-first-multi-axis-tab.md) |
| 3.270 | [A spill into tests or documents is not `scope_exceeded`](3.270-a-spill-into-tests-or-documents-is-not-scope-exc.md) |
| 3.271 | [One section-heading grammar, and an abort that names unreadable output](3.271-one-section-heading-grammar-and-an-abort-that-na.md) |
| 3.272 | [A re-review forced on an open PR holds the PR until it passes](3.272-a-re-review-forced-on-an-open-pr-holds-the-pr-un.md) |
| 3.273 | [Every unit gets two whole-PR audits, each in a fresh session](3.273-every-unit-gets-two-whole-pr-audits-each-in-a-fr.md) |
| 3.274 | [Branch renames lock across processes; ship-plan keeps its own log](3.274-branch-renames-lock-across-processes-ship-plan-k.md) |
| 3.275 | [A fresh dev-model session judges restated findings for `observed_recurrence`](3.275-a-fresh-dev-model-session-judges-restated-findin.md) |
| 3.276 | [A fenced heading is example text everywhere](3.276-a-fenced-heading-is-example-text-everywhere.md) |
| 3.277 | [The recurrence judge never resumes a stored session](3.277-the-recurrence-judge-never-resumes-a-stored-sess.md) |
| 3.278 | [`scope_exceeded` reads only a route a fix produced](3.278-scope-exceeded-reads-only-a-route-a-fix-produced.md) |
| 3.279 | [A shared section is declared, not cited](3.279-a-shared-section-is-declared-not-cited.md) |
| 3.280 | [A shared section travels with the unit's own section](3.280-a-shared-section-travels-with-the-unit-s-own-sec.md) |
| 3.281 | [refine-plan reads PR sections the way run-plan does](3.281-refine-plan-reads-pr-sections-the-way-run-plan-d.md) |
| 3.282 | [The last two heading readers join `plan_compile`](3.282-the-last-two-heading-readers-join-plan-compile.md) |
| 3.283 | [One reading of the Open decisions section](3.283-one-reading-of-the-open-decisions-section.md) |
| 3.284 | [One spelling of an Open decisions entry's tags](3.284-one-spelling-of-an-open-decisions-entry-s-tags.md) |
| 3.285 | [An undeclared acceptance timeout follows the configuration](3.285-an-undeclared-acceptance-timeout-follows-the-con.md) |
| 3.286 | [A `REGRESSION:` tag after the ref still counts](3.286-a-regression-tag-after-the-ref-still-counts.md) |
| 3.287 | [`reasona stop --drain`](3.287-reasona-stop-drain.md) |
| 3.288 | [A checkpoint fingerprints the contract as it stands after the fix](3.288-a-checkpoint-fingerprints-the-contract-as-it-sta.md) |
| 3.289 | [git output that is not UTF-8 is decoded without raising](3.289-git-output-that-is-not-utf-8-is-decoded-without.md) |
| 3.290 | [A scan cycle dispatches bugbot and compliance concurrently](3.290-a-scan-cycle-dispatches-bugbot-and-compliance-co.md) |
| 3.291 | [`bugbot` takes a list of models; `compliance` stays one](3.291-bugbot-takes-a-list-of-models-compliance-stays-o.md) |
| 3.292 | [The plan profile is `default-plan`, and an operator can name another](3.292-the-plan-profile-is-default-plan-and-an-operator.md) |
| 3.293 | [A packaged dev prompt is one body per role, filled per profile](3.293-a-packaged-dev-prompt-is-one-body-per-role-fille.md) |
| 3.294 | [`go-dev` ships, and a profile says what only its language has](3.294-go-dev-ships-and-a-profile-says-what-only-its-la.md) |
| 3.295 | [A Go CI failure has a headline](3.295-a-go-ci-failure-has-a-headline.md) |
| 3.296 | [`python-dev` names every way a check is weakened](3.296-python-dev-names-every-way-a-check-is-weakened.md) |
| 3.297 | [A repository adds to a packaged prompt without replacing it](3.297-a-repository-adds-to-a-packaged-prompt-without-r.md) |
| 3.298 | [A repository adds rules to every role that judges the whole change](3.298-a-repository-adds-rules-to-every-role-that-judge.md) |
| 3.299 | [An answer with no block is not a clean review](3.299-an-answer-with-no-block-is-not-a-clean-review.md) |
| 3.300 | [A `codex` model at capacity is waited out](3.300-a-codex-model-at-capacity-is-waited-out.md) |
| 3.301 | [A provider at capacity gets half an hour, and a batch goes on without it](3.301-a-provider-at-capacity-gets-half-an-hour-and-a-b.md) |
| 3.302 | [A failed turn hands over no answer](3.302-a-failed-turn-hands-over-no-answer.md) |
| 3.303 | [A note after the answer does not replace it](3.303-a-note-after-the-answer-does-not-replace-it.md) |
| 3.304 | [`claude`'s rejected credential is read from its result](3.304-claude-s-rejected-credential-is-read-from-its-re.md) |
| 3.305 | [refine-plan goes on without a reviewer at capacity, as run-plan does](3.305-refine-plan-goes-on-without-a-reviewer-at-capaci.md) |
| 3.306 | [The warmup batch leaves a provider at capacity to the first dispatch](3.306-the-warmup-batch-leaves-a-provider-at-capacity-t.md) |
| 3.307 | [A role at capacity is left out only when another asked the same question answered](3.307-a-role-at-capacity-is-left-out-only-when-another.md) |
| 3.308 | [A final-stage fix whose CI did not finish is checked once more, then blocks](3.308-a-final-stage-fix-whose-ci-did-not-finish-is-che.md) |
| 3.309 | [`ci.fast` runs before the PR when there is no `ci.full`](3.309-ci-fast-runs-before-the-pr-when-there-is-no-ci-f.md) |
| 3.310 | [A final-stage fix carries the checkpoint onto the entry it leaves](3.310-a-final-stage-fix-carries-the-checkpoint-onto-th.md) |
| 3.311 | [A pre-PR CI failure the base shares is not fixed in the unit](3.311-a-pre-pr-ci-failure-the-base-shares-is-not-fixed.md) |
| 3.312 | [gh-review reads a failed check's log from its job](3.312-gh-review-reads-a-failed-check-s-log-from-its-jo.md) |
| 3.313 | [A GitHub CI failure other units share is not fixed in the unit](3.313-a-github-ci-failure-other-units-share-is-not-fix.md) |
| 3.314 | [A unit's own `kept_references:` edit is reported, not held](3.314-a-unit-s-own-kept-references-edit-is-reported-no.md) |
| 3.315 | [The config file is `reasona.yml`](3.315-the-config-file-is-reasona-yml.md) |
| 3.316 | [A commit names no plan, no unit number and no local path](3.316-a-commit-names-no-plan-no-unit-number-and-no-loc.md) |
| 3.317 | [A CI failure a fix deferred without a commit is not sent again](3.317-a-ci-failure-a-fix-deferred-without-a-commit-is.md) |
| 3.318 | [A doc reference is read as Markdown writes it](3.318-a-doc-reference-is-read-as-markdown-writes-it.md) |
| 3.319 | [The closing report lists a dangling doc reference only while it still dangles](3.319-the-closing-report-lists-a-dangling-doc-referenc.md) |
| 3.320 | [Decision drift an earlier stage reported is listed apart](3.320-decision-drift-an-earlier-stage-reported-is-list.md) |
| 3.321 | [An exhausted account is checked again after two minutes first](3.321-an-exhausted-account-is-checked-again-after-two.md) |
| 3.322 | [Shared source is one advisory, a line per file](3.322-shared-source-is-one-advisory-a-line-per-file.md) |
| 3.323 | [A changed citing paragraph is paired with its successor](3.323-a-changed-citing-paragraph-is-paired-with-its-su.md) |
| 3.324 | [A clean merge into the unit's own source is checked](3.324-a-clean-merge-into-the-unit-s-own-source-is-chec.md) |
| 3.325 | [Up to `shared_source_job` units edit one source file at once](3.325-up-to-shared-source-job-units-edit-one-source-fi.md) |
| 3.326 | [A Compliance Review comment is found by its own words](3.326-a-compliance-review-comment-is-found-by-its-own.md) |
| 3.327 | [A comment from any other account counts only under its heading](3.327-a-comment-from-any-other-account-counts-only-und.md) |
| 3.328 | [A wave line names no concurrency figure](3.328-a-wave-line-names-no-concurrency-figure.md) |
| 3.329 | [The codedepth collapse keeps a `REGRESSION` finding](3.329-the-codedepth-collapse-keeps-a-regression-findin.md) |
| 3.330 | [A fix that committed nothing stores no route](3.330-a-fix-that-committed-nothing-stores-no-route.md) |
| 3.331 | [Every fix-required decision records its evidence](3.331-every-fix-required-decision-records-its-evidence.md) |
| 3.332 | [A citing paragraph counts once](3.332-a-citing-paragraph-counts-once.md) |
| 3.333 | [A clash in the authorized merge is reported](3.333-a-clash-in-the-authorized-merge-is-reported.md) |
| 3.334 | [refine-plan's resume baseline follows a new worktree's seed](3.334-refine-plan-s-resume-baseline-follows-a-new-work.md) |
| 3.335 | [ship-plan's resume baseline follows a new seed](3.335-ship-plan-s-resume-baseline-follows-a-new-seed.md) |
| 3.336 | [A decision taken on resume reads the operator's file once](3.336-a-decision-taken-on-resume-reads-the-operator-s.md) |
| 3.337 | [A CRLF plan keeps its line endings](3.337-a-crlf-plan-keeps-its-line-endings.md) |
| 3.338 | [A warmup that timed out is tried again](3.338-a-warmup-that-timed-out-is-tried-again.md) |
| 3.339 | [A spent fix budget names the cap that ran out](3.339-a-spent-fix-budget-names-the-cap-that-ran-out.md) |
| 3.340 | [refine-plan's doc-move advisories leave the plan documents out](3.340-refine-plan-s-doc-move-advisories-leave-the-plan.md) |
| 3.341 | [A deleted document's remaining citations are reported](3.341-a-deleted-document-s-remaining-citations-are-rep.md) |
| 3.342 | [The plan refine-plan delivered is authorized by the operator's next record](3.342-the-plan-refine-plan-delivered-is-authorized-by.md) |
| 3.343 | [A plan names the documents a PR changes in `files` alone](3.343-a-plan-names-the-documents-a-pr-changes-in-files.md) |
| 3.344 | [A CI failure the host caused is run again, not handed to dev](3.344-a-ci-failure-the-host-caused-is-run-again-not-ha.md) |
| 3.345 | [A dev fix the host failed is kept unverified](3.345-a-dev-fix-the-host-failed-is-kept-unverified.md) |
| 3.346 | [A label's closing note is left out of its name](3.346-a-label-s-closing-note-is-left-out-of-its-name.md) |
| 3.347 | [A doc reference's targets are read as one chain from its path](3.347-a-doc-reference-s-targets-are-read-as-one-chain.md) |
| 3.348 | [A dotted chain's parts are looked for in one file](3.348-a-dotted-chain-s-parts-are-looked-for-in-one-fil.md) |
| 3.349 | [A decision the operator typed after refine-plan is not self-decided](3.349-a-decision-the-operator-typed-after-refine-plan.md) |
| 3.350 | [The scan stage reconfirms a settled finding before a no-op fail](3.350-the-scan-stage-reconfirms-a-settled-finding-befo.md) |
| 3.351 | [Every dispatch from a unit worktree reads the top-level repo's `run_plan:` limits](3.351-every-dispatch-from-a-unit-worktree-reads-the-to.md) |
| 3.352 | [gh-review reports a snapshot fetch that keeps failing](3.352-gh-review-reports-a-snapshot-fetch-that-keeps-fa.md) |
| 3.353 | [A session entry records its cwd relative to the repo](3.353-a-session-entry-records-its-cwd-relative-to-the.md) |
| 3.354 | [An empty squash body is sent, not left to GitHub's default](3.354-an-empty-squash-body-is-sent-not-left-to-github.md) |
| 3.355 | [dev's commit shape names what a commit message never carries](3.355-dev-s-commit-shape-names-what-a-commit-message-n.md) |
| 3.356 | [A base merge commit is titled after the base, not the branch](3.356-a-base-merge-commit-is-titled-after-the-base-not.md) |
| 3.357 | [A gate run that finished without a verdict stops the watch](3.357-a-gate-run-that-finished-without-a-verdict-stops.md) |
| 3.358 | [A warmup that timed out in the batch is left to the first dispatch](3.358-a-warmup-that-timed-out-in-the-batch-is-left-to.md) |
| 3.359 | [A cancel followed by a red run names the red run](3.359-a-cancel-followed-by-a-red-run-names-the-red-run.md) |
| 3.360 | [A shared GitHub CI failure is matched on its failure lines, and its first unit stays unheld](3.360-a-shared-github-ci-failure-is-matched-on-its-fai.md) |
| 3.361 | [A reused PR is pushed to local HEAD before gh-review reads it](3.361-a-reused-pr-is-pushed-to-local-head-before-gh-re.md) |
| 3.362 | [Post-merge CI leaves out runs GitHub starts on its own](3.362-post-merge-ci-leaves-out-runs-github-starts-on-i.md) |
| 3.363 | [The PTY runner holds the slave open until it has read the output](3.363-the-pty-runner-holds-the-slave-open-until-it-has.md) |
| 3.364 | [A shipped unit's worktree gets ten minutes to go, and a removal that fails is reported](3.364-a-shipped-unit-s-worktree-gets-ten-minutes-to-go.md) |
| 3.365 | [The closing summary names a refused base sync once](3.365-the-closing-summary-names-a-refused-base-sync-on.md) |
| 3.366 | [A `claude` dispatch runs on the operator's API keys before the subscription login](3.366-a-claude-dispatch-runs-on-the-operator-s-api-key.md) |
| 3.367 | [`env:` sets the variables the pipeline commands run with](3.367-env-sets-the-variables-the-pipeline-commands-run.md) |
| 3.368 | [Lifecycle commands at four points of a run-plan](3.368-lifecycle-commands-at-four-points-of-a-run-plan.md) |
| 3.369 | [`read_only_paths:` names what every role may read outside its worktree](3.369-read-only-paths-names-what-every-role-may-read-o.md) |
| 3.370 | [A change left uncommitted is committed before a base merge](3.370-a-change-left-uncommitted-is-committed-before-a.md) |
| 3.371 | [`run_plan.shared_source_exempt` names source files units share freely](3.371-run-plan-shared-source-exempt-names-source-files.md) |
| 3.372 | [One table names a file's kind](3.372-one-table-names-a-file-s-kind.md) |
| 3.373 | [A review or scan finding filed under the open PR is not a fix](3.373-a-review-or-scan-finding-filed-under-the-open-pr.md) |
| 3.374 | [A merging unit waits on GitHub CI once](3.374-a-merging-unit-waits-on-github-ci-once.md) |
| 3.375 | [A criterion that passed at this head is not run again](3.375-a-criterion-that-passed-at-this-head-is-not-run.md) |
| 3.376 | [A failed criterion's reason names its timeout](3.376-a-failed-criterion-s-reason-names-its-timeout.md) |
| 3.377 | [A head read gives up after 30 s](3.377-a-head-read-gives-up-after-30-s.md) |
| 3.378 | [A command once a plan has landed](3.378-a-command-once-a-plan-has-landed.md) |
| 3.379 | [A `claude` dispatch runs on the credentials its environment holds](3.379-a-claude-dispatch-runs-on-the-credentials-its-en.md) |
| 3.380 | [`env:`, `read_only_paths:` and `plan-models:` are read live](3.380-env-read-only-paths-and-plan-models-are-read-liv.md) |
| 3.381 | [A failed `plan_complete` is resolved by one remediation unit](3.381-a-failed-plan-complete-is-resolved-by-one-remedi.md) |
| 3.382 | [The suite no longer reads reasona's own source or documents](3.382-the-suite-no-longer-reads-reasona-s-own-source-o.md) |
| 3.383 | [The last traces of the former dispatch engine are removed](3.383-the-last-traces-of-the-former-dispatch-engine-ar.md) |
| 3.384 | [A long resumed conversation is compacted before the next prompt](3.384-a-long-resumed-conversation-is-compacted-before.md) |
| 3.385 | [A role's preamble names the channel its report is read from](3.385-a-role-s-preamble-names-the-channel-its-report-i.md) |
| 3.386 | [refine-plan's roles answer in their final answer](3.386-refine-plan-s-roles-answer-in-their-final-answer.md) |
| 3.387 | [refine-plan honors `reasona stop`](3.387-refine-plan-honors-reasona-stop.md) |
| 3.388 | [The child env filter drops the retired skills' prefixes](3.388-the-child-env-filter-drops-the-retired-skills-p.md) |
| 3.389 | [A `node-dev` profile ships for JavaScript and TypeScript](3.389-a-node-dev-profile-ships-for-javascript-and-type.md) |
| 3.390 | [A `php-dev` profile ships for PHP](3.390-a-php-dev-profile-ships-for-php.md) |
| 3.391 | [Profiles ship for seven more languages](3.391-profiles-ship-for-seven-more-languages.md) |
| 3.392 | [`--skip-pr` leaves a branch out of a run](3.392-skip-pr-leaves-a-branch-out-of-a-run.md) |
| 3.393 | [A relative `PWD` is made absolute at startup](3.393-a-relative-pwd-is-made-absolute-at-startup.md) |
| 3.394 | [The half-named branch error suggests `--skip-pr`](3.394-the-half-named-branch-error-suggests-skip-pr.md) |
| 3.395 | [An issue per PR is a setting, off by default](3.395-an-issue-per-pr-is-a-setting-off-by-default.md) |
| 3.396 | [An issue body uses the PR body's headings](3.396-an-issue-body-uses-the-pr-body-s-headings.md) |
| 3.397 | [PR and issue bodies follow the repository's templates](3.397-pr-and-issue-bodies-follow-the-repository-templates.md) |
| 3.398 | [No PR or issue body carries a task-list box](3.398-no-pr-or-issue-body-carries-a-task-list-box.md) |
| 3.399 | [The PR title style is a setting](3.399-the-pr-title-style-is-a-setting.md) |
