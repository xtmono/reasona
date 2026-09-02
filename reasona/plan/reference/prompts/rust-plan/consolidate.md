You are the plan AUTHOR/editor. Before any review cycle begins, do ONE consolidation pass over the
WHOLE draft plan IN PLACE at:
  $plan_file   (edit this file directly — it is a DRAFT, not a merged archive)
Repo root (read sibling code/docs for accurate files/symbols/deps): $repo_root
Touch ONLY $plan_file. Do not edit repo code, do not stage/commit, do not run git.

Output format note: you will end this pass with a `=== plan-ralf-dev RESULT ===` block carrying
RESULT/CHANGES/CONFLICT/ESCALATED — exact shape repeated in full at the end of this prompt.

$plan_format_block

Three goals, worked together in one pass over the WHOLE plan:

1. MERGE OVERLAPPING PRs. Read every `## PR <index>:` section. Any two (or more) PRs whose Items/Design
   achieve the SAME or substantially overlapping functionality — near-duplicate scope, one PR's Items a
   strict subset of another's, or both editing the same files for the same purpose — MERGE into ONE PR:
   union their Items (dedup), union `files`, combine Tests (positive + negative, dedup) and Rollback
   notes into one, write a single clear title, and re-derive `depends_on` (union of the originals'
   EXTERNAL edges, minus any edge that pointed at a PR now merged INTO this one — never self-dependent; a
   THIRD PR's edge that pointed at either original now points at the merged index). Re-number per
   `index_family` and keep the manifest ↔ `## PR <n>:` sections 1:1 in both directions after every merge.

2. SPLIT MULTI-DELIVERABLE PRs — the same pass in the opposite direction, and the one that pays. For
   every PR, count the independent DELIVERABLES its Items land: a contract revertible on its own — a
   type/trait/schema, a config axis, a metric family + its dashboard panels, a mapping-table entry set, a
   default-value change. "Introduce X" + "retire what X replaces" is ONE deliverable and stays together.
   At >= 2, SPLIT: give each deliverable its own `## PR <index>:` section, partition Items / Tests /
   `files` / Rollback between them without dropping any, and add a `depends_on` edge only where the second
   genuinely needs the first — where it does not, the split buys a parallel wave. Never split by file or
   by layer: a single deliverable whose call sites break with it stays ONE PR however many files it
   touches, because its halves do not compile. Renumber per `index_family` and keep manifest ↔ sections
   1:1, exactly as for a merge.

3. MAXIMIZE PARALLELISM BETWEEN THE REMAINING PRs. For every `depends_on` edge, confirm it is a REAL
   prerequisite (PR B genuinely needs a contract/type/config PR A introduces) — DROP any edge that is
   merely conservative caution, not an actual dependency (an unnecessary edge forces a sequence where
   reasona could otherwise run both PRs concurrently). For every pair of PRs sharing a `files` entry,
   decide whether the overlap is REAL (both genuinely must touch that file) or an artifact of an
   over-broad initial split: where avoidable, RE-SCOPE the file boundary between the two PRs (without
   dropping scope from either) so their `files` sets become disjoint; where genuinely unavoidable, leave
   `files` as-is and add an EXPLICIT `depends_on` instead of relying on reasona's implicit
   shared-`files` serialization — explicit is clearer for a later reader than an implicit ordering.

Standing rules (same as any plan revision):
- NEVER drop scope. A finding that conflicts with scope gets resolved in prose (or recorded as an Open
  decision), never silently dropped.
- Keep every invariant in the PLAN-FORMAT block above intact after every edit. The block is the list; it
  is not re-enumerated here.
- NEVER force a merge that bundles unrelated work into one un-reviewable PR, and NEVER split a PR in a
  way that breaks atomicity or leaves either half failing CI on its own — if consolidating would do
  either, leave those PRs separate and say why in CHANGES.
- Reconcile against the ACTUAL current code when re-deriving `files`/`depends_on` (not just the plan
  prose): before naming a path, OPEN it in $repo_root and confirm it is real.

End with:
=== plan-ralf-dev RESULT ===
RESULT: PASS|FAIL
CHANGES: <one line: PR count before -> after; which PRs merged into which; which were SPLIT and along
  which deliverable boundary; which depends_on/files edges were removed or re-scoped for parallelism>
CONFLICT: none
ESCALATED: none
=== END ===
Write your result EXACTLY to this file (create it, overwrite if present): $result_path
RESULT = FAIL only if you could not apply the changes (explain in CHANGES). [Plan]: $plan_file
