"""codex CLI provider.

dev-ralf's cycle invocation (`codex exec resume ... -o "$tmpfile"`) writes the
final answer to a SEPARATE file from the streamed PTY output, because its
warmup phase captured a `thread_id` to `resume` and dev-ralf's orchestrator
needs to watch a live stream in a terminal. The two-file split does not
apply here: nothing in this project watches a terminal, so `build_command`
always streams JSONL to stdout over PIPE and never needs `-o` or a PTY, on a
first dispatch or a resumed one alike. dev-ralf's own WARMUP invocation is
what `build_warmup_command` below is ported from:

    codex exec --dangerously-bypass-approvals-and-sandbox ${model:+-m "$model"} --json "$prompt"

A resumed cycle dispatch (`docs/plans/01-2-session-reuse.md` PR 1) changes
the subcommand rather than adding a flag: `exec resume <session_id> ...`,
carrying `thread_id` captured from the warmup dispatch's
`{"type":"thread.started","thread_id":"..."}` line (PR 2's job, not this
one's).
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from reasona.agent.runner import Mode

from .base import (
    STORAGE_CHANGED_GAP,
    ExecSpec,
    Provider,
    SessionExistence,
    iter_json_lines,
    redact_json_lines,
)

BINARY = "codex"


def _config_root() -> Path:
    """`$CODEX_HOME` when set, `~/.codex` otherwise -- the one place this
    project derives `codex`'s own config root, per
    docs/plans/09-session-liveness.md's "Whether a conversation can be
    checked for"."""
    override = os.environ.get("CODEX_HOME")
    return Path(override) if override else Path.home() / ".codex"


def _tree_identity(path: Path) -> tuple[int, int] | None:
    """`path`'s (device, inode) when it is a directory, `None` when it is
    missing, not a directory, or cannot be stat'ed -- `os.stat()` rather
    than `Path.is_dir()`, which swallows a permission error as `False`."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return (st.st_dev, st.st_ino)



def _dir_gap(path: Path, label: str) -> str:
    """Why `path` is not a usable directory -- "" when it is. A missing path
    and a denied one get different reasons, like `claude`'s own probe."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return f"{label} {path} is not there"
    except OSError:
        return f"{label} {path} could not be read"
    if not stat.S_ISDIR(mode):
        return f"{label} {path} is not there"
    return ""


#: The key paths `_redact_event()` keeps per event type, and nothing else. A
#: dotted path keeps one key of a nested object. The item events keep their
#: `item` per `_ITEM_DIAGNOSTIC_KEYS`.
#: docs/ARCHITECTURE.md §3.162 gives the reason each entry is what it is.
_DIAGNOSTIC_KEYS: dict[str, tuple[str, ...]] = {
    "error": ("type", "message"),
    "turn.failed": ("type", "error.message"),
    "thread.started": ("type",),
    "turn.started": ("type",),
    "turn.completed": ("type",),
    "item.started": ("type",),
    "item.updated": ("type",),
    "item.completed": ("type",),
}

#: The event types whose `item` is filtered by `_ITEM_DIAGNOSTIC_KEYS`.
_ITEM_EVENTS = ("item.started", "item.updated", "item.completed")

#: The key paths kept per `item` type; an empty entry, or a type this table
#: does not name, drops the whole event. Only `error` is the CLI's own
#: report. `mcp_tool_call` also carries an `item.error`, which reads like a
#: diagnostic but is the error a tool returned to the role, so it goes with
#: the rest of the item; an unnamed type's `error` is the same shape.
_ITEM_DIAGNOSTIC_KEYS: dict[str, tuple[str, ...]] = {
    "error": ("item.type", "item.message"),
    "agent_message": (),
    "reasoning": (),
    "command_execution": (),
    "file_change": (),
    "patch_apply": (),
    "mcp_tool_call": (),
    "todo_list": (),
    "web_search": (),
}

#: What an event type `_DIAGNOSTIC_KEYS` does not name keeps.
_UNNAMED_EVENT_KEYS = ("type", "subtype", "error", "errors")

_ERROR_TYPE = "error"
_TURN_STARTED_EVENT = "turn.started"
_TURN_COMPLETED_EVENT = "turn.completed"
_TURN_FAILED_EVENT = "turn.failed"

#: What the CLI writes, in its own error fields, when the workspace has no
#: credits left. Matched case-insensitively.
_OUT_OF_CREDITS = "out of credits"

