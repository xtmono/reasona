"""Single entry point for one role dispatch.

The role's real output is a file -- this module's own `DispatchResult`
carries only the process's exit code, a diagnostic tail, and a
`DispatchClassification` of the raw log, never the role's answer. What a
dispatched role WRITES as its actual output is whatever the caller's
prompt (built by `reasona.agent.role_prompt`) asked it to write; this
module has no opinion on that file's location or contents, and its
classification never reads it either.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from pathlib import Path

from reasona import console, env_section, role_preamble, session_store
from reasona.agent import env as env_mod
from reasona.agent import exhaustion
from reasona.agent import warmup
from reasona.agent.providers import registry
from reasona.agent.providers.base import Provider, SessionExistence, UnknownProviderError
from reasona.agent.runner import run as run_process
from reasona.model_config import ResolvedModel

# Comfortably under any platform's single-argument limit (POSIX ARG_MAX is
# typically hundreds of KB to a few MB) -- past this, argv itself becomes
# unwieldy in a process listing and some shells/CLIs balk well before the
# kernel would. Generous enough for a role prompt with embedded findings.
PROMPT_ARGV_THRESHOLD = 8_000

#: A resumed conversation whose next turn would start above this many tokens
#: is compacted before the role's prompt is sent (§3.384). Measured on the
#: run logs: main-dev's resumed turns start at a median 298k by the third.
COMPACT_ABOVE_TOKENS = 300_000

#: Suffix of the log a compaction dispatch writes beside the role's own:
#: `r-c2.log` -> `r-c2-compact.log`.
_COMPACT_LOG_SUFFIX = "-compact"

#: Same set `role_preamble` already classifies as code-writing -- one
#: authority, two consumers.
DEV_SHAPED_ROLES = role_preamble.DEV_ROLES

#: `resolve_session()`'s one role-level exemption (`docs/plans/
#: 01-2-session-reuse.md` PR 4): never read from or written to
#: `session_store` -- what makes it an independent last look rather than a
#: continuation of the reviewer that already passed the unit. Independent
#: of the reviewer, not of ITSELF: `final_phase.run_final_audit()` owns one
#: conversation for the length of its own cycle loop and passes it to
#: `pr_cycle.run_role()` directly (a per-unit, per-run session that a store
#: keyed by `plan_name` -- `None` outside `--resume` -- could not hold),
#: which is why the exemption stayed while the audit stopped starting over
#: every cycle.
FINAL_AUDIT_ROLE = "final_audit"

# dev-ralf's own per-role dispatch timeouts (`reference/dispatch.md`): dev
# 3600s (60 min, including an escalated dev-shaped fix cycle), every other
# role (review/recheck/bugbot/compliance/final_audit) 1800s (30 min).
# Review-shaped roles were raised from 900s to 1200s here first, on
# observed review dispatches timing out under 900s; dev-ralf made the same change upstream the same
# day (`1edd066`), so the two agreed again rather than this being a local
# divergence -- dev-ralf then raised it again, 1200s -> 1800s (`fc8b4f1`),
# ported here unchanged for the same reason.
#
# Now also `config_file.RUN_PLAN_DEFAULTS["dev_dispatch_timeout_s"]`/
# `["review_dispatch_timeout_s"]` -- these two module constants are only
# the fallback `role_dispatch_timeout()` uses when no caller-resolved
# `limits` dict is given (every test, and any caller that genuinely has no
# project to read `reasona.yml` from). Production callers resolve
# `config_file.resolve_dev_limits()` fresh and pass it through instead, so
# a large PR whose dev role needs longer than the stock hour does not have
# to edit installed source (target-repo plan 52 PR 1).
ROLE_DISPATCH_TIMEOUT_SECONDS = 1800
DEV_ROLE_DISPATCH_TIMEOUT_SECONDS = 3600


#: `worker.md:129`: "short backoff between" repeated attempts on the same
#: role/diff. A module constant, not a per-call argument -- no caller has
#: a reason to dispatch against a rate limit any faster or slower than
#: another. Read by `plan.orchestrate`'s dispatch loop, which is where
#: retry policy lives: a retry is only correct once the failure has been
#: CLASSIFIED, and the classification exists only after a dispatch has
#: run, so the loop sits at the call site that can break out on a hard
#: blocker rather than in this module.
RETRY_BACKOFF_SECONDS = 2.0


def role_dispatch_timeout(role: str, limits: dict | None = None) -> int:
    """The per-role dispatch timeout `run_role()` uses when none is given.

    `limits`, when given (`config_file.resolve_dev_limits()`'s shape, same
    convention as `cycle_gate.FixBudget.can_spend()`), overrides the two
    module-constant fallbacks below with `dev_dispatch_timeout_s`/
    `review_dispatch_timeout_s` for exactly the keys it carries. Omitted
    (every test, and a caller with no project to resolve `reasona.yml`
    from), the module constants apply unchanged."""
    limits = limits or {}
    if role in DEV_SHAPED_ROLES:
        return limits.get("dev_dispatch_timeout_s", DEV_ROLE_DISPATCH_TIMEOUT_SECONDS)
    return limits.get("review_dispatch_timeout_s", ROLE_DISPATCH_TIMEOUT_SECONDS)


class DispatchKind(str, Enum):
    """The source's three-way split for a dispatch outcome (`worker.md`'s
    own failure-contract table), collapsed to what this module -- which
    only ever sees the raw process result and its log, never a role's
    parsed RESULT block -- can actually determine on its own:

    - a healthy dispatch, whatever its exit code (`finding_adapter`'s
      RESULT-block parse, PR 5/PR 6, decides pass/fail from here);
    - a missing or essentially-empty log, the first time on this role --
      one-off, `role_status: INCONCLUSIVE`'s own trigger, never a finding;
    - an exhaustion/auth verdict (immediate, independent of the streak
      below) -- either the provider's own structured answer
      (`Provider.structured_marker()`) or a literal text marker from the
      scan -- OR a second consecutive missing/essentially-empty dispatch
      on the same role -- the source's HARD BLOCKER: never routes through
      retry/escalation.

    Classifying is all this module does. Nothing here halts a run or
    swaps a model -- that disposition belongs to the caller (PR 5, PR 6).
    """

    COMPLETED = "COMPLETED"
    TRANSIENT = "TRANSIENT"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"


def _http_status_pattern(code: str) -> re.Pattern[str]:
    """`code` (401/403), but only with real HTTP/auth context around it --
    never a bare integer.

    A word-bounded `\\b401\\b`/`\\b403\\b` alone matches ANY standalone 401
    or 403, and those numbers show up constantly outside an auth failure:
    claude's own `usage.output_tokens`/`usage.input_tokens` field (a
    dispatch that happened to use exactly 401 tokens), a `grep`-style
    `file.py:401:` line, a Python traceback `line 403,`, a diff hunk
    header `@@ -401,6 +403,8 @@` -- all present verbatim in a role's own
    tool output on `_scan_target()`'s provider-narrowed view for a
    plain-transcript provider, or in numeric metadata a JSON-line
    provider's redaction never touches (it drops role-authored TEXT, not
    numeric fields, except for `claude` and `codex`, whose allowlists drop
    every unnamed numeric field too, docs/ARCHITECTURE.md §3.162).
    `MODEL_UNAVAILABLE` is a hard blocker that
    never routes through retry (see `DispatchKind`'s own docstring), so a false
    match here halts an otherwise-healthy run. Requiring one of the forms
    an actual HTTP/auth failure is reported in -- `HTTP 401`,
    `HTTP/1.1 401`, `status 401`, `status code 401`, `401 Unauthorized`,
    `401 Forbidden` -- closes that without narrowing the exhaustion
    markers above, which are already specific strings.
    """
    return re.compile(
        rf"http/?\d?(?:\.\d)?\s+{code}\b"
        rf"|\bstatus(?:\s+code)?\s*:?\s*{code}\b"
        rf"|\b{code}\s+(?:unauthorized|forbidden)\b",
        re.IGNORECASE,
    )


#: The exhaustion/auth markers `worker.md` names, verbatim, less the two
#: `claude` overage-field strings that `Provider.structured_marker()` now
#: covers (`docs/ARCHITECTURE.md` §3.161), scanned case-insensitively
#: against the raw log `run_role()` already writes. That log carries the
#: role's own words too -- its report artifact is a separate file this
#: module has no path to, but the transcript of the role writing it is
#: right here -- so the scan runs against `_scan_target()`'s
#: provider-narrowed view of the log rather than the whole of it. `401`/`403` require actual HTTP/auth context (see
#: `_http_status_pattern()`) so a bare integer -- a token count, a line
#: number, a diff hunk boundary -- never false-positives.
#: The exhaustion half (`exhaustion.PATTERNS`) is what `run_role()` waits
#: out; the auth half stays an immediate hard blocker.
_AUTH_PATTERNS = [
    _http_status_pattern("401"),
    _http_status_pattern("403"),
]
_MARKER_PATTERNS = exhaustion.PATTERNS + _AUTH_PATTERNS

#: A log at or under this size can hold nothing but the done-marker line
#: `runner.run()` always appends on its way out (`=== REASONA-AGENT DONE
#: <rc> ===`, ~30 bytes) plus a little whitespace -- anything a role
#: actually attempted writing exceeds it by a wide margin. Not zero,
#: because the marker line itself is never absent (`runner.run()` opens
#: `outfile` before doing anything else and writes the marker on every
#: exit path). Fed into the SAME per-role streak as a missing log
#: (`_empty_kind()`) rather than an immediate hard blocker on its own:
#: this is the path a real dispatch actually produces -- `runner.run()`
#: always creates `outfile` -- so it is what makes the streak's own
#: 2nd-consecutive-empty trigger reachable in practice.
ESSENTIALLY_EMPTY_LOG_BYTES = 100


@dataclass
class DispatchTracker:
    """Per-role consecutive-TRANSIENT count, keyed by whatever string the
    caller records under -- `run_role()`/`classify_dispatch()` default to
    the bare `role` string, but a caller passing `tracker_key` (see those
    functions) can key it the same way `pr_cycle.run_role()` keys its own
    ledger: `file_key = label or role` (`pr_cycle.py:205`), not bare
    `role` alone. That distinction matters once a caller holds one
    long-lived tracker across a run -- the multi-reviewer FULL route
    (`pr_cycle.py:868-873`) dispatches several concurrent reviewers all
    under `role="reviewer"` but a distinct `label` each
    (`"reviewer"`/`"reviewer_2"`/...), so keying by bare `role` would let
    an empty dispatch from one reviewer's model and an empty dispatch
    from a completely different one add up to the same streak, and a
    healthy answer from any one of them reset it for all the others.

    `run_role()` defaults to a fresh tracker per
    call when none is given, which makes the per-role counter a no-op --
    correct for this PR, which adds no call site that keeps one alive
    across dispatches. A caller wiring up the real streak (PR 5, PR 6)
    holds one instance for the life of a run, passes it on every call,
    and passes `tracker_key=label or role` to match its own ledger.
    """

    consecutive_empty: dict[str, int] = field(default_factory=dict)

    def record(self, key: str, *, empty: bool) -> int:
        """Update `key`'s consecutive-empty count and return the new value.

        A dispatch that is not empty resets the count to 0 -- the
        source's own "a role that answers" case; nothing about a prior
        streak survives it.
        """
        if empty:
            self.consecutive_empty[key] = self.consecutive_empty.get(key, 0) + 1
        else:
            self.consecutive_empty[key] = 0
        return self.consecutive_empty[key]


@dataclass
class DispatchClassification:
    """What kind of outcome one dispatch was, plus the evidence for it."""

    kind: DispatchKind
    #: The evidence for `MODEL_UNAVAILABLE` via either path, and `None` for
    #: every other trigger (missing output, an essentially-empty log, two
    #: consecutive empties): there is nothing to quote there. Via the marker
    #: scan it is the matched text, verbatim -- `worker.md` requires the
    #: surfaced error to be the tool's own words. Via
    #: `Provider.structured_marker()` it names the field and the value the
    #: CLI wrote (`rate_limit_info.status=rejected`), not a matched phrase.
    marker: str | None = None
    #: `role`'s consecutive-empty count AFTER this dispatch, from the
    #: tracker this classification was computed against. 0 for a
    #: COMPLETED dispatch (the streak it just reset).
    consecutive_empty: int = 0
    #: The marker says the account ran out of credits or hit a usage or
    #: rate limit -- what time can fix -- rather than rejected the
    #: credential. Every `Provider.structured_marker()` answer is one.
    exhausted: bool = False
    #: The marker is `Provider.capacity_marker()`'s: the provider had no
    #: capacity for the model. Time fixes this too, and sooner, so it is
    #: never set together with `exhausted`.
    at_capacity: bool = False


def _scan_markers(log_text: str) -> str | None:
    for pattern in _MARKER_PATTERNS:
        match = pattern.search(log_text)
        if match:
            return match.group(0)
    return None


def _provider_for(adapter: str | None) -> Provider | None:
    """The registered provider for `adapter`, or `None` for a bare
    `classify_dispatch()` call with no provider context and for an unknown
    adapter name -- the one place that fallback lives.
    """
    if adapter is None:
        return None
    try:
        return registry.get(adapter)
    except UnknownProviderError:
        return None


def _scan_target(log_text: str, provider: Provider | None) -> str:
    """The part of `log_text` the marker scan may read, per its provider.

    The claude adapter's `--output-format stream-json` (and every other
    provider's own JSONL/PTY transcript) writes the ENTIRE session to
    `log_path`, not just tool-level diagnostics -- a reviewer's own
    finding text quoting "rate limit" or "quota" as PART OF WHAT IT FOUND
    reaches this same file and would otherwise be indistinguishable from
    the tool itself reporting exhaustion.

    Which half is which is a question only the provider can answer, so it
    answers it: `Provider.diagnostic_text()` returns the tool-level
    surface and nothing else. Deliberately NOT done by subtracting
    `extract_result()`'s return value from the log -- for every
    plain-transcript provider that return value is essentially the whole
    log, so subtracting it leaves nothing to scan at all, and for a
    JSON-line provider it is only ONE of the several places the role's
    own words appear.

    This is the scan path only. A provider's typed verdict is the other
    path, `Provider.structured_marker()`, asked before this one.

    `provider` is `None` when there is no provider context or the adapter
    name is unknown (`_provider_for()`); either scans the untouched log,
    never raising.
    """
    if provider is None:
        return log_text
    return provider.diagnostic_text(log_text)


def _empty_kind(count: int) -> DispatchKind:
    """`worker.md`'s own second trigger: a role's empty/unparseable
    streak is TRANSIENT on the first dispatch and MODEL_UNAVAILABLE from
    the second consecutive one on -- shared by every path that feeds the
    same streak (a missing log, an essentially-empty one).
    """
    return DispatchKind.MODEL_UNAVAILABLE if count >= 2 else DispatchKind.TRANSIENT


def _classify_log_text(
    log_text: str, *, tracker_key: str, adapter: str | None, tracker: DispatchTracker,
) -> DispatchClassification:
    """The shared classification core, given `log_path`'s content already
    read once -- `classify_dispatch()` reads it for a standalone caller;
    `run_role()` reuses the read it already did for the log tail rather
    than opening the same file twice.
    """
    provider = _provider_for(adapter)
    marker = provider.structured_marker(log_text) if provider is not None else None
    exhausted = marker is not None
    at_capacity = False
    if marker is None and provider is not None:
        marker = provider.capacity_marker(log_text)
        at_capacity = marker is not None
    if marker is None and provider is not None:
        # A rejected credential: neither flag, so it is never waited on.
        marker = provider.auth_marker(log_text)
    if marker is None:
        marker = _scan_markers(_scan_target(log_text, provider))
        exhausted = marker is not None and exhaustion.is_exhaustion(marker)
    if marker is not None:
        # An exhaustion/auth marker, structured or matched text, is its own
        # immediate, independent signal (`worker.md`'s credit/quota/auth
        # row) -- distinct from the empty/unparseable streak below, so it
        # neither advances nor resets that counter. A log carrying a marker
        # also has real content, so it was never "empty" in that row's own
        # sense.
        return DispatchClassification(
            DispatchKind.MODEL_UNAVAILABLE, marker=marker, exhausted=exhausted, at_capacity=at_capacity,
        )

    if len(log_text.strip().encode("utf-8")) <= ESSENTIALLY_EMPTY_LOG_BYTES:
        count = tracker.record(tracker_key, empty=True)
        return DispatchClassification(_empty_kind(count), consecutive_empty=count)

    count = tracker.record(tracker_key, empty=False)
    return DispatchClassification(DispatchKind.COMPLETED, consecutive_empty=count)


def classify_dispatch(
    *,
    role: str,
    log_path: Path,
    adapter: str | None = None,
    tracker: DispatchTracker | None = None,
    tracker_key: str | None = None,
) -> DispatchClassification:
    """Classify one dispatch from its raw log alone -- no RESULT-block
    parse, no knowledge of the role's own output artifact (which
    `pr_cycle.py` reads from a wholly separate `raw_output_path`, not
    this log).

    `adapter`, when given (the resolved model's `adapter` string, e.g.
    `"claude"`), selects the provider whose structured verdict is asked
    first (`Provider.structured_marker()`) and whose view of the log the
    marker scan then reads, the role's own answer excluded; see
    `_scan_target()`. `tracker` carries the per-role
    consecutive-empty streak across calls; omitting it (the default)
    scopes the streak to this one call, so every missing/empty dispatch
    reads as a first offense. `tracker_key`, when given, is what the
    streak is actually recorded under instead of the bare `role` --
    `pr_cycle.py`'s own ledger keys a dispatch by `label or role`
    (`pr_cycle.py:205`), not `role` alone, which matters the moment two
    differently-labeled dispatches share one `role` (the multi-reviewer
    FULL route's `"reviewer"`/`"reviewer_2"`/... under `role="reviewer"`,
    `pr_cycle.py:868-873`); omitting it keeps today's exact behavior
    (bare `role`), correct for this PR, which wires up no long-lived
    tracker of its own.
    """
    tracker = tracker if tracker is not None else DispatchTracker()
    key = tracker_key or role

    if not log_path.is_file():
        count = tracker.record(key, empty=True)
        return DispatchClassification(_empty_kind(count), consecutive_empty=count)

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    return _classify_log_text(log_text, tracker_key=key, adapter=adapter, tracker=tracker)


@dataclass
class DispatchResult:
    """What the dispatch did, for diagnostics only -- small because the
    role's actual output is a file the caller already knows the path to,
    never this object.

    `classification` defaults to `None`, not a required field, so the
    handful of call sites elsewhere in this project that already construct
    a `DispatchResult` directly in tests (outside this module's own) keep
    working unchanged -- this PR adds no call site of its own, per its own
    rollback note.

    `duration_seconds` (real `time.monotonic()` elapsed around the `run()`
    call, not the child's own self-reported `duration_ms` from inside its
    stream-json -- that number is unavailable for a killed/empty dispatch,
    and is a different clock's measurement of a different span) and
    `timed_out` (`runner.RunResult.timed_out`, carried through so no caller
    re-derives it -- 124 is also a code a child may return by itself) exist
    so a dispatch's actual timing survives past this function's return, into
    `RoleRunResult` and `cycles_log.record_dispatch()`'s durable record --
    see `docs/ARCHITECTURE.md` §3.72/§3.73 for the incident neither of
    these existed to answer.

    `started_at` is the wall-clock epoch the child was started at. The
    `cycles_log` row's own `ts` is when the row was written, which for a
    parallel batch is when the slowest member ended, so it cannot place
    any one dispatch in time.
    """

    returncode: int
    stderr_tail: str
    duration_seconds: float = 0.0
    started_at: float | None = None
    timed_out: bool = False
    classification: DispatchClassification | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _write_prompt_file(prompt: str, prompt_path: Path) -> None:
    """Write `prompt` to `prompt_path` UNCONDITIONALLY -- every provider,
    `ocr` included, regardless of what `_prompt_for_argv()` below decides
    to put in argv.

    Real incident: a short follow-up prompt (a `--resume` fix-cycle's own
    "keep fixing these MUST_FIX findings" text, well under
    `PROMPT_ARGV_THRESHOLD`) reached argv directly and left no trace on
    disk once the dispatch's process exited; `log_path` only ever captures
    the CLI's own system/assistant/user stream events, never the command
    line it was invoked with. Debugging that dispatch after the fact had
    no way to recover what was actually asked. Writing the file every time
    costs one small write per dispatch and means `prompt_path` is always
    there to read, whether or not argv also carried the prompt inline.

    `prompt_path` is the caller's own, not derived from `log_path` here --
    `run_role()`'s own docstring covers why a second, independent
    derivation of a dispatch's own file names is exactly the drift this
    project's naming scheme (`reasona.run_artifacts.build_group()`)
    exists to remove.
    """
    prompt_path.write_text(prompt, encoding="utf-8")


def _prompt_for_argv(prompt: str, prompt_path: Path) -> str:
    """`prompt` unchanged in argv when short; otherwise replaced by a short
    pointer at `prompt_path`, so a large fix-cycle prompt (a long MUST_FIX
    findings list) never has to fit in one argv entry.

    Decides argv content only -- `prompt_path` is assumed already written
    by `_write_prompt_file()` above.

    Only ever called for a provider with `reads_paths = True`. The pointer
    is worthless to one without it (`ocr`): a review prompt clears this
    threshold routinely, so the whole assignment would have silently
    collapsed into a filename `ocr` cannot open -- the same dead end
    `--background-file` hit in `1b08b61`, reached from a different
    direction.
    """
    if len(prompt) <= PROMPT_ARGV_THRESHOLD:
        return prompt
    return f"Your full assignment is written to {prompt_path}. Read that file and follow it exactly."


@dataclass(frozen=True)
class SessionResolution:
    """What `run_role()` needs to thread a session through one dispatch --
    the id, and whether this dispatch CREATES that id's conversation or
    CONTINUES one that already exists. `run_role()` itself decides neither;
    it is told (see its own docstring) -- `resolve_session()` is the one
    place that does the deciding.

    Both fields default empty/`False`, which is also what a role this
    project never gives a session to resolves to (`FINAL_AUDIT_ROLE`, or any
    provider with `supports_session = False`): `run_role()` then passes no
    session id to the provider at all, and no session flag reaches argv.
    """

    session_id: str = ""
    new_session: bool = False


def _default_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _spec(model: ResolvedModel) -> str:
    """The resolved `agent:model:effort` triple, matching `warmup._spec()`
    and `plan/orchestrate.py`'s own `_spec()` -- `resolve_session()` uses
    this to tell whether a stored session entry was warmed under the model
    this dispatch is actually resolving to."""
    return f"{model.adapter}:{model.model}:{model.effort}"


def _pre_plan_entry(provider, entry: dict) -> bool:
    """Whether `entry` could only have been written before this plan
    (docs/plans/09-session-liveness.md) shipped, on `provider`'s route.

    `provider.warmup_required = False` (`claude`, `muse`) is the one route
    where `created_in` is written unconditionally: `confirm_session()` is
    its only writer, and `resolve_session()`'s own `session_model_swappable`
    re-point forwards whatever `existing` already held rather than dropping
    it. An entry on that route with no `created_in` cannot be a write this
    plan's contract produced, so its absence there is proof of age, not a
    property a healthy current entry can have. The `warmup_required = True`
    route never writes `created_in` at all (`session_store`'s own module
    docstring), so absence there proves nothing and this predicate must
    never be asked to judge it that way -- callers only reach this once the
    stored `tool` already matches the resolving provider, so the route is
    always this same provider's own.
    """
    return not provider.warmup_required and not entry.get("created_in")


def _report_session_discarded(role: str, message: str) -> None:
    """`console.report()`'s line for one discarded session entry --
    `probe_and_drop_session()`'s `ABSENT` answer and `resolve_session()`'s
    pre-plan check (`_pre_plan_entry()`) both discard an entry for a
    different reason and share this one closing phrase rather than each
    spelling it out."""
    console.report(role, f"{message} -- discarded; the next dispatch creates a new one")


def _stored_cwd(workdir: Path, cwd: str | Path) -> str:
    """`cwd` as a session entry stores it: relative to `workdir`, the repo
    the store lives in, when it sits inside it, so a renamed or moved repo
    still names the right directory (`.worktrees/<plan>/<stage>`, not
    `/Users/me/repository/<old-name>/.worktrees/<plan>/<stage>`). A cwd
    outside the repo stays absolute."""
    try:
        return str(Path(cwd).relative_to(workdir))
    except ValueError:
        return str(cwd)


def _dispatch_cwd(workdir: Path, stored):
    """The absolute cwd a stored `created_in` names now -- `_stored_cwd()`
    read back against the repo's current path. An absolute value comes back
    as it is, and anything that is not a non-empty string is handed on
    unchanged for the provider's own probe to judge."""
    if not stored or not isinstance(stored, str):
        return stored
    return str(Path(workdir) / stored)


def probe_and_drop_session(
    *,
    model: ResolvedModel,
    role: str,
    phase: str,
    workdir: Path,
    plan_name: str,
    stage_name: str,
    index: int = 1,
    half: str = "dev",
    expected_session_id: str | None = None,
) -> SessionExistence:
    """The whole "is this stored conversation still there" step, owned here
    so nothing outside this function builds a `session_store` key, reads an
    entry's `created_in`, or decides what a `SessionExistence` answer means
    -- which is what lets PR 3 (docs/plans/09-session-liveness.md) ask this
    same question after a failed dispatch without a second copy of any of
    it, and is why `created_in` never has to ride on `SessionResolution`.

    Takes the same key `session_store` is keyed by, plus the `ResolvedModel`
    already resolving this dispatch, and loads the entry itself rather than
    accepting one from the caller -- `resolve_session()` below already has
    it in hand, but a standalone caller (PR 3) never will.

    `expected_session_id`, when given, is the session id the CALLER'S OWN
    dispatch actually resolved and used -- required for a post-failure probe
    (PR 3's `pr_cycle.run_role()`/`plan/orchestrate.py`'s `dispatch_role()`),
    since a provider switch (`resolve_session()`'s tool-mismatch path) mints
    a fresh id locally for `claude`/`muse` without saving it, leaving the
    OLD tool's entry stored under the same key until `confirm_session()`
    replaces it. A loaded entry whose `tool` or `session_id` does not match
    both `model.adapter` and `expected_session_id` names a DIFFERENT
    conversation than the one this call is asking about, so this answers
    NOT_KNOWN without probing or dropping it -- asking the new tool's
    provider about the old tool's id would misread the old (possibly still
    live) conversation as the new one being gone. Omitted (every call before
    this parameter existed, and `resolve_session()`'s own reuse call, which
    already loaded a tool-matching `existing` entry before ever reaching
    here), no such check runs and a matching entry is probed as before.

    No entry at all for the key answers NOT_KNOWN and reports nothing:
    nothing was checked, and there is no entry file to name -- the ordinary
    state of a locally minted id's first dispatch after PR 1
    (docs/plans/09-session-liveness.md).

    An entry is asked of its own provider, `provider.session_exists()`,
    with the entry's own `created_in` -- never the caller's, since the
    entry may have been written by an earlier dispatch under a different
    directory than this one is resolving in. PRESENT changes nothing.
    ABSENT drops the entry (`session_store.drop()`) so nothing later
    resumes a conversation this call just confirmed is gone. Both ABSENT
    and NOT_KNOWN are reported through `console.report()`, once per call,
    naming the entry file's path (and, on NOT_KNOWN, the provider and the
    reason the provider itself gives -- `provider.session_gap()`, asked
    only after a NOT_KNOWN answer, since only the provider knows which of
    its own layout's gaps it hit) -- the operator's remaining way to act on
    a conversation the probe still calls present but that has become
    useless (`[key: session-drop-flag]`). PRESENT is reported as nothing:
    changing nothing needs no line, and a report on every ordinary resume
    would bury the two cases that actually need attention.
    """
    entry = session_store.load_session(workdir, plan_name, stage_name, phase, role, index, half=half)
    if entry is None:
        return SessionExistence.NOT_KNOWN

    if expected_session_id is not None and (
        entry.get("tool") != model.adapter or entry.get("session_id") != expected_session_id
    ):
        return SessionExistence.NOT_KNOWN

    provider = registry.get(model.adapter)
    created_in = _dispatch_cwd(workdir, entry.get("created_in"))
    answer = provider.session_exists(entry["session_id"], created_in=created_in)
    entry_path = session_store.session_entry_path(workdir, plan_name, stage_name, phase, role, index, half=half)

    if answer is SessionExistence.ABSENT:
        session_store.drop(workdir, plan_name, stage_name, phase, role, index, half=half)
        _report_session_discarded(role, f"{model.adapter} no longer has the conversation in {entry_path}")
    elif answer is SessionExistence.NOT_KNOWN:
        console.report(
            role,
            f"{model.adapter} cannot say whether the conversation in {entry_path} "
            f"still exists ({provider.session_gap(entry['session_id'], created_in=created_in)}) "
            "-- resuming it unchecked",
        )
    return answer


def resolve_session(
    *,
    model: ResolvedModel,
    role: str,
    phase: str,
    workdir: Path,
    plan_name: str,
    stage_name: str,
    log_path: Path,
    index: int = 1,
    warm_fn=None,
    now_fn=None,
    half: str = "dev",
    warm_cwd: Path | None = None,
    limits: dict | None = None,
) -> SessionResolution | warmup.WarmupOutcome:
    """The one place that decides warm-or-reuse for one role's session, so
    neither half (PR 5, PR 6) can drift on it. `index` distinguishes several
    reviewers/rechecks of one role, matching `session_store`'s own key.

    `phase` (docs/plans/03-run-log-naming.md's own naming scheme --
    `main`/`bugbot`/`compliance`/...) is the other half of that key
    (docs/plans/03-run-log-naming.md PR 5). Every fix dispatch
    `pr_cycle.run_pr_cycle()` makes resolves `role == "dev"` regardless of
    which phase asked for it -- a plain fix, an escalated fix, and the fix
    the scan stage triggers off merged bugbot+compliance findings all do --
    so without `phase` in the key a `main` fix and that scan-stage `bugbot`
    fix on the same unit would resume ONE conversation instead of two
    independent ones. The caller names its own phase; this function never
    derives one.

    `half`, forwarded to `session_store` unchanged, is which caller's
    runtime root this session lives under -- `"dev"` (the default, so every
    call site written before `docs/plans/01-2-session-reuse.md` PR 6 is
    unaffected) or `"plan"`. `workdir` is always the run's own persistent
    root (what anchors the store, survives a driver restart, and is passed
    to `session_store` unchanged); `warm_cwd`, when given, is the directory
    the WARMUP DISPATCH itself runs in instead -- the plan half warms a
    reviewer's session inside that reviewer's own throwaway worktree (PR 6:
    "warming in the reviewer's own worktree is what makes the conversation
    see the right tree") while its session state still lives under the
    run's persistent root, not that worktree, which is removed once the
    dispatch finishes. Omitted, it defaults to `workdir`, matching every
    call site before this parameter existed -- the dev half's own session
    scope is the unit's worktree, so there the two happen to coincide.

    Exempt from `session_store` and from warming entirely, per the sources'
    own exemptions: `role == FINAL_AUDIT_ROLE` (always a fresh session) and
    any provider declaring `supports_session = False` (`ocr`). Both return
    the empty `SessionResolution` without touching the store at all.

    Every other role/tool resolves through `session_store`, keyed by
    `(plan_name, stage_name, phase, role, index)`: an existing entry is
    reused (`new_session=False` -- the id already names an existing
    conversation, including `claude`'s, whose own creating dispatch already
    happened the one time it was warmed) when its stored `tool` still
    matches this dispatch's own `model.adapter`.

    **The tool must match, always.** A caller that re-runs the same command
    with a different `--dev`/`--review`/etc. (a burned-out provider, an
    operator override) resolves to a different tool than the entry a prior
    run warmed under the old one; that entry's `session_id` names a
    conversation on the OLD tool, and handing it to the new tool's
    `build_command` asks that tool to resume a conversation it never
    created -- observed directly as three straight `No conversation found
    with session ID: ...` failures and an `INCONCLUSIVE` abort. Such an
    entry is treated exactly like a missing one: warmed fresh below. For a
    `provider.warmup_required = True` tool the stale entry is overwritten
    immediately, by the `save_session()` call that follows below; for
    `claude`/`muse` it is overwritten instead by the `confirm_session()`
    call the dispatch site makes once ITS dispatch actually uses the fresh
    id (`session_store.confirm_session()`'s own different-`session_id`
    replace) -- either way, nothing here ever hands the stale id back to
    the new tool's `build_command`.

    **A pre-plan entry is judged before either of those checks runs.**
    `_pre_plan_entry()` catches the one shape neither the tool match above
    nor the probe below can: a `provider.warmup_required = False` entry
    (`claude`, `muse`) with no `created_in` at all. After this plan such an
    entry can only have come from `confirm_session()`, which always writes
    `created_in`, so its absence proves the entry predates PR 1 rather than
    naming a healthy current write -- a fact read from the entry itself,
    never asked of the probe (docs/plans/09-session-liveness.md PR 4,
    `[key: plan-level|accepted-already-as-at-attributes-automatic-avoid-bypasses-case-conform]`).
    Such an entry is dropped and reported, and resolution falls through to
    warm fresh exactly as a tool mismatch does. A `provider.warmup_required
    = True` entry is never judged this way: that route never writes
    `created_in` regardless of age (`session_store`'s own module
    docstring), so its absence says nothing.

    **The tool matching is one check; the conversation still existing is
    the other.** A tool match alone does not prove the conversation is
    still there -- its file can be removed, its config root can move, or
    the tool itself can prune it, independently of anything this project
    did. `probe_and_drop_session()` is the second check, run once tool (and,
    on a swappable provider, model) already agree: an ABSENT answer drops
    the stale entry and falls through to warm fresh exactly as a tool
    mismatch does; PRESENT and NOT_KNOWN both resume, as before this check
    existed (docs/plans/09-session-liveness.md PR 2, `[key: probe-scope]`).

    **The model may change, on a provider that says so.** Same tool,
    different `_spec(model)` (an escalation `dev` -> `dev_escalation`, or a
    config edit a live-tunable run picked up between rounds) resumes the
    same conversation when the provider declares
    `session_model_swappable`, and the entry is re-pointed at the new spec.
    That is what an escalation is for: the stronger model inherits every
    turn the weaker one already spent on this PR instead of re-deriving it
    from a blank prompt. Only `claude` declares it today -- `--resume` and
    `--model` are independent flags there, so nothing binds a model to the
    conversation. Every other provider keeps the conservative behavior (a
    model change warms fresh), because "the argv carries the new model"
    does not prove the tool honors it rather than replaying the model the
    conversation was created with.

    A missing (or mismatched) entry is warmed through `warm_fn` (`warmup.warm`
    by default). What happens to the result next SPLITS on
    `provider.warmup_required`. `True` (every tool but `claude`/`muse`): the
    warmup dispatch above already created the conversation, so the entry is
    saved immediately, exactly as before this split existed. `False`
    (`claude`, `muse`): `warm_fn` only minted `outcome.session_id` locally and
    dispatched nothing, so nothing has used that id yet -- no entry is saved
    here at all, and none exists until the caller's own dispatch succeeds and
    calls `confirm_session()` below. Saving here regardless of
    `warmup_required` was the defect this split closes: a `claude`/`muse`
    dispatch that then died left an entry naming a conversation that was
    never created, and every later resolution reused it, `--resume`-ing an id
    the tool had never seen.

    `new_session` is `True` only for a `provider.warmup_required = False`
    warm, and in practice only matters for `claude`: the one tool whose
    `build_command` distinguishes creating a conversation from resuming one
    (`muse` also gets `new_session=True` here, but its `build_command` has no
    such parameter -- the same `--session-id` flag serves both, so the value
    is simply unused).

    A warmup failure is returned UNCHANGED as the `WarmupOutcome` `warm_fn`
    produced -- never classified as one of `DispatchKind`'s three dispatch
    outcomes, which describe a role dispatch, never a warmup (see this
    module's own docstring). The caller (PR 5, PR 6) tells the two results
    apart with `isinstance(result, warmup.WarmupOutcome)`.
    """
    provider = registry.get(model.adapter)

    if role == FINAL_AUDIT_ROLE or not provider.supports_session:
        return SessionResolution()

    existing = session_store.load_session(workdir, plan_name, stage_name, phase, role, index, half=half)
    if existing is not None and existing.get("tool") == model.adapter:
        if _pre_plan_entry(provider, existing):
            # This entry's route always writes `created_in` after this plan
            # (`confirm_session()`, the re-point below); its absence here is
            # not a probe answer to weigh against `[key: probe-unknown-default]`
            # -- it is proof the entry was written before PR 1 and the
            # current contract could not have produced it. Dropped ahead of
            # `probe_and_drop_session()` below, never through it: the probe
            # asks a live provider about a conversation that may still
            # exist, and this rule never asks that question at all.
            entry_path = session_store.session_entry_path(
                workdir, plan_name, stage_name, phase, role, index, half=half,
            )
            session_store.drop(workdir, plan_name, stage_name, phase, role, index, half=half)
            _report_session_discarded(role, f"{model.adapter}'s entry in {entry_path} predates this plan")
        else:
            stored_spec = existing.get("model")
            model_matches = stored_spec == _spec(model)
            if model_matches or provider.session_model_swappable:
                # Tool and model already agree (or the provider allows a
                # re-point) -- before actually reusing, ask the provider whether
                # the conversation itself is still there. `probe_and_drop_session()`
                # loads this same entry again on its own (see its own docstring
                # for why) and, on ABSENT, has already dropped it -- so falling
                # through below is exactly the missing/mismatched-entry path.
                answer = probe_and_drop_session(
                    model=model, role=role, phase=phase, workdir=workdir,
                    plan_name=plan_name, stage_name=stage_name, index=index, half=half,
                )
                if answer is not SessionExistence.ABSENT:
                    if model_matches:
                        return SessionResolution(session_id=existing["session_id"], new_session=False)
                    # Re-point the entry at the model now running on it. Left at
                    # the old spec it would read as a warmup that never
                    # happened, and the comparison above would keep firing
                    # against a model no dispatch is using. The conversation
                    # itself is untouched, so `session_id`, `warmed_at` (when it
                    # was CREATED) and `created_in` (where it was created) all
                    # stay exactly as they were -- `created_in` forwarded from
                    # `existing` rather than dropped, since this is the entry a
                    # `dev` -> `dev_escalation` escalation re-points, and
                    # dropping it here would silently disable PR 2's `claude`
                    # probe for the one role it exists to serve.
                    # `existing.get("created_in")` is `None` for an entry that
                    # never had the field (any warmup-route entry, or one
                    # written before this field existed), and `save_session()`
                    # then omits it exactly as it would for a fresh warmup-route
                    # entry -- re-pointing never ADDS a field the entry never had.
                    session_store.save_session(
                        workdir, plan_name, stage_name, phase, role, index, existing["session_id"],
                        tool=existing["tool"], model=_spec(model),
                        warmed_at=existing.get("warmed_at", ""), created_in=existing.get("created_in"), half=half,
                    )
                    return SessionResolution(session_id=existing["session_id"], new_session=False)
                # ABSENT: fall through and warm fresh, same as a missing entry.

    # `limits` reaches only the default warmup; a `warm_fn` brings its own.
    warm = warm_fn or partial(warmup.warm, limits=limits)
    outcome = warm(model=model, workdir=warm_cwd if warm_cwd is not None else workdir, log_path=log_path)
    if not outcome.ok:
        return outcome

    if provider.warmup_required:
        # The warmup dispatch above already created this conversation, so
        # there is no "used the id successfully" moment left to gate the
        # write on -- saving here, immediately, is unchanged from before this
        # split existed.
        session_store.save_session(
            workdir, plan_name, stage_name, phase, role, index, outcome.session_id,
            tool=outcome.tool, model=outcome.spec, warmed_at=(now_fn or _default_now)(), half=half,
        )
    # `provider.warmup_required is False` (`claude`, `muse`): `warm_fn`
    # above minted `outcome.session_id` locally and dispatched nothing, so
    # no conversation exists yet under that id -- only the caller's own
    # dispatch, next, creates one. Writing an entry here would name a
    # conversation before anything exists to point at, which is exactly the
    # tombstone this split removes: a creating dispatch that then dies would
    # leave the entry behind anyway, and every later resolution would
    # `--resume` an id `claude` never created. `confirm_session()` is the
    # only path that ever writes this id's entry now, called by the
    # dispatch site once that dispatch actually succeeds.
    return SessionResolution(session_id=outcome.session_id, new_session=not provider.warmup_required)


def confirm_session(
    *,
    model: ResolvedModel,
    role: str,
    phase: str,
    workdir: Path,
    plan_name: str,
    stage_name: str,
    session_id: str,
    index: int = 1,
    created_in: str | Path | None = None,
    now_fn=None,
    half: str = "dev",
) -> None:
    """Write the entry for `session_id` once the dispatch that minted it has
    actually used it -- the write `resolve_session()` withholds for a
    `provider.warmup_required = False` provider (`claude`, `muse`; see its
    own docstring). Exposed here, rather than left to each half to call
    `session_store` directly, so neither half builds this store's key on its
    own: `resolve_session()` is already the one place that decides
    warm-or-reuse for one role's session, and the key it builds from is
    subtler than it looks (the store's role field is `model.role`, not
    necessarily the caller's own dispatch role/label -- see
    `pr_cycle.resolve_unit_session()`'s own docstring).

    Same key as `resolve_session()`: `(plan_name, stage_name, phase, role,
    index)` under `half`. `tool`/`model` are recomputed from `model` here
    (`model.adapter`/`_spec(model)`) rather than threaded through from
    `SessionResolution`, which carries neither -- this is the dispatch
    site's own `ResolvedModel`, the same one it just dispatched with.

    `created_in`, when given, is the cwd the CREATING dispatch ran in --
    the dev half's own unit worktree, or the plan half's reviewer worktree
    for that call -- stored relative to `workdir` when it sits inside it
    (`_stored_cwd()`).
    Omitted (the warmup route never calls this at all, so there is no
    caller that omits it on purpose here), no `created_in` reaches the
    entry.

    A call for a key whose stored entry already names this exact
    `session_id` is a no-op (`session_store.confirm_session()`'s own
    contract) -- a caller is free to call this on every dispatch of a role
    that already confirmed once, and the second call changes nothing.
    """
    session_store.confirm_session(
        workdir, plan_name, stage_name, phase, role, index, session_id,
        tool=model.adapter, model=_spec(model), warmed_at=(now_fn or _default_now)(),
        created_in=_stored_cwd(workdir, created_in) if created_in is not None else None, half=half,
    )


def run_role(
    *,
    role: str,
    prompt: str,
    model: ResolvedModel,
    workdir: Path,
    log_path: Path,
    prompt_path: Path,
    timeout: int | None = None,
    limits: dict | None = None,
    session_id: str = "",
    new_session: bool = False,
    run_process_fn=None,
    tracker: DispatchTracker | None = None,
    tracker_key: str | None = None,
    wait_fn=None,
) -> DispatchResult:
    """Dispatch one role via this project's own CLI provider + runner,
    re-running it while the account is exhausted or the provider is short
    of capacity.

    An exhausted account (`DispatchClassification.exhausted`: out of
    credits, a usage or rate limit) is waited out: one short recheck
    (`exhaustion.RECHECK_SECONDS`), then `exhausted_retry_wait_s` between
    attempts, up to `exhausted_retries` re-runs of the same dispatch, from
    `limits` or the module defaults. A model at capacity
    (`at_capacity`) is waited out on its own fixed schedule,
    `exhaustion.at_capacity()`. Each wait is reported. The last result
    stands when the retries run out, so the caller still sees the hard
    blocker it always did. An auth rejection is never waited on. `wait_fn`
    is `exhaustion.retry()`'s.

    `session_id` and `new_session` are threaded through unchanged to
    `provider.build_command` -- this function does not decide either one
    (`resolve_session()` does; see its own docstring). An empty `session_id`
    (the default) reaches the provider exactly as it did before this
    project had sessions at all: no session flag in argv.

    `prompt_path` is where the prompt is written -- unconditionally, for
    every provider (see `_write_prompt_file()`); `_prompt_for_argv()`
    separately decides whether argv itself carries the prompt inline or a
    pointer at this same file, and only for a provider with
    `reads_paths = True`. Every caller sources `prompt_path` from the same
    `reasona.run_artifacts.build_group()` call that already named
    `log_path`, so the two never drift apart the way a second, independent
    derivation could.

    `run_process_fn`, when given, replaces `reasona.agent.runner.run` --
    tests use this the same way `pr_cycle`/`gh_pr` already accept a
    `run_role_fn` override, rather than mocking `subprocess` directly.

    `tracker`, when given, is the caller's own long-lived `DispatchTracker`
    so the per-role consecutive-empty streak survives across dispatches.
    `tracker_key`, when given, is what that streak is recorded under
    instead of the bare `role`; see `classify_dispatch()`'s own docstring
    for why that distinction matters once a caller dispatches several
    differently-labeled roles under one `role` string.
    """
    if session_id and not new_session:
        _compact_if_long(
            role=role, model=model, workdir=Path(workdir), log_path=Path(log_path),
            timeout=timeout if timeout is not None else role_dispatch_timeout(role, limits),
            session_id=session_id, run=run_process_fn or run_process,
        )

    create = new_session

    def _once() -> tuple[DispatchResult, exhaustion.Outage | None]:
        nonlocal create
        result = _run_role_once(
            role=role, prompt=prompt, model=model, workdir=workdir, log_path=log_path,
            prompt_path=prompt_path, timeout=timeout, limits=limits or {}, session_id=session_id,
            new_session=create, run_process_fn=run_process_fn, tracker=tracker,
            tracker_key=tracker_key,
        )
        # A turn that failed overloaded still created its conversation, and
        # creating it again is refused: the re-run resumes it.
        create = create and not conversation_started(log_path, session_id)
        return result, _outage(result.classification, limits)

    return exhaustion.retry(_once, label=role, spec=_spec(model), wait_fn=wait_fn)


def _compact_if_long(
    *, role: str, model: ResolvedModel, workdir: Path, log_path: Path, timeout: int, session_id: str, run,
) -> None:
    """Compact the resumed conversation `session_id` in place when its next
    turn would start above `COMPACT_ABOVE_TOKENS`, before the role's own
    prompt reaches it.

    Example: a fix round resumes main-dev at 420k tokens -> `claude -p
    --resume <id> /compact` writes `r-c2-compact.log` -> the fix prompt
    then resumes the same id from about 80k.

    Only at this boundary, never inside a turn: the role's own work is not
    summarised away halfway through. A size the tool cannot report skips
    the step. A compaction that fails, or leaves the conversation no
    smaller, is reported and the role resumes the conversation whole.
    """
    provider = registry.get(model.adapter)
    if provider.compact_prompt is None:
        return

    before = provider.context_tokens(session_id, created_in=str(workdir))
    if before is None or before <= COMPACT_ABOVE_TOKENS:
        return

    compact_log = log_path.with_name(f"{log_path.stem}{_COMPACT_LOG_SUFFIX}{log_path.suffix}")
    cmd = provider.build_command(
        prompt=provider.compact_prompt, model=model.model, effort=model.effort, workdir=str(workdir),
        timeout_seconds=timeout, session_id=session_id, new_session=False,
    )
    result = run(
        cmd, cwd=str(workdir), timeout=timeout, outfile=str(compact_log), mode=provider.exec_spec.mode,
        merge_logs=provider.exec_spec.merge_logs, env=_child_env(),
    )

    after = provider.context_tokens(session_id, created_in=str(workdir))
    if result.rc != 0 or result.timed_out or after is None or after >= before:
        console.report(role, f"compacting the conversation ({before:,} tokens) failed -- resuming it whole; see {compact_log}")
        return
    console.report(role, f"compacted the conversation from {before:,} to {after:,} tokens")


def _child_env() -> dict[str, str]:
    """The environment every dispatch's child process runs with."""
    return env_mod.filtered_env(env_section.child(dict(os.environ)))


def conversation_started(log_path: Path, session_id: str) -> bool:
    """Whether the dispatch that wrote `log_path` got as far as creating
    the conversation `session_id` names.

    `claude`'s contract: `--session-id` CREATES a conversation and
    `--resume` CONTINUES one, and `--session-id` a second time for the same
    id fails outright ("Session ID ... is already in use"). So a dispatch
    re-run under an id it was asked to create has to know whether the
    first attempt did.

    The log existing is evidence of nothing -- the runner opens it before
    the child is spawned, and a CLI that never started still leaves one. The
    id ITSELF in the log is evidence: `claude`'s leading `init` event echoes
    it verbatim, and nothing else could have written a locally generated
    uuid there.
    """
    if not session_id or not Path(log_path).is_file():
        return False
    return session_id in Path(log_path).read_text(encoding="utf-8", errors="replace")


def _outage(classification: DispatchClassification | None, limits: dict | None) -> exhaustion.Outage | None:
    """The wait `classification` earns, or `None` for one time does not fix."""
    if classification is None or classification.marker is None:
        return None
    if classification.exhausted:
        return exhaustion.exhausted(classification.marker, limits)
    if classification.at_capacity:
        return exhaustion.at_capacity(classification.marker)
    return None


def _run_role_once(
    *,
    role: str,
    prompt: str,
    model: ResolvedModel,
    workdir: Path,
    log_path: Path,
    prompt_path: Path,
    timeout: int | None,
    limits: dict,
    session_id: str,
    new_session: bool,
    run_process_fn,
    tracker: DispatchTracker | None,
    tracker_key: str | None,
) -> DispatchResult:
    """One dispatch of `run_role()` -- see its docstring."""
    run = run_process_fn or run_process

    provider = registry.get(model.adapter)
    workdir = Path(workdir)
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path = Path(prompt_path)

    effective_timeout = timeout if timeout is not None else role_dispatch_timeout(role, limits)
    _write_prompt_file(prompt, prompt_path)
    argv_prompt = _prompt_for_argv(prompt, prompt_path) if provider.reads_paths else prompt
    cmd = provider.build_command(
        prompt=argv_prompt,
        model=model.model,
        effort=model.effort,
        workdir=str(workdir),
        timeout_seconds=effective_timeout,
        session_id=session_id,
        new_session=new_session,
    )

    started_at = time.time()
    dispatch_started_at = time.monotonic()
    result = run(
        cmd,
        cwd=str(workdir),
        timeout=effective_timeout,
        outfile=str(log_path),
        mode=provider.exec_spec.mode,
        merge_logs=provider.exec_spec.merge_logs,
        env=_child_env(),
    )
    duration_seconds = time.monotonic() - dispatch_started_at
    # From the runner's own report, never from `rc == 124` alone: a child
    # can return 124 on its own, and the two cases call for opposite
    # responses downstream (`pr_cycle._status_for_failed_dispatch()`).
    # And never from the log either -- `log_text` below is the AGENT's
    # stream, which carries whatever files the role read; recovering the
    # fact by searching it for `runner`'s own marker reported roles killed
    # while they exited 0 well inside budget, because
    # `docs/ARCHITECTURE.md` documents that marker verbatim. `run()`
    # performed the kill, so `run()` states it.
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    if result.timed_out:
        # Distinct from an ordinary nonzero-exit dispatch, which reads
        # identically otherwise (`error_detail`'s own `dispatch exit=124`
        # requires knowing 124 is this module's own timeout convention, by
        # hand, to actually mean anything). `runner.run()` itself also
        # writes `[TIMED OUT after {timeout}s]` into the log -- punctuation
        # for a human reading the file, not the source read here.
        console.report(role, f"dispatch timed out after {effective_timeout}s")

    tracker = tracker if tracker is not None else DispatchTracker()
    key = tracker_key or role

    if not log_path.is_file():
        # Defensive: `runner.run` always opens `outfile` for writing before
        # it does anything else, so this should be unreachable in practice.
        # Kept as an explicit check anyway -- a dispatch that produced
        # nothing must be a reported failure, never a quiet success.
        count = tracker.record(key, empty=True)
        return DispatchResult(
            returncode=1,
            stderr_tail=f"no output at {log_path.name}: dispatch produced no log file",
            duration_seconds=duration_seconds, started_at=started_at, timed_out=result.timed_out,
            classification=DispatchClassification(_empty_kind(count), consecutive_empty=count),
        )

    # The read above serves the diagnostic tail and the classification --
    # the timeout fact is `run()`'s, not this text's. `classify_dispatch()`
    # still does its own
    # read for a standalone caller that has no `run_role()` result to reuse.
    classification = _classify_log_text(log_text, tracker_key=key, adapter=model.adapter, tracker=tracker)
    tail = log_text.strip()[-400:]
    return DispatchResult(
        returncode=result.rc, stderr_tail=tail, duration_seconds=duration_seconds,
        started_at=started_at, timed_out=result.timed_out,
        classification=classification,
    )
