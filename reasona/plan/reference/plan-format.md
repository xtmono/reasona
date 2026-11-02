---
name: plan-format
description: Detail plans / PRDs under docs/plans/ must be run-plan-parseable (YAML manifest + per-PR prose) AND complete. Covers both authoring a new plan (e.g. from an architecture doc) and editing an existing one.
paths:
  - "docs/plans/*.md"
  - "docs/plans/**/*.md"
  - "**/docs/plans/*.md"
  - "**/docs/plans/**/*.md"
---

# Plan / PRD format & authoring (run-plan-parseable)

Files under `docs/plans/` are development PRDs consumed by **`reasona run-plan`**. Whether you are **authoring** a
new one (e.g. deriving a detail plan from an architecture/design doc) or **editing** an existing one,
the result MUST be both:

1. **Machine-parseable** — a YAML frontmatter manifest gives `run-plan`'s scheduler the PR DAG
   deterministically (~zero tokens) while dev agents read the prose; and
2. **Complete** — every shippable unit in the source (feature, contract, metric, test, risk, rollback,
   runbook) is covered by some PR. Silent scope loss is the #1 failure mode of plan authoring.

Authoring the plan **directly here is the supported path** — you do NOT need a separate generator tool,
and you should NOT try to derive a detail plan from an architecture doc with `reasona make-prd` (that
path under-extracts and silently drops whole features). Use **`reasona make-prd`** for ONE thing
only: reformatting an **already-written, free-form** PRD into the strict format below.

## Required structure

1. **Top — YAML frontmatter manifest** (authoritative; the scheduler parses ONLY this for structure):

   ```yaml
   ---
   plan: <kebab-name>
   index_family: arabic            # one of: arabic | latin | roman | dotted  (use ONE)
   pr_units:
     - index: 1
       title: "<imperative, ≤60 chars, no trailing period>"
       type: feat                  # CC type: feat|fix|docs|refactor|chore|test|ci|deps|perf|build|style|revert
       depends_on: []              # other indices that must merge first
       files: [src/.../x.ext]      # repo-relative paths this PR creates/edits
       acceptance:                 # OPTIONAL -- executable acceptance criteria, `run-plan`'s ship gate runs these
         - id: AC-1-1
           cmd: "make test TEST=parse_config_compat"   # any command the repository runs
           expect: exit0            # exit0 | exit_nonzero | stdout_matches (+ pattern:)
       kept_references:            # OPTIONAL -- lines outside `files` that cite a heading this PR removes as a record
         docs/backlog/x.md: ["§6", "「Runbook」", "#ports"]   # quote each target; `#` starts a YAML comment
       shared: [docs-move]         # OPTIONAL -- keys of `## <title> [shared: <key>]` sections this PR follows
   ---
   ```

   Optional — a unit with none passes the ship gate with a warning, never a refusal.
   `reasona/acceptance.py` is the single authority on an entry's validity — this format documents the
   shape, not the validation.

2. **Body — one prose section per PR**, in the shape the ROLE-INVARIANTS block pins:

   ```markdown
   ## PR 1: <title, identical to the manifest entry>

   **Items**:
   - [ ] …

   **Design / cross-PR notes**: …

   **Tests (positive + negative)**: …

   **Rollback**: …
   ```

3. **Last — `## Open decisions (human)`**, the final `##` section, collecting every unresolved external
   decision / cross-artifact conflict / unknown-fact TBD. Its form is pinned in the ROLE-INVARIANTS block
   below; this item shows the shape and explains why that form is a machine contract rather than a style
   preference.

   ```markdown
   ## Open decisions (human)

   - [key: rejection-delta] Does the category axis inherit the join axis's rejection contract?
     - Options: (i) accept the tightening · (ii) WARN instead of a hard error · (iii) drop the contract
     - Default if unresolved: (i)
     - decided: (i) — 0 cross-category pairs among the 28 dispatched, so nothing breaks today
   ```

   Both `refine-plan`'s format gate and `run-plan`'s Open Decisions Gate parse the section with
   `reasona/plan/check_plan.py`, so its shape is load-bearing rather than cosmetic. Each rule earns
   its place: a section written as a **table** reports **zero** entries, because the rows are invisible to
   the parser and every decision in them goes uncounted — `check_plan.py` rejects column-0 table rows for
   exactly that reason. `[key: …]` names the entry; an escalated entry also carries `[sig: …]`, the value
   the escalation-drop string-matches (the ROLE-INVARIANTS block below pins the exact shape). `decided:`
   exists because a silently-unmarked default is not a decision, and `run-plan` refuses to start while any
   entry lacks it. A **"resolved" subsection** is banned because a decided entry keeping its place is what
   makes the section a complete ledger — open and closed alike — whereas a sibling list re-creates the
   "which list does this belong in" judgment the bullet rule exists to remove.