#: The same, when the provider has no capacity for the model: `Selected
#: model is at capacity. Please try a different model.` It clears without
#: anyone acting -- project-e plan 66 pr-59 failed on it twice and was audited by
#: the same model 16 minutes later.
_AT_CAPACITY = "model is at capacity"


def _pick(source: dict, paths: tuple[str, ...]) -> dict:
    """`source` reduced to `paths`, each a key or a `key.subkey` pair."""
    kept: dict = {}
    for path in paths:
        key, _, subkey = path.partition(".")
        if key not in source:
            continue
        if not subkey:
            kept[key] = source[key]
            continue
        child = source[key]
        if isinstance(child, dict) and subkey in child:
            kept.setdefault(key, {})[subkey] = child[subkey]
    return kept


def _redact_event(event: dict) -> dict | None:
    """One JSONL event reduced to its named diagnostic keys, or `None` when
    its type, or its item's type, keeps none.
    """
    event_type = event.get("type")
    if not isinstance(event_type, str) or event_type not in _DIAGNOSTIC_KEYS:
        return _pick(event, _UNNAMED_EVENT_KEYS)

    keys = _DIAGNOSTIC_KEYS[event_type]
    if event_type in _ITEM_EVENTS:
        item = event.get("item")
        item_type = item.get("type") if isinstance(item, dict) else None
        item_keys = _ITEM_DIAGNOSTIC_KEYS.get(item_type, ()) if isinstance(item_type, str) else ()
        if not item_keys:
            return None
        keys += item_keys

    return _pick(event, keys)


def _error_field(event: dict) -> tuple[str, object] | None:
    """The CLI's own error text in `event` as (field, value), or `None` when
    `event` is not one of the three shapes it reports a failure in. An item
    counts only inside an `_ITEM_EVENTS` type, so an item event type the
    event table does not name admits nothing.
    """
    event_type = event.get("type")
    if event_type == _ERROR_TYPE:
        return ("message", event.get("message"))

    if event_type == _TURN_FAILED_EVENT:
        error = event.get("error")
        return ("error.message", error.get("message") if isinstance(error, dict) else None)

    if event_type not in _ITEM_EVENTS:
        return None

    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != _ERROR_TYPE:
        return None
    return ("item.message", item.get("message"))


def _own_report(raw_output: str, phrase: str) -> str | None:
    """The first of the CLI's own error fields that holds `phrase`, as
    `<field>=<text>`, or `None`.

    Read from the raw log, not `diagnostic_text()`, and only from those
    fields: a role quoting the phrase in an `agent_message` or a command's
    output never reaches it.
    """
    for event in iter_json_lines(_drop_recovered(raw_output)):
        found = _error_field(event)
        if found is None:
            continue

        field, text = found
        if isinstance(text, str) and phrase in text.lower():
            return f"{field}={text}"
    return None


def _drop_recovered(raw_output: str) -> str:
    """`raw_output` less the error reports inside every turn that went on
    to `turn.completed` -- the CLI recovered from those itself. Measured on
    project-d plan 06 pr-18: a refused websocket logged `Reconnecting...
    (unexpected status 403 Forbidden ...)` and `Falling back from WebSockets
    to HTTPS transport`, then the turn completed with the role's answer.

    An error outside a turn, in a turn that failed, or in one the log ends
    inside is kept.
    """
    lines = raw_output.splitlines()
    recovered: set[int] = set()
    open_errors: list[int] = []
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue

        event_type = event.get("type")
        if event_type == _TURN_STARTED_EVENT:
            open_errors = []
        elif event_type == _TURN_COMPLETED_EVENT:
            recovered.update(open_errors)
            open_errors = []
        elif event_type != _TURN_FAILED_EVENT and _error_field(event) is not None:
            open_errors.append(index)
    return "\n".join(line for index, line in enumerate(lines) if index not in recovered)


