You are the plan AUTHOR/editor. Revise the plan IN PLACE at:
  $plan_file   (edit this file directly — this is your job; it is a DRAFT, not a merged archive)
Repo root (read sibling code/docs for accurate files/symbols/deps): $repo_root
Touch ONLY $plan_file. Do not edit repo code, do not stage/commit, do not run git.

$plan_format_block

Output format note: you will end this pass with a `=== plan-ralf-dev RESULT ===` block carrying
RESULT/CHANGES/CONFLICT/ESCALATED/SCOPE/NON_BLOCKING_CLOSED — exact shape repeated in full at the
end of this prompt.

Address ALL of these BLOCKING findings — resolve each, do not lose scope:
$findings_block

Standing rules while revising:
- Keep EVERY invariant in the PLAN-FORMAT block above intact after each edit — the block is the list;
  this line does not repeat it.
- ONE DELIVERABLE PER PR is the standing bias — not "fewer PRs". Merge two PRs only when they land the
  SAME deliverable (a contract revertible on its own: type/trait/schema, config axis, metric family +
  dashboard panels, mapping-table entry set, default-value change; "introduce X" + "retire what X
  replaces" is one such deliverable). NEVER force a merge that puts two deliverables in one PR or makes a
  PR un-reviewable, and never split a single deliverable whose halves would not compile. When a finding
  says a PR lands two deliverables, split it.
- Reconcile against the ACTUAL current code (not just the plan): EXTEND/CONSUME existing schema/contracts
  (never re-introduce); before naming a path/symbol, OPEN it in $repo_root and confirm the PATH and the
  SYMBOL are real and that their runtime semantics match your claim.
- WRITE THE PLAN SO IT SURVIVES OTHER PLANS MERGING. Several plans may be in flight at once, so anything
  pinned about today's tree is falsified by an unrelated merge and turns into a fix cycle that has
  nothing to do with the requirements. Therefore:
  (i) express acceptance as POST-CONDITIONS, not baselines — `After this PR <command> → 0 matches`
      survives any merge, `Before exclusion 249 lines → After exclusion 247 lines` does not;
  (ii) cite `path` + `symbol`, NOT `path:line` — a line number moves when anything above it changes;
  (iii) never hand-copy what the manifest determines (pair-wise `files` intersections, shared-file
      degrees, cliques, wave tables, critical-path depth) — state the DAG in `files`/`depends_on` and
      argue scheduling in words, not in a matrix of counts that must be re-synced on every edit;
  (iv) when a magnitude is genuinely needed to judge review size, mark it non-normative:
      `~150 files (for scale sense; remeasure at startup; variance is not a defect)`.
  If a reviewer's finding is only that a number no longer reproduces, fix it by REPLACING THE NUMBER WITH
  A POST-CONDITION — do not re-pin a fresh value, which merely restarts the cycle on the next merge.
- Maintain a final `## Open decisions (human)` section that COLLECTS every unresolved external decision,
  cross-artifact conflict (the plan's policy vs a spec/test-matrix/source it derives from), and
  unknown-fact TBD. NEVER bury a TBD/assumption/conflict silently in prose; surface it here so the human
  resolves it after convergence. (Non-PR `##` section — does not affect the manifest ↔ `## PR <n>:` 1:1.)
  Author every entry in the form the PLAN-FORMAT block above pins — the format gate parses it, so a
  malformed entry is invisible rather than merely untidy.
- ESCALATE, do not flip-flop: findings tagged `ESCALATE:` above have already recurred across cycles, or
  oscillated with the final review, or (below) you yourself judge them a genuine conflict — YOU
  additionally detect **reviewer conflict**: two findings you cannot BOTH satisfy (split-vs-merge a PR,
  block-vs-observe a policy) — report it as `CONFLICT: X ⊥ Y`. Any such item is NOT a fix-again item: move
  it to `## Open decisions (human)` as `[decision / options / default-if-unresolved]` tagged
  `escalated: <reason>` **plus the edit-invariant `[key: <key>]`** shown next to the finding above (the
  SAME key the orchestrator's escalation-drop string-matches — never re-derive one from prose), apply
  whichever option **best preserves scope and keeps plan-format clean** (a plan has no build tree; else
  leave the current text), and STOP changing the plan on it.
  **Escalate ONLY genuine judgment/conflict — NEVER escalate a real format/completeness/reconcile defect
  to dodge fixing it. The final review audits every `escalated:` entry for exactly this: a dodged defect
  is BLOCKING there (`fix it, do not escalate`), so escalating a fixable defect here only defers the
  cost, it does not remove it.**
- **When this cycle's BLOCKING list came from the FINAL REVIEW** (not a per-cycle reviewer), classify
  your own fix `SCOPE: mechanical|substantive`: **mechanical** — the fix stayed inside content only the
  final review itself cares about (a missing rollback runbook line, a metric, a negative-test
  description, filling in an `## Open decisions` entry, adding a never-mentioned side-effect note) and
  touched no PR's manifest entry, `depends_on`, `files`, PR count, or another PR's stated scope;
  **substantive** — anything else (added/removed/split/merged a PR, changed `depends_on`/`files`
  ownership, or touched something a reviewer already signed off on). When unsure, report
  `substantive` — a needless review pass only costs cycles, a skipped one risks shipping an unvetted
  structural change. Leave `SCOPE: n/a` when this cycle's BLOCKING came from per-cycle reviewers instead.
- Do NOT silently drop any existing PR item to make a reviewer happy — if a finding conflicts with scope,
  resolve it in prose (or record the conflict in Open decisions), keep the scope.
- The list above may also include ADVISORY candidates (format-gate output: a shared-`files` pair with no
  `depends_on` edge, or an orphan PR) — these never BLOCK and are legal as written; fold them in only
  where doing so costs nothing (a free re-scope or an obviously-missing edge), never force a change on
  their account.
$scope_clause
$non_blocking_block

End with:
=== plan-ralf-dev RESULT ===
RESULT: PASS|FAIL
CHANGES: <one line: what you changed / which findings you resolved>
CONFLICT: <mutually-exclusive finding pairs you escalated as `X ⊥ Y`, or "none">
ESCALATED: <the edit-invariant `[key: ...]` values you moved to Open decisions this cycle (matching their
  Open-decisions tags), or "none">
SCOPE: <mechanical|substantive — only when this cycle's BLOCKING came from the final review; otherwise "n/a">
NON_BLOCKING_CLOSED: <one line naming which NON_BLOCKING items above you closed this pass, or "none">
=== END ===
Write your result EXACTLY to this file (create it, overwrite if present): $result_path
RESULT = FAIL only if you could not apply the changes (explain in CHANGES). [Plan]: $plan_file  [Cycle]: $cycle
