"""claude CLI provider.

`claude -p` buffers its entire reply until the process ends, so a role that
prints nothing for a long stretch looks identical to a hung one --
`--output-format stream-json --verbose` turns that into a stream of JSON
events instead, which is why this project reads it over PIPE rather than PTY:
the streaming problem stream-json exists to solve is a terminal-buffering
problem, and PIPE never buffers on a terminal.

dev-ralf extracts the final answer with an external wrapper
(`render_claude.jq`) because its orchestrator cannot parse JSON directly. reasona's driver is Python, so
`extract_result` does the same `type == "result"` -> `result` lookup in
plain `json.loads`, with no subprocess or `jq` dependency added for it.

Those same JSON events are what makes `diagnostic_text` possible here and
not in a plain-transcript provider: every event names its own type, so only
the CLI's named diagnostic keys (`_DIAGNOSTIC_KEYS`) are kept for PR 4's
marker scan, and every other key is dropped, including the role's own words
and any key the CLI adds later.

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

from .base import (
    STORAGE_CHANGED_GAP,
    ExecSpec,
    Provider,
    SessionExistence,
    iter_json_lines,
    redact_json_lines,
)

BINARY = "claude"

#: `rate_limit_info.status` value the CLI writes when the request itself was
#: refused. `allowed` and `allowed_warning` are the other two measured values.
_REJECTED_STATUS = "rejected"

#: What `structured_marker()` reports: the field and the value the CLI wrote.
_REJECTED_MARKER = f"rate_limit_info.status={_REJECTED_STATUS}"

#: The event a turn ends on, carrying its answer or the CLI's error.
_RESULT_EVENT = "result"

#: The HTTP status the API answers a rejected credential with. A revoked
#: OAuth token ends the turn on a `result` event carrying it
#: (project-d plan 01 pr-19).
_UNAUTHORIZED_STATUS = 401

#: The HTTP status the API answers with when it is overloaded. The CLI
#: retries it ten times on its own, then ends the turn with a `result`
#: event carrying it as `api_error_status` (project-e plan 53 pr-7).
_OVERLOADED_STATUS = 529

#: Every character outside this set is rewritten to `-`, one replacement per
#: source character, when a cwd becomes the directory name `claude` files a
#: conversation's `.jsonl` under. See docs/plans/09-session-liveness.md's
#: "The `claude` project key" -- the ONE place this derivation is defined;
#: `_encode_project_key()` below is its one implementation. Not a
#: slash-only transform: a leading dot (`.worktrees`) and an underscore
#: both get rewritten the same way a slash does, and a transform that
#: missed either would look in a directory `claude` never wrote to.
_PROJECT_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9-]")


def _last_error_result(raw_output: str) -> dict | None:
    """The dispatch's last `result` event when the CLI marked it an error,
    else `None`.

    The LAST one only: a dispatch can run several turns, and an error the
    conversation went on from, in a later turn, was answered after all.
    """
    last = None
    for event in iter_json_lines(raw_output):
        if event.get("type") == _RESULT_EVENT:
            last = event

    if last is None or last.get("is_error") is not True:
        return None
    return last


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


def _project_dirs(root: Path, created_in: str) -> list[Path]:
    """The directories `created_in`'s conversations may sit in: keyed by its
    real path, and by the path as written (see `ClaudeProvider._probe()`)."""
    keys = dict.fromkeys((_encode_project_key(os.path.realpath(created_in)), _encode_project_key(created_in)))
    return [root / "projects" / key for key in keys]


def _call_context(event: dict) -> int | None:
    """The context one transcript line's API call left: its whole prompt
    plus its answer. `None` for any other line, and for a subagent's call,
    whose context is its own and not the conversation's."""
    if event.get("type") != "assistant" or event.get("isSidechain") is True:
        return None
    usage = (event.get("message") or {}).get("usage")
    if not isinstance(usage, dict):
        return None
    return sum(usage.get(field) or 0 for field in _CONTEXT_USAGE_FIELDS)


def _boundary_context(event: dict) -> int | None:
    """The context a compaction line says it left, or `None` for any other
    line."""
    if event.get("type") != "system" or event.get("subtype") != _COMPACT_BOUNDARY:
        return None
    post = (event.get("compactMetadata") or {}).get("postTokens")
    return post if isinstance(post, int) else None


def _last_context(transcript: Path) -> int | None:
    """What the next turn of the conversation in `transcript` starts from:
    the last call's context, or what a later compaction left.

    Example: a call of 305,710 tokens, then `/compact` leaving 12,000 ->
    12,000. Only lines naming a usage or a compaction are decoded; a
    transcript runs to tens of megabytes."""
    context = None
    try:
        with transcript.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if '"usage"' not in line and _COMPACT_BOUNDARY not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                found = _call_context(event)
                if found is None:
                    found = _boundary_context(event)
                if found is not None:
                    context = found
    except OSError:
        return None
    return context


def _probe_dir(project_dir: Path, session_id: str) -> tuple[SessionExistence, str] | None:
    """`session_id`'s conversation in one project directory, or `None` when
    that directory is not there -- see `ClaudeProvider._probe()`."""
    try:
        dir_fd = os.open(project_dir, os.O_RDONLY | os.O_DIRECTORY)
    except (FileNotFoundError, NotADirectoryError):
        return None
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


_RESULT_EVENT = "result"

#: A transcript usage's fields that together are one call's context.
_CONTEXT_USAGE_FIELDS = (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens",
)

