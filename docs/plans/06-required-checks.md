---
plan: required-checks
index_family: arabic
pr_units:
  - index: 1
    title: "Ask GitHub which checks the merge requires"
    type: fix
    depends_on: []
    files:
      - reasona/gh_review_watch.py
      - reasona/gh_review.py
      - docs/ARCHITECTURE.md
      - tests/test_gh_review_watch.py
      - tests/test_gh_review.py
      - tests/test_ci_infra_failure.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/test_gh_review_watch.py tests/test_gh_review.py tests/test_ci_infra_failure.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -n 'def fetch_required_checks' reasona/gh_review_watch.py"
        expect: exit0
      - id: AC-1-4
        cmd: "grep -n 'required checks --' reasona/gh_review.py"
        expect: exit0
  - index: 2
    title: "Record what each check says about being required"
    type: fix
    depends_on: [1]
    files:
      - reasona/gh_review_watch.py
      - tests/test_gh_review_watch.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/test_gh_review_watch.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "grep -n 'def parse_ci(pr_data: dict) -> dict:' reasona/gh_review_watch.py"
        expect: exit0
      - id: AC-2-4
        cmd: "grep -n 'isRequired(pullRequestNumber:' reasona/gh_review_watch.py"
        expect: exit0
      - id: AC-2-5
        cmd: "grep -n 'checkSuite' reasona/gh_review_watch.py"
        expect: exit0
      - id: AC-2-6
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; n=[{'__typename':'CheckRun','name':'changes','status':'COMPLETED','conclusion':'SUCCESS','isRequired':True,'checkSuite':{'app':{'databaseId':15368}}}]; d={'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':{'nodes':n}}}}]}}; assert w.parse_ci(d)['contexts']==[{'name':'changes','required':True,'ok':True,'producer':15368}]\""
        expect: exit0
      - id: AC-2-7
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; n=[{'__typename':'StatusContext','context':'legacy','state':'SUCCESS','isRequired':False}]; d={'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':{'nodes':n}}}}]}}; assert w.parse_ci(d)['contexts']==[{'name':'legacy','required':False,'ok':True,'producer':None}]\""
        expect: exit0
      - id: AC-2-8
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; n=[{'__typename':'CheckRun','name':'changes','status':'COMPLETED','conclusion':'SUCCESS'}]; d={'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':{'nodes':n}}}}]}}; assert w.parse_ci(d)['contexts']==[{'name':'changes','ok':True,'producer':None}]\""
        expect: exit0
      - id: AC-2-9
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; mk=lambda c: {'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':{'nodes':[{'__typename':'CheckRun','name':'c','status':'COMPLETED','conclusion':c}]}}}}]}}; ok=lambda c: w.parse_ci(mk(c))['contexts'][0]['ok']; assert all(ok(c) for c in ('SUCCESS','NEUTRAL','SKIPPED')); assert not any(ok(c) for c in ('FAILURE','TIMED_OUT','CANCELLED','ACTION_REQUIRED','STARTUP_FAILURE','STALE'))\""
        expect: exit0
      - id: AC-2-10
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; mk=lambda s: {'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':{'nodes':[{'__typename':'StatusContext','context':'c','state':s}]}}}}]}}; ok=lambda s: w.parse_ci(mk(s))['contexts'][0]['ok']; assert ok('SUCCESS'); assert not any(ok(s) for s in ('EXPECTED','PENDING','ERROR','FAILURE'))\""
        expect: exit0
      - id: AC-2-11
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; n=[{'__typename':'CheckRun','name':'changes','status':'IN_PROGRESS','conclusion':None}]; d={'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'PENDING','contexts':{'nodes':n}}}}]}}; assert w.parse_ci(d)['contexts'][0]['ok'] is False\""
        expect: exit0
  - index: 3
    title: "Walk the contexts connection to exhaustion"
    type: fix
    depends_on: [2]
    files:
      - reasona/gh_review_watch.py
      - reasona/gh_review.py
      - docs/ARCHITECTURE.md
      - tests/test_gh_review_watch.py
      - tests/test_gh_review.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/test_gh_review_watch.py tests/test_gh_review.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "grep -n 'MORE_CONTEXTS_QUERY' reasona/gh_review_watch.py"
        expect: exit0
      - id: AC-3-4
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; mk=lambda p: {'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':dict({'nodes':[]}, **p)}}}]}}; assert w.parse_ci(mk({'pageInfo':{'hasNextPage':True}}))['contexts_truncated'] is True; assert w.parse_ci(mk({'pageInfo':{'hasNextPage':False}}))['contexts_truncated'] is False; assert w.parse_ci(mk({}))['contexts_truncated'] is False\""
        expect: exit0
      - id: AC-3-5
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; n=[{'__typename':'CheckRun','name':'c%d' % i,'status':'COMPLETED','conclusion':'SUCCESS','isRequired':False} for i in range(100)]; d={'commits':{'nodes':[{'commit':{'oid':'a'*40,'statusCheckRollup':{'state':'SUCCESS','contexts':{'nodes':n,'pageInfo':{'hasNextPage':False}}}}}]}}; ci=w.parse_ci(d); assert len(ci['contexts'])==100; assert ci['contexts_truncated'] is False\""
        expect: exit0
  - index: 4
    title: "Hold the watch for a required check with no record"
    type: fix
    depends_on: [1, 2, 3]
    files:
      - reasona/gh_review_watch.py
      - reasona/gh_review.py
      - reasona/final_phase.py
      - docs/ARCHITECTURE.md
      - tests/test_gh_review_watch.py
      - tests/test_gh_review.py
      - tests/test_ci_infra_failure.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q tests/test_gh_review_watch.py tests/test_gh_review.py tests/test_ci_infra_failure.py"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-4-3
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; s={'ci':{'state':'passing','contexts':[],'contexts_truncated':False}}; o=w.apply_required(s, {'changes': 1}); assert o['ci']['state']=='pending', o['ci']['state']; assert o['ci']['required_missing']==['changes'], o['ci']['required_missing']\""
        expect: exit0
      - id: AC-4-4
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; s={'ci':{'state':'passing','contexts':[],'contexts_truncated':False}}; assert w.apply_required(s, {})['ci']['state']=='passing'; assert w.apply_required(s, None)['ci']['state']=='passing'\""
        expect: exit0
      - id: AC-4-5
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; s={'ci':{'state':'passing','contexts':[],'contexts_truncated':False}}; assert w.apply_required(s, {'changes': 1})['ci']['required']=={'changes': 1}; assert w.apply_required(s, {})['ci']['required']=={}; assert w.apply_required(s, None)['ci']['required'] is None\""
        expect: exit0
      - id: AC-4-6
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; c=[{'name':'other','required':False,'ok':True}]; s={'ci':{'state':'passing','contexts':c,'contexts_truncated':False}}; assert w.apply_required(s, {'changes': 1})['ci']['state']=='pending'\""
        expect: exit0
      - id: AC-4-7
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; c=[{'name':'other','required':False,'ok':True}]; s={'ci':{'state':'passing','contexts':c,'contexts_truncated':True}}; assert w.apply_required(s, {'changes': 1})['ci']['state']=='passing'\""
        expect: exit0
      - id: AC-4-8
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; mk=lambda c: {'ci':{'state':'passing','contexts':c,'contexts_truncated':False}}; met=[{'name':'changes','required':True,'ok':True}]; assert w.apply_required(mk(met), {'changes': 1})['ci']['state']=='passing'; impostor=[{'name':'changes','required':False,'ok':True}]; assert w.apply_required(mk(impostor), {'changes': 1})['ci']['state']=='pending'; unfinished=[{'name':'changes','required':True,'ok':False}]; assert w.apply_required(mk(unfinished), {'changes': 1})['ci']['state']=='pending'\""
        expect: exit0
      - id: AC-4-9
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; e=lambda p: {'name':'changes','required':True,'ok':True,'producer':p}; mk=lambda c: {'ci':{'state':'passing','contexts':c,'contexts_truncated':False}}; st=lambda c, k: w.apply_required(mk(c), {'changes': k})['ci']['state']; assert st([e(1)], 2)=='pending'; assert st([e(1), e(1)], 2)=='pending'; assert st([e(None), e(None)], 2)=='pending'; assert st([e(1), e(2)], 2)=='passing'; assert st([e(1)], 1)=='passing'\""
        expect: exit0
      - id: AC-4-10
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; s={'ci':{'state':'passing'}}; assert w.apply_required(s, {'changes': 1})['ci']['state']=='passing'\""
        expect: exit0
      - id: AC-4-11
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; c=[{'name':'changes','ok':True}]; s={'ci':{'state':'passing','contexts':c,'contexts_truncated':False}}; assert w.apply_required(s, {'changes': 1})['ci']['state']=='passing'\""
        expect: exit0
      - id: AC-4-12
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; c=[{'name':'c%d' % i,'required':False,'ok':True} for i in range(100)]; s={'ci':{'state':'passing','contexts':c,'contexts_truncated':False}}; o=w.apply_required(s, {'changes': 1}); assert o['ci']['state']=='pending', o['ci']['state']; assert o['ci']['required_hold'] is True\""
        expect: exit0
      - id: AC-4-13
        cmd: "uv run python -c \"from reasona import gh_review_watch as w; s={'ci':{'state':'pending','contexts':[],'contexts_truncated':False}}; o=w.apply_required(s, {'changes': 1}); assert o['ci']['state']=='pending'; assert 'required_hold' not in o['ci']; assert o['ci']['required']=={'changes': 1}\""
        expect: exit0
  - index: 5
    title: "Refuse to skip a required check"
    type: fix
    depends_on: [4]
    files:
      - reasona/gh_review.py
      - reasona/cli.py
      - reasona/config_file.py
      - README.md
      - reasona.yaml.example
      - docs/ARCHITECTURE.md
      - tests/test_gh_review.py
      - tests/test_ci_infra_failure.py
      - tests/test_orchestrate.py
      - tests/test_cli.py
    acceptance:
      - id: AC-5-1
        cmd: "uv run --extra test pytest -q tests/test_gh_review.py tests/test_ci_infra_failure.py tests/test_orchestrate.py tests/test_cli.py"
        expect: exit0
      - id: AC-5-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-5-3
        cmd: "uv run python -c \"from reasona import gh_review as g; assert g.required_among({'required': {'changes': 1}}, ['changes','lint'])==['changes']\""
        expect: exit0
      - id: AC-5-4
        cmd: "uv run python -c \"from reasona import gh_review as g; assert g.required_among({'required': {}}, ['changes'])==[] and g.required_among({'required': None}, ['changes'])==[] and g.required_among({}, ['changes'])==[]\""
        expect: exit0
---

# Required checks

## Context

`target-repo` PR #1522 passed review, scan, final audit and the ship gate, took its
pre-merge push, and was then refused with `Required status check "changes" is expected`. That check
reported SUCCESS minutes later. The unit went terminal and two dependent units stalled behind it.

Two changes have already been made against that failure and neither reaches its cause.

`722c93c` taught `MERGE_RACE_MARKERS` the refusal's own phrase, so the round re-enters instead of the
unit ending. `a683d33` widened `await_merge_readiness()` to wait on `UNKNOWN` as well as `BLOCKED`,
so GitHub gets a bounded chance to settle before the merge is attempted. Both are worth keeping and
neither stops the merge being attempted too early.

The cause is one branch in `parse_ci()`:

```python
elif rollup_state is None and not contexts:
    # No CI configured on this repo/branch -> treat as passing so we
    # move on to evaluate the review-bot artefacts.
    state = "passing"
```

