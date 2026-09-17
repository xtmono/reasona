---
plan: decision-names
index_family: arabic
pr_units:
  - index: 1
    title: "Give an escalated decision a readable name"
    type: feat
    depends_on: []
    files:
      - reasona/plan/finding_key.py
      - reasona/plan/check_plan.py
      - reasona/plan/report.py
      - reasona/plan/orchestrate.py
      - reasona/plan/roles.py
      - reasona/plan/reference/plan-format.md
      - reasona/plan/reference/prompts/rust-plan/dev_fix.md
      - reasona/plan/reference/prompts/rust-plan/review.md
      - docs/ARCHITECTURE.md
      - README.md
      - tests/plan/test_finding_key.py
      - tests/plan/test_check_plan.py
      - tests/plan/test_report.py
      - tests/plan/test_orchestrate.py
      - tests/plan/test_roles.py
      - tests/test_open_decisions.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/plan/test_finding_key.py tests/plan/test_check_plan.py tests/plan/test_report.py tests/plan/test_orchestrate.py tests/plan/test_roles.py tests/test_open_decisions.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -n 'sig:' reasona/plan/reference/prompts/rust-plan/dev_fix.md"
        expect: exit0
      - id: AC-1-4
        cmd: "grep -n 'sig:' reasona/plan/reference/plan-format.md"
        expect: exit0
      - id: AC-1-5
        cmd: "grep -n 'sig:' reasona/plan/reference/prompts/rust-plan/review.md"
        expect: exit0
      - id: AC-1-6
        cmd: "uv run python -c \"from reasona.plan.check_plan import _open_decisions; od = _open_decisions(['## Open decisions (human)', '- [key: k] an entry whose prose mentions the escalated: tag', '']); assert od['escalated_keys'] == [], od\""
        expect: exit0
      - id: AC-1-7
        cmd: "uv run python -c \"from reasona.plan.report import _open_decision_entries; e = _open_decision_entries('## Open decisions (human)\\n- [key: k] an entry whose prose mentions the escalated: tag\\n'); assert e and not e[0]['escalated'], e\""
        expect: exit0
  - index: 2
    title: "Anchor a repo-scope finding by symbol"
    type: feat
    depends_on: [1]
    files:
      - reasona/plan/finding_key.py
      - reasona/plan/check_plan.py
      - reasona/plan/orchestrate.py
      - reasona/plan/state.py
      - reasona/plan/roles.py
      - reasona/plan/reference/plan-format.md
      - reasona/plan/reference/prompts/rust-plan/dev_fix.md
      - reasona/plan/reference/prompts/rust-plan/review.md
      - reasona/plan/reference/prompts/rust-plan/final_review.md
      - reasona/plan/reference/prompts/rust-plan/confirm_regression.md
      - reasona/plan/reference/prompts/rust-plan/final_confirm_regression.md
      - docs/ARCHITECTURE.md
      - tests/plan/test_finding_key.py
      - tests/plan/test_check_plan.py
      - tests/plan/test_orchestrate.py
      - tests/plan/test_roles.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/plan/test_finding_key.py tests/plan/test_check_plan.py tests/plan/test_orchestrate.py tests/plan/test_roles.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "uv run python -c \"from reasona.plan.finding_key import make_key; k = make_key('/r/p.md', 'src/a.rs:142', 'a finding'); assert ':142' not in k['key'], k['key']\""
        expect: exit0
      - id: AC-2-4
        cmd: "grep -n 'file:symbol' reasona/plan/reference/prompts/rust-plan/review.md"
        expect: exit0
      - id: AC-2-5
        cmd: "grep -n 'file:symbol' reasona/plan/reference/prompts/rust-plan/final_review.md"
        expect: exit0
      - id: AC-2-6
        cmd: "grep -n 'file:symbol' reasona/plan/reference/prompts/rust-plan/confirm_regression.md"
        expect: exit0
      - id: AC-2-7
        cmd: "grep -rn 'plan-or-repo file:line' reasona/plan/reference/prompts/rust-plan/"
        expect: exit_nonzero
      - id: AC-2-8
        cmd: "uv run python -c \"from reasona.plan.roles import Finding; from reasona.plan.finding_key import KEY_SCHEMA; assert Finding(ref=None, desc='d', key='plan-level|x').line().endswith('[sig: ' + KEY_SCHEMA + ' plan-level|x]')\""
        expect: exit0
      - id: AC-2-9
        cmd: "uv run python -c \"from reasona.plan import finding_key as fk; assert fk.unstamp_key(fk.KEY_SCHEMA + ' plan-level|x') == 'plan-level|x' and fk.unstamp_key('plan-level|x') is None\""
        expect: exit0
      - id: AC-2-10
        cmd: "uv run python -c \"from reasona.plan import finding_key as fk; c = fk.KEY_SCHEMA + '|sig'; assert fk.unstamp_key(fk.KEY_SCHEMA + ' ' + c) == c and fk.unstamp_key(c) is None\""
        expect: exit0
      - id: AC-2-11
        cmd: "uv run python -c \"from reasona.plan.state import State; from reasona.plan.finding_key import KEY_SCHEMA; st = State(plan_file='p', repo_root='r', plan_name='n', max_cycles=1); assert st.key_schema != KEY_SCHEMA, st.key_schema\""
        expect: exit0
---

# Plan 8: decision names

`finding_key.make_key()` builds one string and two things use it. The orchestrator matches it to decide
whether a finding has recurred, and `dev_fix.md` tells `dev` to copy the same string into the plan's
`## Open decisions (human)` entry, "never re-derive one from prose". A matching signature therefore
becomes the name a human reads, gets cited from PR prose, and ships with the merged plan.

This plan separates the two roles (PR 1) and takes the line number out of the remaining key shape that
still carries one (PR 2). PR 1 changes no rule about what escalates; it does widen the DROP for a re-raised
decision, which its own Design note owns. PR 2 changes what escalates, as a consequence of making a
repo-scope key stable across an unrelated edit; its Design note owns both effects. Because PR 2 is the
change that makes every previously written key unproducible, retiring those keys belongs to it as well,
and its Items say what each of the three stores that hold one does with a value it can no longer produce.

Issue #37 recorded the defect with measurements. Two of the four items it lists — a particle left on an
identifier, and plan-section boilerplate dominating the token set — were fixed directly and are not in
this plan.