#: The `system` subtype `/compact` (or the CLI's own auto-compaction)
#: writes into the transcript, with the size it left in `postTokens`.
_COMPACT_BOUNDARY = "compact_boundary"

#: The keys `_redact_event()` keeps per event type, and nothing else. An
#: empty entry drops the event whole. `result` keeps two more keys, but only
#: when it reports a failure (`_FAILED_RESULT_KEYS`).
#: docs/ARCHITECTURE.md §3.162 gives the reason each entry is what it is.
_DIAGNOSTIC_KEYS: dict[str, tuple[str, ...]] = {
    "system": ("type", "subtype", "error", "error_status"),
    "assistant": ("type", "error", "is_api_error_message"),
    "user": (),
    _RESULT_EVENT: ("type", "subtype", "is_error", "api_error_status", "terminal_reason"),
    "rate_limit_event": (),
}

#: A failed `result`'s own text (how a real usage-limit abort reports
#: itself) and its `errors` list. On a successful one `result` is the role's
#: final answer, so it is not kept.
_FAILED_RESULT_KEYS = ("result", "errors")

#: What an event type `_DIAGNOSTIC_KEYS` does not name keeps.
_UNNAMED_EVENT_KEYS = ("type", "subtype", "error", "errors")


def _redact_event(event: dict) -> dict | None:
    """One stream event reduced to its named diagnostic keys, or `None` when
    its type keeps none.
    """
    event_type = event.get("type")
    keys = _UNNAMED_EVENT_KEYS
    if isinstance(event_type, str) and event_type in _DIAGNOSTIC_KEYS:
        keys = _DIAGNOSTIC_KEYS[event_type]

    if event_type == _RESULT_EVENT and event.get("is_error") is True:
        keys += _FAILED_RESULT_KEYS

    if not keys:
        return None
    return {k: v for k, v in event.items() if k in keys}


class ClaudeProvider(Provider):
    name = "claude"
    exec_spec = ExecSpec(mode=Mode.PIPE)
    warmup_required = False
    # `--resume <id>` and `--model <m>` are separate, independent entries in
    # `build_command` below: resuming picks the conversation, `--model` picks
    # who answers this turn. Nothing binds a model to a claude conversation.
    session_model_swappable = True
    # Measured 2026-11-23 on CLI 2.1.330: `claude -p --resume <id> /compact`
    # compacts the conversation in place and the next `--resume` continues it.
    compact_prompt = "/compact"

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

    def structured_marker(self, raw_output: str) -> str | None:
        # Any rejected event counts, wherever it sits among the others: an
        # earlier `allowed` one does not cancel a later `rejected` one.
        for event in iter_json_lines(raw_output):
            if event.get("type") != "rate_limit_event":
                continue
            info = event.get("rate_limit_info")
            if isinstance(info, dict) and info.get("status") == _REJECTED_STATUS:
                return _REJECTED_MARKER
        return None

    def answers(self, raw_output: str) -> list[str]:
        texts = []
        for event in iter_json_lines(raw_output):
            if event.get("type") != _RESULT_EVENT or event.get("is_error") is True:
                continue

            text = event.get("result")
            if isinstance(text, str) and text.strip():
                texts.append(text)
        return texts

    def auth_marker(self, raw_output: str) -> str | None:
        error = _last_error_result(raw_output)
        if error is None or error.get("api_error_status") != _UNAUTHORIZED_STATUS:
            return None
        return f"api_error_status={_UNAUTHORIZED_STATUS}"

    def failed_turn(self, raw_output: str) -> str | None:
        error = _last_error_result(raw_output)
        if error is None:
            return None
        return str(error.get("result") or error.get("subtype") or _RESULT_EVENT)

    def capacity_marker(self, raw_output: str) -> str | None:
        error = _last_error_result(raw_output)
        if error is None or error.get("api_error_status") != _OVERLOADED_STATUS:
            return None
        return f"api_error_status={_OVERLOADED_STATUS}"

    def session_exists(self, session_id: str, *, created_in: str | None) -> SessionExistence:
        return self._probe(session_id, created_in)[0]

    def session_gap(self, session_id: str, *, created_in: str | None) -> str:
        return self._probe(session_id, created_in)[1] or STORAGE_CHANGED_GAP

    def context_tokens(self, session_id: str, *, created_in: str | None) -> int | None:
        if self._probe(session_id, created_in)[0] is not SessionExistence.PRESENT:
            return None
        for project_dir in _project_dirs(_config_root(), created_in):
            transcript = project_dir / f"{session_id}.jsonl"
            if transcript.is_file():
                return _last_context(transcript)
        return None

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

        `created_in` is the cwd as dispatched, which may pass through a
        symlink (project-e's `.worktrees` is one onto another volume). `claude`
        keys a conversation by the cwd's REAL path, but one stored before
        the directory became a link sits under the path as written -- so
        both keys are probed: either holding the file is PRESENT, and
        ABSENT needs every key's directory that exists to lack it, with at
        least one existing.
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

        dirs = _project_dirs(root, created_in)
        answers = [answer for answer in (_probe_dir(d, session_id) for d in dirs) if answer is not None]

        if any(existence is SessionExistence.PRESENT for existence, _ in answers):
            return (SessionExistence.PRESENT, "")
        if not answers:
            missing = " nor ".join(str(d) for d in dirs)
            return (SessionExistence.NOT_KNOWN, f"project directory {missing} is not there")
        unsure = [answer for answer in answers if answer[0] is not SessionExistence.ABSENT]
        return unsure[0] if unsure else (SessionExistence.ABSENT, "")
