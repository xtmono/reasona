---
plan: plan-self-correction
index_family: arabic
pr_units:
  - index: 1
    title: "Bound a plan-contract hold's body to one comment"
    type: fix
    depends_on: []
    files:
      - reasona/plan_contract.py
      - reasona/final_phase.py
      - reasona/ledger.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_plan_contract.py
      - tests/test_final_phase.py
      - tests/test_ledger.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/test_plan_contract.py tests/test_final_phase.py tests/test_ledger.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
  - index: 2
    title: "Show the changed text in a plan-contract hold"
    type: feat
    depends_on: [1]
    files:
      - reasona/plan_contract.py
      - reasona/final_phase.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_plan_contract.py
      - tests/test_final_phase.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/test_plan_contract.py tests/test_final_phase.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "grep -n 'def change_excerpt' reasona/plan_contract.py"
        expect: exit0
  - index: 3
    title: "Name the commit behind each plan change"
    type: feat
    depends_on: [2]
    files:
      - reasona/plan_contract.py
      - reasona/final_phase.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_plan_contract.py
      - tests/test_final_phase.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/test_plan_contract.py tests/test_final_phase.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "grep -n 'def attribute_changes' reasona/plan_contract.py"
        expect: exit0
  - index: 4
    title: "Label plan changes made by a final-audit fix"
    type: feat
    depends_on: [3]
    files:
      - reasona/plan_contract.py
      - reasona/final_phase.py
      - reasona/ledger.py
      - README.md
      - docs/ARCHITECTURE.md
      - tests/test_plan_contract.py
      - tests/test_final_phase.py
      - tests/test_ledger.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q tests/test_plan_contract.py tests/test_final_phase.py tests/test_ledger.py"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
---

# Plan self-correction

Plan 7 (`07-contract-gate`) holds a unit's merge when the unit's own branch changed text in the plan
document that a human decided. One of the changes it holds is an edit to the text of the unit's own
Items. That is deliberate: an Item is the requirement the unit's diff is judged against, and a unit that
rewrites its own requirement to fit what it built is the case the gate exists for.

Plan 8's first unit hit that hold for an edit its own final audit had asked for. The audit found the
Item's prose disagreeing with the shipped code, a fix corrected the prose, the next audit cycle passed,
and the merge was held until the operator re-ran with `--accept-plan-change 1`. The hold was correct
under plan 7's rules. What made it expensive was that the hold said only `PR 1 Items: entry changed`: the
operator had to find the commit and the text by hand before deciding anything, and the accept path then
re-ran review and scan in full.

This plan works on the first cost only: what a hold shows. PR 1 keeps every body that lists a hold's
entries within one PR comment, so the text the next PRs add cannot push a hold's comment past GitHub's
limit. PR 2 puts the changed text in the hold itself. PR 3 names the commit that made each change. PR 4
records each final-audit fix and, when a change's commit came from one, names the fix and the findings it
was dispatched for. The second cost, the accept path's full re-review, stays outside this plan, as
`[key: self-correction-tier]` decided (*Outside this plan*, *The cost of the accept path*).

None of the PRs changes whether a unit is held, only what a hold says: every tier, every identity and
every hold record's comparison stays as plan 7 left them, and an Items edit still holds the merge. Each
PR's Design refers to this paragraph rather than restating it.

## Background

### What was observed