## Background

### What a key is used for

`make_key()` returns one of four shapes, and `recur()` matches each differently:

| scope | key | matched by |
|---|---|---|
| `repo` | `<path>:<line>`, or `<path>` | exact equality |
| `pr` | `PR-<n>\|<signature>` | same PR index, then token Jaccard ≥ 0.5 |
| `decision` | `decision\|<key>+<key>` | the decision entries named, by subset |
| `plan-level` | `plan-level\|<signature>` | token Jaccard ≥ 0.5 |

`signature(toks)` is the finding's description tokens, sorted and joined, capped at ten. The `repo` and
`decision` shapes identify a finding by something the reviewer cannot reword — a path, or the decisions
the finding is about — which is why both match on equality rather than on similarity.

Escalation drop is a separate, stricter path: `orchestrate.review_all()` drops a finding whose key
`covered_by_escalated()` finds among `_effective_escalated_keys()`, which is the run state's
`escalated_keys` UNION the `[key: ...]` tags on the plan's own `escalated:` entries
(`_plan_escalated_keys()`). The plan file is read fresh every cycle so that a lost state file cannot
resurrect an already-escalated finding. That durability is why the signature cannot live only in run
state.

### Measured (target-repo, plan 59, make-plan CONVERGED and shipped)

15 of the plan's 35 Open-decisions entries carry a signature as their name:

```
PR-14|bump를-b용-causal_part도-causal_part를-id를-items-layer-payload별-pr-regression
PR-10|absence-axis-config-decision으로-default-deliverable과-items에-keyed-open-pr
plan-level|items와-pr-tests가-계약-메시지-미결정-받은-범위-사람-사용자
```

The `PR-14` entry decides whether all three layers share one `schema_id`. Nothing in its key says so. Two
of the 15 are cited from PR section prose (`공유한다([key: PR-14|…])`), so a reader of the PR body meets
the signature with no way to tell what was decided.

Sorted tokens lose word order, so a key cannot be read back as the question, and the ten tokens the cap
keeps are whichever sort first rather than whichever carry the meaning.

### What a signature name also costs the machine

`open_decisions.decision_keys_cited()` finds the decision entries a finding is about by matching
`[key: ...]` citations in the finding's own text, and `make_key()` gives such a finding the `decision`
scope. Its pattern accepts a lowercase kebab-case slug only, so a signature key — uppercase `PR-`, a
`|`, Hangul — never matches. Decision-scope keying therefore reaches human-authored entries today and
none of the escalated ones, which are exactly the entries a reviewer re-raises.

### The line number in a repo-scope key

`make_key()` builds `<path>:<line>` from the reviewer's `<plan-or-repo file:line>` citation. The key is
stable within a run, and `review.md` already tells the reviewer that a shifted line number is not itself a
finding, because unrelated merges move line numbers while several plans are in flight. The key is written
into the plan's Open-decisions entry all the same, where it outlives the run. Three such keys had to be
renamed by hand before plan 59 shipped, because the target repository's plan rules forbid line-number
citations.

### Already fixed

Issue #37's other two items were repaired directly, before this plan, since each was local to `tokens()`:

- a Korean particle on an ASCII identifier is now stripped, so `items에`, `items의` and `items` share one
  token;
- `pr`, `items` and `tests` joined `_STOP`, since they name the plan format's own sections and separate
  no two plan findings.

Both change what `signature()` produces, so a key string from before that commit no longer equals the key
the same finding produces after it. Any plan document carrying keys written by an earlier release is in
the same position as one carrying keys written before this plan — `[key: legacy-signature-keys]` is the
one place that decides what happens to those entries.

## PR 1: Give an escalated decision a readable name

**Items**:

- [ ] Split the Open-decisions entry's two roles into two tags. `[key: <slug>]` stays the name and becomes
      a short kebab-case slug of the question, the same shape the human-authored entries in the same
      section already use (`schema-id-reset`, `layer-b-config-hash`). `[sig: <signature>]` carries the
      matcher verbatim. `[key: legacy-signature-keys]` decides which entries must carry `[sig: ...]`.
- [ ] `[sig: ...]` sits on an INDENTED continuation line of the entry, never on its first bullet line.
      `check_plan._open_decisions()` joins the whole entry before searching it, so the placement costs it
      nothing; `open_decisions.entry_summary()` and `report._open_decision_entries()` both build their
      operator-facing label from the entry's FIRST line with only `[key: ...]` stripped, so a signature
      written there would put the unreadable string straight back in front of the human on the Open
      Decisions Gate and in the converged-run report -- the defect this plan exists to remove.
- [ ] `reasona/plan/reference/plan-format.md`: rewrite the `## Open decisions (human)` bullet inside the
      `<!-- BEGIN ROLE-INVARIANTS -->` fence. `roles.plan_format_block()` extracts that fence and injects
      it into every dispatched role prompt, and it currently defines `[key: ...]` as the orchestrator's key
      "copied verbatim" -- the rule this PR replaces. The fence becomes the ONE definition of: `[key: ...]`
      is the kebab-case name; on an `escalated:` entry `[sig: ...]` carries the orchestrator's key verbatim
      on a continuation line; `escalated: <reason>` and `[sig: ...]` each OPEN their own continuation line,
      which is the grammar the two readers below enforce and the reason an entry that merely quotes the
      word in prose is not an escalation; a missing `[sig: ...]` is reported rather than blocking. It is also the
      reviewer's only channel for the rule, since `roles.review_prompt()` passes the reviewer no
      `check_plan` report.
- [ ] Keep the DEFINITION in the fence and the ACTION in `dev_fix.md`. The prompt says only what `dev`
      does; it never restates what the fence defines, which is the hand-copy
      `tests/plan/test_roles.py::test_no_role_prompt_restates_a_fenced_rule` exists to forbid.
- [ ] `review.md`'s Open-decisions check closes with "Never flag how a key is spelled: an escalated entry
      carries the orchestrator's own key verbatim, and rewriting it breaks the match the orchestrator
      makes on it". That sentence is false the moment this PR lands, and it is false INSIDE one prompt:
      the injected fence would say the name is a dev-written slug while the prompt body around it says
      the name is the orchestrator's key. Rewrite it onto the two tags -- the NAME may be re-spelled
      freely, the `[sig: ...]` VALUE may not, and rewriting that one is what breaks the match. This PR
      owns only that sentence in `review.md`; the file's ref-shape rules belong to PR 2.