## Invariants (don't break on edits)

This block is the **single authority** for the invariants. The role prompts do not restate it —
reasona's `roles.plan_format_block()` extracts the fence below and pastes it into every role prompt,
so a rule changed here reaches the roles without a second edit.

<!-- BEGIN ROLE-INVARIANTS -->
```
PLAN-FORMAT (authoritative — the plan MUST satisfy all of these):
- Top: YAML frontmatter manifest — `plan:` (kebab), `index_family:` (ONE of arabic|latin|roman|dotted),
  `pr_units:` list of { index, title (imperative, ≤60 chars, no trailing period), type (feat|fix|docs|
  refactor|chore|test|ci|deps|perf|build|style|revert), depends_on: [intra-plan indices], files: [repo-relative],
  acceptance: [OPTIONAL — {id, cmd, expect: exit0|exit_nonzero|stdout_matches, pattern?}],
  kept_references: {OPTIONAL — repo-relative file: [quoted `§N` | `#anchor` | `「heading」`]},
  shared: [OPTIONAL — keys of shared sections] }.
  Indices are UNIQUE and use ONE index_family.
- SHARED SECTION — a rule several PRs follow is written once, in its own top-level section headed
  `## <title> [shared: <key>]` (key: letters, digits, `-`, `_`, `.`), anywhere outside a PR section, and every
  PR it rules lists the key in its `shared:`. The section reaches exactly those PRs' dev and reviewer prompts,
  after their own section; prose naming it reaches no one, and copying it into each PR section leaves copies
  to drift. Each key names one section; a key with no section is a plan error.
- Body: one prose section per PR headed EXACTLY `## PR <index>: <title>` — 1:1 with the manifest in BOTH
  directions; index+title match exactly. Each section has: **Items** (`- [ ]` checklist) / **Design / cross-PR
  notes** / **Tests** (positive + negative) / a **Rollback** note.
- depends_on references only existing intra-plan indices; the graph is ACYCLIC. Cross-plan prerequisites stay
  in prose, never in depends_on.
- `files` = a CONSERVATIVE SUPERSET (every file the PR is likely to create/edit) — it is `run-plan`'s parallelism
  basis, so under-declaring risks two PRs editing one file unseen. Two PRs declaring the same SOURCE file
  (`.rs`, `.py`, `.ts`, ...) run at most `run_plan.shared_source_job` (default 3) at a time: `run-plan` limits
  them itself. Two sharing only a doc, config or lockfile run in parallel, and the later one's sync merge
  reconciles the file. depends_on records a real ordering, never a shared file. List files, not directories:
  a directory entry (`src/x/`) or a glob naming no extension declares every file under it and counts as
  SOURCE, so it shares that limit with any PR declaring a file it covers. An extensionless file the
  repository already holds (`Makefile`, `.gitignore`) is not source.
  ENUMERATE, never sample: for every type, interface or trait, field, variant, function or config key a
  PR changes, renames or removes, search the repository for its uses (`git grep -w <name>`) and list
  each file the change breaks or falsifies: implementors, the literals that construct it and the
  branches that match on it, re-exports (a package or module index file), examples, unit and
  integration tests and their support files, and docs that state the old name or behavior (runbooks,
  glossary, observability, test guides). A dependency change lists the manifest and the lockfile; a
  file the Items create is listed too.