Immediately after the pre-merge push, GitHub has not yet created any check run for the new commit,
so the rollup is empty. That branch reads the empty rollup as "this repository has no CI" and
returns `passing`; `classify()` then returns `terminal` and the watch stops. An empty rollup
cannot distinguish **no CI configured** from **checks not created yet**, and the two need opposite
answers.

### The post-push settle window — the one definition

**Sixty seconds of waiting were already spent on this, and were not enough.** This subsection is the
only place in the plan that states what that window does; every Item, Design note and decision below
refers here rather than restating it.

`_awaiting_verdict_for_push()`'s case 2 holds exactly this snapshot — right head, `passing`, nothing
else visible — for `POST_PUSH_SETTLE_SECONDS`, and both watches `run_final_stage()` runs seed
`initial_head_sha`, so that hold was in force on #1522. The window then RELEASES unconditionally:
once it is spent the ambiguous `passing` is accepted whatever the rollup still looks like, because
from the snapshot alone there is nothing else to consult. It cannot be made longer for everyone
either — it also covers a repository with no CI at all, where waiting buys nothing and the watch would
simply hang.

Three consequences follow, and they are what the rest of the plan cites this subsection for. A hold
that ends when this window ends reaches the merge attempt at the instant it reaches it today, so it
changes no outcome. A longer wait is only safe when something says a named check is actually coming.
And whatever the length, the wait must still end in a merge attempt, because this window is also the
only thing that keeps a repository with no CI from hanging.

### What that leaves

So what actually rescued #1522 was `722c93c`: the merge was refused, the refusal text matched
`MERGE_RACE_MARKERS`, and the round re-entered. That is already shipped and stays. What it costs is a
full final-phase round — sync, ship gate, another bounded watch — out of a finite
`final_phase_rounds`, spent on a condition that was visible before the merge was ever attempted.

The watch is asking what checks are PRESENT. The merge is refused by what the ruleset REQUIRES. PR 1
gives the watch the second question to ask, PR 2 records what each existing check says about being
required, PR 3 makes that record cover every check rather than the first hundred, and PR 4 acts on
the three together — holding the watch on the one thing that justifies a longer wait than §The
post-push settle window allows: evidence that a named check is coming.

**This project has already fixed this same class of error once, for the bot gates.**
`gate_for_workflow()`'s own comment records why the earlier approach was wrong:

> Replaces a scan of `.github/workflows/` for `(?i)bugbot`/`(?i)compliance` in a file's name or body.
> That could not answer the question it was asked -- a file on disk never meant GitHub would run it.

Bot gates now read GitHub's live workflow list and check `active`. CI is the one gate still inferring
from what happens to be visible. PR 1 applies the established pattern to it.

Knowing what is required opens a second question the codebase has never been able to ask. `gh_review.
py`'s `gh_unresolved: skip` override forces a red check out of the gate so the watch can terminate,
and GitHub will refuse to merge a PR whose REQUIRED check is red no matter what reasona decided
locally. Today the two concepts never meet, because nothing knows which checks are required. PR 1 is
what asks, PR 4 is what puts the answer on the snapshot, and PR 5 is what decides the meeting.

### Why a falsified passage is corrected in the same commit

`ad7fa0e` left five passages contradicting the code they described for a day. That is this
repository's standing example of what deferring a doc correction costs, and it is why every PR below
carries the passages its own change falsifies in its own commit. The PRs cite this subsection rather
than repeating the example.

## Measured inputs

### The two sources, named once

Every other mention in this plan — the table below, the Items, the runbook, the decisions — calls
them by these names and never restates a URL.

- **the rulesets source** — `GET repos/{owner}/{repo}/rules/branches/{branch}`
- **the classic source** — `GET repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks`

The classic source is that SUB-RESOURCE, not the `/protection` root. `checks` and `contexts` sit at
the top level of the sub-resource's body, which is the shape the table below keys on; the root nests
the same fields under a `required_status_checks` object, so a fetch aimed there returns a `200`
matching no row and the whole answer collapses to `None` — inert, while still looking configured.

### The readings

Both were taken on 2026-09-09 and decide two of the open decisions below.

The rulesets source on `example-org/target-repo`, branch `main`:

```json
{"type":"required_status_checks",
 "parameters":{"strict_required_status_checks_policy":true,
               "required_status_checks":[{"context":"changes","integration_id":15368}]}}
```

The classic source on the same repository and branch returns `404 Branch not protected`. The
required check is carried by a ruleset, not by classic branch protection, and its context is
`changes` — the name the refusal message quoted. Note what the requirement actually names: a context
AND the integration that must produce it.

The rulesets source on a branch no ruleset targets returns `200 []`. A branch nothing targets is a
READ that succeeds and says "nothing is required" — not an error, and the case most repositories
will be in.

`<reasona-owner>/reasona` returns `403 Upgrade to GitHub Pro or make this repository public to
enable this feature`, word for word, from the rulesets source and from classic branch protection
alike — the latter read at the `/protection` root, which is where the plan's own probe of the
feature was taken.
The repository is private and owned by a User account on the free plan, where BOTH enforcement
mechanisms are paid features. That row keys on the message, not on which spelling produced it.
Nothing can be required there, which is why the response is not ambiguity — it is the row for a
`403` naming the feature as unavailable, and today's `passing` on an empty rollup is the correct
answer for it.

### The record's own answer

`isRequired` on the rollup's own contexts, same repository and branch, pull request 1550, taken
2026-09-09:

```json
{"__typename":"CheckRun","name":"changes",           "conclusion":"SUCCESS","isRequired":true,
 "checkSuite":{"app":{"databaseId":15368,"slug":"github-actions"}}}
{"__typename":"CheckRun","name":"check-branch-name", "conclusion":"SUCCESS","isRequired":false}
{"__typename":"CheckRun","name":"labeler",           "conclusion":"SUCCESS","isRequired":false}
{"__typename":"CheckRun","name":"Check Target",      "conclusion":"SUCCESS","isRequired":false}
```

Four records produced by the SAME app (15368), and only `changes` reads `true`. GitHub applies the
requirement's own `(context, integration_id)` match itself and publishes the verdict per record.
`isRequired(pullRequestId:, pullRequestNumber:)` is declared on BOTH `CheckRun` and `StatusContext`
(schema introspection, same date), so a legacy status is answered for exactly as readily as a check
run — even though `StatusContext` carries no app identity of its own in this API.

That app id is `checkSuite.app.databaseId`, selected in the SAME query as `isRequired` and shown on
the first record above. Four records, one producer, four different names: the id is what would tell
two of them apart if they carried ONE name, and §The satisfaction test is where that matters.

It costs nothing to ask. The same query — the one that selected `isRequired` and the app id together
and produced the block above — reports `rateLimit.cost` 1, and 1 without those fields: they are
fields on nodes `SNAPSHOT_QUERY` already selects, not a second call, and they need no permission the
snapshot does not already hold. `SNAPSHOT_QUERY` already declares `$number: Int!`, so the argument
needs no new variable either.

Scope of this reading, stated because it is not complete: it was taken on a MERGED pull request,
the repository having no open one on the date. `check-branch-name` reads `false` on that same
merged PR, so the field is not "everything that ran" — but the OPEN-PR case is the one the watch
actually observes, and confirming it there belongs to `[key: external-validation]`'s runbook.

`<reasona-owner>/reasona` pull request 20 returns `statusCheckRollup: null`. The repository runs no
checks at all, so there is no record to ask about — the same limit its sources have, and the same
reason every acceptance in this repository is a stub.

### The satisfaction test — normative

The table below says what is REQUIRED, and with what MULTIPLICITY. It does not say whether a
requirement is MET. Those are two questions, and this plan answers them from two different places on
purpose.

- **What is required** can only come from the sources. A requirement whose record does not exist
  yet has no node to carry `isRequired`, and that absence is this plan's whole subject.
- **Whether an existing record meets a requirement** comes from `isRequired` on that record, never
  from matching its name and app id against the requirement locally. GitHub performs that match
  already, publishes the result, and is the authority the merge itself will use.

A required name whose multiplicity is `k` is SATISFIED when the snapshot carries at least `k`
entries with that name whose `required` is true, whose `ok` is true, and whose `producer` values are
DISTINCT among CONCRETE identities — an unidentified (`None`) `producer` is never one of the `k`
values counted beside a concrete one; it contributes a count of one only when no concrete producer
identity exists for the name at all. Concrete `15368` beside an unidentified entry therefore does NOT
satisfy `k=2`: that pair is one concrete producer plus a fallback that yields no second identity, not
two distinct values. An entry carrying the name with `required` false does NOT count towards `k`: a
same-named status from another producer reads as exactly that, and it is the impostor a local name
match would let through.

**Counting entries would not answer this; counting producers does.** A multiplicity above 1 counts
distinct PRODUCER-PINNED requirements, so the evidence that discharges it has to be distinguishable
the same way. Two records carrying one name — a re-run, a second suite, one producer reporting twice
— are one producer's evidence however many rows they occupy, and counting rows lets them discharge a
requirement whose second producer has not reported at all. That is exactly the absence this plan
exists to hold for, manufactured out of the records meant to close it. So producer identity travels
onto the snapshot per record, and the count is of DISTINCT producers rather than of rows. It is
still not a local `(context, integration_id)` match against the requirement: WHICH records are
required stays `isRequired`'s answer, and producer identity is used only to tell two pieces of
evidence apart.

**What `producer` is, and the fallback where a record has none.** For a `CheckRun` it is the check
suite's app database id — the same `checkSuite.app.databaseId` §Measured inputs read beside
`isRequired`. A `StatusContext` carries no app identity in this API at all, and a `CheckRun` whose
check suite names no app carries none either; both record `producer` as `None`, and all `None`
entries carrying one name count ONCE however many of them appear. An entry with no `producer` key at
all — a hand-built double, a snapshot stored before PR 2 — reads the same way, as `None`. The
fallback is conservative on purpose: it can only under-count evidence, so it can hold a watch and
never release one early.

One population pays for that fallback, and it is named here rather than left to be found: a name at
multiplicity 2 or more whose reports are ALL unidentified. Its evidence collapses to one, the hold
runs to the bound `[key: required-wait]` sets, and the merge is then attempted exactly as it is
today. Bounded, once per watch, and the alternative is releasing a hold on evidence that cannot be
told apart — which is the failure this section exists to prevent.

**What `ok` means — the enumeration.** `ok` is true for exactly what this table's middle column
names, and false for everything else:

| Record | `ok` true | `ok` false |
|---|---|---|
| `CheckRun` | `status` `COMPLETED` and `conclusion` one of `SUCCESS`, `NEUTRAL`, `SKIPPED` | `status` `REQUESTED`, `QUEUED`, `WAITING`, `PENDING` or `IN_PROGRESS`, whatever the conclusion says; or `status` `COMPLETED` with `conclusion` `ACTION_REQUIRED`, `TIMED_OUT`, `CANCELLED`, `FAILURE`, `STARTUP_FAILURE`, `STALE`, or absent |
| `StatusContext` | `state` `SUCCESS` | `state` `EXPECTED`, `PENDING`, `ERROR`, `FAILURE`, or absent |

`NEUTRAL` and `SKIPPED` sit in the true column because GitHub treats a required check run ending
either way as satisfying the merge. Reading them as unsatisfied would synthesise a hold — and its
whole bound — against a requirement GitHub has already discharged, on every repository whose
required workflow ends in a skip. `StatusContext` has no conclusion, so its enumeration is its own
and admits only `SUCCESS`.

