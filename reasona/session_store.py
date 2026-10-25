"""Per-plan, per-unit, per-role, per-reviewer-index session-id store -- lets
a warmed provider session (`reasona/agent/warmup.py`) be resumed on
every later dispatch of that role instead of being warmed again on each
cycle, and lets a resumed run (a plain re-run of the same command) reuse
the session a killed or restarted process already paid for.

**Anchored the same way `ledger.py` is, for the same reason.** Both must
survive a driver restart, so both live under
`<workdir>/.reasona/log/<half>/<plan_name>/<stage_name>/` -- the target
repository the run operates on, never the installed package's own
location. Nothing here computes that root independently; `_unit_dir()`
below is the same path shape as `ledger.unit_dir()` (`half` defaults to
`"dev"`, `ledger.unit_dir()`'s own hardcoded root -- see the next
paragraph for why it is a parameter here at all).

**`half` is what makes this one module usable by both halves.** The dev
half's own runtime state lives under `.../log/dev/...`, and the plan half's
(`docs/plans/01-2-session-reuse.md` PR 6) lives under `.../log/plan/...`,
matching `reasona.plan.orchestrate.paths_for()`'s own root -- calling
this module's dev-shaped default from the plan half would put its session
state under the DEV half's own root instead, a wrong location and a
collision surface if a plan name and a dev plan name ever coincide. Every
function below takes `half` as a keyword-only parameter defaulting to
`"dev"`, so every call site and test written before PR 6 is unaffected; the
plan half is the one caller that passes `half="plan"`.

**A separate module and a separate file, not more fields on
`ledger.json`.** The two have different lifetimes and different owners.
`ledger.json` is per-unit progress the scheduler writes at terminal
transitions; a session id's entry is first written once per conversation
(a `session_model_swappable` re-point may later rewrite it under the same
id, keeping its provenance) and read on every cycle after -- for a
`warmup_required` provider right after its warmup dispatch succeeds (`save_session()`), and for a locally minted
`claude`/`muse` id only once the dispatch that used it has succeeded
(`confirm_session()`), never before -- and belongs to a role (and, for a
fanned-out role, one reviewer among several) rather than to the unit's
own progress. The plan
half has its own `state.py` and no ledger at all, and both halves need a
session store, which is what settles it as its own module.

**The key is `(plan_name, stage_name, phase, role, index)`, not
`(plan_name, stage_name, role, index)`.** Several reviewers can run one role
(`review`, `recheck`) at once, each its own conversation -- the sources
give each of them "its own session id and tmpfile namespace" -- so the
index is part of the key from the start rather than bolted on once a
second reviewer shows up. `phase` (docs/plans/03-run-log-naming.md's own
naming scheme, `main`/`bugbot`/`compliance`/...) joined the key later
(docs/plans/03-run-log-naming.md PR 5): a fix dispatch `run_role()` makes
resolves `role == "dev"` regardless of which phase asked for it, so without
`phase` in the key a `main` fix and the scan stage's `bugbot` fix on the
SAME unit would both resume one conversation -- and `review`/`recheck`
share one `kind` (`review`) but are two keys under the OLD naming scheme's
own `role`, which would collide the moment both joined this key without
`phase` to keep them apart.

**One file per key, not one shared `sessions.json` for the whole unit.**
PR 5 (docs/plans/01-2-session-reuse.md) warms every reviewer/recheck index
of a unit concurrently (the existing fan-out already runs them in one
process, `reasona/pr_cycle.py`'s `ThreadPoolExecutor`), so
`save_session()` for two different keys of the same unit can run at the
same instant. A single shared file would need a read-modify-write per
save, and two concurrent read-modify-writes on the same file race: each
reads before the other's write lands, so the last `write_text()` wins and
silently drops every other saver's entry -- reproduced directly with four
concurrent indices losing three of their four ids. Splitting storage to
`<stage_name>/sessions/<phase>-<role>-<index>.json` removes the shared
state entirely: two different keys are two different files, so two
concurrent savers never touch the same inode and there is nothing left to
race. (Two saves of the *same* key racing is not a case this store needs
to arbitrate -- one role/index pair has exactly one warmup per unit.)

**Each entry file is written atomically.** `_write_entry()` writes to a
temp file in the same directory and `os.replace()`s it over the real
path, so a crash mid-write leaves either the old entry or the new one,
never a truncated file -- and, since every key already has its own file,
a torn write can now only ever cost that one key's entry, not the whole
unit's session table.

**What gets stored, and why nothing else does.** Just the session id and
enough provenance to make sense of the file by hand: the tool, the
resolved model, when it was warmed, and, for a locally minted id
(`confirm_session()`'s own entries), the directory the creating dispatch
ran in (`created_in`), relative to the repo when it sits inside it
(`agent.dispatch._stored_cwd()`). A warmup-route entry never carries `created_in`,
because the save site cannot recover the creating cwd: the warmup runs in
the unit worktree (dev half, `pr_cycle.resolve_unit_session()`'s
`_warm_in_unit_worktree` closure discards the `workdir` it is handed and
dispatches in its own captured directory) or the reviewer worktree (plan
half, `warm_cwd`), neither of which is this store's anchor, and
`warmup.WarmupOutcome` carries no cwd field to return one on. Nothing needs
it there either -- PR 2's `codex` probe finds its file by id under a
date-partitioned tree, not by cwd. An entry with no `created_in` reads back
without it, and what that absence MEANS splits by route. On the warmup
route (`save_session()`, `provider.warmup_required = True`) it proves
nothing -- that route never writes the field, at any age. On the locally
minted route (`confirm_session()`, `provider.warmup_required = False`) the
field is written unconditionally, so its absence there instead proves the
entry predates PR 1 (docs/plans/09-session-liveness.md): PR 4's
`dispatch._pre_plan_entry()` reads exactly that to drop such an entry ahead
of the liveness probe, rather than asking the probe a question about a
conversation the current contract could not have created. Never the
prompt and never the role's output -- those already live in that unit's
own dispatch files (named under the phase-first scheme,
`run_artifacts.build_group()`, docs/ARCHITECTURE.md §3.93), and
duplicating them here would make this file exactly the thing a reviewer
has to re-read to trust, instead of a small lookup table.

**A missing or structurally corrupt entry reads as absent, never
raises.** A lost session costs one extra warmup; treating a read failure
as fatal would cost the whole run for a file that only ever holds a cache
of something re-derivable. "Corrupt" covers every way the file can fail
to yield a usable entry: bytes that are not valid UTF-8 (which fail in
`read_text()`, before `json.loads()` is ever reached), text that is not
valid JSON, JSON that parses but is not an object (e.g. a bare string
from a hand-edit or a future format change), and an object that IS valid
JSON but has no usable `session_id` -- the key missing entirely (a
hand-edit that dropped the line) or present as `null`/an empty string.
That last case matters as much as the others: a `dict` with no
`session_id` still passes `isinstance(data, dict)`, and handing it back
verbatim would raise `KeyError` in the caller, while `{"session_id":
null}` would hand back `None` disguised as a real id instead of
triggering a fresh warmup. In every case `load_session()` returns `None`
rather than raising or handing the caller something that fails on
`entry["session_id"]` or resumes a session that was never actually
warmed. The module never writes such a file itself -- `json.dumps()`
emits ASCII by default and `save_session()` always writes a non-empty
string -- so the case this absorbs is external corruption, not its own
output.

**`clear()` exists for `--restart`.** Without an explicit clear, a
restarted run would resume conversations that remember a plan revision
the restart exists to discard. It takes a list of stage names for the
same reason `ledger.clear()` does: `cli.py`'s restart path already calls
`ledger.clear(workdir, plan_name, [u.stage_name for u in units])` once
per run, and this is meant to sit right next to it.

**`drop()` exists for one entry, not a whole unit.** Two callers, both in
`dispatch.py` (docs/plans/09-session-liveness.md): `probe_and_drop_session()`
(PR 2), on a `Provider.session_exists()` answer of "absent" -- a
conversation the entry names that the provider itself no longer has -- and
`resolve_session()`'s own pre-plan check (PR 4, `_pre_plan_entry()`), on an
entry its route's own contract says could never have been written
correctly. `clear()` is untouched by this: it stays the operator's own
`--restart` reset, removing whole units by stage name, with its own
callers. `drop()` is internal only -- no CLI flag reaches it
(`[key: session-drop-flag]`).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path


def _unit_dir(workdir: str | Path, plan_name: str, stage_name: str, *, half: str = "dev") -> Path:
    """`half` disambiguates which caller's runtime root this is -- the dev
    half anchors under `.../log/dev/...` (the only root that existed before
    `docs/plans/01-2-session-reuse.md` PR 6), and the plan half anchors
    under `.../log/plan/...` instead, matching `reasona.plan.orchestrate.
    paths_for()`'s own root exactly. Defaults to `"dev"` so every call site
    and test that predates PR 6 is unaffected. The plan half has no
    per-unit sublevel (`paths_for()`'s own docstring: "it stops one level
    shallower"), so its caller passes `stage_name=""` -- `Path(...) /
    plan_name / ""` collapses to `Path(.../plan_name)` (a no-op join), which
    lands its `sessions/` directly under the plan half's own run root
    instead of an extra empty segment."""
    return Path(workdir) / ".reasona" / "log" / half / plan_name / stage_name


def session_dir(workdir: str | Path, plan_name: str, stage_name: str, *, half: str = "dev") -> Path:
    """`<workdir>/.reasona/log/<half>/<plan_name>/<stage_name>/sessions/` --
    alongside that unit's `ledger.json` for the dev half, so `ls` on a
    unit's directory still shows everything that happened in it. One file
    per `(phase, role, index)` key lives under here; see the module
    docstring for why."""
    return _unit_dir(workdir, plan_name, stage_name, half=half) / "sessions"


def session_entry_path(
    workdir: str | Path, plan_name: str, stage_name: str, phase: str, role: str, index: int,
    *, half: str = "dev",
) -> Path:
    return session_dir(workdir, plan_name, stage_name, half=half) / f"{phase}-{role}-{index}.json"


def _read_entry(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (UnicodeDecodeError, json.JSONDecodeError, OSError):
        # `UnicodeDecodeError` comes from `read_text()` and fires before
        # `json.loads()` runs at all, so it needs naming separately from
        # `JSONDecodeError` -- an entry file holding non-UTF-8 bytes is
        # corruption to absorb, not an error to propagate into the caller.
        return None
    if not isinstance(data, dict) or not isinstance(data.get("session_id"), str) or not data["session_id"]:
        return None
    return data


def _write_entry(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-session-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True))
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def save_session(
    workdir: str | Path,
    plan_name: str,
    stage_name: str,
    phase: str,
    role: str,
    index: int,
    session_id: str,
    *,
    tool: str,
    model: str,
    warmed_at: str,
    created_in: str | None = None,
    half: str = "dev",
) -> None:
    """Record the session id warmed for `(phase, role, index)` in this unit,
    overwriting any earlier entry for the same key -- a fresh warmup after
    an explicit `clear()` is expected to replace, not merge with, whatever
    was there before. Writes only the one file this key owns, so a
    concurrent `save_session()` for a different `(phase, role, index)` in
    the same unit never contends with this one.

    `created_in`, when given, is carried into the entry unchanged. Two
    callers pass it: `confirm_session()` below, with the creating
    dispatch's cwd, and `dispatch.resolve_session()`'s
    `session_model_swappable` re-point branch, forwarding whatever the entry
    it is re-pointing already held so a model change never erases it.
    Omitted (the warmup route), the field is left out of the entry entirely
    rather than written as `None` -- see this module's own docstring for why
    the warmup route never has a value to give it."""
    path = session_entry_path(workdir, plan_name, stage_name, phase, role, index, half=half)
    entry = {
        "session_id": session_id,
        "tool": tool,
        "model": model,
        "warmed_at": warmed_at,
    }
    if created_in is not None:
        entry["created_in"] = created_in
    _write_entry(path, entry)


def confirm_session(
    workdir: str | Path,
    plan_name: str,
    stage_name: str,
    phase: str,
    role: str,
    index: int,
    session_id: str,
    *,
    tool: str,
    model: str,
    warmed_at: str,
    created_in: str | None = None,
    half: str = "dev",
) -> None:
    """Write the entry for a LOCALLY MINTED id (`claude`/`muse`,
    `Provider.warmup_required = False`), once the dispatch that used it has
    actually completed -- the write `resolve_session()` no longer performs
    for these two providers at warm time, since at warm time nothing has
    used the id yet. Same key and same fields as `save_session()`, plus
    `created_in`.

    A no-op when the stored entry already names this SAME `session_id`,
    which protects the entry against a later or redundant confirmation of a
    conversation already on record: it must never move
    `warmed_at`/`created_in` off the first confirm. This is not how a
    plan-half retry confirms once -- there attempt 1 creates the
    conversation and, being unparseable, confirms nothing; the later
    successful resume is the sole confirmation, made at the retry loop's
    single `_parsed_ok()` success exit.

    A confirm naming a DIFFERENT `session_id` replaces the entry outright.
    The entry it replaces is necessarily stale: `resolve_session()` only
    reaches the warm-and-confirm path when the stored entry, if any, failed
    its own tool/model match, so what's on disk under this key names a
    conversation this resolution has already moved past. Left in place
    under a blanket no-op, that stale entry would outlive the resolution
    that superseded it and resume into the wrong tool on the very next
    cycle."""
    path = session_entry_path(workdir, plan_name, stage_name, phase, role, index, half=half)
    existing = _read_entry(path)
    if existing is not None and existing.get("session_id") == session_id:
        return
    save_session(
        workdir, plan_name, stage_name, phase, role, index, session_id,
        tool=tool, model=model, warmed_at=warmed_at, created_in=created_in, half=half,
    )


def load_session(
    workdir: str | Path, plan_name: str, stage_name: str, phase: str, role: str, index: int,
    *, half: str = "dev",
) -> dict | None:
    """The stored entry for `(phase, role, index)` in this unit, or `None`
    when there is none yet, the file is missing, or the file is unreadable
    or corrupt in any way -- undecodable bytes, invalid JSON, JSON that is
    not an object, and an object with no usable `session_id` alike. Every
    one of those is "warm fresh", never a caller-visible error."""
    return _read_entry(session_entry_path(workdir, plan_name, stage_name, phase, role, index, half=half))


def clear(workdir: str | Path, plan_name: str, stage_names: list[str], *, half: str = "dev") -> None:
    """Wipe every listed unit's session entries for this plan -- `--restart`
    uses this, alongside `ledger.clear()`, so a restarted run warms fresh
    sessions instead of resuming conversations about a superseded plan
    revision. A unit not in `stage_names` is left untouched.

    A unit that was never warmed has no `sessions/` directory, and that is
    an ordinary case rather than a failure, so `FileNotFoundError` alone is
    tolerated. Every other removal failure (a permission error, say) is
    raised: it means the caller asked for a clear and did not get one, and
    a `--restart` that silently kept its old sessions would resume the very
    conversations the restart exists to discard."""
    for name in stage_names:
        try:
            shutil.rmtree(session_dir(workdir, plan_name, name, half=half))
        except FileNotFoundError:
            pass


def drop(
    workdir: str | Path, plan_name: str, stage_name: str, phase: str, role: str, index: int,
    *, half: str = "dev",
) -> None:
    """Remove one entry by its key -- what
    `dispatch.probe_and_drop_session()` calls on a `Provider.session_exists()`
    answer of "absent", so a conversation the provider says is gone is
    never resumed again. A key with no entry is a no-op, the same
    tolerance `_read_entry()` already gives a missing file -- there is
    nothing left to remove, not a failure to report. Every sibling entry
    under the same unit (a different `phase`/`role`/`index`) is untouched,
    since each key already owns its own file (see this module's own
    docstring on why)."""
    session_entry_path(workdir, plan_name, stage_name, phase, role, index, half=half).unlink(missing_ok=True)