- SHARED HELPER — when PRs that are otherwise independent (no depends_on path between them, each owning its
  own module) would each edit one shared SOURCE file (a boundary check, a util, a shared table), move every
  edit of that file into ONE foundation PR that lands first; the others depend_on it, consume what it adds,
  and leave the file out of their `files`. Left spread, run-plan runs no more than `shared_source_job` of them
  at a time, so one file chains groups that could have run in parallel. PRs inside one module editing that
  module's own file stay as they are: that order is real.
- depends_on TEST: PR B depends_on PR A iff B, merged to main without A, would not build, pass its own
  Tests, or read true. Decide by content, never by `files`:
  * EDGE — B calls, imports, implements or configures a type/function/schema/config key A introduces or
    changes; B's Tests exercise behavior A adds; B's doc describes a feature, flag or path A adds.
  * NO EDGE — both only add independent content to one file: each its own section or entry in a doc or
    changelog (`docs/release.md`), its own config key, its own dependency in a manifest or lockfile. Or
    both edit one source file for unrelated reasons: run-plan limits them anyway. The conflict that
    may follow is text, and the sync merge reconciles it.
- PR SIZE = DELIVERABLE COUNT, never file count or diff size. A deliverable is a contract revertible on
  its own: a type/interface/schema, a config axis, a metric family + its dashboard panels, a mapping-table
  entry set, a default-value change. "Introduce X" + "retire what X replaces" is ONE deliverable and stays
  together; "introduce X" + "introduce Y" is TWO and splits, even when both land in the same file. A wide
  single-deliverable PR — a rename, a type migration whose call sites break with it — is correctly sized
  however many files it touches: splitting it leaves a middle state that does not compile. An end-to-end
  increment that reverts as ONE unit is likewise ONE deliverable however many layers it spans, so
  "vertical" and "one deliverable" never pull against each other. Three shapes
  stay whole even at one deliverable and cost extra cycles instead — a foundation schema, a mapping-table
  authoring pass, a default-value flip; for those, pin every field/row explicitly in Items.
- Adding/removing/reordering a PR updates BOTH the manifest entry AND its prose section.
- `## Open decisions (human)` is the LAST `##` section. Every entry is a column-0 `-` bullet carrying
  `[key: <key>]` — a short kebab-case slug naming the question, the same shape whether the entry is
  human-authored or escalated. On an `escalated: <reason>` entry, `[sig: ...]` carries the orchestrator's
  key VERBATIM — the matcher the orchestrator's escalation-drop compares, never the name a human reads.
  `escalated: <reason>` and `[sig: ...]` each OPEN their own continuation line (indentation required, an
  optional `-` bullet marker, then the tag) — an entry that only QUOTES one of those words inside its prose
  is not an escalation. A missing `[sig: ...]` on an escalated entry is REPORTED, never blocking. How
  `[key: <key>]` is spelled is never a format defect — only a missing one is; rewriting the `[sig: ...]`
  VALUE, unlike the name beside it, breaks the match the orchestrator makes on it. That VALUE is a SCHEMA
  FIELD and a KEY separated by a single space (`k1 PR-3|retry-budget-cap`) — copy the whole rendered
  value, never just the part after the space. A value whose schema field is not the current one,
  or that carries no space at all (every signature written before this schema existed), is REPORTED
  exactly like a missing `[sig: ...]` — it is not a format defect either, and it is never something to
  hand-repair: it clears itself the next time the finding re-escalates.
  Continuation lines are indented two spaces and belong to the entry above; a
  column-0 line that is NOT a bullet ENDS the entry. A markdown table row is NOT an entry and goes
  uncounted — indent a table two spaces to make it one entry's continuation. Resolve an entry by adding
  `decided: <choice>` to it IN PLACE; never move it to a "resolved" list. The presence of `decided:` IS the
  decision, even when the choice equals the printed default.
  Once decided, the whole entry is the operator's: a revision adds only its own `note:` and `moot:`
  continuation lines to it, and a finding that would change the decision opens a new entry carrying
  `revisits: [key: <decided key>]` instead.