The two columns enumerate every value each enum carries today, and a value in neither — one GitHub
adds later — reads as `ok` FALSE. That is the conservative direction: an unknown outcome holds a
watch for a bounded wait and then releases, where reading it as satisfied would let the exact
premature pass this plan closes back in through a value nobody had heard of.

`ok` is a per-record key and derives nothing else. `failing_checks`, `pending_checks` and
`failing_details` keep exactly the derivation they have today from `CI_FAIL_CONCLUSIONS`, which
answers a different question: a `SKIPPED` or `STALE` check run is in neither list today and is in
neither list after this plan.

### Classification and aggregation — normative

This table and the rules under it are the ONLY definition of how a response is read, how a payload
becomes requirements, and how two sources combine. Everything else in this plan refers to them and
never restates them.

A source contributes a set of normalized requirement IDENTITIES. An identity is the pair
`(context, producer)`, where `producer` is the `integration_id` or `app_id` the payload pins beside
that context, or the sentinel `ANY` where the payload pins none. Identities are what the sources are
compared and combined on; what leaves this step is a context NAME with a MULTIPLICITY. The
REQUIREMENT's producer goes no further than this step — nothing downstream matches a record against
it, because `isRequired` has already answered that match. The producer identity §The satisfaction
test counts is the RECORD's own, a different value read off the rollup, and the two are never
compared with each other.

| Source response | Reading | Contributes |
|---|---|---|
| the rulesets source, `200` carrying one or more `required_status_checks` rules | every ruleset targeting this branch requires these | one identity per `parameters.required_status_checks[]` entry, across every such rule in the FLATTENED result — `(context, integration_id)`, or `(context, ANY)` where the entry pins no `integration_id` |
| the classic source, `200` carrying `checks` at the top level | the current classic shape, which names the producer | one identity per `checks[]` entry — `(context, app_id)`, or `(context, ANY)` where `app_id` is null. `contexts` in the same body is the deprecated mirror of `checks` and is NOT read as well |
| the classic source, `200` carrying only the deprecated `contexts` | an older classic payload, which names no producer | one `(context, ANY)` identity per entry — the payload names no producer, so nothing distinguishes two entries carrying one name |
| the rulesets source whose FLATTENED result carries no `required_status_checks` rule; or the classic source, `200` whose `checks` and `contexts` are both empty | nothing targets this branch through this source | nothing |
| `404 Branch not protected` | this source holds no requirement for this branch | nothing |
| `403` naming the feature as unavailable on this plan | this repository cannot require checks at all | nothing, and settles the repository |
| any other failure, a body that does not parse, or a `200` whose shape matches none of the rows above | this source could not be read | `None` |

- **Read each source to exhaustion first, and classify the FLATTENED result.** The rulesets source
  is PAGINATED — a branch can be targeted by more rulesets than one page carries — and a
  `required_status_checks` rule on ANY page counts exactly as much as one on the first. So every
  page is fetched and the pages are concatenated into ONE rule list before a single row above is
  applied: a response carrying no such rule on page 1 reaches the `nothing` row only when page 1 is
  also the last. A page that cannot be fetched or parsed makes THAT SOURCE `None` by the last row,
  exactly as a failed first page does — a half-read source is an unread one, and reading page 1
  while losing page 2 restores this plan's own bug with a page number attached. The classic source
  is one sub-resource document and has no pages to walk.
- **Aggregate the IDENTITIES, not the counts.** The answer is the UNION of the identity sets every
  source contributed. A set, so one `(context, producer)` named by both sources — the same
  requirement expressed through two mechanisms, or one rule written twice within a source — collapses
  to one identity on its own. Neither a sum nor a per-source maximum would do: summing demands
  records that will never exist, and a maximum silently merges the rulesets source's
  `(changes, app-A)` with the classic source's `(changes, app-B)` into one requirement when they are
  two, each needing its own producer to report.
- **Derive the multiplicity, absorbing `ANY`.** A name's multiplicity is the number of distinct
  PRODUCER-PINNED identities carrying it, or 1 when every identity carrying it is `(name, ANY)`. A
  producer-less requirement is satisfied by whatever record satisfies a pinned one beside it, so it
  adds no evidence and must add no count — `(changes, ANY)` beside `(changes, app-A)` is one record's
  worth of requirement, not two. Without that absorption the plan would hold a healthy unit for a
  merge GitHub allows, which `[key: required-wait]` counts as a population that must not exist.
- **`None` wins over any contribution.** Any source contributing `None` makes the whole answer
  `None` — an aggregate cannot be known from one operand, and a required context that exists only in
  the source that failed would otherwise be silently dropped, which is this plan's own bug restored.
  The one exception is the settling `403`: a repository whose plan cannot enforce checks at all
  requires nothing whatever the other source says, so that row wins over a `None` beside it.
- **`None` is not "nothing is required".** It means the answer could not be read, and
  `[key: unreadable-required]` decides what happens then.

## PR 1: Ask GitHub which checks the merge requires

**Items**:

- [ ] Add `fetch_required_checks(owner, name, branch, work_dir, *, timeout)` to
      `gh_review_watch.py`, returning a mapping of required context NAME to MULTIPLICITY, or `None`.
      Parameter shape and the `timeout` name follow `active_gates()`, its sibling in this module:
      both are reads about the REMOTE, made once per call rather than once per poll. How many HTTP
      reads this one makes is not a fixed number — which sources are read is
      `[key: required-source]`, and §Classification and aggregation requires each of them to be read
      to exhaustion. That section is also where a response is classified, where a payload becomes a
      multiplicity, and where the sources combine; it is normative and is not restated here.
- [ ] Ask about the PR's BASE branch, which `run_gh_review()` already carries as `base` (default
      `origin/main`). That value names a remote-tracking ref, and the endpoints take a branch name,
      so the remote prefix comes off before the call.
- [ ] Fetch it once per `run_gh_review()` call, beside the existing `active_gates()` call, which is
      asked once for the same reason. A ruleset does not change during a watch, and the watch polls
      until its stall budget expires.
- [ ] Resolve this scope's limits BEFORE that one-time fetch — the same
      `config_file.resolve_limits(scope, ...)` read against `log_workdir` the poll loop already makes
      — and pass `timeout=limits["gh_timeout_s"]` to it. Do NOT copy the adjacent `active_gates()`
      call, which passes the module-level `watch.GH_TIMEOUT` fallback: following it would leave the
      operator's configured `gh_timeout_s` inert for the calls this PR adds. `active_gates()` itself
      is not re-timed here — that is a deliverable of its own and this PR does not take it.
- [ ] Report the RESOLVED answer once per watch, beside the `GitHub gates active` line that
      already names what this run holds itself to: `gh-review: required checks -- ` followed by the
      required contexts, naming a multiplicity above 1 where the sources gave one, or `none` where
      the answer is a definite empty mapping. This is the line PR 4's runbook observes, so it is due
      on the readable NON-EMPTY answer, not only on failure.
- [ ] Report an unreadable answer per `[key: unreadable-required]` — once per watch, not per poll,
      and INSTEAD of the line above rather than beside it, so one watch emits exactly one of the
      two.
- [ ] Add a new `docs/ARCHITECTURE.md` section for what the watch now ASKS: the two sources
      §Measured inputs names, where the normative reading of a response lives, and the report an
      operator will see. The section takes the next free number at the end of the file rather than
      one pinned here, because other plans are adding sections concurrently. PR 4 extends it with
      what the watch DOES about the answer and PR 5 with what `skip` now means, so the three
      together keep one architecture authority rather than three.

**Design / cross-PR notes**: this PR changes no verdict. It asks the question and prints the answer;
the snapshot, `classify()` and the merge behave exactly as they do today. That is deliberate and it
is a deliverable on its own — a run that merges without ever knowing what its base branch required is
the run whose outcome someone later has to explain, and `active_gates()`'s own
`GitHub gates active` line is the established shape for saying it. What ACTS on the answer is PR 4,
and what the answer means for `gh_unresolved: skip` is PR 5.

The fetch is a REMOTE question, answered by the remote, in the same way `active_gates()` replaced a
scan of `.github/workflows/`. Nothing about the target repository's own files is read.

**Where the sibling's shape must NOT be copied: page flattening.** `active_gates()` reads its list
with `gh api ... --paginate --jq '{...}'` and parses the output with one `json.loads()`. A `--jq`
filter is applied per PAGE, so that shape emits one JSON document per page and a single parse of a
multi-page answer fails. §Classification and aggregation requires the rulesets source to be read to
exhaustion and its pages concatenated into ONE rule list before anything is classified, so this
fetch must aggregate the pages itself — `gh`'s own `--slurp` collects them into a single array, and
a per-page filter pipeline does not. A pagination failure is not a `raise` here either: by that same
section it makes the source `None`, which the fetch reports and falls back on.

`fetch_required_checks()` raising is NOT the design. `active_gates()` raises because a gate it cannot
ask about must never read as "not configured"; here the unreadable case is a value — `None` — because
`[key: unreadable-required]` decided that an unreadable answer falls back to today's behaviour with a
report rather than failing the watch. The two neighbours differ on purpose and the docstring says so.

Both watch paths pay this fetch, once per `run_gh_review()` call and no path excluded. How many
calls each path makes is enumerated once, in PR 4's §Design paragraph on how often the hold can be
paid; where each path's call sites sit is named there. What this PR adds to each of those calls is
one required-check fetch, whose own reads are §Classification and aggregation's.

The new fetch lands in `tests/test_ci_infra_failure.py`'s harness, which drives the real
`run_gh_review()` with `gh_review._shell.run` scripted and a generic `0, "", ""` fallback. An empty
body from a zero exit must therefore classify as unreadable by §Classification and aggregation's last
row rather than crash — that harness passing unchanged is part of this PR's acceptance.

No acceptance in this repository can observe the source read against a repository that actually
requires something. PR 4's §Acceptance beyond this repository states why once and carries the runbook
that closes it; this PR's own AC blocks prove stubbed behaviour only.

PR 2 declares `reasona/gh_review_watch.py` and `tests/test_gh_review_watch.py` as well, and its edge
to this PR is stated for that reason alone — PR 2 consumes nothing this PR introduces. Neither file
can be re-scoped away: `fetch_required_checks()` and `SNAPSHOT_QUERY` are both in that module because
both are the watch's own `gh` vocabulary.

**Tests (positive + negative)**: `gh` is stubbed, so every case is a scripted response.

- each non-empty payload shape the normative table names, normalized to the name-and-multiplicity
  that row states: a ruleset entry with and without `integration_id`; a classic body carrying
  `checks` with a real `app_id` and with a null one; a classic body carrying only the deprecated
  `contexts`; a classic body carrying BOTH, where `contexts` must not be read a second time beside
  `checks`
- the rulesets source spanning TWO pages whose ONLY `required_status_checks` rule sits on the
  SECOND → that context is in the aggregate at its multiplicity. Stopping at page 1 answers an empty
  mapping instead, which is the premature pass this whole plan exists to close, reached through the
  source rather than through the rollup
- a rulesets page AFTER the first that fails, or whose body does not parse → the aggregate is `None`
  and reported, never the partial answer page 1 carried (the negative case for exhaustion: a
  half-read source is an unread one)
- a rulesets answer spanning two pages where BOTH carry rules → every entry of both pages is in the
  flattened list, so an identity repeated across the page boundary still collapses to one and two
  distinct ones still count as two
- two requirements in ONE source naming the same context with DIFFERENT producers → that name at
  multiplicity 2; the same context twice with the SAME producer, and a repeated name in the
  deprecated `contexts` list → multiplicity 1, because a repeated identity is one requirement
  written twice (the negative case for the count)