Plan `08-decision-names`, PR 1 (GitHub PR #52), run on 2026-09-18 with `reasona 0.1.68` (`9706f5c`).

| Step | Head | Result |
|---|---|---|
| final audit, round 1 cycle 1 | `aada62d` | 5 MUST_FIX, one located at `docs/plans/08-decision-names.md` |
| dev fix after cycle 1 | `41c0f33` | 5 files, 7 lines; 2 of them in the plan document |
| final audit, round 1 cycle 2 | `41c0f33` | `VERDICT: PASS` |
| merge check | `41c0f33` | held: `PR 1 rewrote the plan contract (1 blocking)`, one line, `PR 1 Items: entry changed` |
| re-run with `--accept-plan-change 1` | `41c0f33` | review cycle 1 and scan cycle 1 dispatched again, then squash-merged as `5cc79b4` |

The audit's finding on the plan read, in part: `contract: The implementation must satisfy the plan's
stated grammar ...` · `fix: Resolve the plan text to require indentation, consistent with the implemented
parser`. The commit changed one Item from `optional indent, an optional - bullet marker, then the tag` to
`indentation required, an optional - bullet marker, then the tag`.

The same Item went on to say the shape is the one `open_decisions._DECIDED_LINE` already uses, and that
pattern is `^\s+(?:-\s+)?decided:` — indentation is required. The Item stated two things that disagreed,
and the fix resolved them toward the symbol it names. As a correction it was right, and the operator
accepted it.

### Why the rules cannot tell it apart

`plan_contract.diff_contract()` puts every Items entry whose text changed in `blocking`
(`_item_changes()`, category `unit-item-changed`). Plan 7 measured the shapes that rule exists for, and
one of them was a unit replacing its own Item "add a new function" with "reuse the existing one". The
observed edit has the same shape: a unit's own Item text, changed to agree with what the unit built.
Nothing in the text says which one is a correction and which one moves the requirement.

Issue #54 frames the distinction as a change the unit's audited fix made versus one from outside. The
check has no outside source. It compares the plan at `git merge-base HEAD <base>` against the unit's own
`HEAD` (`final_phase.run_final_stage()`'s `_plan_contract_diff()`), and plan edits that other units already
merged sit below the merge base (plan 7, PR 3's Design note). Every entry in the delta is therefore the
unit's own. Every one of them has also passed the agents that ran after it, because review, scan and,
when it runs, the final audit all read the unit's worktree, plan document included. The final audit is
conditional: `final_phase.should_run_final_audit()` runs it after any spent fix cycle, whatever stage spent
it. Having been audited is not what separates this edit from the ones plan 7 holds.

What is different about this edit is where it came from. It was made by a final-audit fix, for a finding
the audit raised against the plan document itself, and the next audit passed at that exact head. Those
three facts are recorded or recordable by the orchestrator, not stated by an agent.

- The fix's head range: the final-audit fix loop in `final_phase.py` reads `_head_sha()` into
  `pre_fix_head` before the dispatch and into `post_fix_head` after it, and keeps neither.
- The finding: the loop holds `result.review_result.must_fix`, each `Finding` carrying its `path` and
  `line`.
- The audit that passed: `_save_final_audit_clean_sha()` writes the head a final audit round passed at
  into the unit ledger's `progress`, and `_load_final_audit_clean_sha()` reads it back on a resumed run.

`cycles.jsonl` has a row for the fix dispatch with `head_sha` `41c0f33`. That file is instrumentation:
`cycles_log.record_dispatch()` swallows every error by design ("a missing measurement is a cost"), so it
can label a change but cannot be a gate's input. A commit message is written by the agent and is neither.

### What the hold showed

`plan_contract.render_reason()` renders each entry as its `description` alone. The blocked reason, the PR
comment, the run summary line and the still-held reason all go through it, or through the hold record's
`entries`, which carry the same description. For an Items entry that is `PR <N> Items: entry changed`,
with no Item named and no text. `ContractChange` keeps only the two digests of the changed value, so the
text is not available to render.

## PR 1: Bound a plan-contract hold's body to one comment

**Items**:

- [ ] Bound every composed body that carries plan-contract entries — each PR comment `run_final_stage()`
      posts (the hold, the stale-acceptance and the acceptance comment), marker included, and each reason
      it returns — as a whole, at one named limit set below GitHub's comment size limit. The bound is on
      the composed body, never on one rendering inside it: the stale-acceptance body joins the fresh
      delta's rendering, the withdrawn recorded entries' rendering and its explanatory text, so two
      renderings each under the limit must still compose under it. A body's fixed parts (the marker, the
      header line, the explanatory text, the ways-out text) are always kept; its entry lists (fresh
      blocking, fresh reported, withdrawn or recorded entries) share what remains.
- [ ] The two listings `run_final_stage()` renders from the ledger rather than from a fresh diff — the
      still-held reason's `recorded:` list and the stale-acceptance reason's
      `withdrawn since the acceptance:` list — are under the same bound as the fresh delta's rendering.
- [ ] When the entries do not fit, the entries past the limit are replaced by one line giving how many
      blocking, reported and withdrawn entries were not listed, and naming where the full lists are kept:
      the unit ledger file's `contract_listing` record, by the file's path. Every body that carries
      entries — a hold, a stale acceptance, an acceptance, a reported-only comment or run summary line,
      the `PR_OPEN` reason under `no_merge`, a still-held reason — writes that record, whole, with every
      list the body composes. The record is information only: it is not `contract_hold`, nothing that
      decides whether a unit is held, accepted or rejected reads it, and writing it never makes a unit
      held. A reported-only delta therefore stays reported-only, and `--accept-plan-change` and
      `--reject-plan-change` still refuse a unit that has no `contract_hold`.
- [ ] Update `render_reason()`'s docstring, README's *Holding a merge that rewrote the plan* paragraph on
      the PR comment (the bound, the count line and where the full lists are kept), and add a
      `docs/ARCHITECTURE.md` section.

**Design / cross-PR notes**: What this PR does not change is stated once, in the plan's introduction.

One `plan_contract` function composes every such body from its fixed parts and its entry lists, and one
`plan_contract` function renders recorded entries for both ledger listings. `render_reason()` and the
recorded-entries renderer are the composer's parts and are not bounded on their own. The fixed parts are
measured first; the entry lists share what remains.

The listing record is its own top-level key of the unit's ledger file, beside `contract_hold`, written
and read by a `ledger` pair shaped like `save_contract_hold()`/`read_contract_hold()` that stores the dict
whole without interpreting it. `plan_contract` builds the dict: the head it was composed at, which body it
belongs to, and the fresh blocking, fresh reported and withdrawn or recorded entries, each through
`change_entry()`. A separate key rather than more fields on `contract_hold`, because a reported-only
delta and an acceptance have no hold record to carry it, and creating one would hold the unit: the
still-held branch of `run_final_stage()` and `orchestrate._resolve_plan_change_flags()` treat the mere
presence of `contract_hold` as a hold. Neither reads the new key, and neither does
`accepted_delta_matches()`, so `reasona/orchestrate.py` needs no change. A later body replaces the
record. The merge's `clear_contract_hold()` and `--reject-plan-change`'s restore leave it alone, so the
lists an acceptance comment or a reported-only comment left out stay recoverable after the merge;
`--restart`'s `ledger.clear()` removes it with the file.

The file lives under `ledger.unit_dir()` (`.reasona/log/dev/<plan>/<stage>/` in the log workdir). The
count line names that path relative to the log workdir. A PR comment is read on GitHub while the ledger
lives where reasona ran, but the ledger is the only durable store the orchestrator owns, and the path is
what an operator on that machine opens.

The bound applies to the whole composed body because `diff_contract()` returns one entry per changed
location and a delta has no upper size, and because the stale-acceptance path in `run_final_stage()`
joins two entry lists and fixed text into one comment. A bound per rendering would let that comment
exceed GitHub's limit and lose the hold's comment. The listing record is the complete list; the body is
what fits in one comment. The bound lands before PR 2 adds excerpts, so no merged state renders excerpts
without it.

**Tests (positive + negative)**: the composing function called directly, the ledger pair on a temporary
log workdir, and the final stage with `gh` and git stubbed as plan 7's tests already do.

Positive: a many-entry delta whose description lines exceed the limit renders within the limit, ends with
the count of unlisted blocking and reported entries and the ledger path, and the listing record carries
every entry; a worst-case stale-acceptance comment, whose fresh delta and withdrawn list would each
render near the limit on its own, posts a body within the limit with its marker, its explanatory text and
the ways-out text intact, and a count line naming the unlisted withdrawn entries; reading the listing
record back after that returns every fresh and every withdrawn entry, the unlisted ones included; a large
accepted delta posts an acceptance comment within the limit, and its listing record still carries every
entry after the merge cleared `contract_hold`; a still-held re-run renders its `recorded:` list within
the limit.

Negative: a small hold comment and a small stale-acceptance comment render every entry and no count line;
a body is never cut inside its fixed parts; an entry's identity is unchanged; an oversized reported-only
delta posts its bounded comment and writes a listing record carrying every reported entry but no
`contract_hold`, and when its merge then fails and the unit is re-run, the re-run is not held,
`--accept-plan-change` for it still refuses with no hold record, and the listing record still carries
every reported entry; `accepted_delta_matches()` returns the same answer with and without a listing
record present.

**Rollback**: Revert the commit. Hold bodies are composed unbounded again, as plan 7 left them. A
listing record left in a ledger file is not read.

## PR 2: Show the changed text in a plan-contract hold

**Items**:

- [ ] Keep, on every `ContractChange`, the two normalized values its digests are computed from — `None` for
      an absent side — outside `identity`. `identity` stays
      `(category, location, base_digest, head_digest)`, so what `--accept-plan-change` binds to does not
      change.
- [ ] Add `plan_contract.change_excerpt(change)`, returning the lines a human reads for one entry. Its kind
      is set per category, and for `unattributed` per location, by the table below, which is part of this
      Item. A prose excerpt shows the base and head text around their first and last differing words, with
      a few words of context on each side. A structured excerpt shows the two canonical values around
      their first and last differing characters. Each side of either kind is capped at a named character
      limit. Within the cap, shared context is given up before the differing span, and any cut shared
      text is marked, however long the shared prefix and suffix are. A differing span that alone exceeds
      the cap keeps its beginning and its end, and its middle is replaced by a marker giving how much was
      left out. An entry whose kind is none returns nothing: its description already names the failure,
      and the whole document does not fit in a comment.

      *Excerpt kind per category.* This table is exhaustive for the categories `diff_contract()`,
      `unreadable_change()` and `whole_document_change()` emit; a post-condition test pins that.

      | Category | Excerpt kind |
      |---|---|
      | `unit-item-changed` | prose (base side only when the Item was removed) |
      | `unit-item-added` | prose (head side only) |
      | `unit-body` | prose |
      | `open-decision` | prose |
      | `h1` | prose |
      | `other-heading` | prose |
      | `pr-heading` | prose |
      | `other-unit` | structured (the unit's canonical manifest-and-section value) |
      | `unit-files` | structured |
      | `unit-acceptance-added` | structured |
      | `unit-acceptance-changed` | structured |
      | `unit-manifest` | structured |
      | `frontmatter-key` | structured |
      | `unattributed`, at any location other than `document` (an unmodelled manifest key, an `order:` location, `frontmatter:text`) | structured |
      | `unattributed`, at location `document` (the last guard) | none |
      | `unparseable` | none |
      | `unreadable` | none |
      | `document` | none |
- [ ] Render the excerpt under each entry's line in `render_reason()`, in both tiers. The blocked reason,
      the hold comment, the acceptance comment, the `PR_OPEN` reason under `no_merge`, the stale-acceptance
      reason and the run summary line all carry it.
- [ ] An excerpt is rendered inertly: no text inside it changes how the rest of the body renders, so an
      unclosed code fence or HTML comment in the plan text never hides the entries or the ways-out text
      after it.
- [ ] Carry the excerpt in the hold record's entries (`change_entry()`), and render it in PR 1's
      recorded-entries listings, so the still-held `recorded:` list and the stale-acceptance
      `withdrawn since the acceptance:` list show it. `entry_identity()` reads only the identity fields, so
      a record written before this PR still compares, and its entries render without an excerpt.
- [ ] Under PR 1's bound, excerpts are dropped before any description line, from the last entry of the
      body backwards, so a withdrawn list gives up its excerpts before the fresh delta does. PR 1's count
      line applies only once every excerpt is gone.
- [ ] Update `render_reason()`'s and `change_entry()`'s docstrings, README's *Holding a merge that
      rewrote the plan* paragraph on the PR comment (it now names the changed text under each entry), and
      extend PR 1's `docs/ARCHITECTURE.md` section.

**Design / cross-PR notes**: What this PR does not change is stated once, in the plan's introduction.

The kind mapping lives in one table in `plan_contract`, the code mirror of the table in the
`change_excerpt` Item, keyed by category with the `unattributed` row split by location. The table is
indented under that Item so that the plan-contract gate reads every row as Item text: a unit that changed
a row changes its own requirement, and is held.

The values are kept on the change rather than re-read at render time because `diff_contract()` is a pure
function of two strings and already has them in hand. Rendering from a second read would need git access
in `plan_contract`, which its module docstring keeps out on purpose.

Excerpt rather than full text: an Item can run to several paragraphs, and the observed change was two
words. Showing the difference with its context is what lets an operator decide from the hold alone. A
structured value is windowed around its differing span for the same reason: a prefix cut of two long
values sharing their first few hundred characters would show two identical-looking excerpts. An
over-cap differing span keeps both ends because they are where the change starts and stops, which is
what an operator matches against the plan; the marker counts characters for a structured side and words
for a prose side, for example `[… 412 characters not shown …]`.

Inert rendering: each excerpt line is emitted as an indented block with backticks and `<!--` escaped, so
neither a fence nor an HTML comment opens inside it. The same escaping applies to any agent-written text
a later PR renders in an entry.

This PR depends on PR 1: the excerpts are the part of a body PR 1's composing function gives up first,
and both edit `render_reason()`, the recorded-entries renderer and the same test files.

**Tests (positive + negative)**: `diff_contract()` called directly, and the final stage with `gh` and git
stubbed as plan 7's tests already do.

Positive: an Items text change renders both sides of the changed words with context, and the observed
fixture (`optional indent` → `indentation required`) shows both phrases; a removed Item renders its base
side only; a changed acceptance criterion renders its two canonical values; a structured value whose only
difference lies beyond a long shared prefix and before a long shared suffix renders that difference on
both sides, with the cut shared text marked; a differing span longer than the cap on one side renders
that side within the cap, beginning with the span's first characters, ending with its last, and carrying
the marker with the count left out; the blocked reason, the hold comment, the acceptance comment
and the run summary line carry the same excerpt; a still-held re-run and a stale acceptance's withdrawn
list render the excerpt from the ledger record; an entry longer than the cap is cut on both sides and
says so; a small stale-acceptance comment renders every entry with its excerpt; an `unattributed` entry at
an `order:` location renders a structured excerpt.

Negative: an entry's identity is unchanged by the new values, so a hold recorded before and after this PR
for the same delta compares equal; a hold record written without excerpts still loads, compares and
renders its descriptions; the none-kind entries render no excerpt, `unattributed` at location `document`
included; an excerpt holding an unclosed code fence and an unclosed `<!--` still leaves the following
entries and the ways-out text visible as plain text; a comment whose excerpts exceed the limit drops
excerpts at the limit, every entry's description line is still present and no count line is added; a
differing span under the cap renders whole, with no elision marker; a
worst-case stale-acceptance comment drops every excerpt of the withdrawn list before any of the fresh
delta's; a whitespace-only reflow still produces no entry and no excerpt. Post-condition, read from
`plan_contract.py`'s source: every call to `_change()` passes its category as a string literal, and the
set of those string-literal category arguments equals the set of categories in the excerpt-kind table. A
category added later without a kind fails the suite, and so does a later call that passes its category
through a variable, since the test cannot see which category that is.

**Rollback**: Revert the commit. Holds render descriptions alone again, still under PR 1's bound. Hold
records written with excerpts still load, because the reader ignores the extra field.

## PR 3: Name the commit behind each plan change

**Items**:

- [ ] Add `plan_contract.attribute_changes(steps, changes)`, a pure function. `steps` is one entry per
      commit that changed the plan document, oldest first, each with its sha, its subject, its own plan
      text and its predecessor's plan text. For each change, it returns the commit whose own step produced
      the change's head value at the change's location, or unattributed when no step did. An Item whose
      position shifted within a step, and a step that does not parse, leave the changes they touch
      unattributed.
- [ ] In `_plan_contract_diff()`, when the delta is not empty, the steps are the commits on the unit's own
      line of history that changed the plan document between the merge base and the head it compared. A
      `sync_main()` merge commit is a step for the plan change it makes itself (a conflict resolution),
      never for the changes of main it brings in, and a unit commit made before a sync is attributed
      against the state it was committed on.
- [ ] Attribution never fails the gate and never changes a tier. Each of these skips attribution with a
      console line naming the cause, and every entry of the delta is rendered unattributed: more commits
      than a named limit; listing the commits failing; any step's plan text, or its predecessor's, not
      read as present (the document absent at an intermediate commit, as with a delete and re-add, or
      unreadable there). An exception raised inside the walk is caught at the same place with the same
      result.
- [ ] Render each attributed entry with its commit's short sha and subject, the subject rendered inertly
      as PR 2's excerpt is. Render an unattributed entry as unattributed, not silently without a line.
      Carry the rendered provenance in the hold record's entries beside PR 2's excerpt, outside the
      identity, so PR 1's recorded-entries listings show it.
- [ ] Update `_plan_contract_diff()`'s docstring, README's paragraph on the PR comment (each entry names
      its commit), and add a `docs/ARCHITECTURE.md` section.

**Design / cross-PR notes**: What this PR does not change is stated once, in the plan's introduction.

Every commit in the delta is named by sha and subject, whatever dispatch made it: cycle-0, review and scan
fixes, conflict resolution, the ship-gate fix, CI fixes, gh-review fixes, final-audit fixes. Those commits
are reachable from `git log` with the sha. Which of them came from a final-audit fix is PR 4's label, not
this PR's.

The commits are listed with `git rev-list --reverse --first-parent <merge-base>..<head> -- <plan path>`.
Each step's predecessor is that commit's own first parent (`<sha>^1`), not the previous listed step, and
both texts are read with `_read_plan_blob()`, the reader the two sides already use (its `PRESENT` state
is what "read as present" means). The own-first-parent choice matters after a sync: `git merge-base HEAD
<base>` then returns the newer main tip, while a unit commit made before the sync sits on the older
branch point. Diffing it against the merge-base text would also reverse everything main changed in the
plan between those two points, and Items main inserted into the same section would shift positions and
leave the unit's own entries unattributed. Diffing it against its own parent isolates its own edit. A
merge commit's first parent is the unit's previous state, so its diff also carries main's changes; those
sit below the merge base and match no entry of the delta.

`attribute_changes()` picks, for each change, the last step whose `diff_contract()` against its
predecessor carries an entry with the same category, location and head digest. Items are aligned by
position, so an Item whose position shifted gets no match, and a step that does not parse diffs as the
single `unparseable` entry.

Attribution runs only on a delta that is already non-empty. Units that leave the plan alone, which is most
of them, pay nothing. The walk is bounded, because a unit that touched the plan in many commits is exactly
the one a human should read in full.

Provenance is information, not a gate input on its own. Every failure of the walk degrades to
unattributed entries, and no tier reads provenance, so a failed walk changes what the hold shows and
nothing it decides.

Under PR 1's bound, the provenance line is kept with its entry's description line, not dropped with the
excerpt: it is short (a short sha and a subject capped at a named length), and it is what lets an
operator find the change in `git log`. It goes only when PR 1's count line replaces the entry itself.

It depends on PR 2 because both edit `render_reason()`, `change_entry()` and the same test files, and
because the provenance renders next to PR 2's excerpt.

**Tests (positive + negative)**: `attribute_changes()` on hand-built step lists, with no repository; the
final stage with git stubbed, as plan 7's tests do.

Positive: a change made in the second of three commits is attributed to that commit; a location changed
twice is attributed to the commit that produced its head value; a range holding a `sync_main()` merge
commit attributes a change made before the merge to its own commit, not to the merge, even when main
inserted an Item earlier in the same section; an attributed entry renders its commit's sha and subject in
the blocked reason and in a still-held re-run rendered from the ledger record; an over-limit body whose
entries carry provenance stays within the bound, dropping excerpts before any provenance line.

Negative: an Item whose position shifted within a step comes back unattributed, and is rendered that way;
a step that does not parse leaves the changes it would have produced unattributed; a delta past the
commit limit skips attribution with a console line; the commit listing failing, an intermediate commit at
which the document is absent, and one at which it is unreadable each skip attribution with a console
line, leave every tier as it was and let the final stage finish its hold decision; an empty delta lists
no commits at all; a subject holding a backtick fence renders inertly; no entry's identity changes; a
hold record written without provenance still loads and compares.

**Rollback**: Revert the commit. Holds show PR 2's excerpt without provenance. Provenance left in a hold
record is ignored, because the reader ignores the extra field.

## PR 4: Label plan changes made by a final-audit fix

**Items**:

- [ ] Record each final-audit fix in the unit ledger's `progress`, under one key: the round, the cycle,
      `pre_fix_head`, `post_fix_head`, the `path` and `line` of every MUST_FIX the fix was dispatched for,
      and which of them the fix declined. Record only when both heads were read (neither is `None`) and
      they differ. Recording leaves every other `progress` key intact, `final_audit_clean_sha` and the
      review, scan and budget checkpoints included.
- [ ] The commits inside a recorded fix are those that are an ancestor of or equal to its
      `post_fix_head`, and not an ancestor of or equal to its `pre_fix_head`. This range includes the
      CI-fix rounds the fix's own CI gate earned (`fix.ci_fix_rounds`): they repair the fix's own gate
      failure and are part of the same fix. This Item is the one place the range is defined.
- [ ] When an entry's attributed commit (PR 3) lies inside a recorded final-audit fix, render, beside the
      sha and subject: the round and cycle; that the commit was made during that fix, by its dispatch or
      one of its CI-fix rounds; and the plan-document MUST_FIX locations the fix was dispatched for, each
      one the fix declined marked as declined. The label never states that a commit answered a finding.
      Carry the label in the hold record's entries with the rest of the provenance, outside the identity.
- [ ] Update the final-audit fix loop's comment on the pre and post heads, README's paragraph on the PR
      comment (a final-audit fix is named), and extend PR 3's `docs/ARCHITECTURE.md` section with the fix
      record and its lifetime.

**Design / cross-PR notes**: What this PR does not change is stated once, in the plan's introduction.

The ledger record, not `cycles.jsonl` and not the commit message, is what places a commit inside a
final-audit fix. `cycles.jsonl` rows are written by `record_dispatch()`, which swallows every error. A
commit message is written by the agent. The ledger is the orchestrator's own durable state, already used
for exactly this kind of per-unit checkpoint.

The record is written in `run_final_audit()`'s fix loop with the load, set one key, save whole shape
`_save_final_audit_clean_sha()` already uses. Every MUST_FIX is recorded, not only those at the plan
document: `run_final_audit()` has no plan path, and the filter by plan path happens where it is known, in
`run_final_stage()`. The declined findings are the paths `_declined_lines()` already returns for the
same fix. `Finding.path` is agent-supplied, so both it and the plan path are normalized as repo-relative
POSIX paths (`posixpath.normpath`, a leading `./` removed) before they are compared.

Why the label says "made during" and "dispatched for": one fix dispatch receives the whole MUST_FIX list,
may fix several findings in one commit or decline some, and its CI-fix rounds commit inside the same head
range. `_run_dev_fix()` dispatches those rounds between the two head reads, and the head before the first
round stays local to it, so the record cannot tell a fix commit from a CI-repair commit, nor which finding
a commit addressed. The label states what the record does establish.

Under PR 1's bound the label is part of the provenance line PR 3 keeps with the description. Its location
list is capped at a named count, with the number of further locations given; PR 1's listing record
carries the uncapped label.

The record's lifetime is the unit's current final phase. `pr_cycle.run_pr_cycle()`'s `_checkpoint()`
saves `progress` whole through `ledger.save_progress()`, so a review or scan cycle run after the fix — the
review re-entered after a substantive sync conflict, or the full re-review an `--accept-plan-change` run
orders — replaces the record, as it already replaces `final_audit_clean_sha`. A `--restart` clears it along
with the rest of the unit ledger. Once the record is gone, the change is rendered with PR 3's sha and
subject alone. This fails in the quiet direction, and the run says why: the entry renders without the
label, not with a wrong one. Preserving the record across a review cycle is not
done here, because it would also keep `final_audit_clean_sha` alive across a review that may have changed
what the audit read.

Only final-audit fixes get a dispatch label. PR 3 already names the other dispatches' commits.

It depends on PR 3 because the label is placed on PR 3's attributed commit and renders in PR 3's
provenance line, in the same functions and test files.

**Tests (positive + negative)**: the final stage with git and the ledger stubbed, as plan 7's tests do.

Positive: the observed fixture, one commit inside a recorded final-audit fix, renders the commit, the
round and cycle, the made-during wording and the plan-document MUST_FIX location; a plan edit committed by
a CI-fix round of that fix renders the same label; a resumed run reads the fix record back from the
ledger and renders the same label; a MUST_FIX whose path is `./docs/plans/<plan>.md` matches the plan
path `docs/plans/<plan>.md`; a plan-document MUST_FIX the fix declined renders marked as declined; a fix
with more plan-document locations than the cap renders the capped list with the count of the rest, within
the bound, and PR 1's listing record carries every location.

Negative: a commit made outside any recorded fix renders its sha and subject alone; a fix whose head did
not move writes no record; a fix whose `pre_fix_head` or `post_fix_head` could not be read writes no
record; a fix whose MUST_FIX named no plan-document path renders no plan-document location; no label
says a commit answered a finding; the fix record does not overwrite `final_audit_clean_sha` or any other
`progress` key; a review checkpoint saved after the fix replaces the record, and the entry then renders
without the label; an unattributed entry gets no label; no entry's identity changes.

**Rollback**: Revert the commit. Holds show PR 3's sha and subject without the fix label. A fix record
left in a ledger is not read.

## Outside this plan

**Plan edits from the other stages.** A review or scan fix, a gh-review fix, the final phase's ship-gate
fix, the sync conflict-resolution fix and the CI fixes of the merge tail can edit the plan too. None of
them is evidenced here. A later audit is not what sets them apart: a final audit that runs after one of
them (`should_run_final_audit()` runs it after any spent fix cycle) records the head it passed at in
`final_audit_clean_sha`, exactly as it does after a final-audit fix. What they lack is the rest: only the
final-audit fix loop reads the head before and after its own dispatch and holds the findings that dispatch
was sent for, the range and association PR 4 records. They keep plan 7's tiers, and PR 3 names their
commits without a dispatch label. The CI-fix rounds a final-audit
fix's own gate earned are part of that fix, as PR 4's second Item defines, and are not among them.

**Any other row of plan 7's table.** `files:`, acceptance criteria, manifest fields, other units' entries,
Open decisions and the background keep their tiers, and so does the Items row: `[key: self-correction-tier]`
decided to keep it.

**An agent judging the edit.** Having an audit classify its own fix's plan edit as a correction was not
taken. It asks the agents whose edit is being checked to vouch for it, which is the trust plan 7's gate
exists to withhold.

**The cost of the accept path.** `--accept-plan-change` re-runs review and scan in full (plan 7, PR 4). The
observed hold paid that too. A narrower re-review was option (iii) of `[key: self-correction-tier]`, which
decided (i), so nothing in this plan changes plan 7's PR 4.

**`ship-plan`.** Its merge path does not run the plan-contract check at all (plan 7, PR 3), so nothing here
applies to it.

## Open decisions (human)

- [key: self-correction-tier] Does an Items text change made by the unit's own final-audit fix still hold
  the merge?
  - Context: the observed edit corrected an Item toward the symbol it names, and the operator accepted it.
    Plan 7 measured an edit of the same shape that moved a requirement ("add a new function" became "reuse
    the existing one"), and its table holds both. Every condition option (ii) would add is recorded by the
    orchestrator, but the audit that asks for the edit, the fix that makes it and the audit that passes it
    are all agents. Choosing (ii) means a unit can change the wording of its own requirement without a
    human reading it before the merge. The human reads it afterwards, in the PR comment and the run
    summary. No condition reads what the edit means: a requirement relaxed in plain words ("must" became
    "may") that meets every other condition is reported, and choosing (ii) accepts that.
  - Options: (i) keep the hold. This plan's PRs make it answerable from the hold alone · (ii) report instead
    of hold when a final-audit fix made the edit, the audit asked for it, a later audit passed that exact
    text, and it adds no name or path · (iii) keep the hold,
    but an `--accept-plan-change` whose whole delta meets those conditions skips the forced re-review of
    plan 7's PR 4 · (iv) stop the edit at its source: the final-phase fix prompt marks the plan document
    as not editable, a finding that asks for a plan edit is declined with a reason (the audit's follow-up
    already carries declined findings with their reasons, `final_phase._declined_lines()`), and the
    proposed wording is listed in the PR comment for the operator to apply on the trunk
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-19. The make-plan rule ITEMS ARE THE MERGE
    CONTRACT (`171aeca`) keeps the mechanism out of Items, which removes most of these holds at the source,
    and this plan's PRs make the rest answerable from the hold itself. What (ii) would add is a path for an
    agent to rewrite its own requirement with no human reading it before the merge; the three observed
    holds would each have failed its name-and-path test anyway.