- SINGLE AUTHORITY — every fact the plan states has exactly ONE location that defines it; everywhere
  else refers to that location. Test: if this fact changes, how many places must I edit? >1 is a defect.
  * A count or scope claim in prose is a COPY of the table it summarises ("these three below", "the table below is exhaustive",
    "only these", "without omission"). It survives the row added later. Say "the table below is exhaustive" instead, or mark the
    figure non-normative.
  * A completeness table ENUMERATES; it never groups (e.g. `actor_*`, `context.*`, wildcard notation). Group notation cannot
    be diffed against the set it claims to cover, so anything inside it is invisible to the check the table
    exists to perform. Where the plan claims exhaustiveness, pin it as a post-condition so it is executed.
  * Verify by CONCEPT, not by the sentence you just edited — re-grepping the phrasing you just rewrote
    always returns zero, because that is the phrasing you removed.
  * A reference must point at a definition that still exists. A pointer to a renamed or deleted section
    is the same defect seen from the other end.
  * The examples above are SHAPES, not strings. A plan is often written in a language other than English,
    so they will not match it literally — match the construction: a determiner or quantifier standing in
    for an enumeration defined elsewhere, a group token standing in for its members.
  * Consolidation is the fix, not synchronisation: when two locations define one fact, delete one.
- DRIFT DISCIPLINE — a plan is a requirements document, not a pre-computed implementation ledger. Several
  plans are in flight at once, so anything pinned about today's tree is falsified by an unrelated merge and
  turns into a fix cycle that has nothing to do with the requirements. Test: does this sentence become
  false when somebody else merges? If yes, it must not be pinned.
  * Acceptance as POST-CONDITIONS, never baselines — `After this PR <command> → 0 matches` survives any
    merge; `Before exclusion 249 lines → After exclusion 247 lines` does not.
  * Cite `path` + SYMBOL, not `path:line` — a line number moves when anything above it changes.
  * Never hand-copy what the manifest determines — pair-wise `files` intersections, shared-file degrees,
    cliques, wave tables, critical-path depth. State the DAG in `files`/`depends_on` and argue scheduling
    in words, not in a matrix that must be re-synced on every `files` edit.
  * Mark sizing figures NON-NORMATIVE where a magnitude is genuinely needed to judge review size:
    `~150 files (for scale sense; remeasure at startup; variance is not a defect)`.
  * When a finding is only that a number no longer reproduces, fix it by REPLACING THE NUMBER WITH A
    POST-CONDITION — re-pinning a fresh value restarts the same cycle on the next merge.
  * What still BLOCKS despite the above: `files` omitting a file the PR must edit; a cited path or symbol
    that does not exist; a runtime-semantics claim the named code contradicts; uncovered scope; an
    unresolved decision; a premise a PR states that a PR merging before it falsifies (CROSS-PR PREMISES).
    Those are contract statements, not snapshots.
- ITEMS ARE THE MERGE CONTRACT — during `run-plan`, a unit whose own branch changes the TEXT of one of its
  Items is held for a human before it merges; edits to Design, Tests or Rollback, and a newly added Item, are
  only reported. A review finding fixed during implementation routinely changes HOW a PR works, so any HOW
  written into an Item turns an ordinary fix into a held merge. Test: could a correct fix for a reviewer's
  finding force this sentence to change while the requirement stays the same? If yes, it moves to
  **Design / cross-PR notes**.
  * Items keep WHAT must hold when the PR merges: the behavior and its boundary (which input, which
    outcome), the names other PRs and `acceptance` rely on, the contract the PR leaves behind.
  * Design keeps HOW: how many call sites or branches a change threads through, the shape of an internal
    key or record, which helper, regex, flag or parameter path implements it, the order of internal checks.
  * An Item that states only its requirement and points to Design for the mechanism satisfies both; Design
    never restates the requirement (SINGLE AUTHORITY).
  * An Item that pins HOW is NON_BLOCKING: name the sentence and the Design note it moves to. It never
    blocks, and the detail moves rather than being deleted.