- the rulesets source naming `(changes, app-A)` and the classic source naming `(changes, app-B)` →
  multiplicity 2, because two producer-pinned requirements across two mechanisms are two
  requirements; the SAME `(changes, app-A)` from both sources → multiplicity 1, since identities are
  a set and one requirement expressed twice collapses (the cross-source pair, which a per-source
  maximum would answer 1 for both)
- a producer-less requirement beside a producer-pinned one for the same name, in one source and
  across two → multiplicity 1, not 2: `ANY` is absorbed, so a healthy unit is never held for a merge
  GitHub would allow; a producer-less requirement with NO pinned identity beside it → multiplicity 1
- both sources readable and non-empty with DIFFERENT contexts → both names
- the MEASURED source pair, stubbed: the rulesets source returns the `changes` ruleset recorded in
  §Measured inputs and the classic source returns `404 Branch not protected` → the aggregate is
  exactly `changes` at multiplicity 1 and never `None`. This is the combination the whole feature is
  released on, and a `404` misclassified as unreadable would make the aggregate `None` and leave the
  feature inert while every AC in this plan still passes
- each row of the normative table that contributes nothing, on its own and together: the rulesets
  source `200 []`, the classic source `404 Branch not protected` → an empty mapping, never `None`, so
  a repository that genuinely requires nothing is never reported as unreadable
- one source unreadable and the other readable and non-empty → `None`, reported (the aggregate cannot
  be known from one operand); one source unreadable and the other returning the settling `403` → an
  empty mapping, not `None`, and no report
- a `403` naming the feature as unavailable from both → an EMPTY mapping, so no report is due
- a readable, non-empty answer → `gh-review: required checks -- changes` appears exactly ONCE
  in a watch that polls many times; a definite empty mapping → the same line naming `none`, also
  once; and neither line appears beside the unreadable report, which replaces them
- the fetch returns `None` → one report and nothing else changes, exercised through `run_gh_review()`
  rather than only at the fetch, and the report fires ONCE for a watch that polls many times
- a scope whose resolved `gh_timeout_s` is NOT the module default → that value, not
  `watch.GH_TIMEOUT`, is what reaches the new fetch
- a `base` of `origin/main` reaches both endpoints as the branch `main`
- a watch whose required answer is non-empty still reaches exactly the outcomes it reaches today (the
  negative case: this PR is observation only, and nothing in `classify()` or the merge path moves)
- `tests/test_ci_infra_failure.py`'s harness, whose `_shell.run` answers the new call with an empty
  body and a zero exit, still reaches the same outcomes it asserts today

**Rollback**: Revert the commit. Nothing consumes the returned mapping — its consumer arrives with
PR 4 — so the revert removes the required-check fetch from every `run_gh_review()` call, along with
the one report line, and leaves no persisted state behind.

## PR 2: Record what each check says about being required

**Items**:

- [ ] Extend `SNAPSHOT_QUERY`'s rollup selection with `isRequired(pullRequestNumber: $number)` on
      BOTH `CheckRun` and `StatusContext`, and with `checkSuite { app { databaseId } }` on
      `CheckRun` — §The satisfaction test is why each is needed, and §Measured inputs read the two
      together in one query that cost what the snapshot already cost and needed no new variable. The
      app id is NOT a local `(context, integration_id)` match against the requirement — `isRequired`
      answers that — it is the only thing that tells two records of one name apart.
- [ ] Have `parse_ci()` record what it already iterates as `ci["contexts"]` — one entry per context
      carrying its name, its `isRequired` answer under `required`, whether it satisfies the merge
      under `ok`, and its producer identity under `producer`. For a `CheckRun` the name is `name` and
      the producer is `checkSuite.app.databaseId`; for a `StatusContext` the name is `context` and
      the producer is `None`, so a legacy status is recorded exactly as readily as a check run. `ok`
      is §The satisfaction test's enumeration for that record's own type, which is normative and is
      not restated here.
- [ ] Record `producer` as `None` for any record that names no app — every `StatusContext`, and a
      `CheckRun` whose check suite carries no app. The key is ALWAYS present, unlike `required`,
      because §The satisfaction test's distinct-producer count needs a value to key on and `None` is
      the value that means "cannot be told apart".
- [ ] Record NO `required` key at all for a node that carries no `isRequired` — absence of the answer
      is not a negative answer, and PR 4's satisfaction test needs the two distinguishable. A
      hand-built double and a snapshot stored before this PR both arrive that way.
- [ ] Leave `parse_ci()`'s SIGNATURE and its existing keys alone, which AC-2-3 pins. `ci["state"]`,
      `failing_checks`, `failing_details`, `pending_checks` and `head_sha` are derived exactly as
      they are today from exactly the contexts the snapshot already carried.

**Design / cross-PR notes**: this PR adds a per-record fact and moves no verdict. It does not change
WHICH contexts the snapshot sees — that is PR 3 — so no passage about the first-100 window becomes
false here, and none is touched. `ci["contexts"]` has no reader until PR 4.

The two new fields answer two different questions and neither replaces the other. WHICH records are
required is `isRequired`'s answer, never a local `(context, integration_id)` match: GitHub has
already performed that match and publishes the verdict per record, and §Measured inputs measures it
answering exactly that — four records from one app and one `true`. A local match could not be
performed at all for a `StatusContext`, which carries no app identity in this API, so the local rule
would charge a healthy unit PR 4's whole hold on every watch for as long as the repository stayed
configured that way. The app id answers the other question — whether two records carrying one name
are two producers' evidence or one producer's, which no boolean can say — and §The satisfaction test
is where that rule lives.

This PR shares `reasona/gh_review_watch.py` and `tests/test_gh_review_watch.py` with PR 1 and cannot
avoid either. The `depends_on` edge on PR 1 is that shared-file serialization stated explicitly
rather than left to reasona's implicit ordering; it is NOT a contract prerequisite, and this PR reads
nothing PR 1 introduces.

**Tests (positive + negative)**: `gh` is stubbed, so every case is a scripted response.

- a `CheckRun` node reading `isRequired` true, one reading false, and one carrying NO `isRequired`
  key → three `ci["contexts"]` entries, the third with no `required` key at all (the negative case
  for the absent answer, which PR 4's satisfaction test must be able to tell from `false`)
- a `StatusContext` node → its `context` becomes the entry's name, its `state` decides `ok`, and its
  `producer` is `None`
- a `CheckRun` whose check suite names an app → that app's `databaseId` is the entry's `producer`;
  one whose check suite is absent or names no app → `producer` is `None`, present as a key either
  way (the negative case for the fallback PR 4 counts on)
- EVERY conclusion in §The satisfaction test's enumeration, each on a COMPLETED `CheckRun`:
  `SUCCESS`, `NEUTRAL` and `SKIPPED` → `ok` true; `FAILURE`, `TIMED_OUT`, `CANCELLED`,
  `ACTION_REQUIRED`, `STARTUP_FAILURE` and `STALE` → `ok` false. A `NEUTRAL` or `SKIPPED` read as
  false is what would synthesise PR 4's whole hold against a requirement GitHub has already
  discharged
- a `CheckRun` that has NOT completed, whatever its conclusion field says → `ok` false, so `ok` is
  never "did not fail"
- every `StatusContext` state: `SUCCESS` → `ok` true; `EXPECTED`, `PENDING`, `ERROR` and `FAILURE` →
  `ok` false
- a conclusion, and separately a state, in NEITHER column — a value GitHub has not published yet →
  `ok` false, which is the conservative direction the enumeration's own note states
- a `SKIPPED` and a `STALE` `CheckRun` → `ok` true and `ok` false respectively, and NEITHER appears
  in `failing_checks` or `pending_checks`, which is where they sit today (the negative case for the
  two sets being different questions)
- a required-looking name appearing in `ci["contexts"]` does NOT change `ci["state"]`,
  `failing_checks`, `failing_details`, `pending_checks` or `head_sha`, and a rollup that reads
  `passing`, `failing`, `pending` or `unknown` today still reads the same (the negative case: this PR
  adds a key and moves no verdict)
- a snapshot whose rollup carries no contexts at all → `ci["contexts"]` is empty and every existing
  key is what it is today

**Rollback**: Revert the commit. `ci["contexts"]` disappears with the reader PR 4 has not yet added,
the query returns to the selection it has today, `parse_ci()`'s signature and existing keys were
never touched, and no persisted state is left behind.

## PR 3: Walk the contexts connection to exhaustion

**Items**:

- [ ] Add `pageInfo { hasNextPage, endCursor }` to the rollup's `contexts` connection in
      `SNAPSHOT_QUERY` and a `MORE_CONTEXTS_QUERY` beside `MORE_COMMENTS_QUERY` and
      `MORE_REVIEWS_QUERY`, then PAGINATE that connection in `fetch_snapshot_raw()` the way
      `comments` and `reviews` already are. `MORE_CONTEXTS_QUERY` selects the SAME node fields as
      `SNAPSHOT_QUERY`'s rollup selection, `isRequired` and the check suite's app id included: a
      later-page record missing either reads as unevaluable or as an unidentified producer, which
      weakens PR 4's satisfaction test on exactly the pages this walk exists to reach.
- [ ] GENERALIZE `_paginate()` with a connection-extractor rather than copying it. It extracts
      `pullRequest.<kind>` today, and this connection sits under
      `commits.nodes[].commit.statusCheckRollup`; its 50-page cap and its `FetchError` behaviour stay
      as they are. Write the walked nodes AND the walk's final `pageInfo` back onto the connection —
      the `pageInfo` is what the truncation rule below reads, and `comments`/`reviews` discard theirs
      today.
- [ ] Have `parse_ci()` record `ci["contexts_truncated"]`, true when and only when the walked
      connection's FINAL `pageInfo.hasNextPage` is still true: the page cap was reached and contexts
      remain unread. A full 100-node page whose `hasNextPage` is false is EXHAUSTED, not truncated.
      Inferring truncation from a page LENGTH of 100 instead misreads the exactly-100 repository as
      unknowable and silently disables PR 4's whole consultation for it, which is the same shape of
      bug the plan exists to remove. A snapshot carrying no `pageInfo` at all — a hand-built double,
      a snapshot stored before this PR — reads as not truncated.
- [ ] OWN the verdict change this walk produces, rather than claiming there is none. `parse_ci()`
      builds `failing_checks` from every context it is given, and `apply_skips()` forces `passing`
      only when EVERY name in that list was explicitly skipped. A failing check that used to sit
      beyond the first page was invisible to both, so the skip override could force `passing` past
      it; after this PR it is visible, it lands in `failing_checks`, and the override correctly
      declines. The same walk also lengthens `pending_checks` and `failing_details` for the same
      reason. This is a fix — the override was masking a failure nobody named — and it is the one
      behavioural change this PR makes.
- [ ] Correct, in this same commit and per §Why a falsified passage is corrected in the same commit,
      the passages this change falsifies:
  - `apply_skips()`'s docstring in `gh_review.py`, and the matching passage in
    `docs/ARCHITECTURE.md` §"An external check that never answers, and who decides what that means",
    both of which say the snapshot sees only the first-100 window and that a failing check outside it
    is masked. After this PR the walk covers the whole connection, and the caveat holds only for the
    residue `ci["contexts_truncated"]` marks — the pages beyond `_paginate()`'s cap.
  - `parse_ci()`'s "`rollup.state` is authoritative -- GitHub aggregates ALL contexts, not just the
    first-100 window" docstring, whose parenthetical about the window no longer describes what this
    function sees.

**Design / cross-PR notes**: **presence is required only where absence means something.**
`parse_ci()`'s docstring is right that `rollup.state` aggregates ALL contexts, and that is why the
rollup is trusted rather than distrusted. This PR narrows what the snapshot cannot see rather than
working around it: the contexts connection is walked to exhaustion, exactly as `comments` and
`reviews` already are, so a context anywhere in it is seen. Truncation survives only as the residue
beyond `_paginate()`'s page cap. Reading a FULL page as truncation instead would place every
repository with exactly 100 contexts, and every one whose last page happens to fill, permanently
outside the check PR 4 exists to perform — the plan's own bug, restored on a boundary nobody would
think to look at.

That walk is paid PER POLL. `take_snapshot()` runs every poll, so a PR carrying more than one page of
contexts pays one extra `gh api graphql` round trip per additional page, on every poll of the watch,
where today it pays none — the same cost `comments` and `reviews` have always paid for the same
reason. It is zero under one page, which is most repositories, and it is not eligible for the
once-per-call treatment PR 1's fetch gets: a ruleset does not change during a watch, and the rollup is
the very thing being re-read.

**The walk reads one commit's connection, and the head can move under it.** `SNAPSHOT_QUERY` selects
`commits(last: 1)`, so `MORE_CONTEXTS_QUERY` re-reads that connection per page and a push landing
mid-walk makes later pages describe a DIFFERENT commit than the first. The nodes then mix two heads
and `contexts_truncated` describes whichever one the last page came from. The walk is not made
transactional for this: the snapshot's own `head_sha` comes from the first page's commit, and
`_awaiting_verdict_for_push()` — the one guard in the tree that reads it, whose case 1 holds any
snapshot on an older head — already treats such a snapshot as no verdict at all, so the next poll
re-reads the whole connection from the new head. One consequence of the mixing belongs with it, and
one does not.
§The satisfaction test counts DISTINCT producers, so ONE producer whose record appears on a page
from the old commit and again on a page from the new one collapses to one either way — the mixing
cannot manufacture a second producer's evidence out of one producer's. What survives is narrower: a
name at multiplicity 2 whose two producers reported on two DIFFERENT commits reads as satisfied
across the seam. Reaching that needs more than a page of contexts AND a push landing inside the
walk, and the outcome is the direction `[key: required-wait]` already prices as cheap — the hold
releases early, the merge is attempted, and `is_merge_race_failure()` catches the refusal. The
boundary is stated so the next reader does not take the mixing for something this PR overlooked.

The `depends_on` edge on PR 2 is a contract prerequisite as well as a shared-file one:
`ci["contexts_truncated"]` is meaningful only beside the per-record entries PR 2 defines, and the
truncation rule is stated in terms of a walk that PR 2 does not perform. This PR also shares files
with PR 1 and carries no direct edge to it, because the chain PR 1 → PR 2 → PR 3 already serializes
that pair; the same holds for every other shared-file pair in this plan, none of which relies on
reasona's implicit ordering.

**Tests (positive + negative)**: `gh` is stubbed, so every case is a scripted response.

- the contexts connection spanning two pages → every node of both pages is in `ci["contexts"]`, which
  the unpaginated query could not produce
- a record on the SECOND page carrying `isRequired` and an app id → its entry has the same
  `required` and `producer` values a first-page record would (the negative case for a
  `MORE_CONTEXTS_QUERY` that selected fewer fields: the entry would still be there and would still
  be wrong)
- EXACTLY 100 nodes on one page whose `hasNextPage` is FALSE → `contexts_truncated` false: an
  exhausted page is not a truncated one, and reading a page length of 100 as truncation is what would
  silently disable PR 4's consultation for every repository sitting on that boundary
- a walk that hits `_paginate()`'s 50-page cap with `hasNextPage` still true → `contexts_truncated`
  true, and the final `pageInfo` written back onto the connection is the walk's own last one
- a snapshot carrying no `pageInfo` at all → `contexts_truncated` false, which is what keeps every
  hand-built double in the existing suite behaving as it does today
- a FAILING check on the second page, not named in `skipped_checks` → it is in `failing_checks` and
  `apply_skips()` does NOT force `passing`, where before this PR the same snapshot was forced green
  (the positive case for the verdict change this PR owns)
- every failing check across BOTH pages named in `skipped_checks` → `apply_skips()` still forces
  `passing` and the watch still terminates (the negative case: the escape hatch keeps working, it is
  simply told the truth about what it is covering)
- a PENDING check on the second page → it is in `pending_checks`, and the rollup state it belongs to
  is unchanged
- a contexts page whose fetch fails → `FetchError`, exactly as a failed `comments` or `reviews` page
  raises today (the negative case for the generalized `_paginate()`: its error behaviour did not move)
- `comments` and `reviews` still paginate exactly as they do today through the generalized
  `_paginate()`, including their own cap and error cases
- a second page whose commit differs from the first page's → the snapshot's `head_sha` is the first
  page's, so the existing stale-head guards see it as one snapshot on that head (the boundary case
  for the head moving mid-walk)