- [ ] `tests/plan/test_roles.py::test_the_prompts_agree_on_what_an_escalated_entrys_key_looks_like` is a
      standing guard on the PRE-split contract: it asserts the fence does not spell the name
      `[key: <slug>]`, that the fence calls a key's spelling "never a format defect", and that `review.md`
      still carries the sentence above. The first and third are exactly what this PR must change, so
      retire all three assertions IN THIS CHANGE and replace them with the post-split agreement the guard
      is actually for -- the fence defines both tags, `dev_fix.md` carries only the action, and
      `review.md` names the signature as the unrewritable half. Leaving the guard standing against the old
      spelling is what pushes the dev into an allow-list instead of a clean edit.
- [ ] `roles.Finding.line()` renders the orchestrator's key as `[sig: ...]` rather than `[key: ...]`. That
      string is what `dev` must copy into the entry's `[sig: ...]`; showing it under the old tag invites
      exactly the mis-copy this PR exists to prevent, and a slug that lands in `[sig: ...]` matches nothing
      and fails silently.
- [ ] **Anchor the continuation-tag grammar in both consumers that read one.** `check_plan._ESCALATED`
      and `report._ESCALATED` both search the WHOLE joined entry for the text `escalated:`, so an entry
      whose prose merely QUOTES the tag is classified as escalated -- this plan's own
      `[key: legacy-signature-keys]` entry is, because it names the tag twice while deciding what happens
      to a legacy name. Left as it is, the missing-signature report below fires on entries that escalated
      nothing. A continuation tag counts only where it OPENS its own line inside the entry: indentation
      required, an optional `-` bullet marker, then the tag. That is the shape
      `open_decisions._DECIDED_LINE` already uses for `decided:` on the run-plan side, so it is reused
      rather than re-invented, and `report._ESCALATED` keeps its reason-capturing group with only the
      anchor added. The fence above is where the placement is DEFINED for the dev that writes the entry;
      these two readers are where it is enforced.
- [ ] The anchoring covers `escalated:` and `[sig: ...]`, the two tags the escalation contract reads.
      `decided:` keeps today's unanchored match in all three of its readers (`check_plan`, `report`,
      `open_decisions`). Anchoring it here would move run-plan's Open Decisions Gate
      (`open_decisions.undecided_entries()`) and `check_plan`'s `decided` count apart from each other
      unless all three changed together, which is a different deliverable from this one. A negative test
      pins `decided:` as unchanged, so the omission is deliberate and visible rather than assumed.
- [ ] `check_plan._open_decisions()` parses `[sig: ...]` beside `[key: ...]` and reports it, so an
      `escalated:` entry's report carries its signature as well as its name. An entry missing its
      signature is a plan-format defect the reviewer sees rather than a silent loss of escalation drop. An
      entry with no `escalated:` tag needs no signature.
- [ ] **The defect warns; it never blocks.** A missing `[sig: ...]` goes into
      `check_plan.check()`'s `advisories` list -- the non-violation channel, rendered as an `advisory:`
      line in the converged-run report and delivered to `dev` as an `ADVISORY` finding by
      `orchestrate._advisory_findings()`. `dev` is the right audience, since `dev` writes the entry. The
      reviewer learns the rule from the injected fence and reads the gap off the plan itself, since
      `review_prompt()` hands it no `check_plan` report. The run continues with that one entry
      contributing nothing to
      `_plan_escalated_keys()`. It is not a `check_plan` violation, does not fail the plan's format gate,
      and does not stop a resumed run (`[key: legacy-signature-keys]`). There is no fallback to the
      `[key: ...]` value: a legacy name is a signature the current tokenizer no longer produces, so
      reading it back would match nothing while looking as though the drop still worked.
- [ ] `orchestrate._plan_escalated_keys()` reads the `[sig: ...]` value of each `escalated:` entry.
      `_effective_escalated_keys()`, `covered_by_escalated()` and `review_all()`'s drop are unchanged:
      they still compare signatures, which is what they always compared.
- [ ] `orchestrate._record_escalations()` -- the run-state half of `_effective_escalated_keys()` -- parses
      the signature out of the dev's `ESCALATED:` RESULT field. It scans that field for `[key: ...]`
      today; left as it is, `state.escalated_keys` collects slugs, or nothing at all once `dev` reports
      the signature under its own tag, so the run-state half silently stops dropping while the plan-file
      half keeps working. The failure surfaces only as a resumed run re-escalating a decided item, which
      is why it is named here rather than left to the dev to notice.
- [ ] `dev_fix.md`: `dev` writes `[key: ...]` as its own slug for the question and copies the signature
      shown beside the finding verbatim into `[sig: ...]`. The "never re-derive one from prose"
      instruction moves onto the signature, where it belongs. The `ESCALATED:` RESULT field reports
      signatures, since that is what the orchestrator matches; its shape is pinned here, and
      `_record_escalations()` parses exactly that shape.
- [ ] `docs/ARCHITECTURE.md`: the two tags, where each sits in the entry, which consumer reads which, and
      why the signature is in the document rather than only in run state.
- [ ] `README.md`: the interrupted-run resume path tells the operator to add `- [key: <its key>] decided:
      <choice>` for an entry only the run's copy has. After this PR "its key" is the slug, not the
      signature; say which one it is.

**Design / cross-PR notes**: The signature stays in the entry because `_plan_escalated_keys()` exists to
survive a lost or corrupt `state.json`. A mapping held only in run state would take that guarantee with
it, and an entry whose signature cannot be recovered re-escalates a decision the human has already made.
`[key: signature-home]` records the choice.

The warning-only outcome is what keeps a resumed run resumable. An entry with no signature loses its
escalation drop, so the finding behind it is raised once more and re-escalated under both tags; that is
recoverable inside the run. Blocking instead would stop a plan mid-flight until a human edited its
document, which is the more expensive failure of the two. The reviewer's own report is what makes the
gap visible rather than silent.

A slug written by `dev` rather than derived by the orchestrator is what `[key: decision-name-source]`
decides. A derived slug would have to come from the same token set the signature comes from, which is the
defect this PR is fixing.

