"""`state.json` persistence -- SKILL.md "State & recovery".

Durable truth, in priority order (SKILL.md): ① the plan file itself
(the dev's edits are committed to disk each cycle) ② this state ③
`cycles.jsonl` (finding_key's convergence substrate) ④ `draft.orig.md`.
This module owns only ②: `cycle`/`phase`/`verdict`/`consolidated`, plus
per-role PRIOR RESULT text (SKILL.md's session reuse is replaced by
threading that text into the next prompt -- see `legacy_dispatch.py`),
and `escalated_keys` (the set the escalation-drop string-matches against).

A corrupt/missing file is treated as "no state yet" -- reasona's own
`ledger.py` convention -- never raised as an error, since a resumed run
must still be able to proceed (worst case: it re-derives from `cycles.jsonl`
and the plan file, both of which are more durable than this snapshot).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class State:
    plan_file: str
    repo_root: str
    plan_name: str
    max_cycles: int
    cycle: int = 0
    phase: str = "review"  # "review" | "final"
    verdict: str = ""
    consolidated: bool = False
    consolidate_changes: str = ""
    # index-aligned with the resolved `reviewers` list; each entry is
    # {"verdict": "PASS"|"FAIL", "blocking": [str, ...]} or None (no prior
    # cycle yet -- cycle 0 review prompts skip confirm+regression mode).
    reviewer_prior: list[dict | None] = field(default_factory=list)
    final_pass: int = 0
    final_last_verdict: str | None = None
    final_last_blocking: list[str] = field(default_factory=list)
    dev_last_changes: str = ""
    # the raw `key` string (no `[key: ]` wrapper) of every finding already
    # escalated to `## Open decisions (human)` -- SKILL.md "Escalation drop
    # (A)": a re-raised escalated key demotes to NON_BLOCKING.
    escalated_keys: list[str] = field(default_factory=list)
    # the `finding_key.KEY_SCHEMA` value `escalated_keys` above was recorded
    # under. Defaults to "" rather than the current schema -- a value no
    # `orchestrate.run()` write can ever equal `finding_key.KEY_SCHEMA` -- so
    # a `state.json` written before this field existed loads with an
    # unambiguously LEGACY schema, never a falsely-current one: a REQUIRED
    # field would instead make `State(**data)` raise on that same file,
    # which `state.load()` turns into "no state yet" and discards every
    # OTHER resumable field along with it. `orchestrate._record_escalations()`
    # is the only writer, and `run()` passes the current schema explicitly
    # when it constructs a genuinely NEW `State` -- see that call's own
    # comment for why "new run" must never be spelled the same way as
    # "snapshot from before this field".
    key_schema: str = ""
    # accumulated (never overwritten) across the WHOLE run -- SKILL.md
    # Report's "Unaddressed NON_BLOCKING (F)" lists everything never folded
    # in over the run's lifetime, not just the latest cycle's suggestions.
    # Also carries code-scope-demoted findings (item F's other half).
    unaddressed_non_blocking: list[str] = field(default_factory=list)
    # every distinct BLOCKING item raised across the whole run (post
    # escalation-drop dedup, pre code-scope demotion) -- the denominator
    # SKILL.md's escalation-overflow warning uses ("escalated > ~1/3 of all
    # BLOCKING raised across the run"), never `open_decisions.entries`.
    total_blocking_raised: int = 0
    # whichever phase most recently produced BLOCKING -- report.py's
    # INCOMPLETE section reads this instead of `final_last_blocking` alone,
    # which is empty when a run exhausts `max_cycles` in the review phase.
    last_blocking: list[str] = field(default_factory=list)
    # SKILL.md "boundary_reached ...": "Fires once per run" -- once the
    # code-detail treadmill boundary has fired one deferral entry, never
    # fire another for the rest of the run.
    codedepth_deferred: bool = False
    # the most recent review-phase cycle's reviewer set: how many of
    # `reviewers_configured` actually produced a readable RESULT block.
    # Persisted (not just carried on `ReviewAllResult`) so a resumed run
    # does not lose it -- report.py's outcome line reads this so a
    # `CONVERGED` reached on a reduced set is never indistinguishable from
    # one reached on the full set (docs/plans/01-1-model-spec-parser.md PR 6).
    reviewers_answered: int = 0
    reviewers_configured: int = 0
    # every reviewer a review cycle went on without because its provider
    # still had no capacity when the retries ran out (`orchestrate.
    # review_all()`), as `cycle N: reviewer I (spec)`. Accumulated across
    # the whole run, unlike the pair above, which a later full cycle
    # overwrites: report.py lists these so a plan that converged with a
    # reviewer missing from any cycle says so.
    reviewers_left_out: list[str] = field(default_factory=list)
    # SKILL.md "State & recovery": a review/final-audit verdict is durable
    # the moment it is computed, but `run()` used to only persist it
    # bundled with the FOLLOWING dev_fix's own result -- a kill -9 mid
    # dev_fix then lost an already-completed (and already `cycles.jsonl`-
    # logged) review/final-audit entirely, forcing a full re-dispatch on
    # resume. `dev_pending`/`pending_dev_findings` checkpoint the verdict
    # BEFORE dev_fix starts: `run()` saves state right after computing
    # `blocking` (pre-advisories, since `_advisory_findings()` is cheap and
    # deterministic to recompute on resume) with `dev_pending=True`, and a
    # resumed run whose phase's own review/final-audit step already ran
    # (`dev_pending` still true) skips straight to dev_fix using these
    # findings instead of re-dispatching the reviewer(s).
    dev_pending: bool = False
    pending_dev_findings: list[dict] = field(default_factory=list)
    # `DevResult.plan_unchanged` from the MOST RECENTLY DISPATCHED dev fix,
    # and the `.key` of every BLOCKING finding it was asked to address --
    # `run()`'s own no-progress guard reads both against the NEXT cycle's
    # freshly-raised BLOCKING before dispatching another fix over it. Never
    # cleared between cycles (unlike `pending_dev_findings`): the guard's
    # whole point is comparing across the cycle boundary the review/dev_fix
    # dispatch pair itself does not persist.
    last_fix_plan_unchanged: bool = False
    last_fix_keys: list[str] = field(default_factory=list)


def load(path: str | Path) -> State | None:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return State(**data)
    except TypeError:
        return None


def save(st: State, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(st), indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
