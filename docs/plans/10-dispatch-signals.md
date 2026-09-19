---
plan: dispatch-signals
index_family: arabic
pr_units:
  - index: 1
    title: "Read claude's rate-limit verdict from its own field"
    type: fix
    depends_on: []
    files:
      - reasona/agent/dispatch.py
      - reasona/agent/providers/base.py
      - reasona/agent/providers/claude.py
      - reasona/agent/warmup.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - tests/agent/test_dispatch.py
      - tests/agent/test_providers.py
      - tests/agent/test_warmup.py
    acceptance:
      - id: AC-1-1
        cmd: "uv run --extra test pytest -q tests/agent/test_dispatch.py tests/agent/test_providers.py"
        expect: exit0
      - id: AC-1-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-1-3
        cmd: "grep -n 'def structured_marker' reasona/agent/providers/base.py"
        expect: exit0
      - id: AC-1-4
        cmd: "grep -n 'overageStatus\\|overageDisabledReason' reasona/agent/dispatch.py"
        expect: exit_nonzero
  - index: 2
    title: "Scan only named diagnostic keys in claude's log"
    type: fix
    depends_on: [1]
    files:
      - reasona/agent/dispatch.py
      - reasona/agent/providers/claude.py
      - reasona/agent/providers/base.py
      - reasona/plan/orchestrate.py
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/agent/test_dispatch.py
    acceptance:
      - id: AC-2-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_dispatch.py"
        expect: exit0
      - id: AC-2-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-2-3
        cmd: "grep -n '_DIAGNOSTIC_KEYS' reasona/agent/providers/claude.py"
        expect: exit0
      - id: AC-2-4
        cmd: "grep -n 'wire_tool_inputs' reasona/agent/providers/claude.py"
        expect: exit_nonzero
      - id: AC-2-5
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py -k claude_diagnostic_keys"
        expect: exit0
      - id: AC-2-6
        cmd: "grep -rn '_ROLE_EVENT_TYPES\\|_ROLE_AUTHORED_BLOCK_KEYS\\|_TOOL_WRAPPER_KEYS\\|_SYSTEM_PAYLOAD_KEYS\\|_redact_block\\|_redact_content' reasona tests"
        expect: exit_nonzero
  - index: 3
    title: "Scan only named diagnostic keys in codex's log"
    type: fix
    depends_on: [2]
    files:
      - reasona/agent/dispatch.py
      - reasona/agent/providers/codex.py
      - reasona/agent/providers/base.py
      - docs/ARCHITECTURE.md
      - tests/agent/test_providers.py
      - tests/agent/test_dispatch.py
    acceptance:
      - id: AC-3-1
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py tests/agent/test_dispatch.py"
        expect: exit0
      - id: AC-3-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-3-3
        cmd: "grep -n '_DIAGNOSTIC_KEYS' reasona/agent/providers/codex.py"
        expect: exit0
      - id: AC-3-4
        cmd: "grep -rn '_ROLE_AUTHORED_ITEM_KEYS\\|_ROLE_ITEM_TYPES' reasona tests"
        expect: exit_nonzero
      - id: AC-3-5
        cmd: "uv run --extra test pytest -q tests/agent/test_providers.py -k codex_diagnostic_keys"
        expect: exit0
  - index: 4
    title: "Recognize codex's own out-of-credits report"
    type: fix
    depends_on: [3]
    files:
      - reasona/agent/providers/codex.py
      - docs/ARCHITECTURE.md
      - docs/INSTALL.md
      - tests/agent/test_dispatch.py
      - tests/agent/test_providers.py
    acceptance:
      - id: AC-4-1
        cmd: "uv run --extra test pytest -q tests/agent/test_dispatch.py tests/agent/test_providers.py"
        expect: exit0
      - id: AC-4-2
        cmd: "uv run --extra test pytest -q"
        expect: exit0
      - id: AC-4-3
        cmd: "grep -n 'def structured_marker' reasona/agent/providers/codex.py"
        expect: exit0
      - id: AC-4-4
        cmd: "uv run --extra test pytest -q tests/agent/test_dispatch.py -k out_of_credits_is_not_a_shared_marker"
        expect: exit0
---

# Dispatch signals

`classify_dispatch()` decides whether a dispatch hit an exhausted or rejected account by searching the
dispatch log for literal phrases. What it searches is `Provider.diagnostic_text()`'s view of the log,
which for `claude` and `codex` is the log with a hand-kept list of role-authored fields removed. That list
is a blocklist: a field the CLI adds tomorrow is scanned until an incident shows it carries role text. It
has been patched after each incident in *Blocklist patches, each after an incident*. And where the CLI
already reports its verdict in a typed field, the classifier still reaches it by matching the field's
serialized text.

The same measurement shows the opposite failure too. `codex` reports an exhausted workspace in words the
marker list does not contain, so every one of those dispatches is classified as healthy and retried.