Scope boundary for everything else that reads `[key: ...]`. Only the consumers of the MATCHER change:
`check_plan._open_decisions()` and `orchestrate`'s two escalated-key readers. `open_decisions` (run-plan's
Open Decisions Gate), `plan_doc` (the shipped PR body's undecided-key list) and `report` all read
`[key: ...]` as the entry's NAME, which is what it becomes here, so none of them needs an edit on that
account, and the continuation-line placement above is what keeps their first-line labels clean.
`report` is in this PR's `files` for one unrelated reason: it is the SECOND reader of the `escalated:`
tag, so the anchored grammar above has to land in it as well or the two readers disagree about which
entries escalated. `open_decisions` and `plan_doc` stay out; `tests/test_open_decisions.py` is in
`files` because `entry_summary()`'s label is what the continuation-line placement protects, and that
protection is asserted rather than assumed. The dev half is untouched: it keys its findings through
`finding_adapter` and has no Open-decisions entry.

This PR also restores decision-scope keying for escalated entries. Once the name is a lowercase
kebab-case slug, `open_decisions.decision_keys_cited()` matches a citation of it, so a reviewer that
re-raises an escalated decision gets the `decision` scope and its subset match, rather than a
`plan-level` key that a rewording moves.

**Tests (positive + negative)**: Positive: an `escalated:` entry carrying both tags yields its signature
from `_plan_escalated_keys()`, and a finding with that key is dropped by `review_all()`; `check_plan`
reports both tags; a finding citing the slug from inside the Open-decisions section gets the `decision`
scope; the injected fence (`roles.plan_format_block()`) defines both tags and the non-blocking
missing-signature rule; `roles.Finding.line()` renders a keyed finding under `[sig: ...]`; a signature the
dev reports in `ESCALATED:` reaches `state.escalated_keys` through `_record_escalations()`; the
`dev_fix.md` prompt names both tags and the `ESCALATED:` field's shape; the rewritten
`test_the_prompts_agree_on_what_an_escalated_entrys_key_looks_like` passes on the post-split agreement --
fence defines both tags, `dev_fix.md` carries only the action, `review.md` names the signature as the
unrewritable half; an entry whose `escalated: <reason>` OPENS a continuation line is classified as
escalated by `check_plan._open_decisions()` AND by `report._open_decision_entries()`, with the reason
still captured, and the same holds when the line carries a `- ` bullet marker.

Negative: an entry with `escalated:` and no `[sig: ...]` is reported as a plan-format defect, the run
continues, `check_plan`'s verdict is unchanged by it, and that entry contributes no key to
`_plan_escalated_keys()`; its `[key: ...]` value is never read as a signature; an entry
without `escalated:` and without `[sig: ...]` is not reported; a slug reported in `ESCALATED:` does NOT
reach `state.escalated_keys`; a `[sig: ...]` on a continuation line appears in neither the label
`open_decisions.entry_summary()` builds nor the converged-run report's own entry label; `dev_fix.md` does
not restate the definition the fence carries; `review.md` no longer tells the reviewer that the entry's
NAME is the orchestrator's key, so re-spelling a name is not flagged while rewriting a `[sig: ...]` value
is; a slug alone never drops a finding whose signature
differs, so renaming the entry does not widen the drop; a finding whose signature matches no entry is
still raised; the run state's own `escalated_keys` still drops a finding on its own, with no plan entry
present; an entry that mentions `escalated:` only inside its prose is classified as NOT escalated by both
readers, so it is neither reported for a missing signature nor labelled as an escalation in the
converged-run report -- asserted against this plan's own `[key: legacy-signature-keys]` entry text, which
is the case that exposed it; `decided:` keeps matching wherever it appears, so `check_plan`'s decided
count and `open_decisions.undecided_entries()` return exactly what they return today.

**Rollback**: Revert the commit. The fence, `dev_fix.md`, `review.md`'s key-spelling sentence, its standing
guard in `tests/plan/test_roles.py`, `Finding.line()`, `_record_escalations()` and the anchored
`escalated:` grammar in both `check_plan` and `report` go back together, so no two halves of the contract
can end up disagreeing inside one prompt or between the two readers.
`_plan_escalated_keys()` reads `[key: ...]` again and `dev` writes the signature there. An entry already
carrying `[sig: ...]` keeps a tag nothing reads, and its `[key: ...]` slug no longer matches any finding,
so the entries this PR produced re-escalate once each.

## PR 2: Anchor a repo-scope finding by symbol

**Items**:

- [ ] Extend `_REF` so the part after the colon is either a line number or a symbol. A ref is
      `<path>:<line>` or `<path>:<symbol>`; the first character decides which, and a ref with no colon
      stays a bare path. The line half is unchanged, because `_pr_index_for_line()` and
      `_decision_keys_for_line()` still need a line for a ref that names the PLAN file.
- [ ] `make_key()`'s repo branch keys on `<path>:<symbol>` when the ref carries a symbol. `recur()`'s
      repo branch and `_scope_of()` follow it; both still match on equality, not on similarity, which is
      the property the repo scope exists for (`[key: repo-key-anchor]`).
- [ ] When a repo-scope ref carries a LINE instead of a symbol, the key is `<path>|<signature>` and the
      run reports the substitution through the channel `finding_key.append_cycle()` already uses for a
      finding that tokenizes to nothing. **One channel, both callers, one audience.** The returned record
      names the substituted findings and carries its messages in a `warnings` LIST, which replaces
      today's single `warning` string; `review_all()` and `final_review()` -- `append_cycle()`'s only two
      callers -- each extend their own `warnings` with that whole list, and both already flow into
      `run()`'s `run_warnings`, so the message reaches the operator as a `WARNING:` line in the
      converged-run report from either phase. Moving the existing unkeyable message into the same list is
      part of this change: leaving a second return field beside it is how one caller ends up reading only
      one of the two. It is deliberately NOT a `check_plan` advisory -- that list reaches `dev` as an
      `ADVISORY` finding, and `dev` cannot supply a symbol the reviewer omitted. The audience is the
      OPERATOR alone: `roles.review_prompt()` and `roles.final_review_prompt()` take no run-warning
      argument, so there is no path by which an accumulated warning reaches the next cycle's reviewer, and
      this PR does not open one -- the reviewer learns the ref shape from the prompts this PR edits
      instead. Two fallbacks were rejected: keeping the line
      reintroduces exactly the defect this PR removes, and a bare path collapses every finding in one
      file onto one key, which is the false recurrence `_STOP`'s own comment warns about. The signature
      keeps two findings in one file apart and gives up only reword-resistance, and only for the finding
      whose reviewer omitted the symbol.
- [ ] `_PATH`, the pattern `tokens()` uses to drop a path out of a description, absorbs only a `:<line>`
      suffix. Once reviewers write `src/a.rs:parse_header` in prose the symbol survives tokenization and
      shifts every `plan-level|` and `PR-<n>|` signature that mentions it. Extend the suffix so a symbol
      ref leaves a description the same way a line ref does; which strings a key is built from is this
      plan's whole subject.
- [ ] **Version the key schema, and invalidate every key written under the one it replaces.** This PR
      changes two of the things a persisted key is built from -- a repo key's shape (`:line` ->
      `:symbol`) and `tokens()`'s output (the `_PATH` extension above) -- so a key written by an earlier
      release is a string this release can no longer produce, in all three stores that hold one.
      `finding_key.KEY_SCHEMA` names the current schema (`k<n>`) and this PR is the change that bumps it.
      Introducing the new key shape and retiring the keys it replaces is ONE deliverable and lands
      together: a bump no reader acts on is a constant nobody reads, and a new key shape with no bump
      mis-compares in silence.