**Rollback**: Revert the commit. The query returns to one unpaginated page, `ci["contexts_truncated"]`
disappears, `ci["contexts"]` narrows back to the first page PR 2 records, and `apply_skips()` returns
to masking a failure beyond that page — the behaviour it has today. `parse_ci()`'s signature and
existing keys are untouched throughout, and no persisted state is left behind.

## PR 4: Hold the watch for a required check with no record

**Items**:

- [ ] Add `apply_required(snap, required)` to `gh_review_watch.py`, in the shape `apply_skips()`
      already establishes for a snapshot post-processor the watch loop owns. It records
      `ci["required"]` — the contract PR 5 consumes, present on every snapshot including the `None`
      and empty cases — and, when a required name is not satisfied, rewrites a `passing` state to
      `pending`, names those contexts in `ci["required_missing"]`, and sets
      `ci["required_hold"] = True`. It returns a snapshot rather than mutating the one it was given,
      as `apply_skips()` does, so a caller can evaluate the same snapshot against more than one
      answer.
- [ ] Decide satisfaction by §The satisfaction test and by nothing beside it. That section is
      normative and is not restated here; `apply_required()` implements it against the per-record
      `required`/`ok` entries PR 2 puts on the snapshot.
- [ ] Pin `ci["required_hold"]` as the marker for a SYNTHETIC `pending` — one this function created
      out of an otherwise-passing rollup — and set it, with `ci["required_missing"]`, only on that
      rewrite. A rollup that already reads `pending` or `failing` gets `ci["required"]` and nothing
      else. Without that distinction the bounded release below reads `ci["required_missing"]` on a
      snapshot whose `pending` came from a real unfinished check, or whose `failing` came from a real
      red one, and turns a genuine record into `passing` — a false green manufactured by the very
      machinery meant to close one.
- [ ] Pin the three cases where `apply_required()` must NOT rewrite the state: `ci["contexts_truncated"]`
      is true, so absence from a walk that could not be exhausted is not evidence of absence — the
      page-cap residue PR 3 defines, not every full page; the snapshot carries no `ci["contexts"]`
      key at all — a hand-built double or a stored snapshot, where presence cannot be evaluated; and
      a record carrying no `required` key, which is a snapshot taken before PR 2 and cannot be put
      through the satisfaction test. All three leave `rollup.state` authoritative exactly as it is
      today.
- [ ] Pass PR 1's one-time required mapping to `apply_required()` in `run_gh_review()`, called
      immediately after `apply_skips()`, so a state the skip override forced to `passing` still has
      to account for what the merge requires.
- [ ] **Define how the hold ends here, and only here.** A synthetic hold has exactly three exits and
      only ONE of them is a release. `[key: required-wait]` names the hold's own bound and its blast
      radius, and nothing else in this plan states either. Every other mention of the hold in this
      plan refers to this Item. The three exits, and what each leaves behind:
  - RECORD APPEARANCE — a record now exists for every awaited context, so there is nothing left to
    synthesise. This is NOT a release and rewrites no state: the snapshot keeps whatever it says
    itself, `pending` from the real unfinished record or `passing` once §The satisfaction test is
    met, and the ordinary pending path takes over under the stall budget. One end line, naming
    record appearance and the contexts it appeared for.
  - THE HOLD'S OWN BOUND is spent — the state is rewritten back to `passing`, `classify()` proceeds
    and the merge is attempted, so a required check that never runs costs one bounded wait rather
    than a blocked unit. One end line, naming that bound.
  - THE WATCH'S STALL BUDGET is spent first — the watch itself ends. `run_gh_review()`'s stall
    branch returns `passed=False` when `reached_terminal` is False and `run_final_stage()` turns
    that into `_blocked()` before any merge is attempted. No end line of the hold's own: the watch's
    stall report is what says what happened.
- [ ] Implement the bounded release in `run_gh_review()` as its own step reading `ci["required_hold"]`
      — the marker set only where an otherwise-passing rollup became a synthetic `pending`. Never
      `ci["required_missing"]` alone and never a bare `ci["state"] == "pending"`, both of which a
      genuine unfinished check also produces. Not inside `apply_required()` either, which takes no
      clock and stays a pure snapshot transform. The record-appearance exit needs no step of its own:
      once a record exists the snapshot is no longer an otherwise-passing rollup, `apply_required()`
      sets no `required_hold`, and this step simply does not fire. The stall-budget exit is not
      optional either — it is `run_gh_review()`'s existing stall branch, unchanged by this PR.
- [ ] Report the hold once when it starts and once when it ends, through `console.report()`, in the
      shape PR 1's `required checks --` line already establishes: the start line names the contexts
      being waited on (`ci["required_missing"]`), and the end line names WHICH of the exits above
      ended it. Exactly one start line and at most one end line per hold, however many polls it
      spans — the stall-budget exit is the one that emits none, because the watch's own stall report
      already says what happened. Without these lines the only operator-visible trace is the generic
      `gh-review: state changed -- ci=pending`, and PR 4's runbook step "the post-push watch reports
      a `pending` state on the empty rollup" cannot be confirmed from the log alone.
- [ ] Count the RECORD-APPEARANCE exit as PROGRESS in `_progress_signature()` (`gh_review.py`). It
      fingerprints `ci["state"]` and `ci["head_sha"]` among the other signals, so that exit — a
      synthetic required-missing `pending` becoming a REAL check record that is also `pending`, on
      an unchanged head — reads as two identical polls and never resets `last_progress`. A check
      that appears late would then be timed against a stall interval that started before it existed.
      Add `ci.get("required_hold")` and the identity of `ci["required_missing"]` to the signature, so
      record creation on the same head counts as progress before the ordinary pending path takes
      over.
- [ ] Time the hold from the first poll that observed the CURRENT head, and RE-SEED that timestamp
      whenever the observed `head_sha` changes — not only where `last_pushed_sha` moves, which is the
      only place it is reset today. `head_first_seen_at` is seeded today only under the
      `last_pushed_sha` match, so widening it without the re-seed starts the clock on whatever head
      the first poll saw — including the OLDER head `_awaiting_verdict_for_push()` case 1 is holding
      for — and `settle_elapsed` then reads as already spent the moment the pushed head appears, which
      releases case 2's ambiguous `passing` immediately. `_settle_window_exhausted()`'s own docstring
      names that early release as the vacuous-green false pass the guard exists to close. With the
      re-seed the clock starts where it starts today for case 2 and additionally exists on a head no
      push of this run produced, which is the only reason to widen it.
