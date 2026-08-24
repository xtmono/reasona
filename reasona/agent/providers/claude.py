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

No session flags (`--session-id`/`--resume`) are built here -- every
dispatch in this project is single-shot (see the plan's background section,
*What this plan does not adopt*).

**`max_turns`, via `extra`, maps to `claude`'s own `--max-turns` flag.**
the former framework's turn-budget formula (`legacy_dispatch.py`'s own module
docstring: `max_turns = effort_base_turns[effort] * scope_multipliers[scope]`)
was itself only ever a `claude`-adapter concept -- no other adapter in that
formula's own account computed one. PR 4's `budget.py` declares the value;
this is the one provider with a real flag to carry it, so it is the one
provider that reads the kwarg. Every other provider ignores it via its own
`**extra`.
"""
from __future__ import annotations

import json

from reasona.agent.runner import Mode

from .base import ExecSpec, Provider, redact_json_lines

BINARY = "claude"

#: Event types whose payload the ROLE authored or pulled in: an `assistant`
#: event carries the role's own text and its tool calls, a `user` event
#: carries the tool results fed back to it. Everything else in the stream
#: (`system` init/error events, and any line that is not JSON at all) is the
#: CLI's own, and stays in the marker scan's view.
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
    return event


class ClaudeProvider(Provider):
    name = "claude"
    exec_spec = ExecSpec(mode=Mode.PIPE)

    def build_command(
        self,
        *,
        binary: str = BINARY,
        prompt: str,
        model: str = "",
        effort: str = "",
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
        max_turns = extra.get("max_turns")
        if max_turns:
            cmd += ["--max-turns", str(max_turns)]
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