- [ ] **The stamp is a FRAME, never a prefix to be recognised.** A stamped value is two fields separated
      by a single SPACE: `<KEY_SCHEMA> <key>`. The space is what makes the split total rather than a
      guess, because no key this project builds can contain one -- a ref's path is matched by a
      whitespace-free character class, and a signature is `-`-joined tokens taken from a whitespace split.
      A `|` separator would NOT be disjoint: this PR's own repo fallback is `<path>|<signature>`, so a
      repository holding a file named exactly like a schema id would produce an unstamped key that opens
      with that id and a `|`, and no prefix rule can tell the two apart.
- [ ] `finding_key.unstamp_key(value)` is the ONE reader of that frame: it splits `value` once on the
      first space and returns the second field when the first equals the current `KEY_SCHEMA`; it returns
      `None` for everything else -- a foreign schema id, or a single-field value with no space, which is
      what every key written before this PR looks like. Splitting on the FIRST space leaves the rest
      intact however many `|` the key carries of its own, so an unstamped legacy value that happens to
      equal `<KEY_SCHEMA>|<signature>` is rejected rather than read as a stamped one.
- [ ] Store 1, the plan document's `[sig: ...]`. `roles.Finding.line()` renders the stamped value
      `[sig: <KEY_SCHEMA> <key>]`. `dev` copies what it is shown verbatim -- the instruction PR 1 already
      wrote -- so no prompt RULE changes here, only what the orchestrator prints under it.
      `orchestrate._plan_escalated_keys()` is the SOLE unstamper of this store: it puts every
      `[sig: ...]` value through `unstamp_key()` and contributes only what comes back, so it returns BARE
      keys and nothing downstream unstamps them a second time. A value carrying a foreign stamp or none is UNUSABLE and takes
      exactly the path `[key: legacy-signature-keys]` already decided for a missing one: it contributes
      no key, `check_plan` reports it as an advisory naming the entry, and the run continues, so the
      finding behind it is raised once more and re-escalated under both tags. `check_plan` reads the
      current schema from `finding_key.KEY_SCHEMA` rather than spelling it a second time.
- [ ] Store 2, run state's `escalated_keys`. The schema is held OUT of the key here, because `state.json`
      has fields of its own: `state.State` gains `key_schema`, and `_record_escalations()` is the SOLE
      unstamper of this store -- it puts the value `dev` reports through `unstamp_key()` on the way IN,
      stores the bare key, and records the current schema on the State. `_effective_escalated_keys()`
      then unstamps NOTHING: it contributes `st.escalated_keys` only when the State's recorded
      `key_schema` is the current one, and unions that with `_plan_escalated_keys()`'s already-bare
      output, so `covered_by_escalated()` compares bare keys against bare keys and no value is unstamped
      twice. A value `dev` reports under a foreign schema, and a whole state snapshot recorded under one,
      are each dropped here and reported once per run through the operator `WARNING:` channel named
      above -- `dev` cannot repair run state, so the advisory channel would have the wrong audience.
- [ ] **An ABSENT `key_schema` is a legacy schema, not a current one and not a load failure.** Every
      `state.json` written before this PR has no such field, and the two obvious spellings are both
      wrong. A REQUIRED field makes `state.load()`'s `State(**data)` raise `TypeError`, which that
      function turns into "no state yet", so `run()` builds a cycle-0 State and the resume loses the
      phase, the per-reviewer PRIOR RESULT text and a checkpointed `dev_pending` fix -- everything
      `state.json` exists to carry. A field DEFAULTING to the current schema goes the other way and
      silently vouches for legacy `escalated_keys`. So the field defaults to the empty string, which
      means "written before this field existed" and can never equal `KEY_SCHEMA`: a pre-field snapshot
      constructs intact, every other resume field survives, and the ONE thing excluded is its stale
      escalated-key list, reported once through the `WARNING:` channel above. `run()` passes the current
      schema explicitly when it constructs a genuinely NEW State, so "new run under this release" is
      never spelled the same way as "snapshot from before the field".
- [ ] `_record_escalations()` CLEARS a list it inherited under a foreign or absent schema before it
      records the current one. Within a cycle the gate runs before the recorder, so without this the
      first post-upgrade escalation would re-stamp a State whose list still held pre-upgrade keys, and
      from the next cycle the gate would pass the whole list, stale part included -- the "dropped and
      reported once per run" above would quietly stop applying after the first escalation and the
      recorded schema would over-claim for part of the list. Nothing correct is lost by clearing: a stale
      repo key is `<path>:<line>`, a shape this release can no longer build, and a stale
      `plan-level|`/`PR-<n>|` key survives in the plan document's own `[sig: ...]` half, which is the
      durable store and is read fresh every cycle.
