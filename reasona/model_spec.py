"""The single authority for dev-ralf's `agent[:model[:effort]]` grammar.

Both `reasona.model_config` (PR 2) and `reasona.plan.model_config`
(PR 3) consume `parse_spec`/`split_specs` from here; neither keeps a local
copy. Two copies -- `model_config._split_composite` and
`plan.model_config._split_composite` -- is exactly what let the two halves
diverge into different defects on the same string: the dev half read a
trailing `,ocr` as a marker instead of a second reviewer, and the plan half
kept a fourth segment as part of the effort (`'high,omp'`), which reached
`codex -c model_reasoning_effort=high,omp` and returned a 400. See
`docs/plans/01-1-model-spec-parser.md` for the incident this module closes.

This module sits at the package top level, next to `role_preamble.py`, for
the same reason that one does: `reasona.plan` consumes it, and `plan`
importing something under a dev-only subpackage would invert the layering.
For the same reason this module never imports `reasona.agent.providers`
-- the has-effort table below is a small, independently-restated fact, not
a shared dependency (see `HAS_EFFORT`'s own docstring).

`parse_spec` returns empty fields rather than filled defaults -- that is the
property that makes `claude::medium` work end to end. Every provider already
drops a flag whose value is empty (`if model: cmd += ["--model", model]`,
which is `${model:+--model "$model"}` expressed in Python), so a resolver
built on this module can hand a provider an empty model rather than
substituting a fallback the operator explicitly declined to give. Filling a
role's own default for an omitted field is the caller's job -- the fallback
differs per role and per half, and this module has no notion of either.

One exception class covers every rejection here. A caller that wants to
report "which config line is wrong" needs the role name and the raw spec
string, and both are already in the message; splitting this into an
exception per rejection kind would give call sites a taxonomy none of them
branch on.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The eight agents this driver can actually dispatch
#: (`reasona/agent/providers/registry.py`). `internal` -- dev-ralf's and
#: plan-ralf's own dispatch type 0, a nested subagent through the `Agent`
#: tool -- is deliberately absent: a Python driver has no `Agent` tool to
#: build one on, so `parse_spec` rejects it with its own sentence below
#: rather than folding it into this set.
AGENT_NAMES: frozenset[str] = frozenset(
    {"claude", "codex", "agy", "cursor", "opencode", "omp", "ocr", "muse"}
)

#: Per-agent: does this tool have an effort parameter at all? A boolean, not
#: a vocabulary -- which *values* an agent accepts for its effort flag is
#: the tool's own business (`effort-validation`, decided (iii)); a
#: transcribed copy of that vocabulary here would become a gate that
#: rejects a legal value the moment a tool adds one upstream, the same
#: second-implementation drift `gh-plan`'s byte-counting `T2` already
#: demonstrated once. Whether the parameter EXISTS is a small, stable,
#: structural fact instead, worth restating here even though the providers
#: already encode it in their own `build_command()` -- this module cannot
#: import `reasona.agent.providers` without inverting the package
#: layering (see the module docstring). Every agent currently has one --
#: `cursor` takes it as a `--model` suffix rather than its own flag, but the
#: value still reaches the argv, so it counts as `True` here too.
#: Pinned by a test that drives every provider with a non-empty effort and
#: asserts this table agrees with whether the value reached the argv, so the
#: two cannot silently drift apart.
HAS_EFFORT: dict[str, bool] = {
    "claude": True,
    "codex": True,
    "agy": True,
    "cursor": True,
    "opencode": True,
    "omp": True,
    "ocr": True,
    "muse": True,
}


class ModelSpecError(ValueError):
    """Raised for any malformed or rejected `agent[:model[:effort]]` spec.

    The message always names the role the spec came from and carries the
    raw string verbatim, so a caller never has to build its own "which
    config line" context on top of this.
    """


@dataclass(frozen=True)
class ModelSpec:
    """One parsed `agent[:model[:effort]]` spec.

    `model` and `effort` are `""`, never `None` and never a filled-in
    default, when the operator omitted or emptied that segment -- see the
    module docstring for why an empty field must survive `parse_spec`
    unchanged.
    """

    agent: str
    model: str
    effort: str


def parse_spec(raw: str, role: str) -> ModelSpec:
    """Parse one `agent[:model[:effort]]` spec for `role`.

    `"claude"`                -> agent claude, model "", effort ""
    `"claude:sonnet"`         -> agent claude, model sonnet, effort ""
    `"claude:sonnet:medium"`  -> agent claude, model sonnet, effort medium
    `"claude::medium"`        -> agent claude, model "", effort medium --
        the empty middle segment is the operator asking for the tool's own
        default model while still setting an effort.

    Raises `ModelSpecError` for a fourth segment, an agent not in
    `AGENT_NAMES`, the agent `"internal"` (its own sentence, since it is a
    legitimate value in both port sources and not merely an unknown name --
    see the module docstring), or an effort segment on an agent
    `HAS_EFFORT` marks `False`. The effort *value* itself is never
    validated -- that is the tool's own business.
    """
    parts = [p.strip() for p in raw.split(":")]
    if len(parts) > 3:
        raise ModelSpecError(
            f"{role}: model spec {raw!r} has more than three segments "
            "(expected agent[:model[:effort]])"
        )
    agent = parts[0]
    model = parts[1] if len(parts) > 1 else ""
    effort = parts[2] if len(parts) > 2 else ""

    if agent == "internal":
        raise ModelSpecError(
            f"{role}: model spec {raw!r} names agent 'internal', which has no executor in this "
            "driver -- dev-ralf and plan-ralf run it as a nested subagent through the Agent tool, "
            "and a Python driver has no Agent tool to build one on"
        )
    if agent not in AGENT_NAMES:
        raise ModelSpecError(
            f"{role}: model spec {raw!r} names unknown agent {agent!r} "
            f"(expected one of: {', '.join(sorted(AGENT_NAMES))})"
        )
    if effort and not HAS_EFFORT[agent]:
        raise ModelSpecError(
            f"{role}: model spec {raw!r} sets an effort segment for agent {agent!r}, "
            "which has no effort parameter"
        )
    return ModelSpec(agent=agent, model=model, effort=effort)


def split_specs(raw: str) -> list[str]:
    """Split a comma-separated list of raw specs, trimming whitespace and
    dropping empty entries. The only place a comma is interpreted for a
    role that accepts a list -- flags, env vars, and config-file string
    values all funnel through this one function.

    Does not split inside a single spec -- a spec containing a comma (e.g.
    an effort value the caller passes straight to `parse_spec`, or a
    config-file list element) is not this function's concern; see
    `config_file.model_specs_for` for the list-element case.
    """
    if not raw:
        return []
    return [s.strip() for s in raw.split(",") if s.strip()]