This plan turns both around. PR 1 reads `claude`'s rate-limit verdict from `rate_limit_info.status`
instead of from text. PR 2 and PR 3 replace each provider's blocklist with an allowlist of the keys that
carry the CLI's own diagnostics, so a new field is excluded until someone admits it. PR 4 reads `codex`'s
own exhaustion report from its error events. Each PR's design notes state why it follows the one before.

Rollback order is the manifest's `depends_on` graph: reverting a PR first reverts every merged PR that
descends from it, in reverse dependency order. Each PR's **Rollback** note states only what its own revert
restores.

## Background

### How a dispatch is classified today

`dispatch.run_role()` runs the provider, reads the log once, and calls `_classify_log_text()`. That
function calls `_scan_markers(_scan_target(log_text, adapter))`. `_scan_target()` resolves the provider
by adapter name and returns `provider.diagnostic_text(log_text)`. `_scan_markers()` runs each of
`_MARKER_PATTERNS` over that text case-insensitively and returns the first match.

A match returns `DispatchKind.MODEL_UNAVAILABLE` with the matched text as `marker`. Both halves treat it
as a hard blocker that never retries: `pr_cycle.run_role()` raises `ModelUnavailableAbort`, and
`plan/orchestrate.dispatch_role()` raises `AbortRun`. `DispatchKind`'s own docstring says the kind is
decided "whatever its exit code", so `returncode` takes no part.

`Provider.diagnostic_text()` returns the log unchanged by default. `claude` and `codex` override it with
`redact_json_lines(raw_output, _redact_event)`, which decodes each JSON line, lets `_redact_event()`
rewrite it, and keeps every non-JSON line verbatim.

- `claude._redact_event()` removes `text`/`input`/`content`/`thinking` from content blocks of `assistant`
  and `user` events, pops `tool_use_result` and `wire_tool_inputs`, drops `result` from a successful
  `result` event, narrows an `allowed` `rate_limit_event` to its status, and removes
  `_SYSTEM_PAYLOAD_KEYS` from `system` events. Every other key, and every other event type, passes.
- `codex._redact_event()` removes `_ROLE_AUTHORED_ITEM_KEYS` from items whose type is in
  `_ROLE_ITEM_TYPES`. Every other event passes whole.

### Blocklist patches, each after an incident

Each patch below added one entry to `claude`'s blocklist after a dispatch that ended `PASS` was
classified `MODEL_UNAVAILABLE`:

| Commit | Field that leaked | What it carried |
|---|---|---|
| `a2cc2cc` | `rate_limit_event.rate_limit_info.overageStatus` | the account's overage setting, present on every event |
| `7f31ede` | `user.tool_use_result` | an Edit's `originalFile`, holding a test fixture's `out_of_credits` literal |
| `488510e` | `system` payload keys | a skill description reading "rate limits" |
| `69763f5` (#43) | `assistant.wire_tool_inputs` | an Edit's `new_string`, a mock fixture reading "rate limited" |

Every one followed a blocked unit, and every one fixed only the field named in the incident. The two
tool-result fields are second copies of data `message.content` already carries, attached as top-level
siblings the content-block walk never reaches. Nothing in the blocklist's shape would have found either
before it leaked.

### Which fields carry a verdict

Measured across this repository's and `target-repo`'s `.reasona/log` trees (figures
non-normative; remeasure at startup): 2234 `claude` logs and 876 `codex` logs.

`claude` writes these event types, with these keys, among others:

```
rate_limit_event    rate_limit_info{status, rateLimitType, resetsAt, overageStatus, ...}
result              subtype, is_error, result, errors, api_error_status, terminal_reason, usage, ...
system/api_retry    attempt, error, error_status, max_retries, retry_delay_ms
system/init         cwd, model, tools, skills, slash_commands, plugins, mcp_servers, agents, ...
assistant           message, error, is_api_error_message, wire_tool_inputs, tool_use_meta, ...
user                message, tool_use_result, ...
```

`rate_limit_info.status` took three values: `allowed`, `allowed_warning`, and `rejected`. `rejected`
appeared in two logs. Both were real exhaustions, and both also carried `api_error_status: 429` on the
`result` event and `error: "rate_limit"` on an `assistant` event. Today both are caught only because the
rejected event also carries `"overageStatus":"rejected"`. That value is the account's overage setting,
not the request's outcome, which is exactly why `a2cc2cc` had to exclude it from the `allowed` case. An
account with overage enabled would carry a different value, and its exhaustion would not be caught. The
`result` text of one of them, `You've hit your session limit`, matches no marker.

`result.is_error` is `true` in more cases than exhaustion. The measured cases include `API Error: 529
Overloaded`, a transient server fault, and the lost conversation that `09-session-liveness` handles
(`errors: ["No conversation found with session ID: ..."]`). `is_error` therefore cannot classify a
dispatch as unavailable by itself. It already does the one job it can do, which is to decide whether the
`result` text belongs to the CLI (a failure report) or to the role (an echo of its answer).

`codex` reports failures in these shapes, all written by the CLI:

```
{"type":"error","message":"Your workspace is out of credits. Ask your workspace owner to refill ..."}
{"type":"turn.failed","error":{"message":"Your workspace is out of credits. ..."}}
{"type":"item.completed","item":{"id":"...","type":"error","message":"..."}}
```

### What the marker list misses

Running today's classifier over those logs (figures non-normative): 15 `codex` logs carrying `Your workspace is out of credits`
are all classified `COMPLETED`. The marker is `out_of_credits`, with underscores, and none of `usage
limit`, `rate limit` or `quota` appears in the message. One reviewer role was re-dispatched six times in a
row against an exhausted workspace (`main-c0-review1-log_codex_*.prev1` through `.prev6`), each time
classified healthy. Three more logs carry `Selected model is at capacity`, also `COMPLETED`, which
`## Outside this plan` records.

### Where stderr goes

`runner.run()` inherits stderr for a PIPE provider without `merge_logs`, which covers `claude` and
`codex`. Their stderr never reaches the log, so no allowlist can drop a stderr signal: the scan never saw
one. Non-JSON lines that do reach the log — the done marker, a truncated final line — stay verbatim
through `redact_json_lines()`, and this plan keeps that.

### Relation to 09-session-liveness

Work on this plan starts only after `09-session-liveness` has merged to the trunk. 09 adds
`Provider.session_exists()` to `providers/base.py`, `claude.py` and `codex.py`, and `RoleStatus.SESSION_LOST`
in `pr_cycle`/`cycle_gate`, where `merge()` ranks a genuine `ERROR` above `SESSION_LOST`. This plan edits
the same provider modules and `dispatch.py` for different methods, so it is written against the tree 09
leaves behind. One premise carries over as a constraint: a `claude` log whose failed `result` reports a
lost conversation must never classify as `MODEL_UNAVAILABLE` here, because that would turn every lost
conversation into the hard abort 09's precedence gives an unavailable provider. PR 1's and PR 2's tests
pin it.

## PR 1: Read claude's rate-limit verdict from its own field

**Items**:

- [ ] Add `Provider.structured_marker(raw_output) -> str | None` to `providers/base.py`. It returns the
      evidence for an exhausted or rejected account that the provider reads from a field of the CLI's own
      events, or `None`. The base implementation returns `None`. Every implementation never raises, the
      rule `extract_result` and `diagnostic_text` already follow.
- [ ] Implement it for `claude`: it returns `rate_limit_info.status=rejected` if any `rate_limit_event`
      in the log has `rate_limit_info.status` `rejected`, wherever it sits among other events. A
      `rate_limit_event` with any other status (`allowed`, `allowed_warning`), a line that does not
      decode, and an event without `rate_limit_info` are skipped; `None` is returned only when no
      rejected event is found in the whole log.
- [ ] `classify_dispatch()` consults the provider's structured verdict before the marker scan. A
      non-`None` answer classifies `MODEL_UNAVAILABLE` with that answer as `marker`, and like a marker
      match it neither advances nor resets the empty streak.
- [ ] `claude`'s diagnostic text holds no `rate_limit_event` line. The status it carried is now read from
      the field, and every other key in it is account telemetry.
- [ ] Retire `"overageStatus":"rejected"` and `overageDisabledReason` from `_MARKER_PATTERNS`. In a
      `claude` log their measured occurrences sit only in `rate_limit_event`, which leaves the scan
      above; the same strings nested elsewhere, such as in a `system` event's `error`, still reach the
      scan but no longer match. This PR gives that unmeasured shape up deliberately (see Design). With
      the two markers goes their footprint:
      - the compact-separator paragraph in `redact_json_lines()` that cites the first as its reason is
        restated with the reason that remains, which is that a quoted `marker` must read exactly as the
        log does;
      - `test_redact_json_lines_preserves_compact_json_markers` is rewritten to pin that remaining
        reason (see Tests), because every marker left in the list matches with or without a space after
        `:`;
      - `test_claude_diagnostic_text_keeps_a_rejected_rate_limit_events_markers` and
        `test_claude_diagnostic_text_drops_an_allowed_rate_limit_events_overage_fields`, which pin the
        narrowing this PR removes, replaced by the tests below;
      - the two entries in `tests/agent/test_dispatch.py`'s `_MARKER_TEXTS`, so
        `test_classify_each_named_marker_as_model_unavailable_verbatim` keeps every remaining marker case
        and drops only these two;
      - the comment in `test_classify_an_allowed_dispatch_as_completed_despite_overage_disabled` that
        calls `"overageStatus":"rejected"` a live verbatim marker; the test itself stays, now passing
        through the structured path;
      - the `rate_limit_event` comment in `claude._redact_event()` that cites the marker, which goes with
        the branch it annotates;
      - the descriptions of the classifier that name the marker scan as its only path or call the list
        `worker.md`'s markers verbatim: the comment above `dispatch._MARKER_PATTERNS`, `DispatchKind`'s
        docstring, and the docstrings of `classify_dispatch()` and `_scan_target()`. After this PR they
        name both paths, and the list as `worker.md`'s markers minus the two this PR retires.
- [ ] Rewrite `docs/INSTALL.md`'s hard-blocker contract. It defines every hard blocker as a literal
      marker or an empty-log streak. It now names two separate triggers: a provider-structured verdict
      (for `claude`, `rate_limit_info.status=rejected`, quoted in that form) and a literal text marker
      from the list the two retired entries leave.
- [ ] Update `DispatchClassification.marker`'s comment: a structured answer names the field and the value
      the CLI wrote rather than quoting a matched phrase.
- [ ] After this PR, the `Provider` contract's descriptions of itself match the methods `Provider`
      defines, `structured_marker()` included: `providers/base.py`'s module docstring, the `Provider`
      class docstring, and the `providers/` row of `docs/ARCHITECTURE.md`'s module table. Each names
      every `Provider` method or refers to the class for the list, and the row names every registered
      provider or refers to the registry. None of them calls every method pure, because the session
      probes (`session_exists()`, `session_gap()`) read a tool's on-disk store; they state instead that
      no method spawns the CLI or writes. The row points at the new section.
- [ ] Add a `docs/ARCHITECTURE.md` section for the structured verdict. It records that the two retired
      markers are a deliberate departure from `worker.md`'s verbatim marker list, and that the departure
      also removes them from the plain-transcript providers' whole-log scan, where no occurrence has been
      measured.

**Design / cross-PR notes**: `_classify_log_text()` consults `structured_marker()` before
`_scan_markers()` and resolves the provider once for both calls. `_scan_target()` today does the registry
lookup itself, and a second lookup would be a second copy of the unknown-adapter fallback. `claude`'s
`_redact_event()` returns `None` for a `rate_limit_event`, which `redact_json_lines()` already treats as
"drop this line".

`structured_marker()` walks the log's JSON lines with the same skip-a-bad-line tolerance
`warmup._iter_json_lines()` already applies. That walk moves into `providers/base.py`, where both
`structured_marker()` implementors can share it, rather than being written again; PR 4 reuses it.
`warmup.py` already imports from `providers/base.py`, so its callers (`_extract_codex()`,
`_extract_agy()`) import the moved walk and `warmup.py`'s own copy is deleted with no import cycle.
`tests/agent/test_warmup.py` keeps passing unchanged, which pins that the callers' behavior did not
move with the code.

The retired markers' only other `claude` shape is the one
`test_redact_json_lines_preserves_compact_json_markers` builds by hand: `overageStatus` inside a `system`
event's `error` object. It is a fixture, not a measured log line. The measurement in *Which fields carry a
verdict* found `"overageStatus":"rejected"` only on `rate_limit_event`; the dev remeasures that at
startup, and a `claude` log carrying either retired string elsewhere stops this PR for a human. A billing block reported in that
nested shape would therefore be classified `COMPLETED` after this PR, a signal given up knowingly; the
`docs/ARCHITECTURE.md` section records it with the departure. Reading it structurally would add a second
structured field with no measured case, the reason `api_error_status` is not read either.

Only `rate_limit_info.status` is read structurally. `api_error_status: 429`
and `assistant.error: "rate_limit"` occurred in the same two logs as `rejected` and nowhere else, so they
add no measured case. They stay readable in the scan surface (PR 2 keeps both keys), but nothing
classifies on them.

`result.is_error` is deliberately not a structured signal (see *Which fields carry a verdict*). A
classifier that treated it as one would block on a transient 529 and on 09's lost conversation.

The marker scan stays for every provider. `codex`'s failures carry free text and no code, and the
plain-transcript providers have no structure at all. PR 4 is the second implementor of
`structured_marker()`.

For the plain-transcript providers, the two retired strings are `claude` field names. They reach those
logs only if a role quotes them, which would be the false positive this plan exists to remove.

**Tests (positive + negative)**: log files written to `tmp_path`, `classify_dispatch()` called with
`adapter="claude"`, as the existing tests do.

Positive: a `rate_limit_event` with `status: rejected` classifies `MODEL_UNAVAILABLE` with marker
`rate_limit_info.status=rejected`, whatever its `overageStatus` holds, including no `overageStatus` at
all; a log with an `allowed` and an `allowed_warning` `rate_limit_event` before a `rejected` one
classifies `MODEL_UNAVAILABLE` with that marker; `structured_marker()` on the base class returns `None` for any input; a compact JSON line carrying a
non-ASCII string survives `redact_json_lines()` byte for byte, with no space inserted after `:` or `,`
and no `\uXXXX` escape.

Negative: `status: allowed` with `overageStatus: rejected` classifies `COMPLETED`; `status:
allowed_warning` classifies `COMPLETED`; `claude`'s diagnostic text holds no `rate_limit_event` line; a
malformed line and an empty log make `structured_marker()` return `None` without raising; a structured
answer leaves the empty-streak counter untouched; a failed `result` whose `errors` reports a lost
conversation, with no rejected event, does not classify `MODEL_UNAVAILABLE`. Two negatives are
parameterized over both retired markers, `"overageStatus":"rejected"` and `overageDisabledReason`, so
each proves the retirement for both names rather than one: a plain-transcript log containing the
marker classifies `COMPLETED`, and a `claude` `system` error event whose `error` holds the marker
classifies `COMPLETED`, pinning the given-up shape. The allowed-event test above cannot stand in for
them, because the whole `rate_limit_event` is dropped before the scan.

`test_classify_still_catches_a_rejected_rate_limit_event` keeps its `kind` assertion unchanged. Its
`marker` assertion changes to the structured form, because the evidence now comes from the field.

**Rollback**: Revert the commit, after its descendants per the plan's rollback order. The two markers
and the `rate_limit_event` narrowing return. Reverting it alone would break PR 2 (its allowlist drops
`rate_limit_event`, so a rejected event would reach neither path) and PR 4 (it implements the
`structured_marker()` this PR adds).

## PR 2: Scan only named diagnostic keys in claude's log

**Items**:

- [ ] Replace `claude._redact_event()`'s blocklist with `_DIAGNOSTIC_KEYS`, a table from event type to
      the keys kept for it. Every key not in the entry is dropped, and an event type whose entry is
      empty is dropped whole. The table below is exhaustive over the event types it names:

      | Event type | Keys kept |
      |---|---|
      | `system` | `type`, `subtype`, `error`, `error_status` |
      | `assistant` | `type`, `error`, `is_api_error_message` |
      | `user` | (dropped) |
      | `result` | `type`, `subtype`, `is_error`, `api_error_status`, `terminal_reason`; plus `result` and `errors` only when `is_error` is true |
      | `rate_limit_event` | (dropped, per PR 1) |

      An event type the table does not name keeps `type`, `subtype`, and any top-level `error` or
      `errors` key, and drops the rest, as `[key: unknown-event-type]` decided.
- [ ] Delete what the table replaces: `_ROLE_EVENT_TYPES`, `_ROLE_AUTHORED_BLOCK_KEYS`,
      `_TOOL_WRAPPER_KEYS`, `_SYSTEM_PAYLOAD_KEYS`, `_redact_block()`, `_redact_content()`, and the
      `tool_use_result`/`wire_tool_inputs` branches. Their incident notes move into the
      `docs/ARCHITECTURE.md` section as the reason the table exists. They do not stay beside code that
      no longer names those fields. The deleted names leave two comments elsewhere pointing at nothing,
      and both are rewritten here:
      - `orchestrate.dispatch_role()`'s comment on why the session id in the log is real evidence
        argues from `"system"` not being in `_ROLE_EVENT_TYPES`. It is restated without the name: the
        log at `log_path` is the CLI's own output, and `diagnostic_text()` filters only the classifier's
        view of it, never the file;
      - `test_claude_diagnostic_text_drops_an_edit_tool_use_results_original_file`'s comment, which
        says `_redact_content`'s walk never reaches `tool_use_result`, is restated as the allowlist
        dropping the `user` event whole.
      AC-2-6 checks that none of the deleted names remains under `reasona/` or `tests/`.
- [ ] Rewrite the descriptions of the diagnostic surface from "the role's words are removed" to "only the
      CLI's named diagnostic keys are kept": the module docstring's paragraph on `diagnostic_text`,
      `Provider.diagnostic_text()`'s docstring, the `providers/` row of `docs/ARCHITECTURE.md`'s module
      table ("the tool's own status chatter with the role's own words redacted out"), and
      `dispatch._http_status_pattern()`'s docstring, whose claim that a JSON-line provider's redaction
      "drops role-authored TEXT, not numeric fields" stops holding for `claude` once `usage` and every
      other unnamed numeric field is dropped.
- [ ] Replace `test_claude_diagnostic_text_drops_role_content_and_keeps_system_events`. Its last
      assertions pin the blocklist's defining property, that scaffolding such as `cwd`, a tool name and
      `stop_reason` survives, and the allowlist removes exactly that property. The replacement is the
      table test below.

**Design / cross-PR notes**: This is the change #44 asks for. It changes the default for an unseen field
from "scanned" to "not scanned", so the next field that carries role text cannot cause a block.

The cost is the opposite failure: a diagnostic the CLI adds under a new key is not scanned until someone
adds it to the table. The table is built from the keys every measured genuine signal used: `system.error`
(an error or api_retry event), `assistant.error`, and the failed `result`'s own text and `errors`. A key
added later is a one-line table entry with a test, which is the same cost the blocklist paid, but after a
missed signal rather than after a blocked healthy run.

This PR follows PR 1. The `rate_limit_event` row keeps PR 1's removal, and both PRs rewrite
`claude._redact_event()`.

If a key-filtering helper is shared with PR 3, it goes into `providers/base.py` beside
`redact_json_lines()`, and PR 3 reuses it rather than writing a second one.

Tests that pin a role-text absence or a genuine-signal presence keep their assertions unchanged, and must
keep passing:
`test_claude_diagnostic_text_drops_an_edit_tool_use_results_original_file`,
`test_claude_diagnostic_text_drops_wire_tool_inputs`, `test_claude_diagnostic_text_keeps_a_failed_results_own_reason`,
`test_claude_diagnostic_text_drops_a_system_events_payload`,
`test_claude_diagnostic_text_keeps_a_system_events_own_diagnostics`, and the `classify_dispatch` tests in
`tests/agent/test_dispatch.py`.

**Tests (positive + negative)**: `diagnostic_text()` and `classify_dispatch()` over hand-built JSON lines,
as the existing tests do.

Table test: `test_claude_diagnostic_keys_*`, one case per row of the table and one for an unnamed event
type, each asserting that the output keys equal exactly that row's kept set. AC-2-5 runs it, so a row
without a case, or a case without a row, is visible.

Positive: a `system` error event's `error` survives and classifies `MODEL_UNAVAILABLE` on a marker; an
api_retry's `error` and `error_status` survive; a failed `result`'s `result` and `errors` survive; an
unnamed event type's `error` survives; the done marker and a non-JSON line survive verbatim.

Negative: a key the table does not name, added to each event type (for example
`assistant.some_future_field: "rate limit"`), is absent from the output and classifies `COMPLETED`; an
unnamed event type's non-error key reading `rate limit` is absent; a `user` event is absent whole; a
successful `result`'s text is absent; a failed `result` carrying
`errors: ["No conversation found with session ID: ..."]` classifies not `MODEL_UNAVAILABLE`; a failed
`result` reading `API Error: 529 Overloaded` classifies not `MODEL_UNAVAILABLE`.

**Rollback**: Revert the commit, after its descendants per the plan's rollback order. The blocklist
returns, with its patches. PR 1 stands and does not depend on this PR.

## PR 3: Scan only named diagnostic keys in codex's log

**Items**:

- [ ] Replace `codex._redact_event()`'s blocklist with `_DIAGNOSTIC_KEYS`, in the same shape as PR 2's
      table. The two tables below are exhaustive over the event and item types they name. Event types:

      | Event type | Keys kept |
      |---|---|
      | `error` | `type`, `message` |
      | `turn.failed` | `type`, `error.message` |
      | `thread.started` | `type` |
      | `turn.started` | `type` |
      | `turn.completed` | `type` |
      | `item.started` | `type`, and `item` per the item table |
      | `item.updated` | `type`, and `item` per the item table |
      | `item.completed` | `type`, and `item` per the item table |

      Item types, for every event row above that refers to the item table:

      | Item type | Keys kept |
      |---|---|
      | `error` | `item.type`, `item.message` |
      | `agent_message` | (event dropped) |
      | `reasoning` | (event dropped) |
      | `command_execution` | (event dropped) |
      | `file_change` | (event dropped) |
      | `patch_apply` | (event dropped) |
      | `mcp_tool_call` | (event dropped) |
      | `todo_list` | (event dropped) |
      | `web_search` | (event dropped) |

      An event type the event table does not name follows `[key: unknown-event-type]`'s decision, as in
      PR 2. An item type the item table does not name drops its event whole: a tool's error returned to
      the role also sits inside an item, so an unseen item type's `error` is not the CLI's own.
- [ ] Delete what the tables replace: `_ROLE_ITEM_TYPES` and `_ROLE_AUTHORED_ITEM_KEYS`, and the module
      comments that describe them. Remove the same names from the comments in
      `test_codex_diagnostic_text_drops_todo_list_and_web_search_payloads` and in
      `test_redact_json_lines_preserves_compact_json_markers`'s `codex` line.
- [ ] `mcp_tool_call` items carry an `item.error`. It is the error a tool returned to the role, not
      the CLI's own, so it is dropped with the rest of the item. Name this in the table's comment,
      because the key name reads like a diagnostic.
- [ ] `test_redact_json_lines_preserves_compact_json_markers`'s `codex` line, as PR 1 leaves it, still
      passes with its marker read through PR 3's tables (see Design).
- [ ] Extend `dispatch._http_status_pattern()`'s docstring, as rewritten by PR 2, to cover `codex`.
- [ ] Extend the `docs/ARCHITECTURE.md` section PR 2 added.

**Design / cross-PR notes**: If PR 1's rewrite of `test_redact_json_lines_preserves_compact_json_markers`
leaves the `codex` line's marker in a key of its own on an `error` item, that key is dropped by the item
table, so the marker moves into `item.message`.

`codex` keeps only the shapes in which it reports its own failures. The
item-level `error` includes benign warnings, such as the measured `Under-development features enabled`
notices, which match no marker and cost nothing. The `todo_list` and `web_search` leaks the current
comment records were closed after the fact by adding keys to the blocklist. Under the tables, those item
types are dropped by default.

This PR follows PR 2. Both edit `tests/agent/test_providers.py`, `dispatch._http_status_pattern()`'s
docstring and the same `docs/ARCHITECTURE.md` section, and this PR reuses any key-filtering helper PR 2
places in `providers/base.py` rather than writing a second one. The shared files make the order
unavoidable, so the edge is explicit rather than left to `files` serialization.

**Tests (positive + negative)**: same shape as PR 2.

Table test: `test_codex_diagnostic_keys_*`, one case per row of each table, one for an unnamed event
type and one for an unnamed item type, each asserting the exact kept keys or the dropped line. AC-3-5
runs it.

Positive: each failure shape in *Which fields carry a verdict* keeps its `message`; a `rate limit
exceeded` item error still classifies `MODEL_UNAVAILABLE` with marker `rate limit`
(`test_classify_excludes_a_codex_agent_message_but_keeps_an_error_item` unchanged); the done marker
survives.

Negative: `agent_message`, `command_execution`, `file_change`, `mcp_tool_call`, `todo_list` and
`web_search` items carrying marker words are absent from the output and classify `COMPLETED`; an
`mcp_tool_call`'s `item.error` reading `quota exceeded` is absent; an unnamed item type carrying an
`error` reading `rate limit` is absent; a key the table does not name on an `error` event is absent;
`thread.started`'s `thread_id` is absent.

**Rollback**: Revert the commit, after its descendants per the plan's rollback order. `codex` returns to
its blocklist. PR 2 is unaffected, including any helper it placed in `providers/base.py`.

## PR 4: Recognize codex's own out-of-credits report

**Items**:

- [ ] Implement `structured_marker()` (PR 1's contract) for `codex`, as `[key: credit-marker-scope]`
      decided. It returns the first of these whose text contains `out of credits` case-insensitively,
      as `<field>=<text>` with the CLI's text verbatim:
      - an `error` event's `message`, as `message=...`;
      - a `turn.failed` event's `error.message`, as `error.message=...`;
      - an `error` item's `message`, as `item.message=...`, only inside an event whose type is one of
        PR 3's event-table rows that refer to the item table.
      Any other event or item type, a line that does not decode, and a field that is not a string are
      skipped. An `item.<new>` event type absent from PR 3's event table is skipped too, so this path
      admits nothing PR 3's closed-by-default tables exclude; admitting a new item event means adding a
      row to PR 3's event table, which this method then follows.
- [ ] Leave `_MARKER_PATTERNS` unchanged. `out_of_credits` stays in it: it is `worker.md`'s own spelling
      and `claude`'s failed results use it.
- [ ] Add `codex`'s structured verdict to `docs/INSTALL.md`'s provider-structured trigger, which PR 1
      introduced.
- [ ] Add a line to `docs/ARCHITECTURE.md`'s structured-verdict section recording the measured miss.

**Design / cross-PR notes**: This closes a false negative, not a false positive. A dispatch that meets
an exhausted workspace today is classified `COMPLETED`, retried, and meets it again, as the re-dispatched
reviewer in *What the marker list misses* shows.

The phrase is read from `codex`'s own error events rather than added to the shared marker list. The
shared list also scans the whole log of every provider without a `diagnostic_text()` override: the
plain-transcript providers and `muse`. Under the shared list, a role quoting `out of credits` in any of
those logs would become a hard blocker. Read this way, the phrase reaches no role text, whatever
`codex`'s diagnostic text holds, and no provider other than `codex` changes.

This PR follows PR 3. Both edit `codex.py` and `tests/agent/test_providers.py`. It reads the raw log, not
PR 3's diagnostic text, but it takes the set of item-carrying event types from PR 3's `_DIAGNOSTIC_KEYS`
event table rather than restating it, so that table stays the one place that set is defined and PR 3 is
a premise of this PR.

**Tests (positive + negative)**: `classify_dispatch()` over the measured `codex` log shape, and
`structured_marker()` directly.

Positive: an `error` event and a `turn.failed` event reading `Your workspace is out of credits. ...` each
classify `MODEL_UNAVAILABLE` with the structured marker for that field; an `error` item reading the same,
parameterized over every PR 3 event-table row that refers to the item table, classifies
`MODEL_UNAVAILABLE` with marker `item.message=...` in each; `out_of_credits` still matches for every
provider (`test_classify_scans_the_whole_log_of_a_plain_transcript_provider` unchanged).

Negative: the same `error` item inside an event type PR 3's event table does not name (for example
`item.retried`) makes `structured_marker()` return `None`; a `codex` `agent_message` reading `out of
credits` classifies `COMPLETED`; a non-string value in each of the three fields (`message`,
`error.message`, `item.message`, for example a number, a list or `null`) is skipped without raising; a
plain-transcript log and a `muse` log whose role text reads `out of credits` classify `COMPLETED`;
`Selected model is at capacity` classifies `COMPLETED`; `credits` alone does not match;
`test_out_of_credits_is_not_a_shared_marker` asserts that no `_MARKER_PATTERNS` entry matches
`out of credits` (AC-4-4 runs it); a malformed line
and an empty log make `structured_marker()` return `None` without raising.

**Rollback**: Revert the commit; it has no descendants. A `codex` workspace out of credits is classified
healthy again.

## Outside this plan

**`returncode`.** #44 suggests weighing the exit code once the rest lands. All measured genuine
exhaustions exited non-zero, but whether `0` is trustworthy across `claude`, `codex` and the other
providers has not been measured, and `DispatchKind` deliberately ignores it. A plan of its own, with
per-provider measurement.

**`muse`.** Its log is JSON lines, but it has no `diagnostic_text` override, so its role text is scanned
whole. `test_muse_uses_the_default_diagnostic_text_pass_through` pins that. There is no measured `muse`
log in either repository, and an allowlist written without one would drop signals it has never seen.
This plan adds nothing to the shared marker list, so `muse`'s whole-log scan gains no new marker.

**The plain-transcript providers.** `agy`, `cursor`, `opencode`, `omp` and `ocr` keep scanning their whole
log against the shared marker list, role text included, for the same reason as `muse`: no measured log
shows which of their fields carries a genuine signal. Role text quoting a marker that remains in the list
still matches, as before. The two `claude` field names PR 1 retires no longer match there either (see
PR 1), and `out of credits` does not reach them (`[key: credit-marker-scope]`).

**Transient provider faults.** `codex`'s `Selected model is at capacity` and `claude`'s `API Error: 529
Overloaded` classify `COMPLETED` and take the ordinary retry path. Neither is an exhaustion, so neither
belongs in `MODEL_UNAVAILABLE`. Classifying them as `TRANSIENT` is a separate change to what that kind
means.

**Further `claude` structured fields.** `api_error_status` and `assistant.error` stay readable in the
surface but are not classified on, for the reason PR 1's design note gives.

## Open decisions (human)

- [key: unknown-event-type] What does an allowlist keep from an event type its table does not name?
  - Context: PR 2 and PR 3 make an unseen KEY default to excluded. An unseen event TYPE is a separate
    question. Every measured genuine signal was in a key named `error` or `errors`, or in a failed
    result's text. A new error-shaped event type is plausible, and a new payload-carrying one is too.
  - Options: (i) drop it whole, so nothing unseen is scanned and a new error type is missed until
    added · (ii) keep `type`, `subtype` and any `error`/`errors` key, drop the rest · (iii) keep it
    whole, as today
  - Default if unresolved: (ii)
  - decided: (ii), approved by the operator on 2026-09-19. It keeps the one key shape every measured genuine signal used and drops the payload
    keys that caused every blocklist incident. An unseen item type is not an event type; PR 3's Items define
    how it is treated.

- [key: credit-marker-scope] Where is `out of credits` matched?
  - Context: `_MARKER_PATTERNS` is one list applied to every provider's diagnostic text. For `agy`,
    `cursor`, `opencode`, `omp` and `ocr` that text is the whole log, role text included, and so is it
    for `muse`, which has no `diagnostic_text()` override. The phrase is measured only in `codex`'s own
    error events.
  - Options: (i) add it to the shared list, accepting for the whole-log providers, `muse` included, the
    same risk `rate limit` and `quota` carry · (ii) a provider-declared extra marker set, with `codex`
    declaring this one, which adds an interface to `Provider` · (iii) `codex`'s `structured_marker()`,
    the interface PR 1 adds, reads it from `codex`'s own error events
  - Default if unresolved: (i)
  - decided: (iii), approved by the operator on 2026-09-19. It confines the phrase to the CLI's own error events for `codex`, adds no new risk to
    any whole-log provider, and reuses PR 1's contract instead of adding a second provider interface.