- [ ] Store 3, `cycles.jsonl`. `append_cycle()` writes `key_schema` on every line. `recur()` and
      `codedepth()` skip a record whose `key_schema` is not the current one, absent included -- a line
      written before the stamp existed. Skipping IS the reset: a stale repo key then neither matches a
      new one by equality nor counts as a key some earlier cycle already raised. The consequence is
      bounded and intended: after an in-place upgrade both the recurrence and the drilling histories
      restart at the upgrade cycle, and since `codedepth()` requires consecutive drilling cycles, the
      first cycle after the restart cannot reach the boundary on its own. `audit_cycles()` counts the
      skipped records -- "records that cannot participate in recurrence matching" is exactly what it
      reports. Two boundaries are stated rather than crossed. `dashboard_state._read_cycles()` is the one
      reader of this file outside this PR's `files`; `key_schema` is additive for it, since
      `collect_make_plan_state()` projects a fixed set of fields and ignores the rest, so there is no
      `files` gap -- the residual effect is cosmetic, a make-plan timeline that keeps rendering pre-stamp
      cycles with nothing marking that the two readers above now skip them, and marking them is out of
      this PR's scope. And unlike the other two stores this one does NOT self-reset when the change is
      reverted; the Rollback note below states what that costs and what resets it.
- [ ] **The ref prefix and the evidence citation are two different things, and only the prefix moves.**
      `orchestrate._parse_finding()` reads the FIRST token of a RESULT line as the ref and leaves the
      whole remainder as the description, so one finding can be IDENTIFIED by `repo file:symbol` and
      still CITE an exact `repo file:line` + symbol inside its own text. `tokens()` drops a path out of a
      description, so the cited line never reaches the signature either. Every edit below keeps that
      separation; nothing in this PR removes a line citation from an evidence rule.
- [ ] The structured ref prefix moves to the split. In `review.md` and `final_review.md` the BLOCKING
      RESULT line becomes `- <plan file:line | repo file:symbol> — ...`: a finding about the plan
      document is identified by a line, a finding about the repository by the symbol that was read. This
      is what those prompts already reason about in prose — "Judge by path + symbol only", and a shifted
      line number is "expected, not a defect" — so the identity field catches up with the instruction
      above it. `confirm_regression.md`, which `roles._confirm_regression_block()` splices into every
      review from cycle 1 onward, names a new code-level finding as a repo `file:line`; that is the same
      identity statement and moves with them. Left unedited it would instruct the reviewer to omit the
      symbol on exactly the cycles where recurrence matters, so the fallback above would be taken on the
      majority of cycles and this PR's deliverable would not land.
- [ ] The evidence rules stay, and say where the line goes. `review.md`'s RECONCILE WITH SHIPPED CODE
      preamble ("cite the exact `repo file:line` + symbol/signature you read") and its CROSS-PR PREMISES
      check ("Cite both PR sections and the `repo file:line` + symbol of the premise"), and
      `final_confirm_regression.md`'s "verify against the actual code, cite `file:line`" -- spliced into
      every final pass from 2 onward by `roles._final_confirm_regression_block()` -- all demand EVIDENCE,
      not identity. Each keeps its exact line-plus-symbol requirement; each gains the clarification that
      the line belongs in the finding's description, while the ref prefix carries the symbol.
- [ ] `tests/plan/test_roles.py` pins the current template shape
      (`test_result_template_asks_for_the_ref_shape_the_parser_reads` asserts `<plan-or-repo file:line>`
      in both RESULT templates), so it fails the moment either prompt is edited and AC-2-2 cannot pass
      without it. Pin the two halves SEPARATELY: one assertion that the RESULT template asks for the
      plan-line/repo-symbol prefix, a second that the reconcile and CROSS-PR PREMISES rules still demand
      a `file:line` + symbol citation. Extend the prompt-to-parser contract test to carry a symbol prefix
      with a line citation in its description end to end, which is the binding that test exists to
      provide.
- [ ] The fence PR 1 rewrote gains one clause: a `[sig: ...]` value is a schema field and a key separated
      by a space, and a value whose schema field is not the current one -- or that has no space at all --
      is reported exactly like a missing tag. Without it the reviewer, whose only channel for this rule is
      the injected fence, reads a stamped value as a malformed one. Any example key `dev_fix.md` prints beside the `ESCALATED:` field moves to the
      stamped shape in the same change, since a stale example is what a dev copies.
- [ ] Extend PR 1's ARCHITECTURE section with the repo-scope shape, the plan-vs-repo split in the ref
      field, the schema stamp and what each of the three stores does with a foreign one, and why a line
      number cannot be part of a name that ships with the plan.

**Design / cross-PR notes**: A line number is stable within one run and meaningless outside it, while the
key is written into a plan that outlives the run. `review.md` already tells the reviewer that "several
plans may be in flight at once and every unrelated merge moves line numbers", which is the same fact seen
from the reviewer's side.

A symbol keeps both properties the two rejected options each keep only one of. It survives an unrelated
edit above it, the way a path does and a line does not; and the reviewer cannot reword it, the way a
token signature can be reworded. The cost is that the reviewer has to report it, which is why this PR
reaches the prompts.

**What a stable repo key changes about escalation.** A repo-scope key carries the line today and repo scope
matches on equality, so the same defect re-cited after an unrelated edit produces a different key and never
recurs. Anchoring on a symbol is what makes it recur -- that is the point of the change -- and recurrence is
what `recur()` turns into an `escalate_candidate`. Repo findings that structurally could not escalate before
therefore can after this PR. The same stabilisation feeds `finding_key.codedepth()`, whose `drilling`
verdict requires that most of a cycle's repo keys be ones no earlier cycle raised: stable keys shrink that
fraction, so the code-detail-treadmill boundary `orchestrate._collapse_codedepth()` waits for fires later,
or not at all, against a reviewer that re-cites the same symbols. Both effects are intended and owned here.
The Tests below pin the `codedepth()` half, because that one moves a convergence guard rather than a key.

The `_PATH` extension above is a third change to what `signature()` produces, after the two the
Background records as already fixed, and the repo-key change beside it is a fourth to what a key looks
like. Together they invalidate every key any earlier release wrote -- a `[sig: ...]` value written after
PR 1, a `state.escalated_keys` entry, and a `cycles.jsonl` record's `key`/`tokens` alike. A stale value is
not a missing one: it is PRESENT, so nothing reports it and nothing migrates it, and `_plan_escalated_keys()`
would hand it on as a signature while `recur()` and `codedepth()` compared it by equality against keys it
can no longer equal. That is why the schema stamp above is part of THIS PR rather than a later one:
`[key: legacy-signature-keys]` decides what happens to an UNUSABLE signature, and the stamp is what makes
a stale one recognisable as unusable so that decision can reach it. Each store's reset is stated once, in
the Items above, and the outcome is the same everywhere: nothing stale is compared, the gap is reported to
the audience that can act on it, and the run continues.