- CROSS-PR PREMISES — a PR is written against the tree the PRs merging before it leave behind, not against
  today's tree. Those PRs are its depends_on ancestors and every PR with no ordering against it (it may run
  in parallel and merge first). Unlike the unrelated merges DRIFT DISCIPLINE absorbs, they belong to this
  plan, so a conflict with them is knowable while authoring.
  * A PR that deletes code names, in its Items and `files`, what the deletion leaves unused and removes with
    it — a dependency edge, an import, a re-export, a helper. The dev removes that footprint anyway; left
    unnamed, it breaks a later PR still relying on it, and no reviewer sees the two side by side.
  * A premise a PR states about shipped code (an "already shipped → reuse" caveat) must still hold after the
    PRs merging before it. One of them removing, renaming, or changing it is BLOCKING. Resolve it by having
    the later PR re-establish it (Items + `files`), keeping it in the earlier PR, or reordering — never by
    leaving the premise as written.
  * A PR that moves or removes a doc's section accounts for every line outside its `files` that points at
    it (`§N`, `#anchor`, `「heading」`, or the path alone). Each is fixed here (its file in this PR's
    `files`) or by a later PR that depends_on this one, directly or through another, and declares that
    file. Defer only when fixing here would share a source file with a PR that otherwise runs in parallel;
    otherwise fix it here, which leaves main with no dangling window. A deferring PR's Design names the PR
    that takes each line. A line whose file a PR moves before then is declared under its old path too. A
    line assigned to neither is BLOCKING.
  * A line that cites a removed heading as a record — a defect's evidence, a move's history — is not
    repointed: repointing falsifies the record. The removing PR declares it in `kept_references`, its file
    mapped to each removed target as the doc-move finding prints it after `gone:`, and its Design says why
    each line is a record. A line telling a reader where the content is now is never kept; it is fixed as
    above, even in a file that also holds a kept line. Records: a stale link quoted as a defect's evidence,
    a provenance note marking the place as former ("formerly `docs/x.md` §7"), an entry in a ledger the
    repository never edits retroactively. Not records: where a tracked defect lives now (a backlog entry's
    location), a runbook, config or source comment telling a reader where to look. The refine-plan advisory
    lists, per section of a doc a PR moves, the lines outside its `files` that name it, to account for one
    by one.
