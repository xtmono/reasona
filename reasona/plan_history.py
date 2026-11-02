"""Every version of one plan document its stages saw, by who wrote it, and
the plan the operator authorized -- so a finished stage reports what its
run did to the operator's decisions (`open_decisions.drift()`).

dev roles revise a plan in refine-plan, in ship-plan's review fixes and in
run-plan's units; the operator edits it between and during runs. The
guards inside refine-plan's dev turns still let a decided entry's rewording
reach the archive (65-plan, project-e plans 60-64-1), and each stage's own
baseline (`draft.orig.md`) is moved by a restart or replaced on a resume.
This history outlives both -- one directory per plan, never cleared:

    .reasona/log/plan-history/<plan>/
        index.jsonl                 one line per record: at, event, source, file, sha256,
                                    and clashes when its merge had any
        <stamp>-<event>.md          the text as recorded
        authorized.md               the plan the operator authorized so far
        <stamp>-<event>.drift.md    a stage's drift, when it found any
        last-audit.json             the latest stage's event and drift items

The authorized plan moves by the operator's own records. One that follows
refine-plan's delivery authorizes the operator's file whole: refine-plan copied
its plan over that file, so the file is the plan the operator received and
kept, with their edits. Any other operator record merges what changed since
the last whole record -- whoever wrote that one -- into `authorized.md`
(`git merge-file`, the operator's side winning a clash), so a revision a
run's units made stays unauthorized across a later read of the file:

    refine-plan-start (operator)  ──► authorized = original
    refine-plan-converged (dev)       record only, audited against original
    ship-plan-start (operator)    ──► authorized = ship-plan-start, whole
    run-plan-end (dev)                record only
    run-plan-start (operator)     ──► authorized += (run-plan-start − run-plan-end)

Nothing here ever fails the run it records: a write that fails is
reported and dropped, the same disposition as `console`'s own log.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from reasona import _shell, console, open_decisions

INDEX = "index.jsonl"
AUTHORIZED = "authorized.md"
LAST_AUDIT = "last-audit.json"

#: refine-plan's audit of the plan it delivered over the operator's file. That
#: file is the operator's copy of it from then on, so the operator record
#: after this one authorizes its text whole rather than merging it.
REFINE_PLAN_CONVERGED = "refine-plan-converged"

#: Both names that event has carried. A history recorded while the command
#: was `make-plan` ends on the older one.
_CONVERGED_EVENTS = frozenset({REFINE_PLAN_CONVERGED, "make-plan-converged"})

_clock = time.time


class Source(Enum):
    #: The operator's own file, or a plan change the operator accepted.
    OPERATOR = "operator"
    #: A revision reasona's roles produced.
    REASONA = "reasona"


def history_dir(workdir: str | Path, plan_name: str) -> Path:
    return Path(workdir) / ".reasona" / "log" / "plan-history" / plan_name


def has_records(workdir: str | Path, plan_name: str) -> bool:
    return (history_dir(workdir, plan_name) / INDEX).is_file()


def authorized(workdir: str | Path, plan_name: str) -> str | None:
    path = history_dir(workdir, plan_name) / AUTHORIZED
    return path.read_text(encoding="utf-8") if path.is_file() else None


def record(workdir: str | Path, plan_name: str, event: str, source: Source, text: str) -> None:
    """`text`, the whole plan as `event` saw it. Skipped when it equals the
    last whole record: a resume that read an unchanged file adds nothing."""
    try:
        _record(Path(workdir), plan_name, event, source, text)
    except OSError as exc:
        console.report(plan_name, f"plan history: could not record {event}: {exc}")


def accept(workdir: str | Path, plan_name: str, event: str, *, base: str, text: str) -> None:
    """A plan change the operator accepted (`--accept-plan-change`): only
    its own diff, `base` -> `text`, joins the authorized plan. `text` is
    never a base for a later record -- it carries what other units merged
    before this one synced, and those stay dev's."""
    try:
        hdir = history_dir(workdir, plan_name)
        current = authorized(workdir, plan_name)
        merged, clashes = (text, 0) if current is None else _merge(current, base, text)
        _write_authorized(hdir, merged)
        _append(hdir, event, Source.OPERATOR, text, whole=False, clashes=clashes)
        _report_clashes(plan_name, event, clashes)
    except OSError as exc:
        console.report(plan_name, f"plan history: could not record {event}: {exc}")