- [ ] Correct every passage this change falsifies, in this same commit and per §Why a falsified
      passage is corrected in the same commit — the enumeration below is what the dev works from:
  - `gh_review.py`'s module docstring, whose "CI's own `gh_review_watch.parse_ci()` already treats
    'no CI configured' as passing" is now conditional on nothing being required.
  - the same module docstring's §"Matching the SHA is necessary but not sufficient", whose
    parenthetical "(`failing`/`pending` IS real; no rollup ever produces those)" is the second place
    in the tree that makes the claim the next bullet names — and after this PR a synthetic `pending`
    from `apply_required()` reaches that very function, so both copies are false.
  - `_awaiting_verdict_for_push()`'s case 2 comment, which states that "`failing`/`pending` are NOT
    held here -- no rollup ever produces either from the no-workflow-yet shape". After this PR that
    shape does produce `pending`, held by this PR's own bound rather than by that function's window,
    and the comment must say which hold covers it.
  - `classify()`'s `configured` passage in `gh_review_watch.py`, which cites the
    "`rollup_state is None and not contexts`" fallback as the whole rule.
  - `parse_ci()`'s "`rollup.state` is authoritative" docstring, which PR 3 already narrowed to what
    the walk now covers and which must now also say that the rollup cannot report a check with no
    record at all.
  - the comment above `MERGE_RACE_MARKERS` in `final_phase.py`. `722c93c`'s commit body calls its own
    change "the symptom, not the cause", which reads as a note to delete it once the cause is fixed;
    after this PR that reading is wrong, and the comment should say why.
- [ ] Amend `docs/ARCHITECTURE.md` §3.107 and extend the section PR 1 added. §3.107 states the
      present-versus-required split as a standing property of the watch, and this PR removes it. The
      extension states what the watch now DOES with the required mapping: the synthetic `pending`,
      its bound, its release, and the operator lines above.
- [ ] Write the external-validation runbook into that same `docs/ARCHITECTURE.md` section, as the
      commands an operator runs against `target-repo` on its `main` branch and what each
      must show. Both reads are `gh api` against the sources §Measured inputs names, spelled out
      there once and not again here:
  - FIRST, prove the run about to be observed is executing THIS revision. reasona is an installed
    package operating against a target repository (§0.1), so a `target-repo` run can be
    driven by an older build and observe nothing while looking like a clean result. Reinstall from a
    checkout synced to the merged trunk (`docs/INSTALL.md` §0's `uv pip install -e .`), then confirm
    the module the interpreter actually loads carries this PR's code:
    `python -c "from reasona import gh_review_watch as w; print(w.__file__); assert hasattr(w, 'apply_required')"`.
    That assertion is a post-condition rather than a version pin: it fails on any build predating
    this PR and needs no edit when the version number moves.
  - the rulesets source names `changes` as required.
  - a PERMISSION probe, not a second source: the same token gets a readable answer from the classic
    source rather than a refusal it cannot classify. The classic endpoint is admin-gated, and an
    unreadable source makes the whole answer `None`, so a run without that right would leave the
    consultation inert while still looking configured.
  - the run log carries `gh-review: required checks --` naming `changes`, and then the hold's own
    start line naming the context it is waiting for.
  - the post-push watch reports a `pending` state on the empty rollup instead of terminating, and
    the hold's end line names which of the exits above ended it — on a healthy run that is record
    appearance, since `changes` does report.
  - `[key: external-validation]` decides who runs this, when, and what happens if it fails.

**Design / cross-PR notes**: the wait stays BOUNDED, and on its own bound it ends in a merge attempt
— and that is a property this PR has to actively preserve, not one it inherits. `run_gh_review()`'s stall
branch returns `passed=False` whenever `reached_terminal` is False, and `run_final_stage()` turns
that straight into `_blocked()` BEFORE `await_merge_readiness()` and before `squash_merge()`. So a
`pending` that never resolves does not fall through to the merge; it blocks the unit at the watch. A
required check that never runs — a path-filtered workflow, a disabled integration — must not be able
to do that, which is why one of the three exits above is a RELEASE. Released, the state is `passing`
again, classification reaches `terminal`, and the merge is attempted with `await_merge_readiness()`
and `is_merge_race_failure()` behind it exactly as today.

Which of the two bounded exits a never-reporting check reaches is whichever elapses FIRST, and the
plan does not promise it is always the release. The stall budget is a NO-PROGRESS budget resolved per
scope (`gh_review_max_wait_s`), so an operator who sets it shorter than the hold's own bound gets the
stall exit instead: `passed=False`, and the unit blocks at the watch exactly as it does today for any
other pending that never resolves. That is the pre-existing contract for a stalled watch rather than
something this PR adds, and it is why the stall-budget exit is stated as an exit rather than as a
guarantee the hold overrides.

**Why the hold needs a bound of its own, and what this PR therefore buys.** §The post-push settle
window states why that window cannot serve as this bound and why a longer wait needs evidence; the
argument is not repeated here. What the required mapping supplies is exactly that evidence: a named
check IS required, so continuing to wait for it is justified where waiting on a bare empty rollup was
not. `[key: required-wait]` decides the length. Once GitHub has created the check, the rollup carries
a real pending context and the ordinary pending path takes over under the stall budget, as it does
for any other unfinished check — that is the record-appearance exit above, and it is why the new
bound covers only the window in which no record exists.

The table below is exhaustive for the layers that remain bounded after this PR, and all of them are
permanent. Each cell names WHERE its bound is defined rather than restating the rule:

| Layer | Question it asks | Bounded by |
|---|---|---|
| the watch (this PR) | have the required checks reported? | the hold's own Items above, PER WATCH; then the ordinary stall budget once records exist |
| `await_merge_readiness()` | will GitHub merge this right now? | `merge_readiness_wait_s` |
| `is_merge_race_failure()` | the merge was refused — try another round? | `final_phase_rounds` |

**How often the hold can be paid.** EVERY `run_gh_review()` call can pay it, and this plan states no
maximum for a run, because the call sites are loop-scoped and conditional rather than fixed. On the
unit path, `final_phase.run_final_stage()` makes one watch before its round loop and a further watch
inside that loop only on a round whose pre-merge push actually moved the remote head. On the
document path, `ship_plan.run_ship_plan()` makes one watch after PR creation, one inside its
up-to-date gate loop on every attempt that syncs the base in, and one after its pre-merge push when
that push moved the remote head; the retry behind that path is `_squash_merge_with_race_retry()`'s
own bounded loop rather than `final_phase_rounds`. Counting those sites into a per-run total would
be a number this plan could not keep true — both loops re-resolve their own caps every iteration,
and a conditional site is paid on some rounds and not others. So the wait cost `[key: required-wait]`
prices is the cost of ONE invocation, paid independently by each: the bound is per watch, and how
many watches there are is the caller's loop's business. Nothing in `ship_plan.py` or `final_phase.py`
is edited for the frequency; both paths inherit the hold the same way PR 5's refusal is inherited.

**What this PR does NOT take.** `strict_required_status_checks_policy: true` in the measured ruleset
requires the head to be up to date with the base. That is a separate refusal, already covered by
`not up to date` in `MERGE_RACE_MARKERS` and by the base sync a re-entered round performs. The same
holds for every other rule that produces `BLOCKED` and a merge refusal without producing a check
record — a required review, a required deployment, a merge queue: this PR consults required STATUS
CHECKS only, and those conditions stay owned by `await_merge_readiness()` and
`is_merge_race_failure()` exactly as they are today. Named here so the next reader does not take any
of them for something this PR overlooked.

**The seam that leaves the existing suite alone.** `apply_required()` is a post-processor, not a new
`parse_ci()` parameter, because `take_snapshot()` is monkeypatched by doubles across
`tests/test_gh_review.py` that accept exactly `(owner, name, pr, work_dir, gh_timeout=None)`. A new
keyword threaded through that call would break every one of them, and a default on `parse_ci()` would
not protect them. Post-processing the returned snapshot instead is the same shape `apply_skips()`
already uses for information the watch loop owns rather than the fetch, and it leaves `parse_ci()`'s
signature untouched — which PR 2's AC-2-3 pins, so the seam cannot quietly close later.

**No kill-switch axis.** Every neighbouring behavioural axis in this codebase is a `config_file.py`
key, and a switch that turns the required-check consultation off was considered. It is not taken: a
config axis is a deliverable of its own, and the failure mode it would insure against — a required
check that never reports holding the unit forever — is already closed by the bounded-release exit
above, which degrades to today's behaviour without an operator having to intervene.

All three `depends_on` edges are contract prerequisites. The required mapping comes from PR 1's
`fetch_required_checks()`; the satisfaction test reads the per-record `required` key PR 2 adds, and
without it every snapshot falls into the unevaluable case and this PR is inert; the truncation rule
reads the `ci["contexts_truncated"]` PR 3 defines, and without the walk a required context beyond the
first page would read as absent. PR 2's edge is stated even though PR 3 already implies it, because
this PR consumes both contracts directly.

**Tests (positive + negative)**: `gh` is stubbed, so every case is a scripted response.

- required contexts present, rollup empty → `pending` from `apply_required()`, and `classify()` does
  not return `terminal` on that snapshot
- the same shape driven through `run_gh_review()` with a `last_pushed_sha` seeded: the watch is STILL
  polling after `POST_PUSH_SETTLE_SECONDS` has elapsed on the head, where today it returns at that
  instant — this is the assertion that the PR changed an outcome rather than a label
- the same run once the hold's own bound is spent → the state returns to `passing`, `classify()`
  returns `terminal`, and `run_gh_review()` returns `passed=True` rather than the stall branch's
  timeout, so the merge is still attempted
- an OLDER head observed on the first poll and the pushed head on a later one → the hold, and case
  2's own window, are measured from the pushed head's first sighting, not from the older head's; a
  snapshot arriving one poll after the pushed head first appeared is still held (the negative case
  for the re-seed: without it the window reads as spent immediately and the ambiguous `passing` is
  released early, which is the vacuous-green false pass `_settle_window_exhausted()` exists to close)
- no required contexts, rollup empty → `passing` (the negative case: a repository with no CI is
  unaffected, and this is the branch the whole existing suite depends on)
- required contexts present and every one satisfied → `passing`
- a required name at multiplicity 2 with ONE satisfying record → not `passing`; with two satisfying
  records from DIFFERENT producers → `passing` (the cardinality case: two same-named requirements
  from different producers need two reports, and one report cannot stand for both)
- the same name at multiplicity 2 with TWO satisfying records carrying the SAME `producer` → NOT
  `passing`, and still naming that context in `ci["required_missing"]`. This is the negative case the
  whole producer key exists for: one producer reporting twice — a re-run, a second suite — is one
  producer's evidence, and counting rows would let it discharge a requirement whose second producer
  has never reported at all
- the same name at multiplicity 2 with two satisfying records whose `producer` is `None` on both →
  NOT `passing`: unidentified records collapse to one, which is the conservative fallback and the
  one healthy-unit population §The satisfaction test names as paying the bound
- rollup `SUCCESS`, a short context list, a required context absent from it → not `passing`
- rollup `SUCCESS`, EXACTLY 100 contexts whose walk was exhausted, the required context absent from
  all of them → NOT `passing`: PR 3 marks that walk untruncated, and treating it as truncated here
  would silently disable this consultation for every repository sitting on that boundary
- rollup `SUCCESS`, the required context on the SECOND page PR 3's walk reached → `passing` (the
  positive multi-page case, which the unpaginated query could not answer)
- rollup `SUCCESS`, `ci["contexts_truncated"]` true and the required context absent from every page
  read → still `passing`: absence under genuine truncation is not absence (the negative case for the
  rule above)