```
<!-- END ROLE-INVARIANTS -->

Why `files` is a superset rather than an exact list: the dev agent is NOT hard-limited to it (it may touch
more), so a superset is what keeps the parallelism DAG safe. `run-plan` has a merge-time backstop — its
§5.6.1.1 up-to-date gate — but that fires late; declaring well avoids it. When unsure, over-list.


## Drift discipline — write a plan that survives other plans merging

The rule is stated once, in the ROLE-INVARIANTS block above (`DRIFT DISCIPLINE`), together with its
substitutions and the list of what still blocks. This section does not restate them. What follows is the
evidence for why it is an invariant rather than a style preference, and the illustrations a reviewer needs
to recognise a violation.

**Why this is an invariant and not a style note.** Several plans are in flight at once, and each one's PRs
merge while the others are still being authored. Every statement a plan makes about *today's* tree is
therefore falsifiable by an unrelated merge — and a reviewer is right to check it, so a plan full of such
statements forces a fix cycle on every merge, and only one plan can exist at a time. Parallel planning dies
not because reviewers are strict but because the document made hundreds of claims with a shelf life.

| ✗ Drifts | ✓ Stable |
| --- | --- |
| `Before exclusion 249 lines → After exclusion 247 lines` | `After this PR <command> → 0 matches` |
| `src/plan/config_loader.ext:256` | `config_loader`'s `MIN_SUPPORTED_SCHEMA` |
| a hand-copied 36-pair `files` intersection matrix | the `files`/`depends_on` in the manifest |

Concrete implementation decisions belong to the dev stage that executes the plan, which is why the
substitutions above lose nothing: a post-condition states the requirement the baseline was standing in for,
and a symbol names the thing a line number was pointing at. `files` is the one snapshot that stays
blocking, because it is the only declaration keeping two concurrent PRs off one file.

## Single authority — one definition, one place

The rule is stated once, in the ROLE-INVARIANTS block above (`SINGLE AUTHORITY`). This section does not
restate it — restating it here is the very defect it names. What follows is the evidence for why it is an
invariant rather than a style preference, and the illustrations a reviewer needs to recognise a violation.

**Why this is an invariant and not a style note.** A fact written twice is corrected once. The second copy
does not announce itself — it stays true-looking until somebody reads it against the first, by which point
both have been edited and neither is obviously the original. This is structural: it scales with the number
of copies, not with the author's care.

**Measured on plan 48**, which took 20 dev↔review cycles. Two tables enumerated the same set; corrections
landed in one and not the other for four consecutive cycles, and **those four cycles produced no
requirements defect at all** — only statements disagreeing with the table they summarised. Deleting one
table closed the class in one pass, and immediately exposed a misclassification the duplication had hidden.
The same plan supplies the other two figures: four **required** fields sat inside wildcard rows for four
cycles while the census read as exhaustive (extracting the set mechanically found 36 where the grouped
prose implied about twenty), and three separate "0 remaining" reports were false because each re-grepped
the phrasing it had just rewritten.

| ✗ Second copy | ✓ Single authority |
| --- | --- |
| "these three below are not omissions, they are the contract" above a table | "the table below is exhaustive" |
| "finding leaf count is nine" in prose | "finding leaf count is determined by the table below" |
| a completeness row reading `actor_*` · `context.*` | every member named, one row each |

The rows above are illustrations, and the block's `SHAPES, not strings` clause governs how to read them.
Concretely: plans in this repository's own projects are written in Korean, so no example here will match
one literally.

## Authoring a detail plan from a source (architecture/design doc) — get it right in one pass

This is where plans silently go wrong: a single skim-and-decompose drops whole features even when they
are spelled out in the source. Do it **exhaustively**, in this order:

1. **Read the source FULLY** + the project conventions (`AGENTS.md` / `agent/agent-guide.md`, and the
   `docs/` contracts the plan must respect). Do not work from a skim.
2. **Inventory (the completeness baseline).** Extract an EXHAUSTIVE list of every shippable unit the
   source mentions: features/subsystems, contracts (traits/schemas/endpoints), **metrics**,
   **acceptance tests** (positive + negative), **risks**, **rollback paths**, **runbooks**. Write this
   list down — it is what you check coverage against in step 5. (Resilience features, test corpora, and
   rollout runbooks are the ones most often dropped — list them explicitly.)
3. **Decompose into PRs:**
   - **Atomic & green** — each PR is independently reviewable, mergeable, and leaves CI green.
   - **One deliverable per PR** — the PLAN-FORMAT block above defines the count, its two boundary cases,
     and the three shapes that stay whole; this step only applies it while decomposing.
   - **Foundations first** — shared traits/schemas/contracts as early PRs that later PRs `depends_on`. A shared helper
     source file is one of these — the PLAN-FORMAT block's SHARED HELPER rule.
   - **Vertical when possible** — prefer an end-to-end increment over pure horizontal layers.
   - **Explicit, acyclic DAG** — capture real deps; independent PRs run in **parallel** under `run-plan`, so maximize disjoint ones.
   - **Conservative `files`** — repo-relative; list a **superset** of what the PR will likely touch (the dev may edit more than the obvious files, and `files` is the parallelism DAG's basis). Prefer disjoint file sets across PRs, list files rather than directories, and list each one once per unit. A shared file needs no `depends_on`: `run-plan` serializes a shared source file itself, and a shared doc or config is reconciled when the later PR merges `main`.
   - Fold the relevant **acceptance tests (positive + negative)** and a **rollback** note into EACH PR.
   - **A large move goes first, on its own.** A mechanical move or rename that a behaviour change builds on
     changes no contract, so it is not a deliverable of its own, and a small one stays in the PR it serves:
     each unit carries a fixed cost of about 45-50 minutes (plan 66), more than splitting a small move saves.
     When the move makes up most of the PR's diff, give it a preceding PR that builds on its own. Otherwise every review
     cycle of the behaviour change re-reads the move, and the PR holds every moved file against other PRs
     until it merges. No file count decides this; judge how much of the diff the move is.
   - **A decision along several axes gets a table.** When a PR's behaviour depends on more than one axis
     at once — a verdict kind and a route, an error kind and the layer that reports it — write the outcome
     for every combination as one table row in Items. Fix cycles then check a change against the rows
     instead of re-deriving the rule from prose. Keep it to multi-axis decisions: a longer plan costs
     `refine-plan` more review cycles.
   - **List the documents that state what a PR changes.** When a PR changes behaviour a document
     describes, find every document that states the changed fact — by concept, not by one phrasing — and
     list each in `files`. The Item states the fact those documents must reflect, not their paths: `files`
     is the one list of paths, and a path written into an Item is a second copy that reviewers flag and
     that holds the merge when the unit adds a document. A stale document is the most common late finding
     in some projects (a third of the `final_audit` MUST_FIX findings in one target repository), and a
     document entry adds no serialization.
   - **Declare a rule several PRs follow as a shared section.** A rule that applies to a run of PRs (how
     every doc split leaves an index, how every module split names its files) goes in one section headed
     `## <title> [shared: <key>]`, and each PR it rules lists the key in `shared:`. Only the units that list
     it receive it; a PR section that merely names the section in prose leaves the dev to find it.
   - **Avoid an acceptance item that depends on the PR body.** The dev↔review convergence loop
     (`refine-plan`) runs entirely in a worktree, before any PR exists — `final_phase.create_pr()` is the
     only code path that opens one, and it runs after that loop converges. A criterion phrased as "기록
     여부를 PR 본문에서 확인" cannot be judged at review time: there is no PR body to read yet.
     reasona's `finding_adapter.demote_pr_meta_findings()` (§3.167 of reasona's `docs/ARCHITECTURE.md`)
     already keeps a reviewer's MUST_FIX about this from blocking the unit, but the criterion still costs
     a review cycle's attention every time — a real cost even once it stops blocking. Write the
     requirement as a **local, checkable fact** instead — a file, a test, a `git log`/diff line the
     review already has — and reserve anything that only exists once the PR is opened for the
     ship-stage description template, not a `review.md` acceptance item.
