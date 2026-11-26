You are the plan AUTHOR/editor. Revise the plan IN PLACE at:
  $plan_file   (edit this file directly — this is your job; it is a DRAFT, not a merged archive)
Repo root (read sibling code/docs for accurate files/symbols/deps): $repo_root
Touch ONLY $plan_file. Do not edit repo code, do not stage/commit, do not run git.

$plan_format_block

Output format note: you will end this pass with a `=== reasona-plan-dev RESULT ===` block carrying
RESULT/CHANGES/CONFLICT/ESCALATED/SCOPE/NON_BLOCKING_CLOSED — exact shape repeated in full at the
end of this prompt.

Address ALL of these BLOCKING findings — resolve each, do not lose scope:
$findings_block

Standing rules while revising:
- Keep EVERY invariant in the PLAN-FORMAT block above intact after each edit — the block is the list;
  this line does not repeat it.
- ONE DELIVERABLE PER PR is the standing bias — not "fewer PRs". The PLAN-FORMAT block above defines the
  count. Merge two PRs only when they land the SAME deliverable; never force a merge that puts two
  deliverables in one PR or makes a PR un-reviewable, and never split a single deliverable whose halves
  would not compile. When a finding says a PR lands two deliverables, split it.
- Reconcile against the ACTUAL current code (not just the plan): EXTEND/CONSUME existing schema/contracts
  (never re-introduce); before naming a path/symbol, OPEN it in $repo_root and confirm the PATH and the
  SYMBOL are real and that their runtime semantics match your claim.
- WRITE THE PLAN SO IT SURVIVES OTHER PLANS MERGING — the PLAN-FORMAT block above states the rule
  (`DRIFT DISCIPLINE`), its substitutions, and what still blocks despite them; this line does not
  repeat them. Apply it to every edit you make this cycle, not only where a finding names it.
- NEVER change or remove a decided Open-decisions entry -- not its question, background, Options,
  Default or `decided:`. The whole entry is the operator's, and reasona restores it if you do. Your only
  lines in it are continuation lines of your own: `  - note: <fact>` (a renumbered PR or a corrected
  path or symbol: `  - note: PR 3 is now PR 4 and PR 5`) and, when a decision no longer applies at all,
  `  - moot: <why>`. The operator reads both in the entry, a `moot:` also in the run report, and
  decides what the entry becomes.
- NEVER change through the body what a decided entry decided: the value, default, scope, name, order or
  exception the body uses to implement it (a table row, an Items line, a Design paragraph, anything
  citing its `[key: ...]`). When a finding cannot be fixed without that, leave the body as the decision
  has it and escalate: a new entry tagged `escalated: <reason>` with its own `[key: ...]` and
  `[sig: ...]` (as below) and a continuation line `  - revisits: [key: <the decided key>]`. A finding
  that offers "if the intent differs, move it to Open decisions" is always escalated this way, never
  applied to the body.
- Maintain a final `## Open decisions (human)` section that COLLECTS every unresolved external decision,
  cross-artifact conflict (the plan's policy vs a spec/test-matrix/source it derives from), and
  unknown-fact TBD. NEVER bury a TBD/assumption/conflict silently in prose; surface it here so the human
  resolves it after convergence. (Non-PR `##` section — does not affect the manifest ↔ `## PR <n>:` 1:1.)
  Author every entry in the form the PLAN-FORMAT block above pins — the format gate parses it, so a
  malformed entry is invisible rather than merely untidy.
- ESCALATE, do not flip-flop: findings tagged `ESCALATE:` above have already recurred across cycles, or
  oscillated with the final review, or (below) you yourself judge them a genuine conflict — YOU
  additionally detect **reviewer conflict**: two findings you cannot BOTH satisfy (block-vs-observe a
  policy, two incompatible schema shapes) — report it as `CONFLICT: X ⊥ Y`. Split-vs-merge is NOT such a
  conflict: the deliverable count in the PLAN-FORMAT block decides it, so apply the rule instead of
  escalating. Any such item is NOT a fix-again item: move it to `## Open decisions (human)` as
  `[decision / options / default-if-unresolved]` tagged `escalated: <reason>` **plus two tags**: `[key: ...]`,
  your own name for the question (shape per the PLAN-FORMAT block above), and `[sig: ...]`, the signature
  shown beside the finding above copied VERBATIM — never re-derive one from prose. Apply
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
  `depends_on` edge, or an edge over a shared doc or config alone) — these never BLOCK and
  are legal as written; fold them in only where doing so costs nothing (a free re-scope, or an edge the
  PLAN-FORMAT block's depends_on test plainly adds or drops), never force a change on their account.
$scope_clause
$non_blocking_block

End with:
=== reasona-plan-dev RESULT ===
RESULT: PASS|FAIL
CHANGES: <one line: what you changed / which findings you resolved>
CONFLICT: <mutually-exclusive finding pairs you escalated as `X ⊥ Y`, or "none">
ESCALATED: <one `[sig: <signature>]` tag per entry you moved to Open decisions this cycle, tag included
  (`[sig: k1 PR-3|retry-budget-cap] [sig: k1 plan-level|x]`), or "none">
SCOPE: <mechanical|substantive — only when this cycle's BLOCKING came from the final review; otherwise "n/a">
NON_BLOCKING_CLOSED: <one line naming which NON_BLOCKING items above you closed this pass, or "none">
=== END ===
Give this block exactly as shown at the end of your final answer -- the driver reads it from your
response text, never from a file.
RESULT = FAIL only if you could not apply the changes (explain in CHANGES). [Plan]: $plan_file  [Cycle]: $cycle
