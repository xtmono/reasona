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

from .base import STORAGE_CHANGED_GAP, ExecSpec, Provider, SessionExistence, redact_json_lines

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

#: `item` types whose payload the ROLE authored or pulled in: its own
#: message, its reasoning, the commands it ran and their output, the patches
#: it applied, and the tool calls it made. An `error` item is the tool's own
#: report and is never redacted -- that is the one this scan exists to read.
_ROLE_ITEM_TYPES = (
    "agent_message",
    "reasoning",
    "command_execution",
    "file_change",
    "patch_apply",
    "mcp_tool_call",
    "todo_list",
    "web_search",
)

#: Payload keys carried by those items, across the shapes codex uses for
#: them: `text` for a message or a reasoning block, `command` and its
#: `aggregated_output`/`output` for a shell call (source code a role grepped
#: can quote a marker word), `arguments`/`result` for a tool call,
#: `changes`/`diff` for a patch, `query` for a `web_search` item, and
#: `items` for a `todo_list` item -- a role's own todo text ("add rate
#: limit handling") is exactly the kind of self-quoted marker word this
#: redaction exists to strip, and without this key it survives untouched.
_ROLE_AUTHORED_ITEM_KEYS = (
    "text",
    "command",
    "aggregated_output",
    "output",
    "arguments",
    "result",
    "changes",
    "diff",
    "query",
    "items",
)


def _redact_event(event: dict) -> dict:
    """One JSONL event with the role's own words removed and the tool's own
    left intact.
    """
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") not in _ROLE_ITEM_TYPES:
        return event
    kept = dict(event)
    kept["item"] = {k: v for k, v in item.items() if k not in _ROLE_AUTHORED_ITEM_KEYS}
    return kept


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
        return redact_json_lines(raw_output, _redact_event)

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