- a required context whose record reads `required` true and succeeded → `passing`; the same NAME
  on a record reading `required` false → not `passing`, which is the impostor case; the same NAME
  on a record reading `required` true that has NOT succeeded → not `passing` either; and a record
  carrying NO `required` key at all → state untouched, the unevaluable case a snapshot stored
  before PR 2 produces
- a required record whose conclusion is `NEUTRAL`, and one whose conclusion is `SKIPPED` → `passing`
  and NO hold on either, because §The satisfaction test puts both in `ok`'s true column and GitHub
  merges on them; a required record COMPLETED with a conclusion outside that column → held. Without
  the first half, every repository whose required workflow ends in a skip pays the hold's full bound
  on a merge GitHub was already willing to make
- a rollup already `pending` (a real record exists and has not finished), and separately one already
  `failing`, each with a required context still unmatched → `ci["required"]` recorded, NO
  `required_hold`, state untouched; the release step therefore never rewrites either to `passing`
  (the negative case that keeps a genuine pending and a genuine red required check out of the bounded
  release)
- a synthetic hold on one poll and a REAL `pending` record for the same required context on the next,
  same head → `_progress_signature()` differs across the two polls, so the stall clock resets when
  the record appears instead of continuing to run against an interval that started before it existed
- a watch that enters a hold and leaves it by RECORD APPEARANCE → exactly one start line naming the
  awaited contexts and exactly one end line naming that exit, however many polls the hold spanned,
  and the state after it is the snapshot's own rather than a rewritten `passing`
- a watch that enters a hold and leaves it by the HOLD'S OWN BOUND → one start line and one end line
  naming that bound, and the state is rewritten to `passing`
- a watch whose hold is cut short by the STALL BUDGET → the start line, no end line of the hold's,
  and `run_gh_review()` returns `passed=False` through its ordinary stall branch; a watch that never
  holds emits neither line (the negative cases for the operator lines)
- the fetch returned `None` → `ci["required"]` is `None`, no hold is ever synthesised, and the watch
  reaches today's outcomes; an empty mapping → the same, so only positive evidence can hold a watch
- a snapshot with no `ci["contexts"]` key → state untouched, which is what keeps every hand-built
  double in the existing suite behaving as it does today
- `tests/test_ci_infra_failure.py`'s harness still reaches the same outcomes it asserts today

**Acceptance beyond this repository**: `<reasona-owner>/reasona` has no ruleset and its rulesets
source returns `403`, so every test in this plan runs on a stub and the AC blocks can only prove
stubbed behaviour. That is the exact condition under which `141bc3a` shipped a regression that broke
every unit merge —
its test stubbed `_run` and inspected the command line, and nothing observed what the real `gh` did.
The runbook Items above name the commands and the evidence; `[key: external-validation]` names who
runs them, whether this plan merges before or after, and what happens if the observation fails.

**Rollback**: Revert the commit. PR 1's report and PR 2/PR 3's snapshot keys stay and simply have no
reader again, `parse_ci()`'s signature and existing keys were never touched, and the watch returns to
accepting an empty rollup as `passing`. No persisted state is left behind.

## PR 5: Refuse to skip a required check

**Items**:

- [ ] Add `required_among(ci, names)` to `gh_review.py`, returning those of `names` the snapshot's
      `ci["required"]` mapping names as required, in the order given. Multiplicity does not enter
      here: one required producer is enough to make the check unskippable, so this is a plain
      membership test on the mapping's keys. An absent key, `None` (the answer was unreadable) and an
      empty mapping all return `[]` — none of the three is positive evidence that a check is
      required, and only positive evidence may block a run.
- [ ] Consult it in `run_gh_review()`'s `gh_unresolved == "skip"` branch, before any name is appended
      to `skipped_checks`. A required name there means the operator's escape hatch has been aimed at
      a check reasona cannot merge past, which is what `[key: skipped-required]` governs.
- [ ] Return `GhReviewResult(passed=False, reason=...)` naming the required check and saying no merge
      is possible while it is red, on the FIRST observation rather than after `final_phase_rounds`
      refusals misread as a merge race.
- [ ] Extend the `docs/ARCHITECTURE.md` section PR 1 added and PR 4 extended with the
      skip-versus-required case, in this same commit. That section is the SINGLE definition of what
      `skip` now means; the passages below point at it rather than restating the exception.