@dataclass(frozen=True)
class Audit:
    """One stage's drift against the authorized plan, and where it lies.
    `since` is the stage audited before this one, and `reported` the
    drift items (`_items()`) it found."""

    drift: open_decisions.DecisionDrift
    history: Path
    detail: Path | None
    since: str | None = None
    reported: frozenset[str] = frozenset()

    def render(self) -> str:
        """Drift is measured against the authorized plan, so every later
        stage finds what an earlier one did. After an earlier audit, what
        it already reported is listed apart: project-e plan 66-3's ship-plan and
        two run-plan ends listed the same 20 decisions, and a run's own
        drift would have read as one more of them."""
        d = self.drift
        if d.clean:
            return f"decisions: {d.decided} decided, none changed against the authorized plan ({self.history})"
        lines = [f"decisions: {d.decided} decided -- changed without the operator (detail: {self.detail}):"]
        items = _items(d)
        if self.since is None:
            return "\n".join(lines + _item_lines(items, "  "))

        new = _item_lines([i for i in items if i[2] not in self.reported], "    ")
        unchanged = _item_lines([i for i in items if i[2] in self.reported], "    ")
        lines += [f"  new since {self.since}:" + ("" if new else " none")] + new
        if unchanged:
            lines += [f"  unchanged since {self.since}:"] + unchanged
        return "\n".join(lines)

    def as_record(self) -> dict:
        d = self.drift
        return {
            "decided": d.decided, "removed": d.removed, "reworded": sorted(d.reworded),
            "self_decided": d.self_decided,
            "body": {k: [len(gone), len(added)] for k, (gone, added) in d.body.items()},
            "history": str(self.history), "detail": str(self.detail) if self.detail else None,
        }


def audit(workdir: str | Path, plan_name: str, event: str, final: str) -> Audit | None:
    """Record `final`, reasona's revision at the end of `event`, and its
    drift against the authorized plan. `None` when no operator record
    exists to compare against, or the history cannot be written."""
    try:
        hdir = history_dir(workdir, plan_name)
        _record(Path(workdir), plan_name, event, Source.REASONA, final)
        baseline = authorized(workdir, plan_name)
        if baseline is None:
            return None
        drift = open_decisions.drift(baseline, final)
        detail = None if drift.clean else _write_detail(hdir, event, drift)
        since, reported = _last_audit(hdir)
        (hdir / LAST_AUDIT).write_text(
            json.dumps({"event": event, "items": [i[2] for i in _items(drift)]}, ensure_ascii=False),
            encoding="utf-8",
        )
        return Audit(drift, hdir, detail, since, reported)
    except OSError as exc:
        console.report(plan_name, f"plan history: could not audit {event}: {exc}")
        return None


def _record(workdir: Path, plan_name: str, event: str, source: Source, text: str) -> None:
    hdir = history_dir(workdir, plan_name)
    last = _last_whole(hdir)
    current = authorized(workdir, plan_name) if source is Source.OPERATOR else None
    delivered = current is not None and last is not None and last[0] in _CONVERGED_EVENTS
    if last is not None and last[1] == text and not delivered:
        return
    if source is not Source.OPERATOR:
        _append(hdir, event, source, text, whole=True)
        return

    if delivered:
        accepted = _delivered_drift(current, last[1], text)
        _write_authorized(hdir, text)
        _append(hdir, event, source, text, whole=True, authorized_whole=True)
        _report_delivered(hdir, plan_name, event, accepted)
        return

    merged, clashes = (text, 0) if current is None or last is None else _merge(current, last[1], text)
    _write_authorized(hdir, merged)
    _append(hdir, event, source, text, whole=True, clashes=clashes)
    _report_clashes(plan_name, event, clashes)


def _delivered_drift(before: str, converged: str, text: str) -> open_decisions.DecisionDrift:
    """`text`'s drift from the plan authorized `before` it. A decision the
    plan refine-plan `converged` on does not hold with the same choice is the
    operator's own, typed after delivery, and not decided without them
    (project-e plan 66-8: two answered after convergence were listed so)."""
    drift = open_decisions.drift(before, text)
    typed = set(open_decisions.unbacked_decisions(text, converged))
    kept = {key: value for key, value in drift.self_decided.items() if key not in typed}
    return replace(drift, self_decided=kept)


def _report_delivered(hdir: Path, plan_name: str, event: str, accepted: open_decisions.DecisionDrift) -> None:
    """What authorizing refine-plan's delivered plan whole authorized: its
    drift from the plan authorized before, the operator's own up to then.
    The refine-plan report showed the same changes once already."""
    if accepted.clean:
        console.report(
            plan_name,
            f"plan history: {event} authorizes the plan refine-plan delivered -- "
            "no decision changed against the plan authorized before",
        )
        return
    detail = _write_detail(hdir, f"{event}-authorized", accepted)
    count = len(_items(accepted))
    console.report(
        plan_name,
        f"plan history: {event} authorizes the plan refine-plan delivered -- {count} decision change(s) "
        f"against the plan authorized before (detail: {detail})",
    )


def _report_clashes(plan_name: str, event: str, clashes: int) -> None:
    """A clash kept the operator's side whole, and what the authorized plan
    held around it stays: project-e plan 66-4's `authorized.md` held dev's
    converged body beside the operator's skeleton, unreported."""
    if clashes:
        console.report(
            plan_name,
            f"plan history: {event} merged into the authorized plan with {clashes} clash(es), "
            "each resolved to the operator's side -- check authorized.md",
        )


def _last_whole(hdir: Path) -> tuple[str, str] | None:
    """The last whole record's event and text."""
    index = hdir / INDEX
    if not index.is_file():
        return None
    entries = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines() if line.strip()]
    whole = [e for e in entries if e.get("whole", True)]
    if not whole:
        return None
    return whole[-1]["event"], (hdir / whole[-1]["file"]).read_text(encoding="utf-8")