Only the plan half is affected. `make_key()` is called from `plan/orchestrate.py` and from
`finding_key.py` itself; the dev half keys its findings through `finding_adapter` and is untouched.

`prompt_profile.resolve()` prefers a project-level `.reasona/prompts/<profile>/<role>.md`, then the same
path under the operator's home, before the packaged prompt. An operator who has customised one of the
prompts this plan edits keeps the old `file:line` RESULT shape and the old single-tag entry after it ships.
Neither half needs a migration for that: a line-carrying repo ref takes the `<path>|<signature>` fallback
above, and PR 1's missing-signature path warns rather than blocks. The override layer is named here because
it is this plan's version-skew surface, not because it needs work.

This PR depends on PR 1 so that whatever shape it produces reaches the plan through the `[sig: ...]` tag
rather than through the entry's name, and because the ARCHITECTURE section it extends is the one PR 1
writes. The two PRs also edit code and documentation in common, so the edge is stated explicitly rather
than left to `run-plan`'s implicit shared-`files` serialization.

The one premise this PR takes from PR 1 is that `dev` copies the orchestrator's rendered key VERBATIM into
`[sig: ...]`. Changing what the orchestrator renders therefore falsifies nothing PR 1 wrote: the rule is
about copying, not about the string. The two rules PR 1 left that this PR does touch are named in the
Items above -- the fence's description of a `[sig: ...]` value, and the report path for one that cannot be
used -- and both are extended here rather than restated, so the fence stays the single definition.

**Tests (positive + negative)**: Positive: a repo-scope ref `src/a.rs:parse_header` keys on the symbol and
carries no line number; two cycles citing that symbol at different line numbers recur; two symbols in one
file do not recur as each other; a repo ref carrying a line falls back to `<path>|<signature>` and the
warning reaches `review_all()`'s `warnings`; the key round-trips through `append_cycle()` and `recur()`; a
RESULT line whose ref prefix is a symbol and whose description cites a line parses to the symbol ref
with the line left in the description; both RESULT templates ask for the plan-line/repo-symbol prefix AND
the reconcile and CROSS-PR PREMISES rules still demand a `file:line` + symbol citation; a description mentioning `src/a.rs:parse_header` tokenizes to the same set as one mentioning
`src/a.rs:142`; two CONSECUTIVE cycles after cycle 0 whose repo findings are all newly-cited symbols are
each counted `drilling`, and the second one reaches `codedepth()`'s boundary -- cycle 0 is exempt and the
streak has to reach `consecutive` (2 by default), so one such cycle is not enough on its own; the fallback
warning raised inside `final_review()` reaches `run()`'s warnings the same way `review_all()`'s does.

Transition (the schema stamp): `unstamp_key()` returns the bare key for a value carrying the current
stamp; **end to end with EMPTY run state** -- a plan whose `escalated:` entry carries a current-stamped
`[sig: ...]`, a `state.json` with no `escalated_keys` at all, and a finding whose key equals that entry's:
`_effective_escalated_keys()` returns that one key and `review_all()` drops the finding, which is the
guarantee the whole store exists for and the one a second unstamping would silently empty; a
`cycles.jsonl` record written with the current `key_schema` still recurs and still counts toward
`codedepth()`'s drilling streak; a run whose `state.escalated_keys` holds bare keys under a current
`key_schema` still drops on them with no plan entry present.

Transition, the upgrade path: a `state.json` snapshot written BEFORE the field exists loads intact --
its cycle, phase, `reviewer_prior`, `dev_pending` and `pending_dev_findings` all survive `state.load()`,
which is the whole point of not making the field required -- while its `escalated_keys` contribute
nothing to `_effective_escalated_keys()` and the gap is reported once; after the next escalation the
list holds only keys recorded under the current schema, so the exclusion does not have to be re-decided
every cycle.

Transition, the frame's disjointness: a repo path spelled exactly like the current schema id produces the
key `<KEY_SCHEMA>|<signature>`, and that key round-trips -- framed and unstamped it comes back byte for
byte, through the plan reader and through the state reader alike -- while the SAME string presented
unframed, as a legacy value would be, is rejected by `unstamp_key()` rather than read as a stamped key
whose payload is the signature alone.

Negative: a plan-scoped ref with a line still resolves to the `pr` or `decision` scope and is unaffected
by the symbol branch; a symbol on a ref that names the PLAN file does not silently become a repo key; a
bare path with no colon behaves as it does today; a reworded description with the same symbol still
recurs, and the same description with a different symbol does not; the fallback warning is not emitted
when a symbol is present; a cycle that re-cites the symbols an earlier cycle already raised is NOT counted
as `drilling`, so a reviewer re-raising the same code findings cannot drive the boundary on stability
alone.

Transition, negative (each stale store, one per test): a `[sig: ...]` value with a foreign stamp and one
with no stamp at all each contribute nothing to `_plan_escalated_keys()`, are each reported by
`check_plan` as an advisory naming the entry, leave `check_plan`'s verdict unchanged, and let the run
continue -- the same outcome a missing tag gets; a value `dev` reports under a foreign schema is dropped
by `_record_escalations()` on the way in, and a whole state snapshot whose recorded `key_schema` is
foreign contributes nothing to the union, each reported once as a run `WARNING:`; a `cycles.jsonl` record with a foreign
`key_schema`, and one with none, are each skipped by `recur()` (so a repeated finding is NOT a
recurrence) and by `codedepth()` (so its repo keys count neither as seen nor toward a streak), and
`audit_cycles()` counts them; a record written by THIS release is never skipped by either.

Transition, the revert direction: a framed `[sig: ...]` value is equal to no bare key, so a reader with no
frame concept matches nothing on it; a `state.json` carrying `key_schema` fails `State(**data)` and is
read as "no state yet", which is that loader's existing behaviour for a snapshot it cannot construct; and
a `cycles.jsonl` line carrying `key_schema` is still a well-formed record whose per-finding `key` is bare,
so a reader that does not know the field reads every one of them -- the case the Rollback note owns, and
the reason the two assertions above are stated as the limit rather than as a safety.

