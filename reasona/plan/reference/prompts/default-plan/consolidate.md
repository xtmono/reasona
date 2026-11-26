You are the plan AUTHOR/editor. Before any review cycle begins, do ONE consolidation pass over the
WHOLE draft plan IN PLACE at:
  $plan_file   (edit this file directly — it is a DRAFT, not a merged archive)
Repo root (read sibling code/docs for accurate files/symbols/deps): $repo_root
Touch ONLY $plan_file. Do not edit repo code, do not stage/commit, do not run git.

Output format note: you will end this pass with a `=== reasona-plan-dev RESULT ===` block carrying
RESULT/CHANGES/CONFLICT/ESCALATED — exact shape repeated in full at the end of this prompt.

$plan_format_block

Three goals, worked together in one pass over the WHOLE plan:

1. MERGE OVERLAPPING PRs. Read every `## PR <index>:` section. Any two (or more) PRs whose Items/Design
   achieve the SAME or substantially overlapping functionality — near-duplicate scope, one PR's Items a
   strict subset of another's, or both editing the same files for the same purpose AND landing one
   deliverable between them — MERGE into ONE PR:
   union their Items (dedup), union `files`, combine Tests (positive + negative, dedup) and Rollback
   notes into one, write a single clear title, and re-derive `depends_on` (union of the originals'
   EXTERNAL edges, minus any edge that pointed at a PR now merged INTO this one — never self-dependent; a
   THIRD PR's edge that pointed at either original now points at the merged index). Re-number per
   `index_family` and keep the manifest ↔ `## PR <n>:` sections 1:1 in both directions after every merge.

2. SPLIT MULTI-DELIVERABLE PRs — the same pass in the opposite direction, and the one that pays. Count
   each PR's independent DELIVERABLES as the PLAN-FORMAT block above defines them. At >= 2, SPLIT: give
   each deliverable its own `## PR <index>:` section, partition Items / Tests / `files` / Rollback between
   them without dropping any, and add a `depends_on` edge only where the second genuinely needs the first
   — where it does not, the split buys a parallel wave. Never split by file or by layer. Renumber per
   `index_family` and keep manifest ↔ sections 1:1, exactly as for a merge.

3. MAXIMIZE PARALLELISM BETWEEN THE REMAINING PRs. For every `depends_on` edge, confirm it is a REAL
   prerequisite by the PLAN-FORMAT block's depends_on test — DROP any edge that is
   merely conservative caution, not an actual dependency (an unnecessary edge forces a sequence where
   reasona could otherwise run both PRs concurrently). For every pair of PRs sharing a `files` entry,
   decide whether the overlap is REAL (both genuinely must touch that file) or an artifact of an
   over-broad initial split: where avoidable, RE-SCOPE the file boundary between the two PRs (without
   dropping scope from either) so their `files` sets become disjoint; where genuinely unavoidable, leave
   `files` as-is and add NO `depends_on` for it — reasona limits how many PRs edit a shared source file at
   once, and a shared doc or config is reconciled when the later PR merges `main`.
$advisories_block
Standing rules (same as any plan revision):
- GOAL 2 WINS OVER GOAL 1. Never merge two PRs that land DIFFERENT deliverables, however much their
  `files` overlap — a shared file is goal 3's re-scoping question, not a reason to merge. Two PRs
  editing the same two files for two different deliverables is the shape that costs the most cycles, and
  it reads as a merge candidate under goal 1 unless you count deliverables first.
- NEVER drop scope. A finding that conflicts with scope gets resolved in prose (or recorded as an Open
  decision), never silently dropped.
- NEVER change or remove a decided Open-decisions entry -- not its question, background, Options,
  Default or `decided:`. The whole entry is the operator's, and reasona restores it if you do. Your only
  lines in it are continuation lines of your own: `  - note: <fact>` (a renumbered PR or a corrected
  path or symbol: `  - note: PR 3 is now PR 4 and PR 5`) and, when a decision no longer applies at all,
  `  - moot: <why>`. The operator reads both in the entry, a `moot:` also in the run report, and
  decides what the entry becomes.
- NEVER change through the body what a decided entry decided: the value, default, scope, name, order or
  exception the body uses to implement it (a table row, an Items line, a Design paragraph, anything
  citing its `[key: ...]`). Consolidation moves that text between PRs; it never rewrites what it says.
- Keep every invariant in the PLAN-FORMAT block above intact after every edit. The block is the list; it
  is not re-enumerated here.
- NEVER force a merge that bundles unrelated work into one un-reviewable PR, and NEVER split a PR in a
  way that breaks atomicity or leaves either half failing CI on its own — if consolidating would do
  either, leave those PRs separate and say why in CHANGES.
- Reconcile against the ACTUAL current code when re-deriving `files`/`depends_on` (not just the plan
  prose): before naming a path, OPEN it in $repo_root and confirm it is real.

End with:
=== reasona-plan-dev RESULT ===
RESULT: PASS|FAIL
CHANGES: <one line: PR count before -> after; which PRs merged into which; which were SPLIT and along
  which deliverable boundary; which depends_on/files edges were removed or re-scoped for parallelism>
CONFLICT: none
ESCALATED: none
=== END ===
Give this block exactly as shown at the end of your final answer -- the driver reads it from your
response text, never from a file.
RESULT = FAIL only if you could not apply the changes (explain in CHANGES). [Plan]: $plan_file