4. **Reconcile with already-shipped code.** For schema/contracts that already exist in the repo,
   **EXTEND / CONSUME — do NOT re-introduce them**, and place new types in the **correct modules or packages
   per the project's layering** (read the code; don't guess from the architecture doc, which may
   describe the target shape, not the current one). State these "already shipped → reuse" caveats in
   the relevant PR's Design notes, written against the tree the PRs merging before it leave behind, not
   today's — the PLAN-FORMAT block's CROSS-PR PREMISES defines that check and the deletion footprint it
   depends on.
5. **Coverage check (the critical guard).** Confirm **every inventory item from step 2 maps to ≥1 PR.**
   List anything uncovered — an uncovered resilience feature, test corpus, metric, or runbook is a
   silent scope loss. **Loop back to step 3 until nothing is uncovered.**
6. **Verify parseability.** Run `reasona compile-plan <file>` → `plan valid: <n> unit(s)`, where `<n>`
   equals the number of PRs you authored. Each `ADVISORY:` line after it is a shape `refine-plan`'s reviewers
   will judge (a shared-file pair, a source file's serial span, an edge over a shared doc); settle it now. Then run the **Invariants**
   checklist above. `compile-plan`
   checks structure only — parsing, profile resolution, acceptance-file generation — never the Open
   Decisions Gate above, and neither does `refine-plan`'s own convergence loop. An undecided entry compiles
   clean and converges clean; only `run-plan` refuses to dispatch a single unit while one remains, by
   design — the gate belongs at the point real compute is about to be spent, not earlier.

> To reformat an EXISTING free-form PRD (already decomposed into PRs) into this format, use the
> **`reasona make-prd`** — it preserves the existing PRs and only restructures them. Authoring from an
> architecture doc, by contrast, is the work above and belongs here.