class CodexProvider(Provider):
    name = "codex"
    exec_spec = ExecSpec(mode=Mode.PIPE)

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str,
        model: str = "",
        effort: str = "",
        session_id: str = "",
        **extra: object,
    ) -> list[str]:
        cmd = [binary, "exec"]
        if session_id:
            cmd.append("resume")
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
        if model and model != "default":
            cmd += ["-m", model]
        if effort:
            cmd += ["-c", f"model_reasoning_effort={effort}"]
        cmd.append("--json")
        if session_id:
            cmd.append(session_id)
        cmd.append(prompt)
        return cmd

    def build_warmup_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str = "",
        model: str = "",
        effort: str = "",
        **extra: object,
    ) -> list[str]:
        # Same shape as a first cycle dispatch -- no `resume`, no `-o` (this
        # provider never builds one), one output file over PIPE either way.
        return self.build_command(binary=binary, prompt=prompt, model=model, effort=effort)

    def extract_result(self, raw_output: str) -> str:
        result = ""
        for line in raw_output.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item")
            if event.get("type") == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message":
                    result = item.get("text") or result
        return result

    def diagnostic_text(self, raw_output: str) -> str:
        return redact_json_lines(_drop_recovered(raw_output), _redact_event)

    def failed_turn(self, raw_output: str) -> str | None:
        failure = None
        for event in iter_json_lines(raw_output):
            event_type = event.get("type")
            if event_type in (_TURN_STARTED_EVENT, _TURN_COMPLETED_EVENT):
                failure = None
            elif event_type == _TURN_FAILED_EVENT:
                _field, text = _error_field(event)
                failure = text if isinstance(text, str) else _TURN_FAILED_EVENT
        return failure

    def structured_marker(self, raw_output: str) -> str | None:
        return _own_report(raw_output, _OUT_OF_CREDITS)

    def capacity_marker(self, raw_output: str) -> str | None:
        return _own_report(raw_output, _AT_CAPACITY)

    def session_exists(self, session_id: str, *, created_in: str | None) -> SessionExistence:
        return self._probe(session_id, created_in)[0]

    def session_gap(self, session_id: str, *, created_in: str | None) -> str:
        return self._probe(session_id, created_in)[1] or STORAGE_CHANGED_GAP

    def _probe(self, session_id: str, created_in: str | None) -> tuple[SessionExistence, str]:
        """A search for `rollout-*-<session_id>.jsonl` at any depth under
        `<config root>/sessions` -- the layout is date-partitioned, so the
        id alone (never `created_in`, which this override ignores) is what
        narrows the search. A missing config root and a missing sessions
        tree each answer "not known", under their own reason.
        `session_index.jsonl` sits beside it and would answer in one read,
        but its format is undocumented; this walk depends on less.

        Never raises. Walked with `os.walk(..., onerror=...)` rather than
        `Path.rglob()`, which silently skips a directory it cannot list and
        yields no match from that branch -- indistinguishable from a genuine
        absence. ABSENT additionally requires the sessions tree to still be
        the same directory after the walk as before it (`_tree_identity()`),
        so a tree relocated mid-walk answers "not known" instead.

        The stored `session_id` is compared LITERALLY, never as a glob
        pattern: entry content is untrusted, and a corrupt id containing a
        glob metacharacter (`*`, `?`, `[...]`) must not be mistaken for a
        wildcard that matches an unrelated rollout file.

        `prefix` and `suffix` share the separator either side of the
        `*` in `rollout-*-<id>.jsonl` -- a name too short to fit both
        matches without them overlapping (e.g. `rollout-<id>.jsonl`, with
        no timestamp segment between the two) satisfies `startswith()` and
        `endswith()` on the same `-` and must not be mistaken for a real
        rollout file.
        """
        root = _config_root()
        gap = _dir_gap(root, "config root")
        if gap:
            return (SessionExistence.NOT_KNOWN, gap)
        sessions_root = root / "sessions"
        gap = _dir_gap(sessions_root, "sessions tree")
        if gap:
            return (SessionExistence.NOT_KNOWN, gap)
        before = _tree_identity(sessions_root)

        prefix, suffix = "rollout-", f"-{session_id}.jsonl"
        incomplete = False

        def _on_error(exc: OSError) -> None:
            nonlocal incomplete
            incomplete = True

        for _dirpath, _dirnames, filenames in os.walk(sessions_root, onerror=_on_error):
            if any(
                len(name) > len(prefix) + len(suffix) and name.startswith(prefix) and name.endswith(suffix)
                for name in filenames
            ):
                return (SessionExistence.PRESENT, "")
        if incomplete:
            return (SessionExistence.NOT_KNOWN, f"part of sessions tree {sessions_root} could not be read")
        if _tree_identity(sessions_root) != before:
            return (SessionExistence.NOT_KNOWN, f"sessions tree {sessions_root} moved during the probe")
        return (SessionExistence.ABSENT, "")
