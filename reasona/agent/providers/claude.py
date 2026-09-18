"""claude CLI provider.

`claude -p` buffers its entire reply until the process ends, so a role that
prints nothing for a long stretch looks identical to a hung one --
`--output-format stream-json --verbose` turns that into a stream of JSON
events instead, which is why this project reads it over PIPE rather than PTY:
the streaming problem stream-json exists to solve is a terminal-buffering
problem, and PIPE never buffers on a terminal.

dev-ralf and the former framework both extract the final answer with an external wrapper
(`render_claude.jq`, `claude_wrapper_script.py`) because neither of their
orchestrators can parse JSON directly. reasona's driver is Python, so
`extract_result` does the same `type == "result"` -> `result` lookup in
plain `json.loads`, with no subprocess or `jq` dependency added for it.

Those same JSON events are what makes `diagnostic_text` possible here and
not in a plain-transcript provider: every event names its own origin, so the
role's own words (its `assistant` text, its tool calls' arguments, the tool
results fed back to it, and the terminal `result` echo of its final answer)
can be excluded from PR 4's marker scan STRUCTURALLY, leaving the CLI's own
`system` and error events for the scan to read.

`claude` is the one provider whose session id this project generates itself
(`docs/plans/01-2-session-reuse.md` PR 1/2) rather than reading it out of a
warmup dispatch -- so it is also the one provider `build_command` gives a
`new_session` switch to: `--session-id` creates the conversation on a unit's
first dispatch of the role, `--resume` continues it on every dispatch after.
The two never appear together; `new_session` only matters when `session_id`
is also given, since the id is always generated before the flag is chosen.

No turn-cap flag is built here either -- this project applies no turn budget
on any provider; the only limit a dispatch runs under is the wall clock
(`run.py --timeout <T>`), same as both port sources.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from reasona.agent.runner import Mode

from .base import STORAGE_CHANGED_GAP, ExecSpec, Provider, SessionExistence, redact_json_lines

BINARY = "claude"

#: Every character outside this set is rewritten to `-`, one replacement per
#: source character, when a cwd becomes the directory name `claude` files a
#: conversation's `.jsonl` under. See docs/plans/09-session-liveness.md's
#: "The `claude` project key" -- the ONE place this derivation is defined;
#: `_encode_project_key()` below is its one implementation. Not a
#: slash-only transform: a leading dot (`.worktrees`) and an underscore
#: both get rewritten the same way a slash does, and a transform that
#: missed either would look in a directory `claude` never wrote to.
_PROJECT_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9-]")


def _encode_project_key(cwd: str) -> str:
    """`cwd` (a dispatch's `created_in`) encoded into the directory name
    `claude` stores that cwd's conversations under, `<config root>/
    projects/<this>/`."""
    return _PROJECT_KEY_UNSAFE.sub("-", cwd)


def _config_root() -> Path:
    """`$CLAUDE_CONFIG_DIR` when set, `~/.claude` otherwise -- the one place
    this project derives `claude`'s own config root, per
    docs/plans/09-session-liveness.md's "Whether a conversation can be
    checked for"."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".claude"


def _is_safe_filename(name: object) -> bool:
    """Whether `name` can be joined onto a directory as a single path
    component: a `str` (a stored id is untrusted entry content and may be
    any JSON type), no NUL byte (an embedded NUL raises `ValueError` from
    `os.stat()` rather than the `OSError` this probe otherwise treats as
    "not known"), no path separator, and not `.`/`..` -- the shapes that
    let a stored id name a file outside the directory it is looked up in
    instead of a file inside it."""
    if not isinstance(name, str):
        return False
    if not name or "\x00" in name or name in (".", ".."):
        return False
    return os.sep not in name and (os.altsep is None or os.altsep not in name)


def _same_dir(dir_fd: int, path: Path) -> bool:
    """Whether `path` still resolves to the directory `dir_fd` was opened on
    -- same device, same inode. `False` when it no longer resolves at all."""
    try:
        now = os.stat(path)
    except OSError:
        return False
    opened = os.fstat(dir_fd)
    return (now.st_dev, now.st_ino) == (opened.st_dev, opened.st_ino)


#: Event types whose payload the ROLE authored or pulled in: an `assistant`
#: event carries the role's own text and its tool calls, a `user` event
#: carries the tool results fed back to it. Everything else in the stream
#: (`system` init/error events, and any line that is not JSON at all) is the
#: CLI's own, and stays in the marker scan's view -- less the data a `system`
#: event carries (`_SYSTEM_PAYLOAD_KEYS`).
_ROLE_EVENT_TYPES = ("assistant", "user")

#: Content-block keys carrying that role-authored payload. `text` is an
#: assistant text block; `input` is a tool call's arguments, which is where a
#: `Write`'s entire file body lives when a review writes its findings through
#: a tool rather than saying them in the final answer; `content` is a tool
#: result's returned body, which is where a `Read`/`Grep`'s file text lives
#: and can quote a marker word out of ordinary source code; `thinking` is an
#: extended-thinking block.
_ROLE_AUTHORED_BLOCK_KEYS = ("text", "input", "content", "thinking")

#: Keys some emitters nest the two tool halves under instead of putting
#: `input`/`content` directly on the block.
_TOOL_WRAPPER_KEYS = ("tool_use", "tool_result")

#: `system` event keys carrying data rather than the CLI's diagnostics: the
#: installed command/skill catalog (`init`, `commands_changed`), the role's
#: own task text (`task_started`, `task_notification`,
#: `background_tasks_changed`), and a hook's output (`hook_response`).
_SYSTEM_PAYLOAD_KEYS = (
    "commands", "slash_commands", "terminal_slash_commands", "skills", "agents",
    "plugins", "tools", "mcp_servers", "description", "summary", "tasks",
    "output", "stdout", "stderr",
)


def _redact_block(block: object) -> object | None:
    """One content block with every role-authored field removed, or `None`
    when the block is nothing but such a field (a bare string block).
    """
    if not isinstance(block, dict):
        return None
    kept = {k: v for k, v in block.items() if k not in _ROLE_AUTHORED_BLOCK_KEYS}
    for wrapper in _TOOL_WRAPPER_KEYS:
        if wrapper not in kept:
            continue
        nested = kept[wrapper]
        kept[wrapper] = (
            {k: v for k, v in nested.items() if k not in _ROLE_AUTHORED_BLOCK_KEYS}
            if isinstance(nested, dict)
            else None
        )
    return kept


def _redact_content(container: object) -> object:
    """`container` with its `content` blocks redacted, leaving every other
    key (`model`, `stop_reason`, `usage`, ...) in place.
    """
    if not isinstance(container, dict) or "content" not in container:
        return container
    kept = dict(container)
    content = kept["content"]
    kept["content"] = (
        [b for b in (_redact_block(x) for x in content) if b is not None]
        if isinstance(content, list)
        else []
    )
    return kept


def _redact_event(event: dict) -> dict:
    """One stream event with the role's own words removed and the tool's own
    left intact.
    """
    event_type = event.get("type")
    if event_type in _ROLE_EVENT_TYPES:
        kept = _redact_content(event)
        if isinstance(kept.get("message"), dict):
            kept = dict(kept)
            kept["message"] = _redact_content(kept["message"])
        if "tool_use_result" in kept:
            # The CLI attaches this as a TOP-LEVEL sibling of `message` on a
            # `user` event for an Edit/Write/Read tool call -- a second,
            # unredacted copy of the same tool-result data `content` already
            # carries (and here already stripped above), holding fields
            # `_redact_content`'s walk over `message.content` never reaches:
            # `originalFile`/`oldString`/`newString`/`structuredPatch` for an
            # Edit, the full body for a Write, etc. Observed live: a dev
            # role's `Edit` on this project's OWN `tests/plan/
            # test_orchestrate.py` carried that file's full prior content in
            # `originalFile` -- including a pre-existing test fixture's
            # `marker="out_of_credits"` literal -- and a dispatch that
            # finished with a clean `RESULT: PASS` was classified
            # MODEL_UNAVAILABLE anyway because that literal reached the scan
            # through this untouched field. Dropped outright, same as
            # `content`/`input`: nothing in it is CLI-level diagnostic text.
            kept = dict(kept)
            kept.pop("tool_use_result", None)
        if "wire_tool_inputs" in kept:
            # The CLI attaches this as a TOP-LEVEL sibling of `message` on
            # an `assistant` event for a tool call -- a second, unredacted
            # copy of the same tool-call arguments `message.content[].
            # input` already carries (and here already stripped above),
            # keyed by tool-use id rather than nested in a content block.
            # Observed live: a dev role's `Edit` on this project's OWN
            # `tests/test_gh_pr.py`, writing a mock fixture whose string
            # literal was `"rate limited"`, carried that literal straight
            # into the scan through this field even though the dispatch
            # itself finished with a clean `RESULT: PASS`. Dropped
            # outright, same as `tool_use_result`.
            kept = dict(kept)
            kept.pop("wire_tool_inputs", None)
        return kept
    if event_type == "result" and not event.get("is_error"):
        # The terminal event echoes the final answer a SECOND time, so
        # dropping only the `assistant` copy above would leave the same text
        # in the scan's view. Excluded only when the run succeeded: on
        # `is_error`, `result` holds the CLI's OWN failure text (this is how
        # a real usage-limit abort reports itself), which is precisely what
        # the scan exists to catch.
        kept = dict(event)
        kept.pop("result", None)
        return kept
    if event_type == "rate_limit_event":
        # A routine telemetry line the CLI writes on every session, not a
        # failure report -- `rate_limit_info.overageStatus`/
        # `overageDisabledReason` describe the ACCOUNT'S static plan config
        # (whether paid overage is enabled at all), not this request's
        # outcome, and `overageStatus":"rejected"` is worker.md's own
        # verbatim exhaustion marker (`dispatch._MARKER_PATTERNS`). An org
        # with overage purchasing turned off carries `overageStatus:
        # "rejected"` on EVERY dispatch that ever reaches this event,
        # `status: "allowed"` included -- observed live: a review dispatch
        # whose `rate_limit_info` read exactly this, and whose own raw
        # transcript held a complete `VERDICT: FAIL` review, was still
        # classified MODEL_UNAVAILABLE and blocked the unit outright. The
        # gate's own verdict is `rate_limit_info.status`; only an event
        # reporting something other than "allowed" is a genuine signal,
        # so only that shape is left for the marker scan to read.
        info = event.get("rate_limit_info")
        if isinstance(info, dict) and info.get("status") == "allowed":
            return {"type": event_type, "rate_limit_info": {"status": "allowed"}}
        return event
    if event_type == "system":
        # Observed live: a compliance role that ended `VERDICT: PASS` was
        # classified MODEL_UNAVAILABLE because a mid-session
        # `commands_changed` listed a skill whose description reads "rate
        # limits". `subtype`, `error` and the rest stay for the scan.
        return {k: v for k, v in event.items() if k not in _SYSTEM_PAYLOAD_KEYS}
    return event


class ClaudeProvider(Provider):
    name = "claude"
    exec_spec = ExecSpec(mode=Mode.PIPE)
    warmup_required = False
    # `--resume <id>` and `--model <m>` are separate, independent entries in
    # `build_command` below: resuming picks the conversation, `--model` picks
    # who answers this turn. Nothing binds a model to a claude conversation.
    session_model_swappable = True

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str,
        model: str = "",
        effort: str = "",
        session_id: str = "",
        new_session: bool = False,
        **extra: object,
    ) -> list[str]:
        cmd = [
            binary,
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if model and model != "default":
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        if session_id:
            cmd += ["--session-id", session_id] if new_session else ["--resume", session_id]
        cmd.append(prompt)
        return cmd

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
            if isinstance(event, dict) and event.get("type") == "result":
                result = event.get("result") or ""
        return result

    def diagnostic_text(self, raw_output: str) -> str:
        return redact_json_lines(raw_output, _redact_event)

    def session_exists(self, session_id: str, *, created_in: str | None) -> SessionExistence:
        return self._probe(session_id, created_in)[0]

    def session_gap(self, session_id: str, *, created_in: str | None) -> str:
        return self._probe(session_id, created_in)[1] or STORAGE_CHANGED_GAP

    def _probe(self, session_id: str, created_in: str | None) -> tuple[SessionExistence, str]:
        """"Absent" is reserved for the one shape a bad project-key
        derivation cannot produce: the project directory EXISTS and
        `<session_id>.jsonl` inside it does not. No `created_in`, a missing
        config root, and a missing project directory each answer "not
        known", under their own reason -- a project key that names no
        directory is not evidence of absence, since a wrong derivation and a
        conversation that was never created both leave no directory to find
        (docs/plans/09-session-liveness.md's "The `claude` project key").

        The project directory is opened ONCE and the file is looked up
        relative to that descriptor, so a config root renamed mid-probe
        cannot turn a live file into a missing one. Before answering ABSENT
        the configured path is re-resolved and must still name the same
        directory (`_same_dir()`); a parent that moved or vanished during the
        probe answers "not known" instead.

        Never raises: every `OSError` other than the one `FileNotFoundError`
        above is a "not known" answer. `os.stat()`/`os.open()` are used
        rather than `Path.is_dir()`/`Path.is_file()`, which swallow a
        permission error and return `False` -- indistinguishable from
        "genuinely missing". `session_id` and `created_in` are validated
        BEFORE either reaches a path operation: a stored `session_id` of
        `../victim`, a NUL byte, or a non-string JSON value (a malformed
        entry's `created_in` need not even be a string) is untrusted entry
        content, not a value this probe minted itself, and must answer "not
        known" rather than stat a file outside the project directory or
        raise past this method's own promise never to.
        """
        if not created_in:
            return (SessionExistence.NOT_KNOWN, "the entry has no created_in")
        if not isinstance(created_in, str):
            return (SessionExistence.NOT_KNOWN, "created_in is not a string")
        if "\x00" in created_in:
            return (SessionExistence.NOT_KNOWN, "created_in contains a NUL byte")
        if not _is_safe_filename(session_id):
            return (SessionExistence.NOT_KNOWN, "session id is not a safe filename")

        root = _config_root()
        try:
            root_is_dir = stat.S_ISDIR(os.stat(root).st_mode)
        except FileNotFoundError:
            root_is_dir = False
        except OSError:
            return (SessionExistence.NOT_KNOWN, f"config root {root} could not be read")
        if not root_is_dir:
            return (SessionExistence.NOT_KNOWN, f"config root {root} is not there")

        project_dir = root / "projects" / _encode_project_key(created_in)
        try:
            dir_fd = os.open(project_dir, os.O_RDONLY | os.O_DIRECTORY)
        except (FileNotFoundError, NotADirectoryError):
            return (SessionExistence.NOT_KNOWN, f"project directory {project_dir} is not there")
        except OSError:
            return (SessionExistence.NOT_KNOWN, f"project directory {project_dir} could not be read")

        try:
            try:
                session_mode = os.stat(f"{session_id}.jsonl", dir_fd=dir_fd).st_mode
            except FileNotFoundError:
                if _same_dir(dir_fd, project_dir):
                    return (SessionExistence.ABSENT, "")
                return (SessionExistence.NOT_KNOWN, f"project directory {project_dir} moved during the probe")
            except OSError:
                return (SessionExistence.NOT_KNOWN, f"project directory {project_dir} could not be read")
            if stat.S_ISREG(session_mode):
                return (SessionExistence.PRESENT, "")
            return (SessionExistence.ABSENT, "")
        finally:
            os.close(dir_fd)