def _append(
    hdir: Path, event: str, source: Source, text: str, *, whole: bool, clashes: int = 0,
    authorized_whole: bool = False,
) -> None:
    hdir.mkdir(parents=True, exist_ok=True)
    path = _unique(hdir, event, ".md")
    path.write_text(text, encoding="utf-8")
    entry = {
        "at": _stamp(), "event": event, "source": source.value, "file": path.name,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "whole": whole,
    }
    if clashes:
        entry["clashes"] = clashes
    if authorized_whole:
        entry["authorized_whole"] = True
    with (hdir / INDEX).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _write_authorized(hdir: Path, text: str) -> None:
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / AUTHORIZED).write_text(text, encoding="utf-8")


#: `git merge-file` exits with the clash count below this, an error at or
#: above it.
_MERGE_FILE_ERROR = 128


def _merge(ours: str, base: str, theirs: str) -> tuple[str, int]:
    """`ours` with the change `base` -> `theirs` applied, `theirs` winning a
    clash, and how many clashes it resolved so. Raises `OSError` when git
    cannot produce it."""
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = Path(tmp) / name
            path.write_text(text, encoding="utf-8")
            paths.append(str(path))
        # `--theirs` exits 0 whatever it resolved; the plain run counts.
        clashes, _, err = _shell.run(["git", "merge-file", "-p", *paths], Path(tmp), timeout=30)
        if clashes >= _MERGE_FILE_ERROR or clashes < 0:
            raise OSError(f"git merge-file exited {clashes}: {err.strip()[:200]}")
        code, out, err = _shell.run(["git", "merge-file", "-p", "--theirs", *paths], Path(tmp), timeout=30)
    if code != 0:
        raise OSError(f"git merge-file exited {code}: {err.strip()[:200]}")
    return out, clashes


def _write_detail(hdir: Path, event: str, drift: open_decisions.DecisionDrift) -> Path:
    lines = [f"# Decision drift -- {event}", "", f"authorized: {hdir / AUTHORIZED}", ""]
    if drift.removed:
        lines += ["## Removed", ""] + [f"- [key: {k}]" for k in drift.removed] + [""]
    if drift.reworded:
        lines += ["## Reworded", ""]
        for key, (before, after) in drift.reworded.items():
            lines += [f"### [key: {key}]", "", f"- authorized: {before}", f"- final: {after}", ""]
    if drift.self_decided:
        lines += ["## Decided without the operator", ""]
        lines += [f"- [key: {k}] decided: {v}" for k, v in drift.self_decided.items()] + [""]
    if drift.body:
        lines += ["## Body citing a decision", ""]
        for key, (gone, added) in drift.body.items():
            lines += [f"### [key: {key}]", ""] + [f"- authorized: {u}" for u in gone]
            lines += [f"- final: {u}" for u in added] + [""]
    path = _unique(hdir, event, ".drift.md")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _unique(hdir: Path, event: str, suffix: str) -> Path:
    """`<stamp>-<event><suffix>`, numbered when the same second already
    holds one."""
    stem = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(_clock()))}-{event}"
    path = hdir / f"{stem}{suffix}"
    n = 2
    while path.exists():
        path = hdir / f"{stem}-{n}{suffix}"
        n += 1
    return path


def _stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_clock()))


#: Each drift category's label, in the order a render lists them.
_CATEGORIES = (
    ("removed", "removed"), ("reworded", "reworded"),
    ("self_decided", "decided without the operator"), ("body", "body citing a decision changed"),
)


def _items(drift: open_decisions.DecisionDrift) -> list[tuple[str, str, str]]:
    """`(category, shown, identity)` per drift item. The identity is what
    moved, both wordings included, so a decision reworded again is a new
    item."""
    items = [("removed", f"[key: {k}]", json.dumps(["removed", k])) for k in drift.removed]
    items += [
        ("reworded", f"[key: {k}]", json.dumps(["reworded", k, *pair], ensure_ascii=False))
        for k, pair in drift.reworded.items()
    ]
    items += [
        ("self_decided", f"[key: {k}]", json.dumps(["self_decided", k, v], ensure_ascii=False))
        for k, v in drift.self_decided.items()
    ]
    items += [
        ("body", f"[key: {k}] (-{len(gone)} +{len(added)})", json.dumps(["body", k, gone, added], ensure_ascii=False))
        for k, (gone, added) in drift.body.items()
    ]
    return items


def _item_lines(items: list[tuple[str, str, str]], indent: str) -> list[str]:
    lines = []
    for category, label in _CATEGORIES:
        shown = [s for c, s, _ in items if c == category]
        if shown:
            lines.append(f"{indent}{label}: {', '.join(shown)}")
    return lines


def _last_audit(hdir: Path) -> tuple[str | None, frozenset[str]]:
    """The event and drift items of the audit before this one; none when
    there was none, or its record cannot be read."""
    try:
        last = json.loads((hdir / LAST_AUDIT).read_text(encoding="utf-8"))
        return last["event"], frozenset(last["items"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, frozenset()