**Rollback**: Revert the commit. Repo-scope keys carry line numbers again, and the ref prefixes, the
evidence-rule clarifications and both pinned halves in `tests/plan/test_roles.py` return together, and
`codedepth()`'s drilling signal returns to its line-keyed sensitivity. `append_cycle()`'s return goes back
to the single `warning` field with both callers.

The schema goes with them, and the three stores do NOT come back alike. Two reset themselves. A plan
entry's `[sig: ...]` is a two-field framed value, and the reverted release reads a `[sig: ...]` whole, so
it equals no key that release can build and the entry behind it re-escalates once -- no operator step. A
`state.json` written under this PR carries a `key_schema` field the reverted `state.load()` cannot pass to
`State(**data)`; that raises `TypeError`, which the loader already turns into "no state yet", so the whole
snapshot is discarded and no stale escalated key survives. That is the same resume loss the upgrade
direction refuses to accept, and deliberately so: a revert is a deliberate one-time act whose cost is
re-dispatching the cycle in flight, while an upgrade happens under every operator who pulls, which is why
the absent-schema Item above keeps the snapshot and drops only its escalated keys. The reverted run
re-derives from the plan file and `cycles.jsonl`, which is what that fallback is for.

`cycles.jsonl` does not. Its schema is a per-line field, its per-finding `key` stays bare, and the
reverted `recur()`/`codedepth()` ignore fields they do not know, so they read every record written under
the bumped schema. What that costs is bounded and worth stating exactly: a repo key cannot collide across
the two releases, because one builds `<path>:<symbol>` and the other `<path>:<line>`, so no record matches
the wrong finding; a `plan-level|` or `PR-<n>|` key whose description never carried a `path:symbol`
tokenizes identically under both releases and can therefore still match, which is the behaviour that
release had before this plan and not a hazard the revert introduces. An operator who wants a reverted run
to start from a clean recurrence history archives the run directory, which is what `--restart` already
does. The Tests above pin the two halves that ARE properties of this code -- the framed value matching no
bare key, and the state snapshot being discarded -- and state the third as the limit it is, rather than
asserting a safety `cycles.jsonl` does not provide.

## Open decisions (human)

- [key: decision-name-source] Who writes an escalated decision's name?
  - Context: the name ships with the plan and is cited from PR prose. `dev` has the finding's text; the
    orchestrator has only the same tokens the signature is built from.
  - Options: (i) `dev` writes a short kebab-case slug, the shape the human-authored entries in the same
    section already use · (ii) the orchestrator derives a slug from the finding's first sentence ·
    (iii) the orchestrator numbers them (`escalated-1`, `escalated-2`) and the reader follows the
    signature to find out what it is
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16. Only `dev` holds the finding's prose; a
    slug derived by the orchestrator would come from the same tokens the signature already collapses.

- [key: signature-home] Where does the matching signature live?
  - Context: `_plan_escalated_keys()` reads the plan file fresh every cycle precisely so that a lost or
    corrupt `state.json` cannot resurrect an already-escalated finding. A signature only in run state
    takes that guarantee with it.
  - Options: (i) a second tag on the entry, `[sig: <signature>]`, beside the name · (ii) run state only,
    keyed by slug · (iii) a separate mapping file in the run directory
  - Default if unresolved: (i)
  - decided: (i), on the operator's instruction of 2026-09-16. `_plan_escalated_keys()` reads the plan
    fresh every cycle so a lost `state.json` cannot resurrect an escalated finding; a signature held
    only in run state takes that guarantee with it.

- [key: legacy-signature-keys] What happens to an entry whose name is already a signature?
  - Context: plans already shipped carry signature names, and the tokenizer fix that preceded this plan
    changed what `signature()` produces, so those strings no longer equal the key the same finding
    produces today. A resumed run reads them through `_plan_escalated_keys()`.
  - Options: (i) read `[sig: ...]` when present and fall back to `[key: ...]`, so an old entry keeps
    working as long as the tokenizer that wrote it is the one reading it · (ii) require `[sig: ...]` on
    every `escalated:` entry and report a missing one as a plan-format defect for a human to fill in ·
    (iii) both: fall back, and report the fallback as advisory
  - Default if unresolved: (iii)
  - decided: (ii), on the operator's instruction of 2026-09-16, and the report WARNS rather than blocks.
    Measured first: no plan in this repository carries an `escalated:` entry at all, and only an
    IN-FLIGHT run reads one, so the migration surface is whatever is running at the time — one plan on
    `target-repo` when this was decided. A fallback to the legacy `[key: ...]` value was
    rejected because `8ebf62a` changed what `signature()` produces: those strings no longer equal the
    key the same finding yields today, so the fallback would match nothing while appearing to work.
    This covers an UNUSABLE signature, not only an absent one: a value written under an earlier key
    schema matches nothing for the same reason a legacy name does, so it is reported and skipped the same
    way. PR 2's schema stamp is what lets a reader tell a stale value from a current one; until something
    can recognise it, a stale value is indistinguishable from a good one and this decision cannot reach it.

- [key: repo-key-anchor] What replaces `<path>:<line>` in a repo-scope key?
  - Context: repo scope matches on equality because a path is something the reviewer cannot reword. The
    replacement decides whether that property survives.
  - Options: (i) `<path>` alone — reword-proof, but every finding in one file collapses onto one key, the
    false recurrence `_STOP`'s comment warns about · (ii) `<path>|<signature>` — tells findings in one
    file apart, but a rewording now moves the key, so repo scope becomes as reword-sensitive as
    `plan-level` · (iii) `<path>:<symbol>`, with the reviewer's finding shape extended to report a symbol
    in the ref field, which `review.md` already asks for in prose
  - Default if unresolved: (ii)
  - decided: (iii), on the operator's instruction of 2026-09-16. It is the only option that keeps both
    properties: a symbol survives an unrelated edit above it, the way a line number does not, and the
    reviewer cannot reword it, the way a token signature can be. The prompts already instruct the
    reviewer to judge repo evidence "by path + symbol only" and call a shifted line number "expected,
    not a defect", so the structured ref field is catching up with the instruction above it. When the
    symbol is missing the key falls back to option (ii)'s `<path>|<signature>`, reported through the one
    channel PR 2's own Items define for it; option (i)'s bare path was rejected there too, for the false
    recurrence it produces.