- [ ] Amend, in that same commit and per §Why a falsified passage is corrected in the same commit,
      every passage that today defines `skip` as unconditionally proceeding. The boundary is what a
      passage DEFINES, not whether it mentions the option: `apply_skips()`'s docstring, the
      `proceeding without …` report the skip branch emits, and `orchestrate.py`'s note on why
      `gh_unresolved` is read live all describe what still happens to the checks that are still
      skipped, so they stay true and stay out of this list:
  - `config_file.py`'s comment above `GH_UNRESOLVED_ACTIONS`, which is where the two choices are
    defined. It carries the qualified wording; the rest refer to the architecture section.
  - `config_file.py`'s `LIVE_OPTIONS` comment, whose "stop, or proceed?" gloss states the same
    definition a second time and must stop doing so.
  - `cli.py`'s `_OPTION_HELP["gh_unresolved"]`, from which every `--gh-unresolved` help string is
    generated, so an operator reading `--help` is told that a required check is reported and blocks
    rather than skipped.
  - `run_gh_review()`'s own unresolved-CI reason string, which ends "Re-run once GitHub is healthy,
    or set `gh_unresolved: skip` to proceed without these checks". That line is printed at the moment
    a run fails on an unresolved check, so it is the instruction an operator acts on next, and
    following it on a REQUIRED check now blocks the unit instead of proceeding. Qualified, not
    deleted: for a non-required check `skip` still does exactly what the sentence promises, and that
    is the common case the message exists for.
  - `README.md` §"When a GitHub check never answers" — the definition there is the trailing comment
    in that section's YAML block, `gh_unresolved: stop       # stop | skip -- what an unresolved
    check means`, on the `run_plan:` key. There is no prose paragraph beside it to correct; the
    comment is the whole statement, and only a NON-required unresolved check can be skipped.
  - `README.md`'s live-options paragraph, a different place — the mirror of the `LIVE_OPTIONS`
    comment above, naming `gh_unresolved` as the option "a watch already stalled on a broken check"
    can be re-read to. Still true of a broken check nothing requires, and it is where a reader who
    never reaches the YAML block forms the belief this PR changes.
  - `reasona.yaml.example`'s `gh_unresolved` comment in the `run_plan:` block, which is the only
    place that file states the key's semantics. Its `ship_plan:` block carries the same key with NO
    comment, following that file's own convention of annotating `run_plan:` only, and this PR keeps
    that convention rather than adding a second statement of one rule — the semantics are identical
    on both scopes and the architecture section is where they are defined.
  - `docs/ARCHITECTURE.md` §"An external check that never answers, and who decides what that means"
    (its escape-hatch paragraph on `skip`) and §"The options that are read live, and what that
    costs" (its "stop, or proceed?" sentence). Extending only the section PR 1 added would leave
    three architecture authorities with three different semantics, which is what this Item exists to
    prevent.

**Design / cross-PR notes**: "required" here means required by whatever source
`[key: required-source]` reads, not by rulesets specifically — this PR's title, its reason string and
its tests all stay source-neutral, because a repository on classic protection reaches the same wall.

Nothing raises. `run_gh_review()` returning `passed=False` already reaches `final_phase`'s
`_blocked()` path, which is what turns it into a `blocked` unit outcome, so this PR needs no change
in `orchestrate.py` or `final_phase.py` — `unit_crash_outcome()`'s docstring records what an exception
escaping a unit's future costs, and that is the shape being avoided here.

`ship_plan.run_ship_plan()` also calls `run_gh_review()`, for a plan DOCUMENT's PR. It inherits this
outcome unchanged at each of its call sites: the same `passed=False` folds into the reason its own
tail already reports, and no ship-path branch needs to know why the watch refused. That path is in
scope only to the extent of inheriting it; nothing in it is edited.

`apply_skips()` is deliberately left alone. A required check never reaches it, because this PR stops
the name being appended to `skipped_checks` in the first place, and enforcing the same rule a second
time inside `apply_skips()` would put one decision in two places.

The verdict is re-derived per unit and never propagated, for the reason `[key: skipped-required]`
gives.

`cycles_log.record_ci_event()` is deliberately not called here. Its ledger answers one question --
was this PR's green a real green -- and a refusal produces no green to explain: the unit blocks, and
the check's name is in the blocked reason the run report already carries. Appending to it would also
mean amending its docstring's enumeration of the two events it records, for an entry nothing would
read. That docstring is NOT in the enumeration above for the same reason: it describes the events it
records, and both descriptions stay true of every event still recorded — a required check named by
`skip` simply never reaches it. `reasona/cycles_log.py` therefore stays out of this PR's `files`.

This PR shares `reasona/gh_review.py`, `tests/test_gh_review.py`, `tests/test_ci_infra_failure.py`
and `docs/ARCHITECTURE.md` with earlier PRs and cannot avoid any of them: its change lives inside
`run_gh_review()`'s own skip branch, its two existing tests
(`test_skip_proceeds_and_names_what_it_skipped` and
`test_skip_never_covers_a_check_that_actually_failed_on_the_code`) live in that harness, and it reads
the `ci["required"]` key PR 4 records. The `depends_on` edge on PR 4 is a contract prerequisite as
well as a shared-file one, and it carries PR 1, PR 2 and PR 3 transitively.

`reasona/cli.py`, `reasona/config_file.py`, `README.md`, `reasona.yaml.example` and
`tests/test_cli.py` are declared by this PR and by no other, so they add no shared-file coupling.
They are not a second deliverable either: each is a passage that states what `skip` means, and a
change to a rule that leaves its own documentation contradicting it is half a change. They land in
the commit that makes them false.

Landing PR 4 without this PR leaves the skip override still forcing `passing` on a required check —
option (i) of `[key: skipped-required]`, which is the present behaviour and not a regression PR 4
introduces. Not quite identically, though: because `apply_required()` runs after `apply_skips()`, a
skipped check that is also required reads `pending` for the length of PR 4's hold before returning to
`passing`. The escape hatch still works, and costs one bounded wait per watch until this PR lands.

**Tests (positive + negative)**: `gh` is stubbed, so every case is a scripted response.

- a red check that is both required and named by `gh_unresolved: skip` → a `blocked` unit outcome
  naming the check, and no exception escapes the unit's future
- the same, for a requirement that came from classic protection rather than a ruleset → identical
  outcome and an identical reason string, which is what "source-neutral" has to mean in practice
- that same run's units which do not depend on the blocked one still reach `shipped`, and ones that
  do are `skipped` — the failure is unit-scoped, never propagated
- a red check named by `gh_unresolved: skip` that is NOT required → skipped exactly as today, and the
  watch still terminates (the negative case: the escape hatch keeps working for everything it was
  built for; `test_skip_proceeds_and_names_what_it_skipped` is that assertion and must not change
  meaning)
- a snapshot whose `ci` carries no `required` key, or carries `None` → skipped exactly as today, so
  an unreadable answer can never manufacture a block
- the generated `--gh-unresolved` help text names the required-check exception, so `--help` cannot go
  on promising that `skip` proceeds without any unresolved check (the operator-facing half of this
  PR, and the one no snapshot test reaches)

**Rollback**: Revert the commit. `required_among()` and its one call site go with it, PR 4's
`ci["required"]` stays and simply has no reader, and the skip override returns to forcing `passing`.
No persisted state is left behind.

## Open decisions (human)

- [key: required-source] Which API supplies the list of required checks?
  - Context: measured above — `target-repo` carries its required check in a **ruleset**
    (the rulesets source, context `changes`), and the classic source returns `404 Branch not
    protected`. A repository can use either mechanism, and classic protection is still what an older
    repository will have.
    The two options are not symmetric in what being wrong costs. Missing a required check means the
    watch reads an empty rollup as `passing` — precisely the bug this plan exists to remove, silently
    restored for whichever repositories use the mechanism that was not read. Reading both adds one
    more source to a fetch already made once per `run_gh_review()` call, never once per poll.
    Classic protection is also FREE on public repositories, where rulesets and protection are
    equally available, so "older repository" understates it: a public repository configured either
    way today is a live case, not a legacy one.
  - Options: (i) the rulesets source only, which is what the one repository this is validated
    against actually uses · (ii) both sources, unioned, so a repository configured either way is
    covered · (iii) the classic source only
  - Default if unresolved: (i)
  - decided: (ii) — both endpoints. The two ways of being wrong are not worth the same: reading only
    one mechanism silently restores this plan's own bug for every repository configured with the
    other, while reading both adds a source to a fetch already made once per `run_gh_review()` call.
    A repository is covered whichever mechanism it uses, and classic protection being free on public
    repositories makes that a live case rather than a legacy one. How the two answers combine — and
    that each is read to exhaustion before it is classified — is §Classification and aggregation and
    is not restated here.
    One consequence belongs with the choice: the classic endpoint is admin-gated, and a token without
    that right reads neither `200` nor a recognisable refusal from it. That response falls to the
    table's last row, so the whole answer is `None`, the run says so once, and the watch behaves as it
    does today. That is the deliberate trade — no silent half-answer, and a log line that names why
    the consultation did not happen — and it is why the report in `[key: unreadable-required]` is not
    optional.

- [key: unreadable-required] What does the watch do when the required list is genuinely unreadable?
  - Context: narrower than it first looks — §Classification and aggregation is what decides which
    responses are definite and which are not, and only its last row reaches this decision. What
    reaches it is a scope, permission, network or response-shape failure, where a repository that
    does require checks could be read as requiring none — which is exactly today's bug.
    Whatever is chosen, the STATE must stay `passing`-on-empty-rollup: option (iii) would make every
    transient network blip cost a full stall budget before each merge. So this decision is really
    about what the log says, which is why keying the definite `403` row on GitHub's message text is
    safe — a reworded message costs one spurious log line, never a wrong verdict.
  - Options: (i) fall back to today's behaviour silently · (ii) the same fallback, reported once per
    watch through `console.report()`, so a run that could not tell says so · (iii) treat it as
    "assume checks are pending" and wait out the stall budget
  - Default if unresolved: (ii)
  - decided: (ii) — fall back to today's behaviour and say so once per watch. The state has to stay
    `passing`-on-empty-rollup, since (iii) would spend a full stall budget on every transient network
    failure, so what is left to choose is whether the log records that reasona could not tell. It
    should: a run that merged without ever knowing what its base branch required is exactly the run
    whose outcome someone will later need to explain. One line per watch, not per poll.

- [key: skipped-required] What happens when `gh_unresolved: skip` names a check the merge requires?
  - Context: `gh_review.py`'s skip override rewrites `ci.state` to `passing` when every visible
    failing check was explicitly skipped, so the watch stops waiting on it. GitHub will still refuse
    to merge a PR whose required check is red, and reasona has no way to merge past it. Today the two
    concepts never meet, because nothing in the codebase knows which checks are required; PR 1 is
    what asks, and PR 4 is what puts the answer on the snapshot this decision reads. Under (i) the
    operator's escape hatch produces a guaranteed refusal on every round until `final_phase_rounds`
    is exhausted.
  - Options: (i) skip keeps forcing `passing`; the merge refusal and the existing retry handle it ·
    (ii) a required check is excluded from the skip override — skipping stops it being re-dispatched
    for a fix, but the gate does not go green on it · (iii) skipping a required check fails the run
    immediately, naming the check and saying no merge is possible while it is red
  - Default if unresolved: (iii)
  - decided: (iii), scoped to the UNIT and never propagated to the rest of the run. All three options
    end in the same place -- the merge does not happen, because reasona has no way to merge past a
    red required check -- so the choice is only how fast and how accurately that is said. (i) spends
    up to `final_phase_rounds` re-attempting a refusal it misreads as a merge race, and reports the
    wrong cause. (iii) says the true one on the first observation.
    Not propagated, because the condition is TRANSIENT: a required check in this state is nearly
    always a GitHub-side outage, which resolves on its own with time. A later unit reaching its own
    merge may well find the check green again, so each unit must evaluate the condition for itself
    rather than inherit an earlier unit's verdict. Re-deciding per unit is the point here, not
    duplicated work.
    Shaped as a `blocked` unit outcome, never a raised exception: `unit_crash_outcome()` documents
    why an exception escaping a unit's future takes the whole run down with it, losing every other
    unit's collected outcome. Units that do not depend on the blocked one keep running to merge;
    units that do are `skipped`, which is the existing contract for a dependency that did not ship.

- [key: required-wait] How long may the watch hold a `pending` for a required check with no record?
  - Context: this entry decides a LENGTH and a blast radius. What the hold is and when it ends is
    PR 4's own Item, and §The post-push settle window states why the existing window cannot serve as
    this bound; neither is restated here.
    The length is a wall-clock judgement nobody can derive from the code: it must outlast GitHub
    CREATING the check record after a push.
    **Who pays it, in full.** The main population is a repository whose required check will never
    run for this PR — a path-filtered workflow, a disabled integration. That unit was going to be
    refused at the merge anyway, so the bound only moves when it finds out. Two further populations
    were counted while this entry was open and each was REMOVED rather than absorbed into the price.
    The first was a healthy unit whose requirement pins an `integration_id` served by a
    `StatusContext`, which a local producer match could never satisfy; §The satisfaction test removed
    it, because `isRequired` is declared on `StatusContext` too and GitHub answers `true` for that
    unit. The second was a healthy unit whose base branch carries a producer-less requirement beside
    a producer-pinned one under a single name, which a naive count reads as needing two reports and
    holds for a merge GitHub allows; §Classification and aggregation's absorption rule removed it by
    giving that name multiplicity 1. Had that one survived, a MERGING unit would have paid the full
    bound on every watch of every round, and the value chosen below was never weighed against that
    price.
    A third population is NOT removed and is priced in deliberately: §The satisfaction test names it
    — a name required at multiplicity 2 or more whose reports are all unidentified, which its
    conservative fallback collapses to one piece of evidence. That unit pays the bound once per
    watch and then merges. The alternative is releasing a hold on evidence that cannot be told
    apart, which is the failure that section exists to prevent, so the price is accepted rather than
    designed away.
    So being wrong is cheap in one direction and bounded in the other: too short costs one merge
    refusal and the retry that already handles it; too long costs bounded wall-clock, on a unit that
    was mostly not going to merge anyway. One boundary belongs with the length rather than with the
    populations: the chosen value only ever produces the release exit while it is shorter than the
    scope's resolved `gh_review_max_wait_s`. An operator who sets that lower gets PR 4's stall-budget
    exit instead, which blocks the unit at the watch as a stalled watch always has. PR 4's §Design
    states that ordering; it is not restated here.
  - Options: (i) NOT AVAILABLE — keeping `POST_PUSH_SETTLE_SECONDS` as the bound would require
    deleting PR 4's Item that gives the hold a bound of its own and the Test that asserts the watch
    is still polling after that window has elapsed, which is a scope reduction this plan does not
    take; it is listed because it was weighed, not because it can be chosen ·
    (ii) a module constant beside `POST_PUSH_SETTLE_SECONDS` in `gh_review.py`, 300 s, no
    configuration surface · (iii) reuse the resolved `merge_readiness_wait_s`, which is already an
    operator knob for the same question one layer down, and which `run_gh_review()` already has in
    the `limits` it re-resolves every poll — this option adds `reasona/config_file.py`,
    `reasona.yaml.example` and `docs/INSTALL.md` to PR 4's `files`, because reusing the key widens
    what its own documentation says it governs
  - Default if unresolved: (ii)
  - decided: (ii). What that option carries is not repeated here. It is chosen because the cost
    falls on the populations named above and on no other, and because it meets the requirement
    §The post-push settle window states for any bound of this kind: a hold that ends when that
    window ends changes no outcome, so the bound has to outlast it.
    (iii) is rejected on blast radius rather than taste — `merge_readiness_wait_s`'s documented
    meaning is the pre-merge readiness wait, and widening it silently re-times a second layer for
    every operator who ever tuned it, on both the unit and the document scope. It is also the larger
    deliverable: a config axis is a deliverable of its own, and PR 4 explicitly does not take one.
    If the chosen bound proves wrong in practice, the evidence for a configured value arrives from
    the runbook `[key: external-validation]` owns, and adding the axis then is a plan of its own
    rather than a re-tuning of this one.

- [key: external-validation] Who runs the `target-repo` observation, and does this plan merge
  before or after it?
  - Context: every test here runs against a stub, because `<reasona-owner>/reasona` cannot require a
    check at all — its own rulesets source returns the definite `403`. So no AC in this repository
    can observe the behaviour the plan exists to produce, and `141bc3a` is the standing example of
    what a fully-stubbed acceptance missed. The observation itself is cheap: PR 4's runbook Items name the
    commands and what each must show. What is not decidable inside the plan is who has a
    `target-repo` run to spend and what happens when the observation contradicts the plan.
  - Options: (i) merge on the ACs alone and treat the external observation as a follow-up nobody owns
    · (ii) merge on the ACs, and the operator who runs the next `target-repo` plan performs
    the runbook on that run and records the result as a comment on the tracking ISSUE this plan's own
    `/gh-pr` run opened; a contradicted observation opens a new plan against the same cause rather
    than reverting a green tree ·
    (iii) hold every PR unmerged until the observation is made
  - Default if unresolved: (ii)
  - decided: (ii). (iii) cannot be scheduled from inside this repository — the trigger is somebody
    else's run — and holding a green, reverted-cleanly change for it buys nothing that the runbook
    plus a recorded result does not. (i) is what leaves the plan's own release-critical test owned by
    nobody, which is the defect being closed here. Under (ii) the runbook is in
    `docs/ARCHITECTURE.md` where the operator will already be, and a contradicted observation is a
    new plan rather than a revert, because every PR in this plan reverts cleanly on its own and none
    leaves persisted state to unwind.
    Two things this decision has to name, because neither is there by default.
    The record has no home inside the run. `plan_report.render()` emits completeness, scope and
    conflict data and `cli.py` prints exactly that block, so there is no external-observation field
    to fill and no command that writes one. The durable artifact is therefore the tracking ISSUE PR 4's
    own `/gh-pr` run opened — the one that PR's body closes — and the recording command is
    `gh issue comment <N> --repo <reasona-owner>/reasona --body-file -`, which needs nothing this
    repository does not already depend on. Building a report field for a once-per-plan observation
    would be a deliverable of its own, and this plan does not take it.
    The observation is only evidence if the run making it executes the MERGED revision. reasona is an
    installed package operating against a target repository (§0.1), so a `target-repo` run
    can be driven by an older build and produce a clean-looking nothing. PR 4's runbook opens with the
    reinstall and the loaded-module assertion for exactly that reason, and an observation taken
    without that step does not count as one.
